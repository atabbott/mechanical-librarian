"""Stores to regenerate, and ways to interrupt or damage the run."""

from __future__ import annotations

import hashlib
import io
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import regeneration, schema
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.application.regenerate_derived import (
    Outcome,
    regenerate_derived,
)
from mechanical_librarian.interfaces.cli import regenerate as cli
from tests.support.genre_reports import genre_report
from tests.support.ledger_partition import _derived_setup, rewrite
from tests.support.owner_field_record import request_resume
from tests.support.owner_values import OwnerStore
from tests.support.prepared_library import accept, prepared, regenerate

GENRES = {"kind": "list", "value": ["Fantasy"]}


def _store_mode() -> Any:
    raise FileNotFoundError


def _run(
    path: Path,
    *,
    retire_pending: bool = False,
    configuration: Callable[[], Any] = _store_mode,
) -> tuple[int, list[str], Outcome]:
    outcome = regenerate_derived(
        SQLiteRegenerationStore(path, lambda: 1_700_000_000),
        retire_pending=retire_pending,
        configuration=configuration,
    )
    out = io.StringIO()
    status = cli.render(outcome, out.write)
    return status, out.getvalue().splitlines(), outcome


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fresh(root: Path) -> Path:
    root.mkdir(mode=0o700)
    path = root / "application.sqlite3"
    open_repository(path).close()
    return path


def _another_build(path: Path) -> None:
    """The ledger names a derived partition this build did not make."""
    assert (
        rewrite(
            path, f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION + 1}"
        )
        == 1
    )


def _ledger(
    path: Path, *, but: frozenset[str] | set[str] = frozenset()
) -> dict[str, list[object]]:
    connection = sqlite3.connect(path)
    try:
        return {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            for table in sorted(schema.LEDGER_TABLES - but)
        }
    finally:
        connection.close()


def _derived(path: Path) -> dict[str, list[tuple[object, ...]]]:
    connection = sqlite3.connect(path)
    try:
        return {
            table: connection.execute(f"SELECT * FROM {table}").fetchall()
            for table in _derived_setup()
        }
    finally:
        connection.close()


def _refuses_unchanged(path: Path, **arguments: Any) -> tuple[int, list[str], Outcome]:
    """Run the command and require it changed nothing on the volume."""
    before = (_sha(path), sorted(os.listdir(path.parent)))
    result = _run(path, **arguments)
    assert result[0] == 1, result
    assert (_sha(path), sorted(os.listdir(path.parent))) == before
    return result


@pytest.fixture
def owner(tmp_path: Path) -> Iterator[OwnerStore]:
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    store = OwnerStore(root, genre_report())
    try:
        yield store
    finally:
        store.close()


def _closed(store: OwnerStore) -> Path:
    store.close()
    path = store.root / "owner.sqlite"
    _another_build(path)
    return path


# Steps admission's dry run calls first, on its private copy, before the
# transaction calls them again (ADR-0108 step 1).
_DRY_RUN_TOO = frozenset({"_recreate_derived", "migrate_ledger"})


def _fails_in_the_transaction(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    error: BaseException,
    *,
    after_the_step: bool = True,
) -> None:
    """The transaction's call of ``phase`` raises ``error``, after doing its
    work unless ``after_the_step`` is false; the dry run's call, if any,
    runs as it is."""
    real = getattr(regeneration, phase)
    calls: list[None] = []

    def failing(*arguments: Any) -> Any:
        calls.append(None)
        if phase in _DRY_RUN_TOO and len(calls) == 1:
            return real(*arguments)
        if after_the_step:
            real(*arguments)
        raise error

    monkeypatch.setattr(regeneration, phase, failing)


def _scratch_entries(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record each scratch copy the run starts; the copy is still made."""
    real = regeneration._scratch
    entered: list[str] = []

    @contextmanager
    def scratch(binding: Any) -> Iterator[tuple[int, Path]]:
        entered.append("scratch")
        with real(binding) as value:
            yield value

    monkeypatch.setattr(regeneration, "_scratch", scratch)
    return entered


def _no_scratch_left(path: Path) -> bool:
    return not [n for n in os.listdir(path.parent) if n.startswith(".metadata")]


def _fails_with(error: BaseException) -> Callable[..., Any]:
    def failing(*_arguments: Any, **_keywords: Any) -> Any:
        raise error

    return failing


def _sqlite_full() -> sqlite3.OperationalError:
    error = sqlite3.OperationalError("database or disk is full")
    error.sqlite_errorcode = sqlite3.SQLITE_FULL
    return error


_PLAIN_ONLY = "DROP INDEX review_cases_report"


def _change(path: Path, script: str) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(script)
    finally:
        connection.close()


def _regenerations(path: Path) -> int:
    connection = sqlite3.connect(path)
    try:
        (count,) = connection.execute(
            "SELECT count(*) FROM derived_regenerations"
        ).fetchone()
    finally:
        connection.close()
    return int(count)


def _objects(path: Path) -> list[tuple[str, str, str | None]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
        ).fetchall()
    finally:
        connection.close()


def _resume_after_a_regeneration(root: Path) -> Path:
    """A store regenerated once, then read again, where the owner asks
    Resume over their answer and the request is still open."""
    with prepared(root, automatic=True, library_model="publication") as library:
        library.root.record_human_decision(
            accept(library.case(), "authors", "owner-answers-authors", 11)
        )
        regenerate(library, 20)
        assert request_resume(library.root, library.case_id(), "authors", 30)
        library.close()
    return root / "application.sqlite3"


def _stage(owner: OwnerStore, plan_id: str, state: str) -> None:
    """Move a planned write to `state` through the real writer, as the
    applier leaves it when the server stops."""
    if state == "planned":
        return
    if state == "connection":
        owner.repository.transition_field_effect(
            plan_id, "planned", "stale", owner.clock(), "connection"
        )
        return
    owner.repository.claim_field_effect(plan_id, "planned", "c" * 64, owner.clock())
    if state in {"applying", "reconciling"}:
        owner.repository.transition_field_effect(
            plan_id, "claimed", state, owner.clock()
        )
    elif state == "retryable":
        owner.repository.transition_field_effect(
            plan_id, "claimed", "retryable", owner.clock(), "not_sent"
        )
