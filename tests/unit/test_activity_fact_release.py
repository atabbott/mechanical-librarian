"""A step ends its application read before it writes the fact file (#2518).

Every store keeps a rollback journal, so a read left open while the fact
file commits would hold off every writer of the application database for as
long as that commit's own fsyncs take.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import activity_facts
from mechanical_librarian.adapters.persistence.activity_facts import ActivityFactStore
from mechanical_librarian.adapters.persistence.field_effect_activity import (
    FieldEffectError,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from tests.unit.test_activity_fact_restart import (
    _assert_served_exactly,
    _generation,
)
from tests.unit.test_activity_fact_witness import (  # noqa: F401
    _facts_path,
    _Ledger,
    _record_decision,
    ledger,
)


def _writes(
    monkeypatch: pytest.MonkeyPatch,
    store: ActivityFactStore,
    reader: SQLiteMetadataReportRepository,
    path: Path,
    during: Callable[[], None] = lambda: None,
) -> list[tuple[bool, bool]]:
    """For every write of ``store``'s file from now on: whether the reader's
    read was still open, and whether another connection could then take the
    application database's exclusive lock. ``during`` runs inside each."""
    connection = reader._field_effect_activity._connection
    seen: list[tuple[bool, bool]] = []
    held = store._held

    def probed(*, writing: bool = False) -> Any:
        if writing:
            other = sqlite3.connect(path, timeout=0, isolation_level=None)
            try:
                other.execute("BEGIN EXCLUSIVE")
                other.execute("ROLLBACK")
                exclusive = True
            except sqlite3.OperationalError:
                exclusive = False
            finally:
                other.close()
            seen.append((connection.in_transaction, exclusive))
            during()
        return held(writing=writing)

    monkeypatch.setattr(store, "_held", probed)
    return seen


def test_every_step_of_a_first_build_ends_its_read_before_writing(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each share of the start-up check, its grouping and its projection
    write the file with the reader's read ended and the database free, and
    the file then holds exactly what a full witness does."""
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 2)
    monkeypatch.setattr(activity_facts, "_PROJECT_CANDIDATES", 2)
    reader, store = _generation(ledger.root, ledger.path, _facts_path(ledger.path))
    seen = _writes(monkeypatch, store, reader, ledger.path)
    try:
        reader.initialize_activity_facts()
        assert len(seen) > 10
        assert set(seen) == {(False, True)}
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
    finally:
        reader.close()
        store.close()


def test_a_refresh_after_a_commit_ends_its_read_before_writing(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A checked reader's refresh after an owner's choice writes the file
    with its read ended, as the projector's steps do."""
    reader, store = _generation(ledger.root, ledger.path, _facts_path(ledger.path))
    try:
        reader.initialize_activity_facts()
        seen = _writes(monkeypatch, store, reader, ledger.path)
        _record_decision(ledger.root, 701)
        reader._field_effect_activity._activity_fact_step()
        assert seen and set(seen) == {(False, True)}
        reader.initialize_activity_facts()
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
    finally:
        reader.close()
        store.close()


def test_a_commit_landing_after_the_read_ends_is_found_by_the_next_step(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A writer that commits while a step writes what an older snapshot
    showed is witnessed by a later step, so nothing it wrote is lost."""
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 4)
    reader, store = _generation(ledger.root, ledger.path, _facts_path(ledger.path))
    commits = iter(range(801, 804))

    def commit() -> None:
        index = next(commits, None)
        if index is not None:
            _record_decision(ledger.root, index)

    seen = _writes(monkeypatch, store, reader, ledger.path, commit)
    try:
        reader.initialize_activity_facts()
        assert next(commits, None) is None
        assert seen and all(exclusive for _, exclusive in seen)
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
    finally:
        reader.close()
        store.close()


def test_a_commit_in_a_checked_refresh_window_is_found_by_the_next_step(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A checked reader's refresh publishes what its snapshot showed while an
    owner's choice commits; the next step witnesses that choice."""
    reader, store = _generation(ledger.root, ledger.path, _facts_path(ledger.path))
    commits = iter((902,))

    def commit() -> None:
        index = next(commits, None)
        if index is not None:
            _record_decision(ledger.root, index)

    try:
        reader.initialize_activity_facts()
        seen = _writes(monkeypatch, store, reader, ledger.path, commit)
        _record_decision(ledger.root, 901)
        reader._field_effect_activity._activity_fact_step()
        assert next(commits, None) is None
        assert seen and seen[0] == (False, True)
        reader.initialize_activity_facts()
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
    finally:
        reader.close()
        store.close()


def test_a_step_inside_an_enclosing_read_keeps_that_read(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step nested in another scope's read cannot end it, so it writes the
    file with that read still open, as before."""
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 2)
    reader, store = _generation(ledger.root, ledger.path, _facts_path(ledger.path))
    seen = _writes(monkeypatch, store, reader, ledger.path)
    activity = reader._field_effect_activity
    try:
        outer = activity._transaction("outer_read", deferred=True)
        outer.begin()
        try:
            activity._connection.execute("SELECT 1 FROM sqlite_schema").fetchone()
            while not seen:
                activity._activity_fact_step()
            assert activity._connection.in_transaction
        finally:
            outer.rollback()
        assert seen and set(seen) == {(True, False)}
    finally:
        reader.close()
        store.close()


def test_bytes_changed_during_a_released_step_still_refuse(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The database file's identity is compared before the read ends, and a
    change found there refuses the step as it did after the read."""
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 2)
    reader, store = _generation(ledger.root, ledger.path, _facts_path(ledger.path))
    activity = reader._field_effect_activity
    identity = activity._activity_database_identity
    calls = 0
    # The file writes already made, and whether the read was open, at each
    # comparison of the bytes.
    compared: list[tuple[int, bool]] = []

    def changed() -> Any:
        nonlocal calls
        calls += 1
        compared.append((len(seen), activity._connection.in_transaction))
        value = identity()
        return value if calls == 1 else (*value[:-1], object())

    try:
        activity._activity_fact_step()
        seen = _writes(monkeypatch, store, reader, ledger.path)
        monkeypatch.setattr(activity, "_activity_database_identity", changed)
        with pytest.raises(FieldEffectError) as raised:
            activity._activity_fact_step()
        assert raised.value.code == "persistence"
        # Compared once at the start and once just before the first write,
        # with the read still open; the write then found it ended.
        assert compared == [(0, True), (0, True)]
        assert seen == [(False, True)]
        assert not activity._connection.in_transaction
    finally:
        reader.close()
        store.close()
