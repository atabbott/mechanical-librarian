"""An owner enters a book's series, each a name and an optional number (#2110)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.human_decision import (
    HumanDecisionError,
    offered_series,
    owner_series,
    series_writable,
    validate_owner_value,
)
from mechanical_librarian.domain.metadata_report import TargetSeries
from tests.support.genre_reports import genre_report
from tests.support.owner_field_record import hold_token
from tests.support.owner_values import OwnerStore, rewritten

UMBRELLA = ("Harbour World", "4")
TRILOGY = ("The Harbour World Trilogy", "1")


def _report(*series: tuple[str, str | None]):
    return rewritten(
        genre_report(current=("Drama",)),
        series=tuple(TargetSeries(name, number) for name, number in series),
    )


def _list(*series: tuple[str, str | None]) -> list[dict[str, str | None]]:
    return [{"name": name, "sequence": number} for name, number in series]


def _value(*series: tuple[str, str | None]) -> dict[str, object]:
    return {"kind": "series", "value": _list(*series)}


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OwnerStore]:
    value = OwnerStore(tmp_path, _report(UMBRELLA, ("Port Tales", None)))
    yield value
    value.close()


def _field(store: OwnerStore) -> dict[str, object]:
    detail = InspectCurrentReviewCase(store.repository).run(store.case.review_case_id)
    return next(field for field in detail["fields"] if field["destination"] == "series")


def _rows(store: OwnerStore) -> int:
    return store.repository._connection.execute(
        "SELECT COUNT(*) FROM human_decisions"
    ).fetchone()[0]


def _refused(store: OwnerStore, code: str, value: dict[str, object]) -> None:
    before = _rows(store)
    with pytest.raises(HumanDecisionError) as refused:
        store.decide("owner_entered", value, destination="series")
    assert refused.value.code == code
    assert _rows(store) == before


def test_several_series_are_written_read_back_held_and_audited(
    store: OwnerStore, capfd: pytest.CaptureFixture[str]
) -> None:
    control = _field(store)["owner_control"]
    assert control["current"] == _list(UMBRELLA, ("Port Tales", None))
    assert control["clear"] is False
    entered = (UMBRELLA, ("Port Tales", "2.5"), TRILOGY, ("Quillon Sentinelle", None))
    decision = store.decide("owner_entered", _value(*entered), destination="series")
    assert (
        hold_token(store.repository, store.case.review_case_id, "series")
        == decision.decision_id
    )
    written = store.write(decision)
    assert written.plan.pre_value == _list(UMBRELLA, ("Port Tales", None))
    assert written.plan.desired_value == _list(*entered)
    assert store.target.read(written.plan).value == _list(*entered)
    assert _field(store)["human_decision"]["selected_value"] == _value(*entered)
    (event,) = store.repository._connection.execute(
        "SELECT document FROM human_decision_events"
    ).fetchall()
    assert "Quillon" not in event[0]
    assert json.loads(event[0])["destination"] == "series"
    captured = capfd.readouterr()
    assert "Quillon" not in captured.out + captured.err


def test_a_number_can_be_added_changed_or_left_out(store: OwnerStore) -> None:
    written = store.write(
        store.decide(
            "owner_entered",
            _value(("Harbour World", None), ("Port Tales", "2")),
            destination="series",
        )
    )
    assert written.plan.desired_value == _list(
        ("Harbour World", None), ("Port Tales", "2")
    )


@pytest.mark.parametrize(
    "value",
    (
        # Audiobookshelf ignores another order of the series a book has.
        (("Port Tales", None), UMBRELLA),
        # It adds a new series after them, never before.
        (TRILOGY, UMBRELLA, ("Port Tales", None)),
        (UMBRELLA, TRILOGY, ("Port Tales", None)),
        # And keeps its own capitals for them.
        (("harbour world", "4"), ("Port Tales", None)),
    ),
    ids=("reordered", "new-first", "new-between", "other-capitals"),
)
def test_a_list_audiobookshelf_would_keep_differently_is_refused(
    store: OwnerStore, value: tuple[tuple[str, str | None], ...]
) -> None:
    _refused(store, "owner_value_invalid", _value(*value))


def test_the_current_series_are_refused_as_unchanged(store: OwnerStore) -> None:
    _refused(store, "owner_value_unchanged", _value(UMBRELLA, ("Port Tales", None)))


@pytest.mark.parametrize(
    "value",
    ({"kind": "empty", "value": None}, {"kind": "series", "value": []}),
    ids=("empty-kind", "no-series"),
)
def test_series_are_entered_but_never_cleared(
    store: OwnerStore, value: dict[str, object]
) -> None:
    _refused(store, "owner_value_required", value)


def test_the_earlier_series_are_offered_once_the_field_moved_on(
    store: OwnerStore,
) -> None:
    store.write(
        store.decide("owner_entered", _value(UMBRELLA, TRILOGY), destination="series")
    )
    store.publish(_report(UMBRELLA, TRILOGY))
    control = _field(store)["owner_control"]["series"]
    assert control["previous"] == _list(UMBRELLA, ("Port Tales", None))
    store.decide(
        "owner_entered",
        _value(UMBRELLA, ("Port Tales", None)),
        destination="series",
    )


def test_each_series_a_source_gives_is_offered_once(store: OwnerStore) -> None:
    def alternative(assessment: str, *series: tuple[str, str | None]):
        return {"assessment": assessment, "value": _value(*series)}

    proposal: dict[str, object] = {
        "destination": "series",
        "result": {
            "alternatives": [
                alternative("changes_target", TRILOGY, UMBRELLA),
                alternative("changes_target", TRILOGY, ("Harbour World", "5")),
                alternative("preserves_target", ("Kept Series", "1")),
            ]
        },
    }
    current = _list(UMBRELLA)
    assert list(offered_series(proposal, current)) == _list(
        TRILOGY, ("Harbour World", "5")
    )
    # A source may spell a name with a mark the owner cannot type; it is taken
    # as the source gives it, and refused where nothing lists it.
    marked = ("\u0639\u0644\u06cc\u200c\u0631\u0636\u0627", None)
    proposal["result"] = {"alternatives": [alternative("changes_target", marked)]}
    entered = _value(UMBRELLA, ("Port Tales", None), marked)
    validate_owner_value(store.case, proposal, entered)
    with pytest.raises(HumanDecisionError):
        validate_owner_value(store.case, {**proposal, "result": {}}, entered)


def test_corrected_spacing_is_another_series_to_audiobookshelf(tmp_path: Path) -> None:
    store = OwnerStore(tmp_path, _report(("Harbour  World", "4")))
    written = store.write(
        store.decide("owner_entered", _value(UMBRELLA), destination="series")
    )
    assert store.target.read(written.plan).value == _list(UMBRELLA)
    store.close()


def test_the_longest_name_is_written_in_any_script(store: OwnerStore) -> None:
    # Four bytes for each of its 512 code points.
    longest = _value(("\U00020000" * 512, "1"))
    written = store.write(store.decide("owner_entered", longest, destination="series"))
    assert store.target.read(written.plan).value == longest["value"]


def test_a_field_no_write_can_carry_takes_no_entry(tmp_path: Path) -> None:
    held = ("Harbour World", "1" * 200)
    assert not series_writable(_list(held))
    store = OwnerStore(tmp_path, _report(held))
    control = _field(store)["owner_control"]
    assert control is None or control["series"] is None
    _refused(store, "unsupported", _value(UMBRELLA))
    store.close()


def test_a_pinned_name_is_offered_only_where_it_can_be_recorded(
    tmp_path: Path,
) -> None:
    marked = ("\u0639\u0644\u06cc\u200c\u0631\u0636\u0627", None)
    store = OwnerStore(tmp_path, _report(marked))
    store.decide("pin", None, destination="series")
    assert _field(store)["pin"] is not None
    store.publish(_report(UMBRELLA))
    assert _field(store)["owner_control"]["series"]["pinned"] is None
    _refused(store, "owner_value_invalid", _value(marked))
    store.close()


def test_a_book_can_be_in_a_trilogy_and_the_series_around_it() -> None:
    assert owner_series(_list(UMBRELLA, TRILOGY))


@pytest.mark.parametrize(
    "value",
    (
        (("Harbour World", "1"), ("HARBOUR WORLD", "2")),
        (("Caf\u00e9 Tales", None), ("Cafe\u0301 Tales", None)),
        (("Ali Re\u200cza", None), ("Ali Reza", None)),
    ),
    ids=("capitals", "composition", "invisible-mark"),
)
def test_a_series_is_entered_once(value: tuple[tuple[str, str | None], ...]) -> None:
    assert not owner_series(_list(*value))


def test_the_list_is_bounded() -> None:
    many = [(f"Series {index}", None) for index in range(17)]
    assert owner_series(_list(*many[:16]))
    assert not owner_series(_list(*many))
    assert owner_series(_list(("n" * 512, "1" * 128)))
    assert not owner_series(_list(("n" * 513, None)))
    assert not owner_series(_list(("Series", "1" * 129)))
    # The bound is what a write carries, so it counts bytes.
    assert not owner_series(_list(("Series", "\u00e9" * 65)))


@pytest.mark.parametrize(
    "value",
    (
        [{"name": "Series"}],
        [{"name": "Series", "sequence": ""}],
        [{"name": "", "sequence": "1"}],
        [{"name": "Series", "sequence": 1}],
        [{"name": "Series", "sequence": None, "id": "x"}],
        ["Series"],
        "Series",
        None,
    ),
    ids=(
        "number-absent",
        "number-empty",
        "name-empty",
        "number-not-text",
        "extra-key",
        "plain-text",
        "not-a-list",
        "nothing",
    ),
)
def test_no_other_shape_is_taken(value: object) -> None:
    assert not owner_series(value)


@pytest.mark.parametrize(
    "typed",
    (
        ("Two  spaces", None),
        ("Tales\u200f", None),
        ("https://example.test/series", None),
        ("Tales", " 1"),
    ),
    ids=("double-space", "invisible-mark", "link", "number-with-space"),
)
def test_typed_text_meets_the_owner_text_rules(
    store: OwnerStore, typed: tuple[str, str | None]
) -> None:
    current = (UMBRELLA, ("Port Tales", None))
    _refused(store, "owner_value_invalid", _value(*current, typed))
