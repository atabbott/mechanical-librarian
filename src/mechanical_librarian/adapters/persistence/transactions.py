"""One re-entrant SQLite transaction scope shared by every persistence module.

The scope owns begin, commit, and rollback mechanics and nothing else. It never
translates an exception. Acquisition cleanup re-raises the exact original
object; every caller keeps its own error identity and translation surface.
An unproven accepted boundary revokes its physical connection before
serialization is released; if revocation itself cannot be proven,
serialization stays held.

An outermost scope uses a real transaction; a scope entered while the connection
is already in a transaction uses a ``SAVEPOINT`` instead, so a nested repository
call can fail and undo only its own work rather than committing or discarding an
enclosing caller's partial writes.
"""

from __future__ import annotations

import sqlite3
import sys
from _thread import RLock
from collections.abc import Callable
from functools import wraps
from types import TracebackType
from typing import TYPE_CHECKING, Concatenate, ParamSpec, Protocol, TypeVar, cast

from mechanical_librarian.application.operation_admission import OperationAdmission

if TYPE_CHECKING:
    from mechanical_librarian.adapters.persistence.binding import _LinuxDatabaseBinding

_T = TypeVar("_T")

# Opened by a report's publication before it writes the report, inside its own
# transaction. A reading that keeps the current report rolls back to it, so
# the new report leaves nothing behind (#2684, ADR-0102).
REPORT_SAVEPOINT = "unread_report"


class _RecursionDepth(Protocol):
    def _recursion_count(self) -> int: ...


class _SerializationLock:
    """Expose this thread's exact recursion depth around one RLock acquire.

    CPython's pinned ``_thread.RLock`` has no public depth observer. Keeping its
    private observer here lets acquisition cleanup balance only the increment
    accepted by this invocation; callers never infer ownership by releasing.
    """

    __slots__ = ("_lock",)

    def __init__(self, lock: RLock) -> None:
        self._lock = lock

    def depth(self) -> int:
        return cast(_RecursionDepth, self._lock)._recursion_count()

    def acquire(self) -> None:
        self._lock.acquire()

    def try_acquire(self) -> bool:
        return self._lock.acquire(blocking=False)

    def release(self) -> None:
        self._lock.release()

    def __enter__(self) -> None:
        self.acquire()

    def __exit__(self, *_args: object) -> None:
        self.release()


def sqlite_busy(error: sqlite3.Error) -> bool:
    """Report whether a SQLite failure is busy or locked contention.

    Any extended code whose primary byte is ``SQLITE_BUSY`` (5) or
    ``SQLITE_LOCKED`` (6) counts. An error built without a SQLite code, or
    carrying anything but an integer, is never contention (#2024).
    """
    code = getattr(error, "sqlite_errorcode", None)
    return type(code) is int and code & 0xFF in (5, 6)


def database_revision(connection: sqlite3.Connection) -> tuple[int, int] | None:
    """What moves with every change this connection or another commits; None
    when it cannot be read. A rollback does not move it back."""
    try:
        row = connection.execute("PRAGMA data_version").fetchone()
        return None if row is None else (row[0], connection.total_changes)
    except sqlite3.Error:
        return None


def released_plain_busy(error: BaseException, scope: TransactionScope) -> bool:
    """Whether a failure is plain ``SQLITE_BUSY`` after a proven release.

    Only a scope that no longer owns a transaction, on a connection outside
    any, leaves the database exactly as it was. Any other code, an extended
    busy code, or a release that cannot be read is not (#2463, #2466).
    """
    if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
        return False
    try:
        return not scope.started and not scope._connection.in_transaction
    except sqlite3.Error:
        return False


def plain_busy_cause(error: BaseException) -> bool:
    """Whether the first SQLite failure behind ``error`` is plain ``SQLITE_BUSY``.

    For an attempt whose own connection is already closed, however its reads
    wrapped the failure (#2963).
    """
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        if isinstance(current, sqlite3.Error):
            return getattr(current, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def _deny_sqlite(*_args: object) -> int:
    return sqlite3.SQLITE_DENY


def _shutdown_connection(connection: sqlite3.Connection) -> bool:
    """Boundedly release one physical SQLite authority."""
    for _attempt in range(2):
        try:
            connection.close()
            return True
        except BaseException:
            pass
    return False


def _revoke_connection(connection: sqlite3.Connection) -> bool:
    """Close or physically poison a connection before authority is released."""
    if _shutdown_connection(connection):
        return True
    try:
        connection.set_authorizer(_deny_sqlite)
        return True
    except BaseException:
        return False


def _release_lock_increment(
    lock: _SerializationLock, prior_depth: int
) -> tuple[bool, BaseException | None]:
    """Balance this invocation's increment and retain its first release fault."""
    failure: BaseException | None = None
    for _attempt in range(2):
        try:
            depth = lock.depth()
        except BaseException as error:
            return False, failure or error
        if depth == prior_depth:
            return True, failure
        if depth != prior_depth + 1:
            return False, failure
        try:
            lock.release()
        except BaseException as error:
            failure = failure or error
    try:
        return lock.depth() == prior_depth, failure
    except BaseException as error:
        return False, failure or error


def _acquire_lock_increment(lock: _SerializationLock) -> int:
    """Acquire one recursion increment or balance it before preserving failure."""
    prior_depth = lock.depth()
    try:
        lock.acquire()
    except BaseException as error:
        try:
            accepted = lock.depth() == prior_depth + 1
        except BaseException:
            accepted = False
        if accepted:
            _release_lock_increment(lock, prior_depth)
        raise error from None
    return prior_depth


def _missing_savepoint(error: BaseException, savepoint: str) -> bool:
    return isinstance(error, sqlite3.OperationalError) and str(error) == (
        f"no such savepoint: {savepoint}"
    )


def _unwind_outer(
    connection: sqlite3.Connection,
) -> tuple[bool, BaseException | None]:
    failure: BaseException | None = None
    for _attempt in range(2):
        try:
            if not connection.in_transaction:
                return True, failure
        except BaseException as error:
            failure = failure or error
        try:
            connection.rollback()
        except BaseException as error:
            failure = failure or error
        try:
            if not connection.in_transaction:
                return True, failure
        except BaseException as error:
            failure = failure or error
    return False, failure


def _unwind_savepoint(
    connection: sqlite3.Connection,
    savepoint: str,
    *,
    missing_before_rollback_is_clean: bool,
) -> tuple[bool, BaseException | None]:
    failure: BaseException | None = None
    rollback_clean = False
    for _attempt in range(2):
        try:
            connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            rollback_clean = True
            break
        except BaseException as error:
            if _missing_savepoint(error, savepoint):
                return missing_before_rollback_is_clean, failure or error
            failure = failure or error
    if not rollback_clean:
        return False, failure
    for _attempt in range(2):
        try:
            connection.execute(f"RELEASE SAVEPOINT {savepoint}")
            return True, failure
        except BaseException as error:
            if _missing_savepoint(error, savepoint):
                return True, failure
            failure = failure or error
    return False, failure


def _query_only_transaction_ended(connection: sqlite3.Connection) -> bool:
    """Report that SQLite itself ended a query-only connection's transaction.

    A full disk or an I/O fault makes SQLite roll back the whole transaction,
    every savepoint with it. Elsewhere a missing savepoint may hide an
    enclosing caller's lost writes; a query-only connection held none, so the
    ended transaction is its proven clean state (#2249).
    """
    try:
        return not connection.in_transaction and connection.execute(
            "PRAGMA query_only"
        ).fetchone() == (1,)
    except BaseException:
        return False


class LocalOperationLease:
    """Retain one admission and physical-owner increment across raw transactions."""

    def __init__(
        self, admission: OperationAdmission | None, lock: _SerializationLock | None
    ) -> None:
        self._admission = admission
        self._lock = lock
        self._depth = 0
        self._held = False

    def acquire(self) -> None:
        if self._admission is not None:
            self._admission.acquire()
        depth_known = self._lock is None
        try:
            if self._lock is not None:
                self._depth = self._lock.depth()
                depth_known = True
                _acquire_lock_increment(self._lock)
        except BaseException:
            balanced = self._lock is None
            if self._lock is not None and depth_known:
                try:
                    balanced = self._lock.depth() == self._depth
                except BaseException:
                    pass
            if balanced and self._admission is not None:
                self._admission.release()
            raise
        self._held = True

    def try_acquire(self) -> bool:
        """Take admission and the physical owner only if neither must be waited for."""
        if self._admission is not None and not self._admission.try_acquire():
            return False
        if self._lock is not None:
            self._depth = self._lock.depth()
            if not self._lock.try_acquire():
                if self._admission is not None:
                    self._admission.release()
                return False
        self._held = True
        return True

    def release(self) -> None:
        if not self._held:
            return
        failure = None
        if self._lock is not None:
            balanced, failure = _release_lock_increment(self._lock, self._depth)
            if not balanced:
                if failure is not None:
                    raise failure from None
                raise RuntimeError("transaction serialization release failed")
        self._held = False
        if self._admission is not None:
            self._admission.release()
        if failure is not None:
            raise failure from None


class TransactionScope:
    """Own one transaction or savepoint over a shared connection."""

    __slots__ = (
        "_connection",
        "_admission",
        "_admitted",
        "_savepoint",
        "_deferred",
        "_lock",
        "_lock_depth",
        "_nested",
        "_savepoint_only",
        "_started",
    )

    def __init__(
        self,
        connection: sqlite3.Connection,
        savepoint: str,
        *,
        deferred: bool = False,
        savepoint_only: bool = False,
        serialization_lock: RLock | _SerializationLock | None = None,
        admission: OperationAdmission | None = None,
    ) -> None:
        self._admission = admission
        self._admitted = False
        self._connection = connection
        self._savepoint = f"{savepoint}_{id(self):x}"
        self._deferred = deferred
        self._savepoint_only = savepoint_only
        self._lock = (
            serialization_lock
            if serialization_lock is None
            or isinstance(serialization_lock, _SerializationLock)
            else _SerializationLock(serialization_lock)
        )
        self._nested = False
        self._lock_depth = 0
        self._started = False

    @property
    def started(self) -> bool:
        """Report whether this scope currently owns a transaction or savepoint."""
        return self._started

    @property
    def nested(self) -> bool:
        """Report whether this scope owns a savepoint boundary."""
        return self._nested

    def begin(self) -> None:
        """Start this scope, using a savepoint when nested or explicitly required."""
        lock_depth = 0
        lock_acquired = False
        boundary_issued = False
        failure: BaseException | None = None
        try:
            if self._admission is not None:
                self._admission.acquire()
                self._admitted = True
            if self._lock is not None:
                lock_depth = _acquire_lock_increment(self._lock)
                self._lock_depth = lock_depth
                lock_acquired = True
            self._nested = self._savepoint_only or self._connection.in_transaction
            boundary_issued = True
            if self._nested:
                self._connection.execute(f"SAVEPOINT {self._savepoint}")
            elif self._deferred:
                self._connection.execute("BEGIN")
            else:
                self._connection.execute("BEGIN IMMEDIATE")
        except BaseException as error:
            failure = error
            cleanup_proven, _cleanup_error = (
                (True, None)
                if not boundary_issued
                else (
                    _unwind_savepoint(
                        self._connection,
                        self._savepoint,
                        missing_before_rollback_is_clean=True,
                    )
                    if self._nested
                    else _unwind_outer(self._connection)
                )
            )
            authority_releasable = cleanup_proven or _revoke_connection(
                self._connection
            )
            if self._lock is not None and lock_acquired and authority_releasable:
                balanced, _release_error = _release_lock_increment(
                    self._lock, lock_depth
                )
                authority_releasable = balanced
            if authority_releasable:
                self._release_admission()
        if failure is not None:
            raise failure from None
        self._started = True

    def __enter__(self) -> TransactionScope:
        """Begin; the block commits on success and rolls back on any failure."""
        self.begin()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        # The hand-written form this replaces: ``try: begin(); ...; commit()``
        # then ``except BaseException: rollback(); raise``. A failing commit is
        # rolled back too, and rollback still sees the failure as the exception
        # being handled, so it never replaces it.
        if error is not None:
            self.rollback()
            return
        try:
            self.commit()
        except BaseException:
            self.rollback()
            raise

    def commit(self, *, after_commit: Callable[[], None] | None = None) -> None:
        """Release this scope's writes, committing only when outermost.

        The scope stays open until the statement succeeds, so a failing commit
        still reaches its call site's own ``except`` block with a live scope to
        roll back -- exactly as the hand-rolled ``commit()``/``rollback()`` pair
        behaved before.
        """
        if not self._started:
            return
        callback_error: BaseException | None = None
        if self._nested:
            self._connection.execute(f"RELEASE SAVEPOINT {self._savepoint}")
        else:
            self._connection.commit()
            if after_commit is not None:
                try:
                    after_commit()
                except BaseException as error:
                    callback_error = error
        balanced = True
        release_error: BaseException | None = None
        if self._lock is not None:
            balanced, release_error = _release_lock_increment(
                self._lock, self._lock_depth
            )
        if not balanced:
            if release_error is not None and not isinstance(release_error, Exception):
                raise release_error from None
            raise RuntimeError("transaction serialization release failed") from None
        self._started = False
        self._release_admission()
        if callback_error is not None:
            raise callback_error from None
        if release_error is not None and not isinstance(release_error, Exception):
            raise release_error from None

    def rollback(self) -> None:
        """Undo this scope's writes, leaving any enclosing transaction intact."""
        if not self._started:
            return
        original = sys.exception()
        cleanup_proven, cleanup_error = (
            _unwind_savepoint(
                self._connection,
                self._savepoint,
                missing_before_rollback_is_clean=False,
            )
            if self._nested
            else _unwind_outer(self._connection)
        )
        authority_releasable = (
            cleanup_proven
            or (self._nested and _query_only_transaction_ended(self._connection))
            or _revoke_connection(self._connection)
        )
        release_error: BaseException | None = None
        if authority_releasable:
            if self._lock is not None:
                balanced, release_error = _release_lock_increment(
                    self._lock, self._lock_depth
                )
                if not balanced:
                    authority_releasable = False
            if authority_releasable:
                self._started = False
                self._release_admission()
        if original is not None:
            return
        if cleanup_error is not None and not isinstance(cleanup_error, Exception):
            raise cleanup_error from None
        if release_error is not None and not isinstance(release_error, Exception):
            raise release_error from None
        if cleanup_error is not None:
            raise cleanup_error from None
        if not authority_releasable:
            raise RuntimeError("transaction serialization release failed") from None

    def _release_admission(self) -> None:
        if self._admitted:
            assert self._admission is not None
            self._admitted = False
            self._admission.release()


class ConnectionScoped:
    """Share one SQLite connection and the scope factory over it.

    Every aggregate repository composes over one connection owned by one
    filesystem binding, so this carries both references and the one line that
    opens a scope on the connection, rather than repeating all three in each
    module.
    """

    def __init__(
        self,
        connection: sqlite3.Connection,
        binding: _LinuxDatabaseBinding | None = None,
        serialization_lock: RLock | _SerializationLock | None = None,
        admission: OperationAdmission | None = None,
    ) -> None:
        self._admission = admission
        self._connection = connection
        self._binding = binding
        self._serialization_lock = (
            serialization_lock
            if serialization_lock is None
            or isinstance(serialization_lock, _SerializationLock)
            else _SerializationLock(serialization_lock)
        )

    def bind_operation_admission(
        self, admission: OperationAdmission | None, serialization_lock: RLock
    ) -> None:
        """Bind the runtime coordinator and this physical connection's owner lock."""
        if self._connection.in_transaction:
            raise RuntimeError("cannot bind an active database transaction")
        self._admission = admission
        self._serialization_lock = _SerializationLock(serialization_lock)

    def _transaction(
        self, savepoint: str, *, deferred: bool = False
    ) -> TransactionScope:
        """Open one re-entrant scope over this repository's shared connection."""
        return TransactionScope(
            self._connection,
            savepoint,
            deferred=deferred,
            serialization_lock=self._serialization_lock,
            admission=self._admission,
        )

    def _operation_lease(self) -> LocalOperationLease:
        return LocalOperationLease(self._admission, self._serialization_lock)

    def _serialized(self, operation: Callable[[], _T]) -> _T:
        """Run one local operation with admission preceding physical ownership."""
        lease = self._operation_lease()
        lease.acquire()
        try:
            result = operation()
        except BaseException:
            try:
                lease.release()
            except BaseException:
                pass
            raise
        lease.release()
        return result


_Owner = TypeVar("_Owner", bound=ConnectionScoped)
_Parameters = ParamSpec("_Parameters")


def local_operation(
    operation: Callable[Concatenate[_Owner, _Parameters], _T],
) -> Callable[Concatenate[_Owner, _Parameters], _T]:
    """Declare a local-only operation whose admission precedes its connection lock."""

    @wraps(operation)
    def admitted(
        owner: _Owner, /, *args: _Parameters.args, **kwargs: _Parameters.kwargs
    ) -> _T:
        return owner._serialized(lambda: operation(owner, *args, **kwargs))

    return admitted
