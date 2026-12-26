"""The server's own delete of the restore point on its day (#2187).

`RestorePointLapse` over fakes: when it checks, how long it waits, when it
stops, the one event each attempted delete writes, and the renewal of the
kept copies after a clock step forward (#2769). The delete itself is
`lapse_restore_point`, proved in `test_restore_point.py`, and the served
generation's check over real folders in `test_restore_point_web.py`.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable

import pytest

from mechanical_librarian.application import restore_point_lapse
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.operation_admission import AdmissionClosedError
from mechanical_librarian.application.regenerate_derived import (
    Refusal,
    RegenerationRefusal,
    RestorePointChanged,
)
from mechanical_librarian.application.restore_point_lapse import (
    ClockSteps,
    RestorePointLapse,
)

_NOW = 1_800_000_000


def _steady() -> ClockSteps:
    """A watcher whose clock never steps."""
    return ClockSteps(wall=lambda: _NOW, elapsed=lambda: 0.0)


def _direct(work: Callable[[], bool | None]) -> bool | None:
    """The gate's hold, as a fake: runs the work at once."""
    return work()


def _unused() -> None:
    raise AssertionError("no clock step, so nothing is renewed")


def _events(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for line in capsys.readouterr().err.splitlines()
        if '"restore_point_lapse"' in line
    ]


def _lapse(
    lapse: Callable[[], bool], deletes_at: int | None = None
) -> RestorePointLapse:
    return RestorePointLapse(
        serialized=_direct,
        lapse=lapse,
        deletes_at=lambda: deletes_at,
        restamp=_unused,
        clock=lambda: _NOW,
        steps=_steady(),
    )


@pytest.mark.parametrize(
    ("deletes_at", "wait"),
    [
        (None, 3600),
        (_NOW + 100, 100),
        (_NOW + 3600, 3600),
        (_NOW + 30 * 86_400, 3600),
        (_NOW, 1),
        (_NOW - 50, 1),
    ],
    ids=["no_day", "in_100_seconds", "in_an_hour", "in_30_days", "now", "past"],
)
def test_it_waits_until_the_day_or_an_hour_and_at_least_a_second(
    deletes_at: int | None, wait: int, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _lapse(lambda: False, deletes_at).check() == wait
    # Nothing was due, so nothing is logged.
    assert _events(capsys) == []


def test_a_delete_is_logged_once_and_the_next_check_is_within_the_hour(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _lapse(lambda: True).check() == 3600
    assert _events(capsys) == [{"event": "restore_point_lapse", "outcome": "deleted"}]


def _raises(error: Exception) -> Callable[[], bool]:
    def lapse() -> bool:
        raise error

    return lapse


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (RestorePointChanged(), "changed"),
        (RegenerationRefusal(Refusal.BACKUP_UNSAFE), "unsafe"),
        (RegenerationRefusal(Refusal.IN_USE), "failed"),
        (MetadataReportError("restore point delete stopped"), "failed"),
        (OSError("lost"), "failed"),
    ],
    ids=["changed", "unsafe", "other_refusal", "stopped", "os_error"],
)
def test_a_delete_that_did_not_happen_is_logged_and_tried_again_in_an_hour(
    error: Exception, outcome: str, capsys: pytest.CaptureFixture[str]
) -> None:
    read: list[bool] = []

    def deletes_at() -> int | None:
        read.append(True)
        return _NOW + 10

    lapse = RestorePointLapse(
        serialized=_direct,
        lapse=_raises(error),
        deletes_at=deletes_at,
        restamp=_unused,
        clock=lambda: _NOW,
        steps=_steady(),
    )
    assert lapse.check() == 3600
    assert read == []
    assert _events(capsys) == [{"event": "restore_point_lapse", "outcome": outcome}]


def test_an_unreadable_day_or_clock_is_read_again_in_an_hour(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def deletes_at() -> int | None:
        raise OSError("lost")

    def clock() -> int:
        raise OSError("lost")

    lapse = RestorePointLapse(
        serialized=_direct,
        lapse=lambda: False,
        deletes_at=deletes_at,
        restamp=_unused,
        clock=lambda: _NOW,
        steps=_steady(),
    )
    assert lapse.check() == 3600
    # A clock that fails after the read waits the hour too, so the thread
    # never ends on it.
    lapse = RestorePointLapse(
        serialized=_direct,
        lapse=lambda: False,
        deletes_at=lambda: _NOW + 60,
        restamp=_unused,
        clock=clock,
        steps=_steady(),
    )
    assert lapse.check() == 3600
    assert _events(capsys) == []


def test_the_first_check_runs_when_it_starts_and_it_stops_on_drain() -> None:
    checked = threading.Event()
    calls: list[str] = []

    def lapse() -> bool:
        calls.append("check")
        checked.set()
        return False

    restore = _lapse(lapse, _NOW + 3600)
    restore.start()
    # A second start, as a generation that starts and then admits, adds no
    # second thread.
    restore.start()
    assert checked.wait(10)
    restore.stop()
    assert restore.join(10)
    assert calls == ["check"]
    # Once stopped it does not start again.
    restore.start()
    assert restore.join(1)
    assert calls == ["check"]


def test_the_wait_for_the_day_never_keeps_a_stopping_process_alive() -> None:
    restore = _lapse(lambda: False, _NOW + 3600)
    restore.start()
    try:
        assert restore._thread is not None and restore._thread.daemon
    finally:
        restore.stop()
    assert restore.join(10)


def test_join_says_a_check_is_still_under_way() -> None:
    entered = threading.Event()
    release = threading.Event()

    def lapse() -> bool:
        entered.set()
        release.wait(10)
        return False

    restore = _lapse(lapse, _NOW)
    # Never started: nothing is under way.
    assert restore.join(0)
    restore.start()
    assert entered.wait(10)
    restore.stop()
    assert not restore.join(0.05)
    release.set()
    assert restore.join(10)


def test_a_check_refused_admission_as_it_stops_is_not_logged(
    capsys: pytest.CaptureFixture[str],
) -> None:
    holder: list[RestorePointLapse] = []

    def lapse() -> bool:
        # A drain closes admission before the delete begins.
        holder[0].stop()
        raise AdmissionClosedError

    holder.append(_lapse(lapse))
    assert holder[0].check() == 3600
    assert _events(capsys) == []


def test_a_delete_that_fails_as_it_stops_is_logged(
    capsys: pytest.CaptureFixture[str],
) -> None:
    holder: list[RestorePointLapse] = []

    def lapse() -> bool:
        # The delete began, then a drain stopped the lapse as it failed.
        holder[0].stop()
        raise OSError("lost")

    holder.append(_lapse(lapse))
    assert holder[0].check() == 3600
    assert _events(capsys) == [{"event": "restore_point_lapse", "outcome": "failed"}]


class _Clocks:
    """A wall clock and an elapsed clock the test moves."""

    def __init__(self) -> None:
        self.wall = float(_NOW)
        self.elapsed = 1000.0

    def steps(self) -> ClockSteps:
        return ClockSteps(wall=lambda: self.wall, elapsed=lambda: self.elapsed)

    def move(self, wall: float, elapsed: float) -> None:
        self.wall += wall
        self.elapsed += elapsed


def _recorded(
    calls: list[str], steps: ClockSteps, restamp: Callable[[], None] | None = None
) -> RestorePointLapse:
    def lapse() -> bool:
        calls.append("lapse")
        return False

    def renew() -> None:
        calls.append("restamp")
        if restamp is not None:
            restamp()

    return RestorePointLapse(
        serialized=_direct,
        lapse=lapse,
        deletes_at=lambda: _NOW + 60,
        restamp=renew,
        clock=lambda: _NOW,
        steps=steps,
    )


@pytest.mark.parametrize(
    ("wall", "elapsed", "renewed"),
    [
        (3600 + 61, 3600, True),
        (40 * 86_400, 3600, True),
        (3600 + 60, 3600, False),
        (3600, 3600, False),
        (-86_400, 3600, False),
        # A machine that slept for a day: the elapsed clock counted it.
        (86_400, 86_400, False),
    ],
    ids=["step_61s", "step_40d", "drift_60s", "steady", "back", "slept"],
)
def test_only_a_step_forward_of_over_a_minute_renews_the_copies_first(
    wall: float, elapsed: float, renewed: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    clocks = _Clocks()
    calls: list[str] = []
    lapse = _recorded(calls, clocks.steps())
    # The first check has nothing to compare with.
    assert lapse.check() == 60
    assert calls == ["lapse"]
    clocks.move(wall, elapsed)
    assert lapse.check() == 60
    assert calls == ["lapse", *(["restamp"] if renewed else []), "lapse"]
    # A step is seen until it is renewed: after the renewal the next check
    # compares with this one and renews nothing.
    calls.clear()
    clocks.move(3600, 3600)
    lapse.check()
    assert calls == ["lapse"]
    assert _events(capsys) == []


@pytest.mark.parametrize(
    "error",
    [
        OSError("lost"),
        RegenerationRefusal(Refusal.BACKUP_UNSAFE),
        AdmissionClosedError(),
        MetadataReportError("stopped"),
    ],
    ids=["os_error", "unsafe", "admission_closed", "report_error"],
)
def test_a_failed_renewal_deletes_nothing_and_is_tried_again_unlogged(
    error: Exception, capsys: pytest.CaptureFixture[str]
) -> None:
    """A renewal that fails leaves the step pending: that check deletes
    nothing and waits the hour, and the next one renews first."""
    failures = [error]

    def fail_once() -> None:
        if failures:
            raise failures.pop()

    clocks = _Clocks()
    calls: list[str] = []
    lapse = _recorded(calls, clocks.steps(), fail_once)
    lapse.check()
    clocks.move(86_400, 0)
    assert lapse.check() == 3600
    assert calls == ["lapse", "restamp"]
    clocks.move(3600, 3600)
    assert lapse.check() == 60
    assert calls == ["lapse", "restamp", "restamp", "lapse"]
    clocks.move(3600, 3600)
    lapse.check()
    assert calls == ["lapse", "restamp", "restamp", "lapse", "lapse"]
    assert _events(capsys) == []


def test_a_watcher_that_fails_does_not_stop_the_check() -> None:
    def wall() -> float:
        raise OSError("lost")

    calls: list[str] = []
    lapse = _recorded(calls, ClockSteps(wall=wall, elapsed=lambda: 0.0))
    assert lapse.check() == 60
    assert calls == ["lapse"]


def test_a_watcher_that_fails_to_clear_its_step_does_not_stop_the_check() -> None:
    class Unclearable(ClockSteps):
        def renewed(self, through: int | None = None) -> None:
            raise OSError("lost")

    clocks = _Clocks()
    calls: list[str] = []
    lapse = _recorded(
        calls, Unclearable(wall=lambda: clocks.wall, elapsed=lambda: clocks.elapsed)
    )
    lapse.check()
    clocks.move(86_400, 0)
    assert lapse.check() == 60
    assert calls == ["lapse", "restamp", "lapse"]


def test_a_step_the_stopping_generation_could_not_renew_is_renewed_by_the_next(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The next generation's lapse can check before the one it replaces
    stops. When the stopping one sees the step but its renewal is refused as
    admission closes, it deletes nothing, and the next generation's check
    renews before it decides even though it sees no new step."""
    clocks = _Clocks()
    steps = clocks.steps()
    stopping: list[str] = []
    serving: list[str] = []

    def closed() -> None:
        raise AdmissionClosedError

    old = _recorded(stopping, steps, closed)
    new = _recorded(serving, steps)
    old.check()
    clocks.move(40 * 86_400, 60)
    assert old.check() == 3600
    assert stopping == ["lapse", "restamp"]
    clocks.move(1, 1)
    assert new.check() == 60
    assert serving == ["restamp", "lapse"]
    clocks.move(3600, 3600)
    new.check()
    assert serving == ["restamp", "lapse", "lapse"]
    assert _events(capsys) == []


def test_every_generation_shares_the_process_watcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A generation served after a settings save compares its first check
    with the last check of the generation before it."""
    clocks = _Clocks()
    monkeypatch.setattr(restore_point_lapse, "_PROCESS_STEPS", clocks.steps())

    def generation(calls: list[str]) -> RestorePointLapse:
        def lapse() -> bool:
            calls.append("lapse")
            return False

        return RestorePointLapse(
            serialized=_direct,
            lapse=lapse,
            deletes_at=lambda: None,
            restamp=lambda: calls.append("restamp"),
            clock=lambda: _NOW,
        )

    first: list[str] = []
    second: list[str] = []
    generation(first).check()
    clocks.move(86_400, 60)
    generation(second).check()
    assert first == ["lapse"]
    assert second == ["restamp", "lapse"]


def test_the_elapsed_clock_counts_suspend_where_the_system_has_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if hasattr(time, "CLOCK_BOOTTIME"):
        assert restore_point_lapse._BOOTTIME == time.CLOCK_BOOTTIME
    monkeypatch.setattr(restore_point_lapse, "_BOOTTIME", None)
    monkeypatch.setattr(restore_point_lapse.time, "monotonic", lambda: 5.0)
    assert restore_point_lapse._elapsed() == 5.0


def test_a_step_after_the_container_started_is_seen_at_the_first_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The container samples the clock before an upgrade may take a restore
    point, so a step during the upgrade or the waiting page renews the copies
    before the first served check decides."""
    clocks = _Clocks()
    monkeypatch.setattr(restore_point_lapse, "_PROCESS_STEPS", clocks.steps())
    restore_point_lapse.sample_process_clock()
    clocks.move(wall=40 * 86_400, elapsed=600)
    calls: list[str] = []

    def lapse() -> bool:
        calls.append("lapse")
        return False

    RestorePointLapse(
        serialized=_direct,
        lapse=lapse,
        deletes_at=lambda: None,
        restamp=lambda: calls.append("restamp"),
        clock=lambda: _NOW,
    ).check()
    assert calls == ["restamp", "lapse"]


def test_a_watcher_that_fails_does_not_stop_the_container_s_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def wall() -> float:
        raise OSError("lost")

    monkeypatch.setattr(
        restore_point_lapse,
        "_PROCESS_STEPS",
        ClockSteps(wall=wall, elapsed=lambda: 0.0),
    )
    restore_point_lapse.sample_process_clock()
    assert restore_point_lapse.process_clock_stepped() is False


def test_a_step_the_start_sees_stays_for_the_first_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The start asks before it deletes old set-aside copies; the step it
    sees is still renewed at the restore point's first check."""
    clocks = _Clocks()
    monkeypatch.setattr(restore_point_lapse, "_PROCESS_STEPS", clocks.steps())
    restore_point_lapse.sample_process_clock()
    assert restore_point_lapse.process_clock_stepped() is False
    clocks.move(wall=40 * 86_400, elapsed=600)
    assert restore_point_lapse.process_clock_stepped() is True
    clocks.move(wall=1, elapsed=1)
    calls: list[str] = []

    def lapse() -> bool:
        calls.append("lapse")
        return False

    RestorePointLapse(
        serialized=_direct,
        lapse=lapse,
        deletes_at=lambda: None,
        restamp=lambda: calls.append("restamp"),
        clock=lambda: _NOW,
    ).check()
    assert calls == ["restamp", "lapse"]
    assert restore_point_lapse.process_clock_stepped() is False


def test_a_step_while_the_check_waits_for_the_gate_is_renewed_before_the_delete() -> (
    None
):
    """The step question, the renewal and the delete run in one gate hold, so
    a step that comes while the check waits for the gate is seen before the
    delete decides."""
    clocks = _Clocks()
    steps = clocks.steps()
    steps.forward_step()
    calls: list[str] = []

    def serialized(work: Callable[[], bool | None]) -> bool | None:
        # The clock steps while this check waits for the gate.
        clocks.move(40 * 86_400, 1)
        calls.append("gate")
        return work()

    def lapse() -> bool:
        calls.append("lapse")
        return False

    RestorePointLapse(
        lapse=lapse,
        deletes_at=lambda: None,
        restamp=lambda: calls.append("restamp"),
        clock=lambda: _NOW,
        serialized=serialized,
        steps=steps,
    ).check()
    assert calls == ["gate", "restamp", "lapse"]


def test_a_step_seen_while_a_renewal_runs_stays_pending() -> None:
    """A renewal covers only the steps seen when it began: a newer step seen
    by another caller while it ran is renewed at the next check."""
    clocks = _Clocks()
    steps = clocks.steps()
    steps.forward_step()
    clocks.move(86_400, 0)
    calls: list[str] = []

    def restamp() -> None:
        calls.append("restamp")
        if calls.count("restamp") == 1:
            # Another generation sees a second step meanwhile.
            clocks.move(86_400, 0)
            assert steps.forward_step()

    def lapse() -> bool:
        calls.append("lapse")
        return False

    check = RestorePointLapse(
        serialized=_direct,
        lapse=lapse,
        deletes_at=lambda: None,
        restamp=restamp,
        clock=lambda: _NOW,
        steps=steps,
    )
    check.check()
    check.check()
    check.check()
    assert calls == ["restamp", "lapse", "restamp", "lapse", "lapse"]
