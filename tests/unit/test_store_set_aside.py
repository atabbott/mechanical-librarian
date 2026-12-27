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
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest

from mechanical_librarian.adapters.persistence import binding, store_set_aside
from mechanical_librarian.adapters.persistence import catalogue as catalogue_module
from mechanical_librarian.adapters.persistence.catalogue import open_catalogue
from mechanical_librarian.adapters.persistence.cover_downloads import (
    SQLiteCoverDownloadStore,
    open_cover_download_store,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.provider_recovery import (
    ProviderRecoveryStoreError,
    SQLiteProviderRecoveryStore,
)
from mechanical_librarian.adapters.persistence.provider_responses import (
    SQLiteProviderResponseStore,
    open_provider_response_store,
)
from mechanical_librarian.adapters.persistence.review_sessions import (
    SQLiteReviewSessionRepository,
)
from mechanical_librarian.adapters.persistence.reviewer_answers import (
    SQLiteReviewerAnswerStore,
    open_reviewer_answer_store,
)
from mechanical_librarian.adapters.persistence.store_set_aside import set_aside_stores
from mechanical_librarian.application.catalogue import CatalogueError
from mechanical_librarian.application.file_census import CensusResult
from mechanical_librarian.application.metadata_report import (
    CoverRedirects,
    MetadataReportError,
)
from mechanical_librarian.application.regenerate_derived import Waiting
from mechanical_librarian.domain.file_census import Gap
from tests.support.store_set_aside import (
    BUILDERS,
    COPIED,
    PATHS,
    _catalogue_earlier,
    _census,
    _damaged,
    _hot,
)

NOW = 1_800_000_000  # 2027-01-15T08:00:00Z
STAMP = "2027-01-15T080000Z"
DAY = 86400
# What each opener raises when it refuses a store; the catalogue's no-follow
# open of a link raises the system's own error.
REFUSED = (CatalogueError, ProviderRecoveryStoreError, MetadataReportError, OSError)
# The provider-response, reviewer-answer, cover-download and mount-census stores
# (#2244, #1344).
CACHES = [store for store in PATHS if store not in COPIED]
# Each store's own refusal; every other store's is a `MetadataReportError`.
_REFUSAL: dict[str, type[Exception]] = {
    "catalogue": CatalogueError,
    "provider_recovery": ProviderRecoveryStoreError,
}


def _open(store: str, path: Path) -> None:
    """The store's real opener, as the server calls it; a cache's raises
    where the server's degrades to live requests."""
    if store == "catalogue":
        open_catalogue(path, create=True).close()
    elif store == "provider_recovery":
        SQLiteProviderRecoveryStore.open(path).close()
    elif store == "review_sessions":
        SQLiteReviewSessionRepository.open(path).close()
    elif store == "provider_responses":
        SQLiteProviderResponseStore.open(path).close()
    elif store == "reviewer_answers":
        SQLiteReviewerAnswerStore.open(path).close()
    elif store == "cover_downloads":
        SQLiteCoverDownloadStore.open(path).close()
    else:
        _census(path).close()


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


def _stamp(seconds: float) -> str:
    return time.strftime("%Y-%m-%dT%H%M%SZ", time.gmtime(seconds))


def _events(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().err.splitlines()]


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


def test_a_catalogue_others_may_read_and_run_is_set_aside(tmp_path: Path) -> None:
    """Its opener admits any mode but one others may write, so a volume that
    shows every file as `0755` is upgraded as any other is."""
    data = _volume(tmp_path)
    _build(data, "catalogue", "exact").chmod(0o755)
    _open("catalogue", data / PATHS["catalogue"])
    (data / PATHS["catalogue"]).unlink()
    _build(data, "catalogue", "earlier").chmod(0o755)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert os.listdir(data / "set-aside") == [f"catalogue-{STAMP}"]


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


def _link(path: Path) -> None:
    target = path.with_name("elsewhere.sqlite")
    path.rename(target)
    path.symlink_to(target)


def _wide(path: Path) -> None:
    path.chmod(0o666)


def _foreign_owner(path: Path) -> None:
    """Read as owned by another user, in a directory the runtime user owns."""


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
    lstat = Path.lstat

    def owned(self: Path, *arguments: object, **keywords: object) -> os.stat_result:
        """The database alone reads as another user's; its directory stays
        the runtime user's own."""
        information = lstat(self, *arguments, **keywords)
        if spoil is _foreign_owner and self == path:
            fields = list(information[:10])
            fields[4] += 1
            return os.stat_result(fields)
        return information

    with patch.object(Path, "lstat", new=owned):
        assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before
    assert _events(capsys) == []
    if spoil is not _foreign_owner:
        with pytest.raises(REFUSED):
            _open(store, path)


@pytest.mark.parametrize("store", list(PATHS))
def test_a_store_whose_schema_text_is_not_utf8_is_left_and_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store: str
) -> None:
    """One damaged bit in the schema's own text: SQLite can no longer read
    the schema, and its complaint quotes bytes that are not UTF-8."""
    data = _volume(tmp_path)
    path = _build(data, store, "exact")
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA journal_mode=DELETE")
    (statement,) = connection.execute(
        "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY rowid DESC"
    ).fetchone()
    connection.close()
    content = bytearray(path.read_bytes())
    content[content.index(statement.encode()) + len("CREATE ") + 1] ^= 0x80
    path.write_bytes(bytes(content))
    before = _snapshot(data)

    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before
    assert _events(capsys) == []
    # Its opener refuses it as it refuses any damage it can read: a cache's
    # refusal degrades the server to live requests, any other store's is the
    # refusal Upgrades documents for it.
    with pytest.raises(_REFUSAL.get(store, MetadataReportError)):
        _open(store, path)
    assert _snapshot(data) == before


# A table of each store's file with a CHECK constraint: one row fails it, one
# CHECK is beside a comment and so cannot be read, and one row passes.
_CHECKED = {
    "violated": ("value INTEGER CHECK(value > 0)", -1),
    "unreadable": ("value INTEGER CHECK(value > 0) /* note */", 1),
    "passing": ("value INTEGER CHECK(value > 0)", 1),
}


@pytest.mark.parametrize("store", list(PATHS))
@pytest.mark.parametrize("case", list(_CHECKED))
def test_a_store_that_fails_its_own_check_constraints_is_left(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store: str, case: str
) -> None:
    """A read-only integrity check skips CHECK constraints, so the file's
    own are evaluated: a row that fails one, or a constraint that cannot be
    read, leaves the store for its opener. The passing row is the control."""
    data = _volume(tmp_path)
    path = _build(data, store, "earlier")
    column, value = _CHECKED[case]
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute(f"CREATE TABLE checked({column})")
    connection.execute("PRAGMA ignore_check_constraints=ON")
    connection.execute("INSERT INTO checked VALUES(?)", (value,))
    connection.close()
    assert sqlite3.connect(path).execute("PRAGMA integrity_check").fetchall() == [
        ("ok",) if case != "violated" else ("CHECK constraint failed in checked",)
    ]
    before = _snapshot(data)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    if case == "passing":
        assert os.listdir(data / "set-aside") == [f"{store}-{STAMP}"]
        assert _events(capsys) == [{"event": "store_set_aside", "store": store}]
        return
    assert _snapshot(data) == before
    assert _events(capsys) == []
    with pytest.raises(REFUSED):
        _open(store, path)


@pytest.mark.parametrize("store", ["provider_recovery", "review_sessions", *CACHES])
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


@pytest.mark.parametrize("store", CACHES)
@pytest.mark.parametrize("mode", [0o700, 0o400, 0o640], ids=["0700", "0400", "0640"])
def test_a_cache_not_at_exactly_0600_is_left(
    tmp_path: Path, store: str, mode: int
) -> None:
    """A kept-answer store is moved only at the mode first-run setup admits,
    so a move never makes a volume setup refused into one it starts on."""
    data = _volume(tmp_path)
    path = _build(data, store, "earlier")
    path.chmod(mode)
    before = _snapshot(data)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before
    assert stat.S_IMODE(path.stat().st_mode) == mode


@pytest.mark.parametrize("store", ["review_sessions", *CACHES])
def test_a_private_store_not_in_rollback_journal_mode_is_left(
    tmp_path: Path, store: str
) -> None:
    """The session database and each cache must carry a rollback-journal
    header, as their openers require."""
    data = _volume(tmp_path)
    path = _build(data, store, "earlier")
    connection = sqlite3.connect(path, isolation_level=None)
    assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    connection.close()
    before = _snapshot(data)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before


def test_a_session_store_in_another_journal_mode_is_left_with_its_journal(
    tmp_path: Path,
) -> None:
    data = _volume(tmp_path)
    path = _build(data, "review_sessions", "earlier")
    connection = sqlite3.connect(path, isolation_level=None)
    assert connection.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    connection.close()
    Path(f"{path}-journal").touch(mode=0o600)
    before = _snapshot(data)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before


@pytest.mark.parametrize("store", COPIED)
def test_a_journaled_store_naming_a_table_that_is_not_utf8_is_left(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store: str
) -> None:
    """SQLite reads the schema but Python cannot decode the name: the start
    goes on, and the store and its journal stay for the opener."""
    data = _volume(tmp_path)
    path = _build(data, store, "earlier")
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.execute("CREATE TABLE marked_table(value TEXT)")
    connection.close()
    path.write_bytes(path.read_bytes().replace(b"marked_table", b"marked_tabl\xff"))
    Path(f"{path}-journal").touch(mode=0o600)
    before = _snapshot(data)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before
    assert _events(capsys) == []


def test_a_store_whose_journal_cannot_be_checked_is_left(tmp_path: Path) -> None:
    """The file beside it may be a journal, so the store alone decides
    nothing."""
    data = _volume(tmp_path)
    path = _build(data, "catalogue", "earlier")
    before = _snapshot(data)
    lstat = os.lstat

    def fails(name: object, *arguments: object, **keywords: object) -> os.stat_result:
        if str(name) == f"{path}-journal":
            raise OSError(errno.EIO, "failed")
        return lstat(name, *arguments, **keywords)  # type: ignore[arg-type]

    with patch.object(store_set_aside.os, "lstat", side_effect=fails):
        assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before


@pytest.mark.parametrize("store", COPIED)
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


@pytest.mark.parametrize("store", CACHES)
def test_a_hot_journaled_cache_of_another_schema_is_left_then_moved(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store: str
) -> None:
    """A cache with a journal beside it is never copied to be checked: it is
    left, its opener refuses it and rolls the journal back, and the next
    start moves it and a fresh store opens."""
    data = _volume(tmp_path)
    path = _build(data, store, "earlier")
    _hot(path)
    before = _snapshot(data)

    with patch.object(
        binding.shutil, "copyfileobj", side_effect=AssertionError("copied")
    ):
        assert set_aside_stores(data, clock=lambda: NOW) is None

    assert _snapshot(data) == before
    assert _events(capsys) == []
    _refused(store, path, capsys)
    assert not Path(f"{path}-journal").exists()
    restored = path.read_bytes()

    assert set_aside_stores(data, clock=lambda: NOW + 60) is None

    folder = data / "set-aside" / f"{store}-{_stamp(NOW + 60)}"
    assert os.listdir(data / "set-aside") == [folder.name]
    assert os.listdir(folder) == [path.name]
    assert (folder / path.name).read_bytes() == restored
    assert _events(capsys) == [{"event": "store_set_aside", "store": store}]
    _open(store, path)


@pytest.mark.parametrize("store", CACHES)
def test_a_cache_with_a_header_and_no_objects_is_set_aside(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store: str
) -> None:
    """A cache's opener makes no objects in a file that has a header, so one
    with none is another schema: it moves, and a fresh store opens."""
    data = _volume(tmp_path)
    path = data / PATHS[store]
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA user_version=1")
    connection.close()
    path.chmod(0o600)
    with path.open("rb") as file:
        assert file.read(20)[18:] == b"\x01\x01"
    before = path.read_bytes()
    with pytest.raises(MetadataReportError):
        _open(store, path)

    assert set_aside_stores(data, clock=lambda: NOW) is None

    folder = data / "set-aside" / f"{store}-{STAMP}"
    assert (folder / path.name).read_bytes() == before
    assert _events(capsys) == [{"event": "store_set_aside", "store": store}]
    _open(store, path)


def _provider_round_trip(path: Path) -> None:
    store = open_provider_response_store(path)
    assert store is not None
    try:
        store.commit("audiosilo", (("a" * 64, 7, b'{"x":1}'),))
        assert store.get("audiosilo", "a" * 64) == (b'{"x":1}', 7)
    finally:
        store.close()


def _reviewer_round_trip(path: Path) -> None:
    store = open_reviewer_answer_store(path)
    assert store is not None
    try:
        store.put("cover_taste_judge", "a" * 64, '{"answer":1}')
        assert store.get("cover_taste_judge", "a" * 64) == '{"answer":1}'
    finally:
        store.close()


def _cover_round_trip(path: Path) -> None:
    store = open_cover_download_store(path)
    assert store is not None
    try:
        content = b"RIFF" + b"0" * 100
        address = "https://covers.example/x.webp"
        assert store.keep(address, CoverRedirects.NONE, content, "image/webp", None, 5)
        kept = store.get(address, CoverRedirects.NONE)
        assert kept is not None and kept.content == content
    finally:
        store.close()


def _census_round_trip(path: Path) -> None:
    store = _census(path)
    try:
        gap = Gap(b"A.epub", 1, "audiobooks_only")
        store.keep_result("mount", CensusResult("a", 5, "ready", gaps=1), [gap])
        assert store.gaps("mount", 0, 9) == (gap,)
    finally:
        store.close()


# Each cache's opener as the server calls it, which degrades instead of
# raising, the one event it logs then, and a write and read through it of a
# value its earlier schema refuses.
_OPENERS: dict[str, Callable[[Path], object]] = {
    "provider_responses": open_provider_response_store,
    "reviewer_answers": open_reviewer_answer_store,
    "cover_downloads": open_cover_download_store,
}
_UNAVAILABLE = {
    store: {"event": event, "level": "warning", "store_fault": "unavailable"}
    for store, event in (
        ("provider_responses", "provider_response_store"),
        ("reviewer_answers", "reviewer_answer_store"),
        ("cover_downloads", "cover_download_store"),
    )
}


def _refused(store: str, path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The store's opener refuses the file, with the one event it logs."""
    if store in _OPENERS:
        assert _OPENERS[store](path) is None
        assert _events(capsys) == [_UNAVAILABLE[store]]
    else:
        # The census logs its own failure and tries again (#1344).
        with pytest.raises(MetadataReportError):
            _census(path)
        assert _events(capsys) == []


_ROUND_TRIPS = {
    "provider_responses": _provider_round_trip,
    "reviewer_answers": _reviewer_round_trip,
    "cover_downloads": _cover_round_trip,
    "mount_census": _census_round_trip,
}


@pytest.mark.parametrize("store", CACHES)
def test_an_empty_cache_file_is_left_and_made_by_its_opener(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store: str
) -> None:
    """A crash between creating a cache's file and its first commit leaves
    the runtime user's own file of no bytes: the start leaves it, and the
    server's open makes the store in it as if it were absent."""
    data = _volume(tmp_path)
    path = data / PATHS[store]
    path.write_bytes(b"")
    path.chmod(0o600)
    identity = path.stat().st_ino

    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == {"private": "dir", PATHS[store]: b""}

    _ROUND_TRIPS[store](path)
    assert path.stat().st_ino == identity
    assert path.stat().st_mode & 0o777 == 0o600
    assert _events(capsys) == []
    # Any other mode is refused unchanged, owner-only ones included.
    for mode in (0o644, 0o700, 0o400):
        path.write_bytes(b"")
        path.chmod(mode)
        _refused(store, path, capsys)
        assert path.read_bytes() == b""
        assert path.stat().st_mode & 0o777 == mode


@pytest.mark.parametrize("store", CACHES)
def test_a_cache_left_by_a_crash_before_its_first_commit_is_made_by_its_opener(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store: str
) -> None:
    """A process killed inside the creating transaction leaves a file of no
    bytes with its rollback journal beside it: the start leaves both, and the
    server's open rolls the journal back and makes the store in the file."""
    data = _volume(tmp_path)
    path = data / PATHS[store]
    crash = (
        "import os, sqlite3, sys\n"
        "path = sys.argv[1]\n"
        "os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))\n"
        "connection = sqlite3.connect(path, isolation_level=None)\n"
        "connection.execute('BEGIN IMMEDIATE')\n"
        "connection.execute('CREATE TABLE t(x)')\n"
        "connection.execute('CREATE TABLE u(x)')\n"
        "os._exit(9)\n"
    )
    subprocess.run([sys.executable, "-I", "-c", crash, str(path)], check=False)
    journal = path.with_name(path.name + "-journal")
    assert path.stat().st_size == 0
    assert journal.exists()
    before = _snapshot(data)

    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before

    _ROUND_TRIPS[store](path)
    assert not journal.exists()
    assert path.stat().st_mode & 0o777 == 0o600
    assert _events(capsys) == []


@pytest.mark.parametrize("store", CACHES)
@pytest.mark.parametrize("case", ["earlier", "later"])
def test_a_cache_set_aside_is_replaced_by_a_fresh_store_in_use(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store: str, case: str
) -> None:
    """After the move the server's own open makes an owner-only store that
    keeps and returns a value, and the copy set aside is unchanged."""
    data = _volume(tmp_path)
    path = _build(data, store, case)
    before = path.read_bytes()

    assert set_aside_stores(data, clock=lambda: NOW) is None

    _ROUND_TRIPS[store](path)
    assert path.stat().st_mode & 0o777 == 0o600
    folder = data / "set-aside" / f"{store}-{STAMP}"
    assert os.listdir(folder) == [path.name]
    assert (folder / path.name).read_bytes() == before
    assert _events(capsys) == [{"event": "store_set_aside", "store": store}]


_GENERATION = (
    "INSERT INTO catalogue_generations(generation,fingerprint,current) "
    "VALUES(1,'" + "a" * 64 + "',1)"
)


def _earlier_catalogue_in_wal(
    path: Path,
    build: Callable[[Path], None] = _catalogue_earlier,
    statement: str = _GENERATION,
    suffixes: tuple[str, ...] = ("", "-wal", "-shm"),
) -> None:
    """An earlier catalogue whose last writes sit in its write-ahead log, or
    another `build` whose last `statement` does; `suffixes` are the files
    left at `path`."""
    work = path.with_name("work.sqlite3")
    build(work)
    connection = sqlite3.connect(work, isolation_level=None)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA wal_autocheckpoint=0")
    connection.execute(statement)
    for suffix in suffixes:
        shutil.copyfile(f"{work}{suffix}", f"{path}{suffix}")
        Path(f"{path}{suffix}").chmod(0o600)
    connection.close()
    for suffix in ("", "-wal", "-shm"):
        Path(f"{work}{suffix}").unlink(missing_ok=True)


def test_a_catalogue_with_a_log_is_checked_without_changing_its_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An exact catalogue with committed writes in its log and no index:
    the check reads a private copy, so no index appears beside it and
    nothing moves."""
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(
        path, BUILDERS["catalogue"]["exact"], suffixes=("", "-wal")
    )
    before = _snapshot(data)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert _snapshot(data) == before
    assert _events(capsys) == []


def test_a_schema_change_only_in_the_log_is_seen(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A catalogue exact on disk whose committed log adds a table is another
    schema: it moves with its log, unchanged, and no index is made."""
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(
        path,
        BUILDERS["catalogue"]["exact"],
        "CREATE TABLE catalogue_future(value TEXT)",
        ("", "-wal"),
    )
    files = {
        name: (data / name).read_bytes()
        for name in os.listdir(data)
        if name.startswith("catalogue")
    }
    immutable = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    try:
        assert not catalogue_module.other_schema(immutable)
    finally:
        immutable.close()

    assert set_aside_stores(data, clock=lambda: NOW) is None

    folder = data / "set-aside" / f"catalogue-{STAMP}"
    assert {name: (folder / name).read_bytes() for name in os.listdir(folder)} == files
    assert sorted(files) == ["catalogue.sqlite3", "catalogue.sqlite3-wal"]
    assert _events(capsys) == [{"event": "store_set_aside", "store": "catalogue"}]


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


def test_every_store_moves_in_one_start(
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
    # A database another process may still be making.
    _own_file(data / _UNFINISHED)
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


@pytest.mark.parametrize("code", [errno.EIO, errno.ENOSPC], ids=["eio", "enospc"])
def test_a_move_that_fails_after_moving_a_file_shows_set_aside_unfinished(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], code: int
) -> None:
    """No store opens beside a half-moved one, and the page says to let the
    next start finish it, never to restore a backup, even on a full
    volume."""
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(path)
    rename = os.rename
    calls = 0

    def second_fails(*arguments: object, **keywords: object) -> None:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise OSError(code, "failed")
        rename(*arguments, **keywords)  # type: ignore[arg-type]

    with patch.object(store_set_aside.os, "rename", side_effect=second_fails):
        assert set_aside_stores(data, clock=lambda: NOW) is Waiting.SET_ASIDE_UNFINISHED
    partial = data / "set-aside" / f".catalogue-{STAMP}.partial"
    # With the record of what the move takes, so the next start takes nothing
    # else from the store's directory.
    assert sorted(os.listdir(partial)) == [".origin", "catalogue.sqlite3"]
    assert _events(capsys) == [
        {"event": "upgrade_waiting", "reason": "set_aside_unfinished"}
    ]
    assert set_aside_stores(data, clock=lambda: NOW + 5) is None
    assert os.listdir(data / "set-aside") == [f"catalogue-{STAMP}"]
    assert sorted(os.listdir(data)) == ["private", "set-aside"]


def test_a_move_that_fails_beside_an_unreadable_folder_shows_set_aside_unfinished(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Whether a file already moved cannot be read, so no store opens."""
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(path)
    rename = os.rename
    renamed: list[object] = []

    def second_fails(*arguments: object, **keywords: object) -> None:
        if renamed:
            raise OSError(errno.EIO, "failed")
        renamed.append(arguments)
        rename(*arguments, **keywords)  # type: ignore[arg-type]

    with (
        patch.object(store_set_aside.os, "rename", side_effect=second_fails),
        patch.object(Path, "iterdir", side_effect=OSError(errno.EIO, "failed")),
    ):
        assert set_aside_stores(data, clock=lambda: NOW) is Waiting.SET_ASIDE_UNFINISHED
    assert not path.exists()
    assert _events(capsys) == [
        {"event": "upgrade_waiting", "reason": "set_aside_unfinished"}
    ]


def test_an_unsynced_last_rename_shows_set_aside_unfinished(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A move whose last rename may not survive a crash is not confirmed, so
    the start waits instead of making a fresh store beside it. The start that
    confirms it logs the move, once."""
    data = _volume(tmp_path)
    _build(data, "catalogue", "earlier")
    final = data / "set-aside" / f"catalogue-{STAMP}"
    fsync = os.fsync

    def last_fails(descriptor: int) -> None:
        if final.exists():
            raise OSError(errno.EIO, "failed")
        fsync(descriptor)

    with patch.object(store_set_aside.os, "fsync", side_effect=last_fails):
        assert set_aside_stores(data, clock=lambda: NOW) is Waiting.SET_ASIDE_UNFINISHED
    assert sorted(os.listdir(final)) == [".unlogged", "catalogue.sqlite3"]
    assert not (data / "catalogue.sqlite3").exists()
    assert _events(capsys) == [
        {"event": "upgrade_waiting", "reason": "set_aside_unfinished"}
    ]
    assert set_aside_stores(data, clock=lambda: NOW + 5) is None
    assert os.listdir(data / "set-aside") == [f"catalogue-{STAMP}"]
    assert os.listdir(final) == ["catalogue.sqlite3"]
    assert _events(capsys) == [{"event": "store_set_aside", "store": "catalogue"}]
    assert set_aside_stores(data, clock=lambda: NOW + 6) is None
    assert _events(capsys) == []


def test_a_start_whose_sync_still_fails_keeps_waiting(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The next start syncs the set-aside folder, each folder in it and each
    store's directory before any store opens, and waits again while a sync
    fails, so the server never makes a fresh store beside a move that a
    crash could still undo."""
    data = _volume(tmp_path)
    _build(data, "catalogue", "earlier")
    final = data / "set-aside" / f"catalogue-{STAMP}"
    fsync = os.fsync
    synced: list[os.stat_result] = []

    def last_fails(descriptor: int) -> None:
        synced.append(os.fstat(descriptor))
        if final.exists():
            raise OSError(errno.EIO, "failed")
        fsync(descriptor)

    with patch.object(store_set_aside.os, "fsync", side_effect=last_fails):
        assert set_aside_stores(data, clock=lambda: NOW) is Waiting.SET_ASIDE_UNFINISHED
        before = _snapshot(data)
        synced.clear()
        assert (
            set_aside_stores(data, clock=lambda: NOW + 5)
            is Waiting.SET_ASIDE_UNFINISHED
        )
    assert _snapshot(data) == before
    assert _same(synced, [final])
    assert (
        _events(capsys)
        == [{"event": "upgrade_waiting", "reason": "set_aside_unfinished"}] * 2
    )

    def recorded(descriptor: int) -> None:
        synced.append(os.fstat(descriptor))
        fsync(descriptor)

    synced.clear()
    with patch.object(store_set_aside.os, "fsync", side_effect=recorded):
        assert set_aside_stores(data, clock=lambda: NOW + 6) is None
    # The final folder last, once its mark is removed.
    assert _same(synced, [final, data / "set-aside", data / "private", data, final])
    del before[f"set-aside/catalogue-{STAMP}/.unlogged"]
    assert _snapshot(data) == before


def _same(synced: list[os.stat_result], paths: list[Path]) -> bool:
    """Whether the directories synced are `paths`, in that order."""
    return len(synced) == len(paths) and all(
        os.path.samestat(information, os.stat(path))
        for information, path in zip(synced, paths, strict=True)
    )


def test_an_earlier_move_is_synced_on_a_volume_without_a_private_folder(
    tmp_path: Path,
) -> None:
    """The volume itself is synced too, so the catalogue's move is durable
    before a fresh one is made."""
    data = _volume(tmp_path)
    _build(data, "catalogue", "earlier")
    (data / "private").rmdir()
    assert set_aside_stores(data, clock=lambda: NOW) is None
    synced: list[os.stat_result] = []
    fsync = os.fsync

    def recorded(descriptor: int) -> None:
        synced.append(os.fstat(descriptor))
        fsync(descriptor)

    with patch.object(store_set_aside.os, "fsync", side_effect=recorded):
        assert set_aside_stores(data, clock=lambda: NOW + 5) is None
    final = data / "set-aside" / f"catalogue-{STAMP}"
    assert _same(synced, [final, data / "set-aside", data])


@pytest.mark.parametrize("failing", ["listdir", "open"])
def test_a_start_that_cannot_check_an_earlier_move_keeps_waiting(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], failing: str
) -> None:
    """A set-aside folder that cannot be listed, or a folder in it that cannot
    be opened to sync, leaves the earlier move unconfirmed: the start waits."""
    data = _volume(tmp_path)
    _build(data, "catalogue", "earlier")
    assert set_aside_stores(data, clock=lambda: NOW) is None
    final = data / "set-aside" / f"catalogue-{STAMP}"
    _events(capsys)
    before = _snapshot(data)
    real = getattr(os, failing)

    def fails(path: object, *arguments: object, **keywords: object) -> object:
        if str(path) in (str(final), str(data / "set-aside")):
            raise OSError(errno.EIO, "failed")
        return real(path, *arguments, **keywords)

    with patch.object(store_set_aside.os, failing, side_effect=fails):
        assert (
            set_aside_stores(data, clock=lambda: NOW + 5)
            is Waiting.SET_ASIDE_UNFINISHED
        )
    assert _snapshot(data) == before
    assert _events(capsys) == [
        {"event": "upgrade_waiting", "reason": "set_aside_unfinished"}
    ]


def test_an_earlier_move_is_confirmed_before_scratch_is_cleaned(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A check copy that cannot be removed does not skip the confirmation:
    with the sync failing, the start waits."""
    data = _volume(tmp_path)
    _build(data, "catalogue", "earlier")
    assert set_aside_stores(data, clock=lambda: NOW) is None
    final = data / "set-aside" / f"catalogue-{STAMP}"
    left = data / ".catalogue.sqlite3-check-0123456789abcdef"
    left.mkdir(mode=0o700)
    _events(capsys)
    fsync = os.fsync

    def fails(descriptor: int) -> None:
        if os.path.samestat(os.fstat(descriptor), os.stat(final)):
            raise OSError(errno.EIO, "failed")
        fsync(descriptor)

    with (
        patch.object(store_set_aside.os, "fsync", side_effect=fails),
        patch.object(
            store_set_aside.shutil, "rmtree", side_effect=OSError(errno.EIO, "failed")
        ),
    ):
        assert (
            set_aside_stores(data, clock=lambda: NOW + 5)
            is Waiting.SET_ASIDE_UNFINISHED
        )
    assert left.exists()


@pytest.mark.parametrize("record", [False, True], ids=["unrecorded", "recorded"])
def test_a_rolled_back_move_takes_nothing_from_a_store_made_since(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], record: bool
) -> None:
    """A crash that undoes an unsynced last rename brings the partial folder
    back after a fresh store was made at the live path. Finishing the move
    takes none of that store's files, which differ by inode from those the
    move recorded: the original is kept as moved, and the fresh store stays."""
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(path)
    identities = {
        suffix: os.lstat(f"{path}{suffix}") for suffix in ("", "-wal", "-shm")
    }
    assert set_aside_stores(data, clock=lambda: NOW) is None
    final = data / "set-aside" / f"catalogue-{STAMP}"
    partial = data / "set-aside" / f".catalogue-{STAMP}.partial"
    final.rename(partial)
    if record:
        (partial / ".origin").write_text(
            "".join(
                f"{suffix or '-'} {information.st_dev} {information.st_ino}\n"
                for suffix, information in identities.items()
            )
        )
    moved = {name: (partial / name).read_bytes() for name in os.listdir(partial)}
    open_catalogue(path, create=True).close()
    for suffix in ("-wal", "-journal"):
        Path(f"{path}{suffix}").write_bytes(b"successor " + suffix.encode())
        Path(f"{path}{suffix}").chmod(0o600)
    successor = {
        name: (data / name).read_bytes()
        for name in os.listdir(data)
        if name.startswith("catalogue.sqlite3")
    }
    assert {"catalogue.sqlite3", "catalogue.sqlite3-wal"} <= successor.keys()
    _events(capsys)

    assert set_aside_stores(data, clock=lambda: NOW + 60) is None

    assert os.listdir(data / "set-aside") == [final.name]
    assert {name: (final / name).read_bytes() for name in os.listdir(final)} == {
        name: content for name, content in moved.items() if name != ".origin"
    }
    assert {
        name: (data / name).read_bytes()
        for name in os.listdir(data)
        if name.startswith("catalogue.sqlite3")
    } == successor
    assert _events(capsys) == [{"event": "store_set_aside", "store": "catalogue"}]


def test_a_partial_folder_with_no_moved_file_is_removed_and_the_store_checked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A start killed while writing the record of what it moves left no file
    moved: the folder and its record go, and the store is checked and moved
    as at any start."""
    data = _volume(tmp_path)
    path = _build(data, "catalogue", "earlier")
    before = path.read_bytes()
    partial = data / "set-aside" / f".catalogue-{STAMP}.partial"
    partial.mkdir(parents=True, mode=0o700)
    (data / "set-aside").chmod(0o700)
    (partial / ".origin").write_text("- 1")

    assert set_aside_stores(data, clock=lambda: NOW + 60) is None

    later = time.strftime("%Y-%m-%dT%H%M%SZ", time.gmtime(NOW + 60))
    folder = data / "set-aside" / f"catalogue-{later}"
    assert os.listdir(data / "set-aside") == [folder.name]
    assert os.listdir(folder) == [path.name]
    assert (folder / path.name).read_bytes() == before
    assert _events(capsys) == [{"event": "store_set_aside", "store": "catalogue"}]


def test_a_partial_folder_without_the_moved_database_is_left_and_waits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A move takes the database file first, so a partial folder that holds
    only a file beside it, and no record of what the move took, cannot be
    finished from the store's directory: everything stays, and the start
    waits."""
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(path)
    partial = data / "set-aside" / f".catalogue-{STAMP}.partial"
    partial.mkdir(parents=True, mode=0o700)
    (data / "set-aside").chmod(0o700)
    Path(f"{path}-shm").rename(partial / f"{path.name}-shm")
    before = _snapshot(data)

    assert (
        set_aside_stores(data, clock=lambda: NOW + 60) is Waiting.SET_ASIDE_UNFINISHED
    )

    assert _snapshot(data) == before
    assert _events(capsys) == [
        {"event": "upgrade_waiting", "reason": "set_aside_unfinished"}
    ]


@pytest.mark.parametrize("store", COPIED)
@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EIO], ids=["enospc", "eio"])
def test_a_journal_copy_that_fills_the_volume_shows_no_space(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store: str, code: int
) -> None:
    """The private copy a hot journal is checked on cannot be made on a full
    volume: the copy is removed, nothing moves, and the start waits with
    `no_space`. Any other failure to make it leaves the store for its
    opener."""
    data = _volume(tmp_path)
    path = _build(data, store, "earlier")
    _hot(path)
    before = _snapshot(data)

    with patch.object(
        binding.shutil, "copyfileobj", side_effect=OSError(code, "failed")
    ):
        reason = set_aside_stores(data, clock=lambda: NOW)

    assert _snapshot(data) == before
    if code == errno.ENOSPC:
        assert reason is Waiting.NO_SPACE
        assert _events(capsys) == [{"event": "upgrade_waiting", "reason": "no_space"}]
    else:
        assert reason is None
        assert _events(capsys) == []


def test_a_copy_that_fills_the_volume_shows_no_space_if_its_removal_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed removal of the private copy does not hide the full volume;
    the copy left behind is removed at the next start, which moves the
    store."""
    data = _volume(tmp_path)
    path = _build(data, "catalogue", "earlier")
    _hot(path)
    before = path.read_bytes()

    with (
        patch.object(
            binding.shutil, "copyfileobj", side_effect=OSError(errno.ENOSPC, "full")
        ),
        patch.object(
            binding.shutil, "rmtree", side_effect=OSError(errno.EIO, "failed")
        ),
    ):
        assert set_aside_stores(data, clock=lambda: NOW) is Waiting.NO_SPACE
    assert os.listdir(data / "set-aside") == [".probe"]
    assert path.read_bytes() == before
    assert _events(capsys) == [{"event": "upgrade_waiting", "reason": "no_space"}]

    assert set_aside_stores(data, clock=lambda: NOW + 60) is None
    assert os.listdir(data / "set-aside") == [f"catalogue-{_stamp(NOW + 60)}"]


def _sqlite_error(statement: str) -> sqlite3.Error:
    """The error SQLite itself raises for `statement` on a one-page database."""
    connection = sqlite3.connect(":memory:")
    connection.execute("PRAGMA max_page_count=1")
    try:
        connection.execute(statement)
    except sqlite3.Error as error:
        return error
    finally:
        connection.close()
    raise AssertionError(statement)


@pytest.mark.parametrize("store", COPIED)
@pytest.mark.parametrize("full", [True, False], ids=["full", "other"])
def test_a_journal_replay_that_fills_the_volume_shows_no_space(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store: str, full: bool
) -> None:
    """SQLite's own full-volume error while the copy's journal is applied
    waits with `no_space`; any other SQLite error leaves the store for its
    opener."""
    data = _volume(tmp_path)
    path = _build(data, store, "earlier")
    _hot(path)
    before = _snapshot(data)
    error = _sqlite_error("CREATE TABLE t(x)" if full else "SELECT * FROM absent")
    assert (error.sqlite_errorcode == sqlite3.SQLITE_FULL) is full

    with patch.object(store_set_aside, "_healthy_other", side_effect=error):
        reason = set_aside_stores(data, clock=lambda: NOW)

    assert _snapshot(data) == before
    if full:
        assert reason is Waiting.NO_SPACE
        assert _events(capsys) == [{"event": "upgrade_waiting", "reason": "no_space"}]
    else:
        assert reason is None
        assert _events(capsys) == []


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


_UNFINISHED = f".metadata-report-creation-{'0a' * 16}.sqlite"


def _own_file(path: Path) -> None:
    path.write_bytes(b"x")
    path.chmod(0o600)


@pytest.mark.parametrize(
    "names",
    [
        (_UNFINISHED,),
        (f"{_UNFINISHED}-journal",),
        (_UNFINISHED, f"{_UNFINISHED}-journal"),
    ],
    ids=["database", "journal", "both"],
)
def test_what_a_stopped_database_creation_left_is_removed(
    tmp_path: Path, names: tuple[str, ...]
) -> None:
    data = _volume(tmp_path)
    for name in names:
        _own_file(data / name)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert os.listdir(data) == ["private"]


def _group_readable(path: Path) -> None:
    _own_file(path)
    path.chmod(0o640)


def _read_only(path: Path) -> None:
    _own_file(path)
    path.chmod(0o400)


def _symbolic_link(path: Path) -> None:
    _own_file(path.parent / "private" / "file")
    path.symlink_to(path.parent / "private" / "file")


def _two_links(path: Path) -> None:
    _own_file(path)
    os.link(path, path.parent / "private" / "file")


def _folder(path: Path) -> None:
    path.mkdir(mode=0o600)


def _pipe(path: Path) -> None:
    os.mkfifo(path, 0o600)


@pytest.mark.parametrize(
    ("name", "make"),
    [
        (_UNFINISHED, _group_readable),
        (_UNFINISHED, _read_only),
        (_UNFINISHED, _symbolic_link),
        (_UNFINISHED, _two_links),
        (_UNFINISHED, _folder),
        (_UNFINISHED, _pipe),
        (f"{_UNFINISHED}-journal", _group_readable),
        (_UNFINISHED.replace("0a", "0A"), _own_file),
        (_UNFINISHED.replace("0a0a", "0a", 1), _own_file),
        (f"{_UNFINISHED}-wal", _own_file),
        (f"{_UNFINISHED}\n", _own_file),
        (f"x{_UNFINISHED}", _own_file),
        (_UNFINISHED.replace("creation", "binding"), _own_file),
        (_UNFINISHED.replace("creation", "recovery"), _own_file),
        ("application.sqlite3", _own_file),
    ],
)
def test_any_other_file_a_database_creation_did_not_leave_stays(
    tmp_path: Path, name: str, make: Callable[[Path], None]
) -> None:
    data = _volume(tmp_path)
    make(data / name)
    before = (data / name).lstat()
    assert set_aside_stores(data, clock=lambda: NOW) is None
    after = (data / name).lstat()
    assert (after.st_ino, after.st_mode) == (before.st_ino, before.st_mode)
    assert sorted(os.listdir(data)) == sorted([name, "private"])


def test_an_unfinished_database_of_another_user_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = _volume(tmp_path)
    _own_file(data / _UNFINISHED)
    monkeypatch.setattr(os, "geteuid", lambda: data.stat().st_uid + 1)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert (data / _UNFINISHED).exists()


def test_clearing_an_unfinished_database_leaves_the_real_one_unchanged(
    tmp_path: Path,
) -> None:
    data = _volume(tmp_path)
    path = data / "application.sqlite3"
    open_repository(path).close()
    before = (path.stat().st_ino, path.read_bytes())
    _own_file(data / _UNFINISHED)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert (path.stat().st_ino, path.read_bytes()) == before
    assert sorted(os.listdir(data)) == [path.name, "private"]


def test_the_second_name_a_stopped_move_left_on_the_real_one_is_removed(
    tmp_path: Path,
) -> None:
    data = _volume(tmp_path)
    path = data / "application.sqlite3"
    open_repository(path).close()
    before = (path.stat().st_ino, path.read_bytes())
    os.link(path, data / _UNFINISHED)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert (path.stat().st_ino, path.read_bytes()) == before
    assert sorted(os.listdir(data)) == [path.name, "private"]


def test_a_second_name_of_another_file_stays_beside_the_real_one(
    tmp_path: Path,
) -> None:
    data = _volume(tmp_path)
    path = data / "application.sqlite3"
    open_repository(path).close()
    _two_links(data / _UNFINISHED)
    assert set_aside_stores(data, clock=lambda: NOW) is None
    assert sorted(os.listdir(data)) == sorted([_UNFINISHED, path.name, "private"])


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


def _killed_after(data: Path, renames: int) -> None:
    """Start, and kill the start at its rename after `renames` of them."""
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


@pytest.mark.parametrize("renames", range(4))
def test_a_start_killed_during_a_move_finishes_it_at_the_next(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], renames: int
) -> None:
    """Killed after the partial folder and its record are made and after each
    of the main file's, its log's and its index's rename into it; the next
    start finishes the move before checking any store, and only then does it
    log. Killed before any file moved, the next start removes the partial
    folder and checks the store again, so the folder carries its time."""
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(path)
    # A read-only check may rebuild the index (-shm); the file and its log
    # move unchanged.
    files = {
        name: (data / name).read_bytes()
        for name in ("catalogue.sqlite3", "catalogue.sqlite3-wal")
    }
    _killed_after(data, renames)
    assert os.listdir(data / "set-aside") == [f".catalogue-{STAMP}.partial"]
    assert _events(capsys) == []

    assert set_aside_stores(data, clock=lambda: NOW + 60) is None
    stamp = STAMP if renames else _stamp(NOW + 60)
    folder = data / "set-aside" / f"catalogue-{stamp}"
    assert os.listdir(data / "set-aside") == [folder.name]
    assert sorted(os.listdir(folder)) == sorted([*files, "catalogue.sqlite3-shm"])
    assert {name: (folder / name).read_bytes() for name in files} == files
    assert sorted(os.listdir(data)) == ["private", "set-aside"]
    assert _events(capsys) == [{"event": "store_set_aside", "store": "catalogue"}]


@pytest.mark.parametrize("renames", range(2))
def test_a_start_killed_during_a_cover_move_finishes_it_at_the_next(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], renames: int
) -> None:
    """Killed before and after the cover database's rename: the next start
    finishes the move, or checks the store again, before any store opens."""
    data = _volume(tmp_path)
    path = _build(data, "cover_downloads", "earlier")
    before = path.read_bytes()
    _killed_after(data, renames)
    assert os.listdir(data / "set-aside") == [f".cover_downloads-{STAMP}.partial"]
    assert _events(capsys) == []

    assert set_aside_stores(data, clock=lambda: NOW + 60) is None

    stamp = STAMP if renames else _stamp(NOW + 60)
    folder = data / "set-aside" / f"cover_downloads-{stamp}"
    assert os.listdir(data / "set-aside") == [folder.name]
    assert os.listdir(folder) == [path.name]
    assert (folder / path.name).read_bytes() == before
    assert os.listdir(data / "private") == []
    assert _events(capsys) == [{"event": "store_set_aside", "store": "cover_downloads"}]
    _open("cover_downloads", path)


@pytest.mark.parametrize("unsafe", ["wide", "link"])
def test_a_partial_folder_that_is_not_private_is_left_and_waits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], unsafe: str
) -> None:
    """A partial folder holding a moved database that is no longer private,
    such as after a restore that widened it, is an earlier move this start
    cannot finish: nothing changes, and no store opens beside it."""
    data = _volume(tmp_path)
    _build(data, "review_sessions", "earlier")
    _killed_after(data, 1)
    partial = data / "set-aside" / f".review_sessions-{STAMP}.partial"
    if unsafe == "wide":
        partial.chmod(0o755)
    else:
        elsewhere = tmp_path / "elsewhere"
        partial.rename(elsewhere)
        partial.symlink_to(elsewhere)
    _events(capsys)
    before = _snapshot(data)

    assert (
        set_aside_stores(data, clock=lambda: NOW + 60) is Waiting.SET_ASIDE_UNFINISHED
    )

    assert _snapshot(data) == before
    assert not (data / PATHS["review_sessions"]).exists()
    assert _events(capsys) == [
        {"event": "upgrade_waiting", "reason": "set_aside_unfinished"}
    ]


def test_a_record_only_partial_folder_checks_the_store_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Killed after writing the record and before moving a file: the next
    start does not move the store by the record. A store opened wider while
    the container was stopped is left for its opener, as at any start."""
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(path)
    _killed_after(data, 0)
    path.chmod(0o666)
    live = {
        name: (data / name).read_bytes()
        for name in os.listdir(data)
        if name.startswith("catalogue.sqlite3")
    }

    assert set_aside_stores(data, clock=lambda: NOW + 60) is None

    assert os.listdir(data / "set-aside") == []
    assert {
        name: (data / name).read_bytes()
        for name in os.listdir(data)
        if name.startswith("catalogue.sqlite3")
    } == live
    assert _events(capsys) == []


def test_an_interrupted_move_missing_a_recorded_file_waits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The record names the log; with the log neither moved nor at the live
    path, the move is not finished without it: nothing changes, and the
    start waits."""
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(path)
    _killed_after(data, 1)
    Path(f"{path}-wal").unlink()
    before = _snapshot(data)

    assert (
        set_aside_stores(data, clock=lambda: NOW + 60) is Waiting.SET_ASIDE_UNFINISHED
    )

    assert _snapshot(data) == before
    assert _events(capsys) == [
        {"event": "upgrade_waiting", "reason": "set_aside_unfinished"}
    ]


@pytest.mark.parametrize("case", ["unreadable_record", "unrecorded_file"])
def test_an_interrupted_move_its_record_does_not_account_for_waits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    """A record cut short, or one that does not name a file in the partial
    folder, cannot say what the move took: nothing changes, and the start
    waits."""
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(path)
    _killed_after(data, 1)
    partial = data / "set-aside" / f".catalogue-{STAMP}.partial"
    if case == "unreadable_record":
        (partial / ".origin").write_text("- 1")
    else:
        (partial / "catalogue.sqlite3-journal").touch(mode=0o600)
    before = _snapshot(data)

    assert (
        set_aside_stores(data, clock=lambda: NOW + 60) is Waiting.SET_ASIDE_UNFINISHED
    )

    assert _snapshot(data) == before
    assert _events(capsys) == [
        {"event": "upgrade_waiting", "reason": "set_aside_unfinished"}
    ]


def test_an_interrupted_move_whose_folder_name_is_taken_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The final name is checked before any remaining file moves, so the log
    still at the live path stays there, and the start waits."""
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(path)
    _killed_after(data, 1)
    (data / "set-aside" / f"catalogue-{STAMP}").mkdir(mode=0o700)
    before = _snapshot(data)

    assert (
        set_aside_stores(data, clock=lambda: NOW + 60) is Waiting.SET_ASIDE_UNFINISHED
    )

    assert _snapshot(data) == before
    assert Path(f"{path}-wal").exists()


def test_the_record_is_written_whole_before_a_file_moves(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A write that stores only part of the record is continued, so a move
    killed after its first rename still finishes at the next start."""
    data = _volume(tmp_path)
    path = data / "catalogue.sqlite3"
    _earlier_catalogue_in_wal(path)
    files = {
        name: (data / name).read_bytes()
        for name in ("catalogue.sqlite3", "catalogue.sqlite3-wal")
    }
    write = os.write

    def short(descriptor: int, content: bytes) -> int:
        return write(descriptor, bytes(content[:7]))

    with patch.object(store_set_aside.os, "write", side_effect=short):
        _killed_after(data, 1)

    assert set_aside_stores(data, clock=lambda: NOW + 60) is None
    folder = data / "set-aside" / f"catalogue-{STAMP}"
    assert sorted(os.listdir(folder)) == sorted([*files, "catalogue.sqlite3-shm"])
    assert {name: (folder / name).read_bytes() for name in files} == files


def test_copies_set_aside_30_days_ago_are_deleted_and_others_kept(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _volume(tmp_path)
    folder = data / "set-aside"
    folder.mkdir(mode=0o700)
    # Each folder arrives now and a folder counts from the later of its name
    # and its arrival, so the check runs 31 days ahead for the name to decide.
    now = time.time() + 31 * DAY

    due = [
        folder / f"{store}-{_stamp(now - 30 * DAY)}"
        for store in ("review_sessions", *CACHES)
    ]
    kept = folder / f"catalogue-{_stamp(now - 30 * DAY + 1)}"
    kept_cover = folder / f"cover_downloads-{_stamp(now - 30 * DAY + 1)}"
    for copy in (*due, kept, kept_cover):
        copy.mkdir(mode=0o700)
        (copy / "file").write_bytes(b"x")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (elsewhere / "file").write_bytes(b"x")
    (folder / f"provider_recovery-{_stamp(now - 90 * DAY)}").symlink_to(elsewhere)
    for name in ("catalogue-2026-13-01T000000Z", "notes", "catalogue-old"):
        (folder / name).mkdir(mode=0o700)
    (folder / ".probe").mkdir(mode=0o700)
    (folder / ".probe" / "catalogue.sqlite3").write_bytes(b"x")

    assert set_aside_stores(data, clock=lambda: now) is None

    assert sorted(os.listdir(folder)) == sorted(
        [
            kept.name,
            kept_cover.name,
            f"provider_recovery-{_stamp(now - 90 * DAY)}",
            "catalogue-2026-13-01T000000Z",
            "notes",
            "catalogue-old",
        ]
    )
    assert (elsewhere / "file").read_bytes() == b"x"
    # In the order of the folders' names.
    assert _events(capsys) == [
        {"event": "set_aside_deleted", "store": store}
        for store in sorted(("review_sessions", *CACHES))
    ]


def test_a_copy_set_aside_under_a_clock_behind_keeps_30_days_from_its_arrival(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A folder whose name is 40 days old but which arrived on this volume
    now, as one moved while the clock was behind, waits 30 days from its
    arrival (#2769)."""
    data = _volume(tmp_path)
    folder = data / "set-aside"
    folder.mkdir(mode=0o700)
    copy = folder / f"catalogue-{_stamp(time.time() - 40 * DAY)}"
    copy.mkdir(mode=0o700)
    (copy / "file").write_bytes(b"x")
    arrived = copy.lstat().st_ctime

    assert set_aside_stores(data, clock=lambda: arrived + 30 * DAY - 1) is None
    assert os.listdir(folder) == [copy.name]
    assert _events(capsys) == []

    assert set_aside_stores(data, clock=lambda: arrived + 30 * DAY) is None
    assert os.listdir(folder) == []
    assert _events(capsys) == [{"event": "set_aside_deleted", "store": "catalogue"}]


def _tick(tmp_path: Path) -> int:
    """A status-change time on the kernel's own clock, later than every one
    made before the call."""
    time.sleep(0.05)
    marker = tmp_path / "marker"
    marker.write_bytes(b"")
    try:
        return marker.lstat().st_ctime_ns
    finally:
        marker.unlink()


def _restamp(data: Path) -> None:
    volume = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
    try:
        store_set_aside.restamp_set_aside(volume)
    finally:
        os.close(volume)


def test_a_restamp_renews_only_the_private_copies_set_aside(tmp_path: Path) -> None:
    """After a clock step the server renews each copy's arrival, leaving its
    mode, and every entry this module does not make, as it is (#2769)."""
    data = _volume(tmp_path)
    folder = data / "set-aside"
    folder.mkdir(mode=0o700)
    private = [folder / f"{store}-{STAMP}" for store in ("catalogue", *CACHES)]
    for copy in private:
        copy.mkdir(mode=0o700)
        (copy / "file").write_bytes(b"x")
    wide = folder / f"review_sessions-{STAMP}"
    wide.mkdir(mode=0o700)
    wide.chmod(0o755)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    linked = folder / f"provider_recovery-{STAMP}"
    linked.symlink_to(elsewhere)
    other = [folder / "notes", folder / "catalogue-old"]
    for entry in other:
        entry.mkdir(mode=0o700)
    partial = folder / f".catalogue-{STAMP}.partial"
    partial.mkdir(mode=0o700)
    untouched = [wide, linked, elsewhere, partial, folder, *other]
    before = {entry: entry.lstat() for entry in (*private, *untouched)}
    since = _tick(tmp_path)

    _restamp(data)

    for copy in private:
        after = copy.lstat()
        assert after.st_ctime_ns >= since, copy.name
        assert (after.st_mode, after.st_mtime_ns) == (
            before[copy].st_mode,
            before[copy].st_mtime_ns,
        )
        assert (copy / "file").read_bytes() == b"x"
    for entry in untouched:
        assert entry.lstat().st_ctime_ns == before[entry].st_ctime_ns, entry.name


@pytest.mark.parametrize(
    "case", ["absent", "wide", "file"], ids=["absent", "wide", "file"]
)
def test_a_restamp_leaves_a_set_aside_folder_it_does_not_make(
    tmp_path: Path, case: str
) -> None:
    data = _volume(tmp_path)
    folder = data / "set-aside"
    if case == "file":
        folder.write_bytes(b"")
    elif case == "wide":
        folder.mkdir(mode=0o700)
        (folder / f"catalogue-{STAMP}").mkdir(mode=0o700)
        folder.chmod(0o755)
    before = {str(path): path.lstat().st_ctime_ns for path in (data, *data.rglob("*"))}
    time.sleep(0.05)

    _restamp(data)

    assert {
        str(path): path.lstat().st_ctime_ns for path in (data, *data.rglob("*"))
    } == before


def test_a_restamp_never_moves_a_copy_s_arrival_earlier(tmp_path: Path) -> None:
    """After the clock stepped back, a folder whose arrival is already later
    than now keeps it, so its 30 days never shrink (#2769)."""
    data = _volume(tmp_path)
    folder = data / "set-aside"
    folder.mkdir(mode=0o700)
    copy = folder / f"catalogue-{STAMP}"
    copy.mkdir(mode=0o700)
    arrived = copy.lstat().st_ctime_ns
    time.sleep(0.05)
    volume = os.open(data, os.O_RDONLY | os.O_DIRECTORY)
    try:
        store_set_aside.restamp_set_aside(
            volume, clock=lambda: arrived / 1_000_000_000 - DAY
        )
        assert copy.lstat().st_ctime_ns == arrived
        store_set_aside.restamp_set_aside(volume)
    finally:
        os.close(volume)
    assert copy.lstat().st_ctime_ns > arrived


@pytest.mark.parametrize("stepped", [True, False], ids=["stepped", "steady"])
def test_a_start_after_a_clock_step_renews_old_copies_before_it_deletes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], stepped: bool
) -> None:
    """A start that sees a clock step forward first renews each copy set
    aside earlier, so one whose name and arrival both read 30 days old under
    the stepped clock counts 30 days from now and is kept (#2769)."""
    data = _volume(tmp_path)
    folder = data / "set-aside"
    folder.mkdir(mode=0o700)
    copy = folder / f"catalogue-{_stamp(time.time() - 40 * DAY)}"
    copy.mkdir(mode=0o700)
    (copy / "file").write_bytes(b"x")
    arrived = copy.lstat().st_ctime
    time.sleep(0.05)

    assert (
        set_aside_stores(
            data, clock=lambda: arrived + 30 * DAY, clock_stepped=lambda: stepped
        )
        is None
    )

    if stepped:
        assert os.listdir(folder) == [copy.name]
        assert copy.lstat().st_ctime > arrived
        assert _events(capsys) == []
    else:
        assert os.listdir(folder) == []
        assert _events(capsys) == [{"event": "set_aside_deleted", "store": "catalogue"}]


def test_a_failing_step_question_counts_as_no_step(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = _volume(tmp_path)
    folder = data / "set-aside"
    folder.mkdir(mode=0o700)
    copy = folder / f"catalogue-{_stamp(time.time() - 40 * DAY)}"
    copy.mkdir(mode=0o700)
    arrived = copy.lstat().st_ctime

    def clock_stepped() -> bool:
        raise OSError("lost")

    assert (
        set_aside_stores(
            data, clock=lambda: arrived + 30 * DAY, clock_stepped=clock_stepped
        )
        is None
    )
    assert os.listdir(folder) == []
    assert _events(capsys) == [{"event": "set_aside_deleted", "store": "catalogue"}]


def test_a_restamp_that_cannot_renew_a_copy_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy the renewal could not renew raises, so its caller deletes
    nothing, and every other copy is renewed all the same (#2769)."""
    data = _volume(tmp_path)
    folder = data / "set-aside"
    folder.mkdir(mode=0o700)
    copies = [folder / f"{store}-{STAMP}" for store in ("catalogue", *CACHES)]
    for copy in copies:
        copy.mkdir(mode=0o700)
    since = _tick(tmp_path)
    changed = os.fchmod
    calls = 0

    def refused_once(descriptor: int, mode: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise PermissionError(errno.EPERM, "refused")
        changed(descriptor, mode)

    monkeypatch.setattr(store_set_aside.os, "fchmod", refused_once)
    with pytest.raises(PermissionError):
        _restamp(data)
    renewed = [copy for copy in copies if copy.lstat().st_ctime_ns >= since]
    assert len(renewed) == len(copies) - 1


def test_a_start_whose_renewal_fails_deletes_no_old_copy(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start that sees a clock step but cannot renew the copies set aside
    earlier keeps every one and goes on to the server (#2769)."""
    data = _volume(tmp_path)
    folder = data / "set-aside"
    folder.mkdir(mode=0o700)
    copy = folder / f"catalogue-{_stamp(time.time() - 40 * DAY)}"
    copy.mkdir(mode=0o700)
    arrived = copy.lstat().st_ctime

    def refused(descriptor: int, mode: int) -> None:
        raise PermissionError(errno.EPERM, "refused")

    monkeypatch.setattr(store_set_aside.os, "fchmod", refused)

    assert (
        set_aside_stores(
            data, clock=lambda: arrived + 30 * DAY, clock_stepped=lambda: True
        )
        is None
    )

    assert os.listdir(folder) == [copy.name]
    assert _events(capsys) == []
