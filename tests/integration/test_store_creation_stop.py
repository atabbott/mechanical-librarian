"""A process stopped while it creates a store.

The child runs the product's own opener on an absent path and is stopped
before one of its creation steps: by SIGKILL, as a crash stops it, or by
SIGTERM under the container's own handler, as `docker stop` during a first
start does. What is left behind is this build's own and holds nothing the
owner made, so the next start goes on: the container's steps before the server
find nothing to wait for and an empty volume, the opener opens the store with
every object of a fresh one, and nothing else is left beside it.
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.adapters.persistence.review_sessions import (
    SQLiteReviewSessionRepository,
)
from mechanical_librarian.adapters.persistence.store_set_aside import set_aside_stores
from mechanical_librarian.application.regenerate_derived import upgrade_on_start
from mechanical_librarian.infrastructure.first_boot import (
    FirstBootMode,
    select_first_boot_mode,
)
from tests.support.plain_indexes import schema_objects

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux inode binding")

# Stops the process before the statement `moment` names. A stop handled in
# Python raises between two statements, as the container's handler does.
_STOP = """
import os, signal, sys
from pathlib import Path
how, moment = sys.argv[2], sys.argv[3]
def stop(_number, _frame):
    raise SystemExit(0)
signal.signal(signal.SIGTERM, stop)
def reached(name):
    if name == moment:
        os.kill(os.getpid(), signal.SIGKILL if how == "kill" else signal.SIGTERM)
class Stopping:
    def __init__(self, connection):
        self.connection, self.seen = connection, 0
    def execute(self, statement, *arguments):
        self.seen += 1
        reached("first" if self.seen == 1 else statement)
        return self.connection.execute(statement, *arguments)
    def commit(self):
        reached("COMMIT")
        self.connection.commit()
    def __getattr__(self, name):
        return getattr(self.connection, name)
"""
_APPLICATION = (
    _STOP
    + """
from mechanical_librarian.adapters.persistence import (
    database_creation, metadata_reports,
)
real = database_creation._create_schema
database_creation._create_schema = lambda connection: real(Stopping(connection))
link = os.link
def linked(source, target, **options):
    moving = Path(target).name == Path(sys.argv[1]).name
    if moving:
        reached("link")
    link(source, target, **options)
    if moving:
        reached("linked")
os.link = linked
metadata_reports.open_repository(Path(sys.argv[1])).close()
"""
)
_SESSIONS = (
    _STOP
    + """
from mechanical_librarian.adapters.persistence import review_sessions
real = review_sessions._connect_bound
review_sessions._connect_bound = lambda *a, **k: Stopping(real(*a, **k))
review_sessions.SQLiteReviewSessionRepository.open(Path(sys.argv[1])).close()
"""
)


def _child(code: str, path: Path, how: str, moment: str) -> None:
    result = subprocess.run(
        [sys.executable, "-c", code, str(path), how, moment],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == (-9 if how == "kill" else 0), result.stderr


def _objects(path: Path) -> object:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return schema_objects(connection)
    finally:
        connection.close()


def _no_configuration() -> None:
    raise FileNotFoundError


def _not_asked() -> bool:
    raise AssertionError("an empty volume holds no database to ask")


# Before the first statement the file holds no bytes; before the creation's
# transaction it holds the tables made ahead of it; before the commit it holds
# those and an open transaction; before the link it is complete.
_MOMENTS = ["first", "BEGIN IMMEDIATE", "COMMIT", "link"]
_MOMENT_IDS = [
    "empty",
    "before-the-transaction",
    "before-the-commit",
    "before-the-move",
]


@pytest.mark.parametrize("moment", _MOMENTS, ids=_MOMENT_IDS)
@pytest.mark.parametrize("how", ["kill", "stop"], ids=["killed", "stopped"])
def test_a_first_start_stopped_while_it_creates_the_application_database_starts_again(
    tmp_path: Path, how: str, moment: str
) -> None:
    fresh = tmp_path / "fresh" / "application.sqlite3"
    fresh.parent.mkdir(mode=0o700)
    open_repository(fresh).close()
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    path = root / "application.sqlite3"

    _child(_APPLICATION, path, how, moment)

    # A kill leaves scratch files alone; a stop Python handles leaves nothing.
    left = [entry.name for entry in root.iterdir()]
    assert bool(left) is (how == "kill")
    assert all(name.startswith(".metadata-report-creation-") for name in left)
    store = SQLiteRegenerationStore(path, lambda: 1_800_000_000)
    waiting = upgrade_on_start(
        store,
        configuration=_no_configuration,  # type: ignore[arg-type]
        grace_seconds=0,
    )
    assert waiting is None
    assert set_aside_stores(root) is None
    assert list(root.iterdir()) == []
    mode = select_first_boot_mode(
        root,
        complete_store=_not_asked,
        resumable_setup=_not_asked,
        uninitialized_setup=_not_asked,
    )
    assert mode is FirstBootMode.INITIALIZE_SETUP
    open_repository(path, recover_stale_bindings=True).close()
    assert _objects(path) == _objects(fresh)
    assert sorted(entry.name for entry in root.iterdir()) == [path.name]


@pytest.mark.parametrize("how", ["kill", "stop"], ids=["killed", "stopped"])
def test_a_first_start_stopped_as_the_database_gets_its_name_keeps_it(
    tmp_path: Path, how: str
) -> None:
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    path = root / "application.sqlite3"

    _child(_APPLICATION, path, how, "linked")

    # A kill here leaves the database under both of its names.
    made = path.stat()
    assert made.st_nlink == (2 if how == "kill" else 1)
    store = SQLiteRegenerationStore(path, lambda: 1_800_000_000)
    waiting = upgrade_on_start(
        store,
        configuration=_no_configuration,  # type: ignore[arg-type]
        grace_seconds=0,
    )
    assert waiting is None
    assert set_aside_stores(root) is None
    assert list(root.iterdir()) == [path]
    open_repository(path, create=False, recover_stale_bindings=True).close()
    assert (path.stat().st_ino, path.stat().st_nlink) == (made.st_ino, 1)
    assert list(root.iterdir()) == [path]


_SESSION_MOMENTS = ["BEGIN IMMEDIATE", "COMMIT"]
_SESSION_MOMENT_IDS = ["empty", "before-the-commit"]


@pytest.mark.parametrize("moment", _SESSION_MOMENTS, ids=_SESSION_MOMENT_IDS)
@pytest.mark.parametrize("how", ["kill", "stop"], ids=["killed", "stopped"])
def test_a_start_stopped_while_it_creates_the_session_database_starts_again(
    tmp_path: Path, how: str, moment: str
) -> None:
    fresh = tmp_path / "fresh" / "review-sessions.sqlite"
    fresh.parent.mkdir(mode=0o700)
    SQLiteReviewSessionRepository.open(fresh).close()
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    path = root / "review-sessions.sqlite"

    _child(_SESSIONS, path, how, moment)

    SQLiteReviewSessionRepository.open(path).close()
    assert _objects(path) == _objects(fresh)
    assert sorted(entry.name for entry in root.iterdir()) == [path.name]
