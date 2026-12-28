"""Which files on a mount hold the same bytes, from their SHA-256 (#1344).

Only a file whose size another file on a mount shares is read. One stored file
reached by several paths (one device and inode) is read once: the other paths
are links to it, never copies of it. A file over 2 MiB is first sampled, its
first and last MiB hashed together, and read whole only while another file's
samples still match its own. A sample only rules a copy out: two files are
claimed to be one content only on two equal digests of their whole bytes.

Nothing here opens a file. Digests stay inside Mechanical Librarian: they are
compared, never shown.
"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final, Literal

from mechanical_librarian.domain.file_census import CensusFile

# The bytes hashed at each end of a file that is sampled.
END_SAMPLE: Final = 1_048_576
# A file of this size or less is read whole at once: sampling it saves little.
SAMPLED_ABOVE: Final = 2 * END_SAMPLE

HashPart = Literal["ends", "full"]
# Why a file is not read: it could not be read, changed, or was cut by the
# day's time after a late start, which a later day tries again (a cut file
# first); or its name is refused, or it needs more than a day's bytes or took a
# whole day's time alone, which wait until the file changes.
HashFailure = Literal[
    "unreadable", "changed", "cut", "name_refused", "too_large", "too_slow"
]
RETRIED: Final = frozenset({"unreadable", "changed", "cut"})
HashStop = Literal["done", "bytes", "time", "interrupted"]
# A stored file: its device and inode.
Storage = tuple[int, int]
# A name a stored file has: its folder's inode and its name in it, or its path.
Name = tuple[object, ...]


@dataclass(frozen=True, slots=True)
class TiedFile:
    """A file of a mount whose size another shares, and what is held of its
    bytes as the walk saw it."""

    mount: str
    file: CensusFile
    ends: str | None = None
    digest: str | None = None
    failure: HashFailure | None = None
    # An earlier day's time cut its read, so this day reads it first.
    cut: bool = False


@dataclass(frozen=True, slots=True)
class StoredFile:
    """A walked file whose size another shares, with the digest of its whole
    bytes when one is held."""

    mount: str
    path: bytes
    size: int
    device: int
    inode: int
    digest: str | None = None
    mtime_ns: int = 0
    folder: int | None = None

    @property
    def storage(self) -> Storage:
        return (self.device, self.inode)

    @property
    def name(self) -> Name:
        """The one name on disk this path reaches, whatever mount it is under."""
        if self.folder is None:
            return (self.mount, self.path)
        return (self.device, self.folder, self.path.rpartition(b"/")[2])


@dataclass(frozen=True, slots=True)
class Content:
    """What one path holds: a key that two paths share only when their bytes
    are proven equal, and the stored file it is."""

    key: str
    storage: Storage
    # The size that was hashed.
    size: int = 0
    name: Name = ()


def bytes_to_read(part: HashPart, size: int) -> int:
    return 2 * END_SAMPLE if part == "ends" else size


def next_reads(files: Sequence[TiedFile]) -> tuple[tuple[TiedFile, HashPart], ...]:
    """The reads that come next for the files of one size.

    Each stored file is read through one of its paths, one not refused
    before. Samples are taken of every stored file before any is read whole,
    and only stored files that still share their samples with another are. A
    read an earlier day cut comes before both, so no other takes its time.
    Nothing is read while fewer than two stored files can be.
    """
    held: dict[Storage, list[TiedFile]] = defaultdict(list)
    for tied in sorted(files, key=lambda tied: not tied.cut):
        if tied.file.size > 0:
            held[(tied.file.device, tied.file.inode)].append(tied)
    readable: list[TiedFile] = []
    for paths in held.values():
        usable = [tied for tied in paths if tied.failure is None]
        if not usable:
            continue
        # The path read before, when there is one.
        readable.append(
            next(
                (tied for tied in usable if tied.digest is not None),
                next((tied for tied in usable if tied.ends is not None), usable[0]),
            )
        )
    if len(readable) < 2:
        return ()
    if readable[0].file.size > SAMPLED_ABOVE:
        sampled = [
            tied for tied in readable if tied.ends is None and tied.digest is None
        ]
        by_ends: dict[str | None, list[TiedFile]] = defaultdict(list)
        for tied in readable:
            by_ends[tied.ends].append(tied)
        readable = [
            tied
            for ends, alike in by_ends.items()
            if ends is not None and len(alike) > 1
            for tied in alike
        ]
        if sampled:
            cut = [tied for tied in readable if tied.cut and tied.digest is None]
            return (
                *((tied, "full") for tied in cut),
                *((tied, "ends") for tied in sampled),
            )
    return tuple((tied, "full") for tied in readable if tied.digest is None)


def contents(files: Iterable[StoredFile]) -> dict[tuple[str, bytes], Content]:
    """What each path holds, by mount and path.

    A stored file's paths share its digest while the walks saw it alike: two
    mounts walked before and after a change saw two contents. One without a
    digest is known to hold the same bytes only as its other paths, so it gets
    a key of its own when it has two paths and none when it has one.
    """
    stored: dict[tuple[Storage, int, int], list[StoredFile]] = defaultdict(list)
    for file in files:
        stored[file.storage, file.size, file.mtime_ns].append(file)
    found: dict[tuple[str, bytes], Content] = {}
    for (storage, size, mtime_ns), paths in stored.items():
        digests = {file.digest for file in paths if file.digest}
        for file in paths:
            if digest := file.digest or (min(digests) if len(digests) == 1 else None):
                key = f"sha256:{digest}"
            elif not digests and len(paths) > 1:
                key = f"stored:{storage[0]}:{storage[1]}:{size}:{mtime_ns}"
            else:
                continue
            found[(file.mount, file.path)] = Content(key, storage, size, file.name)
    return found


def set_key(keys: Iterable[str]) -> str:
    """One key for several files taken together in any order, as an
    audiobook's tracks are: equal only for equal counts of each content."""
    return "set:" + hashlib.sha256("\n".join(sorted(keys)).encode("utf-8")).hexdigest()


__all__ = [
    "END_SAMPLE",
    "SAMPLED_ABOVE",
    "Content",
    "HashFailure",
    "HashPart",
    "HashStop",
    "Name",
    "RETRIED",
    "Storage",
    "StoredFile",
    "TiedFile",
    "bytes_to_read",
    "contents",
    "next_reads",
    "set_key",
]
