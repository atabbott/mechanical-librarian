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
from unittest.mock import patch

import pytest

from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import TargetEffectResult
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.operation_admission import AdmissionClosedError
from mechanical_librarian.domain.field_effect import FieldEffectPlan
from tests.support.field_effects import _EffectEnvironment, _plan, effects  # noqa: F401

_BUSY_MILLISECONDS = 200


def _service(effects: _EffectEnvironment) -> ContinuousGuardedApplication:  # noqa: F811
    return ContinuousGuardedApplication(
        effects.repository,
        {("primary", "books"): effects.service},
        {("primary", "books"): effects.capabilities},
        effects.authority,
        (("primary", "books"),),
        effects.clock,
        lambda *_: None,
        polling_seconds=0.1,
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

    def fail_once(limit: int) -> tuple[str, ...]:
        # Armed once the start's own recovery has run, so it is the worker's
        # pass that fails.
        if armed.is_set() and not raised:
            raised.append(error)
            raise error
        return cleanups(limit)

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

    def closed(limit: int) -> tuple[str, ...]:
        if armed.is_set():
            raise AdmissionClosedError("database admission is closed")
        return cleanups(limit)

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

    def failing(limit: int) -> tuple[str, ...]:
        if armed.is_set() and errors:
            raise errors.pop(0)
        return cleanups(limit)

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
