"""What evaluating the waiting decisions reads, against the stamp that says
whether any of it moved (#2653)."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence.field_effect_activity import (
    _WAITING_STAMP_APPENDED,
    _WAITING_STAMP_ROWS,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)


def evaluated(
    application: ContinuousGuardedApplication, monkeypatch: pytest.MonkeyPatch
) -> list[str]:
    """The decisions the writer evaluates from here on, in order."""
    taken: list[str] = []
    schedule = application._schedule_decision

    def counted(decision: Any, *rest: Any) -> bool:
        taken.append(decision.decision_id)
        return schedule(decision, *rest)

    monkeypatch.setattr(application, "_schedule_decision", counted)
    return taken


def assert_stamp_lists_what_evaluation_reads(
    repository: SQLiteMetadataReportRepository,
    application: ContinuousGuardedApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Walk the one waiting decision, no write permission being given: each
    table it reads is in the stamp, down to the columns where the stamp takes
    only some, and it reads no clock.

    Three things it reads are not hashed. The permissions decide whether there
    is a stamp at all. The no-change records are counted. An effect's document
    is left out: `_WAITING_STAMP_ROWS` says why."""
    connection = repository._connection
    tables = {
        name
        for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    read: set[tuple[str, str]] = set()

    def note(action: int, table: str | None, column: str | None, *_: Any) -> int:
        if action == sqlite3.SQLITE_READ and table and table in tables:
            read.add((table, str(column)))
        return sqlite3.SQLITE_OK

    def refused() -> float:
        raise AssertionError("an evaluation read the clock")

    with monkeypatch.context() as patch:
        taken = evaluated(application, patch)
        # What settles the owner's answers runs on every idle pass, walk or
        # not, and the stamp's own reads are what is checked.
        patch.setattr(application, "_settle_owner_answers", lambda: None)
        patch.setattr(repository, "field_effect_waiting_stamp", lambda: None)
        patch.setattr(time, "time", refused)
        patch.setattr(time, "time_ns", refused)
        application.wake()
        connection.set_authorizer(note)
        try:
            while application._schedule_next(set()):
                pass
        finally:
            connection.set_authorizer(None)
    assert len(taken) == 1
    assert application._last_failure is None
    assert {table for table, _ in read} <= {
        *_WAITING_STAMP_APPENDED,
        *_WAITING_STAMP_ROWS,
        "field_effect_consents",
        "field_effect_no_changes",
    }
    unhashed = {
        (table, column)
        for table, column in read
        if _WAITING_STAMP_ROWS.get(table, "*") != "*"
        and column not in _WAITING_STAMP_ROWS[table].split(",")
    }
    assert unhashed <= {("field_effects", "document")}
