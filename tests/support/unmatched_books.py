"""Books no provider matched, published as the product publishes them."""

from __future__ import annotations

from collections.abc import Callable
from typing import cast

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.adapters.persistence.provider_recovery import (
    ProviderRecoveryJob,
)
from mechanical_librarian.application.metadata_report import ReportRepository
from mechanical_librarian.application.review_pipeline import PipelineAction
from mechanical_librarian.domain.metadata_report import (
    DispatchOutcome,
    FileFacts,
    MetadataReport,
    ProviderObservation,
    ProviderStatus,
    TargetFacts,
    default_target_fields,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.audiobook_providers import work_plan
from tests.support.audiobook_reports import (
    audio_local_claims,
    audio_target_fields,
    recording_lookup_hint_report,
    single_track_audio_facts,
)


def _for(report: MetadataReport, library: str, item: str) -> MetadataReport:
    """The same evidence, published for another work."""
    return MetadataReport.create(
        target=TargetFacts(
            report.target.connection, library, item, report.target.fields
        ),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        cover_sources=report.cover_sources,
        audio=report.audio,
    )


def _ebook(item: str, *statuses: ProviderStatus) -> MetadataReport:
    """A caseless ebook whose providers ended in the given statuses."""
    return MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", item, default_target_fields(f"Work {item}")
        ),
        file=FileFacts(0, "c" * 64, "d" * 64),
        local_claims=(),
        local_reasons=("no_opening_claims",),
        providers=tuple(
            ProviderObservation(f"provider-{index}", status)
            for index, status in enumerate(statuses)
        ),
    )


def _audiobook(item: str, *providers: ProviderObservation) -> MetadataReport:
    return MetadataReport.create(
        target=TargetFacts("primary", "audio", item, audio_target_fields()),
        file=FileFacts(0, "e" * 64, "b" * 64, "m4b"),
        local_claims=work_plan(*audio_local_claims()).local_claims,
        local_reasons=("embedded_tag_duration",),
        providers=tuple(sorted(providers, key=lambda value: value.provider)),
        audio=single_track_audio_facts(),
    )


def _refused(item: str, *others: ProviderObservation) -> MetadataReport:
    """An audiobook whose Audible ladder found products admission refused."""
    base = recording_lookup_hint_report()
    (lane,) = base.providers[0].lanes
    assert lane.dispatch is not None
    assert lane.dispatch.outcome is DispatchOutcome.REFUSED
    return _audiobook(item, *base.providers, *others)


def _publish(
    repository: SQLiteMetadataReportRepository, report: MetadataReport
) -> None:
    repository.publish(report, lambda: True)
    proposal = evaluate_report(report)
    repository.publish_proposal(proposal)
    repository.admit_review_case(proposal)


def _recovery_job(item: str, report_id: str) -> ProviderRecoveryJob:
    """A job enrolled as enrollment does it: its member is the package report."""
    return ProviderRecoveryJob(
        "google",
        "google_books",
        "books",
        1,
        report_id,
        "primary",
        "ebooks",
        item,
        f"file-{item}",
        report_id,
        "proposal",
        report_id,
        "case",
        1,
        "admitted",
        '["work"]',
    )


def _completes_without_identity(
    action: PipelineAction, at: int
) -> Callable[[ReportRepository, MetadataReport], None]:
    """Finish an extraction on the outcome no admitted work identity leaves."""

    def complete(value: ReportRepository, published: MetadataReport) -> None:
        cast(
            SQLiteMetadataReportRepository, value
        ).complete_review_extraction_publication(
            action, published.report_id, at, 0, "evidence_only"
        )

    return complete
