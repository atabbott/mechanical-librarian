"""A title report whose sources differ from it only by decoration."""

from __future__ import annotations

from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
    TargetField,
    TargetFieldState,
    TargetSeries,
)
from mechanical_librarian.domain.proposal_set import ProposalResult, evaluate_report
from tests.support.proposal_evidence import (
    _fields,
    _report,
    consensus_local_title,
    consensus_provider_title,
)
from tests.support.proposal_evidence import consensus_local_title as _local_title


def _title_report(
    target: str, local: str | None, providers: tuple[str, ...]
) -> MetadataReport:
    title = TargetField(TargetDestination.TITLE, TargetFieldState.VALUE, target)
    return _report(
        title=target,
        fields=_fields(target, title=title),
        local_claims=(consensus_local_title(local),) if local else (),
        providers=tuple(
            consensus_provider_title(provider, value)
            for provider, value in zip(
                ("open_library", "hardcover"), providers, strict=False
            )
        ),
    )


_DECORATED = "Plain Work [ISBN 9780306406157]"


def _title_result(
    *,
    current: str,
    providers: tuple,
    local: str | None = None,
    series: tuple[TargetSeries, ...] | None = None,
) -> ProposalResult:
    overrides = {
        "title": TargetField(
            TargetDestination.TITLE,
            TargetFieldState.VALUE,
            current,
        )
    }
    if series is not None:
        overrides["series"] = TargetField(
            TargetDestination.SERIES,
            TargetFieldState.VALUE,
            series,
        )
    report = _report(
        title=current,
        fields=_fields(current, **overrides),
        local_claims=(_local_title(current if local is None else local),),
        providers=providers,
    )
    results = {result.destination: result for result in evaluate_report(report).results}
    return results[TargetDestination.TITLE]
