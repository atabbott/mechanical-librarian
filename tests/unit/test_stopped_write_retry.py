"""A write that stopped is tried again on the hold curve, within a bound (#2245).

A write stopped on a retried failure (a lost connection that never came back,
a circuit or retry limit, a backup, a permission or a withdrawn qualification)
whose decision and case are still current is tried once more after an hour,
then after two, four, eight and sixteen hours, then daily. Each round allows
one send and runs every guard again. After `FIELD_EFFECT_RETRY_ROUNDS` stops it
waits for the owner, who can try it once more from Activity. A description
whose formatting cannot be written waits for the owner at once.
"""

from __future__ import annotations

import inspect
import json
import os
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from mechanical_librarian.adapters.persistence import field_effects
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.transactions import TransactionScope
from mechanical_librarian.application.configuration import ReviewWebConfiguration
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import TargetEffectResult
from mechanical_librarian.application.operations import (
    aggregate_incidents,
    needs_owner,
)
from mechanical_librarian.domain.automatic_decision import (
    AutomaticSafetyState,
    automatic_safety_category,
)
from mechanical_librarian.domain.field_effect import (
    FIELD_EFFECT_HISTORY_LIMIT,
    FIELD_EFFECT_RETRIED_FAILURES,
    FIELD_EFFECT_RETRY_ROUNDS,
    FIELD_EFFECT_ROUND_EVENTS,
    FieldEffectError,
    FieldEffectOperation,
    field_hold_seconds,
)
from mechanical_librarian.domain.readable_activity import failure_reason
from tests.support.activity_ledger_reads import _activity, _events
from tests.support.connection_probes import (
    _automatic_tags_lane,
    _kinds,
    _probes,
    _sent,
)
from tests.support.field_effects import (
    _current_case,
    _EffectEnvironment,
    _plan,
    _stop_rounds,
)
from tests.support.field_effects import (
    effects as effects,
)
from tests.unit.review_app_fixture import (
    TEST_REACT_BUILD_IDENTITY,
    create_transport_test_app,
)


def _circuit_open(
    effects: _EffectEnvironment, operation: FieldEffectOperation
) -> FieldEffectOperation:
    """Three refused sends, then the circuit stops the write."""
    plan_id = operation.plan.plan_id
    for _ in range(3):
        effects.target.fail_next = True
        assert effects.service.apply(plan_id).state == "retryable"
    stopped = effects.service.apply(plan_id)
    assert (stopped.state, stopped.failure) == ("stale", "circuit_open")
    return stopped


def _stale_events(effects: _EffectEnvironment, plan_id: str) -> int:
    return sum(kind == "stale" for kind, _ in _kinds(effects, plan_id))


def _signals(effects: _EffectEnvironment) -> set[tuple[str, str]]:
    return {
        (value["kind"], value["cause"])
        for value in effects.repository.operational_snapshot()["signals"]
    }


def _word(effects: _EffectEnvironment) -> str:
    incidents = aggregate_incidents(effects.repository.owner_stop_snapshot()["signals"])
    return "needs_owner" if needs_owner(incidents) else "ok"


def _owner_count(effects: _EffectEnvironment) -> object:
    return effects.repository.field_effect_activity_summary()["owner_action_required"]


def test_the_retried_set_and_its_bound_are_named() -> None:
    assert FIELD_EFFECT_RETRIED_FAILURES == {
        "authority",
        "backup",
        "capability",
        "circuit_open",
        "connection_exhausted",
        "retry_exhausted",
    }
    assert FIELD_EFFECT_RETRY_ROUNDS == 12


def test_a_stopped_write_is_tried_again_once_its_wait_has_passed(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    sent = _sent(effects)
    stopped = _circuit_open(effects, operation)
    assert len(sent) == 3

    first = stopped.updated_at + field_hold_seconds(1)
    assert effects.repository.revive_due_field_effect_retries(first) == 0
    assert effects.service.status(plan_id).state == "stale"
    assert effects.repository.revive_due_field_effect_retries(first + 1) == 1
    revived = effects.service.status(plan_id)
    # The last send was refused, so the revived write keeps that failure and
    # its next send reads the target back before writing again.
    assert (revived.state, revived.failure, revived.attempt) == (
        "retryable",
        "target_failure",
        2,
    )
    # The plan keeps its identity and history and gains one event.
    assert _kinds(effects, plan_id)[-2:] == [
        ("stale", "circuit_open"),
        ("retryable", "target_failure"),
    ]

    # One send per round: a refusal stops it again without a second send.
    effects.clock.value = first + 1
    effects.target.fail_next = True
    assert effects.service.apply(plan_id).state == "retryable"
    again = effects.service.apply(plan_id)
    assert (again.state, again.failure) == ("stale", "circuit_open")
    assert len(sent) == 4

    # The second wait is twice the first; the target then accepts.
    second = again.updated_at + field_hold_seconds(2)
    assert effects.repository.revive_due_field_effect_retries(second) == 0
    assert effects.repository.revive_due_field_effect_retries(second + 1) == 1
    effects.clock.value = second + 1
    assert effects.service.apply(plan_id).state == "verified"
    assert len(sent) == 5


@pytest.mark.parametrize(
    "case", ("revoked", "replaced_case", "cover", "not_sent", "target_changed")
)
def test_a_write_that_is_not_retried_is_never_revived(
    effects: _EffectEnvironment, case: str
) -> None:
    if case == "cover":
        operation = _plan(effects, "cover", None, "cover_" + "7" * 64, "d")
    else:
        operation = _plan(effects, suffix="2")
    plan_id = operation.plan.plan_id
    if case != "replaced_case":
        _current_case(effects, operation)
    failure = {
        "cover": "backup",
        "not_sent": "not_sent",
        "target_changed": "target_changed",
    }.get(case, "retry_exhausted")
    effects.repository.transition_field_effect(
        plan_id, "planned", "stale", effects.clock(), failure
    )
    if case == "revoked":
        effects.repository._connection.execute(
            "UPDATE field_effect_authorities SET current=0"
        )
    effects.clock.value += 3 * 86_400
    assert effects.repository.revive_due_field_effect_retries(effects.clock()) == 0
    closed = effects.service.status(plan_id)
    assert (closed.state, closed.failure) == ("stale", failure)
    assert ("retryable", None) not in _kinds(effects, plan_id)


def test_each_pass_revives_at_most_its_limit(effects: _EffectEnvironment) -> None:
    operations = [
        _plan(effects, destination=destination, suffix=suffix)
        for destination, suffix in (("title", "3"), ("publisher", "4"), ("isbn", "5"))
    ]
    _current_case(effects, operations[0])
    for operation in operations:
        effects.repository.transition_field_effect(
            operation.plan.plan_id, "planned", "stale", effects.clock(), "backup"
        )
    effects.clock.value += 86_400
    now = effects.clock()
    assert effects.repository.revive_due_field_effect_retries(now, limit=2) == 2
    assert effects.repository.revive_due_field_effect_retries(now, limit=2) == 1
    assert effects.repository.revive_due_field_effect_retries(now, limit=2) == 0
    assert (
        inspect.signature(effects.repository.revive_due_field_effect_retries)
        .parameters["limit"]
        .default
        == 100
    )
    for limit in (0, 101, True):
        with pytest.raises(FieldEffectError, match="invalid_limit"):
            effects.repository.revive_due_field_effect_retries(now, limit=limit)


def test_a_refused_permission_spends_no_rounds_and_resumes_when_cleared(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, destination="description", suffix="6")
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="description",
        reason="insufficient_permission",
        changed_at=effects.clock(),
    )
    effects.repository.transition_field_effect(
        plan_id, "planned", "stale", effects.clock(), "capability"
    )
    assert ("automatic_recovery", "write_retry") in _signals(effects)
    for _ in range(FIELD_EFFECT_RETRY_ROUNDS + 2):
        effects.clock.value += 2 * 86_400
        assert effects.repository.revive_due_field_effect_retries(effects.clock()) == 0
    assert _stale_events(effects, plan_id) == 1
    assert effects.service.status(plan_id).state == "stale"

    effects.repository.clear_field_effect_capability_suspension(
        scope="destination",
        connection="primary",
        destination="description",
        reason="insufficient_permission",
        observed_at=effects.clock(),
    )
    # Restored, it is tried on the next pass (CodeRabbit R1 4948168105).
    assert effects.service.status(plan_id).state == "retryable"
    assert effects.service.apply(plan_id).state == "verified"


def test_a_refused_field_is_asked_about_through_each_stopped_write_in_turn(
    effects: _EffectEnvironment,
) -> None:
    """One write at a time, so an item that keeps failing hides none (#2454)."""
    operations = [_plan(effects, suffix=suffix) for suffix in ("a", "b")]
    _current_case(effects, operations[0])
    plans = sorted(operation.plan.plan_id for operation in operations)
    for plan_id in plans:
        effects.repository.transition_field_effect(
            plan_id, "planned", "stale", effects.clock(), "capability"
        )
    plan = operations[0].plan
    library = (plan.connection, plan.library)

    def asked(after: str | None, *libraries: tuple[str, str]) -> list[str]:
        writes = effects.repository.next_refused_field_effect_writes(
            libraries or (library,),
            {} if after is None else {(plan.connection, "title"): after},
        )
        assert all(write[:4] == (*library, plan.work_id, "title") for write in writes)
        return [write[4] for write in writes]

    def suspend(scope: str, destination: str, reason: str) -> None:
        effects.repository.suspend_field_effect_capability(
            scope=scope,
            connection=plan.connection,
            destination=destination,
            reason=reason,
            changed_at=effects.clock(),
        )

    assert asked(None) == []
    suspend("destination", "title", "field_unavailable")
    assert asked(None) == [plans[0]]
    assert asked(plans[0]) == [plans[1]]
    assert asked(plans[1]) == [plans[0]]
    assert asked(None, (plan.connection, "removed")) == []
    # A lost connection has its own watch.
    suspend("connection", "title", "connection_unavailable")
    assert asked(None) == []


def test_each_connection_keeps_its_own_turn_through_its_stopped_writes(
    effects: _EffectEnvironment,
) -> None:
    """Two services refusing one field do not move each other's turn (#2454)."""
    plans: dict[str, list[str]] = {}
    for connection, suffixes in (("primary", "ab"), ("secondary", "cd")):
        operations = [
            _plan(effects, suffix=suffix, connection=connection) for suffix in suffixes
        ]
        _current_case(effects, operations[0])
        plans[connection] = sorted(value.plan.plan_id for value in operations)
        for plan_id in plans[connection]:
            effects.repository.transition_field_effect(
                plan_id, "planned", "stale", effects.clock(), "capability"
            )
        effects.repository.suspend_field_effect_capability(
            scope="destination",
            connection=connection,
            destination="title",
            reason="field_unavailable",
            changed_at=effects.clock(),
        )
    after: dict[tuple[str, str], str] = {}
    asked: dict[str, list[str]] = {connection: [] for connection in plans}
    for _ in range(3):
        writes = effects.repository.next_refused_field_effect_writes(
            tuple((connection, "books") for connection in plans), after
        )
        for connection, _library, _work_id, destination, plan_id in writes:
            asked[connection].append(plan_id)
            after[connection, destination] = plan_id
    assert asked == {
        connection: [first, second, first]
        for connection, (first, second) in plans.items()
    }


def test_a_field_hold_or_paused_writes_wait_without_spending_rounds(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="7")
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    effects.repository.transition_field_effect(
        plan_id, "planned", "stale", effects.clock(), "retry_exhausted"
    )
    effects.repository.set_field_effect_paused(True, effects.clock())
    effects.clock.value += 3 * 86_400
    assert effects.repository.revive_due_field_effect_retries(effects.clock()) == 0
    effects.repository.set_field_effect_paused(False, effects.clock())
    # A hold only defers the field: the write is made ready and the claim
    # waits for the hold to lift.
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="title",
        reason="unexpected_effect_behavior",
        changed_at=effects.clock(),
    )
    assert effects.repository.revive_due_field_effect_retries(effects.clock()) == 1
    assert _stale_events(effects, plan_id) == 1


@pytest.mark.parametrize("posture", ("category", "global", "paused"))
def test_the_owners_automatic_suspension_spends_no_rounds(
    effects: _EffectEnvironment, posture: str
) -> None:
    decision, _, operation, _ = _automatic_tags_lane(effects)
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    effects.repository.transition_field_effect(
        plan_id, "planned", "stale", effects.clock(), "authority"
    )
    category = automatic_safety_category(
        decision.policy_category, decision.policy_option
    )
    effects.repository.set_automatic_safety_state(
        AutomaticSafetyState(
            posture == "paused",
            "owner" if posture == "global" else None,
            ((category, "owner"),) if posture == "category" else (),
        ),
        effects.clock(),
    )
    for _ in range(3):
        effects.clock.value += 2 * 86_400
        assert effects.repository.revive_due_field_effect_retries(effects.clock()) == 0
    assert _stale_events(effects, plan_id) == 1
    effects.repository.set_automatic_safety_state(
        AutomaticSafetyState(False, None, ()), effects.clock()
    )
    assert effects.repository.revive_due_field_effect_retries(effects.clock()) == 1


def test_after_its_last_round_a_write_waits_for_the_owner(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, destination="publisher", suffix="8")
    planned = _plan(effects, destination="title", suffix="9")
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    _stop_rounds(effects, operation, "retry_exhausted", FIELD_EFFECT_RETRY_ROUNDS - 1)
    assert ("automatic_recovery", "write_retry") in _signals(effects)
    assert ("owner_action_required", "write_stopped") not in _signals(effects)
    assert (_word(effects), _owner_count(effects)) == ("ok", 0)

    effects.clock.value += 2 * 86_400
    assert effects.repository.revive_due_field_effect_retries(effects.clock()) == 1
    effects.repository.transition_field_effect(
        plan_id, "retryable", "stale", effects.clock(), "retry_exhausted"
    )
    signals = _signals(effects)
    assert ("owner_action_required", "write_stopped") in signals
    assert ("automatic_recovery", "write_retry") not in signals
    assert (_word(effects), _owner_count(effects)) == ("needs_owner", 1)
    # It is never tried again on its own.
    effects.clock.value += 7 * 86_400
    assert effects.repository.revive_due_field_effect_retries(effects.clock()) == 0

    # Past the status window: 256 newer waiting writes cannot hide it.
    connection = effects.repository._connection
    row = connection.execute(
        "SELECT decision_id,connection_name,library_name,destination,document "
        "FROM field_effects WHERE plan_id=?",
        (planned.plan.plan_id,),
    ).fetchone()
    for index in range(256):
        connection.execute(
            "INSERT INTO field_effects VALUES(?,?,?,?,?,?,'planned',0,?,?,NULL,NULL)",
            (
                f"effect_plan_{index:064x}",
                row[0],
                row[1],
                row[2],
                f"book-{index + 2}",
                row[3],
                effects.clock.value + 10 + index,
                row[4],
            ),
        )
    snapshot = effects.repository.operational_snapshot()["signals"]
    assert needs_owner(aggregate_incidents(snapshot))
    assert ("owner_action_required", "write_stopped") in {
        (value["kind"], value["cause"]) for value in snapshot
    }
    assert _word(effects) == "needs_owner"


def test_try_again_gives_one_more_send_and_keeps_the_count(
    effects: _EffectEnvironment,
) -> None:
    def waiting(since: int = 0) -> object:
        return effects.repository.field_effect_activity_page(
            stopped_in=(("primary", "books"),),
            search=None,
            event_type="all",
            occurred_after=since,
            page=1,
            page_size=25,
        )["total"]

    operation = _plan(effects, destination="publisher", suffix="a")
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    _stop_rounds(effects, operation, "retry_exhausted", FIELD_EFFECT_RETRY_ROUNDS - 1)
    assert waiting() == 0
    with pytest.raises(FieldEffectError, match="not_retryable"):
        effects.repository.retry_stopped_field_effect(plan_id, effects.clock())
    effects.clock.value += 2 * 86_400
    assert effects.repository.revive_due_field_effect_retries(effects.clock()) == 1
    effects.repository.transition_field_effect(
        plan_id, "retryable", "stale", effects.clock(), "retry_exhausted"
    )
    assert _word(effects) == "needs_owner"

    sent = _sent(effects)
    assert waiting() == 1
    assert waiting(effects.clock() + 1) == 0
    retried = effects.service.retry_stopped(plan_id)
    assert waiting() == 0
    assert (retried.state, retried.failure, retried.attempt) == ("retryable", None, 2)
    assert (_word(effects), _owner_count(effects)) == ("ok", 0)
    effects.target.fail_next = True
    assert effects.service.apply(plan_id).state == "retryable"
    assert len(sent) == 1
    effects.repository.transition_field_effect(
        plan_id, "retryable", "stale", effects.clock(), "retry_exhausted"
    )
    # The count was not reset: one more stop waits for the owner at once.
    assert (_word(effects), _owner_count(effects)) == ("needs_owner", 1)
    assert waiting() == 1
    retried = effects.service.retry_stopped(plan_id)
    effects.clock.value += 1
    assert effects.service.apply(plan_id).state == "verified"
    assert len(sent) == 2
    assert waiting() == 0
    assert (_word(effects), _owner_count(effects)) == ("ok", 0)
    with pytest.raises(FieldEffectError, match="not_retryable"):
        effects.repository.retry_stopped_field_effect(plan_id, effects.clock())
    with pytest.raises(FieldEffectError, match="not_found"):
        effects.repository.retry_stopped_field_effect(
            "effect_plan_" + "0" * 64, effects.clock()
        )


def test_unwritable_formatting_waits_for_the_owner_at_once(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, destination="description", suffix="b")
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    effects.target.apply = lambda plan: TargetEffectResult("refused")  # type: ignore[method-assign]  # reason: the adapter's refusal of a description's formatting is the seam under test.
    stopped = effects.service.apply(plan_id)
    assert (stopped.state, stopped.failure) == ("stale", "not_sent")
    assert ("owner_action_required", "write_stopped") in _signals(effects)
    assert (_word(effects), _owner_count(effects)) == ("needs_owner", 1)
    effects.clock.value += 2 * 86_400
    assert effects.repository.revive_due_field_effect_retries(effects.clock()) == 0
    with pytest.raises(FieldEffectError, match="not_retryable"):
        effects.repository.retry_stopped_field_effect(plan_id, effects.clock())
    # Revoked, it is history and leaves status and the count.
    effects.repository._connection.execute(
        "UPDATE field_effect_authorities SET current=0"
    )
    assert ("owner_action_required", "write_stopped") not in _signals(effects)
    assert (_word(effects), _owner_count(effects)) == ("ok", 0)


@pytest.mark.parametrize(
    "failure", sorted(FIELD_EFFECT_RETRIED_FAILURES | {"not_sent", "target_changed"})
)
def test_the_domain_still_refuses_to_leave_a_stopped_write(
    effects: _EffectEnvironment, failure: str
) -> None:
    """Only the repository's revival leaves `stale` for `retryable`; the
    domain's transition refuses it for every failure but a connection's."""
    plan = _plan(effects, suffix="c").plan
    stopped = FieldEffectOperation(plan, "stale", 3, 5, failure, "1" * 64)
    for state in ("retryable", "claimed", "verified", "superseded", "reconciling"):
        with pytest.raises(FieldEffectError, match="invalid_transition"):
            stopped.transition(state, at=6)
    waiting = FieldEffectOperation(plan, "stale", 3, 5, "connection", "1" * 64)
    assert (
        waiting.transition("superseded", at=6, failure="consent_revoked").state
        == "superseded"
    )


def _stopped_notes(effects: _EffectEnvironment) -> list[tuple[str, object]]:
    return [
        (str(event["state"]), event["note"])
        for event in _events(effects)
        if str(event["event_id"]).startswith(("effect_event_", "effect_plan_"))
        and event["state"] in {"stale", "retryable"}
    ]


def test_activity_notes_a_stopped_write_waiting_or_stopped_trying(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, destination="publisher", suffix="d")
    _current_case(effects, operation)
    _stop_rounds(effects, operation, "retry_exhausted", 2)
    # Activity shows the write's latest event, its second stop.
    assert _stopped_notes(effects) == [("stale", "retry_waiting")]
    _stop_rounds_more(effects, operation, FIELD_EFFECT_RETRY_ROUNDS - 2)
    assert _stopped_notes(effects) == [("stale", "retry_stopped")]
    # The browser's Try again posts to the row's transition, which is the plan.
    (row,) = (
        event for event in _events(effects) if event.get("note") == "retry_stopped"
    )
    assert row["transition_id"] == operation.plan.plan_id
    effects.service.retry_stopped(operation.plan.plan_id)
    assert _stopped_notes(effects) == [("retryable", None)]
    effects.repository.transition_field_effect(
        operation.plan.plan_id,
        "retryable",
        "stale",
        effects.clock(),
        "retry_exhausted",
    )
    assert _stopped_notes(effects) == [("stale", "retry_stopped")]
    # Revoked, the stop is history: no note offers anything.
    effects.repository._connection.execute(
        "UPDATE field_effect_authorities SET current=0"
    )
    assert {note for _, note in _stopped_notes(effects)} == {None}


def _stop_rounds_more(
    effects: _EffectEnvironment, operation: FieldEffectOperation, rounds: int
) -> None:
    for _ in range(rounds):
        effects.clock.value += 2 * 86_400
        assert effects.repository.revive_due_field_effect_retries(effects.clock()) == 1
        effects.repository.transition_field_effect(
            operation.plan.plan_id,
            "retryable",
            "stale",
            effects.clock(),
            "retry_exhausted",
        )


def test_a_stopped_formatting_write_says_to_choose_the_description_again(
    effects: _EffectEnvironment,
) -> None:
    assert failure_reason("not_sent", "stale") == (
        "Mechanical Librarian cannot write this description’s formatting. "
        "Choose the description again"
    )
    # A write that was not sent and is tried again keeps its own reason.
    assert failure_reason("not_sent", "retryable") == (
        "This change was not sent to Audiobookshelf"
    )
    assert failure_reason("not_sent") == "This change was not sent to Audiobookshelf"
    operation = _plan(effects, destination="description", suffix="e")
    _current_case(effects, operation)
    effects.target.apply = lambda plan: TargetEffectResult("refused")  # type: ignore[method-assign]  # reason: the adapter's refusal of a description's formatting is the seam under test.
    effects.service.apply(operation.plan.plan_id)
    (row,) = (
        event
        for event in _events(effects)
        if str(event["event_id"]).startswith(("effect_event_", "effect_plan_"))
    )
    assert "Choose the description again" in json.dumps(row)


def test_the_try_again_route_tries_only_a_write_that_stopped_trying(
    effects: _EffectEnvironment,
) -> None:
    exhausted = _plan(effects, destination="publisher", suffix="1")
    unsendable = _plan(effects, destination="description", suffix="2")
    waiting = _plan(effects, destination="isbn", suffix="3")
    verified = _plan(effects, destination="asin", suffix="4")
    cover = _plan(effects, "cover", None, "cover_" + "7" * 64, "5")
    _current_case(effects, exhausted)
    _stop_rounds(effects, exhausted, "retry_exhausted", FIELD_EFFECT_RETRY_ROUNDS)
    for operation, failure in (
        (unsendable, "not_sent"),
        (waiting, "retry_exhausted"),
        (cover, "backup"),
    ):
        effects.repository.transition_field_effect(
            operation.plan.plan_id, "planned", "stale", effects.clock(), failure
        )
    assert effects.service.apply(verified.plan.plan_id).state == "verified"
    password = Path(effects.temporary.name) / "retry-owner.hash"
    password.write_text(PasswordHasher().hash("correct horse"), encoding="utf-8")
    os.chmod(password, 0o600)
    lane = ContinuousGuardedApplication(
        effects.repository,
        {("primary", "books"): effects.service},
        {("primary", "books"): effects.capabilities},
        effects.authority,
        (("primary", "books"),),
        effects.clock,
        lambda *_: None,
    )
    app = create_transport_test_app(
        effects.repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin="https://review.test",
            owner_password_hash_file=str(password),
            session_lifetime_seconds=600,
        ),
        clock=effects.clock,
        field_application=lane,
    )

    def route(operation: FieldEffectOperation | str) -> str:
        plan_id = operation if isinstance(operation, str) else operation.plan.plan_id
        return f"/api/v1/field-effects/{plan_id}/retry"

    with TestClient(app, base_url="https://review.test") as client:
        origin = {"Origin": "https://review.test"}
        assert client.post(route(exhausted), headers=origin).status_code == 401
        login = client.post(
            "/api/v1/session/login", json={"password": "correct horse"}, headers=origin
        )
        assert login.status_code == 200
        headers = {
            **origin,
            "X-CSRF-Token": login.json()["csrf_token"],
            "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
        }
        without_csrf = {
            key: value for key, value in headers.items() if key != "X-CSRF-Token"
        }
        assert client.post(route(exhausted), headers=without_csrf).status_code in {
            403,
            422,
        }
        assert (
            client.post(
                route(exhausted), headers={**headers, "X-CSRF-Token": "0" * 43}
            ).status_code
            == 403
        )
        for refused in (unsendable, waiting, verified, cover):
            response = client.post(route(refused), headers=headers)
            assert response.status_code == 409, response.text
            assert response.json()["error"]["code"] == "not_retryable"
        assert (
            client.post(route("effect_plan_" + "0" * 64), headers=headers).status_code
            == 404
        )
        assert client.post(route("effect_plan_x"), headers=headers).status_code == 404
        assert effects.service.status(exhausted.plan.plan_id).state == "stale"
        response = client.post(route(exhausted), headers=headers)
        assert response.status_code == 204, response.text
        # The lane's worker may already have claimed or written it.
        assert effects.service.status(exhausted.plan.plan_id).state != "stale"
        # Once tried again it is no longer stopped: a second press is refused.
        response = client.post(route(exhausted), headers=headers)
        assert response.status_code == 409, response.text


@pytest.mark.parametrize("failure", ("backup", "cover_recovery", "cover_retention"))
@pytest.mark.parametrize("current", ("current", "revoked", "replaced_case"))
def test_a_stopped_cover_waits_to_be_chosen_again(
    effects: _EffectEnvironment, failure: str, current: str
) -> None:
    """A cover is never tried again, so a stopped one counts at once for the
    owner while its decision and case are current (#2245)."""
    cover = _plan(effects, "cover", None, "cover_" + "7" * 64, "d")
    plan_id = cover.plan.plan_id
    if current != "replaced_case":
        _current_case(effects, cover)
    effects.repository.transition_field_effect(
        plan_id, "planned", "stale", effects.clock(), failure
    )
    if current == "revoked":
        effects.repository._connection.execute(
            "UPDATE field_effect_authorities SET current=0"
        )
    counted = current == "current"
    signals = effects.repository.operational_snapshot()["signals"]
    stopped = [
        (value["scope"], value["work_id"], value["field"])
        for value in signals
        if (value["kind"], value["cause"]) == ("owner_action_required", "write_stopped")
    ]
    assert stopped == ([("field", "book-1", "cover")] if counted else [])
    assert (_word(effects), _owner_count(effects)) == (
        ("needs_owner", 1) if counted else ("ok", 0)
    )
    notes = [
        event["note"]
        for event in _events(effects)
        if event.get("transition_id") == plan_id
    ]
    assert notes == (["cover_stopped"] if counted else [None])
    # It is never tried again, by the pass or by Try again.
    effects.clock.value += 7 * 86_400
    assert effects.repository.revive_due_field_effect_retries(effects.clock()) == 0
    with pytest.raises(FieldEffectError, match="not_retryable"):
        effects.repository.retry_stopped_field_effect(plan_id, effects.clock())
    assert effects.service.status(plan_id).state == "stale"


def test_a_revived_write_whose_earlier_send_landed_is_read_back_not_closed(
    effects: _EffectEnvironment,
) -> None:
    """Review finding 1: a send whose answer was lost, then a stop before its
    retry, keeps its unknown outcome through revival, so the read-back finds
    its own value and records it written (#1402, #2245)."""
    operation = _plan(effects, suffix="e")
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    sent = _sent(effects)

    def lost_answer(_plan: object) -> None:
        raise RuntimeError("synthetic lost answer")

    effects.target.after_apply = lost_answer
    landed = effects.service.apply(plan_id)
    assert (landed.state, landed.failure) == ("retryable", "target_failure")
    effects.target.after_apply = None
    effects.backup.ready_value = False
    stopped = effects.service.apply(plan_id)
    assert (stopped.state, stopped.failure) == ("stale", "backup")
    effects.backup.ready_value = True
    assert (
        effects.repository.revive_due_field_effect_retries(stopped.updated_at + 3_601)
        == 1
    )
    revived = effects.service.status(plan_id)
    assert (revived.state, revived.failure) == ("retryable", "target_failure")
    effects.clock.value = stopped.updated_at + 3_601
    assert effects.service.apply(plan_id).state == "verified"
    assert len(sent) == 1


def test_a_revived_write_whose_read_back_found_the_old_value_has_no_unknown_outcome(
    effects: _EffectEnvironment,
) -> None:
    """Only a retry the stop interrupted keeps its failure: once the third
    send's read-back finds the value from before, nothing of it is unknown,
    and its next round starts clean (#1402, #2245)."""
    operation = _plan(effects, suffix="e")
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    for _ in range(2):
        effects.target.fail_next = True
        assert effects.service.apply(plan_id).state == "retryable"
    effects.target.ambiguous_next = "pre"
    stopped = effects.service.apply(plan_id)
    assert (stopped.state, stopped.failure) == ("stale", "retry_exhausted")
    assert (
        effects.repository.revive_due_field_effect_retries(stopped.updated_at + 3_601)
        == 1
    )
    revived = effects.service.status(plan_id)
    assert (revived.state, revived.failure) == ("retryable", None)


def test_a_write_stopped_before_its_first_send_gets_one_send_per_round(
    effects: _EffectEnvironment,
) -> None:
    """Review finding 3: a write stopped before it was ever claimed still has
    one send in its round, not three."""
    operation = _plan(effects, suffix="f")
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    sent = _sent(effects)
    effects.backup.ready_value = False
    stopped = effects.service.apply(plan_id)
    assert (stopped.state, stopped.failure, stopped.attempt) == ("stale", "backup", 0)
    effects.backup.ready_value = True
    assert (
        effects.repository.revive_due_field_effect_retries(stopped.updated_at + 3_601)
        == 1
    )
    assert effects.service.status(plan_id).attempt == 2
    effects.clock.value = stopped.updated_at + 3_601
    effects.target.fail_next = True
    assert effects.service.apply(plan_id).state == "retryable"
    again = effects.service.apply(plan_id)
    assert (again.state, again.failure) == ("stale", "circuit_open")
    assert len(sent) == 1


def test_a_cover_stopped_on_the_owners_own_choice_is_not_counted(
    effects: _EffectEnvironment,
) -> None:
    """Review finding 2: a cover's authority fails on the owner's own choices
    (Suggest only, Automatic's pause or suspension), which never count."""
    cover = _plan(effects, "cover", None, "cover_" + "7" * 64, "d")
    _current_case(effects, cover)
    effects.repository.transition_field_effect(
        cover.plan.plan_id, "planned", "stale", effects.clock(), "authority"
    )
    assert ("owner_action_required", "write_stopped") not in _signals(effects)
    assert (_word(effects), _owner_count(effects)) == ("ok", 0)
    assert [
        event["note"]
        for event in _events(effects)
        if event.get("transition_id") == cover.plan.plan_id
    ] == [None]


def test_a_consent_stop_is_history_in_status(effects: _EffectEnvironment) -> None:
    """Review finding 5: a consent stop released its decision, which a later
    grant plans again, so status no longer reads it."""
    operation = _plan(effects, suffix="9")
    _current_case(effects, operation)
    effects.repository.transition_field_effect(
        operation.plan.plan_id, "planned", "stale", effects.clock(), "consent"
    )
    assert [
        value
        for value in effects.repository.operational_snapshot()["signals"]
        if value["field"] == "title"
    ] == []


@pytest.mark.parametrize("block", ("permission", "paused"))
def test_a_blocked_stopped_write_is_not_said_to_be_retried(
    effects: _EffectEnvironment, block: str
) -> None:
    """Review finding 7: while a suspension or the writes pause holds a stopped
    write without a round, Activity does not say it is tried within a day."""
    operation = _plan(effects, destination="publisher", suffix="8")
    _current_case(effects, operation)
    effects.repository.transition_field_effect(
        operation.plan.plan_id, "planned", "stale", effects.clock(), "capability"
    )
    assert _stopped_notes(effects) == [("stale", "retry_waiting")]
    if block == "permission":
        effects.repository.suspend_field_effect_capability(
            scope="destination",
            connection="primary",
            destination="publisher",
            reason="insufficient_permission",
            changed_at=effects.clock(),
        )
    else:
        effects.repository.set_field_effect_paused(True, effects.clock())
    assert _stopped_notes(effects) == [("stale", None)]
    if block == "permission":
        effects.repository.clear_field_effect_capability_suspension(
            scope="destination",
            connection="primary",
            destination="publisher",
            reason="insufficient_permission",
            observed_at=effects.clock(),
        )
    else:
        effects.repository.set_field_effect_paused(False, effects.clock())
    # A restored permission makes the write due on the next pass; a lifted
    # pause leaves it to its wait (CodeRabbit R1 4948168105).
    assert _stopped_notes(effects) == (
        [("retryable", None)] if block == "permission" else [("stale", "retry_waiting")]
    )


def _stopped_row(effects: _EffectEnvironment) -> dict[str, object]:
    (row,) = (
        event
        for event in _events(effects)
        if str(event["event_id"]).startswith(("effect_event_", "effect_plan_"))
        and event["state"] == "stale"
    )
    return row


def _what_happened(row: dict[str, object]) -> str:
    evidence = row["evidence"]
    assert isinstance(evidence, list)
    (value,) = (fact["value"] for fact in evidence if fact["label"] == "What happened")
    return str(value)


@pytest.mark.parametrize(
    ("failure", "waiting"),
    (
        ("retry_exhausted", "Audiobookshelf did not take the change on its latest try"),
        (
            "connection_exhausted",
            "Audiobookshelf could not be reached for this work on its latest try",
        ),
        ("authority", "The policy did not allow this change on its latest try"),
        ("backup", "No backup of the current value could be made"),
    ),
)
def test_a_write_waiting_to_retry_says_what_happened_on_its_last_try(
    effects: _EffectEnvironment, failure: str, waiting: str
) -> None:
    """Experience finding 1: beside "tries this change again within a day" a
    waiting row never says the change is finished; one that stopped trying
    keeps the reason it stopped on."""
    operation = _plan(effects, destination="publisher", suffix="9")
    _current_case(effects, operation)
    _stop_rounds(effects, operation, failure, 1)
    row = _stopped_row(effects)
    assert row["note"] == "retry_waiting"
    assert _what_happened(row) == waiting
    assert "stopped" not in waiting
    _stop_rounds_more_on(effects, operation, failure, FIELD_EFFECT_RETRY_ROUNDS - 1)
    row = _stopped_row(effects)
    assert row["note"] == "retry_stopped"
    assert _what_happened(row) == failure_reason(failure, "stale")
    # A stop that nothing tries again keeps its reason too.
    effects.repository._connection.execute(
        "UPDATE field_effect_authorities SET current=0"
    )
    row = _stopped_row(effects)
    assert row["note"] is None
    assert _what_happened(row) == failure_reason(failure, "stale")


def _stop_rounds_more_on(
    effects: _EffectEnvironment,
    operation: FieldEffectOperation,
    failure: str,
    rounds: int,
) -> None:
    for _ in range(rounds):
        effects.clock.value += 2 * 86_400
        assert effects.repository.revive_due_field_effect_retries(effects.clock()) == 1
        effects.repository.transition_field_effect(
            operation.plan.plan_id, "retryable", "stale", effects.clock(), failure
        )


def _retrying(effects: _EffectEnvironment) -> object:
    reasons = _activity(effects)["waiting"]
    assert isinstance(reasons, dict)
    return reasons["retrying"]


def test_the_retrying_count_holds_writes_waiting_to_retry(
    effects: _EffectEnvironment,
) -> None:
    """Experience recommendation 1: the Retrying tile counts the rows Activity
    notes as waiting to retry, and not one that is blocked or stopped trying."""
    operation = _plan(effects, destination="publisher", suffix="a")
    _current_case(effects, operation)
    assert _retrying(effects) == 0
    _stop_rounds(effects, operation, "retry_exhausted", 1)
    assert _stopped_row(effects)["note"] == "retry_waiting"
    assert _retrying(effects) == 1
    effects.repository.set_field_effect_paused(True, effects.clock())
    assert _stopped_row(effects)["note"] is None
    assert _retrying(effects) == 0
    effects.repository.set_field_effect_paused(False, effects.clock())
    assert _retrying(effects) == 1
    _stop_rounds_more_on(
        effects, operation, "retry_exhausted", FIELD_EFFECT_RETRY_ROUNDS - 1
    )
    assert _stopped_row(effects)["note"] == "retry_stopped"
    assert _retrying(effects) == 0


@pytest.mark.parametrize("authored", (True, False))
def test_an_automatic_authored_description_spends_no_rounds_while_suspended(
    effects: _EffectEnvironment, authored: bool
) -> None:
    """CodeRabbit R1 4948168286: an authored description Automatic chose is
    kept in `automatic_description_decisions`, always in the description lane,
    so that lane's suspension holds its stopped write without spending a
    round; a write no such decision names is not held by it."""
    decision, _, operation, _ = _automatic_tags_lane(effects)
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    effects.repository.transition_field_effect(
        plan_id, "planned", "stale", effects.clock(), "authority"
    )
    if authored:
        # The write's decision is also named in the authored-description
        # table, as an automatic authored description's is; the rows it
        # names do not exist, so foreign keys are off for this insert.
        connection = effects.repository._connection
        connection.execute("PRAGMA foreign_keys=OFF")
        try:
            connection.execute(
                "INSERT INTO automatic_description_decisions VALUES(?,?,?,?,?)",
                (
                    decision.decision_id,
                    decision.review_case_id,
                    "description_candidate_" + "4" * 64,
                    "5" * 64,
                    "{}",
                ),
            )
        finally:
            connection.execute("PRAGMA foreign_keys=ON")
    effects.repository.set_automatic_safety_state(
        AutomaticSafetyState(False, None, (("description", "owner"),)),
        effects.clock(),
    )
    summary = effects.repository.field_effect_activity_summary()
    assert summary["retry_waiting"] == (0 if authored else 1)
    effects.clock.value += 2 * 86_400
    assert effects.repository.revive_due_field_effect_retries(effects.clock()) == (
        0 if authored else 1
    )


def test_a_restored_permission_makes_its_stopped_writes_due_at_once(
    effects: _EffectEnvironment,
) -> None:
    """CodeRabbit R1 4948168105: a permission restored before the write's wait
    has passed makes the write due on the next pass, keeping its rounds; one
    that stopped trying still waits for the owner."""
    waiting = _plan(effects, destination="description", suffix="b")
    spent = _plan(effects, destination="publisher", suffix="c")
    for operation in (waiting, spent):
        _current_case(effects, operation)
    _stop_rounds(effects, spent, "capability", FIELD_EFFECT_RETRY_ROUNDS)
    for destination in ("description", "publisher"):
        effects.repository.suspend_field_effect_capability(
            scope="destination",
            connection="primary",
            destination=destination,
            reason="insufficient_permission",
            changed_at=effects.clock(),
        )
    effects.repository.transition_field_effect(
        waiting.plan.plan_id, "planned", "stale", effects.clock(), "capability"
    )
    effects.clock.value += 60
    for destination in ("description", "publisher"):
        effects.repository.clear_field_effect_capability_suspension(
            scope="destination",
            connection="primary",
            destination=destination,
            reason="insufficient_permission",
            observed_at=effects.clock(),
        )
    assert effects.service.status(waiting.plan.plan_id).state == "retryable"
    assert effects.service.status(spent.plan.plan_id).state == "stale"
    # Its round is kept: stopped again, it waits two hours, not one.
    effects.repository.transition_field_effect(
        waiting.plan.plan_id, "retryable", "stale", effects.clock(), "capability"
    )
    assert _stale_events(effects, waiting.plan.plan_id) == 2
    stopped_at = effects.service.status(waiting.plan.plan_id).updated_at
    assert (
        effects.repository.revive_due_field_effect_retries(
            stopped_at + field_hold_seconds(2)
        )
        == 0
    )
    assert (
        effects.repository.revive_due_field_effect_retries(
            stopped_at + field_hold_seconds(2) + 1
        )
        == 1
    )


def test_a_restored_permission_reaches_past_a_write_that_stopped_trying(
    effects: _EffectEnvironment,
) -> None:
    """One check proves the permission for every book: a book whose write
    stopped trying leaves another book's stopped write due at once, dated when
    the permission came back."""
    spent = _plan(effects, destination="description", suffix="b")
    waiting = _plan(effects, destination="description", suffix="c", work_id="book-2")
    for operation in (spent, waiting):
        _current_case(effects, operation)
    _stop_rounds(effects, spent, "capability", FIELD_EFFECT_RETRY_ROUNDS)
    effects.repository.transition_field_effect(
        waiting.plan.plan_id, "planned", "stale", effects.clock(), "capability"
    )
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="description",
        reason="insufficient_permission",
        changed_at=effects.clock(),
    )
    effects.clock.value += 60
    restored_at = effects.clock()
    effects.repository.clear_field_effect_capability_suspension(
        scope="destination",
        connection="primary",
        destination="description",
        reason="insufficient_permission",
        observed_at=restored_at,
    )
    retried = effects.service.status(waiting.plan.plan_id)
    assert (retried.state, retried.updated_at) == ("retryable", restored_at)
    assert effects.service.status(spent.plan.plan_id).state == "stale"


def test_an_exhausted_write_is_tried_again_once_its_connection_answers(
    effects: _EffectEnvironment,
) -> None:
    """CodeRabbit R1 4948168094: a write that stopped after its third re-plan
    for a lost connection, with nothing else waiting on that connection, is
    observed once its wait has passed; once the service answers, the lost
    connection clears and the write is tried on its schedule."""
    _, _, operation, lane = _automatic_tags_lane(effects)
    plan_id = operation.plan.plan_id
    observed = _probes(effects.capabilities)
    effects.capabilities.category = "connection_unavailable"
    lane._run_until_idle()
    # The service answers each observation, and each preparation loses it.
    effects.capabilities.connection_reached = True
    for _ in range(8):
        lane._run_until_idle()
    stopped = effects.service.status(plan_id)
    assert (stopped.state, stopped.failure) == ("stale", "connection_exhausted")
    assert (
        effects.repository.field_effect_capability_suspension("primary", "")
        == "connection_unavailable"
    )
    # Within its wait it is not observed: a stopped write spends nothing.
    traffic = len(observed)
    for _ in range(3):
        lane._run_until_idle()
    assert len(observed) == traffic
    # The service recovers; once the wait has passed the write is observed,
    # the lost connection clears, and the write is tried.
    effects.capabilities.category = "allowed"
    effects.capabilities.connection_reached = False
    effects.clock.value = stopped.updated_at + field_hold_seconds(1) + 1
    for _ in range(3):
        lane._run_until_idle()
    assert len(observed) > traffic
    assert effects.repository.field_effect_capability_suspension("primary", "") is None
    assert effects.service.status(plan_id).state == "verified"


def test_an_exhausted_write_keeps_its_wait_while_the_connection_is_lost(
    effects: _EffectEnvironment,
) -> None:
    """An observation that does not reach the connection keeps the lost
    connection, and the write spends no round."""
    _, _, operation, lane = _automatic_tags_lane(effects)
    plan_id = operation.plan.plan_id
    effects.capabilities.category = "connection_unavailable"
    lane._run_until_idle()
    effects.capabilities.connection_reached = True
    for _ in range(8):
        lane._run_until_idle()
    stopped = effects.service.status(plan_id)
    assert stopped.failure == "connection_exhausted"
    effects.capabilities.connection_reached = False
    effects.clock.value = stopped.updated_at + field_hold_seconds(1) + 1
    for _ in range(3):
        lane._run_until_idle()
    assert (
        effects.repository.field_effect_capability_suspension("primary", "")
        == "connection_unavailable"
    )
    assert effects.service.status(plan_id).state == "stale"
    assert _stale_events(effects, plan_id) == sum(
        kind == "stale" for kind, _ in _kinds(effects, plan_id)
    )
    rounds = sum(
        failure == "connection_exhausted" for kind, failure in _kinds(effects, plan_id)
    )
    assert rounds == 1


def _history(effects: _EffectEnvironment, plan_id: str) -> int:
    return effects.repository._connection.execute(
        "SELECT count(*) FROM field_effect_events WHERE plan_id=?", (plan_id,)
    ).fetchone()[0]


def _unknown_outcome_round(effects: _EffectEnvironment, plan_id: str) -> None:
    """Send until the write stops, each send's outcome unknown and not landed:
    the longest round a refusing service gives."""
    while effects.service.status(plan_id).state not in {"stale", "verified"}:
        effects.target.ambiguous_next = "pre"
        effects.service.apply(plan_id)


def test_try_again_stops_where_the_history_has_no_room_for_another_round(
    effects: _EffectEnvironment,
) -> None:
    """CodeRabbit R1 4948168125: a plan's history is read whole, at most
    `FIELD_EFFECT_HISTORY_LIMIT` events. A write is tried again only while one
    more round fits; then it waits for the field to be chosen again, and
    Activity still reads it."""
    operation = _plan(effects, suffix="f")
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    _unknown_outcome_round(effects, plan_id)
    for _ in range(FIELD_EFFECT_RETRY_ROUNDS - 1):
        stopped = effects.service.status(plan_id)
        assert (
            effects.repository.revive_due_field_effect_retries(
                stopped.updated_at + 2 * 86_400
            )
            == 1
        )
        _unknown_outcome_round(effects, plan_id)
    # Measured: 13 events to the first stop, 5 for each later round.
    assert _history(effects, plan_id) == 13 + 5 * (FIELD_EFFECT_RETRY_ROUNDS - 1)
    assert _stopped_notes(effects) == [("stale", "retry_stopped")]
    tries = 0
    while True:
        try:
            effects.service.retry_stopped(plan_id)
        except FieldEffectError as error:
            assert error.code == "not_retryable"
            break
        tries += 1
        _unknown_outcome_round(effects, plan_id)
        assert _history(effects, plan_id) <= FIELD_EFFECT_HISTORY_LIMIT
    assert tries == 4
    assert (
        _history(effects, plan_id)
        > FIELD_EFFECT_HISTORY_LIMIT - FIELD_EFFECT_ROUND_EVENTS
    )
    # It waits for the owner, as a stopped cover does, and Activity reads it.
    assert _stopped_notes(effects) == [("stale", "retry_spent")]
    assert _owner_count(effects) == 1
    assert effects.repository.field_effect_activity_summary()["retry_waiting"] == 0
    assert ("owner_action_required", "write_stopped") in _signals(effects)
    assert _word(effects) == "needs_owner"
    assert effects.repository.field_effect_activity_transitions(plan_id)


def test_revival_leaves_a_write_whose_history_has_no_room(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Automatic revival never takes a history past what Activity reads: a
    write with no room for another round is not revived."""
    operation = _plan(effects, suffix="0")
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    _stop_rounds(effects, operation, "retry_exhausted", 1)
    held = _history(effects, plan_id)
    monkeypatch.setattr(
        field_effects,
        "_RETRY_ROOM_SQL",
        "((SELECT count(*) FROM field_effect_events room "
        f"WHERE room.plan_id=effect.plan_id)<={held - 1})",
    )
    stopped = effects.service.status(plan_id)
    assert (
        effects.repository.revive_due_field_effect_retries(
            stopped.updated_at + 2 * 86_400
        )
        == 0
    )
    monkeypatch.undo()
    # Nothing was committed, so only a new repository reads the rows again.
    with closing(_second_repository(effects)) as repository:
        assert (
            repository.revive_due_field_effect_retries(stopped.updated_at + 2 * 86_400)
            == 1
        )


def test_a_cleared_field_check_leaves_its_stopped_writes_on_their_wait(
    effects: _EffectEnvironment,
) -> None:
    """Delta review finding 1: a field's shape is checked per item, so another
    book's clear proves nothing for a write still refused; it stays on its
    hold curve. Only a restored permission, which is account-wide, makes it
    due at once."""
    operation = _plan(effects, destination="description", suffix="d")
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="description",
        reason="field_unavailable",
        changed_at=effects.clock(),
    )
    effects.repository.transition_field_effect(
        plan_id, "planned", "stale", effects.clock(), "capability"
    )
    stopped = effects.service.status(plan_id)
    effects.clock.value += 60
    effects.repository.clear_field_effect_capability_suspension(
        scope="destination",
        connection="primary",
        destination="description",
        reason="field_unavailable",
        observed_at=effects.clock(),
    )
    assert effects.service.status(plan_id).state == "stale"
    assert (
        effects.repository.revive_due_field_effect_retries(
            stopped.updated_at + field_hold_seconds(1)
        )
        == 0
    )
    assert (
        effects.repository.revive_due_field_effect_retries(
            stopped.updated_at + field_hold_seconds(1) + 1
        )
        == 1
    )


def test_an_exhausted_write_held_while_its_connection_is_up_is_no_probe(
    effects: _EffectEnvironment,
) -> None:
    """Delta review finding 2: an exhausted write is its connection's probe
    only while that connection is lost. Held by something else, with the
    connection up, it starts no walk over a connection that never left."""
    _, _, operation, lane = _automatic_tags_lane(effects)
    plan_id = operation.plan.plan_id
    effects.capabilities.category = "connection_unavailable"
    lane._run_until_idle()
    effects.capabilities.connection_reached = True
    for _ in range(8):
        lane._run_until_idle()
    stopped = effects.service.status(plan_id)
    assert stopped.failure == "connection_exhausted"
    effects.capabilities.category = "allowed"
    effects.capabilities.connection_reached = False
    effects.repository.clear_field_effect_capability_suspension(
        scope="connection",
        connection="primary",
        destination="",
        reason="connection_unavailable",
        observed_at=effects.clock(),
    )
    effects.repository.set_field_effect_paused(True, effects.clock())
    effects.clock.value = stopped.updated_at + field_hold_seconds(1) + 1
    walks: list[str] = []
    restart = lane._restart_schedule

    def counted(cause: str) -> None:
        walks.append(cause)
        restart(cause)  # type: ignore[arg-type]  # reason: the cause is the walk cause passed through.

    lane._restart_schedule = counted  # type: ignore[method-assign]  # reason: the restart is the walk counted here.
    for _ in range(5):
        lane._run_until_idle()
    assert "connection" not in walks
    assert effects.service.status(plan_id).state == "stale"


def _probe_reads(
    effects: _EffectEnvironment, read: Callable[[], object]
) -> tuple[object, int, int]:
    """What `read` answers, how often it scanned the stored writes for a lost
    connection's probe, and how often it asked whether a connection is lost."""
    connection = effects.repository._connection
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    try:
        answer = read()
    finally:
        connection.set_trace_callback(None)
    return (
        answer,
        sum(
            "FROM field_effects effect WHERE (" in sql
            and "='connection_exhausted'" in sql
            for sql in statements
        ),
        sum(
            sql.startswith("SELECT 1 FROM field_effect_suspensions lost ")
            for sql in statements
        ),
    )


def test_no_stored_write_is_read_for_a_probe_while_no_connection_is_lost(
    effects: _EffectEnvironment,
) -> None:
    """With nothing lost no write can be a probe, and a write waiting for its
    connection is still named (#2467)."""
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id
    effects.repository.transition_field_effect(
        plan_id, "planned", "stale", effects.clock(), "connection"
    )
    now = effects.clock()
    assert _probe_reads(
        effects, lambda: effects.repository.field_effect_exhausted_waiting(now)
    ) == (frozenset(), 0, 1)
    assert _probe_reads(
        effects,
        lambda: effects.repository.next_field_effect_connection_replan(
            "primary", "books", None, now
        ),
    ) == ((plan_id, "book-1", "title"), 0, 1)
    # A suspension that is not a lost connection makes no write a probe either.
    for scope, reason in (
        ("connection", "insufficient_permission"),
        ("destination", "connection_unavailable"),
    ):
        effects.repository.suspend_field_effect_capability(
            scope=scope,
            connection="primary",
            destination="title",
            reason=reason,
            changed_at=now,
        )
    assert _probe_reads(
        effects, lambda: effects.repository.field_effect_exhausted_waiting(now)
    ) == (frozenset(), 0, 1)


def test_another_lost_connection_reads_no_stored_write_for_this_one(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="2")
    plan_id = operation.plan.plan_id
    effects.repository.transition_field_effect(
        plan_id, "planned", "stale", effects.clock(), "connection"
    )
    now = effects.clock()
    effects.repository.suspend_field_effect_capability(
        scope="connection",
        connection="secondary",
        destination="title",
        reason="connection_unavailable",
        changed_at=now,
    )
    assert (
        effects.repository.field_effect_capability_suspension("secondary", "")
        == "connection_unavailable"
    )
    assert _probe_reads(
        effects,
        lambda: effects.repository.next_field_effect_connection_replan(
            "primary", "books", None, now
        ),
    ) == ((plan_id, "book-1", "title"), 0, 1)


def test_a_lost_connections_exhausted_write_is_still_named_as_its_probe(
    effects: _EffectEnvironment,
) -> None:
    _, _, operation, lane = _automatic_tags_lane(effects)
    plan = operation.plan
    effects.capabilities.category = "connection_unavailable"
    lane._run_until_idle()
    effects.capabilities.connection_reached = True
    for _ in range(8):
        lane._run_until_idle()
    stopped = effects.service.status(plan.plan_id)
    assert stopped.failure == "connection_exhausted"
    now = stopped.updated_at + field_hold_seconds(1) + 1
    waiting, scans, _ = _probe_reads(
        effects, lambda: effects.repository.field_effect_exhausted_waiting(now)
    )
    assert (waiting, scans) == (frozenset({("primary", "ebooks")}), 1)
    named, scans, _ = _probe_reads(
        effects,
        lambda: effects.repository.next_field_effect_connection_replan(
            "primary", "ebooks", None, now
        ),
    )
    assert (named, scans) == ((plan.plan_id, "item-1", "tags"), 1)


@pytest.mark.parametrize(
    ("rounds", "observed"),
    (
        (FIELD_EFFECT_RETRY_ROUNDS - 1, frozenset({("primary", "books")})),
        (FIELD_EFFECT_RETRY_ROUNDS, frozenset()),
    ),
    ids=("one_round_left", "stopped_trying"),
)
def test_a_write_that_stopped_trying_is_no_lost_connections_probe(
    effects: _EffectEnvironment, rounds: int, observed: frozenset[tuple[str, str]]
) -> None:
    """A write that waits for the owner is not tried again when its lost
    connection answers, so the connection is not observed for it (#2245)."""
    operation = _plan(effects, destination="publisher", suffix="d")
    _current_case(effects, operation)
    _stop_rounds(effects, operation, "connection_exhausted", rounds)
    effects.repository.suspend_field_effect_capability(
        scope="connection",
        connection="primary",
        destination="publisher",
        reason="connection_unavailable",
        changed_at=effects.clock(),
    )
    effects.clock.value += 2 * 86_400
    assert (
        effects.repository.field_effect_exhausted_waiting(effects.clock()) == observed
    )


def test_a_stored_write_cannot_hold_a_malformed_document(
    effects: _EffectEnvironment,
) -> None:
    """So skipping the read of every stored write hides no damaged one: the
    index `field_effects_companion_decision` reads each document as it is
    stored, and a start refuses a database without that index."""
    operation = _plan(effects, suffix="3")
    with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
        effects.repository._connection.execute(
            "UPDATE field_effects SET document='{{' WHERE plan_id=?",
            (operation.plan.plan_id,),
        )


def _second_repository(effects: _EffectEnvironment) -> SQLiteMetadataReportRepository:
    """Another connection to the same store, as a lane or a request has."""
    return open_repository(
        effects.database_path, create=False, authority=effects.repository.authority
    )


def _revival(effects: _EffectEnvironment, now: int) -> tuple[int, int]:
    """How many writes a pass revived, and how often it read the stored ones."""
    connection = effects.repository._connection
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    try:
        revived = effects.repository.revive_due_field_effect_retries(now)
    finally:
        connection.set_trace_callback(None)
    return revived, sum(
        sql.startswith("SELECT effect.plan_id,effect.updated_at,") for sql in statements
    )


def _waiting(
    effects: _EffectEnvironment, suffix: str = "1", destination: str = "title"
) -> int:
    """Stop one write on a retried failure; the last second it still waits."""
    operation = _plan(effects, destination=destination, suffix=suffix)
    _current_case(effects, operation)
    _stop_rounds(effects, operation, "retry_exhausted", 1)
    stopped = effects.service.status(operation.plan.plan_id)
    return stopped.updated_at + field_hold_seconds(1)


def test_a_pass_that_found_nothing_due_answers_until_the_first_write_is_due(
    effects: _EffectEnvironment,
) -> None:
    """The stored writes are read once, not on every idle pass, and the first
    of several waits to end is still met at its exact second (#2854)."""
    first = _waiting(effects)
    effects.clock.value += 600
    second = _waiting(effects, "2", "publisher")
    started = effects.clock()
    assert started < first < second

    assert _revival(effects, started) == (0, 1)
    # A clock moved back finds nothing due either: a wait only ever ends.
    for now in (started, started + 5, started - 500, 0, first):
        assert _revival(effects, now) == (0, 0)
    assert _revival(effects, first + 1) == (1, 1)
    # The revival committed, so the next pass reads again, once.
    assert _revival(effects, first + 1) == (0, 1)
    assert _revival(effects, second) == (0, 0)
    assert _revival(effects, second + 1) == (1, 1)


def test_a_pass_reads_again_from_the_moment_a_wait_has_passed(
    effects: _EffectEnvironment,
) -> None:
    """A clock that ran past a wait and back leaves the kept answer right on
    both sides of that second, while nothing is committed."""
    until = _waiting(effects)
    now = effects.clock()
    effects.repository.set_field_effect_paused(True, now)
    assert _revival(effects, now) == (0, 1)
    # Paused, nothing is due at any time; only a commit can change that.
    assert _revival(effects, until + 10**6) == (0, 0)
    effects.repository.set_field_effect_paused(False, now)
    assert _revival(effects, until) == (0, 1)
    assert _revival(effects, now) == (0, 0)
    assert _revival(effects, until + 1) == (1, 1)


def test_a_commit_by_another_connection_ends_a_kept_revival_answer(
    effects: _EffectEnvironment,
) -> None:
    until = _waiting(effects)
    effects.repository.set_field_effect_paused(True, effects.clock())
    assert _revival(effects, until + 1) == (0, 1)
    with closing(_second_repository(effects)) as other:
        assert _revival(effects, until + 1) == (0, 0)
        other.set_field_effect_paused(False, effects.clock())
        assert _revival(effects, until + 1) == (1, 1)


def test_a_commit_that_lands_as_a_pass_ends_is_seen_by_the_next(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kept revision is the one the rows were read at, not a later one."""
    until = _waiting(effects)
    effects.repository.set_field_effect_paused(True, effects.clock())
    commit = TransactionScope.commit
    with closing(_second_repository(effects)) as other:

        def resumed(
            scope: TransactionScope, *, after_commit: Callable[[], None] | None = None
        ) -> None:
            commit(scope, after_commit=after_commit)
            monkeypatch.undo()
            other.set_field_effect_paused(False, effects.clock())

        monkeypatch.setattr(TransactionScope, "commit", resumed)
        assert _revival(effects, until + 1) == (0, 1)
    assert _revival(effects, until + 1) == (1, 1)


def test_nothing_a_revival_reads_in_an_open_transaction_is_kept(
    effects: _EffectEnvironment,
) -> None:
    """A rollback moves no revision back, so an answer from inside one would
    outlive the rows it read."""
    until = _waiting(effects)
    connection = effects.repository._connection
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("UPDATE field_effect_control SET paused=1")
    assert _revival(effects, until + 1) == (0, 1)
    assert _revival(effects, until + 1) == (0, 1)
    connection.execute("ROLLBACK")
    assert _revival(effects, until + 1) == (1, 1)


def _running_time(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Put the clock a kept answer is timed by under the test's hand."""
    running = [50_000.0]
    monkeypatch.setattr(field_effects, "_elapsed", lambda: running[0])
    return running


def test_a_kept_revival_answer_lasts_as_long_as_a_full_check_at_most(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With nothing committed and nothing due, the stored writes are still
    read again once the time a full check answers for has run (#2854)."""
    running = _running_time(monkeypatch)
    until = _waiting(effects)
    now = effects.clock()
    assert now < until
    assert _revival(effects, now) == (0, 1)
    running[0] += field_effects._FULL_CHECK_SECONDS - 1
    assert _revival(effects, now) == (0, 0)
    running[0] += 1
    assert _revival(effects, now) == (0, 1)
    # The new answer counts from its own read, and a running time that went
    # back is no reason to trust an answer either.
    running[0] += field_effects._FULL_CHECK_SECONDS - 1
    assert _revival(effects, now) == (0, 0)
    running[0] -= field_effects._FULL_CHECK_SECONDS
    assert _revival(effects, now) == (0, 1)
    assert _revival(effects, until + 1) == (1, 1)


def test_stored_writes_that_can_no_longer_be_read_are_refused_within_the_bound(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kept answer cannot notice stored writes damaged where they lie: no
    commit says so. The pass after the bound reads them and refuses, and a
    refused pass keeps nothing. The authorizer stands in for the damage."""
    running = _running_time(monkeypatch)
    until = _waiting(effects)
    now = effects.clock()
    assert _revival(effects, now) == (0, 1)

    def unreadable(action: int, table: str | None, *_rest: object) -> int:
        if action == sqlite3.SQLITE_READ and table == "field_effects":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    connection = effects.repository._connection
    connection.set_authorizer(unreadable)
    try:
        running[0] += field_effects._FULL_CHECK_SECONDS - 1
        assert effects.repository.revive_due_field_effect_retries(now) == 0
        running[0] += 1
        for _ in range(2):
            with pytest.raises(FieldEffectError, match="persistence"):
                effects.repository.revive_due_field_effect_retries(now)
            assert not connection.in_transaction
        # The answer from before the refusal is gone, whatever the time says.
        running[0] -= 1
        with pytest.raises(FieldEffectError, match="persistence"):
            effects.repository.revive_due_field_effect_retries(now)
    finally:
        connection.set_authorizer(None)
    assert _revival(effects, now) == (0, 1)
    assert _revival(effects, until + 1) == (1, 1)


def test_a_revival_answer_without_a_revision_is_not_kept(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    until = _waiting(effects)
    monkeypatch.setattr(field_effects, "database_revision", lambda _connection: None)
    effects.repository.set_field_effect_paused(True, effects.clock())
    assert _revival(effects, until + 1) == (0, 1)
    effects.repository.set_field_effect_paused(False, effects.clock())
    assert _revival(effects, until + 1) == (1, 1)


def test_a_closed_store_still_refuses_a_revival_with_a_kept_answer(
    effects: _EffectEnvironment,
) -> None:
    _waiting(effects)
    now = effects.clock()
    assert _revival(effects, now) == (0, 1)
    for invalid in ((-1, 100), (now, 0), (now, 101)):
        with pytest.raises(FieldEffectError, match="invalid_limit"):
            effects.repository.revive_due_field_effect_retries(*invalid)
    effects.repository._connection.close()
    with pytest.raises(FieldEffectError, match="persistence"):
        effects.repository.revive_due_field_effect_retries(now)
