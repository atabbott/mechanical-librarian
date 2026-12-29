"""A question's own records outlast a database another connection holds (#2968).

Two synthetic works go through the real composed preparation. A second
connection holds the database at one exact moment, past the busy timeout.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.persistence.description_advice import (
    SQLiteDescriptionAdviceRepository,
)
from mechanical_librarian.adapters.persistence.reviewer_access import (
    ReviewerAccessStore,
)
from mechanical_librarian.application import review_pipeline
from mechanical_librarian.application.reviewer_access import (
    ReviewerAccessOperations,
)
from tests.support.cover_taste import judge_request
from tests.support.reviewer_answer_volume import (
    _limit,
    _Volume,
    prepared_volume,
)

_QUESTION = 450_000_000


@pytest.fixture
def volume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Volume:
    value = prepared_volume(tmp_path, monkeypatch, _Volume)
    value.prices = {
        "cover_observation": _QUESTION,
        "description_rewrite": _QUESTION,
        "cover_taste_judge": 50_000_000,
    }
    return value


@pytest.fixture
def holder(volume: _Volume) -> Iterator[sqlite3.Connection]:
    """A second connection, which `_hold` makes hold the database."""
    with closing(sqlite3.connect(volume.database, isolation_level=None)) as connection:
        yield connection


def _hold(holder: sqlite3.Connection, held: sqlite3.Connection, kind: str) -> None:
    """Keep ``held`` out: a writer from beginning, a reader from committing."""
    held.execute("PRAGMA busy_timeout=20")
    holder.execute("BEGIN EXCLUSIVE" if kind == "writer" else "BEGIN")
    holder.execute("SELECT count(*) FROM review_preparation_work").fetchall()


def _at_the_first(
    monkeypatch: pytest.MonkeyPatch,
    owner: type,
    method: str,
    before: Callable[[Any], None],
) -> None:
    """Run ``before`` just before the first call of ``owner.method``."""
    real = getattr(owner, method)
    seen: list[None] = []

    def first(self: Any, *args: Any, **kwargs: Any) -> Any:
        if not seen:
            seen.append(None)
            before(self)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(owner, method, first)


@pytest.mark.parametrize("kind", ("reader", "writer"))
@pytest.mark.parametrize("step", ("begin_attempt", "start", "finish"))
def test_a_descriptions_attempt_waits_out_a_held_database(
    volume: _Volume,
    holder: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
    kind: str,
) -> None:
    """The step is recorded once the lock clears: the description appears in
    the same read, asked once, and no attempt is left started."""
    _at_the_first(
        monkeypatch,
        SQLiteDescriptionAdviceRepository,
        step,
        lambda store: _hold(holder, store._connection, kind),
    )
    waits: list[None] = []

    def contended() -> None:
        waits.append(None)
        if len(waits) == 3:
            holder.execute("ROLLBACK")

    monkeypatch.setattr(review_pipeline, "_log_claim_contention", contended)
    with volume.composed(kept=True):
        pass
    assert len(waits) == 3
    assert volume.counts["description_rewrite"] == 2
    assert (
        holder.execute(
            "SELECT state,failure FROM description_advice_attempts"
        ).fetchall()
        == [("succeeded", None)] * 2
    )
    assert (
        holder.execute(
            "SELECT state,failure_code FROM review_preparation_work"
        ).fetchall()
        == [("complete", None)] * 2
    )


def _month(connection: sqlite3.Connection) -> tuple[object, ...]:
    """How many charges are open, and the closed ones' questions and cost."""
    row: tuple[object, ...] = connection.execute(
        "SELECT (SELECT count(*) FROM reviewer_open_charges),"
        "total(questions),total(reported),total(unconfirmed) FROM reviewer_spending"
    ).fetchone()
    return row


@pytest.mark.parametrize("then", ("question", "wake"))
@pytest.mark.parametrize("free", (False, True), ids=("paid", "free"))
def test_a_charge_that_met_a_held_database_closes_at_what_it_cost(
    volume: _Volume, holder: sqlite3.Connection, free: bool, then: str
) -> None:
    """The charge stays open at its worst case only until the next question
    or background wake, then counts what the service reported, once."""
    with closing(sqlite3.connect(volume.database, isolation_level=None)) as connection:
        operations = ReviewerAccessOperations(
            ReviewerAccessStore(connection),
            openrouter_factory=lambda *_args: None,  # type: ignore[arg-type]
            clock=lambda: volume.now,
        )
        revision = operations.read().revision
        identity = (revision, "openrouter", "synthetic/reviewer", b"")

        charges = [
            operations._charge("description_rewrite", identity) for _ in range(2)
        ]
        for charge in charges:
            charge.open(1_000)
        _hold(holder, connection, "writer")
        for charge in charges:
            charge.release() if free else charge.settle(400)
        # Each that fails again is kept.
        operations._close_left_open()
        holder.execute("ROLLBACK")
        assert _month(connection) == (2, 0, 0, 0)
        if then == "wake":
            operations.resume_after_spending()
        else:
            seen: list[tuple[object, ...]] = []

            def ask(_charge: object) -> str:
                seen.append(_month(connection))
                return "{}"

            operations._answer(
                "description_rewrite", identity, "0" * 64, ask, exempt=False
            )
            assert seen == [(0, 0, 0, 0) if free else (0, 2, 800, 0)]
        closed = (0, 0, 0, 0) if free else (0, 2, 800, 0)
        assert _month(connection) == closed
        operations.resume_after_spending()
        assert _month(connection) == closed


def test_a_taste_question_is_not_refused_for_a_charge_left_open(
    volume: _Volume, holder: sqlite3.Connection
) -> None:
    """With a $1 limit, a charge of at most $0.90 that cost $0.10 leaves room
    for a taste question of $0.20, though its closing met a held database."""
    volume.prices = {"cover_taste_judge": 200_000_000}
    _limit(volume, 1)
    with closing(sqlite3.connect(volume.database, isolation_level=None)) as connection:
        store = ReviewerAccessStore(connection)
        operations = volume.access(
            cast("Any", SimpleNamespace(reviewer_access_store=lambda: store))
        )
        identity = (operations.read().revision, "openrouter", "synthetic/reviewer", b"")
        charge = operations._charge("description_rewrite", identity, exempt=True)
        charge.open(900_000_000)
        _hold(holder, connection, "writer")
        charge.settle(100_000_000)
        holder.execute("ROLLBACK")
        assert _month(connection) == (1, 0, 0, 0)
        _engine, _model, profile, judge = operations.open_taste_judge(cleared=True)
        judge.run_taste_judge(profile, judge_request())
        assert _month(connection) == (0, 2, 300_000_000, 0)


def test_a_charge_whose_closing_failed_otherwise_is_not_closed_later(
    volume: _Volume, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whether it closed is then unknown, and its id could be another
    question's by the next wake: a failure after the commit is not repeated."""
    with closing(sqlite3.connect(volume.database, isolation_level=None)) as connection:
        store = ReviewerAccessStore(connection)
        operations = ReviewerAccessOperations(
            store,
            openrouter_factory=lambda *_args: None,  # type: ignore[arg-type]
            clock=lambda: volume.now,
        )
        identity = (operations.read().revision, "openrouter", "synthetic/reviewer", b"")
        settle = store.settle_question

        def after(*args: Any, **kwargs: Any) -> None:
            settle(*args, **kwargs)
            raise RuntimeError("transaction serialization release failed")

        first = operations._charge("description_rewrite", identity)
        first.open(1_000)
        with monkeypatch.context() as patched:
            patched.setattr(store, "settle_question", after)
            first.settle(400)
        second = operations._charge("description_rewrite", identity)
        second.open(2_000)
        operations.resume_after_spending()
        assert _month(connection) == (1, 1, 400, 0)
        second.settle(700)
        assert _month(connection) == (0, 2, 1_100, 0)


@pytest.mark.parametrize("lowered_after", (False, True))
def test_a_reads_end_is_kept_until_its_group_is_settled(
    volume: _Volume, holder: sqlite3.Connection, monkeypatch: Any, lowered_after: bool
) -> None:
    """A limit lowered during a read is weighed as that read ends. When the
    settle meets a held database, the next wake still weighs it so, and
    releases what fits; one lowered after the read ended releases nothing."""
    _limit(volume, 30)
    with volume.composed(kept=True, steps=128):
        pass
    assert volume.counts["description_rewrite"] == 0
    with closing(sqlite3.connect(volume.database, isolation_level=None)) as connection:
        store = ReviewerAccessStore(connection)
        operations = ReviewerAccessOperations(
            store,
            openrouter_factory=lambda *_args: None,  # type: ignore[arg-type]
            clock=lambda: volume.now,
        )
        # The group was weighed under the first limit, and a read goes on.
        group = store.spending_group(volume.now)
        assert group.held > 0
        store.settle_spending_group(volume.now, group.token, "none")
        connection.execute("UPDATE reviewer_spending_state SET busy=1")
        store.set_spending_limit(20, store.spending_limit().revision, volume.now)
        _at_the_first(
            monkeypatch,
            ReviewerAccessStore,
            "settle_spending_group",
            lambda value: _hold(holder, value._connection, "writer"),
        )
        with pytest.raises(Exception, match="database is locked|unavailable"):
            operations.resume_after_spending()
        holder.execute("ROLLBACK")
        assert connection.execute(
            "SELECT busy FROM reviewer_spending_state"
        ).fetchone() == (0,)
        if lowered_after:
            store.set_spending_limit(10, store.spending_limit().revision, volume.now)
        assert operations.resume_after_spending() is not lowered_after
        assert operations.resume_after_spending() is False
