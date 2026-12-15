"""Move a store of another build's schema aside before the server starts
(#2202, ADR-0108).

The container entry point runs this after the upgrade and before the server.
It holds the volume's lock and checks the catalogue, the provider-recovery
database and the session database without changing them. A store is moved
into `/data/set-aside/<store>-<time>/`, with any journal or log beside it,
only when it is the runtime user's own regular file within its opener's mode
rule, opens, passes SQLite's integrity check and its own CHECK constraints,
and its objects differ from this build's. Anything else is left for the server's own open, which refuses as
before. A file with a rollback journal is checked on a private copy with the
journal applied, never on the live file.

A move goes through `.<store>-<time>.partial/`, so a start interrupted during
one finishes it before any store is checked or opened. Copies set aside 30 or
more days earlier, by the time in their name, are deleted.
"""

from __future__ import annotations

import calendar
import contextlib
import errno
import fcntl
import os
import re
import shutil
import sqlite3
import stat
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import quote

from mechanical_librarian.adapters.persistence import (
    catalogue,
    provider_recovery,
    review_sessions,
)
from mechanical_librarian.adapters.persistence.binding import (
    _journal_applied_copy,
    _validate_delete_mode_header,
)
from mechanical_librarian.adapters.persistence.schema import (
    _check_constraint_violation,
)
from mechanical_librarian.application.failure_diagnostics import (
    emit_store_set_aside,
    emit_upgrade_waiting,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.regenerate_derived import Waiting

SET_ASIDE = "set-aside"
_PROBE = ".probe"
_KEPT_SECONDS = 30 * 86400
_STAMP = "%Y-%m-%dT%H%M%SZ"
_SIDECARS = ("-journal", "-wal", "-shm")
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

# (log and folder name, path under the volume, mode bits its opener refuses,
# its schema check, whether a write-ahead log may sit beside it). The session
# database alone must also carry a rollback-journal header.
_STORES: tuple[
    tuple[str, str, int, Callable[[sqlite3.Connection], bool], bool], ...
] = (
    ("catalogue", "catalogue.sqlite3", 0o022, catalogue.other_schema, True),
    (
        "provider_recovery",
        "private/provider-recovery.sqlite",
        0o022,
        provider_recovery.other_schema,
        False,
    ),
    (
        "review_sessions",
        "private/review-sessions.sqlite",
        0o077,
        review_sessions.other_schema,
        False,
    ),
)
_NAMES = "|".join(name for name, *_ in _STORES)
_FOLDER = re.compile(rf"({_NAMES})-(\d{{4}}-\d\d-\d\dT\d{{6}}Z)")
_PARTIAL = re.compile(rf"\.({_NAMES})-(\d{{4}}-\d\d-\d\dT\d{{6}}Z)\.partial")
# The private copy the catalogue's own open checks a hot journal on, left
# behind only by a crash during that check.
_CHECK = re.compile(r"\.catalogue\.sqlite3-check-[0-9a-f]{16}")


class _Unconfirmed(OSError):
    """A move whose last rename was made but could not be synced."""


def set_aside_stores(
    data: Path,
    *,
    grace_seconds: float = 0,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Waiting | None:
    """Move each store of another schema aside; None to go on to the server.

    Taking the volume's lock is retried once a second for `grace_seconds`,
    as the upgrade does; `in_use` after that, with nothing moved. A failed
    move is `set_aside_unfinished` while a partial folder holds a moved file
    or the last rename could not be synced, so no store opens beside a
    half-moved one; `no_space` on a full volume; and otherwise None, the
    store left for its opener. Each reason is logged as `upgrade_waiting`.
    """
    reason: Waiting | None = None
    deadline = monotonic() + grace_seconds
    volume = os.open(data, _DIRECTORY)
    try:
        while True:
            try:
                fcntl.flock(volume, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if monotonic() >= deadline:
                    raise
                sleep(1)
        _set_aside(data, clock())
    except BlockingIOError:
        reason = Waiting.IN_USE
    except _Unconfirmed:
        reason = Waiting.SET_ASIDE_UNFINISHED
    except OSError as error:
        reason = _after_failure(data / SET_ASIDE, error)
    finally:
        os.close(volume)
    if reason is not None:
        emit_upgrade_waiting(reason.value)
    return reason


def _after_failure(folder: Path, error: OSError) -> Waiting | None:
    """Remove each empty partial folder, so nothing is half-moved and each
    store stays for its opener, unless one holds a moved file: the next
    start moves the rest. A folder that cannot be read counts as holding one."""
    held = False
    try:
        for entry in folder.iterdir():
            if _PARTIAL.fullmatch(entry.name) and _private(entry.lstat()):
                try:
                    entry.rmdir()
                except OSError:
                    held = True
    except FileNotFoundError:
        pass
    except OSError:
        held = True
    if not held:
        with contextlib.suppress(OSError):
            folder.rmdir()
    if held:
        return Waiting.SET_ASIDE_UNFINISHED
    return Waiting.NO_SPACE if error.errno == errno.ENOSPC else None


def _private(information: os.stat_result) -> bool:
    return (
        stat.S_ISDIR(information.st_mode)
        and information.st_uid == os.geteuid()
        and stat.S_IMODE(information.st_mode) == 0o700
    )


def _set_aside(data: Path, now: float) -> None:
    for entry in os.listdir(data):
        check = data / entry
        if _CHECK.fullmatch(entry) and _private(check.lstat()):
            shutil.rmtree(check)
    folder = data / SET_ASIDE
    try:
        information: os.stat_result | None = folder.lstat()
    except FileNotFoundError:
        information = None
    if information is not None:
        if not _private(information):
            # Not the folder this makes: nothing moves, and first boot and
            # each store's open refuse as before.
            return
        _tidy(data, folder, now)
    created = information is None
    stamp = time.strftime(_STAMP, time.gmtime(now))
    moved = False
    for name, path, mask, other_schema, wal in _STORES:
        if _differs(data / path, folder, mask, other_schema, wal, name):
            moved = _move(data / path, folder, name, stamp) or moved
    if created and not moved:
        # Made only for a journal's private copy: leave the volume as found.
        with contextlib.suppress(OSError):
            folder.rmdir()


def _tidy(data: Path, folder: Path, now: float) -> None:
    """Remove a leftover private copy, finish interrupted moves, then delete
    copies set aside 30 or more days ago. A name it does not make is kept."""
    descriptor = os.open(folder, _DIRECTORY)
    try:
        for entry in sorted(os.listdir(descriptor)):
            information = os.stat(entry, dir_fd=descriptor, follow_symlinks=False)
            if not _private(information):
                continue
            if entry == _PROBE:
                shutil.rmtree(entry, dir_fd=descriptor)
            elif match := _PARTIAL.fullmatch(entry):
                path = next(path for name, path, *_ in _STORES if name == match[1])
                _move(data / path, folder, match[1], match[2])
            elif (match := _FOLDER.fullmatch(entry)) and now - _taken(
                match[2]
            ) >= _KEPT_SECONDS:
                try:
                    shutil.rmtree(entry, dir_fd=descriptor)
                except OSError:
                    # Kept, and tried again at the next start.
                    continue
                emit_store_set_aside("set_aside_deleted", match[1])
    finally:
        os.close(descriptor)


def _taken(stamp: str) -> float:
    """When a folder was set aside; never, for a date that is not one."""
    try:
        return calendar.timegm(time.strptime(stamp, _STAMP))
    except ValueError:
        return float("inf")


def _differs(
    main: Path,
    folder: Path,
    mask: int,
    other_schema: Callable[[sqlite3.Connection], bool],
    wal: bool,
    name: str,
) -> bool:
    """Whether `main` is the runtime user's own healthy store of another
    schema. Any doubt leaves it for its opener."""
    try:
        parent = main.parent.lstat()
        information = main.lstat()
    except OSError:
        return False
    if (
        not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != os.geteuid()
        or parent.st_mode & 0o077
        or not stat.S_ISREG(information.st_mode)
        or information.st_uid != os.geteuid()
        or information.st_mode & mask
    ):
        return False
    present: list[str] = []
    for suffix in _SIDECARS:
        try:
            sidecar = os.lstat(f"{main}{suffix}")
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if (
            (suffix != "-journal" and not wal)
            or not stat.S_ISREG(sidecar.st_mode)
            or sidecar.st_uid != os.geteuid()
        ):
            return False
        present.append(suffix)
    try:
        if "-journal" not in present:
            # Without a log to read, an immutable open makes no -wal or -shm
            # file beside a store in write-ahead mode; the lock keeps writers
            # out.
            mode = "ro" if "-wal" in present else "ro&immutable=1"
            return _healthy_other(main, other_schema, name, mode)
        # A read-only open cannot apply a hot journal, so the check reads a
        # private copy of the file and its journal with the journal applied.
        folder.mkdir(mode=0o700, exist_ok=True)
        with _journal_applied_copy(main, folder / _PROBE) as copy:
            return _healthy_other(copy, other_schema, name, "rw")
    except (OSError, sqlite3.Error, MetadataReportError):
        return False


def _healthy_other(
    path: Path,
    other_schema: Callable[[sqlite3.Connection], bool],
    name: str,
    mode: str,
) -> bool:
    connection = sqlite3.connect(
        f"file:{quote(str(path))}?mode={mode}",
        uri=True,
        timeout=0,
        isolation_level=None,
    )
    try:
        # The first read applies a copy's journal before its header is read.
        connection.execute("SELECT count(*) FROM sqlite_master").fetchone()
        if name == "review_sessions":
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                _validate_delete_mode_header(descriptor)
            finally:
                os.close(descriptor)
        objects = connection.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
        ).fetchall()
        # A read-only integrity check skips CHECK constraints (#1401), so the
        # file's own are evaluated; one that fails or cannot be read leaves
        # the store for its opener.
        return (
            other_schema(connection)
            and connection.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            and _check_constraint_violation(connection, objects) is None
        )
    finally:
        connection.close()


def _move(main: Path, folder: Path, name: str, stamp: str) -> bool:
    """Move `main` and any file beside it into `folder/<name>-<stamp>/`
    through a partial folder, each step synced. Moving what is left of an
    interrupted move finishes it. False when the folder exists already: two
    starts in one second, left for the opener."""
    final = f"{name}-{stamp}"
    folder.mkdir(mode=0o700, exist_ok=True)
    volume = os.open(folder.parent, _DIRECTORY)
    try:
        os.fsync(volume)
    finally:
        os.close(volume)
    target = os.open(folder, _DIRECTORY)
    try:
        if os.path.lexists(folder / final):
            return False
        partial = f".{final}.partial"
        with contextlib.suppress(FileExistsError):
            os.mkdir(partial, 0o700, dir_fd=target)
            os.fsync(target)
        source = os.open(main.parent, _DIRECTORY)
        inside = os.open(partial, _DIRECTORY, dir_fd=target)
        try:
            for suffix in ("", *_SIDECARS):
                with contextlib.suppress(FileNotFoundError):
                    os.rename(
                        main.name + suffix,
                        main.name + suffix,
                        src_dir_fd=source,
                        dst_dir_fd=inside,
                    )
            os.fsync(inside)
            os.fsync(source)
        finally:
            os.close(inside)
            os.close(source)
        os.rename(partial, final, src_dir_fd=target, dst_dir_fd=target)
        try:
            os.fsync(target)
        except OSError as error:
            raise _Unconfirmed(error.errno, error.strerror) from error
    finally:
        os.close(target)
    emit_store_set_aside("store_set_aside", name)
    return True


__all__ = ["SET_ASIDE", "set_aside_stores"]
