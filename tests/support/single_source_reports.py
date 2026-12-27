"""Reports in which one source alone states a value."""

from __future__ import annotations

from dataclasses import replace

from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    MetadataReport,
    ProviderClaim,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
)


def _with_publisher(
    report: MetadataReport, current: str, proposed: tuple[str, ...]
) -> MetadataReport:
    """State `proposed` publishers on every candidate and `current` on the item."""
    providers = tuple(
        replace(
            provider,
            candidates=tuple(
                replace(
                    candidate,
                    claims=candidate.claims
                    + tuple(
                        ProviderClaim.create(
                            provider=provider.provider,
                            candidate=candidate.identity,
                            kind=ClaimKind.PUBLISHER,
                            value=value,
                            state=FieldState.VALID,
                            scope=ClaimScope.EDITION,
                            applicability="not_applicable",
                            raw_order=60 + index,
                        )
                        for index, value in enumerate(proposed)
                    ),
                )
                for candidate in provider.candidates
            ),
        )
        for provider in report.providers
    )
    fields = tuple(
        TargetField(TargetDestination.PUBLISHER, TargetFieldState.VALUE, current)
        if field.destination is TargetDestination.PUBLISHER
        else field
        for field in report.target.fields
    )
    return MetadataReport.create(
        target=TargetFacts(
            report.target.connection,
            report.target.library,
            report.target.item,
            fields,
        ),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=providers,
        audio=report.audio,
    )
