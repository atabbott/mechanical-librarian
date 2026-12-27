"""Every point a kill can stop the start's upgrade at (ADR-0108, #2149).

The start's upgrade runs once, in process, over the smallest store that needs
one: a fresh store less one plain index, beside one cover file. Before each
call that changes the volume from Python (create, link, rename, unlink,
mkdir, rmdir, fsync) and before each statement of its transaction, the volume
is copied as a kill at that instant leaves it: every file's bytes and the
hard links between them, with every page spilled so the rollback journal and
the half-written database are on disk. Each copy is then started the way the
container starts it.

`docs/operations/upgrades.md` says what each must show: "It takes the restore
point first, keeps every answer, write and prepared work"; "A run that is
interrupted rolls back; run it again"; the copy is "checked ... against" the
database, so a copy still kept is the store as it was before the run; and a
copy's list keeps "every file its list names". So after the next start the
store has every object of this build and every row it had, nothing is left
beside it but a restore point, a restore point that is left holds the store
as it was, and the cover file is still there.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import regeneration
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.adapters.persistence.regeneration_backup import (
    delete_restore_point,
    restore_point_revision,
)
from mechanical_librarian.application.regenerate_derived import upgrade_on_start
from tests.support.plain_indexes import row_digests, schema_objects

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux inode binding")

_COVER = "ab" * 32
_CALLS = ("fsync", "link", "mkdir", "rename", "rmdir", "unlink")
_RESTORE_POINT = {
    "regeneration-backup",
    "regeneration-backup/epoch-0.sqlite3",
    "regeneration-backup/epoch-0.files",
}


def _image(source: Path, target: Path) -> None:
    """The volume as a kill now leaves it: bytes, modes and hard links."""
    linked: dict[tuple[int, int], Path] = {}
    for directory, _folders, files in os.walk(source):
        there = target / os.path.relpath(directory, source)
        there.mkdir(mode=os.stat(directory).st_mode & 0o777)
        for name in files:
            here = Path(directory, name)
            information = here.lstat()
            first = linked.setdefault(
                (information.st_dev, information.st_ino), there / name
            )
            if first == there / name:
                shutil.copy2(here, first)
            else:
                os.link(first, there / name)


class _Images:
    """Copies `root` before each volume change and each traced statement."""

    def __init__(self, root: Path, images: Path) -> None:
        self.root, self.images = root, images
        self.points: list[str] = []
        self.failures: list[BaseException] = []
        self._copying = False
        self._last: object = None

    def _files(self) -> object:
        """Each entry's size and write time: an unchanged volume is the
        image already taken."""
        found: list[tuple[object, ...]] = []
        for directory, folders, files in os.walk(self.root):
            for name in sorted(folders + files):
                information = os.lstat(os.path.join(directory, name))
                found.append((directory, name, information.st_ino, information.st_size))
                found.append((information.st_mtime_ns, information.st_nlink))
        return found

    def take(self, point: str) -> None:
        if self._copying:
            return
        self._copying = True
        try:
            files = self._files()
            if files == self._last:
                return
            self._last = files
            _image(self.root, self.images / str(len(self.points)))
            self.points.append(point)
        except BaseException as error:  # a trace callback swallows it
            self.failures.append(error)
        finally:
            self._copying = False

    def before(self, name: str, call: Callable[..., Any]) -> Callable[..., Any]:
        def taken(*arguments: Any, **keywords: Any) -> Any:
            self.take(name)
            return call(*arguments, **keywords)

        return taken


def _no_configuration() -> None:
    raise FileNotFoundError


def _start(path: Path) -> object:
    store = SQLiteRegenerationStore(path, lambda: 1_800_000_000)
    return upgrade_on_start(
        store,
        configuration=_no_configuration,  # type: ignore[arg-type]
        grace_seconds=0,
    )


def _state(path: Path) -> tuple[object, ...]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return schema_objects(connection), row_digests(connection)
    finally:
        connection.close()


def _names(root: Path) -> set[str]:
    return {
        str(Path(directory, name).relative_to(root))
        for directory, folders, files in os.walk(root)
        for name in folders + files
    }


def test_a_start_after_a_kill_at_any_point_of_the_index_update_finishes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    path = root / "application.sqlite3"
    open_repository(path).close()
    current = _state(path)
    connection = sqlite3.connect(path)
    connection.executescript("DROP INDEX review_cases_report")
    connection.close()
    earlier = _state(path)
    (root / "artifacts").mkdir(mode=0o700)
    (root / "artifacts" / _COVER).write_bytes(b"cover")
    images = _Images(root, tmp_path / "images")
    images.images.mkdir(mode=0o700)
    update = regeneration._update_plain_indexes
    opened = os.open

    def spilled(connection: sqlite3.Connection, *arguments: Any) -> Any:
        # Spilling every page syncs the journal and writes the database
        # itself, so only the journal's rollback restores it.
        connection.execute("PRAGMA cache_size=1")
        connection.set_trace_callback(lambda _statement: images.take("statement"))
        return update(connection, *arguments)

    def creating(file: Any, flags: int, *arguments: Any, **keywords: Any) -> int:
        if flags & os.O_CREAT:
            images.take("create")
        return opened(file, flags, *arguments, **keywords)

    with monkeypatch.context() as patched:
        patched.setattr(regeneration, "_update_plain_indexes", spilled)
        patched.setattr(os, "open", creating)
        for name in _CALLS:
            patched.setattr(os, name, images.before(name, getattr(os, name)))
        assert _start(path) is None
    assert not images.failures
    assert _state(path) == (current[0], earlier[1])
    # The sweep saw the copy made, the transaction and the copy removed; an
    # image names the first call that found the volume changed.
    assert {"create", "link", "statement", "unlink"} <= set(images.points)
    assert len(images.points) >= 20

    for index, point in enumerate(images.points):
        killed = images.images / str(index)
        store = killed / "application.sqlite3"

        assert _start(store) is None, (index, point)
        open_repository(store, recover_stale_bindings=True).close()

        assert _state(store) == (current[0], earlier[1]), (index, point)
        left = _names(killed) - {
            "application.sqlite3",
            "artifacts",
            f"artifacts/{_COVER}",
        }
        assert left <= _RESTORE_POINT, (index, point, left)
        copy = killed / "regeneration-backup" / "epoch-0.sqlite3"
        if copy.exists():
            assert _state(copy) == earlier, (index, point)
        assert (killed / "artifacts" / _COVER).read_bytes() == b"cover"


def test_a_delete_stopped_at_any_step_leaves_the_newest_copy_whole_or_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "A delete that is interrupted leaves the newest copy whole, which
    Settings offers again, or nothing" (upgrades.md, The restore point): over
    an older copy with its list, a newer one with its list, the newest
    without one and a list without a copy, as interrupted runs leave them."""
    root = tmp_path / "data"
    folder = root / "regeneration-backup"
    folder.mkdir(mode=0o700, parents=True)
    for name in (
        "epoch-0.sqlite3",
        "epoch-0.files",
        "epoch-1.sqlite3",
        "epoch-1.files",
    ):
        (folder / name).write_bytes(name.encode())
    (folder / "epoch-2.sqlite3").write_bytes(b"the newest copy")
    (folder / "epoch-7.files").write_bytes(b"a list without a copy")
    for entry in folder.iterdir():
        entry.chmod(0o600)
    images = _Images(root, tmp_path / "images")
    images.images.mkdir(mode=0o700)
    parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        revision = restore_point_revision(parent)
        assert revision is not None
        with monkeypatch.context() as patched:
            for name in ("fsync", "rmdir", "unlink"):
                patched.setattr(os, name, images.before(name, getattr(os, name)))
            assert delete_restore_point(parent, revision, lambda: None)
    finally:
        os.close(parent)
    assert not images.failures
    # Before the first unlink, after each of the six, and after the rmdir.
    assert len(images.points) == 8
    assert not folder.exists()

    for index, point in enumerate(images.points):
        killed = images.images / str(index)
        parent = os.open(killed, os.O_RDONLY | os.O_DIRECTORY)
        try:
            revision = restore_point_revision(parent)
            kept = killed / "regeneration-backup"
            if revision is None:
                assert not kept.exists() or not list(kept.iterdir()), (index, point)
                continue
            newest = kept / "epoch-2.sqlite3"
            assert newest.read_bytes() == b"the newest copy", (index, point)
            # Settings offers the delete again, and it finishes.
            assert delete_restore_point(parent, revision, lambda: None)
            assert restore_point_revision(parent) is None
        finally:
            os.close(parent)
