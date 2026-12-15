"""Synthetic evidence an owner's book link brings into a report (#1477)."""

from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    ProviderCandidate,
    ProviderClaim,
    ProviderLaneCandidate,
    ProviderLaneObservation,
    ProviderQueryKind,
    ProviderStatus,
    discovery_lane_identity,
    provider_lane_candidate_reference,
)

LINKED_TITLE = "Linked Title"
LINKED_AUTHOR = "Linked Author"


def linked_candidate(provider: str, identity: str, work: str) -> ProviderCandidate:
    return ProviderCandidate(
        identity,
        work,
        (
            ProviderClaim.create(
                provider=provider,
                candidate=identity,
                kind=ClaimKind.TITLE,
                value=LINKED_TITLE,
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
            ),
            ProviderClaim.create(
                provider=provider,
                candidate=identity,
                kind=ClaimKind.CREATOR,
                value=LINKED_AUTHOR,
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
                role="author",
                raw_order=1,
            ),
        ),
    )


def link_lane(
    provider: str,
    link: str,
    candidate: ProviderCandidate | None,
    *,
    status: ProviderStatus,
) -> ProviderLaneObservation:
    identity = discovery_lane_identity({"kind": "link", "link": link})
    return ProviderLaneObservation(
        identity,
        ProviderQueryKind.LINK,
        status,
        candidates=()
        if candidate is None
        else (
            ProviderLaneCandidate(
                provider_lane_candidate_reference(
                    provider, identity, candidate.identity, candidate.work_identity
                ),
                candidate.identity,
                candidate.work_identity,
            ),
        ),
    )
