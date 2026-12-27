"""Give heap memory the server has freed back to the kernel while it serves.

glibc keeps freed memory inside fragmented arenas, which do not shrink by
themselves; `malloc_trim(0)` returns the free pages in every arena (#2255).
Where the C library has no `malloc_trim` (macOS, musl) nothing is started.
"""

from __future__ import annotations

import ctypes
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from typing import cast

INTERVAL_SECONDS = 60


def _malloc_trim() -> Callable[[int], int] | None:
    try:
        trim = ctypes.CDLL(None).malloc_trim
    except (AttributeError, OSError):
        return None
    trim.argtypes = (ctypes.c_size_t,)
    trim.restype = ctypes.c_int
    return cast(Callable[[int], int], trim)


def _log_start_failure() -> None:
    """Record one value-free line; a failing sink cannot stop the server."""
    with suppress(Exception):
        sys.stderr.write(
            '{"code":"start_failed","event":"memory_trim","level":"warning"}\n'
        )


@contextmanager
def returning_freed_memory() -> Iterator[None]:
    """Trim every interval on one daemon thread until the block exits.

    Trimming only saves memory, so a thread that cannot start is logged and
    the block runs without it.
    """
    trim = _malloc_trim()
    if trim is None:
        yield
        return
    stopped = threading.Event()

    def run() -> None:
        while not stopped.wait(INTERVAL_SECONDS):
            with suppress(Exception):
                trim(0)

    thread = threading.Thread(target=run, name="malloc-trim", daemon=True)
    try:
        try:
            thread.start()
        except Exception:
            _log_start_failure()
        yield
    finally:
        # Also when the stop signal lands during the start itself.
        stopped.set()
        if thread.is_alive():
            thread.join()
