"""Records of another book beside the one the owner linked (#2936, ADR-0104).

A file can carry another book's ISBN or ASIN, which is often why the owner
linked the right one. What that number finds decides nothing.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
)
from mechanical_librarian.application.metadata_report import ProviderBinding
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    LocalClaim,
    MetadataReport,
    TargetDestination,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLinkScope,
    OwnerLinkTarget,
)
from mechanical_librarian.domain.proposal_set import (
    evaluate_report,
    names_another_book_than_the_link,
)
from tests.support import owner_link_audiobooks as audiobooks
from tests.support import owner_link_preparation as prep
from tests.support.audiobook_providers import payload
from tests.support.hardcover_evidence import hardcover_answer
from tests.support.linked_books import (
    EDITION_LINK,
    FILE_ISBN,
    FILE_ISBN_CLAIM,
    _open_library,
    automatic_outcome,
    google_volumes,
)
from tests.support.metadata_report_doubles import audio_result
from tests.support.owner_links import LINKED_AUTHOR, LINKED_TITLE

# The book the item itself names, which the owner says is the wrong one.
_OTHER = (prep.LOCAL_TITLE, prep.LOCAL_AUTHOR)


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


def _hardcover(*held: tuple[str, str, tuple[str, ...], str]) -> ProviderBinding:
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
        return prep._json(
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


def _linked_edition() -> ProviderBinding:
    return ProviderBinding(
        "open_library",
        True,
        lambda: _open_library([], "eBook"),
        authority="open_library",
    )


def _ebook(
    tmp_path: Path,
    found: tuple[str, tuple[str, ...]],
    linked_authors: tuple[str, ...] | None = (LINKED_AUTHOR,),
    linked_genre: str | None = None,
    found_genres: str = "Fantasy",
    file_series: str | None = None,
) -> MetadataReport:
    """An ebook linked to an edition Open Library holds, whose own ISBN finds
    `found` at Hardcover and Google Books. Google Books also holds the linked
    edition by `linked_authors`, which no source names when None, and
    Hardcover does with `linked_genre`. The file names `file_series`."""
    path = prep._store(tmp_path)
    prep._link(path, "ebooks", "ebook", EDITION_LINK)
    linked = (
        () if linked_authors is None else ((prep.ISBN, LINKED_TITLE, linked_authors),)
    )
    report = prep._prepare_ebook(
        path,
        (
            _hardcover(
                (FILE_ISBN, *found, found_genres),
                *(
                    ((prep.ISBN, LINKED_TITLE, (LINKED_AUTHOR,), linked_genre),)
                    if linked_genre is not None
                    else ()
                ),
            ),
            google_volumes((FILE_ISBN, *found), *linked, silent=prep.ISBN),
            _linked_edition(),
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
    link = report.owner_link
    assert link is not None and link.outcome == "admitted"
    assert (link.anchor is None) is (linked_authors is None)
    return report


@pytest.mark.parametrize(
    ("category", "destination"),
    [("language_rendering", "language"), ("genres", "genres")],
    ids=["language", "genres"],
)
@pytest.mark.parametrize(
    ("found", "linked_authors", "result"),
    [
        pytest.param(
            (_OTHER[0], (_OTHER[1],)),
            (LINKED_AUTHOR,),
            "asks",
            id="another-book",
        ),
        pytest.param(
            (_OTHER[0], (_OTHER[1],)),
            None,
            "asks",
            id="linked-book-without-authors",
        ),
        pytest.param(
            (f"{LINKED_TITLE} (Book 2)", (LINKED_AUTHOR,)),
            (LINKED_AUTHOR,),
            "asks",
            id="another-volume",
        ),
        pytest.param(
            (LINKED_TITLE, (LINKED_AUTHOR,)),
            (LINKED_AUTHOR,),
            "fills",
            id="the-linked-book",
        ),
    ],
)
def test_an_empty_field_is_not_filled_from_another_book(
    tmp_path: Path,
    category: str,
    destination: str,
    found: tuple[str, tuple[str, ...]],
    linked_authors: tuple[str, ...] | None,
    result: str,
) -> None:
    outcome, decided, _ = automatic_outcome(
        tmp_path / "case",
        _ebook(tmp_path, found, linked_authors),
        category,
        destination,
    )
    assert (outcome["disposition"] == "candidate") is (result == "fills")
    assert (destination in decided) is (result == "fills")


def test_another_books_genres_are_not_joined_to_the_linked_books(
    tmp_path: Path,
) -> None:
    """The two share a genre, so they would combine into one list, which
    Automatic would write."""
    report = _ebook(
        tmp_path,
        (_OTHER[0], (_OTHER[1],)),
        linked_genre="Horror",
        found_genres="Fantasy, Horror",
    )
    _, _, field = automatic_outcome(tmp_path / "case", report, "genres", "genres")
    assert sorted(value["value"] for value in field["proposed_values"]) == [
        ["Fantasy", "Horror"],
        ["Horror"],
    ]
    assert field["automatic_decision"]["selected_value"] == {
        "kind": "list",
        "value": ["Horror"],
    }


@pytest.mark.parametrize("file_series", [None, "Tide Cycle"], ids=["alone", "series"])
@pytest.mark.parametrize(
    ("found", "other"),
    [
        pytest.param(f"The {LINKED_TITLE}", False, id="article"),
        pytest.param(f"{LINKED_TITLE}, The", False, id="closing-article"),
        pytest.param(f"Harbour Saga 1: {LINKED_TITLE}", False, id="series-in-front"),
        pytest.param(f"{LINKED_TITLE} (Harbour Saga)", False, id="series-behind"),
        pytest.param(f"{LINKED_TITLE}: A Novel", False, id="subtitle"),
        pytest.param(f"{LINKED_TITLE} (Tide Cycle, #2)", False, id="series-number"),
        pytest.param(f"{LINKED_TITLE} (Book 2)", True, id="volume"),
        pytest.param(f"{LINKED_TITLE}: Book 2", True, id="volume-as-subtitle"),
        pytest.param(f"{LINKED_TITLE}, Vol. 2", True, id="volume-after-a-comma"),
        pytest.param(f"Volume 2: {LINKED_TITLE}", True, id="volume-in-front"),
        pytest.param(f"More {LINKED_TITLE}", True, id="another-title"),
    ],
)
def test_a_title_written_differently_is_the_same_book(
    tmp_path: Path, found: str, other: bool, file_series: str | None
) -> None:
    """A series the file names besides changes none of it."""
    report = _ebook(tmp_path, (found, (LINKED_AUTHOR,)), file_series=file_series)
    assert {
        names_another_book_than_the_link(report, provider, candidate)
        for provider in report.providers
        for candidate in provider.candidates
        if any(claim.value == FILE_ISBN for claim in candidate.claims)
    } == {other}


@pytest.mark.parametrize(
    ("found", "other", "strictly_other"),
    [
        pytest.param(("Lena May Marsh",), False, False, id="same"),
        pytest.param(("Lena Marsh",), False, True, id="without-the-middle-name"),
        pytest.param(("Lena Beth Marsh",), True, True, id="another-middle-name"),
        pytest.param(("L. Marsh",), False, True, id="initial"),
        pytest.param(("Dr. Lena May Marsh Jr.",), False, True, id="forms-of-address"),
        pytest.param(("Leo Marsh",), True, True, id="family-name-alone"),
        pytest.param(("Lena May Marsh", "Ola Finch"), False, True, id="longer-list"),
        pytest.param(("Ola Finch",), True, True, id="someone-else"),
    ],
)
def test_names_written_differently_or_listed_in_part_are_the_same_book(
    tmp_path: Path, found: tuple[str, ...], other: bool, strictly_other: bool
) -> None:
    report = _ebook(tmp_path, (LINKED_TITLE, found), ("Lena May Marsh",))
    records = [
        (provider, candidate)
        for provider in report.providers
        for candidate in provider.candidates
        if any(claim.value == FILE_ISBN for claim in candidate.claims)
    ]
    assert len(records) == 2
    for provider, candidate in records:
        assert names_another_book_than_the_link(report, provider, candidate) is other
        assert (
            names_another_book_than_the_link(report, provider, candidate, strict=True)
            is strictly_other
        )


def test_a_record_of_the_linked_edition_never_names_another_book(
    tmp_path: Path,
) -> None:
    """The owner linked the edition by its ISBN, whatever title a source
    gives that ISBN."""
    path = prep._store(tmp_path)
    prep._link(path, "ebooks", "ebook", EDITION_LINK)
    report = prep._prepare_ebook(
        path,
        (
            google_volumes(
                (prep.ISBN, "Linked Title in Another Tongue", LINKED_AUTHOR)
            ),
            _linked_edition(),
        ),
    )
    records = [
        (provider, candidate)
        for provider in report.providers
        for candidate in provider.candidates
    ]
    assert {provider.provider for provider, _ in records} == {
        "google_books",
        "open_library",
    }
    assert not any(
        names_another_book_than_the_link(report, provider, candidate)
        for provider, candidate in records
    )


def test_another_books_recording_decides_nothing_for_a_linked_audiobook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file carries another recording's ASIN, so Audible and Audnexus
    answer with that recording's title, authors and narrators."""
    product = payload("audible_search")["products"][0]
    recording = (audiobooks.AUDIO_TITLE, audiobooks.AUDIO_AUTHOR)
    monkeypatch.setattr(audiobooks, "AUDIO_TITLE", "Harbour Lights")
    monkeypatch.setattr(audiobooks, "AUDIO_AUTHOR", "Bea Linked")
    report = audiobooks._audio_report(
        tmp_path,
        link=OwnerLinkTarget(
            OwnerLinkScope.WORK, "hardcover", "4321", "Harbour Lights"
        ),
        audio=audio_result(
            (
                (ClaimKind.DURATION, "58200.000", "embedded_tag", None),
                (ClaimKind.ASIN, product["asin"], "embedded_tag", None),
            )
        ),
        current={
            TargetDestination.TITLE: "Current Name",
            TargetDestination.AUTHORS: ("Current Person",),
        },
    )
    results = {result.destination: result for result in evaluate_report(report).results}
    offered = {
        destination: {value.value.value for value in result.alternatives}
        for destination, result in results.items()
    }
    # The recording is offered beside the linked book, whose author Hardcover
    # names without a role, and nothing of it is chosen.
    assert {recording[0], "Harbour Lights"} <= offered[TargetDestination.TITLE]
    assert {(recording[1],), ("Bea Linked",)} <= offered[TargetDestination.AUTHORS]
    assert not {
        destination.value
        for destination, result in results.items()
        if result.outcome.value == "propose_change"
    }
