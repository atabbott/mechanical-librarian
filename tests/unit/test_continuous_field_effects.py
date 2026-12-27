from __future__ import annotations

import dataclasses
import hashlib
import json
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from queue import Queue
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import pytest

from mechanical_librarian.application import continuous_field_effects
from mechanical_librarian.application.continuous_field_effects import (
    CONTINUOUS_FIELD_ACTIVITY_SCHEMA,
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import (
    AuthoritySnapshot,
    GuardedApplicationError,
    GuardedFieldApplication,
    TargetServiceUnavailable,
)
from mechanical_librarian.application.write_plan import (
    CLOSING_CHECK_ROWS,
    EXAMPLES_PER_GROUP,
    INLINE_ALL,
    INLINE_ROWS,
    PlanFormat,
)
from mechanical_librarian.domain.automatic_decision import (
    AutomaticDecision,
)
from mechanical_librarian.domain.field_effect import (
    FIELD_HOLD_FIRST_SECONDS,
    SUPPORTED_DESTINATIONS,
    EffectAuthority,
    EffectConsent,
    FieldEffectError,
    FieldEffectPlan,
)
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_report import (
    MAX_REPORT_BYTES,
    MetadataReport,
    ReportValueError,
)
from mechanical_librarian.domain.rich_metadata_qualification import (
    F20_QUALIFICATION_CANDIDATE_SHA256,
)
from tests.support.field_effects import _EffectEnvironment, _plan, effects  # noqa: F401
from tests.support.metadata_report_schemas import synthetic_report
from tests.support.owner_field_record import record_recomputes  # noqa: F401

if TYPE_CHECKING:
    # Imported for the `cast` calls below only. The doubles in this module
    # stand in for the concrete `GuardedFieldApplication` and for the
    # `CapabilityObserver` protocol; each `cast` is a runtime no-op that
    # records which collaborator the double is playing.
    from mechanical_librarian.application.field_effects import (
        CapabilityObserver,
        GuardedFieldApplication,
    )


class _Repository:
    def __init__(self) -> None:
        self.ready = [("plan-a1", "alpha"), ("plan-a2", "alpha"), ("plan-b1", "beta")]
        self.operations = {
            plan_id: SimpleNamespace(
                plan=SimpleNamespace(connection="primary", library=library),
                state="verified",
                failure=None,
                affected_review_case_ids=(),
            )
            for plan_id, library in self.ready
        }

    def next_refused_field_effect_writes(self, libraries, after):
        # Which stopped write a refused field is asked about through is the
        # repository's (tests/unit/test_stopped_write_retry.py).
        return ()

    def field_effect_readback_pending(self, *_field):
        return False

    def field_effect_readbacks_waiting(self):
        return frozenset()

    def field_effect_exhausted_waiting(self, now):
        return frozenset()

    def field_effect_connection_replan(self, decision_id):
        return None

    def pending_field_effect_decision_documents(self, limit, after=None):
        return ()

    def pending_field_effect_case_decision_documents(self, review_case_id):
        return ()

    def field_effect_revision(self):
        return (0, 0)

    def field_effect_waiting_stamp(self):
        return None

    def pending_field_effect_plan_ids(self, limit, served=None, interrupted=False):
        return ()

    def pending_field_effect_action_plan_ids(self, limit, served=None):
        return ()

    def next_field_effect_plan_id(self, last_library):
        if not self.ready:
            return None
        index = next(
            (i for i, (_, library) in enumerate(self.ready) if library != last_library),
            0,
        )
        return self.ready.pop(index)

    def get_field_effect(self, plan_id):
        return self.operations[plan_id]


class _Application:
    def __init__(self, shared) -> None:
        self.shared = shared
        self.applied: list[str] = []

    def apply(self, plan_id, _affected_review_case_ids=None):
        with self.shared["guard"]:
            self.shared["active"] += 1
            self.shared["maximum"] = max(self.shared["maximum"], self.shared["active"])
            self.shared["started"].set()
        self.shared["release"].wait(self.shared.get("wait", 1))
        with self.shared["guard"]:
            self.shared["active"] -= 1
        self.applied.append(plan_id)
        return self.shared["repository"].operations[plan_id]

    def resume_admission(self):
        pass

    def begin_drain(self):
        self.shared["drained"].set()

    def run_pending_cleanups(self, limit):
        return 0


class _RecoveryRepository(_Repository):
    def __init__(self) -> None:
        self.plans = [f"plan-{index}" for index in range(205)]
        self.actions = [f"action-{index}" for index in range(205)]
        self.operations = {
            plan_id: SimpleNamespace(
                plan=SimpleNamespace(connection="primary", library="alpha"),
                state="verified",
                failure=None,
                affected_review_case_ids=(),
            )
            for plan_id in self.plans + self.actions
        }

    def pending_field_effect_plan_ids(self, limit, served=None, interrupted=False):
        return tuple(self.plans[:limit])

    def pending_field_effect_action_plan_ids(self, limit, served=None):
        return tuple(self.actions[:limit])

    def next_field_effect_plan_id(self, last_library):
        return None


class _RecoveryApplication:
    def __init__(self, repository) -> None:
        self.repository = repository
        self.cleanups = 205

    def resume_admission(self):
        pass

    def begin_drain(self):
        pass

    def apply(self, plan_id, _affected_review_case_ids=None):
        self.repository.plans.remove(plan_id)
        return self.repository.operations[plan_id]

    def reconcile(self, plan_id, _affected_review_case_ids=None):
        self.repository.actions.remove(plan_id)
        return self.repository.operations[plan_id]

    def run_pending_cleanups(self, limit):
        completed = min(limit, self.cleanups)
        self.cleanups -= completed
        return completed


class _StuckRecoveryRepository(_Repository):
    """Pending plans spanning more than one page, none removed by the store."""

    def __init__(self) -> None:
        self.plans = ["plan-stuck", *(f"plan-{index}" for index in range(150))]
        self.actions: list[str] = []
        self.operations = {
            plan_id: SimpleNamespace(
                plan=SimpleNamespace(connection="primary", library="alpha"),
                state="verified",
                failure=None,
                affected_review_case_ids=(),
            )
            for plan_id in self.plans
        }

    def pending_field_effect_plan_ids(self, limit, served=None, interrupted=False):
        return tuple(self.plans[:limit])

    def pending_field_effect_action_plan_ids(self, limit, served=None):
        return tuple(self.actions[:limit])

    def next_field_effect_plan_id(self, last_library):
        return None


class _StuckRecoveryApplication(_RecoveryApplication):
    """Recovery where named plans always fail and so stay pending forever."""

    def __init__(self, repository, stuck: set[str]) -> None:
        super().__init__(repository)
        self.cleanups = 0
        self.stuck = stuck
        self.attempted: list[str] = []

    def apply(self, plan_id, affected_review_case_ids=None):
        self.attempted.append(plan_id)
        if plan_id in self.stuck:
            raise GuardedApplicationError("authority")
        return super().apply(plan_id, affected_review_case_ids)


class _StallingRecoveryApplication(_RecoveryApplication):
    """Recovery that reports success while leaving every plan pending."""

    def __init__(self, repository) -> None:
        super().__init__(repository)
        self.cleanups = 0

    def apply(self, plan_id, _affected_review_case_ids=None):
        return self.repository.operations[plan_id]


class _PagedRepository:
    def __init__(self, decisions) -> None:
        self.decisions = decisions
        self.suspensions: dict[tuple[str, str, str], tuple[str, int]] = {}
        self.revision = 0
        # What the waiting decisions were evaluated from: None claims nothing,
        # as while a write permission is current.
        self.stamp: str | None = None
        self.whole_reads = 0
        self.case_reads: list[str] = []
        self.retries_asked: list[int] = []
        self.retries_due = 0

    def pending_field_effect_decision_documents(self, limit, after=None):
        self.whole_reads += 1
        values = self.decisions
        if after is not None:
            values = [
                value
                for value in values
                if (value.occurred_at, value.decision_id) > after
            ]
        return tuple(value.to_json() for value in values[:limit])

    def pending_field_effect_case_decision_documents(self, review_case_id):
        self.case_reads.append(review_case_id)
        return tuple(
            value.to_json()
            for value in self.decisions
            if value.review_case_id == review_case_id
        )[:100]

    def field_effect_revision(self):
        return (self.revision, 0)

    def field_effect_waiting_stamp(self):
        return self.stamp

    def field_effect_connection_replan(self, decision_id):
        return None

    def field_effect_readback_pending(self, *_field):
        return False

    def field_effect_readbacks_waiting(self):
        return frozenset()

    def field_effect_exhausted_waiting(self, now):
        return frozenset()

    def pending_field_effect_plan_entries(
        self, per_group, limit, library_order, configured=None
    ):
        def library_of(value) -> str:
            return "beta" if value.occurred_at == 101 else "alpha"

        def order(value) -> tuple[object, ...]:
            library = library_of(value)
            listed = library in library_order
            return (
                not listed,
                listed and library_order.index(library),
                library,
                value.decision_id,
            )

        listed: dict[tuple[str, str], int] = {}
        entries = []
        for value in sorted(self.decisions, key=order):
            library = library_of(value)
            if configured is not None and ("primary", library) not in configured:
                continue
            group = (library, value.destination)
            listed[group] = listed.get(group, 0) + 1
            if per_group is None or listed[group] <= per_group:
                entries.append(
                    (
                        "primary",
                        library,
                        "human",
                        value.destination,
                        value.decision_id,
                        "item",
                    )
                )
        return tuple(entries[:limit])

    def field_effect_plan_documents(self, decision_ids):
        documents = {value.decision_id: value.to_json() for value in self.decisions}
        return {
            decision_id: documents[decision_id]
            for decision_id in decision_ids
            if decision_id in documents
        }

    def prepared_field_effect_decisions(self, decision_ids):
        return frozenset(decision_ids) & {value.decision_id for value in self.decisions}

    def field_effect_plan_row(self, _decision):
        return {"work": "A Work", "authors": "An Author", "sources": ["Hardcover"]}

    def pending_field_effect_decision_counts(self):
        counts: dict[tuple[str, str], int] = {}
        for value in self.decisions:
            library = "beta" if value.occurred_at == 101 else "alpha"
            key = (library, value.destination)
            counts[key] = counts.get(key, 0) + 1
        return tuple(
            {
                "connection": "primary",
                "library": library,
                "origin": "human",
                "destination": destination,
                "count": count,
                "stale_manifest": 0,
            }
            for (library, destination), count in sorted(counts.items())
        )

    def current_field_effect_consent(self, connection, library, destination):
        if library == "alpha":
            raise FieldEffectError("consent")
        return object()

    def field_effect_backup_ready(self, *, fresh=False):
        del fresh
        return True

    def field_effect_permission_readiness_snapshot(self, call):
        return call(self.field_effect_backup_ready(fresh=True))

    def field_effect_activity_page(self, **_query):
        return {
            "events": [],
            "report_documents": {},
            "current_waiting": None,
            "page": 1,
            "page_count": 1,
            "page_size": 25,
            "total": 0,
        }

    def field_effect_activity_summary(self, configured=None):
        self.summary_configured = configured
        return self.field_effect_activity_data(50)

    def grant_field_effect_consent_matrix(self, *arguments):
        raise AssertionError("consent must not be granted before capability proof")

    def suspend_field_effect_capability(
        self,
        *,
        scope,
        connection,
        destination,
        reason,
        changed_at,
    ):
        key = (scope, connection, "" if scope == "connection" else destination)
        current = self.suspensions.get(key)
        if current is not None and current[0] == "unexpected_effect_behavior":
            return ()
        self.suspensions[key] = (reason, changed_at)
        return ()

    def clear_field_effect_capability_suspension(
        self,
        *,
        scope,
        connection,
        destination,
        reason,
        observed_at,
    ):
        key = (scope, connection, destination)
        current = self.suspensions.get(key)
        if current is not None and current[0] == reason and current[1] < observed_at:
            del self.suspensions[key]

    def lift_field_effect_holds(self, now):
        # Every hold here is at its field's first step; the steps themselves
        # are the repository's (tests/unit/test_field_effects.py).
        lifted = [
            key
            for key, (reason, changed_at) in self.suspensions.items()
            if reason == "unexpected_effect_behavior"
            and now - changed_at > FIELD_HOLD_FIRST_SECONDS
        ]
        for key in lifted:
            del self.suspensions[key]
        return len(lifted)

    def next_refused_field_effect_writes(self, libraries, after):
        # Which stopped write a refused field is asked about through is the
        # repository's (tests/unit/test_stopped_write_retry.py).
        return ()

    def revive_due_field_effect_retries(self, now, limit=100):
        # Which stopped writes are due is the repository's
        # (tests/unit/test_stopped_write_retry.py); the pass only asks.
        self.retries_asked.append(now)
        return self.retries_due

    def field_effect_capability_suspension(self, connection, destination):
        connection_value = self.suspensions.get(("connection", connection, ""))
        destination_value = self.suspensions.get(
            ("destination", connection, destination)
        )
        value = connection_value or destination_value
        return None if value is None else value[0]


class _ActivityPagedRepository(_PagedRepository):
    def field_effect_activity_data(self, _limit):
        return {
            "lapsed_consents": [],
            "consented_destinations": [],
            "consented_libraries": [],
            "counts": {},
            "events": [],
            "paused": False,
            "suspensions": [],
        }


class _HoldRepository(_Repository):
    """The record of the owner's answers for one field, as Resume reads it:
    `hold` is the work's connection and library while the record holds an
    answer, `token` that answer, `pending` its open request."""

    def __init__(self) -> None:
        super().__init__()
        self.hold: tuple[str, str] | None = ("primary", "alpha")
        self.token = "first-hold"
        self.pending: tuple[object, ...] | None = None

    def owner_field_resume_context(self, review_case_id, destination):
        return None if self.hold is None else (*self.hold, self.token)

    def request_owner_field_resume(
        self,
        review_case_id,
        destination,
        answer_token,
        scan_id,
        requested_at,
        changed_at,
    ):
        if self.hold is None or answer_token != self.token:
            return False
        self.pending = (
            *self.hold,
            "work",
            destination,
            f"resume-{answer_token}",
            scan_id,
            requested_at,
        )
        return True

    def pending_owner_field_resumes(self, limit, after=None):
        return () if self.pending is None else (self.pending,)

    def complete_owner_field_resume(
        self, connection_name, library_name, item_id, destination, request_id, at
    ):
        # A later answer closes the request, so it completes nothing.
        if self.pending is None or request_id != f"resume-{self.token}":
            return False
        self.hold = None
        self.pending = None
        return True


class _Authority:
    def resolve(self, decision):
        library = "beta" if decision.occurred_at == 101 else "alpha"
        return AuthoritySnapshot(
            connection="primary",
            library=library,
            work_id="work",
            destination="title",
            pre_value="Before",
            decision_value={"kind": "text", "value": "After"},
            target_fingerprint=decision.target_fingerprint,
            target_version="v1",
            dependency_digests=(decision.target_fingerprint,),
            review_case_id=decision.review_case_id,
            source="persisted_review_case",
        )


def _plan_service(decisions, authority=None):
    return ContinuousGuardedApplication(
        _ActivityPagedRepository(decisions),
        {},
        {},
        _Authority() if authority is None else authority,
        (("primary", "alpha"), ("primary", "beta")),
        lambda: 1,
        lambda *_: None,
        activity_only=True,
    )


class _CountingAuthority(_Authority):
    def __init__(self) -> None:
        self.resolved: list[str] = []

    def resolve(self, decision):
        self.resolved.append(decision.decision_id)
        return super().resolve(decision)


_PLAN_ROW = {
    "work": "A Work",
    "authors": "An Author",
    "current": "Before",
    "new": "After",
    "reason": "You chose this value",
    "sources": ["Hardcover"],
}


def _two_libraries(count: int):
    """``count`` decisions, the last in library beta (``occurred_at`` 101)."""
    decisions = _decisions(101)
    return [*decisions[: count - 1], decisions[100]]


def test_permission_readiness_lists_every_change_up_to_the_inline_bound() -> None:
    decisions = _two_libraries(INLINE_ALL)
    authority = _CountingAuthority()

    plan = _plan_service(decisions, authority).activity_permission_readiness()["plan"]

    assert plan["total"] == INLINE_ALL
    # Libraries keep their configured order, so alpha comes before beta.
    assert [(group["library"], group["count"]) for group in plan["groups"]] == [
        ("alpha", INLINE_ALL - 1),
        ("beta", 1),
    ]
    assert sum(len(group["rows"]) for group in plan["groups"]) == INLINE_ALL
    assert sorted(authority.resolved) == sorted(
        value.decision_id for value in decisions
    )
    assert plan["groups"][0] == {
        "library": "alpha",
        "destination": "title",
        "kind": "human",
        "count": INLINE_ALL - 1,
        "rows": [_PLAN_ROW] * (INLINE_ALL - 1),
    }


def test_permission_readiness_shows_examples_past_the_inline_bound() -> None:
    decisions = _two_libraries(INLINE_ALL + 1)
    authority = _CountingAuthority()

    plan = _plan_service(decisions, authority).activity_permission_readiness()["plan"]

    assert plan["total"] == INLINE_ALL + 1
    assert [
        (group["library"], group["count"], len(group["rows"]))
        for group in plan["groups"]
    ] == [("alpha", INLINE_ALL, EXAMPLES_PER_GROUP), ("beta", 1, 1)]
    assert len(authority.resolved) == EXAMPLES_PER_GROUP + 1


def test_permission_readiness_bounds_the_rows_it_resolves() -> None:
    groups = INLINE_ROWS // EXAMPLES_PER_GROUP + 3

    class Repository(_ActivityPagedRepository):
        def pending_field_effect_decision_counts(self):
            return tuple(
                {
                    "connection": "primary",
                    "library": f"library-{index:03d}",
                    "origin": "human",
                    "destination": "title",
                    "count": 10,
                    "stale_manifest": 0,
                }
                for index in range(groups)
            )

        def pending_field_effect_plan_entries(
            self, per_group, limit, library_order, configured=None
        ):
            assert (per_group, limit) == (
                EXAMPLES_PER_GROUP,
                EXAMPLES_PER_GROUP * groups,
            )
            return tuple(
                (
                    "primary",
                    f"library-{index:03d}",
                    "human",
                    "title",
                    self.decisions[0].decision_id,
                    "item",
                )
                for index in range(groups)
                for _ in range(EXAMPLES_PER_GROUP)
            )

    authority = _CountingAuthority()
    service = ContinuousGuardedApplication(
        Repository(_decisions(1)),
        {},
        {},
        authority,
        # Only configured libraries' prepared work is offered (#2605).
        tuple(("primary", f"library-{index:03d}") for index in range(groups)),
        lambda: 1,
        lambda *_: None,
        activity_only=True,
    )

    plan = service.activity_permission_readiness()["plan"]

    assert plan["total"] == 10 * groups
    rows = [len(group["rows"]) for group in plan["groups"]]
    assert sum(rows) == INLINE_ROWS == len(authority.resolved)
    # Later groups carry their count only.
    assert rows[-3:] == [0, 0, 0]
    assert all(group["count"] == 10 for group in plan["groups"])


def test_permission_readiness_with_nothing_prepared_has_an_empty_plan() -> None:
    authority = _CountingAuthority()

    readiness = _plan_service([], authority).activity_permission_readiness()

    assert readiness["plan"] == {"total": 0, "groups": []}
    assert authority.resolved == []


def test_activity_projection_runs_inside_the_injected_read_snapshot() -> None:
    events: list[str] = []

    class Repository(_ActivityPagedRepository):
        def field_effect_backup_ready(self, *, fresh=False):
            assert fresh is False
            events.append("backup")
            return True

        def field_effect_activity_page(self, **query):
            events.append("page")
            return super().field_effect_activity_page(**query)

    def snapshot(call):
        events.append("snapshot_enter")
        result = call()
        events.append("snapshot_exit")
        return result

    service = ContinuousGuardedApplication(
        Repository([]),
        {},
        {},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
        activity_only=True,
        activity_snapshot=snapshot,
    )

    service.activity()

    assert events == ["snapshot_enter", "page", "snapshot_exit"]


def test_activity_reader_serializes_overlapping_requests() -> None:
    first_snapshot_entered = threading.Event()
    release_first_snapshot = threading.Event()
    later_reader_access = threading.Event()
    snapshot_guard = threading.Lock()
    snapshot_calls = 0
    errors: list[BaseException] = []

    class Repository(_ActivityPagedRepository):
        def field_effect_activity_transitions(self, event_id, after_sequence=None):
            later_reader_access.set()
            return ()

    def snapshot(call):
        nonlocal snapshot_calls
        with snapshot_guard:
            snapshot_calls += 1
            call_number = snapshot_calls
        if call_number == 1:
            first_snapshot_entered.set()
            assert release_first_snapshot.wait(1)
        else:
            later_reader_access.set()
        return call()

    service = ContinuousGuardedApplication(
        Repository([]),
        {},
        {},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
        activity_only=True,
        activity_snapshot=snapshot,
    )

    def run(call) -> None:
        try:
            call()
        except BaseException as error:
            errors.append(error)

    first = threading.Thread(target=lambda: run(service.activity))
    second = threading.Thread(target=lambda: run(service.activity))
    transitions = threading.Thread(
        target=lambda: run(lambda: service.activity_transitions("event-1"))
    )
    first.start()
    assert first_snapshot_entered.wait(1)
    second.start()
    transitions.start()

    assert not later_reader_access.wait(0.05)
    release_first_snapshot.set()
    for thread in (first, second, transitions):
        thread.join(1)

    assert not errors
    assert snapshot_calls == 2
    assert later_reader_access.is_set()
    assert not any(thread.is_alive() for thread in (first, second, transitions))


class _FileRepository(_ActivityPagedRepository):
    def __init__(self, decisions) -> None:
        super().__init__(decisions)
        self.snapshots: list[str] = []

    def field_effect_write_plan_snapshot(self, call, _cancelled):
        self.snapshots.append("enter")
        try:
            return call()
        finally:
            self.snapshots.append("exit")


def _file_service(repository, authority=None, *, clock=lambda: 7):
    return ContinuousGuardedApplication(
        repository,
        {},
        {},
        _Authority() if authority is None else authority,
        (("primary", "alpha"), ("primary", "beta")),
        clock,
        lambda *_: (_ for _ in ()).throw(AssertionError("no scan is requested")),
        activity_only=True,
    )


def _drain(stream) -> bytes:
    chunks = []
    try:
        while (chunk := stream.next_chunk()) is not None:
            chunks.append(chunk)
    finally:
        stream.close()
    return b"".join(chunks)


def test_write_plan_file_lists_every_change_in_snapshots_that_end() -> None:
    repository = _FileRepository(_two_libraries(3))
    released: list[str] = []

    stream = _file_service(repository).activity_write_plan_file(
        "json", lambda: False, {"alpha": "Alpha books", "beta": "Beta books"}
    )
    stream.when_closed(lambda: released.append("released"))
    body = _drain(stream)

    document = json.loads(body)
    assert document["total"] == document["listed"] == 3
    assert (document["truncated"], document["unreadable"], document["made_at"]) == (
        False,
        0,
        7,
    )
    assert document["changed"] == 0
    # Configured library order first, so alpha's rows precede beta's.
    assert [row["library"] for row in document["changes"]] == [
        "Alpha books",
        "Alpha books",
        "Beta books",
    ]
    assert document["changes"][0] == {
        "library": "Alpha books",
        "work": "A Work",
        "authors": "An Author",
        "field": "Title",
        "chosen_by": "You",
        "current_value": "Before",
        "new_value": "After",
        "reason": "You chose this value",
        "sources": ["Hardcover"],
    }
    assert body.count(b"\n") == 3 + 1
    # The list is one snapshot and the rows another, each ended.
    assert repository.snapshots == ["enter", "exit"] * 2
    assert released == ["released"]


def test_write_plan_file_leaves_out_a_removed_librarys_changes() -> None:
    """The file, like the panel beside it, totals and lists only the
    libraries configured in Settings: `beta` was removed (#2605)."""
    repository = _FileRepository(_two_libraries(3))
    service = ContinuousGuardedApplication(
        repository,
        {},
        {},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 7,
        lambda *_: (_ for _ in ()).throw(AssertionError("no scan is requested")),
        activity_only=True,
    )
    document = json.loads(
        _drain(
            service.activity_write_plan_file(
                "json", lambda: False, {"alpha": "Alpha books", "beta": "Beta books"}
            )
        )
    )
    assert document["total"] == document["listed"] == 2
    assert [row["library"] for row in document["changes"]] == [
        "Alpha books",
        "Alpha books",
    ]


def test_both_plans_ask_the_store_for_the_configured_pairs_only() -> None:
    """A removed connection can hold a library of a configured library's name.
    The inline plan and the file pass the exact (connection, library) pairs,
    so the store leaves those changes out before it groups or limits (#2605).
    """

    class Recording(_FileRepository):
        def __init__(self, decisions) -> None:
            super().__init__(decisions)
            self.asked: list[object] = []

        def pending_field_effect_plan_entries(
            self, per_group, limit, library_order, configured=None
        ):
            self.asked.append(configured)
            return super().pending_field_effect_plan_entries(
                per_group, limit, library_order, configured
            )

    repository = Recording(_two_libraries(3))
    service = _file_service(repository)
    plan = service.activity_permission_readiness()["plan"]
    _drain(service.activity_write_plan_file("json", lambda: False, {}))

    pairs = (("primary", "alpha"), ("primary", "beta"))
    assert repository.asked == [pairs, pairs]
    assert plan["total"] == 3


def test_write_plan_file_sends_nothing_inside_a_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each snapshot is bounded and has ended before its rows are sent."""
    monkeypatch.setattr(continuous_field_effects, "CLOSING_CHECK_ROWS", 2)
    repository = _FileRepository(_decisions(5))
    sent: list[tuple[int, str]] = []
    service = _file_service(repository)

    def emit(chunk: bytes) -> None:
        sent.append((chunk.count(b"\n"), repository.snapshots[-1]))

    service._write_plan_file("json", emit, lambda: False, {})

    # The head, three chunks of at most two rows, the summary: none of them
    # sent while a snapshot was open.
    assert sent == [(1, "exit"), (2, "exit"), (2, "exit"), (1, "exit"), (0, "exit")]
    assert repository.snapshots == ["enter", "exit"] * 4

    # A snapshot that has worked its time takes no further row.
    monkeypatch.setattr(continuous_field_effects, "CHUNK_SNAPSHOT_SECONDS", 0)
    repository.snapshots.clear()
    sent.clear()
    service._write_plan_file("json", emit, lambda: False, {})
    assert [rows for rows, _ in sent] == [1, 1, 1, 1, 1, 1, 0]
    assert repository.snapshots == ["enter", "exit"] * 6


def test_write_plan_file_sends_no_chunk_whose_rows_were_all_left_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(continuous_field_effects, "CLOSING_CHECK_ROWS", 2)
    decisions = _decisions(4)
    moved = {value.decision_id for value in decisions[:2]}

    class Repository(_FileRepository):
        def prepared_field_effect_decisions(self, decision_ids):
            return super().prepared_field_effect_decisions(decision_ids) - moved

    class SkippingAuthority(_Authority):
        def resolve(self, decision):
            raise FieldEffectError("authority_binding")

    repository = Repository(decisions)
    sent: list[bytes] = []
    checks: list[int] = []

    def cancelled() -> bool:
        checks.append(len(sent))
        return False

    _file_service(repository, SkippingAuthority())._write_plan_file(
        "json", sent.append, cancelled, {}
    )

    # An all-changed chunk and an all-unreadable one: the head and the
    # summary only, and the stop check still ran before each chunk.
    assert len(sent) == 2 and b"" not in sent
    summary = json.loads(b"".join(sent))
    assert (summary["changed"], summary["unreadable"], summary["changes"]) == (2, 2, [])
    assert checks == [1, 1]
    assert repository.snapshots == ["enter", "exit"] * 3


@pytest.mark.parametrize("format", ("csv", "json"), ids=("csv", "json"))
def test_write_plan_file_leaves_out_a_change_that_moved_and_counts_it(
    format: PlanFormat,
) -> None:
    """Listed, then no longer prepared when its rows are read: left out and
    counted as changed, never as unreadable."""
    decisions = _decisions(4)

    class Repository(_FileRepository):
        def prepared_field_effect_decisions(self, decision_ids):
            return super().prepared_field_effect_decisions(decision_ids) - {
                decisions[1].decision_id
            }

    class SkippingAuthority(_Authority):
        def resolve(self, decision):
            if decision.decision_id == decisions[2].decision_id:
                raise FieldEffectError("authority_binding")
            return super().resolve(decision)

    body = _drain(
        _file_service(
            Repository(decisions), SkippingAuthority()
        ).activity_write_plan_file(format, lambda: False, {})
    )

    if format == "json":
        document = json.loads(body)
        assert len(document["changes"]) == document["listed"] == 2
        assert (document["total"], document["unreadable"], document["changed"]) == (
            4,
            1,
            1,
        )
        # Every listed entry is accounted for, so nothing was cut short.
        assert document["truncated"] is False
    else:
        lines = body.decode("utf-8-sig").split("\r\n")
        assert lines[3:] == [
            '"1 prepared change was not listed because it could not be read."',
            '"1 prepared change was not listed because it changed while this '
            'file was being made."',
            "",
        ]


def test_write_plan_file_counts_an_unreadable_change_and_says_so() -> None:
    decisions = _two_libraries(2)

    class SkippingAuthority(_Authority):
        def resolve(self, decision):
            if decision.decision_id == decisions[0].decision_id:
                raise FieldEffectError("authority_binding")
            return super().resolve(decision)

    body = _drain(
        _file_service(
            _FileRepository(decisions), SkippingAuthority()
        ).activity_write_plan_file("csv", lambda: False, {})
    )

    lines = body.decode("utf-8-sig").split("\r\n")
    assert lines[0].startswith('"Library","Work"')
    assert len([line for line in lines if line.startswith('"beta"')]) == 1
    assert '"1 prepared change was not listed because it could not be read."' in lines


def test_write_plan_file_stops_when_the_application_closes() -> None:
    closing = threading.Event()

    class Repository(_FileRepository):
        def field_effect_plan_documents(self, decision_ids):
            closing.set()
            return super().field_effect_plan_documents(decision_ids)

    repository = Repository(_decisions(CLOSING_CHECK_ROWS + 1))
    stream = _file_service(repository).activity_write_plan_file(
        "csv", closing.is_set, {}
    )

    with pytest.raises(GuardedApplicationError, match="^unavailable$"):
        _drain(stream)
    # The list and the first chunk were read; both snapshots ended.
    assert repository.snapshots == ["enter", "exit"] * 2


def test_write_plan_file_storage_fault_reaches_the_consumer_after_the_head() -> None:
    class Repository(_FileRepository):
        def field_effect_plan_documents(self, _decision_ids):
            raise FieldEffectError("persistence")

    stream = _file_service(Repository(_decisions(2))).activity_write_plan_file(
        "json", lambda: False, {}
    )
    try:
        assert stream.next_chunk() == b'{"changes":[\n'
        with pytest.raises(FieldEffectError, match="^persistence$"):
            stream.next_chunk()
    finally:
        stream.close()


def test_write_plan_file_refuses_an_unknown_format() -> None:
    with pytest.raises(GuardedApplicationError, match="^activity_query$"):
        _file_service(_FileRepository([])).activity_write_plan_file(
            cast("PlanFormat", "xlsx"), lambda: False, {}
        )


def test_plan_binding_race_is_unlisted_but_storage_fault_propagates() -> None:
    repository = _ActivityPagedRepository(_decisions(1))

    def service(authority):
        return ContinuousGuardedApplication(
            repository,
            {},
            {},
            authority,
            (("primary", "alpha"),),
            lambda: 1,
            lambda *_: None,
            activity_only=True,
        )

    class RaisingAuthority:
        def __init__(self, code: str) -> None:
            self.code = code

        def resolve(self, _decision):
            raise FieldEffectError(self.code)

    plan = service(
        RaisingAuthority("authority_binding")
    ).activity_permission_readiness()["plan"]
    # The change is still counted; only its example is missing.
    assert plan == {
        "total": 1,
        "groups": [
            {
                "library": "alpha",
                "destination": "title",
                "kind": "human",
                "count": 1,
                "rows": [],
            }
        ],
    }
    with pytest.raises(FieldEffectError, match="^persistence$"):
        service(RaisingAuthority("persistence")).activity_permission_readiness()


class _Planner:
    def __init__(self) -> None:
        self.planned: list[str] = []

    def plan(self, decision, **values):
        self.planned.append(decision.decision_id)
        return object()


class _AllowedCapability:
    def observe(self, probe):
        return SimpleNamespace(category="allowed", digest="a" * 64)


class _DeniedCapability:
    def observe(self, probe):
        return SimpleNamespace(category="insufficient_permission", digest="b" * 64)


class _MixedCapability:
    def observe(self, probe):
        category = "field_unavailable" if probe.destination == "subtitle" else "allowed"
        return SimpleNamespace(category=category, digest="c" * 64)


class _ConnectionUnavailableCapability:
    def observe(self, _):
        return SimpleNamespace(category="connection_unavailable", digest="d" * 64)


@pytest.mark.parametrize("method_name", ("apply", "reconcile"))
@pytest.mark.parametrize(
    ("affected_review_case_ids", "expected_announcements"),
    (
        (
            ("case-b", "case-a", "case-b"),
            [("activity", None), ("library", "case-a"), ("library", "case-b")],
        ),
        ((), []),
    ),
)
def test_guarded_suspension_commit_flushes_affected_cases_before_propagating(
    method_name, affected_review_case_ids, expected_announcements
) -> None:
    plan = FieldEffectPlan.create(
        connection="primary",
        library="alpha",
        work_id="work",
        destination="title",
        pre_value="Before",
        desired_value="After",
        target_fingerprint="a" * 64,
        target_version="v1",
        dependency_digests=("a" * 64,),
        authority=EffectAuthority(
            decision_id="human_decision_" + "b" * 64,
            review_case_id="review_case_" + "c" * 64,
            target_fingerprint="a" * 64,
            source="fake_service",
            origin="human",
            outcome="candidate",
            policy_identity=None,
            qualification_identity=None,
        ),
        consent=EffectConsent.create(
            connection="primary",
            library="alpha",
            destination="title",
            envelope_identity="d" * 64,
            granted_at=0,
        ),
        capability_digest="e" * 64,
        created_at=0,
    )

    class Repository:
        def __init__(self) -> None:
            self.operation = SimpleNamespace(
                plan=plan,
                state="planned" if method_name == "apply" else "reconciling",
                failure=None,
                affected_review_case_ids=(),
            )
            self.suspension_committed = False

        def field_effect_readback_pending(self, *_field):
            return False

        def field_effect_authority_held(self, _decision_id):
            return True

        def get_field_effect(self, _plan_id):
            return self.operation

        def field_effect_restore_refused(self, _plan):
            return False

        def field_effect_deferred(self, _plan_id):
            return False

        def field_effect_capability_suspension(self, *_):
            return None

        def suspend_field_effect_capability(self, **_):
            self.suspension_committed = True
            return affected_review_case_ids

        def transition_field_effect(self, *_):
            raise GuardedApplicationError("after_suspension")

        def claim_next_field_effect_action(self, *_):
            return (
                None
                if method_name == "apply"
                else {"kind": "targeted_read", "plan_id": "plan"}
            )

        def complete_field_effect_reconciliation(self, *_):
            raise GuardedApplicationError("after_suspension")

    class Target:
        def read(self, _plan):
            raise TargetServiceUnavailable("destination")

        def apply(self, _plan):
            raise AssertionError("capability preclaim must stop before apply")

    repository = Repository()
    guarded = GuardedFieldApplication(
        repository,
        Target(),
        SimpleNamespace(ready=lambda _: True),
        SimpleNamespace(
            observe=lambda _: SimpleNamespace(
                category="field_unavailable", digest="capability"
            )
        ),
        SimpleNamespace(current=lambda _: True),
        SimpleNamespace(current=lambda _: True),
        SimpleNamespace(current=lambda _: True),
        SimpleNamespace(),
        SimpleNamespace(),
        lambda: 1,
    )
    service = ContinuousGuardedApplication(
        repository,
        {("primary", "alpha"): guarded},
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )
    announcements: list[tuple[str, str | None]] = []
    service.attach_updates(
        lambda topic, case_id: announcements.append((topic, case_id))
    )

    with pytest.raises(GuardedApplicationError, match="after_suspension"):
        getattr(service, method_name)("plan")

    assert repository.suspension_committed
    assert repository.operation.affected_review_case_ids == ()
    assert announcements == expected_announcements

    if affected_review_case_ids:

        def failing_update(*_: object) -> None:
            raise RuntimeError("flush")

        service.attach_updates(failing_update)
        with pytest.raises(GuardedApplicationError, match="after_suspension"):
            getattr(service, method_name)("plan")


def test_preplan_cover_authority_drift_retires_the_selected_consideration() -> None:
    selected = {"kind": "cover", "value": "cover_" + "f" * 64}
    idempotency_digest = hashlib.sha256(b"preplan-cover-drift").hexdigest()
    request = {
        "actor": "owner",
        "application": "apply",
        "destination": "cover",
        "idempotency_digest": idempotency_digest,
        "outcome": "accept",
        "proposal_id": "review_proposal_" + "a" * 64,
        "review_case_id": "review_case_" + "b" * 64,
        "selected_value": selected,
        "target_fingerprint": "c" * 64,
        "cause": None,
        "offered_alternatives_digest": "0" * 64,
    }
    request_digest = hashlib.sha256(
        json.dumps(
            request, ensure_ascii=True, separators=(",", ":"), sort_keys=True
        ).encode()
    ).hexdigest()
    decision_id = (
        "human_decision_"
        + hashlib.sha256(
            json.dumps(
                {"occurred_at": 101, "request_digest": request_digest},
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            ).encode()
        ).hexdigest()
    )
    decision = HumanDecision(
        decision_id,
        request["review_case_id"],
        request["proposal_id"],
        request["target_fingerprint"],
        "cover",
        "owner",
        "accept",
        selected,
        idempotency_digest,
        request_digest,
        101,
        "apply",
        "0" * 64,
    )

    class Repository(_PagedRepository):
        retired: list[tuple[str, int]] = []

        def retire_stale_cover_decision(self, decision_id, changed_at):
            self.retired.append((decision_id, changed_at))
            return True

    class DriftedAuthority:
        def resolve(self, _decision):
            raise FieldEffectError("authority_binding")

    repository = Repository([decision])
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "beta"): _Planner()},
        ),
        {("primary", "beta"): _AllowedCapability()},
        DriftedAuthority(),
        (("primary", "beta"),),
        lambda: 102,
        lambda *_: None,
    )

    assert 0 == service.schedule()
    assert repository.retired == [(decision.decision_id, 102)]

    class FaultedAuthority:
        def resolve(self, _decision):
            raise FieldEffectError("persistence")

    faulted = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "beta"): _Planner()},
        ),
        {("primary", "beta"): _AllowedCapability()},
        FaultedAuthority(),
        (("primary", "beta"),),
        lambda: 103,
        lambda *_: None,
    )

    # Drift retires the selection; a storage fault must not. It says nothing
    # about the binding, so it propagates rather than writing a stale cover
    # event and swallowing itself.
    with pytest.raises(FieldEffectError) as raised:
        faulted.schedule()
    assert raised.value.code == "persistence"
    assert repository.retired == [(decision.decision_id, 102)]


def test_a_cover_revive_refused_for_pending_cleanup_is_scheduled_once_it_completes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A superseded cover's revive waits for its own cleanup, and the lane plans
    it again on the first pass after that cleanup completes (#1415)."""
    pending = [True]

    class Repository(_PagedRepository):
        def current_field_effect_consent(self, *_context):
            return object()

        def field_effect_cleanup_pending(self, plan_id):
            assert plan_id == "plan-cover"
            return pending[0]

        def pending_field_effect_action_plan_ids(self, _limit, served=None):
            return ()

        def next_field_effect_plan_id(self, _last_library):
            return None

    class CoverAuthority(_Authority):
        def resolve(self, decision):
            return replace(super().resolve(decision), destination="cover")

    class RefusedRevive(_Planner):
        def plan(self, decision, **values):
            super().plan(decision, **values)
            return SimpleNamespace(
                state="superseded",
                plan=SimpleNamespace(plan_id="plan-cover", destination="cover"),
            )

        def run_pending_cleanups(self, limit):
            return 0

    repository = Repository(_decisions(1))
    planner = RefusedRevive()
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): planner},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        CoverAuthority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )
    decision_id = repository.decisions[0].decision_id
    service._run_until_idle()
    assert planner.planned == [decision_id]
    for _ in range(3):
        service._run_until_idle()
    assert planner.planned == [decision_id]
    pending[0] = False
    service._run_until_idle()
    assert planner.planned == [decision_id] * 2
    for _ in range(3):
        service._run_until_idle()
    assert planner.planned == [decision_id] * 2
    assert _walk_causes(capsys) == ["start", "cleanup"]


def _bindable_f20_decision(occurred_at: int) -> AutomaticDecision:
    return AutomaticDecision.create(
        review_case_id="review_case_" + f"{occurred_at:064x}",
        report_id="report_" + f"{occurred_at:064x}",
        proposal_set_id="proposal_set_" + f"{occurred_at:064x}",
        proposal_id="review_proposal_" + f"{occurred_at:064x}",
        target_fingerprint="b" * 64,
        destination="genres",
        outcome="keep_current",
        candidate_id=None,
        resolved_policy_id="resolved_policy_" + "6" * 64,
        policy_generation=1,
        rule_id="shadow_rule_" + "7" * 64,
        policy_category="genres",
        policy_option="fill_empty",
        qualification_manifest_sha256=F20_QUALIFICATION_CANDIDATE_SHA256,
        source_outcome_id="shadow_outcome_" + f"{occurred_at:064x}",
        bundle_id=None,
        occurred_at=occurred_at,
    )


@pytest.mark.parametrize("error_code", ("authority_binding", "persistence"))
def test_unbindable_decision_is_named_and_stepped_over_not_left_to_starve(
    error_code: str,
) -> None:
    wedged = _bindable_f20_decision(1)
    following = _bindable_f20_decision(101)

    class Repository(_ActivityPagedRepository):
        failing = True
        attempts = 0

        def record_current_field_effect_no_change(self, decision, _changed_at):
            if decision.decision_id == wedged.decision_id:
                self.attempts += 1
                if self.failing:
                    raise FieldEffectError(error_code)
                return True
            return False

        def pending_field_effect_decision_counts(self):
            return ()

    repository = Repository([wedged, following])
    planner = _Planner()
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "beta"): planner},
        ),
        {("primary", "beta"): _AllowedCapability()},
        _Authority(),
        (("primary", "beta"),),
        lambda: 1,
        lambda *_: None,
    )

    # The pending order is one union across every library, so a decision that
    # cannot bind must not hold the decisions behind it hostage.
    if error_code == "persistence":
        with pytest.raises(FieldEffectError, match="persistence"):
            service.schedule()
        assert planner.planned == []
        repository.failing = False
        assert service.schedule() == 1
        assert repository.attempts == 2
        assert planner.planned == [following.decision_id]
        return
    transitions: list[tuple[str, object]] = []
    service.attach_updates(
        lambda topic, _: transitions.append((topic, service.activity()["last_failure"]))
    )
    assert 1 == service.schedule()
    assert [following.decision_id] == planner.planned
    assert "authority_binding" == service.activity()["last_failure"]
    # The following, unrelated candidate succeeded but did not recover the
    # rejected decision. Its diagnostic transition must still be observable.
    assert ("activity", "authority_binding") in transitions
    assert service.schedule() == 0
    assert repository.attempts == 1
    repository.failing = False
    service.wake()
    service.schedule()
    assert repository.attempts == 2
    assert service.activity()["last_failure"] is None
    assert transitions[-1] == ("activity", None)


def test_return_to_automatic_releases_only_after_current_scan_completes() -> None:
    class ReleaseRepository(_HoldRepository):
        def __init__(self) -> None:
            super().__init__()
            self.decisions = _decisions(1)

        def pending_field_effect_decision_documents(self, limit, after=None):
            values = self.decisions
            if after is not None:
                values = [
                    value
                    for value in values
                    if (value.occurred_at, value.decision_id) > after
                ]
            return tuple(value.to_json() for value in values[:limit])

        def current_field_effect_consent(self, *_context):
            if self.hold is not None:
                raise FieldEffectError("consent")
            return object()

        def suspend_field_effect_capability(self, **_values):
            return ()

        def clear_field_effect_capability_suspension(self, **_values):
            return None

        def field_effect_capability_suspension(self, *_context):
            return None

    repository = ReleaseRepository()
    planner = _Planner()
    scans = []
    progress = SimpleNamespace(
        scan_id="review_scan",
        state="processing",
        rescan_requested=False,
        updated_at=10,
    )
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): planner},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *context: scans.append(context) or progress,  # type: ignore[func-returns-value]  # reason: deliberate `append(...) or value` idiom - the recorded call is the point and `append` returning `None` is what lets `progress` be the result.
        scan_progress=lambda *_: progress,
    )
    service.return_to_automatic("review_case", "title")
    assert repository.hold is not None
    assert scans == [("primary", "alpha")]
    service.schedule()
    assert repository.hold is not None
    assert planner.planned == []
    progress.state = "completed"
    progress.updated_at = 11
    service.schedule()
    assert repository.hold is None
    assert planner.planned == [repository.decisions[0].decision_id]


def test_return_to_automatic_recovers_the_persisted_request_after_restart() -> None:
    repository = _HoldRepository()
    progress = SimpleNamespace(
        scan_id="review_scan",
        state="processing",
        rescan_requested=False,
        updated_at=10,
    )
    configured = (("primary", "alpha"),)
    first = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {configured[0]: _Planner()},
        ),
        {configured[0]: _AllowedCapability()},
        _Authority(),
        configured,
        lambda: 1,
        lambda *_: progress,
        scan_progress=lambda *_: progress,
    )
    first.return_to_automatic("review_case", "title")
    progress.state = "completed"
    progress.updated_at = 11
    restarted = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {configured[0]: _Planner()},
        ),
        {configured[0]: _AllowedCapability()},
        _Authority(),
        configured,
        lambda: 2,
        lambda *_: progress,
        scan_progress=lambda *_: progress,
    )

    restarted.schedule()

    assert repository.hold is None


@pytest.mark.parametrize(
    ("requested", "identities"),
    (
        ([10] * 101, range(101)),
        # The page ends in a later request whose identity sorts first.
        ([9] * 99 + [10, 10], (*range(1, 100), 0, 100)),
    ),
    ids=("one_second", "later_last_request"),
)
def test_pending_return_paging_reaches_completed_request_after_first_hundred(
    requested: list[int], identities: Sequence[int]
) -> None:
    repository = _HoldRepository()
    repository.pending = None
    rows = tuple(
        (
            "primary",
            "alpha",
            f"work-{index:03d}",
            "title",
            f"resume-{identity:03d}",
            "review_scan",
            requested_at,
        )
        for index, (requested_at, identity) in enumerate(
            zip(requested, identities, strict=True)
        )
    )
    cleared = []

    def pending(limit, after=None):
        selected = rows
        if after is not None:
            selected = tuple(row for row in rows if (row[6], row[4]) > after)
        return selected[:limit]

    repository.pending_owner_field_resumes = pending  # type: ignore[method-assign]  # reason: deliberate per-instance stub of the double's method for this case.
    repository.complete_owner_field_resume = (  # type: ignore[method-assign]  # reason: deliberate per-instance stub of the double's method for this case.
        lambda connection, library, item, destination, request_id, at: (
            cleared.append(item) or True  # type: ignore[func-returns-value]  # reason: deliberate `append(...) or value` idiom - the recorded call is the point and `append` returning `None` is what lets True be the result.
        )
    )
    progress = SimpleNamespace(
        scan_id="review_scan",
        state="processing",
        rescan_requested=False,
        updated_at=10,
    )
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 200,
        lambda *_: progress,
        scan_progress=lambda *_: progress,
    )

    service.schedule()
    progress.state = "completed"
    progress.updated_at = 11
    service.schedule()

    assert cleared == ["work-100"]


def test_pending_return_for_removed_library_does_not_block_scheduler() -> None:
    repository = _HoldRepository()
    repository.pending = (
        "primary",
        "removed",
        "work",
        "title",
        "resume-first-hold",
        "review_scan",
        10,
    )
    reads = []
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 20,
        lambda *_: SimpleNamespace(),
        scan_progress=lambda *context: reads.append(context),
    )

    service.schedule()

    assert reads == []
    assert repository.hold is not None


def test_failed_or_superseded_scan_never_releases_manual_hold() -> None:
    repository = _HoldRepository()
    progress = SimpleNamespace(
        scan_id="review_scan",
        state="completed_with_failures",
        rescan_requested=False,
        updated_at=10,
    )
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: progress,
        scan_progress=lambda *_: progress,
    )
    service.return_to_automatic("review_case", "title")
    service.schedule()
    assert repository.hold is not None
    progress.state = "completed"
    progress.rescan_requested = True
    progress.updated_at = 11
    service.schedule()
    assert repository.hold is not None


def _resuming_service(repository, progress) -> ContinuousGuardedApplication:
    return ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 20,
        lambda *_: progress,
        scan_progress=lambda *_: progress,
    )


def test_a_scan_that_states_no_time_neither_starts_nor_finishes_a_resume() -> None:
    """When a scan ran is what ties it to the request, so one that does not
    say is refused as the request's scan and never completes one."""
    progress = SimpleNamespace(
        scan_id="review_scan", state="completed", rescan_requested=False
    )
    repository = _HoldRepository()
    service = _resuming_service(repository, progress)
    with pytest.raises(GuardedApplicationError, match="scan"):
        service.return_to_automatic("review_case", "title")
    assert repository.pending is None

    repository.pending = (
        *("primary", "alpha", "work", "title"),
        *("resume-first-hold", "review_scan", 10),
    )
    service.schedule()
    assert repository.hold is not None


@pytest.mark.parametrize("shape", (list, lambda row: (*row, "more")), ids=("list", "8"))
def test_a_malformed_open_resume_is_a_storage_fault(shape) -> None:
    repository = _HoldRepository()
    repository.pending = shape(
        ("primary", "alpha", "work", "title", "resume-first-hold", "review_scan", 10)
    )
    service = _resuming_service(repository, SimpleNamespace())
    with pytest.raises(GuardedApplicationError, match="persistence"):
        service.schedule()


def test_later_manual_hold_cannot_be_released_by_older_scan() -> None:
    repository = _HoldRepository()
    progress = SimpleNamespace(
        scan_id="review_scan",
        state="processing",
        rescan_requested=False,
        updated_at=10,
    )
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: progress,
        scan_progress=lambda *_: progress,
    )
    service.return_to_automatic("review_case", "title")
    repository.token = "later-hold"
    progress.state = "completed"
    progress.updated_at = 11
    service.schedule()
    assert repository.hold is not None


def test_scan_callback_failures_are_bounded_and_leave_the_hold_active() -> None:
    repository = _HoldRepository()

    def failed_request(*_):
        raise RuntimeError("private failure")

    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        failed_request,
    )
    with pytest.raises(GuardedApplicationError, match="scan"):
        service.return_to_automatic("review_case", "title")
    assert repository.hold is not None

    progress = SimpleNamespace(
        scan_id="review_scan",
        state="processing",
        rescan_requested=False,
        updated_at=10,
    )
    failing = [True]

    def read_progress(*_):
        if failing[0]:
            raise RuntimeError("private failure")
        return progress

    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: progress,
        scan_progress=read_progress,
    )
    service.return_to_automatic("review_case", "title")
    with pytest.raises(GuardedApplicationError, match="scan"):
        service.schedule()
    assert repository.hold is not None
    failing[0] = False
    progress.state = "completed"
    progress.updated_at = 11
    service.schedule()
    assert repository.hold is None


def test_enable_refuses_read_only_capability_before_granting_consent() -> None:
    decision = _decisions(1)[0]
    repository = _PagedRepository([decision])
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _DeniedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )
    with pytest.raises(GuardedApplicationError, match="capability"):
        service.enable((("alpha", ("title",)),))
    assert set(repository.suspensions.values()) == {("insufficient_permission", 1)}


def test_enable_grants_only_field_locally_eligible_destinations() -> None:
    decision = _decisions(1)[0]

    class Repository(_PagedRepository):
        def __init__(self):
            super().__init__([decision])
            self.grants = None
            self.backup_checks = []

        def field_effect_backup_ready(self, *, fresh=False):
            self.backup_checks.append(fresh)
            return True

        def grant_field_effect_consent_matrix(self, *arguments):
            self.grants = arguments

        def field_effect_activity_data(self, _):
            return {
                "lapsed_consents": [],
                "cleanup": {"pending": 0, "exhausted": 0},
                "suspensions": [],
            }

    repository = Repository()
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _MixedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )
    eligible = tuple(sorted(set(SUPPORTED_DESTINATIONS) - {"subtitle"}))
    service.enable((("alpha", eligible),))
    assert repository.grants is not None
    assert repository.backup_checks == [True]
    assert "subtitle" not in repository.grants[1][0][1]
    assert repository.grants == ("primary", (("alpha", eligible),), 1)


def test_enable_rejects_a_stale_visible_destination_subset() -> None:
    decision = _decisions(1)[0]

    class Repository(_PagedRepository):
        def __init__(self):
            super().__init__([decision])
            self.grants = None

        def grant_field_effect_consent_matrix(self, *arguments):
            self.grants = arguments

    repository = Repository()
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _MixedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )

    with pytest.raises(GuardedApplicationError, match="capability"):
        service.enable((("alpha", ("title",)),))

    assert repository.grants is None


@pytest.mark.parametrize(
    "grants",
    ((), (("alpha",),), (("gamma", ("title",)),), (("alpha", ["title"]),)),
    ids=("none", "no_destinations", "unconfigured_library", "destination_list"),
)
def test_enable_refuses_malformed_grants_as_consent(grants) -> None:
    service = _readiness_service(_PagedRepository(_decisions(1)), _Authority())
    with pytest.raises(GuardedApplicationError) as raised:
        service.enable(grants)
    assert raised.value.code == "consent"


def test_enable_observes_the_capability_again_after_activity_read_it() -> None:
    """Activity may show a readiness up to 30 seconds old; consent never
    rests on it."""
    service = _readiness_service(_ActivityPagedRepository(_decisions(1)), _Authority())
    capabilities = cast("list[dict[str, object]]", service.activity()["capabilities"])
    assert capabilities[0]["state"] == "allowed"
    service._capabilities[("primary", "alpha")] = cast(
        "CapabilityObserver", _DeniedCapability()
    )

    with pytest.raises(GuardedApplicationError, match="capability"):
        service.enable((("alpha", tuple(sorted(SUPPORTED_DESTINATIONS))),))


def test_enable_refuses_a_connection_lost_in_the_same_second() -> None:
    """A loss recorded in the second it is observed outlasts that observation,
    so nothing is granted, not even the destinations that answered later."""
    now = [1]

    class AnsweringCapability(_AllowedCapability):
        def observe(self, probe):
            now[0] += 1
            return super().observe(probe)

    repository = _PagedRepository(_decisions(1))
    repository.suspensions[("connection", "primary", "")] = (
        "connection_unavailable",
        1,
    )
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): AnsweringCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: now[0],
        lambda *_: None,
    )

    with pytest.raises(GuardedApplicationError, match="capability"):
        service.enable((("alpha", tuple(sorted(SUPPORTED_DESTINATIONS))[1:]),))


def _readiness_service(repository, authority) -> ContinuousGuardedApplication:
    return ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        authority,
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )


def test_a_readiness_storage_fault_is_neither_absorbed_nor_cached() -> None:
    decision = _decisions(1)[0]

    class Repository(_PagedRepository):
        def field_effect_activity_data(self, _):
            return {
                "lapsed_consents": [],
                "consented_destinations": [],
                "events": [],
                "paused": False,
                "suspensions": [],
            }

    truthful = _readiness_service(Repository([decision]), _Authority())
    expected = truthful.activity()["capabilities"]

    class FaultingOnceAuthority:
        def __init__(self) -> None:
            self.calls = 0
            self.healthy = _Authority()

        def resolve(self, decision):
            self.calls += 1
            if self.calls == 1:
                raise FieldEffectError("persistence")
            return self.healthy.resolve(decision)

    authority = FaultingOnceAuthority()
    service = _readiness_service(Repository([decision]), authority)

    with pytest.raises(FieldEffectError) as raised:
        service.activity()
    assert raised.value.code == "persistence"

    # The clock never advances, so anything written to the 30-second capability
    # cache under the fault would be served to every later caller. A library
    # with no representative reports `not_ready` on every destination, so
    # absorbing the fault would have cached a confident false negative.
    assert service.activity()["capabilities"] == expected
    assert expected[0]["state"] == "allowed"


def test_activity_exposes_incremental_consent_for_a_partially_enabled_library() -> None:
    decision = _decisions(1)[0]

    class Repository(_PagedRepository):
        def current_field_effect_consent(self, connection, library, destination):
            raise AssertionError("Activity must use the bounded consent matrix")

        def field_effect_activity_data(self, _):
            return {
                "lapsed_consents": [],
                "consented_destinations": [
                    {
                        "connection": "primary",
                        "library": "alpha",
                        "destination": "title",
                    }
                ],
                "events": [],
                "paused": False,
                "suspensions": [],
            }

    repository = Repository([decision])
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _MixedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )

    activity = service.activity()

    assert activity["enabled_libraries"] == [
        {"connection": "primary", "library": "alpha"}
    ]
    capability = activity["capabilities"][0]
    destinations = {
        destination["destination"]: destination
        for destination in capability["destinations"]
    }
    assert destinations["title"]["consented"]
    assert not destinations["authors"]["consented"]
    assert destinations["subtitle"]["state"] == "field_unavailable"


def test_activity_states_a_lapse_only_for_a_configured_library() -> None:
    """A removed library's lapse has no offer beside it, so it is not stated (#1370)."""
    decision = _decisions(1)[0]
    lapsed = [
        {"connection": "primary", "library": "alpha", "reason": "policy_changed"},
        {"connection": "primary", "library": "removed", "reason": "library_unresolved"},
    ]

    class Repository(_PagedRepository):
        def field_effect_activity_data(self, _):
            return {
                "consented_destinations": [],
                "events": [],
                "lapsed_consents": [dict(value) for value in lapsed],
                "paused": False,
                "suspensions": [],
            }

    service = ContinuousGuardedApplication(
        Repository([decision]),
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _MixedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )

    activity = service.activity()
    assert activity["enabled_libraries"] == []
    assert activity["lapsed_consents"] == lapsed[:1]


def test_waiting_is_split_by_next_step_and_counted_per_destination() -> None:
    """`46 Waiting to retry` is four different next steps, and this separates them.

    An owner reading one number cannot tell consent they can give from a retry
    that time resolves, and cannot tell which permission would carry which
    prepared work. Both are read off state the projection already assembled, so
    a reason can never disagree with the queue it describes (#639).
    """

    class Repository(_PagedRepository):
        def pending_field_effect_decision_counts(self):
            return (
                {
                    "connection": "primary",
                    "library": "alpha",
                    "origin": "human",
                    "destination": "title",
                    "count": 2,
                    "stale_manifest": 0,
                },
                {
                    "connection": "primary",
                    "library": "alpha",
                    "origin": "automatic",
                    "destination": "authors",
                    "count": 3,
                    "stale_manifest": 0,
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
                "counts": {
                    "planned": 4,
                    "retryable": 2,
                    "claimed": 1,
                    "applying": 1,
                },
                "events": [],
                "paused": False,
                "suspensions": [],
            }

    service = ContinuousGuardedApplication(
        Repository([]),
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _MixedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )

    activity = service.activity()

    assert activity["waiting"] == {
        # Prepared against `authors`, which no consent covers: only the owner
        # resolves this, and the `Enable writes` action is what resolves it.
        "awaiting_permission": 3,
        "awaiting_preparation": 0,
        "scheduled": 4,
        "retrying": 2,
        "held_for_recovery": 0,
        "applying": 2,
    }
    destinations = {
        destination["destination"]: destination
        for destination in activity["capabilities"][0]["destinations"]
    }
    assert destinations["title"]["prepared"] == 2
    assert destinations["authors"]["prepared"] == 3
    assert destinations["series"]["prepared"] == 0


def test_activity_only_projection_uses_only_persisted_capability_state() -> None:
    repository = _PagedRepository([_decisions(1)[0]])
    repository.suspensions[("destination", "primary", "subtitle")] = (
        "field_unavailable",
        1,
    )
    service = ContinuousGuardedApplication(
        repository,
        {},
        {},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
        activity_only=True,
    )

    readiness = service._capability_readiness(("alpha",), force=True)

    destinations = {
        value["destination"]: value["state"] for value in readiness[0]["destinations"]
    }
    assert "partially_allowed" == readiness[0]["state"]
    assert "field_unavailable" == destinations["subtitle"]
    assert "allowed" == destinations["title"]
    assert {
        ("destination", "primary", "subtitle"): ("field_unavailable", 1)
    } == repository.suspensions


def test_activity_only_projection_preserves_live_readiness_for_prepared_work() -> None:
    repository = _ActivityPagedRepository([_decisions(1)[0]])
    service = ContinuousGuardedApplication(
        repository,
        {},
        {},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
        activity_only=True,
    )

    activity = service.activity()

    capability = activity["capabilities"][0]
    projected = {
        value["destination"]: value
        for value in cast("list[dict[str, object]]", capability["destinations"])
    }
    assert capability["state"] == "allowed"
    assert projected["title"]["state"] == "allowed"
    assert projected["title"]["prepared"] == 1
    assert projected["title"]["consented"] is False
    assert activity["waiting"]["awaiting_permission"] == 1


def test_activity_only_projection_rejects_capability_observers() -> None:
    with pytest.raises(GuardedApplicationError):
        ContinuousGuardedApplication(
            _PagedRepository([]),
            {},
            {("primary", "alpha"): _MixedCapability()},
            _Authority(),
            (("primary", "alpha"),),
            lambda: 1,
            lambda *_: None,
            activity_only=True,
        )


def test_activity_accepts_activated_recovery_states_and_rejects_unknown_state() -> None:
    class Repository(_PagedRepository):
        def field_effect_activity_data(self, _limit):
            return {
                "lapsed_consents": [],
                "consented_destinations": [],
                "consented_libraries": [],
                "counts": {},
                "events": [],
                "paused": False,
                "suspensions": [],
            }

    def service(snapshot):
        return ContinuousGuardedApplication(
            Repository([]),
            {},
            {},
            _Authority(),
            (("primary", "alpha"),),
            lambda: 1,
            lambda *_: None,
            activity_only=True,
            provider_recovery_snapshot=lambda: snapshot,
        )

    snapshot = (
        {"state": "fanout", "affected_count": 3, "next_eligible_at": None},
        {"state": "exhausted", "affected_count": 1, "next_eligible_at": None},
    )
    activity = service(snapshot).activity()
    assert list(snapshot) == activity["provider_recovery"]
    assert 1 == activity["waiting"]["held_for_recovery"]
    reason_row = {
        "state": "waiting",
        "affected_count": 1,
        "next_eligible_at": 100,
        "failure_reasons": ["burst_throttled", "transient"],
    }
    assert service((reason_row,)).activity()["provider_recovery"] == [reason_row]
    for invalid in (
        ["private"],
        ["transient", "transient"],
        ["transient", "authentication"],
        [None],
        [["transient"]],
        "transient",
        ["transient"] * 8,
    ):
        with pytest.raises(GuardedApplicationError, match="activity"):
            service(({**reason_row, "failure_reasons": invalid},)).activity()
    with pytest.raises(GuardedApplicationError, match="activity"):
        service(
            ({"state": "unknown", "affected_count": 1, "next_eligible_at": None},)
        ).activity()


def test_a_store_with_no_writes_has_nothing_waiting() -> None:
    """A summary that names no counts and no holds is an empty queue."""

    class Repository(_PagedRepository):
        def field_effect_activity_data(self, _limit):
            return {"lapsed_consents": []}

    service = ContinuousGuardedApplication(
        Repository([]),
        {},
        {},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
        activity_only=True,
    )

    assert service.activity()["waiting"] == {
        "awaiting_permission": 0,
        "awaiting_preparation": 0,
        "scheduled": 0,
        "retrying": 0,
        "held_for_recovery": 0,
        "applying": 0,
    }


def _recovery_activity(rows) -> dict[str, object]:
    return ContinuousGuardedApplication(
        _ActivityPagedRepository([]),
        {},
        {},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
        activity_only=True,
        provider_recovery_snapshot=lambda: rows,
    ).activity()


_RECOVERY_ROW = {
    "state": "waiting",
    "affected_count": 1,
    "next_eligible_at": 100,
    "failure_reasons": ["transient"],
    "dispatch_reasons": [
        "missing_corroboration",
        "zero_provider_evidence",
        "settleable_disagreement",
        "blanket_scan",
    ],
}


@pytest.mark.parametrize("count", (1, 100), ids=("one", "most"))
def test_activity_shows_a_recovery_that_states_why_it_failed_and_was_asked(
    count: int,
) -> None:
    rows = (_RECOVERY_ROW,) * count
    assert _recovery_activity(rows)["provider_recovery"] == list(rows)


@pytest.mark.parametrize(
    "reasons",
    (["private"], ["blanket_scan", "blanket_scan"]),
    ids=("unknown", "repeated"),
)
def test_activity_refuses_malformed_dispatch_reasons(reasons: list[str]) -> None:
    with pytest.raises(GuardedApplicationError, match="activity"):
        _recovery_activity(({**_RECOVERY_ROW, "dispatch_reasons": reasons},))


def _transitions(stored: int) -> dict[str, object]:
    class Repository(_ActivityPagedRepository):
        def field_effect_activity_transitions(self, event_id, after_sequence=None):
            assert (event_id, after_sequence) == ("event", 3)
            return tuple({"sequence": index} for index in range(4, 4 + stored))

    service = _plan_service([])
    service._repository = cast(
        "continuous_field_effects.ContinuousFieldEffectRepository", Repository([])
    )
    return service.activity_transitions("event", 3)


@pytest.mark.parametrize(
    ("stored", "more"), ((20, False), (21, True)), ids=("last_page", "more")
)
def test_a_page_of_transitions_holds_twenty_and_says_whether_more_follow(
    stored: int, more: bool
) -> None:
    """The store reads one past the page, which only says that more follow."""
    assert _transitions(stored) == {
        "events": [{"sequence": index} for index in range(4, 24)],
        "has_more": more,
    }


def test_a_page_of_transitions_past_its_bound_is_refused() -> None:
    with pytest.raises(GuardedApplicationError, match="activity"):
        _transitions(22)


def test_activity_strips_valid_cleanup_and_rejects_malformed_cleanup() -> None:
    decision = _decisions(1)[0]

    class Repository(_PagedRepository):
        def __init__(self, cleanup):
            super().__init__([decision])
            self._cleanup = cleanup

        def field_effect_activity_data(self, limit):
            return {
                "lapsed_consents": [],
                "cleanup": self._cleanup,
                "consented_destinations": [],
                "consented_libraries": [],
                "counts": {},
                "events": [],
                "paused": False,
                "suspensions": [],
            }

        def field_effect_activity_page(self, **_query):
            data = self.field_effect_activity_data(50)
            return {
                "events": data.get("events", []),
                "report_documents": data.get("report_documents", {}),
                "current_waiting": None,
                "page": 1,
                "page_count": 1,
                "page_size": 25,
                "total": 2,
            }

    def service(cleanup):
        return ContinuousGuardedApplication(
            Repository(cleanup),
            cast(
                "dict[tuple[str, str], GuardedFieldApplication]",
                {("primary", "alpha"): _Planner()},
            ),
            {("primary", "alpha"): _AllowedCapability()},
            _Authority(),
            (("primary", "alpha"),),
            lambda: 1,
            lambda *_: None,
        )

    assert "cleanup" not in service({"pending": 0, "exhausted": 0}).activity()
    with pytest.raises(GuardedApplicationError, match="activity"):
        service({"pending": "zero", "exhausted": 0}).activity()


def test_activity_parses_each_distinct_private_report_once() -> None:
    decision = _decisions(1)[0]

    class Repository(_PagedRepository):
        def field_effect_activity_data(self, limit):
            event = {
                "connection": "primary",
                "destination": "title",
                "failure": None,
                "library": "alpha",
                "occurred_at": 1,
                "origin": "human",
                "report_id": "report-1",
                "state": "verified",
                "work_id": "work",
            }
            return {
                "lapsed_consents": [],
                "consented_destinations": [],
                "consented_libraries": [],
                "counts": {},
                "events": [dict(event), dict(event)],
                "paused": False,
                "report_documents": {"report-1": "{}"},
                "suspensions": [],
            }

        def field_effect_activity_page(self, **_query):
            data = self.field_effect_activity_data(50)
            return {
                "events": data["events"],
                "report_documents": data["report_documents"],
                "current_waiting": None,
                "page": 1,
                "page_count": 1,
                "page_size": 25,
                "total": 2,
            }

    service = ContinuousGuardedApplication(
        Repository([decision]),
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )
    report = SimpleNamespace(
        report_id="report-1",
        target=SimpleNamespace(
            connection="primary",
            library="alpha",
            item="work",
            current_title="Readable work",
            fields=(),
        ),
    )

    with patch(
        "mechanical_librarian.application.continuous_field_effects.MetadataReport.from_json",
        return_value=report,
    ) as parse:
        activity = service.activity()

    parse.assert_called_once_with("{}")
    assert [event["work_label"] for event in activity["events"]] == [
        "Readable work",
        "Readable work",
    ]
    assert "report_documents" not in activity
    assert all("report_id" not in event for event in activity["events"])


def test_activity_refuses_every_stored_report_the_parser_cannot_read() -> None:
    """Every unreadable stored report is `activity`, surrogates included.

    `MetadataReport.from_json` used to run its length guard outside the
    block converting `UnicodeError`, so a stored row holding an unpaired
    surrogate escaped it as `UnicodeEncodeError` and narrowing this handler
    to `ReportValueError` let that reach the owner as an unhandled codec
    fault. The guard now sits under that boundary, so the handler narrows
    and a fault in the parser itself is no longer refused as activity
    (#698).
    """
    decision = _decisions(1)[0]

    def repository_for(report_document: str) -> type[_PagedRepository]:
        class Repository(_PagedRepository):
            def field_effect_activity_data(self, limit):
                event = {
                    "connection": "primary",
                    "destination": "title",
                    "failure": None,
                    "library": "alpha",
                    "occurred_at": 1,
                    "origin": "human",
                    "report_id": "report-1",
                    "state": "verified",
                    "work_id": "work",
                }
                return {
                    "lapsed_consents": [],
                    "consented_destinations": [],
                    "consented_libraries": [],
                    "counts": {},
                    "events": [dict(event)],
                    "paused": False,
                    "report_documents": {"report-1": report_document},
                    "suspensions": [],
                }

            def field_effect_activity_page(self, **_query):
                data = self.field_effect_activity_data(50)
                return {
                    "events": data["events"],
                    "report_documents": data["report_documents"],
                    "current_waiting": None,
                    "page": 1,
                    "page_count": 1,
                    "page_size": 25,
                    "total": 1,
                }

        return Repository

    # The fix: the surrogate row now reaches the handler as the parser's
    # one declared refusal rather than as a raw codec fault.
    with pytest.raises(ReportValueError):
        MetadataReport.from_json('{"a": "\ud800"}')

    def application(report_document: str) -> ContinuousGuardedApplication:
        return ContinuousGuardedApplication(
            repository_for(report_document)([decision]),
            cast(
                "dict[tuple[str, str], GuardedFieldApplication]",
                {("primary", "alpha"): _Planner()},
            ),
            {("primary", "alpha"): _AllowedCapability()},
            _Authority(),
            (("primary", "alpha"),),
            lambda: 1,
            lambda *_: None,
        )

    for report_document in ('{"a": "\ud800"}', "{}"):
        with pytest.raises(GuardedApplicationError, match="activity"):
            application(report_document).activity()

    # A fault in the parser itself is no longer refused as activity.
    fault = RuntimeError("parser is broken")
    with patch.object(MetadataReport, "from_json", side_effect=fault):
        with pytest.raises(RuntimeError) as surfaced:
            application("{}").activity()
        assert surfaced.value is fault


def test_successful_probe_preserves_unexpected_behavior_suspension() -> None:
    decision = _decisions(1)[0]
    repository = _PagedRepository([decision])
    repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="title",
        reason="unexpected_effect_behavior",
        changed_at=1,
    )
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 2,
        lambda *_: None,
    )

    service._capability_readiness(("alpha",), force=True)

    assert (
        repository.suspensions[("destination", "primary", "title")][0]
        == "unexpected_effect_behavior"
    )
    readiness = service._capability_readiness(("alpha",), force=True)[0]
    title = next(
        destination
        for destination in readiness["destinations"]
        if destination["destination"] == "title"
    )
    assert title["state"] == "unexpected_effect_behavior"


@pytest.mark.parametrize(
    ("capability", "state"),
    (
        (_MixedCapability(), "partially_allowed"),
        (_ConnectionUnavailableCapability(), "connection_unavailable"),
    ),
    ids=("mixed", "connection_unavailable"),
)
def test_readiness_is_exactly_field_bounded_and_connection_fail_closed(
    capability: CapabilityObserver, state: str
) -> None:
    decision = _decisions(1)[0]
    repository = _PagedRepository([decision])
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): capability},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )
    readiness = service._capability_readiness(("alpha",), force=True)[0]
    assert readiness["state"] == state
    # Explicit adds exact boolean support; readiness discloses all sixteen fields.
    assert {item["destination"] for item in readiness["destinations"]} == {
        "title",
        "subtitle",
        "authors",
        "series",
        "genres",
        "publishedYear",
        "publishedDate",
        "publisher",
        "description",
        "isbn",
        "asin",
        "language",
        "narrators",
        "tags",
        "cover",
        "explicit",
    }
    assert "narrators" in {value["destination"] for value in readiness["destinations"]}
    assert {value["destination"] for value in readiness["destinations"]} == set(
        SUPPORTED_DESTINATIONS
    )


def test_blocked_oldest_page_does_not_starve_later_eligible_work() -> None:
    decisions = _decisions(101)

    repository = _PagedRepository(decisions)
    planners = {("primary", "alpha"): _Planner(), ("primary", "beta"): _Planner()}
    capabilities = {key: _AllowedCapability() for key in planners}
    service = ContinuousGuardedApplication(
        repository,
        planners,
        capabilities,
        _Authority(),
        tuple(planners),
        lambda: 1,
        lambda *_: None,
    )
    assert service.schedule(100) == 0
    assert service.schedule(100) == 1
    assert len(planners[("primary", "beta")].planned) == 1


def test_idle_scheduler_keeps_its_completed_cursor_until_a_real_wake() -> None:
    class ObservedRepository(_PagedRepository):
        def __init__(self) -> None:
            super().__init__(_decisions(100))
            self.afters: list[tuple[int, str] | None] = []

        def pending_field_effect_decision_documents(self, limit, after=None):
            self.afters.append(after)
            return super().pending_field_effect_decision_documents(limit, after)

    repository = ObservedRepository()
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )

    assert service.schedule(100) == 0
    assert service.schedule(100) == 0
    assert service.schedule(100) == 0
    assert repository.afters[0] is None
    assert repository.afters[1] == repository.afters[2]
    assert repository.afters[1] is not None

    service.wake()
    assert service.schedule(100) == 0
    assert repository.afters[-1] is None


def test_scheduler_retries_a_candidate_after_a_transient_processing_failure() -> None:
    class ConsentedRepository(_PagedRepository):
        def current_field_effect_consent(self, *_context):
            return object()

    class FailingOnceAuthority(_Authority):
        def __init__(self) -> None:
            self.calls = 0

        def resolve(self, decision):
            self.calls += 1
            if self.calls == 1:
                raise FieldEffectError("persistence")
            return super().resolve(decision)

    repository = ConsentedRepository(_decisions(1))
    planner = _Planner()
    authority = FailingOnceAuthority()
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): planner},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        authority,
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )

    with pytest.raises(FieldEffectError, match="persistence"):
        service.schedule(1)
    assert service.schedule(1) == 1
    assert authority.calls == 2
    assert planner.planned == [repository.decisions[0].decision_id]


def test_capability_recovery_requeues_a_candidate_behind_the_retained_cursor() -> None:
    class ConsentedRepository(_PagedRepository):
        def current_field_effect_consent(self, *_context):
            return object()

    class RecoveringCapability:
        category = "insufficient_permission"

        def observe(self, _probe):
            return SimpleNamespace(category=self.category, digest="a" * 64)

    repository = ConsentedRepository(_decisions(1))
    planner = _Planner()
    capability = RecoveringCapability()
    now = [1]
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): planner},
        ),
        {("primary", "alpha"): capability},
        _Authority(),
        (("primary", "alpha"),),
        lambda: now[0],
        lambda *_: None,
    )

    assert service.schedule(1) == 0
    assert repository.suspensions
    capability.category = "allowed"
    now[0] = 2
    service._capability_readiness(("alpha",), force=True)

    assert repository.suspensions == {}
    assert service.schedule(1) == 1
    assert planner.planned == [repository.decisions[0].decision_id]


def test_a_destination_an_upgrade_added_is_suspended_when_refused_not_planned() -> None:
    """A consent an upgrade granted for a destination its build adds was
    given without a capability observation (#2184): planning observes it
    first, and a refusal suspends the destination and plans nothing."""

    class ConsentedRepository(_PagedRepository):
        def current_field_effect_consent(self, *_context):
            return object()

    class AddedDestination(_Authority):
        def resolve(self, decision):
            return dataclasses.replace(
                super().resolve(decision), destination="explicit"
            )

    repository = ConsentedRepository(_decisions(1, "explicit"))
    planner = _Planner()
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): planner},
        ),
        {("primary", "alpha"): _DeniedCapability()},
        AddedDestination(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )

    assert service.schedule(1) == 0
    assert planner.planned == []
    assert {key[-1] for key in repository.suspensions} == {"explicit"}
    assert set(repository.suspensions.values()) == {("insufficient_permission", 1)}


def test_background_cycle_bounds_permission_waiting_work_to_one_candidate() -> None:
    class ObservedRepository(_PagedRepository):
        def __init__(self) -> None:
            super().__init__(_decisions(100))
            self.limits: list[int] = []
            self.consents = 0

        def pending_field_effect_decision_documents(self, limit, after=None):
            self.limits.append(limit)
            return super().pending_field_effect_decision_documents(limit, after)

        def current_field_effect_consent(self, connection, library, destination):
            self.consents += 1
            return super().current_field_effect_consent(
                connection, library, destination
            )

        def next_field_effect_plan_id(self, _last_library):
            return None

    repository = ObservedRepository()
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )

    # A bounded permission refusal advances the cursor: progress is distinct
    # from creating an effect. A cycle reads a page once and examines one
    # candidate from it, so its critical sections stay one row each (#2115).
    assert service.run_cycle()
    assert (repository.limits, repository.consents) == ([100], 1)
    assert service.run_cycle()
    assert (repository.limits, repository.consents) == ([100], 2)


def test_wake_during_a_cycle_keeps_the_reset_cursor_and_reports_progress() -> None:
    class WakingRepository(_PagedRepository):
        def __init__(self) -> None:
            super().__init__(_decisions(2))
            self.afters: list[tuple[int, str] | None] = []

        def pending_field_effect_decision_documents(self, limit, after=None):
            assert limit == 100
            self.afters.append(after)
            documents = super().pending_field_effect_decision_documents(limit, after)
            if len(self.afters) == 1:
                service.wake()
            return documents

        def next_field_effect_plan_id(self, _last_library):
            return None

    repository = WakingRepository()
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )
    # The page read across the wake is dropped and read again from the reset
    # cursor; its two decisions are then taken one a cycle, which ends the
    # walk, and the next cycle rests without reading.
    assert service.run_cycle()
    assert service.run_cycle()
    assert service.run_cycle()
    assert not service.run_cycle()
    assert repository.afters == [None, None]


def _decisions(count: int, destination: str = "title"):
    def digest(value) -> str:
        document = json.dumps(
            value, ensure_ascii=True, separators=(",", ":"), sort_keys=True
        )
        return hashlib.sha256(document.encode()).hexdigest()

    def make_decision(index: int) -> HumanDecision:
        review_case_id = "review_case_" + f"{index:064x}"
        proposal_id = "review_proposal_" + f"{index:064x}"
        selected = (
            {"kind": "cover", "value": "cover_" + "f" * 64}
            if destination == "cover"
            else {"kind": "text", "value": "After"}
        )
        idempotency_digest = hashlib.sha256(f"key-{index}".encode()).hexdigest()
        request = {
            "actor": "owner",
            "application": "apply",
            "destination": destination,
            "idempotency_digest": idempotency_digest,
            "outcome": "accept",
            "proposal_id": proposal_id,
            "review_case_id": review_case_id,
            "selected_value": selected,
            "target_fingerprint": "b" * 64,
            "cause": None,
            "offered_alternatives_digest": "0" * 64,
        }
        request_digest = digest(request)
        decision_id = "human_decision_" + digest(
            {
                "occurred_at": index,
                "request_digest": request_digest,
            }
        )
        return HumanDecision(
            decision_id,
            review_case_id,
            proposal_id,
            "b" * 64,
            destination,
            "owner",
            "accept",
            selected,
            idempotency_digest,
            request_digest,
            index,
            "apply",
            "0" * 64,
        )

    return [make_decision(index) for index in range(1, count + 1)]


class _WalkRepository(_PagedRepository):
    """Pending decisions with writes refused except in the consented library."""

    def __init__(self, decisions) -> None:
        super().__init__(decisions)
        self.afters: list[tuple[int, str] | None] = []
        self.cleanup_pending = False

    def pending_field_effect_decision_documents(self, limit, after=None):
        assert limit == 100
        self.afters.append(after)
        return super().pending_field_effect_decision_documents(limit, after)

    def pending_field_effect_action_plan_ids(self, limit, served=None):
        return ()

    def next_field_effect_plan_id(self, _last_library):
        return None

    def field_effect_cleanup_pending(self, plan_id):
        return self.cleanup_pending

    def retire_stale_cover_decision(self, decision_id, changed_at):
        return False

    def current_field_effect_consent(self, connection, library, destination):
        if library != "beta":
            raise FieldEffectError("consent")
        return object()

    def field_effect_paused(self):
        return False


class _WalkPlanner(_Planner):
    def __init__(self, planned=None) -> None:
        super().__init__()
        self.operation = planned

    def plan(self, decision, **values):
        super().plan(decision, **values)
        return self.operation() if self.operation is not None else object()

    def run_pending_cleanups(self, limit):
        return 0


class _CaseAuthority(_Authority):
    """Consented cases resolve to `beta`, whose consent is granted."""

    def __init__(self, consented=(), destination="title") -> None:
        self.consented = set(consented)
        self.destination = destination
        self.resolved: list[str] = []
        self.failing: dict[str, Exception] = {}

    def resolve(self, decision):
        self.resolved.append(decision.decision_id)
        if decision.decision_id in self.failing:
            raise self.failing[decision.decision_id]
        return replace(
            super().resolve(decision),
            library="beta" if decision.review_case_id in self.consented else "alpha",
            destination=self.destination,
        )


def _walk_service(decisions, *, consented=(), destination="title", planned=None):
    repository = _WalkRepository(decisions)
    planners = {
        ("primary", "alpha"): _WalkPlanner(),
        ("primary", "beta"): _WalkPlanner(planned),
    }
    authority = _CaseAuthority(consented, destination)
    now = [1]
    service = ContinuousGuardedApplication(
        repository,
        cast("dict[tuple[str, str], GuardedFieldApplication]", planners),
        {key: _AllowedCapability() for key in planners},
        authority,
        tuple(planners),
        lambda: now[0],
        lambda *_: None,
    )
    return service, repository, planners, authority, now


def test_a_walk_reads_pages_of_a_hundred_and_then_rests() -> None:
    """2,100 decisions with writes off cost ⌈N/100⌉ + 1 pending reads, each
    decision examined once, and an idle worker reads nothing more (#2115)."""
    decisions = _decisions(2100)
    service, repository, _, authority, _ = _walk_service(decisions)

    service._run_until_idle()

    assert repository.whole_reads == 22
    assert authority.resolved == [value.decision_id for value in decisions]
    for _ in range(20):
        service._run_until_idle()
    assert repository.whole_reads == 22
    assert repository.case_reads == []
    assert len(authority.resolved) == 2100


@pytest.mark.parametrize("consented", [False, True], ids=["refused", "granted"])
def test_a_notice_reads_its_case_and_plans_a_decision_behind_the_cursor(
    consented: bool,
) -> None:
    """Recording a decision costs one read of its case and no walk, and a
    decision that sorts before the finished walk's cursor still plans (#2115)."""
    decisions = _decisions(2001)
    late = decisions[0]
    service, repository, planners, _, _ = _walk_service(
        decisions[1:], consented=(late.review_case_id,) if consented else ()
    )
    service._run_until_idle()
    walked = repository.whole_reads
    assert walked == 21

    repository.decisions = decisions
    announced: list[tuple[str, str | None]] = []
    service.attach_updates(lambda topic, case: announced.append((topic, case)))
    service.case_changed(late.review_case_id)
    service._run_until_idle()

    # Open pages read Activity again only for a change that was planned.
    assert announced == ([("activity", None)] if consented else [])
    assert repository.whole_reads == walked
    assert repository.case_reads == [late.review_case_id]
    assert planners[("primary", "beta")].planned == (
        [late.decision_id] if consented else []
    )
    service._run_until_idle()
    assert (repository.whole_reads, len(repository.case_reads)) == (walked, 1)


def test_a_notice_named_for_no_case_reads_nothing() -> None:
    service, repository, _, _, _ = _walk_service(_decisions(3))
    service._run_until_idle()
    service.case_changed(None)
    service.case_changed("not a case")
    service._run_until_idle()
    assert (repository.whole_reads, repository.case_reads) == (1, [])
    assert service._noticed_cases == set()


def test_a_retirement_named_for_no_case_drops_the_buffered_page() -> None:
    """A case retired by a non-actionable admission is announced with no case
    id; the page holding its decision is read again, not replayed (#2115)."""
    decisions = _decisions(150)
    retired = decisions[1]
    service, repository, _, authority, _ = _walk_service(decisions)
    assert service.run_cycle()
    repository.decisions = [value for value in decisions if value is not retired]
    authority.failing[retired.decision_id] = FieldEffectError("authority_binding")

    service.case_changed(None)
    for _ in range(3):
        service._run_until_idle()

    assert retired.decision_id not in authority.resolved
    assert repository.case_reads == []
    assert service._failed_decision is None
    assert service._last_failure is None
    first = (decisions[0].occurred_at, decisions[0].decision_id)
    assert repository.afters[:2] == [None, first]
    assert len(authority.resolved) == 149


@pytest.mark.parametrize(
    ("destination", "withdrawn", "code"),
    [
        ("title", True, "authority_binding"),
        ("title", False, "authority_binding"),
        ("cover", True, "authority_binding"),
        ("cover", False, "authority_binding"),
        ("title", False, "persistence"),
        ("cover", False, "persistence"),
    ],
    ids=[
        "withdrawn",
        "pending",
        "cover-withdrawn",
        "cover-pending",
        "persistence",
        "cover-persistence",
    ],
)
def test_a_buffered_decision_withdrawn_unannounced_is_not_a_failure(
    destination: str, withdrawn: bool, code: str
) -> None:
    """A page may outlive a decision withdrawn with no notice: discovery's own
    retirements, or another process. Its failure is checked against one read
    of its case; a decision still pending fails as before (#2115)."""
    decisions = _decisions(150, destination)
    stale = decisions[1]
    service, repository, _, authority, _ = _walk_service(
        decisions, destination=destination
    )
    assert service.run_cycle()
    if withdrawn:
        repository.decisions = [value for value in decisions if value is not stale]
    authority.failing[stale.decision_id] = FieldEffectError(code)

    if code == "persistence":
        with pytest.raises(FieldEffectError) as raised:
            service.run_cycle()
        assert raised.value.code == code
        assert repository.case_reads == []
        return
    service._run_until_idle()

    assert repository.case_reads == [stale.review_case_id]
    assert len(authority.resolved) == 150
    assert repository.whole_reads == 2
    if withdrawn:
        assert service._failed_decision is None
        assert service._last_failure is None
    else:
        assert service._failed_decision == (stale.decision_id, code)
        assert service._last_failure == code


def test_a_changed_case_that_fails_is_read_again_not_replayed() -> None:
    """A queued decision that raises is dropped and its case read again on
    the next pass, so the worker proceeds once the case changes (#2115)."""
    decisions = _decisions(2)
    noticed = decisions[0]
    service, repository, _, authority, _ = _walk_service(decisions[1:])
    service._run_until_idle()
    repository.decisions = decisions
    authority.failing[noticed.decision_id] = RuntimeError("unexpected")
    service.case_changed(noticed.review_case_id)

    for reads in (1, 2):
        with pytest.raises(RuntimeError):
            service.run_cycle()
        assert repository.case_reads == [noticed.review_case_id] * reads
        assert service._case_queue == []
        assert service._noticed_cases == {noticed.review_case_id}

    repository.decisions = decisions[1:]
    service._run_until_idle()
    assert repository.case_reads == [noticed.review_case_id] * 3
    assert service._noticed_cases == set()
    assert authority.resolved.count(noticed.decision_id) == 2


def test_a_noticed_case_leaves_the_other_changed_cases_queued() -> None:
    """Reading one case again replaces its own queued decisions, and only
    those: another's is still planned, and a withdrawn one is not."""
    decisions = _decisions(4)
    first, waiting, withdrawn, late = decisions
    service, repository, planners, _, _ = _walk_service(
        [], consented=[value.review_case_id for value in decisions]
    )
    service._run_until_idle()
    repository.decisions = [first, waiting, withdrawn]
    for value in repository.decisions:
        service.case_changed(value.review_case_id)
    assert service.run_cycle()
    planned = planners[("primary", "beta")].planned
    assert planned == [first.decision_id]

    repository.decisions = [waiting, late]
    service.case_changed(withdrawn.review_case_id)
    service.case_changed(late.review_case_id)
    service._run_until_idle()

    assert planned == [value.decision_id for value in (first, waiting, late)]


def test_a_changed_case_that_fails_leaves_the_other_changed_cases_queued() -> None:
    decisions = _decisions(2)
    failing, waiting = decisions
    service, repository, planners, authority, _ = _walk_service(
        [], consented=(waiting.review_case_id,)
    )
    service._run_until_idle()
    repository.decisions = decisions
    authority.failing[failing.decision_id] = RuntimeError("unexpected")
    for value in decisions:
        service.case_changed(value.review_case_id)
    with pytest.raises(RuntimeError):
        service.run_cycle()

    repository.decisions = [waiting]
    service._run_until_idle()

    assert planners[("primary", "beta")].planned == [waiting.decision_id]


def test_a_full_page_of_one_case_does_not_prove_a_decision_withdrawn() -> None:
    """A full page may not be the whole case, so a decision missing from it is
    still reported as failing."""
    failing, *others = _decisions(101)
    service, repository, _, authority, _ = _walk_service([failing])
    repository.pending_field_effect_case_decision_documents = lambda _case: tuple(
        value.to_json() for value in others
    )
    authority.failing[failing.decision_id] = FieldEffectError("authority_binding")

    service._run_until_idle()

    assert service._failed_decision == (failing.decision_id, "authority_binding")


@pytest.mark.parametrize(
    ("change", "afters"),
    [
        ("wake", [None, None]),
        ("restart", [None, None]),
        ("notice", [None, "first"]),
        ("aged", [None, "first"]),
        ("fresh", [None]),
    ],
)
def test_a_buffered_page_is_dropped_when_it_may_be_stale(
    change: str, afters: list[object]
) -> None:
    """A page is read again after a restart, any notice, or 30 seconds (#2115)."""
    decisions = _decisions(150)
    service, repository, _, _, now = _walk_service(decisions)
    assert service.run_cycle()
    {
        "wake": service.wake,
        "restart": lambda: service._restart_schedule("cleanup"),
        "notice": lambda: service.case_changed("review_case_" + "f" * 64),
        "aged": lambda: now.__setitem__(0, 31),
        "fresh": lambda: now.__setitem__(0, 30),
    }[change]()
    assert service.run_cycle()
    first = (decisions[0].occurred_at, decisions[0].decision_id)
    assert repository.afters == [
        first if value == "first" else value for value in afters
    ]


def _walk_causes(capsys: pytest.CaptureFixture[str]) -> list[str]:
    """What started each completed walk, as the operator's events say."""
    return [json.loads(line)["cause"] for line in capsys.readouterr().err.splitlines()]


@pytest.mark.parametrize("named", [True, False], ids=["case", "no-case"])
@pytest.mark.parametrize(
    "state", ["unplanned_probes", "revives_awaiting_cleanup", "replans_waiting"]
)
def test_a_notice_restarts_the_walk_while_a_withdrawal_must_clear_state(
    state: str, named: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """While a lost connection or a revive's cleanup holds state a withdrawal
    must clear, a notice starts the walk over as a wake does (#1402, #1415)."""
    decisions = _decisions(3)
    service, repository, _, _, _ = _walk_service(decisions)
    service._run_until_idle()
    assert repository.whole_reads == 1
    if state == "unplanned_probes":
        service._unplanned_probes[("primary", "alpha")] = {
            "decision": continuous_field_effects._CapabilityProbe("work", "title")
        }
    elif state == "revives_awaiting_cleanup":
        service._revives_awaiting_cleanup.add("plan")
    else:
        service._replans_waiting.add(("primary", "alpha"))

    service.case_changed(decisions[0].review_case_id if named else None)
    while service.run_cycle():
        pass

    assert repository.case_reads == []
    assert repository.afters == [None, None]
    assert _walk_causes(capsys) == ["start", "notice"]


class _RacingCapability:
    """A lost connection the service never reached; it can race a notice."""

    def __init__(self) -> None:
        self.race: Callable[[], None] = lambda: None

    def observe(self, _probe):
        race, self.race = self.race, lambda: None
        race()
        return SimpleNamespace(
            category="connection_unavailable",
            digest="d" * 64,
            connection_reached=False,
        )


@pytest.mark.parametrize("raced", [False, True], ids=["quiet", "raced"])
def test_a_notice_racing_a_probe_record_starts_the_walk_over(
    raced: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    """A notice may withdraw the decision whose probe is being recorded, so
    the probe is not recorded and the walk starts over (#1423, #2115)."""
    decisions = _decisions(1)
    service, repository, _, _, _ = _walk_service(
        decisions, consented=(decisions[0].review_case_id,)
    )
    capability = _RacingCapability()
    service._capabilities[("primary", "beta")] = cast("CapabilityObserver", capability)
    if raced:
        capability.race = lambda: service.case_changed("review_case_" + "f" * 64)

    service.run_cycle()

    if raced:
        assert service._unplanned_probes == {}
        while service.run_cycle():
            pass
        assert repository.afters[-1] is None and len(repository.afters) == 2
        assert _walk_causes(capsys) == ["notice"]
    else:
        assert list(service._unplanned_probes) == [("primary", "beta")]


def test_each_waiting_library_is_observed_though_the_loss_outlasts_the_first() -> None:
    """A loss recorded in the second it is observed outlasts that observation;
    the pass still observes the other libraries waiting on it (#1402)."""
    service, repository, _, _, _ = _walk_service([])
    observed: list[str] = []

    class Recording(_AllowedCapability):
        def observe(self, probe):
            observed.append(probe.work_id)
            return super().observe(probe)

    repository.next_field_effect_connection_replan = lambda _connection, library, *_: (
        "plan",
        library,
        "title",
    )
    for key in service._applications:
        service._capabilities[key] = cast("CapabilityObserver", Recording())
        service._replans_waiting.add(key)
    repository.suspensions[("connection", "primary", "")] = (
        "connection_unavailable",
        1,
    )

    service._observe_waiting_connections()

    assert observed == ["alpha", "beta"]


@pytest.mark.parametrize("raced", [False, True], ids=["quiet", "raced"])
def test_a_notice_racing_a_revive_record_starts_the_walk_over(raced: bool) -> None:
    """A cover revive waiting for its cleanup is not recorded past a notice
    that may have withdrawn it; the walk starts over instead (#1415, #2115)."""
    decisions = _decisions(1)
    services: list[ContinuousGuardedApplication] = []

    races = [raced]

    def superseded():
        if races.pop() if races else False:
            services[0].case_changed("review_case_" + "f" * 64)
        return SimpleNamespace(state="superseded", plan=SimpleNamespace(plan_id="p"))

    service, repository, _, _, _ = _walk_service(
        decisions,
        consented=(decisions[0].review_case_id,),
        destination="cover",
        planned=superseded,
    )
    services.append(service)
    repository.cleanup_pending = True

    service.run_cycle()

    assert service._revives_awaiting_cleanup == (set() if raced else {"p"})
    if raced:
        while service.run_cycle():
            pass
        assert repository.afters == [None, None]


def test_an_unsolicited_walk_follows_a_moved_database_at_most_every_ten_minutes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    service, repository, _, _, now = _walk_service(_decisions(3))
    service._run_until_idle()
    now[0] = 600
    service._run_until_idle()
    assert repository.whole_reads == 1
    now[0] = 601
    service._run_until_idle()
    assert repository.whole_reads == 1
    repository.revision = 1
    now[0] = 1200
    service._run_until_idle()
    assert repository.whole_reads == 1
    now[0] = 1201
    service._run_until_idle()
    assert repository.whole_reads == 2
    causes = [
        json.loads(line)["cause"] for line in capsys.readouterr().err.splitlines()
    ]
    assert causes == ["start", "revision"]


def _checked(service, repository, now) -> None:
    """A library check moves the database, and the ten minutes pass."""
    repository.revision += 1
    now[0] += 600
    service._run_until_idle()


def test_a_check_that_moved_nothing_evaluation_reads_starts_no_walk(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """While no write permission is given, a database that moved with the same
    stamp brings back no waiting decision, whatever the number of checks; a
    stamp that moved, or none, does (#2653)."""
    service, repository, _, authority, now = _walk_service(_decisions(150))
    repository.stamp = "first"
    service._run_until_idle()
    for _ in range(3):
        _checked(service, repository, now)
    assert (repository.whole_reads, len(authority.resolved)) == (2, 150)
    assert repository.case_reads == []
    # The revision is kept, so an idle database is not hashed again.
    asked: list[None] = []
    repository.field_effect_waiting_stamp = lambda: asked.append(None)
    now[0] += 600
    service._run_until_idle()
    assert asked == []
    del repository.field_effect_waiting_stamp

    walks = 1
    for stamp in ("second", "first", None, None, "first"):
        repository.stamp = stamp
        _checked(service, repository, now)
        walks += 1
        assert (repository.whole_reads, len(authority.resolved)) == (
            2 * walks,
            150 * walks,
        )
    _checked(service, repository, now)
    assert repository.whole_reads == 2 * walks
    causes = [
        json.loads(line)["cause"] for line in capsys.readouterr().err.splitlines()
    ]
    assert causes == ["start", *["revision"] * 5]


@pytest.mark.parametrize("at", ["revision", "stamp", "page"])
def test_a_change_during_a_walk_is_found_at_the_next_ten_minutes(at: str) -> None:
    """A walk is answered for what stood before its first page: whatever moves
    from there on is not taken for what it was evaluated from (#2653)."""
    service, repository, _, _, now = _walk_service(_decisions(3))
    repository.stamp = "first"
    name = {
        "revision": "field_effect_revision",
        "stamp": "field_effect_waiting_stamp",
        "page": "pending_field_effect_decision_documents",
    }[at]
    read = getattr(repository, name)

    def moved(*arguments):
        value = read(*arguments)
        repository.revision += 1
        repository.stamp = "second"
        setattr(repository, name, read)
        return value

    setattr(repository, name, moved)
    service._run_until_idle()
    assert repository.whole_reads == 1
    now[0] += 600
    service._run_until_idle()
    # Between the two reads the stamp already has the change, and so has the
    # walk: only a change after the stamp needs another.
    assert repository.whole_reads == (1 if at == "revision" else 2)
    _checked(service, repository, now)
    assert repository.whole_reads == (1 if at == "revision" else 2)


def test_a_check_brings_back_each_failed_decision_in_the_order_it_failed() -> None:
    """A decision that failed is evaluated after every check, so a failure
    that cleared is no longer named, and the one named is still the walk's last
    (#2653). The page order is not the order of the case ids."""
    decisions = _decisions(6)[::-1]
    service, repository, _, authority, now = _walk_service(decisions)
    repository.stamp = "first"
    failing = [decisions[1], decisions[4]]
    authority.failing[failing[0].decision_id] = FieldEffectError("evidence")
    authority.failing[failing[1].decision_id] = FieldEffectError("target_missing")
    service._run_until_idle()
    assert service._last_failure == "target_missing"
    for _ in range(2):
        authority.resolved.clear()
        _checked(service, repository, now)
        assert service._last_failure == "target_missing"
        assert authority.resolved == [value.decision_id for value in failing]
    assert repository.whole_reads == 1

    del authority.failing[failing[1].decision_id]
    _checked(service, repository, now)
    assert repository.whole_reads == 1
    assert service._last_failure != "target_missing"

    # A new walk starts the list over.
    authority.failing.clear()
    service.wake()
    service._run_until_idle()
    assert (repository.whole_reads, service._last_failure) == (2, None)
    repository.case_reads.clear()
    _checked(service, repository, now)
    assert (repository.whole_reads, repository.case_reads) == (2, [])


def test_a_case_that_failed_twice_is_checked_again_where_it_failed_last() -> None:
    """One work waits with two changes and another's fails between them: the
    failure named is the last one's, after a check as after the walk (#2653)."""
    title, other = _decisions(2)
    (authors,) = _decisions(1, "authors")
    assert authors.review_case_id == title.review_case_id
    service, repository, _, authority, now = _walk_service([title, other, authors])
    repository.stamp = "first"
    for decision, code in (
        (title, "evidence"),
        (other, "target_missing"),
        (authors, "authority_binding"),
    ):
        authority.failing[decision.decision_id] = FieldEffectError(code)
    service._run_until_idle()
    assert service._last_failure == "authority_binding"
    _checked(service, repository, now)
    assert repository.whole_reads == 1
    assert service._last_failure == "authority_binding"


@pytest.mark.parametrize("error", (FieldEffectError, GuardedApplicationError))
@pytest.mark.parametrize(
    "code", ("authority_binding", "invalid_value", "plan_too_large")
)
def test_a_plan_refused_for_its_decision_is_named_and_the_walk_goes_on(
    error, code
) -> None:
    """A plan refused for what its decision binds, or for a value no write
    carries, is that decision's failure, whichever step refuses it: the
    decisions behind it plan (#2875, #2110)."""
    decisions = _decisions(3)
    refusals = [error(code)]

    def refused_once():
        if refusals:
            raise refusals.pop()

    service, _, planners, _, _ = _walk_service(
        decisions,
        consented={value.review_case_id for value in decisions},
        planned=refused_once,
    )
    service._run_until_idle()
    # Each is tried once; only the first was refused.
    assert planners[("primary", "beta")].planned == [
        value.decision_id for value in decisions
    ]
    assert service._failed_decision == (decisions[0].decision_id, code)


@pytest.mark.parametrize("error", (FieldEffectError, GuardedApplicationError))
@pytest.mark.parametrize("code", ("persistence", "consent", "decision_value"))
def test_a_planning_failure_of_another_kind_still_stops_the_pass(error, code) -> None:
    """A storage fault, or any code that is no refusal of one decision's
    binding, is the pass's failure: the walk stays before that decision."""

    def failing():
        raise error(code)

    decisions = _decisions(3)
    service, _, planners, _, _ = _walk_service(
        decisions,
        consented={value.review_case_id for value in decisions},
        planned=failing,
    )
    for _ in range(2):
        with pytest.raises(error, match=f"^{code}$"):
            service._run_until_idle()
    assert planners[("primary", "beta")].planned == [decisions[0].decision_id] * 2
    assert service._failed_decision is None


def test_a_check_brings_back_a_plan_refused_for_its_authority() -> None:
    """The plan's own refusal is named as an evaluation's is, and is checked
    again the same way (#2653)."""

    def refused():
        raise FieldEffectError("authority")

    decisions = _decisions(3)
    service, repository, _, authority, now = _walk_service(
        decisions, consented={decisions[1].review_case_id}, planned=refused
    )
    repository.stamp = "first"
    service._run_until_idle()
    assert service._last_failure == "authority"
    _checked(service, repository, now)
    assert repository.whole_reads == 1
    assert authority.resolved[3:] == [decisions[1].decision_id]
    assert service._last_failure == "authority"


@pytest.mark.parametrize("count", [100, 101])
def test_a_check_brings_back_the_owners_cover_choices_up_to_a_page(count: int) -> None:
    """A cover choice also stands on its picture's file, which no stamp sees,
    so it is evaluated after every check: one read of its case each, or past a
    page of them the whole walk (#2653)."""
    decisions = _decisions(count, "cover")
    service, repository, _, authority, now = _walk_service(
        decisions, destination="cover"
    )
    repository.stamp = "first"
    service._run_until_idle()
    walked = repository.whole_reads
    _checked(service, repository, now)
    assert len(authority.resolved) == 2 * count
    if count == 100:
        assert repository.whole_reads == walked
        assert repository.case_reads == [v.review_case_id for v in decisions]
    else:
        assert repository.whole_reads == 2 * walked
        assert repository.case_reads == []


@pytest.mark.parametrize("due", ["hold", "retry"])
def test_what_time_alone_brings_due_starts_a_walk_though_the_stamp_holds(
    due: str,
) -> None:
    """A field hold that ends and a stopped write whose wait is over are
    found by the clock, not by the database, so neither waits on the stamp
    (#2653)."""
    service, repository, _, authority, now = _walk_service(_decisions(3))
    repository.stamp = "first"
    now[0] = 1_000
    if due == "hold":
        repository.suspensions[("destination", "primary", "cover")] = (
            "unexpected_effect_behavior",
            1_000,
        )
    service._run_until_idle()
    assert len(authority.resolved) == 3
    now[0] = 1_001 + FIELD_HOLD_FIRST_SECONDS
    repository.retries_due = 1 if due == "retry" else 0
    service._run_until_idle()
    assert repository.revision == 0
    assert service._walk_cause == "wake"
    assert len(authority.resolved) == 6


def test_each_completed_walk_writes_one_value_free_event(
    capsys: pytest.CaptureFixture[str],
) -> None:
    service, _, _, _, _ = _walk_service(_decisions(150))
    service._run_until_idle()
    service._run_until_idle()
    service.wake()
    service._run_until_idle()
    continuous_field_effects._walk_event("notice", 10**7, 10**6 + 1)

    events = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert events == [
        {
            "cause": cause,
            "decisions": decisions,
            "event": "field_application_walk",
            "level": "info",
            "pages": pages,
        }
        for cause, pages, decisions in (
            ("start", 2, 150),
            ("wake", 2, 150),
            ("notice", 10**6, 10**6),
        )
    ]


def _recovery_service(repository, application) -> ContinuousGuardedApplication:
    return ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): application},
        ),
        cast(
            "dict[tuple[str, str], CapabilityObserver]",
            {("primary", "alpha"): object()},
        ),
        object(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )


def test_restart_recovery_drains_more_than_one_bounded_page() -> None:
    repository = _RecoveryRepository()
    application = _RecoveryApplication(repository)
    service = _recovery_service(repository, application)
    recovered, actions, cleanups = service.start()
    service.begin_drain()
    assert (recovered, actions, cleanups) == (205, 205, 205)
    assert (repository.plans, repository.actions, application.cleanups) == ([], [], 0)


def test_unrecoverable_plans_neither_stop_nor_falsely_stall_restart_recovery() -> None:
    repository = _StuckRecoveryRepository()
    application = _StuckRecoveryApplication(repository, {"plan-stuck", "plan-77"})
    service = _recovery_service(repository, application)

    with pytest.raises(ExceptionGroup) as raised:
        service.start()

    # Both failures reach the caller as themselves. Neither is the non-progress
    # guard, which a plan left pending by its own failure would otherwise trip
    # on the next page and turn back into a whole-batch abort.
    assert [getattr(error, "code", None) for error in raised.value.exceptions] == [
        "authority",
        "authority",
    ]
    # Every other plan was recovered, across more than one page, behind them.
    assert repository.plans == ["plan-stuck", "plan-77"]
    assert len(application.attempted) == 151
    assert application.attempted.count("plan-stuck") == 1
    assert service._thread is None


def test_restart_recovery_that_advances_no_plan_still_fails_the_guard() -> None:
    repository = _StuckRecoveryRepository()
    application = _StallingRecoveryApplication(repository)
    service = _recovery_service(repository, application)

    with pytest.raises(GuardedApplicationError) as raised:
        service.start()

    # Nothing failed and nothing advanced: the page repeats, and that is still
    # refused rather than looped on forever.
    assert raised.value.code == "recovery"
    assert len(repository.plans) == 151
    assert service._thread is None


def test_running_loop_resolves_a_failed_read_back_without_restart_recovery(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id

    def lose_read_back(_: object) -> None:
        effects.target.fail_read_next = True

    effects.target.after_apply = lose_read_back
    assert effects.service.apply(plan_id).state == "reconciling"
    service = ContinuousGuardedApplication(
        effects.repository,
        {("primary", "books"): effects.service},
        {("primary", "books"): effects.capabilities},
        effects.authority,
        (("primary", "books"),),
        effects.clock,
        lambda *_: None,
    )
    with patch.object(
        effects.service, "recover_startup", side_effect=AssertionError("restart")
    ):
        service._run_until_idle()
    assert effects.service.status(plan_id).state == "verified"
    assert effects.repository.pending_field_effect_action_plan_ids(100) == ()


def test_running_loop_takes_a_third_value_and_its_reevaluation_without_failing(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id

    def lose_read_back(_: object) -> None:
        effects.target.fail_read_next = True

    effects.target.after_apply = lose_read_back
    assert effects.service.apply(plan_id).state == "reconciling"
    effects.target.drift(operation.plan, "third")
    service = ContinuousGuardedApplication(
        effects.repository,
        {("primary", "books"): effects.service},
        {("primary", "books"): effects.capabilities},
        effects.authority,
        (("primary", "books"),),
        effects.clock,
        lambda *_: None,
    )
    service._run_until_idle()
    stale = effects.service.status(plan_id)
    assert (stale.state, stale.failure) == ("stale", "third_value")
    # The re-evaluation the third value queued for the same plan is the next
    # pass's work, not a stalled recovery.
    service._run_until_idle()
    assert effects.reevaluation.emitted == [plan_id]
    assert effects.repository.pending_field_effect_action_plan_ids(100) == ()


def test_pause_holds_every_ready_write_until_the_owner_resumes(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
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

    announced: list[tuple[str, str | None]] = []
    service.attach_updates(lambda topic, case: announced.append((topic, case)))
    service.set_paused(True)

    assert announced == [("activity", None)]
    assert effects.repository.field_effect_paused()
    assert effects.repository.next_field_effect_plan_id(None) is None
    service.run_cycle()
    assert effects.service.status(plan_id).state == "planned"
    assert effects.target.read(operation.plan).value == "old"

    announced.clear()
    service.set_paused(False)

    assert announced == [("activity", None)]
    assert not effects.repository.field_effect_paused()
    assert service.run_cycle()
    assert effects.service.status(plan_id).state == "verified"
    assert effects.target.read(operation.plan).value == operation.plan.desired_value


def test_worker_survives_a_same_second_capability_refusal_and_retries(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    def lose_connection_on_write(_: object) -> None:
        effects.target.unavailable_scope_next = "connection"

    lost = _plan(effects, suffix="1")
    waiting = _plan(effects, destination="subtitle", suffix="2")
    changed = threading.Event()
    service = ContinuousGuardedApplication(
        effects.repository,
        {("primary", "books"): effects.service},
        {("primary", "books"): effects.capabilities},
        effects.authority,
        (("primary", "books"),),
        effects.clock,
        lambda *_: None,
        polling_seconds=0.1,
    )
    service.attach_updates(lambda *_: changed.set())
    frozen = effects.clock.value + 1
    try:
        with patch.object(type(effects.clock), "__call__", lambda _self: frozen):
            effects.target.before_apply = lose_connection_on_write
            assert effects.service.apply(lost.plan.plan_id).state == "retryable"
            service.start()
            while service._last_failure != "capability":
                assert changed.wait(5)
                changed.clear()
            assert service._thread is not None and service._thread.is_alive()
            assert effects.service.status(waiting.plan.plan_id).state == "planned"
        effects.clock.value = frozen
        service.wake()
        for _ in range(100):
            if all(
                effects.service.status(value.plan.plan_id).state == "verified"
                for value in (lost, waiting)
            ):
                break
            assert changed.wait(5)
            changed.clear()
        assert effects.service.status(lost.plan.plan_id).state == "verified"
        assert effects.service.status(waiting.plan.plan_id).state == "verified"
    finally:
        service.begin_drain()


def test_running_loop_reports_a_queued_read_failure_after_the_cycle() -> None:
    class _FailingReconcile(_Application):
        def reconcile(self, plan_id, _affected_review_case_ids=None):
            raise FieldEffectError("persistence")

    class _QueuedRepository(_Repository):
        def pending_field_effect_action_plan_ids(self, limit, served=None):
            return ("plan-a1",)

    repository = _QueuedRepository()
    repository.ready = [("plan-a1", "alpha"), ("plan-a2", "alpha")]
    shared = {
        "active": 0,
        "maximum": 0,
        "guard": threading.Lock(),
        "release": threading.Event(),
        "started": threading.Event(),
        "repository": repository,
        "drained": threading.Event(),
    }
    shared["release"].set()
    application = _FailingReconcile(shared)
    service = _recovery_service(repository, application)
    with pytest.raises(GuardedApplicationError) as raised:
        service._run_until_idle()
    assert raised.value.code == "recovery"
    assert getattr(raised.value.__cause__, "code", None) == "persistence"
    # The failed read did not stop the cycle behind it.
    assert application.applied == ["plan-a1", "plan-a2"]
    service._stop.set()
    application.applied.clear()
    service._run_until_idle()
    assert application.applied == []


@pytest.mark.parametrize("method_name", ("apply", "reconcile"))
def test_a_failed_announcement_after_a_finished_write_is_raised(method_name) -> None:
    repository = _RecoveryRepository()
    service = _recovery_service(repository, _RecoveryApplication(repository))

    def failing_update(*_: object) -> None:
        raise RuntimeError("flush")

    service.attach_updates(failing_update)
    plan_id = {"apply": "plan-0", "reconcile": "action-0"}[method_name]
    with pytest.raises(RuntimeError, match="flush"):
        getattr(service, method_name)(plan_id)
    assert plan_id not in repository.plans + repository.actions


def test_a_writes_status_is_read_by_its_own_plan() -> None:
    repository = _RecoveryRepository()
    service = _recovery_service(repository, _RecoveryApplication(repository))
    status = cast("object", service.status("plan-7"))
    assert status is repository.operations["plan-7"]


def _failures_told(service: ContinuousGuardedApplication) -> Queue[str | None]:
    """The failure Activity states each time open pages are told to read it."""
    told: Queue[str | None] = Queue()
    service.attach_updates(lambda *_: told.put(service._last_failure))
    return told


@pytest.mark.parametrize(
    ("error", "code"),
    (
        (GuardedApplicationError("authority"), "authority"),
        (RuntimeError("private"), "unavailable"),
    ),
    ids=("named", "unnamed"),
)
def test_a_dormant_worker_reports_a_failed_recovery_and_keeps_working(
    error: Exception, code: str
) -> None:
    failures = [error]

    class Application(_RecoveryApplication):
        def apply(self, plan_id, _affected_review_case_ids=None):
            if failures:
                raise failures.pop()
            return super().apply(plan_id, _affected_review_case_ids)

    repository = _RecoveryRepository()
    repository.plans, repository.actions = ["plan-0"], []
    service = _recovery_service(repository, Application(repository))
    told = _failures_told(service)
    try:
        service.start_dormant()
        service.admit()
        # Told until a later pass settles the write and clears the failure.
        until_cleared = iter(lambda: told.get(timeout=5), None)
        assert {code} == set(until_cleared)
    finally:
        service.begin_drain()


def test_a_failed_pass_is_reported_and_the_next_poll_recovers_unprompted() -> None:
    """Nothing wakes the worker after the failure: its own poll does."""
    failures = [ValueError("private")]

    class Repository(_RecoveryRepository):
        def field_effect_readbacks_waiting(self):
            if failures:
                raise failures.pop()
            return super().field_effect_readbacks_waiting()

    repository = Repository()
    repository.plans, repository.actions = [], []
    service = _recovery_service(repository, _RecoveryApplication(repository))
    service._polling_seconds = 0.1
    told = _failures_told(service)
    service.start()
    try:
        assert [told.get(timeout=5), told.get(timeout=5)] == ["unavailable", None]
    finally:
        service.begin_drain()


@pytest.mark.parametrize("start", ("start", "start_dormant"))
def test_the_worker_never_keeps_a_stopping_process_alive(start: str) -> None:
    """A write that outlasts the shutdown grace is left to restart recovery,
    so the thread sending it must not hold the process open."""
    repository = _RecoveryRepository()
    service = _recovery_service(repository, _RecoveryApplication(repository))
    try:
        getattr(service, start)()
        assert service._thread is not None and service._thread.daemon
    finally:
        service.begin_drain()


def test_fair_selection_and_instance_wide_mutation_slot() -> None:
    repository = _Repository()
    shared = {
        "active": 0,
        "maximum": 0,
        "guard": threading.Lock(),
        "release": threading.Event(),
        "started": threading.Event(),
        "repository": repository,
        "drained": threading.Event(),
    }
    applications = {
        ("primary", "alpha"): _Application(shared),
        ("primary", "beta"): _Application(shared),
    }
    service = ContinuousGuardedApplication(
        repository,
        applications,
        cast(
            "dict[tuple[str, str], CapabilityObserver]",
            {key: object() for key in applications},
        ),
        object(),
        tuple(applications),
        lambda: 1,
        lambda *_: None,
    )
    shared["release"].set()
    assert service.run_cycle()
    assert service.run_cycle()
    assert applications[("primary", "alpha")].applied == ["plan-a1"]
    assert applications[("primary", "beta")].applied == ["plan-b1"]

    shared["release"].clear()
    first = threading.Thread(target=service.apply, args=("plan-a2",))
    second = threading.Thread(target=service.apply, args=("plan-b1",))
    first.start()
    second.start()
    assert shared["started"].wait(1)
    assert shared["maximum"] == 1
    shared["release"].set()
    first.join()
    second.join()
    assert shared["maximum"] == 1


def test_shutdown_waits_for_a_claimed_operation_within_configured_grace() -> None:
    repository = _Repository()
    shared = {
        "active": 0,
        "maximum": 0,
        "guard": threading.Lock(),
        "release": threading.Event(),
        "started": threading.Event(),
        "repository": repository,
        "drained": threading.Event(),
    }
    application = _Application(shared)
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): application},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
        graceful_shutdown_seconds=1,
    )
    service.start()
    assert shared["started"].wait(1)
    shared["release"].set()
    service.begin_drain()
    assert shared["drained"].is_set()
    assert service._thread is None


def test_shutdown_timeout_retains_live_claimed_worker() -> None:
    repository = _Repository()
    shared = {
        "active": 0,
        "maximum": 0,
        "guard": threading.Lock(),
        "release": threading.Event(),
        "started": threading.Event(),
        "repository": repository,
        "drained": threading.Event(),
        "wait": 5,
    }
    application = _Application(shared)
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): application},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
        graceful_shutdown_seconds=1,
    )
    service.start()
    assert shared["started"].wait(1)
    with pytest.raises(GuardedApplicationError, match="shutdown_timeout"):
        service.begin_drain()
    assert shared["drained"].is_set()
    assert service._thread is not None
    assert service._thread is not None
    assert service._thread.is_alive()
    shared["release"].set()
    service.begin_drain()


def test_a_drain_past_its_deadline_waits_no_longer_for_the_worker() -> None:
    """The caller's deadline replaces the configured grace, and one that has
    passed leaves no wait at all."""
    waits: list[float] = []

    class BusyThread(threading.Thread):
        def join(self, timeout: float | None = None) -> None:
            assert timeout is not None
            waits.append(timeout)

        def is_alive(self) -> bool:
            return True

    repository = _RecoveryRepository()
    service = _recovery_service(repository, _RecoveryApplication(repository))
    service._thread = BusyThread()
    with pytest.raises(GuardedApplicationError, match="shutdown_timeout"):
        service.begin_drain(time.monotonic())
    assert waits == [0.0]


class _ConsentRepository(_Repository):
    def __init__(self, consented: tuple[str, ...], fault: str | None = None) -> None:
        super().__init__()
        self.consented = consented
        self.fault = fault
        self.asked: list[str] = []
        self.paused = False

    def field_effect_paused(self):
        return self.paused

    def current_field_effect_consent(self, connection, library, destination):
        del connection, library
        self.asked.append(destination)
        if self.fault is not None:
            raise FieldEffectError(self.fault)
        if destination not in self.consented:
            raise FieldEffectError("consent")
        return {"consent_id": f"consent-{destination}"}


def _consent_service(repository: _ConsentRepository) -> ContinuousGuardedApplication:
    return ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: SimpleNamespace(
            scan_id="review_scan",
            state="completed",
            rescan_requested=False,
            updated_at=10,
        ),
    )


@pytest.mark.parametrize(
    ("consented", "fault", "answer", "asked"),
    (
        ((), None, False, ["title", "series", "cover"]),
        (("series",), None, True, ["title", "series"]),
        (("title",), None, True, ["title"]),
        ((), "persistence", False, ["title"]),
    ),
    ids=("none", "later", "first", "fault"),
)
def test_destination_consent_is_reported_without_granting_anything(
    consented: tuple[str, ...], fault: str | None, answer: bool, asked: list[str]
) -> None:
    """A review surface may read this consent; it may not acquire it.

    The reassurance copy after a decision differs by whether applying has
    already begun, so the surface has to ask. Asking must stop at the first
    consented destination, must fail closed on anything that is not a plain
    refusal, and must leave no consent behind.
    """
    repository = _ConsentRepository(consented, fault)
    service = _consent_service(repository)
    assert (
        service.destinations_consented("primary", "alpha", ("title", "series", "cover"))
        is answer
    )
    assert repository.asked == asked
    # An unconfigured library is answered without asking the store at all.
    repository.asked.clear()
    assert service.destinations_consented("primary", "gamma", ("title",)) is False
    assert repository.asked == []
    # While writes are paused no decision starts applying (#2609).
    repository.paused = True
    assert service.destinations_consented("primary", "alpha", ("title",)) is False
    assert repository.asked == []


def test_destination_consent_is_the_librarys_own() -> None:
    service, _, _, _, _ = _walk_service([])
    assert service.destinations_consented("primary", "beta", ("title",))
    assert not service.destinations_consented("primary", "alpha", ("title",))


def test_the_next_runtime_recovers_writes_once_the_previous_worker_ends(
    monkeypatch,
) -> None:
    """A change its worker is about to send is never recovered beside it (#2633)."""
    from mechanical_librarian.application.operation_admission import OperationAdmission

    admission = OperationAdmission()
    sending, release, recovered = (threading.Event() for _ in range(3))

    def send() -> None:
        sending.set()
        assert release.wait(5)

    def service():
        repository = _RecoveryRepository()
        worker = _recovery_service(repository, _RecoveryApplication(repository))
        worker._operation_admission = admission
        return worker

    previous, following = service(), service()
    monkeypatch.setattr(previous, "_run_until_idle", send)
    monkeypatch.setattr(following, "_run_until_idle", lambda: None)
    monkeypatch.setattr(following, "_recover_startup", recovered.set)
    try:
        previous.start()
        assert sending.wait(5)
        following.start_dormant()
        previous.suspend_admission()
        following.admit()
        previous.close_admission()
        assert not recovered.wait(0.3)
        release.set()
        assert recovered.wait(5)
    finally:
        release.set()
        previous.begin_drain()
        following.begin_drain()


def test_a_requested_write_and_the_next_runtime_take_turns(monkeypatch) -> None:
    """Recovery waits for a request's write too, and a late one is refused (#2633)."""
    from mechanical_librarian.application.operation_admission import OperationAdmission

    admission = OperationAdmission()
    recovered = threading.Event()

    def service():
        repository = _RecoveryRepository()
        worker = _recovery_service(repository, _RecoveryApplication(repository))
        worker._operation_admission = admission
        monkeypatch.setattr(worker, "_run_until_idle", lambda: None)
        return worker

    previous, following = service(), service()
    monkeypatch.setattr(following, "_recover_startup", recovered.set)
    try:
        previous.start_dormant()
        following.start_dormant()
        with previous.write_turn():
            previous.suspend_admission()
            following.admit()
            previous.begin_drain()
            assert not recovered.wait(0.3)
        assert recovered.wait(5)
        with (
            pytest.raises(GuardedApplicationError, match="draining"),
            previous.write_turn(),
        ):
            pytest.fail("a replaced runtime wrote")
        with following.write_turn():
            pass
    finally:
        previous.begin_drain()
        following.begin_drain()


def test_dormant_worker_recovery_uses_background_admission(monkeypatch) -> None:
    from mechanical_librarian.application.operation_admission import OperationAdmission

    repository = _RecoveryRepository()
    application = _RecoveryApplication(repository)
    service = _recovery_service(repository, application)
    admission = OperationAdmission()
    service._operation_admission = admission
    recover = service._recover_startup
    observed = []
    completed = threading.Event()

    def recovering():
        assert not admission.held
        admission.acquire()
        try:
            assert admission._active is not None
            observed.append(admission._active.work_class)
        finally:
            admission.release()
        result = recover()
        service._stop.set()
        completed.set()
        return result

    monkeypatch.setattr(service, "_recover_startup", recovering)
    try:
        service.start_dormant()
        service.admit()
        assert completed.wait(5)
    finally:
        service.begin_drain()
    assert observed == ["background"]
    assert (repository.plans, repository.actions, application.cleanups) == ([], [], 0)
    assert service._recover_startup() == (0, 0, 0)
    assert observed == ["background", "foreground"]


@pytest.mark.parametrize(
    "mode",
    [
        "valid",
        "absent",
        "null",
        "list",
        "dict_subclass",
        "missing",
        "extra",
        "key_subclass",
        "wrong_value",
        "value_subclass",
        "bytes",
        "empty",
        "noncanonical",
        "wrong_id",
        "target",
        "oversized",
        "surrogate",
    ],
)
def test_activity_transient_validated_reports_require_exact_canonical_bindings(
    mode: str,
) -> None:
    report = synthetic_report()
    document = report.to_json()
    documents: dict[str, object] = {report.report_id: document}
    validated: object = {report.report_id: report}

    class ReportSubclass(MetadataReport):
        pass

    class StringSubclass(str):
        pass

    class DictSubclass(dict):
        pass

    if mode == "null":
        validated = None
    elif mode == "list":
        validated = []
    elif mode == "dict_subclass":
        validated = DictSubclass({report.report_id: report})
    elif mode == "missing":
        validated = {}
    elif mode == "extra":
        validated = {report.report_id: report, "extra": report}
    elif mode == "key_subclass":
        validated = {StringSubclass(report.report_id): report}
    elif mode == "wrong_value":
        validated = {report.report_id: {}}
    elif mode == "value_subclass":
        validated = {report.report_id: object.__new__(ReportSubclass)}
    elif mode == "bytes":
        documents[report.report_id] = document.encode()
    elif mode == "empty":
        documents[report.report_id] = ""
    elif mode == "noncanonical":
        documents[report.report_id] = document + " "
    elif mode == "wrong_id":
        documents = {"wrong": document}
        validated = {"wrong": report}
    elif mode == "oversized":
        documents[report.report_id] = "x" * (MAX_REPORT_BYTES + 1)
    elif mode == "surrogate":
        documents[report.report_id] = "\ud800"

    class Repository(_PagedRepository):
        def field_effect_activity_data(self, limit):
            return {
                "lapsed_consents": [],
                "consented_destinations": [],
                "consented_libraries": [],
                "counts": {},
                "paused": False,
                "suspensions": [],
            }

        def field_effect_activity_page(self, **query):
            result = super().field_effect_activity_page(**query)
            event = {
                "connection": report.target.connection,
                "destination": "title",
                "failure": None,
                "library": report.target.library,
                "occurred_at": 1,
                "origin": "human",
                "report_id": report.report_id,
                "state": "verified",
                "work_id": report.target.item,
            }
            if mode == "target":
                event["work_id"] = "wrong-target"
            result.update(
                events=[event, dict(event)], report_documents=documents, total=2
            )
            if mode != "absent":
                result["validated_reports"] = validated
            return result

    application = ContinuousGuardedApplication(
        Repository([]),
        {},
        {},
        _Authority(),
        ((report.target.connection, report.target.library),),
        lambda: 1,
        lambda *_: None,
        activity_only=True,
    )
    with patch.object(
        MetadataReport, "from_json", wraps=MetadataReport.from_json
    ) as parse:
        if mode in {"valid", "absent"}:
            result = application.activity()
            assert parse.call_count == (1 if mode == "absent" else 0)
            assert [event["work_label"] for event in result["events"]] == [
                report.target.current_title
            ] * 2
            assert "validated_reports" not in result
            assert "report_documents" not in result
        else:
            with pytest.raises(GuardedApplicationError, match="^activity$"):
                application.activity()
            assert parse.call_count == 0


def test_history_defers_backup_and_permission_plan() -> None:
    class Repository(_ActivityPagedRepository):
        def field_effect_backup_ready(self, *, fresh=False):
            raise AssertionError("history must not check backup readiness")

        def pending_field_effect_plan_entries(self, *_args):
            raise AssertionError("history must not read the write plan")

        def field_effect_plan_documents(self, _decision_ids):
            raise AssertionError("history must not read the write plan")

    service = ContinuousGuardedApplication(
        Repository(_decisions(1)),
        {},
        {},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
        activity_only=True,
    )
    history = service.activity()
    assert history["backup_ready"] is None
    assert history["example"] is None
    assert history["schema_version"] == CONTINUOUS_FIELD_ACTIVITY_SCHEMA
    assert history["prepared"]["total"] == 1


@pytest.mark.parametrize(
    ("malformed", "backup", "prepared", "code"),
    (
        (True, False, False, "consent"),
        (False, False, False, "backup"),
        (False, True, False, "not_ready"),
        (False, True, True, "capability"),
    ),
)
def test_enable_preserves_combined_invalid_rejection_precedence(
    malformed, backup, prepared, code
):
    class Repository(_PagedRepository):
        def field_effect_backup_ready(self, *, fresh=False):
            assert fresh
            return backup

    repository = Repository(_decisions(1) if prepared else [])
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _DeniedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 1,
        lambda *_: None,
    )
    with pytest.raises(GuardedApplicationError) as raised:
        service.enable((("alpha", ("invalid" if malformed else "title",)),))
    assert raised.value.code == code


class _QuestionCheckRepository(_HoldRepository):
    """Records each question-check retry the schedule asks for."""

    def __init__(self) -> None:
        super().__init__()
        self.retries: list[tuple[object, int, bool]] = []

    def retry_question_checks(
        self, library, retried_at, *, provisional_only=False, settled=None
    ):
        self.retries.append((library, retried_at, provisional_only))
        return 0


@pytest.mark.parametrize(
    "beside_preparation", (True, False), ids=("runs", "projection")
)
def test_the_schedule_sweeps_waiting_question_checks_beside_resume(
    beside_preparation: bool,
) -> None:
    """T12: each schedule pass, beside Resume's completion, asks the store to
    check again every question check left waiting on a plan or a Resume
    (ADR-0108); like the completion, only where the application runs beside
    preparation, never from the read-only Activity projection."""
    repository = _QuestionCheckRepository()
    progress = SimpleNamespace(
        scan_id="review_scan", state="processing", rescan_requested=False, updated_at=1
    )
    service = ContinuousGuardedApplication(
        repository,
        cast(
            "dict[tuple[str, str], GuardedFieldApplication]",
            {("primary", "alpha"): _Planner()},
        ),
        {("primary", "alpha"): _AllowedCapability()},
        _Authority(),
        (("primary", "alpha"),),
        lambda: 7,
        lambda *_: progress,
        scan_progress=(lambda *_: progress) if beside_preparation else None,
    )
    service.schedule()
    assert repository.retries == ([(None, 7, True)] if beside_preparation else [])


@pytest.mark.parametrize("walked", [False, True], ids=["last_page", "at_rest"])
def test_an_answer_the_retry_settles_is_planned_in_the_same_run(walked: bool) -> None:
    """The retry names the case it settled, and the run takes its decision,
    which sorts behind the cursor, by one read of that case: as a walk reads
    its empty last page, or once the walk is over (#2246)."""
    decisions = _decisions(101)
    carried = decisions[0]
    service, repository, planners, _, now = _walk_service(
        decisions[1:], consented=(carried.review_case_id,)
    )
    service._scan_progress = lambda *_: None
    owed = [] if walked else [carried]

    def retry(library, retried_at, *, provisional_only, settled):
        # A page has been read, so the cursor is past the carried decision.
        if owed and repository.whole_reads:
            repository.decisions = decisions
            settled(owed.pop().review_case_id, False)

    repository.retry_question_checks = retry
    repository.pending_owner_field_resumes = lambda *_: ()
    service._run_until_idle()
    if walked:
        assert repository.case_reads == []
        owed.append(carried)
        now[0] += 5
        service._run_until_idle()
    assert planners[("primary", "beta")].planned == [carried.decision_id]
    assert repository.case_reads == [carried.review_case_id]
    assert repository.whole_reads == 2
    service._run_until_idle()
    assert (repository.whole_reads, len(repository.case_reads)) == (2, 1)


def test_each_pass_lifts_a_field_hold_once_its_time_has_passed() -> None:
    """The worker's own pass lifts a hold and starts the walk over (#2188)."""
    service, repository, _, _, now = _walk_service([])
    announced: list[tuple[str, str | None]] = []
    service.attach_updates(lambda topic, case: announced.append((topic, case)))
    now[0] = 1_000
    repository.suspensions[("destination", "primary", "cover")] = (
        "unexpected_effect_behavior",
        1_000,
    )
    repository.suspensions[("destination", "primary", "title")] = (
        "field_unavailable",
        1_000,
    )
    service._run_until_idle()
    generation = service._schedule_generation
    announced.clear()
    # The hold's whole hour after the answer is not yet past it.
    now[0] = 1_000 + FIELD_HOLD_FIRST_SECONDS
    service._run_until_idle()
    assert ("destination", "primary", "cover") in repository.suspensions
    assert service._schedule_generation == generation
    assert announced == []
    now[0] += 1
    service._run_until_idle()
    assert ("destination", "primary", "cover") not in repository.suspensions
    # Only the hold lifts; a refusal waits for an observation that disproves it.
    assert ("destination", "primary", "title") in repository.suspensions
    assert service._schedule_generation == generation + 1
    assert service._walk_cause == "wake"
    assert ("activity", None) in announced and ("library", None) in announced
    announced.clear()
    service._run_until_idle()
    assert service._schedule_generation == generation + 1
    assert announced == []


def test_each_pass_revives_due_stopped_writes_and_announces_activity() -> None:
    """The worker's own pass tries stopped writes again once they are due
    and starts the walk over; a pass that revives nothing is quiet (#2245)."""
    service, repository, _, _, now = _walk_service([])
    announced: list[tuple[str, str | None]] = []
    service.attach_updates(lambda topic, case: announced.append((topic, case)))
    now[0] = FIELD_HOLD_FIRST_SECONDS
    service._run_until_idle()
    # No stopped write can be due within the epoch's first wait.
    assert repository.retries_asked == []
    generation = service._schedule_generation
    now[0] = FIELD_HOLD_FIRST_SECONDS + 1
    service._run_until_idle()
    assert repository.retries_asked == [FIELD_HOLD_FIRST_SECONDS + 1]
    assert service._schedule_generation == generation
    assert announced == []
    repository.retries_due = 2
    now[0] += 1
    service._run_until_idle()
    assert service._schedule_generation == generation + 1
    assert service._walk_cause == "wake"
    assert announced.count(("activity", None)) == 1
    assert ("library", None) not in announced
    repository.retries_due = 0
    announced.clear()
    service._run_until_idle()
    assert service._schedule_generation == generation + 1
    assert announced == []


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
