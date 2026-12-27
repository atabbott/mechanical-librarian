"""A small library whose books carry different kinds of cover and title flags."""

from __future__ import annotations

from dataclasses import replace

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderObservation,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetFieldState,
    default_target_fields,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.review_cases import _report


def _titled_provider(index: int, title: str) -> ProviderObservation:
    """A provider candidate that states `title`, as D8 reads it."""
    candidate = f"edition-{index}"
    return ProviderObservation(
        "hardcover_primary",
        ProviderStatus.CANDIDATES,
        (),
        (
            ProviderCandidate(
                candidate,
                f"{candidate}-work",
                (
                    ProviderClaim.create(
                        provider="hardcover_primary",
                        candidate=candidate,
                        kind=ClaimKind.TITLE,
                        value=title,
                        state=FieldState.VALID,
                        scope=ClaimScope.WORK,
                        applicability="not_applicable",
                        raw_order=0,
                    ),
                ),
                (),
            ),
        ),
        authority="hardcover",
    )


def _work(
    index: int,
    title: str,
    *,
    authors: tuple[str, ...] = (),
    narrators: tuple[str, ...] = (),
    source_title: str | None = None,
) -> MetadataReport:
    """A synthetic ebook; with `source_title`, a provider states that title."""
    values = {
        TargetDestination.AUTHORS: authors,
        TargetDestination.NARRATORS: narrators,
    }
    fields = tuple(
        replace(field, state=TargetFieldState.VALUE, value=values[field.destination])
        if values.get(field.destination)
        else field
        for field in default_target_fields(title)
    )
    source = _report(actionable=False)
    return MetadataReport.create(
        target=TargetFacts("primary", "ebooks", f"work-{index:04d}", fields),
        file=FileFacts(0, f"{index + 1:064x}", f"{index + 7001:064x}"),
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=(
            (ProviderObservation(f"provider-{index}", ProviderStatus.NO_MATCH),)
            if source_title is None
            else (_titled_provider(index, source_title),)
        ),
    )


def _publish(
    repository: SQLiteMetadataReportRepository, report: MetadataReport
) -> None:
    repository.publish(report, lambda: True)
    proposal = evaluate_report(report)
    repository.publish_proposal(proposal)
    repository.admit_review_case(proposal)
