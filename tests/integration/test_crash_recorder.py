"""The change recorder and its replay, which the crash consistency test rests on.

A small process commits to a SQLite database and makes, links, renames and
removes files under the recorder. Replayed whole, its trace must rebuild the
real directory; replayed to any moment, it must leave what a kill or a power
cut there leaves. `tests/slow/test_crash_consistency.py` does the same to the
real service.
"""

from __future__ import annotations

import contextlib
import copy
import os
import random
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from tests.support.crash_consistency import build_recorder
from tests.support.crash_volume import (
    Change,
    Kind,
    PowerCut,
    Volume,
    described,
    read_trace,
)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="LD_PRELOAD recorder")

_COMMITS = 4
_PROCESS = """
import os, sqlite3
from pathlib import Path
data = sqlite3.connect("store.sqlite", isolation_level=None)
data.execute("PRAGMA synchronous=EXTRA")
data.execute("CREATE TABLE kept(value)")
for number in range(4):
    data.execute("INSERT INTO kept VALUES(?)", (number,))
data.close()
os.mkdir("folder", 0o700)
Path("folder/new").write_bytes(b"first" * 2000)
with open("folder/new", "r+b") as file:
    file.write(b"other")
    file.truncate(6000)
    file.flush()
    os.fsync(file.fileno())
os.link("folder/new", "alias")
held = os.open("folder", os.O_RDONLY)
os.rename(f"/proc/self/fd/{held}/new", "folder/named")
Path(f"/proc/self/fd/{held}/held").write_bytes(b"held")
os.close(held)
os.unlink("alias")
os.chmod("folder/named", 0o600)
os.replace("folder/named", "gone")
os.unlink("gone")
os.rename("folder", "moved")
Path("moved/last").write_bytes(b"last")
"""


@pytest.fixture(scope="module")
def recorded(tmp_path_factory: pytest.TempPathFactory) -> tuple[Volume, list[Change]]:
    root = tmp_path_factory.mktemp("recorded")
    data = root / "data"
    data.mkdir()
    before = Volume(data)
    environment = {
        **os.environ,
        "LD_PRELOAD": str(build_recorder(root)),
        "CRASH_RECORDER_ROOT": str(data),
        "CRASH_RECORDER_TRACE": str(root / "trace"),
    }
    command = [sys.executable, "-c", _PROCESS]
    subprocess.run(command, cwd=data, env=environment, check=True, timeout=60)
    changes = read_trace(root / "trace")

    volume = copy.deepcopy(before)
    for change in changes:
        volume.apply(change)
    volume.write_killed(root / "replayed")
    assert described(root / "replayed") == described(data)
    return before, changes


def _rows(data: Path) -> int:
    if not (data / "store.sqlite").exists():
        return 0
    with contextlib.closing(sqlite3.connect(data / "store.sqlite")) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        if not connection.execute("SELECT 1 FROM sqlite_master").fetchone():
            return 0
        return int(connection.execute("SELECT COUNT(*) FROM kept").fetchone()[0])


def _commits(changes: list[Change], *, synced: bool) -> int:
    """How many rows the process had committed, and had synced, by the end."""

    ended = [
        number
        for number, change in enumerate(changes)
        if change.kind is Kind.UNLINK and change.first == "store.sqlite-journal"
    ]
    if synced:
        ended = [
            number
            for number in ended
            if any(later.kind is Kind.FSYNC for later in changes[number:])
        ]
    return max(0, len(ended) - 1)  # the first commit made the table


@pytest.mark.parametrize("crash", ["killed", *PowerCut])
def test_every_crash_leaves_a_whole_database_with_every_commit_so_far(
    recorded: tuple[Volume, list[Change]], tmp_path: Path, crash: str
) -> None:
    before, changes = recorded
    volume = copy.deepcopy(before)
    found = set()
    for moment in range(len(changes) + 1):
        if moment:
            volume.apply(changes[moment - 1])
        data = tmp_path / str(moment)
        so_far = changes[:moment]
        if crash == "killed":
            volume.write_killed(data)
            least = _commits(so_far, synced=False)
        else:
            volume.write_power_cut(data, PowerCut(crash), random.Random(moment))
            least = _commits(so_far, synced=True)
        rows = _rows(data)
        assert least <= rows <= _commits(so_far, synced=False)
        found.add(rows)
    assert found == set(range(_COMMITS + 1))


def _write(inode: int, offset: int, data: bytes) -> Change:
    return Change(Kind.WRITE, 0, inode, 0, offset, "", "", data)


def _named(kind: Kind, inode: int, first: str) -> Change:
    return Change(kind, 0, inode, 0o100600, 0, first, "", b"")


def test_a_power_cut_keeps_what_was_synced_and_loses_only_what_was_not(
    tmp_path: Path,
) -> None:
    (tmp_path / "data").mkdir()
    volume = Volume(tmp_path / "data")
    for change in (
        _named(Kind.CREATE, 1, "one"),
        _write(1, 0, b"synced"),
        _named(Kind.FSYNC, 1, "one"),
        _write(1, 6, b" later"),
        _named(Kind.CREATE, 2, "two"),
    ):
        volume.apply(change)

    volume.write_killed(tmp_path / "killed")
    volume.write_power_cut(tmp_path / "cut", PowerCut.ALL_LOST, random.Random(0))

    assert (tmp_path / "killed" / "one").read_bytes() == b"synced later"
    assert (tmp_path / "killed" / "two").exists()
    assert (tmp_path / "cut" / "one").read_bytes() == b"synced"
    assert not (tmp_path / "cut" / "two").exists()


def test_a_scattered_power_cut_writes_back_old_blocks_in_any_order(
    tmp_path: Path,
) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "one").write_bytes(b"a" * 4096 * 2)
    volume = Volume(tmp_path / "data")
    inode = (tmp_path / "data" / "one").stat().st_ino
    volume.apply(_write(inode, 0, b"b" * 4096))
    volume.apply(_write(inode, 4096, b"c" * 4096))

    found = set()
    for seed in range(40):
        target = tmp_path / str(seed)
        volume.write_power_cut(target, PowerCut.SCATTERED, random.Random(seed))
        content = (target / "one").read_bytes()
        found.add((content[:1], content[-1:]))

    assert found == {(b"a", b"a"), (b"b", b"a"), (b"a", b"c"), (b"b", b"c")}


@pytest.mark.parametrize("crash", list(PowerCut), ids=list(PowerCut))
def test_a_file_is_synced_only_by_its_own_sync(tmp_path: Path, crash: PowerCut) -> None:
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "held").write_bytes(b"old")
    held = (tmp_path / "data" / "held").stat().st_ino
    folder = (tmp_path / "data").stat().st_ino
    volume = Volume(tmp_path / "data")
    for change in (
        _write(held, 0, b"new"),
        _named(Kind.CREATE, 1, "temporary"),
        _write(1, 0, b"content"),
        Change(Kind.RENAME, 0, 1, 0, 0, "temporary", "named", b""),
        _named(Kind.FSYNC, folder, ""),
    ):
        volume.apply(change)

    found = set()
    for seed in range(40):
        target = tmp_path / str(seed)
        volume.write_power_cut(target, crash, random.Random(seed))
        assert not (target / "temporary").exists()
        found.add(((target / "held").read_bytes(), (target / "named").read_bytes()))

    assert (b"old", b"") in found
    if crash is not PowerCut.ALL_LOST:
        assert found == {(a, b) for a in (b"old", b"new") for b in (b"", b"content")}
