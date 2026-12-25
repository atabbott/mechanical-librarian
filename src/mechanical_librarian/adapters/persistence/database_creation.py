"""Create the application database under a scratch name, and move it into
place once it is complete.

The scratch file sits beside the configured name and is moved to it only after
its schema is committed and its connection closed. So a file under the
configured name is never half made. The move is a hard link and then the
scratch name's removal, because a link, unlike a rename, never replaces a file
someone else put there. On Linux, making, moving and clearing all
hold the exclusive folder lock that every root open takes, so a scratch file
found under that lock was left by a start that stopped.
"""

from __future__ import annotations

import os
import re
import secrets
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from mechanical_librarian.adapters.persistence.binding import (
    DatabaseInUse,
    _connect_bound,
    _LinuxDirectoryChain,
    _reject_database_sidecars,
    _require_owner_only_database_parent,
)
from mechanical_librarian.adapters.persistence.schema import (
    _create_schema,
    _register_casefold,
)
from mechanical_librarian.application.metadata_report import MetadataReportError

if sys.platform.startswith("linux"):
    import fcntl
else:
    fcntl = None

_UNFINISHED = re.compile(
    r"\.metadata-report-creation-[0-9a-f]{32}\.sqlite(?:-journal)?"
)


@contextmanager
def _locked_folder(path: Path) -> Iterator[Path]:
    """The folder of `path`, held under the lock its root open takes. Off
    Linux a root open takes no lock, and neither does this."""
    if not sys.platform.startswith("linux"):
        yield path.absolute().parent
        return
    chain = _LinuxDirectoryChain.open(path.absolute().parent)
    try:
        parent = chain.parent_descriptor
        _require_owner_only_database_parent(os.fstat(parent))
        try:
            fcntl.flock(parent, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise DatabaseInUse("database private binding is unavailable") from error
        try:
            yield Path(f"/proc/self/fd/{parent}")
        finally:
            fcntl.flock(parent, fcntl.LOCK_UN)
    finally:
        chain.close()


def create_database(path: Path) -> None:
    """Make the absent database at `path`. If another start made it before
    this one held the lock, leave that one."""
    with _locked_folder(path) as folder:
        target = folder / path.name
        if os.path.lexists(target):
            return
        _reject_database_sidecars(target)
        if sys.platform.startswith("linux"):
            # Without the lock, a scratch file may be one a live process is
            # still making.
            clear_unfinished_databases(target)
        scratch = folder / f".metadata-report-creation-{secrets.token_hex(16)}.sqlite"
        descriptor = os.open(
            scratch,
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
        )
        try:
            connection = _connect_bound(scratch, descriptor)
            try:
                _register_casefold(connection)
                connection.execute("PRAGMA foreign_keys=ON")
                connection.execute("PRAGMA journal_mode=DELETE")
                # The bytes are on disk before the link gives them the name.
                connection.execute("PRAGMA synchronous=FULL")
                _create_schema(connection)
            finally:
                connection.close()
            # Another start cannot have made it under the lock; a person could.
            try:
                os.link(scratch, target)
            except FileExistsError as error:
                raise MetadataReportError(
                    "database pathname changed while opening"
                ) from error
            os.unlink(scratch)
        except BaseException:
            # Only scratch names: a database already linked into place stays.
            for name in (f"{scratch}-journal", scratch):
                with suppress(OSError):
                    os.unlink(name)
            raise
        finally:
            os.close(descriptor)
        # If this sync fails, so does this start. The database is complete,
        # and the next start opens it.
        parent = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)


def clear_unfinished_databases(database: Path) -> None:
    """Remove what a stopped creation of `database` left beside it. The caller
    holds the folder's lock. Only a file exactly as creation makes it, or a
    second name of `database` itself, is removed; any other stays, and first
    boot refuses it."""
    folder = database.parent
    try:
        made: os.stat_result | None = os.lstat(database)
    except FileNotFoundError:
        made = None
    for entry in os.listdir(folder):
        if _UNFINISHED.fullmatch(entry) is None:
            continue
        information = os.lstat(folder / entry)
        if (
            stat.S_ISREG(information.st_mode)
            and stat.S_IMODE(information.st_mode) == 0o600
            and information.st_uid == os.geteuid()
            and (
                information.st_nlink == 1
                or (made is not None and os.path.samestat(information, made))
            )
        ):
            os.unlink(folder / entry)
