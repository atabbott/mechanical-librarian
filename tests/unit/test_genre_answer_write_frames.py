"""Each write that ends tells Activity's readers, whose frame also refreshes a
genre answer's progress line (#1347 PR C, contract 5).

Library > Genres counts a press's works still `writing` from their writes'
states, and reads the count again on the `activity` topic. A write that leaves
`writing` (verified, stopped on its connection, or stale) must therefore send
that frame once its new state is committed, or the line would stay on
"Writing genres to n works…" until something else refreshed it.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest

from mechanical_librarian.adapters.persistence.genre_answers import write_state
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.domain.field_effect import FieldEffectPlan
from tests.support.field_effects import _EffectEnvironment, _plan, effects  # noqa: F401


def _ended(
    effects: _EffectEnvironment,  # noqa: F811
    arrange: Callable[[_EffectEnvironment, FieldEffectPlan], None],
) -> tuple[str | None, list[tuple[str, str | None]]]:
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id
    service = ContinuousGuardedApplication(
        effects.repository,
        {("primary", "books"): effects.service},
        {("primary", "books"): effects.capabilities},
        effects.authority,
        (("primary", "books"),),
        effects.clock,
        lambda *_: None,
    )
    told: list[tuple[str, str | None]] = []

    def announce(topic: str, _case: str | None) -> None:
        # The write's state as the frame's readers would find it.
        status = effects.service.status(plan_id)
        told.append((topic, write_state(status.state, status.failure, False, True)))

    service.attach_updates(announce)
    assert write_state(operation.state, operation.failure, False, True) == "writing"
    arrange(effects, operation.plan)
    service._run_until_idle()
    status = effects.service.status(plan_id)
    return write_state(status.state, status.failure, False, True), told


def _verified(_: _EffectEnvironment, _plan: FieldEffectPlan) -> None:
    return None


def _connection(effects: _EffectEnvironment, _: FieldEffectPlan) -> None:  # noqa: F811
    effects.target.unavailable_scope_next = "connection"


def _third_value(effects: _EffectEnvironment, plan: FieldEffectPlan) -> None:  # noqa: F811
    # The write lands but its read-back is lost; another hand then writes a
    # third value, which the loop's next read finds.
    def lose_read_back(_: object) -> None:
        effects.target.fail_read_next = True

    effects.target.after_apply = lose_read_back
    assert effects.service.apply(plan.plan_id).state == "reconciling"
    effects.target.drift(plan, "third")


@pytest.mark.parametrize(
    ("arrange", "ending"),
    (
        (_verified, "changed"),
        (_connection, "stopped_connection"),
        (_third_value, "not_changed"),
    ),
)
def test_a_write_leaving_writing_sends_the_activity_frame_after_it_commits(
    effects: _EffectEnvironment,  # noqa: F811
    arrange: Callable[[_EffectEnvironment, FieldEffectPlan], None],
    ending: str,
) -> None:
    reached, told = _ended(effects, arrange)

    assert reached == ending
    assert ("activity", ending) in told
