"""Rebuild the data directory a killed process or a power cut leaves behind.

`crash_recorder.c` records every change the real service makes to its data
directory, in order. A `Volume` holds the directory as it stood when the
recording started and applies the records one by one, so any moment of the run
can be written out again as a directory:

- `killed`: the process died after the last record. The kernel still holds
  everything it wrote, so every change so far is there.
- `power_cut`: the host stopped too. A file's content lasts up to that file's
  own last sync, and names, modes and removals up to the last sync of anything,
  in the order they were made. This is what ext4 promises with its default
  ordered journal. Later changes may be there or not, each file apart from the
  others, and the caller's random source chooses among those outcomes.
"""

from __future__ import annotations

import enum
import hashlib
import os
import random
import stat
import struct
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

BLOCK = 4096
_HEADER = struct.Struct("=IIQQQIIQ")


class Kind(enum.IntEnum):
    """The change one record holds, numbered as in `crash_recorder.c`."""

    CREATE = 1
    WRITE = 2
    TRUNCATE = 3
    FSYNC = 4
    FDATASYNC = 5
    LINK = 6
    RENAME = 7
    UNLINK = 8
    MKDIR = 9
    RMDIR = 10
    CHMOD = 11


@dataclass(frozen=True, slots=True)
class Change:
    kind: Kind
    time: int
    inode: int
    mode: int
    offset: int
    first: str
    second: str
    data: bytes


def read_trace(path: Path) -> list[Change]:
    """Every record of a trace, in the order the changes happened."""

    raw = path.read_bytes()
    changes: list[Change] = []
    position = 0
    while position < len(raw):
        kind, mode, moment, inode, offset, first, second, length = _HEADER.unpack_from(
            raw, position
        )
        position += _HEADER.size
        names = raw[position : position + first + second]
        position += first + second
        data = raw[position : position + length]
        position += length
        if len(names) != first + second or len(data) != length:
            raise ValueError("the trace ends inside a record")
        changes.append(
            Change(
                Kind(kind),
                moment,
                inode,
                mode,
                offset,
                os.fsdecode(names[:first]),
                os.fsdecode(names[first:]),
                data,
            )
        )
    return changes


@dataclass(slots=True, eq=False)
class _Node:
    """One file or directory: its synced content and the writes made since."""

    directory: bool = False
    synced: bytearray = field(default_factory=bytearray)
    pending: list[tuple[int, Change]] = field(default_factory=list)

    def written(self) -> bytearray:
        content = bytearray(self.synced)
        for _number, change in self.pending:
            _write_change(content, change)
        return content


@dataclass(slots=True)
class _Names:
    """What every path names, and the mode of each file and directory."""

    nodes: dict[str, _Node] = field(default_factory=dict)
    modes: dict[_Node, int] = field(default_factory=dict)

    def copied(self) -> _Names:
        return _Names(dict(self.nodes), dict(self.modes))

    def apply(self, change: Change, node: _Node | None) -> None:
        kind = change.kind
        if kind in (Kind.CREATE, Kind.MKDIR, Kind.LINK):
            assert node is not None
            self.nodes[change.first] = node
        if kind in (Kind.CREATE, Kind.MKDIR, Kind.CHMOD):
            assert node is not None
            self.modes[node] = stat.S_IMODE(change.mode)
        elif kind in (Kind.UNLINK, Kind.RMDIR):
            del self.nodes[change.first]
        elif kind is Kind.RENAME:
            self._rename(change.first, change.second)

    def _rename(self, old: str, new: str) -> None:
        if self.nodes.get(new) is self.nodes[old]:
            return  # two names of one file: rename(2) does nothing
        moved = [
            path for path in self.nodes if path == old or path.startswith(old + "/")
        ]
        for path in moved:
            self.nodes[new + path.removeprefix(old)] = self.nodes.pop(path)


def _write_change(content: bytearray, change: Change) -> None:
    if change.kind is Kind.WRITE:
        _place(content, change.offset, change.data)
    elif change.offset <= len(content):
        del content[change.offset :]
    else:
        content.extend(bytes(change.offset - len(content)))


def _place(content: bytearray, offset: int, data: bytes) -> None:
    if len(content) < offset:
        content.extend(bytes(offset - len(content)))
    content[offset : offset + len(data)] = data


class PowerCut(enum.StrEnum):
    """Which of the unsynced changes a power cut lost."""

    ALL_LOST = "all_lost"  # everything that was not synced
    # Everything after a moment of its own for the names and for each file.
    PREFIX = "prefix"
    # As PREFIX, but the blocks a file already had are written back in any order.
    # What a file grew by still appears in order, as its size does.
    SCATTERED = "scattered"


class Volume:
    """One data directory, replayed change by change."""

    def __init__(self, root: Path) -> None:
        self._inodes: dict[int, _Node] = {}
        self._names = _Names()
        for path in [root, *sorted(root.rglob("*"))]:
            information = path.lstat()
            directory = stat.S_ISDIR(information.st_mode)
            if not directory and not stat.S_ISREG(information.st_mode):
                raise ValueError("only files and directories can be replayed")
            node = self._inodes.get(information.st_ino)
            if node is None:
                node = _Node(
                    directory,
                    bytearray() if directory else bytearray(path.read_bytes()),
                )
                self._inodes[information.st_ino] = node
            name = "" if path == root else str(path.relative_to(root))
            self._names.nodes[name] = node
            self._names.modes[node] = stat.S_IMODE(information.st_mode)
        # Names and modes as of the last sync of anything, and the changes since.
        self._synced = self._names.copied()
        self._unsynced: list[tuple[int, Change, _Node | None]] = []
        self.applied = 0
        self.synced_at = 0

    def apply(self, change: Change) -> None:
        """Make the next change of the recording."""

        self.applied += 1
        kind = change.kind
        if kind in (Kind.CREATE, Kind.MKDIR):
            self._inodes[change.inode] = _Node(kind is Kind.MKDIR)
        node = self._inodes[change.inode] if change.inode else None
        if kind in (Kind.WRITE, Kind.TRUNCATE):
            assert node is not None
            node.pending.append((self.applied, change))
        elif kind in (Kind.FSYNC, Kind.FDATASYNC):
            assert node is not None
            self._sync(node, kind)
        else:
            self._names.apply(change, node)
            self._unsynced.append((self.applied, change, node))

    def _sync(self, node: _Node, kind: Kind) -> None:
        content = node.written()
        same_size = len(content) == len(node.synced)
        node.synced = content
        node.pending.clear()
        if kind is Kind.FDATASYNC and same_size:
            return  # only the content was sent, so no names were made to last
        # One journal holds the changes to every directory in order, so a sync
        # of any file or directory makes all the earlier ones last.
        for _number, change, subject in self._unsynced:
            self._synced.apply(change, subject)
        self._unsynced.clear()
        self.synced_at = self.applied

    def write_killed(self, target: Path) -> None:
        """Write out the directory a killed process leaves."""

        _write_out(self._names, target, lambda node: node.written())

    def write_power_cut(
        self, target: Path, how: PowerCut, rng: random.Random
    ) -> list[tuple[int, Change]]:
        """Write out one directory a power cut can leave.

        Returns the numbered changes to names that it lost.
        """

        kept = self.synced_at
        if how is not PowerCut.ALL_LOST:
            kept = rng.randint(self.synced_at, self.applied)
        names = self._synced.copied()
        for number, change, node in self._unsynced:
            if number <= kept:
                names.apply(change, node)

        def content(node: _Node) -> bytearray:
            result = bytearray(node.synced)
            if how is PowerCut.ALL_LOST or not node.pending:
                return result
            held = len(result)
            until = rng.randint(node.pending[0][0] - 1, self.applied)
            for number, change in node.pending:
                if (
                    how is PowerCut.SCATTERED
                    and change.kind is Kind.WRITE
                    and change.offset + len(change.data) <= held
                ):
                    _place_some(result, change, rng)
                elif number <= until:
                    _write_change(result, change)
            return result

        _write_out(names, target, content)
        return [
            (number, change) for number, change, _ in self._unsynced if number > kept
        ]


def _place_some(content: bytearray, change: Change, rng: random.Random) -> None:
    """Keep a random choice of the blocks one unsynced write touches."""

    start, end = change.offset, change.offset + len(change.data)
    while start < end:
        stop = min(end, (start // BLOCK + 1) * BLOCK)
        if rng.random() < 0.5:
            kept = change.data[start - change.offset : stop - change.offset]
            _place(content, start, kept)
        start = stop


def _write_out(
    names: _Names, target: Path, content: Callable[[_Node], bytearray]
) -> None:
    """Write the named files and directories to `target`, links as links."""

    written: dict[_Node, Path] = {}
    for name in sorted(names.nodes):
        if name.endswith("-shm"):
            continue  # shared memory, which the next open rebuilds
        node = names.nodes[name]
        path = target / name if name else target
        if node.directory:
            path.mkdir(exist_ok=True)
        elif node in written:
            os.link(written[node], path)
            continue
        else:
            path.write_bytes(content(node))
            written[node] = path
        path.chmod(names.modes[node])


def described(root: Path) -> dict[str, tuple[int, str, str]]:
    """Every path under a directory: its mode, content digest and first name.

    Two directories with equal descriptions are the same to the service.
    """

    names: dict[int, str] = {}
    result: dict[str, tuple[int, str, str]] = {}
    for path in sorted(root.rglob("*")):
        if path.name.endswith("-shm"):
            continue
        name = str(path.relative_to(root))
        information = path.lstat()
        digest = ""
        if stat.S_ISREG(information.st_mode):
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        first = names.setdefault(information.st_ino, name)
        result[name] = (stat.S_IMODE(information.st_mode), digest, first)
    return result
