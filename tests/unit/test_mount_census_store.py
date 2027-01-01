"""The mount census store: exact or refused, one finished walk a mount, and a
file's first sight carried from walk to walk (#1344, ADR-0121)."""

from __future__ import annotations

import sqlite3
import stat
from collections.abc import Callable
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.mount_census import (
    SQLiteMountCensusStore,
    open_mount_census,
)
from mechanical_librarian.application.file_census import CensusResult, WalkOutcome
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.file_census import CensusFile, Gap

_SECRET = "Marker Title.epub"


def _path(tmp_path: Path) -> Path:
    return tmp_path / "mount-census.sqlite"


def _store(tmp_path: Path) -> SQLiteMountCensusStore:
    store = open_mount_census(_path(tmp_path), create=True)
    assert store is not None
    return store


def _file(path: bytes = b"A.epub", **changed: int) -> CensusFile:
    values = {"size": 1, "mtime_ns": 2, "device": 2**64 - 1, "inode": 2**64 - 1}
    return CensusFile(path, **{**values, **changed})


def _walk(
    store: SQLiteMountCensusStore,
    at: int,
    *files: CensusFile,
    state: str = "complete",
    mount: str = "m",
) -> int:
    walk_id = store.begin_walk(mount, at)
    assert store.add_files(walk_id, files, at)
    assert store.finish_walk(
        walk_id,
        WalkOutcome(state, None, len(files), 1, 2, 3),  # type: ignore[arg-type]  # reason: each caller names one of the three states.
        at,
    )
    return walk_id


def test_the_store_is_made_only_when_asked_and_owner_only(tmp_path: Path) -> None:
    path = _path(tmp_path)
    assert open_mount_census(path, create=False) is None
    assert not path.exists()

    _store(tmp_path).close()

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    reopened = open_mount_census(path, create=False)
    assert reopened is not None
    reopened.close()


def _extra_table(connection: sqlite3.Connection) -> None:
    connection.execute("CREATE TABLE other(value TEXT)")


def _no_index(connection: sqlite3.Connection) -> None:
    connection.execute("DROP INDEX census_one_walk")


@pytest.mark.parametrize("change", [_extra_table, _no_index], ids=["table", "index"])
def test_a_store_that_is_not_exact_is_refused_unchanged(
    tmp_path: Path, change: Callable[[sqlite3.Connection], None]
) -> None:
    path = _path(tmp_path)
    _store(tmp_path).close()
    connection = sqlite3.connect(path)
    change(connection)
    connection.commit()
    connection.close()
    before = path.read_bytes()

    for create in (True, False):
        with pytest.raises(MetadataReportError):
            open_mount_census(path, create=create)
    assert path.read_bytes() == before


def test_a_file_keeps_the_time_it_was_first_seen_until_it_changes(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    paths = (b"A", b"B", b"C", b"D", b"E\xff")
    _walk(store, 100, *(_file(path) for path in paths))

    walk_id = _walk(
        store,
        200,
        _file(b"A"),
        _file(b"B", size=2),
        _file(b"C", mtime_ns=3),
        _file(b"D", inode=3),
        _file(b"E\xff", device=3),
        _file(b"F"),
    )

    assert [(seen.file.path, seen.seen_at) for seen in store.files(walk_id)] == [
        (b"A", 100),
        (b"B", 200),
        (b"C", 200),
        (b"D", 200),
        (b"E\xff", 200),
        (b"F", 200),
    ]
    assert next(iter(store.files(walk_id))).file == _file(b"A")
    # A clock that was ahead does not hold the file back for good.
    assert next(iter(store.files(_walk(store, 50, _file(b"A"))))).seen_at == 50
    store.close()


def test_a_file_named_twice_in_one_walk_is_kept_once(tmp_path: Path) -> None:
    store = _store(tmp_path)
    walk_id = _walk(store, 100, _file(b"A"), _file(b"A", size=2))
    assert [seen.file for seen in store.files(walk_id)] == [_file(b"A")]
    store.close()


def test_a_walk_replaces_the_last_one_only_when_it_finishes(tmp_path: Path) -> None:
    store = _store(tmp_path)
    first = _walk(store, 100, _file())
    interrupted = store.begin_walk("m", 200)
    assert store.add_files(interrupted, [_file(b"B")], 200)

    last = store.last_walk("m")
    assert last is not None and last.walk_id == first
    assert store.walking("m")

    # A second worker starts again; the first one's files go and stay gone.
    again = store.begin_walk("m", 300)
    assert not store.add_files(interrupted, [_file(b"B")], 300)
    assert not store.finish_walk(interrupted, WalkOutcome("complete"), 300)
    assert store.finish_walk(again, WalkOutcome("partial", "files", 0), 300)

    last = store.last_walk("m")
    assert last is not None and last.outcome == WalkOutcome("partial", "files", 0)
    assert store._connection.execute(
        "SELECT count(*) FROM census_files"
    ).fetchone() == (0,)
    assert not store.walking("m")
    store.close()


def test_a_failed_walk_leaves_the_files_of_the_last_that_read_the_mount(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    _walk(store, 100, _file())
    for at in (200, 300):
        _walk(store, at, state="failed")

    last = store.last_walk("m")
    assert last is not None
    assert (last.outcome.state, last.finished_at) == ("failed", 300)

    walk_id = _walk(store, 400, _file())
    assert [seen.seen_at for seen in store.files(walk_id)] == [100]
    last = store.last_walk("m")
    assert last is not None and last.walk_id == walk_id
    store.close()


def test_a_result_and_its_files_are_replaced_together(tmp_path: Path) -> None:
    store = _store(tmp_path)
    gaps = tuple(Gap(b"%d" % n, n, "not_added", None) for n in range(5))
    result = CensusResult("a", 1, "ready", 1, 2, 3, 5, 6, 7, 8, 9)
    store.keep_result("m", result, gaps)
    assert store.result("m") == result
    assert store.gaps("m", 1, 2) == gaps[1:3]

    def fail() -> object:
        yield Gap(b"new", None, "several_in_item", "Title")
        raise ValueError(_SECRET)

    with pytest.raises(MetadataReportError):
        store.keep_result("m", CensusResult("b", 2, "ready"), fail())  # type: ignore[arg-type]  # reason: the generator that fails part way is the fault under test.
    assert store.result("m") == result
    assert store.gaps("m", 0, 9) == gaps

    store.keep_result("m", CensusResult("b", 2, "folder_mismatch"), ())
    assert store.gaps("m", 0, 9) == ()
    store.close()


def test_only_configured_mounts_are_kept(tmp_path: Path) -> None:
    store = _store(tmp_path)
    for mount in ("m", "old"):
        _walk(store, 100, _file(), mount=mount)
        store.keep_result(
            mount, CensusResult("a", 1, "ready", gaps=1), [Gap(b"A", 1, "not_added")]
        )

    store.forget_others(["m"])

    assert store.result("m") is not None and store.last_walk("m") is not None
    assert store.result("old") is None and store.last_walk("old") is None
    counts = [
        store._connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in ("census_walks", "census_files", "census_results", "census_gaps")
    ]
    assert counts == [1, 1, 1, 1]
    store.close()


def test_a_refusal_names_no_file(tmp_path: Path) -> None:
    store = _store(tmp_path)
    walk_id = store.begin_walk("m", 1)

    with pytest.raises(MetadataReportError) as raised:
        store.add_files(walk_id, [_file(_SECRET.encode(), size=-1)], 1)

    assert _SECRET not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert not store._connection.in_transaction
    store.close()


def test_a_store_of_the_first_version_is_refused_and_walked_again(
    tmp_path: Path,
) -> None:
    """#1344's hashing step moved the store to mount-census-v2: a v1 file,
    without the hash tables, is not this build's and is set aside."""
    path = _path(tmp_path)
    store = _store(tmp_path)
    store.close()
    connection = sqlite3.connect(path)
    with connection:
        connection.execute("DROP TABLE census_hash_runs")
        connection.execute("DROP INDEX census_hashes_digest")
        connection.execute("DROP TABLE census_hashes")
        connection.execute("DROP INDEX census_files_size")
    connection.close()
    with pytest.raises(MetadataReportError):
        open_mount_census(path, create=False)


def test_only_a_mount_read_by_its_last_walk_and_compared_is_hashed(
    tmp_path: Path,
) -> None:
    """Two mounts: one away at its last walk, then one not its library's
    folder; the other is read (#1344)."""
    store = _store(tmp_path)
    for mount in ("m", "n"):
        assert not store.hashable(mount)
        _walk(store, 1, _file(), mount=mount)
        assert not store.hashable(mount)
        store.keep_result(mount, CensusResult("a", 2, "ready"), ())
    assert store.hashable("m") and store.hashable("n")
    # The mount is away: the walk after the one that read it failed.
    _walk(store, 3, state="failed", mount="n")
    assert store.hashable("m") and not store.hashable("n")
    _walk(store, 4, _file(), mount="n")
    assert store.hashable("n")
    store.keep_result("m", CensusResult("b", 5, "folder_mismatch"), ())
    store.keep_result("n", CensusResult("b", 5, "unavailable"), ())
    assert not store.hashable("m") and not store.hashable("n")
    store.keep_result("m", CensusResult("c", 6, "partial"), ())
    assert store.hashable("m")
