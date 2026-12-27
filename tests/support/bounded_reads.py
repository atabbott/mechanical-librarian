"""Read the review tables under a step limit and a time limit."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from typing import TypeVar

from mechanical_librarian.adapters.persistence.review_sql import (
    _CURRENT_REVIEW_CASE_COUNT_SQL,
    _LATEST_PREPARATION_WORK_SQL,
    _SHADOW_OUTCOME_HISTORY_SQL,
)
from tests.support.representative_library import _WORKS

_READ_VM_STEP_BUDGET = 4_000_000


_READ_WALL_BUDGET_SECONDS = 1.0


_Result = TypeVar("_Result")


def _representative_owner_action_count(works: int) -> int:
    return len(range(0, works, 2))


def _call_with_step_limit(
    connection: sqlite3.Connection,
    maximum: int,
    call: Callable[[], _Result],
) -> tuple[_Result, int, float]:
    calls = 0

    def progress() -> int:
        nonlocal calls
        calls += 1
        return int(calls * 1_000 > maximum)

    connection.set_progress_handler(progress, 1_000)
    started = time.perf_counter()
    try:
        result = call()
    finally:
        elapsed = time.perf_counter() - started
        connection.set_progress_handler(None, 0)
    return result, calls * 1_000, elapsed


def _count_with_step_limit(
    connection: sqlite3.Connection, maximum: int
) -> tuple[tuple[int, int], int, float]:
    row, steps, elapsed = _call_with_step_limit(
        connection,
        maximum,
        lambda: connection.execute(
            _CURRENT_REVIEW_CASE_COUNT_SQL,
            (None, None, None, "", "", "", "", "", "[]", ""),
        ).fetchone(),
    )
    assert row is not None
    return (int(row[0]), int(row[1])), steps, elapsed


def _read_each_preparation_lineage(
    connection: sqlite3.Connection,
) -> None:
    for index in range(_WORKS):
        connection.execute(
            _LATEST_PREPARATION_WORK_SQL,
            ("primary", "books", f"item-{index:04d}"),
        ).fetchone()


def _read_each_shadow_history(connection: sqlite3.Connection) -> None:
    case_ids = tuple(
        str(row[0])
        for row in connection.execute(
            "SELECT review_case_id FROM shadow_decision_outcomes"
        )
    )
    for _ in range(2):
        for case_id in case_ids:
            connection.execute(
                _SHADOW_OUTCOME_HISTORY_SQL,
                (case_id, 100),
            ).fetchall()
