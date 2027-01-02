"""A title gives up a series label only when the library holds the series, and a
title Automatic wrote does not ask again (#3086 to #3088, #3097 to #3099).

Every report goes through the real elections, decision and policy. All books are
invented.
"""

from __future__ import annotations

import pytest

from mechanical_librarian.domain.metadata_report import MetadataReport, TargetSeries
from tests.support.title_and_series import (
    Decided,
    Series,
    audiobook,
    decided,
    ebook,
    read_again,
)

_TIDE: Series = ("Tide Cycle", "2")
_COAST: Series = ("Coast Tales", "5")
_KEPT = "keep_current"


def _title(report: MetadataReport) -> Decided:
    return decided(report)["title"]


def _waits(report: MetadataReport, reason: str = "title_drops_series") -> bool:
    title = _title(report)
    return (title.disposition, title.reason) == ("abstention", reason)


def _labelled(medium: str, held: Series | None = None) -> MetadataReport:
    current, title = "Low Water (Tide Cycle Book 2)", "Low Water"
    if medium == "audiobook":
        return audiobook(current, title, series=("Tide Cycle", "2"), held=held)
    return ebook(
        current,
        title,
        title,
        series=((_TIDE,), (_TIDE,)),
        held=() if held is None else (held,),
    )


@pytest.mark.parametrize("medium", ("ebook", "audiobook"))
def test_a_title_waits_for_the_series_the_same_read_fills(medium: str) -> None:
    """#3087: the series is its own write, and may be refused."""
    report = _labelled(medium)
    first = decided(report)
    assert first["series"].writes
    assert _waits(report)

    written = read_again(report, series=(TargetSeries(*_TIDE),))
    title = _title(written)
    assert (title.disposition, title.value) == ("candidate", "Low Water")
    assert _title(read_again(written, title="Low Water")).disposition == _KEPT


@pytest.mark.parametrize("medium", ("ebook", "audiobook"))
@pytest.mark.parametrize(
    ("held", "waits"),
    (
        (("Tide Cycle", None), True),
        (("Tide Cycle", "3"), True),
        (("Coast Tales", "2"), True),
        (("Cycle", "2"), True),
        (("The Tide Cycle", "2"), False),
        (("Tide Cycle", "2.0"), False),
    ),
    ids=(
        "no_number",
        "another_number",
        "another_series",
        "part_of_the_name",
        "article",
        "same_number",
    ),
)
def test_the_held_series_must_say_what_the_label_says(
    medium: str, held: Series, waits: bool
) -> None:
    assert _waits(_labelled(medium, held)) is waits


@pytest.mark.parametrize(
    ("current", "name", "number"),
    (
        ("The Tide Cycle", "The Tide Cycle", None),
        ("Low Water: Tide Cycle Book Three: 3/3", "The Tide Cycle Saga", "3"),
        ("Tide Cycle Book Three: Low Water", "The Tide Cycle Saga", "3"),
    ),
    ids=("only_the_series", "number_in_words", "label_first"),
)
def test_a_label_the_comparison_missed_is_a_label(
    current: str, name: str, number: str | None
) -> None:
    """#3086: the whole old title, a number in words, and a series whose closing
    word the title leaves out."""
    series = (((name, number or "3"),), ((name, number or "3"),))
    report = ebook(current, "Low Water", "Low Water", series=series)
    assert _waits(report)
    held = (TargetSeries(name, number or "3"),)
    assert _title(read_again(report, series=held)).writes


@pytest.mark.parametrize("medium", ("ebook", "audiobook"))
@pytest.mark.parametrize("current", ("03 Ember", "03 - Ember", "3. Ember", "#3 Ember"))
def test_a_leading_volume_number_is_a_label(medium: str, current: str) -> None:
    """#3098: the number may be the only place that says the volume."""

    def book(held: Series | None) -> MetadataReport:
        if medium == "audiobook":
            return audiobook(current, "Ember", series=("Tide Cycle", "3"), held=held)
        return ebook(current, "Ember", "Ember", held=() if held is None else (held,))

    assert _waits(book(None))
    assert _waits(book(("Tide Cycle", None)))
    assert _title(book(("Tide Cycle", "3"))).writes


@pytest.mark.parametrize(
    ("current", "stated"),
    (
        ("12 Lanterns: A Novel", "12 Lanterns"),
        ("(Un)Spoken: A Novel", "(Un)Spoken"),
        ("[Redacted] (Unabridged)", "[Redacted]"),
        ("Salt & Stone: A Gripping Tale", "Salt & Stone"),
    ),
)
def test_text_that_is_no_label_is_still_taken_off(current: str, stated: str) -> None:
    title = _title(ebook(current, stated, stated))
    assert (title.disposition, title.value) == ("candidate", stated)


@pytest.mark.parametrize(
    "added",
    ("Omnibus", "Box Set", "Books 1 and 2", "Full Cast"),
)
def test_a_title_keeps_the_words_that_leave_the_series_to_the_owner(added: str) -> None:
    """#3097: without them the next read would fill the series."""
    report = ebook(
        f"Glass Harbour ({added})",
        "Glass Harbour",
        "Glass Harbour",
        series=((_TIDE, _COAST),),
    )
    first = decided(report)
    assert not first["series"].writes
    assert first["title"].disposition == "abstention"
    assert first["title"].reason in {"title_drops_edition", "title_drops_series"}


def test_an_edition_word_goes_once_the_series_is_settled() -> None:
    report = ebook(
        "Glass Harbour (Full Cast)",
        "Glass Harbour",
        "Glass Harbour",
        series=((_TIDE, _COAST),),
        held=(_TIDE, _COAST),
    )
    assert _title(report).writes
    # No source gives a series, so nothing could fill it.
    assert _title(
        ebook("Glass Harbour (Full Cast)", "Glass Harbour", "Glass Harbour")
    ).writes


def test_a_shortened_title_never_lets_in_a_number_it_contradicted() -> None:
    """#3097, part A: the title says Book 3 and the sources say 2."""
    report = ebook(
        "Glass Harbour (Tide Cycle Book 3)",
        "Glass Harbour",
        "Glass Harbour",
        series=((_TIDE,), (_TIDE,)),
    )
    first = decided(report)
    assert _waits(report)
    assert not first["series"].writes


@pytest.mark.parametrize("label", ("Tide Cycle Book 3", "Tide Cycle #3"))
def test_a_source_title_with_another_number_leaves_a_series_list_asking(
    label: str,
) -> None:
    """#3097, part C: the source that says 3 lists no series."""
    listed = ((_TIDE, _COAST),)
    agreed = ebook("Glass Harbour", "Glass Harbour", "Glass Harbour", series=listed)
    assert decided(agreed)["series"].writes
    numbered = ebook(
        "Glass Harbour", "Glass Harbour", f"Glass Harbour ({label})", series=listed
    )
    series = decided(numbered)["series"]
    assert (series.writes, series.reason) == (False, "series_conflicting_membership")


@pytest.mark.parametrize("opening", ("(Un)Spoken", "[Redacted]", "[Redacted] Names"))
def test_a_title_that_opens_with_a_bracket_is_read(opening: str) -> None:
    """A source with a list of several series once stopped such a book."""
    report = ebook(opening, opening, opening, series=((_TIDE, _COAST),))
    assert decided(report)["series"].writes


@pytest.mark.parametrize(
    "titles",
    (
        ("Tide Cycle", "Tide Cycle", "Tide Cycle"),
        ("Tide Cycle", "Tide Cycle", "Tide Cycle: Low Water"),
        (
            "Tide Cycle and the Glass Harbour",
            "Tide Cycle and the Glass Harbour",
            "Tide Cycle: Tide Cycle and the Glass Harbour",
        ),
    ),
    ids=("the_series_name", "a_source_labels_it", "the_series_inside"),
)
def test_filling_the_series_never_unsettles_a_kept_title(
    titles: tuple[str, ...],
) -> None:
    """#3088: nothing about the title changed but the series beside it, which
    the sources number differently."""
    numbers = ("2", "3", "2")
    report = ebook(
        titles[0],
        *titles,
        series=tuple((("Tide Cycle", number),) for number in numbers),
    )
    assert _title(report).disposition == _KEPT
    held = read_again(report, series=(TargetSeries(*_TIDE),))
    assert _title(held).disposition == _KEPT


def test_a_series_no_source_gives_still_leaves_the_title_asking() -> None:
    """The held series did not come from these sources, which number the book
    differently, so the question is the only sign of it."""
    titles = ("Tide Cycle", "Tide Cycle", "Tide Cycle: Low Water")
    report = ebook(
        "Tide Cycle",
        *titles,
        series=((("Tide Cycle", "3"),),) * 3,
        held=(("Tide Cycle", "2"),),
    )
    assert _title(report).disposition != _KEPT


def test_a_title_written_beside_longer_source_titles_does_not_ask_again() -> None:
    """#3099, where a source adds only a series the library holds."""
    report = ebook(
        "Low Water (Tide Cycle Book 2)",
        "Low Water",
        "Low Water",
        "Low Water (Tide Cycle #2)",
        held=(_TIDE,),
    )
    assert _title(report).value == "Low Water"
    assert _title(read_again(report, title="Low Water")).disposition == _KEPT


@pytest.mark.parametrize(
    "titles",
    (
        ("Low Water",),
        ("Low Water", "Low Water"),
        ("Low Water", "Low Water", "Low Water"),
    ),
    ids=("one_source", "two_sources", "three_sources"),
)
def test_a_title_just_written_does_not_ask_again(titles: tuple[str, ...]) -> None:
    """#3099: only the file still gives the title that was replaced."""
    report = ebook("Low Water: A Gripping Tale", *titles)
    first = _title(report)
    assert (first.disposition, first.value) == ("candidate", "Low Water")
    assert _title(read_again(report, title="Low Water")).disposition == _KEPT


@pytest.mark.parametrize(
    ("file_title", "titles"),
    (
        ("Low Water: A Gripping Tale", ("Low Water", "High Water")),
        ("High Water", ("Low Water",)),
        ("High Water", ("Low Water", "Low Water", "Low Water")),
        ("Low Water 2", ("Low Water",)),
        ("Low Water Two", ("Low Water",)),
        ("Low Water: Deluxe Edition", ("Low Water",)),
        ("Low Water (Omnibus)", ("Low Water",)),
        ("Low Water (Box Set)", ("Low Water",)),
        ("Low Water (Box Set)", ("Low Water", "Low Water")),
        ("The Low Water Trilogy", ("Low Water",)),
        ("Low Water (Full Cast)", ("Low Water",)),
        ("Low Water (Dramatized)", ("Low Water", "Low Water")),
        ("Low Water (Tide Cycle Book 2)", ("Low Water",)),
        ("Low Water (Tide Cycle Book 3)", ("Low Water", "Low Water")),
        ("High Water", ("Low Water", "Low Water", "High Water")),
        ("Low Water: A Novel", ("Low Water", "Low Water", "High Water")),
    ),
    ids=(
        "another_source_title",
        "another_file_title",
        "another_file_title_three_sources",
        "volume_number",
        "volume_in_words",
        "edition",
        "omnibus",
        "box_set",
        "box_set_two_sources",
        "trilogy",
        "full_cast",
        "dramatized_two_sources",
        "series_not_held",
        "series_not_held_two_sources",
        "the_file_and_a_source_agree",
        "one_source_of_three",
    ),
)
def test_a_title_still_asks_when_a_source_or_the_file_gives_another(
    file_title: str, titles: tuple[str, ...]
) -> None:
    report = read_again(ebook(file_title, *titles), title="Low Water")
    assert _title(report).disposition != _KEPT
