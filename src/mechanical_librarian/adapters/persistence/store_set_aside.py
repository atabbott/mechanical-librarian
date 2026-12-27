"""Move a store of another build's schema aside before the server starts
(#2202, #2244, ADR-0108).

The container entry point runs this after the upgrade and before the server.
It holds the volume's lock and checks the catalogue, the provider-recovery,
session, provider-response, reviewer-answer, cover-download and mount-census
databases without changing them. A store is moved into `/data/set-aside/<store>-<time>/`,
with any journal or log beside it, only when it is the runtime user's own
regular file within its opener's mode rule, opens, passes SQLite's integrity
check and its own CHECK constraints, and its objects differ from this
build's. Anything else is left for the server's own open, which refuses as
before. A file with a rollback journal is checked on a private copy with the
journal applied, never on the live file; a cache with any file beside it is
left for its opener, which rolls a journal back, so the next start checks it
without copying up to its whole size.

A move goes through `.<store>-<time>.partial/`, so a start interrupted during
one finishes it before any store is checked or opened. Each start first syncs
the set-aside folder, each folder in it and each store's directory, so no
store opens while an earlier move may still be undone by a crash. Copies set
aside 30 or more days earlier are deleted, counting from the later of the
time in their name and when their folder arrived on this volume, its
status-change time, so a clock that was behind at the move never deletes a
copy early. After a clock step forward the start, before it deletes any,
and the server renew that time (`restamp_set_aside`), so each copy counts 30
days from the step.

Each start also removes what a stopped creation of the application database
left (`database_creation.py`), so first boot finds the volume as empty as it
was.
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
    cover_downloads,
    mount_census,
    provider_recovery,
    provider_responses,
    review_sessions,
    reviewer_answers,
)
from mechanical_librarian.adapters.persistence.binding import (
    _journal_applied_copy,
    _validate_delete_mode_header,
)
from mechanical_librarian.adapters.persistence.database_creation import (
    clear_unfinished_databases,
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
# In a partial folder while its files move: the device and inode of each file
# the move takes, so finishing it takes no other file from the store's
# directory. Removed before the partial folder is renamed.
_ORIGIN = ".origin"
# In a moved store's folder from just before its final rename until the move
# is confirmed and logged, so a start that confirms it later logs it once.
_UNLOGGED = ".unlogged"
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _writable_by_others(mode: int) -> bool:
    return bool(mode & 0o022)


def _readable_by_others(mode: int) -> bool:
    return bool(mode & 0o077)


def _not_owner_only(mode: int) -> bool:
    # A kept-answer store is moved only at the exact mode first-run setup
    # admits beside a set-aside folder, so a move never turns a volume setup
    # refuses into one it starts on.
    return stat.S_IMODE(mode) != 0o600


# (log and folder name, path under the volume, the modes it is left at, its
# schema check, the files that may sit beside it, whether it must carry a
# rollback-journal header).
_STORES: tuple[
    tuple[
        str,
        str,
        Callable[[int], bool],
        Callable[[sqlite3.Connection], bool],
        tuple[str, ...],
        bool,
    ],
    ...,
] = (
    (
        "catalogue",
        "catalogue.sqlite3",
        _writable_by_others,
        catalogue.other_schema,
        _SIDECARS,
        False,
    ),
    (
        "provider_recovery",
        "private/provider-recovery.sqlite",
        _writable_by_others,
        provider_recovery.other_schema,
        ("-journal",),
        False,
    ),
    (
        "review_sessions",
        "private/review-sessions.sqlite",
        _readable_by_others,
        review_sessions.other_schema,
        ("-journal",),
        True,
    ),
    (
        "provider_responses",
        "private/provider-responses.sqlite",
        _not_owner_only,
        provider_responses.other_schema,
        (),
        True,
    ),
    (
        "reviewer_answers",
        "private/reviewer-answers.sqlite",
        _not_owner_only,
        reviewer_answers.other_schema,
        (),
        True,
    ),
    (
        "cover_downloads",
        "private/cover-downloads.sqlite",
        _not_owner_only,
        cover_downloads.other_schema,
        (),
        True,
    ),
    (
        "mount_census",
        "private/mount-census.sqlite",
        _not_owner_only,
        mount_census.other_schema,
        (),
        True,
    ),
)
_NAMES = "|".join(name for name, *_ in _STORES)
_FOLDER = re.compile(rf"({_NAMES})-(\d{{4}}-\d\d-\d\dT\d{{6}}Z)")
_PARTIAL = re.compile(rf"\.({_NAMES})-(\d{{4}}-\d\d-\d\dT\d{{6}}Z)\.partial")
# The private copy the catalogue's own open checks a hot journal on, left
# behind only by a crash during that check.
_CHECK = re.compile(r"\.catalogue\.sqlite3-check-[0-9a-f]{16}")


class _Unconfirmed(OSError):
    """A move not known to be durable or complete: a rename could not be
    synced, or a partial folder holds files that cannot be accounted for."""


def set_aside_stores(
    data: Path,
    *,
    grace_seconds: float = 0,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    clock_stepped: Callable[[], bool] = lambda: False,
) -> Waiting | None:
    """Move each store of another schema aside; None to go on to the server.

    Taking the volume's lock is retried once a second for `grace_seconds`,
    as the upgrade does; `in_use` after that, with nothing moved. Once the
    lock is held, when `clock_stepped` says the clock stepped forward (False
    when it fails), each copy set aside earlier is renewed to count its 30
    days from now before old copies are deleted, and none is deleted when
    that renewal fails. A failed
    move is `set_aside_unfinished` while a partial folder holds a moved file
    or an earlier move could not be synced, so no store opens beside a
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
        stepped = False
        with contextlib.suppress(Exception):
            stepped = clock_stepped()
        renewed = True
        if stepped:
            try:
                restamp_set_aside(volume)
            except OSError:
                # Kept at this start; the server's first check tries again.
                renewed = False
        _set_aside(data, clock(), delete_old=renewed)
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
    """Remove each partial folder that holds no moved file, so nothing is
    half-moved and each store stays for its opener, unless one holds a moved
    file: the next start moves the rest. A folder that cannot be read counts
    as holding one."""
    held = False
    try:
        for entry in folder.iterdir():
            if _PARTIAL.fullmatch(entry.name) and _private(entry.lstat()):
                try:
                    if os.listdir(entry) == [_ORIGIN]:
                        (entry / _ORIGIN).unlink()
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


def _set_aside(data: Path, now: float, *, delete_old: bool = True) -> None:
    folder = data / SET_ASIDE
    try:
        information: os.stat_result | None = folder.lstat()
    except FileNotFoundError:
        information = None
    except OSError as error:
        raise _Unconfirmed(error.errno, error.strerror) from error
    if information is not None and _private(information):
        _confirm(data, folder)
    for entry in os.listdir(data):
        check = data / entry
        if _CHECK.fullmatch(entry) and _private(check.lstat()):
            shutil.rmtree(check)
    clear_unfinished_databases(data / "application.sqlite3")
    if information is not None:
        if not _private(information):
            # Not the folder this makes: nothing moves, and first boot and
            # each store's open refuse as before.
            return
        _tidy(data, folder, now, delete_old=delete_old)
    created = information is None
    stamp = time.strftime(_STAMP, time.gmtime(now))
    moved = False
    for name, path, left_at, other_schema, sidecars, header in _STORES:
        if _differs(data / path, folder, left_at, other_schema, sidecars, header):
            moved = _move(data / path, folder, name, stamp) or moved
    if created and not moved:
        # Made only for a journal's private copy: leave the volume as found.
        with contextlib.suppress(OSError):
            folder.rmdir()


def _confirm(data: Path, folder: Path) -> None:
    """Sync each store's directory, the set-aside folder and each folder in
    it, so a move whose last rename an earlier start could not sync is
    durable before any store opens. Any directory that cannot be listed,
    inspected, opened or synced is `_Unconfirmed`."""
    try:
        directories = [
            folder / entry
            for entry in sorted(os.listdir(folder))
            if _FOLDER.fullmatch(entry) or _PARTIAL.fullmatch(entry)
        ]
        for directory in (*directories, folder, data / "private", data):
            try:
                if not stat.S_ISDIR(directory.lstat().st_mode):
                    continue
            except FileNotFoundError:
                continue
            descriptor = os.open(directory, _DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    except OSError as error:
        raise _Unconfirmed(error.errno, error.strerror) from error
    for directory in directories:
        match = _FOLDER.fullmatch(directory.name)
        if (
            match
            and _private(directory.lstat())
            and os.path.lexists(directory / _UNLOGGED)
        ):
            _logged(directory, match[1])


def _tidy(data: Path, folder: Path, now: float, *, delete_old: bool) -> None:
    """Remove a leftover private copy, finish interrupted moves, then, with
    `delete_old`, delete copies set aside 30 or more days ago, by the time in
    their name or their folder's status-change time, whichever is later. A
    name it does not make is kept."""
    descriptor = os.open(folder, _DIRECTORY)
    try:
        for entry in sorted(os.listdir(descriptor)):
            information = os.stat(entry, dir_fd=descriptor, follow_symlinks=False)
            if not _private(information):
                if _PARTIAL.fullmatch(entry):
                    # An earlier move this start cannot finish: left as it is.
                    raise _Unconfirmed(errno.EACCES, "partial folder is not private")
                continue
            if entry == _PROBE:
                shutil.rmtree(entry, dir_fd=descriptor)
            elif match := _PARTIAL.fullmatch(entry):
                path = next(path for name, path, *_ in _STORES if name == match[1])
                _finish(data / path, folder, match[1], match[2])
            elif (
                delete_old
                and (match := _FOLDER.fullmatch(entry))
                and now - max(_taken(match[2]), information.st_ctime) >= _KEPT_SECONDS
            ):
                try:
                    shutil.rmtree(entry, dir_fd=descriptor)
                except OSError:
                    # Kept. What is left counts its 30 days again from the
                    # failed delete, which changed its folder.
                    continue
                emit_store_set_aside("set_aside_deleted", match[1])
    finally:
        os.close(descriptor)


def restamp_set_aside(
    parent_descriptor: int, *, clock: Callable[[], float] = time.time
) -> None:
    """Renew the status-change time of each copy's folder in the set-aside
    folder under the opened volume, so it counts 30 days from now: the
    start and the server call this after the clock stepped forward. Each
    folder is set to the mode it has, so nothing else changes. A folder whose
    status-change time is already now or later, as after the clock stepped back, is left as
    it is, so a renewal never shortens its wait. Only the private folders
    this module makes, the only ones a start deletes, are touched; an absent
    set-aside folder, or one this module does not make, is left as it is.
    Any other failure raises once every other folder is renewed, so the
    caller deletes nothing."""
    now = clock()
    try:
        information = os.stat(
            SET_ASIDE, dir_fd=parent_descriptor, follow_symlinks=False
        )
    except FileNotFoundError:
        return
    if not _private(information):
        return
    folder = os.open(SET_ASIDE, _DIRECTORY, dir_fd=parent_descriptor)
    try:
        if not _private(os.fstat(folder)):
            return
        failure: OSError | None = None
        for entry in os.listdir(folder):
            if _FOLDER.fullmatch(entry):
                try:
                    _restamp(folder, entry, now)
                except OSError as error:
                    failure = error
        if failure is not None:
            raise failure
    finally:
        os.close(folder)


def _restamp(folder: int, entry: str, now: float) -> None:
    try:
        information = os.stat(entry, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not _private(information):
        # Not a copy this module makes, so no start deletes it.
        return
    descriptor = os.open(entry, _DIRECTORY, dir_fd=folder)
    try:
        information = os.fstat(descriptor)
        if _private(information) and information.st_ctime < now:
            os.fchmod(descriptor, stat.S_IMODE(information.st_mode))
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
    left_at: Callable[[int], bool],
    other_schema: Callable[[sqlite3.Connection], bool],
    sidecars: tuple[str, ...],
    header: bool,
) -> bool:
    """Whether `main` is the runtime user's own healthy store of another
    schema. Any doubt, or a file beside it not in `sidecars`, leaves it for
    its opener."""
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
        or left_at(information.st_mode)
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
            suffix not in sidecars
            or not stat.S_ISREG(sidecar.st_mode)
            or sidecar.st_uid != os.geteuid()
        ):
            return False
        present.append(suffix)
    try:
        if "-journal" not in present and "-wal" not in present:
            # Without a log to read, an immutable open makes no -wal or -shm
            # file beside a store in write-ahead mode; the lock keeps writers
            # out.
            return _healthy_other(main, other_schema, header, "ro&immutable=1")
        # A read-only open cannot apply a hot journal, and one that reads a
        # write-ahead log writes its index beside the live file, so the check
        # reads a private copy of the file and its journal or log.
        folder.mkdir(mode=0o700, exist_ok=True)
        with _journal_applied_copy(main, folder / _PROBE) as copy:
            try:
                return _healthy_other(copy, other_schema, header, "rw")
            except sqlite3.Error as error:
                if getattr(error, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_FULL:
                    # Applying the journal to the copy filled the volume.
                    raise OSError(errno.ENOSPC, str(error)) from error
                raise
    except OSError as error:
        if error.errno == errno.ENOSPC:
            # A full volume, not a store to leave: the start waits.
            raise
        return False
    except (sqlite3.Error, MetadataReportError, UnicodeError):
        # UnicodeError: SQLite's complaint about a damaged schema quotes it,
        # and the quoted bytes need not be UTF-8.
        return False


def _healthy_other(
    path: Path,
    other_schema: Callable[[sqlite3.Connection], bool],
    header: bool,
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
        if header:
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
    through a partial folder, each step synced. False when the folder exists
    already: two starts in one second, left for the opener."""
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
        os.mkdir(partial, 0o700, dir_fd=target)
        os.fsync(target)
        source = os.open(main.parent, _DIRECTORY)
        inside = os.open(partial, _DIRECTORY, dir_fd=target)
        try:
            origin: list[str] = []
            for suffix in ("", *_SIDECARS):
                with contextlib.suppress(FileNotFoundError):
                    information = os.stat(
                        main.name + suffix, dir_fd=source, follow_symlinks=False
                    )
                    origin.append(
                        f"{suffix or '-'} {information.st_dev} {information.st_ino}\n"
                    )
            record = os.open(
                _ORIGIN,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=inside,
            )
            try:
                # The whole record is written before the first file moves.
                unwritten = memoryview("".join(origin).encode())
                while unwritten:
                    written = os.write(record, unwritten)
                    if not written:
                        raise OSError(errno.EIO, "origin record not written")
                    unwritten = unwritten[written:]
                os.fsync(record)
            finally:
                os.close(record)
            os.fsync(inside)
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
            os.unlink(_ORIGIN, dir_fd=inside)
            os.fsync(inside)
        finally:
            os.close(inside)
            os.close(source)
        _complete(folder, target, partial, final, name)
    finally:
        os.close(target)
    return True


def _finish(main: Path, folder: Path, name: str, stamp: str) -> None:
    """Finish a move a start was interrupted in. A partial folder that holds
    no moved file is removed, record and all, and the store is checked as at
    any start. Otherwise every file its record names must be in it already
    or still in the store's directory with the recorded device and inode; it
    takes only those, never a file made there since. A partial folder whose
    files cannot be accounted for, or whose final name is taken, is left as
    it is, and the start waits."""
    final = f"{name}-{stamp}"
    partial = f".{final}.partial"
    names = {main.name + suffix for suffix in ("", *_SIDECARS)}
    target = os.open(folder, _DIRECTORY)
    try:
        inside = os.open(partial, _DIRECTORY, dir_fd=target)
        try:
            entries = set(os.listdir(inside))
            moved = entries - {_ORIGIN, _UNLOGGED}
            if not moved:
                for marker in entries:
                    os.unlink(marker, dir_fd=inside)
                os.rmdir(partial, dir_fd=target)
                os.fsync(target)
                return
            origin = _origin(inside, main.name) if _ORIGIN in entries else None
            if (
                main.name not in moved
                or moved - names
                or (_ORIGIN in entries and (origin is None or moved - set(origin)))
                or os.path.lexists(folder / final)
            ):
                raise _Unconfirmed(errno.EEXIST, "partial folder not accounted for")
            remaining = {
                file: identity
                for file, identity in (origin or {}).items()
                if file not in moved
            }
            if remaining:
                source = os.open(main.parent, _DIRECTORY)
                try:
                    for file, identity in remaining.items():
                        try:
                            information = os.stat(
                                file, dir_fd=source, follow_symlinks=False
                            )
                        except FileNotFoundError:
                            information = None
                        if (
                            information is None
                            or (information.st_dev, information.st_ino) != identity
                        ):
                            raise _Unconfirmed(
                                errno.ENOENT, "a file the move took is missing"
                            )
                    for file in remaining:
                        os.rename(file, file, src_dir_fd=source, dst_dir_fd=inside)
                    os.fsync(inside)
                    os.fsync(source)
                finally:
                    os.close(source)
            if _ORIGIN in entries:
                os.unlink(_ORIGIN, dir_fd=inside)
                os.fsync(inside)
        finally:
            os.close(inside)
        _complete(folder, target, partial, final, name)
    finally:
        os.close(target)


def _origin(inside: int, main: str) -> dict[str, tuple[int, int]] | None:
    """The files a move takes, by name, from its partial folder's record;
    None for a record that cannot be read whole."""
    try:
        descriptor = os.open(
            _ORIGIN, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=inside
        )
        try:
            text = os.read(descriptor, 4096).decode()
        finally:
            os.close(descriptor)
        origin: dict[str, tuple[int, int]] = {}
        for line in text.splitlines():
            suffix, device, inode = line.split(" ")
            if suffix not in ("-", *_SIDECARS):
                return None
            origin[main if suffix == "-" else main + suffix] = (int(device), int(inode))
    except (OSError, ValueError):
        return None
    return origin if main in origin and text.endswith("\n") else None


def _complete(folder: Path, target: int, partial: str, final: str, name: str) -> None:
    """Mark a partial folder unlogged, rename it to its final name, sync
    it and log the move. A sync that fails leaves the mark for the start
    that confirms the move."""
    inside = os.open(partial, _DIRECTORY, dir_fd=target)
    try:
        os.close(
            os.open(
                _UNLOGGED,
                os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=inside,
            )
        )
        os.fsync(inside)
    finally:
        os.close(inside)
    os.rename(partial, final, src_dir_fd=target, dst_dir_fd=target)
    try:
        os.fsync(target)
    except OSError as error:
        raise _Unconfirmed(error.errno, error.strerror) from error
    _logged(folder / final, name)


def _logged(moved: Path, name: str) -> None:
    """Log a confirmed move, then remove its mark so no later start logs it
    again; a mark that cannot be removed is tried again at the next start."""
    emit_store_set_aside("store_set_aside", name)
    with contextlib.suppress(OSError):
        (moved / _UNLOGGED).unlink()
        descriptor = os.open(moved, _DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


__all__ = ["SET_ASIDE", "restamp_set_aside", "set_aside_stores"]
