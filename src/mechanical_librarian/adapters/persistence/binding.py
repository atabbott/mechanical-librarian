"""Filesystem authority for the one database file a connection is bound to.

This is a file-authority spine, not a transaction or schema implementation: it
gives one connection over one inode, plus the revalidation that proves the
pathname still resolves to that inode.  A root binding may also attest that this
exact inode passed the installed schema admission check, so derived connections
do not repeat that database-wide check.  It imports nothing from this package,
so every other persistence module may depend on it.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import secrets
import shutil
import sqlite3
import stat
import sys
import threading
import time
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import cast
from urllib.parse import quote

from mechanical_librarian.application.metadata_report import MetadataReportError

if sys.platform.startswith("linux"):
    import fcntl
else:
    fcntl = None


# One committed state of the database file: its change counter, then its device,
# inode, size and modification time.
DatabaseState = tuple[int, int, int, int, int]

# How many states a run of Library visits remembers; past it, the oldest is
# forgotten and what was read there is read again.
_VISIT_RUN_LIMIT = 256

# How long one full consistency check answers for the writes that follow it
# (ADR-0039, #2654).
_FULL_CHECK_SECONDS = 900


def _elapsed() -> float:
    """Seconds since the machine started, time asleep included.

    No change of the wall clock moves it, so none can keep a check for longer.
    A system without that clock gives its monotonic one, which may leave the
    time asleep out.
    """
    if not hasattr(time, "CLOCK_BOOTTIME"):
        return time.monotonic()
    return time.clock_gettime(time.CLOCK_BOOTTIME)


class DatabaseInUse(MetadataReportError):
    """Another process holds the database's binding lock.

    The message is the binding's ordinary one; only regenerate-derived reads
    the type, to say the server is still running (ADR-0108).
    """


class _LinuxDirectoryChain:
    def __init__(
        self,
        names: tuple[str, ...],
        descriptors: tuple[int, ...],
        identities: tuple[tuple[int, int], ...],
    ) -> None:
        self.names = names
        self.descriptors = descriptors
        self.identities = identities
        self.closed = False

    @classmethod
    def open(cls, path: Path) -> "_LinuxDirectoryChain":
        absolute = path.absolute()
        if not absolute.is_absolute():
            raise MetadataReportError("database parent path is invalid")
        names = tuple(absolute.parts[1:])
        if any(name in ("", ".", "..") for name in names):
            raise MetadataReportError("database parent path is invalid")
        descriptors: list[int] = []
        identities: list[tuple[int, int]] = []
        try:
            descriptor = os.open(
                "/",
                os.O_RDONLY
                | os.O_DIRECTORY
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
            )
            descriptors.append(descriptor)
            information = os.fstat(descriptor)
            identities.append((information.st_dev, information.st_ino))
            for name in names:
                descriptor = os.open(
                    name,
                    os.O_RDONLY
                    | os.O_DIRECTORY
                    | getattr(os, "O_CLOEXEC", 0)
                    | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=descriptors[-1],
                )
                descriptors.append(descriptor)
                information = os.fstat(descriptor)
                if not stat.S_ISDIR(information.st_mode):
                    raise MetadataReportError("database parent path is invalid")
                _require_protected_directory_entry(
                    os.fstat(descriptors[-2]), information
                )
                identities.append((information.st_dev, information.st_ino))
            return cls(names, tuple(descriptors), tuple(identities))
        except MetadataReportError:
            raise
        except (OSError, ValueError) as error:
            raise MetadataReportError("database parent path is unavailable") from error
        finally:
            if len(identities) != len(descriptors):
                for descriptor in reversed(descriptors):
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass

    @property
    def parent_descriptor(self) -> int:
        return self.descriptors[-1]

    def open_current_parent(self) -> int:
        if self.closed:
            raise MetadataReportError("database parent path is unavailable")
        current = -1
        try:
            current = os.open(
                "/",
                os.O_RDONLY
                | os.O_DIRECTORY
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
            )
            root = os.fstat(current)
            if (root.st_dev, root.st_ino) != self.identities[0]:
                raise MetadataReportError("database parent path changed")
            for index, name in enumerate(self.names):
                descriptor = -1
                try:
                    descriptor = os.open(
                        name,
                        os.O_RDONLY
                        | os.O_DIRECTORY
                        | getattr(os, "O_CLOEXEC", 0)
                        | getattr(os, "O_NOFOLLOW", 0),
                        dir_fd=current,
                    )
                    information = os.fstat(descriptor)
                    if (
                        not stat.S_ISDIR(information.st_mode)
                        or (information.st_dev, information.st_ino)
                        != self.identities[index + 1]
                    ):
                        raise MetadataReportError("database parent path changed")
                    _require_protected_directory_entry(os.fstat(current), information)
                    os.close(current)
                    current = descriptor
                    descriptor = -1
                finally:
                    if descriptor >= 0:
                        os.close(descriptor)
            result = current
            current = -1
            return result
        except MetadataReportError:
            raise
        except OSError as error:
            raise MetadataReportError("database parent path changed") from error
        finally:
            if current >= 0:
                os.close(current)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        failure: OSError | None = None
        for descriptor in reversed(self.descriptors):
            try:
                os.close(descriptor)
            except OSError as error:
                failure = failure or error
        if failure is not None:
            raise MetadataReportError(
                "database parent binding cleanup failed"
            ) from failure


class _LinuxDatabaseBinding:
    def __init__(
        self,
        configured_name: str,
        descriptor: int,
        directory_chain: _LinuxDirectoryChain,
        alias_name: str,
        expected_identity: tuple[int, int],
        owns_lock: bool,
        authority: "_LinuxDatabaseBinding | None",
    ) -> None:
        self.configured_name = configured_name
        self.descriptor = descriptor
        self.directory_chain = directory_chain
        self.parent_descriptor = directory_chain.parent_descriptor
        self.alias_name = alias_name
        self.expected_identity = expected_identity
        self.owns_lock = owns_lock
        self.authority = authority
        self.alias_path = Path(f"/proc/self/fd/{self.parent_descriptor}/{alias_name}")
        self.closed = False
        self._schema_validated = False
        # On the root binding, committed states that follow one another by
        # Library visits alone (#2517), so they differ in `library_visit` only.
        # Replaced whole, never changed, so another thread reads one true run.
        self._visit_run: tuple[DatabaseState, ...] = ()
        # Set by a caller whose transaction ended in a failure it could not
        # settle: `close` then leaves a journal it finds, with the alias it
        # belongs to, for the next opted-in open to roll back.
        self.keep_journal = False
        # On the root binding: the committed state a full consistency check
        # passed at, moved on over this process's own commits, and when that
        # check started (#2654). No other SQLite commit moves it on. An edit in
        # place that another program makes outside SQLite can show by its new
        # time stamp alone. So one made during a commit of ours that moves the
        # change counter (its stamp is taken as the commit's), one made within
        # the same step of a coarse file clock as that commit (same stamp), one
        # made through a memory map onto an already dirty page (it gets none)
        # and one whose stamp is put back are not seen until the next full
        # check, at most 15 minutes later. None whenever no
        # check answers, and the next write then checks in full. `_checking` is
        # the check that started last and has not finished: only that one may
        # be kept.
        self._checked: tuple[DatabaseState, float] | None = None
        self._checking: tuple[DatabaseState, float] | None = None
        self._check_lock = threading.Lock()

    @classmethod
    def create(
        cls,
        path: Path,
        descriptor: int,
        authority: object | None = None,
        *,
        recover_stale: Callable[[int, int, Callable[[], None]], None] | None = None,
    ) -> "_LinuxDatabaseBinding":
        if fcntl is None:
            raise MetadataReportError("database private binding is unavailable")
        absolute = path.absolute()
        if not absolute.name:
            raise MetadataReportError("database path is invalid")
        directory_chain: _LinuxDirectoryChain | None = None
        alias_name: str | None = None
        locked = False
        succeeded = False
        try:
            directory_chain = _LinuxDirectoryChain.open(absolute.parent)
            parent_descriptor = directory_chain.parent_descriptor
            _require_owner_only_database_parent(os.fstat(parent_descriptor))
            expected = os.fstat(descriptor)
            expected_identity = (expected.st_dev, expected.st_ino)
            if authority is None:
                try:
                    fcntl.flock(parent_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as error:
                    raise DatabaseInUse(
                        "database private binding is unavailable"
                    ) from error
                locked = True
            elif type(authority) is not cls:
                raise MetadataReportError("database authority changed")
            else:
                authority.require_current()
                if (
                    authority.closed
                    or authority.configured_name != absolute.name
                    or authority.expected_identity != expected_identity
                    or authority.directory_chain.identities[-1]
                    != directory_chain.identities[-1]
                ):
                    raise MetadataReportError("database authority changed")
            _require_named_identity(parent_descriptor, absolute.name, expected_identity)
            _reject_database_sidecars_in_directory(parent_descriptor, absolute.name)
            if authority is None:
                if recover_stale is None:
                    _reject_stale_private_binding(parent_descriptor, expected_identity)
                else:

                    def current() -> None:
                        assert directory_chain is not None
                        current_parent = directory_chain.open_current_parent()
                        try:
                            _require_owner_only_database_parent(
                                os.fstat(current_parent)
                            )
                            _require_named_identity(
                                current_parent, absolute.name, expected_identity
                            )
                            _reject_database_sidecars_in_directory(
                                current_parent, absolute.name
                            )
                        finally:
                            os.close(current_parent)

                    recover_stale(parent_descriptor, descriptor, current)
            elif recover_stale is not None:
                raise MetadataReportError("database recovery authority is invalid")
            for _ in range(8):
                candidate = f".metadata-report-binding-{secrets.token_hex(16)}.sqlite"
                try:
                    os.link(
                        absolute.name,
                        candidate,
                        src_dir_fd=parent_descriptor,
                        dst_dir_fd=parent_descriptor,
                        follow_symlinks=False,
                    )
                except FileExistsError:
                    continue
                alias_name = candidate
                break
            if alias_name is None:
                raise MetadataReportError("database private binding is unavailable")
            _require_named_identity(parent_descriptor, alias_name, expected_identity)
            binding = cls(
                absolute.name,
                descriptor,
                directory_chain,
                alias_name,
                expected_identity,
                locked,
                authority if type(authority) is cls else None,
            )
            succeeded = True
            return binding
        except MetadataReportError:
            raise
        except (OSError, ValueError) as error:
            raise MetadataReportError(
                "database private binding is unavailable"
            ) from error
        finally:
            if alias_name is not None and directory_chain is not None and not succeeded:
                try:
                    os.unlink(
                        alias_name,
                        dir_fd=directory_chain.parent_descriptor,
                    )
                except OSError:
                    pass
            if not succeeded:
                if locked and directory_chain is not None:
                    try:
                        fcntl.flock(
                            directory_chain.parent_descriptor,
                            fcntl.LOCK_UN,
                        )
                    except OSError:
                        pass
                if directory_chain is not None:
                    directory_chain.close()

    def require_current(self) -> None:
        if self.closed:
            raise MetadataReportError("database authority changed")
        if self.authority is not None:
            self.authority.require_current()
        current_parent = self.directory_chain.open_current_parent()
        try:
            _require_owner_only_database_parent(os.fstat(current_parent))
            _require_named_identity(
                current_parent,
                self.configured_name,
                self.expected_identity,
            )
            _reject_database_sidecars_in_directory(current_parent, self.configured_name)
        finally:
            os.close(current_parent)

    def committed_state(self) -> DatabaseState | None:
        """Read the file's change counter and identity, or None if it cannot.

        It names the state a connection reads only while that connection holds
        a SQLite lock: a shared or reserved lock keeps every commit out of the
        file. Only writes made through SQLite are covered: bytes put into the
        file in place, at a counter SQLite has already read, are not, and
        SQLite's own reads are wrong then too. Only a rollback-journal file
        moves its counter by one at each commit that changes it, and only in
        the normal locking mode, which every connection here keeps.
        """
        if self.closed:
            return None
        try:
            information = os.fstat(self.descriptor)
            header = os.pread(self.descriptor, 28, 0)
        except OSError:
            return None
        if len(header) != 28 or header[18:20] != b"\x01\x01":
            return None
        return (
            int.from_bytes(header[24:28], "big"),
            information.st_dev,
            information.st_ino,
            information.st_size,
            information.st_mtime_ns,
        )

    @property
    def _root(self) -> "_LinuxDatabaseBinding":
        return self if self.authority is None else self.authority._root

    def record_library_visit(self, before: DatabaseState | None) -> None:
        """Note that a visit's commit alone moved the file on from `before`.

        `before` was read under that transaction's write lock, so its commit is
        the next one, and the caller knows that it changed the file, which
        moves the counter by one. A counter one higher therefore says that no
        other commit has followed; any other, a wrapped one included, leaves
        the visit unrecorded.
        """
        after = self.committed_state()
        if before is None or after is None or after[0] != before[0] + 1:
            return
        root = self._root
        run = root._visit_run
        if run[-1:] != (before,):
            run = (before,)
        root._visit_run = (*run, after)[-_VISIT_RUN_LIMIT:]

    def only_library_visits_between(
        self, one: DatabaseState | None, other: DatabaseState | None
    ) -> bool:
        """Whether two different states are proved to differ by visits alone."""
        run = self._root._visit_run
        return one != other and one in run and other in run

    def start_full_check(self) -> tuple[DatabaseState, float] | None:
        """Drop the kept check and note the state and time a new one starts at.

        None says that one of them cannot be read: that check answers for the
        write that asked for it and for no other.
        """
        root = self._root
        with root._check_lock:
            root._checked = root._checking = None
            try:
                state, at = self.committed_state(), _elapsed()
            except Exception:
                return None
            if state is None:
                return None
            root._checking = state, at
            return root._checking

    def finish_full_check(
        self, started: tuple[DatabaseState, float] | None, *, passed: bool
    ) -> None:
        """Keep a passed check if nothing has changed the file since it began.

        A later check, already running, answers instead of this one. A check
        that did not pass also drops whatever another check has kept or may
        still keep.
        """
        root = self._root
        with root._check_lock:
            if not passed:
                root._checked = root._checking = None
            elif started is not None and root._checking is started:
                root._checking = None
                with contextlib.suppress(Exception):
                    if self.committed_state() == started[0]:
                        root._checked = started

    @property
    def keeps_full_check(self) -> bool:
        """Whether a passed check is kept, so a commit has one to move on."""
        return self._root._checked is not None

    def record_own_commit(
        self, before: DatabaseState, alone: Callable[[], bool]
    ) -> None:
        """Move the kept check on over a commit this process just made.

        `before` is the state the commit was made on. `alone` says that no
        other connection has committed since that state was read. It is asked
        after the new state is read, so another program's commit is never
        taken as part of this one. Bytes written into the file outside SQLite
        since `before` are, when the commit moved the change counter. A commit
        that left the counter alone wrote nothing, so no difference is its own.
        The check keeps its own start time.
        """
        after = self.committed_state()
        if after is None or after[0] == before[0] or not alone():
            return
        root = self._root
        with root._check_lock:
            if root._checked is not None and root._checked[0] == before:
                root._checked = after, root._checked[1]

    def full_check_holds(self) -> bool:
        """Whether the kept check still answers for the file as it is now.

        Any doubt answers no, and the caller then checks in full.
        """
        checked = self._root._checked
        if checked is None:
            return False
        try:
            if not 0 <= _elapsed() - checked[1] < _FULL_CHECK_SECONDS:
                return False
            self.require_current()
            _require_named_identity(
                self.parent_descriptor, self.alias_name, self.expected_identity
            )
            return self.committed_state() == checked[0]
        except Exception:
            return False

    def borrows_schema_validation(self) -> bool:
        """Return whether the live root authority admitted this exact inode."""
        if self.authority is None:
            return False
        self.authority.require_current()
        return self.authority._schema_validated

    def mark_schema_validated(self) -> None:
        """Attest schema admission only after the full validator succeeds."""
        self.require_current()
        self._schema_validated = True

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        failure: OSError | None = None
        kept = False
        for suffix in ("-journal", "-wal", "-shm"):
            name = f"{self.alias_name}{suffix}"
            try:
                information = os.stat(
                    name,
                    dir_fd=self.parent_descriptor,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                continue
            except OSError as error:
                failure = failure or error
                continue
            if (
                not stat.S_ISREG(information.st_mode)
                or information.st_uid != os.geteuid()
            ):
                failure = failure or OSError("unsafe private database artifact")
                continue
            if suffix == "-journal" and self.keep_journal and information.st_size:
                # A rollback that did not finish: deleting its journal would
                # leave the database half rolled back.
                kept = True
                continue
            try:
                os.unlink(name, dir_fd=self.parent_descriptor)
            except OSError as error:
                failure = failure or error
        if not kept:
            try:
                _require_named_identity(
                    self.parent_descriptor,
                    self.alias_name,
                    self.expected_identity,
                )
                os.unlink(self.alias_name, dir_fd=self.parent_descriptor)
            except (OSError, MetadataReportError) as error:
                failure = failure or OSError(str(error))
        try:
            os.close(self.descriptor)
        except OSError as error:
            failure = failure or error
        if self.owns_lock:
            try:
                fcntl.flock(self.parent_descriptor, fcntl.LOCK_UN)
            except OSError as error:
                failure = failure or error
        try:
            self.directory_chain.close()
        except MetadataReportError as error:
            failure = failure or OSError(str(error))
        if failure is not None:
            raise MetadataReportError(
                "database private binding cleanup failed"
            ) from failure


class _PortableDatabaseAuthority:
    """Attest that this process holds an admitted root over one inode.

    Off Linux there is no private alias and no parent lock, so a dependent open
    has no descriptor to inherit.  It presents this instead: the inode the root
    was admitted over, plus that root's schema admission.  The authority knows
    nothing about sidecars -- whoever holds it is a sibling of a live writer,
    so the rollback journal it may see belongs to that writer's transaction.
    """

    def __init__(
        self, configured_path: Path, expected_identity: tuple[int, int]
    ) -> None:
        self.configured_path = configured_path.absolute()
        self.expected_identity = expected_identity
        self.closed = False
        self._schema_validated = False

    def require_current(self) -> None:
        if self.closed:
            raise MetadataReportError("database authority changed")
        try:
            information = self.configured_path.lstat()
        except OSError as error:
            raise MetadataReportError("database authority changed") from error
        if (
            not stat.S_ISREG(information.st_mode)
            or (information.st_dev, information.st_ino) != self.expected_identity
        ):
            raise MetadataReportError("database authority changed")

    def borrows_schema_validation(self) -> bool:
        """Return whether this live root authority admitted this exact inode."""
        self.require_current()
        return self._schema_validated

    def mark_schema_validated(self) -> None:
        """Attest schema admission only after the full validator succeeded."""
        self.require_current()
        self._schema_validated = True

    def close(self) -> None:
        self.closed = True


class _BoundConnection(sqlite3.Connection):
    """A connection whose own commits move the kept full check on (#2654).

    `commit` is the one place that does so. A raw `COMMIT`, an autocommitted
    statement or a `VACUUM` is not followed, and costs the next write a full
    check.
    """

    # Set only by `open_repository`; every other database is not followed.
    binding: _LinuxDatabaseBinding | None = None

    def _data_version(self) -> int:
        """A number that moves only when another connection has committed.

        `total_changes` and the change counter cannot say whose commit it was:
        an update that changes nothing raises the first and leaves the second.
        """
        return cast(int, self.execute("PRAGMA data_version").fetchone()[0])

    def _before_commit(
        self,
    ) -> tuple[_LinuxDatabaseBinding, int, DatabaseState] | None:
        binding = self.binding
        if binding is None or not binding.keeps_full_check:
            return None
        try:
            # The version first: without a write lock another program may commit
            # between the two reads, and must then be in the state or move the
            # version, never in the version alone.
            version = self._data_version()
            before = binding.committed_state()
        except Exception:
            return None
        return None if before is None else (binding, version, before)

    def commit(self) -> None:
        """Commit, then record the commit as this process's own if proved.

        Nothing the record does can change what the commit did or raised; a
        commit it cannot prove is left unrecorded.
        """
        followed = self._before_commit()
        super().commit()
        if followed is not None:
            binding, version, before = followed
            with contextlib.suppress(Exception):
                binding.record_own_commit(
                    before, lambda: self._data_version() == version
                )


def _connect_bound(
    path: Path,
    descriptor: int,
    preconnect: Callable[[], None] | None = None,
    *,
    cross_thread: bool = False,
    allow_rollback_journal: bool = False,
) -> _BoundConnection:
    absolute = str(path.absolute())
    uri = f"file:{quote(absolute, safe='/')}?mode=rw"
    _reject_database_sidecars(path, allow_rollback_journal=allow_rollback_journal)
    if preconnect is not None:
        preconnect()
    connection = sqlite3.connect(
        uri,
        uri=True,
        isolation_level=None,
        check_same_thread=not cross_thread,
        factory=_BoundConnection,
    )
    try:
        _validate_connection_binding(connection, path, descriptor)
        return connection
    except Exception:
        connection.close()
        raise


def _reject_database_sidecars(
    path: Path, *, allow_rollback_journal: bool = False
) -> None:
    suffixes = (
        ("-wal", "-shm") if allow_rollback_journal else ("-journal", "-wal", "-shm")
    )
    for suffix in suffixes:
        sidecar = Path(f"{path}{suffix}")
        try:
            sidecar.lstat()
        except FileNotFoundError:
            continue
        except OSError as error:
            raise MetadataReportError(
                "database recovery state is unavailable"
            ) from error
        raise MetadataReportError("database recovery state is unsupported")


def _reject_database_sidecars_in_directory(
    parent_descriptor: int, basename: str
) -> None:
    for suffix in ("-journal", "-wal", "-shm"):
        try:
            os.stat(
                f"{basename}{suffix}",
                dir_fd=parent_descriptor,
                follow_symlinks=False,
            )
        except FileNotFoundError:
            continue
        except OSError as error:
            raise MetadataReportError(
                "database recovery state is unavailable"
            ) from error
        raise MetadataReportError("database recovery state is unsupported")


def _reject_stale_private_binding(
    parent_descriptor: int, expected_identity: tuple[int, int]
) -> None:
    prefix = ".metadata-report-binding-"
    suffix = ".sqlite"
    try:
        names = os.listdir(parent_descriptor)
        for name in names:
            token = name.removeprefix(prefix).removesuffix(suffix)
            if (
                not name.startswith(prefix)
                or not name.endswith(suffix)
                or len(token) != 32
                or any(value not in "0123456789abcdef" for value in token)
            ):
                continue
            information = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
            if (information.st_dev, information.st_ino) == expected_identity:
                raise MetadataReportError("database recovery state is unsupported")
    except MetadataReportError:
        raise
    except OSError as error:
        raise MetadataReportError("database recovery state is unavailable") from error


def _require_named_identity(
    parent_descriptor: int,
    name: str,
    expected_identity: tuple[int, int],
) -> None:
    try:
        information = os.stat(
            name,
            dir_fd=parent_descriptor,
            follow_symlinks=False,
        )
    except OSError as error:
        raise MetadataReportError("database pathname changed while opening") from error
    if (
        not stat.S_ISREG(information.st_mode)
        or (
            information.st_dev,
            information.st_ino,
        )
        != expected_identity
    ):
        raise MetadataReportError("database pathname changed while opening")


def _require_protected_directory_entry(
    parent: os.stat_result, entry: os.stat_result
) -> None:
    effective_user = os.geteuid()
    if parent.st_uid not in (0, effective_user):
        raise MetadataReportError("database parent path is not protected")
    writable_by_others = parent.st_mode & 0o022
    sticky = parent.st_mode & stat.S_ISVTX
    if writable_by_others and (not sticky or entry.st_uid != effective_user):
        raise MetadataReportError("database parent path is not protected")


def _require_owner_only_database_parent(
    information: os.stat_result,
) -> None:
    if (
        not stat.S_ISDIR(information.st_mode)
        or information.st_uid != os.geteuid()
        or information.st_mode & 0o077
    ):
        raise MetadataReportError("database parent directory is not owner-only")


def _validate_delete_mode_header(descriptor: int) -> None:
    try:
        header = os.pread(descriptor, 20, 0)
    except OSError as error:
        raise MetadataReportError("database header is unavailable") from error
    if (
        len(header) != 20
        or header[:16] != b"SQLite format 3\x00"
        or header[18:20] != b"\x01\x01"
    ):
        raise MetadataReportError("database recovery mode is unsupported")


def _validate_connection_binding(
    connection: sqlite3.Connection,
    path: Path,
    descriptor: int,
) -> None:
    expected = os.fstat(descriptor)
    expected_identity = (expected.st_dev, expected.st_ino)
    rows = connection.execute("PRAGMA database_list").fetchall()
    if (
        len(rows) != 1
        or len(rows[0]) != 3
        or rows[0][0] != 0
        or rows[0][1] != "main"
        or type(rows[0][2]) is not str
        or not rows[0][2]
        or not os.path.isabs(rows[0][2])
    ):
        raise MetadataReportError("database connection identity is unavailable")
    verification = -1
    try:
        verification = os.open(
            rows[0][2],
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
        connected = os.fstat(verification)
        if (
            not stat.S_ISREG(connected.st_mode)
            or (
                connected.st_dev,
                connected.st_ino,
            )
            != expected_identity
        ):
            raise MetadataReportError("database pathname changed while opening")
    except OSError as error:
        raise MetadataReportError("database pathname changed while opening") from error
    finally:
        if verification >= 0:
            os.close(verification)
    try:
        requested = path.lstat()
    except OSError as error:
        raise MetadataReportError("database pathname changed while opening") from error
    if (
        not stat.S_ISREG(requested.st_mode)
        or (
            requested.st_dev,
            requested.st_ino,
        )
        != expected_identity
    ):
        raise MetadataReportError("database pathname changed while opening")


def _unlink_created(path: Path, expected: tuple[int, int]) -> None:
    try:
        information = path.lstat()
        if (
            stat.S_ISREG(information.st_mode)
            and (
                information.st_dev,
                information.st_ino,
            )
            == expected
        ):
            path.unlink()
    except OSError:
        pass


@contextmanager
def _journal_applied_copy(path: Path, scratch: Path) -> Iterator[Path]:
    """Copy `path` and any `-journal` or `-wal` file beside it into the new
    owner-only directory `scratch`, which is removed on exit. After an
    error, a failed removal is ignored so the error is the one raised.

    Opening the copy read-write applies a hot journal to the copy, never to
    `path`: decide on the copy, and let SQLite roll back the original only
    when the copy proved it should (#2202). Each source is opened without
    following a link and must be a regular file.
    """
    os.mkdir(scratch, 0o700)
    try:
        copy = scratch / path.name
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        for suffix in ("", "-journal", "-wal"):
            try:
                reader = open(  # noqa: SIM115 - closed by the `with` below
                    f"{path}{suffix}", "rb", opener=lambda name, _: os.open(name, flags)
                )
            except FileNotFoundError:
                if not suffix:
                    raise
                continue
            with reader, open(f"{copy}{suffix}", "xb") as writer:
                if not stat.S_ISREG(os.fstat(reader.fileno()).st_mode):
                    raise OSError("database copy source is not a regular file")
                shutil.copyfileobj(reader, writer)
        yield copy
    except BaseException:
        # A failed removal must not hide why the copy failed; a scratch
        # directory left behind is removed at a later start.
        with contextlib.suppress(OSError):
            shutil.rmtree(scratch)
        raise
    shutil.rmtree(scratch)


def _other_cache_schema(
    connection: sqlite3.Connection,
    expected: tuple[tuple[str, str, str | None], ...],
) -> bool:
    """Whether a private cache's objects, sorted by type and name, are not
    `expected`; a file with none is another schema too.

    Shared by each cache's open and the container's check before the server
    starts (#2244). A failed read raises `sqlite3.Error`.
    """
    objects = connection.execute(
        "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
    ).fetchall()
    return tuple(tuple(value) for value in objects) != expected


def _open_private_cache(
    path: Path,
    statements: tuple[str, ...],
    expected: tuple[tuple[str, str, str | None], ...],
    refused: str,
) -> sqlite3.Connection:
    """Open or create one exact-schema private cache file, or refuse it.

    The provider-answer, reviewer-answer and cover-download stores (ADR-0101,
    ADR-0112, ADR-0113) share these rules: an absent file is created
    owner-only from `statements`, an existing one must be the owner's regular
    `0600` delete-journal file whose UTF-8 `sqlite_master` is exactly
    `expected` (sorted by type and name), and anything else raises
    `MetadataReportError(refused)` unchanged. An existing owner's `0600` file
    of no bytes, left by a crash before the first commit, is made as if
    absent (#2244). A file this call created is removed again when it fails.
    No integrity check runs: each row proves its own when it is read.
    """
    connection: sqlite3.Connection | None = None
    descriptor = -1
    created: tuple[int, int] | None = None
    try:
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        if not nofollow:
            raise MetadataReportError(refused)
        flags = os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | nofollow
        exists = os.path.lexists(path)
        descriptor = (
            os.open(path, flags)
            if exists
            else os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        )
        information = os.fstat(descriptor)
        if not exists:
            created = (information.st_dev, information.st_ino)
        if (
            not stat.S_ISREG(information.st_mode)
            or information.st_uid != os.geteuid()
            or information.st_mode & 0o077
        ):
            raise MetadataReportError(refused)
        # Only the mode this call creates a file with marks a crash's leftover.
        empty = (
            exists
            and information.st_size == 0
            and stat.S_IMODE(information.st_mode) == 0o600
        )
        if exists and not empty:
            _validate_delete_mode_header(descriptor)
        connection = _connect_bound(
            path,
            descriptor,
            cross_thread=True,
            allow_rollback_journal=exists,
        )
        if connection.execute("PRAGMA journal_mode").fetchone() != ("delete",):
            raise MetadataReportError(refused)
        # Every bound a read applies is in UTF-8 bytes.
        if connection.execute("PRAGMA encoding").fetchone() != ("UTF-8",):
            raise MetadataReportError(refused)
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA busy_timeout=1000")
        if created is not None or empty:
            connection.execute("BEGIN IMMEDIATE")
            try:
                # An empty file another open has made since is left to the
                # schema check below.
                if connection.execute(
                    "SELECT count(*) FROM sqlite_master"
                ).fetchone() == (0,):
                    for statement in statements:
                        connection.execute(statement)
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        if _other_cache_schema(connection, expected):
            raise MetadataReportError(refused)
        return connection
    except (MetadataReportError, OSError, sqlite3.Error, UnicodeError) as error:
        # UnicodeError: SQLite's complaint about a damaged schema quotes it,
        # and the quoted bytes need not be UTF-8.
        if connection is not None:
            connection.close()
        if created is not None:
            _unlink_created(path, created)
        if isinstance(error, MetadataReportError):
            raise
        raise MetadataReportError(refused) from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _verified(
    payload_digest: object, payload_bytes: object, stored: object, limit: int
) -> bytes | None:
    """Inflate one cache row's stored value within its stated length of at
    most `limit` bytes and check its SHA-256, or refuse it (None)."""
    if (
        type(stored) is not bytes
        or type(payload_bytes) is not int
        or not 1 <= payload_bytes <= limit
    ):
        return None
    inflater = zlib.decompressobj()
    try:
        body = inflater.decompress(stored, payload_bytes + 1)
    except zlib.error:
        return None
    if (
        not inflater.eof
        or inflater.unconsumed_tail
        or inflater.unused_data
        or len(body) != payload_bytes
        or hashlib.sha256(body).hexdigest() != payload_digest
    ):
        return None
    return body
