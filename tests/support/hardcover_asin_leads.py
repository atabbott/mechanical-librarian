"""Hardcover editions that an audiobook's ASIN leads to."""

from __future__ import annotations

from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    ProviderCandidate,
    ProviderClaim,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
)
from tests.support.carried_recordings import _TITLE

# The file is 58,244 s long; the editions and products below are judged
# against it.
_LOCAL = 58_244


_WORK = "hardcover-work-0000000010"


def _edition(
    edition_id: int, seconds: int, narrator: str, asin: str | None
) -> ProviderCandidate:
    identity = f"hardcover-edition-{edition_id:010d}"
    values: list[tuple[ClaimKind, str, str | None]] = []
    if asin is not None:
        values.append((ClaimKind.ASIN, asin, None))
    values += [
        (ClaimKind.DURATION, f"{seconds}.000", None),
        (ClaimKind.CONTRIBUTOR, narrator, "narrator"),
    ]
    return ProviderCandidate(
        identity,
        _WORK,
        tuple(
            ProviderClaim.create(
                provider="hardcover",
                candidate=identity,
                kind=kind,
                value=value,
                state=FieldState.VALID,
                scope=ClaimScope.EDITION if role is None else ClaimScope.WORK,
                applicability="not_applicable",
                role=role,
                raw_order=order,
            )
            for order, (kind, value, role) in enumerate(values)
        ),
    )


def _hardcover(*editions: ProviderCandidate) -> ProviderObservation:
    work = ProviderCandidate(
        _WORK,
        _WORK,
        (
            ProviderClaim.create(
                provider="hardcover",
                candidate=_WORK,
                kind=ClaimKind.TITLE,
                value=_TITLE,
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
                raw_order=0,
            ),
        ),
    )
    return ProviderObservation(
        "hardcover",
        ProviderStatus.CANDIDATES,
        candidates=(work,),
        query_kind=ProviderQueryKind.DISCOVERY,
        authority="hardcover",
        audio_editions=tuple(sorted(editions, key=lambda value: value.identity)),
    )
