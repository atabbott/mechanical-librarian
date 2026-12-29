"""Asking first under the reviewer's monthly limit (ADR-0120 decisions 13 to
15, #2278).

Two synthetic works, and a third added later, go through the real composed
preparation, each question priced: a cover or description question $0.45 at
worst and as reported, a taste verdict $0.05. A read nobody confirmed holds
every new question with `spending_held` while it reads; the background wake
after it counts them and weighs the group. Each test reads the reviewer's
own count of questions, so a question sent early or twice is seen.
"""

from __future__ import annotations

import calendar
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence.reviewer_access import (
    ReviewerAccessStore,
    ReviewerAccessStoreError,
)
from mechanical_librarian.application.reviewer_access import OpenedQuestion
from tests.support.reviewer_answer_volume import (
    _access,
    _limit,
    _report,
    _spend,
    _Volume,
    prepared_volume,
)

_DAY = 86_400
_QUESTION = 450_000_000
_JUDGEMENT = 50_000_000
_NEXT_MONTH = calendar.timegm((2024, 11, 1, 0, 0, 0, 0, 0, 0))


@pytest.fixture
def volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Volume:
    value = prepared_volume(tmp_path, monkeypatch, _Volume)
    value.prices = {
        "cover_observation": _QUESTION,
        "description_rewrite": _QUESTION,
        "cover_taste_judge": _JUDGEMENT,
    }
    # 2024-10-04: the month ends on 1 November.
    value.now = 20_000 * _DAY + 1_000
    monkeypatch.setattr(time, "time", lambda: float(value.now))
    return value


def _read(volume: _Volume, *, steps: int | None = None) -> dict[str, int]:
    """One read and, unless stopped after ``steps``, the background lane;
    the cover and description questions the reviewer was asked, by task.
    The taste judge's suggestions follow their own rule (decision 16)."""
    with volume.composed(kept=True, steps=steps):
        pass
    return {
        task: count
        for task, count in volume.taken().items()
        if count and task != "cover_taste_judge"
    }


def _codes(volume: _Volume) -> list[tuple[object, ...]]:
    """Each work's cover and description failure codes, by work."""
    with sqlite3.connect(volume.database) as connection:
        return connection.execute(
            "SELECT w.item_id,json_extract(c.document,'$.reviewer_failure.code'),"
            "a.failure FROM review_preparation_work w "
            "JOIN current_cover_considerations p "
            "ON p.review_case_id=w.review_case_id "
            "JOIN cover_considerations c ON c.consideration_id=p.consideration_id "
            "JOIN current_description_advice d ON d.review_case_id=w.review_case_id "
            "JOIN description_advice_attempts a ON a.attempt_id=d.attempt_id "
            "ORDER BY w.item_id"
        ).fetchall()


def _attempts(volume: _Volume) -> list[tuple[object, ...]]:
    """Every cover comparison and description attempt recorded so far."""
    with sqlite3.connect(volume.database) as connection:
        return connection.execute(
            "SELECT consideration_id FROM cover_considerations UNION ALL "
            "SELECT attempt_id FROM description_advice_attempts ORDER BY 1"
        ).fetchall()


_HELD = [("item-1", "spending_held", "spending_held")] + [
    ("item-2", "spending_held", "spending_held")
]
_ANSWERED = [("item-1", None, None), ("item-2", None, None)]


def test_an_upgrade_with_a_limit_asks_nothing_while_it_reads_and_waits_counted(
    volume: _Volume,
) -> None:
    """Validation 7 and decision 13: after an upgrade's regeneration, the
    read asks no question at all while it reads; at its end the waiting
    count is every new question, at least as many as are then sent. The
    dearest of them can cost more than the $0.10 left, so nothing goes out
    until the limit is raised, and then each once."""
    _limit(volume, 1)
    _spend(volume, 900_000_000)
    assert volume.regenerate()
    assert _read(volume) == {} and volume.reading == 0
    assert _codes(volume) == _HELD
    view = _access(volume, lambda access: access.spending())
    waiting = view.waiting
    assert waiting is not None
    assert (waiting.cover_observation, waiting.description_rewrite) == (2, 2)
    assert (waiting.fits, waiting.answer, waiting.at_limit) == (False, None, False)
    assert waiting.estimate is not None and waiting.estimate <= view.left
    # It churns at no later scan or wake.
    for _again in range(2):
        volume.now += 60
        assert _read(volume) == {}
    assert _codes(volume) == _HELD
    view = _limit(volume, 20)
    assert view.waiting is not None and view.waiting.fits
    sent = _read(volume)
    assert sent == {"cover_observation": 2, "description_rewrite": 2}
    assert sum(sent.values()) <= 4
    assert _codes(volume) == _ANSWERED
    assert _read(volume) == {}


def test_what_fits_goes_out_without_a_press_and_a_stop_mid_read_sends_nothing_early(
    volume: _Volume,
) -> None:
    """Decision 13: questions held by a read whose estimate fits go out by
    themselves, once. A process stopped in the middle of the read, and the
    one after it, ask nothing until the read has ended (validation 7)."""
    _limit(volume, 30)
    assert _read(volume, steps=3) == {} and volume.reading == 0
    # The next process finishes the read and its scan, requested again as
    # it starts, reads once more: neither asks anything, and the wake at the
    # read's end releases what fits.
    for _process in range(2):
        assert _read(volume) == {} and volume.reading == 0
        assert _codes(volume) == _HELD
    assert _read(volume) == {"cover_observation": 2, "description_rewrite": 2}
    assert _codes(volume) == _ANSWERED
    assert _read(volume) == {}
    view = _access(volume, lambda access: access.spending())
    assert (view.waiting, view.reached) == (None, None)


def test_without_new_questions_holds_them_until_the_press_which_asks_them_once(
    volume: _Volume,
) -> None:
    """Decision 12: the owner's 'without' at a click holds the questions
    although they fit, at every read; the press releases them all, once."""
    view = _limit(volume, 30)
    _access(volume, lambda access: access.answer_spending("without"))
    assert _read(volume) == {}
    assert _read(volume) == {}
    view = _access(volume, lambda access: access.spending())
    assert view.waiting is not None
    assert (view.waiting.answer, view.waiting.fits) == ("without", True)
    view = _access(volume, lambda access: access.ask_until_the_limit(view.revision))
    assert _read(volume) == {"cover_observation": 2, "description_rewrite": 2}
    assert _codes(volume) == _ANSWERED
    assert _read(volume) == {}


def test_a_question_refused_at_the_limit_is_not_released_at_each_scan_but_a_new_book_is(
    volume: _Volume, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Decision 15: a cover refused as larger than the whole limit after a
    release without a press is not asked again that way at each scan; a new
    book after it still goes out without a press, and a release that fails
    halfway is weighed again at the next wake (validation 6)."""
    assert volume.prices is not None
    volume.prices["cover_observation"] = 5_000_000_000
    _limit(volume, 1)
    assert _read(volume) == {}
    # Released: the descriptions fit, the covers are too large.
    assert _read(volume) == {"description_rewrite": 2}
    view = _access(volume, lambda access: access.spending())
    assert view.reached is not None and view.reached.too_large == 5_000_000_000
    # Not asked again that way, nor even weighed into a new attempt.
    attempts = _attempts(volume)
    for _again in range(3):
        volume.now += 600
        assert _read(volume) == {}
    assert _attempts(volume) == attempts
    # A changed book after it: its new description question is held, then
    # released by itself, once a release that failed is weighed again.
    _limit(volume, 2)
    assert _read(volume) == {} and _read(volume) == {}
    volume.reports["item-1"] = _report(
        "item-1", "A changed synthetic description.", (1, 2)
    )
    failures = [ReviewerAccessStoreError("reviewer access is unavailable")]
    settle = ReviewerAccessStore.settle_spending_group

    def outage(self: ReviewerAccessStore, *args: Any) -> tuple[object, ...] | None:
        if failures:
            raise failures.pop()
        return settle(self, *args)

    monkeypatch.setattr(ReviewerAccessStore, "settle_spending_group", outage)
    asked: dict[str, int] = {}
    for _again in range(4):
        for task, count in _read(volume).items():
            asked[task] = asked.get(task, 0) + count
    assert failures == []
    assert asked == {"description_rewrite": 1}
    assert [row[1] for row in _codes(volume)] == ["spending_limit"] * 2


def test_a_daily_limit_and_a_new_month_in_a_release_leave_no_question_out_for_good(
    volume: _Volume,
) -> None:
    """A question a daily limit leaves out during a release, and one the
    monthly limit leaves out as the month ends, each go out later, once:
    none is left out for good."""
    volume.cover_daily_requests = 1
    _limit(volume, 1)
    assert _read(volume) == {}
    assert _read(volume) == {"cover_observation": 1, "description_rewrite": 1}
    volume.now = _NEXT_MONTH + 10
    asked: dict[str, int] = {}
    for _again in range(6):
        volume.now += _DAY
        for task, count in _read(volume).items():
            asked[task] = asked.get(task, 0) + count
    assert asked == {"cover_observation": 1, "description_rewrite": 1}
    assert _codes(volume) == _ANSWERED


def test_with_no_limit_nothing_is_held_and_the_figures_are_shown(
    volume: _Volume,
) -> None:
    """Decision 18: with no limit every question goes out as the read goes,
    nothing waits, and the estimates are still given."""
    assert _read(volume) == {"cover_observation": 2, "description_rewrite": 2}
    assert volume.reading == 4
    view = _access(volume, lambda access: access.spending())
    assert (view.limit, view.waiting, view.reached) == (None, None, None)
    assert [row.task for row in view.estimates] == [
        "cover_observation",
        "description_rewrite",
    ]
    assert all(row.works == 2 and row.estimate for row in view.estimates)


def test_a_service_paused_in_a_release_leaves_no_question_out_for_good(
    volume: _Volume,
) -> None:
    """A service that runs out of credit while a release is asked pauses as
    it does without a limit; once it answers again, each question it left
    out goes out, once, under the limit's rule."""
    _limit(volume, 30)
    assert _read(volume) == {}
    volume.refusal[0] = "quota_exhausted"
    refused = _read(volume)
    assert sum(refused.values()) == 1
    volume.refusal[0] = None
    asked: dict[str, int] = {}
    for _again in range(8):
        volume.now += 2 * 3_600
        for task, count in _read(volume).items():
            asked[task] = asked.get(task, 0) + count
    assert _codes(volume) == _ANSWERED
    # The refused question once more, and each left out by the pause once.
    assert sum(asked.values()) == 4


def _idle(connection: sqlite3.Connection) -> None:
    """Preparation as it stands once a read has ended and a wake saw it."""
    connection.execute(
        "UPDATE review_preparation_work SET state='complete',"
        "stage='complete',outcome='case'"
    )
    connection.execute("UPDATE review_preparation_scans SET state='completed'")
    connection.execute("UPDATE reviewer_spending_state SET busy=0,asking=0")


def _unchanged_wake(
    database: Path, now: int, *, settled: bool = False
) -> tuple[int, list[str]]:
    """The second of two idle wakes in a fresh process: the virtual machine
    steps it took and the statements it ran. ``settled``: the limit is set
    again first, so the first wake settles the group."""
    from mechanical_librarian.application.reviewer_access import (
        ReviewerAccessOperations,
    )

    connection = sqlite3.connect(database, isolation_level=None)
    try:
        _idle(connection)
        operations = ReviewerAccessOperations(
            ReviewerAccessStore(connection),
            openrouter_factory=lambda *_args: None,  # type: ignore[arg-type]
            clock=lambda: now,
        )
        if settled:
            store = ReviewerAccessStore(connection)
            limit = store.spending_limit()
            store.set_spending_limit(limit.limit, limit.revision, now)
        operations.resume_after_spending()
        if settled:
            assert connection.execute(
                "SELECT evaluated_revision FROM reviewer_spending_state"
            ).fetchone() == (limit.revision + 1,)
        steps = [0]
        statements: list[str] = []

        def step() -> int:
            steps[0] += 1
            return 0

        connection.set_progress_handler(step, 1)
        connection.set_trace_callback(statements.append)
        assert operations.resume_after_spending() is False
        return steps[0], statements
    finally:
        connection.close()


def test_an_unchanged_idle_wake_takes_no_write_lock_and_costs_the_same_at_any_size(
    volume: _Volume, tmp_path: Path
) -> None:
    """S8, F1: once the group is weighed, the next idle wake neither takes the
    write lock nor reads more of a larger library: it costs the same at 12
    and at 102 works, with the group held by the owner's answer."""
    from tests.support.spending_library import grow

    _limit(volume, 1)
    assert _read(volume) == {}
    assert _codes(volume) == _HELD
    with closing(sqlite3.connect(volume.database, isolation_level=None)) as held:
        ReviewerAccessStore(held).answer_spending("without", volume.now)
    costs = []
    for copies in (5, 50):
        database = tmp_path / f"grown-{copies}.sqlite3"
        with (
            sqlite3.connect(volume.database) as source,
            sqlite3.connect(database) as copy,
        ):
            source.backup(copy)
        grow(database, copies)
        steps, statements = _unchanged_wake(database, volume.now)
        assert not [
            statement
            for statement in statements
            if statement.lstrip()
            .upper()
            .startswith(("BEGIN", "INSERT", "UPDATE", "DELETE", "REPLACE"))
        ]
        assert "max(rowid)" in statements[-1]
        costs.append(steps)
    assert costs[0] == costs[1]


def test_a_wake_after_a_settled_group_reads_only_its_state_and_marker(
    volume: _Volume,
) -> None:
    """R7: settling hands back what the group then rests on, so the wake
    after one that settled a repeated limit neither reads the group again
    nor releases it: the limit alone still releases nothing."""
    _limit(volume, 1)
    assert _read(volume) == {}
    _steps, statements = _unchanged_wake(volume.database, volume.now, settled=True)
    assert len(statements) == 2
    assert "max(rowid)" in statements[1]


def test_a_press_on_a_large_group_releases_in_bounded_steps(
    volume: _Volume, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F-obs1: the press releases every waiting description in a few
    statements whatever their number, and covers at most a batch at a time,
    each batch one comparison asked; the rest follow at the read's end, as
    the press still stands. Its statements are the same at 12 and 102 works."""
    from mechanical_librarian.adapters.persistence import review_preparation
    from tests.support.spending_library import grow

    monkeypatch.setattr(review_preparation, "SPENDING_COVER_BATCH", 8)
    _limit(volume, 1)
    assert _read(volume) == {}
    counts = []
    for copies in (5, 50):
        database = tmp_path / f"grown-{copies}.sqlite3"
        with (
            sqlite3.connect(volume.database) as source,
            sqlite3.connect(database) as copy,
        ):
            source.backup(copy)
        grow(database, copies)
        connection = sqlite3.connect(database, isolation_level=None)
        try:
            _idle(connection)
            store = ReviewerAccessStore(connection)
            statements: list[str] = []
            connection.set_trace_callback(statements.append)
            store.press_spending(store.spending_limit().revision, volume.now)
            connection.set_trace_callback(None)
            assert connection.execute(
                "SELECT count(*) FROM review_preparation_work WHERE state='queued'"
            ).fetchone() == (8,)
            assert connection.execute(
                "SELECT count(*) FROM description_preparation_pending"
            ).fetchone() == (2 * (copies + 1),)
            counts.append(len(statements))
        finally:
            connection.close()
    assert counts[0] == counts[1]


def _operations(connection: sqlite3.Connection, now: int) -> Any:
    from mechanical_librarian.application.reviewer_access import (
        ReviewerAccessOperations,
    )

    return ReviewerAccessOperations(
        ReviewerAccessStore(connection),
        openrouter_factory=lambda *_args: None,  # type: ignore[arg-type]
        clock=lambda: now,
    )


def _writes(statements: list[str]) -> list[str]:
    return [
        statement
        for statement in statements
        if statement.lstrip().upper().startswith(("BEGIN", "INSERT", "UPDATE"))
    ]


@pytest.mark.parametrize("released_by", ["a raised limit", "the press"])
def test_a_release_that_queues_nothing_is_not_repeated_at_each_wake(
    volume: _Volume, released_by: str
) -> None:
    """B1: with preparation paused, a release queues nothing and leaves its
    window open; the wake that closes that window does not weigh the
    unchanged group again, so it writes and releases once."""
    _limit(volume, 1)
    assert _read(volume) == {}
    with closing(sqlite3.connect(volume.database, isolation_level=None)) as connection:
        _idle(connection)
        connection.execute("UPDATE review_preparation_work SET refresh_requested=1")
        connection.execute("UPDATE review_preparation_owner_control SET paused=1")
        store = ReviewerAccessStore(connection)
        operations = _operations(connection, volume.now)
        assert store.spending_group(volume.now).members == (0, 2)
        limit = store.spending_limit()
        if released_by == "the press":
            operations.ask_until_the_limit(limit.revision)
        else:
            store.set_spending_limit(30, limit.revision, volume.now)
            assert operations.resume_after_spending() is True
        assert connection.execute(
            "SELECT asking FROM reviewer_spending_state"
        ).fetchone() == (1,)
        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        assert operations.resume_after_spending() is False
        closed = len(_writes(statements))
        statements.clear()
        assert [operations.resume_after_spending() for _ in range(3)] == [False] * 3
        assert closed <= 2
        assert _writes(statements) == []


def test_a_settle_that_fails_is_weighed_again_at_the_next_wake(
    volume: _Volume, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B2: a settle that raises leaves the group unweighed, so the next idle
    wake weighs it again and releases what now fits."""
    _limit(volume, 1)
    _spend(volume, 900_000_000)
    assert _read(volume) == {}
    with closing(sqlite3.connect(volume.database, isolation_level=None)) as connection:
        _idle(connection)
        store = ReviewerAccessStore(connection)
        operations = _operations(connection, volume.now)
        assert operations.resume_after_spending() is False
        failures = [ReviewerAccessStoreError("reviewer access is unavailable")]
        settle = ReviewerAccessStore.settle_spending_group

        def outage(self: ReviewerAccessStore, *args: Any) -> object:
            if failures:
                raise failures.pop()
            return settle(self, *args)

        monkeypatch.setattr(ReviewerAccessStore, "settle_spending_group", outage)
        limit = store.spending_limit()
        store.set_spending_limit(30, limit.revision, volume.now)
        with pytest.raises(ReviewerAccessStoreError):
            operations.resume_after_spending()
        assert operations.resume_after_spending() is True
        assert connection.execute(
            "SELECT count(*) FROM review_preparation_work WHERE state='queued'"
        ).fetchone() != (0,)


def test_a_new_reviewer_document_moves_the_marker_so_new_prices_are_weighed(
    volume: _Volume,
) -> None:
    """P: the estimate rests on the reviewer document's prices, so a new
    document, as a price refresh writes, has the next idle wake weigh the
    group again, even with no read's end seen; until then the wake reads
    only the marker."""
    _limit(volume, 1)
    assert _read(volume) == {}
    with closing(sqlite3.connect(volume.database, isolation_level=None)) as connection:
        _idle(connection)
        store = ReviewerAccessStore(connection)
        marker = store.spending_group(volume.now).marker
        assert store.spending_wake(volume.now, marker) is None
        document, _engines = store.read()
        store.replace(
            document.model_copy(update={"revision": document.revision + 1}),
            document.revision,
        )
        # Whatever read the new document starts has ended unseen.
        _idle(connection)
        assert store.spending_wake(volume.now, marker) is not None


def test_an_open_question_that_then_costs_nothing_has_the_group_weighed_again(
    volume: _Volume,
) -> None:
    """The group is weighed while other questions are out and does not fit
    beside their worst case; the service then refuses them, so they cost
    nothing. That moves the marker: the next idle wake sends the group."""
    _limit(volume, 5)
    _access(volume, lambda access: access.answer_spending("without"))
    assert _read(volume) == {}
    with closing(sqlite3.connect(volume.database, isolation_level=None)) as connection:
        _idle(connection)
        store = ReviewerAccessStore(connection)
        operations = _operations(connection, volume.now)
        store.set_spending_limit(6, store.spending_limit().revision, volume.now)
        opened = [
            store.open_question(
                "cover_taste_build",
                "openrouter",
                "synthetic/reviewer",
                store.read()[0].revision,
                volume.now,
                5000,
                worst,
                early=True,
                exempt=True,
            )
            for worst in (5_000_000_000, 999_000_000)
        ]
        assert operations.resume_after_spending() is False
        assert operations.spending().waiting.fits is False
        for question in opened:
            assert isinstance(question, OpenedQuestion)
            store.release_question(question.charge_id)
        assert operations.resume_after_spending() is True
        assert operations.resume_after_spending() is False


def test_a_limit_set_while_its_removal_releases_holds_what_that_read_finds(
    volume: _Volume,
) -> None:
    """Removing the limit opens the window for the waiting questions; a new
    limit closes it, so what the read still finds is asked about first. A
    limit changed to another leaves the window as it is."""
    _limit(volume, 1)
    assert _read(volume) == {}
    with closing(sqlite3.connect(volume.database, isolation_level=None)) as connection:
        _idle(connection)
        store = ReviewerAccessStore(connection)
        operations = _operations(connection, volume.now)
        operations.set_monthly_limit(None, store.spending_limit().revision)
        assert not store.spending_held("cover_observation")
        operations.set_monthly_limit(1, store.spending_limit().revision)
        assert store.spending_held("cover_observation")
        operations.ask_until_the_limit(store.spending_limit().revision)
        assert not store.spending_held("cover_observation")
        operations.set_monthly_limit(2, store.spending_limit().revision)
        assert not store.spending_held("cover_observation")


def test_a_press_that_saw_another_limit_is_refused_and_releases_nothing(
    volume: _Volume,
) -> None:
    """The page's press names the limit it showed: once that moved, nothing
    is answered or sent (ADR-0120 decision 13)."""
    seen = _limit(volume, 1)
    assert _read(volume) == {}
    _limit(volume, 2)
    with pytest.raises(ReviewerAccessStoreError, match="stale"):
        _access(volume, lambda access: access.ask_until_the_limit(seen.revision))
    view = _access(volume, lambda access: access.spending())
    assert view.waiting is not None
    assert view.waiting.answer is None
    assert _codes(volume) == _HELD


@pytest.mark.parametrize("answer", ["without", "press"])
def test_last_months_answer_does_not_count_this_month(
    volume: _Volume, answer: str
) -> None:
    """An answer holds for its month and limit only: in a new month last
    month's 'without' no longer holds the questions, and last month's press
    no longer sends them past what the owner is asked about."""
    limit = _limit(volume, 30 if answer == "without" else 1)
    if answer == "without":
        _access(volume, lambda access: access.answer_spending("without"))
    else:
        _access(volume, lambda access: access.ask_until_the_limit(limit.revision))
    with closing(sqlite3.connect(volume.database, isolation_level=None)) as connection:
        store = ReviewerAccessStore(connection)
        now = store.spending_group(volume.now)
        assert (now.answer, now.pressed) == (
            "without" if answer == "without" else "ask",
            answer == "press",
        )
        later = store.spending_group(_NEXT_MONTH)
        assert (later.answer, later.pressed) == (None, False)


def test_a_group_that_moved_after_it_was_weighed_is_not_released(
    volume: _Volume,
) -> None:
    """A release re-reads the group in its own transaction: a limit changed
    between the weighing and it releases nothing."""
    _limit(volume, 30)
    _access(volume, lambda access: access.answer_spending("without"))
    assert _read(volume) == {}
    with closing(sqlite3.connect(volume.database, isolation_level=None)) as connection:
        _idle(connection)
        store = ReviewerAccessStore(connection)
        queued = "SELECT count(*) FROM review_preparation_work WHERE state='queued'"
        weighed = store.spending_group(volume.now)
        store.set_spending_limit(1, store.spending_limit().revision, volume.now)
        assert store.settle_spending_group(volume.now, weighed.token, "all") is None
        assert connection.execute(queued).fetchone() == (0,)
        weighed = store.spending_group(volume.now)
        assert store.settle_spending_group(volume.now, weighed.token, "all")
        assert connection.execute(queued).fetchone() != (0,)
