"""The container's stop signal ends the start in every step (#2860).

Each case runs in a child process that sends itself the signal at one point,
as `docker stop` does at an arbitrary one, and prints what it reached.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_PRELUDE = """
import os, signal, sqlite3, sys, time, weakref
from pathlib import Path
from mechanical_librarian.infrastructure.container_stop import ending_on_stop

def ask(*_arguments):
    os.kill(os.getpid(), signal.SIGTERM)
    return 1

class Thing:
    pass

def lose():
    # Python prints and drops what the handler raises inside this callback.
    thing = Thing()
    reference = weakref.ref(thing, ask)
    del thing

def go_on(seconds=20):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        time.sleep(0.01)
    print("not stopped", flush=True)
"""


def _child(code: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _PRELUDE + code, *arguments],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_a_stop_ends_the_start_with_status_0() -> None:
    ended = _child("""
with ending_on_stop():
    try:
        ask()
        go_on()
    finally:
        print("closed")
""")
    assert (ended.returncode, ended.stdout) == (0, "closed\n"), ended.stderr


@pytest.mark.parametrize(
    "lost",
    [
        "lose()",
        # A finaliser drops it the same way.
        "Thing.__del__ = ask; Thing()",
        # SQLite answers with its own error, and the start goes on from it.
        """
connection = sqlite3.connect(":memory:")
connection.create_function("ask", 0, ask)
try:
    connection.execute("SELECT ask()")
except sqlite3.OperationalError as error:
    print("refused")
""",
    ],
    ids=["weak-reference-callback", "finaliser", "caught-as-another-error"],
)
def test_a_lost_stop_is_given_again(lost: str) -> None:
    ended = _child(f"""
def start():
    exec({lost!r}, globals())
    go_on()
with ending_on_stop():
    start()
""")
    assert ended.returncode == 0, ended.stderr
    assert "not stopped" not in ended.stdout


def test_a_stop_that_comes_back_as_another_error_ends_with_status_0() -> None:
    ended = _child("""
connection = sqlite3.connect(":memory:")
connection.create_function("ask", 0, ask)
with ending_on_stop():
    connection.execute("SELECT ask()")
""")
    assert (ended.returncode, ended.stderr) == (0, "")


def test_a_failure_while_closing_after_a_stop_is_printed() -> None:
    ended = _child("""
with ending_on_stop():
    try:
        ask()
        go_on()
    finally:
        raise ValueError("could not close")
""")
    assert ended.returncode == 0
    assert "ValueError: could not close" in ended.stderr


def test_a_start_that_ends_by_itself_after_a_lost_stop_ends_with_status_0() -> None:
    ended = _child("""
with ending_on_stop():
    lose()
print("went on")
""")
    assert (ended.returncode, ended.stdout) == (0, ""), ended.stderr


def test_closing_after_a_stop_is_not_interrupted() -> None:
    """Closing the stores may take longer than the wait before a lost stop is
    given again, and a second signal may arrive meanwhile."""
    ended = _child("""
class Store:
    def __enter__(self):
        return self
    def __exit__(self, *_arguments):
        time.sleep(0.4)
        ask()
        time.sleep(0.4)
        print("closed")
with ending_on_stop():
    with Store():
        ask()
        go_on()
""")
    assert (ended.returncode, ended.stdout) == (0, "closed\n"), ended.stderr


def test_a_stop_lost_before_the_server_took_the_signal_reaches_the_server() -> None:
    """Uvicorn installs its own handler while it serves, puts this one back
    after its shutdown and raises the signal again."""
    ended = _child("""
def serve():
    caught = []
    before = signal.signal(signal.SIGTERM, lambda number, _frame: caught.append(number))
    while not caught:
        time.sleep(0.01)
    time.sleep(0.6)
    print("shut down", len(caught))
    signal.signal(signal.SIGTERM, before)
    signal.raise_signal(caught[0])
    go_on()
with ending_on_stop():
    lose()
    serve()
""")
    assert (ended.returncode, ended.stdout) == (0, "shut down 1\n"), ended.stderr


@pytest.mark.parametrize(
    ("failure", "status", "shown"),
    [
        ("raise ValueError('its own failure')", 1, "ValueError: its own failure"),
        ("raise SystemExit('its own line')", 1, "its own line"),
        ("sys.exit(3)", 3, ""),
        ("pass", 0, ""),
    ],
    ids=["error", "line", "status", "end"],
)
def test_without_a_stop_the_start_ends_as_it_does(
    failure: str, status: int, shown: str
) -> None:
    ended = _child(f"""
with ending_on_stop():
    {failure}
""")
    assert ended.returncode == status
    assert shown in ended.stderr


def test_the_container_runs_its_start_under_the_stop(tmp_path: Path) -> None:
    ended = _child(
        """
from mechanical_librarian.bootstrap import container
data = Path(sys.argv[1])
container.DATA = data
container.CONFIG = data / "config.json"
container.DATABASE = data / "application.sqlite3"
container.CATALOGUE = data / "catalogue.sqlite3"
container.ARTIFACTS = data / "artifacts"
def run_review_server(*_arguments, **_options):
    lose()
    go_on()
container.run_review_server = run_review_server
container.main([])
""",
        str(tmp_path),
    )
    assert (ended.returncode, ended.stdout) == (0, ""), ended.stderr
