"""Reports and source answers for a work the owner linked to a book."""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
)
from mechanical_librarian.adapters.providers.open_library_metadata import (
    OpenLibraryMetadataProvider,
    OpenLibraryPacer,
)
from mechanical_librarian.application.metadata_report import (
    ProviderBinding,
)
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    LocalClaim,
    MetadataReport,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLinkScope,
    OwnerLinkTarget,
)
from tests.support.genre_reports import publish_genre_case
from tests.support.hardcover_evidence import hardcover_answer
from tests.support.owner_link_preparation import (
    ISBN,
    _google,
    _json,
    _link,
    _prepare_ebook,
    _store,
)
from tests.support.owner_links import LINKED_AUTHOR, LINKED_TITLE


def _hardcover(answer: Callable[[], httpx.Response]) -> HardcoverMetadataProvider:
    def handle(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["operationName"] == "BookById":
            return answer()
        return _json({"data": {"books": [], "tags": []}})

    return HardcoverMetadataProvider(
        "hardcover",
        httpx.Client(transport=httpx.MockTransport(handle)),
        65_536,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )


def _linked_book() -> list[dict[str, object]]:
    return [
        {
            "id": 4321,
            "title": LINKED_TITLE,
            "contributions": [
                {
                    "id": 1,
                    "contribution": None,
                    "author": {"id": 9, "name": LINKED_AUTHOR},
                }
            ],
        }
    ]


def _volume(title: str, author: str, published: str = "2031-01-02") -> object:
    return {
        "totalItems": 1,
        "items": [
            {
                "id": "volume_1",
                "volumeInfo": {
                    "title": title,
                    "authors": [author],
                    "publishedDate": published,
                    "industryIdentifiers": [{"type": "ISBN_13", "identifier": ISBN}],
                    "printType": "BOOK",
                    "language": "en",
                },
            }
        ],
    }


WORK_LINK = OwnerLinkTarget(OwnerLinkScope.WORK, "hardcover", "4321", LINKED_TITLE)


def _work_link_report(
    tmp_path: Path,
    answer: Callable[[], httpx.Response],
    google: Callable[[str], object] = lambda _: {"totalItems": 0},
) -> tuple[MetadataReport, list[str], Path]:
    path = _store(tmp_path)
    _link(path, "ebooks", "ebook", WORK_LINK)
    queries: list[str] = []
    report = _prepare_ebook(
        path,
        (
            ProviderBinding(
                "hardcover", True, lambda: _hardcover(answer), authority="hardcover"
            ),
            ProviderBinding(
                "google_books",
                True,
                lambda: _google(queries, google),
                authority="google_books",
            ),
        ),
    )
    return report, queries, path


EDITION_LINK = OwnerLinkTarget(
    OwnerLinkScope.EDITION, "open_library", ISBN, LINKED_TITLE, (LINKED_AUTHOR,)
)


def _open_library(
    queries: list[str],
    physical_format: str,
    *,
    title: str = LINKED_TITLE,
    description: str | None = None,
    every_search: bool = False,
) -> OpenLibraryMetadataProvider:
    """Open Library holding the linked edition, whose ISBN lookup alone finds
    it unless `every_search` does."""
    documents: dict[str, object] = {
        "/books/OL9M.json": {
            "key": "/books/OL9M",
            "works": [{"key": "/works/OL5W"}],
            "isbn_13": [ISBN],
            "title": title,
            "physical_format": physical_format,
        },
        "/works/OL5W.json": {
            "key": "/works/OL5W",
            "title": title,
            **({} if description is None else {"description": description}),
            "authors": [
                {
                    "author": {"key": "/authors/OL7A"},
                    "type": {"key": "/type/author_role"},
                }
            ],
        },
        "/authors/OL7A.json": {"key": "/authors/OL7A", "name": LINKED_AUTHOR},
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/search.json":
            return _json(documents[request.url.path])
        query = request.url.params.get("q", "")
        queries.append(query)
        if query != f"isbn:{ISBN}" and not every_search:
            return _json({"numFound": 0, "docs": []})
        return _json(
            {
                "numFound": 1,
                "docs": [
                    {
                        "key": "/works/OL5W",
                        "editions": {"docs": [{"key": "/books/OL9M", "isbn": [ISBN]}]},
                    }
                ],
            }
        )

    return OpenLibraryMetadataProvider(
        "open_library",
        httpx.Client(transport=httpx.MockTransport(handle)),
        65_536,
        pacer=OpenLibraryPacer(sleep=lambda _: None),
    )


FILE_ISBN = "9780140328721"
FILE_ISBN_CLAIM = LocalClaim.create(
    kind=ClaimKind.ISBN,
    observed=FILE_ISBN,
    canonical=FILE_ISBN,
    excerpt=FILE_ISBN,
    applicability="ebook",
    checksum="valid_isbn_13",
    applicability_basis="ebook",
)


def google_volumes(
    *rows: tuple[str, str, str | tuple[str, ...]],
    silent: str | None = None,
) -> ProviderBinding:
    """Google Books holding one volume for each ISBN, title and author. The
    `silent` ISBN's volume names no language."""

    def answer(query: str) -> object:
        for isbn, title, author in rows:
            if isbn in query:
                names = (author,) if type(author) is str else author
                found: Any = _volume(title, names[0])
                volume = found["items"][0]
                volume["volumeInfo"]["authors"] = list(names)
                volume["id"] = f"volume_{isbn}"
                volume["volumeInfo"]["industryIdentifiers"][0]["identifier"] = isbn
                if isbn == silent:
                    del volume["volumeInfo"]["language"]
                return found
        return {"totalItems": 0}

    return ProviderBinding(
        "google_books",
        True,
        lambda: _google([], answer),
        authority="google_books",
    )


def automatic_outcome(
    tmp_path: Path, report: MetadataReport, category: str, destination: str
) -> tuple[Any, ...]:
    """Publish the case with one category Automatic and read what was decided."""
    tmp_path.mkdir(mode=0o700)
    with closing(open_repository(tmp_path / "policy.sqlite3")) as repository:
        case_id, _ = publish_genre_case(repository, report, category=category)
        outcomes = json.loads(repository.persist_shadow_outcome(case_id, 4))
        outcome = next(
            value
            for value in outcomes["outcomes"]
            if value["destination"] == destination
        )
        decided = {
            json.loads(raw)["destination"]
            for raw in repository.get_review_case_decisions(case_id)
        }
        field = next(
            value
            for value in InspectCurrentReviewCase(repository).run(case_id)["fields"]
            if value["destination"] == destination
        )
    return outcome, decided, field


def _book(
    identity: int, title: str, authors: tuple[str, ...], role: str | None
) -> dict[str, object]:
    return {
        "id": identity,
        "title": title,
        "contributions": [
            {
                "id": identity * 10 + index,
                "contribution": role,
                "author": {"id": identity * 10 + index, "name": name},
            }
            for index, name in enumerate(authors)
        ],
    }


def _hardcover_by_isbn(*held: tuple[str, str, tuple[str, ...], str]) -> ProviderBinding:
    """Hardcover holding each of these books under its ISBN alone:
    (ISBN, title, authors, genres joined by commas)."""
    english = {"id": 1, "language": "English", "code2": "en", "code3": "eng"}
    rows = {
        isbn: {
            "id": 900 + identity,
            "book_id": identity,
            "isbn_13": isbn,
            "title": title,
            "language": english,
        }
        for identity, (isbn, title, _, _) in enumerate(held, 1)
    }
    books = {
        isbn: _book(identity, title, authors, "Author")
        | {
            "taggings": [
                {
                    "id": 10 * identity + place,
                    "tag": {
                        "id": 10 * identity + place,
                        "tag": genre,
                        "tag_category": {"id": 1, "category": "Genre"},
                    },
                }
                for place, genre in enumerate(genres.split(", "))
            ]
        }
        for identity, (isbn, title, authors, genres) in enumerate(held, 1)
    }

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        asked = [
            isbn
            for isbn in rows
            if body["operationName"] == "MetadataEvidenceByIsbn"
            and isbn in json.dumps(body["variables"])
        ]
        return _json(
            hardcover_answer(
                request, [rows[isbn] for isbn in asked], [books[isbn] for isbn in asked]
            )
        )

    return ProviderBinding(
        "hardcover",
        True,
        lambda: HardcoverMetadataProvider(
            "hardcover",
            httpx.Client(transport=httpx.MockTransport(answer)),
            65_536,
            sleep=lambda _: None,
            jitter=lambda: 0.0,
        ),
        authority="hardcover",
    )


def linked_edition(title: str = LINKED_TITLE) -> ProviderBinding:
    return ProviderBinding(
        "open_library",
        True,
        lambda: _open_library([], "eBook", title=title),
        authority="open_library",
    )


def ebook_finding(
    tmp_path: Path,
    found: tuple[str, tuple[str, ...]],
    linked_authors: tuple[str, ...] | None = (LINKED_AUTHOR,),
    linked_genre: str | None = None,
    found_genres: str = "Fantasy",
    file_series: str | None = None,
    linked_title: str = LINKED_TITLE,
) -> MetadataReport:
    """An ebook linked to an edition Open Library holds, whose own ISBN finds
    `found` at Hardcover and Google Books. Google Books also holds the linked
    edition by `linked_authors`, which no source names when None, and
    Hardcover does with `linked_genre`. The file names `file_series`, and the
    owner's link and those records give the linked book as `linked_title`."""
    path = _store(tmp_path)
    _link(path, "ebooks", "ebook", replace(EDITION_LINK, display_title=linked_title))
    linked = () if linked_authors is None else ((ISBN, linked_title, linked_authors),)
    report = _prepare_ebook(
        path,
        (
            _hardcover_by_isbn(
                (FILE_ISBN, *found, found_genres),
                *(
                    ((ISBN, linked_title, (LINKED_AUTHOR,), linked_genre),)
                    if linked_genre is not None
                    else ()
                ),
            ),
            google_volumes((FILE_ISBN, *found), *linked, silent=ISBN),
            linked_edition(linked_title),
        ),
        (
            FILE_ISBN_CLAIM,
            *(
                ()
                if file_series is None
                else (
                    LocalClaim.create(
                        kind=ClaimKind.SERIES,
                        observed=file_series,
                        canonical=file_series,
                        excerpt=file_series,
                        applicability="not_applicable",
                        checksum="not_applicable",
                        applicability_basis="not_applicable",
                        scope=ClaimScope.WORK,
                    ),
                )
            ),
        ),
    )
    read = report.owner_link
    assert read is not None and read.outcome == "admitted"
    assert (read.anchor is None) is (linked_authors is None)
    return report
