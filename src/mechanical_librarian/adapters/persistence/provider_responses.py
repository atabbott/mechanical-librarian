"""Provider answers kept for reuse, on their own private SQLite database.

A metadata adapter asks this store before it asks a provider (#1064,
ADR-0101). Each row is one success body a provider returned and a clean
observation accepted, keyed by the adapter kind and a digest of the request
that produced it. The store holds no request text, header or credential:
only the compressed body, its SHA-256 and length, and the time it was fetched.

The file follows the private stores' rules: an absent file is created
owner-only with the exact schema, the exact current schema is accepted, and
anything else is refused without mutation. Unlike the other stores it runs no
integrity check at open, which would read every payload: each row proves its
own integrity when it is read, and a row that fails is deleted and treated as
never stored. Losing the file costs only requests, so nothing here ever fails
a preparation: every fault is a miss or a skipped commit and one value-free
event.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import zlib
from pathlib import Path

from mechanical_librarian.adapters.persistence.binding import (
    _open_private_cache,
    _other_cache_schema,
    _verified,
)
from mechanical_librarian.application.failure_diagnostics import emit_provider_events
from mechanical_librarian.application.metadata_report import MetadataReportError

# The stored payload bytes the store keeps before it removes the answers
# fetched longest ago; a full 10,000-item library is estimated at about a
# quarter of it.
MAX_STORE_BYTES = 2 * 1024**3
# The largest body any adapter may accept (the configured per-response bound's
# ceiling).
MAX_PAYLOAD_BYTES = 262_144
# The most a compressed body of that size can occupy: zlib adds a few bytes
# for each 16 KiB it cannot shrink, far under this margin. A longer stored
# value was not written here and is refused before it is read into memory.
_MAX_STORED_BYTES = MAX_PAYLOAD_BYTES + 1024
# The last microsecond of 9999-12-31, the latest time a report can name.
_LATEST_FETCHED_AT_US = 253_402_300_799_999_999
_TABLE_SQL = (
    "CREATE TABLE provider_responses ("
    "adapter TEXT NOT NULL CHECK(adapter IN ('audible_catalog','audiosilo','audnexus',"
    "'google_books','hardcover','inventaire','itunes_search','open_library')), "
    "digest TEXT NOT NULL CHECK(length(digest)=64 AND digest NOT GLOB '*[^0-9a-f]*'), "
    "fetched_at_us INTEGER NOT NULL CHECK(fetched_at_us BETWEEN 0 AND 253402300799999999), "
    "payload_digest TEXT NOT NULL CHECK(length(payload_digest)=64 AND payload_digest NOT GLOB '*[^0-9a-f]*'), "
    "payload_bytes INTEGER NOT NULL CHECK(payload_bytes BETWEEN 1 AND 262144), "
    "payload BLOB NOT NULL, "
    "stored_bytes INTEGER NOT NULL CHECK(stored_bytes=length(payload)), "
    "PRIMARY KEY(adapter,digest)) STRICT, WITHOUT ROWID"
)
# Covering, so the size sum and the oldest-first removal never read a payload.
_INDEX_SQL = (
    "CREATE INDEX provider_responses_by_age "
    "ON provider_responses(fetched_at_us,stored_bytes)"
)
_EXPECTED_OBJECTS = (
    ("index", "provider_responses_by_age", _INDEX_SQL),
    ("table", "provider_responses", _TABLE_SQL),
)
_REFUSED = "provider response database is unavailable or incompatible"
# Text values a read brings out are bounded in bytes first, as in the
# reviewer-answer store (reviewer_answers.py).
_GET = (
    "SELECT fetched_at_us,"
    "CASE WHEN length(CAST(payload_digest AS BLOB))=64 THEN payload_digest END,"
    "payload_bytes,CASE WHEN length(payload)<=? THEN payload END "
    "FROM provider_responses WHERE adapter=? AND digest=?"
)
_DELETE_READ = (
    "DELETE FROM provider_responses WHERE adapter=? AND digest=? "
    "AND (payload_digest=? OR length(CAST(payload_digest AS BLOB))<>64)"
)
_TOTAL = "SELECT coalesce(sum(stored_bytes),0) FROM provider_responses"
_DELETE_MALFORMED = (
    "DELETE FROM provider_responses "
    "WHERE length(CAST(adapter AS BLOB))>32 OR length(CAST(digest AS BLOB))<>64"
)
_OLDEST = (
    "SELECT adapter,digest,stored_bytes FROM provider_responses "
    "WHERE length(CAST(adapter AS BLOB))<=32 AND length(CAST(digest AS BLOB))=64 "
    "ORDER BY fetched_at_us LIMIT 64"
)


def _fault(fault: str, adapter: str | None = None) -> None:
    emit_provider_events(
        lambda: (
            {
                "event": "provider_response_store",
                "level": "warning",
                "store_fault": fault,
                **({} if adapter is None else {"adapter": adapter}),
            },
        )
    )


def _prune(connection: sqlite3.Connection) -> None:
    """Remove the answers fetched longest ago until the store is under its
    ceiling, inside the caller's transaction. Rows whose names are out of
    bounds are removed in SQLite once nothing else is left; a store still
    over the ceiling then raises, so the write is rolled back."""
    (total,) = connection.execute(_TOTAL).fetchone()
    excess = total - MAX_STORE_BYTES
    while excess > 0:
        oldest = connection.execute(_OLDEST).fetchall()
        if not oldest:
            connection.execute(_DELETE_MALFORMED)
            (total,) = connection.execute(_TOTAL).fetchone()
            if total > MAX_STORE_BYTES:
                raise sqlite3.DatabaseError("provider response store over its ceiling")
            return
        for kind, key, size in oldest:
            if excess <= 0:
                break
            connection.execute(
                "DELETE FROM provider_responses WHERE adapter=? AND digest=?",
                (kind, key),
            )
            excess -= size


class SQLiteProviderResponseStore:
    """Read and keep provider answers; never raise into a provider dispatch."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._lock = threading.RLock()

    @classmethod
    def open(cls, path: Path) -> SQLiteProviderResponseStore:
        """Open or create the exact-current store at ``path``, or refuse it."""
        return cls(
            _open_private_cache(
                path, (_TABLE_SQL, _INDEX_SQL), _EXPECTED_OBJECTS, _REFUSED
            )
        )

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def get(self, adapter: str, digest: str) -> tuple[bytes, int] | None:
        """Return one verified body and its fetch time, or None for a miss."""
        with self._lock:
            try:
                row = self._connection.execute(
                    _GET, (_MAX_STORED_BYTES, adapter, digest)
                ).fetchone()
                if row is None:
                    return None
                fetched_at_us, payload_digest, payload_bytes, stored = row
                body = _verified(
                    payload_digest, payload_bytes, stored, MAX_PAYLOAD_BYTES
                )
                if (
                    body is not None
                    and type(fetched_at_us) is int
                    and 0 <= fetched_at_us <= _LATEST_FETCHED_AT_US
                ):
                    return body, fetched_at_us
                self._connection.execute("BEGIN IMMEDIATE")
                self._connection.execute(
                    _DELETE_READ, (adapter, digest, payload_digest)
                )
                self._connection.execute("COMMIT")
            except (sqlite3.Error, ValueError, TypeError):
                self._rollback()
                _fault("read_failed", adapter)
                return None
            except BaseException:
                self._rollback()
                raise
        _fault("row_corrupt", adapter)
        return None

    def commit(self, adapter: str, rows: tuple[tuple[str, int, bytes], ...]) -> None:
        """Keep one clean observation's answers as `(digest, fetched_at_us, body)`.

        An answer replaces the one held for its request unless that one was
        fetched later, so an observation that finishes late cannot undo a
        newer one. The answers fetched longest ago are then removed until the
        store is under its ceiling.
        """
        if not rows:
            return
        values = []
        for digest, fetched_at_us, body in rows:
            stored = zlib.compress(body)
            values.append(
                (
                    adapter,
                    digest,
                    fetched_at_us,
                    hashlib.sha256(body).hexdigest(),
                    len(body),
                    stored,
                    len(stored),
                )
            )
        with self._lock:
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                self._connection.executemany(
                    "INSERT INTO provider_responses(adapter,digest,fetched_at_us,"
                    "payload_digest,payload_bytes,payload,stored_bytes) "
                    "VALUES(?,?,?,?,?,?,?) ON CONFLICT(adapter,digest) DO UPDATE SET "
                    "fetched_at_us=excluded.fetched_at_us,"
                    "payload_digest=excluded.payload_digest,"
                    "payload_bytes=excluded.payload_bytes,payload=excluded.payload,"
                    "stored_bytes=excluded.stored_bytes "
                    "WHERE excluded.fetched_at_us>=provider_responses.fetched_at_us",
                    values,
                )
                _prune(self._connection)
                self._connection.execute("COMMIT")
            except sqlite3.Error:
                self._rollback()
                _fault("write_failed", adapter)
            except BaseException:
                self._rollback()
                raise

    def discard(
        self, adapter: str, digest: str, *, fetched_by_us: int | None = None
    ) -> None:
        """Remove one held answer that no longer stands for its request.

        With `fetched_by_us`, an answer fetched later is left, so an
        observation that finishes late cannot undo a newer one.
        """
        with self._lock:
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                self._connection.execute(
                    "DELETE FROM provider_responses WHERE adapter=? AND digest=? "
                    "AND (? IS NULL OR fetched_at_us<=?)",
                    (adapter, digest, fetched_by_us, fetched_by_us),
                )
                self._connection.execute("COMMIT")
            except sqlite3.Error:
                self._rollback()
                _fault("write_failed", adapter)
            except BaseException:
                self._rollback()
                raise

    def _rollback(self) -> None:
        try:
            with self._lock:
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass


def other_schema(connection: sqlite3.Connection) -> bool:
    """Whether the provider-response database's objects are not this build's.

    Shared with the container's check before the server starts (#2244). A
    failed read raises `sqlite3.Error`.
    """
    return _other_cache_schema(connection, _EXPECTED_OBJECTS)


def open_provider_response_store(path: Path) -> SQLiteProviderResponseStore | None:
    """Open the store, or degrade to live requests with one value-free event."""
    try:
        return SQLiteProviderResponseStore.open(path)
    except MetadataReportError:
        _fault("unavailable")
        return None


__all__ = [
    "MAX_PAYLOAD_BYTES",
    "MAX_STORE_BYTES",
    "SQLiteProviderResponseStore",
    "open_provider_response_store",
]
