"""The write worker outlives a failed pass and sends each write once (#2623).

These run the real worker thread against the real store. The locks are real
too: another connection holds the database, as a long page read or a second
process would, with the busy timeout shortened so a test waits a fraction of a
second rather than five.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from itertools import pairwise
from unittest.mock import patch

import pytest

from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
    _unexpected,
)
from mechanical_librarian.application.field_effects import (
    GuardedApplicationError,
    TargetEffectResult,
    TargetObservation,
    TargetServiceUnavailable,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.operation_admission import AdmissionClosedError
from mechanical_librarian.domain.field_effect import FieldEffectError, FieldEffectPlan
from tests.support.field_effects import _EffectEnvironment, _plan, effects  # noqa: F401

_BUSY_MILLISECONDS = 200


def _service(
    effects: _EffectEnvironment,  # noqa: F811
    monotonic: Callable[[], float] = time.monotonic,
) -> ContinuousGuardedApplication:
    return ContinuousGuardedApplication(
        effects.repository,
        {("primary", "books"): effects.service},
        {("primary", "books"): effects.capabilities},
        effects.authority,
        (("primary", "books"),),
        effects.clock,
        lambda *_: None,
        polling_seconds=0.1,
        monotonic=monotonic,
    )


def _count_sends(effects: _EffectEnvironment) -> list[str]:  # noqa: F811
    """Each plan id the target is asked to write, in order.

    The fake target answers a repeated idempotency key from memory, which
    Audiobookshelf does not, so a second request must be counted here.
    """
    sent: list[str] = []
    apply = effects.target.apply

    def counted(plan: FieldEffectPlan) -> TargetEffectResult:
        sent.append(plan.plan_id)
        return apply(plan)

    effects.target.apply = counted  # type: ignore[method-assign]  # reason: counts target requests on the instance under test.
    return sent


def _until(condition: Callable[[], bool], seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.02)


@contextmanager
def _held(
    effects: _EffectEnvironment,  # noqa: F811
    begin: str,
) -> Iterator[sqlite3.Connection]:
    """Another connection holding the database, then letting it go."""
    other = sqlite3.connect(effects.database_path, isolation_level=None, timeout=5)
    try:
        other.execute(begin)
        if begin == "BEGIN":
            # A read holds its shared lock until the transaction ends.
            other.execute("SELECT count(*) FROM field_effects").fetchall()
        yield other
    finally:
        if other.in_transaction:
            other.execute("ROLLBACK")
        other.close()


def _events(stderr: str) -> list[dict[str, object]]:
    return [
        event
        for event in (
            json.loads(line) for line in stderr.splitlines() if line[:1] == "{"
        )
        if event.get("event") == "field_application_pass_failed"
    ]


@pytest.fixture
def short_busy_timeout(effects: _EffectEnvironment) -> None:  # noqa: F811
    effects.repository._connection.execute(  # noqa: SLF001
        f"PRAGMA busy_timeout={_BUSY_MILLISECONDS}"
    )


@pytest.mark.usefixtures("short_busy_timeout")
def test_worker_outlives_a_locked_database_and_then_sends_the_write_once(
    effects: _EffectEnvironment,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    operation = _plan(effects, suffix="1")
    sent = _count_sends(effects)
    service = _service(effects)
    service.set_paused(True)
    try:
        service.start()
        with _held(effects, "BEGIN EXCLUSIVE"):
            service.wake()
            # The pass's first read cannot get the database. Before #2623 the
            # raw `sqlite3.OperationalError` ended the thread here.
            _until(lambda: service._last_failure == "unavailable")  # noqa: SLF001
            time.sleep(0.5)
            assert service._thread is not None and service._thread.is_alive()  # noqa: SLF001
        service.set_paused(False)
        _until(
            lambda: effects.service.status(operation.plan.plan_id).state == "verified"
        )
        _until(lambda: service._last_failure is None)  # noqa: SLF001
        assert sent == [operation.plan.plan_id]
        assert effects.target.read(operation.plan).value == operation.plan.desired_value
        assert service._thread.is_alive()  # noqa: SLF001
    finally:
        service.begin_drain()
    # Logged once for the whole outage, by type only.
    assert _events(capsys.readouterr().err) == [
        {
            "code": "unexpected",
            "error": "OperationalError",
            "event": "field_application_pass_failed",
            "level": "warning",
            "sqlite_error_code": sqlite3.SQLITE_BUSY,
        }
    ]


@pytest.mark.usefixtures("short_busy_timeout")
def test_a_write_sent_while_a_read_blocks_its_record_is_read_back_not_sent_again(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """A long read holds the database as the sent write is recorded."""
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id
    sent = _count_sends(effects)
    holding: list[sqlite3.Connection] = []
    release = threading.Event()

    def hold_a_read(_: object) -> None:
        other = sqlite3.connect(
            effects.database_path, isolation_level=None, check_same_thread=False
        )
        other.execute("BEGIN")
        other.execute("SELECT count(*) FROM field_effects").fetchall()
        holding.append(other)
        release.set()

    effects.target.after_apply = hold_a_read
    service = _service(effects)
    try:
        service.start()
        assert release.wait(10)
        # The target holds the value; the store cannot yet say so.
        _until(lambda: service._last_failure is not None)  # noqa: SLF001
        assert effects.target.read(operation.plan).value == operation.plan.desired_value
        assert service._thread is not None and service._thread.is_alive()  # noqa: SLF001
        holding[0].execute("ROLLBACK")
        holding[0].close()
        _until(lambda: effects.service.status(plan_id).state == "verified")
        _until(lambda: service._last_failure is None)  # noqa: SLF001
        assert sent == [plan_id]
    finally:
        for other in holding:
            other.close()
        service.begin_drain()


def test_a_write_claimed_by_a_failed_pass_is_handed_back_and_sent_once(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id
    sent = _count_sends(effects)
    transition = effects.repository.transition_field_effect
    failed: list[str] = []

    def fail_the_first_send_record(
        plan: str, expected: str, state: str, *args: object
    ) -> object:
        if (expected, state) == ("claimed", "applying") and not failed:
            failed.append(plan)
            raise sqlite3.OperationalError("database is locked")
        return transition(plan, expected, state, *args)  # type: ignore[arg-type]  # reason: passes the repository's own arguments through.

    service = _service(effects)
    with patch.object(
        effects.repository, "transition_field_effect", fail_the_first_send_record
    ):
        try:
            service.start()
            _until(lambda: effects.service.status(plan_id).state == "verified")
        finally:
            service.begin_drain()
    assert failed == [plan_id]
    assert sent == [plan_id]


@pytest.mark.parametrize(
    "error",
    [
        MetadataReportError("question check retry failed"),
        sqlite3.OperationalError("database is locked"),
        RuntimeError("unexpected"),
        OSError("disk I/O error"),
    ],
    ids=["metadata_report", "sqlite", "runtime", "os"],
)
def test_worker_outlives_any_error_a_pass_raises(
    effects: _EffectEnvironment,  # noqa: F811
    error: Exception,
) -> None:
    operation = _plan(effects, suffix="1")
    sent = _count_sends(effects)
    cleanups = effects.repository.pending_field_effect_cleanups
    raised: list[Exception] = []
    armed = threading.Event()

    def fail_once(limit: int, now: int) -> tuple[str, ...]:
        # Armed once the start's own recovery has run, so it is the worker's
        # pass that fails.
        if armed.is_set() and not raised:
            raised.append(error)
            raise error
        return cleanups(limit, now)

    service = _service(effects)
    service.set_paused(True)
    with patch.object(effects.repository, "pending_field_effect_cleanups", fail_once):
        try:
            service.start()
            armed.set()
            service.wake()
            _until(lambda: bool(raised))
            service.set_paused(False)
            _until(
                lambda: (
                    effects.service.status(operation.plan.plan_id).state == "verified"
                )
            )
            assert service._thread is not None and service._thread.is_alive()  # noqa: SLF001
        finally:
            service.begin_drain()
    assert raised == [error]
    assert sent == [operation.plan.plan_id]


def test_a_closed_database_still_ends_the_worker(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    _plan(effects, suffix="1")
    sent = _count_sends(effects)

    armed = threading.Event()
    cleanups = effects.repository.pending_field_effect_cleanups

    def closed(limit: int, now: int) -> tuple[str, ...]:
        if armed.is_set():
            raise AdmissionClosedError("database admission is closed")
        return cleanups(limit, now)

    service = _service(effects)
    service.set_paused(True)
    with patch.object(effects.repository, "pending_field_effect_cleanups", closed):
        service.start()
        armed.set()
        service.wake()
        assert service._thread is not None  # noqa: SLF001
        service._thread.join(5)  # noqa: SLF001
        assert not service._thread.is_alive()  # noqa: SLF001
    assert sent == []
    service.begin_drain()


def test_a_lasting_failure_is_logged_again_only_when_it_changes(
    effects: _EffectEnvironment,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    errors: list[Exception] = [
        RuntimeError("one"),
        RuntimeError("two"),
        OSError("three"),
        OSError("four"),
    ]
    cleanups = effects.repository.pending_field_effect_cleanups
    armed = threading.Event()

    def failing(limit: int, now: int) -> tuple[str, ...]:
        if armed.is_set() and errors:
            raise errors.pop(0)
        return cleanups(limit, now)

    service = _service(effects)
    with patch.object(effects.repository, "pending_field_effect_cleanups", failing):
        try:
            service.start()
            armed.set()
            service.wake()
            _until(lambda: not errors and service._last_failure is None)  # noqa: SLF001
        finally:
            service.begin_drain()
    assert [event["error"] for event in _events(capsys.readouterr().err)] == [
        "RuntimeError",
        "OSError",
    ]


def _strand_claimed(effects: _EffectEnvironment, plan_id: str) -> None:  # noqa: F811
    """Leave `plan_id` claimed with nothing sent, as a pass that failed
    recording its send would."""
    transition = effects.repository.transition_field_effect

    def refuse(plan: str, expected: str, state: str, *args: object) -> object:
        if (expected, state) == ("claimed", "applying"):
            raise sqlite3.OperationalError("database is locked")
        return transition(plan, expected, state, *args)  # type: ignore[arg-type]  # reason: passes the repository's own arguments through.

    with (
        patch.object(effects.repository, "transition_field_effect", refuse),
        pytest.raises(sqlite3.OperationalError),
    ):
        effects.service.apply(plan_id)
    assert effects.service.status(plan_id).state == "claimed"


def test_a_failed_dormant_start_recovery_is_owed_to_the_first_pass(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id
    _strand_claimed(effects, plan_id)
    sent = _count_sends(effects)
    pending = effects.repository.pending_field_effect_plan_ids
    refused: list[int] = []

    def refuse_once(limit: int, **kwargs: object) -> tuple[str, ...]:
        if not refused:
            refused.append(limit)
            raise sqlite3.OperationalError("database is locked")
        return pending(limit, **kwargs)  # type: ignore[arg-type]  # reason: passes the repository's own arguments through.

    service = _service(effects)
    with patch.object(effects.repository, "pending_field_effect_plan_ids", refuse_once):
        try:
            service.start_dormant()
            service.admit()
            _until(lambda: effects.service.status(plan_id).state == "verified")
            # The start's own recovery is not a pass: it starts no run (#2711).
            assert service._failing_since is None  # noqa: SLF001
            assert not service.writes_failing
        finally:
            service.begin_drain()
    assert refused == [100]
    assert sent == [plan_id]


def test_only_claimed_and_sent_writes_are_interrupted(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    claimed = _plan(effects, suffix="1")
    _strand_claimed(effects, claimed.plan.plan_id)
    read_back = _plan(effects, destination="subtitle", suffix="2")

    def lose_read_back(_: object) -> None:
        effects.target.fail_read_next = True

    effects.target.after_apply = lose_read_back
    assert effects.service.apply(read_back.plan.plan_id).state == "reconciling"
    served = frozenset({("primary", "books")})
    assert effects.repository.pending_field_effect_plan_ids(
        100, served=served, interrupted=True
    ) == (claimed.plan.plan_id,)
    assert set(
        effects.repository.pending_field_effect_plan_ids(100, served=served)
    ) == {claimed.plan.plan_id, read_back.plan.plan_id}


class _Clock:
    """The worker's monotonic clock, moved by hand."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _counted_passes(effects: _EffectEnvironment) -> list[int]:  # noqa: F811
    """One entry per pass that read the pending cleanups, its first read."""
    reads: list[int] = []
    cleanups = effects.repository.pending_field_effect_cleanups

    def counted(limit: int, now: int) -> tuple[str, ...]:
        reads.append(limit)
        return cleanups(limit, now)

    effects.repository.pending_field_effect_cleanups = counted  # type: ignore[method-assign]  # reason: counts passes on the instance under test.
    return reads


def _passes_counted_at(
    service: ContinuousGuardedApplication, clock: _Clock
) -> list[float]:
    """The clock reading of each pass whose failure accounting has finished.

    A negative assertion waits for one of these at the clock it set, rather
    than sleeping and hoping the worker has evaluated it.
    """
    seen: list[float] = []
    count_pass = service._count_pass  # noqa: SLF001

    def counted(unexpected: bool, *, completed: bool = False) -> None:
        at = clock.now
        count_pass(unexpected, completed=completed)
        seen.append(at)

    service._count_pass = counted  # type: ignore[method-assign]  # noqa: SLF001  # reason: observes the instance under test.
    return seen


@pytest.mark.usefixtures("short_busy_timeout")
@pytest.mark.parametrize("pending", [True, False], ids=["pending", "nothing_pending"])
def test_a_database_another_connection_keeps_locked_counts(
    effects: _EffectEnvironment,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
    pending: bool,
) -> None:
    """The issue's own case: another process holds the write lock (#2711).

    The store wraps the database error in its own, so this failure is not the
    bare kind #2623 logs; it still counts, by its cause. With nothing to
    write, the same lock stops nothing and every pass completes.
    """
    if pending:
        _plan(effects, suffix="1")
    passes = _counted_passes(effects)
    clock = _Clock()
    service = _service(effects, clock)
    try:
        with _held(effects, "BEGIN IMMEDIATE"):
            service.start()
            if pending:
                _until(lambda: service._failing_since == 0.0)  # noqa: SLF001
                assert service._last_failure == "persistence"  # noqa: SLF001
                clock.now = 1800.0
                _until(lambda: service.writes_failing)
            else:
                reads = len(passes)
                clock.now = 1800.0
                _until(lambda: len(passes) >= reads + 5)
                assert service._failing_since is None  # noqa: SLF001
                assert not service.writes_failing
                assert service._last_failure is None  # noqa: SLF001
        if pending:
            _until(lambda: not service.writes_failing)
    finally:
        service.begin_drain()
    assert [event["error"] for event in _events(capsys.readouterr().err)] == (
        ["OperationalError"] if pending else []
    )


def test_writes_failing_after_30_minutes_and_cleared_by_a_completed_pass(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    clock = _Clock()
    failing = threading.Event()
    cleanups = effects.repository.pending_field_effect_cleanups

    def fail(limit: int, now: int) -> tuple[str, ...]:
        if failing.is_set():
            raise RuntimeError("unexpected")
        return cleanups(limit, now)

    service = _service(effects, clock)
    counted = _passes_counted_at(service, clock)
    announced: list[bool] = []
    service.attach_updates(
        lambda topic, _: (
            announced.append(service.writes_failing) if topic == "activity" else None
        )
    )
    with patch.object(effects.repository, "pending_field_effect_cleanups", fail):
        try:
            service.start()
            failing.set()
            service.wake()
            _until(lambda: service._failing_since == 0.0)  # noqa: SLF001
            clock.now = 1799.0
            _until(lambda: 1799.0 in counted)
            assert service._last_failure == "unavailable"  # noqa: SLF001
            assert not service.writes_failing
            assert service.activity()["writes_failing"] is False
            clock.now = 1800.0
            _until(lambda: service.writes_failing)
            assert service.activity()["writes_failing"] is True
            _until(lambda: announced[-1] is True)
            failing.clear()
            _until(lambda: not service.writes_failing)
            assert service.activity()["writes_failing"] is False
            _until(lambda: announced[-1] is False)
        finally:
            service.begin_drain()
    # Each flip was announced once, as it happened.
    flips = [now for before, now in pairwise(announced) if before != now]
    assert flips == [True, False]


@pytest.mark.usefixtures("short_busy_timeout")
def test_a_lock_that_clears_before_30_minutes_stays_quiet(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """A fault that clears ends the run; the next one starts from zero."""
    _plan(effects, suffix="1")
    clock = _Clock()
    service = _service(effects, clock)
    counted = _passes_counted_at(service, clock)
    service.set_paused(True)
    try:
        service.start()
        with _held(effects, "BEGIN EXCLUSIVE"):
            service.wake()
            _until(lambda: service._failing_since == 0.0)  # noqa: SLF001
            clock.now = 1799.0
            _until(lambda: 1799.0 in counted)
            assert not service.writes_failing
        _until(lambda: service._failing_since is None)  # noqa: SLF001
        with _held(effects, "BEGIN EXCLUSIVE"):
            service.wake()
            _until(lambda: service._failing_since == 1799.0)  # noqa: SLF001
            # 30 minutes since this fault began, not since the first one.
            clock.now = 3598.0
            _until(lambda: 3598.0 in counted)
            assert not service.writes_failing
            clock.now = 3599.0
            _until(lambda: service.writes_failing)
    finally:
        service.begin_drain()


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (sqlite3.OperationalError("database is locked"), "OperationalError"),
        (OSError("disk I/O error"), "OSError"),
        (FieldEffectError("authority_binding"), None),
        (GuardedApplicationError("paused"), None),
        (ValueError("stored decision"), None),
        (TargetServiceUnavailable("connection", "connection_unavailable"), None),
        (None, None),
    ],
    ids=["sqlite", "os", "field", "guarded", "value", "target", "none"],
)
def test_an_unexpected_error_is_named_by_the_first_unclassified_cause(
    error: BaseException | None, expected: str | None
) -> None:
    assert _unexpected(error) == expected
    wrapped = GuardedApplicationError("persistence")
    inner = FieldEffectError("persistence")
    inner.__cause__ = error
    wrapped.__cause__ = inner
    assert _unexpected(wrapped) == expected
    # An Audiobookshelf outage stops the walk, whatever it wraps.
    outage = TargetServiceUnavailable("connection", "connection_unavailable")
    outage.__cause__ = error
    assert _unexpected(outage) is None


@pytest.mark.parametrize(
    ("error", "logged"),
    [
        (FieldEffectError("authority_binding"), []),
        # Raised bare it is still logged as #2623 logs, but never counted.
        (
            TargetServiceUnavailable("connection", "connection_unavailable"),
            ["TargetServiceUnavailable"],
        ),
    ],
    ids=["classified", "target"],
)
def test_an_expected_failure_never_counts_and_ends_a_run(
    effects: _EffectEnvironment,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    logged: list[str],
) -> None:
    clock = _Clock()
    raised: list[Exception] = []
    failure: list[Exception] = []
    cleanups = effects.repository.pending_field_effect_cleanups

    def fail(limit: int, now: int) -> tuple[str, ...]:
        if failure:
            raised.append(failure[0])
            raise failure[0]
        return cleanups(limit, now)

    service = _service(effects, clock)
    with patch.object(effects.repository, "pending_field_effect_cleanups", fail):
        try:
            service.start()
            # An unexpected run already under way...
            failure.append(RuntimeError("unexpected"))
            service.wake()
            _until(lambda: service._failing_since == 0.0)  # noqa: SLF001
            # ...that an expected failure ends, however long it lasts.
            failure[0] = error
            count = len(raised)
            _until(lambda: raised[-1] is error and len(raised) >= count + 3)
            assert service._failing_since is None  # noqa: SLF001
            clock.now = 1860.0
            count = len(raised)
            _until(lambda: len(raised) >= count + 3)
            assert service._failing_since is None  # noqa: SLF001
            assert not service.writes_failing
        finally:
            service.begin_drain()
    assert [event["error"] for event in _events(capsys.readouterr().err)] == [
        "RuntimeError",
        *logged,
    ]


def test_a_report_stays_until_a_pass_completes(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """An expected failure ends a run not yet reported, but only a completed
    pass clears a report already made (#2711)."""
    clock = _Clock()
    raised: list[Exception] = []
    failure: list[Exception] = []
    cleanups = effects.repository.pending_field_effect_cleanups

    def fail(limit: int, now: int) -> tuple[str, ...]:
        if failure:
            raised.append(failure[0])
            raise failure[0]
        return cleanups(limit, now)

    service = _service(effects, clock)
    with patch.object(effects.repository, "pending_field_effect_cleanups", fail):
        try:
            service.start()
            failure.append(RuntimeError("unexpected"))
            service.wake()
            _until(lambda: service._failing_since == 0.0)  # noqa: SLF001
            clock.now = 1800.0
            _until(lambda: service.writes_failing)
            expected = FieldEffectError("authority_binding")
            failure[0] = expected
            count = len(raised)
            _until(lambda: raised[-1] is expected and len(raised) >= count + 3)
            assert service.writes_failing
            failure.clear()
            _until(lambda: not service.writes_failing)
            assert service._failing_since is None  # noqa: SLF001
        finally:
            service.begin_drain()


def test_a_failure_after_a_pass_that_wrote_starts_a_new_run(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """A run counts passes that failed with nothing written between them.

    One lock, then a pass that writes for 40 minutes and fails at its end on
    another lock: the store worked in between, so no report (#2711 second
    review).
    """
    operation = _plan(effects, suffix="1")
    clock = _Clock()
    locks: list[str] = []
    service = _service(effects, clock)
    lift = service._lift_expired_holds  # noqa: SLF001
    selection = effects.repository.next_field_effect_plan_id
    apply = effects.target.apply

    def lift_locked_once() -> None:
        if not locks:
            locks.append("first")
            raise sqlite3.OperationalError("database is locked")
        lift()

    def long_apply(plan: FieldEffectPlan) -> TargetEffectResult:
        clock.now = 2400.0
        locks.append("sent")
        return apply(plan)

    def selection_locked_after_the_write(library: str | None) -> tuple[str, str] | None:
        if locks[-1:] == ["sent"]:
            locks.append("second")
            raise sqlite3.OperationalError("database is locked")
        return selection(library)

    reported: list[bool] = []
    count = service._count_pass  # noqa: SLF001

    def counted(unexpected: bool, *, completed: bool = False) -> None:
        count(unexpected, completed=completed)
        reported.append(service.writes_failing)

    service._lift_expired_holds = lift_locked_once  # type: ignore[method-assign]  # noqa: SLF001  # reason: fails one pass on the instance under test.
    service._count_pass = counted  # type: ignore[method-assign]  # noqa: SLF001  # reason: records each counted pass.
    effects.target.apply = long_apply  # type: ignore[method-assign]  # reason: the write takes 40 minutes on the hand clock.
    effects.repository.next_field_effect_plan_id = selection_locked_after_the_write  # type: ignore[method-assign,assignment]  # reason: fails the pass after the write.
    try:
        service.start()
        _until(lambda: "second" in locks)
        _until(lambda: len(reported) >= 3)
    finally:
        service.begin_drain()
    assert effects.service.status(operation.plan.plan_id).state == "verified"
    assert True not in reported
    assert service._failing_since is None or service._failing_since == 2400.0  # noqa: SLF001


def test_a_write_that_lands_clears_a_report(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """A report says nothing is being written; once a write lands it ends,
    even while one write that recovery cannot settle fails every pass."""
    clock = _Clock()
    service = _service(effects, clock)

    def recovery_never_settles() -> None:
        try:
            raise OSError("restore point unreadable")
        except OSError as error:
            raise GuardedApplicationError("recovery") from error

    service._recover_interrupted = recovery_never_settles  # type: ignore[method-assign]  # noqa: SLF001  # reason: one write recovery cannot settle.
    service._dormant_start = False  # noqa: SLF001
    try:
        with patch.object(
            service,
            "_lift_expired_holds",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            service.start()
            _until(lambda: service._failing_since == 0.0)  # noqa: SLF001
            clock.now = 1900.0
            _until(lambda: service.writes_failing)
        later = _plan(effects, suffix="2")
        service.wake()
        _until(lambda: effects.service.status(later.plan.plan_id).state == "verified")
        _until(lambda: not service.writes_failing)
    finally:
        service.begin_drain()


@pytest.mark.parametrize("settled", [1, 0], ids=["settled", "none_settled"])
def test_a_recovery_that_settles_a_write_is_progress_though_another_fails(
    effects: _EffectEnvironment,  # noqa: F811
    settled: int,
) -> None:
    """Recovery that settles a write before another's fails clears the run as
    a write the pass applies does; one that settles nothing does not."""
    service = _service(effects)

    def drain(
        pending: Callable[[int], tuple[str, ...]],
        recover: Callable[[str], object],
        failures: list[Exception],
    ) -> int:
        failures.append(OSError("restore point unreadable"))
        return settled

    service._pass_progressed = False  # noqa: SLF001
    with (
        patch.object(service, "_drain_recovery", drain),
        pytest.raises(GuardedApplicationError, match="recovery"),
    ):
        service._recover_interrupted()  # noqa: SLF001
    assert service._pass_progressed is bool(settled)  # noqa: SLF001


def test_an_audiobookshelf_outage_never_counts(
    effects: _EffectEnvironment,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A write waiting on a lost connection: every pass completes (#2711)."""
    operation = _plan(effects, suffix="1")
    passes = _counted_passes(effects)
    sent = _count_sends(effects)

    def unavailable(plan: FieldEffectPlan) -> TargetObservation:
        raise TargetServiceUnavailable("connection", "connection_unavailable")

    effects.target.read = unavailable  # type: ignore[method-assign]  # reason: the connection stays lost for the whole test.
    effects.capabilities.category = "connection_unavailable"
    clock = _Clock()
    service = _service(effects, clock)
    try:
        service.start()
        _until(lambda: len(passes) >= 3)
        clock.now = 1860.0
        reads = len(passes)
        _until(lambda: len(passes) >= reads + 5)
        assert service._failing_since is None  # noqa: SLF001
        assert not service.writes_failing
    finally:
        service.begin_drain()
    assert sent == []
    assert effects.service.status(operation.plan.plan_id).state != "verified"
    assert _events(capsys.readouterr().err) == []
