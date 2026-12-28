"""One bounded walk of a media mount that opens folders and no file (#1344).

Each folder is opened below its parent's descriptor without following a link,
as `local_media` opens one, and a file is only read with `lstat` there. No
error leaves here with a system message, which could hold a file's name.
"""

from __future__ import annotations

import errno
import os
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field, replace

from mechanical_librarian.application.file_census import (
    MountUnavailableError,
    WalkOutcome,
    WalkStop,
)
from mechanical_librarian.domain.file_census import (
    CensusFile,
    file_kind,
    skipped_name,
)

# A network mount answers one `lstat` in about a millisecond, so the entries
# fit the time.
MAX_ENTRIES = 1_000_000
MAX_SECONDS = 1_800
# Twenty for each of the 10,000 items the catalogue holds.
MAX_FOLDERS = 200_000
MAX_FOLDER_ENTRIES = 100_000
MAX_FILES = 250_000
# What the kept paths may hold together: 268 bytes each for that many files.
MAX_KEPT_PATH_BYTES = 64 * 1024 * 1024
# Bounds the descriptors held open, one a level.
MAX_DEPTH = 64
# Linux's own limit on a path; Audiobookshelf could not open a longer one.
MAX_PATH_BYTES = 4_096
_BATCH = 1_000
_INT64 = 2**63
_IGNORE = b".ignore"


class _Ended(Exception):
    """The walk ends here: at a limit, or None when it was stopped."""

    def __init__(self, reason: WalkStop | None) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(slots=True)
class _Walk:
    keep: Callable[[list[CensusFile]], None]
    stopped: Callable[[], bool]
    monotonic: Callable[[], float]
    began: float
    entries: int = 0
    folders: int = 0
    files: int = 0
    path_bytes: int = 0
    links: int = 0
    hidden_folders: int = 0
    unreadable_folders: int = 0
    skipped_by: WalkStop | None = None
    batch: list[CensusFile] = field(default_factory=list)

    def pause(self) -> None:
        if self.stopped():
            raise _Ended(None)
        if self.monotonic() - self.began > MAX_SECONDS:
            raise _Ended("time")

    def folder(self, descriptor: int, path: bytes) -> list[bytes]:
        """Keep one open folder's book files; returns the folders in it."""
        self.folders += 1
        if self.folders > MAX_FOLDERS:
            raise _Ended("folders")
        self.pause()
        folders: list[bytes] = []
        files: list[bytes] = []
        links = 0
        try:
            with os.scandir(descriptor) as found:
                for count, entry in enumerate(found, 1):
                    self.entry()
                    if count > MAX_FOLDER_ENTRIES:
                        self.skipped_by = self.skipped_by or "folder_entries"
                        return []
                    name = os.fsencode(entry.name)
                    if name == _IGNORE and path:
                        self.hidden_folders += 1
                        return []
                    if skipped_name(entry.name):
                        continue
                    if entry.is_symlink():
                        links += 1
                    elif entry.is_dir(follow_symlinks=False):
                        folders.append(name)
                    elif file_kind(entry.name) is not None:
                        files.append(name)
            for name in files:
                self.file(descriptor, path + name)
        except OSError:
            self.unreadable_folders += 1
        self.links += links
        return folders

    def entry(self) -> None:
        self.entries += 1
        if self.entries > MAX_ENTRIES:
            raise _Ended("entries")
        if self.entries % _BATCH == 0:
            self.pause()

    def file(self, descriptor: int, path: bytes) -> None:
        if len(path) > MAX_PATH_BYTES:
            self.skipped_by = self.skipped_by or "depth"
            return
        try:
            value = _lstat(descriptor, path.rpartition(b"/")[2])
        except FileNotFoundError:
            return
        if not stat.S_ISREG(value.st_mode):
            return
        self.path_bytes += len(path)
        if self.files == MAX_FILES or self.path_bytes > MAX_KEPT_PATH_BYTES:
            raise _Ended("files")
        self.files += 1
        self.batch.append(
            replace(_census_file(path, value), folder=os.fstat(descriptor).st_ino)
        )
        if len(self.batch) == _BATCH:
            self.flush()

    def flush(self) -> None:
        if self.batch:
            self.keep(self.batch)
            self.batch = []
        self.pause()

    def outcome(self, stopped_by: WalkStop | None) -> WalkOutcome:
        return WalkOutcome(
            "partial" if stopped_by or self.unreadable_folders else "complete",
            stopped_by,
            self.files,
            self.links,
            self.hidden_folders,
            self.unreadable_folders,
        )


def walk_mount(
    container_path: str,
    *,
    keep: Callable[[list[CensusFile]], None],
    stopped: Callable[[], bool],
    monotonic: Callable[[], float] = time.monotonic,
) -> WalkOutcome | None:
    """Hand `keep` every book file under the mount, a batch at a time.

    A name starting with a dot, one holding `@eaDir`, and a folder below the
    root that holds `.ignore` are left out, as Audiobookshelf leaves them out.
    A link is counted and never followed. A folder that cannot be opened, or is
    too deep or too full, is passed over; any other limit ends the walk.
    Returns None when `stopped` ended it.
    """
    walk = _Walk(keep, stopped, monotonic, monotonic())
    # The open folders from the root down, each with its path and the folders
    # in it still to walk.
    open_folders: list[tuple[int, bytes, Iterator[bytes]]] = []
    try:
        try:
            root = _open_folder(container_path)
        except OSError:
            return WalkOutcome("failed", "unreadable_root")
        open_folders.append((root, b"", iter(())))
        open_folders[0] = (root, b"", iter(walk.folder(root, b"")))
        if walk.unreadable_folders:
            return WalkOutcome("failed", "unreadable_root")
        while open_folders:
            descriptor, path, remaining = open_folders[-1]
            name = next(remaining, None)
            if name is None:
                open_folders.pop()
                os.close(descriptor)
                continue
            below = path + name + b"/"
            if len(open_folders) > MAX_DEPTH or len(below) > MAX_PATH_BYTES:
                walk.skipped_by = walk.skipped_by or "depth"
                continue
            try:
                child = _open_folder(name, descriptor)
            except FileNotFoundError:
                continue
            except OSError:
                walk.unreadable_folders += 1
                continue
            open_folders.append((child, below, iter(())))
            open_folders[-1] = (child, below, iter(walk.folder(child, below)))
        walk.flush()
        return walk.outcome(walk.skipped_by)
    except _Ended as end:
        if end.reason is None:
            return None
        reason = end.reason
    finally:
        for descriptor, *_ in open_folders:
            with suppress(OSError):
                os.close(descriptor)
    keep(walk.batch)
    return walk.outcome(reason)


def still_there(container_path: str, file: CensusFile) -> bool:
    """Whether the file is still where a walk saw it, unchanged. Raises
    `MountUnavailableError` when its folders cannot be read."""
    *folders, name = file.path.split(b"/")
    try:
        current = _open_folder(container_path)
    except OSError:
        raise MountUnavailableError from None
    try:
        for folder in folders:
            below = _open_folder(folder, current)
            os.close(current)
            current = below
        value = _lstat(current, name)
        return stat.S_ISREG(value.st_mode) and _census_file(file.path, value) == file
    except OSError as error:
        # Gone, or a folder on the way is now a link or a file.
        if error.errno in {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}:
            return False
        raise MountUnavailableError from None
    finally:
        os.close(current)


def _open_folder(name: str | bytes, parent: int | None = None) -> int:
    return os.open(
        name,
        os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
        dir_fd=parent,
    )


def _lstat(parent: int, name: bytes) -> os.stat_result:
    return os.stat(name, dir_fd=parent, follow_symlinks=False)


def _census_file(path: bytes, value: os.stat_result) -> CensusFile:
    return CensusFile(
        path,
        value.st_size,
        max(-_INT64, min(value.st_mtime_ns, _INT64 - 1)),
        value.st_dev,
        value.st_ino,
    )


__all__ = ["still_there", "walk_mount"]
