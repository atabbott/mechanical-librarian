"""An ebook title one stray record would have left asking (#2999).

The first rule keeps the title the file and two sources state while only one
source states another. The second asks nothing when no other title is offered.
Neither ever writes a title.
"""

from __future__ import annotations

import pytest

from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
    TargetSeries,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalOutcome,
    ProposalResult,
    evaluate_report,
)
from tests.support import evidence_led_titles
from tests.support.evidence_led_titles import isbn_title_report
from tests.support.proposal_evidence import consensus_local_title
from tests.unit.test_written_form_competing_titles import _title as _competing_title

_TITLE = "Example Title"
_AGREE = (_TITLE, _TITLE, _TITLE)
# One source also returns another book for the same ISBN.
_STRAY = {
    "current": _TITLE,
    "titles": _AGREE,
    "second_work": True,
    "second_work_source": 2,
    "second_work_title": "Another Work",
}


def _result(report: MetadataReport, destination: str = "title") -> ProposalResult:
    return next(
        value
        for value in evaluate_report(report).results
        if value.destination is TargetDestination(destination)
    )


def _title(**options: object) -> ProposalResult:
    return _result(isbn_title_report(**{**_STRAY, **options}))  # type: ignore[arg-type]  # reason: the builder's keywords are typed one by one.


@pytest.mark.parametrize(
    "options",
    (
        {},
        {"second_work_authors": ("Bo Other",)},
        # The stray source agrees nowhere.
        {"titles": (_TITLE, _TITLE, "Another Work"), "second_work": False},
        {
            "titles": (_TITLE, _TITLE, "Another Work"),
            "second_work": False,
            "provider_languages": ("eng", "eng", "fra"),
        },
        # Its two records name two other titles.
        {"titles": (_TITLE, _TITLE, "A Third Work")},
        {"opening_authors": ("Ada Author",)},
        {"content_title": "example title"},
    ),
    ids=(
        "second_record",
        "second_record_other_author",
        "only_disagrees",
        "only_disagrees_other_language",
        "two_other_titles",
        "opening_author_agrees",
        "opening_title_agrees",
    ),
)
def test_one_source_with_another_title_does_not_make_the_title_ask(options) -> None:
    result = _title(**options)
    assert result.outcome is ProposalOutcome.KEEP
    assert result.reasons == ("current_title_most_stated",)
    assert [value.value.value for value in result.alternatives] == [_TITLE]
    assert result.selected_alternative_id is None


@pytest.mark.parametrize(
    "options",
    (
        {"titles": (_TITLE, "A Third Work", _TITLE)},
        {"titles": (_TITLE, None, "Another Work"), "second_work": False},
        {"content_title": "Quite Another Heading"},
        {"provider_languages": ("eng", "fra", None)},
        {"local_language": "fra", "provider_languages": ("eng", None, None)},
        {"opening_authors": ("Cy Third",)},
        {"provider_authors": ("Bo Other",)},
    ),
    ids=(
        "two_sources_disagree",
        "one_source_agrees",
        "the_file_states_another",
        "agreeing_records_differ_in_language",
        "the_file_differs_in_language",
        "an_opening_author_is_missing",
        "the_records_name_other_authors",
    ),
)
def test_each_condition_still_asks(options) -> None:
    result = _title(**options)
    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
    assert result.reasons == ("isbn_title_material_conflict",)


def test_a_title_the_file_does_not_state_still_asks(monkeypatch) -> None:
    """The library's title alone is not the file's own."""
    monkeypatch.setattr(
        evidence_led_titles,
        "consensus_local_title",
        lambda _title: consensus_local_title("File Title"),
    )
    assert _title().outcome is ProposalOutcome.UNRESOLVED_CHOICE


def test_records_not_found_by_the_books_own_isbn_still_ask() -> None:
    """Two sources agree, but no record came from the book's own ISBN."""
    result = _competing_title("Plain Work", ("Plain Work", "Plain Work", "Other Work"))
    # Two sources outnumber one, so #2250 already keeps it; one each asks.
    assert result.outcome is ProposalOutcome.KEEP
    result = _competing_title("Plain Work", ("Plain Work", "Other Work"))
    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE


@pytest.mark.parametrize("sources", (1, 2, 3))
def test_a_title_every_record_states_is_not_asked(sources: int) -> None:
    """Two works of one source share the title and differ in their authors."""
    result = _title(
        titles=(_TITLE,) * sources,
        second_work_source=0,
        second_work_title=None,
        second_work_authors=("Bo Other",),
    )
    assert result.outcome is ProposalOutcome.KEEP
    assert len(result.alternatives) == 1


def test_another_title_from_the_books_own_isbn_still_asks() -> None:
    """The file may be the book its ISBN names."""
    result = _title(titles=(_TITLE,), second_work_source=0)
    assert result.outcome is ProposalOutcome.UNRESOLVED_CHOICE


def test_the_authors_of_a_kept_title_still_ask() -> None:
    """Keeping the title settles nothing else."""
    report = isbn_title_report(
        current=_TITLE,
        titles=(_TITLE, _TITLE),
        each_provider_authors=(("Bo Other",), ("Cy Third",)),
    )
    assert _result(report).outcome is ProposalOutcome.KEEP
    assert _result(report, "authors").outcome is ProposalOutcome.UNRESOLVED_CHOICE


def test_a_kept_title_beside_a_series_label_stays_the_owners() -> None:
    """The current title carries a series label only it states."""
    result = _title(
        current="Example Title (Example Series)",
        target_series=(TargetSeries("Example Series", "1"),),
    )
    assert result.outcome is not ProposalOutcome.KEEP
