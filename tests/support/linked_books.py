"""Reports and source answers for a work the owner linked to a book."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import httpx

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
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLinkScope,
    OwnerLinkTarget,
)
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
