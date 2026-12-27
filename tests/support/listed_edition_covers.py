"""Covers whose source lists the edition the work was matched to."""

from __future__ import annotations

from types import SimpleNamespace
from typing import cast

from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
    CoverContext,
    CoverContextField,
    CoverDesignation,
    CoverProvenance,
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
    cover_source_id,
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
    ProviderLaneCandidate,
    ProviderLaneObservation,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    provider_lane_candidate_reference,
)
from tests.support.cover_producers import _preview

_BOOK = "hardcover-work-0000000007"


_EDITION = "hardcover-edition-0000000099"


def _listed_source(
    index: int = 3, *, edition: str = _EDITION, work: str = _BOOK
) -> CoverSource:
    return CoverSource(
        cover_source_id(CoverSourceKind.HARDCOVER, f"hardcover:listed:{index}"),
        CoverSourceKind.HARDCOVER,
        CoverSourceState.RETRIEVED,
        CoverArtifact.create(
            f"listed-{index}".encode(), _preview(index), "image/png", 400, 600
        ),
        provenance=CoverProvenance(
            "hardcover",
            CoverDesignation.LISTED_EDITION,
            work,
            edition,
            (CoverContext(CoverContextField.LANGUAGE, "en"),),
        ),
    )


def _default_source(index: int = 4) -> CoverSource:
    return CoverSource(
        cover_source_id(CoverSourceKind.HARDCOVER, f"hardcover:work:{index}"),
        CoverSourceKind.HARDCOVER,
        CoverSourceState.RETRIEVED,
        CoverArtifact.create(
            f"default-{index}".encode(), _preview(index), "image/png", 400, 600
        ),
        provenance=CoverProvenance("hardcover", CoverDesignation.DEFAULT, _BOOK),
    )


def _claim(
    kind: ClaimKind,
    value: str,
    *,
    raw_order: int = 0,
    scope: ClaimScope = ClaimScope.WORK,
    state: FieldState = FieldState.VALID,
    links: tuple[object, ...] = (),
) -> SimpleNamespace:
    return SimpleNamespace(
        kind=kind,
        value=value,
        raw_order=raw_order,
        scope=scope,
        state=state,
        links=links,
        role=None,
    )


def _candidate(
    title: str | None = "Synthetic Title",
    creators: tuple[str, ...] = ("Ada Author",),
    *,
    identity: str = _BOOK,
    creator_links: tuple[object, ...] = (),
    evidence: tuple[object, ...] = (),
    extra: tuple[SimpleNamespace, ...] = (),
) -> SimpleNamespace:
    claims = (
        *(() if title is None else (_claim(ClaimKind.TITLE, title),)),
        *(
            _claim(ClaimKind.CREATOR, value, raw_order=index + 1, links=creator_links)
            for index, value in enumerate(creators)
        ),
        *extra,
    )
    return SimpleNamespace(
        identity=identity, work_identity=_BOOK, claims=claims, evidence=evidence
    )


def _target(
    title: str = "Synthetic Title", authors: tuple[str, ...] | None = ("Ada Author",)
) -> TargetFacts:
    fields = []
    for destination in TargetDestination:
        if destination is TargetDestination.TITLE:
            fields.append(TargetField(destination, TargetFieldState.VALUE, title))
        elif destination is TargetDestination.AUTHORS and authors is not None:
            fields.append(TargetField(destination, TargetFieldState.VALUE, authors))
        else:
            fields.append(TargetField(destination, TargetFieldState.MISSING))
    return TargetFacts("synthetic", "books", "item", tuple(fields))


def _report(
    *candidates: SimpleNamespace,
    target: TargetFacts | None = None,
    identifier_evidence: tuple[object, ...] = (),
    lanes: tuple[object, ...] = (),
    local_claims: tuple[object, ...] = (),
) -> MetadataReport:
    # A duck-typed stand-in: the classifier reads only these members.
    return cast(
        "MetadataReport",
        SimpleNamespace(
            audio=None,
            target=_target() if target is None else target,
            providers=(
                SimpleNamespace(
                    provider="hardcover",
                    candidates=candidates,
                    query_kind=ProviderQueryKind.DISCOVERY,
                    lanes=lanes,
                    identity_refused_candidates=(),
                    identity_refused_truncated=0,
                ),
            ),
            identifier_evidence=identifier_evidence,
            local_claims=local_claims,
            owner_link=None,
        ),
    )


def _isbn_lane_report(source: CoverSource, *more: CoverSource) -> MetadataReport:
    isbn = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780306406157",
        canonical="9780306406157",
        excerpt="ISBN 9780306406157",
        applicability="unknown",
        checksum="valid_isbn_13",
        applicability_basis="unlabelled",
    )
    book = ProviderCandidate(
        _BOOK,
        _BOOK,
        (
            ProviderClaim.create(
                provider="hardcover",
                candidate=_BOOK,
                kind=ClaimKind.TITLE,
                value="Synthetic Title",
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
            ),
            ProviderClaim.create(
                provider="hardcover",
                candidate=_BOOK,
                kind=ClaimKind.CREATOR,
                value="Ada Author",
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
                role="author",
                raw_order=1,
            ),
        ),
    )
    lane_identity = "lane_" + "a" * 64
    lane = ProviderLaneObservation(
        lane_identity,
        ProviderQueryKind.ISBN,
        ProviderStatus.CANDIDATES,
        (isbn.reference,),
        "9780306406157",
        (
            ProviderLaneCandidate(
                provider_lane_candidate_reference(
                    "hardcover", lane_identity, _BOOK, _BOOK
                ),
                _BOOK,
                _BOOK,
            ),
        ),
    )
    return MetadataReport.create(
        target=_target(),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(isbn,),
        local_reasons=("package_metadata_creator",),
        providers=(
            ProviderObservation(
                "hardcover",
                ProviderStatus.CANDIDATES,
                (isbn.reference,),
                (book,),
                ProviderQueryKind.ISBN,
                "hardcover",
                lanes=(lane,),
            ),
        ),
        cover_sources=(source, *more),
    )
