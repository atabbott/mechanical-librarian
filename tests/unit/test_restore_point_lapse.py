"""The server's own delete of the restore point on its day (#2187).

`RestorePointLapse` over fakes: when it checks, how long it waits, when it
stops, and the one event each attempted delete writes. The delete itself is
`lapse_restore_point`, proved in `test_restore_point.py`, and the served
generation's check over real folders in `test_restore_point_web.py`.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable

import pytest

from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.operation_admission import AdmissionClosedError
from mechanical_librarian.application.regenerate_derived import (
    Refusal,
    RegenerationRefusal,
    RestorePointChanged,
)
from mechanical_librarian.application.restore_point_lapse import RestorePointLapse

_NOW = 1_800_000_000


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
        lapse=lapse, deletes_at=lambda: deletes_at, clock=lambda: _NOW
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
        lapse=_raises(error), deletes_at=deletes_at, clock=lambda: _NOW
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
        lapse=lambda: False, deletes_at=deletes_at, clock=lambda: _NOW
    )
    assert lapse.check() == 3600
    # A clock that fails after the read waits the hour too, so the thread
    # never ends on it.
    lapse = RestorePointLapse(
        lapse=lambda: False, deletes_at=lambda: _NOW + 60, clock=clock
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
