"""Recording candidates whose identity an earlier matched record carries."""

from __future__ import annotations

from dataclasses import replace

from mechanical_librarian.application.metadata_report import (
    MetadataDiscoveryLane,
    MetadataDiscoveryPlan,
    MetadataLookup,
    ProviderLaneResult,
    TargetFile,
    TargetSnapshot,
    audiobook_carried_plan,
    audiobook_discovery_plan,
    provider_observation,
    qualify_provider_lane,
)
from mechanical_librarian.domain.audio_inspection import (
    AudioInspectionField,
    AudioSidecarBinding,
    AudioSidecarDigest,
    AudioSidecarKind,
)
from mechanical_librarian.domain.metadata_report import (
    AudioFacts,
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidence,
    ProviderEvidenceKind,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    WorkDispatchLineage,
    default_target_fields,
    finalize_candidate_comparisons,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.work_identity import work_query_ladder
from tests.support.audiobook_reports import (
    recorded_dispatch,
)
from tests.support.metadata_report_doubles import single_track_audio_facts

_TITLE = "Ember Tide Protocol"
_AUTHOR = "Corin Halloway"
_NARRATOR = "Ilsa Brandt"
_CARRIED = "B0SYNE7P1K"
_RUNTIME = "58244.201"
_TIGHT = "58200.000"
_DIGEST = "b" * 64


def _local(
    kind: ClaimKind,
    value: str,
    occurrence: int,
    *,
    basis: str = "embedded_tag",
    role: str | None = None,
    scope: ClaimScope | None = None,
) -> LocalClaim:
    return LocalClaim.create(
        kind=kind,
        observed=value,
        canonical=value,
        excerpt=value,
        applicability="not_applicable",
        basis=basis,
        checksum="not_applicable",
        applicability_basis="not_applicable",
        role=role,
        occurrence=occurrence,
        scope=scope,
    )


def _prior_claim(asin: str = _CARRIED) -> LocalClaim:
    return _local(
        ClaimKind.ASIN, asin, 0, basis="prior_admission", scope=ClaimScope.EDITION
    )


def _claims(
    *, carried: str | None = _CARRIED, narrator: str | None = _NARRATOR
) -> tuple[LocalClaim, ...]:
    return (
        _local(
            ClaimKind.TITLE, _TITLE, 0, basis="target_metadata", scope=ClaimScope.WORK
        ),
        *(() if carried is None else (_prior_claim(carried),)),
        _local(ClaimKind.DURATION, _RUNTIME, 1),
        *(
            ()
            if narrator is None
            else (_local(ClaimKind.CONTRIBUTOR, narrator, 2, role="narrator"),)
        ),
    )


def _fields(
    asin: str | None = None, narrators: tuple[str, ...] = ()
) -> tuple[TargetField, ...]:
    overrides = {
        TargetDestination.AUTHORS: TargetField(
            TargetDestination.AUTHORS, TargetFieldState.VALUE, (_AUTHOR,)
        )
    }
    if narrators:
        overrides[TargetDestination.NARRATORS] = TargetField(
            TargetDestination.NARRATORS, TargetFieldState.VALUE, narrators
        )
    if asin is not None:
        overrides[TargetDestination.ASIN] = TargetField(
            TargetDestination.ASIN, TargetFieldState.VALUE, asin
        )
    return tuple(
        overrides.get(field.destination, field)
        for field in default_target_fields(_TITLE)
    )


def _snapshot(
    asin: str | None = None, narrators: tuple[str, ...] = ()
) -> TargetSnapshot:
    return TargetSnapshot(
        "audiobook",
        _TITLE,
        (TargetFile("a" * 64, "book.m4b", "m4b"),),
        fields=_fields(asin, narrators),
    )


def _plan(
    claims: tuple[LocalClaim, ...],
    asin: str | None = None,
    audio: AudioFacts | None = None,
    narrators: tuple[str, ...] = (),
) -> MetadataDiscoveryPlan:
    return audiobook_discovery_plan(
        _snapshot(asin, narrators),
        claims,
        audio=audio or single_track_audio_facts(_DIGEST),
    )


def _candidate(
    provider: str,
    asins: tuple[str, ...],
    *,
    narrator: str | None = _NARRATOR,
    duration: str | None = _TIGHT,
    title: str | None = _TITLE,
    identity: str | None = None,
) -> ProviderCandidate:
    """One product as the audiobook adapters state it; a stub states only ASINs."""
    identity = identity or f"{provider}-{asins[0]}"
    specifications: list[tuple[ClaimKind, str, ClaimScope, str | None]] = [
        (ClaimKind.ASIN, asin, ClaimScope.EDITION, None) for asin in asins
    ]
    if title is not None:
        specifications += [
            (ClaimKind.TITLE, title, ClaimScope.WORK, None),
            (ClaimKind.CREATOR, _AUTHOR, ClaimScope.WORK, "author"),
        ]
    if narrator is not None:
        specifications.append(
            (ClaimKind.CONTRIBUTOR, narrator, ClaimScope.WORK, "narrator")
        )
    if duration is not None:
        specifications.append((ClaimKind.DURATION, duration, ClaimScope.EDITION, None))
    claims = tuple(
        ProviderClaim.create(
            provider=provider,
            candidate=identity,
            kind=kind,
            value=value,
            state=FieldState.VALID,
            scope=scope,
            applicability="not_applicable",
            role=role,
            raw_order=order,
        )
        for order, (kind, value, scope, role) in enumerate(specifications)
    )
    evidence = (
        ProviderEvidence(
            ProviderEvidenceKind.ASIN_MARKETPLACE, "us", ClaimScope.EDITION
        ),
        ProviderEvidence(
            ProviderEvidenceKind.EDITION_WORK_RELATION, "unresolved", ClaimScope.EDITION
        ),
    )
    return ProviderCandidate(
        identity,
        "unresolved",
        claims,
        tuple(sorted(evidence, key=lambda e: (e.scope.value, e.kind.value, e.value))),
    )


def _lane_result(
    plan: MetadataDiscoveryPlan,
    lane: MetadataDiscoveryLane,
    provider: str,
    authority: str,
    candidates: tuple[ProviderCandidate, ...] = (),
    status: ProviderStatus = ProviderStatus.CANDIDATES,
) -> ProviderLaneResult:
    """Answer one lane and qualify it exactly as the adapters do."""
    if status is not ProviderStatus.CANDIDATES:
        return ProviderLaneResult(lane, status)
    work = lane.kind is ProviderQueryKind.WORK
    lane_answer = qualify_provider_lane(
        ProviderObservation(
            provider,
            ProviderStatus.CANDIDATES,
            (),
            tuple(
                finalize_candidate_comparisons(value, plan.local_claims, provider)
                for value in candidates
            ),
            lane.kind,
            authority,
            dispatch_lineage=(
                WorkDispatchLineage.from_query(
                    work_query_ladder(lane.title or "", lane.authors)[0]
                )
                if work
                else None
            ),
        ),
        MetadataLookup(
            lane.kind,
            plan.local_claims,
            lane.title if work else None,
            lane.authors if work else (),
            audio=plan.audio,
            work_title=plan.work_title,
            work_authors=plan.work_authors,
            echoed_narrators=plan.echoed_narrators,
            requested_asin=lane.canonical_asin,
            title_basis=lane.title_basis,
        ),
    )
    qualified = lane_answer.observation
    return ProviderLaneResult(
        lane,
        qualified.status,
        qualified.candidates,
        dispatch_lineage=qualified.dispatch_lineage,
        transformation_lineage=qualified.transformation_lineage,
        recording_lookup_candidates=qualified.recording_lookup_candidates,
        admission_bases=lane_answer.admission_bases,
    )


def _report(
    claims: tuple[LocalClaim, ...],
    observations: tuple[ProviderObservation, ...],
    asin: str | None = None,
    audio: AudioFacts | None = None,
    narrators: tuple[str, ...] = (),
) -> MetadataReport:
    return MetadataReport.create(
        target=TargetFacts("primary", "audio", "item-1", _fields(asin, narrators)),
        file=FileFacts(0, "a" * 64, _DIGEST, "m4b"),
        local_claims=claims,
        local_reasons=("embedded_tag_duration",),
        providers=tuple(
            sorted(
                (recorded_dispatch(value) for value in observations),
                key=lambda value: value.provider,
            )
        ),
        audio=audio or single_track_audio_facts(_DIGEST),
    )


def _catalogue(
    claims: tuple[LocalClaim, ...],
    *,
    carried: tuple[ProviderCandidate, ...] | ProviderStatus = (),
    search: tuple[ProviderCandidate, ...] = (),
    asin: str | None = None,
    audio: AudioFacts | None = None,
    narrators: tuple[str, ...] = (),
) -> ProviderObservation:
    """The catalogue's phase-one answer: its carried lookup and its search."""
    plan = audiobook_carried_plan(_plan(claims, asin, audio, narrators))
    results = []
    for lane in plan.lanes:
        if lane.kind is ProviderQueryKind.ASIN:
            if isinstance(carried, ProviderStatus):
                results.append(
                    _lane_result(
                        plan, lane, "audible", "audible_catalog", status=carried
                    )
                )
            else:
                results.append(
                    _lane_result(plan, lane, "audible", "audible_catalog", carried)
                )
        elif search:
            results.append(
                _lane_result(plan, lane, "audible", "audible_catalog", search)
            )
        else:
            results.append(ProviderLaneResult(lane, ProviderStatus.NO_MATCH))
    return provider_observation("audible", tuple(results), authority="audible_catalog")


def _asin_values(report: MetadataReport) -> set[str]:
    result = next(
        value
        for value in evaluate_report(report).results
        if value.destination is TargetDestination.ASIN
    )
    return {str(value.value.value) for value in result.alternatives}


def _narrator_echo_audio() -> AudioFacts:
    """One file whose `.opf` repeated the target's first narrator (#1481)."""
    return replace(
        single_track_audio_facts(_DIGEST),
        sidecars=(
            AudioSidecarDigest(
                "book.opf",
                "c" * 64,
                AudioSidecarKind.OPF,
                AudioSidecarBinding.TRACK,
                echoed=(AudioInspectionField.CONTRIBUTOR,),
                echoed_narrators=(0,),
            ),
        ),
    )
