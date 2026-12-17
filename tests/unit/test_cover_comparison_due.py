"""When a current cover comparison is due to be compared again (#2289).

`_COVER_DUE_SQL` is read here over the columns it names alone, so a failed
comparison can carry what preparation does not store today: a failure with
no access revision while a cover reviewer is ready.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from mechanical_librarian.adapters.persistence.review_preparation import (
    _COVER_DUE_SQL,
)

_REPLAY = "cover_replay_" + "a" * 64
_HOUR = 3600


def _store() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE cover_considerations(consideration_id TEXT PRIMARY KEY,"
        "supersedes_id TEXT,occurred_at INTEGER,document TEXT)"
    )
    connection.execute(
        "CREATE TABLE cover_consideration_events(consideration_id TEXT,kind TEXT)"
    )
    return connection


def _fail(
    connection: sqlite3.Connection,
    at: int,
    revision: int | None,
    model: str = "synthetic/reviewer",
) -> str:
    """Record a failed comparison by `model` superseding the latest one."""
    (count,) = connection.execute(
        "SELECT count(*) FROM cover_considerations"
    ).fetchone()
    consideration_id = f"comparison-{count}"
    connection.execute(
        "INSERT INTO cover_considerations VALUES(?,?,?,?)",
        (
            consideration_id,
            None if count == 0 else f"comparison-{count - 1}",
            at,
            json.dumps(
                {
                    "replay_reference": _REPLAY,
                    "reviewer_access_revision": revision,
                    "reviewer_engine": "openrouter",
                    "reviewer_model": model,
                    "reviewer_failure": {"attempts": [], "code": "unavailable"},
                }
            ),
        ),
    )
    return consideration_id


def _due(connection: sqlite3.Connection, consideration_id: str, now: int) -> bool:
    (due,) = connection.execute(
        "SELECT " + _COVER_DUE_SQL + " FROM cover_considerations consideration "
        "WHERE consideration_id=:id",
        {"id": consideration_id, "replay": _REPLAY, "ready": 7, "now": now},
    ).fetchone()
    return bool(due)


@pytest.mark.parametrize("revision", [None, 7])
def test_a_failure_at_the_ready_revision_or_none_waits_for_its_pace(
    revision: int | None,
) -> None:
    """A failed answer that recorded no access revision, or the ready one, is
    not due at any discovery before its pace, is due 1, 2, 4, 8 and 16 hours
    after each failure in a row, and never after the sixth.

    Negative control: with the revision half reading `IS NOT :ready`, the
    failure with no revision is due at every discovery."""
    connection = _store()
    at = 1_000
    latest = _fail(connection, at, revision)
    for hours in (1, 2, 4, 8, 16):
        for poll in range(0, hours * _HOUR, 900):
            assert not _due(connection, latest, at + poll), (hours, poll)
        assert _due(connection, latest, at + hours * _HOUR)
        at += hours * _HOUR
        latest = _fail(connection, at, revision)
    assert not _due(connection, latest, at + 10_000 * _HOUR)


def test_a_failure_at_another_recorded_revision_is_due_at_once() -> None:
    connection = _store()
    latest = _fail(connection, 1_000, 6)
    assert _due(connection, latest, 1_000)


def test_a_failure_the_owner_decided_on_is_never_due() -> None:
    connection = _store()
    latest = _fail(connection, 1_000, None)
    connection.execute(
        "INSERT INTO cover_consideration_events VALUES(?,?)", (latest, "no_action")
    )
    assert not _due(connection, latest, 1_000 + 10_000 * _HOUR)


def test_a_new_reviewer_starts_its_own_count_of_failures() -> None:
    """Six failures in a row under one model leave a new model's failures
    their own pace: they count from its first failure, not the old model's.

    Negative control: walking the chain across models, the new model's
    first failure is already past the sixth and is never due by its pace."""
    connection = _store()
    at = 1_000
    for _failure in range(6):
        _fail(connection, at, 7)
        at += 20 * _HOUR
    latest = _fail(connection, at, 7, "synthetic/other-reviewer")
    for hours in (1, 2, 4, 8, 16):
        assert not _due(connection, latest, at + hours * _HOUR - 900), hours
        assert _due(connection, latest, at + hours * _HOUR), hours
        at += hours * _HOUR
        latest = _fail(connection, at, 7, "synthetic/other-reviewer")
    assert not _due(connection, latest, at + 10_000 * _HOUR)
