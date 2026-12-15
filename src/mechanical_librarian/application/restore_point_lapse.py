"""The server's own delete of the restore point 30 days after it was taken
(#2187, ADR-0108).

One daemon thread per served review generation checks when the generation
starts serving, then when the restore point's day comes or within the hour,
whichever is sooner, so a day a new copy or a clock step moves is met within
an hour. The check is Settings' delete with its checks, run under the
application's admission and gate, so the two never interleave. A check that
deletes, or tries and fails, writes one `restore_point_lapse` event; one with
nothing due writes none.
"""

from __future__ import annotations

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


class RestorePointLapse:
    """Delete the restore point once its day has come, while a generation
    serves. `lapse` deletes it if due under the gate and says whether it
    did; `deletes_at` reads its day, None when it has none."""

    def __init__(
        self,
        *,
        lapse: Callable[[], bool],
        deletes_at: Callable[[], int | None],
        clock: Callable[[], int],
    ) -> None:
        self._lapse = lapse
        self._deletes_at = deletes_at
        self._clock = clock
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


__all__ = ["RestorePointLapse"]
