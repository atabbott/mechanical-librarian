"""Give heap memory the server has freed back to the kernel while it serves.

glibc keeps freed memory inside fragmented arenas, which do not shrink by
themselves; `malloc_trim(0)` returns the free pages in every arena (#2255).
Where the C library has no `malloc_trim` (macOS, musl) nothing is started.
"""

from __future__ import annotations

import ctypes
import threading
from collections.abc import Iterator
from contextlib import contextmanager, suppress

INTERVAL_SECONDS = 60


@contextmanager
def returning_freed_memory() -> Iterator[None]:
    """Trim every interval on one daemon thread until the block exits."""
    try:
        trim = ctypes.CDLL(None).malloc_trim
    except (AttributeError, OSError):
        yield
        return
    trim.argtypes = (ctypes.c_size_t,)
    trim.restype = ctypes.c_int
    stopped = threading.Event()

    def run() -> None:
        while not stopped.wait(INTERVAL_SECONDS):
            with suppress(Exception):
                trim(0)

    thread = threading.Thread(target=run, name="malloc-trim", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stopped.set()
        thread.join()
