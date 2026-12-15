"""A process killed during an index update (ADR-0108, #2149, #2163).

The child runs the real `regenerate-derived`, or the container start's
upgrade, over a store of an earlier build, which lacks one of this build's
plain indexes. It kills itself with SIGKILL while the restore point is
verified, while its list is written (#2187), inside the update's transaction
after the index is built, or as the transaction commits, each after spilling
every page so the database file itself was written. The retained copy holds
the store as it was, and a copy killed before its list keeps every cover
file; after the command, the earlier build recovers the journal and opens the
store with its objects and rows as they were; and the next start, recovering
the journal itself when nothing else did, updates it in place and deletes its
own copy, which replaced the killed run's copy of the same epoch, so no
restore point is left.
A write killed over a store that needs a regeneration is recovered by the
start, which then regenerates from the last committed store (#2155).
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.regeneration_backup import kept_files
from mechanical_librarian.application.proposal_sets import CreateProposalSet
from mechanical_librarian.domain.proposal_set import ProposalSet
from tests.support.genre_reports import genre_report
from tests.support.ledger_partition import opens, rewrite
from tests.support.plain_indexes import another_index_set, row_digests, schema_objects

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux inode binding")

_CHILD = """
import os, signal, sys
from pathlib import Path
from mechanical_librarian.adapters.persistence import regeneration
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.application.regenerate_derived import (
    regenerate_derived,
    upgrade_on_start,
)
entry, moment = sys.argv[2], sys.argv[3]
real = regeneration._update_plain_indexes
real_verify = regeneration._verify_copy
def verify(source, copy):
    if moment == "backup":
        os.kill(os.getpid(), signal.SIGKILL)
    real_verify(source, copy)
regeneration._verify_copy = verify
real_rename = os.rename
def rename(source, target, **keywords):
    # The list is written and synced in the scratch folder, not yet beside
    # the copy.
    if moment == "list" and str(target).endswith(".files"):
        os.kill(os.getpid(), signal.SIGKILL)
    real_rename(source, target, **keywords)
regeneration.os.rename = rename
def kill(statement):
    if statement == "COMMIT":
        os.kill(os.getpid(), signal.SIGKILL)
def update(connection, build, tables):
    if moment != "complete":
        # Spilling every page syncs the journal and writes the database
        # itself, so only the journal's rollback restores it.
        connection.execute("PRAGMA cache_size=1")
    updated = real(connection, build, tables)
    if moment == "inside":
        os.kill(os.getpid(), signal.SIGKILL)
    if moment == "commit":
        connection.set_trace_callback(kill)
    return updated
regeneration._update_plain_indexes = update
def configuration():
    raise FileNotFoundError
store = SQLiteRegenerationStore(Path(sys.argv[1]), lambda: 1_800_000_000)
if entry == "start":
    print(upgrade_on_start(store, configuration=configuration, grace_seconds=0))
else:
    print(regenerate_derived(
        store, retire_pending=False, configuration=configuration
    ).kind)
"""
# The plain index this build has and the earlier one lacks.
_EARLIER = ("review_cases_report",)


def _child(path: Path, entry: str, moment: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _CHILD, str(path), entry, moment],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _state(path: Path) -> tuple[object, ...]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return schema_objects(connection), row_digests(connection)
    finally:
        connection.close()


_MOMENTS = ["backup", "list", "inside", "commit"]


@pytest.mark.parametrize("moment", _MOMENTS, ids=_MOMENTS)
@pytest.mark.parametrize("entry", ["command", "start"], ids=["command", "start"])
def test_a_kill_during_the_index_update_leaves_the_earlier_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str, moment: str
) -> None:
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    path = root / "application.sqlite3"
    another_index_set(monkeypatch, drop=_EARLIER)
    repository = open_repository(path)
    try:
        report = genre_report()
        repository.publish(report, lambda: True, None)
        proposal = ProposalSet.from_json(
            CreateProposalSet(repository, lambda _: True).run(report.report_id)
        )
        assert json.loads(repository.admit_review_case(proposal))["status"] == (
            "admitted"
        )
    finally:
        repository.close()
    monkeypatch.undo()
    earlier = _state(path)

    killed = _child(path, entry, moment)

    assert killed.returncode == -signal.SIGKILL, killed.stderr
    (alias,) = root.glob(".metadata-report-binding-*.sqlite")
    if moment == "list":
        # The copy is in, without its list, so it keeps every cover file.
        assert os.listdir(root / "regeneration-backup") == ["epoch-0.sqlite3"]
        assert _state(root / "regeneration-backup" / "epoch-0.sqlite3") == earlier
        parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            kept = kept_files(parent, None)
        finally:
            os.close(parent)
        assert kept is not None and kept.names is None
    if moment in {"inside", "commit"}:
        assert Path(f"{alias}-journal").stat().st_size > 0
        assert _state(root / "regeneration-backup" / "epoch-0.sqlite3") == earlier
    if entry == "command":
        # The earlier build recovers the journal and opens the store as it was.
        another_index_set(monkeypatch, drop=_EARLIER)
        open_repository(path, create=False, recover_stale_bindings=True).close()
        assert not alias.exists()
        assert _state(path) == earlier
        monkeypatch.undo()
    # The next start recovers what is left and updates the store in place.
    rerun = _child(path, "start", "complete")
    assert (rerun.returncode, rerun.stdout.split()) == (0, ["None"]), rerun.stderr
    assert opens(path)
    assert _state(path)[1] == earlier[1]
    assert not list(root.glob(".metadata-report-*"))
    assert os.listdir(root / "regeneration-backup") == []
    again = _child(path, "command", "complete")
    assert again.stdout.split() == ["nothing_to_do"], again.stderr


_KILLED_WRITE = """
import os, signal, sqlite3, sys
from pathlib import Path
from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
session = SQLiteRegenerationStore(Path(sys.argv[1]), lambda: 1_800_000_000).admit()
connection = session._connection
# Spilling every page syncs the journal and writes the database itself.
connection.execute("PRAGMA cache_size=1")
connection.execute("BEGIN IMMEDIATE")
for (table,) in connection.execute(
    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
).fetchall():
    if table not in schema.LEDGER_TABLES:
        try:
            connection.execute(f'DELETE FROM "{table}"')
        except sqlite3.IntegrityError:
            pass  # an append-only table's trigger refuses; the rest go on
os.kill(os.getpid(), signal.SIGKILL)
"""


def test_a_start_recovers_a_killed_write_then_regenerates_the_last_committed_store(
    tmp_path: Path,
) -> None:
    """A write killed over a store whose derived state needs a regeneration
    leaves a journal. The start recovers it as the command would, checking
    the ledger alone, then regenerates (#2155). The recovery is SQLite's own
    rollback, so the restore point it takes is the last committed store,
    object for object and row for row, which is what any build's open
    restores; and the command then finds nothing to do."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    path = root / "application.sqlite3"
    repository = open_repository(path)
    try:
        repository.publish(genre_report(), lambda: True, None)
    finally:
        repository.close()
    assert (
        rewrite(
            path, f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION + 1}"
        )
        == 1
    )
    committed = _state(path)

    killed = subprocess.run(
        [sys.executable, "-c", _KILLED_WRITE, str(path)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert killed.returncode == -signal.SIGKILL, killed.stderr
    (alias,) = root.glob(".metadata-report-binding-*.sqlite")
    assert Path(f"{alias}-journal").stat().st_size > 0
    start = _child(path, "start", "complete")
    assert (start.returncode, start.stdout.split()) == (0, ["None"]), start.stderr
    assert sorted(os.listdir(root)) == ["application.sqlite3", "regeneration-backup"]
    assert _state(root / "regeneration-backup" / "epoch-0.sqlite3") == committed
    assert opens(path)
    command = _child(path, "command", "complete")
    assert command.stdout.split() == ["nothing_to_do"], command.stderr
