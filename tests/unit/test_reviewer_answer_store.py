"""The reviewer-answer store keeps admitted answers and never fails a request.

It follows ADR-0101's provider-answer store (absent or exact, owner-only,
refused without mutation, each row checked when read), with its own table,
row bound and ceiling (#2150, ADR-0112).
"""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import os
import sqlite3
import stat
import threading
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence import reviewer_answers
from mechanical_librarian.adapters.persistence.reviewer_answers import (
    SQLiteReviewerAnswerStore,
    open_reviewer_answer_store,
)
from mechanical_librarian.application.metadata_report import MetadataReportError

_KEY = "d" * 64


def _events(captured: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in captured.splitlines() if line]


def _path(tmp_path: Path) -> Path:
    return tmp_path / "reviewer-answers.sqlite"


def _store(tmp_path: Path) -> SQLiteReviewerAnswerStore:
    return SQLiteReviewerAnswerStore.open(_path(tmp_path))


def test_an_absent_store_is_created_owner_only_and_reopens(tmp_path: Path) -> None:
    path = _path(tmp_path)
    store = SQLiteReviewerAnswerStore.open(path)
    store.put("description_rewrite", _KEY, '{"answer":1}')
    store.close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    reopened = SQLiteReviewerAnswerStore.open(path)
    assert reopened.get("description_rewrite", _KEY) == '{"answer":1}'
    assert reopened.get("cover_observation", _KEY) is None
    reopened.close()


def _extra_index(connection: sqlite3.Connection) -> None:
    connection.execute("CREATE INDEX extra ON reviewer_answers(payload_bytes)")


def _altered_table(connection: sqlite3.Connection) -> None:
    connection.execute("DROP INDEX reviewer_answers_by_age")
    connection.execute("DROP TABLE reviewer_answers")
    connection.execute("CREATE TABLE reviewer_answers(task TEXT)")


def _extra_table(connection: sqlite3.Connection) -> None:
    connection.execute("CREATE TABLE other(value TEXT)")


@pytest.mark.parametrize(
    "change",
    (_extra_index, _altered_table, _extra_table),
    ids=("extra_index", "altered_table", "extra_table"),
)
def test_a_store_that_is_not_exact_is_refused_unchanged(
    tmp_path: Path, change: object
) -> None:
    path = _path(tmp_path)
    _store(tmp_path).close()
    connection = sqlite3.connect(path)
    change(connection)  # type: ignore[operator]  # reason: each parameter is one of the three schema edits above
    connection.commit()
    connection.close()
    before = path.read_bytes()
    with pytest.raises(MetadataReportError):
        SQLiteReviewerAnswerStore.open(path)
    assert path.read_bytes() == before


def test_an_exact_schema_in_another_text_encoding_is_refused_unchanged(
    tmp_path: Path,
) -> None:
    """Every bound a read applies is in UTF-8 bytes, so a UTF-16 copy of the
    exact schema is not this store."""
    path = tmp_path / "reviewer-answers.sqlite"
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA encoding='UTF-16le'")
    for _kind, _name, sql in reviewer_answers._EXPECTED_OBJECTS[::-1]:
        connection.execute(sql)
    connection.commit()
    connection.close()
    path.chmod(0o600)
    before = path.read_bytes()
    with pytest.raises(MetadataReportError):
        SQLiteReviewerAnswerStore.open(path)
    assert path.read_bytes() == before


def test_a_provider_answer_file_is_not_a_reviewer_answer_file(tmp_path: Path) -> None:
    from mechanical_librarian.adapters.persistence.provider_responses import (
        SQLiteProviderResponseStore,
    )

    path = _path(tmp_path)
    SQLiteProviderResponseStore.open(path).close()
    before = path.read_bytes()
    with pytest.raises(MetadataReportError):
        SQLiteReviewerAnswerStore.open(path)
    assert path.read_bytes() == before


def test_a_symlink_or_shared_file_is_refused_and_left_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "elsewhere.sqlite"
    _store(tmp_path).close()
    _path(tmp_path).rename(target)
    before = target.read_bytes()
    link = _path(tmp_path)
    link.symlink_to(target)
    with pytest.raises(MetadataReportError):
        SQLiteReviewerAnswerStore.open(link)
    assert target.read_bytes() == before and link.is_symlink()

    link.unlink()
    target.rename(link)
    link.chmod(0o644)
    capsys.readouterr()
    assert open_reviewer_answer_store(link) is None
    assert link.read_bytes() == before
    assert _events(capsys.readouterr().err) == [
        {
            "event": "reviewer_answer_store",
            "level": "warning",
            "store_fault": "unavailable",
        }
    ]


def test_a_corrupt_row_is_a_deleted_miss_with_one_event(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _path(tmp_path)
    store = SQLiteReviewerAnswerStore.open(path)
    store.put("cover_observation", "a" * 64, "first answer")
    store.put("cover_observation", "b" * 64, "second answer")
    store.put("cover_observation", "c" * 64, "third answer")
    store.close()
    connection = sqlite3.connect(path)
    # Same length, different bytes: only the digest can tell.
    tampered = zlib.compress(b"forged answ!")
    connection.execute(
        "UPDATE reviewer_answers SET payload=?,stored_bytes=? WHERE key=?",
        (tampered, len(tampered), "a" * 64),
    )
    connection.execute(
        "UPDATE reviewer_answers SET payload=x'00',stored_bytes=1 WHERE key=?",
        ("b" * 64,),
    )
    # Bytes that are not UTF-8 under a matching digest and length.
    invalid = b"\xff\xfe answer"
    connection.execute(
        "UPDATE reviewer_answers SET payload=?,stored_bytes=?,payload_digest=?,"
        "payload_bytes=? WHERE key=?",
        (
            zlib.compress(invalid),
            len(zlib.compress(invalid)),
            hashlib.sha256(invalid).hexdigest(),
            len(invalid),
            "c" * 64,
        ),
    )
    connection.commit()
    connection.close()

    store = SQLiteReviewerAnswerStore.open(path)
    capsys.readouterr()
    for key in "abc":
        assert store.get("cover_observation", key * 64) is None
    assert (
        _events(capsys.readouterr().err)
        == [
            {
                "event": "reviewer_answer_store",
                "level": "warning",
                "reviewer_task": "cover_observation",
                "store_fault": "row_corrupt",
            }
        ]
        * 3
    )
    assert store._connection.execute(
        "SELECT count(*) FROM reviewer_answers"
    ).fetchone() == (0,)
    store.close()


def test_an_overlong_stored_value_is_refused_before_it_is_read(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _path(tmp_path)
    store = SQLiteReviewerAnswerStore.open(path)
    # The largest answer the store keeps, at its least compressible, fits.
    largest = os.urandom(reviewer_answers.MAX_PAYLOAD_BYTES // 2).hex()
    store.put("description_rewrite", "a" * 64, largest)
    store.put("description_rewrite", "b" * 64, "answer")
    assert store.get("description_rewrite", "a" * 64) == largest
    store.close()
    connection = sqlite3.connect(path)
    overlong = b"\0" * (reviewer_answers._MAX_STORED_BYTES + 1)
    connection.execute(
        "UPDATE reviewer_answers SET payload=?,stored_bytes=? WHERE key=?",
        (overlong, len(overlong), "b" * 64),
    )
    connection.commit()
    connection.close()

    fetched: list[object] = []
    verified = reviewer_answers._verified

    def spy(
        payload_digest: object, payload_bytes: object, stored: object, limit: int
    ) -> object:
        fetched.append(stored)
        return verified(payload_digest, payload_bytes, stored, limit)

    monkeypatch.setattr(reviewer_answers, "_verified", spy)
    store = SQLiteReviewerAnswerStore.open(path)
    capsys.readouterr()
    assert store.get("description_rewrite", "b" * 64) is None
    assert fetched == [None]
    assert [event["store_fault"] for event in _events(capsys.readouterr().err)] == [
        "row_corrupt"
    ]
    store.close()


def test_a_digest_or_name_past_its_byte_bound_never_leaves_sqlite(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """length() stops at a NUL, so a CHECK cannot bound these; the reads do."""
    path = _path(tmp_path)
    store = SQLiteReviewerAnswerStore.open(path)
    store.put("description_rewrite", "a" * 64, "answer")
    store.put("description_rewrite", "b" * 64, "answer")
    store.close()
    padded = "e" * 64 + "\0" + "x" * 4096
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA ignore_check_constraints=ON")
    connection.execute(
        "UPDATE reviewer_answers SET payload_digest=? WHERE key=?",
        (padded, "a" * 64),
    )
    connection.execute(
        "UPDATE reviewer_answers SET key=? WHERE key=?", (padded, "b" * 64)
    )
    connection.commit()
    connection.close()

    fetched: list[object] = []
    verified = reviewer_answers._verified

    def spy(
        payload_digest: object, payload_bytes: object, stored: object, limit: int
    ) -> object:
        fetched.append(payload_digest)
        return verified(payload_digest, payload_bytes, stored, limit)

    monkeypatch.setattr(reviewer_answers, "_verified", spy)
    store = SQLiteReviewerAnswerStore.open(path)
    capsys.readouterr()
    assert store.get("description_rewrite", "a" * 64) is None
    assert fetched == [None]
    assert [event["store_fault"] for event in _events(capsys.readouterr().err)] == [
        "row_corrupt"
    ]
    # The read removed its row; the one with the padded name is never
    # brought out for removal. Once nothing else is left, removal deletes it
    # in SQLite rather than keeping the store over its ceiling.
    assert store._connection.execute(
        "SELECT count(*) FROM reviewer_answers"
    ).fetchone() == (1,)
    assert store._connection.execute(reviewer_answers._OLDEST).fetchall() == []
    monkeypatch.setattr(reviewer_answers, "MAX_STORE_BYTES", 1)
    store.put("description_rewrite", "c" * 64, "answer")
    assert store._connection.execute(
        "SELECT count(*) FROM reviewer_answers"
    ).fetchone() == (0,)
    store.close()


def test_an_answer_over_the_row_bound_is_not_kept(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put(
        "description_rewrite", _KEY, "x" * (reviewer_answers.MAX_PAYLOAD_BYTES + 1)
    )
    store.put("description_rewrite", "e" * 64, "")
    assert store._connection.execute(
        "SELECT count(*) FROM reviewer_answers"
    ).fetchone() == (0,)
    store.close()


def test_the_schema_refuses_an_unknown_task_and_a_long_payload(tmp_path: Path) -> None:
    path = _path(tmp_path)
    _store(tmp_path).close()
    connection = sqlite3.connect(path)
    for row in (
        ("provider_lookup", _KEY, 1, _KEY, 1, b"x", 1),
        ("cover_observation", _KEY, 1, _KEY, 65_537, b"x", 1),
        ("cover_observation", "D" * 64, 1, _KEY, 1, b"x", 1),
        ("cover_observation", _KEY, 253_402_300_800_000_000, _KEY, 1, b"x", 1),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO reviewer_answers VALUES(?,?,?,?,?,?,?)", row
            )
    connection.close()


def test_a_store_that_cannot_be_used_degrades_with_one_event(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _store(tmp_path)
    store.put("cover_taste_judge", _KEY, "kept")
    blocker = sqlite3.connect(_path(tmp_path), timeout=0)
    blocker.execute("BEGIN IMMEDIATE")
    capsys.readouterr()
    # Another writer holds the lock past the busy timeout: the write is
    # skipped, and a read still answers.
    store.put("cover_taste_judge", "e" * 64, "other")
    store.discard("cover_taste_judge", _KEY, "kept")
    blocker.execute("ROLLBACK")
    blocker.close()
    assert store.get("cover_taste_judge", _KEY) == "kept"
    assert store.get("cover_taste_judge", "e" * 64) is None
    store.close()
    assert store.get("cover_taste_judge", _KEY) is None
    assert [
        (event["store_fault"], event["reviewer_task"])
        for event in _events(capsys.readouterr().err)
    ] == [
        ("write_failed", "cover_taste_judge"),
        ("write_failed", "cover_taste_judge"),
        ("read_failed", "cover_taste_judge"),
    ]


def test_a_hit_writes_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put("description_rewrite", _KEY, "answer")
    connection = store._connection
    before = connection.total_changes
    assert store.get("description_rewrite", _KEY) == "answer"
    assert connection.total_changes == before
    store.close()


def test_the_last_answer_written_replaces_whatever_the_clock_says(
    tmp_path: Path,
) -> None:
    """#2536: a Retry's answer replaces the kept one (ADR-0112 s6), also when
    the held one carries a later time, as after the clock stepped back; the
    kept time never moves back, so pruning still treats it as the newest."""
    store = _store(tmp_path)
    store.put("cover_observation", _KEY, "old")
    store.put("cover_observation", _KEY, "new")
    assert store.get("cover_observation", _KEY) == "new"
    latest = 253402300799999999
    store._connection.execute("UPDATE reviewer_answers SET stored_at_us=?", (latest,))
    store.put("cover_observation", _KEY, "retried")
    assert store.get("cover_observation", _KEY) == "retried"
    assert store._connection.execute(
        "SELECT count(*),max(stored_at_us) FROM reviewer_answers"
    ).fetchone() == (1, latest)
    store.close()


def test_a_discard_removes_one_answer(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.put("cover_observation", _KEY, "observed")
    store.put("description_rewrite", _KEY, "rewritten")
    store.discard("cover_observation", _KEY, "observed")
    assert store.get("cover_observation", _KEY) is None
    assert store.get("description_rewrite", _KEY) == "rewritten"
    store.close()


def test_a_discard_leaves_an_answer_that_replaced_the_refused_one(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    store.put("cover_observation", _KEY, "refused")
    # Another preparation keeps a clean answer before this one discards.
    store.put("cover_observation", _KEY, "replacement")
    store.discard("cover_observation", _KEY, "refused")
    assert store.get("cover_observation", _KEY) == "replacement"
    store.close()


def test_a_failed_write_keeps_the_lock_until_it_is_rolled_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No other caller on the connection can read a write being undone."""
    store = _store(tmp_path)
    free: list[bool] = []
    rollback = store._rollback

    def checked() -> None:
        probe = threading.Thread(
            target=lambda: free.append(store._lock.acquire(blocking=False))
        )
        probe.start()
        probe.join()
        rollback()

    def failing(_connection: sqlite3.Connection) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "_rollback", checked)
    monkeypatch.setattr(reviewer_answers, "_prune", failing)
    store.put("cover_observation", _KEY, "observed")
    assert free == [False]
    assert store.get("cover_observation", _KEY) is None
    store.close()


def test_the_ceiling_removes_the_answers_kept_longest_ago(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    bodies = {key: os.urandom(400).hex() for key in "abcd"}
    sizes = {key: len(zlib.compress(body.encode())) for key, body in bodies.items()}
    monkeypatch.setattr(
        reviewer_answers, "MAX_STORE_BYTES", sizes["c"] + sizes["d"] + 1
    )
    # One microsecond apart, so the order kept is the order written.
    ticks = iter(range(1_000, 10_000_000, 1_000))
    monkeypatch.setattr(reviewer_answers.time, "time_ns", lambda: next(ticks))
    for key in "abc":
        store.put("cover_observation", key * 64, bodies[key])
    store.put("cover_observation", "d" * 64, bodies["d"])
    held = {
        key for key in "abcd" if store.get("cover_observation", key * 64) == bodies[key]
    }
    assert held == {"c", "d"}
    store.close()


def test_the_size_sum_and_the_oldest_first_removal_read_only_the_index(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    for query in (
        reviewer_answers._TOTAL,
        reviewer_answers._OLDEST,
    ):
        plan = " ".join(
            row[-1] for row in store._connection.execute("EXPLAIN QUERY PLAN " + query)
        )
        assert "COVERING INDEX reviewer_answers_by_age" in plan, plan
    store.close()


def _write_many(path: str, prefix: str) -> None:
    store = SQLiteReviewerAnswerStore.open(Path(path))
    for index in range(20):
        key = hashlib.sha256(f"{prefix}{index}".encode()).hexdigest()
        store.put("description_rewrite", key, prefix * 50)
    store.close()


def test_two_processes_write_at_once(tmp_path: Path) -> None:
    path = _path(tmp_path)
    _store(tmp_path).close()
    workers = [
        multiprocessing.Process(target=_write_many, args=(str(path), prefix))
        for prefix in ("left", "right")
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
        assert worker.exitcode == 0
    store = SQLiteReviewerAnswerStore.open(path)
    assert store._connection.execute(
        "SELECT count(*) FROM reviewer_answers"
    ).fetchone() == (40,)
    store.close()


class _DiesAtCommit:
    """A connection that ends the process when `put` commits."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def execute(self, sql: str, parameters: tuple[object, ...] = ()) -> sqlite3.Cursor:
        if sql == "COMMIT":
            os._exit(0)
        return self._connection.execute(sql, parameters)


def _killed_in_put(path: str) -> None:
    store = SQLiteReviewerAnswerStore.open(Path(path))
    # Enough to spill past the page cache, so the file itself is changed.
    store._connection.execute("PRAGMA cache_size=1")
    store._connection = _DiesAtCommit(store._connection)  # type: ignore[assignment]  # reason: the proxy forwards every statement but COMMIT
    store.put("cover_taste_judge", _KEY, os.urandom(30_000).hex())


def test_a_write_killed_mid_commit_is_rolled_back(tmp_path: Path) -> None:
    path = _path(tmp_path)
    store = _store(tmp_path)
    store.put("cover_taste_judge", _KEY, "earlier")
    store.close()
    worker = multiprocessing.Process(target=_killed_in_put, args=(str(path),))
    worker.start()
    worker.join(60)
    assert worker.exitcode == 0
    assert Path(f"{path}-journal").exists()

    store = SQLiteReviewerAnswerStore.open(path)
    assert store.get("cover_taste_judge", _KEY) == "earlier"
    assert not Path(f"{path}-journal").exists()
    store.close()


def test_kept_reads_one_tasks_answers_in_pages_with_their_times(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    keys = [f"{index:064x}" for index in range(600)]
    for key in keys:
        store.put("cover_observation", key, f"answer {key}")
    store.put("description_rewrite", "f" * 64, "another task's answer")
    times = dict(
        store._connection.execute(
            "SELECT key,stored_at_us FROM reviewer_answers "
            "WHERE task='cover_observation'"
        ).fetchall()
    )
    before = store._connection.total_changes
    assert list(store.kept("cover_observation")) == [
        (times[key], key, f"answer {key}") for key in keys
    ]
    assert store._connection.total_changes == before
    store.close()


def test_kept_leaves_the_store_free_between_its_answers(tmp_path: Path) -> None:
    store = _store(tmp_path)
    for index in range(300):
        store.put("cover_observation", f"{index:064x}", "answer")

    def free() -> bool:
        taken = store._lock.acquire(blocking=False)
        if taken:
            store._lock.release()
        return taken

    with ThreadPoolExecutor(max_workers=1) as other:
        assert all(other.submit(free).result() for _ in store.kept("cover_observation"))
    store.close()


def test_kept_skips_a_failing_row_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _path(tmp_path)
    store = SQLiteReviewerAnswerStore.open(path)
    for key in "abc":
        store.put("cover_observation", key * 64, f"answer {key}")
    store.close()
    connection = sqlite3.connect(path)
    tampered = zlib.compress(b"forged a")
    connection.execute(
        "UPDATE reviewer_answers SET payload=?,stored_bytes=? WHERE key=?",
        (tampered, len(tampered), "b" * 64),
    )
    connection.commit()
    connection.close()

    store = SQLiteReviewerAnswerStore.open(path)
    capsys.readouterr()
    before = store._connection.total_changes
    assert [key for _at, key, _answer in store.kept("cover_observation")] == [
        "a" * 64,
        "c" * 64,
    ]
    assert store._connection.total_changes == before
    assert store._connection.execute(
        "SELECT count(*) FROM reviewer_answers"
    ).fetchone() == (3,)
    assert capsys.readouterr().err == ""
    store.close()


def test_kept_never_brings_out_a_name_or_digest_past_its_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _path(tmp_path)
    store = SQLiteReviewerAnswerStore.open(path)
    for key in "abc":
        store.put("cover_observation", key * 64, "answer")
    store.close()
    padded = "e" * 64 + "\0" + "x" * 4096
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA ignore_check_constraints=ON")
    connection.execute(
        "UPDATE reviewer_answers SET payload_digest=? WHERE key=?", (padded, "a" * 64)
    )
    connection.execute(
        "UPDATE reviewer_answers SET key=? WHERE key=?", (padded, "b" * 64)
    )
    connection.commit()
    connection.close()

    fetched: list[object] = []
    verified = reviewer_answers._verified

    def spy(
        payload_digest: object, payload_bytes: object, stored: object, limit: int
    ) -> object:
        fetched.append(payload_digest)
        return verified(payload_digest, payload_bytes, stored, limit)

    monkeypatch.setattr(reviewer_answers, "_verified", spy)
    store = SQLiteReviewerAnswerStore.open(path)
    assert [key for _at, key, _answer in store.kept("cover_observation")] == ["c" * 64]
    assert fetched == [None, hashlib.sha256(b"answer").hexdigest()]
    store.close()


def test_kept_reads_by_the_primary_key(tmp_path: Path) -> None:
    store = _store(tmp_path)
    plan = " ".join(
        row[-1]
        for row in store._connection.execute(
            "EXPLAIN QUERY PLAN " + reviewer_answers._KEPT,
            (1, "cover_observation", ""),
        )
    )
    assert "USING PRIMARY KEY (task=? AND key>?)" in plan, plan
    store.close()


def test_kept_from_a_store_that_cannot_be_read_ends_with_one_event(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _store(tmp_path)
    store.put("cover_observation", _KEY, "kept")
    store.close()
    capsys.readouterr()
    assert list(store.kept("cover_observation")) == []
    assert _events(capsys.readouterr().err) == [
        {
            "event": "reviewer_answer_store",
            "level": "warning",
            "reviewer_task": "cover_observation",
            "store_fault": "read_failed",
        }
    ]
