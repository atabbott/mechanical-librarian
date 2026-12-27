"""An audiobook with a companion ebook, and what Audible answers for it."""

from __future__ import annotations

from mechanical_librarian.adapters.providers.audible_catalog_metadata import (
    _lane_lookup,
)
from mechanical_librarian.application import metadata_report as app
from mechanical_librarian.application.metadata_report import (
    MetadataDiscoveryLane,
    MetadataDiscoveryPlan,
    ProviderLaneResult,
    TargetSnapshot,
    audiobook_discovery_plan,
    provider_observation,
    qualify_provider_lane,
)
from mechanical_librarian.domain.metadata_report import (
    AudioFacts,
    ClaimKind,
    ClaimScope,
    CompanionEbook,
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
from mechanical_librarian.domain.work_identity import work_query_ladder
from tests.support.audiobook_reports import recorded_dispatch
from tests.support.metadata_report_doubles import single_track_audio_facts
from tests.unit import test_companion_epub_matching as companion_fixture

_TITLE = "Ember Tide Protocol"


_AUTHOR = "Corin Halloway"


_NARRATOR = "Ilsa Brandt"


_TIGHT = "58200.000"


_DIGEST = "b" * 64


# The companion scenario: an EPUB beside the audiobook whose ISBN names a
# Hardcover book listing one audio edition counted against this file.
_C_TITLE = "Asserted Title"


_C_AUTHOR = "Ada Author"


_C_NARRATOR = "Nia Narrator"


_C_SECONDS = companion_fixture._LOCAL_SECONDS


_LINKED = companion_fixture._ASIN


_ISBN = companion_fixture._ISBN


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


def _fields(
    title: str | None = _TITLE,
    authors: tuple[str, ...] = (_AUTHOR,),
    narrators: tuple[str, ...] = (),
    asin: str | None = None,
) -> tuple[TargetField, ...]:
    overrides = {
        TargetDestination.AUTHORS: (
            TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, authors)
            if authors
            else TargetField(TargetDestination.AUTHORS, TargetFieldState.MISSING)
        )
    }
    if narrators:
        # The asserted narrators the corroborated rule hears (#1307).
        overrides[TargetDestination.NARRATORS] = TargetField(
            TargetDestination.NARRATORS, TargetFieldState.VALUE, narrators
        )
    if asin is not None:
        overrides[TargetDestination.ASIN] = TargetField(
            TargetDestination.ASIN, TargetFieldState.VALUE, asin
        )
    return tuple(
        overrides.get(field.destination, field)
        for field in default_target_fields(title)
    )


def _candidate(
    provider: str,
    asins: tuple[str, ...],
    *,
    title: str | None = _TITLE,
    subtitle: str | None = None,
    author: str = _AUTHOR,
    narrator: str | None = _NARRATOR,
    duration: str | None = _TIGHT,
    marketplace: bool = True,
) -> ProviderCandidate:
    """One product as the audiobook adapters state it."""
    identity = f"{provider}-{asins[0]}"
    specifications: list[tuple[ClaimKind, str, ClaimScope, str | None]] = [
        (ClaimKind.ASIN, asin, ClaimScope.EDITION, None) for asin in asins
    ]
    if title is not None:
        specifications.append((ClaimKind.TITLE, title, ClaimScope.WORK, None))
        if subtitle is not None:
            specifications.append((ClaimKind.SUBTITLE, subtitle, ClaimScope.WORK, None))
        specifications.append((ClaimKind.CREATOR, author, ClaimScope.WORK, "author"))
    if narrator is not None:
        specifications.append(
            (ClaimKind.CONTRIBUTOR, narrator, ClaimScope.WORK, "narrator")
        )
    if duration is not None:
        specifications.append((ClaimKind.DURATION, duration, ClaimScope.EDITION, None))
    evidence = [
        ProviderEvidence(
            ProviderEvidenceKind.EDITION_WORK_RELATION, "unresolved", ClaimScope.EDITION
        )
    ]
    if marketplace:
        evidence.append(
            ProviderEvidence(
                ProviderEvidenceKind.ASIN_MARKETPLACE, "us", ClaimScope.EDITION
            )
        )
    return ProviderCandidate(
        identity,
        "unresolved",
        tuple(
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
        ),
        tuple(sorted(evidence, key=lambda e: (e.scope.value, e.kind.value, e.value))),
    )


def _answer(
    plan: MetadataDiscoveryPlan,
    lane: MetadataDiscoveryLane,
    provider: str,
    authority: str,
    candidates: tuple[ProviderCandidate, ...] = (),
) -> ProviderLaneResult:
    """Answer one lane and qualify it exactly as the adapters do."""
    if not candidates:
        return ProviderLaneResult(lane, ProviderStatus.NO_MATCH)
    work = lane.kind is ProviderQueryKind.WORK
    qualified = qualify_provider_lane(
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
        _lane_lookup(lane, plan),
    )
    observation = qualified.observation
    return ProviderLaneResult(
        lane,
        observation.status,
        observation.candidates,
        dispatch_lineage=observation.dispatch_lineage,
        transformation_lineage=observation.transformation_lineage,
        recording_lookup_candidates=observation.recording_lookup_candidates,
        refused_products=observation.refused_products,
        admission_bases=qualified.admission_bases,
    )


def _observe(
    plan: MetadataDiscoveryPlan,
    *,
    provider: str = "audible",
    authority: str = "audible_catalog",
    work: dict[str | None, tuple[ProviderCandidate, ...]] | None = None,
    asin: dict[str, tuple[ProviderCandidate, ...]] | None = None,
) -> ProviderObservation:
    """One provider's answer to every lane of `plan` it serves.

    WORK lanes are named by their title basis (`None` for the asserted lane)
    and ASIN lanes by their ASIN; a lane named in neither answers no match.
    """
    work = work or {}
    asin = asin or {}
    results = tuple(
        _answer(
            plan,
            lane,
            provider,
            authority,
            (
                work.get(lane.title_basis, ())
                if lane.kind is ProviderQueryKind.WORK
                else asin.get(lane.canonical_asin or "", ())
            ),
        )
        for lane in plan.lanes
        if lane.kind in {ProviderQueryKind.WORK, ProviderQueryKind.ASIN}
    )
    return provider_observation(provider, results, authority=authority)


def _c_claims(*, title: bool = True) -> tuple[LocalClaim, ...]:
    return (
        *((companion_fixture._target_title_claim(_C_TITLE),) if title else ()),
        companion_fixture._duration_claim(),
        companion_fixture._narrator_claim(_C_NARRATOR),
    )


def _c_product(
    *,
    title: str = "A Mangled Folder Title",
    creator: str = "Zed Stranger",
    provider: str = "enrichment",
) -> ProviderCandidate:
    """The linked edition's product as a provider states it, title and all."""
    return _candidate(
        provider,
        (_LINKED,),
        title=title,
        author=creator,
        narrator=_C_NARRATOR,
        duration=f"{_C_SECONDS}.000",
    )


def _companion_report(
    product: ProviderCandidate | None = None,
    *,
    linked: bool = True,
    target: bool = True,
    work: dict[str | None, tuple[ProviderCandidate, ...]] | None = None,
    companion: CompanionEbook | None = None,
    audio: AudioFacts | None = None,
    anchored: bool = False,
) -> MetadataReport:
    """An audiobook with a companion EPUB, and Audible's answers.

    Hardcover's book for the EPUB's ISBN lists `_LINKED` as an audio edition
    counted against this file when `linked`, and the feed asks Audnexus for
    that product. Without it the EPUB states no ISBN and the target asserts
    the ASIN instead, so
    the same lane is asked with no ISBN to link by. A target
    with no title or authors is searched with the companion's own work.
    """
    companion = companion or companion_fixture._companion(
        isbns=(_ISBN,) if linked else ()
    )
    audio = audio or single_track_audio_facts(_DIGEST)
    title, authors = (_C_TITLE, (_C_AUTHOR,)) if target else (None, ())
    claims = _c_claims(title=target)
    if not linked:
        claims = (
            *claims,
            _local(
                ClaimKind.ASIN,
                _LINKED,
                0,
                basis="target_metadata",
                scope=ClaimScope.EDITION,
            ),
        )
    edition = companion_fixture._edition(1, _C_SECONDS, _C_NARRATOR)
    hardcover = (companion_fixture._hardcover(companion, (edition,)),) if linked else ()
    fields = _fields(title, authors)
    if not linked:
        fields = tuple(
            TargetField(TargetDestination.ASIN, TargetFieldState.VALUE, _LINKED)
            if field.destination is TargetDestination.ASIN
            else field
            for field in fields
        )
    snapshot = TargetSnapshot("audiobook", title, (), fields=fields)
    plan = audiobook_discovery_plan(
        snapshot, claims, audio=audio, companion=companion, anchored=anchored
    )
    feed = app.audiobook_asin_feed_plan(snapshot, plan, hardcover)
    assert feed is not None
    audible = _observe(plan, work=work)
    enrichment = _observe(
        feed,
        provider="enrichment",
        authority="audnexus",
        asin={_LINKED: (product or _c_product(),)},
    )
    return MetadataReport.create(
        target=TargetFacts("primary", "audio", "item-1", fields),
        file=FileFacts(0, "a" * 64, _DIGEST, "m4b"),
        local_claims=claims,
        local_reasons=("embedded_tag_duration",),
        providers=tuple(
            sorted(
                (*hardcover, recorded_dispatch(audible), recorded_dispatch(enrichment)),
                key=lambda value: value.provider,
            )
        ),
        audio=audio,
        companion=companion,
    )
