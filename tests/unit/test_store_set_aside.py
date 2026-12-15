"""A container start moves a store of another schema aside (#2202, ADR-0108).

Each store is built by its real opener or by the old producers the opener
tests use, checked through `set_aside_stores`, and then opened by the real
opener again: a store moved aside is replaced by a fresh one, and one left
alone is refused by its opener as before.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest

from mechanical_librarian.adapters.persistence import catalogue as catalogue_module
from mechanical_librarian.adapters.persistence import store_set_aside
from mechanical_librarian.adapters.persistence.catalogue import open_catalogue
from mechanical_librarian.adapters.persistence.provider_recovery import (
    ProviderRecoveryStoreError,
    SQLiteProviderRecoveryStore,
)
from mechanical_librarian.adapters.persistence.review_sessions import (
    SQLiteReviewSessionRepository,
)
from mechanical_librarian.adapters.persistence.store_set_aside import set_aside_stores
from mechanical_librarian.application.catalogue import CatalogueError
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.regenerate_derived import Waiting

NOW = 1_800_000_000  # 2027-01-15T08:00:00Z
STAMP = "2027-01-15T080000Z"
DAY = 86400
# What each opener raises when it refuses a store; the catalogue's no-follow
# open of a link raises the system's own error.
REFUSED = (CatalogueError, ProviderRecoveryStoreError, MetadataReportError, OSError)

PATHS = {
    "catalogue": "catalogue.sqlite3",
    "provider_recovery": "private/provider-recovery.sqlite",
    "review_sessions": "private/review-sessions.sqlite",
}


def _catalogue_exact(path: Path) -> None:
    open_catalogue(path, create=True).close()


def _catalogue_with(version: str, columns: str, extra: str) -> Callable[[Path], None]:
    def build(path: Path) -> None:
        connection = sqlite3.connect(path)
        try:
            connection.executescript(
                "".join(
                    sql.replace(catalogue_module.CATALOGUE_SCHEMA, version).replace(
                        columns, ""
                    )
                    for sql in catalogue_module._SQL
                )
                + extra
            )
            connection.execute("INSERT INTO catalogue_schema VALUES(?)", (version,))
            connection.commit()
        finally:
            connection.close()

    return build


# The catalogue-v4 shape of test_catalogue.py, and a later build's with one
# more table.
_catalogue_earlier = _catalogue_with(
    "catalogue-v4",
    " size INTEGER CHECK(size IS NULL OR size >= 0),"
    " added_at INTEGER CHECK(added_at IS NULL OR added_at >= 0),",
    "",
)
_catalogue_later = _catalogue_with(
    "catalogue-v6", "", "CREATE TABLE catalogue_future(value TEXT);"
)


def _recovery_exact(path: Path) -> None:
    SQLiteProviderRecoveryStore.open(path).close()


def _recovery_earlier(path: Path) -> None:
    """The actual predecessor capsule of test_provider_recovery.py."""
    capsule = json.loads(
        Path("tests/fixtures/provider-recovery-predecessor-25e2a3b6.json").read_text()
    )
    assert (
        hashlib.sha256(
            json.dumps(
                capsule["create"], ensure_ascii=False, separators=(",", ":")
            ).encode()
        ).hexdigest()
        == "d4dcb7582865390d7f2fc2af770aaef2f7cd2f0d2760ed4d95e9baca05e4439c"
    )
    with sqlite3.connect(path) as connection:
        for statement in capsule["create"]:
            connection.execute(statement)
    connection.close()


def _recovery_later(path: Path) -> None:
    """A later build that reorders the claim index."""
    _recovery_exact(path)
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("DROP INDEX provider_recovery_jobs_claim_order")
    connection.execute(
        "CREATE INDEX provider_recovery_jobs_claim_order "
        "ON provider_recovery_jobs(connection,adapter,generation,state)"
    )
    connection.close()


def _sessions_exact(path: Path) -> None:
    SQLiteReviewSessionRepository.open(path).close()


def _sessions_earlier(path: Path) -> None:
    """The unkeyed throttle table of test_review_session_persistence.py."""
    _sessions_exact(path)
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("DROP TABLE review_login_failures")
    connection.execute(
        "CREATE TABLE review_login_failures ("
        "failure_id TEXT PRIMARY KEY NOT NULL CHECK(length(failure_id)=64 AND failure_id NOT GLOB '*[^0-9a-f]*'), "
        "occurred_at INTEGER NOT NULL CHECK(occurred_at>=0))"
    )
    connection.execute(
        "INSERT INTO review_login_failures VALUES(?,?)", ("a" * 64, 1_000)
    )
    connection.close()


def _sessions_later(path: Path) -> None:
    _sessions_exact(path)
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("CREATE TABLE review_devices(value TEXT)")
    connection.close()


BUILDERS: dict[str, dict[str, Callable[[Path], None]]] = {
    "catalogue": {
        "exact": _catalogue_exact,
        "earlier": _catalogue_earlier,
        "later": _catalogue_later,
    },
    "provider_recovery": {
        "exact": _recovery_exact,
        "earlier": _recovery_earlier,
        "later": _recovery_later,
    },
    "review_sessions": {
        "exact": _sessions_exact,
        "earlier": _sessions_earlier,
        "later": _sessions_later,
    },
}


def _open(store: str, path: Path) -> None:
    """The store's real opener, as the server calls it."""
    if store == "catalogue":
        open_catalogue(path, create=True).close()
    elif store == "provider_recovery":
        SQLiteProviderRecoveryStore.open(path).close()
    else:
        SQLiteReviewSessionRepository.open(path).close()


def _volume(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    (data / "private").mkdir(mode=0o700)
    return data


def _build(data: Path, store: str, case: str) -> Path:
    path = data / PATHS[store]
    BUILDERS[store][case](path)
    path.chmod(0o600)
    return path


def _snapshot(root: Path) -> dict[str, bytes | str]:
    return {
        str(path.relative_to(root)): (
            f"-> {os.readlink(path)}"
            if path.is_symlink()
            else path.read_bytes()
            if path.is_file()
            else "dir"
        )
        for path in sorted(root.rglob("*"))
    }


def _events(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().err.splitlines()]


def _hot(
    path: Path,
    statements: tuple[str, ...] = ("CREATE TABLE IF NOT EXISTS filler(value BLOB)",),
    padding: str = "INSERT INTO filler VALUES(randomblob(2000))",
) -> None:
    """Leave a hot rollback journal beside `path`, as a crash mid-write does:
    the file and journal are copied while a write is spilled but uncommitted.
    By default the write adds a table, so the file read without its journal
    is another schema than the file the journal restores."""
    work = path.with_name("work-" + path.name)
    shutil.copyfile(path, work)
    connection = sqlite3.connect(work, isolation_level=None)
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.execute("PRAGMA cache_size=1")
    connection.execute("BEGIN IMMEDIATE")
    for statement in statements:
        connection.execute(statement)
    for _ in range(200):
        connection.execute(padding)
    shutil.copyfile(work, path)
    shutil.copyfile(f"{work}-journal", f"{path}-journal")
    connection.execute("ROLLBACK")
    connection.close()
    work.unlink()
    Path(f"{path}-journal").chmod(0o600)


@pytest.mark.parametrize("store", list(PATHS))
@pytest.mark.parametrize("case", ["earlier", "later"])
def test_a_healthy_store_of_another_schema_is_set_aside_and_replaced(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store: str, case: str
) -> None:
    data = _volume(tmp_path)
    path = _build(data, store, case)
    before = path.read_bytes()
    with pytest.raises(REFUSED):
        _open(store, path)
    assert path.read_bytes() == before

    assert set_aside_stores(data, clock=lambda: NOW) is None

    folder = data / "set-aside" / f"{store}-{STAMP}"
    assert sorted(os.listdir(data / "set-aside")) == [f"{store}-{STAMP}"]
    assert os.listdir(folder) == [path.name]
    assert (folder / path.name).read_bytes() == before
    assert (data / "set-aside").stat().st_mode & 0o777 == 0o700
    assert not path.exists()
    assert _events(capsys) == [{"event": "store_set_aside", "store": store}]
    _open(store, path)


@pytest.mark.parametrize("store", list(PATHS))
def test_an_absent_or_exact_store_is_left_and_nothing_is_made(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store: str
) -> None:
    data = _volume(tmp_path)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == {"private": "dir"}
    _build(data, store, "exact")
    before = _snapshot(data)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before
    assert _events(capsys) == []


def _damaged(path: Path) -> None:
    """Spoil the header of a table's root page: the schema still reads, but
    the file fails its integrity check."""
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    (page_size,) = connection.execute("PRAGMA page_size").fetchone()
    (root,) = connection.execute(
        "SELECT max(rootpage) FROM sqlite_master WHERE type='table'"
    ).fetchone()
    connection.close()
    with path.open("r+b") as file:
        file.seek((root - 1) * page_size)
        file.write(b"\xff" * 8)


def _link(path: Path) -> None:
    target = path.with_name("elsewhere.sqlite")
    path.rename(target)
    path.symlink_to(target)


def _wide(path: Path) -> None:
    path.chmod(0o666)


def _foreign_owner(path: Path) -> None:
    """Read by a start whose runtime user is another."""


def _wal_sidecar(path: Path) -> None:
    Path(f"{path}-wal").write_bytes(b"")
    Path(f"{path}-wal").chmod(0o600)


def _linked_journal(path: Path) -> None:
    target = path.with_name("elsewhere-journal")
    target.write_bytes(b"")
    Path(f"{path}-journal").symlink_to(target)


def _wide_private(path: Path) -> None:
    path.parent.chmod(0o755)


@pytest.mark.parametrize("store", list(PATHS))
@pytest.mark.parametrize(
    "spoil",
    [_damaged, _link, _wide, _foreign_owner, _linked_journal],
    ids=["damaged", "link", "wide", "other_owner", "linked_journal"],
)
def test_any_other_store_is_left_for_its_opener_unchanged(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    store: str,
    spoil: Callable[[Path], None],
) -> None:
    """The negative controls: a damaged, linked, too-open or foreign file of
    another schema stays where it is, and its opener still refuses it."""
    data = _volume(tmp_path)
    path = _build(data, store, "earlier")
    spoil(path)
    before = _snapshot(data)
    uid = os.geteuid() + (1 if spoil is _foreign_owner else 0)
    with patch.object(store_set_aside.os, "geteuid", return_value=uid):
        assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before
    assert _events(capsys) == []
    if spoil is not _foreign_owner:
        with pytest.raises(REFUSED):
            _open(store, path)


@pytest.mark.parametrize("store", ["provider_recovery", "review_sessions"])
@pytest.mark.parametrize(
    "spoil", [_wal_sidecar, _wide_private], ids=["wal", "wide_private"]
)
def test_a_private_store_with_a_log_or_an_open_directory_is_left(
    tmp_path: Path, store: str, spoil: Callable[[Path], None]
) -> None:
    data = _volume(tmp_path)
    path = _build(data, store, "earlier")
    spoil(path)
    before = _snapshot(data)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before


def test_a_session_database_not_in_rollback_journal_mode_is_left(
    tmp_path: Path,
) -> None:
    data = _volume(tmp_path)
    path = _build(data, "review_sessions", "earlier")
    connection = sqlite3.connect(path, isolation_level=None)
    assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    connection.close()
    before = _snapshot(data)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before


@pytest.mark.parametrize("store", list(PATHS))
def test_a_hot_journaled_earlier_store_is_set_aside_on_the_first_start(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store: str
) -> None:
    """A1: the check applies the journal to a private copy, so the live file
    and journal move together, unchanged, and the fresh store opens."""
    data = _volume(tmp_path)
    path = _build(data, store, "earlier")
    _hot(path)
    journal = Path(f"{path}-journal")
    files = {path.name: path.read_bytes(), journal.name: journal.read_bytes()}

    assert set_aside_stores(data, clock=lambda: NOW) is None

    folder = data / "set-aside" / f"{store}-{STAMP}"
    assert os.listdir(data / "set-aside") == [folder.name]
    assert {name: (folder / name).read_bytes() for name in os.listdir(folder)} == files
    assert not path.exists() and not journal.exists()
    assert _events(capsys) == [{"event": "store_set_aside", "store": store}]
    _open(store, path)


@pytest.mark.parametrize("store", list(PATHS))
def test_a_hot_journaled_exact_store_is_left_with_its_journal(
    tmp_path: Path, store: str
) -> None:
    data = _volume(tmp_path)
    path = _build(data, store, "exact")
    for suffix in ("-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.close()
    _hot(path)
    before = _snapshot(data)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    # The private copy is gone, and with it the folder made for it.
    assert _snapshot(data) == before


def _earlier_catalogue_in_wal(path: Path) -> None:
    """An earlier catalogue whose last writes sit in its write-ahead log."""
    work = path.with_name("work.sqlite3")
    _catalogue_earlier(work)
    connection = sqlite3.connect(work, isolation_level=None)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute(
        "INSERT INTO catalogue_generations(generation,fingerprint,current) "
        "VALUES(1,?,1)",
        ("a" * 64,),
    )
    for suffix in ("", "-wal", "-shm"):
        shutil.copyfile(f"{work}{suffix}", f"{path}{suffix}")
        Path(f"{path}{suffix}").chmod(0o600)
    connection.close()
    for suffix in ("", "-wal", "-shm"):
        Path(f"{work}{suffix}").unlink(missing_ok=True)


def test_an_earlier_catalogue_moves_with_its_log_and_index(
    tmp_path: Path,
) -> None:
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(path)
    main, wal = path.read_bytes(), Path(f"{path}-wal").read_bytes()
    assert set_aside_stores(data, clock=lambda: NOW) is None
    folder = data / "set-aside" / f"catalogue-{STAMP}"
    assert sorted(os.listdir(folder)) == [
        "catalogue.sqlite3",
        "catalogue.sqlite3-shm",
        "catalogue.sqlite3-wal",
    ]
    assert (folder / "catalogue.sqlite3").read_bytes() == main
    assert (folder / "catalogue.sqlite3-wal").read_bytes() == wal
    assert sorted(os.listdir(data)) == ["private", "set-aside"]
    open_catalogue(path, create=True).close()


def test_all_three_stores_move_in_one_start(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _volume(tmp_path)
    for store in PATHS:
        _build(data, store, "earlier")
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert sorted(os.listdir(data / "set-aside")) == sorted(
        f"{store}-{STAMP}" for store in PATHS
    )
    assert _events(capsys) == [
        {"event": "store_set_aside", "store": store} for store in PATHS
    ]
    # Idempotent: a second start finds nothing to do.
    before = _snapshot(data)
    assert set_aside_stores(data, clock=lambda: NOW + 1) is None
    assert _snapshot(data) == before
    assert _events(capsys) == []
    for store, path in PATHS.items():
        _open(store, data / path)


def _unsafe_file(folder: Path) -> None:
    folder.write_bytes(b"")


def _unsafe_link(folder: Path) -> None:
    target = folder.with_name("elsewhere")
    target.mkdir(mode=0o700)
    folder.symlink_to(target)


def _unsafe_wide(folder: Path) -> None:
    folder.mkdir(mode=0o700)
    folder.chmod(0o755)


@pytest.mark.parametrize(
    "make", [_unsafe_file, _unsafe_link, _unsafe_wide], ids=["file", "link", "wide"]
)
def test_an_unsafe_set_aside_entry_moves_nothing(
    tmp_path: Path, make: Callable[[Path], None]
) -> None:
    data = _volume(tmp_path)
    _build(data, "catalogue", "earlier")
    make(data / "set-aside")
    before = _snapshot(data)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before


def test_a_held_volume_lock_shows_in_use_and_moves_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _volume(tmp_path)
    _build(data, "catalogue", "earlier")
    before = _snapshot(data)
    holder = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert set_aside_stores(data, clock=lambda: NOW) is Waiting.IN_USE
    finally:
        os.close(holder)
    assert _snapshot(data) == before
    assert _events(capsys) == [{"event": "upgrade_waiting", "reason": "in_use"}]


def test_a_move_that_fails_before_moving_a_file_leaves_the_store(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Nothing is half-moved: the empty partial folder goes, the store stays
    for its opener, and the start goes on without a waiting page."""
    data = _volume(tmp_path)
    _build(data, "catalogue", "earlier")
    before = _snapshot(data)
    refused = OSError(errno.EACCES, "refused")
    with patch.object(store_set_aside.os, "rename", side_effect=refused):
        assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before
    assert _events(capsys) == []
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert os.listdir(data / "set-aside") == [f"catalogue-{STAMP}"]


def test_a_full_volume_shows_no_space_and_moves_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _volume(tmp_path)
    _build(data, "catalogue", "earlier")
    before = _snapshot(data)
    mkdir = os.mkdir

    def full(path: object, *arguments: object, **keywords: object) -> None:
        if str(path).endswith(".partial"):
            raise OSError(errno.ENOSPC, "full")
        mkdir(path, *arguments, **keywords)  # type: ignore[arg-type]

    with patch.object(store_set_aside.os, "mkdir", side_effect=full):
        assert set_aside_stores(data, clock=lambda: NOW) is Waiting.NO_SPACE
    assert _snapshot(data) == before
    assert _events(capsys) == [{"event": "upgrade_waiting", "reason": "no_space"}]


def test_a_move_that_fails_after_moving_a_file_shows_stopped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No store opens beside a half-moved one; the next start finishes it."""
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(path)
    rename = os.rename
    calls = 0

    def second_fails(*arguments: object, **keywords: object) -> None:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise OSError(errno.EIO, "failed")
        rename(*arguments, **keywords)  # type: ignore[arg-type]

    with patch.object(store_set_aside.os, "rename", side_effect=second_fails):
        assert set_aside_stores(data, clock=lambda: NOW) is Waiting.STOPPED
    partial = data / "set-aside" / f".catalogue-{STAMP}.partial"
    assert os.listdir(partial) == ["catalogue.sqlite3"]
    assert _events(capsys) == [{"event": "upgrade_waiting", "reason": "stopped"}]
    assert set_aside_stores(data, clock=lambda: NOW + 5) is None
    assert os.listdir(data / "set-aside") == [f"catalogue-{STAMP}"]
    assert sorted(os.listdir(data)) == ["private", "set-aside"]


def test_a_start_waits_for_the_volume_lock_within_its_grace(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """As the upgrade does: retried once a second, then `in_use`."""
    data = _volume(tmp_path)
    _build(data, "catalogue", "earlier")
    holder = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
    ticks = iter(range(100))
    sleeps: list[float] = []
    try:
        assert (
            set_aside_stores(
                data,
                grace_seconds=3,
                clock=lambda: NOW,
                monotonic=lambda: next(ticks),
                sleep=sleeps.append,
            )
            is Waiting.IN_USE
        )
        assert sleeps == [1, 1]
        assert _events(capsys) == [{"event": "upgrade_waiting", "reason": "in_use"}]

        def released(_seconds: float) -> None:
            os.close(holder)

        assert (
            set_aside_stores(data, grace_seconds=610, clock=lambda: NOW, sleep=released)
            is None
        )
    finally:
        with contextlib.suppress(OSError):
            os.close(holder)
    assert os.listdir(data / "set-aside") == [f"catalogue-{STAMP}"]


def test_a_check_copy_left_by_the_catalogue_open_is_removed(tmp_path: Path) -> None:
    data = _volume(tmp_path)
    left = data / ".catalogue.sqlite3-check-0123456789abcdef"
    left.mkdir(mode=0o700)
    (left / "catalogue.sqlite3").write_bytes(b"x")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (elsewhere / "file").write_bytes(b"x")
    (data / ".catalogue.sqlite3-check-fedcba9876543210").symlink_to(elsewhere)
    wide = data / ".catalogue.sqlite3-check-aaaaaaaaaaaaaaaa"
    wide.mkdir(mode=0o700)
    wide.chmod(0o755)
    (data / ".catalogue.sqlite3-check-short").mkdir(mode=0o700)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert sorted(os.listdir(data)) == [
        ".catalogue.sqlite3-check-aaaaaaaaaaaaaaaa",
        ".catalogue.sqlite3-check-fedcba9876543210",
        ".catalogue.sqlite3-check-short",
        "private",
    ]
    assert (elsewhere / "file").read_bytes() == b"x"


def test_the_journal_applied_copy_decides_not_the_live_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An exact catalogue whose interrupted write had deleted its version
    row: read without its journal the file is another schema and passes its
    integrity check, so a probe of the live file would move it. The
    journal-applied copy is exact, so it stays, journal and all."""
    data = _volume(tmp_path)
    path = _build(data, "catalogue", "exact")
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.close()
    _hot(
        path,
        ("DELETE FROM catalogue_schema",),
        "INSERT INTO catalogue_generations(fingerprint,current) "
        "VALUES(hex(randomblob(32)),0)",
    )
    live = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    try:
        assert catalogue_module.other_schema(live)
        assert live.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    finally:
        live.close()
    before = _snapshot(data)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before
    assert _events(capsys) == []


class _Killed(BaseException):
    pass


@pytest.mark.parametrize("renames", range(4))
def test_a_start_killed_during_a_move_finishes_it_at_the_next(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], renames: int
) -> None:
    """Killed after the partial folder is made and after each of the main
    file's, its log's and its index's rename into it; the next start finishes
    the move before checking any store, and only then does it log."""
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(path)
    # A read-only check may rebuild the index (-shm); the file and its log
    # move unchanged.
    files = {
        name: (data / name).read_bytes()
        for name in ("catalogue.sqlite3", "catalogue.sqlite3-wal")
    }
    rename = os.rename
    calls = 0

    def killed(*arguments: object, **keywords: object) -> None:
        nonlocal calls
        if calls == renames:
            raise _Killed
        calls += 1
        rename(*arguments, **keywords)  # type: ignore[arg-type]

    with (
        patch.object(store_set_aside.os, "rename", side_effect=killed),
        pytest.raises(_Killed),
    ):
        set_aside_stores(data, clock=lambda: NOW)
    assert os.listdir(data / "set-aside") == [f".catalogue-{STAMP}.partial"]
    assert _events(capsys) == []

    assert set_aside_stores(data, clock=lambda: NOW + 60) is None
    folder = data / "set-aside" / f"catalogue-{STAMP}"
    assert os.listdir(data / "set-aside") == [folder.name]
    assert sorted(os.listdir(folder)) == sorted([*files, "catalogue.sqlite3-shm"])
    assert {name: (folder / name).read_bytes() for name in files} == files
    assert sorted(os.listdir(data)) == ["private", "set-aside"]
    assert _events(capsys) == [{"event": "store_set_aside", "store": "catalogue"}]


def test_copies_set_aside_30_days_ago_are_deleted_and_others_kept(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _volume(tmp_path)
    folder = data / "set-aside"
    folder.mkdir(mode=0o700)

    def stamp(seconds: float) -> str:
        return time.strftime("%Y-%m-%dT%H%M%SZ", time.gmtime(seconds))

    due = folder / f"review_sessions-{stamp(NOW - 30 * DAY)}"
    kept = folder / f"catalogue-{stamp(NOW - 30 * DAY + 1)}"
    for copy in (due, kept):
        copy.mkdir(mode=0o700)
        (copy / "file").write_bytes(b"x")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (elsewhere / "file").write_bytes(b"x")
    (folder / f"provider_recovery-{stamp(NOW - 90 * DAY)}").symlink_to(elsewhere)
    for name in ("catalogue-2026-13-01T000000Z", "notes", "catalogue-old"):
        (folder / name).mkdir(mode=0o700)
    (folder / ".probe").mkdir(mode=0o700)
    (folder / ".probe" / "catalogue.sqlite3").write_bytes(b"x")

    assert set_aside_stores(data, clock=lambda: NOW) is None

    assert sorted(os.listdir(folder)) == sorted(
        [
            kept.name,
            f"provider_recovery-{stamp(NOW - 90 * DAY)}",
            "catalogue-2026-13-01T000000Z",
            "notes",
            "catalogue-old",
        ]
    )
    assert (elsewhere / "file").read_bytes() == b"x"
    assert _events(capsys) == [
        {"event": "set_aside_deleted", "store": "review_sessions"}
    ]
