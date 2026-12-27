from __future__ import annotations

import ast
import json
import os
import platform
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from mechanical_librarian.adapters.evidence_extractors.process import (
    _minimal_environment,
)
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


@pytest.mark.parametrize("sink", ["open", "closed"])
@pytest.mark.parametrize(
    "ending", [None, SystemExit(0), RuntimeError("server failed")], ids=repr
)
def test_a_thread_that_cannot_start_is_logged_and_the_server_runs_without_it(
    capsys: pytest.CaptureFixture[str], ending: BaseException | None, sink: str
) -> None:
    """The process may be out of threads. The body still runs, and ends with
    its own exception, not chained to the failed start."""
    library = Mock()
    served = False
    failing = Mock(write=Mock(side_effect=ValueError("closed file")))
    with (
        patch.object(memory_trim.ctypes, "CDLL", return_value=library),
        patch.object(
            threading.Thread,
            "start",
            side_effect=RuntimeError("can't start new thread"),
        ) as start,
        patch.object(sys, "stderr", failing) if sink == "closed" else nullcontext(),
        nullcontext() if ending is None else pytest.raises(type(ending)) as raised,
        memory_trim.returning_freed_memory(),
    ):
        served = True
        if ending is not None:
            raise ending
    assert served
    if ending is not None:
        assert raised is not None
        assert raised.value is ending
        assert raised.value.__context__ is None
    start.assert_called_once_with()
    assert _trim_threads() == []
    library.malloc_trim.assert_not_called()
    lines = capsys.readouterr().err.splitlines()
    if sink == "open":
        assert [json.loads(line) for line in lines] == [
            {"code": "start_failed", "event": "memory_trim", "level": "warning"}
        ]


def test_a_stop_signal_during_the_thread_s_start_leaves_no_thread() -> None:
    """The signal's SystemExit can surface inside `Thread.start`, once the
    thread already runs: the server never starts and the thread ends."""
    library = Mock()
    started: list[threading.Thread] = []
    real_start = threading.Thread.start

    def start(thread: threading.Thread) -> None:
        real_start(thread)
        started.append(thread)
        raise SystemExit(0)

    with (
        patch.object(memory_trim.ctypes, "CDLL", return_value=library),
        patch.object(threading.Thread, "start", start),
        pytest.raises(SystemExit),
        memory_trim.returning_freed_memory(),
    ):
        pytest.fail("the server ran after a stop")
    (thread,) = started
    assert not thread.is_alive()


def test_a_stop_waits_for_the_trim_that_is_running() -> None:
    library = Mock()
    running, release = threading.Event(), threading.Event()
    finished: list[bool] = []

    def trim(pad: int) -> int:
        running.set()
        finished.append(release.wait(30))
        return 1

    library.malloc_trim.side_effect = trim
    with (
        patch.object(memory_trim.ctypes, "CDLL", return_value=library),
        patch.object(memory_trim, "INTERVAL_SECONDS", 0.01),
        memory_trim.returning_freed_memory(),
    ):
        assert running.wait(30)
        # Every later wait sees the block's exit, so this trim is the last.
        memory_trim.INTERVAL_SECONDS = 60
        releasing = threading.Timer(0.2, release.set)
        releasing.start()
    assert finished == [True]
    assert _trim_threads() == []
    releasing.join()


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_trim_thread_that_died_does_not_reach_the_server() -> None:
    library = Mock()
    library.malloc_trim.side_effect = SystemExit
    with (
        patch.object(memory_trim.ctypes, "CDLL", return_value=library),
        patch.object(memory_trim, "INTERVAL_SECONDS", 0),
        memory_trim.returning_freed_memory(),
    ):
        deadline = time.monotonic() + 30
        while _trim_threads() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert _trim_threads() == []
    library.malloc_trim.assert_called_once_with(0)


def test_no_child_process_inherits_the_arena_limit() -> None:
    """The image sets it for the server. Each child, the parser helpers, the
    cover child and ffprobe, starts with a fixed environment without it."""
    source = Path(memory_trim.__file__).parents[1]
    environments: list[set[str]] = []
    for module in sorted(source.rglob("*.py")):
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "subprocess"
            ):
                continue
            given = {word.arg: word.value for word in node.keywords}.get("env")
            where = f"{module.name}:{node.lineno}"
            if isinstance(given, ast.Dict):
                keys = [getattr(key, "value", None) for key in given.keys]
                assert all(type(key) is str for key in keys), where
                environments.append({str(key) for key in keys})
            else:
                assert given is not None, where
                assert ast.unparse(given) == "_minimal_environment()", where
                environments.append(set(_minimal_environment()))
    assert len(environments) == 6
    assert "MALLOC_ARENA_MAX" not in set().union(*environments)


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
