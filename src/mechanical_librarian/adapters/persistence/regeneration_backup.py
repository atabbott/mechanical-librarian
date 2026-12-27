"""`regenerate-derived`'s restore point: whether it is kept, its list of
cover files, its day and its delete (ADR-0108, #2164, #2187).

The command keeps its verified copy in `regeneration-backup` beside the
database, and beside it `epoch-<n>.files`, the cover files in the artifact
store and, of the retained-cover store, only the originals the copy can still
put back, when the copy was taken (#1418). While a copy is
kept, the copy and those stores are a pair: the artifact sweep keeps every
file a held copy's list names and retained-cover removals skip those
originals, for every caller; a copy without a readable list keeps every
file. A leaf module, so the command, the sweep's reference check, the
removal queue, the server's lapse and the Settings delete read one rule.

The delete removes each list before its copy and the copies in place, the
newest last, so that `backup_held` stays True until the last copy is gone and
an interrupted delete leaves the newest copy whole, or nothing. The server
deletes the restore point the same way 30 days after its newest copy was
taken, or arrived on this volume if later; after a clock step forward the
server renews each copy's arrival so it counts from the step.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from mechanical_librarian.adapters.persistence.binding import _LinuxDatabaseBinding
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.regenerate_derived import (
    Refusal,
    RegenerationRefusal,
    RestorePointChanged,
)

BACKUP_DIRECTORY = "regeneration-backup"
# The server deletes the restore point this many days after its newest copy
# was taken (#2187).
RESTORE_POINT_DAYS = 30
_BACKUP_COPY = re.compile(r"epoch-(0|[1-9][0-9]*)\.sqlite3")
_BACKUP_LIST = re.compile(r"epoch-(0|[1-9][0-9]*)\.files")
_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_LIST_FORMAT = "restore-point-files-v1"
_LIST_KEYS = frozenset({"artifacts", "format", "retained", "taken_at"})
# A list longer than this is unreadable, so its copy keeps every file.
_MAXIMUM_LIST_BYTES = 64 * 1024 * 1024
_DIGEST = re.compile(r"[0-9a-f]{64}")
_ARTIFACT = re.compile(r"([0-9a-f]{64})")
_RETAINED = re.compile(r"([0-9a-f]{64})\.retained")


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


def list_name(copy: str) -> str:
    """The name of the list beside the copy named `copy`."""
    return copy.removesuffix(".sqlite3") + ".files"


def _held(directory: int) -> tuple[list[str], set[str]]:
    """The copies in the opened folder, oldest epoch first, and its lists;
    each an `epoch-<n>.sqlite3` or `epoch-<n>.files` regular file the
    runtime user owns, and anything else refuses as unsafe."""
    copies: list[tuple[int, str]] = []
    lists: set[str] = set()
    for name in os.listdir(directory):
        entry = os.stat(name, dir_fd=directory, follow_symlinks=False)
        copy = _BACKUP_COPY.fullmatch(name)
        if (
            (copy is None and _BACKUP_LIST.fullmatch(name) is None)
            or not stat.S_ISREG(entry.st_mode)
            or entry.st_uid != os.geteuid()
        ):
            raise RegenerationRefusal(Refusal.BACKUP_UNSAFE)
        if copy is None:
            lists.add(name)
        else:
            copies.append((int(copy[1]), name))
    return [name for _epoch, name in sorted(copies)], lists


def held_copies(directory: int) -> list[str]:
    """The copies in the opened folder, oldest epoch first; the folder holds
    only copies and their lists, or it refuses as unsafe."""
    return _held(directory)[0]


@contextmanager
def _opened_folder(parent_descriptor: int) -> Iterator[int]:
    """`regeneration-backup`, opened without following a link, when it is a
    folder the command keeps: `0700` and the runtime user's."""
    directory = os.open(BACKUP_DIRECTORY, _FOLDER, dir_fd=parent_descriptor)
    try:
        information = os.fstat(directory)
        if (
            information.st_uid != os.geteuid()
            or stat.S_IMODE(information.st_mode) != 0o700
        ):
            raise RegenerationRefusal(Refusal.BACKUP_UNSAFE)
        yield directory
    finally:
        os.close(directory)


def _names_in(parent: int, *path: str, pattern: re.Pattern[str]) -> list[str]:
    """The first group of each regular file's name in the folder `path`
    under `parent` that `pattern` matches, sorted; an absent folder names
    nothing. No link is followed."""
    descriptors: list[int] = []
    try:
        folder = parent
        for name in path:
            try:
                folder = os.open(name, _FOLDER, dir_fd=folder)
            except FileNotFoundError:
                return []
            descriptors.append(folder)
        names = []
        for name in os.listdir(folder):
            match = pattern.fullmatch(name)
            if match is not None and stat.S_ISREG(
                os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode
            ):
                names.append(match[1])
        return sorted(names)
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def restore_point_list(
    parent_descriptor: int, taken_at: int, retained_in_use: frozenset[str]
) -> bytes:
    """The list a copy taken now keeps beside it: the cover files in the
    artifact store, as the sweep names them, and the originals in the
    retained-cover store that the copy can still put back. An original the
    copy has already released is left out: restoring the copy would only
    remove it again, and naming it would hold it through every later copy
    (#1418). An `OSError` means no list."""
    document = {
        "artifacts": _names_in(parent_descriptor, "artifacts", pattern=_ARTIFACT),
        "format": _LIST_FORMAT,
        "retained": [
            name
            for name in _names_in(
                parent_descriptor, "private", "retained-covers", pattern=_RETAINED
            )
            if name in retained_in_use
        ],
        "taken_at": taken_at,
    }
    return json.dumps(document, sort_keys=True, separators=(",", ":")).encode()


@dataclass(frozen=True)
class _FileList:
    taken_at: int
    artifacts: frozenset[str]
    retained: frozenset[str]


def _digests(value: object) -> frozenset[str] | None:
    """A list's sorted, unique, lowercase 64-hex names, or None."""
    if type(value) is not list or not all(
        type(name) is str and _DIGEST.fullmatch(name) is not None for name in value
    ):
        return None
    if value != sorted(set(value)):
        return None
    return frozenset(value)


def _read_list(directory: int, name: str) -> _FileList | None:
    """The list `name` in the opened folder, or None when it is absent, not
    an owner-only regular file of ours, too long or not a list."""
    try:
        descriptor = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except OSError:
        return None
    try:
        information = os.fstat(descriptor)
        if (
            not stat.S_ISREG(information.st_mode)
            or information.st_uid != os.geteuid()
            or stat.S_IMODE(information.st_mode) != 0o600
            or information.st_size > _MAXIMUM_LIST_BYTES
        ):
            return None
        chunks: list[bytes] = []
        size = 0
        while size <= _MAXIMUM_LIST_BYTES and (
            chunk := os.read(descriptor, 1024 * 1024)
        ):
            chunks.append(chunk)
            size += len(chunk)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if size > _MAXIMUM_LIST_BYTES:
        return None
    try:
        document = json.loads(b"".join(chunks))
    # A list nested past the recursion limit is malformed too.
    except (ValueError, RecursionError):
        return None
    if type(document) is not dict or set(document) != _LIST_KEYS:
        return None
    taken_at = document["taken_at"]
    artifacts = _digests(document["artifacts"])
    retained = _digests(document["retained"])
    if (
        document["format"] != _LIST_FORMAT
        or type(taken_at) is not int
        or taken_at < 0
        or artifacts is None
        or retained is None
    ):
        return None
    return _FileList(taken_at, artifacts, retained)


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


def restore_point_holds(parent_descriptor: int, epoch: int) -> bool:
    """Whether the restore point still holds the copy taken at `epoch`,
    `epoch-<epoch>.sqlite3` (#2195); False when nothing is kept, or the
    folder cannot be read as one the command keeps."""
    if not backup_held(parent_descriptor):
        return False
    try:
        with _opened_folder(parent_descriptor) as directory:
            return f"epoch-{epoch}.sqlite3" in held_copies(directory)
    except (OSError, RegenerationRefusal):
        return False


@dataclass(frozen=True)
class KeptFiles:
    """What a held restore point keeps from cleanup: the artifact names and
    retained-cover digests its copies' lists name, or None for every file.
    `key` is the folder's stat-only revision the value was read under."""

    key: str
    names: tuple[frozenset[str], frozenset[str]] | None

    def keeps_artifact(self, name: str) -> bool:
        return self.names is None or name in self.names[0]


def kept_files(parent_descriptor: int, cached: KeptFiles | None) -> KeptFiles | None:
    """None when no restore point is kept; otherwise the union of the held
    copies' lists, or every file when a copy has no readable list or the
    folder is unsafe or unreadable. An orphan list names nothing. `cached`
    is returned while the folder's revision is unchanged, so the lists are
    read once per restore point state, not per file."""
    if not backup_held(parent_descriptor):
        return None
    key = _revision(parent_descriptor)
    if cached is not None and cached.key == key:
        return cached
    names: tuple[frozenset[str], frozenset[str]] | None = None
    try:
        with _opened_folder(parent_descriptor) as directory:
            copies = held_copies(directory)
            lists = [_read_list(directory, list_name(copy)) for copy in copies]
            readable = [listed for listed in lists if listed is not None]
            if len(readable) == len(lists):
                names = (
                    frozenset().union(*(listed.artifacts for listed in readable)),
                    frozenset().union(*(listed.retained for listed in readable)),
                )
    except (OSError, RegenerationRefusal):
        names = None
    return KeptFiles(key, names)


def restore_point_deletes_at(parent_descriptor: int) -> int | None:
    """The second the server deletes the restore point: `RESTORE_POINT_DAYS`
    after its newest copy was taken. A copy was taken at the latest of the
    time its list records, its file's modification time and its file's
    status-change time, each rounded up. The status-change time is when the
    copy arrived on this volume, which no program can set back, so a clock
    that was behind at the take, or file times reset, never moves the day
    earlier than 30 days after the copy arrived. None when no copy is held,
    or the folder is unsafe or unreadable."""
    if not backup_held(parent_descriptor):
        return None
    taken: list[int] = []
    try:
        with _opened_folder(parent_descriptor) as directory:
            for copy in held_copies(directory):
                entry = os.stat(copy, dir_fd=directory, follow_symlinks=False)
                listed = _read_list(directory, list_name(copy))
                taken.append(
                    max(
                        -(-entry.st_mtime_ns // 1_000_000_000),
                        -(-entry.st_ctime_ns // 1_000_000_000),
                        0 if listed is None else listed.taken_at,
                    )
                )
    except (OSError, RegenerationRefusal):
        return None
    if not taken:
        return None
    return max(taken) + RESTORE_POINT_DAYS * 86_400


def restamp_restore_point(
    parent_descriptor: int, *, clock: Callable[[], float] = time.time
) -> None:
    """Renew the status-change time of each held copy and its list, so the
    day counts from now: after the clock stepped forward while serving, a
    copy taken under the clock that was behind keeps its 30 days. Each file
    is set to the mode it has, so its contents, mode and modification time,
    and so the restore point's revision, are unchanged. A file whose
    status-change time is already now or later, as after the clock stepped
    back, is left as it is, so a renewal never moves the day earlier. No
    folder, or an unsafe one, which the delete refuses too, is left as it
    is. Any other failure raises once every other file is renewed, so the
    caller deletes nothing."""
    now = clock()
    try:
        entry = os.stat(
            BACKUP_DIRECTORY, dir_fd=parent_descriptor, follow_symlinks=False
        )
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(entry.st_mode):
        return
    try:
        with _opened_folder(parent_descriptor) as directory:
            copies, lists = _held(directory)
            failure: OSError | None = None
            for name in (*copies, *sorted(lists)):
                try:
                    _restamp(directory, name, now)
                except OSError as error:
                    failure = error
            if failure is not None:
                raise failure
    except (FileNotFoundError, RegenerationRefusal):
        return


def _restamp(directory: int, name: str, now: float) -> None:
    try:
        descriptor = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except FileNotFoundError:
        return
    try:
        information = os.fstat(descriptor)
        if not stat.S_ISREG(information.st_mode) or information.st_uid != os.geteuid():
            raise RegenerationRefusal(Refusal.BACKUP_UNSAFE)
        if information.st_ctime < now:
            os.fchmod(descriptor, stat.S_IMODE(information.st_mode))
    finally:
        os.close(descriptor)


def lapse_restore_point(
    parent_descriptor: int, now: int, current: Callable[[], None]
) -> bool:
    """Delete the restore point once its day has come, with Settings' delete
    and its checks: False when none is kept or it is not due, True once
    deleted; raises what `delete_restore_point` raises."""
    revision = restore_point_revision(parent_descriptor)
    if revision is None:
        return False
    deletes_at = restore_point_deletes_at(parent_descriptor)
    if deletes_at is None or now < deletes_at:
        return False
    return delete_restore_point(parent_descriptor, revision, current)


def delete_restore_point(
    parent_descriptor: int, expected: str, current: Callable[[], None]
) -> bool:
    """Delete the restore point read as `expected`: False when none is kept,
    True once its copies and folder are gone.

    A changed restore point, or one Mechanical Librarian did not make, is
    refused with nothing removed. Orphan lists and the older copies go
    first, each list before its copy, then the newest list and the newest
    copy, each after a sync, so an interrupted delete leaves the newest copy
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
        copies, lists = _held(directory)
        # The name still names the opened folder, and nothing in it changed
        # since the page read it: the last check before the first unlink.
        if (
            not _names(parent_descriptor, information)
            or _revision(parent_descriptor) != expected
        ):
            raise RestorePointChanged()
        current()
        newest = copies[-1:]
        first = sorted(lists - {list_name(copy) for copy in copies})
        for copy in copies[:-1]:
            first += [name for name in (list_name(copy),) if name in lists] + [copy]
        last = [
            *(name for name in map(list_name, newest) if name in lists),
            *newest,
        ]
        try:
            if first:
                for name in first:
                    os.unlink(name, dir_fd=directory)
                os.fsync(directory)
            for name in last:
                os.unlink(name, dir_fd=directory)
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


def database_kept_files(
    connection: sqlite3.Connection,
    binding: _LinuxDatabaseBinding | None,
    cached: KeptFiles | None,
) -> KeptFiles | None:
    """`kept_files` for the open database; an unreadable folder keeps every
    file."""
    try:
        with database_parent(connection, binding) as parent:
            return None if parent is None else kept_files(parent, cached)
    except OSError:
        return KeptFiles("", None)


def database_lists_artifacts(
    connection: sqlite3.Connection,
    binding: _LinuxDatabaseBinding | None,
    store: Path,
) -> bool:
    """Whether `store` is the artifact store beside the open database, the
    only one a copy's list names. Any doubt is no, so a sweep of another
    store keeps every file while a restore point is held."""
    try:
        with database_parent(connection, binding) as parent:
            if parent is None:
                return False
            beside = os.stat("artifacts", dir_fd=parent, follow_symlinks=False)
        configured = os.stat(store)
    except OSError:
        return False
    return stat.S_ISDIR(beside.st_mode) and (beside.st_dev, beside.st_ino) == (
        configured.st_dev,
        configured.st_ino,
    )


__all__ = [
    "BACKUP_DIRECTORY",
    "RESTORE_POINT_DAYS",
    "KeptFiles",
    "backup_held",
    "database_kept_files",
    "database_lists_artifacts",
    "database_parent",
    "delete_restore_point",
    "held_copies",
    "kept_files",
    "lapse_restore_point",
    "list_name",
    "restamp_restore_point",
    "restore_point_deletes_at",
    "restore_point_holds",
    "restore_point_list",
    "restore_point_revision",
]
