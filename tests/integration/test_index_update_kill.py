"""A process killed during an index update (ADR-0108, #2149).

The child runs the real `regenerate-derived` over a store of an earlier build,
which lacks one of this build's plain indexes. It kills itself with SIGKILL
inside the update's transaction, after the index is built, or as the
transaction commits, each after spilling every page so the database file
itself was written. The retained copy holds the store as it was; the earlier
build recovers the journal and opens the store with its objects and rows as
they were; and the rerun updates it in place.
"""

from __future__ import annotations

import json
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.proposal_sets import CreateProposalSet
from mechanical_librarian.domain.proposal_set import ProposalSet
from tests.support.genre_reports import genre_report
from tests.support.ledger_partition import opens
from tests.support.plain_indexes import another_index_set, row_digests, schema_objects

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux inode binding")

_CHILD = """
import os, signal, sys
from pathlib import Path
from mechanical_librarian.adapters.persistence import regeneration
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.application.regenerate_derived import regenerate_derived
moment = sys.argv[2]
real = regeneration._update_plain_indexes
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
outcome = regenerate_derived(
    SQLiteRegenerationStore(Path(sys.argv[1]), lambda: 1_800_000_000),
    retire_pending=False,
    configuration=configuration,
)
print(outcome.kind)
"""
# The plain index this build has and the earlier one lacks.
_EARLIER = ("review_cases_report",)


def _child(path: Path, moment: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _CHILD, str(path), moment],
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


@pytest.mark.parametrize("moment", ["inside", "commit"], ids=["inside", "commit"])
def test_a_kill_during_the_index_update_leaves_the_earlier_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moment: str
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

    killed = _child(path, moment)

    assert killed.returncode == -signal.SIGKILL, killed.stderr
    (alias,) = root.glob(".metadata-report-binding-*.sqlite")
    assert Path(f"{alias}-journal").stat().st_size > 0
    assert _state(root / "regeneration-backup" / "epoch-0.sqlite3") == earlier
    # The earlier build recovers the journal and opens the store as it was.
    another_index_set(monkeypatch, drop=_EARLIER)
    open_repository(path, create=False, recover_stale_bindings=True).close()
    assert not alias.exists()
    assert _state(path) == earlier
    monkeypatch.undo()
    rerun = _child(path, "complete")
    assert (rerun.returncode, rerun.stdout.split()) == (0, ["indexes_updated"]), (
        rerun.stderr
    )
    assert opens(path)
    assert _state(path)[1] == earlier[1]
