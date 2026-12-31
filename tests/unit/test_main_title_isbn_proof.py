"""A record of the book's own ISBN proves it by main title and author (#3075).

Each report is an ebook whose ISBN lookup returned the records given, read
through the real proposal set and rich preview. Everything here is invented.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from mechanical_librarian.domain.description_advice import _proven_descriptions
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    MetadataReport,
    ProviderCandidate,
    TargetSeries,
)
from mechanical_librarian.domain.proven_record import (
    main_title_isbn_proof,
    record_proves_book,
)
from tests.support.proposal_evidence import _claim
from tests.support.proven_record_reports import (
    _ALL_FILLED,
    _AUTHOR,
    _DESCRIPTION,
    _SERIES,
    _TITLE,
    _also_proven,
    _candidate,
    _ebook,
    _filled,
    _own_asin_audiobook,
    _preview,
    _refusals,
    _series_citations,
)

_UNPROVED = "target_work_applicability_unproved"


def _proof(report: MetadataReport, index: int = 0) -> bool:
    provider = report.providers[0]
    return main_title_isbn_proof(report, provider, provider.candidates[index])


def _authored(
    names: tuple[str, ...], identity: str = "edition-1", **claims: object
) -> ProviderCandidate:
    """The record with these authors, or with none."""
    record = _candidate("catalogue", identity, **claims)  # type: ignore[arg-type]
    creator = next(claim for claim in record.claims if claim.kind is ClaimKind.CREATOR)
    others = tuple(claim for claim in record.claims if claim is not creator)
    return replace(
        record,
        claims=(
            *others,
            *(
                _claim(
                    "catalogue",
                    identity,
                    ClaimKind.CREATOR,
                    name,
                    scope=creator.scope,
                    role="author",
                    order=100 + index,
                )
                for index, name in enumerate(names)
            ),
        ),
    )


@pytest.mark.parametrize(
    ("title", "record"),
    (
        (_TITLE, "Real Tigers: A Thriller of Failed Spies"),
        ("The Real Tigers", _TITLE),
        ("Real Tigers: A Novel of World War II", _TITLE),
        ("Real Tigers (9780306406157)", _TITLE),
    ),
    ids=("record_subtitle", "article", "roman_ending", "isbn_bracket"),
)
def test_a_record_with_the_books_main_title_and_author_fills(
    title: str, record: str
) -> None:
    report = _ebook(
        _candidate("catalogue", title=record),
        title=title,
        isbn_basis="package_metadata",
    )

    assert _filled(_preview(report)) == _ALL_FILLED


@pytest.mark.parametrize(
    ("work", "edition", "proves"),
    (
        ("Real Tigers: A Thriller of Spies", "Real Tigers: A Thriller of Spies", True),
        (_TITLE, "Real Tigers: A Thriller of Spies", True),
        ("Real Tigers: A Thriller of Spies", _TITLE, True),
        ("Real Tigers: A Novel", "Dead Lions", False),
        ("Dead Lions", "Real Tigers: A Novel", False),
        ("Real Tigers: A Novel", "Real Tigers: The Complete Collection", False),
    ),
)
def test_a_record_may_state_its_title_for_its_work_and_its_edition(
    work: str, edition: str, proves: bool
) -> None:
    """Hardcover and Open Library do; each title must be this book's."""
    record = _candidate("catalogue", title=work, edition_title=edition)
    report = _ebook(record, isbn_basis="package_metadata")

    assert _proof(report) is proves


@pytest.mark.parametrize(
    ("work", "edition", "proves"),
    (
        (_TITLE, _TITLE, True),
        ("Echte Tiger", _TITLE, True),
        (_TITLE, "Dead Lions", False),
        ("Real Tigers Omnibus", _TITLE, False),
        ("Real Tigers: The Complete Collection", _TITLE, False),
    ),
)
def test_another_source_is_read_by_the_title_of_its_edition(
    work: str, edition: str, proves: bool
) -> None:
    """A work may be titled in its first language beside this edition of it."""
    report = _ebook(
        _candidate("catalogue", title="Real Tigers: A Thriller of Spies"),
        isbn_basis="package_metadata",
    )
    both = _also_proven(
        report, _candidate("second", "ol-1", title=work, edition_title=edition)
    )
    source = next(value for value in both.providers if value.provider == "catalogue")

    assert main_title_isbn_proof(both, source, source.candidates[0]) is proves


@pytest.mark.parametrize(
    ("label", "other"),
    (
        ("Slough House Trilogy", _candidate("second", "ol-1", series=None)),
        ("Slough House", _candidate("second", "ol-1", title=f"Slough House: {_TITLE}")),
    ),
)
def test_a_series_the_books_own_title_names_is_no_dispute(
    label: str, other: ProviderCandidate
) -> None:
    """The book's label names its series, which the other source leaves out."""
    report = _ebook(
        _candidate("catalogue", title="Real Tigers: A Novel"),
        title=f"{_TITLE} ({label})",
        isbn_basis="package_metadata",
    )
    both = _also_proven(report, other)
    source = next(value for value in both.providers if value.provider == "catalogue")

    assert main_title_isbn_proof(both, source, source.candidates[0])


@pytest.mark.parametrize(
    "label",
    (
        "The Complete Collection",
        "Omnibus",
        "Box Set",
        "Two Thrillers",
        "A Study Guide",
        "Graphic Novel",
    ),
)
def test_a_series_in_front_does_not_hide_another_kind_of_book(label: str) -> None:
    book = f"Slough House: {_TITLE}"
    report = _ebook(
        _candidate("catalogue", title=f"{book}: A Thriller"),
        title=book,
        isbn_basis="package_metadata",
    )
    for stated, proves in ((_TITLE, True), (f"{_TITLE} ({label})", False)):
        other = _candidate("second", "ol-1", title=stated)
        both = _also_proven(report, other)
        source = next(value for value in both.providers if value.provider != "second")
        assert main_title_isbn_proof(both, source, source.candidates[0]) is proves


def test_a_record_proven_only_by_its_main_title_never_displaces_another() -> None:
    """Hardcover's text comes first, but not from a record only this proves."""
    loose = _candidate(
        "catalogue",
        title="Real Tigers: A Thriller of Spies",
        description="A short note on the same book, with little to say of its story.",
    )
    alone = _ebook(loose, isbn_basis="package_metadata")
    plain = _candidate("second", "ol-1")
    both = _also_proven(alone, plain)

    assert _filled(_preview(alone)) == _ALL_FILLED
    fields = _preview(both)
    assert _filled(fields) == _ALL_FILLED
    assert fields["description_fill"][2] == _DESCRIPTION
    assert _proven_descriptions(both) == (_DESCRIPTION,)
    assert len(_proven_descriptions(alone)) == 1


def test_a_series_in_the_records_title_leaves_only_the_series_asking() -> None:
    """The title and series combination check asks, as it did before #3075."""
    report = _ebook(_candidate("catalogue", title="Real Tigers (Slough House Book 3)"))

    fields = _preview(report)
    assert _filled(fields) == {**_ALL_FILLED, "series": "abstain"}
    assert fields["series"][1] == "series_conflicting_membership"


@pytest.mark.parametrize("basis", ("package_metadata", "opening_matter"))
def test_a_printed_isbn_may_be_a_later_books(basis: str) -> None:
    """A page can print the ISBN of "Real Tigers: The Lost Year" in an advert."""
    report = _ebook(
        _candidate("catalogue", title="Real Tigers: The Lost Year"), isbn_basis=basis
    )
    kept = _ebook(
        _candidate("catalogue", title="Real Tigers: The Lost Year"),
        subtitle="The Lost Year",
        isbn_basis=basis,
    )

    assert _proof(report) is (basis == "package_metadata")
    assert _proof(kept)


@pytest.mark.parametrize(
    ("title", "record", "author"),
    (
        (_TITLE, "Dead Lions", _AUTHOR),
        (_TITLE, _TITLE, "Other Author"),
        (_TITLE, "Real Tigers: The Complete Collection", _AUTHOR),
        ("Real Tigers: Volume One", _TITLE, _AUTHOR),
        (_TITLE, "Real Tigers: A Study Guide", _AUTHOR),
        (_TITLE, "Real Tigers: The Graphic Novel", _AUTHOR),
    ),
    ids=(
        "another_title",
        "another_author",
        "collection",
        "volume",
        "study_guide",
        "graphic_novel",
    ),
)
def test_another_book_of_the_same_isbn_still_asks(
    title: str, record: str, author: str
) -> None:
    report = _ebook(
        _candidate("catalogue", title=record, author=author),
        title=title,
        isbn_basis="package_metadata",
    )

    assert not _proof(report)
    assert all(value[0] == "abstain" for value in _preview(report).values())


@pytest.mark.parametrize(
    ("known", "stated", "fills"),
    (("en", "en", True), (None, "en", False), ("en", None, False), ("en", "fr", False)),
    ids=("same_language", "unknown_book", "unknown_record", "another_language"),
)
def test_a_credited_translator_refuses_only_another_language(
    known: str | None, stated: str | None, fills: bool
) -> None:
    report = _ebook(
        _candidate("catalogue", role="translator", language=stated), language=known
    )

    assert _proof(report) is fills
    if fills:
        assert _filled(_preview(report)) == _ALL_FILLED
    else:
        assert _refusals(_preview(report), "source_translation_or_adaptation")


def test_an_adapter_or_an_abridger_still_refuses() -> None:
    for role in ("adapter", "abridger"):
        assert not _proof(
            _ebook(_candidate("catalogue", role=role, language="en"), language="en")
        )


def test_a_record_titled_as_the_series_is_not_the_volume() -> None:
    record = _candidate("catalogue", title="Slough House")

    assert not _proof(_ebook(record, title="Slough House: Real Tigers"))


@pytest.mark.parametrize(
    ("names", "authors", "fills"),
    (
        ((), (_AUTHOR,), True),
        ((_AUTHOR, "Other Editor"), (_AUTHOR,), True),
        ((_AUTHOR,), (_AUTHOR, "Second Writer"), True),
        (("M. Herron",), (_AUTHOR,), True),
        (("J. Herron",), (_AUTHOR,), False),
        (("Other Author",), (_AUTHOR,), False),
        (("Other Author", "Other Editor"), (_AUTHOR,), False),
    ),
    ids=(
        "none",
        "one_more",
        "one_fewer",
        "an_initial",
        "another_initial",
        "somebody_else",
        "two_others",
    ),
)
def test_missing_or_added_authors_need_a_second_record_that_names_them(
    names: tuple[str, ...], authors: tuple[str, ...], fills: bool
) -> None:
    record = _authored(names)
    witness = _authored(authors, "edition-2")

    assert not _proof(_ebook(record, authors=authors))
    assert _proof(_ebook(record, authors=authors, same_isbn=(witness,))) is fills


def test_a_second_record_no_isbn_lookup_returned_names_nobody() -> None:
    record = _authored(())
    report = _ebook(record, _candidate("other-0"))
    catalogue = next(
        provider for provider in report.providers if provider.provider == "catalogue"
    )

    assert not main_title_isbn_proof(report, catalogue, catalogue.candidates[0])


@pytest.mark.parametrize(
    ("work", "claims", "proves"),
    (
        ("unresolved", {"title": "Real Tigers: A Novel"}, True),
        ("unresolved", {"title": "Dead Lions"}, False),
        ("unresolved", {"author": "Other Author"}, False),
        ("unresolved", {"isbn": False}, False),
        ("work-2", {"title": "Real Tigers: A Novel"}, False),
    ),
    ids=("same_title", "other_title", "other_author", "no_isbn", "other_work"),
)
def test_every_record_the_lookup_returned_is_of_the_same_work(
    work: str, claims: dict[str, object], proves: bool
) -> None:
    other = replace(
        _candidate("catalogue", "edition-2", **claims),  # type: ignore[arg-type]
        work_identity=work,
    )
    report = _ebook(
        _candidate("catalogue", title="Real Tigers: A Thriller of Spies"),
        same_isbn=(other,),
        isbn_basis="package_metadata",
    )

    assert _proof(report) is proves


@pytest.mark.parametrize(
    ("claims", "proves"),
    (
        ({"title": "Dead Lions", "author": "Other Author"}, False),
        ({"title": "Dead Lions"}, False),
        ({"author": "Other Author"}, False),
        ({"title": "Slough House: Real Tigers"}, True),
        ({"title": "Real Tigers: The Complete Collection"}, False),
        ({"title": "Real Tigers 2"}, False),
        ({"title": "Real Tigers Returns"}, False),
        ({"title": "Real Tigers Omnibus"}, False),
        ({"title": "Real Tigers and Other Stories"}, False),
        ({"title": "Tigers"}, False),
        ({"title": "Dead Lions: Real Tigers"}, False),
        ({"title": "Real Tigers: A Novel"}, True),
        ({}, True),
    ),
)
def test_another_sources_record_of_the_isbn_may_not_name_another_book(
    claims: dict[str, object], proves: bool
) -> None:
    report = _ebook(
        _candidate("catalogue", title="Real Tigers: A Thriller of Spies"),
        isbn_basis="package_metadata",
    )
    other = _candidate("second", "ol-1", **claims)  # type: ignore[arg-type]
    both = _also_proven(report, other)
    source = next(value for value in both.providers if value.provider == "catalogue")

    assert _proof(report)
    assert main_title_isbn_proof(both, source, source.candidates[0]) is proves


def test_a_record_no_isbn_lookup_returned_proves_nothing() -> None:
    report = _ebook(None, _candidate("other-0", title="Real Tigers: A Novel"))

    assert not _proof(report)
    assert _refusals(_preview(report), _UNPROVED)


def test_an_audiobooks_own_asin_record_keeps_its_own_rules() -> None:
    report = _own_asin_audiobook(record_title="Ember Tide Protocol: A Novel")

    assert not _proof(report)


def test_the_proof_is_never_strict_and_reads_a_series_more_closely() -> None:
    """A list of several series keeps the strict proof (#987)."""
    report = _ebook(_candidate("catalogue"), title="Real Tigers (Other Series Book 1)")
    provider = report.providers[0]
    record = provider.candidates[0]

    assert record_proves_book(report, provider, record)
    assert record_proves_book(report, provider, record, field="genres")
    assert not record_proves_book(report, provider, record, field="series")
    assert not record_proves_book(report, provider, record, strict=True)
    assert TargetSeries(*_SERIES).name == "Slough House"


@pytest.mark.parametrize("option", ("source_order", "primary_narrative"))
def test_a_series_that_filled_before_cites_only_the_records_it_did(option: str) -> None:
    strict = _ebook(_candidate("catalogue"), isbn_basis="package_metadata")
    loose = _candidate("second", "ol-1", title="Real Tigers: A Thriller of Spies")

    before = _series_citations(strict, option)
    assert before
    assert _series_citations(_also_proven(strict, loose), option) == before
    alone = _ebook(
        _candidate("catalogue", title="Real Tigers: A Thriller of Spies"),
        isbn_basis="package_metadata",
    )
    assert _series_citations(alone, option)
