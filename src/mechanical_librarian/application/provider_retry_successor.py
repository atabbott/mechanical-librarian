"""Closed, non-composed provider-lane successor construction.

This is deliberately an application seam only.  F24 activation owns any
claiming, scheduling, or composition of it; this unit merely makes the
otherwise awkward successor transaction testable without granting execution.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from typing import cast

from mechanical_librarian.application.catalogue import TargetConnectionError
from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    ConfigurationError,
    MediaMountConfiguration,
    ProviderConnectionConfiguration,
    ReportLimits,
    audiobook_marketplaces,
    recovery_adapters,
)
from mechanical_librarian.application.failure_diagnostics import (
    adapter_fault_class,
    emit_provider_events,
    merge_provider_diagnostics,
    provider_dispatch_events,
    provider_item_ref,
    provider_result_diagnostics,
)
from mechanical_librarian.application.metadata_report import (
    AudioInspector,
    AudioItemInspectionError,
    CurrentnessError,
    EpubInspector,
    MetadataDiscoveryLane,
    MetadataDiscoveryPlan,
    MetadataProvider,
    MetadataReportError,
    ProviderBinding,
    ProviderLaneResult,
    ProviderObservationFailure,
    ReportRepository,
    TargetReader,
    asin_fallback_lane,
    audiobook_asin_feed_plan,
    audiobook_carried_plan,
    audiobook_discovery_plan,
    companion_binding_plan,
    merge_phase_observations,
    metadata_discovery_plan,
    owner_link_discovery_lane,
    owner_link_plan,
    persisted_lane_result,
    provider_binding,
    provider_observation,
    record_lookup_plan,
    refit_companion_books,
    require_report_current,
    with_lane_dispatch,
)
from mechanical_librarian.application.owner_link_preparation import (
    owner_link_anchor_moved,
    phase_part,
    resettled_owner_link,
    settle_owner_link,
)
from mechanical_librarian.application.provider_evidence import (
    ProviderOperationalEvidence,
)
from mechanical_librarian.application.provider_recovery_evidence import (
    ProviderRecoveryAttemptFailure,
    observed_recovery_evidence,
    partial_recovery_evidence,
)
from mechanical_librarian.application.provider_recovery_policy import (
    provider_recovery_decision,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    companion_linked_asins,
    lane_queried_asin,
)
from mechanical_librarian.domain.metadata_report import (
    AUDIO_FILE_FORMATS,
    TARGET_ADMISSION_BASIS,
    MetadataReport,
    OwnerLinkFacts,
    ProviderCandidate,
    ProviderLaneObservation,
    ProviderObservation,
    ProviderQueryKind,
    ProviderRequestAccounting,
    ProviderStatus,
    ReportValueError,
    TargetFacts,
    candidate_asins,
    target_work_identity_context,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLinkLookup,
    OwnerLinkScope,
    owner_link_anchors,
)
from mechanical_librarian.domain.provider_recovery import (
    MAX_RECOVERY_DELAY,
    MAX_TIMESTAMP,
    RecoveryAttemptEvidence,
)


class ProviderRetrySuccessorError(MetadataReportError):
    """Reject a stale, rebound, or non-retryable internal retry request."""

    def __init__(
        self, message: str, *, evidence: RecoveryAttemptEvidence | None = None
    ) -> None:
        super().__init__(message)
        self.evidence = evidence or RecoveryAttemptEvidence("terminal_failure")


class ProviderRetrySharedFailure(ProviderRetrySuccessorError):
    """A bounded provider-health result that must not publish a successor."""

    def __init__(
        self,
        failure: str,
        retry_after: int | None = None,
        *,
        evidence: RecoveryAttemptEvidence | None = None,
    ) -> None:
        if failure not in {
            "authentication",
            "authorization",
            "configuration",
            "rate_limited",
            "burst_throttled",
            "quota_exhausted",
            "transient",
            "unavailable",
            "incomplete",
        } or (
            retry_after is not None
            and (
                type(retry_after) is not int
                or not 1 <= retry_after <= MAX_RECOVERY_DELAY
                or failure != "quota_exhausted"
                and retry_after > 86_400
            )
        ):
            raise ProviderRetrySuccessorError("provider retry failure is invalid")
        super().__init__("provider retry shared failure", evidence=evidence)
        self.failure = failure
        self.retry_after = retry_after


class ProviderRetryDisabled(ProviderRetrySuccessorError):
    """The exact configured provider was disabled before recovery egress."""


_DELAY_KINDS = {"http_429": "rate_limited", "http_503": "transient"}
# A 503 whose wait fits within one request (the provider session's one-minute
# in-request bound) was already retried there; recovery keeps its own schedule
# for it rather than asking again within seconds (#2432).
_TRANSIENT_HELD_ABOVE_SECONDS = 60

_RETRYABLE = frozenset(
    {
        ProviderStatus.RATE_LIMITED,
        ProviderStatus.UNAVAILABLE,
        ProviderStatus.INCOMPLETE,
    }
)
_GENERATION_WOKEN = frozenset(
    {
        ProviderStatus.AUTHENTICATION,
        ProviderStatus.AUTHORIZATION,
    }
)


@dataclass(frozen=True, slots=True)
class ConfiguredProviderRetry:
    """The current configuration identity required to replay one provider."""

    binding: ProviderBinding
    adapter: str
    generation: int
    google_burst_remaining: Callable[[], int | None] | None = None
    quota_remaining: Callable[[], int | None] | None = None

    def __post_init__(self) -> None:
        if (
            type(self.binding) is not ProviderBinding
            or not self.binding.enabled
            or self.binding.authority != self.adapter
        ):
            raise ProviderRetrySuccessorError("provider retry configuration is invalid")
        if (
            not isinstance(self.adapter, str)
            or not self.adapter
            or type(self.generation) is not int
            or self.generation < 1
        ):
            raise ProviderRetrySuccessorError("provider retry configuration is invalid")


ProviderRetryResolver = Callable[
    [str, str, str, str, int], ConfiguredProviderRetry | None
]


class GenerateProviderRetrySuccessor:
    """Publish one exact-current report successor from selected failed lanes.

    No composition calls this class in this increment.  The explicit adapter
    and generation arguments make a future recovery claimant prove that its
    leased configuration identity has not been rebound before any dispatch.
    """

    def __init__(
        self,
        *,
        target: TargetReader,
        inspector: EpubInspector,
        repository_factory: Callable[[], ReportRepository],
        # An audiobook's currentness is re-derived from the file and every
        # recognized sidecar beside it, so a retry over an audio report needs
        # the same isolated inspector its publication used. Without one the
        # currentness guard refuses, which is the correct fail-closed answer
        # for a composition that cannot re-read what it published from.
        audio_inspector: AudioInspector | None = None,
        provider_resolver: ProviderRetryResolver,
        mount: MediaMountConfiguration | None,
        limits: ReportLimits,
        # The staging result is deliberately discarded, so the callback's
        # return type is unconstrained rather than required to be None.
        after_publication: Callable[[ReportRepository, MetadataReport], object],
        heartbeat: Callable[[], None] = lambda: None,
        wall_clock: Callable[[], float] = time.time,
        operational_evidence: Callable[[RecoveryAttemptEvidence], None] | None = None,
        owner_link_admitted: Callable[
            [ReportRepository, MetadataReport], object
        ] = lambda bound, report: None,
    ) -> None:
        self._target = target
        self._inspector = inspector
        self._audio_inspector = audio_inspector
        self._repository_factory = repository_factory
        if (
            not callable(provider_resolver)
            or not callable(after_publication)
            or not callable(heartbeat)
            or not callable(wall_clock)
            or not callable(owner_link_admitted)
        ):
            raise ProviderRetrySuccessorError("provider retry composition is invalid")
        self._provider_resolver = provider_resolver
        self._mount = mount
        self._limits = limits
        self._after_publication = after_publication
        self._heartbeat = heartbeat
        self._wall_clock = wall_clock
        self._operational_evidence = operational_evidence
        self._owner_link_admitted = owner_link_admitted

    def run(
        self,
        source_report_id: str,
        lane_identities: tuple[str, ...],
        *,
        provider_name: str,
        adapter: str,
        generation: int,
        generation_woken: bool = False,
    ) -> str:
        if (
            not isinstance(source_report_id, str)
            or not isinstance(provider_name, str)
            or not provider_name
            or type(lane_identities) is not tuple
            or not lane_identities
            or tuple(sorted(set(lane_identities))) != lane_identities
            or type(generation_woken) is not bool
        ):
            raise ProviderRetrySuccessorError("provider retry request is invalid")
        repository = self._repository_factory()
        evidence = RecoveryAttemptEvidence("terminal_failure")
        try:
            source = self._source(repository, source_report_id)
            # A job queued before ADR-0061 clause 9 or #1486 can name an adapter
            # that is no longer dispatched for its media kind, or one never
            # retried for it (#1779). It closes as stale -- that job alone,
            # recording no failure evidence -- before any resolver, target read
            # or factory call could spend egress on it.
            if adapter not in recovery_adapters(audio=_is_audio(source)):
                raise CurrentnessError("provider is not dispatched for this media")
            current = self._current_source(repository, source)
            # The provider and its retained observation are resolved before the
            # plan: which plan a per-ASIN provider was observed under is a fact
            # about that observation, not about the report alone.
            provider = self._provider(source, provider_name, adapter, generation)
            scope = self._scope(
                source,
                self._observation(source, provider),
                lane_identities,
                generation_woken=generation_woken,
            )
            plan, original, selected = scope.plan, scope.part, scope.selected
            # This is the final external preflight: no factory or provider call
            # may follow a changed source package or rebound configuration.
            if (
                not require_report_current(
                    self._target,
                    self._inspector,
                    self._mount,
                    self._limits,
                    source,
                    audio_inspector=self._audio_inspector,
                )
                or self._current_source(repository, source) != current
            ):
                raise CurrentnessError("target or media changed")
            live_provider = self._provider(source, provider_name, adapter, generation)
            if self._provider_identity(live_provider) != self._provider_identity(
                provider
            ):
                raise ProviderRetrySuccessorError(
                    "provider retry configuration changed"
                )
            self._heartbeat()
            replacement, retry_after, evidence = self._observe(
                live_provider,
                plan,
                selected,
                original,
                source.target,
                deadline=time.monotonic() + 60.0,
            )
            self._heartbeat()
            # A shared provider condition is not evidence for a successor.
            # Leave the predecessor current so the recovery claim can back off
            # before any sibling is contacted.
            reading = self._wall_clock()
            if (
                type(reading) not in {int, float}
                or isinstance(reading, bool)
                or not math.isfinite(reading)
                or not 0 <= reading <= MAX_TIMESTAMP
            ):
                raise ProviderRetrySuccessorError("provider retry clock is invalid")

            # The source's own final delay rides only on the decision of its
            # kind: a 429's on a rate limit, a 503's on an unavailable source,
            # never on an incomplete one (#2432). A retry the spent daily quota
            # held back reads that hold instead (#2652).
            def held(kind: str) -> int | None:
                if kind == "quota_exhausted":
                    reader = live_provider.quota_remaining
                    return None if reader is None else reader()
                return (
                    retry_after[1]
                    if retry_after is not None and retry_after[0] == kind
                    else None
                )

            decision = provider_recovery_decision(
                replacement,
                now=int(reading),
                google_burst_remaining=live_provider.google_burst_remaining,
                retry_after_remaining=held,
            )
            if decision is not None:
                failure, scheduled_delay = decision
                raise ProviderRetrySharedFailure(
                    failure,
                    scheduled_delay,
                    evidence=replace(evidence, outcome=failure),
                )
            replacement, retried = scope.rechecked(replacement)
            merged = scope.rejoined(self._merged(plan, original, selected, replacement))
            providers = tuple(
                sorted(
                    (
                        merged if value.provider == original.provider else value
                        for value in source.providers
                    ),
                    key=lambda value: value.provider,
                )
            )
            _refuse_moved_companion_links(source, providers)
            successor = _successor(source, providers, retried, original.provider)

            def currentness() -> bool:
                if not require_report_current(
                    self._target,
                    self._inspector,
                    self._mount,
                    self._limits,
                    source,
                    audio_inspector=self._audio_inspector,
                ):
                    return False
                return self._current_source(
                    repository, source
                ) == current and self._provider_identity(
                    self._provider(source, provider_name, adapter, generation)
                ) == self._provider_identity(provider)

            def stage(bound: ReportRepository, report: MetadataReport) -> None:
                self._after_publication(bound, report)
                # A link the retry now admits has never anchored the other
                # sources, and one whose anchor a fresh settlement would move
                # kept the source's for the lanes it carries: either way the
                # work is prepared afresh, in this transaction, and the next
                # ordinary preparation runs the anchor (S22).
                if owner_link_newly_admitted(source, report) or (
                    source.owner_link is not None
                    and owner_link_anchor_moved(
                        source.owner_link, providers, retried, original.provider
                    )
                ):
                    self._owner_link_admitted(bound, report)

            published = repository.publish(
                successor,
                currentness,
                source.report_id,
                stage,
                expected_package=current[1],
            )
            if (
                published != successor.to_json()
                or repository.get(successor.report_id) != published
            ):
                raise ProviderRetrySuccessorError("provider retry publication failed")
            if self._operational_evidence is not None:
                self._operational_evidence(
                    replace(
                        evidence,
                        outcome="no_match"
                        if all(
                            lane.status is ProviderStatus.NO_MATCH
                            for lane in replacement.lanes
                        )
                        else "completed",
                    )
                )
            return published
        except (CurrentnessError, TargetConnectionError):
            raise
        except ProviderRetrySuccessorError as error:
            if (
                error.evidence.request_count_status == "unknown"
                and evidence.request_count_status != "unknown"
            ):
                error.evidence = replace(evidence, outcome=error.evidence.outcome)
            raise
        except AudioItemInspectionError as error:
            # Revalidating a composed audiobook re-digests every track under
            # the item budget, and a successor that outran it has not shown
            # its source current.  That is the same answer a changed source
            # gets: no successor is published, and the item is prepared again
            # where the budget states itself as its own terminal.
            raise CurrentnessError("target or media changed") from error
        except (ReportValueError, MetadataReportError) as error:
            raise ProviderRetrySuccessorError(
                "provider retry source is invalid", evidence=evidence
            ) from error
        except ProviderRecoveryAttemptFailure:
            raise
        except Exception as error:
            raise ProviderRecoveryAttemptFailure(evidence) from error
        finally:
            repository.close()

    def _source(self, repository: ReportRepository, report_id: str) -> MetadataReport:
        try:
            return MetadataReport.from_json(repository.get(report_id))
        except (KeyError, ReportValueError, MetadataReportError) as error:
            raise ProviderRetrySuccessorError(
                "provider retry source is invalid"
            ) from error

    def _current_source(
        self, repository: ReportRepository, source: MetadataReport
    ) -> tuple[str, tuple[str | None, str, str | None, int | None, str]]:
        document = repository.current_optional(
            source.target.connection,
            source.target.library,
            source.target.item,
            source.file.identity,
        )
        package = repository.current_review_package(
            source.target.connection, source.target.library, source.target.item
        )
        if (
            document is None
            or MetadataReport.from_json(document).report_id != source.report_id
            or package is None
            or package[1] != source.report_id
        ):
            raise CurrentnessError("target or media changed")
        return document, package

    def _scope(
        self,
        source: MetadataReport,
        original: ProviderObservation,
        identities: tuple[str, ...],
        *,
        generation_woken: bool,
    ) -> _RetryScope:
        """Choose the phase a retry dispatches: the link's, or the main one.

        A provider asked through an owner link holds its link lane beside its
        main lanes (#1477). The link lane is rebuilt from the source's own
        link facts, as the carried lane is from its claim (ADR-0088 clause 3),
        and retried alone, first: when it now admits, the work is prepared
        afresh anyway. Otherwise the main lanes are retried under the plan the
        source's link anchored.
        """
        facts = source.owner_link
        link_lane = (
            None
            if facts is None or facts.outcome == "medium_changed"
            else owner_link_discovery_lane(facts.lookup)
        )
        link_ids = frozenset(
            lane.identity
            for lane in original.lanes
            if link_lane is not None and lane.identity == link_lane.identity
        )
        main_lanes = tuple(
            lane for lane in original.lanes if lane.identity not in link_ids
        )
        plan, base = self._plan(source, original.authority, main_lanes)
        # A source that carried a record was handed its record lane after its
        # search, rebuilt here from the report's own carried record (#1353).
        plan = record_lookup_plan(
            plan,
            next(
                (
                    value
                    for value in source.carried_records
                    if value.provider == original.provider
                    and value.authority == original.authority
                ),
                None,
            ),
            target_work_identity_context(source.target),
        )
        if not link_ids:
            return _RetryScope(
                plan,
                original,
                self._selected(
                    plan, original, identities, generation_woken=generation_woken
                ),
            )
        lookup = cast("OwnerLinkFacts", facts).lookup
        link_plan = owner_link_plan(base, lookup)
        retry_link = bool(link_ids & set(identities))
        try:
            link_part = phase_part(link_plan, original, link_ids, accounted=retry_link)
            main_part = phase_part(
                plan,
                original,
                frozenset(lane.identity for lane in main_lanes),
                accounted=not retry_link,
            )
        except KeyError as error:
            raise ProviderRetrySuccessorError(
                "provider retry source is invalid"
            ) from error
        if retry_link:
            return _RetryScope(
                link_plan,
                link_part,
                self._selected(
                    link_plan,
                    link_part,
                    tuple(sorted(link_ids)),
                    generation_woken=generation_woken,
                ),
                (plan, main_part),
                lookup,
                source.target.work_title,
                source.providers,
            )
        return _RetryScope(
            plan,
            main_part,
            self._selected(
                plan, main_part, identities, generation_woken=generation_woken
            ),
            (link_plan, link_part),
        )

    def _plan(
        self,
        source: MetadataReport,
        authority: str | None,
        lanes: tuple[ProviderLaneObservation, ...],
    ) -> tuple[MetadataDiscoveryPlan, MetadataDiscoveryPlan]:
        """Rebuild the plan the source report was observed under.

        The media kind decides which plan builder rebuilds it: an audiobook's
        identifier is an ASIN and its lanes come from `audiobook_discovery_plan`
        rather than the ISBN one. Both builders are deterministic in the local
        claims, so a rebuilt lane identity is the same lane identity the source
        observation recorded and the caller's reconciliation is unchanged.

        One audiobook observation was made under a second plan: a per-ASIN
        provider fed the ASINs its pass promoted or the target asserted, whose
        lanes are all ASIN lanes over a report whose own plan has none. That
        feed is rebuilt from the retained observations by the same function
        that built it, and a feed that cannot be rebuilt is refused rather than
        retried against a plan the provider never saw.

        The Audible catalogue may have been handed its plan with the carried
        product lane added (#1316). That lane is rebuilt from the source's own
        `prior_admission` claim by the same function, so a retry looks the
        carried ASIN up again under the lane identity it failed under.

        While the source's owner link anchors, its WORK lanes were asked with
        the link's anchor, and are rebuilt so (#1477). The second plan is the
        unanchored one the link phase was built from.
        """
        snapshot = self._target.read(source.target.item)
        audio = _is_audio(source)
        if (
            snapshot.media_kind != ("audiobook" if audio else "ebook")
            or snapshot.title != source.target.current_title
            or snapshot.fields != source.target.fields
        ):
            raise CurrentnessError("target or media changed")
        # The feed is rebuilt from the whole plan, as preparation built it: a
        # plan whose only lane is the companion ISBN lane feeds its leads on
        # that lane's references, which the binding's own plan drops (#1468).
        facts = source.owner_link
        anchored = (
            facts is not None
            and facts.outcome != "medium_changed"
            and owner_link_anchors(OwnerLinkScope(facts.scope))
        )
        anchor = None if facts is None else facts.anchor

        def built(anchoring: bool) -> MetadataDiscoveryPlan:
            return (
                audiobook_discovery_plan(
                    snapshot,
                    source.local_claims,
                    audio=source.audio,
                    library_languages=source.library_languages,
                    companion=source.companion,
                    anchored=anchoring,
                    anchor=anchor,
                )
                if audio
                else metadata_discovery_plan(
                    snapshot,
                    source.local_claims,
                    library_languages=source.library_languages,
                    anchored=anchoring,
                    anchor=anchor,
                )
            )

        base = built(False)
        full = built(True) if anchored else base
        plan = companion_binding_plan(full, authority) if audio else full
        if plan.overflow:
            raise ProviderRetrySuccessorError("provider retry source is invalid")
        if audio and authority == "audible_catalog":
            carried = audiobook_carried_plan(plan)
            if carried.lanes != plan.lanes:
                return carried, base
        if (
            audio
            and lanes
            and all(lane.kind is ProviderQueryKind.ASIN for lane in lanes)
            and not any(lane.kind is ProviderQueryKind.ASIN for lane in plan.lanes)
        ):
            feed = audiobook_asin_feed_plan(snapshot, full, source.providers)
            if feed is None:
                raise ProviderRetrySuccessorError("provider retry source is invalid")
            return feed, base
        return plan, base

    def _provider(
        self, source: MetadataReport, name: str, adapter: str, generation: int
    ) -> ConfiguredProviderRetry:
        value = self._provider_resolver(
            source.target.connection,
            source.target.library,
            name,
            adapter,
            generation,
        )
        if (
            type(value) is not ConfiguredProviderRetry
            or value.binding.name != name
            or value.adapter != adapter
            or value.generation != generation
        ):
            raise ProviderRetrySuccessorError("provider retry configuration changed")
        return value

    @staticmethod
    def _provider_identity(
        value: ConfiguredProviderRetry,
    ) -> tuple[str, bool, str | None, str, int]:
        """Compare persisted configuration identity, never the factory callable."""
        return (
            value.binding.name,
            value.binding.enabled,
            value.binding.authority,
            value.adapter,
            value.generation,
        )

    def _observation(
        self, source: MetadataReport, provider: ConfiguredProviderRetry
    ) -> ProviderObservation:
        matches = tuple(
            value
            for value in source.providers
            if value.provider == provider.binding.name
        )
        if len(matches) != 1 or matches[0].authority != provider.binding.authority:
            raise ProviderRetrySuccessorError("provider retry configuration changed")
        return matches[0]

    def _selected(
        self,
        plan: MetadataDiscoveryPlan,
        original: ProviderObservation,
        identities: tuple[str, ...],
        *,
        generation_woken: bool = False,
    ) -> tuple[MetadataDiscoveryLane, ...]:
        planned = {lane.identity: lane for lane in plan.lanes}
        observed = {lane.identity: lane for lane in original.lanes}
        # A suppressed alternative work lane is planned and never observed,
        # and so is a fallback beside an item's own ASIN that the catalogue
        # never opened, and a carried record's lane its search did not let
        # go; every other planned lane must have been (#1255, #1879, #1353).
        if not set(observed) <= set(planned) or any(
            planned[identity].title_basis is None
            and not asin_fallback_lane(plan, planned[identity])
            and planned[identity].kind is not ProviderQueryKind.RECORD
            for identity in set(planned) - set(observed)
        ):
            raise ProviderRetrySuccessorError("provider retry source is invalid")
        selected = tuple(
            planned[identity] for identity in identities if identity in observed
        )
        permitted = _RETRYABLE | (
            _GENERATION_WOKEN if generation_woken else frozenset()
        )
        if len(selected) != len(identities) or any(
            observed[lane.identity].status not in permitted for lane in selected
        ):
            raise ProviderRetrySuccessorError("provider retry lane is invalid")
        return selected

    def _observe(
        self,
        provider: ConfiguredProviderRetry,
        plan: MetadataDiscoveryPlan,
        selected: tuple[MetadataDiscoveryLane, ...],
        original: ProviderObservation,
        target: TargetFacts,
        *,
        deadline: float,
    ) -> tuple[ProviderObservation, tuple[str, int] | None, RecoveryAttemptEvidence]:
        """Dispatch the selected lanes once, within the recovery window.

        The dispatch's failures, throttles and deadline stops are written as
        value-free provider events whether it returns or raises (#1299).
        """
        started = time.monotonic()
        events = partial(
            provider_dispatch_events,
            adapter=provider.binding.authority,
            provider=provider.binding.name,
            item_ref=provider_item_ref(target.connection, target.library, target.item),
            phase="recovery",
            lanes=selected,
            audio=plan.audio is not None,
            deadline_seconds=max(0.0, deadline - started),
            deadline_kind="recovery_window",
        )
        observing = False
        try:
            client: MetadataProvider = provider.binding.factory()
            retry_plan = _retry_plan(plan, selected, original)
            observing = True
            result = client.observe(retry_plan, deadline=deadline)
        except Exception as error:
            elapsed, failure = time.monotonic() - started, error
            # The partial evidence is read inside the event guard: a snapshot
            # the adapter malformed must not displace the failure below.
            emit_provider_events(
                lambda: events(
                    observation=None,
                    evidence=replace(
                        failure.snapshot.evidence
                        if isinstance(failure, ProviderObservationFailure)
                        else ProviderOperationalEvidence(),
                        # Only the adapter's own observation can fault it:
                        # construction and plan errors are not its fault.
                        adapter_fault=adapter_fault_class(failure)
                        if observing
                        else None,
                    ),
                    elapsed_seconds=elapsed,
                )
            )
            # Provider construction and the remote observation are one dispatch
            # across the complete result/failure contract. Either failing
            # means the retry produced no observation, and the checks below --
            # which reject a result that disagrees with the binding -- can only
            # run on a dispatch that returned. The cause is chained, and the
            # caller classifies it from the chain rather than from this code.
            raise ProviderRetrySuccessorError(
                "provider retry dispatch failed",
                evidence=partial_recovery_evidence(error, provider.binding.name),
            ) from error
        elapsed = time.monotonic() - started

        def dispatched(value: ProviderObservation) -> ProviderObservation:
            # A replacement lane is starved only where the merged successor's
            # diagnostics, which keep the original's, still back it (#1258).
            return with_lane_dispatch(
                replace(
                    value,
                    diagnostics=merge_provider_diagnostics(
                        original.diagnostics,
                        provider_result_diagnostics(value, result.evidence),
                    ),
                ),
                result,
                audio=plan.audio is not None,
            )

        # The events read the lane dispatch the successor records, so a starved
        # lane is named; reading the result inside the guard keeps every check
        # below where it was.
        emit_provider_events(
            lambda: events(
                observation=dispatched(result.observation),
                evidence=result.evidence,
                elapsed_seconds=elapsed,
            )
        )
        observation = result.observation
        evidence = observed_recovery_evidence(observation)
        try:
            if (
                type(observation) is ProviderObservation
                and observation.authority is None
            ):
                observation = replace(observation, authority=provider.binding.authority)
            if (
                observation.provider != provider.binding.name
                or observation.authority != provider.binding.authority
            ):
                raise ProviderRetrySuccessorError(
                    "provider retry result is invalid", evidence=evidence
                )
            if {lane.identity for lane in observation.lanes} != {
                lane.identity for lane in selected
            }:
                raise ProviderRetrySuccessorError(
                    "provider retry result is invalid", evidence=evidence
                )
            if observation.status is ProviderStatus.MALFORMED or any(
                lane.status is ProviderStatus.MALFORMED for lane in observation.lanes
            ):
                raise ProviderRetrySuccessorError(
                    "provider retry result is invalid",
                    evidence=replace(evidence, outcome="terminal_response"),
                )
            observation = replace(
                dispatched(observation),
                diagnostics=provider_result_diagnostics(observation, result.evidence),
            )
            return observation, self._retry_after(result.evidence), evidence
        except ProviderRetrySuccessorError:
            raise
        except (ReportValueError, MetadataReportError) as error:
            raise ProviderRetrySuccessorError(
                "provider retry result is invalid", evidence=evidence
            ) from error
        except Exception as error:
            raise ProviderRecoveryAttemptFailure(evidence) from error

    @staticmethod
    def _retry_after(
        evidence: ProviderOperationalEvidence,
    ) -> tuple[str, int] | None:
        """Read only a canonical final bounded delay and the kind it holds.

        A final 429's delay belongs to ``rate_limited`` and a final 503's to
        ``transient``; no other record carries one.
        """
        records = evidence.attempt_records
        if type(records) is not tuple or not records:
            return None
        record = records[-1]
        try:
            category = record.category
            delay = record.delay_seconds
            outcome = record.outcome
        except (AttributeError, TypeError, ValueError):
            return None
        kind = _DELAY_KINDS.get(category) if type(category) is str else None
        if kind is None or outcome not in {"exhausted", "terminal"}:
            return None
        if delay is None or type(delay) not in {int, float} or isinstance(delay, bool):
            return None
        # A fractional delay is rounded up, so the source is never asked early.
        try:
            integer = math.ceil(delay)
        except (OverflowError, ValueError):
            return None
        if not 1 <= integer <= 86_400:
            return None
        if kind == "transient" and integer <= _TRANSIENT_HELD_ABOVE_SECONDS:
            return None
        return kind, integer

    def _merged(
        self,
        plan: MetadataDiscoveryPlan,
        original: ProviderObservation,
        selected: tuple[MetadataDiscoveryLane, ...],
        replacement: ProviderObservation,
    ) -> ProviderObservation:
        selected_ids = {lane.identity for lane in selected}
        old_candidates = self._canonical_candidates(original.candidates)
        new_candidates = self._canonical_candidates(replacement.candidates)
        old_lanes = self._canonical_lanes(original.lanes)
        new_lanes = self._canonical_lanes(replacement.lanes)

        aggregate_accessed_at = replacement.accessed_at or original.accessed_at

        def result(lane: MetadataDiscoveryLane) -> ProviderLaneResult:
            selected_lane = lane.identity in selected_ids
            return persisted_lane_result(
                lane,
                (new_lanes if selected_lane else old_lanes)[lane.identity],
                new_candidates if selected_lane else old_candidates,
                replacement if selected_lane else original,
                aggregate_accessed_at,
            )

        # Merge over the observed lanes only: retrying an asserted lane that
        # now finds nothing never dispatches the alternative it would have
        # permitted, a limitation the successor states rather than widens.
        results = tuple(
            result(lane) for lane in plan.lanes if lane.identity in old_lanes
        )
        # The retried lanes' editions can join or leave the aggregate, so the
        # companion books are refit against what the merge keeps (#1468).
        refit = refit_companion_books(results, plan)
        narrowed = {
            after.lane.identity
            for before, after in zip(results, refit, strict=True)
            if after is not before
        }
        merged = provider_observation(
            original.provider,
            refit,
            authority=original.authority,
            diagnostics=merge_provider_diagnostics(
                original.diagnostics, replacement.diagnostics
            ),
            request_accounting=ProviderRequestAccounting(
                original.request_accounting.logical_requests
                + replacement.request_accounting.logical_requests,
                original.request_accounting.initial_dispatches
                + replacement.request_accounting.initial_dispatches,
                original.request_accounting.retry_dispatches
                + replacement.request_accounting.retry_dispatches,
                original.request_accounting.replays
                + replacement.request_accounting.replays,
                original.request_accounting.undispatched_incomplete
                + replacement.request_accounting.undispatched_incomplete,
            ),
        )
        if (
            original.edition_enrichment_overflow is not None
            and merged.edition_enrichment_overflow
            != original.edition_enrichment_overflow
        ):
            raise ProviderRetrySuccessorError(
                "provider retry overflow cannot be retained"
            )
        # A retry must never rewrite an unselected lane's persisted evidence,
        # except a recording-lookup hint (#1257) whose product it now retains,
        # a companion book whose only linking edition the merge no longer
        # keeps (#1468): the companion rule narrows that lane, never widens it,
        # or a refused identity (#1355) a retried lane now adds first or whose
        # observation now admits, which narrows its record the same way.
        merged_lanes = {lane.identity: lane for lane in merged.lanes}
        held = candidate_asins(
            (*merged.candidates, *merged.recording_lookup_candidates)
        )
        if any(
            not set(merged_lanes[identity].identity_refused_new).issubset(
                lane.identity_refused_new
            )
            or merged_lanes[identity].to_data()
            != replace(
                lane,
                recording_lookup_hints=tuple(
                    hint
                    for hint in lane.recording_lookup_hints
                    if hint.asin not in held
                ),
                identity_refused_new=merged_lanes[identity].identity_refused_new,
            ).to_data()
            for identity, lane in old_lanes.items()
            if identity not in selected_ids and identity not in narrowed
        ):
            raise ProviderRetrySuccessorError("provider retry merged sibling changed")
        return merged

    @staticmethod
    def _canonical_candidates(
        candidates: tuple[ProviderCandidate, ...],
    ) -> dict[str, ProviderCandidate]:
        result: dict[str, ProviderCandidate] = {}
        for candidate in candidates:
            previous = result.setdefault(candidate.identity, candidate)
            if previous.to_data() != candidate.to_data():
                raise ProviderRetrySuccessorError("provider retry candidates conflict")
        return result

    @staticmethod
    def _canonical_lanes(
        lanes: tuple[ProviderLaneObservation, ...],
    ) -> dict[str, ProviderLaneObservation]:
        result: dict[str, ProviderLaneObservation] = {}
        for lane in lanes:
            previous = result.setdefault(lane.identity, lane)
            if previous.to_data() != lane.to_data():
                raise ProviderRetrySuccessorError("provider retry lanes conflict")
        return result


@dataclass(frozen=True, slots=True)
class _RetryScope:
    """The phase of one provider's observation a retry dispatches (#1477).

    `part` is that phase's lanes of the source observation and `other` the
    rest, rejoined after the merge. `link` is set when the retried phase is
    the owner link's, whose answer is re-checked as the link phase's is,
    beside what the source's own `providers` read.
    """

    plan: MetadataDiscoveryPlan
    part: ProviderObservation
    selected: tuple[MetadataDiscoveryLane, ...]
    other: tuple[MetadataDiscoveryPlan, ProviderObservation] | None = None
    link: OwnerLinkLookup | None = None
    work_title: str = ""
    providers: tuple[ProviderObservation, ...] = ()

    def rechecked(
        self, replacement: ProviderObservation
    ) -> tuple[ProviderObservation, OwnerLinkFacts | None]:
        """A retried link lane, re-checked, and what it alone read."""
        if self.link is None:
            return replacement, None
        phase = settle_owner_link(
            self.link,
            self.plan,
            (replacement,),
            (),
            work_title=self.work_title,
            others=self.providers,
        )
        return phase.observations[0], phase.facts

    def rejoined(self, merged: ProviderObservation) -> ProviderObservation:
        """The merged phase beside the other, link lanes first as prepared."""
        if self.other is None or not self.other[1].lanes:
            return merged
        mine = ((self.plan,), merged)
        other = ((self.other[0],), self.other[1])
        return merge_phase_observations(
            (mine, other) if self.link is not None else (other, mine)
        )


def _successor(
    source: MetadataReport,
    providers: tuple[ProviderObservation, ...],
    retried: OwnerLinkFacts | None,
    retried_provider: str,
) -> MetadataReport:
    """The successor report: the source with one provider's lanes replaced."""
    return MetadataReport.create(
        target=source.target,
        file=source.file,
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=providers,
        cover_sources=source.cover_sources,
        # A successor replaces one provider's lanes and nothing the inspector
        # read. The audio section travels unchanged, and the report refuses an
        # audio file without one, so a retry over an audiobook could not
        # publish without carrying it. So do the library languages it was
        # prepared under (#1315).
        audio=source.audio,
        library_languages=source.library_languages,
        cover_recovery=source.cover_recovery,
        # So does what a Kindle file's header stated (#751).
        kindle=source.kindle,
        # The companion EPUB is evidence the source read, and its lanes
        # replay against it (#1319, #1468).
        companion=source.companion,
        # The link facts are settled again over every provider's link lane,
        # the retried one re-checked (#1477, S22).
        owner_link=(
            source.owner_link
            if source.owner_link is None
            or source.owner_link.outcome == "medium_changed"
            else resettled_owner_link(
                source.owner_link, providers, retried, retried_provider
            )
        ),
        # The carried records travel unchanged: the record lanes replay
        # against them (#1353).
        carried_records=source.carried_records,
    )


def owner_link_newly_admitted(
    source: MetadataReport, successor: MetadataReport
) -> bool:
    """Whether a successor admits the owner link its source had not."""
    return (
        successor.owner_link is not None
        and successor.owner_link.outcome == "admitted"
        and (source.owner_link is None or source.owner_link.outcome != "admitted")
    )


def _refuse_moved_companion_links(
    source: MetadataReport, providers: tuple[ProviderObservation, ...]
) -> None:
    """Fail closed when a retry moves an ASIN lane's alternative route (#1723).

    A retried Hardcover lane can change which ASINs the companion ISBN's book
    links (`companion_linked_asins`), and an ASIN lane's alternative route was
    chosen against the set its plan read. Where a lane that survives the merge
    holds an alternative value for an ASIN that joined or left the set, its
    first replaying route may have moved, so nothing is published.
    """
    before = set(
        companion_linked_asins(
            source.local_claims, source.audio, source.providers, source.companion
        )
    )
    after = set(
        companion_linked_asins(
            source.local_claims, source.audio, providers, source.companion
        )
    )
    moved = tuple(sorted(before ^ after))
    if not moved:
        return
    if any(
        lane.kind is ProviderQueryKind.ASIN
        and any(
            member.admission_basis is not None
            and member.admission_basis != TARGET_ADMISSION_BASIS
            for member in lane.candidates
        )
        and lane_queried_asin(lane, moved) is not None
        for observation in providers
        for lane in observation.lanes
    ):
        raise ProviderRetrySuccessorError(
            "provider retry moves a companion-linked admission"
        )


def _is_audio(source: MetadataReport) -> bool:
    """Whether one source report is an audiobook's.

    The retained `audio` section and the file format each name the same fact,
    and both are read so a report cannot be one media kind by format and the
    other by section.
    """
    return source.file.format in AUDIO_FILE_FORMATS or source.audio is not None


def _retry_plan(
    plan: MetadataDiscoveryPlan,
    selected: tuple[MetadataDiscoveryLane, ...],
    original: ProviderObservation,
) -> MetadataDiscoveryPlan:
    """Narrow a plan to the retried lanes, keeping the rule only where safe.

    The corroborated rule (#1307) reads only once every exact path refused.
    A retry sees only its own lanes, so it keeps the rule only when every
    alternative WORK lane the plan carries is retried here or already ended
    `no_match`, and no ASIN lane left out of the retry answered with a product. Otherwise the
    retry runs without it: an alternative lane suppressed behind a failed
    asserted lane was never asked, and a refused page is not retained, so a
    later retry of that lane alone cannot re-arm the rule. The ladder itself is
    unchanged, its leading-number rung included, since the report requires
    every rung of the asserted lane however the rule ends.
    """
    retried = {lane.identity for lane in selected}
    observed = {lane.identity: lane for lane in original.lanes}
    keeps_rule = all(
        lane.identity in retried
        or (
            (prior := observed.get(lane.identity)) is not None
            and prior.status is ProviderStatus.NO_MATCH
        )
        for lane in plan.lanes
        if lane.kind is ProviderQueryKind.WORK and lane.title_basis is not None
    ) and not any(
        lane.kind is ProviderQueryKind.ASIN
        and lane.identity not in retried
        and lane.status is ProviderStatus.CANDIDATES
        for lane in original.lanes
    )
    return replace(
        plan,
        lanes=selected,
        corroborated_rule=plan.corroborated_rule and keeps_rule,
    )


def resolve_configured_retry(
    configuration: ApplicationConfiguration,
    connection_name: str,
    library_name: str,
    name: str,
    adapter: str,
    generation: int,
    *,
    retry_provider: Callable[
        [ProviderConnectionConfiguration, tuple[str, ...]], MetadataProvider
    ],
    google_burst_remaining: Callable[[], int | None] | None,
    retry_after_remaining: Callable[[str, str], int | None] | None = None,
) -> ConfiguredProviderRetry | None:
    """Resolve one recorded retry against the current configuration.

    None when its generation, connection, library or provider is no longer
    configured; a disabled provider refuses. `retry_provider` constructs the
    adapter from a provider connection and its audiobook marketplace order.
    """
    if generation != configuration.provider_recovery_generation:
        return None
    try:
        _, selected, _, configured = configuration.select(connection_name, library_name)
    except ConfigurationError:
        return None
    provider = next(
        (
            value
            for value in configured
            if value.name == name and value.adapter == adapter
        ),
        None,
    )
    if provider is None:
        return None
    if not provider.enabled:
        raise ProviderRetryDisabled("provider retry is disabled")

    def factory(
        value: ProviderConnectionConfiguration = provider,
    ) -> MetadataProvider:
        # The marketplace order is read from `configured` -- the provider
        # set this retry was resolved against -- so a retry never walks an
        # order the report it is succeeding did not.
        return retry_provider(
            value, audiobook_marketplaces(configured, selected.languages)
        )

    return ConfiguredProviderRetry(
        provider_binding(provider, factory),
        adapter,
        generation,
        google_burst_remaining=(
            google_burst_remaining if adapter == "google_books" else None
        ),
        quota_remaining=(
            None
            if retry_after_remaining is None
            else partial(retry_after_remaining, adapter, "quota_exhausted")
        ),
    )


__all__ = [
    "ConfiguredProviderRetry",
    "GenerateProviderRetrySuccessor",
    "ProviderRetryDisabled",
    "ProviderRetryResolver",
    "ProviderRetrySharedFailure",
    "ProviderRetrySuccessorError",
    "resolve_configured_retry",
]
