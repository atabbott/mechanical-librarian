"""Deleting `regenerate-derived`'s restore point from Settings (#2164).

The read and the delete run over real folders and, through the repository,
over a real store whose restore point the real command made. The rule for
"kept" is `backup_held`, so the read is None exactly when it is False; the
delete removes the copies in place, the newest last, and refuses a changed or
unsafe restore point with nothing removed.
"""

from __future__ import annotations

import errno
import hashlib
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import regeneration_backup
from mechanical_librarian.adapters.persistence.cover_artifacts import (
    CoverArtifactStore,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.regeneration_backup import (
    backup_held,
    delete_restore_point,
    restore_point_revision,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.regenerate_derived import (
    Refusal,
    RegenerationRefusal,
    RestorePointChanged,
)
from tests.unit.test_regenerate_derived import _another_build, _fresh, _run

_CASES = [
    "absent",
    "empty_folder",
    "one_copy",
    "two_copies",
    "regular_file",
    "symlink",
    "wide_folder",
    "foreign_entry",
]


def _nothing() -> None:
    return None


@contextmanager
def _parent(path: Path) -> Iterator[int]:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _seed(root: Path, case: str) -> Path:
    """`root/regeneration-backup` as `case` leaves it."""
    folder = root / "regeneration-backup"
    if case == "absent":
        return folder
    if case == "regular_file":
        folder.write_bytes(b"")
        return folder
    if case in {"symlink", "symlink_to_folder"}:
        outside = root.parent / "outside"
        outside.mkdir(mode=0o700)
        (outside / "epoch-0.sqlite3").write_bytes(b"kept outside")
        folder.symlink_to(outside)
        return folder
    folder.mkdir(mode=0o700)
    if case in {"one_copy", "two_copies", "wide_folder", "foreign_owner"}:
        _copy(folder, 0)
    if case == "two_copies":
        _copy(folder, 1)
    if case == "wide_folder":
        folder.chmod(0o755)
    if case == "foreign_entry":
        (folder / "notes.txt").write_bytes(b"")
    return folder


def _copy(folder: Path, epoch: int) -> Path:
    copy = folder / f"epoch-{epoch}.sqlite3"
    copy.write_bytes(f"copy {epoch}".encode())
    copy.chmod(0o600)
    return copy


def _state(root: Path) -> dict[str, object]:
    """Everything under `root`, its bytes and link targets included."""
    found: dict[str, object] = {}
    for directory, names, files in os.walk(root, followlinks=False):
        for name in names + files:
            path = Path(directory) / name
            information = path.lstat()
            found[str(path.relative_to(root))] = (
                information.st_mode,
                os.readlink(path)
                if path.is_symlink()
                else path.read_bytes()
                if path.is_file()
                else None,
            )
    return found


@pytest.fixture
def root(tmp_path: Path) -> Path:
    folder = tmp_path / "data"
    folder.mkdir(mode=0o700)
    return folder


@pytest.mark.parametrize("case", _CASES, ids=_CASES)
def test_the_read_is_backup_held(root: Path, case: str) -> None:
    _seed(root, case)
    with _parent(root) as parent:
        revision = restore_point_revision(parent)
        assert (revision is not None) == backup_held(parent)
        assert (revision is None) == (case in {"absent", "empty_folder"})
        if revision is not None:
            assert len(revision) == 64
            assert set(revision) <= set("0123456789abcdef")
            # The same restore point reads the same.
            assert restore_point_revision(parent) == revision


def test_the_newest_copy_goes_last_and_the_folder_with_it(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _seed(root, "empty_folder")
    for epoch in (2, 10, 9):
        _copy(folder, epoch)
    unlinked: list[str] = []
    synced: list[str] = []
    real_unlink, real_fsync = os.unlink, os.fsync

    def unlink(name: Any, *, dir_fd: int | None = None) -> None:
        unlinked.append(str(name))
        synced.append("unlink")
        real_unlink(name, dir_fd=dir_fd)

    def fsync(descriptor: int) -> None:
        synced.append("fsync")
        real_fsync(descriptor)

    monkeypatch.setattr(regeneration_backup.os, "unlink", unlink)
    monkeypatch.setattr(regeneration_backup.os, "fsync", fsync)
    with _parent(root) as parent:
        revision = restore_point_revision(parent)
        assert revision is not None
        assert delete_restore_point(parent, revision, _nothing) is True
        assert restore_point_revision(parent) is None
    # Epoch order, not name order, and a sync before the newest goes.
    assert unlinked == ["epoch-2.sqlite3", "epoch-9.sqlite3", "epoch-10.sqlite3"]
    assert synced == ["unlink", "unlink", "fsync", "unlink", "fsync", "fsync"]
    assert not folder.exists()


def test_held_stays_true_until_the_last_copy_is_unlinked(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sweep and the removals read `backup_held`: it is True before every
    unlink, and False only once the last copy is gone."""
    _seed(root, "two_copies")
    held: list[bool] = []
    real_unlink = os.unlink
    with _parent(root) as parent:

        def unlink(name: Any, *, dir_fd: int | None = None) -> None:
            held.append(backup_held(parent))
            real_unlink(name, dir_fd=dir_fd)

        monkeypatch.setattr(regeneration_backup.os, "unlink", unlink)
        revision = restore_point_revision(parent)
        assert revision is not None
        assert delete_restore_point(parent, revision, _nothing) is True
        assert not backup_held(parent)
    assert held == [True, True]


@pytest.mark.parametrize(
    "case",
    [
        "regular_file",
        "symlink_to_folder",
        "wide_folder",
        "foreign_entry",
        "foreign_owner",
    ],
    ids=[
        "regular_file",
        "symlink_to_folder",
        "wide_folder",
        "foreign_entry",
        "foreign_owner",
    ],
)
def test_an_unsafe_restore_point_is_refused_and_left(
    root: Path, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(root, case)
    if case == "foreign_owner":
        # Another user made the folder and its copy: the runtime user is not
        # the one that owns them.
        owner = os.geteuid()
        monkeypatch.setattr(regeneration_backup.os, "geteuid", lambda: owner + 1)
    before = _state(root.parent)
    current: list[bool] = []
    with _parent(root) as parent:
        revision = restore_point_revision(parent)
        assert revision is not None
        with pytest.raises(RegenerationRefusal) as refused:
            delete_restore_point(parent, revision, lambda: current.append(True))
        assert refused.value.refusal is Refusal.BACKUP_UNSAFE
        assert restore_point_revision(parent) == revision
    assert _state(root.parent) == before
    assert current == []


def test_a_changed_restore_point_is_not_deleted(root: Path) -> None:
    folder = _seed(root, "one_copy")
    with _parent(root) as parent:
        revision = restore_point_revision(parent)
        assert revision is not None
        _copy(folder, 1)
        with pytest.raises(RestorePointChanged):
            delete_restore_point(parent, revision, _nothing)
    assert sorted(os.listdir(folder)) == ["epoch-0.sqlite3", "epoch-1.sqlite3"]


def test_a_rewritten_copy_is_a_changed_restore_point(root: Path) -> None:
    folder = _seed(root, "one_copy")
    with _parent(root) as parent:
        revision = restore_point_revision(parent)
        assert revision is not None
        (folder / "epoch-0.sqlite3").write_bytes(b"another copy, longer")
        with pytest.raises(RestorePointChanged):
            delete_restore_point(parent, revision, _nothing)
    assert os.listdir(folder) == ["epoch-0.sqlite3"]


def test_a_changed_restore_point_is_refused_before_an_unsafe_one(root: Path) -> None:
    """The frozen precedence: absent, then changed, then unsafe."""
    _seed(root, "foreign_entry")
    with _parent(root) as parent:
        with pytest.raises(RestorePointChanged):
            delete_restore_point(parent, "0" * 64, _nothing)


@pytest.mark.parametrize(
    "case", ["absent", "empty_folder"], ids=["absent", "empty_folder"]
)
def test_none_kept_is_done_and_changes_nothing(root: Path, case: str) -> None:
    _seed(root, case)
    before = _state(root)
    with _parent(root) as parent:
        assert delete_restore_point(parent, "0" * 64, _nothing) is False
    assert _state(root) == before


def test_a_failure_once_removal_began_is_not_a_refusal(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Some older copies may be gone, so it is a plain failure, and the
    newest copy is still whole and offered under a new revision."""
    folder = _seed(root, "two_copies")
    newest = (folder / "epoch-1.sqlite3").read_bytes()
    real_unlink = os.unlink

    def unlink(name: Any, *, dir_fd: int | None = None) -> None:
        if name == "epoch-1.sqlite3":
            raise OSError(errno.EIO, "lost")
        real_unlink(name, dir_fd=dir_fd)

    monkeypatch.setattr(regeneration_backup.os, "unlink", unlink)
    with _parent(root) as parent:
        revision = restore_point_revision(parent)
        assert revision is not None
        with pytest.raises(MetadataReportError) as failed:
            delete_restore_point(parent, revision, _nothing)
        assert not isinstance(failed.value, (RegenerationRefusal, RestorePointChanged))
        assert os.listdir(folder) == ["epoch-1.sqlite3"]
        assert (folder / "epoch-1.sqlite3").read_bytes() == newest
        again = restore_point_revision(parent)
        assert again is not None and again != revision
        monkeypatch.setattr(regeneration_backup.os, "unlink", real_unlink)
        assert delete_restore_point(parent, again, _nothing) is True
    assert not folder.exists()


def test_a_moved_authority_removes_nothing(root: Path) -> None:
    folder = _seed(root, "two_copies")

    def moved() -> None:
        raise MetadataReportError("database authority changed")

    with _parent(root) as parent:
        revision = restore_point_revision(parent)
        assert revision is not None
        with pytest.raises(MetadataReportError, match="authority changed"):
            delete_restore_point(parent, revision, moved)
    assert sorted(os.listdir(folder)) == ["epoch-0.sqlite3", "epoch-1.sqlite3"]


# --- Through the repository, over the real command's restore point ----------


def _regenerated(tmp_path: Path) -> Path:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    assert _run(path)[0] == 0
    assert os.listdir(path.parent / "regeneration-backup") == ["epoch-0.sqlite3"]
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _regenerations(path: Path) -> int:
    connection = sqlite3.connect(path)
    try:
        return int(
            connection.execute("SELECT count(*) FROM derived_regenerations").fetchone()[
                0
            ]
        )
    finally:
        connection.close()


@contextmanager
def _repository(path: Path, shape: str) -> Iterator[SQLiteMetadataReportRepository]:
    """File mode's root repository, or store mode's dependent one."""
    root = open_repository(path, create=False)
    try:
        if shape == "root":
            yield root
            return
        dependent = open_repository(path, authority=root.authority)
        try:
            yield dependent
        finally:
            dependent.close()
    finally:
        root.close()


@pytest.mark.parametrize("shape", ["root", "dependent"], ids=["root", "dependent"])
def test_deleting_through_the_repository_lets_the_sweep_remove_an_unused_file(
    tmp_path: Path, shape: str
) -> None:
    path = _regenerated(tmp_path)
    store = CoverArtifactStore(path.parent / "artifacts")
    stray = path.parent / "artifacts" / ("e" * 64)
    stray.write_bytes(b"left by an earlier epoch")
    stray.chmod(0o600)
    database, regenerations = _sha(path), _regenerations(path)

    def sweep() -> None:
        repository = open_repository(path, create=False)
        try:
            store.recover_unreferenced(repository.artifact_is_referenced)
        finally:
            repository.close()

    sweep()
    assert stray.exists()
    with _repository(path, shape) as repository:
        binding = repository._binding
        assert binding is not None
        # The repository's bound folder is the database's.
        assert os.path.samestat(
            os.fstat(binding.parent_descriptor), os.stat(path.parent)
        )
        revision = repository.restore_point_revision()
        assert revision is not None
        assert repository.delete_restore_point(revision) is True
        assert repository.restore_point_revision() is None
        # A second press finds none kept.
        assert repository.delete_restore_point(revision) is False
    assert not (path.parent / "regeneration-backup").exists()
    sweep()
    assert not stray.exists()
    # Nothing in the application database changed.
    assert (_sha(path), _regenerations(path)) == (database, regenerations)


class _NoDatabase:
    def __getattr__(self, name: str) -> Callable[..., object]:
        pytest.fail(f"the delete used the database connection: {name}")


def test_a_delete_opens_no_database(tmp_path: Path) -> None:
    path = _regenerated(tmp_path)
    with _repository(path, "root") as repository:
        revision = repository.restore_point_revision()
        assert revision is not None
        connection = repository._connection
        repository._connection = _NoDatabase()  # type: ignore[assignment]
        try:
            assert repository.restore_point_revision() == revision
            assert repository.delete_restore_point(revision) is True
        finally:
            repository._connection = connection
    assert not (path.parent / "regeneration-backup").exists()
