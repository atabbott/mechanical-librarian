"""A write Audiobookshelf keeps refusing is tried again, then waits (#2245).

Over the real preparation harness of `tests/support/prepared_library.py` and
the continuous worker's own passes: an owner's accepted field whose sends are
refused stops after its three attempts, is tried again once its wait has
passed, and is written when Audiobookshelf accepts, while the owner word stays
`ok`. A write refused through every round waits for the owner, and Try again
sends it once more.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mechanical_librarian.application.field_effects import (
    CapabilityObservation,
    TargetEffectResult,
)
from mechanical_librarian.application.operations import (
    aggregate_incidents,
    needs_owner,
)
from mechanical_librarian.domain.field_effect import (
    FIELD_EFFECT_RETRY_ROUNDS,
    FieldEffectOperation,
    FieldEffectPlan,
    field_hold_seconds,
)
from tests.support.prepared_library import Library as _Library
from tests.support.prepared_library import library as library
from tests.support.waiting_writes import FieldLane as _FieldLane
from tests.support.waiting_writes import decision_plans as _decision_plans
from tests.support.waiting_writes import owner_decision_id as _owner_decision_id


def _word(library: _Library) -> str:
    incidents = aggregate_incidents(library.root.owner_stop_snapshot()["signals"])
    return "needs_owner" if needs_owner(incidents) else "ok"


def _refusing(lane: _FieldLane, refusals: list[int]) -> None:
    """Refuse each send while `refusals[0]` is positive, counting it."""
    counted = lane.target.apply

    def refuse(plan: FieldEffectPlan) -> TargetEffectResult:
        if refusals[0]:
            refusals[0] -= 1
            lane.target.fail_next = True
        return counted(plan)

    lane.target.apply = refuse  # type: ignore[method-assign]  # reason: Audiobookshelf's refusal is the seam under test.


def _planned(library: _Library, lane: _FieldLane, decision_id: str) -> str:
    lane.scheduler.schedule()
    ((plan_id, state, _),) = _decision_plans(library.root, decision_id)
    assert state == "planned"
    (document,) = library.root._connection.execute(
        "SELECT document FROM field_effects WHERE plan_id=?", (plan_id,)
    ).fetchone()
    lane.target.seed(FieldEffectOperation.from_json(document).plan)
    return plan_id


def _stopped_at(library: _Library, plan_id: str) -> int:
    operation = library.root.get_field_effect(plan_id)
    assert (operation.state, operation.failure) == ("stale", "circuit_open")
    return operation.updated_at


def test_a_refused_write_is_written_after_its_first_wait(
    library: _Library, tmp_path: Path
) -> None:
    decision_id = _owner_decision_id(library)
    lane = _FieldLane(library, tmp_path)
    library.now[0] = 13
    plan_id = _planned(library, lane, decision_id)
    _refusing(lane, [3])
    lane.scheduler._run_until_idle()
    stopped_at = _stopped_at(library, plan_id)
    assert len(lane.sent) == 3
    assert _word(library) == "ok"

    library.now[0] = stopped_at + field_hold_seconds(1)
    lane.scheduler._run_until_idle()
    assert library.root.get_field_effect(plan_id).state == "stale"
    library.now[0] += 1
    lane.scheduler._run_until_idle()
    assert library.root.get_field_effect(plan_id).state == "verified"
    assert len(lane.sent) == 4
    assert _word(library) == "ok"


def test_a_write_refused_every_round_waits_for_the_owners_try_again(
    library: _Library, tmp_path: Path
) -> None:
    decision_id = _owner_decision_id(library)
    lane = _FieldLane(library, tmp_path)
    library.now[0] = 13
    plan_id = _planned(library, lane, decision_id)
    refusals = [3 + FIELD_EFFECT_RETRY_ROUNDS - 1]
    _refusing(lane, refusals)
    lane.scheduler._run_until_idle()
    for _ in range(FIELD_EFFECT_RETRY_ROUNDS - 1):
        assert _word(library) == "ok"
        library.now[0] = _stopped_at(library, plan_id) + 86_401
        lane.scheduler._run_until_idle()
    _stopped_at(library, plan_id)
    # Three sends in the first round, then one in each of the other eleven.
    assert len(lane.sent) == 3 + FIELD_EFFECT_RETRY_ROUNDS - 1
    assert refusals == [0]
    assert _word(library) == "needs_owner"
    assert library.root.field_effect_activity_summary()["owner_action_required"] == 1

    # It is never tried again on its own.
    library.now[0] += 7 * 86_400
    lane.scheduler._run_until_idle()
    assert len(lane.sent) == 3 + FIELD_EFFECT_RETRY_ROUNDS - 1

    lane.scheduler.retry_stopped(plan_id)
    lane.scheduler._run_until_idle()
    assert library.root.get_field_effect(plan_id).state == "verified"
    assert len(lane.sent) == 3 + FIELD_EFFECT_RETRY_ROUNDS
    assert _word(library) == "ok"
    assert library.root.field_effect_activity_summary()["owner_action_required"] == 0


def _refused_permission(library: _Library, lane: _FieldLane) -> str:
    """Stop the only write on a permission, with nothing else left to plan."""
    decision_id = _owner_decision_id(library)
    library.now[0] = 13
    plan_id = _planned(library, lane, decision_id)
    lane.capability.category = "insufficient_permission"
    lane.scheduler._run_until_idle()
    operation = library.root.get_field_effect(plan_id)
    assert (operation.state, operation.failure) == ("stale", "capability")
    return plan_id


def _counted_checks(lane: _FieldLane) -> list[str]:
    checked: list[str] = []
    observe = lane.capability.observe

    def counted(plan: FieldEffectPlan) -> CapabilityObservation:
        checked.append(plan.destination)
        return observe(plan)

    lane.capability.observe = counted  # type: ignore[method-assign]  # reason: the check sent to Audiobookshelf is what is counted.
    return checked


def test_a_restored_permission_is_found_with_nothing_else_waiting(
    library: _Library, tmp_path: Path
) -> None:
    lane = _FieldLane(library, tmp_path)
    plan_id = _refused_permission(library, lane)
    checked = _counted_checks(lane)

    # Still refused: asked again in time, not on every pass, and no round spent.
    for _ in range(5):
        lane.scheduler._run_until_idle()
    refused = len(checked)
    assert refused <= 1
    library.now[0] += 600
    for _ in range(5):
        lane.scheduler._run_until_idle()
    assert len(checked) == refused + 1
    assert library.root.get_field_effect(plan_id).state == "stale"
    assert lane.sent == []

    lane.capability.category = "allowed"
    library.now[0] += 600
    lane.scheduler._run_until_idle()
    assert library.root.get_field_effect(plan_id).state == "verified"
    assert len(lane.sent) == 1


@pytest.mark.parametrize(
    "reached", (False, True), ids=("connection_lost", "book_refused")
)
def test_a_check_that_misses_the_field_stops_no_other_write(
    library: _Library, tmp_path: Path, reached: bool
) -> None:
    """The check learns nothing of the field from an outage, or from a book the
    service refuses, and must not leave a loss that nothing else watches."""
    lane = _FieldLane(library, tmp_path)
    plan_id = _refused_permission(library, lane)
    checked = _counted_checks(lane)
    lane.capability.category = "connection_unavailable"
    lane.capability.connection_reached = reached
    library.now[0] += 600
    lane.scheduler._run_until_idle()
    assert checked
    assert library.root.field_effect_capability_suspension("primary", "") is None

    lane.capability.category = "allowed"
    library.now[0] += 600
    lane.scheduler._run_until_idle()
    assert library.root.get_field_effect(plan_id).state == "verified"


def test_try_again_asks_whether_the_permission_is_back(
    library: _Library, tmp_path: Path
) -> None:
    decision_id = _owner_decision_id(library)
    lane = _FieldLane(library, tmp_path)
    library.now[0] = 13
    plan_id = _planned(library, lane, decision_id)
    # Every round but the last is refused by the write, the last by the check.
    _refusing(lane, [3 + FIELD_EFFECT_RETRY_ROUNDS - 2])
    lane.scheduler._run_until_idle()
    for remaining in reversed(range(FIELD_EFFECT_RETRY_ROUNDS - 1)):
        library.now[0] = _stopped_at(library, plan_id) + 86_401
        if not remaining:
            lane.capability.category = "insufficient_permission"
        lane.scheduler._run_until_idle()
    operation = library.root.get_field_effect(plan_id)
    assert (operation.state, operation.failure) == ("stale", "capability")
    assert _word(library) == "needs_owner"
    sent = len(lane.sent)

    lane.capability.category = "allowed"
    library.now[0] += 1
    lane.scheduler.retry_stopped(plan_id)
    lane.scheduler._run_until_idle()
    assert library.root.get_field_effect(plan_id).state == "verified"
    assert len(lane.sent) == sent + 1
    assert _word(library) == "ok"
