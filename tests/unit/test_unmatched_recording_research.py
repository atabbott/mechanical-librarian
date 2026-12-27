"""A finished work is searched again on a schedule (#1451, ADR-0102).

The discovery scan keeps a finished item whose file has not moved, so before
#1451 nothing was asked again. Every prepared work now carries a mark that
brings it back to extraction at its slot in `REFRESH_INTERVAL_SECONDS`, and an
audiobook that admitted no recording also weekly, after
`RESEARCH_INTERVAL_SECONDS`. A search whose proposals equal the current ones,
one in which a source that answered before could not answer (compared source
by source, #2357), and a weekly search that still admits no recording leave
everything as it was, unless the search read a book link the
owner changed while it was queued; any other search flows through like any
refreshed preparation.

The persistence mechanics are media-blind, so the case-bearing tests drive the
synthetic ebook cohort through the real pipeline and say what the publication
receipt was told. Which reports are unmatched is the composition root's
reading of `recording_admitted`, tested beside it.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.owner_links import owner_link_bound
from mechanical_librarian.adapters.persistence.reports import SQLiteReportRepository
from mechanical_librarian.adapters.persistence.review_preparation import (
    REFRESH_INTERVAL_SECONDS,
    RESEARCH_INTERVAL_SECONDS,
    SQLiteReviewPreparationRepository,
    mark_preparation_work_fresh,
    next_research_slot,
    preparation_work_id,
)
from mechanical_librarian.adapters.persistence.schema import _link_unread_case_sql
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.review_pipeline import (
    PipelineAction,
    ReviewPreparationPipeline,
)
from mechanical_librarian.domain.audiobook_corroboration import recording_admitted
from mechanical_librarian.domain.metadata_report import (
    FileFacts,
    MetadataReport,
    ProviderObservation,
    ProviderStatus,
    TargetFacts,
    default_target_fields,
    provider_access_time,
)
from mechanical_librarian.domain.owner_link import OwnerLinkScope, OwnerLinkTarget
from mechanical_librarian.domain.proposal_set import ProposalSet, evaluate_report
from tests.support.close_recordings import CLOSE, LINK, STATED, _recreated
from tests.support.close_recordings import _report as _linked_report
from tests.support.metadata_report_doubles import single_track_audio_facts
from tests.support.owner_links import OTHER_LINK, WORK_LINK, read_under, set_link
from tests.support.preparation_pipeline import PRODUCER as _PRODUCER
from tests.support.preparation_pipeline import entry as _entry
from tests.support.preparation_pipeline import (
    install_settings_authority as _install_settings_authority,
)
from tests.support.review_cases import _report
from tests.unit.test_review_pipeline import _audio_entry

_WEEK = RESEARCH_INTERVAL_SECONDS
_PERIOD = REFRESH_INTERVAL_SECONDS
# The one work of the synthetic ebook cohort. Its phase is about 41 days into
# the period, so a weekly mark set near time zero comes before its slot.
_WORK = preparation_work_id("primary", "ebooks", "item-1")


@pytest.fixture
def application_path() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "application.sqlite3"
        repository = open_repository(path)
        _install_settings_authority(repository)
        repository.enter_shadow_preview(1, ())
        repository.close()
        yield path


def _restamped(report: MetadataReport, accessed: int) -> MetadataReport:
    """The same evidence, asked live at another time: a new report id."""
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=tuple(
            replace(value, accessed_at=provider_access_time(accessed))
            for value in report.providers
        ),
        cover_sources=report.cover_sources,
        audio=report.audio,
        companion=report.companion,
        library_languages=report.library_languages,
    )


def _failed(
    report: MetadataReport, status: ProviderStatus = ProviderStatus.UNAVAILABLE
) -> MetadataReport:
    """The same search with Open Library ending on `status`: by default
    unreachable."""
    return MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=(
            *(
                value
                for value in report.providers
                if value.provider != "open_library_primary"
            ),
            ProviderObservation(
                "open_library_primary", status, authority="open_library"
            ),
        ),
    )


def _answering(report: MetadataReport) -> MetadataReport:
    """The same search with Open Library answering that it found nothing: a
    source that answered, so its failure at a later search is one (#2357)."""
    return _failed(report, ProviderStatus.NO_MATCH)


def _item_report(item: str, title: str) -> MetadataReport:
    report = _report(title, "a", "b")
    return MetadataReport.create(
        target=TargetFacts("primary", "ebooks", item, default_target_fields(title)),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
    )


def _pipeline(
    path: Path,
    report: MetadataReport | tuple[MetadataReport, ...],
    now: int,
    *,
    unmatched: bool,
    researched: list[bool] | None = None,
    disposition: str | None = None,
) -> ReviewPreparationPipeline:
    reports = {
        value.target.item: value
        for value in (report if isinstance(report, tuple) else (report,))
    }
    entries: tuple[CatalogueEntry, ...] = tuple(
        replace(_entry(item, value.file.identity), library="ebooks")
        for item, value in reports.items()
    )

    def extract(repository, action: PipelineAction, claim_next: bool):
        if researched is not None:
            researched.append(action.research)
        report = reports[action.item_id]
        # As preparation does, the item's current report is the one replaced.
        current = repository.current_optional(
            "primary", "ebooks", action.item_id, report.file.identity
        )
        repository.publish(
            report,
            lambda: True,
            None if current is None else MetadataReport.from_json(current).report_id,
            after_publication=lambda bound, current: (
                bound.complete_review_extraction_publication(
                    action,
                    current.report_id,
                    now,
                    0,
                    disposition,
                    claim_next,
                    None,
                    unmatched,
                )
            ),
        )
        return report.report_id, True

    def propose(repository, report_id: str) -> str:
        proposal = evaluate_report(MetadataReport.from_json(repository.get(report_id)))
        repository.publish_proposal(proposal)
        return proposal.proposal_set_id

    def admit(repository, proposal_set_id: str) -> tuple[str, str | None]:
        proposal = ProposalSet.from_json(repository.get_proposal(proposal_set_id))
        value = json.loads(repository.admit_review_case(proposal))
        return value["status"], value.get("review_case_id")

    def project(repository, action: PipelineAction) -> str:
        outcome = repository.persist_shadow_outcome(
            action.review_case_id or "", now, staged_action=action
        )
        return "stale" if outcome == "stale" else "complete"

    return ReviewPreparationPipeline(
        repository_factory=lambda: open_repository(path),
        libraries=(("primary", "ebooks", "lib-1", _PRODUCER),),
        discover=lambda *_: (1, "a" * 64, entries),
        extract=extract,
        providers=lambda *_: (),
        propose=propose,
        admit=admit,
        project=project,
        clock=lambda: now,
    )


def _drain(pipeline: ReviewPreparationPipeline) -> int:
    pipeline.request("primary", "ebooks")
    steps = 0
    while pipeline.run_next(1):
        steps += 1
        assert steps < 20
    return steps


def _state(path: Path) -> tuple[object, ...]:
    repository = open_repository(path)
    try:
        work = repository._connection.execute(
            "SELECT stage,state,outcome,report_id,review_case_id,research_not_before "
            "FROM review_preparation_work"
        ).fetchone()
        current = repository._connection.execute(
            "SELECT report_id FROM current_metadata_reports"
        ).fetchone()[0]
        lineage = repository._connection.execute(
            "SELECT report_id FROM current_metadata_report_lineages"
        ).fetchone()[0]
        package = repository._connection.execute(
            "SELECT report_id,review_case_id FROM current_review_packages"
        ).fetchone()
    finally:
        repository.close()
    return work, current, lineage, package


def test_an_unchanged_research_keeps_the_open_case(application_path: Path) -> None:
    old = _report("Prepared once", "a", "b")
    new = _report("Searched again", "a", "c")
    assert old.file.identity == new.file.identity

    researched: list[bool] = []
    _drain(_pipeline(application_path, old, 20, unmatched=True, researched=researched))
    work, current, _lineage, package = _state(application_path)
    case = work[4]
    assert work == ("complete", "complete", "case", old.report_id, case, 20 + _WEEK)
    assert current == old.report_id
    assert package == (old.report_id, case)

    # Before the interval, a scan finds nothing to do.
    assert 1 == _drain(_pipeline(application_path, new, 20 + _WEEK - 1, unmatched=True))
    assert _state(application_path)[0] == work

    # Once it has passed, the item is extracted again. Still unmatched, the
    # new report is kept only as history: the case and its report stay
    # current, and the next search waits another interval.
    later = 20 + _WEEK
    # A count left from failures before it finished goes with a kept search
    # too (#2198).
    repository = open_repository(application_path)
    with repository._connection:
        repository._connection.execute(
            "UPDATE review_preparation_work SET failure_count=2"
        )
    repository.close()
    assert 2 == _drain(
        _pipeline(application_path, new, later, unmatched=True, researched=researched)
    )
    repository = open_repository(application_path)
    assert repository._connection.execute(
        "SELECT failure_count FROM review_preparation_work"
    ).fetchone() == (0,)
    repository.close()
    # Only the re-search is claimed as one, so only it asks providers live
    # instead of reusing a held answer (#1064).
    assert researched == [False, True]
    work, current, lineage, package = _state(application_path)
    assert work == ("complete", "complete", "case", old.report_id, case, later + _WEEK)
    assert current == lineage == old.report_id
    assert package == (old.report_id, case)
    repository = open_repository(application_path)
    assert json.loads(repository.get_review_case(case))["current"]
    assert repository.get(new.report_id)
    repository.close()

    # And the scan after that rests on the kept case: no work is queued.
    assert 1 == _drain(_pipeline(application_path, new, later + 1, unmatched=True))


def test_an_extraction_that_ends_its_work_says_so_once(application_path: Path) -> None:
    """The open page, the list and the preparation icon wait on this news (#2220).

    A report nothing identifies and a scheduled search that changes nothing both
    end at extraction, so no later stage speaks for them. One that goes on leaves
    the news to the stages after it.
    """
    old = _report("Prepared once", "a", "b")
    new = _report("Searched again", "a", "c")
    later = 20 + _WEEK

    def extracted(
        report: MetadataReport, now: int, disposition: str | None = None
    ) -> tuple[list[tuple[str, str | None]], list[tuple[str, str | None]]]:
        """What the extraction said, and what the stages after it said."""
        pipeline = _pipeline(
            application_path, report, now, unmatched=True, disposition=disposition
        )
        pipeline.request("primary", "ebooks")
        assert pipeline.run_next(1)
        said: list[tuple[str, str | None]] = []
        pipeline.attach_updates(lambda topic, subject: said.append((topic, subject)))
        assert pipeline.run_next(1)
        at_extraction = tuple(said)
        while pipeline.run_next(1):
            pass
        return list(at_extraction), said[len(at_extraction) :]

    ended = [("preparation", None), ("library", None)]
    said, after = extracted(old, 20)
    case = _state(application_path)[0][4]
    assert said == []
    assert [value for value in after if value[0] != "preparation"] == [
        ("library", case),
        ("case", case),
    ]

    # The scheduled search keeps the case, and the work ends there.
    assert extracted(new, later) == (ended, [])
    assert _state(application_path)[0][:3] == ("complete", "complete", "case")

    # Asked again for a withdrawn link, nothing identifies the work.
    repository = open_repository(application_path)
    with repository._connection:
        mark_preparation_work_fresh(
            repository._connection, "primary", "ebooks", "item-1"
        )
    repository.close()
    withdrawn = _restamped(new, later + 1)
    assert extracted(withdrawn, later + 1, "evidence_only") == (ended, [])
    assert _state(application_path)[0][:3] == ("complete", "complete", "evidence_only")


@pytest.mark.parametrize("fault", ("read_after_commit", "commit"))
def test_an_extraction_says_its_work_ended_only_once_that_is_committed(
    application_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """A read that fails straight after the commit leaves the work ended, so an
    open page still hears of it; a failed commit ended nothing (#2349)."""
    report = _report("Prepared once", "a", "b")
    pipeline = _pipeline(
        application_path, report, 20, unmatched=True, disposition="evidence_only"
    )
    pipeline.request("primary", "ebooks")
    assert pipeline.run_next(1)
    said: list[tuple[str, str | None]] = []
    pipeline.attach_updates(lambda topic, subject: said.append((topic, subject)))

    def fail(*_args: object) -> str:
        raise MetadataReportError("report persistence failed")

    if fault == "commit":
        settle = (
            SQLiteReviewPreparationRepository.complete_review_extraction_publication
        )

        def settle_then_fail(
            self: SQLiteReviewPreparationRepository, *args: Any, **kwargs: Any
        ) -> None:
            settle(self, *args, **kwargs)
            fail()

        monkeypatch.setattr(
            SQLiteReviewPreparationRepository,
            "complete_review_extraction_publication",
            settle_then_fail,
        )
    else:
        monkeypatch.setattr(SQLiteReportRepository, "get", fail)
    pipeline.run_next(1)
    monkeypatch.undo()
    ended = [("preparation", None), ("library", None)]
    if fault == "commit":
        repository = open_repository(application_path)
        assert not repository.current_optional(
            "primary", "ebooks", "item-1", report.file.identity
        )
        repository.close()
    else:
        assert _state(application_path)[0][:3] == (
            "complete",
            "complete",
            "evidence_only",
        )
    # Once: a failed commit is told by the failure it settles, and by no end.
    assert said == ended


def test_a_research_claimed_by_its_work_id_is_a_research_too(
    application_path: Path,
) -> None:
    """Both claim queries name a re-search, so neither reuses a held answer."""
    report = _report("Prepared once", "a", "b")
    _drain(_pipeline(application_path, report, 20, unmatched=True))
    later = 20 + _WEEK
    entry = replace(_entry("item-1", report.file.identity), library="ebooks")
    repository = open_repository(application_path)
    try:
        repository.request_review_scan("primary", "ebooks", "lib-1", _PRODUCER, later)
        discovery = repository.claim_review_pipeline_action(later)
        assert discovery is not None and discovery.stage == "discovery"
        assert not discovery.research
        repository.complete_review_discovery(discovery, 1, "a" * 64, (entry,), later)
        (work_id,) = repository._connection.execute(
            "SELECT work_id FROM review_preparation_work"
        ).fetchone()
        action = repository.claim_review_pipeline_work(work_id, later)
    finally:
        repository.close()
    assert action is not None and action.stage == "extraction"
    assert action.research is True
    assert action.refreshed is False


@pytest.mark.parametrize("by_work_id", [False, True])
def test_a_research_the_owner_refreshed_while_queued_carries_nothing(
    application_path: Path, by_work_id: bool
) -> None:
    """A verified write or an owner-link change after the search was queued
    leaves its mark but tells the claim, so no record is carried (ADR-0111)."""
    report = _report("Prepared once", "a", "b")
    _drain(_pipeline(application_path, report, 20, unmatched=True))
    later = 20 + _WEEK
    entry = replace(_entry("item-1", report.file.identity), library="ebooks")
    repository = open_repository(application_path)
    try:
        repository.request_review_scan("primary", "ebooks", "lib-1", _PRODUCER, later)
        discovery = repository.claim_review_pipeline_action(later)
        assert discovery is not None and discovery.stage == "discovery"
        repository.complete_review_discovery(discovery, 1, "a" * 64, (entry,), later)
        mark_preparation_work_fresh(
            repository._connection, "primary", "ebooks", "item-1"
        )
        action = (
            repository.claim_review_pipeline_work(_WORK, later)
            if by_work_id
            else repository.claim_review_pipeline_action(later)
        )
    finally:
        repository.close()
    assert action is not None and action.stage == "extraction"
    assert (action.research, action.refreshed) == (True, True)


def test_a_research_that_admits_a_recording_replaces_the_case(
    application_path: Path,
) -> None:
    old = _report("Prepared once", "a", "b")
    new = _report("Matched later", "a", "c")
    _drain(_pipeline(application_path, old, 20, unmatched=True))
    old_case = _state(application_path)[0][4]

    later = 20 + _WEEK
    assert 5 == _drain(_pipeline(application_path, new, later, unmatched=False))
    work, current, _lineage, package = _state(application_path)

    assert work[:4] == ("complete", "complete", "case", new.report_id)
    assert work[4] != old_case
    # A matched report is searched again at its slot, not weekly.
    assert work[5] == next_research_slot(_WORK, later + _WEEK)
    assert current == new.report_id
    assert package == (new.report_id, work[4])


def test_a_matched_preparation_comes_due_at_its_slot(
    application_path: Path,
) -> None:
    report = _report("Matched first time", "a", "b")
    researched: list[bool] = []
    _drain(
        _pipeline(application_path, report, 20, unmatched=False, researched=researched)
    )
    work = _state(application_path)[0]
    due = work[5]
    assert type(due) is int
    # Never within a week of being prepared, and never more than a period
    # after that week, at the work's own phase.
    assert due == next_research_slot(_WORK, 20 + _WEEK)
    assert 20 + _WEEK < due <= 20 + _WEEK + _PERIOD
    assert due % _PERIOD == int(_WORK[-16:], 16) % _PERIOD

    # Until then a scan finds nothing to do.
    assert 1 == _drain(_pipeline(application_path, report, due - 1, unmatched=False))
    assert _state(application_path)[0] == work

    # At its slot the work is extracted again and asks live (#1064). The same
    # evidence asked again keeps everything, and the next slot is a period on.
    again = _restamped(report, 1)
    assert again.report_id != report.report_id
    assert 2 == _drain(
        _pipeline(application_path, again, due, unmatched=False, researched=researched)
    )
    assert researched == [False, True]
    assert _state(application_path)[0] == (*work[:5], due + _PERIOD)


def _audio_report(title: str) -> MetadataReport:
    return MetadataReport.create(
        target=TargetFacts("primary", "fiction", "item", default_target_fields(title)),
        file=FileFacts(0, "1" * 64, "b" * 64, "m4b"),
        local_claims=(),
        local_reasons=("no_local_audio_claims",),
        providers=(),
        audio=single_track_audio_facts(),
    )


def _audio_scan(path: Path, report: MetadataReport, at: int) -> PipelineAction | None:
    repository = open_repository(path)
    try:
        repository.request_review_scan("primary", "fiction", "lib-1", _PRODUCER, at)
        discovery = repository.claim_review_pipeline_action(at + 1)
        assert discovery is not None and discovery.stage == "discovery"
        repository.complete_review_discovery(
            discovery,
            1,
            "a" * 64,
            (_audio_entry("item", report.file.identity),),
            at + 2,
        )
        extraction = repository.claim_review_pipeline_action(at + 3)
        if extraction is None:
            return None
        current = repository.current_optional(
            "primary", "fiction", "item", report.file.identity
        )
        repository.publish(
            report,
            lambda: True,
            None if current is None else MetadataReport.from_json(current).report_id,
            lambda value, published: value.complete_review_extraction_publication(
                extraction,
                published.report_id,
                at + 4,
                0,
                "evidence_only",
                recording_unmatched=not recording_admitted(report),
            ),
        )
        assert repository.claim_review_pipeline_action(at + 5) is None
        return extraction
    finally:
        repository.close()


def test_an_unmatched_audiobook_without_a_case_takes_the_new_evidence(
    application_path: Path,
) -> None:
    first = _audio_report("Recorded work")
    second = _audio_report("Recorded again")
    assert not recording_admitted(first)

    assert _audio_scan(application_path, first, 10) is not None
    work, current, _lineage, package = _state(application_path)
    assert work == (
        "complete",
        "complete",
        "evidence_only",
        first.report_id,
        None,
        14 + _WEEK,
    )
    assert package == (first.report_id, None)

    assert _audio_scan(application_path, second, 20) is None

    assert _audio_scan(application_path, second, 14 + _WEEK) is not None
    work, current, _lineage, package = _state(application_path)
    # No case to protect: the fresher evidence is the item's report.
    assert work == (
        "complete",
        "complete",
        "evidence_only",
        second.report_id,
        None,
        18 + 2 * _WEEK,
    )
    assert current == second.report_id
    assert package == (second.report_id, None)


@pytest.mark.parametrize(
    ("seconds", "link", "weekly"),
    [
        pytest.param(CLOSE, LINK, False, id="linked-past-the-tight-band"),
        pytest.param(STATED, LINK, False, id="linked-inside-it"),
        pytest.param(CLOSE, None, True, id="not-linked"),
    ],
)
def test_a_recording_the_owner_linked_waits_for_its_slot(
    application_path: Path,
    tmp_path: Path,
    seconds: int,
    link: OwnerLinkTarget | None,
    weekly: bool,
) -> None:
    """The owner named it, so it is matched whichever band keeps it (#2220)."""
    report = _linked_report(tmp_path / "linked", seconds, link=link)
    report = _recreated(
        report, target=replace(report.target, library="fiction", item="item")
    )
    assert _audio_scan(application_path, report, 10) is not None
    slot = next_research_slot(
        preparation_work_id("primary", "fiction", "item"), 14 + _WEEK
    )
    assert _state(application_path)[0][5] == (14 + _WEEK if weekly else slot)


def test_a_changed_file_clears_the_research_mark(application_path: Path) -> None:
    first = _audio_report("Recorded work")
    _audio_scan(application_path, first, 10)
    repository = open_repository(application_path)
    try:
        repository.request_review_scan("primary", "fiction", "lib-1", _PRODUCER, 20)
        discovery = repository.claim_review_pipeline_action(21)
        assert discovery is not None
        repository.complete_review_discovery(
            discovery,
            1,
            "a" * 64,
            (
                replace(
                    _audio_entry("item", first.file.identity),
                    source_fingerprint="9" * 64,
                ),
            ),
            22,
        )
        work = repository._connection.execute(
            "SELECT stage,state,research_not_before FROM review_preparation_work"
        ).fetchone()
    finally:
        repository.close()
    assert work == ("extraction", "queued", None)


def _stage_successor(path: Path, report: MetadataReport, at: int) -> object:
    repository = open_repository(path)
    try:
        target = report.target
        current = repository.current_optional(
            target.connection, target.library, target.item, report.file.identity
        )
        assert current is not None
        source = MetadataReport.from_json(current).report_id
        repository.publish(
            report,
            lambda: True,
            source,
            after_publication=lambda bound, value: bound.stage_provider_retry_successor(
                source, value, at
            ),
            expected_package=repository.current_review_package(
                target.connection, target.library, target.item
            ),
        )
        return repository._connection.execute(
            "SELECT stage,research_not_before FROM review_preparation_work"
        ).fetchone()
    finally:
        repository.close()


def test_a_matched_provider_retry_successor_waits_for_its_slot(
    application_path: Path,
) -> None:
    old = _report("Prepared once", "a", "b")
    _drain(_pipeline(application_path, old, 20, unmatched=True))
    assert _state(application_path)[0][5] == 20 + _WEEK

    # An ebook successor is never unmatched, as a recovered audiobook that
    # now admits a recording is not: it is searched again at its slot.
    assert _stage_successor(application_path, _report("Recovered", "a", "c"), 30) == (
        "provider",
        next_research_slot(_WORK, 30 + _WEEK),
    )


def test_an_unmatched_provider_retry_successor_waits_its_own_interval(
    application_path: Path,
) -> None:
    _audio_scan(application_path, _audio_report("Recorded work"), 10)
    assert _state(application_path)[0][5] == 14 + _WEEK

    assert _stage_successor(application_path, _audio_report("Recovered"), 30) == (
        "provider",
        30 + _WEEK,
    )


def test_a_slot_is_the_next_time_at_the_works_phase() -> None:
    """The slot is strictly after `t`, at the phase, within one period."""
    for item in range(40):
        work_id = preparation_work_id("primary", "ebooks", f"item-{item}")
        phase = int(work_id[-16:], 16) % _PERIOD
        for after in (0, 1, phase - 1, phase, phase + 1, 7 * _PERIOD + 12_345):
            slot = next_research_slot(work_id, after)
            assert after < slot <= after + _PERIOD
            assert slot % _PERIOD == phase
            # The next one is exactly one period on, and a slot is its own.
            assert next_research_slot(work_id, slot) == slot + _PERIOD
            assert next_research_slot(work_id, slot - 1) == slot


def test_slots_spread_evenly_across_the_period() -> None:
    """About a ninetieth of the works come due on each day of the period."""
    days = [0] * 90
    for item in range(9_000):
        work_id = preparation_work_id("primary", "ebooks", f"item-{item}")
        days[next_research_slot(work_id, 0) % _PERIOD // 86_400] += 1
    # 100 a day in expectation; a binomial spread stays well inside this.
    assert 60 < min(days) and max(days) < 140


def test_a_legacy_finished_work_takes_its_slot_at_the_next_scan(
    application_path: Path,
) -> None:
    """A work finished before scheduled searches is marked, not re-queued."""
    report = _report("Finished before", "a", "b")
    _drain(_pipeline(application_path, report, 20, unmatched=False))
    repository = open_repository(application_path)
    try:
        repository._connection.execute(
            "UPDATE review_preparation_work SET research_not_before=NULL"
        )
    finally:
        repository.close()
    work = _state(application_path)[0]

    scanned_at = 5 * _PERIOD
    assert 1 == _drain(_pipeline(application_path, report, scanned_at, unmatched=False))
    assert _state(application_path)[0] == (
        *work[:5],
        next_research_slot(_WORK, scanned_at + _WEEK),
    )


def _case_rows(path: Path) -> tuple[object, ...]:
    repository = open_repository(path)
    try:
        return tuple(
            repository._connection.execute(query).fetchall()
            for query in (
                "SELECT * FROM current_review_case_lineages",
                "SELECT * FROM current_review_packages",
                "SELECT * FROM review_cases",
                "SELECT * FROM review_case_transitions",
                "SELECT * FROM human_decisions",
                "SELECT * FROM proposal_sets",
            )
        )
    finally:
        repository.close()


def test_a_slot_search_with_the_same_proposals_keeps_everything(
    application_path: Path,
) -> None:
    report = _report("Prepared once", "a", "b")
    _drain(_pipeline(application_path, report, 20, unmatched=False))
    work, current, lineage, package = _state(application_path)
    before = _case_rows(application_path)
    due = work[5]
    assert type(due) is int

    again = _restamped(report, 1)
    # Raw ids differ on every live ask: only the content is compared.
    assert evaluate_report(again).proposal_set_id != (
        evaluate_report(report).proposal_set_id
    )
    assert 2 == _drain(_pipeline(application_path, again, due, unmatched=False))

    # The case, its lineage, package, transitions and decisions, and both
    # report pointers are as they were; no proposal set was stored.
    assert _case_rows(application_path) == before
    assert _state(application_path) == (
        (*work[:5], next_research_slot(_WORK, due + _WEEK)),
        current,
        lineage,
        package,
    )
    # The new report is kept as history only.
    repository = open_repository(application_path)
    try:
        assert repository.get(again.report_id)
        assert json.loads(repository.get_review_case(str(work[4])))["current"]
    finally:
        repository.close()


def test_a_slot_search_with_different_proposals_takes_the_ordinary_path(
    application_path: Path,
) -> None:
    report = _report("Prepared once", "a", "b")
    _drain(_pipeline(application_path, report, 20, unmatched=False))
    work = _state(application_path)[0]
    due = work[5]
    assert type(due) is int

    changed = _report("Titled differently", "a", "b")
    assert 5 == _drain(_pipeline(application_path, changed, due, unmatched=False))
    after, current, lineage, package = _state(application_path)
    assert after[:4] == ("complete", "complete", "case", changed.report_id)
    assert after[4] != work[4]
    assert after[5] == next_research_slot(_WORK, due + _WEEK)
    assert current == lineage == changed.report_id
    assert package == (changed.report_id, after[4])
    repository = open_repository(application_path)
    try:
        transitions = repository._connection.execute(
            "SELECT kind,from_review_case_id,to_review_case_id "
            "FROM review_case_transitions ORDER BY checkpoint"
        ).fetchall()
    finally:
        repository.close()
    assert transitions[-1] == ("superseded", work[4], after[4])


def test_a_failed_search_over_a_complete_report_replaces_nothing(
    application_path: Path,
) -> None:
    report = _answering(_report("Prepared once", "a", "b"))
    _drain(_pipeline(application_path, report, 20, unmatched=False))
    work, current, lineage, package = _state(application_path)
    before = _case_rows(application_path)
    due = work[5]
    assert type(due) is int

    # Even a search that would propose something else changes nothing when a
    # source that answered failed, and it is asked again within the week.
    failed = _failed(_report("Titled differently", "a", "b"))
    assert 2 == _drain(_pipeline(application_path, failed, due, unmatched=False))
    assert _case_rows(application_path) == before
    assert _state(application_path) == (
        (*work[:5], due + _WEEK),
        current,
        lineage,
        package,
    )


def test_a_failed_search_over_an_incomplete_report_takes_the_ordinary_path(
    application_path: Path,
) -> None:
    report = _failed(_report("Prepared once", "a", "b"))
    _drain(_pipeline(application_path, report, 20, unmatched=False))
    work = _state(application_path)[0]
    due = work[5]
    assert type(due) is int

    failed = _failed(_report("Titled differently", "a", "b"))
    assert 5 == _drain(_pipeline(application_path, failed, due, unmatched=False))
    after, current, _lineage, package = _state(application_path)
    assert after[:4] == ("complete", "complete", "case", failed.report_id)
    assert after[4] != work[4]
    assert current == failed.report_id
    assert package == (failed.report_id, after[4])


def test_a_failure_of_a_source_the_report_did_not_have_holds_nothing_back(
    application_path: Path,
) -> None:
    """Open Library is not in the kept report, so it supported no value
    there: its failure now changes nothing, and the changed proposals take
    the ordinary path (#2357)."""
    report = _report("Prepared once", "a", "b")
    _drain(_pipeline(application_path, report, 20, unmatched=False))
    work = _state(application_path)[0]
    due = work[5]
    assert type(due) is int

    failed = _failed(_report("Titled differently", "a", "b"))
    assert 5 == _drain(_pipeline(application_path, failed, due, unmatched=False))
    after, current, _lineage, package = _state(application_path)
    assert after[:4] == ("complete", "complete", "case", failed.report_id)
    assert after[4] != work[4]
    assert current == failed.report_id
    assert package == (failed.report_id, after[4])


def test_an_unmatched_audiobook_takes_the_content_rule_on_its_slot(
    application_path: Path,
) -> None:
    """Its weekly search keeps a case that admits no recording; its slot
    search keeps only what proposes the same (ADR-0089, ADR-0102)."""
    phase = int(_WORK[-16:], 16) % _PERIOD
    # Prepared three days before its slot, so the slot comes before the week.
    prepared = phase - 3 * 86_400
    report = _report("Prepared once", "a", "b")
    _drain(_pipeline(application_path, report, prepared, unmatched=True))
    work = _state(application_path)[0]
    assert work[5] == phase

    changed = _report("Titled differently", "a", "b")
    assert 5 == _drain(_pipeline(application_path, changed, phase, unmatched=True))
    after = _state(application_path)[0]
    assert after[:4] == ("complete", "complete", "case", changed.report_id)
    assert after[4] != work[4]
    # Back on its weekly cadence, which now comes before its next slot.
    assert after[5] == phase + _WEEK

    # That weekly search proposes something else again, and admits no
    # recording: the case stays, as ADR-0089 decided.
    weekly = _report("Titled a third way", "a", "b")
    assert 2 == _drain(
        _pipeline(application_path, weekly, phase + _WEEK, unmatched=True)
    )
    assert _state(application_path)[0] == (*after[:5], phase + 2 * _WEEK)


def test_the_comparison_reads_the_policy_through_the_injected_seam(
    application_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seam resolves through the composing repository at call time. With
    no policy bound, the report is evaluated as the proposal stage evaluates
    it then; a policy that cannot be read counts as a change."""
    report = _report("Prepared once", "a", "b")
    _drain(_pipeline(application_path, report, 20, unmatched=False))
    work = _state(application_path)[0]
    due = work[5]
    assert type(due) is int
    libraries: list[str] = []
    original = SQLiteMetadataReportRepository.current_resolved_metadata_policy

    def unbound(self: SQLiteMetadataReportRepository, library: str) -> None:
        libraries.append(library)
        assert original(self, library) is None

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "current_resolved_metadata_policy", unbound
    )
    assert 2 == _drain(
        _pipeline(application_path, _restamped(report, 1), due, unmatched=False)
    )
    assert libraries == ["ebooks"]
    assert _state(application_path)[0][4] == work[4]

    def unreadable(self: SQLiteMetadataReportRepository, library: str) -> None:
        # Only publication's read fails; the proposal stage reads it again.
        libraries.append(library)
        if len(libraries) == 2:
            raise MetadataReportError("active metadata policy is unavailable")
        assert original(self, library) is None

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "current_resolved_metadata_policy", unreadable
    )
    later = next_research_slot(_WORK, due + _WEEK)
    assert 5 == _drain(
        _pipeline(application_path, _restamped(report, 2), later, unmatched=False)
    )
    # Taken as a change: the ordinary path proposes and admits again.
    assert len(libraries) > 2
    assert _state(application_path)[0][3] == _restamped(report, 2).report_id


def test_a_backlog_after_downtime_drains_and_relocks_to_each_phase(
    application_path: Path,
) -> None:
    reports = tuple(_item_report(f"item-{item}", "Prepared once") for item in range(4))
    _drain(_pipeline(application_path, reports, 20, unmatched=False))

    # A year without a scan: every work is long overdue. The next scan queues
    # them all and the pipeline claims them one at a time.
    resumed = 20 + 4 * _PERIOD
    researched: list[bool] = []
    again = tuple(_restamped(value, 1) for value in reports)
    assert 1 + len(reports) == _drain(
        _pipeline(
            application_path, again, resumed, unmatched=False, researched=researched
        )
    )
    assert researched == [True] * len(reports)
    repository = open_repository(application_path)
    try:
        marks = dict(
            repository._connection.execute(
                "SELECT work_id,research_not_before FROM review_preparation_work "
                "WHERE state='complete'"
            ).fetchall()
        )
    finally:
        repository.close()
    assert len(marks) == len(reports)
    for work_id, mark in marks.items():
        assert mark == next_research_slot(work_id, resumed + _WEEK)
        assert mark % _PERIOD == int(work_id[-16:], 16) % _PERIOD


def test_a_search_that_now_identifies_nothing_never_takes_a_case_away(
    application_path: Path,
) -> None:
    """A slot search whose report admits no work identity keeps the case, and
    a later search that admits it again returns the work to its slot."""
    report = _report("Prepared once", "a", "b")
    _drain(_pipeline(application_path, report, 20, unmatched=False))
    work, current, lineage, package = _state(application_path)
    before = _case_rows(application_path)
    due = work[5]
    assert type(due) is int

    lost = _report("Identified as nothing", "a", "b")
    assert 1 + 1 == _drain(
        _pipeline(
            application_path, lost, due, unmatched=True, disposition="evidence_only"
        )
    )
    assert _case_rows(application_path) == before
    # Searched weekly while it admits no recording, as ADR-0089 says.
    assert _state(application_path) == (
        (*work[:5], due + _WEEK),
        current,
        lineage,
        package,
    )
    repository = open_repository(application_path)
    try:
        assert json.loads(repository.get_review_case(str(work[4])))["current"]
    finally:
        repository.close()

    # Found again, with the same proposals: everything stays and the work
    # is back on its slot.
    found = _restamped(report, 1)
    assert 2 == _drain(_pipeline(application_path, found, due + _WEEK, unmatched=False))
    assert _case_rows(application_path) == before
    assert _state(application_path)[0] == (*work[:5], due + _PERIOD)


# The same recording, named by an identifiers file and by a search that showed
# the owner its running time: one digest, another band (#2220).
_FILE_RECORDING = OwnerLinkTarget(OwnerLinkScope.RECORDING, None, "B000000001", None)
_SEARCHED_RECORDING = OwnerLinkTarget(
    OwnerLinkScope.RECORDING, "audible_catalog", "B000000001", "A Title"
)


def _relink(path: Path, report: MetadataReport, link: OwnerLinkTarget | None) -> None:
    repository = open_repository(path)
    try:
        set_link(repository._connection, report, link)
    finally:
        repository.close()


def _searched_while_relinking(
    path: Path,
    reason: str,
    read: OwnerLinkTarget | None,
    *links: OwnerLinkTarget | None,
) -> tuple[tuple[object, ...], MetadataReport, str]:
    """Prepare a work under `read`, then change its link to each of `links`
    while its due search waits in the queue, and let the search run under the
    last. Return the rows before it, its report and the first case."""
    report = _answering(_report("Prepared once", "a", "b"))
    if read is not None:
        _relink(path, report, read)
    _drain(_pipeline(path, read_under(report, read), 20, unmatched=False))
    work = _state(path)[0]
    due, case = work[5], work[4]
    assert type(due) is int and type(case) is str
    before = _case_rows(path)

    new = {
        "same": _restamped(report, 1),
        "failed": _failed(report),
        "nothing": _report("Identified as nothing", "a", "b"),
    }[reason]
    new = read_under(new, links[-1])
    pipeline = _pipeline(
        path,
        new,
        due,
        unmatched=reason == "nothing",
        disposition="evidence_only" if reason == "nothing" else None,
    )
    pipeline.request("primary", "ebooks")
    assert pipeline.run_next(1)
    for link in links:
        _relink(path, report, link)
    while pipeline.run_next(1):
        pass
    return before, new, case


@pytest.mark.parametrize("reason", ["same", "failed", "nothing"])
@pytest.mark.parametrize(
    ("read", "link"),
    [
        pytest.param(None, WORK_LINK, id="added"),
        pytest.param(WORK_LINK, None, id="withdrawn"),
        pytest.param(_FILE_RECORDING, _SEARCHED_RECORDING, id="confirmed"),
    ],
)
def test_a_search_that_read_a_changed_link_keeps_nothing(
    application_path: Path,
    read: OwnerLinkTarget | None,
    link: OwnerLinkTarget | None,
    reason: str,
) -> None:
    """The owner changed the link while the search was queued. Whatever would
    have kept the old report, its case never read the current link, so the
    work takes the new reading and nothing is left waiting for one (#2246)."""
    _, new, old_case = _searched_while_relinking(application_path, reason, read, link)

    work, current, _, package = _state(application_path)
    case = work[4]
    assert work[:4] == (
        "complete",
        "complete",
        "evidence_only" if reason == "nothing" else "case",
        new.report_id,
    )
    assert current == new.report_id
    assert package == (new.report_id, case)
    assert (case is None) is (reason == "nothing")
    assert case != old_case
    repository = open_repository(application_path)
    try:
        connection = repository._connection
        assert connection.execute(
            "SELECT count(*) FROM review_cases WHERE "
            + _link_unread_case_sql("review_cases.review_case_id")
        ).fetchone() == (0,)
        assert case is None or owner_link_bound(connection, case)
        assert connection.execute(
            "SELECT refresh_requested FROM review_preparation_work"
        ).fetchone() == (0,)
    finally:
        repository.close()


@pytest.mark.parametrize("reason", ["same", "failed", "nothing"])
def test_a_search_that_read_the_same_link_keeps_the_case(
    application_path: Path, reason: str
) -> None:
    """A link changed and put back while the search was queued is the one the
    kept report read, so ADR-0102's reasons hold as for an unlinked work."""
    before, _, case = _searched_while_relinking(
        application_path, reason, WORK_LINK, OTHER_LINK, WORK_LINK
    )
    assert _case_rows(application_path) == before
    assert _state(application_path)[0][:3] == ("complete", "complete", "case")
    assert _state(application_path)[0][4] == case


def test_a_search_that_identifies_nothing_over_no_case_names_no_case(
    application_path: Path,
) -> None:
    """With no case to keep, the ordinary path records the evidence, and no
    pointer is left naming a case."""
    report = _report("Nothing to ask", "a", "b", actionable=False)
    _drain(_pipeline(application_path, report, 20, unmatched=False))
    work, _current, _lineage, package = _state(application_path)
    assert work[2] == "no_case" and package[1] is None
    due = work[5]
    assert type(due) is int

    lost = _report("Identified as nothing", "a", "b", actionable=False)
    assert 2 == _drain(
        _pipeline(
            application_path, lost, due, unmatched=True, disposition="evidence_only"
        )
    )
    after, current, lineage, package = _state(application_path)
    assert after[:5] == ("complete", "complete", "evidence_only", lost.report_id, None)
    assert current == lineage == lost.report_id
    assert package == (lost.report_id, None)
    repository = open_repository(application_path)
    try:
        assert repository._connection.execute(
            "SELECT outcome,review_case_id FROM current_review_case_lineages"
        ).fetchall() == [("no_case", None)]
        assert repository._connection.execute(
            "SELECT outcome FROM current_review_packages"
        ).fetchall() == [("evidence_only",)]
    finally:
        repository.close()


def test_a_refresh_that_identifies_nothing_retires_the_case(
    application_path: Path,
) -> None:
    """Outside a scheduled search, a report that now identifies nothing
    retires the case the package no longer names (#1953); identified again
    from a new report, preparation admits a new case, current again."""
    report = _report("Prepared once", "a", "b")
    _drain(_pipeline(application_path, report, 20, unmatched=False))
    work = _state(application_path)[0]
    case_id = work[4]
    assert work[2] == "case" and type(case_id) is str
    lineage_before = _case_rows(application_path)[0][0]

    # A changed file at a time that is no fired mark: the ordinary path.
    lost = _report("Identified as nothing", "c", "d")
    _drain(
        _pipeline(
            application_path, lost, 40, unmatched=True, disposition="evidence_only"
        )
    )
    after, *_reports, package = _state(application_path)
    assert after[:5] == ("complete", "complete", "evidence_only", lost.report_id, None)
    assert package == (lost.report_id, None)
    repository = open_repository(application_path)
    try:
        lineage = repository._connection.execute(
            "SELECT proposal_set_id,report_id,review_case_id,checkpoint,outcome "
            "FROM current_review_case_lineages"
        ).fetchall()
        proposal_id, report_id = lineage_before[3:5]
        assert lineage == [(proposal_id, report_id, None, 2, "retired")]
        assert repository._connection.execute(
            "SELECT actor,kind,reason,from_review_case_id,to_review_case_id,"
            "proposal_set_id,report_id FROM review_case_transitions "
            "ORDER BY checkpoint DESC LIMIT 1"
        ).fetchone() == (
            "review-preparation-v1",
            "retired",
            "unidentified",
            case_id,
            None,
            proposal_id,
            report_id,
        )
        assert repository._connection.execute(
            "SELECT outcome,review_case_id FROM current_review_packages"
        ).fetchall() == [("evidence_only", None)]
        assert not json.loads(repository.get_review_case(case_id))["current"]
    finally:
        repository.close()

    # Identified again: preparation admits its case afresh, current again.
    found = _report("Prepared once", "e", "f")
    _drain(_pipeline(application_path, found, 60, unmatched=False))
    again = _state(application_path)[0]
    assert again[2] == "case" and type(again[4]) is str and again[4] != case_id
    repository = open_repository(application_path)
    try:
        assert repository._connection.execute(
            "SELECT review_case_id,outcome FROM current_review_case_lineages"
        ).fetchall() == [(again[4], "admitted")]
        assert json.loads(repository.get_review_case(again[4]))["current"]
    finally:
        repository.close()


@pytest.mark.parametrize("disposition", [None, "evidence_only"])
@pytest.mark.parametrize("leftover", [False, True], ids=["no-lineage", "leftover"])
def test_a_failed_search_over_complete_evidence_replaces_nothing(
    application_path: Path, leftover: bool, disposition: str | None
) -> None:
    """A complete evidence-only report stays current through a failed search,
    whether or not an earlier preparation left a caseless lineage beside it."""
    report = _answering(_report("Nothing to ask", "a", "b", actionable=False))
    if leftover:
        # Prepared to no case, then a search that identified nothing.
        _drain(_pipeline(application_path, report, 20, unmatched=False))
        due = _state(application_path)[0][5]
        assert type(due) is int
        report = _answering(
            _report("Identified as nothing", "a", "b", actionable=False)
        )
        _drain(
            _pipeline(
                application_path,
                report,
                due,
                unmatched=False,
                disposition="evidence_only",
            )
        )
    else:
        _drain(
            _pipeline(
                application_path,
                report,
                20,
                unmatched=False,
                disposition="evidence_only",
            )
        )
    work, current, lineage, package = _state(application_path)
    assert work[2] == "evidence_only" and current == report.report_id
    before = _case_rows(application_path)
    assert bool(before[0]) is leftover
    due = work[5]
    assert type(due) is int

    failed = _failed(_report("Titled differently", "a", "b", actionable=False))
    assert 2 == _drain(
        _pipeline(
            application_path, failed, due, unmatched=False, disposition=disposition
        )
    )
    assert _case_rows(application_path) == before
    assert _state(application_path) == (
        (*work[:5], due + _WEEK),
        current,
        lineage,
        package,
    )


def test_a_deterministic_provider_status_is_an_answer_not_a_failure(
    application_path: Path,
) -> None:
    """A candidate limit is an answer, not a failed search (ADR-0102
    decision 5): the content rule decides, and the work keeps its slot."""
    report = _report("Prepared once", "a", "b")
    _drain(_pipeline(application_path, report, 20, unmatched=False))
    work, current, lineage, package = _state(application_path)
    due = work[5]
    assert type(due) is int

    limited = _failed(report, ProviderStatus.CANDIDATE_LIMIT_EXCEEDED)
    assert 2 == _drain(_pipeline(application_path, limited, due, unmatched=False))
    assert _state(application_path) == (
        (*work[:5], next_research_slot(_WORK, due + _WEEK)),
        current,
        lineage,
        package,
    )


def test_a_slot_passed_since_a_weekly_mark_makes_a_slot_search(
    application_path: Path,
) -> None:
    """A weekly mark that fires late, after the work's slot has gone by since
    its last preparation, is that period's slot search (ADR-0102)."""
    phase = int(_WORK[-16:], 16) % _PERIOD
    prepared = phase - _WEEK - 86_400
    report = _report("Prepared once", "a", "b")
    _drain(_pipeline(application_path, report, prepared, unmatched=True))
    work = _state(application_path)[0]
    # Its weekly mark comes a day before its slot.
    assert work[5] == phase - 86_400

    # The search runs a day after the slot: proposals that differ replace
    # the case, though the audiobook again admits no recording.
    changed = _report("Titled differently", "a", "b")
    late = phase + 86_400
    assert 5 == _drain(_pipeline(application_path, changed, late, unmatched=True))
    after = _state(application_path)[0]
    assert after[:4] == ("complete", "complete", "case", changed.report_id)
    assert after[4] != work[4]
    assert after[5] == late + _WEEK


def test_a_recovery_reset_is_a_fresh_start_not_a_scheduled_search(
    application_path: Path,
) -> None:
    """A changed producer resets a scan's work and its marks, so the work is
    claimed to reuse held answers and its publication takes the ordinary path."""
    report = _report("Prepared once", "a", "b")
    _drain(_pipeline(application_path, report, 20, unmatched=False))
    entry = replace(_entry("item-1", report.file.identity), library="ebooks")
    repository = open_repository(application_path)
    try:
        # The scan that prepared it is still processing other work when the
        # library's producer changes.
        repository._connection.execute(
            "UPDATE review_preparation_scans SET state='processing'"
        )
        assert repository._connection.execute(
            "SELECT state FROM review_preparation_work"
        ).fetchone() == ("complete",)
        repository.recover_review_pipeline((("primary", "ebooks", "lib-1", "e" * 64),))
        assert repository._connection.execute(
            "SELECT stage,research_not_before FROM review_preparation_work"
        ).fetchone() == ("extraction", None)
        discovery = repository.claim_review_pipeline_action(40)
        assert discovery is not None and discovery.stage == "discovery"
        repository.complete_review_discovery(discovery, 1, "a" * 64, (entry,), 41)
        action = repository.claim_review_pipeline_action(42)
        assert action is not None and action.stage == "extraction"
        assert action.research is False
        _publish_receipt(repository, action, _restamped(report, 1), 43)
        assert repository._connection.execute(
            "SELECT stage,state FROM review_preparation_work"
        ).fetchone() == ("proposal", "queued")
    finally:
        repository.close()


def test_only_a_fired_mark_makes_a_scheduled_search(application_path: Path) -> None:
    """A work back at extraction while its mark is still ahead is claimed to
    reuse held answers, and its publication takes the ordinary path."""
    report = _report("Prepared once", "a", "b")
    _drain(_pipeline(application_path, report, 20, unmatched=False))
    due = _state(application_path)[0][5]
    assert type(due) is int
    entry = replace(_entry("item-1", report.file.identity), library="ebooks")
    repository = open_repository(application_path)
    try:
        repository.request_review_scan("primary", "ebooks", "lib-1", _PRODUCER, 30)
        discovery = repository.claim_review_pipeline_action(31)
        assert discovery is not None
        repository.complete_review_discovery(discovery, 1, "a" * 64, (entry,), 32)
        repository._connection.execute(
            "UPDATE review_preparation_work SET stage='extraction',state='queued',"
            "outcome=NULL"
        )
        action = repository.claim_review_pipeline_action(33)
        assert action is not None and action.stage == "extraction"
        assert action.research is False
        assert due > 34
        _publish_receipt(repository, action, _restamped(report, 1), 34)
        assert repository._connection.execute(
            "SELECT stage,state FROM review_preparation_work"
        ).fetchone() == ("proposal", "queued")
    finally:
        repository.close()


def _publish_receipt(
    repository: SQLiteMetadataReportRepository,
    action: PipelineAction,
    report: MetadataReport,
    at: int,
) -> None:
    current = repository.current_optional(
        "primary", "ebooks", "item-1", report.file.identity
    )
    repository.publish(
        report,
        lambda: True,
        None if current is None else MetadataReport.from_json(current).report_id,
        after_publication=lambda bound, value: (
            bound.complete_review_extraction_publication(
                action, value.report_id, at, 0, None, False, None, False
            )
        ),
    )
