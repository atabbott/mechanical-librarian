"""The reviewer's monthly spending limit (ADR-0120, #2278).

Two synthetic works go through the real composed preparation, as in
`test_reviewer_daily_limits`, with every question priced: its worst case is
$0.45 and its answer reports $0.45 ($0.05 for a taste verdict), under a $1
limit. The first read is one nobody confirmed, so it asks nothing and holds
each question for its end (decision 13); their estimate fits, so the wake
after it releases them without a press, and the next read asks until the
limit: one cover and one description question fit beside the taste judge's
two verdicts, and the rest are left out unsent. Nothing more is asked that
month at the same limit; after the month ends, or once the limit is raised,
each question left out is asked once more, and no more (validation 8).

One clock: preparation, reviewer access, the cover comparisons and the
description attempts all read `time.time`, which the test moves.
"""

from __future__ import annotations

import calendar
import json
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.reviewer_access import (
    OpenRouterFactory,
    QuestionCharge,
    ReviewerAccessOperations,
)
from tests.support.question_charges import charged
from tests.support.reviewer_answer_volume import _Reviewer, _Volume, prepared_volume

_DAY = 86_400
_LIMITED = ("cover_observation", "description_rewrite")
# Each question's worst case and its reported cost: two fit in $1, with the
# taste judge's two cheaper verdicts beside them.
_QUESTION = 450_000_000
_JUDGEMENT = 50_000_000


class _Priced(_Reviewer):
    """The volume's reviewer, each question opened at its worst case and
    answered at a reported cost."""

    def _asked[Answer](
        self,
        task: str,
        charge: QuestionCharge,
        sent: Callable[[], object] | None,
        answer: Callable[[], Answer],
    ) -> Answer:
        def ask() -> Answer:
            if sent is not None:
                sent()
            self.counts[task] += 1
            return answer()

        price = _JUDGEMENT if task == "cover_taste_judge" else _QUESTION
        return charged(charge, ask, worst_case=price, cost=price)


class _Limited(_Volume):
    def access(
        self, repository: SQLiteMetadataReportRepository
    ) -> ReviewerAccessOperations:
        return ReviewerAccessOperations(
            repository.reviewer_access_store(),
            openrouter_factory=cast(
                "OpenRouterFactory",
                lambda _key, model: _Priced(model, self.counts),
            ),
            clock=lambda: self.now,
        )


@pytest.fixture
def volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Limited:
    value = prepared_volume(tmp_path, monkeypatch, _Limited)
    # 2024-10-04: the month ends on 1 November.
    value.now = 20_000 * _DAY + 1_000
    monkeypatch.setattr(time, "time", lambda: float(value.now))
    return value


_NEXT_MONTH = calendar.timegm((2024, 11, 1, 0, 0, 0, 0, 0, 0))


def _operations(
    volume: _Limited, act: Callable[[ReviewerAccessOperations], Any]
) -> Any:
    repository = open_repository(volume.database, cross_thread=True)
    try:
        return act(volume.access(repository))
    finally:
        repository.close()


def _read(volume: _Limited) -> dict[str, int]:
    """One read of both works and the background lane; what it asked of the
    covers and descriptions."""
    with volume.composed(kept=True):
        pass
    taken = volume.taken()
    return {task: taken[task] for task in _LIMITED}


def _query(volume: _Limited, sql: str) -> list[tuple[object, ...]]:
    with sqlite3.connect(volume.database) as connection:
        return connection.execute(sql).fetchall()


def _settled(volume: _Limited) -> list[tuple[object, ...]]:
    return _query(
        volume,
        "SELECT item_id,stage,state FROM review_preparation_work ORDER BY item_id",
    )


def _left_out(volume: _Limited) -> list[tuple[object, ...]]:
    """Each work's cover and description failure codes, by work."""
    return _query(
        volume,
        "SELECT w.item_id,json_extract(c.document,'$.reviewer_failure.code'),"
        "a.failure FROM review_preparation_work w "
        "JOIN current_cover_considerations p ON p.review_case_id=w.review_case_id "
        "JOIN cover_considerations c ON c.consideration_id=p.consideration_id "
        "JOIN current_description_advice d ON d.review_case_id=w.review_case_id "
        "JOIN description_advice_attempts a ON a.attempt_id=d.attempt_id "
        "ORDER BY w.item_id",
    )


def _reach_the_limit(volume: _Limited) -> int:
    """Set a $1 limit and read twice: the first read holds every question,
    the second asks what fits, two, and leaves the other two out at the
    limit, and both books finish; the time the limit was reached."""
    view = _operations(volume, lambda access: access.set_monthly_limit(1, 0))
    assert (view.limit, view.used, view.reached, view.waiting) == (1, 0, None, None)
    assert sum(_read(volume).values()) == 0
    held = [code for row in _left_out(volume) for code in row[1:]]
    assert held == ["spending_held"] * 4
    assert sum(_read(volume).values()) == 2
    assert _settled(volume) == [
        ("item-1", "complete", "complete"),
        ("item-2", "complete", "complete"),
    ]
    left = [code for row in _left_out(volume) for code in row[1:]]
    assert sorted(left, key=str) == [None, None, "spending_limit", "spending_limit"]
    # The release asked the descriptions again with a scan of their own,
    # which reads them once more and asks nothing.
    assert _read(volume) == {"cover_observation": 0, "description_rewrite": 0}
    view = _operations(volume, lambda access: access.spending())
    # The judge's two verdicts, asked under the first release, fill the rest.
    assert (view.used, view.left) == (2 * _QUESTION + 2 * _JUDGEMENT, 0)
    assert view.reached is not None
    assert (view.reached.left_out, view.reached.resumes_at) == (2, _NEXT_MONTH)
    # The read has ended, so no read figure is shown; what was left out at
    # the limit waits for a new month or a higher limit, not the press.
    assert (view.read, view.waiting) == (None, None)
    reached_at = view.reached.at
    assert reached_at is not None
    # Nothing more is asked that month at the same limit, days later too.
    volume.now += 5 * _DAY
    assert _read(volume) == {"cover_observation": 0, "description_rewrite": 0}
    return int(reached_at)


def test_a_new_month_asks_each_question_left_out_at_the_limit_once(
    volume: _Limited, capfd: pytest.CaptureFixture[str]
) -> None:
    _reach_the_limit(volume)
    # No event names an amount, the limit or a question's digest (decision 21).
    for line in capfd.readouterr().err.splitlines():
        assert not any(
            word in line
            for word in (
                "450000000",
                "50000000",
                "1000000000",
                "limit_dollars",
                "worst",
            )
        ), line
        assert not any(
            word in key
            for key in json.loads(line)
            for word in ("cost", "amount", "spend")
        ), line
    # The first wake of the month releases them, after that read's work, so
    # they go out at the next; once, and no more.
    volume.now = _NEXT_MONTH + 10
    asked = [sum(_read(volume).values()) for _again in range(3)]
    assert (sum(asked), asked[-1]) == (2, 0)
    assert [row[1:] for row in _left_out(volume)] == [(None, None), (None, None)]
    view = _operations(volume, lambda access: access.spending())
    assert (view.month, view.reached) == ("2024-11", None)
    assert 2 * _QUESTION <= view.used <= 1_000_000_000


def test_a_raised_limit_asks_each_question_left_out_once_and_a_lower_none(
    volume: _Limited,
) -> None:
    _reach_the_limit(volume)
    # The same limit again asks nothing (a lowered one: the store test
    # `test_only_a_new_month_a_raised_or_a_removed_limit_releases_questions`).
    view = _operations(volume, lambda access: access.spending())
    _operations(volume, lambda access: access.set_monthly_limit(1, view.revision))
    assert _read(volume) == {"cover_observation": 0, "description_rewrite": 0}
    view = _operations(volume, lambda access: access.spending())
    view = _operations(
        volume, lambda access: access.set_monthly_limit(2, view.revision)
    )
    assert view.reached is None
    assert sum(_read(volume).values()) == 2
    assert [row[1:] for row in _left_out(volume)] == [(None, None), (None, None)]
    assert _read(volume) == {"cover_observation": 0, "description_rewrite": 0}
    used = _operations(volume, lambda access: access.spending()).used
    assert 4 * _QUESTION + 2 * _JUDGEMENT <= used <= 2_000_000_000


def test_without_a_limit_every_question_is_sent(volume: _Limited) -> None:
    """Negative control: with no limit all four questions go out."""
    assert _read(volume) == {"cover_observation": 2, "description_rewrite": 2}
    assert [row[1:] for row in _left_out(volume)] == [(None, None), (None, None)]
