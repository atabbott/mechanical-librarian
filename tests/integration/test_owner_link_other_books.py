"""Records of another book beside the one the owner linked (#2936, ADR-0104).

A file can carry another book's ISBN or ASIN, which is often why the owner
linked the right one. What that number finds decides nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mechanical_librarian.application.metadata_report import ProviderBinding
from mechanical_librarian.domain.dropped_volume import (
    labels_number_two_volumes,
    volume_labels,
)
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
    ProposalOutcome,
    evaluate_report,
    names_another_book_than_the_link,
)
from tests.support import owner_link_audiobooks as audiobooks
from tests.support import owner_link_preparation as prep
from tests.support.audiobook_providers import payload
from tests.support.hardcover_evidence import books_envelope
from tests.support.linked_books import (
    EDITION_LINK,
    FILE_ISBN,
    WORK_LINK,
    _hardcover,
    _linked_book,
    automatic_outcome,
    ebook_finding,
    google_volumes,
    linked_edition,
)
from tests.support.metadata_report_doubles import audio_result
from tests.support.owner_links import LINKED_AUTHOR, LINKED_TITLE

# The book the item itself names, which the owner says is the wrong one.
_OTHER = (prep.LOCAL_TITLE, prep.LOCAL_AUTHOR)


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
        ebook_finding(tmp_path, found, linked_authors),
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
    report = ebook_finding(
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
    report = ebook_finding(tmp_path, (found, (LINKED_AUTHOR,)), file_series=file_series)
    assert {
        names_another_book_than_the_link(report, provider, candidate)
        for provider in report.providers
        for candidate in provider.candidates
        if any(claim.value == FILE_ISBN for claim in candidate.claims)
    } == {other}


@pytest.mark.parametrize("names_authors", [True, False], ids=["authors", "no-authors"])
@pytest.mark.parametrize(
    "linked",
    [
        f"{LINKED_TITLE} (Harbour Saga, #2)",
        f"{LINKED_TITLE}: Book 2",
    ],
    ids=["series", "number-alone"],
)
@pytest.mark.parametrize(
    ("found", "other"),
    [
        pytest.param(f"{LINKED_TITLE} (Harbour Saga, #3)", True, id="brackets"),
        pytest.param(f"{LINKED_TITLE}: Harbour Saga, Book 3", True, id="subtitle"),
        pytest.param(f"Harbour Saga 3: {LINKED_TITLE}", True, id="in-front"),
        pytest.param(f"{LINKED_TITLE}: Book 3", True, id="number-alone"),
        pytest.param(f"{LINKED_TITLE}, Vol. III", True, id="roman"),
        pytest.param(
            f"{LINKED_TITLE}: Book Three of the Harbour Saga", True, id="word"
        ),
        pytest.param(f"{LINKED_TITLE} Book 3", True, id="no-mark"),
        pytest.param(
            f"{LINKED_TITLE} Volume Three of the Harbour Saga", True, id="no-mark-word"
        ),
        pytest.param(f"{LINKED_TITLE} (Harbour Saga, #2)", False, id="same"),
        pytest.param(f"{LINKED_TITLE} (Harbour Saga Book 02)", False, id="same-zero"),
        pytest.param(
            f"{LINKED_TITLE}: Book Two of the Harbour Saga", False, id="same-word"
        ),
        pytest.param(
            f"{LINKED_TITLE} (Harbour Saga, Book 2 of 5)", False, id="same-of-five"
        ),
    ],
)
def test_a_linked_volume_is_not_another_number_of_its_series(
    tmp_path: Path,
    linked: str,
    found: str,
    other: bool,
    names_authors: bool,
) -> None:
    """Both titles carry a label, so neither goes on from the other."""
    report = ebook_finding(
        tmp_path,
        (found, (LINKED_AUTHOR,)),
        (LINKED_AUTHOR,) if names_authors else None,
        linked_title=linked,
    )
    assert _read_as_another(report) == {(other, other)}


@pytest.mark.parametrize(
    ("other", "two_volumes"),
    [
        ("The Harbour Saga, #3", True),
        ("Harbour Saga III", True),
        ("Harbour Saga III (Unabridged)", True),
        ("A Harbour Novel, Book 3", True),
        ("Book 3", True),
        ("Harbour Saga II", False),
        ("Harbour Saga, #2.0", False),
        # The second number adds to the first and does not replace it.
        ("Harbour Saga, #2, Part 1", False),
        # One book can be in two series, or in a series inside another.
        ("Tide Cycle, #3", False),
        ("A Harbour Saga Novel, Tide Book 1", False),
        # A name that is written like a roman numeral.
        ("Harbour Saga, Liv's Story", False),
        ("Harbour Saga, Vi and the Tide", False),
    ],
)
def test_labels_of_one_series_number_two_volumes(other: str, two_volumes: bool) -> None:
    assert labels_number_two_volumes("Harbour Saga, #2", other) is two_volumes
    assert labels_number_two_volumes(other, "Harbour Saga, #2") is two_volumes


@pytest.mark.parametrize(
    "title",
    [
        pytest.param(f"Harbour Saga 3: {LINKED_TITLE}", id="label-first"),
        pytest.param(f"{LINKED_TITLE}: Harbour Saga 3", id="label-last"),
    ],
)
def test_a_label_is_read_on_either_side_of_a_colon(title: str) -> None:
    assert list(volume_labels(title)) == [("Harbour Saga 3", LINKED_TITLE)]


def test_a_files_names_without_a_role_do_not_decide_a_links_own(
    tmp_path: Path,
) -> None:
    """Neither the record the owner linked nor the file says that the person it
    names is the author, so together they do not say it either."""
    path = prep._store(tmp_path)
    prep._link(path, "ebooks", "ebook", WORK_LINK)
    report = prep._prepare_ebook(
        path,
        (
            ProviderBinding(
                "hardcover",
                True,
                lambda: _hardcover(lambda: prep._json(books_envelope(_linked_book()))),
                authority="hardcover",
            ),
        ),
        (
            LocalClaim.create(
                kind=ClaimKind.CREATOR,
                observed=LINKED_AUTHOR,
                canonical=LINKED_AUTHOR,
                excerpt=LINKED_AUTHOR,
                applicability="not_applicable",
                basis="package_metadata",
                checksum="not_applicable",
                applicability_basis="not_applicable",
                scope=ClaimScope.WORK,
            ),
        ),
    )
    (authors,) = (
        result
        for result in evaluate_report(report).results
        if result.destination is TargetDestination.AUTHORS
    )
    assert authors.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert (LINKED_AUTHOR,) in {
        alternative.value.value for alternative in authors.alternatives
    }


def _read_as_another(report: MetadataReport) -> set[tuple[bool, bool]]:
    """Whether what the file's ISBN found is another book, and strictly."""
    return {
        (
            names_another_book_than_the_link(report, provider, candidate),
            names_another_book_than_the_link(report, provider, candidate, strict=True),
        )
        for provider in report.providers
        for candidate in provider.candidates
        if any(claim.value == FILE_ISBN for claim in candidate.claims)
    }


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
    report = ebook_finding(tmp_path, (LINKED_TITLE, found), ("Lena May Marsh",))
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
            linked_edition(),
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


@pytest.mark.parametrize(
    ("linked", "found"),
    [
        (f"[Harbour Saga 02] {LINKED_TITLE}", f"[Harbour Saga 02] {LINKED_TITLE}"),
        (f"{LINKED_TITLE} (Harbour Saga, #2)", f"(Book 3) {LINKED_TITLE}"),
    ],
)
def test_a_title_that_opens_with_its_label_is_still_proposed(
    tmp_path: Path, linked: str, found: str
) -> None:
    """Taking the label off such a title leaves no title to compare."""
    report = ebook_finding(
        tmp_path, (found, (LINKED_AUTHOR,)), linked_authors=None, linked_title=linked
    )
    assert evaluate_report(report).results
