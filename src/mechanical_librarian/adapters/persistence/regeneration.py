"""The store side of `regenerate-derived` (ADR-0108, "The offline command").

Admission opens the database through the server's binding, so it refuses
while a server holds the volume, and passes a ledger-only validator to all
three validation points: crash recovery's copy, the read-only check after
binding and the bound connection. The derived partition may be another
build's, so nothing here reads a derived table. Canonical ledger content is
proved on a private scratch copy that holds the ledger beside this build's
empty derived partition, the state the next startup validates.

Admission's inspection and the report read ledger rows only. The
retained backup is a verified `VACUUM INTO` copy renamed into
`regeneration-backup`, then its list of the cover files that exist (#2187).
On a short volume, a held copy of the same epoch whose ledger matches the
database's, as an interrupted run leaves it, counts as free space and is
removed just before the new copy is taken. The
regeneration itself is one transaction, and so is the index update, which
recreates a derived table's plain indexes when they alone differ (#2149) and,
once saved, deletes its own copy and keeps the earlier ones.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, suppress
from pathlib import Path
from typing import NamedTuple, NoReturn, TypeVar
from urllib.parse import quote

from mechanical_librarian._version import __version__
from mechanical_librarian.adapters.persistence import ledger_migrations
from mechanical_librarian.adapters.persistence.activity_fact_file import build_digest
from mechanical_librarian.adapters.persistence.binding import (
    DatabaseInUse,
    _connect_bound,
    _LinuxDatabaseBinding,
    _validate_connection_binding,
)
from mechanical_librarian.adapters.persistence.crash_recovery import (
    _cleanup_scratch,
    recover_private_bindings,
)
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.field_effect_activity import (
    _OWNER_ACTION_FAILURES,
    FIELD_EFFECT_CONSENT_ENVELOPE_SCHEMA,
    consent_envelope_identity,
)
from mechanical_librarian.adapters.persistence.field_effects import (
    SQLiteFieldEffectRepository,
)
from mechanical_librarian.adapters.persistence.ledger_migrations import (
    LedgerObject,
    ledger_objects_at,
    migrate_ledger,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    open_existing_database,
    open_repository,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import (
    _UNCLOSED,
    ANSWER_OWNERS_SQL,
    EARLIER_ANSWER_OWNERS_SQL,
    close_resume_over_answer,
    every_answer_written_sql,
)
from mechanical_librarian.adapters.persistence.regeneration_backup import (
    BACKUP_DIRECTORY,
    backup_held,
    held_copies,
    list_name,
    restore_point_list,
)
from mechanical_librarian.adapters.persistence.retained_covers import (
    retained_covers_in_use,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _STOPPED_FOR_OWNER_SQL,
    _STOPPED_WRITE_COMPANION_CURRENT_SQL,
)
from mechanical_librarian.adapters.persistence.reviewer_access import (
    ReviewerAccessStore,
    ReviewerAccessStoreError,
)
from mechanical_librarian.adapters.persistence.schema import (
    DERIVED_VERSION,
    LEDGER_FORMAT_VERSION,
    BuildPartition,
    _check_constraint_violation,
    _expected_schema_objects,
    _missing_ledger_object,
    _plain_index,
    _plain_index_difference,
    _register_casefold,
    _validate_ledger_meta,
    _validate_schema,
    _validate_schema_contents,
    browse_fact_identity_is_current,
    build_partition,
)
from mechanical_librarian.application.metadata_report import (
    DerivedRegenerationRequired,
    LedgerAltered,
    LedgerMigrationRequired,
    MetadataReportError,
    PersistedStateRefusal,
)
from mechanical_librarian.application.regenerate_derived import (
    BlockingItem,
    Cause,
    Inspection,
    InsufficientSpace,
    Libraries,
    LibraryReport,
    Reason,
    Refusal,
    RegenerationRefusal,
    ResetPending,
    WorkField,
)
from mechanical_librarian.domain.field_effect import (
    SUPPORTED_DESTINATIONS,
    FieldEffectOperation,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyError,
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.owner_settings import OwnerSettingsDocument

_INCOMPATIBLE = "database is unavailable or incompatible"
_STOPPED = "regeneration could not continue"
_SCRATCH_COPY = "database.sqlite"
# The retained copy, then crash recovery's copies of the file and its
# journal and the rollback journal itself (ADR-0108 step 1). Admission's
# scratch copy of the ledger is deleted before the retained copy is made, so
# its own file size fits inside the same reserve, which is checked before it.
_RESERVE_FILE_SIZES = 4
# A work's field: connection, library, item and destination.
_Key = tuple[str, str, str, str]
# Every run's closures of writes never sent (ADR-0108 step 4).
_CLOSURE_KEYS = ("plans_released", "plans_retired")
# `--retire-pending`'s closures; zero without the flag.
_FLAG_KEYS = ("policy_transitions_settled", "resume_requests_closed")
_COUNT_KEYS = (
    # Answers an earlier build's `--retire-pending` retired. Since #2162 no
    # run retires one, so it is always 0; the key stays, as every audit row
    # holds the same keys.
    "answers_retired",
    "answers_unwritten",
    "answers_written",
    "authored_unwritten",
    "authorities_revoked",
    # Consents the run carried to this build's envelope, and destinations it
    # granted that this build adds (#2184). An audit row written before
    # ledger format 7 has neither key.
    "consents_added",
    "consents_carried",
    # Pointers an earlier build's run deleted or repointed. Since #2154 the
    # run keeps every owner cover pointer, so both are always 0.
    "cover_pointers_deleted",
    "cover_pointers_repointed",
    # Report list 4: the record's owner cover choices not yet written
    # (#2154). An audit row written before it has no such key.
    "covers_unwritten",
    "derived_objects_dropped",
    "derived_objects_recreated",
    # 1 when the run was a start's own rebuild of derived state the open
    # refused (#2462), so the next start does not rebuild it again. An audit
    # row written before it has no such key.
    "rebuilt_at_start",
    "stopped_for_owner",
    # Writes that may have reached Audiobookshelf, kept for their read-back
    # (#2200). An audit row written before it has no such key.
    "writes_kept_for_readback",
    *_CLOSURE_KEYS,
    *_FLAG_KEYS,
)


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _full(error: BaseException | None) -> bool:
    """A write met a full volume: the system's ENOSPC or EDQUOT, or SQLite's
    SQLITE_FULL, raised or behind the error that carries it."""
    while error is not None:
        if isinstance(error, OSError) and error.errno in {errno.ENOSPC, errno.EDQUOT}:
            return True
        if isinstance(error, sqlite3.Error) and hasattr(error, "sqlite_errorcode"):
            return error.sqlite_errorcode & 0xFF == sqlite3.SQLITE_FULL
        error = error.__cause__ or error.__context__
    return False


def _schema_cookie(connection: sqlite3.Connection) -> int:
    (cookie,) = connection.execute("PRAGMA schema_version").fetchone()
    return int(cookie)


def _saved(connection: sqlite3.Connection, began: int) -> bool:
    """The failed transaction's change is in the database: its schema
    cookie, read outside any transaction, is not the one it began with.
    False when the database cannot be read."""
    if connection.in_transaction:
        return False
    try:
        return _schema_cookie(connection) != began
    except sqlite3.Error:
        return False


def _space(parent: int, database: int) -> tuple[int, int]:
    """Bytes free on the volume and the reserve the run needs."""
    volume = os.fstatvfs(parent)
    size = os.fstat(database).st_size
    return volume.f_bavail * volume.f_frsize, _RESERVE_FILE_SIZES * size


def _no_space(parent: int, database: int) -> InsufficientSpace:
    return InsufficientSpace(*_space(parent, database), backup_held(parent))


def _denied(error: BaseException | None) -> bool:
    """The system refused this process a file: EACCES, EPERM or EROFS, or
    SQLite's own word for one, raised or behind the error that carries it."""
    while error is not None:
        if isinstance(error, OSError) and error.errno in {
            errno.EACCES,
            errno.EPERM,
            errno.EROFS,
        }:
            return True
        code = getattr(error, "sqlite_errorcode", None)
        if code is not None and code & 0xFF in {
            sqlite3.SQLITE_PERM,
            sqlite3.SQLITE_READONLY,
        }:
            return True
        error = error.__cause__ or error.__context__
    return False


def _private_database(database: Path) -> bool:
    """The database file is this user's with mode 0600, and the files a
    stopped process left beside it are this user's too, as crash recovery
    requires. True too where a file cannot be read or the database is none,
    which is not a matter of its owner or mode."""
    try:
        for left in (
            *database.parent.glob(f"{database.name}-*"),
            *database.parent.glob(".metadata-report-binding-*"),
        ):
            if left.lstat().st_uid != os.geteuid():
                return False
        information = database.lstat()
    except OSError:
        return True
    return not stat.S_ISREG(information.st_mode) or (
        information.st_uid == os.geteuid()
        and stat.S_IMODE(information.st_mode) == 0o600
    )


@contextmanager
def _named_failures(parent: int, database: int) -> Iterator[None]:
    """A system or SQLite error the run meets is the free-space refusal,
    measured now, when the volume is full, and otherwise a failure with
    nothing changed; neither reaches the owner as internal text."""
    try:
        yield
    except (RegenerationRefusal, InsufficientSpace, PersistedStateRefusal):
        raise
    except (OSError, sqlite3.Error, MetadataReportError) as error:
        if _full(error):
            raise _no_space(parent, database) from error
        if isinstance(error, MetadataReportError):
            raise
        raise MetadataReportError(_STOPPED) from error


def _prepare(connection: sqlite3.Connection) -> None:
    _register_casefold(connection)
    connection.create_function(
        "ml_cover_consideration_current", 2, lambda _document, _replay: 0
    )


# --- Admission -----------------------------------------------------------


def _ledger_format(connection: sqlite3.Connection) -> int:
    """The ledger format the admitted database's record names."""
    (version,) = connection.execute(
        "SELECT ledger_format_version FROM ledger_meta WHERE singleton=1"
    ).fetchone()
    return int(version)


def _ledger_objects(connection: sqlite3.Connection) -> tuple[LedgerObject, ...]:
    """The ledger objects of the format the admitted database is in."""
    return ledger_objects_at(
        _ledger_format(connection),
        LEDGER_FORMAT_VERSION,
        build_partition().ledger_objects,
    )


def _validate_ledger_structure(connection: sqlite3.Connection) -> None:
    """The ledger record, every ledger object of its format exactly, the
    whole file's integrity, each ledger table's foreign keys and CHECKs.

    Startup's own precedence applies; another build's derived partition, or
    an earlier ledger this build migrates, is what this command is for, so
    only that refusal is let through. An earlier ledger is checked against
    its own format's objects, which startup never compares.
    """
    try:
        _validate_ledger_meta(connection)
    except LedgerMigrationRequired:
        if _missing_ledger_object(connection, _ledger_objects(connection)):
            raise RegenerationRefusal(Refusal.LEDGER_ALTERED) from None
    except DerivedRegenerationRequired:
        pass
    except LedgerAltered:
        raise RegenerationRefusal(Refusal.LEDGER_ALTERED) from None
    except PersistedStateRefusal:
        raise
    except MetadataReportError as error:
        raise RegenerationRefusal(Refusal.LEDGER_ALTERED) from error
    if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
        raise RegenerationRefusal(Refusal.INTEGRITY)
    ledger = [(kind, name, sql) for kind, name, _, sql in _ledger_objects(connection)]
    for kind, name, _ in ledger:
        if (
            kind == "table"
            and connection.execute(
                f"PRAGMA foreign_key_check({_quoted(name)})"
            ).fetchone()
            is not None
        ):
            raise MetadataReportError(_INCOMPATIBLE)
    if table := _check_constraint_violation(connection, ledger):
        raise MetadataReportError(
            f"{_INCOMPATIBLE}: CHECK constraint failed in {table}"
        )


def _validate_ledger_read_only(path: Path, descriptor: int) -> None:
    """Validation points 1 and 2: the ledger's structure on a `mode=ro`
    connection, in one read transaction."""
    uri = f"file:{quote(str(path.absolute()), safe='/')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, isolation_level=None)
    try:
        _validate_connection_binding(connection, path, descriptor)
        _prepare(connection)
        connection.execute("BEGIN")
        _validate_ledger_structure(connection)
    except sqlite3.DatabaseError as error:
        # A file SQLite cannot read as a database fails the same check.
        raise RegenerationRefusal(Refusal.INTEGRITY) from error
    finally:
        try:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
        finally:
            connection.close()


@contextmanager
def _scratch(binding: _LinuxDatabaseBinding) -> Iterator[tuple[int, Path]]:
    """A 0700 directory in crash recovery's scratch namespace beside the
    database, holding one empty 0600 file; a kill leaves only what recovery
    already cleans. Yields the directory's descriptor and the file's path."""
    parent = binding.parent_descriptor
    name = f".metadata-report-recovery-{secrets.token_hex(16)}"
    os.mkdir(name, 0o700, dir_fd=parent)
    directory = os.open(
        name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
    )
    identity = os.fstat(directory)
    try:
        os.fchmod(directory, 0o700)
        created = os.open(
            _SCRATCH_COPY,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        try:
            os.fchmod(created, 0o600)
        finally:
            os.close(created)
        yield directory, Path(f"/proc/self/fd/{directory}/{_SCRATCH_COPY}")
    finally:
        os.close(directory)
        primary = sys.exception()
        try:
            _cleanup_scratch(
                parent,
                name,
                binding.require_current,
                (identity.st_dev, identity.st_ino),
            )
        except BaseException:
            if primary is None:
                raise


def _ledger_select(name: str, sql: str | None) -> str:
    rowid = sql is not None and not sql.rstrip().upper().endswith("WITHOUT ROWID")
    return f"SELECT * FROM {_quoted(name)}" + (" ORDER BY rowid" if rowid else "")


def _validate_ledger_content(
    connection: sqlite3.Connection, binding: _LinuxDatabaseBinding
) -> None:
    """Validation point 3, a dry run of the transaction's ledger half on a
    private copy: the ledger's objects at its own format, every ledger row
    copied before its triggers exist, then, with foreign keys enforced, the
    pending migrations and this build's derived objects and seed rows, and
    the open's content validation, offline, with its read of reviewer
    access. The copy is rolled back and removed; the database is never
    written."""
    version = _ledger_format(connection)
    build = build_partition()
    objects = ledger_objects_at(version, LEDGER_FORMAT_VERSION, build.ledger_objects)
    with _scratch(binding) as (_, path):
        scratch = sqlite3.connect(path, isolation_level=None)
        try:
            _prepare(scratch)
            scratch.execute("BEGIN")
            for kind, _, _, sql in objects:
                if kind != "trigger" and sql is not None:
                    scratch.execute(sql)
            for kind, name, _, sql in objects:
                if kind != "table":
                    continue
                rows = connection.execute(_ledger_select(name, sql))
                width = len(rows.description)
                scratch.executemany(
                    f"INSERT INTO {_quoted(name)} VALUES({','.join('?' * width)})",
                    rows,
                )
            for kind, _, _, sql in objects:
                if kind == "trigger" and sql is not None:
                    scratch.execute(sql)
            scratch.execute("COMMIT")
            scratch.execute("PRAGMA foreign_keys=ON")
            scratch.execute("BEGIN")
            migrate_ledger(scratch, version, LEDGER_FORMAT_VERSION)
            _recreate_derived(scratch, build)
            _validate_schema_contents(scratch, offline=True)
            # The open reads reviewer access after its content validation.
            try:
                ReviewerAccessStore(scratch).snapshot()
            except ReviewerAccessStoreError as error:
                raise MetadataReportError(_STOPPED) from error
            scratch.execute("ROLLBACK")
        finally:
            scratch.close()


class SQLiteRegenerationStore:
    """Admit the application database for one regeneration.

    A pending reset's digest is keyed with a secret this store makes and
    never shows (#2156): the container's start keeps one store, so the page
    and the attempt after it compare within one process, and the digest the
    page shows names no fingerprint of the ledger's rows."""

    def __init__(self, database: Path, clock: Callable[[], int]) -> None:
        self._database = database
        self._clock = clock
        self._reset_key = secrets.token_bytes(32)

    def open_refuses(self) -> bool:
        """Whether the server's open refuses the database for its content
        (#2462): an absent, held or unreadable database, or a refusal the
        command's own admission shares, is not that."""
        try:
            if not self._database.exists():
                return False
            repository = open_repository(
                self._database, create=False, recover_stale_bindings=True
            )
        except (PersistedStateRefusal, DatabaseInUse, OSError):
            return False
        except MetadataReportError:
            return True
        repository.close()
        return False

    def admit(
        self, *, refused: bool = False, checking: Callable[[], None] = lambda: None
    ) -> SQLiteRegenerationSession:
        """`_admit`, with a failure whose cause is the database's owner, mode
        or read-only folder named `no_access`: a restored backup would meet
        the same (#2285)."""
        try:
            return self._admit(refused=refused, checking=checking)
        except (RegenerationRefusal, InsufficientSpace, PersistedStateRefusal):
            raise
        except (MetadataReportError, OSError) as error:
            if _denied(error) or not _private_database(self._database):
                raise RegenerationRefusal(Refusal.NO_ACCESS) from error
            raise

    def _admit(
        self, *, refused: bool, checking: Callable[[], None]
    ) -> SQLiteRegenerationSession:
        """With `refused`, the server's open refused this build's database:
        admission checks it as for a run that regenerates, and the run's
        audit row says it was the start's own rebuild (#2462); one this build
        already rebuilt is admitted unchecked, for `rebuilt_at_start` to tell.
        `checking` is
        called once admission knows a run is needed, before the reserve and
        the dry run, its long and memory-hungry part (#2574)."""
        path = self._database
        if not os.path.lexists(path):
            raise RegenerationRefusal(Refusal.NO_DATABASE)
        if not sys.platform.startswith("linux"):
            raise MetadataReportError("database private binding is unavailable")
        started_at = self._clock()
        descriptor, _ = open_existing_database(path)
        try:
            binding = _LinuxDatabaseBinding.create(
                path,
                descriptor,
                recover_stale=lambda parent, database, current: (
                    recover_private_bindings(
                        parent, database, path.name, _validate_ledger_read_only, current
                    )
                ),
            )
        except DatabaseInUse as error:
            os.close(descriptor)
            raise RegenerationRefusal(Refusal.IN_USE) from error
        except BaseException as error:
            # Crash recovery restores and copies here, so it can meet a full
            # volume; the binding's folder is not held yet.
            try:
                if _full(error):
                    parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        raise _no_space(parent, descriptor) from error
                    finally:
                        os.close(parent)
                if isinstance(error, sqlite3.Error):
                    raise MetadataReportError(_STOPPED) from error
                raise
            finally:
                os.close(descriptor)
        connection: sqlite3.Connection | None = None
        try:
            with _named_failures(binding.parent_descriptor, binding.descriptor):
                connection, held = self._admitted(
                    binding, refused=refused, checking=checking
                )
            # Admission is never lent to a dependent: no schema attestation.
            session = SQLiteRegenerationSession(
                connection,
                binding,
                self._clock,
                started_at,
                held,
                self._reset_key,
                refused=refused,
            )
        except BaseException:
            if connection is not None:
                connection.close()
            binding.close()
            raise
        return session

    @staticmethod
    def _admitted(
        binding: _LinuxDatabaseBinding,
        *,
        refused: bool,
        checking: Callable[[], None],
    ) -> tuple[sqlite3.Connection, _HeldCopy | None]:
        """Validation points 2 and 3 over the bound database; the connection
        they admit, ready for the run, and the held restore point the
        free-space gate counted as free, if it needed to."""
        _validate_ledger_read_only(binding.alias_path, binding.descriptor)
        binding.require_current()
        connection = _connect_bound(
            binding.alias_path, binding.descriptor, binding.require_current
        )
        try:
            _prepare(connection)
            binding.require_current()
            for pragma in (
                "PRAGMA foreign_keys=ON",
                "PRAGMA journal_mode=DELETE",
                "PRAGMA synchronous=EXTRA",
                "PRAGMA busy_timeout=5000",
                # The run reads every table several times: 64 MiB of pages,
                # where SQLite's own 2 read most of them from the file again.
                # It is this connection's alone and goes with it (#2853).
                "PRAGMA cache_size=-65536",
            ):
                connection.execute(pragma)
            held = None
            # A database of this build has nothing to regenerate: the run
            # writes nothing, so it needs neither the reserve nor the copy.
            # One the open refused is regenerated, so it needs both, unless
            # this build's own rebuild left it: the start only waits (#2679).
            if (refused and not _rebuilt_at_start(connection)) or not _up_to_date(
                connection
            ):
                checking()
                # The scratch copy is the run's first write: the free-space
                # refusal comes before it, never a full volume met while copying.
                free, needed = _space(binding.parent_descriptor, binding.descriptor)
                if free < needed:
                    # Only a short volume pays for reading the held copy.
                    held = _replaced_copy(connection, binding.parent_descriptor)
                    if held is None or free + held.size < needed:
                        raise InsufficientSpace(
                            free, needed, backup_held(binding.parent_descriptor)
                        )
                _validate_ledger_content(connection, binding)
        except BaseException:
            connection.close()
            raise
        return connection, held


# --- A held restore point the run replaces ---------------------------------


class _HeldCopy(NamedTuple):
    """The held restore point as admission checked it: its name and its
    device, inode, size and modification time."""

    name: str
    identity: tuple[int, int, int, int]

    @property
    def size(self) -> int:
        return self.identity[2]


def _identity(information: os.stat_result) -> tuple[int, int, int, int]:
    return (
        information.st_dev,
        information.st_ino,
        information.st_size,
        information.st_mtime_ns,
    )


def _retained_name(connection: sqlite3.Connection) -> str:
    """The name `back_up` gives the copy of the database as it stands."""
    (epoch,) = connection.execute(
        "SELECT derived_epoch FROM ledger_meta WHERE singleton=1"
    ).fetchone()
    return f"epoch-{epoch}.sqlite3"


def _open_held(directory: int, name: str) -> int | None:
    """`name` in the restore point folder, opened read-only without following
    a link or waiting on a pipe, when it is a regular file of ours."""
    try:
        held = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except OSError:
        return None
    try:
        information = os.fstat(held)
    except OSError:
        information = None
    if (
        information is None
        or not stat.S_ISREG(information.st_mode)
        or information.st_uid != os.geteuid()
    ):
        os.close(held)
        return None
    return held


def _open_held_in_folder(parent: int, name: str) -> int | None:
    """`_open_held` in `regeneration-backup`, read without creating it, when
    the folder is one `_backup_directory` keeps: `0700` and ours."""
    try:
        directory = os.open(
            BACKUP_DIRECTORY,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=parent,
        )
    except OSError:
        return None
    try:
        folder = os.fstat(directory)
        if folder.st_uid != os.geteuid() or stat.S_IMODE(folder.st_mode) != 0o700:
            return None
        return _open_held(directory, name)
    finally:
        os.close(directory)


def _ledger_digests(
    connection: sqlite3.Connection, objects: tuple[LedgerObject, ...]
) -> list[str]:
    return [
        _table_digest(connection, name, sql)
        for kind, name, _, sql in objects
        if kind == "table"
    ]


def _replaced_copy(connection: sqlite3.Connection, parent: int) -> _HeldCopy | None:
    """The held restore point this run replaces, which the free-space gate
    counts as free: the copy `back_up` would write over, of the database's
    current epoch, whose every ledger table holds exactly the database's
    rows, so the run that took it changed nothing. A copy that cannot be
    read, or lacks a ledger table, is not one. Reads the whole copy."""
    name = _retained_name(connection)
    held = _open_held_in_folder(parent, name)
    if held is None:
        return None
    try:
        identity = _identity(os.fstat(held))
        uri = f"file:/proc/self/fd/{held}?mode=ro"
        copy = sqlite3.connect(uri, uri=True, isolation_level=None)
        try:
            _prepare(copy)
            copy.execute("BEGIN")
            objects = _ledger_objects(connection)
            same = _ledger_digests(copy, objects) == _ledger_digests(
                connection, objects
            )
        finally:
            copy.close()
        if not same or _identity(os.fstat(held)) != identity:
            return None
    except (OSError, sqlite3.Error):
        return None
    finally:
        os.close(held)
    return _HeldCopy(name, identity)


_Result = TypeVar("_Result")


def _up_to_date(connection: sqlite3.Connection) -> bool:
    """No migration is pending, as the ledger is this build's format; it
    names this build's derived partition; the file holds exactly this
    build's objects; and its browse facts were folded under this build's
    Unicode version and rule list."""
    row = connection.execute(
        "SELECT ledger_format_version,derived_version,derived_schema_digest "
        "FROM ledger_meta"
    ).fetchone()
    objects = connection.execute(
        "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
    ).fetchall()
    return (
        row
        == (
            LEDGER_FORMAT_VERSION,
            DERIVED_VERSION,
            build_partition().derived_schema_digest,
        )
        and objects == _expected_schema_objects()
        and browse_fact_identity_is_current(connection) is True
    )


def _build_version() -> str:
    """This build as its audit rows name it: the version, which every build
    from `main` shares, and the digest of the build's own code (#2679)."""
    return f"{__version__}+{build_digest().hex()}"


def _rebuilt_at_start(connection: sqlite3.Connection) -> bool:
    row = connection.execute(
        "SELECT regeneration.build_version,json_extract("
        "regeneration.counts_document,'$.rebuilt_at_start') "
        "FROM derived_regenerations regeneration JOIN ledger_meta meta "
        "ON regeneration.derived_epoch_after=meta.derived_epoch"
    ).fetchone()
    return bool(row == (_build_version(), 1))


def _indexes_only(connection: sqlite3.Connection) -> bool:
    """`_up_to_date` but for plain indexes on derived tables: the ledger is
    this build's format and names this build's derived partition, its browse
    facts are current, and only plain derived indexes differ (#2149)."""
    row = connection.execute(
        "SELECT ledger_format_version,derived_version,derived_schema_digest "
        "FROM ledger_meta"
    ).fetchone()
    return (
        row
        == (
            LEDGER_FORMAT_VERSION,
            DERIVED_VERSION,
            build_partition().derived_schema_digest,
        )
        and browse_fact_identity_is_current(connection) is True
        and bool(_plain_index_difference(connection))
    )


# --- The report (ledger rows only) ------------------------------------------

# A plan that sent a write at some point. Retried after it, as `retryable`,
# `claimed` again, or `stale` while its connection is down, the earlier
# outcome is still unknown, so every run keeps it for its read-back (#2200).
_SENT_ONCE = (
    "EXISTS (SELECT 1 FROM field_effect_events applying WHERE "
    "applying.plan_id=plan.plan_id AND applying.kind='applying')"
)
_RETRIED = (
    "(plan.state IN ('claimed','retryable') OR (plan.state='stale' "
    "AND json_extract(plan.document,'$.failure')='connection'))"
)
# A plan every run closes: waiting to be sent and never sent.
_RETIRABLE_PLAN = (
    "(plan.state='planned' OR (" + _RETRIED + " AND NOT " + _SENT_ONCE + "))"
)
_RETIRABLE_SQL = (
    "SELECT plan.document FROM field_effects plan WHERE "
    + _RETIRABLE_PLAN
    + " ORDER BY plan.rowid"
)
# A retry or connection wait after a send, which every run moves to its
# read-back before any authority is revoked (ADR-0108 step 4, #2200).
_KEEP_SQL = (
    "SELECT plan.document FROM field_effects plan WHERE "
    + _RETRIED
    + " AND "
    + _SENT_ONCE
    + " ORDER BY plan.rowid"
)
# A plan that may have reached Audiobookshelf: the server reads each back
# from Audiobookshelf when it starts, and none stops a run (#2200).
_READBACK_SQL = (
    "SELECT plan.connection_name,plan.library_name "
    "FROM field_effects plan WHERE plan.state IN ('applying','reconciling') "
    "OR (" + _RETRIED + " AND " + _SENT_ONCE + ")"
)
# An open Resume request is one with no completion or supersession whose
# latest event is not its failure: a failed request is not open (ADR-0108).
_OPEN_RESUME_SQL = (
    "SELECT request.connection_name,request.library_name,request.item_id,"
    "request.destination FROM owner_field_events request "
    "WHERE request.kind='resume_requested' AND "
    + _UNCLOSED.format("request")
    + " AND COALESCE((SELECT latest.kind FROM owner_field_events latest "
    "WHERE latest.request_id=request.event_id ORDER BY latest.rowid DESC LIMIT 1),"
    "'')<>'resume_failed' ORDER BY request.rowid"
)
_POLICY_PROCESSING_SQL = (
    "SELECT EXISTS (SELECT 1 FROM metadata_policy_state active "
    "JOIN metadata_policy_transitions transition "
    "ON transition.generation=active.generation "
    "WHERE transition.state='processing')"
)
# The record's answers with something to write, by whether each is written
# and whether it has its question halves. An unwritten answer is kept only
# while it can be carried: not one the flag's Resume closure makes
# ineligible, nor one whose write stopped for the owner, which the next read
# asks again (#2162). Those are in no count. An authored description without
# halves was chosen before ledger format 3, and is asked again (#2153).
_KEPT_SQL = (
    "answer.carry_eligible=1 AND answer.open_resume_id IS NULL AND NOT EXISTS "
    "(SELECT 1 FROM field_effects plan WHERE plan.decision_id=answer.answer_id "
    "AND plan.state='stale' AND json_extract(plan.document,'$.failure') IN ("
    + ",".join(f"'{failure}'" for failure in _OWNER_ACTION_FAILURES)
    + "))"
)


def _record_sql(owners: str) -> str:
    """The record's answers with something to write. For a cover the last
    column says whether its selection has the picture's transport digest
    instead: a cover kept if the same picture is offered again, or a Put
    back or a larger copy, which is asked again (#2154). A cover kept or
    declined names no picture, so it is in no list."""
    return (
        "SELECT answer.connection_name,answer.library_name,answer.item_id,"
        "answer.destination,answer.source,"
        + every_answer_written_sql("answer.answer_id", owners)
        + ","
        + _KEPT_SQL
        + ",CASE WHEN answer.destination='cover' THEN EXISTS (SELECT 1 FROM "
        "owner_cover_selections selection WHERE "
        "selection.selection_id=answer.cover_selection_id "
        "AND selection.transport_sha256 IS NOT NULL) "
        "ELSE answer.offer_digest IS NOT NULL END"
        " FROM owner_field_answers answer WHERE "
        "answer.outcome IN ('accept','owner_entered','authored') "
        "ORDER BY answer.connection_name,answer.library_name,answer.item_id,"
        "answer.destination"
    )


# Plans stopped for the owner that still count in Activity: their authority
# is current. The regeneration revokes it, so they leave the count. These are
# the stops Activity's owner-action count reads: a currentness failure, or a
# write stopped for the owner (#2245, #2617), without its current-case and
# configured-library tests, so the count is an upper limit as the report says.
_STOPPED_SQL = (
    "SELECT effect.connection_name,effect.library_name,effect.work_id,"
    "effect.destination "
    "FROM field_effects effect JOIN field_effect_authorities authority "
    "ON authority.decision_id=effect.decision_id AND authority.current=1 "
    "WHERE effect.state='stale' AND (json_extract(effect.document,'$.failure') IN ("
    + ",".join(f"'{failure}'" for failure in _OWNER_ACTION_FAILURES)
    + ") OR ("
    + _STOPPED_FOR_OWNER_SQL
    + " AND "
    + _STOPPED_WRITE_COMPANION_CURRENT_SQL
    + ")) ORDER BY effect.connection_name,effect.library_name,effect.work_id,"
    "effect.destination"
)


def _reset_pending(connection: sqlite3.Connection, key: bytes) -> ResetPending | None:
    """What the pending migrations reset, or None when no step resets
    (#2156). The digest binds the confirmation to the ledger's rows as they
    stand, both formats and each step's tables and words; in store mode the
    stored owner password verifier comes with it, for the page to check.
    The page shows the digest to anyone who loads it, so it is an
    HMAC-SHA-256 under the store's own `key`: without the key it says
    nothing of the rows, not even whether two ledgers are the same."""
    version = _ledger_format(connection)
    steps = ledger_migrations.steps_from(version, LEDGER_FORMAT_VERSION) or ()
    if not any(step.resets for step in steps):
        return None
    bound = {
        "ledger": _ledger_digests(connection, _ledger_objects(connection)),
        "source": version,
        "target": LEDGER_FORMAT_VERSION,
        "steps": [
            [step.source, list(step.resets), list(step.reset_words)] for step in steps
        ],
    }
    verifier = connection.execute(
        "SELECT value FROM owner_setting_secrets "
        "WHERE field_id='owner.password.verifier'"
    ).fetchone()
    # The page lists a word two steps share once, as the notice does; the
    # digest still binds each step's own words.
    return ResetPending(
        tuple(dict.fromkeys(word for step in steps for word in step.reset_words)),
        hmac.new(key, _canonical_json(bound).encode(), hashlib.sha256).hexdigest(),
        owner_verifier=(
            verifier[0] if verifier is not None and type(verifier[0]) is str else None
        ),
    )


def _ledger_owners(connection: sqlite3.Connection) -> str:
    """The owner answers' carry chains as the stored ledger holds them.
    Admission reads the ledger at its own format, before the chain migrates
    it: one before format 3 has no question table, so none of its authored
    descriptions is carried (#2153)."""
    (version,) = connection.execute(
        "SELECT ledger_format_version FROM ledger_meta WHERE singleton=1"
    ).fetchone()
    return ANSWER_OWNERS_SQL if version >= 3 else EARLIER_ANSWER_OWNERS_SQL


class SQLiteRegenerationSession:
    """The admitted database, bound exclusively until `close`."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        binding: _LinuxDatabaseBinding,
        clock: Callable[[], int],
        started_at: int,
        held: _HeldCopy | None,
        reset_key: bytes,
        *,
        refused: bool = False,
    ) -> None:
        self._connection = connection
        self._reset_key = reset_key
        self._refused = refused
        self._binding = binding
        self._clock = clock
        self._started_at = started_at
        self._held = held
        self._credited = False
        self._backup_sha256: str | None = None
        # The retained copy's name while earlier copies are kept beside it.
        self._kept_beside: str | None = None
        # A `COMMIT` that failed after the change was saved.
        self._unfinished = False

    def close(self) -> None:
        try:
            self._connection.close()
        finally:
            self._binding.close()
        if self._unfinished:
            # The change is saved; the error came after it (`_exclusive`).
            raise MetadataReportError("the saved run's commit did not finish")

    def _named_failures(self) -> AbstractContextManager[None]:
        return _named_failures(
            self._binding.parent_descriptor, self._binding.descriptor
        )

    def up_to_date(self) -> bool:
        """Nothing to do: no migration is pending, the ledger names this
        build's derived partition and the file holds exactly this build's
        objects."""
        with self._named_failures():
            return _up_to_date(self._connection)

    def rebuilt_at_start(self) -> bool:
        """The derived state is from this build's own rebuild at a start
        whose open refused it: no regeneration ran since, so another would
        leave the same."""
        with self._named_failures():
            return _rebuilt_at_start(self._connection)

    def free_space(self) -> tuple[int, int]:
        """Free space counts the held restore point admission found the run
        replaces, while it is unchanged and the volume is short without it;
        `back_up` then removes it just before taking the new copy."""
        with self._named_failures():
            free, needed = _space(
                self._binding.parent_descriptor, self._binding.descriptor
            )
            held = self._held
            self._credited = (
                free < needed
                and held is not None
                and free + held.size >= needed
                and self._held_unchanged(held)
            )
            if self._credited and held is not None:
                return free + held.size, needed
            return free, needed

    def _held_unchanged(self, held: _HeldCopy) -> bool:
        descriptor = _open_held_in_folder(self._binding.parent_descriptor, held.name)
        if descriptor is None:
            return False
        try:
            return _identity(os.fstat(descriptor)) == held.identity
        finally:
            os.close(descriptor)

    def store_libraries(self) -> Libraries | None:
        """The stored settings' libraries, decoded without their secrets;
        None while setup has not finished or the document does not decode."""
        with self._named_failures():
            row = self._connection.execute(
                "SELECT document FROM owner_settings WHERE singleton=1"
            ).fetchone()
        if row is None:
            return None
        try:
            document = OwnerSettingsDocument.model_validate_json(row[0])
        except ValueError:
            return None
        return frozenset(
            (library.connection, library.name) for library in document.libraries
        )

    def _causes(
        self, configured: Libraries | None
    ) -> Callable[[str | None, str | None, str | None], tuple[Cause, ...]]:
        connection = self._connection
        writes_paused = connection.execute(
            "SELECT paused FROM field_effect_control WHERE singleton=1"
        ).fetchone() == (1,)
        preparation_paused = connection.execute(
            "SELECT paused FROM review_preparation_owner_control WHERE singleton=1"
        ).fetchone() == (1,)
        suspended = set(
            connection.execute(
                "SELECT scope,connection_name,destination FROM field_effect_suspensions"
            ).fetchall()
        )

        def causes(
            connection_name: str | None, library: str | None, destination: str | None
        ) -> tuple[Cause, ...]:
            found = [Cause.WRITES_PAUSED] if writes_paused else []
            if ("destination", connection_name, destination) in suspended:
                found.append(Cause.FIELD_SUSPENDED)
            if ("connection", connection_name, "") in suspended:
                found.append(Cause.CONNECTION_SUSPENDED)
            if preparation_paused:
                found.append(Cause.PREPARATION_PAUSED)
            if (
                configured is not None
                and connection_name is not None
                and (connection_name, library) not in configured
            ):
                found.append(Cause.LIBRARY_NOT_CONFIGURED)
            return tuple(found)

        return causes

    def inspect(self, configured: Libraries | None) -> Inspection:
        with self._named_failures():
            return self._inspect(configured)

    def _inspect(self, configured: Libraries | None) -> Inspection:
        connection = self._connection
        causes = self._causes(configured)
        retirable: list[BlockingItem] = []
        for name, library, item, destination in connection.execute(
            _OPEN_RESUME_SQL
        ).fetchall():
            retirable.append(
                BlockingItem(
                    Reason.RESUME,
                    causes(name, library, destination),
                    name,
                    library,
                    item,
                    destination,
                )
            )
        if connection.execute(_POLICY_PROCESSING_SQL).fetchone() == (1,):
            policy_causes = tuple(
                cause
                for cause in causes(None, None, None)
                if cause is Cause.PREPARATION_PAUSED
            )
            retirable.append(BlockingItem(Reason.POLICY, policy_causes))
        return Inspection(
            tuple(retirable),
            self._reports(),
            backup_held(self._binding.parent_descriptor),
            _reset_pending(connection, self._reset_key),
        )

    def _reports(self) -> tuple[LibraryReport, ...]:
        connection = self._connection
        unwritten: dict[tuple[str, str], list[WorkField]] = {}
        written: dict[tuple[str, str], int] = {}
        authored: dict[tuple[str, str], list[WorkField]] = {}
        authored_earlier: dict[tuple[str, str], list[WorkField]] = {}
        covers: dict[tuple[str, str], list[WorkField]] = {}
        covers_asked: dict[tuple[str, str], list[WorkField]] = {}
        stopped: dict[tuple[str, str], list[WorkField]] = {}
        readback: dict[tuple[str, str], int] = {}
        for (
            name,
            library,
            item,
            destination,
            source,
            done,
            kept,
            halves,
        ) in connection.execute(_record_sql(_ledger_owners(connection))).fetchall():
            entry = WorkField(item, destination)
            if done:
                # List 2 counts the answers a reading compares; a written
                # cover is the work's own, as before (#2154).
                if destination != "cover":
                    written[name, library] = written.get((name, library), 0) + 1
            elif not kept:
                continue
            elif destination == "cover":
                (covers if halves else covers_asked).setdefault(
                    (name, library), []
                ).append(entry)
            elif source != "authored_description":
                unwritten.setdefault((name, library), []).append(entry)
            else:
                (authored if halves else authored_earlier).setdefault(
                    (name, library), []
                ).append(entry)
        for name, library, item, destination in connection.execute(
            _STOPPED_SQL
        ).fetchall():
            stopped.setdefault((name, library), []).append(WorkField(item, destination))
        for name, library in connection.execute(_READBACK_SQL).fetchall():
            readback[name, library] = readback.get((name, library), 0) + 1
        keys = sorted(
            {
                *unwritten,
                *written,
                *authored,
                *authored_earlier,
                *covers,
                *covers_asked,
                *stopped,
                *readback,
            }
        )
        return tuple(
            LibraryReport(
                name,
                library,
                unwritten=tuple(unwritten.get((name, library), ())),
                written=written.get((name, library), 0),
                authored=tuple(authored.get((name, library), ())),
                authored_earlier=tuple(authored_earlier.get((name, library), ())),
                covers=tuple(covers.get((name, library), ())),
                covers_asked=tuple(covers_asked.get((name, library), ())),
                stopped=tuple(stopped.get((name, library), ())),
                readback=readback.get((name, library), 0),
            )
            for name, library in keys
        )

    # --- The retained backup ----------------------------------------------

    def _backup_directory(self) -> int:
        """Open `regeneration-backup`, making it 0700 when absent; any other
        entry under the name, or anything in it but earlier copies, refuses."""
        parent = self._binding.parent_descriptor
        try:
            os.mkdir(BACKUP_DIRECTORY, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
        try:
            directory = os.open(
                BACKUP_DIRECTORY,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=parent,
            )
        except OSError as error:
            raise RegenerationRefusal(Refusal.BACKUP_UNSAFE) from error
        try:
            information = os.fstat(directory)
            if (
                information.st_uid != os.geteuid()
                or stat.S_IMODE(information.st_mode) != 0o700
            ):
                raise RegenerationRefusal(Refusal.BACKUP_UNSAFE)
            held_copies(directory)
        except BaseException:
            os.close(directory)
            raise
        return directory

    def back_up(self, *, keep_earlier: bool = False) -> None:
        """Fill a scratch copy with `VACUUM INTO`, sync and verify it, and
        rename it to `regeneration-backup/epoch-<n>.sqlite3`, replacing any
        earlier copy (ADR-0108 step 5), then write its list beside it
        (#2187). With `keep_earlier` the copies of earlier epochs stay until
        the run's transaction commits, so a run that then stops at the report
        still holds them (#2149); a copy of the current epoch is replaced as
        before. A full volume is the free-space refusal; any other error
        before the rename stops the run with nothing changed, and a list that
        cannot be written leaves a copy that keeps every file."""
        with self._named_failures():
            self._back_up(keep_earlier)

    def _back_up(self, keep_earlier: bool) -> None:
        retained = _retained_name(self._connection)
        directory = self._backup_directory()
        try:
            with _scratch(self._binding) as (scratch, path):
                if self._credited:
                    self._remove_held(directory, retained)
                self._connection.execute("VACUUM INTO ?", (str(path),))
                copy = os.open(
                    _SCRATCH_COPY, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=scratch
                )
                try:
                    os.fsync(copy)
                    digest = hashlib.sha256()
                    while chunk := os.read(copy, 1024 * 1024):
                        digest.update(chunk)
                finally:
                    os.close(copy)
                _verify_copy(self._connection, path)
                # The replaced copy's list names too few files for the new
                # copy, so it goes first: a kill until the new list is in
                # leaves a copy without one, which keeps every file.
                try:
                    os.unlink(list_name(retained), dir_fd=directory)
                except FileNotFoundError:
                    pass
                else:
                    os.fsync(directory)
                os.rename(
                    _SCRATCH_COPY, retained, src_dir_fd=scratch, dst_dir_fd=directory
                )
                os.fsync(directory)
                with suppress(OSError):
                    self._write_list(scratch, directory, list_name(retained))
            if not keep_earlier:
                _remove_earlier(directory, retained)
            os.fsync(self._binding.parent_descriptor)
        finally:
            os.close(directory)
        self._backup_sha256 = digest.hexdigest()
        self._kept_beside = retained if keep_earlier else None

    def _write_list(self, scratch: int, directory: int, name: str) -> None:
        """Write the new copy's list under the scratch copy's name, which the
        rename has freed and crash recovery cleans, sync it and rename it in
        beside the copy."""
        document = restore_point_list(
            self._binding.parent_descriptor,
            self._clock(),
            retained_covers_in_use(self._connection),
        )
        created = os.open(
            _SCRATCH_COPY,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=scratch,
        )
        try:
            os.fchmod(created, 0o600)
            written = 0
            while written < len(document):
                written += os.write(created, document[written:])
            os.fsync(created)
        finally:
            os.close(created)
        os.rename(_SCRATCH_COPY, name, src_dir_fd=scratch, dst_dir_fd=directory)
        os.fsync(directory)

    def _remove_kept(self) -> None:
        """After a regeneration's commit, remove the earlier copies `back_up`
        kept."""
        retained, self._kept_beside = self._kept_beside, None
        if retained is None:
            return
        # The run has committed, so a failed removal is not its failure: the
        # earlier copy stays until the next `back_up` removes it.
        with suppress(OSError, RegenerationRefusal):
            directory = self._backup_directory()
            try:
                _remove_earlier(directory, retained)
            finally:
                os.close(directory)

    def _remove_own(self) -> None:
        """After an index update's commit, remove the copy it took, its list
        first, and keep the earlier copies (#2187)."""
        retained, self._kept_beside = self._kept_beside, None
        if retained is None:
            return
        # The update has committed, so a failed removal is not its failure:
        # the copy stays and is deleted with the restore point.
        with suppress(OSError, RegenerationRefusal):
            directory = self._backup_directory()
            try:
                for name in (list_name(retained), retained):
                    with suppress(FileNotFoundError):
                        os.unlink(name, dir_fd=directory)
                os.fsync(directory)
            finally:
                os.close(directory)

    def _remove_held(self, directory: int, retained: str) -> None:
        """Remove the held copy the free-space gate counted as free, its list
        first, only if it is still the file admission checked; otherwise
        refuse for space, as without it, and leave it."""
        held = self._held
        if held is not None and held.name == retained:
            descriptor = _open_held(directory, retained)
            if descriptor is not None:
                try:
                    same = _identity(os.fstat(descriptor)) == held.identity
                finally:
                    os.close(descriptor)
                if same:
                    with suppress(FileNotFoundError):
                        os.unlink(list_name(retained), dir_fd=directory)
                    os.unlink(retained, dir_fd=directory)
                    return
        raise _no_space(self._binding.parent_descriptor, self._binding.descriptor)

    # --- The one transaction ------------------------------------------------

    def _exclusive(self, work: Callable[[], _Result]) -> _Result:
        """Run `work` in one `BEGIN EXCLUSIVE` transaction after the verified
        backup; any failure rolls it back, and a full volume is the
        free-space refusal.

        A `COMMIT` can fail after it wrote the database, when deleting the
        journal failed. The run then reads the database again, which rolls
        a journal left behind back, so what it reports is what the file
        keeps. Every run's transaction changes the schema, so a schema
        cookie that differs from the one the transaction began with means
        the change is saved: the run goes on as saved and `close` reports
        that it could not finish closing. If that read fails too, the
        rollback it started may be part done: `close` keeps the journal and
        the next run rolls it back before anything else."""
        if self._backup_sha256 is None:
            raise MetadataReportError("regeneration has no verified backup")
        connection = self._connection
        # The finished work and the cookie it began with, once it reaches
        # `COMMIT`.
        committing: tuple[_Result, int] | None = None
        with self._named_failures():
            try:
                connection.execute("PRAGMA secure_delete=FAST")
                connection.execute("BEGIN EXCLUSIVE")
                began = _schema_cookie(connection)
                result = work()
                committing = (result, began)
                connection.execute("COMMIT")
            except Exception as error:
                unrolled: sqlite3.Error | None = None
                try:
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                except sqlite3.Error as rollback:
                    unrolled = rollback
                # Read after the rollback, so the cookie is the one the
                # file keeps.
                if committing is not None and _saved(connection, committing[1]):
                    self._unfinished = True
                    return committing[0]
                if committing is not None or unrolled is not None:
                    # A journal still here after a failed commit or rollback
                    # belongs to a rollback that did not finish: `close` keeps
                    # it for the next run to roll back (`recover_private_bindings`).
                    self._binding.keep_journal = True
                if unrolled is not None:
                    raise unrolled from error
                if _full(error):
                    # Rolled back; the retained copy is kept (step 5).
                    raise _no_space(
                        self._binding.parent_descriptor, self._binding.descriptor
                    ) from error
                raise RegenerationRefusal(Refusal.ROLLED_BACK) from error
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        return result

    def regenerate(self, *, retire_pending: bool, inspection: Inspection) -> None:
        """Run step 6 in one transaction; any failure rolls it back. Once
        saved, the copies of earlier epochs `back_up` kept go."""
        self._exclusive(lambda: self._transaction(retire_pending, inspection))
        self._remove_kept()

    def indexes_only(self) -> bool:
        """Only plain indexes on derived tables differ from this build's."""
        with self._named_failures():
            return _indexes_only(self._connection)

    def update_indexes(self) -> int | None:
        """Recreate the plain indexes of each derived table whose plain
        indexes differ, then run the open's whole validation, which includes
        `integrity_check`, in one transaction after the verified backup;
        return how many tables it updated. Once saved, its own copy goes and
        the earlier copies stay (#2187). A full volume or temporary area
        rolls it back and returns None, so the run continues as a
        regeneration with that copy (#2149)."""
        connection = self._connection
        with self._named_failures():
            # Each index is sorted in temporary files, never without bound
            # in memory.
            connection.execute("PRAGMA temp_store=FILE")

        def update() -> int:
            tables = _update_plain_indexes(
                connection, build_partition(), _plain_index_difference(connection)
            )
            _validate_schema(connection)
            return tables

        try:
            tables = self._exclusive(update)
        except InsufficientSpace:
            return None
        self._remove_own()
        return tables

    def _transaction(self, retire_pending: bool, inspection: Inspection) -> None:
        """Step 6 inside `BEGIN EXCLUSIVE`, in ADR-0108's order:

        1. drop every object not in the ledger list of the format the ledger
           is in, so nothing a migration rewrites is dropped before it runs;
        2. ledger writes from ledger rows only. Each pending migration runs
           first (`migrate_ledger`, from the ledger's format to this
           build's, as admission's dry run ran it); then every run keeps
           each retry or connection wait after a send for its read-back
           (`_keep_for_readback`, #2200), before anything revokes its
           authority; then every run's closure
           of the plans never sent (`_close_unsent`) and, with the flag, of
           open Resume requests and a processing policy change
           (`_close_flagged`); then every current authority is revoked
           through the existing revocation, which makes authority a
           migration invalidated history, every owner cover pointer kept
           (#2154); then every consent current before the chain is carried
           to this build's envelope, with each destination this build adds,
           against each library's resolution read before the chain
           (#2184); then `ledger_meta` takes the next epoch and this build's derived
           version and digest;
        3. recreate every derived object from this build and its seed rows;
           the empty scan table makes the next start ask every configured
           library to scan;
        4. the audit row, then the open's whole validation over the result,
           which includes `foreign_key_check` and `integrity_check`, so what
           commits is what the next start admits.
        """
        connection = self._connection
        build = build_partition()
        before = connection.execute(
            "SELECT ledger_format_version,derived_epoch,derived_version,"
            "derived_schema_digest FROM ledger_meta WHERE singleton=1"
        ).fetchone()
        counts = dict.fromkeys(_COUNT_KEYS, 0)
        counts["rebuilt_at_start"] = int(self._refused)
        counts["derived_objects_dropped"] = _drop_derived(
            connection,
            ledger_objects_at(before[0], LEDGER_FORMAT_VERSION, build.ledger_objects),
        )
        libraries = tuple(
            library
            for (library,) in connection.execute(
                "SELECT DISTINCT json_extract(document,'$.consent.library') "
                "FROM field_effect_consents WHERE current=1 ORDER BY 1"
            )
        )
        consenting = _resolved_policy_ids(connection, libraries)
        stored = _stored_resolutions(connection, libraries)
        migrate_ledger(connection, before[0], LEDGER_FORMAT_VERSION)
        at = self._clock()
        effects = _field_effects(connection, self._binding)
        _keep_for_readback(connection, effects, at)
        counts.update(_close_unsent(connection, effects, at))
        closed: tuple[_Key, ...] = ()
        if retire_pending:
            flagged, closed = _close_flagged(connection, at)
            counts.update(flagged)
        _require_closed(connection)
        counts["authorities_revoked"] = _revoke_authorities(connection, effects, at)
        counts["consents_carried"], counts["consents_added"] = (
            effects._carry_consents_across_upgrade_in_transaction(
                _consent_carries(connection, before[0], consenting, stored),
                _added_destinations(before[0]),
                before[1] + 1,
                at,
            )
        )
        connection.execute(
            "UPDATE ledger_meta SET derived_epoch=derived_epoch+1,derived_version=?,"
            "derived_schema_digest=? WHERE singleton=1",
            (DERIVED_VERSION, build.derived_schema_digest),
        )
        counts["derived_objects_recreated"] = _recreate_derived(connection, build)
        for report in inspection.reports:
            counts["answers_unwritten"] += len(report.unwritten)
            counts["answers_written"] += report.written
            counts["authored_unwritten"] += len(report.authored) + len(
                report.authored_earlier
            )
            counts["covers_unwritten"] += len(report.covers) + len(report.covers_asked)
            counts["stopped_for_owner"] += len(report.stopped)
            counts["writes_kept_for_readback"] += report.readback
        (hwm,) = connection.execute(
            "SELECT ordinal FROM owner_answer_ordinal WHERE singleton=1"
        ).fetchone()
        audit = connection.execute(
            "INSERT INTO derived_regenerations(derived_epoch_before,"
            "derived_epoch_after,derived_version_before,derived_version_after,"
            "derived_schema_digest_before,derived_schema_digest_after,"
            "ledger_format_version_before,ledger_format_version_after,"
            "build_version,started_at,finished_at,backup_sha256,"
            "decision_ordinal_hwm,retire_pending,counts_document) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                before[1],
                before[1] + 1,
                before[2],
                DERIVED_VERSION,
                before[3],
                build.derived_schema_digest,
                before[0],
                LEDGER_FORMAT_VERSION,
                _build_version(),
                self._started_at,
                max(self._started_at, self._clock()),
                self._backup_sha256,
                hwm,
                int(retire_pending),
                json.dumps(counts, sort_keys=True, separators=(",", ":")),
            ),
        )
        # A reset of the record leaves no answer to ask again (#2156).
        resets = {
            table
            for step in ledger_migrations.steps_from(before[0], LEDGER_FORMAT_VERSION)
            or ()
            for table in step.resets
        }
        _record_set_aside(
            connection,
            int(audit.lastrowid or 0),
            closed,
            counts["policy_transitions_settled"] > 0,
            () if "owner_field_answers" in resets else inspection.reports,
        )
        _validate_schema(connection)


def _remove_earlier(directory: int, retained: str) -> None:
    """Remove every copy in `regeneration-backup` but the retained one and
    its list, the lists first, and sync the directory."""
    kept = {retained, list_name(retained)}
    earlier = [name for name in os.listdir(directory) if name not in kept]
    for name in sorted(earlier, key=lambda name: not name.endswith(".files")):
        os.unlink(name, dir_fd=directory)
    os.fsync(directory)


def _update_plain_indexes(
    connection: sqlite3.Connection, build: BuildPartition, tables: frozenset[str]
) -> int:
    """Drop each table's stored plain indexes and create its plain indexes
    from this build's DDL in creation order. Reads and changes no row;
    returns how many tables it updated."""
    for table in sorted(tables):
        for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name=? "
            "ORDER BY rowid",
            (table,),
        ).fetchall():
            if _plain_index(connection, name):
                connection.execute(f"DROP INDEX {_quoted(name)}")
    for kind, name, table, sql in build.derived_objects:
        if (
            kind == "index"
            and sql is not None
            and name in build.plain_indexes
            and table in tables
        ):
            connection.execute(sql)
    return len(tables)


def _table_digest(connection: sqlite3.Connection, name: str, sql: str | None) -> str:
    digest = hashlib.sha256()
    for row in connection.execute(_ledger_select(name, sql)):
        digest.update(repr(row).encode())
    return digest.hexdigest()


def _verify_copy(source: sqlite3.Connection, path: Path) -> None:
    """The copy passes `integrity_check` and holds every table's rows, in
    order, exactly as the source does; otherwise nothing more happens."""
    tables = source.execute(
        "SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall()
    uri = f"file:{quote(str(path), safe='/')}?mode=ro"
    copy = sqlite3.connect(uri, uri=True, isolation_level=None)
    try:
        _prepare(copy)
        if (
            copy.execute("PRAGMA integrity_check").fetchone() != ("ok",)
            or copy.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"
            ).fetchall()
            != tables
        ):
            raise RegenerationRefusal(Refusal.BACKUP_MISMATCH)
        for name, sql in tables:
            if _table_digest(copy, name, sql) != _table_digest(source, name, sql):
                raise RegenerationRefusal(Refusal.BACKUP_MISMATCH)
    except sqlite3.Error as error:
        raise RegenerationRefusal(Refusal.BACKUP_MISMATCH) from error
    finally:
        copy.close()


def _drop_derived(
    connection: sqlite3.Connection, ledger_objects: tuple[LedgerObject, ...]
) -> int:
    """Drop every object outside these ledger objects: triggers and views,
    then indexes on tables that stay, then tables, children first."""
    ledger = {(kind, name, sql) for kind, name, _, sql in ledger_objects}
    dropped = [
        (kind, name, table)
        for kind, name, table, sql in connection.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master "
            "WHERE name NOT GLOB 'sqlite_*' ORDER BY rowid"
        ).fetchall()
        if (kind, name, sql) not in ledger
    ]
    tables = {name for kind, name, _ in dropped if kind == "table"}
    for kind in ("trigger", "view"):
        for found, name, _ in dropped:
            if found == kind:
                connection.execute(f"DROP {kind.upper()} {_quoted(name)}")
    for kind, name, table in dropped:
        if kind == "index" and table not in tables:
            connection.execute(f"DROP INDEX {_quoted(name)}")
    for name in _children_first(connection, tables):
        connection.execute(f"DROP TABLE {_quoted(name)}")
    return len(dropped)


def _children_first(connection: sqlite3.Connection, tables: set[str]) -> list[str]:
    parents = {
        table: {
            row[2]
            for row in connection.execute(f"PRAGMA foreign_key_list({_quoted(table)})")
        }
        - {table}
        for table in tables
    }
    order: list[str] = []
    remaining = set(tables)
    while remaining:
        referenced = set().union(*(parents[table] for table in remaining))
        leaves = sorted(remaining - referenced)
        if not leaves:
            raise MetadataReportError("derived tables reference each other in a cycle")
        order.extend(leaves)
        remaining -= set(leaves)
    return order


def _recreate_derived(connection: sqlite3.Connection, build: BuildPartition) -> int:
    """Replay this build's derived objects in creation order, each table's
    seed rows straight after the table, before any trigger can fire."""
    seeds = dict(build.derived_seed_rows)
    for kind, name, _, sql in build.derived_objects:
        if sql is None:
            continue
        connection.execute(sql)
        for row in seeds.get(name, ()) if kind == "table" else ():
            connection.execute(
                f"INSERT INTO {_quoted(name)} VALUES({','.join('?' * len(row))})", row
            )
    return len(build.derived_objects)


# Each library's resolution in the active generation, as
# `current_resolved_policy_id` reads it.
_RESOLUTION_SQL = (
    "SELECT state.generation,resolution.resolved_policy_id,draft.document "
    "FROM metadata_policy_state state JOIN metadata_policy_drafts draft "
    "ON draft.policy_id=state.active_policy_id "
    "LEFT JOIN metadata_policy_resolutions resolution "
    "ON resolution.generation=state.generation AND resolution.library_name=? "
    "WHERE state.singleton=1"
)


def _resolved_policy_ids(
    connection: sqlite3.Connection,
    libraries: tuple[str, ...],
    stored: frozenset[str] = frozenset(),
) -> dict[str, str | None]:
    """Each library's resolved policy id, or None without an active policy.
    A library that stores no resolution resolves from the policy's profile,
    unless it is one of the ``stored`` ones, whose resolution the chain
    removed: it resolves none. A profile that cannot be read refuses the run
    rather than lapse a consent (#2184)."""
    resolved: dict[str, str | None] = {}
    for library in libraries:
        row = connection.execute(_RESOLUTION_SQL, (library,)).fetchone()
        if row is not None and row[1] is not None:
            resolved[library] = row[1]
        elif row is not None and library not in stored:
            try:
                profile = MetadataPolicyProfile.from_data(json.loads(row[2]))
                resolved[library] = resolve_policy(profile, library).resolved_id
            except (MetadataPolicyError, ValueError, TypeError) as error:
                raise MetadataReportError(_INCOMPATIBLE) from error
        else:
            resolved[library] = None
    return resolved


def _stored_resolutions(
    connection: sqlite3.Connection, libraries: tuple[str, ...]
) -> frozenset[str]:
    """The libraries the active generation stores a resolution for."""
    return frozenset(
        library
        for library in libraries
        if (row := connection.execute(_RESOLUTION_SQL, (library,)).fetchone())
        is not None
        and row[1] is not None
    )


def _consent_carries(
    connection: sqlite3.Connection,
    version: int,
    before: dict[str, str | None],
    stored: frozenset[str],
) -> tuple[tuple[str, str | None, str], ...]:
    """Each library with a consent current before the chain, under format
    `version`'s envelope over its resolution then, with that envelope and
    this build's over its resolution now. ``stored`` holds the libraries that
    stored a resolution then. At an unbound first generation, whose
    resolution is this build's code, every consent current for a resolved
    library carries, so its envelope then is None; a later one may hold a
    consent an activation lapsed, so there it is compared. A library whose
    consent was current and that resolves no policy after the chain refuses
    the run rather than lapse it (#2184)."""
    schema_version, destinations = ledger_migrations.CONSENT_ENVELOPES[version]
    after = _resolved_policy_ids(connection, tuple(before), stored)
    first = connection.execute(
        "SELECT 1 FROM metadata_policy_state WHERE singleton=1 AND generation=1"
    ).fetchone()
    carries: list[tuple[str, str | None, str]] = []
    for library, resolved in before.items():
        if resolved is None:
            continue
        outgoing = (
            None
            if first is not None and library not in stored
            else consent_envelope_identity(
                library,
                resolved,
                destinations=destinations,
                schema_version=schema_version,
            )
        )
        if (
            connection.execute(
                "SELECT 1 FROM field_effect_consents WHERE current=1 "
                "AND json_extract(document,'$.consent.library')=? "
                "AND json_extract(document,'$.consent.envelope_identity')"
                "=coalesce(?,json_extract(document,'$.consent.envelope_identity'))",
                (library, outgoing),
            ).fetchone()
            is None
        ):
            continue
        now = after[library]
        if now is None:
            raise MetadataReportError(_INCOMPATIBLE)
        carries.append(
            (
                library,
                outgoing,
                consent_envelope_identity(
                    library,
                    now,
                    destinations=SUPPORTED_DESTINATIONS,
                    schema_version=FIELD_EFFECT_CONSENT_ENVELOPE_SCHEMA,
                ),
            )
        )
    return tuple(carries)


def _added_destinations(version: int) -> tuple[str, ...]:
    """The destinations this build writes that format `version` did not."""
    return tuple(
        sorted(
            set(SUPPORTED_DESTINATIONS)
            - set(ledger_migrations.CONSENT_ENVELOPES[version][1])
        )
    )


def _unreachable(*_arguments: object) -> NoReturn:
    raise MetadataReportError(_INCOMPATIBLE)


def _field_effects(
    connection: sqlite3.Connection, binding: _LinuxDatabaseBinding
) -> SQLiteFieldEffectRepository:
    """The existing field-effect writer over the bound connection. Every
    callback that would read derived state fails, so a step that reached one
    rolls the run back."""
    effects: SQLiteFieldEffectRepository = SQLiteFieldEffectRepository(
        connection,
        binding,
        record_field_effect_event=lambda operation, kind, occurred_at: (
            effects._append_field_effect_event(operation, kind, occurred_at)
        ),
        field_effect_consent_envelope_identity=_unreachable,
        field_effect_authority_source=_unreachable,
        retire_stale_cover_consideration=_unreachable,
        current_cover_authority=_unreachable,
    )
    return effects


def _keep_for_readback(
    connection: sqlite3.Connection, effects: SQLiteFieldEffectRepository, at: int
) -> None:
    """Every run's keeping of the writes that may have reached Audiobookshelf
    (ADR-0108 step 4, #2200): each retry, claim or connection wait after a
    send moves to `reconciling` (`restart_readback`) with its targeted read
    pending, keeping its attempt, claim token and history, as the server's
    restart does for a plan found `applying`. It runs before any revocation,
    which closes a retry or a connection wait but never a read-back, so the
    write is never closed unread and never sent again. A plan already
    `applying` or `reconciling` is left as it is."""
    for (document,) in connection.execute(_KEEP_SQL).fetchall():
        operation = FieldEffectOperation.from_json(document)
        kept = operation.transition("reconciling", at=at, failure="restart_readback")
        effects._update_field_effect(kept, operation.state)
        effects._append_field_effect_event(kept, "reconciling", kept.updated_at)
        effects._upsert_field_effect_action(kept, "targeted_read", "pending", 0, at)


def _close_unsent(
    connection: sqlite3.Connection, effects: SQLiteFieldEffectRepository, at: int
) -> dict[str, int]:
    """Every run's closures, from ledger rows only (ADR-0108 step 4): a
    claimed plan goes back to `retryable` (`not_sent`), then every plan
    waiting to be sent closes `superseded` (`authority_superseded`) through
    the existing revocation, a subtitle companion with its title plan, as a
    re-read that moves the work to a new case closes them (#1658). The
    answer such a plan would have written stays the record's, still
    carried, with no event (#2162)."""
    counts = dict.fromkeys(_CLOSURE_KEYS, 0)
    plans = [
        FieldEffectOperation.from_json(document)
        for (document,) in connection.execute(_RETIRABLE_SQL).fetchall()
    ]
    for operation in plans:
        if operation.state == "claimed":
            released = operation.transition("retryable", at=at, failure="not_sent")
            effects._update_field_effect(released, "claimed")
            effects._append_field_effect_event(
                released, "retryable", released.updated_at
            )
            counts["plans_released"] += 1
        effects._revoke_field_effect_authority_in_transaction(
            operation.plan.authority.decision_id, at, required=False
        )
        counts["plans_retired"] += 1
    return counts


def _close_flagged(
    connection: sqlite3.Connection, at: int
) -> tuple[dict[str, int], tuple[_Key, ...]]:
    """`--retire-pending`'s closures, from ledger rows only (ADR-0108 step
    4): each open, unfailed Resume closes `resume_superseded` over its
    answer, as the question check's step 0 does (contract T5), and the
    active generation's processing policy change settles from its header,
    every unfinished work counted failed. Returns the counts and the key of
    each Resume request it closed, in order."""
    counts = dict.fromkeys(_FLAG_KEYS, 0)
    closed: list[_Key] = []
    for key in connection.execute(_OPEN_RESUME_SQL).fetchall():
        if not close_resume_over_answer(connection, key, at):
            raise MetadataReportError(_INCOMPATIBLE)
        closed.append(key)
    counts["resume_requests_closed"] = len(closed)
    counts["policy_transitions_settled"] = connection.execute(
        "UPDATE metadata_policy_transitions SET state='completed_with_failures',"
        "failed=total-completed,updated_at=max(updated_at,?) WHERE state='processing' "
        "AND generation=(SELECT generation FROM metadata_policy_state WHERE singleton=1)",
        (at,),
    ).rowcount
    return counts, tuple(closed)


def _record_set_aside(
    connection: sqlite3.Connection,
    regeneration_id: int,
    closed: tuple[_Key, ...],
    settled: bool,
    reports: tuple[LibraryReport, ...],
) -> None:
    """List what this run set aside under the audit row just inserted, in
    order (#2155): each Resume request it closed, the policy check it
    settled, then each description chosen before ledger format 3 and each
    Put back or larger cover copy not yet written, which the next reading
    asks again. Every other answer is kept or asked again by the first new
    case, so it is not set aside."""
    rows: list[tuple[str, str | None, str | None, str | None, str | None]] = [
        ("resume_closed", *key) for key in closed
    ]
    if settled:
        rows.append(("policy_settled", None, None, None, None))
    rows.extend(
        (
            "description_asked",
            report.connection,
            report.library,
            entry.item_id,
            entry.destination,
        )
        for report in reports
        for entry in report.authored_earlier
    )
    rows.extend(
        (
            "cover_asked",
            report.connection,
            report.library,
            entry.item_id,
            entry.destination,
        )
        for report in reports
        for entry in report.covers_asked
    )
    connection.executemany(
        "INSERT INTO regeneration_set_aside(regeneration_id,position,kind,"
        "connection_name,library_name,item_id,destination) VALUES(?,?,?,?,?,?,?)",
        [
            (regeneration_id, position, *row)
            for position, row in enumerate(rows, start=1)
        ],
    )


def _require_closed(connection: sqlite3.Connection) -> None:
    """Nothing the closures close is left. Without the flag the decision
    rule already ran the run only with no open Resume request or processing
    policy change, so a remaining one fails the run."""
    if (
        connection.execute(_RETIRABLE_SQL).fetchone() is not None
        or connection.execute(_OPEN_RESUME_SQL).fetchone() is not None
        or connection.execute(_POLICY_PROCESSING_SQL).fetchone() != (0,)
    ):
        raise MetadataReportError(_INCOMPATIBLE)


def _revoke_authorities(
    connection: sqlite3.Connection, effects: SQLiteFieldEffectRepository, at: int
) -> int:
    """Revoke every current authority through the existing revocation, which
    writes the column and the document together. Every run's keeping and
    closures leave no plan waiting on one, so no derived reader is reached;
    one that is fails. A plan stopped for the owner, or kept for its
    read-back, keeps its state and event history: only its authority is
    revoked."""
    current = connection.execute(
        "SELECT decision_id FROM field_effect_authorities WHERE current=1 ORDER BY rowid"
    ).fetchall()
    for (decision_id,) in current:
        effects._revoke_field_effect_authority_in_transaction(
            decision_id, at, required=True
        )
    return len(current)


__all__ = ["SQLiteRegenerationSession", "SQLiteRegenerationStore"]
