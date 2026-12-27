"""Lookups whose answers identity admission refused, and the lanes that made them."""

from __future__ import annotations

from mechanical_librarian.application.metadata_report import (
    MetadataDiscoveryLane,
    MetadataDiscoveryPlan,
    ProviderLaneResult,
    TargetSnapshot,
    metadata_discovery_plan,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    default_target_fields,
)

TITLE = "Example Book: A Test"


AUTHOR = "R. F. Example"


# The same person with the initials respelled: the closed comparison refuses
# it, and the level path's fold admits it.
FOLDED = "R.F. Example"


PROVIDER = "google_books"


def _fields(author: str = AUTHOR) -> tuple[TargetField, ...]:
    return tuple(
        TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, (author,))
        if field.destination is TargetDestination.AUTHORS
        else field
        for field in default_target_fields(TITLE)
    )


def _plan(author: str = AUTHOR) -> MetadataDiscoveryPlan:
    claim = LocalClaim.create(
        kind=ClaimKind.TITLE,
        observed=TITLE,
        canonical=TITLE,
        excerpt=TITLE,
        applicability="not_applicable",
        basis="target_metadata",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        scope=ClaimScope.WORK,
    )
    return metadata_discovery_plan(
        TargetSnapshot("ebook", TITLE, (), fields=_fields(author)), (claim,)
    )


def _work_lane(author: str = AUTHOR) -> MetadataDiscoveryLane:
    (lane,) = (
        value for value in _plan(author).lanes if value.kind is ProviderQueryKind.WORK
    )
    return lane


def _candidate(
    identity: str,
    *,
    title: str = TITLE,
    author: str = FOLDED,
    work: str = "unresolved",
    descriptions: int = 0,
    provider: str = PROVIDER,
) -> ProviderCandidate:
    specifications = (
        (ClaimKind.TITLE, title, None),
        (ClaimKind.CREATOR, author, "author"),
        *((ClaimKind.DESCRIPTION, "\U0001f4da" * 16_384, None),) * descriptions,
    )
    return ProviderCandidate(
        identity,
        work,
        tuple(
            ProviderClaim.create(
                provider=provider,
                candidate=identity,
                kind=kind,
                value=value,
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
                role=role,
                raw_order=order,
            )
            for order, (kind, value, role) in enumerate(specifications)
        ),
    )


def _refused_lane(
    *refused: ProviderCandidate, author: str = AUTHOR
) -> ProviderLaneResult:
    return ProviderLaneResult(
        _work_lane(author), ProviderStatus.NO_MATCH, identity_refused_candidates=refused
    )


def _report(*providers: ProviderObservation, author: str = AUTHOR) -> MetadataReport:
    plan = _plan(author)
    report = MetadataReport.create(
        target=TargetFacts("primary", "ebooks", "item-1", _fields(author)),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=plan.local_claims,
        local_reasons=("no_opening_claims",),
        providers=providers,
    )
    return MetadataReport.from_json(report.to_json())
