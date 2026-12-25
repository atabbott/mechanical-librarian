"""Activity readers reuse pending counts and the plan per exact stamp (#1223).

A configured Activity reader answers the pending counts, the readiness plan's
examples and Activity's status (#2440) once per SQLite revision and database
file identity. These oracles
compare it, read by read, with a repository that recomputes every time, over
the same store as decisions, effects, holds, suspensions and refusals change.

A Library visit writes only its own table, so what was kept outlives it, and
outlives nothing else (#2517).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

import pytest

from mechanical_librarian.adapters.persistence.binding import (
    _VISIT_RUN_LIMIT,
    _LinuxDatabaseBinding,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import next_ordinal
from mechanical_librarian.adapters.persistence.transactions import TransactionScope
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.field_effect import FieldEffectError
from tests.support.owner_field_record import insert_record_row
from tests.unit.test_pending_field_effect_lookup import (  # noqa: F401
    _companion,
    _digest,
    _effect,
    _forget_lineage,
    store,
)

# The two memoised statements, as the reader's trace callback sees them: both
# share the counts relation, and only the plan's ranks it (#1336).
_PENDING = "WITH pending AS ("
_PLAN = ",ranked AS ("
# The status's counts of writes by state, its costliest statement (#2440).
_STATUS = "SELECT state,count(*) FROM field_effects effect WHERE "


def _plan(repository: SQLiteMetadataReportRepository) -> object:
    return repository.pending_field_effect_plan_entries(2, 60, ("books",))


class _Traced:
    """One repository over its own connection, counting memoised statements."""

    def __init__(
        self, path: Path, *, reader: bool, binding: _LinuxDatabaseBinding | None = None
    ) -> None:
        self.connection = sqlite3.connect(path, check_same_thread=False)
        self.repository = SQLiteMetadataReportRepository(self.connection, binding)
        if reader:
            self.repository.configure_activity_page_reader()
        self.executed: list[str] = []
        self.connection.set_trace_callback(self._trace)
        self.on_counts: Callable[[], None] | None = None

    def _trace(self, statement: str) -> None:
        if statement.startswith(_PENDING):
            name = "plan" if _PLAN in statement else "counts"
            self.executed.append(name)
            if name == "counts" and self.on_counts is not None:
                self.on_counts()
        elif statement.startswith(_STATUS):
            self.executed.append("status")

    def answers(self) -> dict[str, object]:
        answers: dict[str, object] = {}
        for name, call in (
            ("counts", self.repository.pending_field_effect_decision_counts),
            ("plan", lambda: _plan(self.repository)),
        ):
            try:
                answers[name] = call()
            except FieldEffectError as error:
                answers[name] = ("refused", error.code)
        return answers

    def readiness(self) -> dict[str, object]:
        repository = self.repository

        def project(ready: bool | None) -> dict[str, object]:
            return {
                "backup_ready": ready,
                "summary": repository.field_effect_activity_summary(),
                **self.answers(),
            }

        return repository.field_effect_permission_readiness_snapshot(project)


@pytest.fixture
def pair(
    store: tuple[sqlite3.Connection, list[str]],  # noqa: F811
) -> Iterator[tuple[sqlite3.Connection, list[str], _Traced, _Traced]]:
    writer, pending = store
    path = Path(writer.execute("PRAGMA database_list").fetchone()[2])
    reader = _Traced(path, reader=True)
    canonical = _Traced(path, reader=False)
    try:
        yield writer, pending, reader, canonical
    finally:
        reader.connection.close()
        canonical.connection.close()


def _total(counts: object) -> int:
    rows = cast("tuple[dict[str, int], ...]", counts)
    return sum(row["count"] for row in rows)


def _refused(value: object) -> bool:
    return type(value) is tuple and value[:1] == ("refused",)


def _assert_oracle(reader: _Traced, canonical: _Traced) -> dict[str, object]:
    """Two reads at one stamp equal recomputation; only the first executes."""
    reader.executed.clear()
    canonical.executed.clear()
    first = reader.answers()
    expected = canonical.answers()
    assert first == expected
    computed = list(reader.executed)
    assert computed == ["counts", "plan"]
    assert reader.answers() == expected == canonical.answers()
    refused = [name for name, value in first.items() if _refused(value)]
    # Only a refusal is read again at an unchanged stamp; recomputation always is.
    assert reader.executed == computed + refused
    assert canonical.executed == computed * 2
    return first


def test_reader_equals_recomputation_across_pending_changes(
    pair: tuple[sqlite3.Connection, list[str], _Traced, _Traced],
) -> None:
    writer, pending, reader, canonical = pair
    case, held, destination = writer.execute(
        "SELECT first.review_case_id,held.review_case_id,held.destination "
        "FROM automatic_decisions first,automatic_decisions held "
        "WHERE first.decision_id=? AND held.decision_id=?",
        (pending[0], pending[5]),
    ).fetchone()
    answers: list[dict[str, object]] = []

    def step(*statements: tuple[str, tuple[object, ...]]) -> None:
        for sql, values in statements:
            writer.execute(sql, values)
        writer.commit()
        answers.append(_assert_oracle(reader, canonical))
        # The readiness snapshot reads at the same stamp, so only refusals
        # rerun; the status is read once there, and kept for the next.
        refused = [name for name, value in answers[-1].items() if _refused(value)]
        for status in (["status"], []):
            reader.executed.clear()
            assert reader.readiness() == canonical.readiness()
            assert reader.executed == status + refused

    step()

    # Effects: the decision's own, a companion's, and a terminal one.
    _effect(writer, "own", pending[0], json.dumps({"plan": {}}))
    step()
    _effect(writer, "companion", "human_decision_absent", _companion(pending[1]))
    step()
    _effect(writer, "terminal", pending[2], "{}", "superseded")
    step()
    # A decision the plan lists, other than those the steps above touched and
    # the one the no-change below names; which one comes first follows digests
    # the versions enter (#2429).
    listed = next(
        entry[4]
        for entry in cast("tuple[tuple[str, ...], ...]", answers[-1]["plan"])
        if entry[4] not in pending[:4]
    )
    _effect(writer, "listed", listed, json.dumps({"plan": {}}))
    step()
    # The record holding the field and letting it go, a recorded no-change
    # and a new accepted owner decision.
    insert_record_row(
        writer, held, destination, answer_id="human_decision_" + _digest("held")
    )
    step()
    step(
        (
            "DELETE FROM owner_field_answers WHERE review_case_id=? AND destination=?",
            (held, destination),
        )
    )
    report = writer.execute("SELECT report_id FROM metadata_reports").fetchone()[0]
    step(
        (
            "INSERT INTO field_effect_no_changes VALUES(?,?,?,'primary','books',"
            "'work','title','fingerprint','version','human',1,?,NULL,NULL,NULL)",
            (pending[3], case, report, "event-" + _digest("no-change")),
        )
    )
    ordinal = next_ordinal(writer)
    step(
        (
            "INSERT INTO human_decisions(ordinal,decision_id,review_case_id,proposal_id,"
            "target_fingerprint,destination,actor,outcome,selected_value_document,"
            "idempotency_digest,request_digest,occurred_at,document,"
            "connection_name,library_name,item_id,target_field_document) "
            "VALUES(?,?,?,?,?,'genres','owner','accept','null',?,?,1,'{}',"
            "'primary','books','work','null')",
            (
                ordinal,
                "human_decision_" + _digest("new"),
                case,
                "review_proposal_" + _digest("new"),
                _digest("new-fingerprint"),
                _digest("new-idempotency"),
                _digest("new-request"),
            ),
        ),
        # The record names the answer, as `record_answer` does beside it.
        (
            "INSERT INTO owner_field_answers(connection_name,library_name,item_id,"
            "destination,source,answer_id,ordinal,outcome,value_document,"
            "recorded_at,review_case_id,episode,carry_eligible) VALUES("
            "'primary','books','work','genres','human',?,?,'accept','null',1,?,0,1)",
            ("human_decision_" + _digest("new"), ordinal, case),
        ),
    )
    # A suspension changes no count; readiness still reports it.
    step(
        (
            "INSERT INTO field_effect_suspensions VALUES('destination','primary',"
            "'title','field_unavailable',1,'{}')",
            (),
        )
    )
    # A pause and its release change only the status.
    for paused in (1, 0):
        step(
            (
                "INSERT INTO field_effect_control VALUES(1,?,1) "
                "ON CONFLICT(singleton) DO UPDATE SET paused=excluded.paused",
                (paused,),
            )
        )
        assert reader.repository.field_effect_activity_summary()["paused"] is bool(
            paused
        )
    _forget_lineage(writer, case)
    step()
    # A refused read stays refused, and so does the plan.
    writer.execute("DROP TRIGGER automatic_decisions_no_update")
    # An automatic decision's document must name its generation (#1573), so
    # the corruption is written past that check, as a damaged file would be.
    writer.execute("PRAGMA ignore_check_constraints=ON")
    step(
        (
            "UPDATE automatic_decisions SET document='{not json' WHERE decision_id=?",
            (pending[4],),
        )
    )
    writer.execute("PRAGMA ignore_check_constraints=OFF")
    assert answers[-1]["counts"] == ("refused", "persistence")
    writer.execute("DROP INDEX field_effects_companion_decision")
    _effect(writer, "malformed", "human_decision_malformed", "{not json")
    step()
    assert answers[-1] == {
        "counts": ("refused", "persistence"),
        "plan": ("refused", "persistence"),
    }
    step(("DELETE FROM field_effects WHERE document='{not json'", ()))
    step(
        (
            # The document still names its generation, as every row must.
            "UPDATE automatic_decisions SET document=json_object('outcome',"
            "'candidate','policy_generation',policy_generation) WHERE decision_id=?",
            (pending[4],),
        )
    )
    totals = [
        "refused" if _refused(value["counts"]) else _total(value["counts"])
        for value in answers
    ]
    refused = ["refused"] * 3
    assert totals == [20, 19, 18, 18, 17, 16, 17, 16, 17, 17, 17, 17, 15, *refused, 15]
    # Every answered plan lists two examples of each counted group.
    for value in answers:
        if not _refused(value["counts"]):
            groups = {
                (row["connection"], row["library"], row["origin"], row["destination"])
                for row in cast("tuple[dict[str, object], ...]", value["counts"])
            }
            plan = cast("tuple[tuple[str, ...], ...]", value["plan"])
            assert {entry[:4] for entry in plan} == groups


def test_revision_alone_invalidates(
    pair: tuple[sqlite3.Connection, list[str], _Traced, _Traced],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer, pending, reader, canonical = pair
    activity = reader.repository._field_effect_activity
    monkeypatch.setattr(activity, "_activity_database_identity", lambda: (1, 1, 1, 1))
    before = _assert_oracle(reader, canonical)
    _effect(writer, "own", pending[0], json.dumps({"plan": {}}))
    writer.commit()
    assert _assert_oracle(reader, canonical) != before


def test_identity_alone_invalidates_even_when_it_reverts(
    pair: tuple[sqlite3.Connection, list[str], _Traced, _Traced],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An identity that moved during a read is never stored under either value."""
    writer, pending, reader, canonical = pair
    activity = reader.repository._field_effect_activity
    identity = [(1, 1, 1, 1)]
    monkeypatch.setattr(activity, "_activity_projection_revision", lambda: (1, 1))
    monkeypatch.setattr(activity, "_activity_database_identity", lambda: identity[0])
    before = _assert_oracle(reader, canonical)
    _effect(writer, "own", pending[0], json.dumps({"plan": {}}))
    writer.commit()
    identity[0] = (2, 2, 2, 2)
    changed = _assert_oracle(reader, canonical)
    assert changed != before
    # The bytes change while the counts are read.
    _effect(writer, "companion", "human_decision_absent", _companion(pending[1]))
    writer.commit()
    identity[0] = (3, 3, 3, 3)
    reader.on_counts = lambda: identity.__setitem__(0, (4, 4, 4, 4))
    during = reader.answers()
    reader.on_counts = None
    assert during == canonical.answers() != changed
    # They change again, and identity reverts to the value sampled before.
    _effect(writer, "third", pending[3], json.dumps({"plan": {}}))
    writer.commit()
    identity[0] = (3, 3, 3, 3)
    assert _assert_oracle(reader, canonical) != during


def test_a_transient_refusal_is_read_again_at_the_same_stamp(
    pair: tuple[sqlite3.Connection, list[str], _Traced, _Traced],
) -> None:
    writer, _, reader, canonical = pair
    expected = canonical.answers()

    def lock() -> None:
        writer.execute("BEGIN EXCLUSIVE")

    # Another connection takes the database after the stamp is sampled and
    # gives it back without a change, so the stamp is the same afterwards.
    activity = reader.repository._field_effect_activity
    stamp = activity._activity_projection_revision()
    reader.on_counts = lock
    with pytest.raises(FieldEffectError, match="persistence"):
        reader.repository.pending_field_effect_decision_counts()
    reader.on_counts = None
    writer.rollback()
    assert activity._activity_projection_revision() == stamp
    reader.executed.clear()
    assert reader.answers() == expected
    assert reader.executed == ["counts", "plan"]


def test_a_refused_status_is_read_again_at_the_same_stamp(
    pair: tuple[sqlite3.Connection, list[str], _Traced, _Traced],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, reader, canonical = pair
    activity = reader.repository._field_effect_activity
    paused = activity.field_effect_paused
    calls: list[None] = []

    def refuse_once() -> bool:
        calls.append(None)
        if len(calls) == 1:
            raise FieldEffectError("persistence")
        return paused()

    monkeypatch.setattr(activity, "field_effect_paused", refuse_once)
    expected = canonical.repository.field_effect_activity_summary()
    reader.executed.clear()
    with pytest.raises(FieldEffectError, match="persistence"):
        reader.repository.field_effect_activity_summary()
    assert reader.repository.field_effect_activity_summary() == expected
    assert reader.repository.field_effect_activity_summary() == expected
    # Read twice, once refused, then kept.
    assert reader.executed == ["status", "status"]
    assert len(calls) == 2


@pytest.mark.parametrize("unavailable", ["before", "after", "both"])
def test_an_unavailable_stamp_is_never_stored_or_served(
    pair: tuple[sqlite3.Connection, list[str], _Traced, _Traced],
    monkeypatch: pytest.MonkeyPatch,
    unavailable: str,
) -> None:
    """A read whose identity cannot be sampled before, after or at all runs."""
    writer, pending, reader, canonical = pair
    activity = reader.repository._field_effect_activity
    identity = activity._activity_database_identity
    started = [0]

    def sample() -> tuple[int, int, int, int]:
        # A sample taken once this read's statement has run is the one after.
        after = len(reader.executed) > started[0]
        if unavailable == "both" or (unavailable == "after") == after:
            raise FieldEffectError("persistence")
        return identity()

    monkeypatch.setattr(activity, "_activity_database_identity", sample)
    answers: list[dict[str, object]] = []
    for commit in (False, False, True, False):
        if commit:
            _effect(writer, "own", pending[0], json.dumps({"plan": {}}))
            writer.commit()
        reader.executed.clear()
        answer: dict[str, object] = {}
        for name, call in (
            ("counts", reader.repository.pending_field_effect_decision_counts),
            ("plan", lambda: _plan(reader.repository)),
        ):
            started[0] = len(reader.executed)
            answer[name] = call()
        assert answer == canonical.answers()
        assert reader.executed == ["counts", "plan"]
        answers.append(answer)
    assert answers[0] == answers[1] != answers[2] == answers[3]


_linux = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="only Linux binds the database file"
)
# The third kept statement: the stopped writes tried again on their own.
_RETRY = "SELECT count(*) FROM field_effects effect WHERE "


class _Visited:
    """A bound store: one visitor, one other writer, one reader and an oracle."""

    def __init__(self, writer: sqlite3.Connection, *, bound: bool) -> None:
        self.writer = writer
        self.path = Path(writer.execute("PRAGMA database_list").fetchone()[2])
        writer.execute("INSERT INTO library_visit VALUES(1,0,0,0,0,0,0,0)")
        writer.commit()
        self.root = _LinuxDatabaseBinding.create(
            self.path, os.open(self.path, os.O_RDWR)
        )
        # The visitor and the reader each depend on the root, as the store's
        # repository and Activity's readers do: they meet in the root alone.
        self.dependent, self.visiting = (
            _LinuxDatabaseBinding.create(
                self.path, os.open(self.path, os.O_RDWR), self.root
            )
            for _ in range(2)
        )
        self.visitor = SQLiteMetadataReportRepository(
            sqlite3.connect(self.path), self.visiting
        )
        self.reader = _Traced(
            self.path, reader=True, binding=self.dependent if bound else None
        )
        self.canonical = _Traced(self.path, reader=False)
        self.now = 0
        self.effects = 0
        self.statements: list[str] = []
        self.reader.connection.set_trace_callback(self.statements.append)

    def close(self) -> None:
        for connection in (
            self.visitor._connection,
            self.reader.connection,
            self.canonical.connection,
        ):
            connection.close()
        self.dependent.close()
        self.visiting.close()
        self.root.close()

    def visit(self) -> None:
        self.now += 1
        assert self.visitor.record_library_visit(None, self.now) is False

    def commit(self, decision: str) -> None:
        """Another connection's commit, which plans one prepared decision."""
        self.effects += 1
        _effect(self.writer, f"other-{self.effects}", decision, '{"plan": {}}')
        self.writer.commit()

    @staticmethod
    def _answers(traced: _Traced) -> dict[str, object]:
        repository = traced.repository
        return repository.field_effect_consent_snapshot(
            lambda: {
                "summary": repository.field_effect_consent_summary(),
                "status": repository.field_effect_activity_summary(),
                **traced.answers(),
            }
        )

    def read(self) -> tuple[bool, bool]:
        """Whether the reader took its counts again, and whether they are right."""
        self.statements.clear()
        answers = self._answers(self.reader)
        taken = [
            statement
            for statement in self.statements
            if statement.startswith((_PENDING, _RETRY))
        ]
        # The counts, the plan and both statuses' retries are kept, or taken,
        # together.
        assert len(taken) in (0, 4)
        return bool(taken), answers == self._answers(self.canonical)


@pytest.fixture
def visited(
    store: tuple[sqlite3.Connection, list[str]],  # noqa: F811
    request: pytest.FixtureRequest,
) -> Iterator[tuple[_Visited, list[str]]]:
    writer, pending = store
    value = _Visited(writer, bound=getattr(request, "param", True))
    try:
        yield value, pending
    finally:
        value.close()


@_linux
def test_only_a_library_visit_keeps_the_counts(
    visited: tuple[_Visited, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    value, pending = visited
    assert value.read() == (True, True)
    assert value.read() == (False, True)
    for visits in (1, 1, 3):
        for _ in range(visits):
            value.visit()
        assert value.read() == (False, True)
    # Any other commit, alone or on either side of a visit, is counted.
    value.commit(pending[0])
    assert value.read() == (True, True)
    value.visit()
    value.commit(pending[1])
    assert value.read() == (True, True)
    value.commit(pending[2])
    value.visit()
    assert value.read() == (True, True)
    value.visit()
    value.commit(pending[3])
    value.visit()
    assert value.read() == (True, True)
    # The visitor's own other writes are commits like any other.
    value.visit()
    _effect(value.visitor._connection, "own", pending[4], '{"plan": {}}')
    value.visitor._connection.commit()
    value.visit()
    assert value.read() == (True, True)
    # A visit rolled back or refused moves nothing, and none after it is lost.
    value.writer.execute("BEGIN IMMEDIATE")
    value.visitor._connection.execute("PRAGMA busy_timeout=0")
    with pytest.raises(MetadataReportError, match="library visit is unavailable"):
        value.visitor.record_library_visit(None, 9_999)
    value.writer.rollback()
    value.visit()
    assert value.read() == (False, True)
    # The oracle sees a count kept across another commit, were one served.
    monkeypatch.setattr(
        _LinuxDatabaseBinding, "only_library_visits_between", lambda *_: True
    )
    value.visit()
    value.commit(pending[5])
    assert value.read() == (False, False)


@_linux
@pytest.mark.parametrize("visited", [False], indirect=True)
def test_an_unbound_reader_counts_again_after_a_visit(
    visited: tuple[_Visited, list[str]],
) -> None:
    value, _ = visited
    assert value.read() == (True, True)
    value.visit()
    assert value.read() == (True, True)
    assert value.read() == (False, True)


@_linux
def test_a_read_outside_a_snapshot_proves_no_visit(
    visited: tuple[_Visited, list[str]],
) -> None:
    """Nothing holds the file there, so a commit could follow its stamp."""
    value, _ = visited
    counts = value.reader.repository.pending_field_effect_decision_counts
    expected = counts()
    value.visit()
    value.statements.clear()
    assert counts() == expected
    assert [sql for sql in value.statements if sql.startswith(_PENDING)]


@_linux
def test_no_commit_reaches_the_file_between_a_stamp_and_its_read(
    visited: tuple[_Visited, list[str]],
) -> None:
    value, pending = visited
    value.writer.execute("PRAGMA busy_timeout=0")
    refused: list[int] = []
    sample = value.dependent.committed_state

    def sampled() -> object:
        state = sample()
        with pytest.raises(sqlite3.OperationalError) as error:
            value.commit(pending[0])
        refused.append(error.value.sqlite_errorcode)
        value.writer.rollback()
        assert sample() == state
        return state

    value.dependent.committed_state = sampled  # type: ignore[method-assign,assignment]
    assert value.read() == (True, True)
    # Two samples for each of the four kept reads.
    assert refused == [sqlite3.SQLITE_BUSY] * 8


@_linux
@pytest.mark.parametrize("changed", [True, False])
def test_a_commit_before_a_visit_is_noted_leaves_it_unproven(
    visited: tuple[_Visited, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    changed: bool,
) -> None:
    """Another commit lands after the visit's own and before it is noted.

    A visit in the same second as the last leaves its row, and the counter, as
    they were: the counter then moves by one for the other commit alone.
    """
    value, pending = visited
    value.visit()
    assert value.read() == (True, True)
    commit = TransactionScope.commit

    def raced(
        scope: TransactionScope, *, after_commit: Callable[[], None] | None = None
    ) -> None:
        def then() -> None:
            value.commit(pending[0])
            if after_commit is not None:
                after_commit()

        commit(scope, after_commit=then)

    value.now -= 0 if changed else 1
    with monkeypatch.context() as patched:
        patched.setattr(TransactionScope, "commit", raced)
        value.visit()
    assert value.effects == 1
    assert value.read() == (True, True)
    value.visit()
    assert value.read() == (False, True)


@_linux
def test_a_file_whose_identity_moved_is_counted_again(
    visited: tuple[_Visited, list[str]],
) -> None:
    """As a writer that spilled pages and rolled back leaves it: same counter."""
    value, _ = visited
    assert value.read() == (True, True)
    value.visit()
    os.utime(value.path, ns=(1, 1))
    assert value.read() == (True, True)


@_linux
def test_a_visit_is_noted_only_when_the_counter_moves_by_one(
    visited: tuple[_Visited, list[str]],
) -> None:
    value, _ = visited
    root, dependent = value.root, value.dependent

    def counter(number: int) -> object:
        os.pwrite(root.descriptor, number.to_bytes(4, "big"), 24)
        return root.committed_state()

    def noted(before: int, after: int) -> bool:
        one = counter(before)
        state = root.committed_state()
        other = counter(after)
        root.record_library_visit(state)
        return dependent.only_library_visits_between(one, other)  # type: ignore[arg-type]

    header = os.pread(root.descriptor, 28, 0)
    try:
        assert noted(5, 6)
        assert not noted(10, 10)
        assert not noted(20, 22)
        assert not noted(2**32 - 1, 0)
        assert not noted(31, 30)
        # Each state equals itself, but that proves nothing about a revision.
        state = root.committed_state()
        assert not dependent.only_library_visits_between(state, state)
        assert not dependent.only_library_visits_between(None, state)
        # A run forgets its oldest states.
        states = [counter(100)]
        for number in range(101, 101 + _VISIT_RUN_LIMIT):
            before = root.committed_state()
            states.append(counter(number))
            root.record_library_visit(before)
        assert not dependent.only_library_visits_between(states[0], states[-1])  # type: ignore[arg-type]
        assert dependent.only_library_visits_between(states[1], states[-1])  # type: ignore[arg-type]
        # A write-ahead log commits without moving the counter.
        os.pwrite(root.descriptor, b"\x02\x02", 18)
        assert root.committed_state() is None
    finally:
        os.pwrite(root.descriptor, header, 0)


@_linux
def test_no_kept_read_reads_the_visit_or_a_clock(
    visited: tuple[_Visited, list[str]],
) -> None:
    value, _ = visited
    tables: set[str] = set()
    functions: set[str] = set()
    # None of these reads a clock or state the application holds in memory.
    pure = {
        *("coalesce", "count", "glob", "length", "max", "row_number", "sum"),
        *("json_array_length", "json_each", "json_extract", "json_type"),
        "json_valid",
    }

    def authorize(action: int, one: str | None, two: str | None, *_: object) -> int:
        if action == sqlite3.SQLITE_READ:
            tables.add(str(one))
        elif action == sqlite3.SQLITE_FUNCTION:
            functions.add(str(two))
        return sqlite3.SQLITE_OK

    activity = value.reader.repository._field_effect_activity
    value.reader.connection.set_authorizer(authorize)

    def read(name: str, call: Callable[[], object]) -> object:
        # Only the kept statements are judged, not the reads around them.
        tables.clear()
        functions.clear()
        answer = call()
        assert "field_effects" in tables, name
        assert "library_visit" not in tables, name
        assert functions <= pure, (name, functions - pure)
        return answer

    kept: list[str] = []

    def spy(kind: str, call: Callable[[], object]) -> object:
        kept.append(kind.partition(":")[0])
        return read(kind, call)

    activity._pending_read = spy  # type: ignore[method-assign,assignment]
    value._answers(value.reader)
    assert sorted(kept) == ["counts", "plan", "status", "status"]
    # The authorizer sees the table wherever a statement does read it.
    with pytest.raises(AssertionError):
        read(
            "visit",
            lambda: value.reader.connection.execute(
                "SELECT count(*) FROM field_effects,library_visit"
            ).fetchone(),
        )
