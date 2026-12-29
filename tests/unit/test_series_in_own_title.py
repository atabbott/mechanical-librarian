"""A series whose name is part of the book's own title may fill its field (#3000)."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.domain import proposal_set
from mechanical_librarian.domain.dropped_volume import series_name_in_own_title
from mechanical_librarian.domain.metadata_report import TargetDestination, TargetSeries
from mechanical_librarian.domain.proposal_set import ProposalOutcome, evaluate_report
from mechanical_librarian.domain.rich_metadata_preview import (
    _title_holds_the_one_series,
)
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
from tests.support.audiobook_reports import publish_audiobook_preview
from tests.support.same_name_series import same_name_series_report
from tests.unit.test_bibliographic_bundles import _bibliographic_report
from tests.unit.test_bibliographic_bundles import _source as _bibliographic_source

_TITLE = "Tide Cycle and the Glass Harbour"


_PART_OF_THE_TITLE = (
    (_TITLE, "Tide Cycle"),
    ("Harbour 2033", "Harbour"),
    ("Harbour's End", "Harbour"),
    ("The Harbour Mystery", "Harbour"),
    ("Return to the Tide-Cycle", "Tide Cycle"),
    ("Tide Cycle Rising: A Novel", "The Tide Cycle"),
    ("Dr. Tide Cycle Returns", "Tide Cycle"),
    ("Mrs. Harbour Returns", "Harbour"),
    ("The Complete Guide to Tide Cycle", "Tide Cycle"),
    # A series named after its first book, but for the article.
    ("The Tidewalker", "Tidewalker"),
    ("Tidewalker", "The Tidewalker"),
)


@pytest.mark.parametrize(
    ("title", "name"),
    _PART_OF_THE_TITLE,
    ids=tuple(f"part_{number}" for number in range(len(_PART_OF_THE_TITLE))),
)
def test_a_name_inside_the_books_own_title_is_part_of_it(title, name) -> None:
    assert series_name_in_own_title(title, name)


_NOT_PART_OF_THE_TITLE = (
    ("Tide Cycle", "Tide Cycle"),
    ("The Tide Cycle Trilogy", "Tide Cycle"),
    ("The Glass Harbour (Tide Cycle)", "Tide Cycle"),
    ("(Tide Cycle) The Glass Harbour", "Tide Cycle"),
    ("The Glass Harbour: Tide Cycle", "Tide Cycle"),
    ("Tide Cycle: The Glass Harbour", "Tide Cycle"),
    ("The Glass Harbour, a Tide Cycle Novel", "Tide Cycle"),
    ("The Glass Harbour a Tide Cycle Novel", "Tide Cycle"),
    ("Tide Cycle 02 - The Glass Harbour", "Tide Cycle"),
    ("Tide Cycle 2 The Glass Harbour", "Tide Cycle"),
    ("Tide Cycle Book Two", "Tide Cycle"),
    ("Book 2 of the Tide Cycle", "Tide Cycle"),
    ("The Glass Harbour Tide Cycle II", "Tide Cycle"),
    ("The Glass Harbour", "Tide Cycle"),
    ("Tidecycles", "Tide Cycle"),
    ("The Glass Harbour", ""),
    # Other brackets, dashes and stops.
    ("The Glass Harbour\u2014Tide Cycle", "Tide Cycle"),
    ("The Glass Harbour- Tide Cycle", "Tide Cycle"),
    ("The Glass Harbour \u00abTide Cycle\u00bb", "Tide Cycle"),
    ("The Glass Harbour \u201cTide Cycle\u201d", "Tide Cycle"),
    ("The Glass Harbour \u2022 Tide Cycle", "Tide Cycle"),
    ("The Glass Harbour. Tide Cycle", "Tide Cycle"),
    ('The Glass Harbour "Tide Cycle"', "Tide Cycle"),
    ("The Glass Harbour \u2018Tide Cycle\u2019", "Tide Cycle"),
    ("The Glass Harbour \u2039Tide Cycle\u203a", "Tide Cycle"),
    ("The Glass Harbour \u27e8Tide Cycle\u27e9", "Tide Cycle"),
    ("The Glass Harbour\u2013Tide Cycle", "Tide Cycle"),
    ("ガラスの港【潮の輪】", "潮の輪"),
    ("ガラスの港「潮の輪」", "潮の輪"),
    # Labels with no mark before them.
    ("Das Glashaus ein Tide Cycle Roman", "Tide Cycle"),
    ("The Glass Harbour A Tide Cycle Short Story", "Tide Cycle"),
    ("The Glass Harbour A Novel of the Tide Cycle", "Tide Cycle"),
    ("Tide Cycle Season 2", "Tide Cycle"),
    ("Second Book of the Tide Cycle", "Tide Cycle"),
    # The whole series, or a set of it.
    ("The Complete Tide Cycle", "Tide Cycle"),
    ("Tide Cycle Compendium", "Tide Cycle"),
    ("Tide Cycle Gesamtausgabe", "Tide Cycle"),
    ("Tide Cycle Intégrale", "Tide Cycle"),
    ("Die Tide Cycle Gesamtausgabe", "Tide Cycle"),
    ("La Tide Cycle Intégrale", "Tide Cycle"),
    ("Le Coffret Tide Cycle", "Tide Cycle"),
    ("L'intégrale Tide Cycle", "Tide Cycle"),
    ("L\u2019intégrale de Tide Cycle", "Tide Cycle"),
    ("Tide Cycle Saga", "Tide Cycle"),
    # Any one book of it.
    ("A Tide Cycle Novel", "Tide Cycle"),
    ("Tide Cycle Roman", "Tide Cycle"),
    ("The Tide Cycle Story", "Tide Cycle"),
    ("The Tide Cycle Short Stories", "Tide Cycle"),
    ("The Complete Tide Cycle Boxed Set", "Tide Cycle"),
    # A series name cut short.
    ("The Tide That Sang", "The Tide That ..."),
    ("The Tide That Sang", "The Tide That\u2026"),
)


@pytest.mark.parametrize(
    ("title", "name"),
    _NOT_PART_OF_THE_TITLE,
    ids=tuple(f"label_{number}" for number in range(len(_NOT_PART_OF_THE_TITLE))),
)
def test_a_label_or_another_word_is_not(title, name) -> None:
    assert not series_name_in_own_title(title, name)


def _series(title: str, record_title: str, name: str, sequence: str | None = "1"):
    proposal = evaluate_report(
        _bibliographic_report(
            current_title=title,
            providers=(
                _bibliographic_source(
                    "catalogue",
                    "edition-1",
                    titles=(record_title,),
                    series=name,
                    sequence=sequence,
                ),
            ),
        )
    )
    return {value.destination: value for value in proposal.results}, proposal


def test_the_series_is_offered_beside_the_kept_title() -> None:
    results, proposal = _series(_TITLE, _TITLE, "Tide Cycle")
    assert results[TargetDestination.TITLE].outcome is ProposalOutcome.KEEP
    assert (
        results[TargetDestination.SERIES].outcome
        is not ProposalOutcome.UNRESOLVED_CHOICE
    )
    assert len(proposal.bibliographic_combinations) == 1


def test_a_series_the_title_does_not_repeat_is_still_taken_alone() -> None:
    """The name inside the title never competes with it: that would ask about
    a series that was filled before."""
    proposal = evaluate_report(
        _bibliographic_report(
            current_title=_TITLE,
            providers=tuple(
                _bibliographic_source(
                    source,
                    f"edition-{source}",
                    titles=(_TITLE,),
                    series=name,
                    sequence="1",
                )
                for source, name in (
                    ("first", "Harbour Saga"),
                    ("second", "Tide Cycle"),
                )
            ),
        )
    )
    (combination,) = proposal.bibliographic_combinations
    series = next(
        value for value in proposal.results if value.destination.value == "series"
    )
    taken = next(
        value.alternative_id
        for value in combination.selections
        if value.destination is TargetDestination.SERIES
    )
    (value,) = (value for value in series.alternatives if value.alternative_id == taken)
    assert value.value.value == (TargetSeries("Harbour Saga", "1"),)


@pytest.mark.parametrize(
    ("title", "record_title", "name", "sequence"),
    (
        ("The Glass Harbour (Tide Cycle)",) * 2 + ("Tide Cycle", "1"),
        # The title gives the series number too.
        ("Tide Cycle and the 7 Harbours",) * 2 + ("Tide Cycle", "7"),
    ),
    ids=("label", "number_in_title"),
)
def test_a_title_that_states_the_series_still_holds_it(
    title, record_title, name, sequence
) -> None:
    results, proposal = _series(title, record_title, name, sequence)
    assert results[TargetDestination.SERIES].reasons == (
        "no_safe_bibliographic_combination",
    )
    assert proposal.bibliographic_combinations == ()


@pytest.mark.parametrize(
    ("record_titles", "vouched"),
    (
        ({_TITLE}, True),
        ({"Tide Cycle and the Glass Harbor"}, True),
        ({"The Glass Harbour"}, False),
        ({"The Glass Harbour (Tide Cycle)"}, False),
        (set(), False),
    ),
    ids=("same", "spelling", "without_name", "label", "no_record"),
)
def test_the_record_that_gives_the_series_writes_the_name_in_its_title(
    record_titles, vouched
) -> None:
    named = proposal_set._series_named_in_title(
        _TITLE, "Tide Cycle", frozenset(record_titles)
    )
    assert named is vouched


@pytest.mark.parametrize(
    ("media", "title", "name"),
    (("ebook", _TITLE, "Tide Cycle"), ("audiobook", "", "Synthetic")),
    ids=("ebook", "audiobook"),
)
def test_automatic_fills_the_series(
    tmp_path: Path, media: str, title: str, name: str
) -> None:
    report = same_name_series_report(media, name=name, ebook_title=title)
    with closing(open_repository(tmp_path / "series.sqlite")) as repository:
        case_id, _ = publish_audiobook_preview(
            repository,
            report,
            ("series", "title_layout"),
            selected_options={
                "series": "primary_narrative",
                "title_layout": "preserve",
            },
        )
        outcomes = ShadowOutcomeSet.from_json(
            repository.persist_shadow_outcome(case_id, 4)
        )
    series = next(v for v in outcomes.outcomes if v.destination == "series")
    assert (series.disposition, series.reason_code) == (
        "candidate",
        "unique_supported_candidate",
    )


def test_a_series_held_by_its_label_in_the_title_says_so(tmp_path: Path) -> None:
    """One source, one series: nothing disagrees, the title states the name."""
    report = same_name_series_report(
        "ebook",
        name="Tide Cycle",
        ebook_title="The Glass Harbour (Tide Cycle)",
        positions=(None,),  # type: ignore[arg-type]  # reason: a series without a number.
    )
    with closing(open_repository(tmp_path / "series.sqlite")) as repository:
        case_id, _ = publish_audiobook_preview(
            repository,
            report,
            ("series", "title_layout"),
            selected_options={
                "series": "primary_narrative",
                "title_layout": "preserve",
            },
        )
        outcomes = ShadowOutcomeSet.from_json(
            repository.persist_shadow_outcome(case_id, 4)
        )
    series = next(v for v in outcomes.outcomes if v.destination == "series")
    assert (series.disposition, series.reason_code) == (
        "abstention",
        "series_repeats_title",
    )


@pytest.mark.parametrize(
    ("positions", "second_series", "one"),
    (
        (("1",), None, True),
        # Two positions, or a list of two series, is more than the title's name.
        (("1", "3"), None, False),
        (("1",), ("Harbour Songs", "2"), False),
    ),
    ids=("one", "two_positions", "two_series"),
)
def test_only_one_offered_series_is_named_as_the_titles(
    positions: tuple[str, ...], second_series: tuple[str, str] | None, one: bool
) -> None:
    report = same_name_series_report(
        "ebook",
        name="Tide Cycle",
        ebook_title="The Glass Harbour (Tide Cycle)",
        positions=positions,
        second_series=second_series,
    )
    (series,) = (
        result
        for result in evaluate_report(report).results
        if result.destination is TargetDestination.SERIES
    )

    assert series.reasons == ("no_safe_bibliographic_combination",)
    assert _title_holds_the_one_series(report, series) is one
