"""The container start's upgrade (#2163): update plain indexes, or wait.

`upgrade_on_start` runs before the server opens the database. Its decision
rule and the lock's bounded wait run over fakes; every reason a start waits,
and the update itself, run over real stores the product's own writers made,
changed the way an upgrade or a fault leaves them.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import regeneration, schema
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.application.metadata_report import (
    DerivedRegenerationRequired,
    LedgerFromNewerBuild,
    LedgerRebuildRequired,
    MetadataReportError,
)
from mechanical_librarian.application.regenerate_derived import (
    Inspection,
    InsufficientSpace,
    Refusal,
    RegenerationRefusal,
    Waiting,
    upgrade_on_start,
)
from tests.support.genre_reports import genre_report
from tests.support.ledger_partition import opens, rewrite
from tests.support.owner_values import OwnerStore
from tests.unit.test_regenerate_derived import (
    _PLAIN_ONLY,
    GENRES,
    _another_build,
    _change,
    _derived,
    _fails_in_the_transaction,
    _fails_with,
    _fresh,
    _ledger,
    _objects,
    _regenerations,
    _sha,
    _sqlite_full,
    _stage,
)

_V3 = Path(__file__).parents[1] / "fixtures" / "ledger" / "v3.sqlite3"
_BACKUP = "regeneration-backup"


@pytest.fixture
def owner(tmp_path: Path) -> Iterator[OwnerStore]:
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    store = OwnerStore(root, genre_report())
    try:
        yield store
    finally:
        store.close()


def _events(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().err.splitlines()]


def _waiting(reason: str) -> dict[str, object]:
    return {"event": "upgrade_waiting", "reason": reason}


def _start(path: Path, grace_seconds: float = 0) -> Waiting | None:
    return upgrade_on_start(
        SQLiteRegenerationStore(path, lambda: 1_700_000_000),
        grace_seconds=grace_seconds,
    )


def _volume(path: Path) -> tuple[str, list[str]]:
    """The database's bytes and the volume's listing, its restore point
    folder aside."""
    return _sha(path), sorted(set(os.listdir(path.parent)) - {_BACKUP})


# --- The decision rule, over fakes ------------------------------------------


class _Session:
    """An admitted database; `fail` names the step that raises `error`."""

    def __init__(
        self,
        *,
        current: bool = False,
        free: int = 1,
        plain_only: bool = True,
        updated: int | None = 1,
        fail: str | None = None,
        error: BaseException | None = None,
    ) -> None:
        self.current = current
        self.free = free
        self.plain_only = plain_only
        self.updated = updated
        self.fail = fail
        self.error = error
        self.calls: list[str] = []

    def _call(self, step: str) -> None:
        self.calls.append(step)
        if step == self.fail:
            assert self.error is not None
            raise self.error

    def up_to_date(self) -> bool:
        self._call("up_to_date")
        return self.current

    def free_space(self) -> tuple[int, int]:
        self._call("free_space")
        return self.free, 1

    def indexes_only(self) -> bool:
        self._call("indexes_only")
        return self.plain_only

    def back_up(self, *, keep_earlier: bool = False) -> None:
        self._call(f"back_up keep_earlier={keep_earlier}")

    def update_indexes(self) -> int | None:
        self._call("update_indexes")
        return self.updated

    def store_libraries(self) -> None:
        pytest.fail("a start reads no configuration")

    def inspect(self, _configured: object) -> Inspection:
        pytest.fail("a start never inspects")

    def regenerate(self, *, retire_pending: bool, inspection: Inspection) -> None:
        pytest.fail("a start never regenerates")

    def close(self) -> None:
        self._call("close")


class _Store:
    """Refuses admission with each of `refusals` in turn, then admits."""

    def __init__(self, session: _Session, *refusals: BaseException) -> None:
        self.session = session
        self.refusals = list(refusals)
        self.admitted = 0

    def admit(self) -> _Session:
        self.admitted += 1
        if self.refusals:
            raise self.refusals.pop(0)
        return self.session


_UPDATE = ["back_up keep_earlier=True", "update_indexes"]


@pytest.mark.parametrize(
    ("session", "expected", "calls", "events"),
    [
        (_Session(current=True), None, ["up_to_date"], []),
        (
            _Session(free=0),
            Waiting.NO_SPACE,
            ["up_to_date", "free_space"],
            [_waiting("no_space")],
        ),
        (
            _Session(plain_only=False),
            Waiting.COMMAND,
            ["up_to_date", "free_space", "indexes_only"],
            [_waiting("command")],
        ),
        (
            _Session(updated=2),
            None,
            ["up_to_date", "free_space", "indexes_only", *_UPDATE],
            [{"event": "derived_index_update", "outcome": "updated", "tables": 2}],
        ),
        (
            _Session(updated=None),
            Waiting.COMMAND,
            ["up_to_date", "free_space", "indexes_only", *_UPDATE],
            [
                {"event": "derived_index_update", "outcome": "full"},
                _waiting("command"),
            ],
        ),
    ],
    ids=["current", "short", "another_build", "updated", "full"],
)
def test_the_decision_rule(
    capsys: pytest.CaptureFixture[str],
    session: _Session,
    expected: Waiting | None,
    calls: list[str],
    events: list[dict[str, object]],
) -> None:
    """A current database serves; a short volume and anything but plain
    indexes wait; plain indexes are updated with the command's own steps, and
    a full volume that rolled the update back waits for the command."""
    store = _Store(session)
    assert upgrade_on_start(store, grace_seconds=0) is expected
    assert session.calls == [*calls, "close"]
    assert store.admitted == 1
    assert _events(capsys) == events


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (InsufficientSpace(1, 2, False), Waiting.NO_SPACE),
        (RegenerationRefusal(Refusal.INTEGRITY), Waiting.INTEGRITY),
        (RegenerationRefusal(Refusal.BACKUP_UNSAFE), Waiting.BACKUP_UNSAFE),
        (RegenerationRefusal(Refusal.NO_DATABASE), None),
        (RegenerationRefusal(Refusal.LEDGER_ALTERED), None),
        (RegenerationRefusal(Refusal.BACKUP_MISMATCH), Waiting.STOPPED),
        (LedgerFromNewerBuild(), Waiting.NEWER_BUILD),
        (LedgerRebuildRequired(), None),
        (DerivedRegenerationRequired(), None),
        (
            MetadataReportError("database is unavailable or incompatible"),
            Waiting.STOPPED,
        ),
        (OSError("unreadable"), Waiting.STOPPED),
    ],
    ids=[
        "no_space",
        "integrity",
        "backup_unsafe",
        "no_database",
        "ledger_altered",
        "another_refusal",
        "newer_build",
        "clean_rebuild",
        "another_startup_refusal",
        "failure",
        "os_error",
    ],
)
def test_admission_refusals_map_by_exact_type(
    capsys: pytest.CaptureFixture[str],
    error: BaseException,
    expected: Waiting | None,
) -> None:
    """A missing database is created and a clean rebuild or altered ledger
    refused by today's path; a newer build's ledger and the refusals a start
    names wait, and any other failure is `stopped`, never today's exit."""
    session = _Session()
    store = _Store(session, error)
    assert upgrade_on_start(store, grace_seconds=0) is expected
    assert session.calls == []
    assert store.admitted == 1
    assert _events(capsys) == ([] if expected is None else [_waiting(expected)])


@pytest.mark.parametrize(
    ("fail", "error", "expected"),
    [
        (
            "back_up keep_earlier=True",
            RegenerationRefusal(Refusal.BACKUP_UNSAFE),
            Waiting.BACKUP_UNSAFE,
        ),
        ("back_up keep_earlier=True", InsufficientSpace(1, 2, False), Waiting.NO_SPACE),
        (
            "back_up keep_earlier=True",
            RegenerationRefusal(Refusal.BACKUP_MISMATCH),
            Waiting.STOPPED,
        ),
        (
            "update_indexes",
            RegenerationRefusal(Refusal.ROLLED_BACK),
            Waiting.STOPPED,
        ),
        ("update_indexes", InsufficientSpace(1, 2, True), Waiting.NO_SPACE),
        ("up_to_date", LedgerRebuildRequired(), Waiting.STOPPED),
        ("indexes_only", OSError("unreadable"), Waiting.STOPPED),
    ],
    ids=[
        "backup_unsafe",
        "backup_no_space",
        "backup_mismatch",
        "rolled_back",
        "update_no_space",
        "startup_refusal",
        "os_error",
    ],
)
def test_a_failure_after_admission_waits(
    capsys: pytest.CaptureFixture[str],
    fail: str,
    error: BaseException,
    expected: Waiting,
) -> None:
    """Once admitted, a failure never falls back to today's exit: the start
    names it, or shows `stopped`, and the session is closed."""
    session = _Session(fail=fail, error=error)
    assert upgrade_on_start(_Store(session), grace_seconds=0) is expected
    assert session.calls[-2:] == [fail, "close"]
    assert _events(capsys)[-1] == _waiting(expected)


@pytest.mark.parametrize(
    "session",
    [
        _Session(current=True, fail="close", error=OSError("cleanup failed")),
        _Session(
            plain_only=False, fail="close", error=MetadataReportError("cleanup failed")
        ),
        _Session(updated=None, fail="close", error=OSError("cleanup failed")),
    ],
    ids=["current_store", "command", "rolled_back_update"],
)
def test_a_failed_close_with_nothing_saved_waits(
    capsys: pytest.CaptureFixture[str], session: _Session
) -> None:
    """Releasing the database can fail; when the start saved nothing, it
    shows `stopped`, which is then true, rather than going on to the server."""
    assert upgrade_on_start(_Store(session), grace_seconds=0) is Waiting.STOPPED
    assert session.calls[-1] == "close"
    assert _events(capsys)[-1] == _waiting("stopped")


def test_a_failed_close_after_a_saved_update_goes_on(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A saved update left the database current, so a failed release does
    not stop the start: the server's open recovers what the release left."""
    session = _Session(fail="close", error=MetadataReportError("cleanup failed"))
    assert upgrade_on_start(_Store(session), grace_seconds=0) is None
    assert session.calls[-3:] == [*_UPDATE, "close"]
    assert _events(capsys) == [
        {"event": "derived_index_update", "outcome": "updated", "tables": 1}
    ]


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _in_use() -> RegenerationRefusal:
    return RegenerationRefusal(Refusal.IN_USE)


def test_a_held_lock_waits_out_the_grace_period_then_the_page(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Only taking the lock is retried, once a second, and never past the
    grace period; nothing is backed up or updated."""
    clock = _Clock()
    session = _Session()
    store = _Store(session, *(_in_use() for _ in range(100)))
    waited = upgrade_on_start(store, grace_seconds=10, clock=clock, sleep=clock.sleep)
    assert waited is Waiting.IN_USE
    assert clock.slept == [1] * 10
    assert store.admitted == 11
    assert session.calls == []
    assert _events(capsys) == [_waiting("in_use")]


def test_a_holder_that_stops_in_time_leaves_one_attempt(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When the other holder stops before the deadline, the start admits once
    with the lock held and runs one update."""
    clock = _Clock()
    session = _Session()
    store = _Store(session, _in_use(), _in_use())
    assert (
        upgrade_on_start(store, grace_seconds=610, clock=clock, sleep=clock.sleep)
        is None
    )
    assert clock.slept == [1, 1]
    assert store.admitted == 3
    assert session.calls.count("update_indexes") == 1
    assert session.calls[-1] == "close"
    assert _events(capsys) == [
        {"event": "derived_index_update", "outcome": "updated", "tables": 1}
    ]


@pytest.mark.parametrize(
    "refusals",
    [(), (_in_use(),)],
    ids=["admitted", "after_a_wait"],
)
def test_a_waiting_result_is_never_retried(refusals: tuple[BaseException, ...]) -> None:
    clock = _Clock()
    session = _Session(fail="update_indexes", error=OSError("disk"))
    store = _Store(session, *refusals)
    assert (
        upgrade_on_start(store, grace_seconds=610, clock=clock, sleep=clock.sleep)
        is Waiting.STOPPED
    )
    assert store.admitted == len(refusals) + 1
    assert session.calls.count("update_indexes") == 1


# --- Real stores --------------------------------------------------------------


@pytest.mark.parametrize(
    "pending", ["none", "planned", "applying"], ids=["none", "planned", "applying"]
)
def test_only_plain_indexes_are_updated_on_start(
    owner: OwnerStore, capsys: pytest.CaptureFixture[str], pending: str
) -> None:
    """The start puts the missing plain index back, even with a write under
    way, and keeps every ledger and derived row; no regeneration is recorded,
    so no notice shows, and the restore point it takes is deleted once the
    update is saved, leaving the folder (AC1, #2187)."""
    decision = owner.decide("accept", GENRES, destination="genres")
    if pending != "none":
        operation = owner.plan(decision)
        _stage(owner, operation.plan.plan_id, pending)
    owner.close()
    path = owner.root / "owner.sqlite"
    expected = _objects(path)
    _change(path, _PLAIN_ONLY)
    ledger, derived = _ledger(path), _derived(path)
    capsys.readouterr()
    assert _start(path) is None
    assert _events(capsys) == [
        {"event": "derived_index_update", "outcome": "updated", "tables": 1}
    ]
    assert _objects(path) == expected
    assert (_ledger(path), _derived(path)) == (ledger, derived)
    assert _regenerations(path) == 0
    assert os.listdir(path.parent / _BACKUP) == []
    assert opens(path)
    assert _start(path) is None
    assert _events(capsys) == []


def _no_space(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _change(path, _PLAIN_ONLY)
    size = path.stat().st_size
    monkeypatch.setattr(
        regeneration.os,
        "fstatvfs",
        lambda _descriptor: SimpleNamespace(f_bavail=4 * size - 1, f_frsize=1),
    )


def _integrity(path: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    _change(path, _PLAIN_ONLY)
    connection = sqlite3.connect(path)
    try:
        (page,) = connection.execute(
            "SELECT rootpage FROM sqlite_master WHERE name='field_effects_target'"
        ).fetchone()
        (size,) = connection.execute("PRAGMA page_size").fetchone()
    finally:
        connection.close()
    with path.open("r+b") as database:
        database.seek((page - 1) * size)
        database.write(b"\x0d" + b"\xff" * 20)


def _backup_unsafe(path: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    _change(path, _PLAIN_ONLY)
    (path.parent / _BACKUP).mkdir(mode=0o755)
    (path.parent / _BACKUP).chmod(0o755)


def _newer_build(path: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    rewrite(
        path,
        f"UPDATE ledger_meta SET ledger_format_version={schema.LEDGER_FORMAT_VERSION + 1}",
    )


def _derived_of_another_build(path: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    _another_build(path)


def _earlier_ledger(path: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    shutil.copyfile(_V3, path)


def _altered_derived_object(path: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    _change(path, "CREATE TABLE planted(value TEXT)")


def _full_temporary_area(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _change(path, _PLAIN_ONLY)
    _fails_in_the_transaction(monkeypatch, "_update_plain_indexes", _sqlite_full())


def _stopped(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _change(path, _PLAIN_ONLY)
    monkeypatch.setattr(
        regeneration,
        "_verify_copy",
        _fails_with(RegenerationRefusal(Refusal.BACKUP_MISMATCH)),
    )


@pytest.mark.parametrize(
    ("change", "expected", "copies"),
    [
        (_no_space, Waiting.NO_SPACE, None),
        (_integrity, Waiting.INTEGRITY, None),
        (_backup_unsafe, Waiting.BACKUP_UNSAFE, []),
        (_newer_build, Waiting.NEWER_BUILD, None),
        (_derived_of_another_build, Waiting.COMMAND, None),
        (_earlier_ledger, Waiting.COMMAND, None),
        (_altered_derived_object, Waiting.COMMAND, None),
        (_full_temporary_area, Waiting.COMMAND, ["epoch-0.files", "epoch-0.sqlite3"]),
        (_stopped, Waiting.STOPPED, []),
    ],
    ids=[
        "no_space",
        "integrity",
        "backup_unsafe",
        "newer_build",
        "derived_of_another_build",
        "earlier_ledger",
        "altered_derived_object",
        "full_temporary_area",
        "stopped",
    ],
)
def test_each_reason_waits_and_changes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: Callable[[Path, pytest.MonkeyPatch], None],
    expected: Waiting,
    copies: list[str] | None,
) -> None:
    """The database is byte for byte as it was and nothing else on the
    volume changed; only the full-volume fallback keeps the restore point it
    took (AC2)."""
    path = _fresh(tmp_path / "data")
    change(path, monkeypatch)
    before = _volume(path)
    capsys.readouterr()
    assert _start(path) is expected
    assert _volume(path) == before
    assert _events(capsys)[-1] == _waiting(expected)
    backup = path.parent / _BACKUP
    if copies is None:
        assert not backup.exists()
    else:
        assert sorted(os.listdir(backup)) == copies


def test_a_running_server_makes_the_start_wait(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The server's own binding holds the lock: past the grace period the
    start shows `in_use` and changes nothing (AC3)."""
    path = _fresh(tmp_path / "data")
    server = open_repository(path)
    try:
        _change(path, _PLAIN_ONLY)
        before = _volume(path)
        assert _start(path) is Waiting.IN_USE
        assert _volume(path) == before
    finally:
        server.close()
    assert _events(capsys) == [_waiting("in_use")]


def test_a_current_store_is_admitted_without_a_copy_or_a_reserve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every start admits the database, so a current one must cost no more
    than the server's own open: no scratch copy of the ledger, no free-space
    reserve, and nothing left on the volume."""

    def refused(*_arguments: object) -> None:
        pytest.fail("a current store needs no copy or reserve")

    path = _fresh(tmp_path / "data")
    before = _volume(path)
    monkeypatch.setattr(regeneration, "_validate_ledger_content", refused)
    monkeypatch.setattr(regeneration, "_space", refused)
    monkeypatch.setattr(regeneration, "_scratch", refused)
    assert _start(path) is None
    assert _volume(path) == before
    assert os.listdir(path.parent) == ["application.sqlite3"]
    assert _events(capsys) == []


def test_the_server_recovers_what_a_failed_release_left_after_an_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The release fails to remove the start's binding alias after the update
    is saved. The release still drops the lock, so the server's own open, as
    the container makes it, binds, recovers the alias and opens."""
    path = _fresh(tmp_path / "data")
    _change(path, _PLAIN_ONLY)
    rows = _ledger(path)
    unlink = os.unlink

    def kept_alias(name: str | Path, *, dir_fd: int | None = None) -> None:
        if str(name).startswith(".metadata-report-binding-"):
            raise PermissionError("synthetic: the alias cannot be removed")
        unlink(name, dir_fd=dir_fd)

    with monkeypatch.context() as patched:
        patched.setattr(os, "unlink", kept_alias)
        assert _start(path) is None
    left = [name for name in os.listdir(path.parent) if name.startswith(".metadata")]
    assert len(left) == 1 and left[0].startswith(".metadata-report-binding-")
    server = open_repository(path, create=False, recover_stale_bindings=True)
    server.close()
    assert sorted(os.listdir(path.parent)) == ["application.sqlite3", _BACKUP]
    assert opens(path)
    assert _ledger(path) == rows
    assert _events(capsys) == [
        {"event": "derived_index_update", "outcome": "updated", "tables": 1}
    ]


def test_an_absent_database_is_left_to_todays_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "data").mkdir(mode=0o700)
    assert _start(tmp_path / "data" / "application.sqlite3") is None
    assert os.listdir(tmp_path / "data") == []
    assert _events(capsys) == []


def test_the_start_contacts_no_network(
    owner: OwnerStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither the real update nor the decision rule opens a connection; the
    fake session fails if the start inspects or regenerates."""
    owner.plan(owner.decide("accept", GENRES, destination="genres"))
    owner.close()
    path = owner.root / "owner.sqlite"
    _change(path, _PLAIN_ONLY)

    def refused(*_arguments: object) -> Any:
        raise AssertionError("the start opened a network connection")

    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket.socket, "connect_ex", refused)
    monkeypatch.setattr(socket, "create_connection", refused)
    assert _start(path) is None
    assert opens(path)
    for session in (_Session(), _Session(plain_only=False), _Session(updated=None)):
        upgrade_on_start(_Store(session), grace_seconds=0)
