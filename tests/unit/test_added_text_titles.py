"""An ebook title the sources differ over only by text around it (#3076).

Every report goes through the real title elections. All books are invented.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from mechanical_librarian.domain.main_title import added_text
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    MetadataReport,
    TargetDestination,
    TargetSeries,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.written_form import page_heading
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.proposal_evidence import _claim, _recording_with_series
from tests.support.proven_record_reports import _TITLE, _candidate, _linked

_PLAIN = "The Glass Harbour"
_SERIES = (TargetSeries("Tide Cycle", "2"),)


def _decided(current: str, *titles: str, **options: object) -> tuple[str, str | None]:
    """The title's outcome, and the title written, if one is."""
    return _outcome(isbn_title_report(current=current, titles=titles, **options))  # type: ignore[arg-type]  # reason: the builder's keywords are typed one by one.


def _outcome(report: MetadataReport) -> tuple[str, str | None]:
    result = next(
        value
        for value in evaluate_report(report).results
        if value.destination is TargetDestination.TITLE
    )
    chosen = next(
        (
            alternative.value.value
            for alternative in result.alternatives
            if alternative.alternative_id == result.selected_alternative_id
        ),
        None,
    )
    assert chosen is None or type(chosen) is str
    return result.outcome.value, chosen


_KEPT = ("keep", None)


@pytest.mark.parametrize(
    "titles",
    (
        (_PLAIN, f"{_PLAIN}: A Story of the Coast"),
        (_PLAIN, f"{_PLAIN}: A Story of the Coast", f"{_PLAIN}: A Story of the Coast"),
        (_PLAIN, f"{_PLAIN}: A Novel", f"{_PLAIN} (Tide Cycle Book 2)"),
        (f"{_PLAIN}: A Novel", f"{_PLAIN} (Tide Cycle Book 2)"),
        (_PLAIN, f"{_PLAIN} (Reissue)"),
        (_PLAIN, f"{_PLAIN}!"),
    ),
    ids=(
        "a_subtitle",
        "two_subtitles",
        "a_novel_and_a_series",
        "no_source_plain",
        "a_bracket",
        "punctuation",
    ),
)
def test_titles_that_only_add_text_keep_the_current_one(
    titles: tuple[str, ...],
) -> None:
    assert _decided(_PLAIN, *titles, target_series=_SERIES) == _KEPT


@pytest.mark.parametrize(
    "heading", ("Copyright", "Chapter One", "PROLOGUE", "Part I", "Ada Author")
)
def test_a_page_heading_or_the_authors_name_is_no_title(heading: str) -> None:
    kept = _decided(_PLAIN, _PLAIN, _PLAIN, content_title=heading)
    longer = _decided(_PLAIN, f"{_PLAIN}: A Novel", content_title=heading)

    assert (kept, longer) == (_KEPT, _KEPT)


@pytest.mark.parametrize(
    "current",
    (
        f"{_PLAIN} (Tide Cycle Book 2)",
        f"{_PLAIN} (Tide Cycle)",
        f"{_PLAIN}: Tide Cycle Book 2",
        f"{_PLAIN}: Book Two of the Tide Cycle",
        f"{_PLAIN}: A Tide Cycle Novel",
        f"{_PLAIN}: A Novel (Tide Cycle Book 2)",
        f"{_PLAIN}: The Prize-Winning Bestseller",
        f"{_PLAIN}: The Number One Sunday Times Bestseller",
        f"{_PLAIN}: The No. 1 Bestseller",
        f"{_PLAIN}: The #1 New York Times Bestseller",
        f"{_PLAIN}: Now a Major Netflix Series",
        f"{_PLAIN}: A Gripping Tide Cycle Thriller",
        f"{_PLAIN} (9780306406157)",
        f"{_PLAIN} (ISBN 9780306406157)",
        f"{_PLAIN} ISBN 9780306406157",
        f"Tide Cycle 02 - {_PLAIN}",
    ),
)
def test_text_two_sources_leave_out_is_taken_off(current: str) -> None:
    """A third source that adds other text does not hold the title back."""
    decided = _decided(
        current,
        _PLAIN,
        _PLAIN,
        f"{_PLAIN}: A Story of the Coast",
        target_series=_SERIES,
    )

    assert decided == ("propose_change", _PLAIN)


@pytest.mark.parametrize(
    "added",
    (
        "A Tide Cycle Novel",
        "A Second Tide Cycle Novel",
        "The Sunday Times Bestselling Tide Cycle Novel",
        "The Final Adventure",
        "The Glass Harbour Mystery",
        "Book 2 in the Bestselling Tide Cycle Series",
        "The Sunday Times Bestseller, Book 2",
        "The International Bestseller, Book Three",
        "The Bestselling Tide Cycle",
        "The Bestselling Iron Gate #2",
        "The Bestselling Second Book",
        "The Bestselling Finale",
    ),
)
def test_text_that_may_name_a_series_or_a_story_is_not_taken_off(added: str) -> None:
    """No series is known here, so the words before "Novel" may be one."""
    decided = _decided(
        f"{_PLAIN}: {added}", _PLAIN, _PLAIN, f"{_PLAIN}: A Story of the Coast"
    )

    assert decided == ("unresolved_choice", None)


def test_a_series_only_a_source_states_does_not_let_the_title_drop_it() -> None:
    """The title may be the only place the book itself gives its number."""
    current = f"{_PLAIN} (Tide Cycle Book 2)"
    titles = (_PLAIN, _PLAIN, f"{_PLAIN}: A Story of the Coast")
    report = isbn_title_report(current=current, titles=titles)
    first, *others = report.providers
    record = first.candidates[0]
    series = tuple(
        _claim(
            first.provider, record.identity, kind, value, scope=ClaimScope.WORK, order=9
        )
        for kind, value in (
            (ClaimKind.SERIES, "Tide Cycle"),
            (ClaimKind.SERIES_SEQUENCE, "2"),
        )
    )
    stated = MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=(
            replace(
                first, candidates=(replace(record, claims=record.claims + series),)
            ),
            *others,
        ),
    )

    assert _outcome(stated) == ("unresolved_choice", None)


def test_a_source_that_names_no_author_does_not_count_against_the_same_title() -> None:
    """Two sources name the author; the third states the same title only."""
    current = f"{_PLAIN} (Tide Cycle Book 2)"
    options = {
        "target_series": _SERIES,
        "content_title": f"{_PLAIN}: A Story of the Coast",
        "each_provider_authors": (("Ada Author",), ("Ada Author",), ()),
    }

    assert _decided(current, _PLAIN, _PLAIN, _PLAIN, **options) == (
        "propose_change",
        _PLAIN,
    )


@pytest.mark.parametrize(
    ("linked", "outcome"),
    ((f"{_TITLE}: A Novel", "keep"), (f"{_TITLE}: Another Story", "unresolved_choice")),
)
def test_the_linked_book_must_go_by_the_same_title(linked: str, outcome: str) -> None:
    report = _linked(
        _candidate("other-0", title=f"{_TITLE}: The Lost Year of a Spy"),
        found=_candidate("catalogue"),
        title=_TITLE,
        linked_title=linked,
    )

    assert _outcome(report) == (outcome, None)


def test_sources_that_name_somebody_else_settle_nothing() -> None:
    decided = _decided(
        _PLAIN,
        _PLAIN,
        f"{_PLAIN}: A Story of the Coast",
        provider_authors=("Other Person",),
    )

    assert decided == ("unresolved_choice", None)


@pytest.mark.parametrize(
    ("current", "titles", "options"),
    (
        # The book would lose a series, a number or a subtitle.
        (f"{_PLAIN} (Tide Cycle Book 2)", (_PLAIN, _PLAIN, f"{_PLAIN}: A Novel"), {}),
        (
            f"{_PLAIN} (Tide Cycle Book 3)",
            (_PLAIN, _PLAIN, f"{_PLAIN}: A Novel"),
            {"target_series": _SERIES},
        ),
        (
            f"{_PLAIN}: A Story of the Coast",
            (_PLAIN, _PLAIN, f"{_PLAIN}: A Novel"),
            {},
        ),
        (
            f"{_PLAIN} (The Bestselling Tide Cycle, Book 3)",
            (_PLAIN, _PLAIN, f"{_PLAIN}: A Novel"),
            {"target_series": _SERIES},
        ),
        # Only one source leaves the text out.
        (f"{_PLAIN}: A Novel", (_PLAIN, f"{_PLAIN}: A Story of the Coast"), {}),
        # An edition, a volume, a collection or another book.
        (
            f"{_PLAIN} (Illustrated Edition)",
            (_PLAIN, _PLAIN, f"{_PLAIN}: A Novel"),
            {},
        ),
        (_PLAIN, (_PLAIN, f"{_PLAIN}: Volume Two"), {}),
        (_PLAIN, (_PLAIN, f"{_PLAIN} (Tide Cycle Books 1-3)"), {}),
        (_PLAIN, (_PLAIN, f"{_PLAIN} (Abridged)"), {}),
        (_PLAIN, (_PLAIN, f"{_PLAIN} (Large Print)"), {}),
        (_PLAIN, (_PLAIN, f"{_PLAIN} (Edici\u00f3n espa\u00f1ola)"), {}),
        (_PLAIN, (_PLAIN, f"{_PLAIN}: The Play"), {}),
        (_PLAIN, (_PLAIN, "The Iron Gate"), {}),
        ("Tide Cycle", ("Tide Cycle", "Tide Cycle: The Salt Road"), {}),
        # No source states the current title without a subtitle.
        (_PLAIN, (f"{_PLAIN}: The Lost Year", f"{_PLAIN}: The Return"), {}),
        # A name the book's own pages give that is no heading.
        (_PLAIN, (_PLAIN, _PLAIN), {"content_title": "The Iron Gate"}),
    ),
    ids=(
        "series_not_kept",
        "another_number",
        "another_number_in_sales_text",
        "subtitle_not_kept",
        "one_source",
        "edition",
        "volume",
        "collection",
        "abridged",
        "large_print",
        "another_language",
        "stage_play",
        "another_title",
        "series_name",
        "two_subtitles",
        "another_heading",
    ),
)
def test_a_title_that_may_be_another_book_still_asks(
    current: str, titles: tuple[str, ...], options: dict[str, object]
) -> None:
    if current == "Tide Cycle":
        options = {"target_series": _SERIES}

    assert _decided(current, *titles, **options)[0] == "unresolved_choice"


def test_added_text_says_what_it_names() -> None:
    names = ("Tide Cycle",)
    series = added_text(f"{_PLAIN} (Tide Cycle Book 2)", _PLAIN, names)
    subtitle = added_text(f"{_PLAIN}: A Story of the Coast", _PLAIN, names)

    assert series is not None and series.own_words == ()
    assert series.series == (("tide cycle", frozenset({"2"})),)
    assert subtitle is not None and subtitle.own_words == ("A Story of the Coast",)
    assert added_text(_PLAIN, f"{_PLAIN}: A Novel", names) is None
    assert added_text("Glass Harbour", _PLAIN, names) is None


def test_an_accent_the_shorter_title_leaves_out_is_not_added_text() -> None:
    accented = "The Glass Harb\u00f3ur"

    assert added_text(accented, _PLAIN, ()) is None
    assert added_text(f"{accented}: A Novel", _PLAIN, ()) is None
    assert added_text(f"{_PLAIN}: A Novel", accented, ()) is not None


@pytest.mark.parametrize("current", (("Reading Order", "2"), ("Other Order", "1")))
def test_an_audiobooks_series_is_decided_as_beside_a_plain_title(
    current: tuple[str, str],
) -> None:
    """The kept title no longer holds the series its sources restate."""

    def decided(title: str) -> dict[TargetDestination, tuple[object, ...]]:
        report = _recording_with_series(title, current, second_language="en")
        return {
            result.destination: (
                result.outcome,
                tuple(value.value for value in result.alternatives),
            )
            for result in evaluate_report(report).results
        }

    assert decided("Ember Tide Protocol: Reading Order, Book 2") == decided(
        "Ember Tide Protocol"
    )


def test_a_name_that_only_holds_a_heading_word_is_a_title() -> None:
    for value in ("Chapter One Hundred", "The Introduction", "Part of the Tide", "Map"):
        assert page_heading(value) is (value == "Map")
