"""An automatic write that Automatic's pause or a suspension holds waits,
unclaimed, and holds no other write back (#2338).

The library's queue holds an automatic authors write planned before
Automatic stopped and, behind it, a value the owner accepted afterwards for
another field of the same book. Selection passes the held automatic write by,
so the owner's own write goes out; the automatic one is never sent while
held, and goes out once Automatic may act again.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mechanical_librarian.application.field_effects import GuardedApplicationError
from mechanical_librarian.domain.automatic_decision import (
    AutomaticSafetyState,
    automatic_safety_category,
)
from mechanical_librarian.domain.field_effect import (
    FieldEffectError,
    FieldEffectOperation,
    FieldEffectPlan,
)
from tests.support.prepared_library import Library as _Library
from tests.support.prepared_library import library as library  # noqa: F401
from tests.support.waiting_writes import FieldLane as _FieldLane
from tests.support.waiting_writes import decision_plans as _decision_plans
from tests.support.waiting_writes import owner_decision_id as _owner_decision_id

_STOPS = ("owner_pause", "global_suspension", "category_suspension")


def _seed_all(library: _Library, lane: _FieldLane) -> None:
    """Audiobookshelf shows each queued plan's pre-value, as its guard expects."""
    for (document,) in library.root._connection.execute(
        "SELECT document FROM field_effects"
    ).fetchall():
        lane.target.seed(FieldEffectOperation.from_json(document).plan)


def _poll(lane: _FieldLane) -> str | None:
    """One poll as the scheduler's loop runs it: the failure it records."""
    lane.scheduler.wake()
    try:
        lane.scheduler._run_until_idle()
    except (FieldEffectError, GuardedApplicationError, ValueError) as error:
        return str(getattr(error, "code", "unavailable"))
    return None


def _stop(library: _Library, stop: str, at: int) -> None:
    automatic = library.automatic()
    lane = automatic_safety_category(automatic.policy_category, automatic.policy_option)
    if stop == "owner_pause":
        library.root.pause_automatic_safety(True, at)
    elif stop == "global_suspension":
        library.root.set_automatic_safety_state(
            AutomaticSafetyState(False, "automatic_authority_failed", ()), at
        )
    else:
        library.root.set_automatic_safety_state(
            AutomaticSafetyState(False, None, ((lane, "automatic_authority_failed"),)),
            at,
        )


def _queue(library: _Library, tmp_path: Path) -> tuple[_FieldLane, str, str]:
    """An automatic write planned first, then an owner's for another field."""
    automatic_id = library.automatic().decision_id
    library.root.grant_field_effect_consents("primary", ("ebooks",), ("authors",), 12)
    lane = _FieldLane(library, tmp_path)
    library.now[0] = 13
    lane.scheduler.schedule()
    ((automatic_plan, state, _),) = _decision_plans(library.root, automatic_id)
    assert state == "planned"
    return lane, automatic_id, automatic_plan


def _owner_plan(library: _Library, lane: _FieldLane) -> tuple[str, str]:
    owner_id = _owner_decision_id(library)
    library.now[0] = 20
    lane.scheduler.wake()
    lane.scheduler.schedule()
    ((owner_plan, state, _),) = _decision_plans(library.root, owner_id)
    assert state == "planned"
    _seed_all(library, lane)
    return owner_id, owner_plan


@pytest.mark.parametrize("stop", _STOPS)
def test_an_owners_write_goes_out_while_automatic_is_held(
    library: _Library, tmp_path: Path, stop: str
) -> None:
    lane, automatic_id, automatic_plan = _queue(library, tmp_path)
    _stop(library, stop, 14)
    owner_id, owner_plan = _owner_plan(library, lane)
    assert library.root.field_effect_deferred(automatic_plan)
    assert library.root.next_field_effect_plan_id(None) == (owner_plan, "ebooks")

    failures = []
    for _ in range(3):
        library.now[0] += 60
        failures.append(_poll(lane))

    assert (lane.sent, failures) == ([owner_plan], [None] * 3)
    assert _decision_plans(library.root, owner_id) == [(owner_plan, "verified", None)]
    # The held write waits, unclaimed and unconsumed.
    assert _decision_plans(library.root, automatic_id) == [
        (automatic_plan, "planned", None)
    ]

    # Once Automatic may act again it goes out as planned.
    library.root.set_automatic_safety_state(AutomaticSafetyState(False, None, ()), 300)
    assert not library.root.field_effect_deferred(automatic_plan)
    library.now[0] += 60
    assert _poll(lane) is None
    assert lane.sent == [owner_plan, automatic_plan]
    assert _decision_plans(library.root, automatic_id) == [
        (automatic_plan, "verified", None)
    ]


def test_a_suspension_of_another_lane_holds_nothing(
    library: _Library, tmp_path: Path
) -> None:
    """Control: a suspended lane other than the write's own leaves it ready,
    so only the write's own lane holds it."""
    lane, automatic_id, automatic_plan = _queue(library, tmp_path)
    library.root.set_automatic_safety_state(
        AutomaticSafetyState(False, None, (("date_precision", "reason"),)), 14
    )
    _seed_all(library, lane)
    assert not library.root.field_effect_deferred(automatic_plan)
    library.now[0] += 60
    assert _poll(lane) is None
    assert lane.sent == [automatic_plan]
    assert _decision_plans(library.root, automatic_id) == [
        (automatic_plan, "verified", None)
    ]


def test_a_pause_after_the_guards_ran_leaves_the_write_waiting(
    library: _Library, tmp_path: Path
) -> None:
    """Automatic paused between the guards and the atomic claim: the claim
    refuses the authority, and the write waits unclaimed rather than ending
    the poll with a failure."""
    lane, automatic_id, automatic_plan = _queue(library, tmp_path)
    _seed_all(library, lane)
    service = lane.scheduler._applications[("primary", "ebooks")]

    def pause(_plan: FieldEffectPlan) -> None:
        library.root.pause_automatic_safety(True, 30)

    service._claim_hook = pause
    with pytest.raises(GuardedApplicationError, match="^deferred$"):
        service.apply(automatic_plan)
    assert _decision_plans(library.root, automatic_id) == [
        (automatic_plan, "planned", None)
    ]
    assert lane.sent == []
    assert library.root.next_field_effect_plan_id(None) is None
