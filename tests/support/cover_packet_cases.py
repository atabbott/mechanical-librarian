"""Reports and review cases with cover evidence, for packets and what reads them."""

from __future__ import annotations

from mechanical_librarian.application.cover_packets import (
    PreparedCoverPacket,
    prepare_cover_packet,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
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
    TargetFacts,
    default_target_fields,
    provider_lane_candidate_reference,
)
from tests.support.cover_producers import _preview, _source


def _report(sources: tuple[CoverSource, ...]) -> MetadataReport:
    return MetadataReport.create(
        target=TargetFacts(
            "synthetic", "books", "item", default_target_fields("Synthetic title")
        ),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(),
        local_reasons=("no_opening_claims",),
        providers=(),
        cover_sources=tuple(sorted(sources, key=lambda value: value.source_id)),
    )


def _packet_case(
    count: int = 2,
) -> tuple[PreparedCoverPacket, tuple[tuple[str, str, bytes], ...]]:
    payloads = tuple(_preview(index) for index in range(1, count + 1))
    sources = tuple(
        _source(index, payload) for index, payload in enumerate(payloads, 1)
    )
    report = _report(sources)
    by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(sources, payloads, strict=True)
        if source.artifact is not None
    }
    packet = prepare_cover_packet(
        report.to_json(), lambda artifact, _variant: by_artifact[artifact]
    )
    images = tuple(
        (value.reference, value.digest, value.payload) for value in packet.images
    )
    return packet, images


def _typed_discovery_identity_case(
    *,
    local_creators: tuple[str, ...],
    provider_creators: tuple[str, ...],
    lane_kind: ProviderQueryKind | None = ProviderQueryKind.ISBN,
    unrelated_isbn_mapping: bool = False,
) -> tuple[str, str, tuple[tuple[str, str, bytes], ...], bytes]:
    payload = _preview(33)
    source = _source(3, payload)
    local_claims = (
        LocalClaim.create(
            kind=ClaimKind.TITLE,
            observed="Synthetic title",
            canonical="Synthetic title",
            excerpt="Synthetic title",
            applicability="not_applicable",
            basis="target_metadata",
            checksum="not_applicable",
            applicability_basis="not_applicable",
        ),
        *tuple(
            LocalClaim.create(
                kind=ClaimKind.CREATOR,
                observed=value,
                canonical=value,
                excerpt=value,
                applicability="not_applicable",
                checksum="not_applicable",
                applicability_basis="not_applicable",
                role="author",
                occurrence=index,
            )
            for index, value in enumerate(local_creators)
        ),
        LocalClaim.create(
            kind=ClaimKind.ISBN,
            observed="9780306406157",
            canonical="9780306406157",
            excerpt="ISBN 9780306406157",
            applicability="unknown",
            checksum="valid_isbn_13",
            applicability_basis="unlabelled",
        ),
    )
    claims = (
        ProviderClaim.create(
            provider="hardcover",
            candidate="edition-3",
            kind=ClaimKind.TITLE,
            value="Synthetic title",
            state=FieldState.VALID,
            scope=ClaimScope.WORK,
            applicability="not_applicable",
        ),
        *tuple(
            ProviderClaim.create(
                provider="hardcover",
                candidate="edition-3",
                kind=ClaimKind.CREATOR,
                value=value,
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
                role="author",
                raw_order=index + 1,
            )
            for index, value in enumerate(provider_creators)
        ),
    )
    candidate = ProviderCandidate(
        "edition-3",
        "work-3",
        claims,
    )
    candidates: tuple[ProviderCandidate, ...] = (candidate,)
    lanes: tuple[ProviderLaneObservation, ...] = ()
    input_references: tuple[str, ...] = ()
    if lane_kind is not None:
        mapped_candidate = candidate
        if unrelated_isbn_mapping:
            mapped_candidate = ProviderCandidate(
                "edition-4",
                "work-4",
                (),
            )
            candidates = (candidate, mapped_candidate)
        isbn_identity = "lane_" + "a" * 64
        work_identity = "lane_" + "b" * 64
        isbn_candidate = (
            mapped_candidate
            if lane_kind is ProviderQueryKind.ISBN or unrelated_isbn_mapping
            else None
        )
        # A successful WORK lane requires complete target-author authority and
        # replayable dispatch lineage. This fixture only tests ISBN mapping.
        work_candidate = None

        def lane(
            identity: str,
            kind: ProviderQueryKind,
            item: ProviderCandidate | None,
            inputs: tuple[str, ...],
        ) -> ProviderLaneObservation:
            return ProviderLaneObservation(
                identity,
                kind,
                ProviderStatus.CANDIDATES
                if item is not None
                else ProviderStatus.NO_MATCH,
                inputs,
                "9780306406157" if kind is ProviderQueryKind.ISBN else None,
                ()
                if item is None
                else (
                    ProviderLaneCandidate(
                        provider_lane_candidate_reference(
                            "hardcover", identity, item.identity, item.work_identity
                        ),
                        item.identity,
                        item.work_identity,
                    ),
                ),
            )

        lanes = (
            lane(
                isbn_identity,
                ProviderQueryKind.ISBN,
                isbn_candidate,
                (local_claims[-1].reference,),
            ),
            lane(
                work_identity,
                ProviderQueryKind.WORK,
                work_candidate,
                (local_claims[0].reference,),
            ),
        )
        input_references = tuple(
            sorted(
                {
                    reference
                    for lane_value in lanes
                    for reference in lane_value.input_references
                }
            )
        )
    report = MetadataReport.create(
        target=TargetFacts(
            "synthetic", "books", "item", default_target_fields("Synthetic title")
        ),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=local_claims,
        local_reasons=("package_metadata_creator",),
        providers=(
            ProviderObservation(
                "hardcover",
                ProviderStatus.CANDIDATES,
                input_references,
                candidates,
                ProviderQueryKind.DISCOVERY,
                "hardcover",
                lanes=lanes,
            ),
        ),
        cover_sources=(source,),
    )
    packet = prepare_cover_packet(report.to_json(), lambda *_: payload)
    images = tuple(
        (item.reference, item.digest, item.payload) for item in packet.images
    )
    return report.to_json(), packet.document, images, payload


def _audiobook_cover_source(
    index: int,
    payload: bytes,
    kind: CoverSourceKind,
    provider: str,
    perceptual_hash: str | None,
) -> CoverSource:
    return CoverSource(
        cover_source_id(kind, f"audio-source-{index}"),
        kind,
        CoverSourceState.RETRIEVED,
        CoverArtifact.create(
            f"audio-original-{index}".encode(),
            payload,
            "image/png",
            300 + index,
            450 + index,
            perceptual_hash,
        ),
        provenance=CoverProvenance(
            provider,
            CoverDesignation.RELATED_EDITION,
            "unresolved",
            f"{provider}-edition-{index}",
        ),
    )


def _audiobook_report(sources: tuple[CoverSource, ...]) -> MetadataReport:
    from tests.support.audiobook_reports import admitted_audiobook_report

    base = admitted_audiobook_report()
    return MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        audio=base.audio,
        cover_sources=tuple(sorted(sources, key=lambda value: value.source_id)),
    )
