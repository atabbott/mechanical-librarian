"""The book files seen on each media mount, which of them Audiobookshelf
has not added, and the SHA-256 of the files whose size another shares, on
their own private SQLite database (#1344, ADR-0121).

The file follows the private stores' rules (ADR-0101): an absent file is
created owner-only with the exact schema, the exact current schema is
accepted, and anything else is refused without mutation. It holds names,
sizes, modification times and device and inode numbers read from the mounts,
and digests of some files' bytes, never the bytes, and nothing decided from
them, so losing it costs one more walk and one more hashing run. A fault
raises `MetadataReportError`, which names no file.
"""

from __future__ import annotations

import json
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
from mechanical_librarian.application.same_file import HashDay, HashRun
from mechanical_librarian.domain.file_census import CensusFile, Gap, SeenFile
from mechanical_librarian.domain.same_file import (
    HashFailure,
    HashPart,
    HashStop,
    StoredFile,
    TiedFile,
)

MOUNT_CENSUS_SCHEMA = "mount-census-v2"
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
    # The inode of the folder that names it.
    "folder TEXT, "
    "PRIMARY KEY(walk_id,path)) STRICT, WITHOUT ROWID"
)
# The files of one size are found in order of size, for the hashing step.
_SIZES_SQL = "CREATE INDEX census_files_size ON census_files(size)"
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
# What is known of the bytes of one file whose size another file shares, as
# the file was when it was read: the SHA-256 of its first and last MiB, of its
# whole content, or why it was not read. It holds for that size, modification
# time, device and inode only.
_HASHES_SQL = (
    "CREATE TABLE census_hashes ("
    "mount TEXT NOT NULL, "
    "path BLOB NOT NULL, "
    "size INTEGER NOT NULL CHECK(size>0), "
    "mtime_ns INTEGER NOT NULL, "
    "device TEXT NOT NULL, "
    "inode TEXT NOT NULL, "
    "ends TEXT CHECK(ends IS NULL OR length(ends)=64), "
    "digest TEXT CHECK(digest IS NULL OR length(digest)=64), "
    "failure TEXT CHECK(failure IS NULL OR failure IN ('unreadable','changed','cut','name_refused','too_large','too_slow')), "
    # The day of the run that found the failure: a later day tries again.
    "failed_day INTEGER, "
    "CHECK((failure IS NULL)=(failed_day IS NULL)), "
    "CHECK(ends IS NOT NULL OR digest IS NOT NULL OR failure IS NOT NULL), "
    "PRIMARY KEY(mount,path)) STRICT, WITHOUT ROWID"
)
_DIGESTS_SQL = (
    "CREATE INDEX census_hashes_digest ON census_hashes(digest) "
    "WHERE digest IS NOT NULL"
)
_RUNS_SQL = (
    "CREATE TABLE census_hash_runs ("
    "run_id INTEGER PRIMARY KEY, "
    "started_at INTEGER NOT NULL, "
    "finished_at INTEGER, "
    # The day's first run, and when it began. A run after one that was
    # interrupted the same day goes on with that day's budget.
    "day INTEGER NOT NULL, "
    "day_started_at INTEGER NOT NULL, "
    "bytes_read INTEGER NOT NULL DEFAULT 0 CHECK(bytes_read>=0), "
    "seconds INTEGER NOT NULL DEFAULT 0 CHECK(seconds>=0), "
    # The mounts the run read, as a JSON array: one left out, or set up since,
    # keeps the comparison from reading as finished.
    "mounts TEXT NOT NULL DEFAULT '[]', "
    "stopped_by TEXT CHECK(stopped_by IS NULL OR stopped_by IN ('done','bytes','time','interrupted')), "
    "CHECK((finished_at IS NULL)=(stopped_by IS NULL))) STRICT"
)
_STATEMENTS = (
    _SCHEMA_SQL,
    _WALKS_SQL,
    _ONE_WALK_SQL,
    _FILES_SQL,
    _SIZES_SQL,
    _RESULTS_SQL,
    _GAPS_SQL,
    _HASHES_SQL,
    _DIGESTS_SQL,
    _RUNS_SQL,
    f"INSERT INTO mount_census_schema VALUES('{MOUNT_CENSUS_SCHEMA}')",  # noqa: S608 - one fixed version
)
_EXPECTED_OBJECTS = (
    ("index", "census_files_size", _SIZES_SQL),
    ("index", "census_hashes_digest", _DIGESTS_SQL),
    ("index", "census_one_walk", _ONE_WALK_SQL),
    ("index", "sqlite_autoindex_mount_census_schema_1", None),
    ("table", "census_files", _FILES_SQL),
    ("table", "census_gaps", _GAPS_SQL),
    ("table", "census_hash_runs", _RUNS_SQL),
    ("table", "census_hashes", _HASHES_SQL),
    ("table", "census_results", _RESULTS_SQL),
    ("table", "census_walks", _WALKS_SQL),
    ("table", "mount_census_schema", _SCHEMA_SQL),
)
_REFUSED = "mount census database is unavailable or incompatible"
# The hashing runs kept, the last one included.
_KEPT_RUNS = 10
_DAY_SECONDS = 86_400
_READ = "state IN ('complete','partial')"
# A file seen before as it is now keeps the time it was first seen; never a
# later one than now, so a clock that was ahead cannot hold a file back.
_ADD_FILE = (
    "INSERT INTO census_files"
    "(walk_id,path,size,mtime_ns,device,inode,seen_at,folder) "
    "VALUES(?1,?2,?3,?4,?5,?6,min(?7,coalesce((SELECT held.seen_at "
    "FROM census_files held WHERE held.walk_id=?8 AND held.path=?2 "
    "AND held.size=?3 AND held.mtime_ns=?4 AND held.device=?5 AND held.inode=?6),?7)),?9) "
    # A folder that changes while it is read can name a file twice.
    "ON CONFLICT(walk_id,path) DO NOTHING"
)
# The files of each mount's last walk that read it, and what is held of their
# bytes while each is as it was when it was read.
_READ_FILES = (
    "FROM census_files f JOIN census_walks w ON w.walk_id=f.walk_id "
    "AND w.state IN ('complete','partial') "
    "LEFT JOIN census_hashes h ON h.mount=w.mount AND h.path=f.path "
    "AND h.size=f.size AND h.mtime_ns=f.mtime_ns AND h.device=f.device "
    "AND h.inode=f.inode "
)
# A value read again for the same file keeps what was read before; one for a
# file that has changed since replaces it.
_SAME_FILE = (
    "(size=excluded.size AND mtime_ns=excluded.mtime_ns "
    "AND device=excluded.device AND inode=excluded.inode)"
)
_KEEP_HASH = (
    "INSERT INTO census_hashes(mount,path,size,mtime_ns,device,inode,ends,digest,failure,failed_day) "
    "VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10) ON CONFLICT(mount,path) DO UPDATE SET "
    f"ends=CASE WHEN {_SAME_FILE} THEN coalesce(excluded.ends,ends) ELSE excluded.ends END, "
    f"digest=CASE WHEN {_SAME_FILE} THEN coalesce(excluded.digest,digest) "
    "ELSE excluded.digest END, "
    "failure=excluded.failure,failed_day=excluded.failed_day,"
    "size=excluded.size,mtime_ns=excluded.mtime_ns,"
    "device=excluded.device,inode=excluded.inode"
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
                        None if file.folder is None else str(file.folder),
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
            for table in ("census_walks", "census_results", "census_hashes"):
                self._connection.execute(
                    f"DELETE FROM {table} WHERE mount NOT IN ({marks})",  # noqa: S608 - fixed tables and marks
                    kept,
                )

    def last_hash_run(self) -> HashRun | None:
        with _refusing():
            row = self._connection.execute(
                "SELECT started_at,finished_at,bytes_read,stopped_by,day_started_at,"
                "mounts FROM census_hash_runs ORDER BY run_id DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            mounts = json.loads(row[5])
            if not isinstance(mounts, list) or not all(
                isinstance(mount, str) for mount in mounts
            ):
                raise ValueError
        started_at, finished_at, bytes_read, stopped_by, day_started_at, _ = row
        return HashRun(
            started_at,
            finished_at,
            bytes_read,
            stopped_by,
            day_started_at,
            frozenset(mounts),
        )

    def hashable(self, mount: str) -> bool:
        """Whether the mount's last walk read it and its last comparison could
        be made: a mount away, or not the library's folder, is not read."""
        with _refusing():
            walk = self._connection.execute(
                "SELECT state FROM census_walks WHERE mount=? "
                "AND finished_at IS NOT NULL ORDER BY finished_at DESC,walk_id DESC "
                "LIMIT 1",
                (mount,),
            ).fetchone()
            result = self._connection.execute(
                "SELECT state FROM census_results WHERE mount=?", (mount,)
            ).fetchone()
        return (
            walk is not None
            and walk[0] in {"complete", "partial"}
            and result is not None
            and result[0] in {"ready", "partial"}
        )

    def begin_hash_run(self, started_at: int, mounts: Iterable[str] = ()) -> HashDay:
        """Record a hashing run before it opens a file. A run left unfinished
        was interrupted, and one after an interruption the same day goes on
        with what is left of that day's bytes and time. What is held for a
        file no read walk holds as it was read goes, and only the last runs
        are kept."""
        with self._write():
            self._connection.execute(
                "UPDATE census_hash_runs SET finished_at=?,stopped_by='interrupted' "
                "WHERE finished_at IS NULL",
                (started_at,),
            )
            self._connection.execute(
                "DELETE FROM census_hashes WHERE NOT EXISTS (SELECT 1 "
                "FROM census_files f JOIN census_walks w ON w.walk_id=f.walk_id "
                "AND w.state IN ('complete','partial') "
                "WHERE w.mount=census_hashes.mount AND f.path=census_hashes.path "
                "AND f.size=census_hashes.size AND f.mtime_ns=census_hashes.mtime_ns "
                "AND f.device=census_hashes.device AND f.inode=census_hashes.inode)"
            )
            last = self._connection.execute(
                "SELECT run_id,stopped_by,day,day_started_at FROM census_hash_runs "
                "ORDER BY run_id DESC LIMIT 1"
            ).fetchone()
            run_id = 1 if last is None else int(last[0]) + 1
            day, day_started_at = (
                (int(last[2]), int(last[3]))
                if last is not None
                and last[1] == "interrupted"
                and 0 <= started_at - int(last[3]) < _DAY_SECONDS
                else (run_id, started_at)
            )
            used = self._connection.execute(
                "SELECT coalesce(sum(bytes_read),0),coalesce(sum(seconds),0) "
                "FROM census_hash_runs WHERE day=?",
                (day,),
            ).fetchone()
            self._connection.execute(
                "INSERT INTO census_hash_runs(run_id,started_at,day,day_started_at,"
                "mounts) VALUES(?,?,?,?,?)",
                (run_id, started_at, day, day_started_at, json.dumps(sorted(mounts))),
            )
            # The day's own runs stay, however many: they hold its budget.
            self._connection.execute(
                "DELETE FROM census_hash_runs WHERE run_id<=? AND day<>?",
                (run_id - _KEPT_RUNS, day),
            )
        return HashDay(run_id, day, int(used[0]), int(used[1]))

    def next_tied_size(self, after: int) -> int | None:
        """The smallest size above `after` that two read files share."""
        with _refusing():
            row = self._connection.execute(
                "SELECT f.size FROM census_files f JOIN census_walks w "
                "ON w.walk_id=f.walk_id AND w.state IN ('complete','partial') "
                "WHERE f.size>? GROUP BY f.size HAVING count(*)>1 "
                "ORDER BY f.size LIMIT 1",
                (max(after, 0),),
            ).fetchone()
        return None if row is None else int(row[0])

    def tied_files(self, size: int, day: int) -> tuple[TiedFile, ...]:
        """The read files of one size, with what is held of their bytes. A
        file that could not be read on an earlier day is tried again. The rows
        are read whole, so no lock outlasts the call."""
        with _refusing():
            rows = self._connection.execute(
                "SELECT w.mount,f.path,f.size,f.mtime_ns,f.device,f.inode,"  # noqa: S608 - fixed joins
                "h.ends,h.digest,CASE WHEN h.failure IN ('unreadable','changed','cut') "
                "AND h.failed_day<>?1 THEN NULL ELSE h.failure END,"
                f"h.failure IS 'cut' AND h.failed_day<>?1 {_READ_FILES}"
                "WHERE f.size=?2 ORDER BY w.mount,f.path",
                (day, size),
            ).fetchall()
        return tuple(
            TiedFile(
                mount,
                CensusFile(path, size, mtime_ns, int(device), int(inode)),
                ends,
                digest,
                failure,
                bool(cut),
            )
            for mount, path, size, mtime_ns, device, inode, ends, digest, failure, cut in rows
        )

    def keep_hash(
        self,
        run_id: int,
        mount: str,
        file: CensusFile,
        part: HashPart,
        value: str | None,
        failure: HashFailure | None,
        bytes_read: int,
        day: int,
        seconds: int,
    ) -> None:
        """Keep what one read of a file found, and the run's own bytes and
        time so far."""
        with self._write():
            self._connection.execute(
                _KEEP_HASH,
                (
                    mount,
                    file.path,
                    file.size,
                    file.mtime_ns,
                    str(file.device),
                    str(file.inode),
                    value if part == "ends" else None,
                    value if part == "full" else None,
                    failure,
                    None if failure is None else day,
                ),
            )
            self._connection.execute(
                "UPDATE census_hash_runs SET bytes_read=?,seconds=? WHERE run_id=?",
                (bytes_read, max(seconds, 0), run_id),
            )

    def note_progress(self, run_id: int, bytes_read: int, seconds: int) -> None:
        """Keep the run's own bytes and time so far, so a crash loses little."""
        with self._write():
            self._connection.execute(
                "UPDATE census_hash_runs SET bytes_read=?,seconds=? WHERE run_id=?",
                (bytes_read, max(seconds, 0), run_id),
            )

    def cut_sizes(self, day: int) -> tuple[int, ...]:
        """The sizes of files an earlier day's time cut, to read first."""
        with _refusing():
            rows = self._connection.execute(
                f"SELECT DISTINCT f.size {_READ_FILES}"  # noqa: S608 - fixed joins
                "WHERE h.failure='cut' AND h.failed_day<>? ORDER BY f.size",
                (day,),
            ).fetchall()
        return tuple(int(row[0]) for row in rows)

    def finish_hash_run(
        self,
        run_id: int,
        finished_at: int,
        stopped_by: HashStop,
        bytes_read: int,
        seconds: int,
    ) -> None:
        with self._write():
            self._connection.execute(
                "UPDATE census_hash_runs SET finished_at=?,stopped_by=?,bytes_read=?,"
                "seconds=? WHERE run_id=? AND finished_at IS NULL",
                (finished_at, stopped_by, bytes_read, max(seconds, 0), run_id),
            )

    def unread_files(self) -> int:
        """How many read files whose size another shares could not be read,
        as each is now."""
        with _refusing():
            row = self._connection.execute(
                f"SELECT count(*) {_READ_FILES}WHERE h.failure IS NOT NULL "  # noqa: S608 - fixed joins
                "AND h.failure<>'cut'"
            ).fetchone()
        return int(row[0])

    def stored_files(self) -> Iterator[StoredFile]:
        """Each read file whose size another read file shares, with its whole
        digest when one is held for it as it is."""
        with _refusing():
            rows = self._connection.execute(
                "SELECT w.mount,f.path,f.size,f.device,f.inode,h.digest,f.mtime_ns,f.folder "  # noqa: S608 - fixed joins
                f"{_READ_FILES}"
                "WHERE f.size>0 AND f.size IN (SELECT t.size FROM census_files t "
                "JOIN census_walks tw ON tw.walk_id=t.walk_id "
                "AND tw.state IN ('complete','partial') "
                "GROUP BY t.size HAVING count(*)>1) ORDER BY w.mount,f.path"
            ).fetchall()
        for mount, path, size, device, inode, digest, mtime_ns, folder in rows:
            yield StoredFile(
                mount,
                path,
                size,
                int(device),
                int(inode),
                digest,
                mtime_ns,
                None if folder is None else int(folder),
            )

    def walked_paths(self) -> Iterator[tuple[str, bytes]]:
        """The mount and path of every read file."""
        with _refusing():
            yield from self._connection.execute(
                "SELECT w.mount,f.path FROM census_files f JOIN census_walks w "
                "ON w.walk_id=f.walk_id AND w.state IN ('complete','partial')"
            )

    def all_gaps(self, mount: str) -> tuple[Gap, ...]:
        """Every file to check that is held for the mount, in path order."""
        return self.gaps(mount, 0, -1)

    def files_under(self, mount: str, folder: bytes) -> int:
        """How many files of the mount's read walk lie below `folder`."""
        with _refusing():
            row = self._connection.execute(
                "SELECT count(*) FROM census_files f JOIN census_walks w "
                "ON w.walk_id=f.walk_id AND w.state IN ('complete','partial') "
                "WHERE w.mount=? AND f.path>? AND f.path<?",
                (mount, folder + b"/", folder + b"0"),
            ).fetchone()
        return int(row[0])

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
