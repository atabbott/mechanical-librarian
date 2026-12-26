"""A virtual clock for one Python process: work takes real time, waiting does not.

`install` runs before the product is imported, because the product keeps
`time.monotonic` and `time.sleep` as defaults. It replaces the readings in the
`time` module, `time.sleep` and `threading.Event.wait`; asyncio keeps real time.

The clock has three speeds:

- 1x while the process works;
- `FAST` while a thread is in `time.sleep`, which only a source's pacer uses, and
  no child process runs, or `SLOW` while one does, so its deadline still holds;
- `jump` moves the clock at once. The soak's controller calls it only when
  `idle`: every thread that waits on an event with a timeout is waiting, and its
  deadline is still ahead.
"""

from __future__ import annotations

import asyncio.base_events
import subprocess
import sys
import threading
import time
from typing import Any

FAST = 30.0
SLOW = 8.0
# How long a waiting thread sleeps before it reads the virtual clock again.
_SLICE = 0.02
# A shorter timeout is left real: it paces the caller, not the product's day.
_SHORTEST_VIRTUAL_WAIT = 0.5

real_time, real_monotonic, real_sleep = time.time, time.monotonic, time.sleep
_real_wait = threading.Event.wait

_lock = threading.Lock()
_epoch = 0.0
# Real monotonic time of the last change of speed, the virtual seconds added by
# then, and the speed since.
_anchor = (real_monotonic(), 0.0, 1.0)
_sleepers = 0
_children = 0
_deadlines: dict[int, float] = {}
_waiters: set[threading.Thread] = set()
_exempt: set[int] = set()


def _added() -> float:
    since, added, speed = _anchor
    return added + (real_monotonic() - since) * (speed - 1.0)


def _choose_speed() -> None:
    """Called with the lock held, after a sleeper or a child came or went."""
    global _anchor
    speed = (SLOW if _children else FAST) if _sleepers else 1.0
    if speed != _anchor[2]:
        _anchor = (real_monotonic(), _added(), speed)


def now() -> float:
    return real_time() + _epoch + _added()


def monotonic() -> float:
    return real_monotonic() + _added()


def jump(seconds: float) -> None:
    global _anchor
    with _lock:
        _anchor = (real_monotonic(), _added() + seconds, _anchor[2])


def exempt() -> None:
    """Leave the calling thread's own waits real."""
    _exempt.add(threading.get_ident())


def _sleep(seconds: float) -> None:
    global _sleepers
    if threading.get_ident() in _exempt or seconds <= 0.01:
        real_sleep(max(0.0, seconds))
        return
    deadline = monotonic() + seconds
    with _lock:
        _sleepers += 1
        _choose_speed()
    try:
        while (left := deadline - monotonic()) > 0:
            real_sleep(min(0.004, max(0.0005, left / FAST)))
    finally:
        with _lock:
            _sleepers -= 1
            _choose_speed()


def _wait(event: threading.Event, timeout: float | None = None) -> bool:
    me = threading.get_ident()
    if timeout is None or timeout < _SHORTEST_VIRTUAL_WAIT or me in _exempt:
        return _real_wait(event, timeout)
    deadline = monotonic() + timeout
    _deadlines[me] = deadline
    _waiters.add(threading.current_thread())
    try:
        while (left := deadline - monotonic()) > 0:
            if _real_wait(event, min(_SLICE, left)):
                return True
        return event.is_set()
    finally:
        _deadlines.pop(me, None)


def idle() -> bool:
    """Whether every thread that has made a timed wait is in one that is not over."""
    if _children or _sleepers:
        return False
    at = monotonic()
    for thread in list(_waiters):
        if not thread.is_alive():
            _waiters.discard(thread)
        elif thread.ident is None or _deadlines.get(thread.ident, at) <= at:
            return False
    return True


class RealTime:
    """`time` for a module whose deadlines bound a real child and stay inside it."""

    monotonic = staticmethod(real_monotonic)
    sleep = staticmethod(real_sleep)
    time = staticmethod(real_time)


class _Popen(subprocess.Popen[Any]):
    """Counts the children a virtual deadline bounds, while each one runs."""

    _counted = False

    def __init__(self, *arguments: Any, **options: Any) -> None:
        global _children
        if sys._getframe(1).f_globals.get("time") is not RealTime:
            with _lock:
                _children += 1
                self._counted = True
                _choose_speed()
        try:
            super().__init__(*arguments, **options)
        except BaseException:
            self._ended()
            raise

    def _ended(self) -> None:
        global _children
        with _lock:
            if self._counted:
                self._counted = False
                _children -= 1
                _choose_speed()

    def wait(self, timeout: float | None = None) -> int:
        try:
            return super().wait(timeout)
        finally:
            if self.returncode is not None:
                self._ended()

    def poll(self) -> int | None:
        code = super().poll()
        if code is not None:
            self._ended()
        return code


def install(start: float) -> None:
    """Start the virtual clock at wall time `start`."""
    global _epoch
    _epoch = start - real_time()
    replacements: tuple[tuple[Any, str, Any], ...] = (
        (time, "time", now),
        (time, "time_ns", lambda: int(now() * 1e9)),
        (time, "monotonic", monotonic),
        (time, "monotonic_ns", lambda: int(monotonic() * 1e9)),
        (time, "sleep", _sleep),
        (threading.Event, "wait", _wait),
        (subprocess, "Popen", _Popen),
        (asyncio.base_events.BaseEventLoop, "time", lambda _loop: real_monotonic()),
    )
    for owner, name, replacement in replacements:
        setattr(owner, name, replacement)
