"""Preparation never leaves a write waiting on a case it moved past (#1658).

A write staled only by a lost connection waits for its library and is planned
again into the same plan (#1402, #1415). Preparation moves a work off its case
when a rescan supersedes or retires it, when the work leaves the library or is
no longer eligible, and when it readmits a lineage an activation left retired
as another case or as none. A case left behind returns only as a new episode,
whose authority none of the old plans carries, so the write would wait for
good. Preparation therefore closes it in the transaction that admits or retires
the work, with a cover's cleanup. A write on the work's current case, including
one that returned as itself, keeps waiting and is still written once. A
scheduled search that changes nothing moves the work past nothing, and one
that changes the proposals, or read a book link the owner changed while it was
queued, moves on exactly as a requested refresh does (ADR-0102).

The field cases drive the real preparation harness of
`tests/support/prepared_library.py`; the cover cases build the same pipeline
over the real owner cover decision of `tests/support/waiting_cover_lane.py`.

A work the library lists several books' files under leaves its case in the
discovery that finds them, with other works still queued, and nothing decided
for it is sent after that (#1344, the ADR-0031 amendment).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    RESEARCH_INTERVAL_SECONDS,
    mark_preparation_work_fresh,
    next_research_slot,
)
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.field_effects import (
    GuardedApplicationError,
    TargetEffectResult,
    TargetServiceUnavailable,
)
from mechanical_librarian.application.review_pipeline import (
    PipelineAction,
    ReviewPipelineError,
    ReviewPipelineRepository,
    ReviewPreparationPipeline,
)
from mechanical_librarian.domain.field_effect import (
    FieldEffectOperation,
    FieldEffectPlan,
)
from mechanical_librarian.domain.metadata_policy import MetadataPolicyProfile
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalSet,
    admitted_source_records,
    evaluate_report,
)
from mechanical_librarian.domain.review_case import ReviewAdmissionResult
from tests.support.author_evidence import author_report
from tests.support.owner_field_record import hold_root
from tests.support.owner_links import WORK_LINK, read_under, set_link
from tests.support.owner_values import rewritten
from tests.support.prepared_library import PRODUCER as _PRODUCER
from tests.support.prepared_library import Library as _Library
from tests.support.prepared_library import library as library
from tests.support.prepared_library import prepared
from tests.support.prepared_library import preview_library as preview_library
from tests.support.record_lookups import _Hardcover, _hc_book
from tests.support.record_lookups import _prepare as _record_prepare
from tests.support.record_lookups import _store as _record_store
from tests.support.review_cases import _restamped
from tests.support.waiting_cover_lane import (
    _cleanup,
    _CoverLane,
    _signals,
    _waiting_cover,
)
from tests.support.waiting_cover_lane import cover as cover
from tests.support.waiting_writes import (
    _CLOSED,
    _activate_cover_policy,
    _cover_case,
    _cover_lane,
    _reopen_fields,
)
from tests.support.waiting_writes import FieldLane as _FieldLane
from tests.support.waiting_writes import decision_plans as _decision_plans
from tests.support.waiting_writes import owner_decision_id as _owner_decision_id

_WAITING = ("stale", "connection")

_WRITE_RECOVERING = {
    ("automatic_recovery", "in_progress"),
    ("automatic_recovery", "reconciliation"),
}


def _entry(
    connection: str,
    library: str,
    item: str,
    file_identity: str,
    updated_at: int,
    classification: str = "singular-supported",
) -> CatalogueEntry:
    """The work as the library lists it; a later listing reads it renamed, so
    its source changed and preparation extracts it again."""
    return CatalogueEntry(
        connection,
        library,
        "lib-1",
        item,
        updated_at,
        "Synthetic work" if updated_at == 1 else "Another title",
        ("Ada Example",),
        True,
        False,
        classification,
        file_identity,
        "/book.epub",
        "epub",
        "books",
    )


def _discover(
    repository: SQLiteMetadataReportRepository,
    entries: tuple[CatalogueEntry, ...],
    at: int,
    generation: int,
) -> None:
    """Complete the queued discovery with what the library now lists."""
    discovery = repository.claim_review_pipeline_action(at)
    assert discovery is not None
    assert discovery.stage == "discovery"
    repository.complete_review_discovery(discovery, generation, "a" * 64, entries, at)


def _absent(
    repository: SQLiteMetadataReportRepository,
    entries: tuple[CatalogueEntry, ...],
    at: int,
) -> None:
    """Two discoveries agree the work is gone or ineligible, and the scan's
    completing claim retires it, as preparation confirms an absence."""
    connection, library, _ = _target(repository)
    repository.request_review_scan(connection, library, "lib-1", _PRODUCER, at)
    _discover(repository, entries, at + 1, 2)
    assert repository.claim_review_pipeline_action(at + 2) is None
    _discover(repository, entries, at + 3, 3)
    assert repository.claim_review_pipeline_action(at + 4) is None


def _target(repository: SQLiteMetadataReportRepository) -> tuple[str, str, str]:
    row = repository._connection.execute(
        "SELECT connection_name,library_name,item_id FROM current_review_case_lineages"
    ).fetchone()
    return cast(tuple[str, str, str], row)


def _transitions(
    repository: SQLiteMetadataReportRepository,
) -> list[tuple[object, ...]]:
    return repository._connection.execute(
        "SELECT actor,kind,from_review_case_id,to_review_case_id "
        "FROM review_case_transitions ORDER BY checkpoint"
    ).fetchall()


def _rescan(library: _Library, at: int) -> None:
    """The work changed in the library, so a rescan prepares it again."""
    library.root.request_review_scan("primary", "ebooks", "lib-1", _PRODUCER, at)
    _discover(
        library.root,
        (_entry("primary", "ebooks", "item-1", library.report.file.identity, 2),),
        at + 1,
        2,
    )
    library.now[0] = at + 2
    library.drain()


def _publish_successor(
    repository: ReviewPipelineRepository, report: MetadataReport
) -> None:
    """Publish ``report`` as the work's current report, as a re-extraction
    that reads the work changed does."""
    concrete = cast(SQLiteMetadataReportRepository, repository)
    target = report.target
    current = concrete._connection.execute(
        "SELECT report_id FROM current_metadata_reports WHERE connection_name=? "
        "AND library_name=? AND item_id=?",
        (target.connection, target.library, target.item),
    ).fetchone()
    concrete.publish(report, lambda: True, None if current is None else current[0])


def _publishing(
    report: MetadataReport,
) -> Callable[[ReviewPipelineRepository, PipelineAction, bool], tuple[str, bool]]:
    def extract(
        repository: ReviewPipelineRepository, _: PipelineAction, __: bool
    ) -> tuple[str, bool]:
        _publish_successor(repository, report)
        return report.report_id, False

    return extract


def _assert_field_closed(
    library: _Library, lane: _FieldLane, decision_id: str, waiting_id: str
) -> None:
    assert _decision_plans(library.root, decision_id) == [(waiting_id, *_CLOSED)]
    assert decision_id not in library.pending()
    # The closed write no longer recovers; the lost connection's own
    # hold still shows as `write_connection` (#2208).
    assert not _WRITE_RECOVERING & set(_signals(library.root))
    assert (waiting_id, "superseded") in lane.waiting_rows()
    assert (waiting_id, "stale") not in lane.waiting_rows()
    lane.reconnect()
    assert _decision_plans(library.root, decision_id) == [(waiting_id, *_CLOSED)]
    assert lane.sent == []


def _waiting_field(library: _Library, tmp_path: Path) -> tuple[str, str, _FieldLane]:
    decision_id = _owner_decision_id(library)
    lane = _FieldLane(library, tmp_path)
    library.now[0] = 13
    waiting_id = lane.wait(library, decision_id)
    assert ("automatic_recovery", "in_progress") in _signals(library.root)
    return decision_id, waiting_id, lane


def test_a_rescan_that_replaces_the_case_closes_a_waiting_field_write(
    library: _Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    decision_id, waiting_id, lane = _waiting_field(library, tmp_path)
    case_before = library.case_id()
    monkeypatch.setattr(
        library.pipeline,
        "_extract",
        _publishing(rewritten(library.report, title="Another title")),
    )

    _rescan(library, 20)

    case_after = library.case_id()
    assert case_after != case_before
    assert _transitions(library.root)[-1] == (
        "review-admission-v1",
        "superseded",
        case_before,
        case_after,
    )
    _assert_field_closed(library, lane, decision_id, waiting_id)
    _reopen_fields(library, tmp_path)


def _pass(lane: _FieldLane, library: _Library) -> None:
    """One later pass of the write worker; a refused claim ends it."""
    library.now[0] += 1
    lane.scheduler.wake()
    try:
        lane.scheduler._run_until_idle()
    except GuardedApplicationError:
        pass


def test_a_rescan_that_replaces_the_case_reads_back_a_sent_field_write(
    library: _Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that may have landed is read back, not closed unread (#2566).

    Its request reached Audiobookshelf, the answer was lost, and the
    connection with it, so it waits as `stale`; the rescan then moves the
    work to another case.
    """
    decision_id = _owner_decision_id(library)
    lane = _FieldLane(library, tmp_path)
    library.now[0] = 13
    lane.scheduler.schedule()
    ((plan_id, _, _),) = _decision_plans(library.root, decision_id)
    lane.target.seed(lane.scheduler._repository.get_field_effect(plan_id).plan)
    lane.target.ambiguous_next = "desired"
    reachable = [True]
    read, apply = lane.target.read, lane.target.apply

    def unreachable_read(plan: FieldEffectPlan) -> Any:
        if not reachable[0]:
            raise TargetServiceUnavailable("connection", "connection_unavailable")
        return read(plan)

    def lost(plan: FieldEffectPlan) -> TargetEffectResult:
        result = apply(plan)
        reachable[0] = reachable[0] and plan.plan_id != plan_id
        return result

    lane.target.read = unreachable_read  # type: ignore[method-assign]  # reason: the lost connection after the send is the seam under test.
    lane.target.apply = lost  # type: ignore[method-assign]  # reason: only the first send loses its answer and the connection.
    _pass(lane, library)
    lane.capability.category = "connection_unavailable"
    _pass(lane, library)
    assert _decision_plans(library.root, decision_id) == [(plan_id, *_WAITING)]
    case_before = library.case_id()
    monkeypatch.setattr(
        library.pipeline,
        "_extract",
        _publishing(rewritten(library.report, title="Another title")),
    )

    _rescan(library, 30)

    assert library.case_id() != case_before
    assert _decision_plans(library.root, decision_id) == [
        (plan_id, "reconciling", "restart_readback")
    ]
    for _ in range(3):
        _pass(lane, library)
    assert _decision_plans(library.root, decision_id) == [
        (plan_id, "reconciling", "restart_readback")
    ]
    reachable[0] = True
    lane.capability.category = "allowed"
    for _ in range(4):
        _pass(lane, library)
    assert _decision_plans(library.root, decision_id) == [(plan_id, "verified", None)]
    assert lane.sent.count(plan_id) == 1
    _reopen_fields(library, tmp_path)


def test_a_rescan_that_identifies_nothing_closes_a_waiting_field_write(
    library: _Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rescan whose report admits no work identity retires the case, and
    the write waiting on it closes with it (#1953)."""
    decision_id, waiting_id, lane = _waiting_field(library, tmp_path)
    case_before = library.case_id()
    lost = rewritten(library.report, title="Identified as nothing")

    def extract(
        repository: ReviewPipelineRepository, action: PipelineAction, claim_next: bool
    ) -> tuple[str, bool]:
        concrete = cast(SQLiteMetadataReportRepository, repository)
        current = concrete._connection.execute(
            "SELECT report_id FROM current_metadata_reports"
        ).fetchone()[0]
        concrete.publish(
            lost,
            lambda: True,
            current,
            after_publication=lambda bound, published: (
                bound.complete_review_extraction_publication(
                    action,
                    published.report_id,
                    library.now[0],
                    0,
                    "evidence_only",
                    claim_next,
                )
            ),
        )
        return lost.report_id, True

    monkeypatch.setattr(library.pipeline, "_extract", extract)

    _rescan(library, 20)

    assert _transitions(library.root)[-1] == (
        "review-preparation-v1",
        "retired",
        case_before,
        None,
    )
    assert library.root._connection.execute(
        "SELECT reason FROM review_case_transitions ORDER BY checkpoint DESC LIMIT 1"
    ).fetchone() == ("unidentified",)
    assert library.root._connection.execute(
        "SELECT review_case_id,outcome FROM current_review_packages"
    ).fetchall() == [(None, "evidence_only")]
    _assert_field_closed(library, lane, decision_id, waiting_id)
    _reopen_fields(library, tmp_path)


@pytest.mark.parametrize("reason", ["tombstoned", "ineligible"])
def test_preparation_retiring_a_work_closes_its_waiting_field_write(
    library: _Library, tmp_path: Path, reason: str
) -> None:
    decision_id, waiting_id, lane = _waiting_field(library, tmp_path)
    case_before = library.case_id()
    entries = (
        ()
        if reason == "tombstoned"
        else (
            _entry(
                "primary",
                "ebooks",
                "item-1",
                library.report.file.identity,
                1,
                "unsupported",
            ),
        )
    )

    _absent(library.root, entries, 20)

    kind = "tombstoned" if reason == "tombstoned" else "retired"
    assert _transitions(library.root)[-1] == (
        "review-preparation-v1",
        kind,
        case_before,
        None,
    )
    _assert_field_closed(library, lane, decision_id, waiting_id)
    _reopen_fields(library, tmp_path)


def test_a_due_back_case_replaced_by_a_rescan_closes_its_field_write(
    library: _Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leaving Automatic keeps the owner's write for a case due back, but the
    rescan that brings the work back admits another case (#1657 Q2)."""
    decision_id, waiting_id, lane = _waiting_field(library, tmp_path)
    case_before = library.case_id()
    changed = rewritten(library.report, title="Another title")
    propose = library.pipeline._propose

    def propose_changed(repository: ReviewPipelineRepository, _: str) -> str:
        _publish_successor(repository, changed)
        return propose(repository, changed.report_id)

    assert library.root.enter_shadow_preview(20, ("ebooks",)) == "preview"
    assert _decision_plans(library.root, decision_id) == [(waiting_id, *_WAITING)]
    monkeypatch.setattr(library.pipeline, "_propose", propose_changed)
    library.now[0] = 30
    library.drain()

    case_after = library.case_id()
    assert case_after != case_before
    assert [row[:2] for row in _transitions(library.root)] == [
        ("review-admission-v1", "admitted"),
        ("policy-activation-v1", "retired"),
        ("review-admission-v1", "admitted"),
    ]
    assert _transitions(library.root)[-1][3] == case_after
    _assert_field_closed(library, lane, decision_id, waiting_id)
    _reopen_fields(library, tmp_path)


def _prepare(
    cover: _CoverLane,
    report: MetadataReport,
    at: int,
    *,
    entries: tuple[CatalogueEntry, ...] | None = None,
) -> None:
    """Rescan the cover store's work through the real preparation pipeline,
    whose extraction publishes ``report`` as the work's successor."""
    connection, library, item = _target(cover.repository)
    if entries is None:
        entries = (_entry(connection, library, item, report.file.identity, 2),)
    now = [at]
    database = cover.root / "application.sqlite3"

    def propose(repository: ReviewPipelineRepository, report_id: str) -> str:
        concrete = cast(SQLiteMetadataReportRepository, repository)
        proposal = evaluate_report(MetadataReport.from_json(concrete.get(report_id)))
        concrete.publish_proposal(proposal)
        return proposal.proposal_set_id

    def admit(
        repository: ReviewPipelineRepository, proposal_set_id: str
    ) -> tuple[str, str | None]:
        concrete = cast(SQLiteMetadataReportRepository, repository)
        proposal = ProposalSet.from_json(concrete.get_proposal(proposal_set_id))
        result = ReviewAdmissionResult.from_json(concrete.admit_review_case(proposal))
        return result.status, result.review_case_id

    def project(repository: ReviewPipelineRepository, action: Any) -> str:
        concrete = cast(SQLiteMetadataReportRepository, repository)
        outcome = concrete.persist_shadow_outcome(
            action.review_case_id, now[0], staged_action=action
        )
        return "stale" if outcome == "stale" else "complete"

    pipeline = ReviewPreparationPipeline(
        repository_factory=lambda: open_repository(
            database, authority=cover.repository.authority
        ),
        libraries=((connection, library, "lib-1", _PRODUCER),),
        discover=lambda *_: (_ for _ in ()).throw(AssertionError()),
        extract=_publishing(report),
        providers=lambda *_: (),
        propose=propose,
        admit=admit,
        project=project,
        clock=lambda: now[0],
    )
    cover.repository.request_review_scan(connection, library, "lib-1", _PRODUCER, at)
    _discover(cover.repository, entries, at + 1, 2)
    now[0] = at + 2
    for _ in range(32):
        if not pipeline.run_next():
            return
    raise AssertionError("preparation did not settle")


def _current_report(cover: _CoverLane) -> MetadataReport:
    (report_id,) = cover.repository._connection.execute(
        "SELECT report_id FROM current_review_case_lineages"
    ).fetchone()
    return MetadataReport.from_json(cover.repository.get(report_id))


def _move_past(cover: _CoverLane, path: str) -> None:
    report = _current_report(cover)
    connection, library, item = _target(cover.repository)
    if path == "retired":
        _prepare(cover, rewritten(report, title="Another title"), 300)
    elif path == "tombstoned":
        _absent(cover.repository, (), 300)
    elif path == "ineligible":
        _absent(
            cover.repository,
            (
                _entry(
                    connection, library, item, report.file.identity, 2, "unsupported"
                ),
            ),
            300,
        )
    else:
        _activate_cover_policy(cover, MetadataPolicyProfile.builtin(), reconcile=True)
        _prepare(cover, rewritten(report, title="Another title"), 300)


def _drive_cleanup(cover: _CoverLane) -> None:
    lane = _cover_lane(cover)
    cover.capabilities.category = "allowed"
    for _ in range(4):
        lane.wake()
        lane._run_until_idle()


_COVER_OUTCOMES = {
    "retired": ("review-admission-v1", "retired"),
    "tombstoned": ("review-preparation-v1", "tombstoned"),
    "ineligible": ("review-preparation-v1", "retired"),
    "due_back_no_case": ("review-admission-v1", "no_case"),
}


@pytest.mark.parametrize("path", list(_COVER_OUTCOMES))
def test_preparation_moving_past_a_case_closes_its_waiting_cover(
    cover: _CoverLane, path: str
) -> None:
    waiting_id = _waiting_cover(cover)
    case_id = _cover_case(cover.repository)
    assert ("automatic_recovery", "in_progress") in _signals(cover.repository)

    _move_past(cover, path)

    assert _transitions(cover.repository)[-1][:3] == (
        *_COVER_OUTCOMES[path],
        None if path == "due_back_no_case" else case_id,
    )
    assert _cover_case(cover.repository) is None
    left = cover.repository.get_field_effect(waiting_id)
    assert (left.state, left.failure) == _CLOSED
    assert cover.repository.pending_field_effect_decision_counts() == ()
    assert not _WRITE_RECOVERING & set(_signals(cover.repository))
    assert _cleanup(cover.repository, waiting_id) == [("pending",)]
    _drive_cleanup(cover)
    assert _cleanup(cover.repository, waiting_id) == [("completed",)]
    assert not cover.recovery.exists(waiting_id)
    left = cover.repository.get_field_effect(waiting_id)
    assert (left.state, left.failure) == _CLOSED
    cover.reopen()


@pytest.mark.parametrize("kind", ["field", "cover"])
def test_an_unchanged_rescan_keeps_the_write_waiting(
    request: pytest.FixtureRequest, tmp_path: Path, kind: str
) -> None:
    """Preparation readmits the same case, so the write still lands once."""
    if kind == "field":
        library = cast(_Library, request.getfixturevalue("library"))
        decision_id, waiting_id, lane = _waiting_field(library, tmp_path)
        case_before = library.case_id()
        _rescan(library, 20)
        assert library.case_id() == case_before
        assert _decision_plans(library.root, decision_id) == [(waiting_id, *_WAITING)]
        lane.reconnect()
        assert _decision_plans(library.root, decision_id) == [
            (waiting_id, "verified", None)
        ]
        assert lane.sent == [waiting_id]
        _reopen_fields(library, tmp_path)
        return
    cover = cast(_CoverLane, request.getfixturevalue("cover"))
    waiting_id = _waiting_cover(cover)
    case_id = _cover_case(cover.repository)
    _prepare(cover, _current_report(cover), 300)
    assert _cover_case(cover.repository) == case_id
    _assert_cover_written_once(cover, waiting_id)


def _assert_cover_written_once(cover: _CoverLane, waiting_id: str) -> None:
    left = cover.repository.get_field_effect(waiting_id)
    assert (left.state, left.failure) == _WAITING
    assert _cleanup(cover.repository, waiting_id) == []
    assert cover.recovery.exists(waiting_id)
    _drive_cleanup(cover)
    written = cover.repository.get_field_effect(waiting_id)
    assert (written.state, written.failure) == ("verified", None)
    assert _cleanup(cover.repository, waiting_id) == [("completed",)]
    assert not cover.recovery.exists(waiting_id)
    cover.reopen()


def test_a_due_back_cover_readmitted_by_preparation_still_writes_once(
    cover: _CoverLane,
) -> None:
    """A same-policy reactivation retires the case, and real preparation
    readmits it as itself, so its episode continues (#1657)."""
    waiting_id = _waiting_cover(cover)
    case_id = _cover_case(cover.repository)
    _activate_cover_policy(cover, MetadataPolicyProfile.builtin(), reconcile=True)
    assert _cover_case(cover.repository) is None

    _prepare(cover, _current_report(cover), 300)

    assert _cover_case(cover.repository) == case_id
    _assert_cover_written_once(cover, waiting_id)


@pytest.mark.parametrize("fault", [True, False], ids=["fault", "no_fault"])
@pytest.mark.parametrize("path", ["retired", "tombstoned"])
def test_a_failed_preparation_keeps_the_waiting_cover(
    cover: _CoverLane, monkeypatch: pytest.MonkeyPatch, path: str, fault: bool
) -> None:
    """The close is part of the transition: a fault undoes both, and the same
    run without it closes the write."""
    waiting_id = _waiting_cover(cover)
    case_id = _cover_case(cover.repository)
    transitions = _transitions(cover.repository)

    def fail(*_: object) -> None:
        raise sqlite3.OperationalError("synthetic")

    if fault:
        monkeypatch.setattr(
            SQLiteMetadataReportRepository, "_record_field_effect_event", fail
        )
    try:
        _move_past(cover, path)
    except Exception:
        if not fault:
            raise
    monkeypatch.undo()
    left = cover.repository.get_field_effect(waiting_id)
    if fault:
        assert _transitions(cover.repository) == transitions
        assert _cover_case(cover.repository) == case_id
        assert (left.state, left.failure) == _WAITING
        assert _cleanup(cover.repository, waiting_id) == []
        assert cover.recovery.exists(waiting_id)
    else:
        assert len(_transitions(cover.repository)) == len(transitions) + 1
        assert _cover_case(cover.repository) is None
        assert (left.state, left.failure) == _CLOSED
        assert _cleanup(cover.repository, waiting_id) == [("pending",)]
    cover.reopen()


def _searching(
    report: MetadataReport, at: int
) -> Callable[[ReviewPipelineRepository, PipelineAction, bool], tuple[str, bool]]:
    """Publish ``report`` with the real publication receipt, as preparation's
    extraction does, so a scheduled search meets its keep rule."""

    def extract(
        repository: ReviewPipelineRepository, action: PipelineAction, claim_next: bool
    ) -> tuple[str, bool]:
        concrete = cast(SQLiteMetadataReportRepository, repository)
        target = report.target
        current = concrete.current_optional(
            target.connection, target.library, target.item, report.file.identity
        )
        concrete.publish(
            report,
            lambda: True,
            None if current is None else MetadataReport.from_json(current).report_id,
            after_publication=lambda bound, value: (
                bound.complete_review_extraction_publication(
                    action, value.report_id, at, 0, None, claim_next, None, False
                )
            ),
        )
        return report.report_id, True

    return extract


def _work(library: _Library) -> tuple[object, ...]:
    return cast(
        tuple[object, ...],
        library.root._connection.execute(
            "SELECT work_id,stage,state,outcome,report_id,review_case_id,"
            "research_not_before FROM review_preparation_work"
        ).fetchone(),
    )


def _search_again(
    library: _Library,
    report: MetadataReport,
    monkeypatch: pytest.MonkeyPatch,
    *,
    scheduled: bool,
    while_queued: Callable[[], None] = lambda: None,
) -> int:
    """Prepare the unchanged work again: at its slot, or on a refresh request."""
    work_id = str(_work(library)[0])
    at = next_research_slot(work_id, library.now[0] + RESEARCH_INTERVAL_SECONDS)
    if scheduled:
        library.root._connection.execute(
            "UPDATE review_preparation_work SET research_not_before=?", (at,)
        )
    else:
        mark_preparation_work_fresh(
            library.root._connection, "primary", "ebooks", "item-1"
        )
    monkeypatch.setattr(library.pipeline, "_extract", _searching(report, at))
    library.root.request_review_scan("primary", "ebooks", "lib-1", _PRODUCER, at)
    _discover(
        library.root,
        (_entry("primary", "ebooks", "item-1", library.report.file.identity, 1),),
        at,
        2,
    )
    library.now[0] = at
    while_queued()
    library.drain()
    return at


def _review_rows(library: _Library) -> tuple[object, ...]:
    return tuple(
        library.root._connection.execute(query).fetchall()
        for query in (
            "SELECT * FROM current_review_case_lineages",
            "SELECT * FROM current_review_packages",
            "SELECT * FROM current_metadata_reports",
            "SELECT * FROM current_metadata_report_lineages",
            # A search that changes nothing stores no report (#2684).
            "SELECT report_id FROM metadata_reports",
            "SELECT * FROM review_case_transitions",
            "SELECT * FROM human_decisions",
            "SELECT * FROM automatic_decisions",
            "SELECT * FROM field_effects",
            "SELECT * FROM proposal_sets",
        )
    )


def test_a_scheduled_search_that_changes_nothing_keeps_the_waiting_write(
    library: _Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under a bound policy with destinations, the same evidence asked live
    keeps the case, the owner's decision, Automatic's decisions and the write
    still waiting on that case (ADR-0102)."""
    decision_id, waiting_id, lane = _waiting_field(library, tmp_path)
    policy = library.root.current_resolved_metadata_policy("ebooks")
    assert policy is not None and "automatic" in dict(policy.destinations).values()
    case_before = library.case_id()
    before = _review_rows(library)
    again = _restamped(library.report, 1)
    assert again.report_id != library.report.report_id

    at = _search_again(library, again, monkeypatch, scheduled=True)

    assert _review_rows(library) == before
    assert library.case_id() == case_before
    assert _decision_plans(library.root, decision_id) == [(waiting_id, *_WAITING)]
    work = _work(library)
    assert work[1:6] == (
        "complete",
        "complete",
        "case",
        library.report.report_id,
        case_before,
    )
    assert work[6] == next_research_slot(str(work[0]), at + RESEARCH_INTERVAL_SECONDS)
    lane.reconnect()
    assert lane.sent == [waiting_id]
    _reopen_fields(library, tmp_path)


@pytest.mark.parametrize("owner", [False, True], ids=["automatic", "owner"])
def test_a_search_queued_before_the_link_changed_ends_the_waiting_change(
    library: _Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: bool
) -> None:
    """The owner links the book while its search is queued. The planned change
    waits for that reading, then closes unsent though the search proposes the
    same, and what the new case decides is written once (#2246, ADR-0104)."""
    if owner:
        _owner_decision_id(library)
    else:
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), ("authors",), 12
        )
    lane = _FieldLane(library, tmp_path)
    # Beside preparation, as installed, so an owner's answer is carried once
    # the closed change no longer defers it (ADR-0108).
    lane.scheduler._scan_progress = lambda *_: None
    library.now[0] = 13
    lane.scheduler.schedule()
    case_before = library.case_id()

    def operations() -> list[FieldEffectOperation]:
        return [
            FieldEffectOperation.from_json(document)
            for (document,) in library.root._connection.execute(
                "SELECT document FROM field_effects ORDER BY rowid"
            )
        ]

    (planned,) = operations()
    origin = "human" if owner else "automatic_policy"
    assert (planned.state, planned.plan.authority.origin) == ("planned", origin)
    lane.target.seed(planned.plan)

    def link_the_book() -> None:
        set_link(library.root._connection, library.report, WORK_LINK)
        lane.reconnect()
        assert (operations(), lane.sent) == ([planned], [])

    _search_again(
        library,
        read_under(_restamped(library.report, 1), WORK_LINK),
        monkeypatch,
        scheduled=True,
        while_queued=link_the_book,
    )
    assert library.case_id() != case_before
    lane.reconnect()

    closed, written = operations()
    assert closed.plan == planned.plan
    assert (closed.state, closed.failure) in {
        ("stale", "authority"),
        ("superseded", "authority_superseded"),
    }
    assert written.plan.authority.review_case_id == library.case_id()
    assert written.plan.authority.origin == origin
    assert (written.state, lane.sent) == ("verified", [written.plan.plan_id])
    _reopen_fields(library, tmp_path)


def test_a_scheduled_search_that_drops_a_matched_record_keeps_the_waiting_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hardcover's search no longer lists the book it matched, and the record
    looked up directly is unchanged: the report proposes what the search did,
    so the case, the owner's decision and the waiting write all stay
    (#1353, ADR-0111 over ADR-0102)."""
    target = author_report(tmp_path / "probe", "supported").target
    title = cast(str, target.fields[0].value)
    book = _hc_book(title, author="Current Writer")
    observed = tmp_path / "observed"
    observed.mkdir(mode=0o700)
    store = _record_store(observed)
    searched = _record_prepare(
        store, _Hardcover([book]).binding(), title=title, fields=target.fields
    )
    looked_up = _record_prepare(
        store,
        _Hardcover([], [book]).binding(),
        research=True,
        title=title,
        fields=target.fields,
    )
    assert looked_up.carried_records == admitted_source_records(searched) != ()
    with prepared(
        tmp_path, automatic=True, providers=searched.providers, local=searched
    ) as library:
        decision_id, waiting_id, lane = _waiting_field(library, tmp_path)
        case_before = library.case_id()
        before = _review_rows(library)
        again = MetadataReport.create(
            target=library.report.target,
            file=library.report.file,
            local_claims=library.report.local_claims,
            local_reasons=library.report.local_reasons,
            providers=looked_up.providers,
            cover_sources=library.report.cover_sources,
            carried_records=looked_up.carried_records,
        )
        assert again.report_id != library.report.report_id

        at = _search_again(library, again, monkeypatch, scheduled=True)

        assert _review_rows(library) == before
        assert library.case_id() == case_before
        assert _decision_plans(library.root, decision_id) == [(waiting_id, *_WAITING)]
        work = _work(library)
        assert work[1:6] == (
            "complete",
            "complete",
            "case",
            library.report.report_id,
            case_before,
        )
        assert work[6] == next_research_slot(
            str(work[0]), at + RESEARCH_INTERVAL_SECONDS
        )
        lane.reconnect()
        assert lane.sent == [waiting_id]
        _reopen_fields(library, tmp_path)


def _changed_search_rows(
    library: _Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scheduled: bool
) -> tuple[object, ...]:
    decision_id, waiting_id, lane = _waiting_field(library, tmp_path)
    destination = json.loads(
        library.root._connection.execute(
            "SELECT document FROM human_decisions WHERE decision_id=?", (decision_id,)
        ).fetchone()[0]
    )["destination"]
    case_before = library.case_id()
    _search_again(
        library,
        rewritten(library.report, title="Another title"),
        monkeypatch,
        scheduled=scheduled,
    )
    case_after = library.case_id()
    assert case_after != case_before
    assert _transitions(library.root)[-1] == (
        "review-admission-v1",
        "superseded",
        case_before,
        case_after,
    )
    _assert_field_closed(library, lane, decision_id, waiting_id)
    return (
        # The new case asks the same question of this field, so the question
        # check carries the answer there; the record names the carried copy
        # of it (ADR-0108, step 4).
        hold_root(library.root, case_after, destination),
        decision_id,
        tuple(
            library.root._connection.execute(
                "SELECT state,json_extract(document,'$.failure') FROM field_effects "
                "ORDER BY rowid"
            ).fetchall()
        ),
        _transitions(library.root),
    )


@pytest.mark.parametrize("scheduled", [True, False], ids=["slot", "refresh"])
def test_a_scheduled_search_with_changed_proposals_moves_on_as_a_refresh_does(
    library: _Library,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scheduled: bool,
) -> None:
    """A changed scheduled search takes the ordinary path: the case is
    superseded, the write waiting on it closes, and the owner's hold carries
    to the new case (ADR-0085), exactly as on a requested refresh."""
    hold, decision_id, effects, transitions = _changed_search_rows(
        library, tmp_path, monkeypatch, scheduled
    )
    assert hold == decision_id
    assert [row[:2] for row in transitions] == [
        ("review-admission-v1", "admitted"),
        ("review-admission-v1", "superseded"),
    ]
    assert effects == (("superseded", "authority_superseded"),)
    _reopen_fields(library, tmp_path)


@pytest.mark.parametrize("scheduled", [True, False], ids=["slot", "refresh"])
def test_a_changed_scheduled_search_meets_an_executing_write_as_a_refresh_does(
    library: _Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scheduled: bool
) -> None:
    """A changed scheduled search that runs while a write is being applied
    leaves the same rows as a refresh-requested preparation in its place: the
    case is superseded and the write in flight finishes and is verified."""
    decision_id = _owner_decision_id(library)
    lane = _FieldLane(library, tmp_path)
    library.now[0] = 13
    apply = lane.target.apply
    during: list[list[tuple[str, str, str | None]]] = []

    def applying(plan: FieldEffectPlan) -> TargetEffectResult:
        during.append(_decision_plans(library.root, decision_id))
        _search_again(
            library,
            rewritten(library.report, title="Another title"),
            monkeypatch,
            scheduled=scheduled,
        )
        return apply(plan)

    lane.target.apply = applying  # type: ignore[method-assign]  # reason: the preparation runs inside the fake's write, while the plan is applying.
    case_before = library.case_id()
    lane.scheduler.schedule()
    (document,) = library.root._connection.execute(
        "SELECT document FROM field_effects WHERE decision_id=?", (decision_id,)
    ).fetchone()
    plan_id = FieldEffectOperation.from_json(document).plan.plan_id
    lane.target.seed(FieldEffectOperation.from_json(document).plan)
    lane.scheduler._run_until_idle()

    assert during == [[(plan_id, "applying", None)]]
    assert _decision_plans(library.root, decision_id) == [(plan_id, "verified", None)]
    case_after = library.case_id()
    assert [row[1:] for row in _transitions(library.root)] == [
        ("admitted", None, case_before),
        ("superseded", case_before, case_after),
    ]
    _reopen_fields(library, tmp_path)


def _withhold(
    repository: SQLiteMetadataReportRepository, at: int, *, finish: bool = False
) -> None:
    """One scan finds several books' files under the work, and leaves another
    new work of the library queued, unless it is to finish."""
    connection, library, item = _target(repository)
    withheld = replace(
        _entry(connection, library, item, "", 2, "needs-attention"),
        file_identity=None,
        excluded="several_ebook_files",
        files_known=True,
    )
    other = _entry(connection, library, "item-2", "2" * 64, 1)
    repository.request_review_scan(connection, library, "lib-1", _PRODUCER, at)
    _discover(repository, (withheld,) if finish else (withheld, other), at + 1, 2)
    assert repository._connection.execute(
        "SELECT item_id,state FROM review_preparation_work"
    ).fetchall() == ([] if finish else [("item-2", "queued")])
    if finish:
        assert repository.claim_review_pipeline_action(at + 2) is None


def _assert_withheld(repository: SQLiteMetadataReportRepository, case_id: str) -> None:
    """The work is off its case and out of Works, and no absence is staged."""
    assert repository._connection.execute(
        "SELECT from_review_case_id,to_review_case_id,actor,kind,reason "
        "FROM review_case_transitions ORDER BY checkpoint DESC LIMIT 1"
    ).fetchone() == (case_id, None, "review-preparation-v1", "retired", "ineligible")
    assert _cover_case(repository) is None
    for table in ("current_review_packages", "review_preparation_absences"):
        assert repository._connection.execute(
            f"SELECT count(*) FROM {table}"
        ).fetchone() == (0,)


def test_a_work_of_several_books_leaves_its_undecided_case_at_once(
    preview_library: _Library, tmp_path: Path
) -> None:
    library = preview_library
    case_id = library.case_id()
    assert library.library("all") and library.attention()

    _withhold(library.root, 20)

    _assert_withheld(library.root, case_id)
    assert (library.library("all"), library.attention()) == ([], [])
    _reopen_fields(library, tmp_path)


def test_an_answer_authorises_nothing_while_the_work_holds_several_books(
    library: _Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer stays recorded, plans nothing while the work is withheld, and
    is carried to the case of a later scan that finds one book again."""
    decision_id = _owner_decision_id(library)
    document = _decision_document(library, decision_id)
    destination = str(json.loads(document)["destination"])
    case_id = library.case_id()
    lane = _FieldLane(library, tmp_path)

    _withhold(library.root, 20)

    _assert_withheld(library.root, case_id)
    lane.reconnect()
    assert _decision_document(library, decision_id) == document
    assert _decision_plans(library.root, decision_id) == []
    assert (library.pending(), lane.sent) == ([], [])

    extract = library.pipeline._extract

    def only_the_work(
        repository: ReviewPipelineRepository, action: PipelineAction, claim_next: bool
    ) -> tuple[str, bool]:
        if action.item_id == "item-2":
            raise ReviewPipelineError("item_unreadable")
        return extract(repository, action, claim_next)

    monkeypatch.setattr(library.pipeline, "_extract", only_the_work)
    library.now[0] = 30
    library.drain()
    _rescan(library, 40)

    again = library.case_id()
    assert hold_root(library.root, again, destination) == decision_id
    assert _transitions(library.root)[-1][1:] == ("admitted", None, again)
    _reopen_fields(library, tmp_path)


def _decision_document(library: _Library, decision_id: str) -> str:
    return str(
        library.root._connection.execute(
            "SELECT document FROM human_decisions WHERE decision_id=?", (decision_id,)
        ).fetchone()[0]
    )


@pytest.mark.parametrize("moment", ["planned", "claimed", "sent"])
def test_a_write_for_a_work_of_several_books_is_never_sent_again(
    library: _Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, moment: str
) -> None:
    """A planned write and a claimed one end unsent, because each is checked
    against the case before the send; one already sent is read back."""
    decision_id = _owner_decision_id(library)
    lane = _FieldLane(library, tmp_path)
    library.now[0] = 13
    lane.scheduler.schedule()
    ((plan_id, state, _),) = _decision_plans(library.root, decision_id)
    assert state == "planned"
    lane.target.seed(library.root.get_field_effect(plan_id).plan)
    case_id = library.case_id()
    transition = SQLiteMetadataReportRepository.transition_field_effect
    apply = lane.target.apply

    def claimed(
        repository: SQLiteMetadataReportRepository, plan: str, *states: Any
    ) -> FieldEffectOperation:
        if states[:2] == ("claimed", "applying"):
            _withhold(library.root, 20)
        return transition(repository, plan, *states)

    def sending(plan: FieldEffectPlan) -> TargetEffectResult:
        _withhold(library.root, 20)
        return apply(plan)

    if moment == "planned":
        _withhold(library.root, 20)
    elif moment == "claimed":
        monkeypatch.setattr(
            SQLiteMetadataReportRepository, "transition_field_effect", claimed
        )
    else:
        lane.target.ambiguous_next = "desired"
        lane.target.apply = sending  # type: ignore[method-assign]  # reason: the scan runs inside the fake's write, once its request is out.

    lane.reconnect()

    _assert_withheld(library.root, case_id)
    assert _decision_plans(library.root, decision_id) == [
        (plan_id, "verified", None)
        if moment == "sent"
        else (plan_id, "stale", "authority")
    ]
    assert lane.sent == ([plan_id] if moment == "sent" else [])
    assert decision_id not in library.pending()
    _reopen_fields(library, tmp_path)


def test_a_waiting_write_for_a_work_of_several_books_closes_at_once(
    library: _Library, tmp_path: Path
) -> None:
    decision_id, waiting_id, lane = _waiting_field(library, tmp_path)
    case_id = library.case_id()

    _withhold(library.root, 20)

    _assert_withheld(library.root, case_id)
    _assert_field_closed(library, lane, decision_id, waiting_id)
    _reopen_fields(library, tmp_path)


def test_a_waiting_cover_for_a_work_of_several_books_closes_at_once(
    cover: _CoverLane,
) -> None:
    waiting_id = _waiting_cover(cover)
    case_id = str(_cover_case(cover.repository))

    _withhold(cover.repository, 300)

    _assert_withheld(cover.repository, case_id)
    left = cover.repository.get_field_effect(waiting_id)
    assert (left.state, left.failure) == _CLOSED
    _drive_cleanup(cover)
    assert not cover.recovery.exists(waiting_id)
    cover.reopen()


def test_a_work_of_several_books_leaves_a_case_its_failed_scan_read_past(
    library: _Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A scan published a newer report and then failed, so the package names no
    case while the work is still on its old one."""
    case_id = library.case_id()

    def fail(*_: object) -> str:
        raise ReviewPipelineError("unknown")

    monkeypatch.setattr(
        library.pipeline,
        "_extract",
        _publishing(rewritten(library.report, title="Another title")),
    )
    monkeypatch.setattr(library.pipeline, "_propose", fail)
    _rescan(library, 20)
    assert library.root._connection.execute(
        "SELECT review_case_id,outcome FROM current_review_packages"
    ).fetchall() == [(None, "report_only")]
    assert library.case_id() == case_id

    _withhold(library.root, 40)

    _assert_withheld(library.root, case_id)
    _reopen_fields(library, tmp_path)


def test_a_settled_work_of_several_books_leaves_works(tmp_path: Path) -> None:
    """A work with nothing left to decide has no case, and Works lists it from
    its package alone. It comes back once it is one book again."""
    with prepared(tmp_path, automatic=False, library_model="advance") as library:
        held = library.held
        assert held is not None
        held.write(TargetDestination.AUTHORS, ("Ada Example",))
        held.write(TargetDestination.TITLE, "Fixture Registry Title")
        held.write(TargetDestination.LANGUAGE, "English")
        held.providers = ()
        library.now[0] = 21
        _rescan(library, 20)
        assert _cover_case(library.root) is None
        assert len(library.library("all")) == 1
        transitions = _transitions(library.root)

        _withhold(library.root, 40, finish=True)

        assert library.library("all") == []
        assert _transitions(library.root) == transitions
        _rescan(library, 60)
        assert len(library.library("all")) == 1


def test_a_write_kept_across_a_policy_change_closes_with_several_books(
    cover: _CoverLane,
) -> None:
    """The policy change takes the case and keeps the write for the next one.
    The write must not be sent once the work is one book again."""
    waiting_id = _waiting_cover(cover)
    repository = cover.repository
    _activate_cover_policy(cover, MetadataPolicyProfile.builtin(), reconcile=True)
    assert _cover_case(repository) is None
    assert repository.get_field_effect(waiting_id).state == "stale"

    _withhold(repository, 300, finish=True)

    left = repository.get_field_effect(waiting_id)
    assert (left.state, left.failure) == _CLOSED
    _prepare(cover, _current_report(cover), 400)
    assert _cover_case(repository) is not None
    _drive_cleanup(cover)
    left = repository.get_field_effect(waiting_id)
    assert (left.state, left.failure) == _CLOSED


@pytest.mark.parametrize("reactivated", [True, False], ids=["reactivated", "unchanged"])
def test_an_answer_whose_write_closed_with_several_books_returns_in_a_new_episode(
    library: _Library, tmp_path: Path, reactivated: bool
) -> None:
    """Leaving Automatic while the library is read takes the case away for it
    to return as itself. Its write closes with the withheld work, so the case
    returns as a new episode, and the answer is not left pending on it."""
    decision_id, waiting_id, lane = _waiting_field(library, tmp_path)
    case_id = library.case_id()
    several = replace(
        _entry("primary", "ebooks", "item-1", "", 2, "needs-attention"),
        file_identity=None,
        excluded="several_ebook_files",
        files_known=True,
    )
    library.root.request_review_scan("primary", "ebooks", "lib-1", _PRODUCER, 20)
    discovery = library.root.claim_review_pipeline_action(21)
    assert discovery is not None
    if reactivated:
        assert library.root.enter_shadow_preview(22, ("ebooks",)) == "preview"
        assert _transitions(library.root)[-1][0] == "policy-activation-v1"

    library.root.complete_review_discovery(discovery, 2, "a" * 64, (several,), 23)

    _assert_withheld(library.root, case_id)
    library.now[0] = 24
    library.drain()
    _rescan(library, 40)
    assert library.case_id() == case_id
    lane.reconnect()
    assert _decision_plans(library.root, decision_id) == [(waiting_id, *_CLOSED)]
    assert decision_id not in library.pending()
    assert library.root._connection.execute(
        "SELECT review_case_id FROM review_case_episodes"
    ).fetchall() == [(case_id,)]
    _reopen_fields(library, tmp_path)


def test_any_other_ineligible_work_keeps_its_case_until_a_second_read(
    library: _Library, tmp_path: Path
) -> None:
    case_id = library.case_id()
    entry = _entry("primary", "ebooks", "item-1", "", 2, "needs-attention")
    entry = replace(entry, file_identity=None, excluded="ebook_shape_not_prepared")

    library.root.request_review_scan("primary", "ebooks", "lib-1", _PRODUCER, 20)
    _discover(
        library.root, (entry, _entry("primary", "ebooks", "item-2", "2" * 64, 1)), 21, 2
    )

    assert library.case_id() == case_id
    assert len(library.library("all")) == 1
    _reopen_fields(library, tmp_path)
