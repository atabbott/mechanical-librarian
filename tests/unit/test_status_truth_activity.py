"""Activity status counts that disagree with another surface
(status-truth check, 25 Dec 2026). Synthetic data only."""

from __future__ import annotations

from mechanical_librarian.adapters.persistence import regeneration
from mechanical_librarian.application.field_effects import TargetEffectResult
from mechanical_librarian.application.operations import (
    aggregate_incidents,
    needs_owner,
)
from mechanical_librarian.domain.field_effect import FIELD_EFFECT_RETRY_ROUNDS
from tests.support.field_effects import (
    _current_case,
    _EffectEnvironment,
    _plan,
    _stop_rounds,
)
from tests.support.field_effects import effects as effects


def test_a_removed_librarys_stopped_write_is_not_counted_as_needing_you(
    effects: _EffectEnvironment,
) -> None:
    """A write in library `books` stops for the owner, then `books` is removed:
    only `other` is configured. The owner word and status leave the removed
    library's stopped write out (#2208); Activity's "A stopped change needs
    you" count should agree with them."""
    operation = _plan(effects, destination="description", suffix="b")
    _current_case(effects, operation)
    effects.target.apply = lambda plan: TargetEffectResult("refused")  # type: ignore[method-assign]  # reason: a refused description formatting stops the write for the owner at once.
    stopped = effects.service.apply(operation.plan.plan_id)
    assert (stopped.state, stopped.failure) == ("stale", "not_sent")
    configured = (("primary", "other"),)
    word = (
        "needs_owner"
        if needs_owner(
            aggregate_incidents(
                effects.repository.owner_stop_snapshot(configured)["signals"]
            )
        )
        else "ok"
    )
    assert word == "ok"
    assert (
        effects.repository.field_effect_activity_summary()["owner_action_required"] == 1
    ), "unfiltered, the store still holds the stop"
    activity_count = effects.repository.field_effect_activity_summary(configured)[
        "owner_action_required"
    ]
    assert activity_count == 0
    assert (
        effects.repository.field_effect_activity_summary((("primary", "books"),))[
            "owner_action_required"
        ]
        == 1
    ), "a configured library's stop still asks the owner"


def test_the_regeneration_report_counts_the_stopped_writes_activity_counts(
    effects: _EffectEnvironment,
) -> None:
    """`regenerate-derived` prints "Writes stopped for your decision: {n}.
    Activity no longer counts them as needing you." (#2617). A write tried
    every round (#2245) is in Activity's "A stopped change needs you" and
    leaves it when the run revokes every authority, so the report's count,
    which `regeneration._STOPPED_SQL` feeds, names it too."""
    exhausted = _plan(effects, destination="language", suffix="f")
    _current_case(effects, exhausted)
    _stop_rounds(effects, exhausted, "retry_exhausted", FIELD_EFFECT_RETRY_ROUNDS)
    repository = effects.repository
    activity = repository.field_effect_activity_data(1, include_events=False)
    reported = repository._connection.execute(regeneration._STOPPED_SQL).fetchall()
    assert activity["owner_action_required"] == 1
    assert len(reported) == activity["owner_action_required"], (
        f"Activity: {activity['owner_action_required']} stopped change needs you; "
        f"regenerate-derived report: Writes stopped for your decision: {len(reported)}"
    )


def _title_causes(effects: _EffectEnvironment) -> set[tuple[object, object]]:
    return {
        (value["kind"], value["cause"])
        for value in effects.repository.operational_snapshot()["signals"]
        if value.get("field") == "title"
    }


def test_a_write_closed_unconfirmed_after_a_restart_is_not_planned_in_status(
    effects: _EffectEnvironment,
) -> None:
    """A write whose outcome could not be confirmed after a restart closes
    with `restart_readback`: nothing plans it again and its ledger row reads
    "Prepared change closed". Status leaves it out as closed history instead
    of listing it as planned work (#2608)."""
    operation = _plan(effects, suffix="d")
    _current_case(effects, operation)
    assert ("healthy_activity", "planned") in _title_causes(effects)
    effects.repository.transition_field_effect(
        operation.plan.plan_id, "planned", "stale", effects.clock(), "restart_readback"
    )
    assert _title_causes(effects) == set()


def test_a_write_stopped_on_a_connection_failure_stays_in_status(
    effects: _EffectEnvironment,
) -> None:
    """A stop that is tried again by itself is not history: status keeps it
    beside the closed stops it now leaves out (#2608)."""
    operation = _plan(effects, suffix="e")
    _current_case(effects, operation)
    effects.repository.transition_field_effect(
        operation.plan.plan_id, "planned", "stale", effects.clock(), "connection"
    )
    assert _title_causes(effects) == {("automatic_recovery", "in_progress")}
