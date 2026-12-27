"""An audiobook's companion ebook, and the linked editions a provider answers with."""

from __future__ import annotations

from dataclasses import replace

from mechanical_librarian.domain import metadata_report as dom
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    CompanionEbook,
    FieldState,
    LocalClaim,
    ProviderCandidate,
    ProviderClaim,
    ProviderLaneCandidate,
    ProviderLaneObservation,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetField,
    TargetFieldState,
    claim_scope,
    companion_isbn_lane,
    default_target_fields,
)

_ISBN = "9780306406157"


_LOCAL_SECONDS = 37_560


_BOOK = "hardcover-work-0000000010"


_ASIN = "B0LINKED01"


def _dispatch(lane: ProviderLaneObservation) -> dom.ProviderLaneDispatch:
    """How a lane's dispatch ended, as the generator records it."""
    outcome = dom.lane_dispatch_outcome(lane, starved=False)
    assert outcome is not None
    return dom.ProviderLaneDispatch(outcome)


def _companion_claim(kind: ClaimKind, value: str, **fields: object) -> LocalClaim:
    return LocalClaim.create(
        kind=kind,
        observed=value,
        canonical=value,
        excerpt=value,
        applicability=str(fields.pop("applicability", "not_applicable")),
        basis="package_metadata",
        checksum=str(fields.pop("checksum", "not_applicable")),
        applicability_basis=str(fields.pop("applicability_basis", "not_applicable")),
        **fields,  # type: ignore[arg-type]
    )


def _isbn_claim(value: str = _ISBN) -> LocalClaim:
    return _companion_claim(
        ClaimKind.ISBN,
        value,
        applicability="ebook",
        checksum="valid_isbn_13",
        applicability_basis="ebook",
        scope=ClaimScope.EDITION,
    )


def _companion(
    title: str | None = "Companion Title",
    creators: tuple[str, ...] = ("Ada Author",),
    isbns: tuple[str, ...] = (_ISBN,),
) -> CompanionEbook:
    claims: list[LocalClaim] = []
    if title is not None:
        claims.append(_companion_claim(ClaimKind.TITLE, title))
    claims.extend(
        _companion_claim(ClaimKind.CREATOR, name, role="author", occurrence=index)
        for index, name in enumerate(creators)
    )
    claims.extend(_isbn_claim(value) for value in isbns)
    return CompanionEbook("e" * 64, "c" * 64, tuple(claims))


def _fields(title: str | None, authors: tuple[str, ...]) -> tuple[TargetField, ...]:
    populated = (
        TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, authors)
        if authors
        else TargetField(TargetDestination.AUTHORS, TargetFieldState.MISSING)
    )
    return tuple(
        populated if field.destination is TargetDestination.AUTHORS else field
        for field in default_target_fields(title)
    )


def _target_title_claim(title: str) -> LocalClaim:
    return LocalClaim.create(
        kind=ClaimKind.TITLE,
        observed=title,
        canonical=title,
        excerpt=title,
        applicability="not_applicable",
        basis="target_metadata",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        scope=ClaimScope.WORK,
    )


def _duration_claim(seconds: int = _LOCAL_SECONDS) -> LocalClaim:
    value = f"{seconds}.000"
    return LocalClaim.create(
        kind=ClaimKind.DURATION,
        observed=value,
        canonical=value,
        excerpt=value,
        applicability="not_applicable",
        basis="embedded_tag",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        state=FieldState.VALID,
        occurrence=1,
    )


def _narrator_claim(name: str) -> LocalClaim:
    return LocalClaim.create(
        kind=ClaimKind.CONTRIBUTOR,
        observed=name,
        canonical=name,
        excerpt=name,
        applicability="not_applicable",
        basis="embedded_tag",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        role="narrator",
        occurrence=2,
    )


def _provider_claims(
    provider: str,
    identity: str,
    values: tuple[tuple[ClaimKind, str, str | None], ...],
) -> tuple[ProviderClaim, ...]:
    return tuple(
        ProviderClaim.create(
            provider=provider,
            candidate=identity,
            kind=kind,
            value=value,
            state=FieldState.VALID,
            scope=claim_scope(kind),
            applicability="not_applicable",
            role=role,
            raw_order=order,
        )
        for order, (kind, value, role) in enumerate(values)
    )


def _edition(
    edition_id: int, seconds: int, *narrators: str, asin: str | None = _ASIN
) -> ProviderCandidate:
    identity = f"hardcover-edition-{edition_id:010d}"
    return ProviderCandidate(
        identity,
        _BOOK,
        _provider_claims(
            "catalogue",
            identity,
            (
                *(((ClaimKind.ASIN, asin, None),) if asin is not None else ()),
                (ClaimKind.DURATION, f"{seconds}.000", None),
                *((ClaimKind.CONTRIBUTOR, name, "narrator") for name in narrators),
            ),
        ),
    )


def _book(title: str = "Companion Title") -> ProviderCandidate:
    return ProviderCandidate(
        _BOOK,
        _BOOK,
        _provider_claims("catalogue", _BOOK, ((ClaimKind.TITLE, title, None),)),
    )


def _hardcover(
    companion: CompanionEbook,
    editions: tuple[ProviderCandidate, ...],
    book: ProviderCandidate | None = None,
    *,
    authority: str = "hardcover",
) -> ProviderObservation:
    lane = companion_isbn_lane(companion)
    assert lane is not None
    kept = _book() if book is None else book
    record = ProviderLaneObservation(
        lane.identity,
        ProviderQueryKind.ISBN,
        ProviderStatus.CANDIDATES,
        lane.input_references,
        lane.matched_family,
        (
            ProviderLaneCandidate(
                dom.provider_lane_candidate_reference(
                    "catalogue", lane.identity, kept.identity, kept.identity
                ),
                kept.identity,
                kept.identity,
            ),
        ),
    )
    record = replace(
        record,
        dispatch=_dispatch(record),
    )
    return ProviderObservation(
        "catalogue",
        ProviderStatus.CANDIDATES,
        lane.input_references,
        (kept,),
        ProviderQueryKind.ISBN,
        authority,
        lanes=(record,),
        audio_editions=tuple(sorted(editions, key=lambda value: value.identity)),
    )
