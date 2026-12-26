"""A process killed during a ledger migration (ADR-0108 steps 5 and 6).

The child runs the real `regenerate-derived`, or the container start's run
(#2155), over a copy of the current frozen ledger with a synthetic next step
registered in the child only. The step rewrites the record's rows. The child
kills itself with SIGKILL while the restore point is verified, on the step's
second call inside the transaction, or as the transaction commits. The
retained copy holds the ledger as it was; the server's own open refuses and
changes nothing; the rerun recovers the journal and completes the migration
with every decision, the record and its events as they were.

A step that resets (#2156) runs only on a start the owner confirmed: the
child takes the waiting page's digest from a first start and starts again
with it, and is killed inside the step after its tables were emptied, or as
the transaction commits; the rerun empties them and keeps everything else.
"""

from __future__ import annotations

import hashlib
import os
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence import ledger_migrations, schema
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.metadata_report import LedgerMigrationRequired
from tests.support.ledger_chain import chain, identity
from tests.support.ledger_fixture import ledger_dump
from tests.unit.test_ledger_fixture import _WRITTEN_BY_A_RUN, _copy

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux inode binding")

_CHILD = """
import os, signal, sys
from pathlib import Path
from mechanical_librarian.adapters.persistence import (
    ledger_migrations, regeneration, schema,
)
from mechanical_librarian.adapters.persistence.ledger_migrations import LedgerMigration
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.application.regenerate_derived import (
    regenerate_derived,
    upgrade_on_start,
)
entry, moment, resets = sys.argv[2], sys.argv[3], tuple(sys.argv[4:])
# A confirmed reset's step runs on two dry runs before its transaction.
inside = 3 if resets else 2
calls = []
def kill(statement):
    if statement == "COMMIT":
        os.kill(os.getpid(), signal.SIGKILL)
def migrate(connection):
    calls.append(None)
    killing = len(calls) == inside and moment in {"inside", "commit"}
    if killing:
        # Spilling every page syncs the journal and writes the database
        # itself, so only the journal's rollback restores it.
        connection.execute("PRAGMA cache_size=1")
    connection.execute("UPDATE owner_field_answers SET recorded_at=recorded_at")
    for table in resets:
        assert connection.execute(f"SELECT 1 FROM {table}").fetchone() is None
    if killing and moment == "inside":
        os.kill(os.getpid(), signal.SIGKILL)
    if killing:
        connection.set_trace_callback(kill)
real_verify = regeneration._verify_copy
def verify(source, copy):
    if moment == "backup":
        os.kill(os.getpid(), signal.SIGKILL)
    real_verify(source, copy)
regeneration._verify_copy = verify
# The injected step goes from this build's format to the next.
source = schema.LEDGER_FORMAT_VERSION
ledger_migrations.LEDGER_MIGRATIONS = (
    *ledger_migrations.LEDGER_MIGRATIONS,
    LedgerMigration(
        source,
        migrate,
        resets=resets,
        reset_words=("Links to sources",) if resets else (),
    ),
)
ledger_migrations.CONSENT_ENVELOPES[source + 1] = ledger_migrations.CONSENT_ENVELOPES[
    source
]
schema.LEDGER_FORMAT_VERSION = source + 1
regeneration.LEDGER_FORMAT_VERSION = source + 1
def configuration():
    raise FileNotFoundError
store = SQLiteRegenerationStore(Path(sys.argv[1]), lambda: 1_800_000_000)
if entry == "start":
    waiting = upgrade_on_start(store, configuration=configuration, grace_seconds=0)
    if resets:
        assert type(waiting).__name__ == "ResetPending", waiting
        waiting = upgrade_on_start(
            store,
            configuration=configuration,
            grace_seconds=0,
            confirmation=waiting.digest,
        )
    print(waiting, len(calls))
else:
    outcome = regenerate_derived(
        store, retire_pending=False, configuration=configuration
    )
    print(outcome.kind, len(calls))
"""


def _child(
    path: Path, entry: str, moment: str, resets: tuple[str, ...] = ()
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _CHILD, str(path), entry, moment, *resets],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _state(directory: Path) -> dict[str, str]:
    """Every file beside the database and in its folders, by content."""
    return {
        str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


# Each injected step goes from this build's ledger format to the next.
_SOURCE = schema.LEDGER_FORMAT_VERSION


def _kept(dump: dict[str, list[tuple[object, ...]]]) -> dict[str, object]:
    return {t: r for t, r in dump.items() if t not in _WRITTEN_BY_A_RUN}


@pytest.mark.parametrize(
    "moment", ["backup", "inside", "commit"], ids=["backup", "inside", "commit"]
)
@pytest.mark.parametrize("entry", ["command", "start"], ids=["command", "start"])
def test_a_kill_during_the_migration_rolls_back_and_the_rerun_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, moment: str
) -> None:
    path = _copy(tmp_path / "data")
    before = ledger_dump(path)
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    killed = _child(path, entry, moment)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    (alias,) = path.parent.glob(".metadata-report-binding-*.sqlite")
    if moment != "backup":
        assert Path(f"{alias}-journal").stat().st_size > 0
        assert hashlib.sha256(path.read_bytes()).hexdigest() != sha
        retained = path.parent / "regeneration-backup" / "epoch-1.sqlite3"
        connection = sqlite3.connect(f"file:{retained}?mode=ro", uri=True)
        try:
            assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        finally:
            connection.close()
        assert ledger_dump(retained) == before
        # The migration's copy has its list beside it (#2187).
        assert sorted(os.listdir(retained.parent)) == [
            "epoch-1.files",
            "epoch-1.sqlite3",
        ]
    # The server's own open under the build that migrates: it recovers
    # nothing it would have to write and names the command.
    chain(
        monkeypatch,
        *ledger_migrations.LEDGER_MIGRATIONS,
        identity(_SOURCE),
        current=_SOURCE + 1,
    )
    files = _state(path.parent)
    with pytest.raises(LedgerMigrationRequired):
        open_repository(path, create=False, recover_stale_bindings=True)
    if moment == "backup":
        # Nothing was written; the open clears only the copy's unfinished
        # check, as it does for any stale one.
        assert hashlib.sha256(path.read_bytes()).hexdigest() == sha
        assert {
            name: digest
            for name, digest in files.items()
            if not name.startswith(".metadata-report-recovery-")
        } == _state(path.parent)
    else:
        assert _state(path.parent) == files
    assert alias.exists()
    monkeypatch.undo()
    rerun = _child(path, entry, "complete")
    done = "None" if entry == "start" else "regenerated"
    assert (rerun.returncode, rerun.stdout.split()) == (0, [done, "2"]), rerun.stderr
    assert not alias.exists()
    assert not list(path.parent.glob(".metadata-report-*"))
    after = ledger_dump(path)
    assert _kept(after) == _kept(before)
    connection = sqlite3.connect(path)
    try:
        assert connection.execute(
            "SELECT ledger_format_version FROM ledger_meta"
        ).fetchone() == (_SOURCE + 1,)
        assert connection.execute(
            "SELECT ledger_format_version_before,ledger_format_version_after "
            "FROM derived_regenerations ORDER BY regeneration_id DESC LIMIT 1"
        ).fetchone() == (_SOURCE, _SOURCE + 1)
    finally:
        connection.close()


_LINKS = ("owner_links", "identifier_import_events", "identifier_imports")


@pytest.mark.parametrize("moment", ["inside", "commit"], ids=["inside", "commit"])
def test_a_kill_inside_a_confirmed_reset_rolls_back_and_the_rerun_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    path = _copy(tmp_path / "data")
    before = ledger_dump(path)
    assert all(before[table] for table in _LINKS)
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    killed = _child(path, "start", moment, _LINKS)
    assert killed.returncode == -signal.SIGKILL, killed.stderr
    (alias,) = path.parent.glob(".metadata-report-binding-*.sqlite")
    assert Path(f"{alias}-journal").stat().st_size > 0
    assert hashlib.sha256(path.read_bytes()).hexdigest() != sha
    retained = path.parent / "regeneration-backup" / "epoch-1.sqlite3"
    assert ledger_dump(retained) == before
    chain(
        monkeypatch,
        *ledger_migrations.LEDGER_MIGRATIONS,
        identity(_SOURCE),
        current=_SOURCE + 1,
    )
    files = _state(path.parent)
    with pytest.raises(LedgerMigrationRequired):
        open_repository(path, create=False, recover_stale_bindings=True)
    assert _state(path.parent) == files
    monkeypatch.undo()
    rerun = _child(path, "start", "complete", _LINKS)
    assert (rerun.returncode, rerun.stdout.split()) == (0, ["None", "3"]), rerun.stderr
    assert not alias.exists()
    after = ledger_dump(path)
    assert all(after[table] == [] for table in _LINKS)
    assert {t: r for t, r in _kept(after).items() if t not in _LINKS} == {
        t: r for t, r in _kept(before).items() if t not in _LINKS
    }
    connection = sqlite3.connect(path)
    try:
        assert connection.execute(
            "SELECT ledger_format_version FROM ledger_meta"
        ).fetchone() == (_SOURCE + 1,)
    finally:
        connection.close()
