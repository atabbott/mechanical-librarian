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
whether the wall clock stepped forward and the step is not yet renewed, seen
by this check, by an earlier one of this generation or another, or at the
container's start (#2769). After such a step it first renews when each kept
copy arrived, the restore point's and the set-aside ones, so a copy taken
while the clock was behind keeps its 30 days from the step. A renewal that
fails leaves the step for the next check, of this generation or the next,
and that check deletes nothing, so nothing is deleted while a seen step is
not yet renewed.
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
    """Whether the wall clock stepped forward and the step is not yet
    renewed. A sample is a step when the wall clock moved more than a minute
    further than the elapsed time since the sample before it; the first
    sample, a clock that moves with the elapsed time, and a step back are
    not. A step stays pending until `renewed`, whichever caller saw it."""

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
        # Steps seen, and how many of them a renewal has covered.
        self._seen = 0
        self._covered = 0

    def forward_step(self) -> bool:
        """Take a sample; True while a step, this one or an earlier one, is
        not yet renewed."""
        with self._lock:
            sample = (self._wall(), self._elapsed())
            previous, self._previous = self._previous, sample
            if previous is not None:
                moved = sample[0] - previous[0]
                if moved - (sample[1] - previous[1]) > _STEP_SECONDS:
                    self._seen += 1
            return self._seen > self._covered

    def seen(self) -> int:
        """How many steps have been seen; a renewal begun now covers them."""
        with self._lock:
            return self._seen

    def renewed(self, through: int | None = None) -> None:
        """The kept copies were renewed after the steps counted `through`
        (every step seen, when None). A step seen while the renewal ran
        stays pending."""
        with self._lock:
            covered = self._seen if through is None else through
            self._covered = max(self._covered, covered)


# One watcher for the process, so a generation served after a settings save
# compares with the last check of the one before it.
_PROCESS_STEPS = ClockSteps()


def sample_process_clock() -> None:
    """Take the process watcher's first sample when the container starts,
    before an upgrade may take a restore point, so a step during the upgrade
    or while the waiting page shows is seen at the first check. A watcher
    that fails is ignored, as a check ignores it."""
    with contextlib.suppress(Exception):
        _PROCESS_STEPS.forward_step()


def process_clock_stepped() -> bool:
    """Whether the process watcher has a step not yet renewed, taking a
    sample. The start asks before it deletes old set-aside copies, so each
    counts from the step; the step stays pending for the restore point's
    first check. False when the watcher fails."""
    try:
        return _PROCESS_STEPS.forward_step()
    except Exception:
        return False


class RestorePointLapse:
    """Delete the restore point once its day has come, while a generation
    serves. `lapse` deletes it if due under the gate and says whether it
    did; `deletes_at` reads its day, None when it has none; `restamp` renews
    when the kept copies arrived, after a clock step `steps` sees. Each
    check runs the step question, the renewal and the delete in one
    `serialized` hold, the application's admission and gate, so a step while
    the check waits for the gate is still seen before the delete decides.
    `steps` is the process's watcher unless a test gives its own."""

    def __init__(
        self,
        *,
        lapse: Callable[[], bool],
        deletes_at: Callable[[], int | None],
        restamp: Callable[[], None],
        clock: Callable[[], int],
        serialized: Callable[[Callable[[], bool | None]], bool | None] = (
            lambda work: work()
        ),
        steps: ClockSteps | None = None,
    ) -> None:
        self._serialized = serialized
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
        try:
            deleted = self._serialized(self._renew_then_lapse)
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
            if deleted is None:
                # A step not yet renewed: the step stays pending for the next
                # check, and nothing is deleted before it is renewed. Nothing
                # is logged.
                return _HOUR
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

    def _renew_then_lapse(self) -> bool | None:
        """Renew the kept copies after a step not yet renewed, then delete
        the restore point if due; None when the renewal failed."""
        # A watcher that fails counts as no step and never stops the check.
        try:
            stepped = self._steps.forward_step()
            through = self._steps.seen()
        except Exception:
            stepped = False
        if stepped:
            try:
                self._restamp()
            except Exception:
                return None
            with contextlib.suppress(Exception):
                self._steps.renewed(through)
        return self._lapse()


__all__ = [
    "ClockSteps",
    "RestorePointLapse",
    "process_clock_stepped",
    "sample_process_clock",
]
