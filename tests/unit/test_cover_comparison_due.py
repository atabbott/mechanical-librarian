"""When a current cover comparison is due to be compared again (#2289, #2292).

`_COVER_DUE_SQL` is read here over the columns it names alone, with the live
reviewer access revision at 7 unless a test moves it, so a failed comparison
can carry what preparation does not store today: a failure with no access
revision while a cover reviewer is ready.
"""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence.cover_considerations import (
    SQLiteCoverConsiderationRepository,
)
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
        "CREATE TABLE cover_consideration_events(consideration_id TEXT,kind TEXT,"
        "decision_id TEXT)"
    )
    connection.execute("CREATE TABLE automatic_cover_selections(decision_id TEXT)")
    connection.execute(
        "CREATE TABLE reviewer_access(singleton INTEGER,revision INTEGER)"
    )
    connection.execute("INSERT INTO reviewer_access VALUES(1,7)")
    return connection


def _fail(
    connection: sqlite3.Connection,
    at: int,
    revision: int | None,
    model: str = "synthetic/reviewer",
    attempt: str | None = None,
) -> str:
    """Record a failed comparison by `model` superseding the latest one,
    from reviewer ``attempt`` (none: its own)."""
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
                    "reviewer_attempt_id": attempt,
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


def test_a_failure_recorded_after_the_readiness_read_is_not_due_at_once() -> None:
    """S4 (#2292): a reviewer save to revision 8 and a failed Try again at it,
    both landing after preparation read the reviewer ready at 7, leave the
    failure due only by the readiness the save itself queues: the statement
    reads the live revision, so it is not due at once under the stale 7.

    Negative control: with the live revision left unread (main before
    #2292), the failure at 8 reads as another recorded revision and is due
    at once."""
    connection = _store()
    connection.execute("UPDATE reviewer_access SET revision=8")
    latest = _fail(connection, 1_000, 8)
    assert not _due(connection, latest, 1_000)
    assert not _due(connection, latest, 1_000 + _HOUR)


def test_a_copied_failure_neither_counts_nor_restarts_the_wait() -> None:
    """S2 (#2292): a failure at 1,000 copied at 1,300 by a Book matching
    change carries its attempt, so the pace counts one attempt from the
    original failure: due an hour after it, not two hours after the copy.
    A failure of its own after the copy counts as the second attempt.

    Negative control: counting every failed comparison from the latest
    (main before #2292), the copy is not due until 1,300 + 7,200."""
    connection = _store()
    attempt = "cover_reviewer_attempt_" + "1" * 64
    _fail(connection, 1_000, 7, attempt=attempt)
    copy = _fail(connection, 1_300, 7, attempt=attempt)
    assert not _due(connection, copy, 1_000 + _HOUR - 1)
    assert _due(connection, copy, 1_000 + _HOUR)
    second = _fail(
        connection, 1_000 + _HOUR, 7, attempt="cover_reviewer_attempt_" + "2" * 64
    )
    assert not _due(connection, second, 1_000 + 3 * _HOUR - 1)
    assert _due(connection, second, 1_000 + 3 * _HOUR)


@pytest.mark.parametrize(
    ("kind", "automatic", "decided"),
    [
        ("no_action", False, True),
        ("kept_incumbent", False, True),
        ("selected", False, True),
        ("selected", True, False),
    ],
    ids=["left", "kept", "owner_choice", "automatic_fill"],
)
def test_only_an_owner_decision_stops_a_failed_answer_being_asked_again(
    kind: str, automatic: bool, decided: bool
) -> None:
    """A keep, a leave or the owner's choice is never asked again for its
    failed answer; an automatic fill, which a later answer may replace, is
    asked again by its pace. Preparation and the cover store agree.

    Negative control: counting every `selected` event as decided, the
    automatic fill is never due."""
    connection = _store()
    latest = _fail(connection, 1_000, None)
    connection.execute(
        "INSERT INTO cover_consideration_events VALUES(?,?,?)",
        (latest, kind, "synthetic-decision"),
    )
    if automatic:
        connection.execute(
            "INSERT INTO automatic_cover_selections VALUES(?)",
            ("synthetic-decision",),
        )
    assert _due(connection, latest, 1_000 + _HOUR) is not decided
    # The store's own query, read without its admission.
    query: Any = SQLiteCoverConsiderationRepository.cover_consideration_decided
    store = SimpleNamespace(_connection=connection)
    assert query.__wrapped__(store, latest) is decided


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
