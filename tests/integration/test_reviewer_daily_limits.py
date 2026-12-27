"""The daily limits on cover comparisons and description rewrites (#2773).

Two synthetic works go through the real composed preparation, as in
`test_reviewer_answer_reuse`, with each limit at one request a day. The first
work's questions are sent; the second's are refused unsent, and both books
finish without that advice. Nothing more is asked that day; after the next
UTC midnight each question left out is asked once more, and no more.

One clock: preparation, reviewer access, the cover comparisons and the
description attempts all read `time.time`, which the test moves (DP1).
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import (
    open_repository,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from tests.support.reviewer_answer_volume import _Volume, prepared_volume

_DAY = 86_400
_LIMITED = ("cover_observation", "description_rewrite")


@pytest.fixture
def volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Volume:
    value = prepared_volume(tmp_path, monkeypatch, _Volume)
    value.cover_daily_requests = value.description_daily_requests = 1
    value.now = 20_000 * _DAY + 1_000
    monkeypatch.setattr(time, "time", lambda: float(value.now))
    return value


def _read(volume: _Volume) -> dict[str, int]:
    """One read of both works and the background lane; what it asked of the
    two limited tasks."""
    with volume.composed(kept=True):
        pass
    taken = volume.taken()
    return {task: taken[task] for task in _LIMITED}


def _query(volume: _Volume, sql: str) -> list[tuple[object, ...]]:
    with sqlite3.connect(volume.database) as connection:
        return connection.execute(sql).fetchall()


def _limited(volume: _Volume) -> list[tuple[object, ...]]:
    """The two limited tasks' days; the taste judge keeps its own ceiling."""
    return [row for row in volume.daily(limits=True) if row[0] in _LIMITED]


def _settled(volume: _Volume) -> list[tuple[object, ...]]:
    return _query(
        volume,
        "SELECT item_id,stage,state FROM review_preparation_work ORDER BY item_id",
    )


def _covers(volume: _Volume) -> list[tuple[object, ...]]:
    """Each current comparison's status and failure code, by work."""
    return _query(
        volume,
        "SELECT w.item_id,json_extract(c.document,'$.reviewer_status'),"
        "json_extract(c.document,'$.reviewer_failure.code') "
        "FROM review_preparation_work w "
        "JOIN current_cover_considerations p ON p.review_case_id=w.review_case_id "
        "JOIN cover_considerations c ON c.consideration_id=p.consideration_id "
        "ORDER BY w.item_id",
    )


def _descriptions(volume: _Volume) -> list[tuple[object, ...]]:
    return _query(
        volume,
        "SELECT w.item_id,a.state,a.failure FROM review_preparation_work w "
        "JOIN current_description_advice p ON p.review_case_id=w.review_case_id "
        "JOIN description_advice_attempts a ON a.attempt_id=p.attempt_id "
        "ORDER BY w.item_id",
    )


def test_a_day_at_its_limits_finishes_its_books_and_asks_what_it_left_once_after_midnight(
    volume: _Volume,
) -> None:
    day = volume.now // _DAY
    reached = volume.now
    # Criteria 1-3: one question of each task is sent, the other refused
    # unsent, and both books finish.
    assert _read(volume) == {"cover_observation": 1, "description_rewrite": 1}
    assert _settled(volume) == [
        ("item-1", "complete", "complete"),
        ("item-2", "complete", "complete"),
    ]
    assert _covers(volume) == [
        ("item-1", "completed", None),
        ("item-2", "unavailable", "daily_limit"),
    ]
    assert _descriptions(volume) == [
        ("item-1", "succeeded", None),
        ("item-2", "failed", "daily_limit"),
    ]
    assert _limited(volume) == [
        ("cover_observation", day, 1, reached, None),
        ("description_rewrite", day, 1, reached, None),
    ]
    # Criterion 6: the owner is told, with when questions resume.
    repository = open_repository(volume.database, cross_thread=True)
    try:
        assert volume.access(repository).daily_limits() == tuple(
            {
                "task": task,
                "limit": 1,
                "reached_at": reached,
                "resumes_at": (day + 1) * _DAY,
            }
            for task in _LIMITED
        )
    finally:
        repository.close()
    # Nothing more is asked while the limits hold, hours later too.
    volume.now += 6 * 3_600
    assert _read(volume) == {"cover_observation": 0, "description_rewrite": 0}
    # Criterion 4: after midnight each question left out is asked at the
    # book's next read. The background lane also asks for the description of
    # a book nothing reads again.
    volume.now = (day + 1) * _DAY + 10
    assert _read(volume) == {"cover_observation": 1, "description_rewrite": 1}
    assert _covers(volume)[1] == ("item-2", "completed", None)
    assert _descriptions(volume)[1] == ("item-2", "succeeded", None)
    # Once, and no more: nothing is left to ask, and the passed day is
    # marked resumed.
    assert _read(volume) == {"cover_observation": 0, "description_rewrite": 0}
    assert _limited(volume) == [
        ("cover_observation", day, 1, reached, None),
        ("cover_observation", day + 1, 1, None, None),
        ("description_rewrite", day, 1, reached, (day + 1) * _DAY + 10),
        ("description_rewrite", day + 1, 1, None, None),
    ]
    assert _settled(volume) == [
        ("item-1", "complete", "complete"),
        ("item-2", "complete", "complete"),
    ]


def test_a_description_left_out_is_asked_though_its_book_changes_after_midnight(
    volume: _Volume,
) -> None:
    """The resume asks for a passed day's descriptions once. A book whose
    file changes before that request is served gets a new case, which asks
    for itself, once, and not before midnight (#2798)."""
    _read(volume)
    day = volume.now // _DAY
    assert _descriptions(volume)[1] == ("item-2", "failed", "daily_limit")

    def change(identity: str) -> None:
        report = volume.reports["item-2"]
        volume.reports["item-2"] = MetadataReport.create(
            target=report.target,
            file=replace(report.file, identity=identity * 64),
            local_claims=report.local_claims,
            local_reasons=report.local_reasons,
            providers=report.providers,
            cover_sources=report.cover_sources,
        )

    attempts = "SELECT count(*) FROM description_advice_attempts"
    assert _query(volume, attempts) == [(2,)]
    change("d")
    assert _read(volume)["description_rewrite"] == 0
    assert _descriptions(volume)[1] == ("item-2", "failed", "daily_limit")
    # The same day it is not even attempted again.
    assert _query(volume, attempts) == [(2,)]
    volume.now = (day + 1) * _DAY + 10
    repository = open_repository(volume.database, cross_thread=True)
    try:
        assert volume.access(repository).resume_after_daily_limits() is True
    finally:
        repository.close()
    change("e")
    asked = [_read(volume)["description_rewrite"] for _again in range(3)]
    assert sum(asked) == 1
    assert _descriptions(volume)[1] == ("item-2", "succeeded", None)


def test_without_a_limit_reached_every_question_is_sent(volume: _Volume) -> None:
    """Negative control: at the default limits both works are asked."""
    volume.cover_daily_requests = volume.description_daily_requests = 5_000
    assert _read(volume) == {"cover_observation": 2, "description_rewrite": 2}
    assert _covers(volume) == [
        ("item-1", "completed", None),
        ("item-2", "completed", None),
    ]
