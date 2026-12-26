"""The private SQLite file that holds Activity's facts (ADR-0117).

This module owns only the file: its exact schema, its header, and the rules
for opening, refusing and discarding it. What the file means, and when a fact
in it may be served, is `activity_facts`' concern.

The file follows the private caches' open rules (`_open_private_cache`): an
absent file is created owner-only (`0600`) with the exact schema and a
delete journal, and an existing one must be exactly that. Its header names the
file's format, the build that wrote it (a digest of the installed package's
Python files and of the Python and SQLite it runs on) and the application
database's ledger binding (`ledger_meta`). A file that is refused or whose
header differs is discarded and made again once; a second failure leaves the
store disabled for the process, and Activity answers from the canonical path.
The file is never repaired and never authority: every fact in it is checked
again before it is served.

A new file is filled by a start-up check that changes most of its pages many
times over. Until that check ends the file has no rollback journal and is not
synced, so each page reaches the disk about once (#2856). Such a file cannot be
rolled back and is worth nothing after a crash, so its header says it is not
``complete``, and a file found that way is discarded like any other refused one.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import stat
import sys
from functools import cache
from pathlib import Path

import mechanical_librarian
from mechanical_librarian.adapters.persistence.binding import (
    _open_private_cache,
)
from mechanical_librarian.application.metadata_report import MetadataReportError

# The file's own format; a build that changes the tables below changes it,
# and the build digest changes with any build anyway.
FORMAT = 4
_REFUSED = "activity fact file is unavailable or incompatible"
# Ledger binding: the application database's `ledger_meta` row, without its
# singleton column. A file made from another binding is discarded.
Binding = tuple[int, int, int, str]

_TABLES_SQL = (
    "CREATE TABLE header ("
    "singleton INTEGER NOT NULL PRIMARY KEY CHECK(singleton=1), "
    "format INTEGER NOT NULL, build BLOB NOT NULL, "
    "ledger_format_version INTEGER NOT NULL, derived_epoch INTEGER NOT NULL, "
    "derived_version INTEGER NOT NULL, derived_schema_digest TEXT NOT NULL, "
    "version INTEGER NOT NULL, "
    "complete INTEGER NOT NULL CHECK(complete IN (0,1))) STRICT, WITHOUT ROWID",
    # The canonical order is the key: newest first, then event id descending,
    # then kind and identity ascending, each compared as UTF-8 bytes. The
    # search text lies in that order beside it, so a search is one pass over
    # neighbouring pages rather than a lookup for each event.
    "CREATE TABLE facts_order ("
    "occurred_at INTEGER NOT NULL, event_id BLOB NOT NULL, kind BLOB NOT NULL, "
    "identity BLOB NOT NULL, event_type TEXT NOT NULL, search BLOB NOT NULL, "
    "PRIMARY KEY(occurred_at,event_id,kind,identity)) STRICT, WITHOUT ROWID",
    # A rowid table: SQLite stores rows this large about a third as densely
    # WITHOUT ROWID, as the key is all that is looked up.
    "CREATE TABLE fact_documents ("
    "kind BLOB NOT NULL, identity BLOB NOT NULL, document BLOB NOT NULL, "
    "digest BLOB NOT NULL, UNIQUE(kind,identity)) STRICT",
    "CREATE TABLE witnesses ("
    "source TEXT NOT NULL, key BLOB NOT NULL, digest BLOB NOT NULL, "
    "PRIMARY KEY(source,key)) STRICT, WITHOUT ROWID",
    # A witness (source, key) depends on (dependency, dependency_key).
    "CREATE TABLE edges ("
    "dependency TEXT NOT NULL, dependency_key BLOB NOT NULL, "
    "source TEXT NOT NULL, key BLOB NOT NULL, "
    "PRIMARY KEY(dependency,dependency_key,source,key)) STRICT, WITHOUT ROWID",
    # A witness (source, key) also answers to (alias, alias_key).
    "CREATE TABLE aliases ("
    "source TEXT NOT NULL, key BLOB NOT NULL, "
    "alias TEXT NOT NULL, alias_key BLOB NOT NULL, "
    "PRIMARY KEY(source,key,alias,alias_key)) STRICT, WITHOUT ROWID",
    "CREATE TABLE witness_candidates ("
    "source TEXT NOT NULL, key BLOB NOT NULL, kind BLOB NOT NULL, "
    "identity BLOB NOT NULL, "
    "PRIMARY KEY(source,key,kind,identity)) STRICT, WITHOUT ROWID",
    "CREATE TABLE marks ("
    "source TEXT NOT NULL PRIMARY KEY, max_rowid INTEGER NOT NULL, "
    "row_count INTEGER NOT NULL) STRICT, WITHOUT ROWID",
    # A table read from the application database's change numbers: the
    # highest number and the table's row count at its last read (#2108). Kept
    # apart from `marks`, so neither is ever read as the other.
    "CREATE TABLE change_marks ("
    "source TEXT NOT NULL PRIMARY KEY, change_number INTEGER NOT NULL, "
    "row_count INTEGER NOT NULL) STRICT, WITHOUT ROWID",
    # A pending candidate's fact is absent; `grouping` orders the steps that
    # project them so one review case's candidates are projected together.
    "CREATE TABLE pending ("
    "kind BLOB NOT NULL, identity BLOB NOT NULL, grouping BLOB NOT NULL, "
    "PRIMARY KEY(kind,identity)) STRICT, WITHOUT ROWID",
)
_INDEXES_SQL = (
    "CREATE INDEX aliases_by_alias ON aliases(alias,alias_key)",
    "CREATE INDEX edges_by_witness ON edges(source,key)",
    # Unique, so a candidate has one order row and a second can never be
    # stored or served twice.
    "CREATE UNIQUE INDEX facts_order_by_candidate ON facts_order(kind,identity)",
    # The order without its search text, which a page or a count that searches
    # for nothing reads instead of the table.
    "CREATE INDEX facts_order_unsearched ON "
    "facts_order(occurred_at,event_id,kind,identity,event_type)",
    "CREATE INDEX pending_by_grouping ON pending(grouping,kind,identity)",
    "CREATE INDEX witness_candidates_by_candidate ON witness_candidates(kind,identity)",
)


def _table_name(statement: str) -> str:
    return statement.split()[2]


def _index_name(statement: str) -> tuple[str, str]:
    words = statement.split()
    if words[1] == "UNIQUE":
        words.pop(1)
    return words[2], words[4].split("(")[0]


EXPECTED_OBJECTS: tuple[tuple[str, str, str | None], ...] = tuple(
    sorted(
        [("table", _table_name(sql), sql) for sql in _TABLES_SQL]
        + [("index", _index_name(sql)[0], sql) for sql in _INDEXES_SQL]
        # The UNIQUE constraint's own index, which SQLite names and keeps no
        # statement for.
        + [("index", "sqlite_autoindex_fact_documents_1", None)]
    )
)


@cache
def build_digest() -> bytes:
    """SHA-256 over the installed package's Python files, once per process.

    Files are taken in order of their path relative to the package, and each
    contributes its path and its own SHA-256, so a renamed, added, removed or
    changed module names another build. `__version__` is the same in every
    build, so it cannot. The Python and SQLite versions come first: search
    text is case-folded by Python's Unicode tables and events are rendered
    with SQLite's JSON functions, so a new runtime names another build too.
    """
    root = Path(mechanical_librarian.__file__).resolve().parent
    digest = hashlib.sha256()
    for runtime in (sys.version, sqlite3.sqlite_version):
        encoded = runtime.encode("utf-8", "surrogateescape")
        digest.update(len(encoded).to_bytes(4, "big") + encoded)
    for path in sorted(
        root.rglob("*.py"), key=lambda item: item.relative_to(root).as_posix()
    ):
        relative = path.relative_to(root).as_posix().encode("utf-8", "surrogateescape")
        digest.update(len(relative).to_bytes(4, "big") + relative)
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.digest()


def ledger_binding(connection: sqlite3.Connection) -> Binding | None:
    """Read the application database's ledger binding in the caller's snapshot."""
    try:
        rows = connection.execute(
            "SELECT ledger_format_version,derived_epoch,derived_version,"
            "derived_schema_digest FROM ledger_meta"
        ).fetchall()
    except sqlite3.Error:
        return None
    if len(rows) != 1:
        return None
    version, epoch, derived, digest = rows[0]
    if (
        type(version) is not int
        or type(epoch) is not int
        or type(derived) is not int
        or type(digest) is not str
        or len(digest) != 64
        or digest.strip("0123456789abcdef")
    ):
        return None
    return version, epoch, derived, digest


def _header_statement(binding: Binding) -> str:
    version, epoch, derived, digest = binding
    # Every value is an integer or a lowercase hex digest, checked above, so
    # the literal cannot carry SQL.
    return (
        "INSERT INTO header VALUES(1,"
        f"{FORMAT},X'{build_digest().hex()}',{int(version)},{int(epoch)},"
        f"{int(derived)},'{digest}',0,0)"
    )


def _header_current(
    connection: sqlite3.Connection, binding: Binding, complete: int
) -> bool:
    rows = connection.execute(
        "SELECT format,build,ledger_format_version,derived_epoch,derived_version,"
        "derived_schema_digest,typeof(version),complete FROM header"
    ).fetchall()
    return rows == [(FORMAT, build_digest(), *binding, "integer", complete)]


def _holds_bytes(path: Path) -> bool:
    try:
        return os.lstat(path).st_size > 0
    except FileNotFoundError:
        return False


def begin_filling(connection: sqlite3.Connection) -> None:
    """Write a file that is not complete without a journal and without syncs.

    From here a transaction that fails cannot be rolled back: the file must
    be discarded.
    """
    connection.execute("PRAGMA synchronous=OFF")
    if connection.execute("PRAGMA journal_mode=OFF").fetchone() != ("off",):
        raise sqlite3.DatabaseError("activity fact file keeps a journal")


def end_filling(connection: sqlite3.Connection) -> None:
    """Journal and sync the file again, before it is marked complete.

    The transaction that marks it syncs the whole file before its journal is
    removed, so a file that says it is complete has reached the disk.
    """
    if connection.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
        raise sqlite3.DatabaseError("activity fact file keeps no journal")
    connection.execute("PRAGMA synchronous=FULL")


def sync(path: Path) -> None:
    """Send what the file holds to the disk, without holding up its readers."""
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _open_once(path: Path, binding: Binding) -> sqlite3.Connection:
    # Only the file made here may be filled; one left part-filled is refused.
    kept = _holds_bytes(path)
    connection = _open_private_cache(
        path,
        (*_TABLES_SQL, *_INDEXES_SQL, _header_statement(binding)),
        EXPECTED_OBJECTS,
        _REFUSED,
    )
    try:
        if not _header_current(connection, binding, int(kept)):
            raise MetadataReportError(_REFUSED)
    except (MetadataReportError, sqlite3.Error):
        connection.close()
        raise
    return connection


def discard(path: Path) -> bool:
    """Remove the file and its sidecars; return whether nothing is left.

    Only `path` and its `-journal`, `-wal` and `-shm` names are touched, the
    sidecars first, and each only while it is a regular file or a link:
    never a directory or anything else, and never a link's target.
    """
    for name in (f"{path}-journal", f"{path}-wal", f"{path}-shm", str(path)):
        try:
            information = os.lstat(name)
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if not (stat.S_ISREG(information.st_mode) or stat.S_ISLNK(information.st_mode)):
            return False
        try:
            os.unlink(name)
        except FileNotFoundError:
            continue
        except OSError:
            return False
    return True


def open_fact_file(path: Path, binding: Binding) -> sqlite3.Connection | None:
    """Open the exact-current file, or discard it and make it once again.

    Returns None when the second attempt fails too, or when the file cannot
    be discarded; the store is then disabled for the process.
    """
    for attempt in range(2):
        try:
            return _open_once(path, binding)
        except (MetadataReportError, OSError, sqlite3.Error):
            if attempt or not discard(path):
                return None
    return None


__all__ = [
    "EXPECTED_OBJECTS",
    "FORMAT",
    "Binding",
    "begin_filling",
    "build_digest",
    "discard",
    "end_filling",
    "ledger_binding",
    "open_fact_file",
    "sync",
]
