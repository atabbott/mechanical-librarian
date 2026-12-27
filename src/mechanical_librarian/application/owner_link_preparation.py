"""Preparation's link phase: reading an item's owner link (#1477, ADR-0104).

Before any other source is asked, the link's own sources read the record the
owner chose: a key lookup at the work link's source, or the link's ISBN or
ASIN on its own lane at the medium's identifier sources. An edition or
recording record is re-checked against the file, a failing one is dropped,
and what was found becomes the report's `owner_link` facts. While the link
anchors, the main phase asks every other source with the kept record's title
and creators, and each provider's two observations become one.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from mechanical_librarian.application.metadata_report import (
    OWNER_LINK_MERGED_DIAGNOSTIC,
    MetadataDiscoveryPlan,
    ProviderCoverDescriptor,
    ProviderLaneResult,
    merge_phase_observations,
    owner_link_discovery_lane,
    owner_link_plan,
    persisted_lane_result,
    provider_observation,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    RECORDING_LINK_SOURCE,
    needs_owner_band,
)
from mechanical_librarian.domain.metadata_report import (
    DispatchOutcome,
    OwnerLinkFacts,
    ProviderCandidate,
    ProviderLaneDispatch,
    ProviderLaneObservation,
    ProviderObservation,
    ProviderRequestAccounting,
    ProviderStatus,
    owner_link_anchor_values,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLink,
    OwnerLinkContradiction,
    OwnerLinkLookup,
    OwnerLinkOutcome,
    OwnerLinkScope,
    owner_link_anchors,
    owner_link_contradiction,
)

# Lane statuses that are an answer about the record rather than a failure to
# read it: a recovery never retries them.
_ANSWERED = frozenset(
    {ProviderStatus.CANDIDATES, ProviderStatus.NO_MATCH, ProviderStatus.DISABLED}
)


@dataclass(frozen=True, slots=True)
class OwnerLinkPhase:
    """What the link phase read, and what the main phase is asked with."""

    facts: OwnerLinkFacts | None = None
    plan: MetadataDiscoveryPlan | None = None
    observations: tuple[ProviderObservation, ...] = ()
    descriptors: tuple[ProviderCoverDescriptor, ...] = ()

    @property
    def anchored(self) -> bool:
        """Whether the main phase's WORK lanes ask with the link's anchor."""
        return (
            self.facts is not None
            and self.facts.outcome != OwnerLinkOutcome.MEDIUM_CHANGED
            and owner_link_anchors(OwnerLinkScope(self.facts.scope))
        )

    @property
    def anchor(self) -> tuple[str, tuple[str, ...]] | None:
        return None if self.facts is None else self.facts.anchor

    @property
    def linked_source(self) -> str | None:
        """A work link's source, which the main phase does not ask again."""
        if self.facts is None or self.facts.outcome == OwnerLinkOutcome.MEDIUM_CHANGED:
            return None
        return self.facts.provider

    def merged(
        self,
        plans: tuple[MetadataDiscoveryPlan, ...],
        observations: tuple[ProviderObservation, ...],
    ) -> tuple[ProviderObservation, ...]:
        """Each provider's link-phase and main-phase observations, as one.

        `plans` are every plan the main phase handed out, whose lanes its
        observations carry: the plan, the catalogue's and the ASIN feed's.
        """
        if self.plan is None or not self.observations:
            return observations
        linked = {value.provider: value for value in self.observations}
        main = {value.provider: value for value in observations}
        result: list[ProviderObservation] = []
        for name in sorted(set(linked) | set(main)):
            first, second = linked.get(name), main.get(name)
            if first is None or not first.lanes:
                result.append(main[name] if second is not None else linked[name])
            elif second is None or not second.lanes:
                result.append(first)
            else:
                result.append(
                    merge_phase_observations((((self.plan,), first), (plans, second)))
                )
        return tuple(result)


def medium_changed_phase(link: OwnerLink) -> OwnerLinkPhase:
    """A link recorded for the other medium is not read at all."""
    lookup = link.lookup
    return OwnerLinkPhase(
        OwnerLinkFacts(
            lookup.medium,
            lookup.scope.value,
            lookup.provider,
            lookup.identity,
            OwnerLinkOutcome.MEDIUM_CHANGED.value,
            runtime_confirmed=lookup.runtime_confirmed,
        )
    )


def link_phase_plan(
    plan: MetadataDiscoveryPlan, lookup: OwnerLinkLookup
) -> MetadataDiscoveryPlan:
    """The plan the link's own sources are handed: the link's lane alone."""
    return owner_link_plan(plan, lookup)


def settle_owner_link(
    lookup: OwnerLinkLookup,
    plan: MetadataDiscoveryPlan,
    observations: tuple[ProviderObservation, ...],
    descriptors: tuple[ProviderCoverDescriptor, ...],
    *,
    work_title: str,
    others: tuple[ProviderObservation, ...] = (),
) -> OwnerLinkPhase:
    """Re-check what the link phase read and name what it found.

    A record that fails its edition or recording re-check is dropped from its
    lane, which then found nothing; the first such failure is the reason. The
    outcome is `admitted` when any source kept the record, otherwise the
    re-check's `contradicted`, then `unavailable` when a source could not be
    read (recovery retries it), then `merged`, `missing`, `not_an_isbn` for
    a link read by ISBN to thirteen digits that are no ISBN (#2452), and finally
    `source_disabled` when no source of the link was asked.

    The wide band follows the running time the owner saw, which is Audible's
    own (#2220). Another source's copy past the tight band is kept only beside
    a product of Audible's that was kept past it too; otherwise the copy is
    refused on its running time, as under a link from a file. While an Audible
    connection has not answered, that refusal is no contradiction, so the link
    waits for it and keeps the reason, which a recovery reads (#2349). `others`
    are the observations a recovery retry leaves as they were.
    """

    def contradiction(candidate: ProviderCandidate) -> OwnerLinkContradiction | None:
        return owner_link_contradiction(
            lookup.scope,
            candidate,
            link_claim=lookup.claim,
            local_claims=plan.local_claims,
            work_title=work_title,
            library_languages=plan.library_languages,
            echoed_languages=plan.echoed_languages,
            echoed_narrators=plan.echoed_narrators,
        )

    def past_tight_band(candidate: ProviderCandidate) -> bool:
        return lookup.runtime_confirmed and needs_owner_band(
            candidate, plan.local_claims, plan.audio
        )

    linked = _linked_source_lanes(lookup, (*observations, *others))
    awaited = any(lane.status not in _ANSWERED for _, lane in linked)
    band_open = any(
        past_tight_band(value) and contradiction(value) is None
        for observation, lane in linked
        for value in observation.candidates
        if any(value.identity == member.edition_identity for member in lane.candidates)
    )
    kept: list[tuple[str, ProviderCandidate]] = []
    reasons: list[OwnerLinkContradiction] = []
    withheld = False
    settled: list[ProviderObservation] = []
    for observation in observations:
        if len(observation.lanes) != 1:
            settled.append(observation)
            continue
        (lane,) = observation.lanes
        candidates = {value.identity: value for value in observation.candidates}
        survivors: list[ProviderCandidate] = []
        for member in lane.candidates:
            candidate = candidates[member.edition_identity]
            reason = contradiction(candidate)
            if reason is not None:
                reasons.append(reason)
            elif band_open or not past_tight_band(candidate):
                survivors.append(candidate)
            elif awaited:
                withheld = True
            else:
                reasons.append(OwnerLinkContradiction.RUNTIME)
        kept.extend((observation.provider, value) for value in survivors)
        settled.append(
            observation
            if len(survivors) == len(lane.candidates)
            else _without_records(observation, plan, tuple(survivors))
        )
    facts = _settled_facts(
        lookup,
        tuple(lane for value in settled for lane in value.lanes),
        tuple(kept),
        tuple(reasons),
        withheld=withheld,
    )
    return OwnerLinkPhase(facts, plan, tuple(settled), descriptors)


def _linked_source_lanes(
    lookup: OwnerLinkLookup, observations: tuple[ProviderObservation, ...]
) -> tuple[tuple[ProviderObservation, ProviderLaneObservation], ...]:
    """The link's own lane at each connection to a recording link's source.

    A connection's retried observation comes before the one it replaces.
    """
    identity = owner_link_discovery_lane(lookup).identity
    lanes: dict[str, tuple[ProviderObservation, ProviderLaneObservation]] = {}
    for observation in observations:
        if observation.authority == RECORDING_LINK_SOURCE:
            for lane in observation.lanes:
                if lane.identity == identity:
                    lanes.setdefault(observation.provider, (observation, lane))
    return tuple(lanes.values())


def _settled_facts(
    lookup: OwnerLinkLookup,
    lanes: tuple[ProviderLaneObservation, ...],
    kept: tuple[tuple[str, ProviderCandidate], ...],
    reasons: tuple[OwnerLinkContradiction, ...],
    *,
    withheld: bool,
) -> OwnerLinkFacts:
    """Name what the link's lanes found, in the outcome precedence.

    `withheld` says a copy was refused on its running time while Audible has
    not answered. The link waits and keeps that reason, because it does not
    keep the copy (#2349).
    """
    statuses = {lane.status for lane in lanes}
    if kept:
        outcome = OwnerLinkOutcome.ADMITTED
    elif reasons:
        outcome = OwnerLinkOutcome.CONTRADICTED
    elif withheld or not statuses <= _ANSWERED:
        outcome = OwnerLinkOutcome.UNAVAILABLE
    elif any(
        OWNER_LINK_MERGED_DIAGNOSTIC in lane.diagnostics
        and lane.status is ProviderStatus.NO_MATCH
        for lane in lanes
    ):
        outcome = OwnerLinkOutcome.MERGED
    elif ProviderStatus.NO_MATCH in statuses:
        outcome = OwnerLinkOutcome.MISSING
    elif lookup.not_an_isbn:
        outcome = OwnerLinkOutcome.NOT_AN_ISBN
    else:
        outcome = OwnerLinkOutcome.SOURCE_DISABLED
    anchor = next(
        (
            values
            for _, candidate in sorted(
                kept, key=lambda item: (item[0], item[1].identity)
            )
            if (values := owner_link_anchor_values(candidate)) is not None
        ),
        None,
    )
    reason = None
    if outcome is OwnerLinkOutcome.CONTRADICTED:
        reason = reasons[0].value
    elif withheld and outcome is OwnerLinkOutcome.UNAVAILABLE:
        reason = OwnerLinkContradiction.RUNTIME.value
    return OwnerLinkFacts(
        lookup.medium,
        lookup.scope.value,
        lookup.provider,
        lookup.identity,
        outcome.value,
        reason,
        anchor,
        lookup.runtime_confirmed,
    )


def resettled_owner_link(
    facts: OwnerLinkFacts,
    providers: tuple[ProviderObservation, ...],
    retried: OwnerLinkFacts | None,
    retried_provider: str | None = None,
) -> OwnerLinkFacts:
    """A recovery successor's link facts, over every provider's link lane.

    The retried lane was re-checked before it joined (`retried` is what that
    read, if it is the link's); every other link lane is the source's, already
    re-checked, so what each keeps is kept and the earlier contradiction
    still counts. A copy withheld while Audible had not answered counts too,
    once every Audible connection has (#2349). An admitted source's anchor
    stays the anchor, none included: the carried main-phase lanes were asked
    and admitted against it, even when a record the retry newly kept would
    come first or supply the first anchor (`owner_link_anchor_moved`).
    """
    settled = _resettled(facts, providers, retried, retried_provider)
    if (
        facts.outcome == OwnerLinkOutcome.ADMITTED.value
        and settled.outcome == OwnerLinkOutcome.ADMITTED.value
        and settled.anchor != facts.anchor
    ):
        return replace(settled, anchor=facts.anchor)
    return settled


def owner_link_anchor_moved(
    facts: OwnerLinkFacts,
    providers: tuple[ProviderObservation, ...],
    retried: OwnerLinkFacts | None,
    retried_provider: str | None = None,
) -> bool:
    """Whether a fresh settlement would read a usable anchor the source lacks.

    That is another anchor than the source's, or the first one for an
    admitted source that read none. The successor keeps the source's anchor;
    the work is then prepared afresh so the next ordinary preparation asks
    every source with the anchor it would read now.
    """
    return facts.outcome == OwnerLinkOutcome.ADMITTED.value and _resettled(
        facts, providers, retried, retried_provider
    ).anchor not in (None, facts.anchor)


def _resettled(
    facts: OwnerLinkFacts,
    providers: tuple[ProviderObservation, ...],
    retried: OwnerLinkFacts | None,
    retried_provider: str | None,
) -> OwnerLinkFacts:
    lookup = facts.lookup
    identity = owner_link_discovery_lane(lookup).identity
    lanes: list[ProviderLaneObservation] = []
    kept: list[tuple[str, ProviderCandidate]] = []
    for observation in providers:
        candidates = {value.identity: value for value in observation.candidates}
        for lane in observation.lanes:
            if lane.identity != identity:
                continue
            lanes.append(lane)
            kept.extend(
                (observation.provider, candidates[member.edition_identity])
                for member in lane.candidates
            )
    # One preparation names the first reason in its sources' order. The
    # earlier reason is another linked source's, so it comes first where that
    # source does (#2865).
    order = [
        observation.provider
        for observation in providers
        if any(lane.identity == identity for lane in observation.lanes)
    ]
    earlier_first = retried_provider in order and order.index(retried_provider) > 0
    read = tuple(
        value
        for value in ((facts, retried) if earlier_first else (retried, facts))
        if value is not None
    )
    waiting = OwnerLinkOutcome.UNAVAILABLE.value
    reasons = [
        OwnerLinkContradiction(value.reason)
        for value in read
        if value.reason is not None and value.outcome != waiting
    ]
    withheld = any(
        value.reason is not None and value.outcome == waiting for value in read
    )
    if withheld and all(
        lane.status in _ANSWERED for _, lane in _linked_source_lanes(lookup, providers)
    ):
        # Audible kept nothing beside the copy, as in one preparation.
        reasons.append(OwnerLinkContradiction.RUNTIME)
        withheld = False
    return _settled_facts(
        lookup, tuple(lanes), tuple(kept), tuple(reasons), withheld=withheld
    )


def phase_part(
    plan: MetadataDiscoveryPlan,
    observation: ProviderObservation,
    identities: frozenset[str],
    *,
    accounted: bool,
) -> ProviderObservation:
    """One phase's lanes of a provider's observation, carried byte for byte.

    A recovery successor retries one phase at a time (S22). The retried
    phase's part carries the observation's request accounting and the other's
    none, so the two rejoin to exactly what was spent.
    """
    planned = {lane.identity: lane for lane in plan.lanes}
    candidates = {value.identity: value for value in observation.candidates}
    return provider_observation(
        observation.provider,
        tuple(
            persisted_lane_result(
                planned[lane.identity],
                lane,
                candidates,
                observation,
                observation.accessed_at,
            )
            for lane in observation.lanes
            if lane.identity in identities
        ),
        authority=observation.authority,
        diagnostics=observation.diagnostics,
        request_accounting=(
            observation.request_accounting if accounted else ProviderRequestAccounting()
        ),
    )


def _without_records(
    observation: ProviderObservation,
    plan: MetadataDiscoveryPlan,
    survivors: tuple[ProviderCandidate, ...],
) -> ProviderObservation:
    """The link lane with only the records that passed their re-check."""
    (lane,) = observation.lanes
    (planned,) = (value for value in plan.lanes if value.identity == lane.identity)
    status = ProviderStatus.CANDIDATES if survivors else ProviderStatus.NO_MATCH
    return provider_observation(
        observation.provider,
        (
            ProviderLaneResult(
                planned,
                status,
                survivors,
                observation.accessed_at,
                diagnostics=lane.diagnostics,
                dispatch=(
                    None
                    if lane.dispatch is None
                    else ProviderLaneDispatch(
                        DispatchOutcome.ADMITTED if survivors else DispatchOutcome.EMPTY
                    )
                ),
                admission_bases=tuple(
                    sorted(
                        (member.edition_identity, member.admission_basis)
                        for member in lane.candidates
                        if member.admission_basis is not None
                        and any(
                            value.identity == member.edition_identity
                            for value in survivors
                        )
                    )
                ),
                admission_bases_recorded=True,
            ),
        ),
        authority=observation.authority,
        diagnostics=observation.diagnostics,
        request_accounting=observation.request_accounting,
    )
