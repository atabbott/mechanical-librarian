"""Same-file evidence: which size-tied files are read, how a run is bounded
and resumed, and what is proven from it (#1344, ADR-0121 as amended)."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from mechanical_librarian.adapters.evidence_extractors.mount_walk import walk_mount
from mechanical_librarian.adapters.persistence.mount_census import (
    SQLiteMountCensusStore,
    open_mount_census,
)
from mechanical_librarian.application import same_file
from mechanical_librarian.application.catalogue import CatalogueEntry, ItemFile
from mechanical_librarian.application.duplicate_works import (
    DuplicateCandidate,
    DuplicateCandidates,
    DuplicateWorks,
)
from mechanical_librarian.application.file_census import WalkOutcome
from mechanical_librarian.application.same_file import (
    FileChangedError,
    FileUnreadableError,
    HashRun,
    HashStoppedError,
    MountedLibrary,
    NameRefusedError,
    SameFiles,
    hash_tied_files,
    run_due,
    same_files,
)
from mechanical_librarian.domain.file_census import CensusFile, Gap
from mechanical_librarian.domain.same_file import (
    END_SAMPLE,
    HashPart,
    StoredFile,
    TiedFile,
    contents,
    next_reads,
    set_key,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

_MOUNT = "m"
_BIG = 3 * END_SAMPLE


def _file(path: bytes, size: int = 10, inode: int | None = None) -> CensusFile:
    return CensusFile(
        path, size, 7, 1, inode if inode is not None else hash(path) % 10**9
    )


# Next reads, for the files of one size.


def test_a_size_shared_only_by_links_to_one_stored_file_reads_nothing() -> None:
    first = TiedFile(_MOUNT, _file(b"a", inode=1))
    link = TiedFile(_MOUNT, _file(b"b", inode=1))
    assert next_reads([first, link]) == ()


def test_small_files_are_read_whole_and_one_path_of_each_stored_file() -> None:
    files = [
        TiedFile(_MOUNT, _file(b"a", inode=1)),
        TiedFile(_MOUNT, _file(b"b", inode=1)),
        TiedFile(_MOUNT, _file(b"c", inode=2)),
    ]
    assert [(t.file.path, p) for t, p in next_reads(files)] == [
        (b"a", "full"),
        (b"c", "full"),
    ]


def test_large_files_are_sampled_first_and_read_whole_only_while_samples_tie() -> None:
    a, b, c = (TiedFile(_MOUNT, _file(n, _BIG)) for n in (b"a", b"b", b"c"))
    assert [p for _, p in next_reads([a, b, c])] == ["ends", "ends", "ends"]
    sampled = [
        replace(a, ends="1" * 64),
        replace(b, ends="1" * 64),
        replace(c, ends="2" * 64),
    ]
    assert [(t.file.path, p) for t, p in next_reads(sampled)] == [
        (b"a", "full"),
        (b"b", "full"),
    ]
    done = [
        replace(sampled[0], digest="3" * 64),
        replace(sampled[1], digest="4" * 64),
        sampled[2],
    ]
    assert next_reads(done) == ()


def test_a_path_that_failed_is_not_read_again_and_another_path_stands_in() -> None:
    files = [
        TiedFile(_MOUNT, _file(b"a", inode=1), failure="name_refused"),
        TiedFile(_MOUNT, _file(b"b", inode=1)),
        TiedFile(_MOUNT, _file(b"c", inode=2), failure="changed"),
        TiedFile(_MOUNT, _file(b"d", inode=3)),
    ]
    assert [t.file.path for t, _ in next_reads(files)] == [b"b", b"d"]
    assert next_reads(files[2:3] + files[3:]) == ()


# What is proven.


def test_equal_whole_digests_and_one_stored_file_share_a_key_and_nothing_else() -> None:
    held = contents(
        [
            StoredFile(_MOUNT, b"a", 10, 1, 1, "d" * 64),
            StoredFile(_MOUNT, b"b", 10, 1, 2, "d" * 64),
            # A link to the first: it holds the same bytes, unread.
            StoredFile(_MOUNT, b"c", 10, 1, 1, None),
            # Two paths of a stored file no read reached.
            StoredFile(_MOUNT, b"e", 10, 1, 5, None),
            StoredFile(_MOUNT, b"f", 10, 1, 5, None),
            # A file that was only sampled, or not read yet.
            StoredFile(_MOUNT, b"g", 10, 1, 6, None),
        ]
    )
    assert (
        held[(_MOUNT, b"a")].key == held[(_MOUNT, b"b")].key == held[(_MOUNT, b"c")].key
    )
    assert held[(_MOUNT, b"a")].storage != held[(_MOUNT, b"b")].storage
    assert held[(_MOUNT, b"c")].storage == held[(_MOUNT, b"a")].storage
    assert (
        held[(_MOUNT, b"e")].key == held[(_MOUNT, b"f")].key != held[(_MOUNT, b"a")].key
    )
    assert (_MOUNT, b"g") not in held


def test_two_mounts_that_saw_one_stored_file_differ_keep_their_own_content() -> None:
    held = contents(
        [
            StoredFile("m", b"a", 10, 1, 1, "d" * 64, 7),
            # Walked after an edit that kept the size.
            StoredFile("n", b"a", 10, 1, 1, "e" * 64, 8),
            StoredFile("n", b"b", 10, 1, 2, "d" * 64, 7),
            # A third look, not read: neither digest is its own.
            StoredFile("o", b"a", 10, 1, 1, None, 9),
        ]
    )
    assert held["m", b"a"].key == held["n", b"b"].key != held["n", b"a"].key
    assert held["m", b"a"].storage == held["n", b"a"].storage
    assert ("o", b"a") not in held


def test_a_cut_read_comes_before_the_samples_of_the_other_files() -> None:
    a, b, c = (TiedFile(_MOUNT, _file(n, _BIG)) for n in (b"a", b"b", b"c"))
    files = [a, replace(b, ends="1" * 64), replace(c, ends="1" * 64, cut=True)]
    assert [(t.file.path, p) for t, p in next_reads(files)] == [
        (b"c", "full"),
        (b"a", "ends"),
    ]


def test_a_set_key_ignores_order_and_counts_each_content() -> None:
    assert set_key(["x", "y"]) == set_key(["y", "x"])
    assert set_key(["x", "x", "y"]) != set_key(["x", "y"])
    assert set_key(["x"]) != "x"


# A run over a real store.


class _Disk:
    """What a read of each file gives, and the reads made."""

    def __init__(self, store_path: Path) -> None:
        self.store_path = store_path
        self.bytes: dict[bytes, bytes] = {}
        self.reads: list[tuple[bytes, HashPart]] = []
        self.failures: dict[bytes, Exception] = {}
        self.during: Callable[[bytes, Callable[[], bool]], None] = lambda *_: None

    def __call__(
        self,
        container_path: str,
        file: CensusFile,
        *,
        part: HashPart,
        stopped: Callable[[], bool],
    ) -> str:
        assert container_path == "/media"
        self.reads.append((file.path, part))
        self.during(file.path, stopped)
        if file.path in self.failures:
            raise self.failures[file.path]
        data = self.bytes[file.path]
        if part == "ends":
            data = data[:END_SAMPLE] + data[-END_SAMPLE:]
        return hashlib.sha256(data).hexdigest()


def _store(tmp_path: Path) -> SQLiteMountCensusStore:
    store = open_mount_census(tmp_path / "mount-census.sqlite", create=True)
    assert store is not None
    return store


def _walk(
    store: SQLiteMountCensusStore, disk: _Disk, *files: tuple[bytes, bytes]
) -> None:
    census = []
    for inode, (path, data) in enumerate(files, 1):
        disk.bytes[path] = data
        census.append(CensusFile(path, len(data), 7, 1, inode))
    walk_id = store.begin_walk(_MOUNT, 1)
    assert store.add_files(walk_id, census, 1)
    assert store.finish_walk(walk_id, WalkOutcome("complete", None, len(census)), 1)


def _run(store: SQLiteMountCensusStore, disk: _Disk, **options: object) -> str:
    return hash_tied_files(store, {_MOUNT: "/media"}, disk, **options)  # type: ignore[arg-type]  # reason: each test passes only the options it bounds.


def _day(store: SQLiteMountCensusStore) -> int:
    """The last run's day, which is its own id when it began one."""
    row = store._connection.execute(
        "SELECT day FROM census_hash_runs ORDER BY run_id DESC LIMIT 1"
    ).fetchone()
    return int(row[0])


def _digests(store: SQLiteMountCensusStore, size: int) -> dict[bytes, str | None]:
    return {tied.file.path: tied.digest for tied in store.tied_files(size, 0)}


def test_only_files_whose_size_another_shares_are_read(tmp_path: Path) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, (b"a", b"x" * 10), (b"b", b"x" * 10), (b"c", b"y" * 11))
    assert _run(store, disk, stopped=lambda: False) == "done"
    assert sorted(disk.reads) == [(b"a", "full"), (b"b", "full")]
    run = store.last_hash_run()
    assert run is not None and (run.bytes_read, run.stopped_by) == (20, "done")


def test_samples_alone_never_prove_a_copy(tmp_path: Path) -> None:
    """Equal first and last MiB with a different middle: both are read whole,
    and their digests differ."""
    store, disk = _store(tmp_path), _Disk(tmp_path)
    ends = b"e" * END_SAMPLE
    _walk(store, disk, (b"a", ends + b"1" * 10 + ends), (b"b", ends + b"2" * 10 + ends))
    _run(store, disk, stopped=lambda: False)
    assert disk.reads == [
        (b"a", "ends"),
        (b"b", "ends"),
        (b"a", "full"),
        (b"b", "full"),
    ]
    first, second = _digests(store, 2 * END_SAMPLE + 10).values()
    assert first is not None and second is not None and first != second


def test_equal_samples_held_without_whole_reads_prove_nothing(tmp_path: Path) -> None:
    """A run that stops once the samples tie leaves two files that share
    nothing until both are read whole."""
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, (b"a", b"x" * _BIG), (b"b", b"x" * _BIG))
    assert _run(store, disk, stopped=lambda: len(disk.reads) >= 2) == "interrupted"
    assert disk.reads == [(b"a", "ends"), (b"b", "ends")]
    assert contents(store.stored_files()) == {}
    _run(store, disk, stopped=lambda: False)
    assert len({held.key for held in contents(store.stored_files()).values()}) == 1


def test_samples_that_differ_rule_a_copy_out_without_a_whole_read(
    tmp_path: Path,
) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, (b"a", b"1" * _BIG), (b"b", b"2" * _BIG))
    _run(store, disk, stopped=lambda: False)
    assert disk.reads == [(b"a", "ends"), (b"b", "ends")]
    assert set(_digests(store, _BIG).values()) == {None}


def test_a_file_that_changed_is_kept_as_changed_and_proves_nothing(
    tmp_path: Path,
) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(
        store,
        disk,
        *((name, b"x" * 10) for name in (b"a", b"b", b"c", b"d")),
    )
    disk.failures[b"b"] = FileChangedError()
    disk.failures[b"c"] = NameRefusedError()
    disk.failures[b"d"] = FileUnreadableError()
    _run(store, disk, stopped=lambda: False)
    run = store.last_hash_run()
    assert run is not None
    failures = {
        t.file.path: (t.digest, t.failure) for t in store.tied_files(10, _day(store))
    }
    assert failures[b"b"] == (None, "changed")
    assert failures[b"c"] == (None, "name_refused")
    assert failures[b"d"] == (None, "unreadable")
    # A refused name is never opened, so it costs nothing.
    assert run.bytes_read == 30
    # Only the file read whole holds a key, and nothing shares it.
    assert list(contents(store.stored_files())) == [(_MOUNT, b"a")]


def test_no_lock_is_held_on_the_store_while_a_file_is_read(tmp_path: Path) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, (b"a", b"x" * 10), (b"b", b"x" * 10))
    locked: list[bool] = []

    def try_lock(path: bytes, stopped: Callable[[], bool]) -> None:
        other = sqlite3.connect(tmp_path / "mount-census.sqlite", timeout=0)
        try:
            other.execute("BEGIN EXCLUSIVE")
            other.execute("ROLLBACK")
            locked.append(False)
        except sqlite3.OperationalError:
            locked.append(True)
        finally:
            other.close()

    disk.during = try_lock
    _run(store, disk, stopped=lambda: False)
    assert locked == [False, False]


def test_a_run_stops_at_its_bytes_and_the_next_reads_no_finished_file_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(same_file, "MAX_RUN_BYTES", 25)
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, *((name, b"x" * 10) for name in (b"a", b"b", b"c", b"d")))
    assert _run(store, disk, stopped=lambda: False) == "bytes"
    assert disk.reads == [(b"a", "full"), (b"b", "full")]
    disk.reads.clear()
    assert _run(store, disk, stopped=lambda: False) == "done"
    assert disk.reads == [(b"c", "full"), (b"d", "full")]
    disk.reads.clear()
    assert _run(store, disk, stopped=lambda: False) == "done"
    assert disk.reads == []


def test_a_file_that_needs_more_than_a_day_s_bytes_is_not_read_and_holds_none_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(same_file, "MAX_RUN_BYTES", 15)
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(
        store,
        disk,
        (b"a", b"x" * 5),
        (b"b", b"x" * 5),
        (b"c", b"x" * 20),
        (b"d", b"x" * 20),
        (b"e", b"y" * 6),
    )
    assert _run(store, disk, stopped=lambda: False) == "done"
    assert disk.reads == [(b"a", "full"), (b"b", "full")]
    held = {t.file.path: t.failure for t in store.tied_files(20, _day(store))}
    assert held == {b"c": "too_large", b"d": "too_large"}
    run = store.last_hash_run()
    assert run is not None and run.bytes_read == 10
    # A later day does not try them again.
    disk.reads.clear()
    assert _run(store, disk, stopped=lambda: False) == "done"
    assert disk.reads == []


def test_a_file_larger_than_what_is_left_waits_while_smaller_reads_go_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Samples of a larger size are read after a smaller whole read that does
    not fit; the whole read comes on the next day."""
    monkeypatch.setattr(same_file, "MAX_RUN_BYTES", 9 * END_SAMPLE)
    store, disk = _store(tmp_path), _Disk(tmp_path)
    three, five = b"t" * (3 * END_SAMPLE), b"f" * (5 * END_SAMPLE)
    _walk(store, disk, (b"a", three), (b"b", three), (b"c", five), (b"d", five))
    assert _run(store, disk, stopped=lambda: False) == "bytes"
    assert disk.reads == [
        (b"a", "ends"),
        (b"b", "ends"),
        (b"a", "full"),
        (b"c", "ends"),
    ]
    disk.reads.clear()
    assert _run(store, disk, stopped=lambda: False) == "bytes"
    assert disk.reads[:2] == [(b"b", "full"), (b"d", "ends")]


def test_a_file_whose_read_alone_ran_out_a_day_is_not_tried_again(
    tmp_path: Path,
) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, (b"a", b"x" * 10), (b"b", b"x" * 10), (b"c", b"x" * 10))
    now = [0.0]

    def slow(path: bytes, stopped: Callable[[], bool]) -> None:
        if path == b"a":
            now[0] += same_file.MAX_RUN_SECONDS + 1
            if stopped():
                raise HashStoppedError

    disk.during = slow
    assert _run(store, disk, stopped=lambda: False, monotonic=lambda: now[0]) == "time"
    assert store.tied_files(10, _day(store))[0].failure == "too_slow"
    disk.reads.clear()
    assert _run(store, disk, stopped=lambda: False, monotonic=lambda: now[0]) == "done"
    assert disk.reads == [(b"b", "full"), (b"c", "full")]


def test_a_file_that_failed_is_tried_once_on_each_later_day(tmp_path: Path) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, (b"a", b"x" * 10), (b"b", b"x" * 10), (b"c", b"x" * 10))
    disk.failures[b"b"] = FileUnreadableError(opened=False)
    disk.failures[b"c"] = FileChangedError(opened=False)
    assert _run(store, disk, stopped=lambda: False) == "done"
    run = store.last_hash_run()
    # Neither was opened as the walk saw it, so neither costs a byte.
    assert run is not None and run.bytes_read == 10
    for _ in range(2):
        disk.reads.clear()
        assert _run(store, disk, stopped=lambda: False) == "done"
        # Once a day, not again within it.
        assert disk.reads == [(b"b", "full"), (b"c", "full")]
    disk.failures.clear()
    disk.reads.clear()
    _run(store, disk, stopped=lambda: False)
    assert disk.reads == [(b"b", "full"), (b"c", "full")]
    assert len({held.key for held in contents(store.stored_files()).values()}) == 1


def test_a_run_after_an_interruption_has_what_is_left_of_the_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(same_file, "MAX_RUN_BYTES", 25)
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, *((name, b"x" * 10) for name in (b"a", b"b", b"c", b"d")))
    stop = [False]

    def stopping(path: bytes, stopped: Callable[[], bool]) -> None:
        stop[0] = path == b"b"

    disk.during = stopping
    clock = [1_000.0]
    now = [0.0]
    assert (
        _run(
            store,
            disk,
            stopped=lambda: stop[0],
            clock=lambda: clock[0],
            monotonic=lambda: now[0],
        )
        == "interrupted"
    )
    disk.during = lambda *_: None
    stop[0] = False
    disk.reads.clear()
    clock[0] += 60
    # 20 bytes are spent; the day has 5 left, so nothing more fits.
    assert _run(store, disk, stopped=lambda: False, clock=lambda: clock[0]) == "bytes"
    assert disk.reads == []
    # Time too: the day's time spent before carries on.
    store._connection.execute(
        "UPDATE census_hash_runs SET seconds=?", (same_file.MAX_RUN_SECONDS,)
    )
    store._connection.execute(
        "UPDATE census_hash_runs SET stopped_by='interrupted' "
        "WHERE run_id=(SELECT max(run_id) FROM census_hash_runs)"
    )
    assert _run(store, disk, stopped=lambda: False, clock=lambda: clock[0]) == "time"
    # A new day has the whole budget again.
    clock[0] += 86_400
    assert _run(store, disk, stopped=lambda: False, clock=lambda: clock[0]) == "done"
    assert disk.reads == [(b"c", "full"), (b"d", "full")]


class _Clocks:
    """A wall clock and a monotonic one that a read moves on."""

    def __init__(self) -> None:
        self.wall = 1_000.0
        self.now = 0.0

    def options(self, stopped: Callable[[], bool] = lambda: False) -> dict[str, object]:
        return {
            "stopped": stopped,
            "clock": lambda: self.wall,
            "monotonic": lambda: self.now,
        }


def _after(clocks: _Clocks, start: float, seconds: float) -> Callable[[], bool]:
    """A stop once `seconds` have passed since `start`."""
    return lambda: clocks.now - start >= seconds


def _past(disk: _Disk, reads: int) -> Callable[[], bool]:
    """A stop once a read past the first `reads` has begun."""
    return lambda: len(disk.reads) > reads


def _runs(store: SQLiteMountCensusStore) -> list[tuple[int, int, str | None]]:
    """Each kept run's day, own seconds and end."""
    return [
        (int(day), int(seconds), stopped_by)
        for day, seconds, stopped_by in store._connection.execute(
            "SELECT day,seconds,stopped_by FROM census_hash_runs ORDER BY run_id"
        )
    ]


def _timed(disk: _Disk, clocks: _Clocks, spent: dict[bytes, float]) -> None:
    """Each read of a named file takes its time, in steps of 10 seconds, and
    ends between two of them when it must."""

    def during(path: bytes, stopped: Callable[[], bool]) -> None:
        left = spent.get(path, 0.0)
        while left > 0:
            step = min(10.0, left)
            clocks.now += step
            left -= step
            # The bound is looked at between two chunks, not after the last.
            if left > 0 and stopped():
                raise HashStoppedError

    disk.during = during


def test_each_run_keeps_its_own_seconds_across_three_interruptions(
    tmp_path: Path,
) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    names = [bytes([97 + i]) for i in range(8)]
    _walk(store, disk, *((name, b"x" * 10) for name in names))
    clocks = _Clocks()
    _timed(disk, clocks, dict.fromkeys(names, 300.0))
    for _ in range(3):
        # Each run is stopped once its first read has ended.
        start = clocks.now
        assert (
            _run(
                store,
                disk,
                **clocks.options(_after(clocks, start, 300)),
            )
            == "interrupted"
        )
        clocks.wall += 600
    # Three runs of one read each: 300 seconds apiece, not a growing total.
    assert _runs(store) == [(1, 300, "interrupted")] * 3
    # The fourth has the day's 900 seconds left: three more reads, and the
    # fourth, begun with none left, is cut for the next day.
    reads = len(disk.reads)
    assert _run(store, disk, **clocks.options()) == "time"
    assert len(disk.reads) - reads == 4
    cut = disk.reads[-1][0]
    assert {t.file.path: t.failure for t in store.tied_files(10, 1)}[cut] == "cut"
    assert (
        sum(seconds for _, seconds, _ in _runs(store)) <= same_file.MAX_RUN_SECONDS + 10
    )


def test_twelve_interruptions_in_one_day_keep_the_whole_day_s_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(same_file, "MAX_RUN_BYTES", 125)
    store, disk = _store(tmp_path), _Disk(tmp_path)
    names = [bytes([97 + i]) for i in range(16)]
    _walk(store, disk, *((name, b"x" * 10) for name in names))
    clocks = _Clocks()
    for _ in range(12):
        reads = len(disk.reads)
        _run(store, disk, **clocks.options(_past(disk, reads)))
        clocks.wall += 60
    # More runs than are kept, all of one day: none is pruned.
    assert len(_runs(store)) == 12 and {day for day, _, _ in _runs(store)} == {1}
    assert len(disk.reads) == 12
    # 120 of the day's 125 bytes are spent; no 10-byte read fits.
    assert _run(store, disk, **clocks.options()) == "bytes"
    assert len(disk.reads) == 12
    # The next day prunes the earlier day's runs past the last ten.
    clocks.wall += 86_400
    assert _run(store, disk, **clocks.options()) == "done"
    assert len(_runs(store)) <= 11


def test_a_run_killed_during_a_read_has_counted_that_read_s_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, (b"a", b"x" * 10), (b"b", b"x" * 10))
    clocks = _Clocks()

    class Killed(BaseException):
        pass

    def killed(path: bytes, stopped: Callable[[], bool]) -> None:
        for _ in range(25):
            clocks.now += 10
            stopped()
        # No transaction is held while the file is read.
        other = sqlite3.connect(tmp_path / "mount-census.sqlite", timeout=0)
        other.execute("BEGIN EXCLUSIVE")
        other.execute("ROLLBACK")
        other.close()
        raise Killed

    disk.during = killed
    # A crash never reaches the run's last write: only what was noted stays.
    monkeypatch.setattr(store, "finish_hash_run", lambda *_: None)
    with pytest.raises(Killed):
        _run(store, disk, **clocks.options())
    (seconds,) = store._connection.execute(
        "SELECT seconds FROM census_hash_runs"
    ).fetchone()
    # 250 seconds of reading, noted once a minute: at most a minute is lost.
    assert 190 <= seconds <= 250
    clocks.wall += 60
    today = store.begin_hash_run(int(clocks.wall))
    assert (today.day, today.seconds_used) == (1, seconds)


def test_an_interrupted_long_read_finishes_the_next_day_and_is_not_too_slow(
    tmp_path: Path,
) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, (b"a", b"x" * 10), (b"b", b"x" * 10))
    clocks = _Clocks()
    # The first read takes 20 minutes; the second needs 20 and has 10 left.
    _timed(disk, clocks, {b"a": 1_200.0, b"b": 1_200.0})
    assert _run(store, disk, **clocks.options()) == "time"
    assert {t.file.path: t.failure for t in store.tied_files(10, _day(store))} == {
        b"a": None,
        b"b": "cut",
    }
    # Cut is not unread: it waits for the next day, and that day reads it.
    assert store.unread_files() == 0
    clocks.wall += 86_400
    disk.reads.clear()
    assert _run(store, disk, **clocks.options()) == "done"
    assert disk.reads == [(b"b", "full")]
    assert len({held.key for held in contents(store.stored_files()).values()}) == 1


def test_a_slow_file_does_not_hold_back_larger_ones_day_after_day(
    tmp_path: Path,
) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(
        store,
        disk,
        (b"x", b"s" * 5),
        (b"y", b"s" * 5),
        (b"a", b"x" * 10),
        (b"b", b"x" * 10),
        (b"c", b"y" * 20),
        (b"d", b"y" * 20),
    )
    clocks = _Clocks()
    # Two small files change as they are read, after ten minutes each, so each
    # later day tries them again first; `b` never ends within a day.
    disk.failures[b"x"] = FileChangedError()
    disk.failures[b"y"] = FileChangedError()
    _timed(disk, clocks, {b"x": 600.0, b"y": 600.0, b"a": 60.0, b"b": 10_000.0})
    assert _run(store, disk, **clocks.options()) == "time"
    assert [p for p, _ in disk.reads] == [b"x", b"y", b"a", b"b"]
    # Begun late, `b` was cut. The next day it goes first, with the whole day,
    # runs it out, and is too slow; the larger pair waits one day only.
    clocks.wall += 86_400
    disk.reads.clear()
    assert _run(store, disk, **clocks.options()) == "time"
    assert disk.reads == [(b"b", "full")]
    assert {t.file.path: t.failure for t in store.tied_files(10, 0)}[b"b"] == "too_slow"
    clocks.wall += 86_400
    disk.reads.clear()
    assert _run(store, disk, **clocks.options()) == "done"
    assert [p for p, _ in disk.reads] == [b"x", b"y", b"c", b"d"]


def test_a_cut_file_goes_before_another_of_its_size_that_keeps_changing(
    tmp_path: Path,
) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, *((name, b"x" * 10) for name in (b"a", b"b", b"c")))
    clocks = _Clocks()
    disk.failures[b"a"] = FileChangedError()
    _timed(disk, clocks, {b"a": 1_200.0, b"b": 1_200.0, b"c": 60.0})
    assert _run(store, disk, **clocks.options()) == "time"
    assert [p for p, _ in disk.reads] == [b"a", b"b"]
    clocks.wall += 86_400
    disk.reads.clear()
    _run(store, disk, **clocks.options())
    assert [p for p, _ in disk.reads][0] == b"b"
    assert _digests(store, 10)[b"b"] is not None


def test_bytes_of_a_read_that_is_ended_count_to_the_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, *((name, b"x" * _BIG) for name in (b"a", b"b")))
    stop = [False]

    def two_of_three(path: bytes, stopped: Callable[[], bool]) -> None:
        if disk.reads[-1] != (b"b", "full") or stop[0]:
            return
        assert not stopped()
        assert not stopped()
        stop[0] = True
        assert stopped()
        raise HashStoppedError

    disk.during = two_of_three
    assert _run(store, disk, stopped=lambda: stop[0]) == "interrupted"
    # Both samples, the first file, and two of the second's three MiB.
    read = 2 * 2 * END_SAMPLE + _BIG + 2 * END_SAMPLE
    run = store.last_hash_run()
    assert run is not None and run.bytes_read == read
    # The day has too little left to read it whole again.
    monkeypatch.setattr(same_file, "MAX_RUN_BYTES", read + _BIG - 1)
    assert _run(store, disk, stopped=lambda: False) == "bytes"


def test_the_time_bound_ends_a_run_between_chunks_and_the_file_is_read_again(
    tmp_path: Path,
) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, (b"a", b"x" * 10), (b"b", b"x" * 10), (b"c", b"x" * 10))
    now = [0.0]

    def slow(path: bytes, stopped: Callable[[], bool]) -> None:
        # The first read takes a minute, so the second begins late.
        now[0] += 60 if path == b"a" else same_file.MAX_RUN_SECONDS
        if path == b"b" and stopped():
            raise HashStoppedError

    disk.during = slow
    assert _run(store, disk, stopped=lambda: False, monotonic=lambda: now[0]) == "time"
    assert _digests(store, 10) == {
        b"a": _digests(store, 10)[b"a"],
        b"b": None,
        b"c": None,
    }
    disk.reads.clear()
    disk.during = lambda *_: None
    assert _run(store, disk, stopped=lambda: False) == "done"
    assert disk.reads == [(b"b", "full"), (b"c", "full")]


def test_a_stop_ends_the_run_within_one_chunk_and_a_restart_goes_on(
    tmp_path: Path,
) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, (b"a", b"x" * 10), (b"b", b"x" * 10), (b"c", b"x" * 10))
    stop = [False]

    def stopping(path: bytes, stopped: Callable[[], bool]) -> None:
        if path == b"b":
            stop[0] = True
            if stopped():
                raise HashStoppedError

    disk.during = stopping
    assert _run(store, disk, stopped=lambda: stop[0]) == "interrupted"
    assert disk.reads == [(b"a", "full"), (b"b", "full")]
    run = store.last_hash_run()
    assert run is not None and run.stopped_by == "interrupted"
    assert run_due(run, run.started_at + 1)
    stop[0] = False
    disk.reads.clear()
    disk.during = lambda *_: None
    assert _run(store, disk, stopped=lambda: False) == "done"
    assert disk.reads == [(b"b", "full"), (b"c", "full")]


def test_one_run_a_day_and_an_unfinished_run_goes_on_at_once() -> None:
    assert run_due(None, 5)
    assert not run_due(HashRun(100, 200, 1, "done", 100), 100 + 86_399)
    assert run_due(HashRun(100, 200, 1, "bytes", 100), 100 + 86_400)
    assert not run_due(HashRun(100, 200, 1, "time", 100), 150)
    assert run_due(HashRun(100, 200, 1, "interrupted", 100), 150)
    assert run_due(HashRun(100, None, 1, None, 100), 150)
    # The day starts with its first run, not with a run that went on with it.
    assert run_due(HashRun(90_000, 90_100, 1, "done", 100), 90_200)
    # A clock set back runs again rather than waiting for ever.
    assert run_due(HashRun(100, 200, 1, "done", 100), 50)


def test_a_run_left_unfinished_reads_as_interrupted(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.begin_hash_run(10)
    store.begin_hash_run(20)
    rows = store._connection.execute(
        "SELECT started_at,finished_at,stopped_by FROM census_hash_runs ORDER BY run_id"
    ).fetchall()
    assert rows == [(10, 20, "interrupted"), (20, None, None)]


def test_what_is_held_for_a_file_goes_once_a_walk_sees_it_changed(
    tmp_path: Path,
) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, (b"a", b"x" * 10), (b"b", b"x" * 10))
    _run(store, disk, stopped=lambda: False)
    walk_id = store.begin_walk(_MOUNT, 2)
    store.add_files(
        walk_id, [CensusFile(b"a", 10, 8, 1, 1), CensusFile(b"b", 10, 7, 1, 2)], 2
    )
    store.finish_walk(walk_id, WalkOutcome("complete", None, 2), 2)
    disk.reads.clear()
    _run(store, disk, stopped=lambda: False)
    # Only the file whose modification time moved is read again.
    assert disk.reads == [(b"a", "full")]
    count = store._connection.execute("SELECT count(*) FROM census_hashes").fetchone()
    assert count == (2,)


def test_the_store_keeps_no_change_time_and_no_bytes(tmp_path: Path) -> None:
    store = _store(tmp_path)
    columns = {
        row[1]
        for table in ("census_files", "census_hashes")
        for row in store._connection.execute(f"PRAGMA table_info({table})")
    }
    assert not {name for name in columns if "ctime" in name or "content" in name}
    assert {"ends", "digest", "failure"} <= columns


# Which works the proven bytes belong to.


def _entry(
    item: str, *, audio: bool = False, main: str | None = None, **changed: object
) -> CatalogueEntry:
    entry = CatalogueEntry(
        "primary",
        "ebooks",
        "library-1",
        item,
        1,
        item,
        ("Ada Example",),
        not audio,
        audio,
        "singular-supported",
        service_path=main,
        format="mp3" if audio else "epub",
        mount="books",
        item_path=item,
    )
    return replace(entry, **changed)  # type: ignore[arg-type]  # reason: each test changes only what it names.


class _Held:
    """A store's tied files and gaps, without a walk."""

    def __init__(
        self,
        files: list[StoredFile],
        gaps: list[Gap],
        under: dict[bytes, int],
        walked: tuple[str, ...] = (),
    ) -> None:
        self.files, self.held_gaps, self.under = files, gaps, under
        # Walked paths no other file's size ties, beside the tied ones.
        self.walked = walked

    def walked_paths(self) -> list[tuple[str, bytes]]:
        return [(file.mount, file.path) for file in self.files] + [
            (_MOUNT, path.encode()) for path in self.walked
        ]

    def stored_files(self) -> list[StoredFile]:
        return self.files

    def all_gaps(self, mount: str) -> tuple[Gap, ...]:
        return tuple(self.held_gaps)

    def files_under(self, mount: str, folder: bytes) -> int:
        return self.under.get(folder, 0)

    def last_hash_run(self) -> HashRun:
        return HashRun(1, 2, 0, "done", 1)

    def unread_files(self) -> int:
        return 0


def _held(path: str, digest: str, inode: int, size: int = 10) -> StoredFile:
    return StoredFile(_MOUNT, path.encode(), size, 1, inode, digest)


def _library(
    entries: list[CatalogueEntry], files: list[tuple[str, ItemFile]]
) -> MountedLibrary:
    return MountedLibrary(
        _MOUNT, "/books", "primary", "ebooks", tuple(entries), tuple(files)
    )


def test_files_inside_a_work_and_not_added_are_copies_of_the_work_they_match() -> None:
    held = _Held(
        [
            _held("A/A.epub", "1" * 64, 1),
            _held("B/B.epub", "2" * 64, 2),
            _held("B/B (1).epub", "2" * 64, 3),
            _held("Loose/A.epub", "1" * 64, 4),
            _held("Loose/Other.epub", "9" * 64, 5),
        ],
        [
            Gap(b"Loose/A.epub", 10, "not_added"),
            Gap(b"Loose/Other.epub", 10, "not_added"),
            Gap(b"B/B (1).epub", 10, "several_in_item", "B"),
        ],
        {},
    )
    found = same_files(
        held,  # type: ignore[arg-type]  # reason: the evidence reads only these three.
        [
            _library(
                [
                    _entry("A", main="A/A.epub"),
                    # One of several books: the entry names no main file.
                    _entry(
                        "B",
                        excluded="several_ebook_files",
                        classification="needs-attention",
                    ),
                ],
                [
                    ("A", ItemFile("A/A.epub", 10, False)),
                    ("B", ItemFile("B/B (1).epub", 10, True)),
                    ("B", ItemFile("B/B.epub", 10, False)),
                ],
            )
        ],
    )
    assert set(found.items) == {("primary", "ebooks", "A"), ("primary", "ebooks", "B")}
    assert [(c.of[2], c.path, c.placement) for c in found.copies] == [
        ("B", b"B/B (1).epub", "inside_item"),
        ("A", b"Loose/A.epub", "not_added"),
    ]


def test_a_file_inside_a_work_counts_only_while_its_stated_size_was_hashed() -> None:
    held = _Held(
        [
            _held("A/A.epub", "1" * 64, 1),
            _held("A/A (1).epub", "1" * 64, 2),
            _held("A/A (2).epub", "1" * 64, 3),
        ],
        [],
        {},
    )
    found = same_files(
        held,  # type: ignore[arg-type]  # reason: the evidence reads only these three.
        [
            _library(
                [_entry("A", main="A/A.epub")],
                [
                    ("A", ItemFile("A/A.epub", 10, False)),
                    # Audiobookshelf states another size: replaced since.
                    ("A", ItemFile("A/A (1).epub", 12, True)),
                    # No size stated: the digest stands.
                    ("A", ItemFile("A/A (2).epub", None, True)),
                ],
            )
        ],
    )
    assert [(c.path, c.placement) for c in found.copies] == [
        (b"A/A (2).epub", "inside_item")
    ]


def test_the_main_file_of_several_books_is_the_one_of_its_extras_format() -> None:
    entry = _entry(
        "P", excluded="several_ebook_files", classification="needs-attention"
    )
    kobo = [
        ItemFile("P/A.kepub.epub", 10, False),
        ItemFile("P/C.kepub.epub", 13, True),
        ItemFile("P/B.epub", 11, False),
    ]
    assert same_file.main_file(entry, kobo) == "P/A.kepub.epub"
    plain = [
        ItemFile("P/A.kepub.epub", 10, False),
        ItemFile("P/B.epub", 11, False),
        ItemFile("P/D.epub", 14, True),
    ]
    assert same_file.main_file(entry, plain) == "P/B.epub"
    # With no file of the extras' format left, none is its main file.
    assert same_file.main_file(entry, kobo[1:]) is None


def test_an_audiobook_is_matched_only_by_a_folder_of_every_one_of_its_tracks() -> None:
    held = _Held(
        [
            _held("Book/1.mp3", "1" * 64, 1),
            _held("Book/2.mp3", "2" * 64, 2),
            _held("Copy/b.mp3", "2" * 64, 3),
            _held("Copy/a.mp3", "1" * 64, 4),
            _held("Half/a.mp3", "1" * 64, 5),
            _held("Crowded/a.mp3", "1" * 64, 6),
            _held("Crowded/b.mp3", "2" * 64, 7),
        ],
        [
            Gap(b"Copy/a.mp3", 10, "not_added"),
            Gap(b"Copy/b.mp3", 10, "not_added"),
            Gap(b"Half/a.mp3", 10, "not_added"),
            Gap(b"Crowded/a.mp3", 10, "not_added"),
            Gap(b"Crowded/b.mp3", 10, "not_added"),
        ],
        # The crowded folder holds another file as well.
        {b"Copy": 2, b"Half": 1, b"Crowded": 3},
    )
    found = same_files(
        held,  # type: ignore[arg-type]  # reason: the evidence reads only these three.
        [
            _library(
                [_entry("Book", audio=True, size=20)],
                [
                    ("Book", ItemFile("Book/1.mp3", 10, False)),
                    ("Book", ItemFile("Book/2.mp3", 10, False)),
                ],
            )
        ],
    )
    assert [(c.path, c.tracks, c.size) for c in found.copies] == [(b"Copy", 2, 20)]


@pytest.mark.parametrize("size", [None, 21], ids=["not_located", "larger"])
def test_an_audiobook_with_a_track_elsewhere_proves_nothing(size: int | None) -> None:
    held = _Held(
        [_held("Book/1.mp3", "1" * 64, 1), _held("Copy/1.mp3", "1" * 64, 2)],
        [Gap(b"Copy/1.mp3", 10, "not_added")],
        {b"Copy": 1},
    )
    found = same_files(
        held,  # type: ignore[arg-type]  # reason: the evidence reads only these.
        [
            _library(
                [_entry("Book", audio=True, size=size)],
                [("Book", ItemFile("Book/1.mp3", 10, False))],
            )
        ],
    )
    assert (dict(found.items), found.copies) == ({}, ())


def test_an_audiobook_with_a_file_left_out_of_the_recording_is_not_the_whole_set() -> (
    None
):
    """Audiobookshelf plays X alone in A, whose list also holds Z; B is both."""
    paths = ("A/X.mp3", "A/Z.mp3", "B/X.mp3", "B/Z.mp3")
    held = _Held(
        [_held(path, path[2] * 64, inode) for inode, path in enumerate(paths, 1)],
        [],
        {},
    )
    found = same_files(
        held,  # type: ignore[arg-type]  # reason: the evidence reads only these.
        [
            _library(
                [
                    _entry("A", audio=True, size=10),
                    _entry("B", audio=True, size=20),
                ],
                [(path[0], ItemFile(path, 10, False)) for path in paths],
            )
        ],
    )
    assert set(found.items) == {("primary", "ebooks", "B")}


def test_a_file_two_libraries_of_a_mount_list_is_one_copy_and_never_a_work_s_own() -> (
    None
):
    held = _Held(
        [
            _held("A/A.epub", "1" * 64, 1),
            _held("A/A (1).epub", "1" * 64, 2),
            _held("A/Own.epub", "1" * 64, 3),
        ],
        [],
        {},
    )
    files = [
        ("A", ItemFile("A/A.epub", 10, False)),
        ("A", ItemFile("A/A (1).epub", 10, True)),
        ("A", ItemFile("A/Own.epub", 10, True)),
    ]
    entry = _entry("A", main="A/A.epub")
    found = same_files(
        held,  # type: ignore[arg-type]  # reason: the evidence reads only these.
        [
            _library([entry], files),
            replace(_library([replace(entry, library="more")], files), library="more"),
            replace(
                _library(
                    [replace(_entry("Own", main="A/Own.epub"), library="own")],
                    [("Own", ItemFile("A/Own.epub", 10, False))],
                ),
                library="own",
            ),
        ],
    )
    # The second library's work of the same file is no copy of the first's.
    assert set(found.items) == {("primary", "ebooks", "A"), ("primary", "own", "Own")}
    assert [copy.path for copy in found.copies] == [b"A/A (1).epub"]


_DECOMPOSED, _COMPOSED = "A/e\u0301.epub", "A/\u00e9.epub"


@pytest.mark.parametrize(
    ("listed", "walked", "proven"),
    [
        ((_COMPOSED,), (), True),
        # The listed file itself is on disk, with no proof of its own.
        ((_COMPOSED,), (_COMPOSED,), False),
        # Two on disk could be the one listed.
        (("A/e\u0301\u00e9.epub",), (), False),
        # One on disk is not both of two listed.
        ((_COMPOSED, _DECOMPOSED), (), False),
    ],
    ids=["one_form_each", "itself_unproven", "another_name", "two_listed"],
)
def test_another_unicode_form_is_taken_only_when_one_file_can_be_meant(
    listed: tuple[str, ...], walked: tuple[str, ...], proven: bool
) -> None:
    held = _Held(
        [_held(_DECOMPOSED, "1" * 64, 1), _held("B/B.epub", "1" * 64, 2)],
        [],
        {},
        walked,
    )
    found = same_files(
        held,  # type: ignore[arg-type]  # reason: the evidence reads only these.
        [
            _library(
                [_entry("A", main=listed[0])],
                [("A", ItemFile(path, None, False)) for path in listed],
            )
        ],
    )
    assert (("primary", "ebooks", "A") in found.items) == proven


def test_a_link_to_a_work_s_file_is_one_stored_file_with_it() -> None:
    held = _Held(
        [
            StoredFile(_MOUNT, b"A/A.epub", 10, 1, 1, None),
            StoredFile(_MOUNT, b"Spare/A.epub", 10, 1, 1, None),
        ],
        [Gap(b"Spare/A.epub", 10, "not_added")],
        {},
    )
    found = same_files(
        held,  # type: ignore[arg-type]  # reason: the evidence reads only these three.
        [
            _library(
                [_entry("A", main="A/A.epub")], [("A", ItemFile("A/A.epub", 10, False))]
            )
        ],
    )
    (copy,) = found.copies
    assert copy.storage == found.items[("primary", "ebooks", "A")].storage


def _seen_twice(tmp_path: Path) -> list[StoredFile]:
    """One folder on disk as two mounts show it, walked and stored: `books` is
    the folder itself and `all` the one around it, which also holds a link."""
    root = tmp_path / "disk"
    for name in ("books/A/A.epub", "books/I/01.mp3", "books/I/02.mp3"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
    (root / "Spare").mkdir()
    (root / "Spare/A.epub").hardlink_to(root / "books/A/A.epub")
    store = _store(tmp_path)
    for mount, folder in (("books", root / "books"), ("all", root)):
        files: list[CensusFile] = []
        outcome = walk_mount(str(folder), keep=files.extend, stopped=lambda: False)
        assert outcome is not None
        walk_id = store.begin_walk(mount, 1)
        assert store.add_files(walk_id, files, 1)
        assert store.finish_walk(walk_id, outcome, 1)
    return list(store.stored_files())


def _twice(
    files: list[StoredFile], *listed_by: str, gaps: tuple[Gap, ...] = ()
) -> SameFiles:
    """What two servers sharing the folder prove, when the mounts of
    `listed_by` have added its ebook and its audiobook."""
    libraries = []
    for mount, under in (("books", ""), ("all", "books/")):
        ebook, tracks = f"{under}A/A.epub", [f"{under}I/0{n}.mp3" for n in (1, 2)]
        entries = (
            _entry("A", connection=mount, main=ebook),
            _entry("I", connection=mount, audio=True, size=28),
        )
        listed = (
            ("A", ItemFile(ebook, 14, False)),
            *(("I", ItemFile(track, 14, False)) for track in tracks),
        )
        libraries.append(
            MountedLibrary(
                mount,
                f"/{mount}",
                mount,
                "ebooks",
                entries if mount in listed_by else (),
                listed if mount in listed_by else (),
            )
        )
    held = _Held(files, list(gaps), {b"I": 2})
    return same_files(held, libraries)  # type: ignore[arg-type]  # reason: the evidence reads only these.


def test_a_file_another_mount_shows_as_a_work_is_not_a_copy_not_added(
    tmp_path: Path,
) -> None:
    """Moving that "copy" would take the only file."""
    gaps = (
        Gap(b"A/A.epub", 14, "not_added"),
        Gap(b"I/01.mp3", 14, "not_added"),
        Gap(b"I/02.mp3", 14, "not_added"),
        Gap(b"Spare/A.epub", 14, "not_added"),
    )
    found = _twice(_seen_twice(tmp_path), "all", gaps=gaps)
    assert set(found.items) == {("all", "ebooks", "A"), ("all", "ebooks", "I")}
    # The other name of the stored file is a real link.
    (link,) = found.copies
    assert (link.mount, link.path) == ("all", b"Spare/A.epub")
    assert link.storage == found.items[link.of].storage


def test_a_file_no_work_holds_is_one_copy_however_many_mounts_show_it(
    tmp_path: Path,
) -> None:
    files = _seen_twice(tmp_path)
    # A work with the same bytes in a file of its own.
    key = "1" * 64
    files = [
        replace(file, digest=key) if file.path.endswith(b"A.epub") else file
        for file in files
        if not file.path.startswith(b"Spare")
    ]
    files.append(StoredFile("books", b"B/B.epub", 14, 1, 1, key))
    gaps = [Gap(b"A/A.epub", 14, "not_added"), Gap(b"books/A/A.epub", 14, "not_added")]
    libraries = [
        MountedLibrary(
            "books",
            "/books",
            "books",
            "ebooks",
            (_entry("B", connection="books", main="B/B.epub"),),
            (("B", ItemFile("B/B.epub", 14, False)),),
        ),
        MountedLibrary("all", "/all", "all", "ebooks", (), ()),
    ]
    found = same_files(_Held(files, gaps, {}), libraries)  # type: ignore[arg-type]  # reason: the evidence reads only these.
    assert [(copy.mount, copy.path) for copy in found.copies] == [
        ("all", b"books/A/A.epub")
    ]


def test_two_works_of_one_file_seen_through_two_mounts_prove_no_copy(
    tmp_path: Path,
) -> None:
    found = _twice(_seen_twice(tmp_path), "books", "all")
    assert set(found.items) == {("all", "ebooks", "A"), ("all", "ebooks", "I")}
    assert found.copies == ()


def test_works_of_one_file_with_other_titles_are_never_offered_as_removable(
    tmp_path: Path,
) -> None:
    """A Same file group recommends one work to keep, and removing the other's
    file would take the only one."""
    found = _twice(_seen_twice(tmp_path), "books", "all")
    works = [
        DuplicateCandidate(
            connection=connection,
            library="ebooks",
            item_id="A",
            title=title,
            authors=(author,),
            has_audio=False,
            format="epub",
            size=14,
            added_at=added,
            mount=connection,
            item_path="A",
        )
        for added, connection, title, author in (
            (1, "books", "Synthetic work", "Ada Example"),
            (2, "all", "Another title", "Ben Example"),
        )
    ]

    class Store:
        def read_duplicate_candidates(
            self, also: frozenset[tuple[str, str, str]] = frozenset()
        ) -> DuplicateCandidates:
            return DuplicateCandidates(
                tuple(work for work in works if work.identity in also),
                tuple(work.identity for work in works if work.identity not in also),
                (),
            )

    view = DuplicateWorks(Store(), {"books": "/books", "all": "/all"}, lambda: found)
    assert view.read(WorkIdentityLevel.TITLE_AND_CREATOR, {})["groups"] == []


def test_a_result_with_no_proven_bytes_names_nothing() -> None:
    held = _Held([StoredFile(_MOUNT, b"A/A.epub", 10, 1, 1, None)], [], {})
    found = same_files(
        held,  # type: ignore[arg-type]  # reason: the evidence reads only these three.
        [
            _library(
                [_entry("A", main="A/A.epub")], [("A", ItemFile("A/A.epub", 10, False))]
            )
        ],
    )
    assert (dict(found.items), found.copies) == ({}, ())


def test_how_far_the_comparison_is_and_how_many_files_were_not_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store, disk = _store(tmp_path), _Disk(tmp_path)
    assert same_file.progress(store.last_hash_run()) == "not_started"
    _walk(store, disk, *((name, b"x" * 10) for name in (b"a", b"b", b"c", b"d")))
    disk.failures[b"b"] = FileUnreadableError()
    monkeypatch.setattr(same_file, "MAX_RUN_BYTES", 25)
    assert _run(store, disk, stopped=lambda: False) == "bytes"
    assert same_file.progress(store.last_hash_run()) == "in_progress"
    assert store.unread_files() == 1
    monkeypatch.setattr(same_file, "MAX_RUN_BYTES", 100)
    assert _run(store, disk, stopped=lambda: False) == "done"
    assert same_file.progress(store.last_hash_run()) == "finished"
    # Tried again on the later day, it still could not be read.
    assert store.unread_files() == 1
    # A mount set up that the last run left out, or never read, is not
    # compared yet, so the comparison is not finished.
    assert store.last_hash_run().mounts == {_MOUNT}  # type: ignore[union-attr]  # reason: a run was made above.
    assert same_file.progress(store.last_hash_run(), {_MOUNT, "spare"}) == "in_progress"
    assert same_file.progress(store.last_hash_run(), {_MOUNT}) == "finished"


def test_a_file_not_added_belongs_to_the_library_whose_folder_it_lies_in() -> None:
    """Two libraries on one mount: the first set up is not every file's."""
    paths = ["E/A.epub", "Audio/A.epub", "Audio/Kids/A.epub", "Both/A.epub", "A.epub"]
    decomposed = "Cafe\u0301/A.epub"
    held = _Held(
        [
            _held("E/A/A.epub", "1" * 64, 1),
            *(_held(p, "1" * 64, i) for i, p in enumerate([*paths, decomposed], 2)),
        ],
        [Gap(p.encode(), 10, "not_added") for p in [*paths, decomposed]],
        {},
    )
    ebooks, audio = ("primary", "ebooks"), ("primary", "audio")
    kids, cafe = ("primary", "kids"), ("primary", "cafe")
    found = same_files(
        held,  # type: ignore[arg-type]  # reason: the evidence reads only these three.
        [
            _library(
                [_entry("A", main="E/A/A.epub")],
                [("A", ItemFile("E/A/A.epub", 10, False))],
            )
        ],
        folders={
            _MOUNT: [
                (ebooks, "/books/E/"),
                (audio, "/books/Audio"),
                (kids, "/books/Audio/Kids"),
                (ebooks, "/books/Both"),
                (audio, "/books/Both"),
                (cafe, "/books/Caf\u00e9"),
            ]
        },
    )
    assert {copy.path.decode(): copy.library for copy in found.copies} == {
        "E/A.epub": ebooks,
        "Audio/A.epub": audio,
        "Audio/Kids/A.epub": kids,
        # Two libraries share the folder, and none holds the mount's own.
        "Both/A.epub": None,
        "A.epub": None,
        decomposed: cafe,
    }


def test_of_two_folders_that_differ_only_in_unicode_form_the_file_s_own_counts() -> (
    None
):
    composed, decomposed = "Caf\u00e9", "Cafe\u0301"
    held = _Held(
        [
            _held("E/A.epub", "1" * 64, 1),
            _held(f"{composed}/A.epub", "1" * 64, 2),
            _held(f"{decomposed}/A.epub", "1" * 64, 3),
        ],
        [
            Gap(f"{folder}/A.epub".encode(), 10, "not_added")
            for folder in (composed, decomposed)
        ],
        {},
    )
    one, two = ("primary", "one"), ("primary", "two")
    found = same_files(
        held,  # type: ignore[arg-type]  # reason: the evidence reads only these three.
        [
            _library(
                [_entry("A", main="E/A.epub")], [("A", ItemFile("E/A.epub", 10, False))]
            )
        ],
        folders={_MOUNT: [(one, f"/books/{composed}"), (two, f"/books/{decomposed}")]},
    )
    assert {copy.path.decode(): copy.library for copy in found.copies} == {
        f"{composed}/A.epub": one,
        f"{decomposed}/A.epub": two,
    }


def test_a_slow_store_does_not_keep_a_file_that_is_too_slow_for_ever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The time the store took before the day's first read is no other read's."""
    store, disk = _store(tmp_path), _Disk(tmp_path)
    _walk(store, disk, (b"a", b"x" * 10), (b"b", b"x" * 10))
    clocks = _Clocks()
    _timed(disk, clocks, {b"a": 10_000.0})
    tied_files = store.tied_files

    def slow(size: int, day: int) -> tuple[TiedFile, ...]:
        clocks.now += 5
        return tied_files(size, day)

    monkeypatch.setattr(store, "tied_files", slow)
    assert _run(store, disk, **clocks.options()) == "time"
    assert {t.file.path: t.failure for t in tied_files(10, 0)}[b"a"] == "too_slow"
