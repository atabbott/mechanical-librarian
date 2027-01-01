"""Background Activity projection: requests find the store already caught up.

ADR-0082 as amended by #1231 runs the bounded steps a request would take on a
generation-owned thread, outside the readiness window, and leaves any
remainder to the request exactly as before. Each oracle compares the reader's
pages with the canonical projection, and its admitted state with a full
witness, across background catch-up, writes between its steps, refusals,
restart and a Settings cutover.
"""

from __future__ import annotations

import dataclasses
import enum
import json
import sqlite3
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import cast
from unittest.mock import Mock, patch

import pytest

from mechanical_librarian.adapters.persistence import (
    activity_facts,
    field_effect_activity,
)
from mechanical_librarian.adapters.persistence.activity_documents import (
    ACTIVITY_DOCUMENT_CHARACTERS,
    REVIEW_DOCUMENT_CHARACTERS,
    ActivityDocuments,
)
from mechanical_librarian.adapters.persistence.activity_facts import (
    ActivityFact,
    ActivityFactStatus,
    ActivityFactStore,
    Candidate,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.provider_recovery import (
    SQLiteProviderRecoveryStore,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.operation_admission import OperationAdmission
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.bootstrap.composition import (
    open_field_effect_activity_readers,
)
from mechanical_librarian.domain.description_advice import AuthoredDescriptionDecision
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.metadata_policy import OPTION_CATALOGUE
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalSet,
    ProposalValueError,
    evaluate_report,
)
from mechanical_librarian.domain.review_case import (
    ReviewCase,
    ReviewCaseValueError,
    _FrozenJsonDict,
    _FrozenJsonList,
)
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
from mechanical_librarian.infrastructure.first_boot import FirstBootMode
from mechanical_librarian.infrastructure.settings_authority import (
    REVIEW_BOOTSTRAP_SCHEMA,
    ReviewBootstrap,
)
from tests.support.activity_fact_witness import (  # noqa: F401
    _blob_write,
    _facts_path,
    _full_witness,
    _Ledger,
    _outcome,
    _pages,
    _record_decision,
    ledger,
)
from tests.support.activity_polls import (
    _bound,
    _configuration,
    _early_pages,
    _page,
    _poll,
    _readiness,
    _settled,
)
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.cover_retention import add_owner_retry_events
from tests.support.description_advice import _prepared
from tests.support.field_effects import _EffectEnvironment, effects  # noqa: F401
from tests.support.owner_responsiveness import OwnerResponsivenessFixture
from tests.support.store_runtime import quiet_store_runtime

_STARTER = starter_genre_list()


def _reader(value: _Ledger) -> SQLiteMetadataReportRepository:
    """A borrower of the ledger's store that a background thread may use."""
    reader = open_repository(
        value.path, create=False, authority=value.root.authority, cross_thread=True
    )
    reader.configure_activity_page_reader(value.store)
    return reader


def _assert_exact(reader: SQLiteMetadataReportRepository, value: _Ledger) -> None:
    """The background's state equals a full witness and an unbounded rebuild."""
    state = value.snapshot()
    full = _full_witness(value.path)
    assert not state.pending
    assert state.witnesses == full.witnesses
    assert state.marks == full.marks
    fresh = ActivityFactStore(_facts_path(value.path))
    rebuild = open_repository(value.path, create=False, authority=value.root.authority)
    try:
        rebuild.configure_activity_page_reader(fresh)
        rebuild.initialize_activity_facts()
        assert _pages(rebuild) == _pages(value.canonical)
        rebuilt = fresh.contents()
        assert rebuilt is not None
        assert state.facts == rebuilt.facts
        assert state.ordered == rebuilt.ordered
    finally:
        rebuild.close()
    assert _pages(reader) == _pages(value.canonical)


def _pretend(
    activity: field_effect_activity.SQLiteFieldEffectActivityRepository,
    pending: Callable[[], int],
) -> None:
    """Make the reader's store report a checked state with ``pending`` left."""
    store = activity._activity_facts
    assert store is not None
    status = store.status

    def pretended(borrower: int) -> ActivityFactStatus | None:
        head = status(borrower)
        assert head is not None
        return dataclasses.replace(head, pending=pending(), checked=True, current=True)

    store.status = pretended  # type: ignore[method-assign]


def _projecting(repository: SQLiteMetadataReportRepository) -> Callable[[], None]:
    """Run the background projector on ``repository``; return its clean stop."""
    stop = threading.Event()
    thread = threading.Thread(
        target=repository.run_activity_fact_projector, args=(stop,), daemon=True
    )
    thread.start()

    def halt() -> None:
        stop.set()
        thread.join(10)
        assert not thread.is_alive()

    return halt


@pytest.fixture
def projected(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[int]]:
    """Count candidates projected on the test's own thread, the request path."""
    owner = threading.get_ident()
    counts: list[int] = []
    refresh = ActivityFactStore.refresh

    def counted(
        store: ActivityFactStore,
        reader: sqlite3.Connection,
        project: Callable[[set[Candidate]], dict[Candidate, ActivityFact]],
        *arguments: object,
        **options: object,
    ) -> object:
        def observed(candidates: set[Candidate]) -> dict[Candidate, ActivityFact]:
            facts = project(candidates)
            if threading.get_ident() == owner:
                counts.append(len(facts))
            return facts

        return refresh(store, reader, observed, *arguments, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(ActivityFactStore, "refresh", counted)
    yield counts


def test_the_first_read_after_a_large_change_performs_no_catch_up(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    projected: list[int],
) -> None:
    """Before #1231 the first request projected every changed candidate itself."""
    _bound(monkeypatch, 2)
    _poll(monkeypatch)
    # Only projection that follows a change is counted here.
    from mechanical_librarian.adapters.persistence import activity_facts

    monkeypatch.setattr(activity_facts, "_RERENDER_FACTS", 0)
    facts = ActivityFactStore(_facts_path(ledger.path))
    history, _, _, close = open_field_effect_activity_readers(
        _configuration(), ledger.path, ledger.root.authority, None, facts
    )
    reader = cast("SQLiteMetadataReportRepository", history._repository)
    try:
        assert _settled(reader)
        before = facts.status(reader._field_effect_activity._activity_fact_borrower)
        assert before is not None
        for index in range(12):
            _record_decision(ledger.root, index)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            head = facts.status(reader._field_effect_activity._activity_fact_borrower)
            if head is not None and head.version != before.version and _settled(reader):
                break
            time.sleep(0.01)
        projected.clear()
        assert type(_page(reader)) is dict
        assert sum(projected) == 0
        assert _pages(reader) == _pages(ledger.canonical)
    finally:
        close()


def test_background_steps_with_writes_between_them_stay_exact(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bound(monkeypatch, 2)
    _poll(monkeypatch)
    reader = _reader(ledger)
    activity = reader._field_effect_activity
    step = activity._activity_fact_step
    writes: list[Callable[[], None]] = [
        ledger.commit,
        lambda: _record_decision(ledger.root, 90),
        ledger.commit,
        lambda: _record_decision(ledger.root, 91),
    ]
    steps: list[threading.Thread] = []

    def interleaved() -> None:
        step()
        steps.append(threading.current_thread())
        if writes:
            writes.pop(0)()

    monkeypatch.setattr(activity, "_activity_fact_step", interleaved)
    for index in range(12):
        _record_decision(ledger.root, index)
    halt = _projecting(reader)
    try:
        assert _settled(reader)
        assert not writes and len(steps) > 4
        assert threading.current_thread() not in steps
        _assert_exact(reader, ledger)
    finally:
        halt()
        reader.close()


def test_a_busy_background_step_is_retried_and_reads_refuse_as_canonical(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bound(monkeypatch, 2)
    _poll(monkeypatch)
    for index in range(3):
        _record_decision(ledger.root, index)
    reader = _reader(ledger)
    activity = reader._field_effect_activity
    step = activity._activity_fact_step
    refusals: list[str] = []

    def observed() -> None:
        try:
            step()
        except Exception as error:
            refusals.append(type(error).__name__)
            raise

    monkeypatch.setattr(activity, "_activity_fact_step", observed)
    lock = sqlite3.connect(ledger.path, timeout=0, isolation_level=None)
    lock.execute("BEGIN EXCLUSIVE")
    halt = _projecting(reader)
    try:
        deadline = time.monotonic() + 10
        while not refusals:
            assert time.monotonic() < deadline, "the projector never met the lock"
            time.sleep(0.005)
        refused = _page(ledger.canonical)
        assert type(refused) is tuple and refused[0] == "refused"
        assert _page(reader) == refused
        lock.execute("ROLLBACK")
        assert _settled(reader)
        assert set(refusals) == {"FieldEffectError"}
        _assert_exact(reader, ledger)
    finally:
        if lock.in_transaction:
            lock.execute("ROLLBACK")
        lock.close()
        halt()
        reader.close()


def test_an_unreadable_document_stops_projection_and_refuses_as_canonical(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bound(monkeypatch, 1)
    _poll(monkeypatch)
    rowid = ledger.root._connection.execute(
        "SELECT min(rowid) FROM field_effect_events"
    ).fetchone()[0]
    _blob_write(ledger, rowid)
    expected = _pages(ledger.canonical)
    assert any(type(page) is tuple for page in expected)
    borrower = open_repository(
        ledger.path, create=False, authority=ledger.root.authority, cross_thread=True
    )
    borrower.configure_activity_page_reader(ActivityFactStore(_facts_path(ledger.path)))
    halt = _projecting(borrower)
    try:
        assert _settled(borrower)
        assert borrower._field_effect_activity._activity_facts is None
        assert _pages(borrower) == expected
    finally:
        halt()
        borrower.close()


_KINDS: dict[str, tuple[str, type[object]]] = {
    "report": ("metadata_reports", MetadataReport),
    "case": ("review_cases", ReviewCase),
    "proposal": ("proposal_sets", ProposalSet),
    "outcome": ("shadow_decision_outcomes", ShadowOutcomeSet),
}


@pytest.fixture(scope="module")
def stored(tmp_path_factory: pytest.TempPathFactory) -> dict[str, tuple[str, ...]]:
    """Every stored document of each kind in a small synthetic library."""
    root = tmp_path_factory.mktemp("stored") / "owner"
    root.mkdir(mode=0o700)
    fixture = OwnerResponsivenessFixture(root, 4, mixed=True)
    try:
        fixture.repository.enter_shadow_preview(1, ())
        for index, case in enumerate(fixture.cases):
            fixture.repository.persist_shadow_outcome(case.review_case_id, index + 2)
        connection = fixture.repository._connection
        return {
            kind: tuple(
                row[0]
                for row in connection.execute(
                    f"SELECT document FROM {table} ORDER BY rowid"
                )
            )
            for kind, (table, _) in _KINDS.items()
        }
    finally:
        fixture.close()
        fixture.repository.close()


def _case_for(stored: dict[str, tuple[str, ...]], report: MetadataReport) -> ReviewCase:
    (case,) = (
        value
        for value in map(ReviewCase.from_json, stored["case"])
        if value.report_id == report.report_id
    )
    return case


@pytest.mark.parametrize("kind", list(_KINDS))
def test_a_tampered_document_refuses_and_no_refusal_is_retained(
    kind: str,
    ledger: _Ledger,  # noqa: F811
    stored: dict[str, tuple[str, ...]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reuse is keyed by exact text; a document that refused parses again."""
    if kind == "report":
        documents = ledger.reader._field_effect_activity._documents
        assert type(documents) is ActivityDocuments
        (document,) = ledger.root._connection.execute(
            "SELECT document FROM metadata_reports ORDER BY report_id DESC LIMIT 1"
        ).fetchone()
    else:
        documents = ActivityDocuments()
        document = stored[kind][0]
    reuse = getattr(documents, kind)
    owner = _KINDS[kind][1]
    parse = owner.from_json
    parsed: list[object] = []

    def counted(value: object) -> object:
        parsed.append(value)
        return parse(value)

    monkeypatch.setattr(owner, "from_json", counted)
    value = json.loads(document)
    value["schema_version"] = str(value["schema_version"]) + "\x00"
    # A value that is not a str bypasses the store and refuses as before.
    tampered = (
        document[:-1],
        json.dumps(value),
        document + "\x00",
        document[1:],
        document.encode(),
    )
    for candidate in tampered:
        for attempt in range(2):
            with pytest.raises(Exception) as refused:
                reuse(candidate)
            with pytest.raises(Exception) as canonical:
                parse(candidate)
            assert type(refused.value) is type(canonical.value)
            assert str(refused.value) == str(canonical.value)
            assert sum(item == candidate for item in parsed) == attempt + 1
    first = reuse(document)
    assert reuse(document) is first
    assert first == parse(document)
    assert parsed.count(document) <= 1
    if kind == "case":
        # The case's own proposal set is held under that set's exact text.
        assert documents.proposal(first.proposal_document) is first.proposal_set


@pytest.mark.parametrize(
    ("column", "tamper"),
    [
        pytest.param("document_digest", repr("0" * 64), id="digest"),
        pytest.param("item_id", "item_id || '-moved'", id="envelope"),
    ],
)
def test_a_kept_report_still_answers_to_its_row(
    ledger: _Ledger,  # noqa: F811
    column: str,
    tamper: str,
) -> None:
    """A row whose digest or envelope no longer matches its bytes refuses alike."""
    reader = ledger.reader
    assert type(reader._field_effect_activity._documents) is ActivityDocuments
    before = _pages(reader)
    connection = ledger.root._connection
    connection.execute("DROP TRIGGER metadata_reports_no_update")
    connection.execute(f"UPDATE metadata_reports SET {column}={tamper}")
    connection.commit()
    expected = _pages(ledger.canonical)
    refused = [page for page in expected if type(page) is tuple]
    assert len(refused) > sum(type(page) is tuple for page in before)
    assert _pages(reader) == expected


def test_a_report_is_reused_only_for_its_own_bytes(
    ledger: _Ledger,  # noqa: F811
) -> None:
    rows = ledger.root._connection.execute(
        "SELECT document FROM metadata_reports ORDER BY report_id LIMIT 2"
    ).fetchall()
    first, second = (row[0] for row in rows)
    documents = ActivityDocuments()
    known = documents.report(first)
    assert documents.report(first) is known
    reparsed = documents.report(second)
    assert reparsed is not known
    assert reparsed == MetadataReport.from_json(second)
    assert reparsed.to_json() == second


def test_the_document_store_keeps_its_character_bound(
    ledger: _Ledger,  # noqa: F811
) -> None:
    rows = [
        row[0]
        for row in ledger.root._connection.execute(
            "SELECT document FROM metadata_reports ORDER BY report_id LIMIT 3"
        )
    ]
    assert len(rows) == 3
    bound = len(rows[0]) + max(len(rows[1]), len(rows[2]))
    documents = ActivityDocuments(bound)
    held = [documents.report(document) for document in rows[:2]]
    assert [documents.report(document) for document in rows[:2]] == held
    assert all(
        documents.report(document) is value
        for document, value in zip(rows[:2], held, strict=True)
    )
    documents.report(rows[0])
    documents.report(rows[2])
    assert documents._reports.characters <= bound
    # The least recently used entry went first.
    assert documents.report(rows[0]) is held[0]
    assert documents.report(rows[1]) is not held[1]
    # A document over the whole bound is not kept, and evicts nothing.
    small, large = sorted(rows, key=len)[:: len(rows) - 1]
    assert len(small) < len(large)
    narrow = ActivityDocuments(len(small))
    kept = narrow.report(small)
    assert narrow.report(large) is not narrow.report(large)
    assert narrow.report(small) is kept
    assert narrow._reports.characters == len(small)
    assert ACTIVITY_DOCUMENT_CHARACTERS == 48 * 1024 * 1024


def test_review_documents_keep_their_own_bound_and_never_evict_reports(
    stored: dict[str, tuple[str, ...]],
) -> None:
    """Cases, proposals, outcomes and evaluations share a second bound (#2115)."""
    assert REVIEW_DOCUMENT_CHARACTERS == 8 * 1024 * 1024
    reports, proposals = stored["report"], stored["proposal"]
    bound = max(len(document) for document in proposals[:2])
    documents = ActivityDocuments(len(reports[0]), bound)
    report = documents.report(reports[0])
    first = documents.proposal(proposals[0])
    assert documents.proposal(proposals[0]) is first
    documents.proposal(proposals[1])
    assert documents._reviewed.characters <= bound
    # The least recently used review document went; the report stayed.
    assert documents.proposal(proposals[0]) is not first
    assert documents.report(reports[0]) is report
    # An evaluation counts its held text against the review bound alone.
    policy = _case_for(stored, report).proposal_set.resolved_policy_id
    assert (
        documents.evaluation(
            reports[0],
            report,
            policy,
            None,
            derived_epoch=0,
            genre_list_revision=0,
            genre_list=_STARTER,
            reads_held_genres=False,
        )
        == evaluate_report(report, policy, None, derived_epoch=0).to_json()
    )
    assert documents._reviewed.characters <= bound
    assert documents.report(reports[0]) is report
    assert documents._reports.characters == len(reports[0])
    # A case over the whole bound is not kept and seeds nothing.
    narrow = ActivityDocuments(0, len(stored["case"][0]) - 1)
    assert narrow.case(stored["case"][0]) is not narrow.case(stored["case"][0])
    assert narrow._reviewed.characters == 0
    assert not narrow._reviewed.entries


def test_the_shared_store_answers_threads_as_fresh_parses_within_its_bounds(
    stored: dict[str, tuple[str, ...]],
) -> None:
    """Eight threads mixing every kind see what a fresh parse would return."""
    expected = {
        (kind, document): _KINDS[kind][1].from_json(document)
        for kind in _KINDS
        for document in stored[kind]
    }
    reports = {
        document: MetadataReport.from_json(document) for document in stored["report"]
    }
    evaluations = {
        (document, epoch): evaluate_report(
            report, None, None, derived_epoch=epoch
        ).to_json()
        for document, report in reports.items()
        for epoch in (0, 1)
    }
    report_bound = 2 * max(map(len, stored["report"]))
    review_bound = 2 * max(
        len(document)
        for kind in ("case", "proposal", "outcome")
        for document in stored[kind]
    )
    documents = ActivityDocuments(report_bound, review_bound)
    items = list(expected)
    failures: list[BaseException] = []
    start = threading.Barrier(8)

    def work(seed: int) -> None:
        try:
            start.wait(10)
            for step in range(200):
                kind, document = items[(seed * 7 + step * 3) % len(items)]
                assert getattr(documents, kind)(document) == expected[(kind, document)]
                text = stored["report"][step % len(stored["report"])]
                epoch = (seed + step) % 2
                assert (
                    documents.evaluation(
                        text,
                        reports[text],
                        None,
                        None,
                        derived_epoch=epoch,
                        genre_list_revision=0,
                        genre_list=_STARTER,
                        reads_held_genres=False,
                    )
                    == evaluations[(text, epoch)]
                )
        except BaseException as error:  # reported on the test's own thread
            failures.append(error)

    threads = [threading.Thread(target=work, args=(seed,)) for seed in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not failures
    for bucket, bound in (
        (documents._reports, report_bound),
        (documents._reviewed, review_bound),
    ):
        assert bucket.characters <= bound
        assert bucket.characters == sum(size for _, size in bucket.entries.values())


def test_an_evaluation_is_held_by_every_input_it_depends_on(
    stored: dict[str, tuple[str, ...]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each changed input evaluates again; a refusal is never held (#2115)."""
    from mechanical_librarian.adapters.persistence import activity_documents

    original = activity_documents.evaluate_report
    calls: list[object] = []

    def counted(*args: object, **kwargs: object) -> ProposalSet:
        calls.append(args)
        return original(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(activity_documents, "evaluate_report", counted)

    def direct(
        report: MetadataReport, policy: str | None, destinations: object, epoch: object
    ) -> str:
        return original(
            report,
            policy,
            destinations,  # type: ignore[arg-type]
            derived_epoch=epoch,  # type: ignore[arg-type]
        ).to_json()

    first, second = stored["report"][:2]
    report, other = MetadataReport.from_json(first), MetadataReport.from_json(second)
    policy = _case_for(stored, report).proposal_set.resolved_policy_id
    destinations = {name: "ask" for name in OPTION_CATALOGUE}
    ignored = {**destinations, next(iter(destinations)): "ignore"}
    documents = ActivityDocuments()
    expected = direct(report, policy, destinations, 0)
    for order in (destinations, dict(reversed(list(destinations.items())))):
        for _ in range(2):
            assert (
                documents.evaluation(
                    first,
                    report,
                    policy,
                    order,
                    derived_epoch=0,
                    genre_list_revision=0,
                    genre_list=_STARTER,
                    reads_held_genres=False,
                )
                == expected
            )
    # Identical inputs, in any key order, evaluate once.
    assert len(calls) == 1
    for changed in (
        (second, other, policy, destinations, 0, 0),
        (first, report, None, destinations, 0, 0),
        (first, report, policy, None, 0, 0),
        (first, report, policy, ignored, 0, 0),
        (first, report, policy, destinations, 1, 0),
        # Another genre list revision never reads a held result (#1347).
        (first, report, policy, destinations, 0, 1),
    ):
        text, value, policy_id, policy_destinations, epoch, revision = changed
        before = len(calls)
        assert documents.evaluation(
            text,
            value,
            policy_id,
            policy_destinations,
            derived_epoch=epoch,
            genre_list_revision=revision,
            genre_list=_STARTER,
            reads_held_genres=False,
        ) == direct(value, policy_id, policy_destinations, epoch)
        assert len(calls) == before + 1
    # A non-dict mapping or bad values refuse as the direct call does, every
    # time, and nothing is held for them.
    held = len(documents._reviewed.entries)
    for refused in (
        MappingProxyType(destinations),
        {**destinations, next(iter(destinations)): 1},
        dict.fromkeys(destinations, "nonsense"),
    ):
        for _ in range(2):
            before = len(calls)
            with pytest.raises(ProposalValueError) as raised:
                documents.evaluation(
                    first,
                    report,
                    policy,
                    refused,  # type: ignore[arg-type]
                    derived_epoch=0,
                    genre_list_revision=0,
                    genre_list=_STARTER,
                    reads_held_genres=False,
                )
            with pytest.raises(ProposalValueError) as canonical:
                direct(report, policy, refused, 0)
            assert str(raised.value) == str(canonical.value)
            assert len(calls) == before + 1
    # An epoch that is not exactly an int bypasses the memo and refuses alike.
    for _ in range(2):
        before = len(calls)
        with pytest.raises(ProposalValueError):
            documents.evaluation(
                first,
                report,
                policy,
                destinations,
                derived_epoch=True,
                genre_list_revision=0,
                genre_list=_STARTER,
                reads_held_genres=False,
            )
        assert len(calls) == before + 1
    assert len(documents._reviewed.entries) == held


def test_a_case_hands_out_the_proposal_set_it_validated(tmp_path: Path) -> None:
    """Activity takes a case's proposal set from the case, not a second parse."""
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    fixture = OwnerResponsivenessFixture(root, 2, mixed=True)
    try:
        (document,) = fixture.repository._connection.execute(
            "SELECT document FROM review_cases LIMIT 1"
        ).fetchone()
    finally:
        fixture.close()
        fixture.repository.close()
    with patch.object(ProposalSet, "from_json", wraps=ProposalSet.from_json) as parse:
        case = ReviewCase.from_json(document)
        assert case.proposal_set is case.proposal_set
        assert case.proposals == case.proposals
    assert parse.call_count == 1
    assert case.proposal_set == ProposalSet.from_json(case.proposal_document)
    assert _immutable(case.proposal_set, set())
    value = json.loads(document)
    proposal = json.loads(value["proposal_document"])
    proposal["schema_version"] = "unknown"
    value["proposal_document"] = json.dumps(proposal, sort_keys=True)
    for tampered in (json.dumps(value, sort_keys=True), document[:-1]):
        for _ in range(2):
            with pytest.raises(ReviewCaseValueError):
                ReviewCase.from_json(tampered)


def _immutable(value: object, seen: set[int]) -> bool:
    if id(value) in seen or value is None:
        return True
    seen.add(id(value))
    if isinstance(value, (str, int, float, bytes, enum.Enum)):
        return True
    # A case's JSON content, whose every mutator raises (review_case.py).
    if type(value) is _FrozenJsonDict:
        return all(
            _immutable(key, seen) and _immutable(item, seen)
            for key, item in value.items()
        )
    if type(value) is _FrozenJsonList:
        return all(_immutable(item, seen) for item in value)
    if type(value) in {tuple, frozenset}:
        return all(_immutable(item, seen) for item in value)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return type(value).__dataclass_params__.frozen and all(
            _immutable(getattr(value, field.name), seen)
            for field in dataclasses.fields(value)
        )
    return False


def test_reused_kinds_are_deeply_immutable(tmp_path: Path) -> None:
    """A retained object is handed out as is, so nothing in it may change."""
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    fixture = OwnerResponsivenessFixture(root, 8, mixed=True)
    try:
        fixture.repository.enter_shadow_preview(1, ())
        for index, case in enumerate(fixture.cases):
            fixture.repository.persist_shadow_outcome(case.review_case_id, index + 2)
        connection = fixture.repository._connection
        for table, parse in (
            ("metadata_reports", MetadataReport.from_json),
            ("review_cases", ReviewCase.from_json),
            ("proposal_sets", ProposalSet.from_json),
            ("shadow_decision_outcomes", ShadowOutcomeSet.from_json),
        ):
            documents = connection.execute(f"SELECT document FROM {table}").fetchall()
            assert documents
            for (document,) in documents:
                assert _immutable(parse(document), set()), table
    finally:
        fixture.close()
        fixture.repository.close()


@pytest.mark.parametrize("history", ["covers", "decisions"])
def test_restart_parses_each_document_once_and_projects_as_a_cold_reader(
    history: str,
    tmp_path: Path,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What validation parsed, Activity reuses, and reuse changes nothing (#1231).

    Validation parses the reports cover considerations name; Activity parses
    the cases, proposals and reports of owner decisions. The clean sweep's
    re-render reads its stored facts' documents again by design (ADR-0117,
    decision 3), so it is turned off to count what projection parses.
    """
    from mechanical_librarian.adapters.persistence import activity_facts

    _poll(monkeypatch)
    monkeypatch.setattr(activity_facts, "_RERENDER_FACTS", 0)
    if history == "covers":
        root = tmp_path / "owner"
        root.mkdir(mode=0o700)
        fixture = OwnerResponsivenessFixture(root, 8, mixed=True)
        # Its preparations asked no reviewer, so only the owner's retries
        # have Activity rows that read their reports (#2320).
        add_owner_retry_events(fixture.repository._connection, 11)
        configuration, path = fixture.configuration, fixture.database
        fixture.close()
        fixture.repository.close()
        expected = {"MetadataReport"}
    else:
        environment = cast("_EffectEnvironment", request.getfixturevalue("effects"))
        report, category, option, _ = _automatic_no_change_inputs("exact_title")
        assert _automatic_decisions(
            environment, report, category, option, qualified=True
        )
        configuration, path = _configuration(), environment.database_path
        environment.repository.close()
        expected = {"MetadataReport", "ReviewCase", "ProposalSet"}
    parsed: Counter[tuple[str, str]] = Counter()
    for kind in (MetadataReport, ReviewCase, ProposalSet, ShadowOutcomeSet):
        parse = kind.from_json

        def counted(
            document: str, *options: object, _kind: str = kind.__name__, _parse=parse
        ) -> object:
            parsed[(_kind, document)] += 1
            return _parse(document, *options)

        monkeypatch.setattr(kind, "from_json", counted)
    documents = ActivityDocuments()
    facts = ActivityFactStore(_facts_path(path))
    owner = open_repository(
        path,
        cross_thread=True,
        admission=OperationAdmission(),
        activity_documents=documents,
    )
    try:
        validated = set(parsed)
        assert bool(validated) is (history == "covers")
        readers, _, _, close = open_field_effect_activity_readers(
            configuration, path, owner.authority, None, facts, documents
        )
        try:
            reader = cast("SQLiteMetadataReportRepository", readers._repository)
            assert _settled(reader)
            handed = _pages(reader)
        finally:
            close()
        state = facts.contents()
        assert state is not None and state.facts and not state.pending
        assert expected <= {kind for kind, _ in parsed}
        assert set(parsed.values()) == {1}
        # The oracle: a cold reader holding nothing projects the same pages.
        parsed.clear()
        cold = ActivityFactStore(_facts_path(path))
        control = open_repository(path, create=False, authority=owner.authority)
        try:
            control.configure_activity_page_reader(cold)
            control.initialize_activity_facts()
            assert _pages(control) == handed
            rebuilt = cold.contents()
            assert rebuilt is not None
            assert rebuilt.facts == state.facts and rebuilt.ordered == state.ordered
            assert expected <= {kind for kind, _ in parsed}
            assert validated <= set(parsed)
        finally:
            control.close()
    finally:
        owner.close()


def test_stop_returns_while_a_request_holds_the_cache_lock(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown never waits out a request's catch-up; the request finishes it."""
    _poll(monkeypatch)
    reader = _reader(ledger)
    activity = reader._field_effect_activity
    stop = threading.Event()
    thread = threading.Thread(
        target=reader.run_activity_fact_projector, args=(stop,), daemon=True
    )
    try:
        with activity._activity_page_cache_lock:
            thread.start()
            time.sleep(0.2)
            stop.set()
            started = time.monotonic()
            thread.join(2)
            assert not thread.is_alive()
            assert time.monotonic() - started < 1
    finally:
        stop.set()
        thread.join(10)
        reader.close()


def test_readiness_runs_inside_a_window_no_background_step_enters(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _poll(monkeypatch)
    window = threading.Lock()
    history = open_repository(
        ledger.path, create=False, authority=ledger.root.authority, cross_thread=True
    )
    permissions = open_repository(
        ledger.path, create=False, authority=ledger.root.authority, cross_thread=True
    )
    history.configure_activity_page_reader(
        ActivityFactStore(_facts_path(ledger.path)), readiness_window=window
    )
    permissions.configure_activity_page_reader(readiness_window=window)
    activity = history._field_effect_activity
    step = activity._activity_fact_step
    steps: list[float] = []

    def timed() -> None:
        steps.append(time.monotonic())
        step()

    monkeypatch.setattr(activity, "_activity_fact_step", timed)
    entered, release = threading.Event(), threading.Event()
    held: list[tuple[float, float]] = []

    def check(ready: bool | None) -> dict[str, object]:
        start = time.monotonic()
        entered.set()
        assert release.wait(10)
        held.append((start, time.monotonic()))
        return {"backup_ready": ready}

    reading = threading.Thread(
        target=permissions.field_effect_permission_readiness_snapshot, args=(check,)
    )
    reading.start()
    halt: Callable[[], None] | None = None
    try:
        assert entered.wait(10)
        halt = _projecting(history)
        time.sleep(0.2)
        assert steps == []
        release.set()
        reading.join(10)
        assert _settled(history)
        assert steps and all(at > held[0][1] for at in steps)
        assert _readiness(permissions) == _readiness(ledger.canonical)
        assert _pages(history) == _pages(ledger.canonical)
    finally:
        release.set()
        reading.join(10)
        if halt is not None:
            halt()
        history.close()
        permissions.close()


def test_a_cutover_hands_the_store_to_the_next_generation_exactly(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two generations overlap on one store; the first stops mid-catch-up."""
    _bound(monkeypatch, 2)
    _poll(monkeypatch)
    configuration = _configuration()
    first, _, _, close_first = open_field_effect_activity_readers(
        configuration, ledger.path, ledger.root.authority, None, ledger.store
    )
    activity = first._repository._field_effect_activity
    step = activity._activity_fact_step
    stepped = threading.Event()

    def observed() -> None:
        step()
        stepped.set()

    monkeypatch.setattr(activity, "_activity_fact_step", observed)
    for index in range(12):
        _record_decision(ledger.root, index)
    assert stepped.wait(15)
    second, _, _, close_second = open_field_effect_activity_readers(
        configuration, ledger.path, ledger.root.authority, None, ledger.store
    )
    try:
        close_first()
        borrower = cast("SQLiteMetadataReportRepository", second._repository)
        assert _settled(borrower)
        _assert_exact(borrower, ledger)
    finally:
        close_second()


def test_a_step_reads_no_authority_composition_binds_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step before binding projects exactly what a bound cold reader serves.

    Description authority is the one dependency composition binds after the
    reader opens. Unbound, it refuses an authored decision that a bound reader
    accepts, yet a store stepped to completion without it consults it nowhere,
    stays admitted, and serves the pages of a bound reader without a store.
    """

    repository, advice, binding, candidate, _ = _prepared(tmp_path)
    advice.admit(candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11)
    (document,) = repository._connection.execute(
        "SELECT document FROM automatic_description_decisions"
    ).fetchone()
    authored = AuthoredDescriptionDecision.from_json(document)
    path = tmp_path / "reports.sqlite"
    early = open_repository(path, create=False, authority=repository.authority)
    cold = open_repository(path, create=False, authority=repository.authority)
    try:
        activity = early._field_effect_activity
        unbound = activity._description_authority_value
        with pytest.raises(FieldEffectError, match="authority_binding"):
            unbound(authored)
        cold.description_advice_store().bind_identity(advice._identity)
        cold.description_advice_store().bind_settings(advice._settings)
        assert cold._field_effect_activity._description_authority_value(authored)
        consulted: list[object] = []

        def observed(decision: AuthoredDescriptionDecision) -> object:
            consulted.append(decision)
            return unbound(decision)

        monkeypatch.setattr(activity, "_description_authority_value", observed)
        facts = ActivityFactStore(_facts_path(path))
        early.configure_activity_page_reader(facts)
        for _ in range(8):
            activity._activity_fact_step()
            status = facts.status(activity._activity_fact_borrower)
            if status is not None and status.checked and not status.pending:
                break
        assert status is not None and status.checked and not status.pending
        head = facts.contents()
        assert head is not None
        assert "description_decision" in {kind for kind, _ in head.facts}
        pages = _early_pages(early)
        assert activity._activity_facts is facts
        assert consulted == []
        assert pages == _early_pages(cold)
        assert "Authored synthetic description." in json.dumps(pages, default=str)
    finally:
        cold.close()
        early.close()
        repository.close()


def test_the_projector_starts_only_after_composition_binds_authority(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[tuple[str, int]] = []
    bind = composition._bind_description_authority

    def bound(repository: object, review: object) -> None:
        bind(repository, review)  # type: ignore[arg-type]
        order.append(("bound", id(repository)))

    start = threading.Thread.start

    def started(thread: threading.Thread) -> None:
        if thread.name == "activity-fact-projector":
            order.append(("started", id(thread._target.__self__)))
        start(thread)

    monkeypatch.setattr(composition, "_bind_description_authority", bound)
    monkeypatch.setattr(threading.Thread, "start", started)
    history, _, _, close = open_field_effect_activity_readers(
        _configuration(),
        ledger.path,
        ledger.root.authority,
        None,
        ActivityFactStore(_facts_path(ledger.path)),
    )
    try:
        reader = id(history._repository)
        assert [entry for entry in order if entry[1] == reader] == [
            ("bound", reader),
            ("started", reader),
        ]
    finally:
        close()


def test_shutdown_stops_the_projector_before_its_admission_closes(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Close waits for the one step in progress, then nothing runs again."""
    _bound(monkeypatch, 2)
    _poll(monkeypatch)
    history, _, _, close = open_field_effect_activity_readers(
        _configuration(),
        ledger.path,
        ledger.root.authority,
        None,
        ActivityFactStore(_facts_path(ledger.path)),
    )
    repository = cast("SQLiteMetadataReportRepository", history._repository)
    activity = repository._field_effect_activity
    assert _settled(repository)
    step = activity._activity_fact_step
    entered, release = threading.Event(), threading.Event()
    calls: list[None] = []

    def blocking() -> None:
        calls.append(None)
        entered.set()
        assert release.wait(10)
        step()

    monkeypatch.setattr(activity, "_activity_fact_step", blocking)
    ledger.commit()
    assert entered.wait(10)
    admission = repository.operation_admission
    assert admission is not None
    closing = threading.Thread(target=close)
    closing.start()
    time.sleep(0.1)
    assert closing.is_alive() and not admission._closed
    release.set()
    closing.join(10)
    assert not closing.is_alive() and admission._closed
    assert len(calls) == 1
    assert not any(
        thread.name == "activity-fact-projector" and thread.is_alive()
        for thread in threading.enumerate()
    )


def test_a_stop_requested_while_the_projector_waits_takes_no_further_step(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _poll(monkeypatch)
    reader = _reader(ledger)
    activity = reader._field_effect_activity
    steps: list[None] = []
    monkeypatch.setattr(activity, "_activity_fact_step", lambda: steps.append(None))
    ledger.commit()
    stop = threading.Event()
    thread = threading.Thread(
        target=reader.run_activity_fact_projector, args=(stop,), daemon=True
    )
    try:
        with activity._activity_page_cache_lock:
            thread.start()
            time.sleep(0.1)
            stop.set()
        thread.join(10)
        assert not thread.is_alive()
        assert steps == []
    finally:
        stop.set()
        thread.join(10)
        reader.close()


def test_readiness_never_waits_for_a_request_holding_the_history_reader(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The projector never holds the window while it waits for the cache lock.

    Before the fix it took the window first, so readiness waited out the rest
    of whatever history request held the cache lock.
    """
    _poll(monkeypatch)
    history, permissions, _, close = open_field_effect_activity_readers(
        _configuration(),
        ledger.path,
        ledger.root.authority,
        None,
        ActivityFactStore(_facts_path(ledger.path)),
    )
    reader = cast("SQLiteMetadataReportRepository", history._repository)
    checker = cast("SQLiteMetadataReportRepository", permissions._repository)
    try:
        assert _settled(reader)
        held, release = threading.Event(), threading.Event()

        def request() -> None:
            with reader._field_effect_activity._activity_page_cache_lock:
                held.set()
                release.wait(10)

        holder = threading.Thread(target=request)
        holder.start()
        try:
            assert held.wait(10)
            ledger.commit()
            time.sleep(0.2)
            start = time.monotonic()
            assert _readiness(checker) == _readiness(ledger.canonical)
            assert time.monotonic() - start < 1.5
            assert holder.is_alive()
        finally:
            release.set()
            holder.join(10)
    finally:
        close()


def test_the_consent_read_never_waits_for_the_history_reader(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Library's notice reads the permission reader, which borrows no facts.

    Before #1236 it read an Activity page, so after a restart it waited for the
    whole catch-up a history request holds the cache lock for. Nor does it take
    the readiness window the two readers share. It states the
    same provider recovery Activity states, from the same store.
    """
    _poll(monkeypatch)
    recovery = ({"state": "dormant", "affected_count": 2, "next_eligible_at": None},)
    history, permissions, _, close = open_field_effect_activity_readers(
        _configuration(),
        ledger.path,
        ledger.root.authority,
        cast(
            "SQLiteProviderRecoveryStore",
            SimpleNamespace(activity_snapshot=lambda: recovery),
        ),
        ActivityFactStore(_facts_path(ledger.path)),
    )
    reader = cast("SQLiteMetadataReportRepository", history._repository)
    try:
        assert _settled(reader)
        page = history.activity()
        expected = {
            key: page[key]
            for key in (
                "backup_ready",
                "capabilities",
                "configured_libraries",
                "lapsed_consents",
                "paused",
                "waiting",
            )
        }
        held_for_recovery = cast("dict[str, int]", page["waiting"])["held_for_recovery"]
        assert held_for_recovery == len(cast("list[object]", page["suspensions"])) + 2
        held, release = threading.Event(), threading.Event()
        activity = reader._field_effect_activity
        # Readiness's window is shared by both readers; the consent read never
        # takes it, so neither a history request nor readiness delays it.
        borrowed = cast("SQLiteMetadataReportRepository", permissions._repository)
        assert (
            activity._readiness_window
            is borrowed._field_effect_activity._readiness_window
        )

        def request() -> None:
            with activity._activity_page_cache_lock, activity._readiness_window:
                held.set()
                release.wait(10)

        holder = threading.Thread(target=request)
        holder.start()
        try:
            assert held.wait(10)
            start = time.monotonic()
            assert permissions.activity_consent() == expected
            assert time.monotonic() - start < 1.5
            assert holder.is_alive()
        finally:
            release.set()
            holder.join(10)
    finally:
        close()


def test_readiness_and_stop_never_wait_for_a_request_holding_admission(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The projector never holds the window while it waits for admission.

    A request such as an Activity transition holds the history reader's
    admission without its cache lock. Before the fix the projector took the
    window and then waited for that admission inside it, so readiness waited
    out the request, and so did the projector's stop.
    """
    _poll(monkeypatch)
    history, permissions, _, close = open_field_effect_activity_readers(
        _configuration(),
        ledger.path,
        ledger.root.authority,
        None,
        ActivityFactStore(_facts_path(ledger.path)),
    )
    reader = cast("SQLiteMetadataReportRepository", history._repository)
    checker = cast("SQLiteMetadataReportRepository", permissions._repository)
    admission = reader.operation_admission
    assert admission is not None
    holder: threading.Thread | None = None
    release = threading.Event()
    try:
        assert _settled(reader)
        held = threading.Event()

        def request() -> None:
            with admission.enter():
                held.set()
                release.wait(10)

        holder = threading.Thread(target=request)
        holder.start()
        assert held.wait(10)
        ledger.commit()
        time.sleep(0.2)
        start = time.monotonic()
        assert _readiness(checker) == _readiness(ledger.canonical)
        assert time.monotonic() - start < 1.5
        # Closing drains the request's accepted turn, as for any request, but
        # the projector itself is gone at once.
        closing = threading.Thread(target=close)
        closing.start()
        deadline = time.monotonic() + 1.5
        while any(
            thread.name == "activity-fact-projector" and thread.is_alive()
            for thread in threading.enumerate()
        ):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert closing.is_alive() and holder.is_alive()
        release.set()
        closing.join(10)
        assert not closing.is_alive()
    finally:
        release.set()
        if holder is not None:
            holder.join(10)
        close()


def test_readiness_never_waits_behind_a_revision_probe(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The projector decides whether to step outside the readiness window.

    Its revision probe can wait out SQLite's busy timeout behind a writer, so it
    runs under the cache lock and admission alone, and the window is held for a
    step only.
    """
    _poll(monkeypatch)
    history, permissions, _, close = open_field_effect_activity_readers(
        _configuration(),
        ledger.path,
        ledger.root.authority,
        None,
        ActivityFactStore(_facts_path(ledger.path)),
    )
    reader = cast("SQLiteMetadataReportRepository", history._repository)
    checker = cast("SQLiteMetadataReportRepository", permissions._repository)
    activity = reader._field_effect_activity
    probe = activity._activity_projection_revision
    entered, release = threading.Event(), threading.Event()

    def busy() -> tuple[int, int]:
        if threading.current_thread().name == "activity-fact-projector":
            entered.set()
            release.wait(10)
        return probe()

    try:
        assert _settled(reader)
        monkeypatch.setattr(activity, "_activity_projection_revision", busy)
        assert entered.wait(10)
        start = time.monotonic()
        assert _readiness(checker) == _readiness(ledger.canonical)
        assert time.monotonic() - start < 1.5
    finally:
        release.set()
        close()


def test_a_locked_revision_probe_is_skipped_and_the_projector_continues(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A probe refused as locked behind a writer's lock is retried, not fatal."""
    _poll(monkeypatch)
    reader = _reader(ledger)
    activity = reader._field_effect_activity
    reader._connection.execute("PRAGMA busy_timeout=20")
    probe = activity._activity_projection_revision
    refused: list[str] = []

    def observed() -> tuple[int, int]:
        try:
            return probe()
        except FieldEffectError as error:
            refused.append(error.code)
            raise

    monkeypatch.setattr(activity, "_activity_projection_revision", observed)
    halt = _projecting(reader)
    writer = sqlite3.connect(ledger.path, isolation_level=None)
    try:
        assert _settled(reader)
        writer.execute("BEGIN EXCLUSIVE")
        deadline = time.monotonic() + 10
        while not refused:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        writer.execute("ROLLBACK")
        assert set(refused) == {"persistence"}
        ledger.commit()
        assert _settled(reader)
        _assert_exact(reader, ledger)
    finally:
        if writer.in_transaction:
            writer.execute("ROLLBACK")
        writer.close()
        halt()
        reader.close()


def test_both_readers_of_a_generation_share_one_window_and_one_store(
    ledger: _Ledger,  # noqa: F811
) -> None:
    history, permissions, _, close = open_field_effect_activity_readers(
        _configuration(),
        ledger.path,
        ledger.root.authority,
        None,
        ActivityFactStore(_facts_path(ledger.path)),
    )
    try:
        first = history._repository._field_effect_activity
        second = permissions._repository._field_effect_activity
        assert first._readiness_window is second._readiness_window
        assert first._documents is second._documents
    finally:
        close()
    _, other, _, close_other = open_field_effect_activity_readers(
        _configuration(),
        ledger.path,
        ledger.root.authority,
        None,
        ActivityFactStore(_facts_path(ledger.path)),
    )
    try:
        third = other._repository._field_effect_activity
        assert third._readiness_window is not second._readiness_window
    finally:
        close_other()


def test_the_projector_steps_as_background_work(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _poll(monkeypatch)
    history, _, _, close = open_field_effect_activity_readers(
        _configuration(),
        ledger.path,
        ledger.root.authority,
        None,
        ActivityFactStore(_facts_path(ledger.path)),
    )
    repository = cast("SQLiteMetadataReportRepository", history._repository)
    activity = repository._field_effect_activity
    admission = repository.operation_admission
    assert admission is not None
    # A step already entered before the patch could read past the commit
    # below and settle it unobserved, so the projector starts idle.
    assert _settled(repository)
    step = activity._activity_fact_step
    classes: list[object] = []

    def observed() -> None:
        classes.append(admission._classification.get(None))
        step()

    monkeypatch.setattr(activity, "_activity_fact_step", observed)
    try:
        ledger.commit()
        assert _settled(repository)
        assert classes and set(classes) == {"background"}
    finally:
        close()


def _projector_lines(text: str) -> list[dict[str, object]]:
    """The projector's stderr lines, each one JSON object of closed fields."""
    events = []
    for line in text.splitlines():
        if not line.startswith('{"'):
            continue
        event = json.loads(line)
        if event.get("event") == "activity_projector":
            assert set(event) <= {"code", "error", "event", "level"}
            events.append(event)
    return events


def _events(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return _projector_lines(capsys.readouterr().err)


def test_projector_events_are_bounded_lines_that_never_raise(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFO events reach stderr without `logging`, and a value cannot (#1304)."""
    field_effect_activity.activity_projector_event("stopped")
    field_effect_activity.activity_projector_event(
        "unexpected", level="warning", error="/private/path secret"
    )
    assert capsys.readouterr().err == (
        '{"code":"stopped","event":"activity_projector","level":"info"}\n'
        '{"code":"unexpected","error":null,"event":"activity_projector",'
        '"level":"warning"}\n'
    )

    class Unwritable:
        def write(self, text: str) -> int:
            raise OSError("closed")

    monkeypatch.setattr("sys.stderr", Unwritable())
    field_effect_activity.activity_projector_event("stopped")


def test_an_unexpected_projector_failure_is_logged_without_its_values(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _poll(monkeypatch)
    reader = _reader(ledger)
    activity = reader._field_effect_activity

    def failing() -> None:
        raise RuntimeError("/private/library/path secret")

    monkeypatch.setattr(activity, "_activity_fact_step", failing)
    ledger.commit()
    stop = threading.Event()
    thread = threading.Thread(target=reader.run_activity_fact_projector, args=(stop,))
    try:
        thread.start()
        thread.join(10)
        assert not thread.is_alive()
        captured = capsys.readouterr().err
        assert _projector_lines(captured) == [
            {
                "code": "unexpected",
                "error": "RuntimeError",
                "event": "activity_projector",
                "level": "warning",
            }
        ]
        assert "secret" not in captured and "Traceback" not in captured
        # Requests still catch up themselves.
        assert _pages(reader) == _pages(ledger.canonical)
    finally:
        stop.set()
        thread.join(10)
        reader.close()


def test_a_stopped_projector_logs_its_exit(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _poll(monkeypatch)
    reader = _reader(ledger)
    try:
        _projecting(reader)()
        assert _events(capsys) == [
            {"code": "stopped", "event": "activity_projector", "level": "info"}
        ]
    finally:
        reader.close()


def test_close_waits_out_the_step_in_progress_past_its_join_bound(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The join bound only warns; closing admission waits for the step's lease.

    The step blocks inside its real admitted read, so close logs the overrun,
    keeps waiting while that one step runs, and returns once it ends.
    """
    _poll(monkeypatch)
    monkeypatch.setattr(composition, "_ACTIVITY_PROJECTOR_JOIN_SECONDS", 0.1)
    history, _, _, close = open_field_effect_activity_readers(
        _configuration(),
        ledger.path,
        ledger.root.authority,
        None,
        ActivityFactStore(_facts_path(ledger.path)),
    )
    repository = cast("SQLiteMetadataReportRepository", history._repository)
    admission = repository.operation_admission
    assert admission is not None
    assert _settled(repository)
    entered, release = threading.Event(), threading.Event()
    refresh = ActivityFactStore.refresh

    def blocking(store: ActivityFactStore, *args: object, **kwargs: object) -> object:
        if threading.current_thread().name == "activity-fact-projector":
            entered.set()
            release.wait(10)
        return refresh(store, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ActivityFactStore, "refresh", blocking)
    ledger.commit()
    assert entered.wait(10)
    assert admission._active is not None
    capsys.readouterr()
    closing = threading.Thread(target=close)
    closing.start()
    try:
        deadline = time.monotonic() + 5
        while not (events := _events(capsys)):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        time.sleep(0.2)
        assert closing.is_alive()
        assert admission._closed and admission._active is not None
        released = time.monotonic()
        release.set()
        closing.join(5)
        assert not closing.is_alive()
        assert time.monotonic() - released < 1
        assert admission._active is None
        deadline = time.monotonic() + 5
        while len(events) < 2:
            assert time.monotonic() < deadline
            events += _events(capsys)
            time.sleep(0.01)
        timeout, stopped = events
        assert {"code": "join_timeout", "level": "warning"}.items() <= timeout.items()
        assert stopped == {
            "code": "stopped",
            "event": "activity_projector",
            "level": "info",
        }
    finally:
        release.set()
        closing.join(10)


def test_close_returns_promptly_when_no_step_is_in_progress(
    ledger: _Ledger,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    history, _, _, close = open_field_effect_activity_readers(
        _configuration(),
        ledger.path,
        ledger.root.authority,
        None,
        ActivityFactStore(_facts_path(ledger.path)),
    )
    assert _settled(cast("SQLiteMetadataReportRepository", history._repository))
    capsys.readouterr()
    started = time.monotonic()
    close()
    assert time.monotonic() - started < 1
    assert _events(capsys) == [
        {"code": "stopped", "event": "activity_projector", "level": "info"}
    ]


def test_every_readiness_check_is_fresh(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader = _reader(ledger)
    activity = reader._field_effect_activity
    check = activity._fresh_database_quick_check
    checks: list[None] = []

    def counted() -> tuple[object, ...] | None:
        checks.append(None)
        return check()

    monkeypatch.setattr(activity, "_fresh_database_quick_check", counted)
    try:
        for expected in range(1, 4):
            assert _readiness(reader) == _readiness(ledger.canonical)
            assert len(checks) == expected
    finally:
        reader.close()


def _swept(
    activity: field_effect_activity.SQLiteFieldEffectActivityRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[int, object]]:
    """Record the thread of each row slice re-read and each event rendered."""
    work: list[tuple[int, object]] = []
    reverify = activity_facts._reverify
    project = activity._project_activity_facts

    def reread(*arguments: object) -> object:
        work.append((threading.get_ident(), "rows"))
        return reverify(*arguments)  # type: ignore[arg-type]

    def rendered(candidates: set[Candidate]) -> dict[Candidate, ActivityFact]:
        work.extend((threading.get_ident(), candidate) for candidate in candidates)
        return project(candidates)

    monkeypatch.setattr(activity_facts, "_reverify", reread)
    monkeypatch.setattr(activity, "_project_activity_facts", rendered)
    return work


def _paid(store: ActivityFactStore, timeout: float = 30) -> bool:
    """Wait until the projector has taken every slice that reads owe."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not store.owed:
            return True
        time.sleep(0.005)
    return False


def test_a_request_leaves_the_rolling_sweep_to_the_projector(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unchanged read re-reads no row and renders no event on its own
    thread; the projector takes as many slices as the reads owe, and none once
    they are paid. Once it has ended, a read takes its own slice (#3069)."""
    monkeypatch.setattr(field_effect_activity, "_ACTIVITY_PROJECTOR_POLL_SECONDS", 0.05)
    reader = _reader(ledger)
    activity = reader._field_effect_activity
    request = threading.get_ident()
    halt = _projecting(reader)
    try:
        assert _settled(reader)
        published = ledger.snapshot()
        work = _swept(activity, monkeypatch)
        for _ in range(6):
            assert _pages(reader) == _pages(ledger.canonical)
        assert _paid(ledger.store)
        assert work and all(thread != request for thread, _ in work)
        assert {event for _, event in work} >= published.facts.keys()
        assert ledger.snapshot().version == published.version
        # Nothing is owed, so an idle library costs no sweep.
        work.clear()
        time.sleep(0.5)
        assert not work
    finally:
        halt()
    try:
        _page(reader)
        assert {thread for thread, _ in work} == {request}
        assert len(work) > 1 and not ledger.store.owed
        _assert_exact(reader, ledger)
    finally:
        reader.close()


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE facts_order SET search=CAST('zzz-tampered' AS BLOB)",
        "DELETE FROM facts_order",
    ],
    ids=["changed", "removed"],
)
def test_the_projector_finds_a_changed_fact_within_one_lap_of_reads(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """The sweep's bound still counts reads, whichever thread pays (#3069)."""
    monkeypatch.setattr(field_effect_activity, "_ACTIVITY_PROJECTOR_POLL_SECONDS", 0.05)
    reader = _reader(ledger)
    halt = _projecting(reader)
    try:
        assert _settled(reader)
        exact = ledger.snapshot().facts
        with sqlite3.connect(ledger.store._path) as raw:
            raw.execute(
                change + " WHERE (kind,identity)=(SELECT kind,identity "
                "FROM facts_order ORDER BY occurred_at DESC LIMIT 1)"
            )
        raw.close()
        assert ledger.snapshot().facts != exact
        for _ in range(len(exact) // activity_facts._RERENDER_FACTS + 2):
            _page(reader)
        assert _paid(ledger.store)
        assert ledger.snapshot().facts == exact
        _assert_exact(reader, ledger)
    finally:
        halt()
        reader.close()


def test_a_sweep_step_past_its_time_leaves_the_rest_of_its_slice_owed(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step holds the reader for its time and one event at most, and the
    steps after it render each other event once in a lap (#3069)."""
    reader = _reader(ledger)
    activity = reader._field_effect_activity
    reader.initialize_activity_facts()
    _page(reader)
    try:
        events = sorted(ledger.snapshot().facts)
        activity._activity_projecting = True
        ledger.store._facts_after = None
        work = _swept(activity, monkeypatch)
        slices = len(events) // activity_facts._RERENDER_FACTS + 1
        for _ in range(slices):
            _page(reader)
        assert not work
        assert ledger.store.owed == slices * activity_facts._RERENDER_FACTS
        lap: list[object] = []
        while ledger.store.owed:
            work.clear()
            activity._activity_fact_step(0.0)
            rendered = [event for _, event in work if event != "rows"]
            assert len(rendered) <= 1
            lap += rendered
        assert lap == events
        _assert_exact(reader, ledger)
    finally:
        activity._activity_projecting = False
        reader.close()


def test_the_projector_coalesces_commits_and_backs_off_a_stalled_catch_up(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _bound(monkeypatch, 1)
    monkeypatch.setattr(field_effect_activity, "_ACTIVITY_PROJECTOR_POLL_SECONDS", 0.1)
    monkeypatch.setattr(
        field_effect_activity, "_ACTIVITY_PROJECTOR_COALESCE_SECONDS", 0.5
    )
    reader = _reader(ledger)
    activity = reader._field_effect_activity
    step = activity._activity_fact_step
    steps: list[float] = []

    def counted(*sweep: float) -> None:
        steps.append(time.monotonic())
        step(*sweep)

    monkeypatch.setattr(activity, "_activity_fact_step", counted)
    halt = _projecting(reader)
    try:
        assert _settled(reader)
        # Commits every 20 ms for 1.5 s: at most one refresh per coalescing
        # period, where a refresh per commit would be about 75.
        steps.clear()
        end = time.monotonic() + 1.5
        while time.monotonic() < end:
            ledger.commit()
            time.sleep(0.02)
        assert len(steps) <= 4
        # Once commits pause, one quiet poll brings it current.
        assert _settled(reader, 2)
        _assert_exact(reader, ledger)
        # A catch-up whose steps stop shrinking what is pending backs off to
        # the poll interval instead of stepping every gap.
        monkeypatch.setattr(activity, "_activity_fact_step", lambda *_: steps.append(0))
        _pretend(activity, lambda: 1)
        steps.clear()
        time.sleep(1.0)
        assert 4 <= len(steps) <= 4 + 12
    finally:
        halt()
        reader.close()


def test_a_step_skipped_for_a_busy_window_is_not_a_stalled_step(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retries refused by the readiness window never count towards backing off.

    While candidates are pending, the window refuses more retries than the
    stall guard allows. The first step after it frees, which does not shrink
    what is pending, still waits only the gap: a skipped step is not a stall.
    """
    reader = _reader(ledger)
    activity = reader._field_effect_activity
    log: list[object] = []
    changed = threading.Condition()

    def note(entry: object) -> None:
        with changed:
            log.append(entry)
            changed.notify_all()

    def until(predicate: Callable[[], bool]) -> None:
        with changed:
            assert changed.wait_for(predicate, timeout=10)

    class Window:
        busy = False

        def __init__(self) -> None:
            self._lock = threading.Lock()

        def acquire(self, blocking: bool = True) -> bool:
            if self.busy:
                note("refused")
                return False
            return self._lock.acquire(blocking)

        def release(self) -> None:
            self._lock.release()

    class Stop(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            note(timeout)
            return super().wait(timeout)

    pending = {("stuck", str(index)) for index in range(10)}
    shrinking = True

    def publish() -> None:
        pass

    _pretend(activity, lambda: len(pending))

    def step() -> None:
        # A step after new commits can leave more pending than before it.
        if shrinking:
            pending.pop()
        else:
            pending.add(("stuck", str(len(pending) + 100)))
        publish()
        note("step")

    window = Window()
    monkeypatch.setattr(activity, "_activity_fact_step", step)
    monkeypatch.setattr(activity, "_readiness_window", window)
    publish()
    stop = Stop()
    thread = threading.Thread(
        target=reader.run_activity_fact_projector, args=(stop,), daemon=True
    )
    thread.start()
    try:
        until(lambda: log.count("step") >= 2)
        window.busy = True
        until(
            lambda: (
                log.count("refused")
                > field_effect_activity._ACTIVITY_CATCH_UP_STALLS + 1
            )
        )
        shrinking = False
        with changed:
            freed = len(log)
            window.busy = False
        until(lambda: "step" in log[freed:] and type(log[-1]) is float)
        after = log[freed:]
        resumed = after[after.index("step") + 1 :]
        gap = field_effect_activity._ACTIVITY_PROJECTOR_GAP_SECONDS
        assert next(entry for entry in resumed if type(entry) is float) == gap
        assert {entry for entry in log[:freed] if type(entry) is float} == {gap}
    finally:
        stop.set()
        thread.join(10)
        assert not thread.is_alive()
        reader.close()


@pytest.mark.parametrize("mode", [None, FirstBootMode.INITIALIZE_SETUP])
def test_a_store_root_hands_what_it_validated_to_its_activity_readers(
    tmp_path: Path, mode: FirstBootMode | None
) -> None:
    """An ordinary store root validates into the store its generations reuse."""

    class Stop(Exception):
        pass

    seen: dict[str, object] = {}

    def opened(*_args: object, **kwargs: object) -> object:
        seen["root"] = kwargs["activity_documents"]
        # The control connection serves no browse read (#2116).
        assert "request_cache" not in kwargs
        if mode is not None:
            raise Stop
        return Mock(activity_documents=kwargs["activity_documents"])

    def activation(*_args: object, **kwargs: object) -> object:
        seen["activation"] = kwargs["activity_documents"]
        return Mock()

    bootstrap = ReviewBootstrap(
        schema_version=REVIEW_BOOTSTRAP_SCHEMA,
        tls_certificate_file="/synthetic/certificate",
        tls_private_key_file="/synthetic/private-key",
        canonical_origin="https://library.invalid",
    )
    with (
        patch.object(
            composition, "load_configuration_file", side_effect=FileNotFoundError
        ),
        patch.object(composition, "resolve_review_bootstrap", return_value=bootstrap),
        patch.object(
            composition,
            "open_review_tls_identity",
            return_value=nullcontext(None),
        ),
        patch.object(composition, "open_repository", side_effect=opened),
        patch.object(composition, "_StoreRuntimeActivation", side_effect=activation),
        patch.object(composition, "compose_store_runtime_generation", side_effect=Stop),
        pytest.raises(Stop),
    ):
        composition.run_review_server(
            tmp_path / "config.json",
            tmp_path / "application.sqlite3",
            tmp_path / "catalogue.sqlite3",
            tmp_path / "artifacts",
            "127.0.0.1",
            18444,
            first_boot_mode=mode,
        )
    if mode is None:
        assert type(seen["root"]) is ActivityDocuments
        assert seen["activation"] is seen["root"]
    else:
        assert seen == {"root": None}


@pytest.mark.parametrize("activated", [True, False])
def test_a_store_generation_reuses_its_activations_documents(
    tmp_path: Path, activated: bool
) -> None:
    """The worker and case reads share the process store across cutovers (#2115)."""

    class Stop(Exception):
        pass

    seen: dict[str, object] = {}

    def opened(*_args: object, **kwargs: object) -> object:
        seen.update(kwargs)
        raise Stop

    documents = ActivityDocuments()
    activation = SimpleNamespace(activity_documents=documents)
    (tmp_path / "private").mkdir(mode=0o700)
    with (
        patch.object(composition, "open_repository", side_effect=opened),
        pytest.raises(Stop),
    ):
        composition.compose_store_runtime_generation(
            cast("ReviewBootstrap", Mock()),
            tmp_path / "application.sqlite3",
            tmp_path / "catalogue.sqlite3",
            tmp_path / "artifacts",
            repository_authority=object(),
            operation_admission=OperationAdmission(),
            activation=cast("composition._StoreRuntimeActivation", activation)
            if activated
            else None,
        )
    assert seen["activity_documents"] is (documents if activated else None)
    assert seen["request_cache"] is True


def test_a_file_root_holds_one_store_for_the_process(tmp_path: Path) -> None:
    """File mode creates the store its root and Activity readers share (#2115)."""

    class Stop(Exception):
        pass

    seen: dict[str, object] = {}

    def opened(*_args: object, **kwargs: object) -> object:
        seen["root"] = kwargs["activity_documents"]
        seen["request_cache"] = kwargs["request_cache"]
        return Mock()

    def readers(*_args: object, **kwargs: object) -> object:
        seen["readers"] = kwargs.get("documents")
        raise Stop

    review = SimpleNamespace(
        tls_certificate_file=None,
        tls_private_key_file=None,
        diagnostic_timings_enabled=False,
        owner_password_hash_file="/synthetic/owner.hash",
    )
    configuration = SimpleNamespace(
        review=review, connections=(), providers=(), libraries=("books",)
    )
    (tmp_path / "private").mkdir(mode=0o700)
    # Everything between the root and its Activity readers is a stand-in.
    stand_ins = {
        name: Mock()
        for name in (
            "CoverArtifactStore",
            "open_catalogue",
            "_open_review_session_store",
            "batch_catalogue_fingerprint",
            "_load_batch_credentials",
            "file_settings_projection",
            "FileOwnerSettingsRepository",
            "OwnerSettingsOperations",
            "load_owner_password_binding",
            "SQLiteProviderRecoveryStore",
            "_compose_reviewer_access",
            "_provider_pacers",
            "create_review_pipeline",
            "compose_continuous_guarded_application",
            "_compose_cover_considerations",
        )
    }
    with (
        patch.object(
            composition, "load_configuration_file", return_value=configuration
        ),
        patch.multiple(composition, **stand_ins),
        patch.object(composition, "open_repository", side_effect=opened),
        patch.object(
            composition, "open_field_effect_activity_readers", side_effect=readers
        ),
        pytest.raises(Stop),
    ):
        composition.run_review_server(
            tmp_path / "config.json",
            tmp_path / "application.sqlite3",
            tmp_path / "catalogue.sqlite3",
            tmp_path / "artifacts",
            "127.0.0.1",
            18444,
        )
    assert type(seen["root"]) is ActivityDocuments
    assert seen["readers"] is seen["root"]
    assert seen["request_cache"] is True


def _whole_history(repository: SQLiteMetadataReportRepository) -> object:
    return _outcome(
        lambda: repository.field_effect_activity_page(
            search=None, event_type="all", occurred_after=0, page=1, page_size=25
        )
    )


def test_a_proposal_row_unlike_its_cases_bytes_is_parsed_on_its_own(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A case's proposal set stands in only for that case's exact bytes."""
    environment = cast("_EffectEnvironment", request.getfixturevalue("effects"))
    report, category, option, _ = _automatic_no_change_inputs("exact_title")
    assert _automatic_decisions(environment, report, category, option, qualified=True)
    owner = environment.repository
    proposal_set_id, document = owner._connection.execute(
        "SELECT proposal.proposal_set_id,proposal.document FROM automatic_decisions "
        "decision JOIN review_cases review USING(review_case_id) "
        "JOIN proposal_sets proposal USING(proposal_set_id) LIMIT 1"
    ).fetchone()
    tampered = document + " "
    owner._connection.execute("DROP TRIGGER proposal_sets_no_update")
    owner._connection.execute(
        "UPDATE proposal_sets SET document=? WHERE proposal_set_id=?",
        (tampered, proposal_set_id),
    )
    owner._connection.commit()
    parsed: list[str] = []
    parse = ProposalSet.from_json

    def counted(value: str) -> ProposalSet:
        parsed.append(value)
        return parse(value)

    monkeypatch.setattr(ProposalSet, "from_json", counted)
    reader = open_repository(
        environment.database_path, create=False, authority=owner.authority
    )
    try:
        reader.configure_activity_page_reader(
            ActivityFactStore(_facts_path(environment.database_path))
        )
        reader.initialize_activity_facts()
        refused = _whole_history(reader)
    finally:
        reader.close()
    assert tampered in parsed
    # It refuses exactly as the cold canonical path does.
    assert refused == _whole_history(owner)
    assert refused == ("refused", FieldEffectError, "persistence")


def _held_first_read(
    monkeypatch: pytest.MonkeyPatch, order: list[str]
) -> tuple[threading.Event, threading.Event]:
    """Hold the projector's read open once entered, as a long first witness does."""
    entered, release = threading.Event(), threading.Event()
    refresh = ActivityFactStore.refresh

    def held(store: ActivityFactStore, *args: object, **kwargs: object) -> object:
        if threading.current_thread().name == "activity-fact-projector":
            order.append("step")
            entered.set()
            release.wait(30)
        return refresh(store, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(ActivityFactStore, "refresh", held)
    return entered, release


def test_the_projector_steps_only_after_its_generation_is_admitted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Alignment commits before the projector's first read (#2122).

    A first full witness longer than the busy timeout once held its read
    across admission, so Book matching alignment failed as locked and the
    store never started.
    """
    _poll(monkeypatch)
    order: list[str] = []
    entered, release = _held_first_read(monkeypatch, order)
    align = SQLiteMetadataReportRepository.align_book_matching
    waited: list[bool] = []

    def aligning(
        repository: SQLiteMetadataReportRepository, *args: object, **kwargs: object
    ) -> None:
        order.append("align")
        # Long enough for an ungated projector to enter its first read.
        waited.append(entered.wait(1))
        try:
            align(repository, *args, **kwargs)  # type: ignore[arg-type]
        finally:
            release.set()

    monkeypatch.setattr(SQLiteMetadataReportRepository, "align_book_matching", aligning)
    with quiet_store_runtime(tmp_path, 1) as runtime:
        runtime.start()
        assert waited == [False]
        assert entered.wait(10)
        assert order[:2] == ["align", "step"]


def test_an_unadmitted_projector_takes_no_step_and_stops_at_once(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Waiting for admission it takes no lock, lease, window or read (#2122)."""
    _poll(monkeypatch)
    reader = _reader(ledger)
    activity = reader._field_effect_activity
    leases: list[None] = []
    lease = activity._operation_lease

    def leased() -> object:
        leases.append(None)
        return lease()

    monkeypatch.setattr(activity, "_operation_lease", leased)
    steps: list[None] = []
    monkeypatch.setattr(activity, "_activity_fact_step", lambda: steps.append(None))
    ledger.commit()
    stop, admitted = threading.Event(), threading.Event()
    thread = threading.Thread(
        target=reader.run_activity_fact_projector, args=(stop, admitted), daemon=True
    )
    try:
        thread.start()
        time.sleep(0.2)
        assert activity._readiness_window.acquire(blocking=False)
        activity._readiness_window.release()
        capsys.readouterr()
        stopped = time.monotonic()
        stop.set()
        thread.join(1)
        assert not thread.is_alive()
        assert time.monotonic() - stopped < 0.5
        assert (steps, leases) == ([], [])
        assert _events(capsys) == [
            {"code": "stopped", "event": "activity_projector", "level": "info"}
        ]
    finally:
        stop.set()
        thread.join(10)
        reader.close()


def test_a_generation_never_admitted_stops_its_projector_without_a_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed alignment leaves no projector behind, nor any step it took."""
    _poll(monkeypatch)
    order: list[str] = []
    _held_first_read(monkeypatch, order)
    failure = MetadataReportError("book matching alignment failed")

    def failing(*_args: object, **_kwargs: object) -> None:
        # Long enough for an ungated projector to step.
        time.sleep(0.2)
        raise failure

    monkeypatch.setattr(SQLiteMetadataReportRepository, "align_book_matching", failing)
    with quiet_store_runtime(tmp_path, 1) as runtime:
        capsys.readouterr()
        started = time.monotonic()
        with pytest.raises(MetadataReportError) as raised:
            runtime.start()
        assert raised.value is failure
        assert time.monotonic() - started < 5
        assert order == []
        assert not any(
            thread.name == "activity-fact-projector" and thread.is_alive()
            for thread in threading.enumerate()
        )
        assert _events(capsys) == [
            {"code": "stopped", "event": "activity_projector", "level": "info"}
        ]
