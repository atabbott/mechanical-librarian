"""An edition titled as another book does not prove the book (#3084).

Each report is an ebook whose own ISBN found the records given, read through
the real proposal set and rich preview. Everything here is invented.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from mechanical_librarian.domain.description_advice import (
    DescriptionAdviceInput,
    DescriptionPreferences,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    MetadataReport,
)
from mechanical_librarian.domain.proposal_set import (
    provider_candidate_level_admission,
    provider_candidate_represents_target_work,
)
from mechanical_librarian.domain.proven_record import record_proves_book
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.owner_links import LINKED_AUTHOR, LINKED_TITLE
from tests.support.proposal_evidence import _claim
from tests.support.proven_record_reports import (
    _ALL_FILLED,
    _also_proven,
    _candidate,
    _ebook,
    _filled,
    _linked,
    _preview,
    _refusals,
    _with_series,
)

_BOOK = "The Glass Harbour"
_OTHER = "The Iron Gate"
_SERIES = ("Tide Cycle", "2")
_UNPROVED = "target_work_applicability_unproved"
_EITHER_EDITION = pytest.mark.parametrize(
    ("edition", "admitted"), ((_BOOK, True), (_OTHER, False))
)


def _report(
    work: str = _BOOK,
    edition: str | None = _BOOK,
    *,
    title: str = _BOOK,
    subtitle: str | None = None,
    series: tuple[str, str | None] | None = _SERIES,
) -> MetadataReport:
    return _ebook(
        _candidate("catalogue", title=work, edition_title=edition, series=series),
        title=title,
        subtitle=subtitle,
        isbn_basis="package_metadata",
    )


def _proves(report: MetadataReport) -> bool:
    provider = report.providers[0]
    return record_proves_book(report, provider, provider.candidates[0])


def test_an_edition_titled_as_another_book_fills_nothing() -> None:
    assert _refusals(_preview(_report(edition=_OTHER)), _UNPROVED)


@pytest.mark.parametrize(
    ("work", "edition"),
    (
        (_BOOK, None),
        (_BOOK, _BOOK),
        ("Der gl\u00e4serne Hafen", _BOOK),
        (_BOOK, "The Glass Harbour: A Novel of the Sea"),
        (_BOOK, "The Glass Harbour: Stories"),
        (_BOOK, "Glass Harbour"),
        (_BOOK, "The Glass Harbour (Tide Cycle, Book 2)"),
        (_BOOK, "Tide Cycle: The Glass Harbour"),
        (_BOOK, "The Tide Cycle"),
    ),
    ids=(
        "no_edition_title",
        "same",
        "first_language",
        "subtitle",
        "generic_subtitle",
        "article",
        "series_after",
        "series_before",
        "series_alone",
    ),
)
def test_an_edition_titled_as_this_book_still_fills(
    work: str, edition: str | None
) -> None:
    assert _filled(_preview(_report(work, edition))) == _ALL_FILLED


@pytest.mark.parametrize(
    "edition",
    (
        "Glass Harbour, The",
        "Glass Harbour, The: A Novel",
        "Tide Cycle, Book 2: The Glass Harbour",
        "Tide Cycle #2: The Glass Harbour",
        "Tide Cycle 2 - The Glass Harbour",
        "Tide Cycle - The Glass Harbour",
        "The Glass Harbour - A Novel",
        "The Glass Harbour - Tide Cycle 2",
        "The Glass Harbour, Revised Edition",
        "The Glass Harbour: The Tide Cycle Trilogy",
        "The Glass Harbour: A Practical Cookbook",
        "The Glass Harbour: A Visual Guide",
        "The Glass Harbour: Collected Poems",
        "The Glass Harbour: The Complete Manual",
        "The Glass Harbour: Stories from the Coast",
        "The Glass Harbour: The Saltwater Collection",
        "The Glass Harbour; A Novel",
        "The Glass Harbour / A Thriller",
        "The Glass Harbour (Book 2)",
        "Book 2: The Glass Harbour",
    ),
)
def test_other_ways_to_write_this_title_are_no_other_title(edition: str) -> None:
    assert _proves(_report(edition=edition))


@pytest.mark.parametrize(
    ("edition", "proves"),
    (
        ("Tide Cycle, Volume 2", True),
        ("Tide Cycle 2", True),
        ("Tide Cycle, Vol. 02", True),
        ("Tide Cycle, Book Two", True),
        ("Tide Cycle, No. 2", True),
        ("Tide Cycle, Volume II", True),
        ("Tide Cycle II", True),
        ("Tide Cycle, Vol. 3", False),
        ("Tide Cycle, Volume III", False),
        ("Tide Cycle Omnibus, Vol. 2", False),
        ("Tide Cycle, Vol. 2 (Omnibus)", False),
        ("Tide Cycle Box Set 2", False),
        ("Tide Cycle Collection, Vol. 2", False),
        ("Tide Cycle Part 2", False),
    ),
)
def test_a_volume_number_is_read_however_it_is_written(
    edition: str, proves: bool
) -> None:
    title = "Tide Cycle, Vol. 2"

    assert _proves(_report(title, edition, title=title)) is proves


@pytest.mark.parametrize(
    ("title", "edition"),
    (("First Light", "One Light"), ("Seven", "The Seventh"), ("No One", "One")),
)
def test_a_word_that_is_no_volume_number_is_compared_as_it_is(
    title: str, edition: str
) -> None:
    assert not _proves(_report(title, edition, title=title))


def test_numbers_given_in_words_are_compared_in_their_places_too() -> None:
    title = "Tide Cycle: Year Two, Vol. 3"

    assert not _proves(_report(title, "Tide Cycle: Year Three, Vol. 2", title=title))


@pytest.mark.parametrize("mark", ("", ":"))
def test_two_numbers_are_compared_in_their_places(mark: str) -> None:
    title = f"Tide Cycle{mark} Year 1, Vol. 2"

    assert _proves(_report(title, "Tide Cycle, Year 1, Volume 2", title=title))
    assert not _proves(_report(title, f"Tide Cycle{mark} Year 2, Vol. 1", title=title))


@pytest.mark.parametrize(
    "edition",
    (
        "The Glass Harbour Omnibus",
        "The Glass Harbour: The Complete Collection",
        "The Glass Harbour: The Complete Tide Cycle",
        "The Glass Harbour (Tide Cycle, Book 3)",
        "The Glass Harbour: A Study Guide",
        "The Glass Harbour: The Collected Works",
        "The Glass Harbour: Three Book Collection",
        "The Glass Harbour: The Three-Book Collection",
        "The Glass Harbour: 3 Book Collection",
        "The Glass Harbour: The Novel Collection",
        "The Glass Harbour: The Official Guide",
        "The Glass Harbour / The Iron Gate",
        "The Glass Harbour; The Iron Gate",
        "The Glass Harbour: The Making of the Film",
        "The Glass Harbour (Book 3)",
        "Book 3: The Glass Harbour",
        "The Glass Harbour: The Graphic Novel",
        "The Glass Harbour: Books 1-3",
        "Tide Cycle, Book 3: The Glass Harbour",
        "Tide Cycle: The Iron Gate",
        "Tide Cycle - The Iron Gate",
        "The Tide Cycle Trilogy",
        "Tide Cycle Novels",
        "Glass",
    ),
)
def test_text_that_names_another_book_still_speaks_against_it(edition: str) -> None:
    assert not _proves(_report(edition=edition))


def test_any_edition_title_of_this_book_is_enough() -> None:
    """A source may keep an edition's other titles beside its own."""
    record = _candidate("catalogue", title=_BOOK, edition_title=_OTHER)
    also = _claim(
        "catalogue",
        record.identity,
        ClaimKind.TITLE,
        _BOOK,
        scope=ClaimScope.EDITION,
        order=34,
    )
    both = replace(record, claims=(*record.claims, also))

    assert _proves(_ebook(both, title=_BOOK, isbn_basis="package_metadata"))


def test_a_year_in_front_is_the_title_and_no_volume_number() -> None:
    assert not _proves(_report("1984: A Novel", "2010: A Novel", title="1984: A Novel"))


@pytest.mark.parametrize(
    ("title", "record"),
    (
        ("Tide Cycle 2 - 24 Hours", "24 Hours (Tide Cycle, Book 2)"),
        ("24 Hours (Tide Cycle 2) (2020)", "24 Hours (2020) (Tide Cycle 2)"),
    ),
)
def test_a_label_moved_beside_a_title_with_a_number_is_no_swap(
    title: str, record: str
) -> None:
    assert _proves(_report(record, None, title=title))


def test_punctuation_lost_from_the_works_title_names_no_other_book() -> None:
    long = "The Glass Harbour: A Winter Story"

    assert _proves(_report(long, "Glass Harbour A Winter Story", title=long))


def test_the_looser_isbn_proof_does_not_read_past_the_edition() -> None:
    """The library's title carries a label the work's does not (#2900)."""
    title = "The Glass Harbour (Tide Cycle Book 2)"

    assert _proves(_report(title=title))
    assert not _proves(_report(edition=_OTHER, title=title))


def test_one_such_record_spoils_the_lookup_that_returned_it() -> None:
    report = _ebook(
        _candidate("catalogue", title=_BOOK, edition_title=_BOOK),
        title=_BOOK,
        same_isbn=(
            _candidate("catalogue", "edition-2", title=_BOOK, edition_title=_OTHER),
        ),
        isbn_basis="package_metadata",
    )

    assert _refusals(_preview(report), _UNPROVED)


def test_another_sources_record_still_proves_the_book() -> None:
    report = _also_proven(
        _report(edition=_OTHER),
        _candidate("second", "ol-1", title=_BOOK, series=_SERIES),
    )

    assert _filled(_preview(report)) == _ALL_FILLED


@_EITHER_EDITION
@pytest.mark.parametrize("level", tuple(WorkIdentityLevel))
def test_no_wider_book_matching_level_reads_past_the_edition(
    level: WorkIdentityLevel, edition: str, admitted: bool
) -> None:
    report = _report(edition=edition)
    provider = report.providers[0]
    record = provider_candidate_level_admission(
        report, provider, provider.candidates[0], level
    )

    if level is WorkIdentityLevel.IDENTIFIER:
        assert record is None
    else:
        assert record is not None
        assert (record.admission is not None) is admitted
    assert (
        provider_candidate_represents_target_work(
            report, provider, provider.candidates[0]
        )
        is admitted
    )


@_EITHER_EDITION
@pytest.mark.parametrize("author", ("Mick Herron", "MICK HERRON"))
@pytest.mark.parametrize(
    "level",
    (WorkIdentityLevel.TITLE_AND_CREATOR_EXACT, WorkIdentityLevel.TITLE_AND_CREATOR),
)
def test_an_author_named_twice_does_not_hide_the_edition(
    level: WorkIdentityLevel, author: str, edition: str, admitted: bool
) -> None:
    report = _ebook(
        _candidate("catalogue", title=_BOOK, edition_title=edition),
        title=_BOOK,
        authors=("Mick Herron", author),
        isbn_basis="package_metadata",
    )
    provider = report.providers[0]
    record = provider_candidate_level_admission(
        report, provider, provider.candidates[0], level
    )

    assert record is not None
    assert (record.admission is not None) is admitted


@pytest.mark.parametrize(
    ("edition", "outcome"),
    (
        (_BOOK, "projected"),
        ("The Glass Harbour Omnibus", "abstain"),
        ("Tide Cycle: Books 1-2", "abstain"),
    ),
)
def test_an_edition_of_several_books_still_stops_a_series_list(
    edition: str, outcome: str
) -> None:
    """It proves nothing, and still says the book may be several (ADR-0119)."""
    several = _with_series(
        _candidate("second", "ol-1", title=_BOOK),
        ("Tide Cycle", "2"),
        ("Salt World", "5"),
    )
    report = _also_proven(_report(edition=edition, series=None), several)

    assert _preview(report)["series"][0] == outcome


@pytest.mark.parametrize(
    ("edition", "read"),
    ((_BOOK, {"First.", "Second."}), (_OTHER, {"Second."})),
    ids=("this_book", "another_book"),
)
def test_the_adviser_reads_no_description_of_another_book(
    edition: str, read: set[str]
) -> None:
    """Also where the book has a description and the adviser compares it."""
    report = _also_proven(
        _ebook(
            _candidate(
                "catalogue",
                title=_BOOK,
                edition_title=edition,
                description="First.",
            ),
            title=_BOOK,
            description="The library's own text.",
            isbn_basis="package_metadata",
        ),
        _candidate("second", "ol-1", title=_BOOK, description="Second."),
    )
    advice = DescriptionAdviceInput.from_report(report, DescriptionPreferences())

    assert set(advice.descriptions) == read


def test_the_edition_the_owner_linked_is_the_book_whatever_its_title() -> None:
    linked = _linked(
        linked_isbn="9780140328721",
        copy=_candidate(
            "linked-copy",
            title=LINKED_TITLE,
            author=LINKED_AUTHOR,
            edition_title=_OTHER,
        ),
    )
    provider = next(
        value for value in linked.providers if value.provider == "linked-copy"
    )

    assert record_proves_book(linked, provider, provider.candidates[0])
