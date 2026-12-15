"""A process killed while Settings deletes the restore point (#2164).

The child opens the real repository over a store the real `regenerate-derived`
left with a restore point and its list, adds a second, newer copy with its
list, and runs the repository's delete, killing itself with SIGKILL after the
first copy is unlinked, after the newest list is unlinked (#2187), or after
the newest copy is unlinked and before the folder is removed. What remains is
the newest copy, whole and byte-identical, with or without its list, or an
empty folder that keeps nothing: never an older copy without the newer one,
which a hand restore would trust. A newest copy without its list keeps every
cover file. The store opens, a later run makes one copy again, and a second
delete completes.

The negative control turns the order round, newest first: the same kill then
leaves the older copy alone, which this test would catch.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.regeneration_backup import kept_files
from mechanical_librarian.infrastructure.first_boot import (
    FirstBootMode,
    select_first_boot_mode,
)
from tests.support.ledger_partition import opens, run_regeneration

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux inode binding")

_CHILD = """
import os, signal, sys
from pathlib import Path
from mechanical_librarian.adapters.persistence import regeneration_backup
from mechanical_librarian.adapters.persistence.metadata_reports import (
    open_repository,
)
path, moment, order = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
if order == "newest_first":
    real_held = regeneration_backup._held
    def held(directory):
        copies, lists = real_held(directory)
        return copies[::-1], lists
    regeneration_backup._held = held
real_unlink = os.unlink
def unlink(name, *, dir_fd=None):
    real_unlink(name, dir_fd=dir_fd)
    # The first copy, not the first list, or the newest list.
    if (moment == "after_older" and name.endswith(".sqlite3")) or (
        moment == "after_newest_list" and name == "epoch-1.files"
    ):
        os.kill(os.getpid(), signal.SIGKILL)
regeneration_backup.os.unlink = unlink
real_rmdir = os.rmdir
def rmdir(name, *, dir_fd=None):
    if moment == "after_newest":
        os.kill(os.getpid(), signal.SIGKILL)
    real_rmdir(name, dir_fd=dir_fd)
regeneration_backup.os.rmdir = rmdir
repository = open_repository(path, create=False)
print(repository.delete_restore_point(repository.restore_point_revision()))
"""


def _child(path: Path, moment: str, order: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", _CHILD, str(path), moment, order],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _store(tmp_path: Path) -> Path:
    """A store the real command left with `epoch-0` and its list, plus a
    newer verified copy `epoch-1` of the database as it now stands, with a
    list."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    path = root / "application.sqlite3"
    open_repository(path).close()
    run_regeneration(path)
    folder = root / "regeneration-backup"
    assert sorted(os.listdir(folder)) == ["epoch-0.files", "epoch-0.sqlite3"]
    source = sqlite3.connect(path)
    copy = sqlite3.connect(folder / "epoch-1.sqlite3")
    try:
        source.backup(copy)
        copy.execute("PRAGMA journal_mode=DELETE")
    finally:
        copy.close()
        source.close()
    (folder / "epoch-1.sqlite3").chmod(0o600)
    listed = json.loads((folder / "epoch-0.files").read_bytes())
    listed["taken_at"] += 1
    (folder / "epoch-1.files").write_text(
        json.dumps(listed, sort_keys=True, separators=(",", ":"))
    )
    (folder / "epoch-1.files").chmod(0o600)
    return path


def _revision(path: Path) -> str | None:
    repository = open_repository(path, create=False)
    try:
        return repository.restore_point_revision()
    finally:
        repository.close()


_MOMENTS = ["after_older", "after_newest_list", "after_newest"]


@pytest.mark.parametrize("moment", _MOMENTS, ids=_MOMENTS)
def test_a_killed_delete_leaves_the_newest_copy_whole_or_nothing(
    tmp_path: Path, moment: str
) -> None:
    path = _store(tmp_path)
    folder = path.parent / "regeneration-backup"
    newest = _sha(folder / "epoch-1.sqlite3")
    before = _revision(path)
    assert before is not None

    killed = _child(path, moment, "oldest_first")

    assert killed.returncode == -9, killed.stderr
    # The killed server's binding is recovered at the next start.
    open_repository(path, create=False, recover_stale_bindings=True).close()
    if moment != "after_newest":
        assert sorted(os.listdir(folder)) == (
            ["epoch-1.files", "epoch-1.sqlite3"]
            if moment == "after_older"
            else ["epoch-1.sqlite3"]
        )
        assert _sha(folder / "epoch-1.sqlite3") == newest
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            kept = kept_files(parent, None)
        finally:
            os.close(parent)
        # Without its list the newest copy keeps every cover file.
        assert kept is not None
        assert (kept.names is None) is (moment == "after_newest_list")
        assert opens(path)
        # It is still a restore point: kept, offered under a new revision,
        # and the database as it stood, which opens when put back.
        restored = tmp_path / "restored"
        restored.mkdir(mode=0o700)
        shutil.copyfile(folder / "epoch-1.sqlite3", restored / "application.sqlite3")
        (restored / "application.sqlite3").chmod(0o600)
        assert opens(restored / "application.sqlite3")
        after = _revision(path)
        assert after is not None and after != before
    else:
        assert os.listdir(folder) == []
        assert folder.stat().st_mode & 0o777 == 0o700
        assert _revision(path) is None
        assert (
            select_first_boot_mode(
                path.parent,
                complete_store=lambda: opens(path),
                resumable_setup=lambda: False,
            )
            is FirstBootMode.NORMAL
        )
    # A later run makes one restore point again, and a delete completes.
    assert run_regeneration(path, at=1_700_000_100).kind == "regenerated"
    assert sorted(os.listdir(folder)) == ["epoch-1.files", "epoch-1.sqlite3"]
    repository = open_repository(path, create=False)
    try:
        revision = repository.restore_point_revision()
        assert revision is not None
        assert repository.delete_restore_point(revision) is True
    finally:
        repository.close()
    assert not folder.exists()


def test_newest_first_would_leave_an_older_copy_alone(tmp_path: Path) -> None:
    """The negative control: the order is what the first case proves."""
    path = _store(tmp_path)
    folder = path.parent / "regeneration-backup"

    killed = _child(path, "after_older", "newest_first")

    assert killed.returncode == -9, killed.stderr
    assert sorted(os.listdir(folder)) == ["epoch-0.files", "epoch-0.sqlite3"]
