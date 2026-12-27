"""The cover-download store keeps clean downloads and never fails a caller.

It follows the private stores' rules (absent or exact, owner-only, refused
without mutation, each row checked when read), keeps each picture once, and
removes the downloads fetched longest ago past its ceiling (#2151, ADR-0113).
"""

from __future__ import annotations

import hashlib
import inspect
import json
import multiprocessing
import os
import sqlite3
import stat
import threading
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence import cover_downloads
from mechanical_librarian.adapters.persistence.cover_downloads import (
    KeptCover,
    SQLiteCoverDownloadStore,
    cover_download_key,
    open_cover_download_store,
)
from mechanical_librarian.application.metadata_report import (
    CoverRedirects,
    MetadataReportError,
)
from mechanical_librarian.domain.cover_evidence import CoverFinalHost

_URL = "https://assets.example.invalid/covers/1.jpg"
_OPEN_LIBRARY = "https://covers.openlibrary.org/b/id/7-L.jpg?default=false"
_NONE = CoverRedirects.NONE
_ARCHIVE = CoverRedirects.OPEN_LIBRARY_ARCHIVE


def _events(captured: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in captured.splitlines() if line]


def _path(tmp_path: Path) -> Path:
    return tmp_path / "cover-downloads.sqlite"


def _store(tmp_path: Path) -> SQLiteCoverDownloadStore:
    return SQLiteCoverDownloadStore.open(_path(tmp_path))


def _keep(
    store: SQLiteCoverDownloadStore,
    url: str,
    content: bytes,
    at: int = 1,
    redirects: CoverRedirects = _NONE,
    host: CoverFinalHost | None = None,
) -> None:
    store.keep(url, redirects, content, "image/jpeg", host, at)


def _count(store: SQLiteCoverDownloadStore, table: str) -> int:
    (value,) = store._connection.execute(f"SELECT count(*) FROM {table}").fetchone()
    return int(value)


def test_an_absent_store_is_created_owner_only_and_reopens(tmp_path: Path) -> None:
    path = _path(tmp_path)
    store = SQLiteCoverDownloadStore.open(path)
    _keep(store, _URL, b"picture")
    store.keep(
        _OPEN_LIBRARY,
        _ARCHIVE,
        b"archived",
        "image/png",
        CoverFinalHost.US_ARCHIVE,
        2,
    )
    store.close()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    reopened = SQLiteCoverDownloadStore.open(path)
    assert reopened.get(_URL, _NONE) == KeptCover(b"picture", "image/jpeg", None)
    assert reopened.get(_OPEN_LIBRARY, _ARCHIVE) == KeptCover(
        b"archived", "image/png", CoverFinalHost.US_ARCHIVE
    )
    assert reopened.get(_URL, _ARCHIVE) is None
    reopened.close()


def _extra_index(connection: sqlite3.Connection) -> None:
    connection.execute("CREATE INDEX extra ON cover_downloads(media_type)")


def _altered_table(connection: sqlite3.Connection) -> None:
    connection.execute("DROP TABLE cover_downloads")
    connection.execute("CREATE TABLE cover_downloads(address_digest TEXT)")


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
        SQLiteCoverDownloadStore.open(path)
    assert path.read_bytes() == before


def test_a_reviewer_answer_file_is_not_a_cover_download_file(tmp_path: Path) -> None:
    from mechanical_librarian.adapters.persistence.reviewer_answers import (
        SQLiteReviewerAnswerStore,
    )

    path = _path(tmp_path)
    SQLiteReviewerAnswerStore.open(path).close()
    before = path.read_bytes()
    with pytest.raises(MetadataReportError):
        SQLiteCoverDownloadStore.open(path)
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
        SQLiteCoverDownloadStore.open(link)
    assert target.read_bytes() == before and link.is_symlink()

    link.unlink()
    target.rename(link)
    link.chmod(0o644)
    capsys.readouterr()
    assert open_cover_download_store(link) is None
    assert link.read_bytes() == before
    assert _events(capsys.readouterr().err) == [
        {
            "event": "cover_download_store",
            "level": "warning",
            "store_fault": "unavailable",
        }
    ]


def _tamper(path: Path, *statements: str) -> None:
    connection = sqlite3.connect(path)
    # The schema's CHECKs would refuse most of these; a file edited outside
    # the store is not bound by them.
    connection.execute("PRAGMA ignore_check_constraints=ON")
    for statement in statements:
        connection.execute(statement)
    connection.commit()
    connection.close()


def _address(url: str, redirects: CoverRedirects = _NONE) -> str:
    return cover_download_key(url, redirects)


def test_each_read_check_turns_a_disagreeing_row_into_a_deleted_miss(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _path(tmp_path)
    store = SQLiteCoverDownloadStore.open(path)
    urls = [f"{_URL}?n={index}" for index in range(7)]
    for index, url in enumerate(urls):
        _keep(store, url, f"picture-{index}".encode())
    store.keep(
        _OPEN_LIBRARY,
        _ARCHIVE,
        b"archived",
        "image/jpeg",
        CoverFinalHost.ARCHIVE,
        1,
    )
    store.keep(
        _OPEN_LIBRARY + "&n=2",
        _ARCHIVE,
        b"archived-2",
        "image/jpeg",
        CoverFinalHost.ARCHIVE,
        1,
    )
    shared = _address(f"{_URL}?shared")
    _keep(store, f"{_URL}?shared", b"picture-6")
    store.close()
    digest = {
        index: hashlib.sha256(f"picture-{index}".encode()).hexdigest()
        for index in range(7)
    }
    _tamper(
        path,
        # Same length, other bytes: only the digest can tell.
        f"UPDATE cover_download_contents SET content=CAST('picture-X' AS BLOB) "
        f"WHERE content_digest='{digest[0]}'",
        # A length that disagrees with the bytes.
        f"UPDATE cover_download_contents SET content_bytes=3 "
        f"WHERE content_digest='{digest[1]}'",
        # A media type outside the closed set.
        f"UPDATE cover_downloads SET media_type='image/gif' "
        f"WHERE address_digest='{_address(urls[2])}'",
        # A final host where no redirect was allowed.
        f"UPDATE cover_downloads SET final_host='archive.org' "
        f"WHERE address_digest='{_address(urls[3])}'",
        # The other route's mode under this route's key.
        f"UPDATE cover_downloads SET redirects='open_library_archive' "
        f"WHERE address_digest='{_address(urls[4])}'",
        # No picture at all.
        f"DELETE FROM cover_download_contents WHERE content_digest='{digest[5]}'",
        # An Open Library row whose host is not one of the route's family.
        f"UPDATE cover_downloads SET final_host='evil.example' "
        f"WHERE address_digest='{_address(_OPEN_LIBRARY, _ARCHIVE)}'",
        # One with no host at all.
        f"UPDATE cover_downloads SET final_host=NULL "
        f"WHERE address_digest='{_address(_OPEN_LIBRARY + '&n=2', _ARCHIVE)}'",
        # Other bytes under a picture another address names too.
        f"UPDATE cover_download_contents SET content=CAST('picture-Y' AS BLOB) "
        f"WHERE content_digest='{digest[6]}'",
    )

    store = SQLiteCoverDownloadStore.open(path)
    capsys.readouterr()
    for url in urls:
        assert store.get(url, _NONE) is None
    assert store.get(_OPEN_LIBRARY, _ARCHIVE) is None
    assert store.get(_OPEN_LIBRARY + "&n=2", _ARCHIVE) is None
    assert (
        _events(capsys.readouterr().err)
        == [
            {
                "event": "cover_download_store",
                "level": "warning",
                "store_fault": "row_corrupt",
            }
        ]
        * 9
    )
    # Every failed row is gone; the shared picture goes with its last name.
    assert _count(store, "cover_downloads") == 1
    assert store._connection.execute(
        "SELECT address_digest FROM cover_downloads"
    ).fetchone() == (shared,)
    assert store.get(f"{_URL}?shared", _NONE) is None
    assert _count(store, "cover_downloads") == 0
    assert _count(store, "cover_download_contents") == 0
    store.close()


@pytest.mark.parametrize(
    "field",
    ("route", "fetched_at_us", "media_type", "host", "digest", "size", "content"),
    ids=("route", "fetched_at_us", "media_type", "host", "digest", "size", "content"),
)
def test_a_kept_field_of_the_wrong_type_is_a_refusal_not_an_error(
    field: str,
) -> None:
    content = b"picture"
    values: dict[str, object] = {
        "route": "open_library_archive",
        "fetched_at_us": 1,
        "media_type": "image/jpeg",
        "host": "archive.org",
        "digest": hashlib.sha256(content).hexdigest(),
        "size": len(content),
        "content": content,
    }
    assert cover_downloads._checked(_ARCHIVE, **values) is not None
    values[field] = [values[field]]
    assert cover_downloads._checked(_ARCHIVE, **values) is None


class _MalformedRow:
    """A connection whose read returns a picture of the wrong type."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def __getattr__(self, name: str) -> object:
        return getattr(self._connection, name)

    def execute(self, sql: str, parameters: tuple[object, ...] = ()) -> object:
        cursor = self._connection.execute(sql, parameters)
        if sql != cover_downloads._GET:
            return cursor
        row = cursor.fetchone()

        class _Cursor:
            def fetchone(self) -> object:
                return None if row is None else (*row[:-1], [row[-1]])

        return _Cursor()


def test_a_malformed_kept_row_is_deleted_with_one_event(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _store(tmp_path)
    _keep(store, _URL, b"picture")
    connection = store._connection
    store._connection = _MalformedRow(connection)  # type: ignore[assignment]  # reason: the proxy forwards every statement and alters only the read
    capsys.readouterr()
    assert store.get(_URL, _NONE) is None
    assert [event["store_fault"] for event in _events(capsys.readouterr().err)] == [
        "row_corrupt"
    ]
    store._connection = connection
    assert _count(store, "cover_downloads") == 0
    assert _count(store, "cover_download_contents") == 0
    store.close()


def test_an_overlong_stored_value_is_refused_before_it_is_read(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = _path(tmp_path)
    store = SQLiteCoverDownloadStore.open(path)
    largest = os.urandom(cover_downloads.MAX_BYTES)
    _keep(store, _URL, largest)
    _keep(store, f"{_URL}?other", b"picture")
    assert store.get(_URL, _NONE) == KeptCover(largest, "image/jpeg", None)
    store.close()
    overlong = os.urandom(cover_downloads.MAX_BYTES + 1)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA ignore_check_constraints=ON")
    connection.execute(
        "UPDATE cover_download_contents SET content=? WHERE content_digest=?",
        (overlong, hashlib.sha256(b"picture").hexdigest()),
    )
    connection.commit()
    connection.close()

    read: list[object] = []
    checked = cover_downloads._checked

    def spy(*values: object) -> object:
        read.append(values[-1])
        return checked(*values)  # type: ignore[arg-type]  # reason: forwards the store's own arguments

    monkeypatch.setattr(cover_downloads, "_checked", spy)
    store = SQLiteCoverDownloadStore.open(path)
    capsys.readouterr()
    assert store.get(f"{_URL}?other", _NONE) is None
    assert read == [None]
    assert [event["store_fault"] for event in _events(capsys.readouterr().err)] == [
        "row_corrupt"
    ]
    store.close()


def test_the_schema_refuses_values_keep_never_writes(tmp_path: Path) -> None:
    path = _path(tmp_path)
    _store(tmp_path).close()
    connection = sqlite3.connect(path)
    digest = "d" * 64
    for row in (
        (digest, "none", 1, "image/gif", None, digest),
        (digest, "none", 1, "image/jpeg", "archive.org", digest),
        (digest, "open_library_archive", 1, "image/jpeg", "evil.example", digest),
        (digest, "open_library_archive", 1, "image/jpeg", None, digest),
        (digest, "follow", 1, "image/jpeg", None, digest),
        ("D" * 64, "none", 1, "image/jpeg", None, digest),
        (digest, "none", 253_402_300_800_000_000, "image/jpeg", None, digest),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute("INSERT INTO cover_downloads VALUES(?,?,?,?,?,?)", row)
    for picture in (
        (digest, 2, b"x"),
        (digest, 0, b""),
        ("x" * 64, 1, b"x"),
    ):
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO cover_download_contents VALUES(?,?,?)", picture
            )
    connection.close()


def test_a_store_with_damaged_schema_text_degrades_with_one_event(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One damaged bit in an index's statement: SQLite's complaint quotes
    bytes that are not UTF-8, and the store is still only unavailable."""
    path = _path(tmp_path)
    _store(tmp_path).close()
    content = bytearray(path.read_bytes())
    content[content.index(b"CREATE INDEX cover_downloads_by_age") + 8] ^= 0x80
    path.write_bytes(bytes(content))
    capsys.readouterr()

    assert open_cover_download_store(path) is None
    assert path.read_bytes() == bytes(content)
    assert [event["store_fault"] for event in _events(capsys.readouterr().err)] == [
        "unavailable"
    ]


def test_a_store_that_cannot_be_used_degrades_with_one_event(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _store(tmp_path)
    _keep(store, _URL, b"kept")
    blocker = sqlite3.connect(_path(tmp_path), timeout=0)
    blocker.execute("BEGIN IMMEDIATE")
    capsys.readouterr()
    # Another writer holds the lock past the busy timeout: the write is
    # skipped, and the removal that could not commit leaves a miss, so a
    # withdrawn cover is not reused while this store is open.
    _keep(store, f"{_URL}?other", b"other", at=2)
    store.discard(_URL, _NONE)
    blocker.execute("ROLLBACK")
    blocker.close()
    assert store.get(_URL, _NONE) is None
    assert _count(store, "cover_downloads") == 1
    assert store.get(f"{_URL}?other", _NONE) is None
    # A download kept later under the address ends the miss.
    _keep(store, _URL, b"fresh", at=3)
    assert store.get(_URL, _NONE) == KeptCover(b"fresh", "image/jpeg", None)
    store.close()
    assert store.get(f"{_URL}?other", _NONE) is None
    assert [event["store_fault"] for event in _events(capsys.readouterr().err)] == [
        "write_failed",
        "write_failed",
        "read_failed",
    ]


@pytest.mark.parametrize(
    "later",
    [
        "older_download",
        "same_download_again",
        "refusal_of_other_bytes",
        "removal_before_it",
    ],
)
def test_a_withdrawn_download_is_a_miss_until_it_is_removed_or_replaced(
    tmp_path: Path, later: str
) -> None:
    """A later write that leaves the withdrawn download in place commits, and
    the download whose removal could not commit is still not reused."""
    store = _store(tmp_path)
    store._connection.execute("PRAGMA busy_timeout=0")
    _keep(store, _URL, b"withdrawn", at=100)
    blocker = sqlite3.connect(_path(tmp_path), isolation_level=None)
    blocker.execute("BEGIN IMMEDIATE")
    store.discard(_URL, _NONE)
    blocker.execute("ROLLBACK")
    blocker.close()
    assert store.get(_URL, _NONE) is None

    if later == "older_download":
        # Fetched before the withdrawn one, so it does not replace it.
        assert store.keep(_URL, _NONE, b"older", "image/jpeg", None, 50)
    elif later == "same_download_again":
        # The same fetch kept again, at its own time, is not a newer download.
        _keep(store, _URL, b"withdrawn", at=100)
    elif later == "refusal_of_other_bytes":
        store.discard(_URL, _NONE, refused=b"other bytes")
    else:
        store.discard(_URL, _NONE, before_us=100)

    assert _count(store, "cover_downloads") == 1
    assert store.get(_URL, _NONE) is None
    # Removed for good, or replaced by a later download, it is no miss.
    store.discard(_URL, _NONE)
    assert _count(store, "cover_downloads") == 0
    _keep(store, _URL, b"fresh", at=101)
    assert store.get(_URL, _NONE) == KeptCover(b"fresh", "image/jpeg", None)
    store.close()


def test_a_hit_writes_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _keep(store, _URL, b"picture")
    connection = store._connection
    before = connection.total_changes
    assert store.get(_URL, _NONE) is not None
    assert connection.total_changes == before
    store.close()


def test_a_newer_download_replaces_and_an_older_never_does(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _keep(store, _URL, b"old", at=10)
    _keep(store, _URL, b"new", at=20)
    assert store.get(_URL, _NONE) == KeptCover(b"new", "image/jpeg", None)
    # The replaced picture, which nothing else names, is gone.
    assert _count(store, "cover_download_contents") == 1
    # A download that finishes late cannot undo a newer one, and leaves no
    # picture behind.
    _keep(store, _URL, b"late", at=15)
    assert store.get(_URL, _NONE) == KeptCover(b"new", "image/jpeg", None)
    assert _count(store, "cover_downloads") == 1
    assert _count(store, "cover_download_contents") == 1
    store.close()


def test_two_addresses_share_one_picture_until_neither_names_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _store(tmp_path)
    _keep(store, _URL, b"same picture")
    _keep(store, f"{_URL}?size=large", b"same picture")
    assert _count(store, "cover_downloads") == 2
    assert _count(store, "cover_download_contents") == 1
    capsys.readouterr()
    store.discard(_URL, _NONE)
    assert capsys.readouterr().err == ""
    assert store.get(f"{_URL}?size=large", _NONE) is not None
    store.discard(f"{_URL}?size=large", _NONE, refused=b"same picture")
    assert _events(capsys.readouterr().err) == [
        {
            "event": "cover_download_store",
            "level": "warning",
            "store_fault": "copy_refused",
        }
    ]
    assert _count(store, "cover_download_contents") == 0
    store.close()


def test_a_refused_discard_leaves_a_download_that_replaced_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _store(tmp_path)
    _keep(store, _URL, b"refused picture", at=1)
    # Another preparation keeps a clean download before this one discards.
    _keep(store, _URL, b"clean picture", at=2)
    capsys.readouterr()
    store.discard(_URL, _NONE, refused=b"refused picture")
    assert store.get(_URL, _NONE) == KeptCover(b"clean picture", "image/jpeg", None)
    assert [event["store_fault"] for event in _events(capsys.readouterr().err)] == [
        "copy_refused"
    ]
    # A search of the book removes whatever is held.
    store.discard(_URL, _NONE)
    assert store.get(_URL, _NONE) is None
    store.close()


def test_a_removal_bounded_by_time_leaves_a_later_download(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _keep(store, _URL, b"later", at=500)
    store.discard(_URL, _NONE, before_us=400)
    assert store.get(_URL, _NONE) == KeptCover(b"later", "image/jpeg", None)
    store.discard(_URL, _NONE, before_us=501)
    assert store.get(_URL, _NONE) is None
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

    def failing() -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "_rollback", checked)
    monkeypatch.setattr(store, "_prune", failing)
    _keep(store, _URL, b"picture")
    assert free == [False]
    assert store.get(_URL, _NONE) is None
    assert _count(store, "cover_download_contents") == 0
    store.close()


def test_a_digest_past_its_byte_bound_never_leaves_sqlite(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """length() stops at a NUL, so a CHECK cannot bound these; the reads do."""
    path = _path(tmp_path)
    store = SQLiteCoverDownloadStore.open(path)
    _keep(store, f"{_URL}?a", b"picture a")
    _keep(store, f"{_URL}?b", b"picture b")
    store.close()
    padded = "e" * 64 + "\0" + "x" * 4096
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA ignore_check_constraints=ON")
    connection.execute(
        "UPDATE cover_downloads SET content_digest=? WHERE address_digest=?",
        (padded, cover_download_key(f"{_URL}?a", _NONE)),
    )
    connection.execute(
        "UPDATE cover_downloads SET address_digest=? WHERE address_digest=?",
        (padded, cover_download_key(f"{_URL}?b", _NONE)),
    )
    connection.commit()
    connection.close()

    read: list[object] = []
    checked = cover_downloads._checked

    def spy(*values: object) -> object:
        read.append(values[5])
        return checked(*values)  # type: ignore[arg-type]  # reason: forwards the store's own arguments

    monkeypatch.setattr(cover_downloads, "_checked", spy)
    store = SQLiteCoverDownloadStore.open(path)
    capsys.readouterr()
    assert store.get(f"{_URL}?a", _NONE) is None
    assert read == [None]
    assert [event["store_fault"] for event in _events(capsys.readouterr().err)] == [
        "row_corrupt"
    ]
    # The read removed its row; the one with the padded name is never
    # brought out for removal. Once nothing else is left, removal deletes it
    # and the pictures no row names in SQLite, rather than keeping the store
    # over its ceiling.
    assert _count(store, "cover_downloads") == 1
    assert store._connection.execute(cover_downloads._OLDEST).fetchall() == []
    monkeypatch.setattr(cover_downloads, "MAX_STORE_BYTES", 1)
    _keep(store, f"{_URL}?c", b"picture c")
    assert _count(store, "cover_downloads") == 0
    assert _count(store, "cover_download_contents") == 0
    store.close()


def test_an_exact_schema_in_another_text_encoding_is_refused_unchanged(
    tmp_path: Path,
) -> None:
    """Every bound a read applies is in UTF-8 bytes, so a UTF-16 copy of the
    exact schema is not this store."""
    path = _path(tmp_path)
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA encoding='UTF-16le'")
    for _kind, _name, sql in cover_downloads._EXPECTED_OBJECTS[::-1]:
        if sql is not None:
            connection.execute(sql)
    connection.commit()
    connection.close()
    path.chmod(0o600)
    before = path.read_bytes()
    with pytest.raises(MetadataReportError):
        SQLiteCoverDownloadStore.open(path)
    assert path.read_bytes() == before


def test_the_ceiling_removes_the_downloads_fetched_longest_ago(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _store(tmp_path)
    monkeypatch.setattr(cover_downloads, "MAX_STORE_BYTES", 250)
    pictures = {name: os.urandom(100) for name in "abcd"}

    def total() -> int:
        (value,) = store._connection.execute(
            "SELECT coalesce(sum(content_bytes),0) FROM cover_download_contents"
        ).fetchone()
        return int(value)

    _keep(store, f"{_URL}?a", pictures["a"], at=1)
    _keep(store, f"{_URL}?b", pictures["b"], at=2)
    # A second address for a's picture, fetched later: the picture outlives
    # its first address.
    _keep(store, f"{_URL}?a2", pictures["a"], at=3)
    assert total() == 200
    _keep(store, f"{_URL}?c", pictures["c"], at=4)
    assert total() <= 250
    held = {
        name
        for name in ("a", "b", "a2", "c")
        if store.get(f"{_URL}?{name}", _NONE) is not None
    }
    # Up to 64 of the oldest go at once: a and b were fetched before the rest.
    assert held == {"a2", "c"}
    assert store.get(f"{_URL}?a2", _NONE) == KeptCover(
        pictures["a"], "image/jpeg", None
    )
    _keep(store, f"{_URL}?d", pictures["d"], at=5)
    assert total() <= 250
    # A single picture over the ceiling is not kept either.
    monkeypatch.setattr(cover_downloads, "MAX_STORE_BYTES", 50)
    _keep(store, f"{_URL}?e", os.urandom(60), at=6)
    assert total() == 0
    store.close()


def test_the_size_sum_and_the_oldest_first_removal_read_only_indexes(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    for query, index in (
        (
            cover_downloads._TOTAL_BYTES,
            "COVERING INDEX cover_download_contents_by_size",
        ),
        (cover_downloads._OLDEST, "INDEX cover_downloads_by_age"),
        (cover_downloads._DELETE_ORPHAN, "COVERING INDEX cover_downloads_by_content"),
    ):
        plan = " ".join(
            str(row[-1])
            for row in store._connection.execute(
                "EXPLAIN QUERY PLAN " + query, ("a" * 64,) * query.count("?")
            )
        )
        assert index in plan, plan
    store.close()


def test_the_key_is_the_exact_address_and_its_redirect_route() -> None:
    # The derivation, spelled out: a change to it must name a new version.
    assert (
        cover_download_key(_URL, _NONE)
        == hashlib.sha256(
            (
                '{"address":"' + _URL + '","redirects":"none",'
                '"v":"cover-download-key-v1"}'
            ).encode()
        ).hexdigest()
    )
    # Only the address and the route: no header (the User-Agent carries the
    # owner's contact email), provider, book or source id.
    assert list(inspect.signature(cover_download_key).parameters) == [
        "address",
        "redirects",
    ]
    assert cover_download_key(_OPEN_LIBRARY, _ARCHIVE) != cover_download_key(
        _OPEN_LIBRARY, _NONE
    )


@pytest.mark.parametrize(
    "other",
    (
        "https://ASSETS.example.invalid/covers/1.jpg",
        "https://assets.example.invalid/covers/1.jpg/",
        "https://assets.example.invalid:443/covers/1.jpg",
        "https://assets.example.invalid/covers/1.JPG",
    ),
    ids=("host_case", "trailing_slash", "explicit_port", "path_case"),
)
def test_a_key_differs_for_any_other_spelling_of_the_address(
    tmp_path: Path, other: str
) -> None:
    store = _store(tmp_path)
    _keep(store, _URL, b"picture")
    assert store.get(other, _NONE) is None
    assert store.get(_URL, _NONE) is not None
    store.close()


def test_a_key_differs_for_another_query_order(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _keep(store, f"{_URL}?a=1&b=2", b"picture")
    assert store.get(f"{_URL}?b=2&a=1", _NONE) is None
    assert store.get(f"{_URL}?a=1&b=2", _NONE) is not None
    store.close()


def _keep_many(path: str, prefix: str) -> None:
    store = SQLiteCoverDownloadStore.open(Path(path))
    for index in range(20):
        _keep(store, f"{_URL}?{prefix}={index}", f"{prefix}{index}".encode(), index)
    store.close()


def test_two_processes_write_at_once(tmp_path: Path) -> None:
    path = _path(tmp_path)
    _store(tmp_path).close()
    workers = [
        multiprocessing.Process(target=_keep_many, args=(str(path), prefix))
        for prefix in ("left", "right")
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
        assert worker.exitcode == 0
    store = SQLiteCoverDownloadStore.open(path)
    assert _count(store, "cover_downloads") == 40
    assert _count(store, "cover_download_contents") == 40
    store.close()


class _DiesAtCommit:
    """A connection that ends the process when `keep` commits."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def execute(self, sql: str, parameters: tuple[object, ...] = ()) -> sqlite3.Cursor:
        if sql == "COMMIT":
            os._exit(0)
        return self._connection.execute(sql, parameters)


def _killed_in_keep(path: str) -> None:
    store = SQLiteCoverDownloadStore.open(Path(path))
    # Enough to spill past the page cache, so the file itself is changed.
    store._connection.execute("PRAGMA cache_size=1")
    store._connection = _DiesAtCommit(store._connection)  # type: ignore[assignment]  # reason: the proxy forwards every statement but COMMIT
    _keep(store, _URL, os.urandom(60_000), at=2)


def test_a_write_killed_mid_commit_is_rolled_back(tmp_path: Path) -> None:
    path = _path(tmp_path)
    store = _store(tmp_path)
    _keep(store, _URL, b"earlier", at=1)
    store.close()
    worker = multiprocessing.Process(target=_killed_in_keep, args=(str(path),))
    worker.start()
    worker.join(60)
    assert worker.exitcode == 0
    assert Path(f"{path}-journal").exists()

    store = SQLiteCoverDownloadStore.open(path)
    assert store.get(_URL, _NONE) == KeptCover(b"earlier", "image/jpeg", None)
    assert not Path(f"{path}-journal").exists()
    store.close()
