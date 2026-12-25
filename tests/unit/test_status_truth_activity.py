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


def test_a_removed_librarys_prepared_work_is_not_awaiting_permission() -> None:
    """`alpha` is the one configured library and its title holds permission.
    A removed library `gone` still has prepared decisions in the store (the
    store keeps a removed library's rows, #2208). No grant can be offered for
    `gone`, so its work is not "Awaiting permission", and it must not turn the
    write card to off ("Nothing else is written until you give permission")."""
    from typing import cast

    from mechanical_librarian.application.continuous_field_effects import (
        ContinuousFieldEffectRepository,
        ContinuousGuardedApplication,
    )
    from mechanical_librarian.application.field_effects import (
        AuthorityCurrentness,
        GuardedFieldApplication,
    )
    from tests.unit.test_continuous_field_effects import (
        _Authority,
        _MixedCapability,
        _PagedRepository,
        _Planner,
    )

    class Repository(_PagedRepository):
        def pending_field_effect_decision_counts(self):
            return (
                {
                    "connection": "primary",
                    "library": "gone",
                    "origin": "automatic",
                    "destination": "title",
                    "count": 2,
                },
            )

        def field_effect_activity_data(self, _limit):
            return {
                "lapsed_consents": [],
                "consented_destinations": [
                    {
                        "connection": "primary",
                        "library": "alpha",
                        "destination": "title",
                    }
                ],
                "counts": {},
                "events": [],
                "paused": False,
                "suspensions": [],
            }

    repository = Repository([])
    service = ContinuousGuardedApplication(
        cast("ContinuousFieldEffectRepository", repository),
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _MixedCapability()},
        cast("AuthorityCurrentness", _Authority()),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )
    activity = service.activity()
    assert [item["library"] for item in activity["configured_libraries"]] == ["alpha"]
    assert activity["waiting"]["awaiting_permission"] == 0
    # Activity's stopped-change count is read for the same libraries (#2604).
    assert repository.summary_configured == (("primary", "alpha"),)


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
