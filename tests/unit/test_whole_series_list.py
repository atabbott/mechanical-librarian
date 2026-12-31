"""An ebook with no series gets every series of the one list (ADR-0119, #3074)."""

from __future__ import annotations

import pytest

from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.rich_metadata_preview import (
    RichFieldPreview,
    compile_rich_metadata_preview,
)
from tests.support.proven_record_reports import (
    _also_proven,
    _audio_product,
    _audiobook,
    _candidate,
    _ebook,
    _with_series,
)

type _Pair = tuple[str, str | None]
_HOUSE: _Pair = ("Slough House", "3")
_FILLS = ("source_order", "primary_narrative", "all_qualified")


def _series(report: MetadataReport, option: str = "source_order") -> RichFieldPreview:
    builtin = MetadataPolicyProfile.builtin()
    options = {**dict(builtin.options), "series": option}
    destinations = {**dict(builtin.destinations), "series": "automatic"}
    policy = resolve_policy(
        MetadataPolicyProfile.create("Whole list", options, destinations),
        report.target.library,
    )
    proposal = evaluate_report(report, policy.resolved_id, destinations)
    return next(
        field
        for field in compile_rich_metadata_preview(
            policy, report, proposal, starter_genre_list()
        ).fields
        if field.field == "series"
    )


def _listed(*series: _Pair, title: str = "Real Tigers") -> MetadataReport:
    """An ebook whose one record, found by its ISBN, gives this list."""
    return _ebook(
        _with_series(_candidate("catalogue", title=title), *series), title=title
    )


def _pairs(field: RichFieldPreview) -> tuple[_Pair, ...] | None:
    value = field.desired_value
    return (
        tuple((item["name"], item["sequence"]) for item in value)
        if type(value) is tuple
        else None
    )


@pytest.mark.parametrize(
    "offered",
    [
        pytest.param((_HOUSE, ("Real Tigers", "1")), id="named-after-the-book"),
        pytest.param(
            (_HOUSE, ("Slough House (Chronological)", "5")), id="reading-order-list"
        ),
        pytest.param(
            (_HOUSE, ("Slough House Trilogy", "1")), id="a-trilogy-inside-the-series"
        ),
        pytest.param((_HOUSE, ("London Rules Universe", "7")), id="a-shared-world"),
        pytest.param((_HOUSE, ("Spook Street", None)), id="one-without-a-number"),
        pytest.param(
            (_HOUSE, ("Spook Street", "2"), ("River Tales", "4.5")), id="three"
        ),
        pytest.param(
            tuple((f"Series {index}", str(index)) for index in range(1, 17)),
            id="as-many-as-a-write-may-hold",
        ),
    ],
)
def test_every_series_of_the_list_is_written(offered: tuple[_Pair, ...]) -> None:
    field = _series(_listed(*offered))

    assert (field.outcome, field.reason, _pairs(field)) == ("projected", None, offered)


@pytest.mark.parametrize(
    ("second", "reason"),
    [
        pytest.param("Mick Herron Collection", "series_author_grouping", id="name"),
        pytest.param("The Herronverse", "series_author_grouping", id="verse"),
        pytest.param("Herron's Universe", "series_author_grouping", id="universe"),
        pytest.param("SLOUGH HOUSE", "series_several_offered", id="one-name-twice"),
    ],
)
def test_a_list_with_one_series_to_hold_is_asked_whole(
    second: str, reason: str
) -> None:
    field = _series(_listed(_HOUSE, (second, "7")))

    assert (field.outcome, field.reason, field.desired_value) == (
        "abstain",
        reason,
        None,
    )


@pytest.mark.parametrize("option", _FILLS)
def test_a_subtitle_giving_a_later_series_another_number_asks(option: str) -> None:
    record = _with_series(_candidate("catalogue"), _HOUSE, ("Spook Street", "2"))

    field = _series(_ebook(record, subtitle="Spook Street Book 4"), option)

    assert (field.outcome, field.reason) == (
        "abstain",
        "series_conflicting_membership",
    )


@pytest.mark.parametrize("option", _FILLS)
def test_another_proven_list_with_a_series_this_one_lacks_asks(option: str) -> None:
    report = _also_proven(
        _listed(_HOUSE, ("Spook Street", "2")),
        _with_series(_candidate("second"), _HOUSE, ("River Tales", "4")),
    )

    assert _series(report, option).outcome == "abstain"


@pytest.mark.parametrize("option", _FILLS)
def test_a_series_only_an_unproven_record_gives_asks_too(option: str) -> None:
    """The title holds its name, so no safe combination offers it."""
    title = "River Tales and Real Tigers"
    report = _ebook(
        _with_series(
            _candidate("catalogue", title=title), _HOUSE, ("Spook Street", "2")
        ),
        _candidate("other-0", title=title, series=("River Tales", "4"), isbn=False),
        title=title,
    )

    assert _series(report, option).outcome == "abstain"


@pytest.mark.parametrize("option", ["source_order", "primary_narrative"])
@pytest.mark.parametrize("other", [f"River Tales {letter}" for letter in "ABCDEFGH"])
def test_two_lists_that_share_the_agreed_series_ask(option: str, other: str) -> None:
    """Whichever list is read first, neither is the only one."""
    report = _ebook(
        _with_series(_candidate("catalogue"), _HOUSE, ("Spook Street", "2")),
        _with_series(_candidate("other-0", isbn=False), _HOUSE, (other, "4")),
    )

    field = _series(report, option)

    assert (field.outcome, field.reason) == ("abstain", "series_several_offered")


def test_a_shorter_list_the_whole_one_covers_does_not_ask() -> None:
    report = _also_proven(
        _listed(_HOUSE, ("Spook Street", "2")),
        _with_series(_candidate("second"), _HOUSE),
    )

    assert _pairs(_series(report)) == (_HOUSE, ("Spook Street", "2"))


def test_an_author_universe_two_sources_give_is_a_series() -> None:
    """ADR-0119, decision 11: one source alone is what makes it doubtful."""
    offered = (_HOUSE, ("Herronverse", "7"))
    report = _also_proven(
        _listed(*offered), _with_series(_candidate("second"), *offered)
    )

    assert _pairs(_series(report)) == offered


@pytest.mark.parametrize("option", ["source_order", "primary_narrative"])
def test_the_agreed_series_brings_its_whole_list(option: str) -> None:
    """The agreed series is offered only with another, in the one list."""
    offered = (_HOUSE, ("Spook Street", "2"))
    report = _also_proven(
        _listed(*offered), _with_series(_candidate("second"), *offered)
    )

    assert _pairs(_series(report, option)) == offered


@pytest.mark.parametrize("option", ["source_order", "all_qualified"])
def test_an_audiobook_still_gets_the_first_series(option: str) -> None:
    report = _audiobook(
        product=_audio_product(seriesSecondary={"name": "Wider World", "position": "8"})
    )

    assert _pairs(_series(report, option)) == (_HOUSE,)


@pytest.mark.parametrize("second", ["SLOUGH HOUSE", "Slough House Trilogy"])
def test_an_audiobook_list_that_names_one_series_twice_still_asks(second: str) -> None:
    report = _audiobook(
        product=_audio_product(seriesSecondary={"name": second, "position": "1"})
    )

    field = _series(report)

    assert (field.outcome, field.reason) == (
        "abstain",
        "series_conflicting_membership",
    )
