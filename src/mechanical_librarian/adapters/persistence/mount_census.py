"""The book files seen on each media mount, and which of them Audiobookshelf
has not added, on their own private SQLite database (#1344, ADR-0121).

The file follows the private stores' rules (ADR-0101): an absent file is
created owner-only with the exact schema, the exact current schema is
accepted, and anything else is refused without mutation. It holds names,
sizes, modification times and device and inode numbers read from the mounts and
nothing decided from them, so losing it costs one more walk. A fault raises
`MetadataReportError`, which names no file.
"""

from __future__ import annotations

import secrets
import sqlite3
from collections.abc import Generator, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from mechanical_librarian.adapters.persistence.binding import (
    _open_private_cache,
    _other_cache_schema,
)
from mechanical_librarian.application.file_census import (
    CensusResult,
    FinishedWalk,
    WalkOutcome,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.file_census import CensusFile, Gap, SeenFile

MOUNT_CENSUS_SCHEMA = "mount-census-v1"
_SCHEMA_SQL = (
    "CREATE TABLE mount_census_schema ("
    f"version TEXT PRIMARY KEY CHECK(version='{MOUNT_CENSUS_SCHEMA}')) STRICT"
)
_WALKS_SQL = (
    "CREATE TABLE census_walks ("
    "walk_id INTEGER PRIMARY KEY, "
    "mount TEXT NOT NULL, "
    "state TEXT NOT NULL CHECK(state IN ('running','complete','partial','failed')), "
    "stopped_by TEXT CHECK(stopped_by IS NULL OR stopped_by IN ('entries','folders','depth','folder_entries','files','time','unreadable_root')), "
    "started_at INTEGER NOT NULL, "
    "finished_at INTEGER, "
    "files INTEGER NOT NULL DEFAULT 0, "
    "links INTEGER NOT NULL DEFAULT 0, "
    "hidden_folders INTEGER NOT NULL DEFAULT 0, "
    "unreadable_folders INTEGER NOT NULL DEFAULT 0, "
    "CHECK((state='running')=(finished_at IS NULL))) STRICT"
)
# At most one walk under way, one that failed and one that read the mount.
_ONE_WALK_SQL = (
    "CREATE UNIQUE INDEX census_one_walk ON census_walks(mount,"
    "CASE WHEN state='partial' THEN 'complete' ELSE state END)"
)
# Device and inode are unsigned 64-bit, past SQLite's signed integer.
_FILES_SQL = (
    "CREATE TABLE census_files ("
    "walk_id INTEGER NOT NULL REFERENCES census_walks(walk_id) ON DELETE CASCADE, "
    "path BLOB NOT NULL, "
    "size INTEGER NOT NULL CHECK(size>=0), "
    "mtime_ns INTEGER NOT NULL, "
    "seen_at INTEGER NOT NULL, "
    "device TEXT NOT NULL, "
    "inode TEXT NOT NULL, "
    "PRIMARY KEY(walk_id,path)) STRICT, WITHOUT ROWID"
)
_RESULTS_SQL = (
    "CREATE TABLE census_results ("
    "mount TEXT PRIMARY KEY, "
    "inputs TEXT NOT NULL, "
    "compared_at INTEGER NOT NULL, "
    "state TEXT NOT NULL CHECK(state IN ('ready','partial','unavailable','folder_mismatch')), "
    "added INTEGER NOT NULL, "
    "recent INTEGER NOT NULL, "
    "unknown INTEGER NOT NULL, "
    "gaps INTEGER NOT NULL, "
    "files INTEGER NOT NULL, "
    "links INTEGER NOT NULL, "
    "hidden_folders INTEGER NOT NULL, "
    "unreadable_folders INTEGER NOT NULL) STRICT, WITHOUT ROWID"
)
_GAPS_SQL = (
    "CREATE TABLE census_gaps ("
    "mount TEXT NOT NULL REFERENCES census_results(mount) ON DELETE CASCADE, "
    "ordinal INTEGER NOT NULL CHECK(ordinal>0), "
    "path BLOB NOT NULL, "
    "size INTEGER, "
    "reason TEXT NOT NULL CHECK(reason IN ('several_in_item','not_added','format_not_read','audiobooks_only','name_unreadable')), "
    "item_title TEXT, "
    "PRIMARY KEY(mount,ordinal)) STRICT, WITHOUT ROWID"
)
_STATEMENTS = (
    _SCHEMA_SQL,
    _WALKS_SQL,
    _ONE_WALK_SQL,
    _FILES_SQL,
    _RESULTS_SQL,
    _GAPS_SQL,
    f"INSERT INTO mount_census_schema VALUES('{MOUNT_CENSUS_SCHEMA}')",  # noqa: S608 - one fixed version
)
_EXPECTED_OBJECTS = (
    ("index", "census_one_walk", _ONE_WALK_SQL),
    ("index", "sqlite_autoindex_mount_census_schema_1", None),
    ("table", "census_files", _FILES_SQL),
    ("table", "census_gaps", _GAPS_SQL),
    ("table", "census_results", _RESULTS_SQL),
    ("table", "census_walks", _WALKS_SQL),
    ("table", "mount_census_schema", _SCHEMA_SQL),
)
_REFUSED = "mount census database is unavailable or incompatible"
_READ = "state IN ('complete','partial')"
# A file seen before as it is now keeps the time it was first seen; never a
# later one than now, so a clock that was ahead cannot hold a file back.
_ADD_FILE = (
    "INSERT INTO census_files"
    "(walk_id,path,size,mtime_ns,device,inode,seen_at) "
    "VALUES(?1,?2,?3,?4,?5,?6,min(?7,coalesce((SELECT held.seen_at "
    "FROM census_files held WHERE held.walk_id=?8 AND held.path=?2 "
    "AND held.size=?3 AND held.mtime_ns=?4 AND held.device=?5 AND held.inode=?6),?7))) "
    # A folder that changes while it is read can name a file twice.
    "ON CONFLICT(walk_id,path) DO NOTHING"
)
_WALK_COLUMNS = (
    "walk_id,finished_at,state,stopped_by,files,links,hidden_folders,unreadable_folders"
)


class SQLiteMountCensusStore:
    """One connection to the store, used and closed by the thread that opened
    it."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        connection.execute("PRAGMA foreign_keys=ON")

    def close(self) -> None:
        self._connection.close()

    def begin_walk(self, mount: str, started_at: int) -> int:
        """Record a walk before it opens a folder. It takes the place of one
        that was interrupted, whose files go, and whose number is not used
        again: a thread still blocked in that walk must keep nothing."""
        walk_id = secrets.randbits(62)
        with self._write():
            self._connection.execute(
                "DELETE FROM census_walks WHERE mount=? AND state='running'", (mount,)
            )
            self._connection.execute(
                "INSERT INTO census_walks(walk_id,mount,state,started_at) "
                "VALUES(?,?,'running',?)",
                (walk_id, mount, started_at),
            )
        return walk_id

    def add_files(
        self, walk_id: int, files: Iterable[CensusFile], seen_at: int
    ) -> bool:
        with self._write():
            row = self._connection.execute(
                "SELECT (SELECT held.walk_id FROM census_walks held "  # noqa: S608 - fixed predicate
                f"WHERE held.mount=walk.mount AND held.{_READ}) "
                "FROM census_walks walk WHERE walk.walk_id=? AND walk.state='running'",
                (walk_id,),
            ).fetchone()
            if row is None:
                return False
            self._connection.executemany(
                _ADD_FILE,
                [
                    (
                        walk_id,
                        file.path,
                        file.size,
                        file.mtime_ns,
                        str(file.device),
                        str(file.inode),
                        seen_at,
                        row[0],
                    )
                    for file in files
                ],
            )
        return True

    def finish_walk(self, walk_id: int, outcome: WalkOutcome, finished_at: int) -> bool:
        """End the walk; False once another has taken its place. One that read
        the mount replaces every earlier one. One that did not leaves the last
        that did, so its files keep the times they were first seen."""
        with self._write():
            row = self._connection.execute(
                "SELECT mount FROM census_walks WHERE walk_id=? AND state='running'",
                (walk_id,),
            ).fetchone()
            if row is None:
                return False
            self._connection.execute(
                "DELETE FROM census_walks WHERE mount=? AND walk_id<>? "
                "AND (state='failed' OR ?<>'failed')",
                (row[0], walk_id, outcome.state),
            )
            self._connection.execute(
                "UPDATE census_walks SET state=?,stopped_by=?,finished_at=?,files=?,"
                "links=?,hidden_folders=?,unreadable_folders=? WHERE walk_id=?",
                (
                    outcome.state,
                    outcome.stopped_by,
                    finished_at,
                    outcome.files,
                    outcome.links,
                    outcome.hidden_folders,
                    outcome.unreadable_folders,
                    walk_id,
                ),
            )
        return True

    def walking(self, mount: str) -> bool:
        with _refusing():
            return (
                self._connection.execute(
                    "SELECT 1 FROM census_walks WHERE mount=? AND state='running'",
                    (mount,),
                ).fetchone()
                is not None
            )

    def last_walk(self, mount: str) -> FinishedWalk | None:
        with _refusing():
            # A failed walk ended after the one whose files it left.
            row = self._connection.execute(
                f"SELECT {_WALK_COLUMNS} FROM census_walks WHERE mount=? "  # noqa: S608 - fixed columns and predicate
                "AND finished_at IS NOT NULL ORDER BY state='failed' DESC LIMIT 1",
                (mount,),
            ).fetchone()
        return (
            None if row is None else FinishedWalk(row[0], row[1], WalkOutcome(*row[2:]))
        )

    def files(self, walk_id: int) -> Iterator[SeenFile]:
        """The walk's files in path order."""
        with _refusing():
            for (
                path,
                size,
                mtime_ns,
                device,
                inode,
                seen_at,
            ) in self._connection.execute(
                "SELECT path,size,mtime_ns,device,inode,seen_at FROM census_files "
                "WHERE walk_id=? ORDER BY path",
                (walk_id,),
            ):
                yield SeenFile(
                    CensusFile(path, size, mtime_ns, int(device), int(inode)), seen_at
                )

    def result(self, mount: str) -> CensusResult | None:
        with _refusing():
            row = self._connection.execute(
                "SELECT inputs,compared_at,state,added,recent,unknown,gaps,files,links,"
                "hidden_folders,unreadable_folders "
                "FROM census_results WHERE mount=?",
                (mount,),
            ).fetchone()
        return None if row is None else CensusResult(*row)

    def keep_result(
        self, mount: str, result: CensusResult, gaps: Iterable[Gap]
    ) -> None:
        """Replace the mount's result and its files to check together."""
        with self._write():
            self._connection.execute(
                "DELETE FROM census_results WHERE mount=?", (mount,)
            )
            self._connection.execute(
                "INSERT INTO census_results VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    mount,
                    result.inputs,
                    result.compared_at,
                    result.state,
                    result.added,
                    result.recent,
                    result.unknown,
                    result.gaps,
                    result.files,
                    result.links,
                    result.hidden_folders,
                    result.unreadable_folders,
                ),
            )
            self._connection.executemany(
                "INSERT INTO census_gaps VALUES(?,?,?,?,?,?)",
                (
                    (mount, ordinal, gap.path, gap.size, gap.reason, gap.item_title)
                    for ordinal, gap in enumerate(gaps, 1)
                ),
            )

    def gaps(self, mount: str, after: int, limit: int) -> tuple[Gap, ...]:
        with _refusing():
            return tuple(
                Gap(*row)
                for row in self._connection.execute(
                    "SELECT path,size,reason,item_title FROM census_gaps "
                    "WHERE mount=? AND ordinal>? ORDER BY ordinal LIMIT ?",
                    (mount, after, limit),
                )
            )

    def forget_others(self, mounts: Iterable[str]) -> None:
        """Drop what is held for any mount no longer configured."""
        kept = tuple(mounts)
        marks = ",".join("?" * len(kept))
        with self._write():
            for table in ("census_walks", "census_results"):
                self._connection.execute(
                    f"DELETE FROM {table} WHERE mount NOT IN ({marks})",  # noqa: S608 - fixed tables and marks
                    kept,
                )

    @contextmanager
    def _write(self) -> Generator[None]:
        with _refusing():
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                yield
                self._connection.execute("COMMIT")
            except BaseException:
                self._connection.execute("ROLLBACK")
                raise


@contextmanager
def _refusing() -> Generator[None]:
    try:
        yield
    except (sqlite3.Error, ValueError):
        # The driver's own text can hold a stored value.
        raise MetadataReportError(_REFUSED) from None


def other_schema(connection: sqlite3.Connection) -> bool:
    """Whether the mount census database's objects are not this build's.

    Shared with the container's check before the server starts (#2244). A
    failed read raises `sqlite3.Error`.
    """
    return _other_cache_schema(connection, _EXPECTED_OBJECTS)


def open_mount_census(path: Path, *, create: bool) -> SQLiteMountCensusStore | None:
    """Open the store, or None when it does not exist and is not created. One
    that is not this build's own raises `MetadataReportError`."""
    if not create and not path.exists():
        return None
    return SQLiteMountCensusStore(
        _open_private_cache(path, _STATEMENTS, _EXPECTED_OBJECTS, _REFUSED)
    )


__all__ = [
    "MOUNT_CENSUS_SCHEMA",
    "SQLiteMountCensusStore",
    "open_mount_census",
    "other_schema",
]
