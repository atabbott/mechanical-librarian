"""Bounded Activity catch-up: a writer waits behind one step, never all of it.

ADR-0082 as amended by #1225 projects at most ``_PROJECT_CANDIDATES`` affected
candidates in one read transaction and leaves the rest pending, and a state
with pending candidates is never served. ADR-0117 keeps that state in the
facts file and builds it in the projector's steps: a generation whose start-up
check and pending projection have not finished serves the canonical path and
runs none of that work on a request. Each oracle here compares the borrower's
pages with the canonical projection, and its admitted state with a full
witness and an unbounded rebuild, across bounded steps, writes committed
between them and the refusals a step can meet.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import (
    activity_facts,
    field_effect_activity,
)
from mechanical_librarian.adapters.persistence.activity_facts import (
    ActivityFact,
    ActivityFactStore,
    Candidate,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.activity_seed import SEED_NOW
from tests.support.audiobook_reports import synthetic_audiobook_isbn_reason_report
from tests.support.field_effects import (  # noqa: F401
    _EffectEnvironment,
    effects,
)
from tests.unit.test_activity_fact_witness import (  # noqa: F401
    _blob_write,
    _facts_path,
    _full_witness,
    _Ledger,
    _outcome,
    _pages,
    _record_decision,
    ledger,
)
from tests.unit.test_activity_reprojection import (
    test_an_invalid_isbn_outcome_refuses_only_the_reads_that_select_it as _isbn,
)

TOUCH = (
    "UPDATE metadata_policy_transitions SET updated_at=updated_at+1 "
    "WHERE generation=(SELECT min(generation) FROM metadata_policy_transitions)"
)
TOUCHED = (
    "SELECT updated_at FROM metadata_policy_transitions "
    "WHERE generation=(SELECT min(generation) FROM metadata_policy_transitions)"
)


def _bound(monkeypatch: pytest.MonkeyPatch, candidates: int) -> None:
    # raising=False: the same test must fail, not error, before the bound exists.
    monkeypatch.setattr(
        activity_facts, "_PROJECT_CANDIDATES", candidates, raising=False
    )


def _borrower(value: _Ledger, *, ready: bool = False) -> SQLiteMetadataReportRepository:
    """A new generation on a new facts file; ``ready`` takes all its steps."""
    borrower = open_repository(value.path, create=False, authority=value.root.authority)
    borrower.configure_activity_page_reader(ActivityFactStore(_facts_path(value.path)))
    if ready:
        borrower.initialize_activity_facts()
        assert borrower._field_effect_activity._activity_fact_ready
    return borrower


def _checked(repository: SQLiteMetadataReportRepository) -> None:
    """Take steps until the generation's start-up check has finished."""
    activity = repository._field_effect_activity
    for _ in range(100):
        activity._activity_fact_step()
        store = activity._activity_facts
        assert store is not None
        status = store.status(activity._activity_fact_borrower)
        assert status is not None
        if status.checked:
            return
    raise AssertionError("the start-up check never finished")


def _backlog(value: _Ledger, start: int = 40, count: int = 12) -> None:
    """Commit owner choices whose candidates a ready borrower must catch up."""
    for index in range(start, start + count):
        _record_decision(value.root, index)


def _page(repository: SQLiteMetadataReportRepository) -> object:
    return _outcome(
        lambda: repository.field_effect_activity_page(
            search=None, event_type="all", occurred_after=0, page=1, page_size=25
        )
    )


def _snapshot_page(repository: SQLiteMetadataReportRepository) -> object:
    """The page as the composed application reads it: inside one snapshot."""
    return _outcome(
        lambda: repository.field_effect_activity_snapshot(
            lambda: {
                "summary": repository.field_effect_activity_summary(),
                **repository.field_effect_activity_page(
                    search=None,
                    event_type="all",
                    occurred_after=0,
                    page=1,
                    page_size=25,
                ),
            }
        )
    )


def _pending(value: _Ledger) -> frozenset[Candidate]:
    return value.snapshot().pending


def _locked(path: Path) -> bool:
    """Whether a new reader is refused SHARED, as it is while PENDING is held."""
    probe = sqlite3.connect(path, timeout=0)
    try:
        probe.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        return False
    except sqlite3.OperationalError:
        return True
    finally:
        probe.close()


@pytest.mark.parametrize("route", ("page", "snapshot"))
def test_a_waiting_writer_waits_behind_one_bounded_step_at_most(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    """A COMMIT under the product busy timeout is never starved by catch-up.

    The writer starts its COMMIT inside the first projection of a fresh
    borrower, and the read transaction it finds then projects at most one
    bounded step: a waiting writer holds PENDING, so the next step cannot
    start until the writer has committed. Before the bound the one read
    transaction projected every candidate while the writer waited (#1225).
    The composed application nests its page in one snapshot, which must end
    before any step runs and retry as a whole.
    """
    bound = 2
    borrower = _borrower(ledger, ready=True)
    before = set(ledger.snapshot().facts)
    _backlog(ledger)
    _bound(monkeypatch, bound)
    writer = open_repository(
        ledger.path, create=False, authority=ledger.root.authority, cross_thread=True
    )
    connection = writer._connection
    assert connection.execute("PRAGMA busy_timeout").fetchone() == (5000,)
    written = connection.execute(TOUCHED).fetchone()[0] + 1
    outcome: list[str] = []

    def write() -> None:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(TOUCH)
        try:
            connection.execute("COMMIT")
            outcome.append("committed")
        except sqlite3.OperationalError as error:
            connection.execute("ROLLBACK")
            outcome.append(str(error))

    thread = threading.Thread(target=write)
    projected: list[int] = []
    waited: list[int] = []
    refresh = ActivityFactStore.refresh

    def counted(
        store: ActivityFactStore,
        reader: sqlite3.Connection,
        project: Callable[[set[Candidate]], dict[Candidate, ActivityFact]],
        *arguments: object,
        **options: object,
    ) -> object:
        projected.append(0)

        def observed(candidates: set[Candidate]) -> dict[Candidate, ActivityFact]:
            if waited and len(projected) - 1 > waited[0]:
                # A later step reads only once the writer has committed.
                assert reader.execute(TOUCHED).fetchone() == (written,)
            elif not waited:
                waited.append(len(projected) - 1)
                thread.start()
                deadline = time.monotonic() + 10
                while not _locked(ledger.path):
                    assert time.monotonic() < deadline, "the writer never waited"
                    time.sleep(0.001)
            facts = project(candidates)
            projected[-1] += len(facts)
            return facts

        return refresh(store, reader, observed, *arguments, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(ActivityFactStore, "refresh", counted)
    try:
        served = _page(borrower) if route == "page" else _snapshot_page(borrower)
        thread.join(10)
        assert outcome == ["committed"]
        # Every candidate the owner choices reached was projected, a bounded
        # share at a time.
        after = borrower._field_effect_activity._activity_facts
        assert after is not None
        contents = after.contents()
        assert contents is not None
        total = len(set(contents.facts) - before)
        assert total > 5 * bound
        assert waited and projected[waited[0]] <= bound
        assert sum(projected) >= total
        monkeypatch.setattr(ActivityFactStore, "refresh", refresh)
        assert type(served) is dict
        # The read itself finished the catch-up and was served from the store.
        store = borrower._field_effect_activity._activity_facts
        assert store is not None
        state = store.contents()
        assert state is not None and not state.pending
        assert _pages(borrower) == _pages(ledger.canonical)
    finally:
        borrower.close()
        writer.close()


@pytest.mark.parametrize("bound", (1, 4, 26))
def test_bounded_construction_admits_exactly_one_unbounded_projection(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    bound: int,
) -> None:
    """Construction from an empty file takes the projector's bounded steps."""
    unbounded = ledger.snapshot()
    _bound(monkeypatch, bound)
    borrower = _borrower(ledger, ready=True)
    try:
        assert len(unbounded.facts) > bound
        assert _pages(borrower) == _pages(ledger.canonical)
        store = borrower._field_effect_activity._activity_facts
        assert store is not None
        admitted = store.contents()
        assert admitted is not None and not admitted.pending
        assert admitted.facts == unbounded.facts
        assert admitted.ordered == unbounded.ordered
        assert admitted.witnesses == _full_witness(ledger.path).witnesses
    finally:
        borrower.close()


def test_a_pending_state_holds_exact_facts_and_is_never_served(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One step admits exact facts for what it projected, and nothing is served
    from it. Before the generation's first complete publication a request
    first takes bounded steps of the build, and serves canonical while it is
    unfinished; afterwards the first two attempts retry, and the last serves
    canonical."""
    unbounded = ledger.snapshot()
    _bound(monkeypatch, 3)
    borrower = _borrower(ledger)
    activity = borrower._field_effect_activity
    try:
        _checked(borrower)
        store = activity._activity_facts
        assert store is not None
        state = store.contents()
        assert state is not None and len(state.pending) == len(unbounded.facts) - 3
        assert set(state.facts).isdisjoint(state.pending)
        assert state.facts == {key: unbounded.facts[key] for key in state.facts}
        assert state.witnesses == _full_witness(ledger.path).witnesses
        admissions: list[object] = []
        admit = activity._admit_activity_facts

        def counted(store: ActivityFactStore, **options: Any) -> object:
            admitted = admit(store, **options)
            admissions.append(admitted)
            steps.append(bool(options.get("step", False)))
            return admitted

        steps: list[bool] = []
        monkeypatch.setattr(activity, "_admit_activity_facts", counted)
        # Steps of the request's own share of the build; none is a step
        # past their budget, and the page is exact whichever path serves it.
        monkeypatch.setattr(
            field_effect_activity, "_ACTIVITY_REQUEST_STEP_SECONDS", 0.0
        )
        assert _page(borrower) == _page(ledger.canonical)
        assert steps == [True]
        current = store.contents()
        assert current is not None and len(current.pending) < len(state.pending)
        assert not activity._activity_fact_ready
        admissions.clear()
        monkeypatch.undo()
        _bound(monkeypatch, 3)
        borrower.initialize_activity_facts()
        current = store.contents()
        assert current is not None and not current.pending
        assert current.facts == unbounded.facts
        assert current.ordered == unbounded.ordered
        # A ready generation never serves a pending state either.
        _backlog(ledger)
        monkeypatch.setattr(activity, "_catch_up_activity_facts", lambda: None)
        monkeypatch.setattr(activity, "_admit_activity_facts", counted)
        assert _page(borrower) == _page(ledger.canonical)
        assert len(admissions) == 3
        assert activity._activity_facts is store
        current = store.contents()
        assert current is not None and current.pending
        monkeypatch.undo()
        _bound(monkeypatch, 3)
        assert _pages(borrower) == _pages(ledger.canonical)
        current = store.contents()
        assert current is not None and not current.pending
        rebuilt = _borrower(ledger, ready=True)
        try:
            other = rebuilt._field_effect_activity._activity_facts
            assert other is not None
            expected = other.contents()
            assert expected is not None
            assert current.facts == expected.facts
            assert current.ordered == expected.ordered
        finally:
            rebuilt.close()
    finally:
        borrower.close()


def test_writes_committed_between_bounded_steps_stay_exact(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bound(monkeypatch, 2)
    activity = ledger.reader._field_effect_activity
    step = activity._activity_fact_step
    writes: list[Callable[[], None]] = [
        ledger.commit,
        lambda: _record_decision(ledger.root, 90),
        ledger.commit,
        lambda: _record_decision(ledger.root, 91),
    ]
    steps: list[int] = []

    def interleaved() -> None:
        step()
        steps.append(len(_pending(ledger)))
        if writes:
            writes.pop(0)()

    monkeypatch.setattr(activity, "_activity_fact_step", interleaved)
    for index in range(12):
        _record_decision(ledger.root, index)
    ledger.read()
    assert not writes and len(steps) > 4
    ledger.read()
    assert not _pending(ledger)
    ledger.assert_exact()


def test_a_busy_step_refuses_exactly_as_the_canonical_read(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bound(monkeypatch, 2)
    for index in range(3):
        _record_decision(ledger.root, index)
    lock = sqlite3.connect(ledger.path, timeout=0, isolation_level=None)
    try:
        lock.execute("BEGIN EXCLUSIVE")
        refused = _page(ledger.canonical)
        assert type(refused) is tuple and refused[0] == "refused"
        assert _page(ledger.reader) == refused
    finally:
        lock.execute("ROLLBACK")
        lock.close()
    ledger.read()
    assert not _pending(ledger)
    ledger.assert_exact()


def test_an_unreadable_document_refuses_exactly_across_bounded_steps(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bound(monkeypatch, 1)
    rowid = ledger.root._connection.execute(
        "SELECT min(rowid) FROM field_effect_events"
    ).fetchone()[0]
    _blob_write(ledger, rowid)
    expected = _pages(ledger.canonical)
    assert any(type(page) is tuple for page in expected)
    borrower = _borrower(ledger)
    try:
        borrower.initialize_activity_facts()
        assert _pages(borrower) == expected
    finally:
        borrower.close()


@pytest.mark.parametrize("fresh", (False, True), ids=("reprojected", "constructed"))
@pytest.mark.parametrize(
    "identifier", ("\x00z", ""), ids=("nul_identifier", "mismatched_identifier")
)
def test_an_invalid_isbn_outcome_refuses_exactly_one_candidate_per_step(
    effects: _EffectEnvironment,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    identifier: str,
    fresh: bool,
) -> None:
    _bound(monkeypatch, 1)
    _isbn(effects, identifier, fresh)


def test_witness_encoding_is_injective_where_lossy_encodings_collide() -> None:
    """Each pair collides under a text, JSON or repr-by-string encoding."""
    rows: list[list[object]] = [
        [b"1"],
        ["b'1'"],
        [None],
        ["None"],
        ["null"],
        [float("inf")],
        ["inf"],
        [2**63 - 1],
        [float(2**63 - 1)],
        [""],
        [b""],
        ["a,b"],
        ["a", "b"],
        ["é"],
        ["\\xe9"],
        [[1], [2]],
        [[1, 2]],
        ["1", None],
        ["1, None"],
    ]
    assert len({activity_facts._encoded(row) for row in rows}) == len(rows)


def test_a_step_whose_file_moves_during_its_refresh_refuses_and_keeps_its_stamp(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step publishes no stamp for a file it did not read throughout."""
    _bound(monkeypatch, 3)
    borrower = _borrower(ledger)
    activity = borrower._field_effect_activity
    try:
        _checked(borrower)
        stamp = activity._activity_fact_stamp
        assert stamp is not None
        identity = activity._activity_database_identity
        sampled: list[object] = []

        def moving() -> object:
            sampled.append(identity())
            return sampled[-1] if len(sampled) == 1 else ("moved", sampled[-1])

        monkeypatch.setattr(activity, "_activity_database_identity", moving)
        with pytest.raises(FieldEffectError) as refused:
            activity._activity_fact_step()
        assert refused.value.code == "persistence"
        assert activity._activity_fact_stamp is stamp
        monkeypatch.setattr(activity, "_activity_database_identity", identity)
        assert _pages(borrower) == _pages(ledger.canonical)
    finally:
        borrower.close()


def test_a_nul_identity_releases_the_store(
    effects: _EffectEnvironment,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit candidate set cannot name a NUL identity, so a ledger that
    witnesses one releases its store and serves the canonical path."""
    _bound(monkeypatch, 1)
    root = effects.repository
    report = synthetic_audiobook_isbn_reason_report("conflict")
    policy = resolve_policy(MetadataPolicyProfile.builtin(), report.target.library)
    root.enter_shadow_preview(1, ())
    root.publish(report, lambda: True)
    proposal = evaluate_report(
        report, policy.resolved_id, human_review_destinations(policy)
    )
    root.publish_proposal(proposal)
    case_id = json.loads(root.admit_review_case(proposal))["review_case_id"]
    outcome = json.loads(root.persist_shadow_outcome(case_id, SEED_NOW))
    row = list(
        root._connection.execute(
            "SELECT * FROM shadow_decision_outcomes WHERE outcome_set_id=?",
            (outcome["outcome_set_id"],),
        ).fetchone()
    )
    row[0] = "shadow_outcome_set_" + "d" * 64 + "\x00z"
    row[6] = SEED_NOW + 60
    root._connection.execute(
        "INSERT INTO shadow_decision_outcomes VALUES ("
        + ",".join("?" * len(row))
        + ")",
        row,
    )
    root._connection.commit()
    reader = open_repository(
        effects.database_path, create=False, authority=root.authority
    )
    canonical = open_repository(
        effects.database_path, create=False, authority=root.authority
    )
    store = ActivityFactStore(_facts_path(effects.database_path))
    reader.configure_activity_page_reader(store)
    try:
        reader.initialize_activity_facts()
        contents = store.contents()
        assert contents is not None
        witnessed = {
            candidate
            for rows in contents.witnesses.values()
            for node in rows.values()
            for candidate in node.candidates
        }
        assert len(witnessed) > 1
        assert any("\x00" in identity for _, identity in witnessed)
        assert reader._field_effect_activity._activity_facts is None
        assert _pages(reader) == _pages(canonical)
    finally:
        reader.close()
        canonical.close()
        store.close()


def _readiness(repository: SQLiteMetadataReportRepository) -> object:
    return _outcome(
        lambda: repository.field_effect_permission_readiness_snapshot(
            lambda ready: {
                "backup_ready": ready,
                "summary": repository.field_effect_activity_summary(),
            }
        )
    )


def test_readiness_runs_no_catch_up_between_its_check_and_its_snapshot(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Readiness reads no Activity facts, so pending work never delays it."""
    _bound(monkeypatch, 3)
    borrower = _borrower(ledger)
    activity = borrower._field_effect_activity
    try:
        activity._activity_fact_step()
        store = activity._activity_facts
        assert store is not None
        state = store.contents()
        assert state is not None and state.pending
        steps: list[str] = []
        monkeypatch.setattr(
            activity, "_catch_up_activity_facts", lambda: steps.append("catch-up")
        )
        monkeypatch.setattr(
            activity, "_activity_fact_step", lambda: steps.append("step")
        )
        assert _readiness(borrower) == _readiness(ledger.canonical)
        assert steps == []
        current = store.contents()
        assert current is not None and current.version == state.version
    finally:
        borrower.close()


def test_a_busy_step_leaves_the_read_that_follows_to_finish_exactly(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    borrower = _borrower(ledger, ready=True)
    _backlog(ledger)
    _bound(monkeypatch, 2)
    activity = borrower._field_effect_activity
    monkeypatch.setattr(activity, "_activity_page_busy_retry_seconds", 0)
    step = activity._activity_fact_step
    calls: list[int] = []

    def busy_once() -> None:
        calls.append(len(calls))
        if len(calls) == 1:
            raise FieldEffectError("busy")
        step()

    monkeypatch.setattr(activity, "_activity_fact_step", busy_once)
    try:
        served = _page(borrower)
        assert type(served) is dict
        assert len(calls) > 1
        store = activity._activity_facts
        assert store is not None
        state = store.contents()
        assert state is not None and not state.pending
        assert _pages(borrower) == _pages(ledger.canonical)
    finally:
        borrower.close()


def test_steps_that_leave_as_many_pending_stop_and_the_last_attempt_is_canonical(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Four steps in a row that pending does not shrink end each catch-up."""
    borrower = _borrower(ledger, ready=True)
    _backlog(ledger)
    _bound(monkeypatch, 2)
    activity = borrower._field_effect_activity
    calls: list[None] = []

    def stalled() -> None:
        calls.append(None)
        assert len(calls) <= 50, "catch-up did not stop on a stall"

    monkeypatch.setattr(activity, "_activity_fact_step", stalled)
    try:
        assert _page(borrower) == _page(ledger.canonical)
        # Attempts two and three each run one step and four stalled steps.
        assert len(calls) == 10
    finally:
        borrower.close()


def test_bounded_steps_take_each_review_case_candidates_together(
    ledger: _Ledger,  # noqa: F811
) -> None:
    """A step parses a case's report once only if the case's candidates are
    adjacent in the order steps take them. Without that order, catch-up at
    8,000 decisions took 20 s and one step held 2 s, against 11-13 s and
    0.5 s with it (#1225). The order never changes what a fact contains."""
    for index in range(6):
        _record_decision(ledger.root, 50 + index)
    ledger.read()
    state = ledger.snapshot()
    cases: dict[Candidate, set[object]] = {}
    for rows in state.witnesses.values():
        for node in rows.values():
            direct = {key for key in node.dependencies if key[0] == "review_cases"}
            for candidate in node.candidates:
                cases.setdefault(candidate, set()).update(direct)
    with ledger.store._held() as db:
        graph = activity_facts._Graph(db, {})
        order = sorted(
            cases,
            key=lambda candidate: (
                graph.grouping(candidate),
                activity_facts._candidate_blobs(candidate),
            ),
        )
    assert sorted(order) == sorted(cases)
    positions: dict[object, list[int]] = {}
    for position, candidate in enumerate(order):
        if len(cases[candidate]) == 1:
            positions.setdefault(next(iter(cases[candidate])), []).append(position)
    spread = [found for found in positions.values() if len(found) > 1]
    assert spread
    for found in spread:
        assert found == list(range(found[0], found[0] + len(found)))
