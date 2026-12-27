"""The reviewer's answers kept for reuse, on their own private SQLite database.

Preparation asks this store before it sends a reviewer request (#2150,
ADR-0112). Each row is one answer a task admitted, keyed by the task and a
digest of the question it answered. The store holds no request text, header
or credential: only the compressed answer, its SHA-256 and length, and the
time it was kept.

The file follows ADR-0101's provider-answer store exactly: an absent file is
created owner-only with the exact schema, the exact current schema is
accepted, and anything else is refused without mutation. Each row proves its
own integrity when it is read, and one that fails is deleted and treated as
never kept. Losing the file costs only requests, so nothing here fails a
preparation: every fault is a miss or a skipped write and one value-free
event.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import time
import zlib
from collections.abc import Iterator
from pathlib import Path

from mechanical_librarian.adapters.persistence.binding import (
    _open_private_cache,
    _other_cache_schema,
    _verified,
)
from mechanical_librarian.application.failure_diagnostics import (
    emit_reviewer_answer_fault,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.reviewer_answers import ReviewerAnswerTask

# The stored (compressed) bytes the store keeps before it removes the answers
# kept longest ago; a 10,000-work library is estimated at tens of MB.
MAX_STORE_BYTES = 512 * 1024**2
# The largest answer a task admits: the description reply cap and the cover
# observation result cap.
MAX_PAYLOAD_BYTES = 65_536
# The most a compressed answer of that size can occupy; a longer stored value
# was not written here and is refused before it is read into memory.
_MAX_STORED_BYTES = MAX_PAYLOAD_BYTES + 1024
_LATEST_STORED_AT_US = 253_402_300_799_999_999
_TABLE_SQL = (
    "CREATE TABLE reviewer_answers ("
    "task TEXT NOT NULL CHECK(task IN ('description_rewrite','cover_observation',"
    "'cover_taste_judge')), "
    "key TEXT NOT NULL CHECK(length(key)=64 AND key NOT GLOB '*[^0-9a-f]*'), "
    "stored_at_us INTEGER NOT NULL CHECK(stored_at_us BETWEEN 0 AND 253402300799999999), "
    "payload_digest TEXT NOT NULL CHECK(length(payload_digest)=64 AND payload_digest NOT GLOB '*[^0-9a-f]*'), "
    "payload_bytes INTEGER NOT NULL CHECK(payload_bytes BETWEEN 1 AND 65536), "
    "payload BLOB NOT NULL, "
    "stored_bytes INTEGER NOT NULL CHECK(stored_bytes=length(payload)), "
    "PRIMARY KEY(task,key)) STRICT, WITHOUT ROWID"
)
# Covering, so the size sum and the oldest-first removal never read a payload.
_INDEX_SQL = (
    "CREATE INDEX reviewer_answers_by_age "
    "ON reviewer_answers(stored_at_us,stored_bytes)"
)
_EXPECTED_OBJECTS = (
    ("index", "reviewer_answers_by_age", _INDEX_SQL),
    ("table", "reviewer_answers", _TABLE_SQL),
)
_REFUSED = "reviewer answer database is unavailable or incompatible"
# Every text value a read brings out is bounded in bytes first: a CHECK's
# length() stops at a NUL, and a file written elsewhere is not bound by its
# CHECKs. A row whose digest is out of bounds reads as damaged; one whose name
# is out of bounds is never selected for removal, so its value never leaves
# SQLite.
_GET = (
    "SELECT stored_at_us,"
    "CASE WHEN length(CAST(payload_digest AS BLOB))=64 THEN payload_digest END,"
    "payload_bytes,CASE WHEN length(payload)<=? THEN payload END "
    "FROM reviewer_answers WHERE task=? AND key=?"
)
# One page of a task's answers by the primary key; a row whose key is out of
# bounds is never selected, so its value never leaves SQLite.
_KEPT = (
    "SELECT key,stored_at_us,"
    "CASE WHEN length(CAST(payload_digest AS BLOB))=64 THEN payload_digest END,"
    "payload_bytes,CASE WHEN length(payload)<=? THEN payload END "
    "FROM reviewer_answers WHERE task=? AND key>? "
    "AND length(CAST(key AS BLOB))=64 ORDER BY key LIMIT 256"
)
_DELETE_READ = (
    "DELETE FROM reviewer_answers WHERE task=? AND key=? "
    "AND (payload_digest=? OR length(CAST(payload_digest AS BLOB))<>64)"
)
_TOTAL = "SELECT coalesce(sum(stored_bytes),0) FROM reviewer_answers"
_DELETE_MALFORMED = (
    "DELETE FROM reviewer_answers "
    "WHERE length(CAST(task AS BLOB))>32 OR length(CAST(key AS BLOB))<>64"
)
_OLDEST = (
    "SELECT task,key,stored_bytes FROM reviewer_answers "
    "WHERE length(CAST(task AS BLOB))<=32 AND length(CAST(key AS BLOB))=64 "
    "ORDER BY stored_at_us LIMIT 64"
)


def _prune(connection: sqlite3.Connection) -> None:
    """Remove the answers kept longest ago until the store is under its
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
                raise sqlite3.DatabaseError("reviewer answer store over its ceiling")
            return
        for kind, held, size in oldest:
            if excess <= 0:
                break
            connection.execute(
                "DELETE FROM reviewer_answers WHERE task=? AND key=?", (kind, held)
            )
            excess -= size


class SQLiteReviewerAnswerStore:
    """Read and keep the reviewer's answers; never raise into a preparation."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._lock = threading.RLock()

    @classmethod
    def open(cls, path: Path) -> SQLiteReviewerAnswerStore:
        """Open or create the exact-current store at ``path``, or refuse it."""
        return cls(
            _open_private_cache(
                path, (_TABLE_SQL, _INDEX_SQL), _EXPECTED_OBJECTS, _REFUSED
            )
        )

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def get(self, task: ReviewerAnswerTask, key: str) -> str | None:
        """Return one verified answer, or None for a miss. A hit writes nothing."""
        # The lock is held through any rollback, so no other caller on this
        # connection sees a write that is about to be undone.
        with self._lock:
            try:
                row = self._connection.execute(
                    _GET, (_MAX_STORED_BYTES, task, key)
                ).fetchone()
                if row is None:
                    return None
                stored_at_us, payload_digest, payload_bytes, stored = row
                body = _verified(
                    payload_digest, payload_bytes, stored, MAX_PAYLOAD_BYTES
                )
                if (
                    body is not None
                    and type(stored_at_us) is int
                    and 0 <= stored_at_us <= _LATEST_STORED_AT_US
                ):
                    try:
                        return body.decode("utf-8")
                    except UnicodeDecodeError:
                        pass
                self._connection.execute("BEGIN IMMEDIATE")
                self._connection.execute(_DELETE_READ, (task, key, payload_digest))
                self._connection.execute("COMMIT")
            except (sqlite3.Error, ValueError, TypeError):
                self._rollback()
                emit_reviewer_answer_fault(task, "read_failed")
                return None
            except BaseException:
                self._rollback()
                raise
        emit_reviewer_answer_fault(task, "row_corrupt")
        return None

    def kept(self, task: ReviewerAnswerTask) -> Iterator[tuple[int, str, str]]:
        """Every verified answer `task` holds, by key, 256 to a read.

        It writes nothing: a row that fails its check is skipped, and `get`
        deletes it when it is asked for. A failed read ends the answers with
        one event.
        """
        after = ""
        while True:
            with self._lock:
                try:
                    rows = self._connection.execute(
                        _KEPT, (_MAX_STORED_BYTES, task, after)
                    ).fetchall()
                except (sqlite3.Error, ValueError, TypeError):
                    emit_reviewer_answer_fault(task, "read_failed")
                    return
            for key, stored_at_us, payload_digest, payload_bytes, stored in rows:
                body = _verified(
                    payload_digest, payload_bytes, stored, MAX_PAYLOAD_BYTES
                )
                if (
                    body is None
                    or type(stored_at_us) is not int
                    or not 0 <= stored_at_us <= _LATEST_STORED_AT_US
                ):
                    continue
                try:
                    document = body.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                yield stored_at_us, key, document
            if len(rows) < 256:
                return
            after = rows[-1][0]

    def put(self, task: ReviewerAnswerTask, key: str, document: str) -> None:
        """Keep one admitted answer under `key`.

        It replaces the one held: writes run one at a time under the store's
        lock, so the last one written is the newest answer, a Retry's
        included, whatever the wall clock says (ADR-0112 s6). Its time never
        moves back, so a clock stepped back does not bring its removal
        forward. An answer over the row bound is not kept. The answers kept
        longest ago are then removed until the store is under its ceiling; a
        write that cannot get it there is not kept.
        """
        with self._lock:
            try:
                body = document.encode("utf-8")
                if not 1 <= len(body) <= MAX_PAYLOAD_BYTES:
                    return
                stored = zlib.compress(body)
                values = (
                    task,
                    key,
                    time.time_ns() // 1000,
                    hashlib.sha256(body).hexdigest(),
                    len(body),
                    stored,
                    len(stored),
                )
                self._connection.execute("BEGIN IMMEDIATE")
                self._connection.execute(
                    "INSERT INTO reviewer_answers(task,key,stored_at_us,"
                    "payload_digest,payload_bytes,payload,stored_bytes) "
                    "VALUES(?,?,?,?,?,?,?) ON CONFLICT(task,key) DO UPDATE SET "
                    "stored_at_us=max(excluded.stored_at_us,"
                    "reviewer_answers.stored_at_us),"
                    "payload_digest=excluded.payload_digest,"
                    "payload_bytes=excluded.payload_bytes,payload=excluded.payload,"
                    "stored_bytes=excluded.stored_bytes",
                    values,
                )
                _prune(self._connection)
                self._connection.execute("COMMIT")
            except (sqlite3.Error, UnicodeError):
                self._rollback()
                emit_reviewer_answer_fault(task, "write_failed")
            except BaseException:
                self._rollback()
                raise

    def discard(self, task: ReviewerAnswerTask, key: str, document: str) -> None:
        """Remove the kept answer its task refused, `document`, unless another
        answer has replaced it since it was read."""
        with self._lock:
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                self._connection.execute(
                    "DELETE FROM reviewer_answers "
                    "WHERE task=? AND key=? AND payload_digest=?",
                    (task, key, hashlib.sha256(document.encode("utf-8")).hexdigest()),
                )
                self._connection.execute("COMMIT")
            except (sqlite3.Error, UnicodeError):
                self._rollback()
                emit_reviewer_answer_fault(task, "write_failed")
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
    """Whether the reviewer-answer database's objects are not this build's.

    Shared with the container's check before the server starts (#2244). A
    failed read raises `sqlite3.Error`.
    """
    return _other_cache_schema(connection, _EXPECTED_OBJECTS)


def open_reviewer_answer_store(path: Path) -> SQLiteReviewerAnswerStore | None:
    """Open the store, or degrade to live requests with one value-free event."""
    try:
        return SQLiteReviewerAnswerStore.open(path)
    except MetadataReportError:
        emit_reviewer_answer_fault(None, "unavailable")
        return None


__all__ = [
    "MAX_PAYLOAD_BYTES",
    "MAX_STORE_BYTES",
    "SQLiteReviewerAnswerStore",
    "open_reviewer_answer_store",
]
