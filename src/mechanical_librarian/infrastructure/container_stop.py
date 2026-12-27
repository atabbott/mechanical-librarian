"""End the container's process on its stop signal, whenever it arrives (#2860).

The stop signal's handler raises `SystemExit`, so a start in any step unwinds,
closes its stores and exits with status 0. Python does not let every place
pass that on: it drops what is raised inside a weak-reference callback or a
finaliser, and a callback inside a schema build or a database statement hands
back that library's own error instead. So the signal is given again until the
start is seen to unwind, and once a stop was asked for, the start ends with
status 0 whatever it raises. A failure while the stores close is still printed.
"""

from __future__ import annotations

import signal
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from traceback import print_exception
from types import FrameType

# How long a raised stop has to reach the end of the start, or to be seen
# unwinding it, before it counts as lost and is raised again.
_AGAIN_SECONDS = 0.25


class _Stopped(SystemExit):
    """The stop signal's own exit, status 0."""

    def __init__(self) -> None:
        super().__init__(0)


def _while_closing(error: BaseException | None) -> bool:
    """Whether a failure came after a raised stop, not in place of one."""
    while error is not None and not isinstance(error, _Stopped):
        error = error.__context__
    return error is not None


@contextmanager
def ending_on_stop() -> Iterator[None]:
    """Run the start and the server, ending with status 0 on the stop signal.

    Uvicorn takes the signal over while it serves and raises it again once it
    has shut down. The handlers stay in place afterwards, for a second signal
    while Python ends the process. One that comes after Python has reset them
    ends the process by the signal, with every store already closed.
    """
    asked = False
    over = False

    def stop(_signal_number: int, _frame: FrameType | None) -> None:
        nonlocal asked
        asked = True
        if not over:
            signal.setitimer(signal.ITIMER_REAL, _AGAIN_SECONDS)
        # A `finally` or a context manager's exit that closes a store while a
        # raised stop unwinds the start is left to finish. One that is itself
        # handling another error is not told apart from a lost stop.
        if not isinstance(sys.exception(), _Stopped):
            raise _Stopped

    def again(_signal_number: int, frame: FrameType | None) -> None:
        # To whoever holds the signal now: Uvicorn, if it started serving
        # after the stop was lost.
        holder = signal.getsignal(signal.SIGTERM)
        if not over and callable(holder):
            holder(signal.SIGTERM, frame)

    try:
        signal.signal(signal.SIGALRM, again)
        signal.signal(signal.SIGTERM, stop)
        yield
    except _Stopped:
        raise
    except BaseException as error:
        if not asked:
            raise
        if _while_closing(error):
            print_exception(error)
        raise _Stopped from error
    finally:
        over = True
        signal.setitimer(signal.ITIMER_REAL, 0)
    if asked:
        raise _Stopped
