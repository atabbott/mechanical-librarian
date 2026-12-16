from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from unittest.mock import Mock, patch

import pytest

from mechanical_librarian.infrastructure import memory_trim


def _trim_threads() -> list[threading.Thread]:
    return [thread for thread in threading.enumerate() if thread.name == "malloc-trim"]


@pytest.mark.parametrize(
    "library",
    [
        pytest.param(Mock(return_value=Mock(spec=[])), id="no_malloc_trim"),
        pytest.param(Mock(side_effect=OSError), id="no_c_library"),
    ],
)
def test_without_malloc_trim_nothing_starts_and_nothing_raises(
    library: Mock,
) -> None:
    with (
        patch.object(memory_trim.ctypes, "CDLL", library),
        memory_trim.returning_freed_memory(),
    ):
        assert _trim_threads() == []
    library.assert_called_once_with(None)


def test_it_trims_every_interval_and_survives_a_failing_trim() -> None:
    """A trim that raises is dropped and the next one still runs."""
    library = Mock()
    third = threading.Event()

    def trim(pad: int) -> int:
        if library.malloc_trim.call_count >= 3:
            third.set()
        if library.malloc_trim.call_count == 1:
            raise OSError("trim failed")
        return 1

    library.malloc_trim.side_effect = trim
    assert memory_trim.INTERVAL_SECONDS == 60
    with (
        patch.object(memory_trim.ctypes, "CDLL", return_value=library),
        patch.object(memory_trim, "INTERVAL_SECONDS", 0),
        memory_trim.returning_freed_memory(),
    ):
        assert third.wait(30)
    assert _trim_threads() == []
    library.malloc_trim.assert_called_with(0)
    assert library.malloc_trim.argtypes == (memory_trim.ctypes.c_size_t,)
    assert library.malloc_trim.restype is memory_trim.ctypes.c_int


@pytest.mark.parametrize(
    "ending", [None, SystemExit(0), RuntimeError("server failed")], ids=repr
)
def test_the_trim_thread_stops_promptly_when_serving_ends(
    ending: BaseException | None,
) -> None:
    """The thread waits a full interval between trims, yet the block's exit
    does not: SIGTERM reaches the server as SystemExit."""
    library = Mock()
    started = time.monotonic()
    with (
        patch.object(memory_trim.ctypes, "CDLL", return_value=library),
        nullcontext() if ending is None else pytest.raises(type(ending)),
        memory_trim.returning_freed_memory(),
    ):
        (thread,) = _trim_threads()
        assert thread.daemon
        if ending is not None:
            raise ending
    assert time.monotonic() - started < 30
    assert not thread.is_alive()
    library.malloc_trim.assert_not_called()


# Two threads write 64 MiB each in 16 KiB C allocations, then free all but
# every 32nd block. The kept blocks pin each arena's top, so glibc cannot give
# the freed pages back by itself; only a trim can.
_FRAGMENTED_HEAP = """
import ctypes, json, threading, time
from unittest.mock import patch
from mechanical_librarian.infrastructure import memory_trim

BLOCK, COUNT = 16 * 1024, 4096
libc = ctypes.CDLL(None)
libc.malloc.argtypes, libc.malloc.restype = (ctypes.c_size_t,), ctypes.c_void_p
libc.free.argtypes, libc.free.restype = (ctypes.c_void_p,), None

def anonymous_kib():
    with open("/proc/self/status") as status:
        for line in status:
            if line.startswith("RssAnon:"):
                return int(line.split()[1])

kept, barrier = [], threading.Barrier(2)

def churn():
    barrier.wait()
    blocks = [libc.malloc(BLOCK) for _ in range(COUNT)]
    for block in blocks:
        ctypes.memset(block, 1, BLOCK)
    for index, block in enumerate(blocks):
        if index % 32 == 31:
            kept.append(block)
        else:
            libc.free(block)

before = anonymous_kib()
threads = [threading.Thread(target=churn) for _ in range(2)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
freed = anonymous_kib()
time.sleep(1)
untrimmed = anonymous_kib()
trimmed = untrimmed
with patch.object(memory_trim, "INTERVAL_SECONDS", 0.05):
    with memory_trim.returning_freed_memory():
        deadline = time.monotonic() + 30
        while untrimmed - trimmed < 96 * 1024 and time.monotonic() < deadline:
            time.sleep(0.05)
            trimmed = anonymous_kib()
print(json.dumps({"before": before, "freed": freed, "untrimmed": untrimmed,
                  "trimmed": trimmed}))
"""


@pytest.mark.skipif(
    sys.platform != "linux" or platform.libc_ver()[0] != "glibc",
    reason="malloc_trim is glibc's",
)
def test_a_trim_returns_freed_fragmented_heap_memory_on_glibc() -> None:
    finished = subprocess.run(
        [sys.executable, "-c", _FRAGMENTED_HEAP],
        env={**os.environ, "MALLOC_ARENA_MAX": "2"},
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    kib = json.loads(finished.stdout)
    mebibyte = 1024
    # 124 MiB were freed. Without a trim at least 96 MiB of it stays resident,
    # a second later too; after one, the process is within 32 MiB of before.
    assert kib["freed"] - kib["before"] >= 96 * mebibyte, kib
    assert kib["untrimmed"] - kib["before"] >= 96 * mebibyte, kib
    assert kib["trimmed"] - kib["before"] <= 32 * mebibyte, kib
