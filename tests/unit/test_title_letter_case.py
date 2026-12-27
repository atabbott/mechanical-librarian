"""Which spelling of one title is offered when sources differ in capitals (#2728)."""

from __future__ import annotations

from itertools import permutations

import pytest

from mechanical_librarian.domain.metadata_report import TargetDestination
from mechanical_librarian.domain.proposal_set import (
    ProposalAssessment,
    ProposalScope,
    ProposalValue,
    ProposalValueKind,
    _Observed,
    _title_spelling,
)
from tests.support.decision_books import (
    EBOOK_SOURCES,
    Book,
    Connection,
    Decided,
    Record,
    decide,
)


def _stated(title: str, source: str) -> _Observed:
    return _Observed(
        ProposalValue(ProposalValueKind.TEXT, title),
        (f"provider_{source}",),
        f"correlation_{source}",
        ProposalScope.WORK,
        source,
    )


@pytest.mark.parametrize(
    "titles,offered",
    (
        # Most sources, whichever way they spell it.
        (("Salt roads", "Salt Roads", "Salt Roads"), "Salt Roads"),
        (("Salt Roads", "Salt roads", "Salt roads"), "Salt roads"),
        (("Salt Roads", "salt roads", "salt roads"), "salt roads"),
        # Never all capitals while anything spells it otherwise.
        (("SALT ROADS", "Salt Roads"), "Salt Roads"),
        (("SALT ROADS", "SALT ROADS", "SALT ROADS", "Salt Roads"), "Salt Roads"),
        (("SALT ROADS", "SALT ROADS", "salt roads"), "salt roads"),
        (("SALT ROADS", "SALT ROADS"), "SALT ROADS"),
        # A one-word title in capitals may be written so: the count decides.
        (("SPQR", "SPQR", "Spqr"), "SPQR"),
        (("DUNE", "Dune", "Dune"), "Dune"),
        # A tie goes to small and capital letters together.
        (("salt roads", "Salt Roads"), "Salt Roads"),
        (("DUNE", "Dune"), "Dune"),
        # The article form is the title, however few give it (#1496).
        (("Salt Roads", "Salt Roads", "The salt roads"), "The salt roads"),
        (("THE SALT ROADS", "The Salt Roads", "Salt Roads"), "The Salt Roads"),
        # Another difference than capitals keeps today's order.
        (("Salt Road’s", "Salt Road’s", "Salt Road's"), "Salt Road's"),
        (("Straße Nach Süden", "STRASSE NACH SÜDEN"), "Straße Nach Süden"),
    ),
)
def test_a_title_is_offered_as_most_sources_spell_it(
    titles: tuple[str, ...], offered: str
) -> None:
    values = [_stated(title, str(number)) for number, title in enumerate(titles)]
    for order in permutations(values):
        assert _title_spelling(order).value == offered


def test_one_source_counts_once_however_many_records_it_gives() -> None:
    values = [
        *(_stated("Salt roads", "one") for _ in range(3)),
        _stated("Salt Roads", "two"),
        _stated("Salt Roads", "three"),
    ]
    assert _title_spelling(values).value == "Salt Roads"


def _decided(medium: str, shouters: frozenset[str]) -> Decided:
    """The issue's book, with the sources that give its title in capitals."""
    audio = medium == "audiobook"
    title = "Salt Roads [9783392705241]"
    identifiers: tuple[tuple[str, str, None], ...] = (
        (("duration", "36000.000", None), ("asin", "B000000001", None))
        if audio
        else (("isbn", "9783392705241", None),)
    )
    return decide(
        Book(
            medium,
            (("title", title), ("authors", ("Ada Example",))),
            (
                ("title", title, None),
                ("creator", "Ada Example", "author"),
                *identifiers,
            ),
            tuple(
                Connection(
                    source,
                    source,
                    (
                        Record(
                            number,
                            "SALT ROADS" if source in shouters else "Salt Roads",
                            authors=("Ada Example",),
                            narrators=("Ben Reader",) if audio else (),
                            asin="B000000001" if audio else None,
                            isbn=None if audio else "9783392705241",
                            minutes=600 if audio else None,
                        ),
                    ),
                )
                for number, source in enumerate(_SOURCES[medium], 1)
            ),
        )
    )


# Hardcover and Open Library are not asked about an audiobook without an ISBN.
_SOURCES = {"audiobook": ("audible_catalog", "audnexus"), "ebook": EBOOK_SOURCES}


@pytest.mark.parametrize("alone", [True, False], ids=["alone", "every_other"])
@pytest.mark.parametrize(
    "medium,source",
    [(medium, source) for medium, sources in _SOURCES.items() for source in sources],
)
def test_a_shouted_title_is_never_the_one_proposed_or_written(
    medium: str, source: str, alone: bool
) -> None:
    """Whichever one source shouts, and with every source but one doing so."""
    one = frozenset({source})
    decided = _decided(medium, one if alone else frozenset(_SOURCES[medium]) - one)
    (title,) = (
        result
        for result in decided.proposal.results
        if result.destination is TargetDestination.TITLE
    )
    assert [
        alternative.value.value
        for alternative in title.alternatives
        if alternative.assessment is ProposalAssessment.REPLACES_TARGET
    ] == ["Salt Roads"]
    if medium == "audiobook":
        assert decided.written()["title"] == "Salt Roads"
