"""Deleting `regenerate-derived`'s restore point from Settings (#2164), and
on its day (#2187).

The read and the delete run over real folders and, through the repository,
over a real store whose restore point the real command made. The rule for
"kept" is `backup_held`, so the read is None exactly when it is False; the
delete removes each list before its copy and the copies in place, the newest
last, and refuses a changed or unsafe restore point with nothing removed.
What cleanup keeps is the union of the held copies' lists, or every file
while a copy has no readable list; the day is 30 days after the newest copy
was taken.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sqlite3
import time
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
    RESTORE_POINT_DAYS,
    KeptFiles,
    backup_held,
    database_kept_files,
    database_lists_artifacts,
    delete_restore_point,
    held_copies,
    kept_files,
    lapse_restore_point,
    restamp_restore_point,
    restore_point_deletes_at,
    restore_point_holds,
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
    "dangling_symlink",
    "wide_folder",
    "foreign_entry",
    "copy_with_list",
    "orphan_list",
]
# Two digests a list can name, and the time a seeded copy was taken: far
# ahead of any real status-change time, so the recorded times decide the day.
_A, _B = "a" * 64, "b" * 64
_TAKEN = 4_000_000_000
_DAYS = RESTORE_POINT_DAYS * 86_400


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
    if case == "dangling_symlink":
        folder.symlink_to(root.parent / "gone")
        return folder
    folder.mkdir(mode=0o700)
    if case in {"one_copy", "two_copies", "wide_folder", "foreign_owner"}:
        _copy(folder, 0)
    if case == "copy_with_list":
        _copy(folder, 0)
        _list(folder, 0)
    if case == "orphan_list":
        _list(folder, 3)
    if case == "two_copies":
        _copy(folder, 1)
    if case == "wide_folder":
        folder.chmod(0o755)
    if case == "foreign_entry":
        (folder / "notes.txt").write_bytes(b"")
    return folder


def _copy(folder: Path, epoch: int, taken: int = _TAKEN) -> Path:
    copy = folder / f"epoch-{epoch}.sqlite3"
    copy.write_bytes(f"copy {epoch}".encode())
    copy.chmod(0o600)
    os.utime(copy, (taken, taken))
    return copy


def _list(
    folder: Path,
    epoch: int,
    *,
    artifacts: tuple[str, ...] = (),
    retained: tuple[str, ...] = (),
    taken_at: int = _TAKEN,
) -> Path:
    """A list as the command writes it."""
    return _list_bytes(
        folder,
        epoch,
        json.dumps(
            {
                "artifacts": list(artifacts),
                "format": "restore-point-files-v1",
                "retained": list(retained),
                "taken_at": taken_at,
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode(),
    )


def _list_bytes(folder: Path, epoch: int, document: bytes) -> Path:
    listed = folder / f"epoch-{epoch}.files"
    listed.write_bytes(document)
    listed.chmod(0o600)
    return listed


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


@pytest.mark.parametrize("failing", ["stat", "open", "listdir"])
def test_a_folder_that_cannot_be_read_counts_as_held(
    root: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """Cleanup removes nothing while whether a copy is kept is unknown."""
    _seed(root, "one_copy")

    def fails(*_arguments: object, **_keywords: object) -> object:
        raise OSError(errno.EIO, "failed")

    with _parent(root) as parent, monkeypatch.context() as patched:
        patched.setattr(regeneration_backup.os, failing, fails)
        held = backup_held(parent)
    assert held is True


def test_the_newest_copy_goes_last_and_the_folder_with_it(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _seed(root, "empty_folder")
    for epoch in (2, 10, 9):
        _copy(folder, epoch)
        _list(folder, epoch)
    # A list whose copy is gone names nothing and goes first.
    _list(folder, 4)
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
    # Epoch order, not name order, each list before its copy, and a sync
    # between the newest list and the newest copy.
    assert unlinked == [
        "epoch-4.files",
        "epoch-2.files",
        "epoch-2.sqlite3",
        "epoch-9.files",
        "epoch-9.sqlite3",
        "epoch-10.files",
        "epoch-10.sqlite3",
    ]
    assert synced == [
        *["unlink"] * 5,
        "fsync",
        "unlink",
        "fsync",
        "unlink",
        "fsync",
        "fsync",
    ]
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
    assert sorted(os.listdir(path.parent / "regeneration-backup")) == [
        "epoch-0.files",
        "epoch-0.sqlite3",
    ]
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
    # A copy an earlier build took has no list, so it keeps every file.
    (path.parent / "regeneration-backup" / "epoch-0.files").unlink()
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


# --- The lists, what cleanup keeps, and the day (#2187) ---------------------


def test_held_copies_accepts_lists_and_returns_copies_only(root: Path) -> None:
    folder = _seed(root, "empty_folder")
    for epoch in (1, 0):
        _copy(folder, epoch)
        _list(folder, epoch)
    _list(folder, 7)
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert held_copies(directory) == ["epoch-0.sqlite3", "epoch-1.sqlite3"]
    finally:
        os.close(directory)


def _foreign_name(folder: Path) -> None:
    (folder / "epoch-0.list").write_bytes(b"")


def _symlinked_list(folder: Path) -> None:
    (folder / "epoch-0.files").symlink_to(folder / "epoch-0.sqlite3")


def _foreign_list(folder: Path) -> None:
    _list(folder, 0)


@pytest.mark.parametrize(
    "make",
    [_foreign_name, _symlinked_list, _foreign_list],
    ids=["foreign_name", "symlinked_list", "foreign_owned_list"],
)
def test_held_copies_refuses_anything_but_our_copies_and_lists(
    root: Path, make: Callable[[Path], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _seed(root, "one_copy")
    make(folder)
    if make is _foreign_list:
        # Another user owns the list: only its owner reads differently.
        real_stat = os.stat

        def stat(name: Any, **kwargs: Any) -> os.stat_result:
            found = real_stat(name, **kwargs)
            if str(name).endswith(".files"):
                fields = list(found)
                fields[4] = found.st_uid + 1
                return os.stat_result(fields)
            return found

        monkeypatch.setattr(regeneration_backup.os, "stat", stat)
    directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(RegenerationRefusal) as refused:
            held_copies(directory)
    finally:
        os.close(directory)
    assert refused.value.refusal is Refusal.BACKUP_UNSAFE


def _kept(root: Path) -> tuple[frozenset[str], frozenset[str]] | None:
    """None when nothing is held; otherwise what the lists keep, with None
    meaning every file (as `("all",)`)."""
    with _parent(root) as parent:
        kept = kept_files(parent, None)
    if kept is None:
        return None
    return kept.names if kept.names is not None else (frozenset({"all"}),) * 2


def test_kept_files_is_none_while_nothing_is_held(root: Path) -> None:
    assert _kept(root) is None
    _seed(root, "empty_folder")
    assert _kept(root) is None


def test_kept_files_is_what_one_list_names(root: Path) -> None:
    folder = _seed(root, "one_copy")
    _list(folder, 0, artifacts=(_A,), retained=(_B,))
    assert _kept(root) == (frozenset({_A}), frozenset({_B}))


def test_kept_files_is_the_union_of_the_lists(root: Path) -> None:
    folder = _seed(root, "two_copies")
    _list(folder, 0, artifacts=(_A,))
    _list(folder, 1, artifacts=(_B,), retained=(_A, _B))
    assert _kept(root) == (frozenset({_A, _B}), frozenset({_A, _B}))


def test_an_orphan_list_names_nothing(root: Path) -> None:
    folder = _seed(root, "orphan_list")
    _list(folder, 3, artifacts=(_A,), retained=(_A,))
    assert _kept(root) == (frozenset(), frozenset())


def test_a_copy_without_a_list_keeps_every_file(root: Path) -> None:
    folder = _seed(root, "two_copies")
    _list(folder, 1, artifacts=(_A,))
    assert _kept(root) == (frozenset({"all"}),) * 2


@pytest.mark.parametrize(
    "case", ["foreign_entry", "wide_folder"], ids=["foreign_entry", "wide_folder"]
)
def test_an_unsafe_folder_keeps_every_file(root: Path, case: str) -> None:
    folder = _seed(root, case)
    if case == "foreign_entry":
        _copy(folder, 0)
    _list(folder, 0)
    assert _kept(root) == (frozenset({"all"}),) * 2


def test_the_restore_point_holds_the_copy_taken_at_an_epoch(root: Path) -> None:
    """#2195: the upgrade notice binds its restore-point line to the copy
    its own run took, `epoch-<n>.sqlite3`, not to any copy kept."""
    with _parent(root) as parent:
        assert not restore_point_holds(parent, 0)
    folder = _seed(root, "two_copies")
    _list(folder, 1)
    with _parent(root) as parent:
        assert restore_point_holds(parent, 0)
        assert restore_point_holds(parent, 1)
        assert not restore_point_holds(parent, 2)
    (folder / "epoch-0.sqlite3").unlink()
    with _parent(root) as parent:
        assert not restore_point_holds(parent, 0)
        assert restore_point_holds(parent, 1)


@pytest.mark.parametrize(
    "case",
    ["regular_file", "symlink", "symlink_to_folder", "wide_folder", "foreign_entry"],
)
def test_an_unsafe_folder_holds_no_copy_for_the_notice(root: Path, case: str) -> None:
    folder = _seed(root, case)
    if case == "foreign_entry":
        _copy(folder, 0)
    with _parent(root) as parent:
        assert backup_held(parent)
        assert not restore_point_holds(parent, 0)


def _document(**changes: object) -> bytes:
    document: dict[str, object] = {
        "artifacts": [_A, _B],
        "format": "restore-point-files-v1",
        "retained": [],
        "taken_at": _TAKEN,
    }
    document.update(changes)
    return json.dumps(document).encode()


_MALFORMED: dict[str, bytes] = {
    "bad_json": b"{",
    "not_an_object": b"[]",
    "missing_key": json.dumps(
        {"artifacts": [], "format": "restore-point-files-v1", "retained": []}
    ).encode(),
    "extra_key": _document(more=1),
    "other_format": _document(format="restore-point-files-v2"),
    "bool_taken_at": _document(taken_at=True),
    "negative_taken_at": _document(taken_at=-1),
    "string_names": _document(artifacts=_A),
    "unsorted": _document(artifacts=[_B, _A]),
    "duplicate": _document(artifacts=[_A, _A]),
    "non_hex": _document(retained=["g" * 64]),
    "upper_case": _document(retained=["A" * 64]),
    # Nested past the interpreter's recursion limit.
    "nested_too_deep": b"[" * 100_000 + b"]" * 100_000,
}


@pytest.mark.parametrize("name", list(_MALFORMED), ids=list(_MALFORMED))
def test_a_malformed_list_keeps_every_file(root: Path, name: str) -> None:
    folder = _seed(root, "one_copy")
    _list_bytes(folder, 0, _MALFORMED[name])
    assert _kept(root) == (frozenset({"all"}),) * 2
    # The day counts from the copy's file.
    assert _deletes_at(root) == _TAKEN + _DAYS


def test_a_list_over_the_cap_keeps_every_file(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _seed(root, "one_copy")
    listed = _list(folder, 0, artifacts=(_A,))
    assert _kept(root) == (frozenset({_A}), frozenset())
    monkeypatch.setattr(
        regeneration_backup, "_MAXIMUM_LIST_BYTES", listed.stat().st_size - 1
    )
    assert _kept(root) == (frozenset({"all"}),) * 2


def test_a_list_not_owner_only_keeps_every_file(root: Path) -> None:
    folder = _seed(root, "one_copy")
    _list(folder, 0).chmod(0o644)
    assert _kept(root) == (frozenset({"all"}),) * 2


def test_a_symlinked_list_keeps_every_file(root: Path) -> None:
    folder = _seed(root, "one_copy")
    outside = _list(root, 0, artifacts=(_A,))
    (folder / "epoch-0.files").symlink_to(outside)
    assert _kept(root) == (frozenset({"all"}),) * 2


def test_the_lists_are_read_once_per_restore_point_state(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _seed(root, "one_copy")
    _list(folder, 0, artifacts=(_A,))
    real_read = regeneration_backup._read_list
    reads: list[str] = []

    def read(directory: int, name: str) -> Any:
        reads.append(name)
        return real_read(directory, name)

    monkeypatch.setattr(regeneration_backup, "_read_list", read)
    with _parent(root) as parent:
        first = kept_files(parent, None)
        assert isinstance(first, KeptFiles)
        assert kept_files(parent, first) is first
        assert reads == ["epoch-0.files"]
        _list(folder, 0, artifacts=(_B,))
        again = kept_files(parent, first)
    assert again is not None and again.names == (frozenset({_B}), frozenset())
    assert reads == ["epoch-0.files", "epoch-0.files"]


def test_a_folder_opened_to_others_keeps_every_file_after_its_lists_were_read(
    root: Path,
) -> None:
    folder = _seed(root, "copy_with_list")
    with _parent(root) as parent:
        first = kept_files(parent, None)
        assert first is not None and first.names == (frozenset(), frozenset())
        folder.chmod(0o755)
        again = kept_files(parent, first)
    assert again is not None and again.names is None


@pytest.fixture
def unbound(root: Path) -> Iterator[sqlite3.Connection]:
    """An open database with no private binding, as outside Linux."""
    connection = sqlite3.connect(root / "application.sqlite3")
    try:
        yield connection
    finally:
        connection.close()


def test_an_unbound_database_reads_the_lists_beside_it_once(
    root: Path, unbound: sqlite3.Connection
) -> None:
    folder = _seed(root, "one_copy")
    _list(folder, 0, artifacts=(_A,))
    kept = database_kept_files(unbound, None, None)
    assert kept is not None and kept.names == (frozenset({_A}), frozenset())
    assert database_kept_files(unbound, None, kept) is kept


def test_an_unbound_database_whose_folder_is_gone_keeps_every_file(
    root: Path, unbound: sqlite3.Connection
) -> None:
    root.rename(root.with_name("moved"))
    kept = database_kept_files(unbound, None, None)
    assert kept is not None and kept.names is None


def test_only_the_artifact_folder_beside_the_database_is_the_one_listed(
    root: Path, unbound: sqlite3.Connection
) -> None:
    """A link beside the database is not the folder a list was read from."""
    store = root / "artifacts"
    store.mkdir(mode=0o700)
    assert database_lists_artifacts(unbound, None, store)
    elsewhere = root.parent / "elsewhere"
    store.rename(elsewhere)
    store.symlink_to(elsewhere)
    assert not database_lists_artifacts(unbound, None, store)


def _deletes_at(root: Path) -> int | None:
    with _parent(root) as parent:
        return restore_point_deletes_at(parent)


@pytest.mark.parametrize(
    ("listed", "modified"),
    [(_TAKEN + 50, _TAKEN), (_TAKEN, _TAKEN + 50)],
    ids=["list_later", "file_later"],
)
def test_a_copy_was_taken_at_the_later_of_its_list_and_its_file(
    root: Path, listed: int, modified: int
) -> None:
    folder = _seed(root, "empty_folder")
    _copy(folder, 0, modified)
    _list(folder, 0, taken_at=listed)
    assert _deletes_at(root) == _TAKEN + 50 + _DAYS


def test_a_file_time_set_back_does_not_move_the_day_earlier(root: Path) -> None:
    folder = _seed(root, "empty_folder")
    _copy(folder, 0, 1_000)
    _list(folder, 0, taken_at=_TAKEN)
    assert _deletes_at(root) == _TAKEN + _DAYS


def test_a_file_time_rounds_up_to_the_second(root: Path) -> None:
    folder = _seed(root, "empty_folder")
    copy = _copy(folder, 0)
    os.utime(copy, ns=(_TAKEN * 10**9 + 1, _TAKEN * 10**9 + 1))
    assert _deletes_at(root) == _TAKEN + 1 + _DAYS


def test_the_day_counts_from_the_newest_copy(root: Path) -> None:
    folder = _seed(root, "empty_folder")
    _copy(folder, 0, _TAKEN + 900)
    _copy(folder, 1, _TAKEN)
    _list(folder, 1)
    assert _deletes_at(root) == _TAKEN + 900 + _DAYS


def test_a_copy_without_a_list_counts_from_its_file(root: Path) -> None:
    _seed(root, "one_copy")
    assert _deletes_at(root) == _TAKEN + _DAYS


@pytest.mark.parametrize(
    "case",
    ["absent", "empty_folder", "orphan_list", "foreign_entry", "wide_folder"],
    ids=["absent", "empty_folder", "orphan_list", "foreign_entry", "wide_folder"],
)
def test_no_copy_or_an_unsafe_folder_has_no_day(root: Path, case: str) -> None:
    folder = _seed(root, case)
    if case == "foreign_entry":
        _copy(folder, 0)
    assert _deletes_at(root) is None


def test_one_second_early_nothing_is_removed(root: Path) -> None:
    folder = _seed(root, "two_copies")
    _list(folder, 1)
    before = _state(root)
    with _parent(root) as parent:
        assert lapse_restore_point(parent, _TAKEN + _DAYS - 1, _nothing) is False
    assert _state(root) == before


def test_on_its_day_the_restore_point_is_deleted_in_order(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _seed(root, "two_copies")
    _list(folder, 0)
    _list(folder, 1)
    unlinked: list[str] = []
    real_unlink = os.unlink

    def unlink(name: Any, *, dir_fd: int | None = None) -> None:
        unlinked.append(str(name))
        real_unlink(name, dir_fd=dir_fd)

    monkeypatch.setattr(regeneration_backup.os, "unlink", unlink)
    with _parent(root) as parent:
        assert lapse_restore_point(parent, _TAKEN + _DAYS, _nothing) is True
    assert unlinked == [
        "epoch-0.files",
        "epoch-0.sqlite3",
        "epoch-1.files",
        "epoch-1.sqlite3",
    ]
    assert not folder.exists()


def test_none_kept_lapses_nothing(root: Path) -> None:
    with _parent(root) as parent:
        assert lapse_restore_point(parent, _TAKEN + _DAYS, _nothing) is False


def test_a_restore_point_that_changes_during_the_lapse_is_kept(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _seed(root, "one_copy")
    real_deletes_at = regeneration_backup.restore_point_deletes_at

    def deletes_at(parent: int) -> int | None:
        found = real_deletes_at(parent)
        _copy(folder, 1)
        return found

    monkeypatch.setattr(regeneration_backup, "restore_point_deletes_at", deletes_at)
    with _parent(root) as parent:
        with pytest.raises(RestorePointChanged):
            lapse_restore_point(parent, _TAKEN + _DAYS, _nothing)
    assert sorted(os.listdir(folder)) == ["epoch-0.sqlite3", "epoch-1.sqlite3"]


def test_a_sweep_of_another_artifact_store_keeps_every_file_while_held(
    tmp_path: Path,
) -> None:
    """A copy's list names the artifact store beside the database. A sweep of
    a store configured elsewhere keeps every file while the restore point is
    held, since no list says what that store held when the copy was taken;
    the store beside the database removes what its lists leave out (#2187)."""
    path = _regenerated(tmp_path)
    assert (path.parent / "regeneration-backup" / "epoch-0.files").exists()
    (path.parent / "artifacts").mkdir(mode=0o700, exist_ok=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    strays = []
    for folder in (path.parent / "artifacts", elsewhere):
        stray = folder / ("e" * 64)
        stray.write_bytes(b"added after the copy")
        stray.chmod(0o600)
        strays.append(stray)
    beside, other = strays

    def sweep(store: Path) -> None:
        repository = open_repository(path, create=False)
        try:
            CoverArtifactStore(store).recover_unreferenced(
                repository.artifact_reference_check(store)
            )
        finally:
            repository.close()

    sweep(elsewhere)
    assert other.exists()
    sweep(path.parent / "artifacts")
    assert not beside.exists()


# A list and file time from long before the copy arrived on this volume, as a
# restored or copied folder, or a take under a clock that was behind, has.
_LONG_AGO = 1_700_000_000


def _seconds(nanoseconds: int) -> int:
    return -(-nanoseconds // 1_000_000_000)


def _ctimes(top: Path) -> dict[str, int]:
    """The status-change time of everything under `top`, links unfollowed."""
    found = {".": top.lstat().st_ctime_ns}
    for directory, names, files in os.walk(top, followlinks=False):
        for name in names + files:
            path = Path(directory) / name
            found[str(path.relative_to(top))] = path.lstat().st_ctime_ns
    return found


def _tick(tmp_path: Path) -> int:
    """A status-change time on the kernel's own clock, later than every one
    made before the call."""
    time.sleep(0.05)
    marker = tmp_path / "marker"
    marker.write_bytes(b"")
    try:
        return marker.lstat().st_ctime_ns
    finally:
        marker.unlink()


def test_a_copy_with_old_times_keeps_30_days_from_its_arrival(root: Path) -> None:
    """A copy whose list and file time are long past counts its day from
    when it arrived on this volume, so the lapse deletes nothing on the day
    the recorded times give (#2769)."""
    folder = _seed(root, "empty_folder")
    copy = _copy(folder, 0, _LONG_AGO)
    _list(folder, 0, taken_at=_LONG_AGO)
    arrived = _seconds(copy.lstat().st_ctime_ns)
    assert arrived > _LONG_AGO + _DAYS
    assert _deletes_at(root) == arrived + _DAYS
    before = _state(root)
    with _parent(root) as parent:
        assert lapse_restore_point(parent, _LONG_AGO + _DAYS + 1, _nothing) is False
        assert lapse_restore_point(parent, arrived + _DAYS - 1, _nothing) is False
    assert _state(root) == before


def test_a_restamp_counts_the_day_from_now_and_keeps_the_revision(
    root: Path, tmp_path: Path
) -> None:
    folder = _seed(root, "empty_folder")
    copy = _copy(folder, 0, _LONG_AGO)
    listed = _list(folder, 0, taken_at=_LONG_AGO)
    with _parent(root) as parent:
        revision = restore_point_revision(parent)
    assert revision is not None
    before, first = _state(root), copy.lstat()
    since = _tick(tmp_path)
    with _parent(root) as parent:
        restamp_restore_point(parent)
        # The Settings delete still finds the restore point it read.
        assert restore_point_revision(parent) == revision
    after = copy.lstat()
    assert after.st_ctime_ns >= since > first.st_ctime_ns
    assert listed.lstat().st_ctime_ns >= since
    assert (after.st_mode, after.st_mtime_ns) == (first.st_mode, first.st_mtime_ns)
    assert _state(root) == before
    assert _deletes_at(root) == _seconds(after.st_ctime_ns) + _DAYS


def test_a_restamp_that_cannot_renew_a_copy_raises(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy the renewal could not renew raises, so the check that asked
    deletes nothing and renews again first; the newer copy is renewed all the
    same, so the day still moves (#2769)."""
    folder = _seed(root, "empty_folder")
    oldest = _copy(folder, 0, _LONG_AGO)
    newest = _copy(folder, 1, _LONG_AGO)
    since = _tick(tmp_path)
    changed = os.fchmod
    refusals = [PermissionError(errno.EPERM, "refused")]

    def refused_once(descriptor: int, mode: int) -> None:
        if refusals:
            raise refusals.pop()
        changed(descriptor, mode)

    monkeypatch.setattr(regeneration_backup.os, "fchmod", refused_once)
    with _parent(root) as parent, pytest.raises(PermissionError):
        restamp_restore_point(parent)
    assert oldest.lstat().st_ctime_ns < since <= newest.lstat().st_ctime_ns


def test_a_restamp_never_moves_the_day_earlier(root: Path, tmp_path: Path) -> None:
    """After the clock stepped back, a copy whose arrival is already later
    than now keeps it, so its day never comes sooner (#2769)."""
    folder = _seed(root, "empty_folder")
    copy = _copy(folder, 0, _LONG_AGO)
    listed = _list(folder, 0, taken_at=_LONG_AGO)
    before = _ctimes(tmp_path)
    earliest = min(copy.lstat().st_ctime, listed.lstat().st_ctime)
    time.sleep(0.05)
    with _parent(root) as parent:
        restamp_restore_point(parent, clock=lambda: earliest - 86_400)
    assert _ctimes(tmp_path) == before


@pytest.mark.parametrize(
    "case",
    [
        "absent",
        "empty_folder",
        "regular_file",
        "symlink",
        "wide_folder",
        "foreign_entry",
    ],
    ids=[
        "absent",
        "empty_folder",
        "regular_file",
        "symlink",
        "wide_folder",
        "foreign_entry",
    ],
)
def test_a_restamp_leaves_no_copy_or_an_unsafe_folder_as_it_is(
    root: Path, tmp_path: Path, case: str
) -> None:
    folder = _seed(root, case)
    if case in {"wide_folder", "foreign_entry"}:
        _copy(folder, 1)
    before = _ctimes(tmp_path)
    # Past the kernel's clock tick, so a renewal would show.
    time.sleep(0.05)
    with _parent(root) as parent:
        restamp_restore_point(parent)
    assert _ctimes(tmp_path) == before


@pytest.mark.parametrize("shape", ["root", "dependent"], ids=["root", "dependent"])
def test_the_repository_restamps_the_restore_point_and_the_set_aside_copies(
    tmp_path: Path, shape: str
) -> None:
    """The served lapse's restamp, through the state owner over a real store
    whose restore point the real command made (#2769)."""
    path = _regenerated(tmp_path)
    backup = path.parent / "regeneration-backup"
    set_aside = path.parent / "set-aside"
    set_aside.mkdir(mode=0o700)
    moved = set_aside / "catalogue-2020-01-01T000000Z"
    moved.mkdir(mode=0o700)
    database = _sha(path)
    with _repository(path, shape) as repository:
        revision = repository.restore_point_revision()
        assert revision is not None
        since = _tick(tmp_path)
        repository.restamp_kept_copies()
        assert repository.restore_point_revision() == revision
    for renewed in (backup / "epoch-0.sqlite3", backup / "epoch-0.files", moved):
        assert renewed.lstat().st_ctime_ns >= since, renewed.name
    assert _sha(path) == database


def test_a_failed_restore_point_restamp_still_renews_the_set_aside_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next start sees no step, so a set-aside copy must be renewed now
    even when the restore point cannot be; the failure still raises (#2769)."""
    path = _regenerated(tmp_path)
    moved = path.parent / "set-aside" / "catalogue-2020-01-01T000000Z"
    moved.parent.mkdir(mode=0o700)
    moved.mkdir(mode=0o700)
    opened = os.open

    def refused(name: Any, flags: int, *rest: Any, **options: Any) -> int:
        if name == "regeneration-backup":
            raise PermissionError(errno.EACCES, "refused")
        return opened(name, flags, *rest, **options)

    with _repository(path, "root") as repository:
        since = _tick(tmp_path)
        monkeypatch.setattr(regeneration_backup.os, "open", refused)
        with pytest.raises(PermissionError):
            repository.restamp_kept_copies()
        monkeypatch.undo()
    assert moved.lstat().st_ctime_ns >= since
