"""The container start's upgrade (#2163, #2155): run the command's steps
with `--retire-pending`, or wait.

`upgrade_on_start` runs before the server opens the database. Its decision
rule and the lock's bounded wait run over fakes; every reason a start waits,
and the update, regeneration and migration themselves, run over real stores
the product's own writers made, changed the way an upgrade or a fault leaves
them.
"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import hashlib
import hmac
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from mechanical_librarian.adapters.persistence import (
    ledger_migrations,
    regeneration,
    schema,
)
from mechanical_librarian.adapters.persistence.field_effect_activity import (
    FIELD_EFFECT_CONSENT_ENVELOPE_SCHEMA,
)
from mechanical_librarian.adapters.persistence.ledger_migrations import (
    LedgerMigration,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.application import regenerate_derived
from mechanical_librarian.application.configuration import ApplicationConfiguration
from mechanical_librarian.application.metadata_report import (
    DerivedRegenerationRequired,
    LedgerAltered,
    LedgerFromNewerBuild,
    LedgerRebuildRequired,
    MetadataReportError,
)
from mechanical_librarian.application.regenerate_derived import (
    BlockingItem,
    Inspection,
    InsufficientSpace,
    Outcome,
    Reason,
    Refusal,
    RegenerationRefusal,
    ResetPending,
    Waiting,
    upgrade_on_start,
    wait_for_upgrade,
)
from mechanical_librarian.domain.field_effect import FieldEffectOperation
from mechanical_librarian.infrastructure.first_boot import FirstBootError
from mechanical_librarian.interfaces.cli import regenerate as cli
from tests.support import consent_upgrade
from tests.support.genre_reports import genre_report
from tests.support.ledger_chain import chain
from tests.support.ledger_fixture import _WRITTEN_BY_A_RUN, _copy, ledger_dump
from tests.support.ledger_partition import opens, rewrite
from tests.support.owner_values import OwnerStore
from tests.support.regenerated_stores import (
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
    _resume_after_a_regeneration,
    _sha,
    _sqlite_full,
    _stage,
)
from tests.support.set_aside import _with_earlier_choices

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "ledger"
_BACKUP = "regeneration-backup"
_REGENERATED = [
    {"event": "derived_regeneration", "outcome": "started"},
    {"event": "derived_regeneration", "outcome": "regenerated"},
]
# A real store logs `checking` before admission's dry run (#2574).
_CHECKING = {"event": "derived_regeneration", "outcome": "checking"}
_CHECKED = [_CHECKING, *_REGENERATED]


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


def _store_mode() -> ApplicationConfiguration:
    """No configuration file: the run reads the store's settings."""
    raise FileNotFoundError


def _start(
    path: Path,
    grace_seconds: float = 0,
    confirmation: str | None = None,
    store: SQLiteRegenerationStore | None = None,
) -> Waiting | ResetPending | None:
    """One start; a confirmation is checked by the store that made its
    digest, as the container keeps one store for its start."""
    return upgrade_on_start(
        store or SQLiteRegenerationStore(path, lambda: 1_700_000_000),
        configuration=_store_mode,
        grace_seconds=grace_seconds,
        confirmation=confirmation,
    )


# This build's format, read before any test registers a synthetic one.
_FORMAT = schema.LEDGER_FORMAT_VERSION


def _resetting(
    tables: tuple[str, ...], words: tuple[str, ...] = ("notes you made on test items",)
) -> LedgerMigration:
    """A synthetic step from this build's format that resets `tables`."""
    return LedgerMigration(
        _FORMAT,
        lambda _connection: None,
        resets=tables,
        reset_words=words,
    )


def _rows(path: Path, sql: str) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def _volume(path: Path) -> tuple[str, list[str]]:
    """The database's bytes and the volume's listing, its restore point
    folder aside."""
    return _sha(path), sorted(set(os.listdir(path.parent)) - {_BACKUP})


# --- The decision rule, over fakes ------------------------------------------


_RESUME = BlockingItem(Reason.RESUME, (), "home", "Books", "item-2", "title")


class _Session:
    """An admitted database; `fail` names the step that raises `error`, and
    `unreleased` is what its release raises after it. A run reads the
    store's libraries, inspects and regenerates, always with the flag."""

    def __init__(
        self,
        *,
        current: bool = False,
        free: int = 1,
        plain_only: bool = True,
        updated: int | None = 1,
        fail: str | None = None,
        error: BaseException | None = None,
        reset: ResetPending | None = None,
        unreleased: BaseException | None = None,
    ) -> None:
        self.current = current
        self.free = free
        self.plain_only = plain_only
        self.updated = updated
        self.inspection = Inspection((_RESUME,), (), False, reset)
        self.fail = fail
        self.error = error
        self.unreleased = unreleased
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
        self._call("store_libraries")

    def inspect(self, _configured: object) -> Inspection:
        self._call("inspect")
        return self.inspection

    def regenerate(self, *, retire_pending: bool, inspection: Inspection) -> None:
        assert retire_pending is True
        assert inspection is self.inspection
        self._call("regenerate")

    def rebuilt_at_start(self) -> bool:
        self._call("rebuilt_at_start")
        return False

    def close(self) -> None:
        self._call("close")
        if self.unreleased is not None:
            raise self.unreleased


class _Store:
    """Refuses admission with each of `refusals` in turn, then admits."""

    def __init__(self, session: _Session, *refusals: BaseException) -> None:
        self.session = session
        self.refusals = list(refusals)
        self.admitted = 0

    def admit(
        self, *, refused: bool = False, checking: Callable[[], None] = lambda: None
    ) -> _Session:
        assert refused is False
        self.checking = checking
        self.admitted += 1
        if self.refusals:
            raise self.refusals.pop(0)
        return self.session


def _upgrade(store: _Store, **keywords: Any) -> Waiting | ResetPending | None:
    return upgrade_on_start(store, configuration=_store_mode, **keywords)


_READ = ["up_to_date", "store_libraries", "inspect", "free_space"]
_UPDATE = ["back_up keep_earlier=True", "update_indexes"]
_UPDATED = [{"event": "derived_index_update", "outcome": "updated", "tables": 1}]


@pytest.mark.parametrize(
    ("session", "expected", "calls", "events"),
    [
        (_Session(current=True), None, ["up_to_date"], []),
        (_Session(free=0), Waiting.NO_SPACE, _READ, [_waiting("no_space")]),
        (
            _Session(plain_only=False),
            None,
            [*_READ, "indexes_only", "back_up keep_earlier=False", "regenerate"],
            _REGENERATED,
        ),
        (
            _Session(updated=2),
            None,
            [*_READ, "indexes_only", *_UPDATE],
            [{"event": "derived_index_update", "outcome": "updated", "tables": 2}],
        ),
        (
            _Session(updated=None),
            None,
            [*_READ, "indexes_only", *_UPDATE, "regenerate"],
            [{"event": "derived_index_update", "outcome": "full"}, *_REGENERATED],
        ),
    ],
    ids=[
        "current",
        "short",
        "another_build",
        "updated",
        "full",
    ],
)
def test_the_decision_rule(
    capsys: pytest.CaptureFixture[str],
    session: _Session,
    expected: Waiting | None,
    calls: list[str],
    events: list[dict[str, object]],
) -> None:
    """The start runs the command's own steps with the flag (#2155): a
    current database serves; a short volume waits; plain indexes are updated
    in place; anything else, and an update a full volume rolled back, is
    regenerated with the flag's closures. The open Resume request never
    stops it, and no write does (#2200)."""
    store = _Store(session)
    assert _upgrade(store, grace_seconds=0) is expected
    assert session.calls == [*calls, "close"]
    assert store.admitted == 1
    assert _events(capsys) == events


def test_the_report_never_stops_a_start(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """With the flag the run never stops at its report; were it to, the
    start would show `stopped` rather than serve what it did not do."""
    monkeypatch.setattr(
        regenerate_derived, "_run", lambda *_arguments, **_keywords: Outcome("report")
    )
    session = _Session()
    assert _upgrade(_Store(session), grace_seconds=0) is Waiting.STOPPED
    assert _events(capsys) == [_waiting("stopped")]


def test_the_run_is_the_commands_own_with_the_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The start calls `_run` once, with `retire_pending` True and the
    configuration it was given, as for a database the open has not refused;
    it has no step of its own."""
    seen: list[tuple[object, ...]] = []

    def run(*arguments: object, **keywords: object) -> Outcome:
        seen.append((*arguments, keywords))
        return Outcome("nothing_to_do")

    monkeypatch.setattr(regenerate_derived, "_run", run)
    session = _Session()
    assert _upgrade(_Store(session), grace_seconds=0) is None
    assert seen == [(session, True, _store_mode, None, {"refused": False})]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (InsufficientSpace(1, 2, False), Waiting.NO_SPACE),
        (RegenerationRefusal(Refusal.INTEGRITY), Waiting.INTEGRITY),
        (RegenerationRefusal(Refusal.BACKUP_UNSAFE), Waiting.BACKUP_UNSAFE),
        (RegenerationRefusal(Refusal.NO_DATABASE), None),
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
    """A missing database is created and a clean rebuild refused by today's
    path; a newer build's ledger and the refusals a start names wait, and any
    other failure is `stopped`, never today's exit."""
    session = _Session()
    store = _Store(session, error)
    assert _upgrade(store, grace_seconds=0) is expected
    assert session.calls == []
    assert store.admitted == 1
    assert _events(capsys) == ([] if expected is None else [_waiting(expected)])


def test_an_altered_ledger_at_admission_ends_the_start(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An altered ledger object stops the start at admission, before the
    start would move any companion store aside (#2379)."""
    session = _Session()
    store = _Store(session, RegenerationRefusal(Refusal.LEDGER_ALTERED))
    with pytest.raises(LedgerAltered) as raised:
        _upgrade(store, grace_seconds=0)
    assert raised.value.__suppress_context__
    assert session.calls == []
    assert store.admitted == 1
    assert _events(capsys) == []


_REGENERATE = {"plain_only": False}


@pytest.mark.parametrize(
    ("fail", "error", "expected", "shape"),
    [
        (
            "back_up keep_earlier=True",
            RegenerationRefusal(Refusal.BACKUP_UNSAFE),
            Waiting.BACKUP_UNSAFE,
            {},
        ),
        (
            "back_up keep_earlier=True",
            InsufficientSpace(1, 2, False),
            Waiting.NO_SPACE,
            {},
        ),
        (
            "back_up keep_earlier=True",
            RegenerationRefusal(Refusal.BACKUP_MISMATCH),
            Waiting.STOPPED,
            {},
        ),
        (
            "update_indexes",
            RegenerationRefusal(Refusal.ROLLED_BACK),
            Waiting.STOPPED,
            {},
        ),
        ("update_indexes", InsufficientSpace(1, 2, True), Waiting.NO_SPACE, {}),
        (
            "back_up keep_earlier=False",
            RegenerationRefusal(Refusal.BACKUP_UNSAFE),
            Waiting.BACKUP_UNSAFE,
            _REGENERATE,
        ),
        (
            "back_up keep_earlier=False",
            InsufficientSpace(1, 2, False),
            Waiting.NO_SPACE,
            _REGENERATE,
        ),
        (
            "regenerate",
            RegenerationRefusal(Refusal.ROLLED_BACK),
            Waiting.STOPPED,
            _REGENERATE,
        ),
        (
            "regenerate",
            RegenerationRefusal(Refusal.BACKUP_MISMATCH),
            Waiting.STOPPED,
            _REGENERATE,
        ),
        ("regenerate", InsufficientSpace(1, 2, True), Waiting.NO_SPACE, _REGENERATE),
        ("inspect", MetadataReportError("unreadable"), Waiting.STOPPED, {}),
        ("up_to_date", LedgerRebuildRequired(), Waiting.STOPPED, {}),
        ("indexes_only", OSError("unreadable"), Waiting.STOPPED, {}),
    ],
    ids=[
        "backup_unsafe",
        "backup_no_space",
        "backup_mismatch",
        "rolled_back",
        "update_no_space",
        "regeneration_backup_unsafe",
        "regeneration_backup_no_space",
        "regeneration_rolled_back",
        "regeneration_backup_mismatch",
        "regeneration_no_space",
        "inspection",
        "startup_refusal",
        "os_error",
    ],
)
def test_a_failure_after_admission_waits(
    capsys: pytest.CaptureFixture[str],
    fail: str,
    error: BaseException,
    expected: Waiting,
    shape: dict[str, Any],
) -> None:
    """Once admitted, a failure never falls back to today's exit: the start
    names it, or shows `stopped`, and the session is closed."""
    session = _Session(fail=fail, error=error, **shape)
    assert _upgrade(_Store(session), grace_seconds=0) is expected
    assert session.calls[-2:] == [fail, "close"]
    assert _events(capsys)[-1] == _waiting(expected)


@pytest.mark.parametrize(
    "session",
    [
        _Session(current=True, fail="close", error=OSError("cleanup failed")),
        _Session(free=0, fail="close", error=OSError("cleanup failed")),
        _Session(
            plain_only=False,
            fail="regenerate",
            error=InsufficientSpace(1, 2, True),
            unreleased=OSError("cleanup failed"),
        ),
    ],
    ids=["current_store", "no_space", "regeneration_failed"],
)
def test_a_failed_close_with_nothing_saved_waits(
    capsys: pytest.CaptureFixture[str], session: _Session
) -> None:
    """Releasing the database can fail; when the start saved nothing, it
    shows `stopped`, which is then true, rather than going on to the server,
    also after a run that failed for its own reason."""
    assert _upgrade(_Store(session), grace_seconds=0) is Waiting.STOPPED
    assert session.calls[-1] == "close"
    assert _events(capsys)[-1] == _waiting("stopped")


@pytest.mark.parametrize(
    ("shape", "steps", "events"),
    [
        ({}, _UPDATE, _UPDATED),
        (
            _REGENERATE,
            ["back_up keep_earlier=False", "regenerate"],
            _REGENERATED,
        ),
    ],
    ids=["updated", "regenerated"],
)
def test_a_failed_close_after_a_saved_run_goes_on(
    capsys: pytest.CaptureFixture[str],
    shape: dict[str, Any],
    steps: list[str],
    events: list[dict[str, object]],
) -> None:
    """A saved update or regeneration left the database current, so a failed
    release does not stop the start: the server's open recovers what the
    release left."""
    session = _Session(
        fail="close", error=MetadataReportError("cleanup failed"), **shape
    )
    assert _upgrade(_Store(session), grace_seconds=0) is None
    assert session.calls[-len(steps) - 1 :] == [*steps, "close"]
    assert _events(capsys) == events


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
    waited = _upgrade(store, grace_seconds=10, clock=clock, sleep=clock.sleep)
    assert waited is Waiting.IN_USE
    assert clock.slept == [1] * 10
    assert store.admitted == 11
    assert session.calls == []
    assert _events(capsys) == [_waiting("in_use")]


def test_a_holder_that_stops_in_time_leaves_one_attempt(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When the other holder stops before the deadline, the start admits once
    with the lock held and runs once."""
    clock = _Clock()
    session = _Session(plain_only=False)
    store = _Store(session, _in_use(), _in_use())
    assert _upgrade(store, grace_seconds=610, clock=clock, sleep=clock.sleep) is None
    assert clock.slept == [1, 1]
    assert store.admitted == 3
    assert session.calls.count("regenerate") == 1
    assert session.calls[-1] == "close"
    assert _events(capsys) == _REGENERATED


@pytest.mark.parametrize(
    "refusals",
    [(), (_in_use(),)],
    ids=["admitted", "after_a_wait"],
)
def test_a_waiting_result_is_never_retried(refusals: tuple[BaseException, ...]) -> None:
    clock = _Clock()
    session = _Session(plain_only=False, fail="regenerate", error=OSError("disk"))
    store = _Store(session, *refusals)
    assert (
        _upgrade(store, grace_seconds=610, clock=clock, sleep=clock.sleep)
        is Waiting.STOPPED
    )
    assert store.admitted == len(refusals) + 1
    assert session.calls.count("regenerate") == 1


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
        _CHECKING,
        {"event": "derived_index_update", "outcome": "updated", "tables": 1},
    ]
    assert _objects(path) == expected
    assert (_ledger(path), _derived(path)) == (ledger, derived)
    assert _regenerations(path) == 0
    assert os.listdir(path.parent / _BACKUP) == []
    assert opens(path)
    assert _start(path) is None
    assert _events(capsys) == []


def test_an_index_update_on_start_keeps_the_last_regenerations_restore_point(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The start's index update goes through the command's own update, so
    once saved it deletes only its own copy: the copy and list the last
    regeneration took stay byte for byte (#2187)."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    assert _start(path) is None
    backup = path.parent / _BACKUP
    earlier = {name: _sha(backup / name) for name in sorted(os.listdir(backup))}
    assert sorted(earlier) == ["epoch-0.files", "epoch-0.sqlite3"]
    _change(path, _PLAIN_ONLY)
    capsys.readouterr()
    assert _start(path) is None
    assert _events(capsys) == [
        _CHECKING,
        {"event": "derived_index_update", "outcome": "updated", "tables": 1},
    ]
    assert {name: _sha(backup / name) for name in sorted(os.listdir(backup))} == (
        earlier
    )
    assert opens(path)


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


def _stopped(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _change(path, _PLAIN_ONLY)
    monkeypatch.setattr(
        regeneration,
        "_verify_copy",
        _fails_with(RegenerationRefusal(Refusal.BACKUP_MISMATCH)),
    )


def _reset_pending(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chain(
        monkeypatch,
        *ledger_migrations.LEDGER_MIGRATIONS,
        _resetting(("reviewer_task_requests",)),
        current=_FORMAT + 1,
    )


@pytest.mark.parametrize(
    ("change", "expected", "copies"),
    [
        (_no_space, Waiting.NO_SPACE, None),
        (_integrity, Waiting.INTEGRITY, None),
        (_backup_unsafe, Waiting.BACKUP_UNSAFE, []),
        (_newer_build, Waiting.NEWER_BUILD, None),
        (_stopped, Waiting.STOPPED, []),
        (_reset_pending, Waiting.RESET, None),
    ],
    ids=[
        "no_space",
        "integrity",
        "backup_unsafe",
        "newer_build",
        "stopped",
        "reset",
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
    waiting = _start(path)
    if expected is Waiting.RESET:
        # A reset waits with what it resets, for the owner to confirm (#2156).
        assert type(waiting) is ResetPending
    else:
        assert waiting is expected
    assert _volume(path) == before
    assert _events(capsys)[-1] == _waiting(expected)
    backup = path.parent / _BACKUP
    if copies is None:
        assert not backup.exists()
    else:
        assert sorted(os.listdir(backup)) == copies


# --- A run on start (#2155) ----------------------------------------------------


def _derived_of_another_build(path: Path, _monkeypatch: pytest.MonkeyPatch) -> int:
    _another_build(path)
    return 1


def _earlier_ledger(version: int) -> Callable[[Path, pytest.MonkeyPatch], int]:
    def change(path: Path, _monkeypatch: pytest.MonkeyPatch) -> int:
        shutil.copyfile(_FIXTURES / f"v{version}.sqlite3", path)
        path.chmod(0o600)
        # Each frozen fixture was regenerated once when it was made.
        return 2

    return change


def _altered_derived_object(path: Path, _monkeypatch: pytest.MonkeyPatch) -> int:
    _change(path, "CREATE TABLE planted(value TEXT)")
    return 1


def _full_temporary_area(path: Path, monkeypatch: pytest.MonkeyPatch) -> int:
    _change(path, _PLAIN_ONLY)
    _fails_in_the_transaction(monkeypatch, "_update_plain_indexes", _sqlite_full())
    return 1


@pytest.mark.parametrize(
    "change",
    [
        _derived_of_another_build,
        *(
            _earlier_ledger(version)
            for version in range(1, schema.LEDGER_FORMAT_VERSION)
        ),
        _altered_derived_object,
        _full_temporary_area,
    ],
    ids=[
        "derived_of_another_build",
        *(f"ledger_v{version}" for version in range(1, schema.LEDGER_FORMAT_VERSION)),
        "altered_derived_object",
        "full_temporary_area",
    ],
)
def test_a_start_regenerates_and_migrates_then_serves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: Callable[[Path, pytest.MonkeyPatch], int],
) -> None:
    """Another build's derived state, every earlier ledger the chain reaches,
    an altered derived object and an index update a full temporary area
    rolled back are regenerated with the flag before the server opens the
    database (AC1): it opens, one more audit row records the flag at this
    ledger format, and one restore point is kept, of the epoch before."""
    path = _fresh(tmp_path / "data")
    regenerations = change(path, monkeypatch)
    (epoch,) = _rows(path, "SELECT derived_epoch FROM ledger_meta")[0]
    capsys.readouterr()
    assert _start(path) is None
    events = _events(capsys)
    assert events[-2:] == _REGENERATED
    assert events[:-2] in (
        [_CHECKING],
        [_CHECKING, {"event": "derived_index_update", "outcome": "full"}],
    )
    monkeypatch.undo()
    assert opens(path)
    assert _rows(
        path,
        "SELECT retire_pending,ledger_format_version_after FROM derived_regenerations "
        "ORDER BY regeneration_id",
    )[-1] == (1, schema.LEDGER_FORMAT_VERSION)
    assert _regenerations(path) == regenerations
    assert _rows(
        path, "SELECT ledger_format_version,derived_epoch FROM ledger_meta"
    ) == [(schema.LEDGER_FORMAT_VERSION, epoch + 1)]
    assert sorted(os.listdir(path.parent / _BACKUP)) == [
        f"epoch-{epoch}.files",
        f"epoch-{epoch}.sqlite3",
    ]
    # The next start finds it current and does nothing.
    assert _start(path) is None
    assert _events(capsys) == []


def _sent_before_the_upgrade(owner: OwnerStore, state: str) -> FieldEffectOperation:
    """A write the previous build sent and did not confirm, left `state`."""
    operation = owner.plan(owner.decide("accept", GENRES, destination="genres"))
    plan_id = operation.plan.plan_id
    if state == "applying":
        _stage(owner, plan_id, "applying")
    else:
        owner.target.fail_next = True
        assert owner.service.apply(plan_id).state == "retryable"
        if state == "claimed":
            owner.repository.claim_field_effect(
                plan_id, "retryable", "d" * 64, owner.clock()
            )
        elif state == "connection":
            owner.repository.transition_field_effect(
                plan_id, "retryable", "stale", owner.clock(), "connection"
            )
    owner.close()
    return operation


def _effect(path: Path) -> list[tuple[Any, ...]]:
    return _rows(
        path,
        "SELECT effect.state,json_extract(effect.document,'$.failure'),"
        "answer.carry_eligible FROM field_effects effect "
        "JOIN owner_field_answers answer ON answer.answer_id=effect.decision_id",
    )


@pytest.mark.parametrize(
    ("landed", "outcome"),
    [
        ("desired", ("verified", None)),
        ("pre", ("stale", "not_applied")),
        ("third", ("stale", "third_value")),
    ],
    ids=["holds_the_change", "holds_the_value_from_before", "holds_a_third_value"],
)
@pytest.mark.parametrize(
    "state",
    ["applying", "retryable", "claimed", "connection"],
    ids=["applying", "retryable_after_applying", "claimed", "connection_wait"],
)
def test_a_write_that_may_have_reached_audiobookshelf_is_read_back_after_the_start(
    owner: OwnerStore,
    capsys: pytest.CaptureFixture[str],
    state: str,
    landed: str,
    outcome: tuple[str, str | None],
) -> None:
    """Over another build's derived state, a write sent once stops nothing:
    the start goes ahead and keeps it for its read-back (#2200). The new
    build's restart reads each back, its decision withdrawn by the run: the
    change is recorded written, the value from before not written with the
    owner's answer still unwritten and carried, and a third value stops it
    for the owner. Nothing is sent again."""
    operation = _sent_before_the_upgrade(owner, state)
    path = owner.root / "owner.sqlite"
    _another_build(path)
    capsys.readouterr()
    assert _start(path) is None
    assert _events(capsys) == _CHECKED
    assert _effect(path) == [
        ("applying", None, 1)
        if state == "applying"
        else ("reconciling", "restart_readback", 1)
    ]
    after = OwnerStore(owner.root, None)
    try:
        after.target.seed(operation.plan)
        key = after.target._key(operation.plan)
        if landed == "desired":
            after.target._values[key] = operation.plan.desired_value
        elif landed == "third":
            after.target._values[key] = ["Something else"]
            after.target._versions[key] = "f" * 64
        assert after.service.recover_startup()[0] == 1
        assert after.patches == []
    finally:
        after.close()
    assert _effect(path) == [(*outcome, 1)]


def test_a_read_back_waits_while_audiobookshelf_cannot_be_reached(
    owner: OwnerStore,
) -> None:
    """When Audiobookshelf is down as the new build starts, the write's read
    records nothing and the plan waits for its connection rather than being
    closed unread: once the connection is observed again, its read decides
    it (#2200)."""
    operation = _sent_before_the_upgrade(owner, "retryable")
    path = owner.root / "owner.sqlite"
    _another_build(path)
    assert _start(path) is None
    after = OwnerStore(owner.root, None)
    try:
        after.target.seed(operation.plan)
        after.target.unavailable_scope_next = "connection"
        after.target.unavailable_reason_next = "connection_unavailable"
        # The store's observer is the fake, set here to a service not reached.
        after.service._capabilities.category = "connection_unavailable"
        after.service.recover_startup()
        assert _effect(path) == [("reconciling", "restart_readback", 1)]
        # A later apply neither reads nor closes it while the loss stands.
        assert after.service.apply(operation.plan.plan_id).state == "reconciling"
        after.repository.clear_field_effect_capability_suspension(
            scope="connection",
            connection=operation.plan.connection,
            destination="",
            reason="connection_unavailable",
            observed_at=after.clock() + 1,
        )
        after.target._values[after.target._key(operation.plan)] = (
            operation.plan.desired_value
        )
        assert after.service.apply(operation.plan.plan_id).state == "verified"
        assert after.patches == []
    finally:
        after.close()
    assert _effect(path) == [("verified", None, 1)]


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
        _CHECKING,
        {"event": "derived_index_update", "outcome": "updated", "tables": 1},
    ]


_KILLED_IN_THE_CHECK = """
import os, signal, sys
from pathlib import Path
from mechanical_librarian.adapters.persistence import regeneration
from mechanical_librarian.application.regenerate_derived import upgrade_on_start
def killed(connection, binding):
    os.kill(os.getpid(), signal.SIGKILL)
def store_mode():
    raise FileNotFoundError
regeneration._validate_ledger_content = killed
upgrade_on_start(
    regeneration.SQLiteRegenerationStore(Path(sys.argv[1]), lambda: 1_700_000_000),
    configuration=store_mode,
    grace_seconds=0,
)
"""


@pytest.mark.skipif(sys.platform != "linux", reason="Linux inode binding")
def test_a_start_killed_in_the_check_has_already_logged_it(tmp_path: Path) -> None:
    """A start stopped from outside in admission's dry run, the memory peak
    on a large library, has already logged `checking`, so a container that
    starts over is recognisable in its log; the database is unchanged
    (#2574)."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    before = _sha(path)
    child = subprocess.run(
        [sys.executable, "-c", _KILLED_IN_THE_CHECK, str(path)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert child.returncode == -signal.SIGKILL, child.stderr
    assert [json.loads(line) for line in child.stderr.splitlines()] == [_CHECKING]
    assert _sha(path) == before


def test_an_absent_database_is_left_to_todays_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "data").mkdir(mode=0o700)
    assert _start(tmp_path / "data" / "application.sqlite3") is None
    assert os.listdir(tmp_path / "data") == []
    assert _events(capsys) == []


@pytest.mark.parametrize(
    "run", ["update", "regeneration"], ids=["update", "regeneration"]
)
def test_the_start_contacts_no_network(
    owner: OwnerStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, run: str
) -> None:
    """Neither a real update nor a real regeneration that closes an open
    Resume request opens a connection, and neither does the decision rule,
    whose fake regenerates only with the flag (#2155)."""
    if run == "update":
        owner.plan(owner.decide("accept", GENRES, destination="genres"))
        owner.close()
        path = owner.root / "owner.sqlite"
        _change(path, _PLAIN_ONLY)
    else:
        (tmp_path / "library").mkdir(mode=0o700)
        path = _resume_after_a_regeneration(tmp_path / "library")
        _another_build(path)

    def refused(*_arguments: object) -> Any:
        raise AssertionError("the start opened a network connection")

    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket.socket, "connect_ex", refused)
    monkeypatch.setattr(socket, "create_connection", refused)
    assert _start(path) is None
    assert opens(path)
    if run == "regeneration":
        (counts,) = _rows(
            path,
            "SELECT counts_document FROM derived_regenerations "
            "ORDER BY regeneration_id DESC LIMIT 1",
        )[0]
        assert json.loads(counts)["resume_requests_closed"] == 1
    for session in (_Session(), _Session(plain_only=False), _Session(updated=None)):
        _upgrade(_Store(session), grace_seconds=0)


def _current_consents(path: Path, library: str) -> list[tuple[str, str]]:
    return sorted(
        (document["consent"]["destination"], document["basis"]["kind"])
        for (text,) in _rows(
            path, "SELECT document FROM field_effect_consents WHERE current=1"
        )
        for document in (json.loads(text),)
        if document["consent"]["library"] == library
    )


def test_a_start_that_regenerates_carries_write_consent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start runs the command's own carry: consents move to this build
    and the field it adds is granted and named in the notice (#2184)."""
    path = _fresh(tmp_path / "data")
    consent_upgrade.earlier_consents(path, monkeypatch)
    consent_upgrade.from_the_earlier_format(monkeypatch)
    assert _start(path) is None
    assert _current_consents(path, "audiobooks") == [
        ("explicit", "upgrade_added"),
        ("narrators", "upgrade"),
        ("title", "upgrade"),
    ]
    assert consent_upgrade.consent_counts(path)[-1] == (2, 1)
    repository = open_repository(path, create=False)
    try:
        notice = repository.regeneration_notice_store().read_regeneration_notice(
            frozenset()
        )
    finally:
        repository.close()
    assert notice is not None and notice.added_destinations == ("explicit",)


def test_a_start_that_cannot_carry_a_consent_waits_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that would leave a consenting library unresolved rolls back,
    and the start waits with the store as it was (#2184)."""
    path = _fresh(tmp_path / "data")
    consent_upgrade.earlier_consents(path, monkeypatch)
    earlier = schema.LEDGER_FORMAT_VERSION

    def unresolve(connection: sqlite3.Connection) -> None:
        connection.execute("DELETE FROM metadata_policy_resolutions")

    chain(
        monkeypatch,
        ledger_migrations.LedgerMigration(earlier, unresolve),
        current=earlier + 1,
    )
    monkeypatch.setitem(
        ledger_migrations.CONSENT_ENVELOPES,
        earlier,
        (
            FIELD_EFFECT_CONSENT_ENVELOPE_SCHEMA,
            tuple(sorted(consent_upgrade.EARLIER)),
        ),
    )
    before = path.read_bytes()
    assert _start(path) == Waiting.STOPPED
    assert path.read_bytes() == before


# --- A reset the owner confirms (#2156) ----------------------------------------

_PENDING = ResetPending(("notes you made on test items",), "d" * 64)


@pytest.mark.parametrize(
    ("confirmation", "expected", "calls", "events"),
    [
        (
            None,
            _PENDING,
            [*_READ, "indexes_only"],
            [_waiting("reset")],
        ),
        (
            "0" * 64,
            dataclasses.replace(_PENDING, out_of_date=True),
            [*_READ, "indexes_only"],
            [_waiting("reset")],
        ),
        (
            "d" * 64,
            None,
            [*_READ, "indexes_only", "back_up keep_earlier=False", "regenerate"],
            _REGENERATED,
        ),
    ],
    ids=["unconfirmed", "out_of_date", "confirmed"],
)
def test_a_pending_reset_runs_only_for_its_digest(
    capsys: pytest.CaptureFixture[str],
    confirmation: str | None,
    expected: ResetPending | None,
    calls: list[str],
    events: list[dict[str, object]],
) -> None:
    """After the free-space gate and before the report: no confirmation
    waits with what it resets, another digest waits as out of date, and
    the page's digest runs the command's steps with the flag."""
    session = _Session(plain_only=False, reset=_PENDING)
    assert _upgrade(_Store(session), grace_seconds=0, confirmation=confirmation) == (
        expected
    )
    assert session.calls == [*calls, "close"]
    assert _events(capsys) == events


def test_a_short_volume_waits_before_a_reset_is_offered() -> None:
    session = _Session(free=0, reset=_PENDING)
    assert _upgrade(_Store(session), grace_seconds=0) is Waiting.NO_SPACE


def test_a_reset_that_cannot_release_the_database_stops() -> None:
    session = _Session(
        plain_only=False, reset=_PENDING, fail="close", error=OSError("unreadable")
    )
    assert _upgrade(_Store(session), grace_seconds=0) is Waiting.STOPPED


class _Attempts:
    """`wait_for_upgrade`'s two callables: each attempt's result in turn,
    and each page's answer in turn."""

    def __init__(self, results: list[object], answers: list[object]) -> None:
        self.results = results
        self.answers = answers
        self.confirmations: list[str | None] = []
        self.pages: list[object] = []

    def attempt(self, confirmation: str | None) -> Any:
        self.confirmations.append(confirmation)
        return self.results.pop(0)

    def page(self, waiting: object) -> object:
        self.pages.append(waiting)
        return self.answers.pop(0)


_OUT_OF_DATE = dataclasses.replace(_PENDING, digest="e" * 64, out_of_date=True)


@pytest.mark.parametrize(
    ("results", "answers", "served", "confirmations"),
    [
        ([None], [], True, [None]),
        ([Waiting.NO_SPACE], [None], False, [None]),
        # Only a reset's page buys another attempt, whatever another returns.
        ([Waiting.STOPPED], ["d" * 64], False, [None]),
        ([_PENDING, None], ["d" * 64], True, [None, "d" * 64]),
        ([_PENDING], [None], False, [None]),
        # The container's tests stand in a mock for the page: not a str.
        ([_PENDING], [Mock()], False, [None]),
        ([_PENDING, Waiting.STOPPED], ["d" * 64, None], False, [None, "d" * 64]),
        (
            [_PENDING, _OUT_OF_DATE, None],
            ["d" * 64, "e" * 64],
            True,
            [None, "d" * 64, "e" * 64],
        ),
    ],
    ids=[
        "serves",
        "waits",
        "other_page_returns_a_str",
        "confirmed",
        "stopped_on_the_page",
        "not_a_str",
        "confirmed_then_stopped",
        "out_of_date_then_confirmed",
    ],
)
def test_wait_for_upgrade_gives_a_confirmation_one_more_attempt(
    results: list[object],
    answers: list[object],
    served: bool,
    confirmations: list[str | None],
) -> None:
    attempts = _Attempts(list(results), list(answers))
    assert wait_for_upgrade(attempts.attempt, attempts.page) is served
    assert attempts.confirmations == confirmations
    assert attempts.pages == [result for result in results if result is not None]
    assert attempts.answers == []


def _reset_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tables: tuple[str, ...]
) -> Path:
    """The frozen fixture of this format, with a step to a synthetic next
    format that resets `tables`."""
    path = _copy(tmp_path / "data")
    chain(
        monkeypatch,
        *ledger_migrations.LEDGER_MIGRATIONS,
        _resetting(tables),
        current=_FORMAT + 1,
    )
    return path


_COVER_TASTE = ("cover_taste_profile_versions", "cover_taste_builds")


def test_a_confirmed_reset_runs_once_and_its_replay_has_nothing_to_do(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The first start waits with what the step resets, changing nothing,
    and brings the store's owner password verifier; the start with its
    digest empties exactly those tables and migrates; the same digest again
    finds the database current."""
    path = _reset_fixture(tmp_path, monkeypatch, _COVER_TASTE)
    before = ledger_dump(path)
    volume = _volume(path)
    capsys.readouterr()
    store = SQLiteRegenerationStore(path, lambda: 1_700_000_000)
    pending = _start(path, store=store)
    assert type(pending) is ResetPending
    assert (pending.words, pending.out_of_date) == (
        ("notes you made on test items",),
        False,
    )
    assert len(pending.digest) == 64 and set(pending.digest) <= set("0123456789abcdef")
    (verifier,) = _rows(
        path,
        "SELECT value FROM owner_setting_secrets WHERE field_id='owner.password.verifier'",
    )
    assert pending.owner_verifier == verifier[0]
    assert _volume(path) == volume
    assert not (path.parent / _BACKUP).exists()
    assert _events(capsys) == [_CHECKING, _waiting("reset")]
    assert _start(path, confirmation=pending.digest, store=store) is None
    assert _events(capsys) == _CHECKED
    after = ledger_dump(path)
    assert all(after[table] == [] for table in _COVER_TASTE)
    assert all(before[table] for table in _COVER_TASTE)
    unchanged = set(before) - {*_COVER_TASTE, *_WRITTEN_BY_A_RUN}
    assert {table: after[table] for table in unchanged} == {
        table: before[table] for table in unchanged
    }
    assert _rows(path, "SELECT ledger_format_version FROM ledger_meta") == [
        (_FORMAT + 1,)
    ]
    assert opens(path)
    replayed = _sha(path)
    assert _start(path, confirmation=pending.digest, store=store) is None
    assert _sha(path) == replayed
    assert _events(capsys) == []


def test_another_digest_is_out_of_date_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _reset_fixture(tmp_path, monkeypatch, _COVER_TASTE)
    store = SQLiteRegenerationStore(path, lambda: 1_700_000_000)
    pending = _start(path, store=store)
    assert type(pending) is ResetPending
    rewrite(path, "UPDATE field_effect_hold_steps SET updated_at=updated_at+1")
    volume = _volume(path)
    stale = _start(path, confirmation=pending.digest, store=store)
    assert type(stale) is ResetPending
    assert stale.out_of_date and stale.digest != pending.digest
    assert stale.words == pending.words
    assert _volume(path) == volume
    assert not (path.parent / _BACKUP).exists()


def _digest(path: Path, store: SQLiteRegenerationStore) -> str:
    pending = _start(path, store=store)
    assert type(pending) is ResetPending
    return pending.digest


def test_the_digest_binds_the_rows_the_formats_and_the_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each part the confirmation names moves the digest, and nothing else
    does: another admission of the same ledger and steps through the same
    store gives the same."""
    path = _reset_fixture(tmp_path, monkeypatch, _COVER_TASTE)
    store = SQLiteRegenerationStore(path, lambda: 1_700_000_000)
    base = _digest(path, store)
    assert _digest(path, store) == base
    current = _FORMAT
    moved = {}
    for name, steps, target in (
        (
            "words",
            [_resetting(_COVER_TASTE, ("the test shelf and its labels",))],
            current + 1,
        ),
        ("tables", [_resetting(("carry_outcomes",))], current + 1),
        (
            "formats",
            [_resetting(_COVER_TASTE), LedgerMigration(current + 1, lambda _c: None)],
            current + 2,
        ),
    ):
        chain(monkeypatch, *_PRODUCTION, *steps, current=target)
        moved[name] = _digest(path, store)
    chain(monkeypatch, *_PRODUCTION, _resetting(_COVER_TASTE), current=current + 1)
    assert _digest(path, store) == base
    rewrite(path, "UPDATE field_effect_hold_steps SET updated_at=updated_at+1")
    moved["rows"] = _digest(path, store)
    assert len({base, *moved.values()}) == 5, moved


def test_the_digest_on_the_page_is_keyed_to_its_own_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page shows the digest to anyone, so it is an HMAC under a key
    each store makes for itself: another store, as another process, gives
    the same ledger another digest, the unkeyed hash of what it binds is
    neither, and a digest from another store is out of date here and
    changes nothing."""
    path = _reset_fixture(tmp_path, monkeypatch, _COVER_TASTE)
    first = SQLiteRegenerationStore(path, lambda: 1_700_000_000)
    second = SQLiteRegenerationStore(path, lambda: 1_700_000_000)
    digest = _digest(path, first)
    assert _digest(path, first) == digest
    assert _digest(path, second) != digest
    connection = sqlite3.connect(path)
    try:
        bound = {
            "ledger": regeneration._ledger_digests(
                connection, regeneration._ledger_objects(connection)
            ),
            "source": _FORMAT,
            "target": _FORMAT + 1,
            "steps": [
                [step.source, list(step.resets), list(step.reset_words)]
                for step in ledger_migrations.steps_from(_FORMAT, _FORMAT + 1) or ()
            ],
        }
    finally:
        connection.close()
    canonical = regeneration._canonical_json(bound).encode()
    assert hashlib.sha256(canonical).hexdigest() not in {
        digest,
        _digest(path, second),
    }
    assert hmac.new(first._reset_key, canonical, hashlib.sha256).hexdigest() == digest
    volume = _volume(path)
    stale = _start(path, confirmation=digest, store=second)
    assert type(stale) is ResetPending and stale.out_of_date
    assert _volume(path) == volume
    assert not (path.parent / _BACKUP).exists()


def test_a_word_two_steps_share_is_listed_once_and_each_steps_words_are_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page lists the words in step order, a word two steps name once,
    as the notice does; the digest still binds each step's own words, so
    two chains whose lists read the same give different digests."""
    path = _copy(tmp_path / "data")
    store = SQLiteRegenerationStore(path, lambda: 1_700_000_000)
    shelf, notes = "the test shelf and its labels", "notes you made on test items"
    digests = []
    for later in ((shelf,), (shelf, notes)):
        chain(
            monkeypatch,
            *_PRODUCTION,
            _resetting(_COVER_TASTE, (notes, shelf)),
            dataclasses.replace(
                _resetting(("carry_outcomes",), later), source=_FORMAT + 1
            ),
            current=_FORMAT + 2,
        )
        pending = _start(path, store=store)
        assert type(pending) is ResetPending
        assert pending.words == (notes, shelf)
        digests.append(pending.digest)
    assert digests[0] != digests[1]


_PRODUCTION = ledger_migrations.LEDGER_MIGRATIONS


@pytest.mark.parametrize("retire_pending", [False, True], ids=["plain", "flag"])
def test_a_pending_reset_stops_the_command_before_its_report(
    retire_pending: bool,
) -> None:
    """S5: with an open Resume request waiting, the command still stops at
    the reset, with or without the flag, and takes no restore point."""
    session = _Session(plain_only=False, reset=_PENDING)
    outcome = regenerate_derived.regenerate_derived(
        _Store(session), retire_pending=retire_pending, configuration=_store_mode
    )
    assert outcome == Outcome("reset", reset=_PENDING)
    assert session.calls == [*_READ, "indexes_only", "close"]


@pytest.mark.parametrize(
    ("tables", "listed"),
    [
        (("owner_field_answers",), []),
        (("reviewer_task_requests",), ["description_asked", "cover_asked"]),
    ],
    ids=["record_reset", "control"],
)
def test_a_reset_of_the_record_sets_no_answer_aside_to_ask_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tables: tuple[str, ...],
    listed: list[str],
) -> None:
    """Lists 3 and 4 name answers asked again; once the record is reset
    there is none, so the run lists none (#2156). The inspection reports
    one of each, as the set-aside proofs do, since only an earlier ledger
    holds them; a reset of another table lists both."""
    path = _fresh(tmp_path / "data")
    chain(
        monkeypatch,
        *ledger_migrations.LEDGER_MIGRATIONS,
        _resetting(tables),
        current=_FORMAT + 1,
    )
    reports = regeneration.SQLiteRegenerationSession._reports
    monkeypatch.setattr(
        regeneration.SQLiteRegenerationSession,
        "_reports",
        lambda session: _with_earlier_choices(
            reports(session), ("home", "Books", "item-1")
        ),
    )
    store = SQLiteRegenerationStore(path, lambda: 1_700_000_000)
    pending = _start(path, store=store)
    assert type(pending) is ResetPending
    assert _start(path, confirmation=pending.digest, store=store) is None
    assert [
        kind
        for (kind,) in _rows(
            path, "SELECT kind FROM regeneration_set_aside ORDER BY position"
        )
    ] == listed


# --- Files the container's user cannot use (#2285) ----------------------------


def _another_owner(path: Path) -> None:
    os.chown(path, os.geteuid() + 1, -1)


def _other_mode(path: Path) -> None:
    path.chmod(0o644)


@pytest.mark.parametrize("current", [True, False], ids=["current", "upgrade"])
@pytest.mark.parametrize(
    "spoil",
    [
        pytest.param(
            _another_owner,
            marks=pytest.mark.skipif(os.geteuid() != 0, reason="chown needs root"),
        ),
        _other_mode,
    ],
)
def test_a_database_of_another_owner_or_mode_waits_without_naming_a_restore(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    spoil: Callable[[Path], None],
    current: bool,
) -> None:
    """A backup copied back as root or with other modes is refused; its page
    says what to put right, and a start after that goes on."""
    path = _fresh(tmp_path / "data")
    if not current:
        _another_build(path)
    before = _sha(path)
    spoil(path)
    capsys.readouterr()
    assert _start(path) is Waiting.NO_ACCESS
    assert _events(capsys) == [_waiting("no_access")]
    assert _sha(path) == before
    os.chown(path, os.geteuid(), -1)
    path.chmod(0o600)
    assert _start(path) is None


@pytest.mark.parametrize("code", [errno.EPERM, errno.EACCES, errno.EROFS])
def test_a_folder_that_refuses_the_leftover_link_waits_as_no_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """The start's recovery cannot remove the link a killed run left: a
    restore would not help, and would lose a change that run saved."""
    path = _fresh(tmp_path / "data")
    leftover = path.parent / f".metadata-report-binding-{'a' * 32}.sqlite"
    os.link(path, leftover)
    unlink = os.unlink

    def refused(name: Any, *arguments: Any, **keywords: Any) -> None:
        if os.fsdecode(name).startswith(".metadata-report-binding-"):
            raise OSError(code, os.strerror(code))
        unlink(name, *arguments, **keywords)

    monkeypatch.setattr(os, "unlink", refused)
    assert _start(path) is Waiting.NO_ACCESS
    monkeypatch.undo()
    assert _start(path) is None
    assert not leftover.exists()


@pytest.mark.parametrize("code", [sqlite3.SQLITE_PERM, sqlite3.SQLITE_READONLY])
def test_sqlite_refused_a_file_waits_as_no_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    path = _fresh(tmp_path / "data")

    def refused(*_arguments: Any, **_keywords: Any) -> None:
        error = sqlite3.OperationalError("refused")
        error.sqlite_errorcode = code
        raise MetadataReportError("database is unavailable") from error

    monkeypatch.setattr(regeneration, "recover_private_bindings", refused)
    assert _start(path) is Waiting.NO_ACCESS


@pytest.mark.skipif(os.geteuid() != 0, reason="chown needs root")
def test_a_leftover_journal_of_another_owner_waits_as_no_access(
    tmp_path: Path,
) -> None:
    """Only what a killed run left kept root's name: the recovery refuses it,
    and goes on once it is this user's."""
    path = _fresh(tmp_path / "data")
    leftover = path.parent / f".metadata-report-binding-{'a' * 32}.sqlite"
    os.link(path, leftover)
    journal = leftover.with_name(f"{leftover.name}-journal")
    journal.write_bytes(b"")
    journal.chmod(0o600)
    os.chown(journal, os.geteuid() + 1, -1)
    assert _start(path) is Waiting.NO_ACCESS
    os.chown(journal, os.geteuid(), -1)
    assert _start(path) is None


def test_the_command_names_files_it_cannot_use(tmp_path: Path) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    path.chmod(0o644)
    lines: list[str] = []
    status = cli.render(
        regenerate_derived.regenerate_derived(
            SQLiteRegenerationStore(path, lambda: 1_700_000_000),
            retire_pending=False,
            configuration=_store_mode,
        ),
        lines.append,
    )
    assert (status, lines) == (
        1,
        [
            f"User {os.geteuid()} cannot use the database in /data, so nothing was "
            "changed. Do not restore a backup. Make that user the owner of "
            "everything in /data and set application.sqlite3 to mode 600, then "
            "run regenerate-derived again.\n"
        ],
    )


def test_a_failure_of_another_cause_still_says_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _fresh(tmp_path / "data")

    def failed(*_arguments: Any, **_keywords: Any) -> None:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    monkeypatch.setattr(regeneration, "recover_private_bindings", failed)
    assert _start(path) is Waiting.STOPPED


# --- Derived state the server's open refuses (#2462) --------------------------


def _refused(path: Path) -> None:
    """Leave this build's derived state in a form its open refuses and its
    ledger-only admission does not: a run row with no library, as a start
    once found after a requeue the presentation did not follow."""
    assert (
        rewrite(
            path,
            "INSERT INTO review_preparation_presentation(row_id,row_kind,run_id,"
            "state,started_at,updated_at,total,active_count,read,"
            "searches_finished,compared,checked,ready,failed,completion_count) "
            "VALUES('run','run','preparation_run_'||printf('%064d',0),'running',"
            "1,1,0,0,0,0,0,0,0,0,0)",
        )
        == 1
    )
    assert not opens(path)


def _rebuild(path: Path) -> Waiting | bool:
    return regenerate_derived.rebuild_refused_on_start(
        SQLiteRegenerationStore(path, lambda: 1_700_000_000),
        configuration=_store_mode,
    )


def test_a_start_regenerates_derived_state_its_open_refuses(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The command's admission accepts the ledger and finds the database this
    build's, so `upgrade_on_start` has nothing to do; once the open refuses
    it, the derived state is regenerated with the flag and a restore point,
    the owner's ledger kept, and the database opens."""
    path = _fresh(tmp_path / "data")
    _refused(path)
    (epoch,) = _rows(path, "SELECT derived_epoch FROM ledger_meta")[0]
    ledger = _ledger(path)
    assert _start(path) is None
    capsys.readouterr()
    assert _rebuild(path) is True
    assert _events(capsys) == [
        _CHECKING,
        {"event": "derived_regeneration", "outcome": "refused"},
        *_REGENERATED,
    ]
    assert opens(path)
    assert _ledger(path, but={"derived_regenerations", "ledger_meta"}) == {
        table: rows
        for table, rows in ledger.items()
        if table not in {"derived_regenerations", "ledger_meta"}
    }
    assert sorted(os.listdir(path.parent / _BACKUP)) == [
        f"epoch-{epoch}.files",
        f"epoch-{epoch}.sqlite3",
    ]


def test_a_refused_database_the_command_cannot_admit_keeps_its_refusal(
    tmp_path: Path,
) -> None:
    """A ledger a newer build wrote refuses at admission too: nothing changes
    and the open's own refusal stands, as before."""
    path = _fresh(tmp_path / "data")
    _refused(path)
    assert (
        rewrite(
            path,
            "UPDATE ledger_meta SET ledger_format_version=?",
            (schema.LEDGER_FORMAT_VERSION + 1,),
        )
        == 1
    )
    before = _volume(path)
    assert _rebuild(path) is False
    assert _volume(path) == before


def _container(path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The container's start over `path`, recording what it served."""
    from mechanical_librarian.bootstrap import container

    served: dict[str, Any] = {}
    monkeypatch.setattr(container, "DATA", path.parent)
    monkeypatch.setattr(container, "DATABASE", path)
    monkeypatch.setattr(container, "CONFIG", path.parent / "config.json")
    monkeypatch.setattr(container, "set_aside_stores", lambda *_a, **_k: None)

    def run_review_server(
        *_arguments: Any, first_boot_mode: Any, repository: Any, start_page: Any
    ) -> None:
        served["mode"] = first_boot_mode
        # The start still holds a finished install's store; a setup's it closed.
        assert repository is None
        served["opens"] = opens(path)

    def serve_upgrade_waiting(
        _config: Path, _host: str, _port: int, reason: Waiting
    ) -> None:
        served["waiting"] = reason

    monkeypatch.setattr(container, "run_review_server", run_review_server)
    monkeypatch.setattr(container, "serve_upgrade_waiting", serve_upgrade_waiting)
    monkeypatch.setattr(container, "ending_on_stop", contextlib.nullcontext)
    return served


def test_the_container_regenerates_a_refused_database_then_serves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mechanical_librarian.bootstrap import container

    path = _fresh(tmp_path / "data")
    _refused(path)
    served = _container(path, monkeypatch)
    container._serve()
    assert served.get("opens") is True
    assert "waiting" not in served


def test_the_container_samples_the_clock_before_the_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The restore point's first check compares with a reading taken before
    the upgrade may take a copy, so a clock step during it is seen (#2769)."""
    from mechanical_librarian.bootstrap import container

    path = _fresh(tmp_path / "data")
    _container(path, monkeypatch)
    calls: list[str] = []
    monkeypatch.setattr(
        container, "sample_process_clock", lambda: calls.append("sample")
    )

    def wait_for_upgrade(*_arguments: object) -> bool:
        calls.append("upgrade")
        return False

    monkeypatch.setattr(container, "wait_for_upgrade", wait_for_upgrade)
    container._serve()
    assert calls == ["sample", "upgrade"]


def test_the_container_s_set_aside_asks_the_process_watcher_for_a_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The start renews old set-aside copies after a clock step before it
    deletes any, asking the watcher the restore point's checks share (#2769)."""
    from mechanical_librarian.application.restore_point_lapse import (
        process_clock_stepped,
    )
    from mechanical_librarian.bootstrap import container

    path = _fresh(tmp_path / "data")
    _container(path, monkeypatch)
    asked: list[dict[str, Any]] = []

    def set_aside_stores(data: Path, **keywords: Any) -> None:
        asked.append({"data": data, **keywords})

    monkeypatch.setattr(container, "set_aside_stores", set_aside_stores)
    container._serve()
    assert asked == [
        {
            "data": path.parent,
            "grace_seconds": container.STOP_GRACE_SECONDS,
            "clock_stepped": process_clock_stepped,
        }
    ]


def _restore_points(path: Path) -> list[str]:
    return sorted(os.listdir(path.parent / _BACKUP))


def test_a_ledger_the_command_refuses_keeps_its_refusal_and_restore_point(
    tmp_path: Path,
) -> None:
    """Admission checks a refused database as for any regeneration, the
    dry run included: a ledger whose content the command refuses changes
    nothing, the last upgrade's restore point stays, and the open's refusal
    stands."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    assert _start(path) is None
    points = _restore_points(path)
    assert points
    assert rewrite(path, "UPDATE metadata_policy_drafts SET document='{}'") >= 1
    assert not opens(path)
    before = _volume(path)
    assert _rebuild(path) is False
    assert _volume(path) == before
    assert _restore_points(path) == points


def test_a_refused_database_on_a_full_volume_waits_and_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Admission's reserve applies to a refused database too: a volume too
    full for the rebuild shows the page that says so, and nothing changes."""
    path = _fresh(tmp_path / "data")
    _refused(path)
    before = _volume(path)
    monkeypatch.setattr(regeneration, "_space", lambda *_arguments: (0, 1))
    capsys.readouterr()
    assert _rebuild(path) is Waiting.NO_SPACE
    assert _volume(path) == before
    assert not (path.parent / _BACKUP).exists()
    assert _events(capsys) == [_CHECKING, _waiting("no_space")]


def test_a_second_rebuild_by_the_same_build_waits_and_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Derived state this build's own rebuild left, refused again with no
    regeneration since, is not rebuilt again: the start waits."""
    path = _fresh(tmp_path / "data")
    _refused(path)
    assert _rebuild(path) is True
    _refused(path)
    before = _volume(path)
    points = _restore_points(path)
    capsys.readouterr()
    assert _rebuild(path) is Waiting.STOPPED
    assert _volume(path) == before
    assert _restore_points(path) == points
    assert _events(capsys) == [_waiting("stopped")]


def test_a_second_rebuild_on_a_full_volume_waits_for_the_same_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """No rebuild follows, so its free space is not asked for: the page never
    has the owner free space only to say `stopped` at the next start (#2679)."""
    path = _fresh(tmp_path / "data")
    _refused(path)
    assert _rebuild(path) is True
    _refused(path)
    before = _volume(path)
    monkeypatch.setattr(regeneration, "_space", lambda *_arguments: (0, 1))
    capsys.readouterr()
    assert _rebuild(path) is Waiting.STOPPED
    assert _volume(path) == before
    assert _events(capsys) == [_waiting("stopped")]


def test_a_newer_build_rebuilds_what_an_earlier_builds_rebuild_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mark holds for the build that wrote it: a newer build tries once
    more, though every build from `main` has the same version (#2679)."""
    path = _fresh(tmp_path / "data")
    _refused(path)
    assert _rebuild(path) is True
    _refused(path)
    monkeypatch.setattr(regeneration, "build_digest", lambda: b"another build")
    assert _rebuild(path) is True
    assert opens(path)


def test_a_refusal_after_an_ordinary_regeneration_is_rebuilt(
    tmp_path: Path,
) -> None:
    """Only a start's own rebuild counts: derived state this build's
    ordinary upgrade made, refused later, is rebuilt once."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    assert _start(path) is None
    _refused(path)
    assert _rebuild(path) is True
    assert opens(path)


def test_a_database_the_open_accepts_is_never_regenerated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mechanical_librarian.bootstrap import container

    path = _fresh(tmp_path / "data")
    served = _container(path, monkeypatch)
    monkeypatch.setattr(
        container,
        "rebuild_refused_on_start",
        lambda *_a, **_k: pytest.fail("regenerated"),
    )
    container._serve()
    assert "waiting" not in served


def test_the_container_keeps_a_refusal_the_command_shares(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ledger the command's admission refuses: the start stops with the
    open's own error, as before, and nothing changes."""
    from mechanical_librarian.bootstrap import container

    path = _fresh(tmp_path / "data")
    _another_build(path)
    assert _start(path) is None
    assert rewrite(path, "UPDATE metadata_policy_drafts SET document='{}'") >= 1
    before = _volume(path), _restore_points(path)
    served = _container(path, monkeypatch)
    with pytest.raises((MetadataReportError, FirstBootError)):
        container._serve()
    assert served == {}
    assert (_volume(path), _restore_points(path)) == before


def test_the_container_rebuilds_once_then_waits_on_the_next_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rebuild the open still refuses stops that start with the open's
    error; the next start waits and changes nothing, rather than rebuild on
    every restart."""
    from mechanical_librarian.bootstrap import container

    path = _fresh(tmp_path / "data")
    _refused(path)
    served = _container(path, monkeypatch)
    rebuild = container.rebuild_refused_on_start

    def still_refused(*arguments: Any, **keywords: Any) -> Waiting | bool:
        rebuilt = rebuild(*arguments, **keywords)
        _refused(path)
        return rebuilt

    monkeypatch.setattr(container, "rebuild_refused_on_start", still_refused)
    with pytest.raises((MetadataReportError, FirstBootError)):
        container._serve()
    assert served == {}
    monkeypatch.setattr(container, "rebuild_refused_on_start", rebuild)
    before = _volume(path), _restore_points(path)
    container._serve()
    assert served == {"waiting": Waiting.STOPPED}
    assert (_volume(path), _restore_points(path)) == before


def _never_rebuilt(*_arguments: Any, **_keywords: Any) -> bool:
    pytest.fail("regenerated")


def test_a_start_failure_whose_database_opens_is_never_regenerated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mechanical_librarian.bootstrap import container

    path = _fresh(tmp_path / "data")
    _container(path, monkeypatch)

    def run_review_server(*_arguments: Any, **_keywords: Any) -> None:
        raise FirstBootError("/data is unavailable")

    monkeypatch.setattr(container, "run_review_server", run_review_server)
    monkeypatch.setattr(container, "rebuild_refused_on_start", _never_rebuilt)
    with pytest.raises(FirstBootError, match="/data is unavailable"):
        container._serve()


def test_a_persisted_state_refusal_is_never_regenerated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mechanical_librarian.bootstrap import container

    path = _fresh(tmp_path / "data")
    _container(path, monkeypatch)

    def run_review_server(*_arguments: Any, **_keywords: Any) -> None:
        raise LedgerFromNewerBuild()

    monkeypatch.setattr(container, "run_review_server", run_review_server)
    monkeypatch.setattr(SQLiteRegenerationStore, "open_refuses", lambda _store: True)
    monkeypatch.setattr(container, "rebuild_refused_on_start", _never_rebuilt)
    with pytest.raises(LedgerFromNewerBuild):
        container._serve()


def test_a_database_another_process_holds_is_not_read_as_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _fresh(tmp_path / "data")
    store = SQLiteRegenerationStore(path, lambda: 1_700_000_000)
    server = open_repository(path)
    try:
        assert store.open_refuses() is False
    finally:
        server.close()
    assert store.open_refuses() is False
    _refused(path)
    assert store.open_refuses() is True
