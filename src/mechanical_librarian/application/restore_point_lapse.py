"""The server's own delete of the restore point 30 days after it was taken
(#2187, ADR-0108).

One daemon thread per served review generation checks when the generation
starts serving, then when the restore point's day comes or within the hour,
whichever is sooner, so a day a new copy or a clock step moves is met within
an hour. The check is Settings' delete with its checks, run under the
application's admission and gate, so the two never interleave. A check that
deletes, or tries and fails, writes one `restore_point_lapse` event; one with
nothing due writes none.

Before deciding, each check asks one watcher shared by the whole process
whether the wall clock stepped forward since the last check, of this
generation or an earlier one (#2769). After a step it first renews when each
kept copy arrived, the restore point's and the set-aside ones, so a copy
taken while the clock was behind keeps its 30 days from the step. A renewal
that fails is ignored: the day stays as the copies record it.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from threading import Event, Lock, Thread

from mechanical_librarian.application.failure_diagnostics import (
    emit_restore_point_lapse,
)
from mechanical_librarian.application.operation_admission import (
    AdmissionClosedError,
)
from mechanical_librarian.application.regenerate_derived import (
    Refusal,
    RegenerationRefusal,
    RestorePointChanged,
)

# The longest wait between two checks, and the wait after a failed delete.
_HOUR = 3600
# How much further than the elapsed time the wall clock must move between two
# checks to count as a step forward.
_STEP_SECONDS = 60
_BOOTTIME: int | None = getattr(time, "CLOCK_BOOTTIME", None)


def _elapsed() -> float:
    """Seconds on a clock no one sets that keeps counting while the machine
    sleeps where the system has one, so a NAS waking is not a step."""
    if _BOOTTIME is not None:
        return time.clock_gettime(_BOOTTIME)
    return time.monotonic()


class ClockSteps:
    """Whether the wall clock stepped forward since the last sample: it moved
    more than a minute further than the elapsed time. The first sample, a
    clock that moves with the elapsed time, and a step back are not."""

    def __init__(
        self,
        *,
        wall: Callable[[], float] = time.time,
        elapsed: Callable[[], float] = _elapsed,
    ) -> None:
        self._wall = wall
        self._elapsed = elapsed
        self._lock = Lock()
        self._previous: tuple[float, float] | None = None

    def forward_step(self) -> bool:
        with self._lock:
            sample = (self._wall(), self._elapsed())
            previous, self._previous = self._previous, sample
        if previous is None:
            return False
        moved = sample[0] - previous[0]
        return moved - (sample[1] - previous[1]) > _STEP_SECONDS


# One watcher for the process, so a generation served after a settings save
# compares with the last check of the one before it.
_PROCESS_STEPS = ClockSteps()


def sample_process_clock() -> None:
    """Take the process watcher's first sample when the container starts,
    before an upgrade may take a restore point, so a step during the upgrade
    or while the waiting page shows is seen at the first check."""
    _PROCESS_STEPS.forward_step()


class RestorePointLapse:
    """Delete the restore point once its day has come, while a generation
    serves. `lapse` deletes it if due under the gate and says whether it
    did; `deletes_at` reads its day, None when it has none; `restamp` renews
    when the kept copies arrived, after a clock step `steps` sees. `steps`
    is the process's watcher unless a test gives its own."""

    def __init__(
        self,
        *,
        lapse: Callable[[], bool],
        deletes_at: Callable[[], int | None],
        restamp: Callable[[], None],
        clock: Callable[[], int],
        steps: ClockSteps | None = None,
    ) -> None:
        self._lapse = lapse
        self._deletes_at = deletes_at
        self._restamp = restamp
        self._clock = clock
        self._steps = _PROCESS_STEPS if steps is None else steps
        self._stopped = Event()
        self._lock = Lock()
        self._thread: Thread | None = None

    def start(self) -> None:
        """Check now and keep checking; a second start, or one after
        `stop`, does nothing."""
        with self._lock:
            if self._thread is not None or self._stopped.is_set():
                return
            self._thread = Thread(
                target=self._run, name="restore-point-lapse", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        """Stop checking; a check under way finishes."""
        self._stopped.set()

    def join(self, timeout: float) -> bool:
        """Wait up to `timeout` seconds for a check under way to finish;
        False while one is still under way."""
        with self._lock:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)
            return not thread.is_alive()
        return True

    def _run(self) -> None:
        # The first check runs however soon `stop` follows the start.
        while not self._stopped.wait(self.check()):
            pass

    def check(self) -> int:
        """One check: delete the restore point if its day has come. Returns
        the seconds until the next check."""
        # A failed renewal leaves the day the copies record, and never stops
        # the check.
        with contextlib.suppress(Exception):
            if self._steps.forward_step():
                self._restamp()
        try:
            deleted = self._lapse()
        except AdmissionClosedError:
            # A drain closed admission before the delete began: nothing was
            # attempted, so nothing is logged.
            return _HOUR
        except RestorePointChanged:
            outcome = "changed"
        except RegenerationRefusal as error:
            unsafe = error.refusal is Refusal.BACKUP_UNSAFE
            outcome = "unsafe" if unsafe else "failed"
        except Exception:
            outcome = "failed"
        else:
            if deleted:
                emit_restore_point_lapse("deleted")
            # A failed read waits the hour rather than end the thread.
            try:
                deletes_at = self._deletes_at()
                if deletes_at is None:
                    return _HOUR
                return max(1, min(deletes_at - self._clock(), _HOUR))
            except Exception:
                return _HOUR
        # A delete that began is logged even when a drain stops the lapse.
        emit_restore_point_lapse(outcome)
        return _HOUR


__all__ = ["ClockSteps", "RestorePointLapse", "sample_process_clock"]
