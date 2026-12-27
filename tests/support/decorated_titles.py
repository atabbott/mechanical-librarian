"""A title report whose sources differ from it only by decoration."""

from __future__ import annotations

from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from tests.support.proposal_evidence import (
    _fields,
    _report,
    consensus_local_title,
    consensus_provider_title,
)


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
