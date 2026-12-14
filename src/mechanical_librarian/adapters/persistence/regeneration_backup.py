"""`regenerate-derived`'s restore point: whether it is kept, and its delete
from Settings (ADR-0108, #2164).

The command keeps its verified copy in `regeneration-backup` beside the
database. While that folder holds anything, the copy and the artifact store
are a pair: the artifact sweep keeps every file and retained-cover removals
wait, for every caller. A leaf module, so the command, the sweep's reference
check, the removal queue and the Settings delete read one rule.

The delete removes the copies in place, the newest last, so that `backup_held`
stays True until the last copy is gone and an interrupted delete leaves the
newest copy whole, or nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from mechanical_librarian.adapters.persistence.binding import _LinuxDatabaseBinding
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.regenerate_derived import (
    Refusal,
    RegenerationRefusal,
    RestorePointChanged,
)

BACKUP_DIRECTORY = "regeneration-backup"
BACKUP_COPY = re.compile(r"epoch-(0|[1-9][0-9]*)\.sqlite3")
_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def backup_held(parent_descriptor: int) -> bool:
    """Whether the database's folder keeps a restore point: the folder holds
    an entry, or is anything this rule cannot read as an empty folder."""
    try:
        entry = os.stat(
            BACKUP_DIRECTORY, dir_fd=parent_descriptor, follow_symlinks=False
        )
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if not stat.S_ISDIR(entry.st_mode):
        return True
    try:
        directory = os.open(BACKUP_DIRECTORY, _FOLDER, dir_fd=parent_descriptor)
    except OSError:
        return True
    try:
        return bool(os.listdir(directory))
    except OSError:
        return True
    finally:
        os.close(directory)


def held_copies(directory: int) -> list[str]:
    """The names in the opened folder, oldest epoch first, each an
    `epoch-<n>.sqlite3` regular file the runtime user owns; anything else
    refuses as unsafe."""
    copies: list[tuple[int, str]] = []
    for name in os.listdir(directory):
        entry = os.stat(name, dir_fd=directory, follow_symlinks=False)
        copy = BACKUP_COPY.fullmatch(name)
        if (
            copy is None
            or not stat.S_ISREG(entry.st_mode)
            or entry.st_uid != os.geteuid()
        ):
            raise RegenerationRefusal(Refusal.BACKUP_UNSAFE)
        copies.append((int(copy[1]), name))
    return [name for _epoch, name in sorted(copies)]


def _revision(parent_descriptor: int) -> str:
    """An opaque digest of the entry and, when it opens as a folder, its
    children: it changes when anything in the restore point does."""
    facts: dict[str, object] = {}
    try:
        entry = os.stat(
            BACKUP_DIRECTORY, dir_fd=parent_descriptor, follow_symlinks=False
        )
        facts["entry"] = [
            entry.st_dev,
            entry.st_ino,
            entry.st_mode,
            entry.st_uid,
            entry.st_mtime_ns,
        ]
    except OSError as error:
        facts["entry"] = error.errno
    try:
        directory = os.open(BACKUP_DIRECTORY, _FOLDER, dir_fd=parent_descriptor)
    except OSError:
        pass
    else:
        try:
            children = []
            for name in sorted(os.listdir(directory)):
                child = os.stat(name, dir_fd=directory, follow_symlinks=False)
                children.append(
                    [
                        name,
                        child.st_mode,
                        child.st_ino,
                        child.st_size,
                        child.st_mtime_ns,
                    ]
                )
            facts["children"] = children
        except OSError as error:
            facts["children"] = error.errno
        finally:
            os.close(directory)
    canonical = json.dumps(facts, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def restore_point_revision(parent_descriptor: int) -> str | None:
    """None exactly when no restore point is kept; otherwise its revision."""
    if not backup_held(parent_descriptor):
        return None
    return _revision(parent_descriptor)


def delete_restore_point(
    parent_descriptor: int, expected: str, current: Callable[[], None]
) -> bool:
    """Delete the restore point read as `expected`: False when none is kept,
    True once its copies and folder are gone.

    A changed restore point, or one Mechanical Librarian did not make, is
    refused with nothing removed. The copies go in place, the newest last
    with a sync before it, so an interrupted delete leaves the newest copy
    whole, or an empty folder that is not held. A failure once removal began
    is a plain `MetadataReportError`, as some older copies may be gone.
    """
    if not backup_held(parent_descriptor):
        return False
    if _revision(parent_descriptor) != expected:
        raise RestorePointChanged()
    try:
        directory = os.open(BACKUP_DIRECTORY, _FOLDER, dir_fd=parent_descriptor)
    except OSError as error:
        raise RegenerationRefusal(Refusal.BACKUP_UNSAFE) from error
    try:
        information = os.fstat(directory)
        if (
            information.st_uid != os.geteuid()
            or stat.S_IMODE(information.st_mode) != 0o700
        ):
            raise RegenerationRefusal(Refusal.BACKUP_UNSAFE)
        copies = held_copies(directory)
        # The name still names the opened folder, and nothing in it changed
        # since the page read it: the last check before the first unlink.
        if (
            not _names(parent_descriptor, information)
            or _revision(parent_descriptor) != expected
        ):
            raise RestorePointChanged()
        current()
        try:
            if len(copies) > 1:
                for name in copies[:-1]:
                    os.unlink(name, dir_fd=directory)
                os.fsync(directory)
            if copies:
                os.unlink(copies[-1], dir_fd=directory)
                os.fsync(directory)
            if _names(parent_descriptor, information):
                os.rmdir(BACKUP_DIRECTORY, dir_fd=parent_descriptor)
                os.fsync(parent_descriptor)
        except OSError as error:
            raise MetadataReportError("restore point delete stopped") from error
    finally:
        os.close(directory)
    return True


def _names(parent_descriptor: int, opened: os.stat_result) -> bool:
    try:
        named = os.stat(
            BACKUP_DIRECTORY, dir_fd=parent_descriptor, follow_symlinks=False
        )
    except OSError:
        return False
    return (named.st_dev, named.st_ino) == (opened.st_dev, opened.st_ino)


@contextmanager
def database_parent(
    connection: sqlite3.Connection, binding: _LinuxDatabaseBinding | None
) -> Iterator[int | None]:
    """The open database's folder: its bound descriptor, or, with no private
    binding, the folder SQLite names for the main file (None for none)."""
    if binding is not None:
        yield binding.parent_descriptor
        return
    row = connection.execute("PRAGMA database_list").fetchone()
    if row is None or not row[2]:
        yield None
        return
    parent = os.open(Path(row[2]).parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield parent
    finally:
        os.close(parent)


def database_backup_held(
    connection: sqlite3.Connection, binding: _LinuxDatabaseBinding | None
) -> bool:
    """`backup_held` for the open database; an unreadable folder is held."""
    try:
        with database_parent(connection, binding) as parent:
            return parent is not None and backup_held(parent)
    except OSError:
        return True


__all__ = [
    "BACKUP_COPY",
    "BACKUP_DIRECTORY",
    "backup_held",
    "database_backup_held",
    "database_parent",
    "delete_restore_point",
    "held_copies",
    "restore_point_revision",
]
