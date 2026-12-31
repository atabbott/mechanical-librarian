"""Draft-policy validation, impact projection, and proposal binding seams."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import cache, partial
from threading import RLock
from typing import TYPE_CHECKING, Final, Literal, Protocol

from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.review_cases import ReviewCaseError
from mechanical_librarian.domain import audiobook_decision_qualification
from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity,
)
from mechanical_librarian.domain.audiobook_decision_qualification import (
    F46_COVER_FILL_IDENTITY,
    qualified_policy_bases,
    written_audiobook_date,
)
from mechanical_librarian.domain.automatic_decision import (
    F19A_QUALIFICATION_MANIFEST_SHA256,
    F19A_QUALIFIED_POLICY_OPTIONS,
    AutomaticSafetyState,
    audiobook_split_held,
)
from mechanical_librarian.domain.automatic_refusal import AUTOMATIC_REFUSAL_TEXT
from mechanical_librarian.domain.cover_qualification_policy import (
    COVER_ELECTION_QUALIFICATION_MANIFEST_SHA256,
    cover_aware_qualified_policy_options,
)
from mechanical_librarian.domain.genre_list import GenreList, starter_genre_list
from mechanical_librarian.domain.level_proposal_set import live_proposal_set
from mechanical_librarian.domain.metadata_policy import (
    OPTION_CATALOGUE,
    MetadataPolicyError,
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    destinations_for,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalAssessment,
    ProposalSet,
    canonical_target_fields,
)
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.rich_metadata_preview import (
    RICH_PREVIEW_DESTINATIONS,
    RichFieldPreview,
    RichMetadataPreview,
    compile_rich_metadata_preview,
)
from mechanical_librarian.domain.rich_metadata_qualification import (
    F20_PASSING_AUTOMATIC_OPTIONS,
    F20_RICH_FIELDS,
    public_summary,
)
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from mechanical_librarian.domain.shadow_outcome import (
    CONFLICT_REASONS,
    ShadowFieldOutcome,
    ShadowOutcomeSet,
    rich_fields_left_to_owner,
)
from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

if TYPE_CHECKING:
    from mechanical_librarian.application.configuration import ApplicationConfiguration

MAX_SHADOW_SAMPLE_RESPONSE_BYTES = 1_048_576
PreviewOutcomeSampleSchemaVersion = Literal["preview-outcome-sample-v2"]
PREVIEW_OUTCOME_SAMPLE_SCHEMA: Final[PreviewOutcomeSampleSchemaVersion] = (
    "preview-outcome-sample-v2"
)


class MetadataPolicyApplicationError(RuntimeError):
    """A fixed, value-free draft policy failure."""


POLICY_CONTENTION_CONDITIONS = frozenset({"processing", "stale", "unqualified"})


class PolicyContentionError(MetadataReportError):
    """A policy seam refusing because the state it was given no longer holds.

    The seam below this application declares no error type, so contention used
    to be recognisable only by searching its message for a word. That made every
    rewording a silent change of control flow, and misread any unrelated failure
    whose message happened to contain one. The condition travels on the
    exception instead, drawn from a closed vocabulary, and the message stays
    free to say whatever reads best. It subclasses ``MetadataReportError`` so
    every caller that already matches the repository's error type still does.
    """

    def __init__(self, condition: str, message: str) -> None:
        if condition not in POLICY_CONTENTION_CONDITIONS:
            raise MetadataReportError("metadata policy contention is invalid")
        self.condition = condition
        super().__init__(message)


class PolicyDraftNotFoundError(MetadataReportError):
    """No policy has the identity asked for, which is not a store fault."""


def _storable_text(value: object) -> bool:
    """Text the store can hold: not empty, and with no lone surrogate."""
    if type(value) is not str or not value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


class AutomaticSafetyRepository(Protocol):
    """The narrow durable seam the owner-only safety controls depend upon."""

    def automatic_safety_state(self) -> AutomaticSafetyState: ...

    def set_automatic_safety_state(
        self, state: AutomaticSafetyState, updated_at: int
    ) -> None: ...

    def pause_automatic_safety(
        self, paused: bool, updated_at: int
    ) -> AutomaticSafetyState: ...

    def recover_automatic_safety(
        self, updated_at: int, category: str | None
    ) -> AutomaticSafetyState: ...


class AutomaticSafetyControls:
    """Owner-only durable pause/suspension controls; recovery is explicit.

    ``AutomaticSafetyRepository`` is a protocol with no declared error type, so
    neither the read nor the write below has an enumerable raisable set. Both
    handlers stay broad over it and report the same thing -- the durable safety
    state could not be established -- with the cause chained. Breadth is what
    keeps the control fail-closed: a caller that cannot read the state is never
    told automatic work is permitted.
    """

    def __init__(self, repository: AutomaticSafetyRepository) -> None:
        self._repository = repository

    def state(self) -> AutomaticSafetyState:
        try:
            return self._repository.automatic_safety_state()
        except Exception as error:
            raise MetadataPolicyApplicationError(
                "automatic safety is unavailable"
            ) from error

    def pause(self, paused: bool, updated_at: int) -> AutomaticSafetyState:
        try:
            return self._repository.pause_automatic_safety(paused, updated_at)
        except Exception as error:
            raise MetadataPolicyApplicationError(
                "automatic safety is unavailable"
            ) from error

    def suspend(
        self, reason: str, updated_at: int, category: str | None = None
    ) -> AutomaticSafetyState:
        if not _storable_text(reason) or not (
            category is None or _storable_text(category)
        ):
            raise MetadataPolicyApplicationError("automatic safety is invalid")
        current = self.state()
        categories = dict(current.category_suspensions)
        if category is None:
            result = AutomaticSafetyState(
                current.paused, reason, current.category_suspensions
            )
        else:
            categories[category] = reason
            result = AutomaticSafetyState(
                current.paused,
                current.global_suspension,
                tuple(sorted(categories.items())),
            )
        try:
            self._repository.set_automatic_safety_state(result, updated_at)
        except Exception as error:
            raise MetadataPolicyApplicationError(
                "automatic safety is unavailable"
            ) from error
        return result

    def recover(
        self, updated_at: int, category: str | None = None
    ) -> AutomaticSafetyState:
        try:
            return self._repository.recover_automatic_safety(updated_at, category)
        except Exception as error:
            raise MetadataPolicyApplicationError(
                "automatic safety is unavailable"
            ) from error


class CurrentPolicyResolutionRepository(Protocol):
    """The three durable reads and one bind current-policy resolution needs.

    An annotation only: the composition root passes the concrete repository, so
    nothing this object can also do is withheld from its other collaborators.
    """

    def current_resolved_metadata_policy(
        self, library: str
    ) -> ResolvedMetadataPolicy | None: ...

    def active_metadata_policy(self) -> str: ...

    def bind_metadata_policy_resolution(self, document: str) -> str: ...


def current_resolved_policy(
    configuration: ApplicationConfiguration,
    repository: CurrentPolicyResolutionRepository,
    library: str,
) -> ResolvedMetadataPolicy:
    """Reconcile the configured resolution with the durably bound one.

    Configuration is authoritative before the first bind and must agree with it
    afterwards, so a library whose override has drifted from its persisted
    resolution is a configuration failure rather than a silent re-resolution.
    """
    persisted = repository.current_resolved_metadata_policy(library)
    profile = MetadataPolicyProfile.from_data(
        json.loads(repository.active_metadata_policy())
    )
    configured = next(
        (value for value in configuration.libraries if value.name == library),
        None,
    )
    if configured is None:
        raise ReviewCaseError("configuration")
    configured_resolution = resolve_policy(profile, library, configured.policy_override)
    if persisted is not None:
        if persisted != configured_resolution:
            raise ReviewCaseError("configuration")
        return persisted
    bound_id = repository.bind_metadata_policy_resolution(
        configured_resolution.canonical_json
    )
    if bound_id != configured_resolution.resolved_id:
        raise ReviewCaseError("configuration")
    return configured_resolution


@dataclass(frozen=True, slots=True)
class PolicyPreviewCover:
    """What a sampled work's current cover comparison decided, without images.

    ``outcome`` is the measured stage's, or None when the comparison is stale,
    belongs to another report or predates the stage. ``fillable`` says a
    confirmed cover is recommended for a cover known to be empty, and
    ``replaceable`` that Automatic may put one in the current cover's place.
    """

    fetching: bool
    outcome: str | None
    reason: str | None
    fillable: bool
    replaceable: bool = False


@dataclass(frozen=True, slots=True)
class PolicyPreviewLibraryCapture:
    library: str
    resolution: ResolvedMetadataPolicy | None
    current_unapplied_count: int
    pairs: tuple[tuple[MetadataReport, ProposalSet], ...]
    # The Book matching level both policies fill empty fields from (#2899).
    level: WorkIdentityLevel
    # One per pair; none at all reads as no work having a comparison.
    covers: tuple[PolicyPreviewCover | None, ...] = ()
    # The library's current genre list, read in the preview's snapshot; both
    # policies read names through it, so the preview compares policies only.
    # None is the shipped list (#1347).
    genre_list: GenreList | None = None


@dataclass(frozen=True, slots=True)
class PolicyPreviewCapture:
    active: MetadataPolicyProfile
    generation: int
    libraries: tuple[PolicyPreviewLibraryCapture, ...]


@dataclass(frozen=True, slots=True)
class PolicyFieldComparison:
    active: RichFieldPreview
    draft: RichFieldPreview
    active_destination: str
    draft_destination: str
    changed: bool
    # The library field the row is about: one policy field can govern two.
    destination: str

    def to_data(self) -> dict[str, object]:
        return {
            "active": _side_data(self.active),
            "draft": _side_data(self.draft),
            "active_destination": self.active_destination,
            "draft_destination": self.draft_destination,
            "changed": self.changed,
            "destination": self.destination,
        }


def _side_data(side: RichFieldPreview) -> dict[str, object]:
    """One side of a comparison, with the review case's sentence for its reason.

    The preview reads the same table as the review case, so a refusal is worded
    once (#1819); a reason with no sentence there leaves the wording to the
    browser.
    """
    reason = side.reason
    return side.to_data() | {
        "refusal": None if reason is None else AUTOMATIC_REFUSAL_TEXT.get(reason)
    }


@dataclass(frozen=True, slots=True)
class PolicyCaseComparison:
    media_kind: str
    fields: tuple[PolicyFieldComparison, ...]

    def to_data(self) -> dict[str, object]:
        return {
            "media_kind": self.media_kind,
            "fields": [field.to_data() for field in self.fields],
        }


@dataclass(frozen=True, slots=True)
class LibraryPolicyImpact:
    library: str
    affected_categories: tuple[str, ...]
    current_unapplied_count: int
    resolved_policy_id: str
    cases: tuple[RichMetadataPreview, ...] = ()
    cases_total: int = 0
    cases_truncated: bool = False
    work_labels: tuple[str, ...] = ()
    comparisons: tuple[PolicyCaseComparison, ...] = ()


@dataclass(frozen=True, slots=True)
class PolicyPreview:
    profile_id: str
    active_policy_id: str
    active_generation: int
    validation: tuple[str, ...]
    libraries: tuple[LibraryPolicyImpact, ...]


MAX_RICH_PREVIEW_CASES = 20


@dataclass(frozen=True, slots=True)
class ProposalPolicyBinding:
    """Immutable association for a ProposalSet; it changes no evidence."""

    proposal_set_id: str
    resolved_policy_id: str


@dataclass(frozen=True, slots=True)
class PolicyTransition:
    transition_id: str
    from_policy_id: str
    to_policy_id: str
    generation: int
    state: str
    completed: int
    total: int
    failed: int
    acknowledged: bool
    # ``baseline`` is the generation the container was created with. The
    # transitions table declares ``generation INTEGER NOT NULL UNIQUE``, and
    # ``_create_schema`` seeds generation 1, so an owner activation producing a
    # generation-1 transition is impossible at the schema level rather than
    # merely unlikely. Without this the fresh container's seeded row was
    # indistinguishable from a completed owner activation, and the interface
    # reported one that never happened.
    origin: str = "activation"
    # Whether any per-work rows remain for this transition. They are derived,
    # so a regeneration removes them while the header keeps its counts; with
    # none left, a retry has no work to retry.
    items_present: bool = False


@dataclass(frozen=True, slots=True)
class PolicyActivation:
    active: MetadataPolicyProfile
    transition: PolicyTransition | None


class PolicyPreviewRepository(Protocol):
    """Every durable read the draft-policy impact projection performs.

    The read-only preview surface is composed against exactly this seam, so a
    store that implements it can serve a preview without reaching a member it
    does not have.
    """

    def capture_policy_preview(
        self,
        libraries: tuple[str, ...],
        limit: int,
        drafts: tuple[ResolvedMetadataPolicy, ...],
    ) -> PolicyPreviewCapture: ...


class PolicyImpactRepository(PolicyPreviewRepository, Protocol):
    def current_unapplied_count(self, library: str) -> int: ...

    def active_metadata_policy(self) -> str: ...

    def create_metadata_policy_draft(self, document: str) -> str: ...

    def get_metadata_policy_draft(self, policy_id: str) -> str: ...

    def activate_metadata_policy(
        self,
        policy_id: str,
        expected_active_policy_id: str,
        resolutions: tuple[tuple[str, str, str], ...],
        activated_at: int,
        *,
        expected_active_generation: int,
    ) -> PolicyTransition | None: ...

    def metadata_policy_transition(self) -> PolicyTransition | None: ...

    def retry_metadata_policy_transition(
        self, transition_id: str, retried_at: int
    ) -> PolicyTransition: ...

    def acknowledge_metadata_policy_transition(
        self, transition_id: str, acknowledged_at: int
    ) -> PolicyTransition: ...

    def current_resolved_policy_id(self, library: str) -> str: ...

    def current_resolved_metadata_policy(
        self, library: str
    ) -> ResolvedMetadataPolicy | None: ...

    def shadow_posture(self) -> str: ...

    def enter_shadow_preview(
        self, updated_at: int, libraries: tuple[str, ...]
    ) -> str: ...
    def activate_qualified_automatic(
        self, updated_at: int, libraries: tuple[str, ...] | None
    ) -> str: ...

    def list_shadow_sample(self, limit: int) -> tuple[tuple[str, int, bool], ...]: ...


# Why Automatic leaves a value it could name to the owner, in the stored
# outcome's own words. Replacing an ISBN that is not valid is held until its
# record exists (#2429).
_LEFT_TO_OWNER_REASONS: Final = frozenset(
    {
        "automatic_unqualified",
        "malformed_isbn_unqualified",
    }
)


def _cell(side: RichFieldPreview, setting: str) -> tuple[str, str | None]:
    """What the owner reads a policy doing to one field: what happens and the value.

    Every one of the fourteen fields is listed by this one rule (D3, D13): a
    row is a change when its two cells differ here, and two results that both
    leave the field alone are equal whatever their words. A value is compared
    as it is serialised, never by an identity that moves with the policy. The
    page's cells are built from the same reading.
    """
    desired = json.dumps(side.desired_value, default=list)
    offered = (
        side.outcome in {"projected", "suggested"}
        and desired != json.dumps(side.current_value, default=list)
        and (
            side.current_value not in (None, "") or side.desired_value not in (None, "")
        )
    )
    if side.field == "cover_order":
        return (
            ("write" if side.outcome == "projected" else "ask", desired)
            if offered
            else ("none", None)
        )
    # A value left to the owner, or a conflict left to them with none.
    if side.reason in _LEFT_TO_OWNER_REASONS or (
        side.outcome == "suggested" and side.desired_value in (None, "")
    ):
        return ("ask", desired if side.desired_value not in (None, "") else None)
    if offered:
        return (
            "ask" if side.outcome == "suggested" or setting == "ask" else "write",
            desired,
        )
    return (
        "ask"
        if side.reason == "target_state_unusable"
        or (side.outcome == "abstain" and side.reason == "ambiguous_evidence")
        else "none",
        None,
    )


# The fields the outcome compiler decides, each under the policy field that
# governs it. Narrators exist only on an audiobook.
_OUTCOME_DESTINATIONS: Final = (
    ("title", "title_layout"),
    ("authors", "contributor_names"),
    ("narrators", "contributor_names"),
    ("publishedDate", "date_precision"),
    ("publisher", "publisher_preference"),
    ("language", "language_rendering"),
)


def _outcomes(
    policy: ResolvedMetadataPolicy,
    generation: int,
    report: MetadataReport,
    proposal: ProposalSet,
    genre_list: GenreList,
) -> tuple[ShadowFieldOutcome, ...]:
    """One work's outcomes from the real in-memory pipeline. Nothing is stored."""
    case = ReviewCase.create(proposal, report)
    decisions = decide_shadow_packet(
        ShadowReviewPacket.create(case, proposal, report, include_policy_ignored=True)
    )
    return ShadowOutcomeSet.create(
        case,
        decisions,
        policy,
        generation,
        report,
        proposal,
        media_kind=case.media_kind,
        genre_list=genre_list,
    ).outcomes


# One work's outcomes under one policy, compiled when first asked for and once.
_WorkOutcomes = Callable[[], tuple[ShadowFieldOutcome, ...]]


def _outcome_fields(
    policy: ResolvedMetadataPolicy,
    work_outcomes: _WorkOutcomes,
    report: MetadataReport,
    proposal: ProposalSet,
    fields: tuple[tuple[str, str], ...],
) -> tuple[tuple[str, RichFieldPreview], ...]:
    """One work's title, contributor, date, publisher and language results.

    The real in-memory pipeline runs to the outcome set and stops there, as
    the level derivation does. Nothing is stored, and what admission binds or
    refuses afterwards is not previewed (ADR-0048), except that a title held
    back for its subtitle is left to the owner (#2846). A result is what the
    policy does, never the identity it does it under: a write is `projected`,
    a value left to the owner is `suggested`, and anything else is `no_op`.
    A conflict the owner must settle is `suggested` with no value and its
    reason. The current value is the canonical one the pipeline compares.
    """
    decided = work_outcomes()
    outcomes = {outcome.destination: outcome for outcome in decided}
    split_held = audiobook_split_held(decided)
    values = {
        alternative.alternative_id: alternative.value.to_data()["value"]
        for result in proposal.results
        for alternative in result.alternatives
    }
    targets = {
        destination.value: field
        for destination, field in canonical_target_fields(report.target.fields).items()
    }
    settings, options = dict(policy.destinations), dict(policy.options)
    previews = []
    for destination, field in fields:
        outcome, target = outcomes.get(destination), targets[destination]
        desired = (
            values.get(outcome.candidate_id or "")
            if outcome is not None
            and outcome.disposition in {"abstention", "candidate", "manual"}
            else None
        )
        if outcome is not None and outcome.disposition == "candidate":
            # What is written, which under Year is an audiobook's year (#2992).
            desired = written_audiobook_date(outcome.policy_option, desired)
        # Review asks the owner to settle a conflict even with no value chosen.
        conflict = (
            outcome is not None
            and outcome.candidate_id is None
            and outcome.disposition in {"conflict", "manual"}
            and outcome.reason_code in CONFLICT_REASONS
        )
        # A title Automatic would write but holds back for its subtitle (#2846).
        held = (
            split_held
            and destination == "title"
            and outcome is not None
            and outcome.disposition == "candidate"
        )
        asked = conflict or (
            desired is not None
            and outcome is not None
            and (outcome.disposition == "manual" or held)
        )
        previews.append(
            (
                destination,
                RichFieldPreview(
                    field,
                    options[field],
                    target.state.value,
                    target.to_data()["value"]
                    if target.state is TargetFieldState.VALUE
                    else None,
                    "suggested"
                    if asked
                    else "no_op"
                    if desired is None
                    else "projected",
                    desired,
                    "policy_ignored"
                    if settings[field] == "ignore"
                    else outcome.reason_code
                    if conflict and outcome is not None
                    else "automatic_unqualified"
                    if asked and settings[field] == "automatic" and not held
                    else None,
                ),
            )
        )
    return tuple(previews)


# What each measured stage that neither fills nor is ignored reads as.
_COVER_STAGES: Final[dict[str, tuple[str, str | None, str | None]]] = {
    "keep": ("no_op", "Current cover kept", "current_cover_kept"),
    "hold": ("no_op", "Current cover kept", None),
    "empty": ("no_op", None, "no_confirmed_candidates"),
    "replace": ("suggested", "Suggests a replacement", None),
    "suggest": ("suggested", "Suggests a replacement", None),
}


def _cover_field(
    policy: ResolvedMetadataPolicy,
    report: MetadataReport,
    cover: PolicyPreviewCover | None,
) -> RichFieldPreview:
    """A cover's result in words, from the comparison already made.

    Only the setting varies with a draft, so the stored stage answers both
    policies with no request and no image. A fill is written only for an
    ebook with a known-empty cover, and a replacement never over an
    audiobook's confirmed cover (#1418). Holds, earlier owner choices, posture
    and safety are live state the preview does not read. No reference,
    artifact id or digest is carried: the values are words.
    """
    setting = dict(policy.destinations)["cover_order"]
    target = next(
        field
        for field in report.target.fields
        if field.destination is TargetDestination.COVER
    )
    if cover is None:
        result: tuple[str, str | None, str | None] = (
            "not_previewed",
            None,
            "cover_not_compared",
        )
    elif cover.fetching:
        result = ("not_previewed", None, "provider_fetching")
    elif cover.outcome is None:
        result = ("not_previewed", None, "cover_compared_next_scan")
    elif setting not in {"automatic", "ask"}:
        result = ("no_op", None, "policy_ignored")
    elif cover.outcome == "fill":
        result = (
            ("projected", "Fills the empty cover", None)
            if setting == "automatic"
            and cover.fillable
            # An audiobook's empty cover is filled once the record names the
            # fill and the recording is admitted (#2992).
            and (
                report.audio is None
                or (
                    F46_COVER_FILL_IDENTITY
                    in audiobook_decision_qualification.F46_PASSING_AUTOMATIC_OPTIONS
                    and admitted_audiobook_identity(report)
                )
            )
            else ("suggested", "Suggests a confirmed cover", None)
        )
    elif setting == "automatic" and cover.replaceable:
        result = ("projected", "Replaces the current cover", cover.reason)
    else:
        outcome, words, reason = _COVER_STAGES[cover.outcome]
        result = (outcome, words, cover.reason or reason)
    return RichFieldPreview(
        "cover_order",
        dict(policy.options)["cover_order"],
        target.state.value,
        "Has a cover" if target.state is TargetFieldState.VALUE else None,
        *result,
    )


def _outcome_comparisons(
    policies: tuple[ResolvedMetadataPolicy, ResolvedMetadataPolicy],
    work_outcomes: tuple[_WorkOutcomes, _WorkOutcomes],
    report: MetadataReport,
    compiled: tuple[ProposalSet, ProposalSet],
    cover: PolicyPreviewCover | None,
    categories: tuple[str, ...],
) -> tuple[PolicyFieldComparison, ...]:
    """The fields the draft's changed rules govern beyond the rich eight.

    Only a field whose setting or option the draft changes for this library is
    listed, and an audiobook's title where the draft changes the subtitle it is
    split into (#2846).
    """
    split = report.audio is not None and any(
        dict(policy.options)["subtitle"] == "corroborated_split" for policy in policies
    )
    if split and "subtitle" in categories:
        categories = (*categories, "title_layout")
    fields = tuple(
        (destination, field)
        for destination, field in _OUTCOME_DESTINATIONS
        if field in categories
        and (destination != "narrators" or report.audio is not None)
    )
    sides = [
        (
            *(
                _outcome_fields(policy, outcomes, report, proposal, fields)
                if fields
                else ()
            ),
            *(
                (("cover", _cover_field(policy, report, cover)),)
                if "cover_order" in categories
                else ()
            ),
        )
        for policy, outcomes, proposal in zip(
            policies, work_outcomes, compiled, strict=True
        )
    ]
    settings = [dict(policy.destinations) for policy in policies]
    return tuple(
        PolicyFieldComparison(
            before,
            after,
            settings[0][before.field],
            settings[1][after.field],
            _cell(before, settings[0][before.field])
            != _cell(after, settings[1][after.field]),
            destination,
        )
        for (destination, before), (_, after) in zip(*sides, strict=True)
    )


def _kept_without_alternative(
    preview: RichMetadataPreview, proposal: ProposalSet
) -> RichMetadataPreview:
    """Read an abstention over sources that only repeat the current value as kept.

    A result left unresolved for another field's sake, such as a series kept
    while its title has no safe combination, abstains as ambiguous evidence
    even when every value offered is the current one. The review page says
    nothing about disagreement for such a field (#2012), so the preview reads
    it as the current value kept, the way Automatic reads it, and the field
    is not counted as affected. The compiled preview and stored outcomes are
    unchanged.
    """
    results = {result.destination: result for result in proposal.results}

    def owner_reading(field: RichFieldPreview) -> RichFieldPreview:
        result = results.get(RICH_PREVIEW_DESTINATIONS[field.field])
        if (
            field.outcome != "abstain"
            or field.reason != "ambiguous_evidence"
            or result is None
            or any(
                alternative.assessment is not ProposalAssessment.PRESERVES_TARGET
                for alternative in result.alternatives
            )
        ):
            return field
        return replace(
            field,
            outcome="no_op",
            desired_value=field.current_value,
            reason="target_preserved",
        )

    return replace(preview, fields=tuple(map(owner_reading, preview.fields)))


def _subtitle_split_held(
    preview: RichMetadataPreview,
    policy: ResolvedMetadataPolicy,
    work_outcomes: _WorkOutcomes,
    proposal: ProposalSet,
) -> bool:
    """Whether a split the subtitle would be filled from is held back (#2846).

    The outcomes are compiled only for a split Preview would show as written.
    """
    return (
        proposal.media_kind == "audiobook"
        and dict(policy.options)["subtitle"] == "corroborated_split"
        and dict(policy.destinations)["subtitle"] == "automatic"
        and any(
            field.field == "subtitle" and field.outcome == "projected"
            for field in preview.fields
        )
        and audiobook_split_held(work_outcomes())
    )


def _owner_reading(
    policy: ResolvedMetadataPolicy,
    work_outcomes: _WorkOutcomes,
    report: MetadataReport,
    proposal: ProposalSet,
    genre_list: GenreList,
) -> RichMetadataPreview:
    """One work's rich preview as the owner reads it.

    A change the stored outcome leaves to the owner is read as theirs, for its
    reason (#2231). Beside a recording only their link keeps, what stops
    Automatic is the link, so an offered change names no reason (#2220).
    """
    preview = compile_rich_metadata_preview(policy, report, proposal, genre_list)
    left = rich_fields_left_to_owner(preview, policy, report, proposal)
    if _subtitle_split_held(preview, policy, work_outcomes, proposal):
        left.setdefault("subtitle", "title_subtitle_split_held")
    return _kept_without_alternative(
        replace(
            preview,
            fields=tuple(
                replace(
                    field,
                    outcome="suggested",
                    reason=left[field.field]
                    if left[field.field] in _LEFT_TO_OWNER_REASONS
                    else None,
                )
                if field.field in left
                else field
                for field in preview.fields
            ),
        ),
        proposal,
    )


def _library_impact(
    captured: PolicyPreviewLibraryCapture,
    active: ResolvedMetadataPolicy,
    resolved: ResolvedMetadataPolicy,
    generation: int,
) -> LibraryPolicyImpact:
    count, pairs = captured.current_unapplied_count, captured.pairs
    genre_list = (
        starter_genre_list() if captured.genre_list is None else captured.genre_list
    )
    resolved_options = dict(resolved.options)
    resolved_destinations = dict(resolved.destinations)
    active_options = dict(active.options)
    active_destinations = dict(active.destinations)
    categories = tuple(
        field
        for field in OPTION_CATALOGUE
        if resolved_options[field] != active_options[field]
        or resolved_destinations[field] != active_destinations[field]
    )
    if type(count) is not int or count < len(pairs):
        raise MetadataPolicyApplicationError("policy preview is unavailable")
    # The stored pair proves exact-current lineage. Re-evaluate its
    # immutable report through the existing pure proposal compiler so
    # a changed draft receives a new exact policy binding without
    # mutating or retargeting the persisted proposal.
    if any(
        proposal.report_id != report.report_id
        or proposal.target_fingerprint != report.target.fingerprint
        for report, proposal in pairs
    ):
        raise MetadataPolicyApplicationError("policy preview is unavailable")
    # Compile each work once under each policy: the rich preview and the
    # outcome rows both read the same pair of pure proposal results.
    compiled_pairs = tuple(
        (
            live_proposal_set(
                report,
                active,
                captured.level,
                proposal.derived_epoch,
                genre_list,
            ),
            live_proposal_set(
                report,
                resolved,
                captured.level,
                proposal.derived_epoch,
                genre_list,
            ),
        )
        for report, proposal in pairs
    )
    # Shared by the rich preview and the outcome rows, so a work compiles its
    # outcomes at most once under each policy.
    work_outcomes = tuple(
        (
            cache(
                partial(_outcomes, active, generation, report, compiled[0], genre_list)
            ),
            cache(
                partial(
                    _outcomes, resolved, generation, report, compiled[1], genre_list
                )
            ),
        )
        for (report, _), compiled in zip(pairs, compiled_pairs, strict=True)
    )
    active_cases = tuple(
        _owner_reading(active, outcomes[0], report, compiled[0], genre_list)
        for (report, _), compiled, outcomes in zip(
            pairs, compiled_pairs, work_outcomes, strict=True
        )
    )
    cases = tuple(
        _owner_reading(resolved, outcomes[1], report, compiled[1], genre_list)
        for (report, _), compiled, outcomes in zip(
            pairs, compiled_pairs, work_outcomes, strict=True
        )
    )
    covers = captured.covers or (None,) * len(pairs)
    comparisons = tuple(
        PolicyCaseComparison(
            proposal.media_kind,
            (
                *(
                    PolicyFieldComparison(
                        before,
                        after,
                        settings[0][before.field],
                        settings[1][after.field],
                        _cell(before, settings[0][before.field])
                        != _cell(after, settings[1][after.field]),
                        RICH_PREVIEW_DESTINATIONS[before.field].value,
                    )
                    for before, after in zip(old.fields, new.fields, strict=True)
                ),
                *_outcome_comparisons(
                    (active, resolved), outcomes, report, compiled, cover, categories
                ),
            ),
        )
        for old, new, (report, proposal), compiled, cover, outcomes in zip(
            active_cases,
            cases,
            pairs,
            compiled_pairs,
            covers,
            work_outcomes,
            strict=True,
        )
        # Each policy's routing for this work's medium (#3059).
        for settings in (
            tuple(
                destinations_for(policy, proposal.media_kind)
                for policy in (active, resolved)
            ),
        )
    )
    return LibraryPolicyImpact(
        library=captured.library,
        affected_categories=categories,
        current_unapplied_count=count,
        resolved_policy_id=resolved.resolved_id,
        cases=cases,
        cases_total=count,
        cases_truncated=count > len(pairs),
        work_labels=tuple(
            report.target.current_title or "Untitled" for report, _ in pairs
        ),
        comparisons=comparisons,
    )


def preview_policy(
    profile: MetadataPolicyProfile,
    libraries: tuple[str, ...],
    overrides: dict[str, dict[str, object]],
    repository: PolicyPreviewRepository,
) -> PolicyPreview:
    if (
        type(profile) is not MetadataPolicyProfile
        or type(libraries) is not tuple
        or libraries != tuple(sorted(set(libraries)))
    ):
        raise MetadataPolicyApplicationError("policy preview is invalid")
    impacts: list[LibraryPolicyImpact] = []
    try:
        drafts = tuple(
            resolve_policy(profile, library, overrides.get(library))
            for library in libraries
        )
        capture = repository.capture_policy_preview(
            libraries, MAX_RICH_PREVIEW_CASES, drafts
        )
        active_profile = capture.active
        if (
            type(capture) is not PolicyPreviewCapture
            or type(capture.generation) is not int
            or capture.generation < 1
            or tuple(item.library for item in capture.libraries) != libraries
            or sum(len(item.pairs) for item in capture.libraries)
            > MAX_RICH_PREVIEW_CASES
        ):
            raise MetadataPolicyApplicationError("policy preview is unavailable")
        for captured, resolved in zip(capture.libraries, drafts, strict=True):
            library = captured.library
            configured_active = resolve_policy(
                active_profile, library, overrides.get(library)
            )
            active = captured.resolution or configured_active
            if (
                active.profile_id != active_profile.policy_id
                or active.library != library
            ):
                raise MetadataPolicyApplicationError("policy preview is unavailable")
            impacts.append(
                _library_impact(captured, active, resolved, capture.generation)
            )
    except MetadataPolicyApplicationError:
        raise
    except (MetadataPolicyError, Exception) as error:
        raise MetadataPolicyApplicationError("policy preview is unavailable") from error
    return PolicyPreview(
        profile.policy_id,
        active_profile.policy_id,
        capture.generation,
        (),
        tuple(impacts),
    )


def bind_proposal_policy(
    proposal_set_id: object, policy: ResolvedMetadataPolicy
) -> ProposalPolicyBinding:
    if (
        type(proposal_set_id) is not str
        or not proposal_set_id.startswith("proposal_set_")
        or len(proposal_set_id) != 77
        or type(policy) is not ResolvedMetadataPolicy
    ):
        raise MetadataPolicyApplicationError("proposal policy binding is invalid")
    return ProposalPolicyBinding(proposal_set_id, policy.resolved_id)


def require_named_libraries(libraries: tuple[str, ...]) -> tuple[str, ...]:
    """Accept only a sorted, unique, exact-`str` library tuple."""
    if (
        type(libraries) is not tuple
        or libraries != tuple(sorted(set(libraries)))
        or any(type(value) is not str for value in libraries)
    ):
        raise MetadataPolicyApplicationError("policy notebook is invalid")
    return libraries


def rich_qualification(profile: MetadataPolicyProfile) -> tuple[dict[str, object], ...]:
    """Expose the fixed public rich-field and cover terminal dispositions."""
    if type(profile) is not MetadataPolicyProfile:
        raise MetadataPolicyApplicationError("policy validation is invalid")
    retained = {
        (str(item["field"]), str(item["option"])): item for item in public_summary()
    }
    summaries = []
    for field, options in OPTION_CATALOGUE.items():
        for option in options:
            item = retained.get((field, option))
            if item is None:
                cover = field == "cover_order"
                available = (
                    cover or f"{field}:{option}" in F19A_QUALIFIED_POLICY_OPTIONS
                )
                item = {
                    "automatic_available": available,
                    "candidate_sha256": COVER_ELECTION_QUALIFICATION_MANIFEST_SHA256
                    if cover
                    else F19A_QUALIFICATION_MANIFEST_SHA256,
                    "disposition": "pass" if available else "not_qualified",
                    "field": field,
                    "option": option,
                }
            scope = (
                "none"
                if not item["automatic_available"]
                # A current language is respelled to its display name, never
                # replaced by another language (#1496).
                else "fill_or_respell"
                if field == "language_rendering"
                # Replace descriptive replaces a promotional subtitle (#2992).
                else "replace"
                if (field, option) == ("subtitle", "replace_descriptive")
                else "fill"
                # A cover is only filled: a current one is replaced by the
                # measured rules under their own identity (#1363).
                if field
                in {
                    "subtitle",
                    "description_fill",
                    "isbn_form",
                    "series",
                    "cover_order",
                }
                or option == "fill_empty"
                else "add"
                if option == "add"
                else "replace"
                if option == "replace"
                else "fill_or_replace"
            )
            summaries.append({**item, "operation_scope": scope})
    return tuple(summaries)


def audiobook_qualification(
    profile: MetadataPolicyProfile,
) -> tuple[dict[str, object], ...]:
    """Expose which audiobook tranches a published F46 record qualifies.

    Routing is one owner choice for the whole library, so the surface that
    offers Automatic has to be able to see an audiobook record: while the
    passing set is empty every tranche states itself unavailable, and
    publishing a record makes the same summary state the option routable with
    no further change here or above (#967).
    """
    if type(profile) is not MetadataPolicyProfile:
        raise MetadataPolicyApplicationError("policy validation is invalid")
    return audiobook_decision_qualification.public_summary()


def require_qualified_automatic(
    profile: MetadataPolicyProfile,
) -> MetadataPolicyProfile:
    """Allow Automatic intent only while it is separately qualified.

    Routing is one owner choice for the whole library, so an option an
    audiobook record qualifies becomes routable here. What that routing then
    does to an ebook is unchanged: only a recording acts under the audiobook
    identity, and an ebook under the same routing still needs the ebook
    envelope, which is why `asin` is exempted from the rich check and never
    added to it (#967).
    """
    if type(profile) is not MetadataPolicyProfile:
        raise MetadataPolicyApplicationError("policy validation is invalid")
    requested = {
        f"{field}:{option}"
        for field, option in profile.options
        if dict(profile.destinations)[field] == "automatic"
    }
    rich_requested = {
        f"{field}:{option}"
        for field, option in profile.options
        if field in F20_RICH_FIELDS and dict(profile.destinations)[field] == "automatic"
    } - qualified_policy_bases()
    if (
        requested and not requested.issubset(cover_aware_qualified_policy_options())
    ) or not rich_requested.issubset(F20_PASSING_AUTOMATIC_OPTIONS):
        raise MetadataPolicyApplicationError("policy automatic unqualified")
    return profile


class PolicyPreviewApplication:
    """The read-only draft-validation and impact-preview boundary.

    Composed for the `policy-preview` CLI over `PolicyPreviewRepository`
    alone, so no operation here can reach a member that contract does not
    name.
    """

    def __init__(
        self,
        repository: PolicyPreviewRepository,
        libraries: tuple[str, ...],
        overrides: dict[str, dict[str, object]],
    ) -> None:
        self._repository = repository
        self._libraries = require_named_libraries(libraries)
        self._overrides = overrides
        self._gate = RLock()

    rich_qualification = staticmethod(rich_qualification)

    def validate_policy(
        self, name: object, options: object, destinations: object
    ) -> MetadataPolicyProfile:
        candidate = MetadataPolicyProfile.create(name, options, destinations)
        with self._gate:
            return require_qualified_automatic(candidate)

    def preview_policy(
        self, name: object, options: object, destinations: object
    ) -> tuple[MetadataPolicyProfile, PolicyPreview]:
        candidate = self.validate_policy(name, options, destinations)
        with self._gate:
            return candidate, preview_policy(
                require_qualified_automatic(candidate),
                self._libraries,
                self._overrides,
                self._repository,
            )


class PolicyNotebook:
    """Read-only policy notebook plus immutable draft creation.

    Configuration supplies only named-library sparse overrides and is never
    written here. Activation is exact-draft and exact-resolution bound.

    ``PolicyImpactRepository`` is a protocol with no declared error type and
    several optional members this class probes with ``hasattr``, so no handler
    below can enumerate what its call may raise. Each stays broad and converts
    with the cause chained; where a body can choose a
    ``MetadataPolicyApplicationError`` of its own, that refusal is re-raised
    untouched ahead of the conversion so the code it chose keeps its identity,
    and the handlers without that clause are the ones whose body chooses none.
    Nothing in this class discards a failure or answers from a default after
    one. Where a body raises a bare ``ValueError``, it is that method's own
    guard against a posture or transition the seam is not permitted to return,
    and the broad handler is the guard's intended destination.
    """

    def __init__(
        self,
        repository: PolicyImpactRepository,
        libraries: tuple[str, ...],
        overrides: dict[str, dict[str, object]],
        *,
        settings_stored: bool = False,
    ) -> None:
        self._repository = repository
        self._libraries = require_named_libraries(libraries)
        self._overrides = overrides
        self._settings_stored = settings_stored

    def active(self) -> MetadataPolicyProfile:
        try:
            if not hasattr(self._repository, "active_metadata_policy"):
                return MetadataPolicyProfile.builtin()
            return MetadataPolicyProfile.from_data(
                json.loads(self._repository.active_metadata_policy())
            )
        except Exception as error:
            raise MetadataPolicyApplicationError(
                "active policy is unavailable"
            ) from error

    rich_qualification = staticmethod(rich_qualification)
    audiobook_qualification = staticmethod(audiobook_qualification)

    def validate(self, profile: MetadataPolicyProfile) -> MetadataPolicyProfile:
        return require_qualified_automatic(profile)

    def create(
        self, name: object, options: object, destinations: object
    ) -> MetadataPolicyProfile:
        try:
            profile = self.validate(
                MetadataPolicyProfile.create(name, options, destinations)
            )
            policy_id = self._repository.create_metadata_policy_draft(
                profile.canonical_json
            )
            if policy_id != profile.policy_id:
                raise MetadataPolicyApplicationError("policy draft is unavailable")
            return profile
        except MetadataPolicyApplicationError:
            raise
        except Exception as error:
            # The block spans domain validation and an undeclared draft write,
            # and neither names its refusals in a type this layer can match on,
            # so the qualification refusal is recognised by its message and
            # everything else is reported as an unavailable draft. Both keep
            # the cause chained; the message match only ever narrows the code.
            if "automatic intent is unqualified" in str(error):
                raise MetadataPolicyApplicationError(
                    "policy automatic unqualified"
                ) from error
            raise MetadataPolicyApplicationError(
                "policy draft is unavailable"
            ) from error

    def read(self, policy_id: object) -> MetadataPolicyProfile:
        if type(policy_id) is not str or not policy_id.startswith("policy_"):
            raise MetadataPolicyApplicationError("policy draft is not found")
        try:
            profile = MetadataPolicyProfile.from_data(
                json.loads(self._repository.get_metadata_policy_draft(policy_id))
            )
            if profile.policy_id != policy_id:
                raise MetadataPolicyApplicationError("policy draft is unavailable")
            return profile
        except MetadataPolicyApplicationError:
            raise
        except PolicyDraftNotFoundError as error:
            raise MetadataPolicyApplicationError("policy draft is not found") from error
        except Exception as error:
            raise MetadataPolicyApplicationError(
                "policy draft is unavailable"
            ) from error

    def preview(self, profile: MetadataPolicyProfile) -> PolicyPreview:
        return preview_policy(
            self.validate(profile),
            self._libraries,
            self._overrides,
            self._repository,
        )

    def shadow_state(self) -> dict[str, object]:
        try:
            posture = (
                self._repository.shadow_posture()
                if hasattr(self._repository, "shadow_posture")
                else "review"
            )
            if posture not in {"review", "preview", "automatic"}:
                raise ValueError
            return {
                "authority": "decision_only" if posture == "automatic" else "none",
                "can_leave_preview": False,
                "posture": posture,
                "schema_version": "preview-posture-v1",
            }
        except Exception as error:
            raise MetadataPolicyApplicationError(
                "shadow posture is unavailable"
            ) from error

    def confirm_automatic(self, updated_at: object) -> dict[str, object]:
        if type(updated_at) is not int or updated_at < 0:
            raise MetadataPolicyApplicationError("automatic posture is invalid")
        try:
            # A save can add a library while this runs, so stored settings name
            # the libraries themselves (#3048). Those of a file stand until the
            # next start, and a store beside it can hold an older list.
            if (
                self._repository.activate_qualified_automatic(
                    updated_at, None if self._settings_stored else self._libraries
                )
                != "automatic"
            ):
                raise ValueError
            return self.shadow_state()
        except MetadataPolicyApplicationError:
            # ``shadow_state`` runs after ``activate_qualified_automatic`` has
            # durably succeeded, and it raises ``shadow posture is unavailable``
            # of its own. Absorbing that into ``automatic posture is
            # unavailable`` told the caller the activation failed when it had
            # already happened and only the read-back did not, leaving no way to
            # tell the two apart. The refusal keeps its own identity, as it does
            # in ``enter_preview``.
            raise
        except Exception as error:
            raise MetadataPolicyApplicationError(
                "automatic posture is unavailable"
            ) from error

    def enter_preview(self, updated_at: object) -> dict[str, object]:
        if type(updated_at) is not int or updated_at < 0:
            raise MetadataPolicyApplicationError("shadow posture is invalid")
        try:
            if (
                self._repository.enter_shadow_preview(updated_at, self._libraries)
                != "preview"
            ):
                raise ValueError
            return self.shadow_state()
        except MetadataPolicyApplicationError:
            raise
        except PolicyContentionError as error:
            # Leaving Automatic reactivates the policy, which an activation
            # still being applied refuses; nothing changed (#2715).
            raise MetadataPolicyApplicationError(
                "policy transition is processing"
                if error.condition == "processing"
                else "shadow posture is unavailable"
            ) from error
        except Exception as error:
            raise MetadataPolicyApplicationError(
                "shadow posture is unavailable"
            ) from error

    def preview_leave(self) -> dict[str, object]:
        """Describe leaving Preview; this increment has no commit method."""
        active = self.active()
        impacts = []
        for library in self._libraries:
            resolved = resolve_policy(active, library, self._overrides.get(library))
            impacts.append(
                {
                    "affected_categories": sorted(
                        field
                        for field, destination in resolved.destinations
                        if destination == "automatic"
                    ),
                    "current_unapplied_count": self._repository.current_unapplied_count(
                        library
                    ),
                    "library": library,
                }
            )
        return {
            "authority": "none",
            "can_confirm": False,
            "confirmation_required": True,
            "libraries": impacts,
            "posture": self.shadow_state()["posture"],
            "requested_posture": "qualified_decision_only_unavailable",
            "schema_version": "preview-posture-leave-preview-v1",
        }

    def shadow_sample(self, limit: object = 20) -> dict[str, object]:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise MetadataPolicyApplicationError("shadow sample is invalid")
        try:
            items: list[dict[str, object]] = []
            none_decided = True
            for document, evaluated_at, decided in self._repository.list_shadow_sample(
                limit
            ):
                candidate = {
                    **ShadowOutcomeSet.from_json(document).to_data(),
                    "evaluated_at": evaluated_at,
                }
                bounded = {
                    "authority": "none",
                    "items": [*items, candidate],
                    "next_cursor": None,
                    "none_decided": none_decided and not decided,
                    "schema_version": PREVIEW_OUTCOME_SAMPLE_SCHEMA,
                }
                if (
                    len(
                        json.dumps(
                            bounded,
                            ensure_ascii=False,
                            separators=(",", ":"),
                            sort_keys=True,
                        ).encode("utf-8")
                    )
                    > MAX_SHADOW_SAMPLE_RESPONSE_BYTES
                ):
                    if not items:
                        raise ValueError
                    break
                items.append(candidate)
                # Automatic decides from these same results, so the sample says
                # whether any listed result's work was decided (#2612).
                none_decided = none_decided and not decided
            return {
                "authority": "none",
                "items": items,
                "next_cursor": None,
                "none_decided": none_decided,
                "schema_version": PREVIEW_OUTCOME_SAMPLE_SCHEMA,
            }
        except Exception as error:
            raise MetadataPolicyApplicationError(
                "shadow sample is unavailable"
            ) from error

    def activate(
        self,
        policy_id: object,
        expected_active_policy_id: object,
        activated_at: object,
        *,
        expected_active_generation: object,
    ) -> PolicyActivation:
        if (
            type(policy_id) is not str
            or type(expected_active_policy_id) is not str
            or type(expected_active_generation) is not int
            or expected_active_generation < 1
            or type(activated_at) is not int
            or activated_at < 0
        ):
            raise MetadataPolicyApplicationError("policy activation is invalid")
        profile = self.validate(self.read(policy_id))
        try:
            resolutions = tuple(
                (
                    library,
                    resolved.resolved_id,
                    resolved.canonical_json,
                )
                for library in self._libraries
                for resolved in (
                    resolve_policy(profile, library, self._overrides.get(library)),
                )
            )
            requested = {
                f"{category}:{dict(resolved.options)[category]}"
                for _, _, document in resolutions
                for resolved in (
                    ResolvedMetadataPolicy.from_data(json.loads(document)),
                )
                for category, destination in resolved.destinations
                if destination == "automatic"
            }
            if not requested.issubset(cover_aware_qualified_policy_options()):
                raise MetadataPolicyApplicationError("policy automatic unqualified")
            transition = self._repository.activate_metadata_policy(
                policy_id,
                expected_active_policy_id,
                resolutions,
                activated_at,
                expected_active_generation=expected_active_generation,
            )
            return PolicyActivation(profile, transition)
        except MetadataPolicyApplicationError:
            raise
        except PolicyContentionError as error:
            # The seam's three contention conditions are typed and closed, so
            # the branch a failure takes no longer depends on a word appearing
            # in a message. The wire codes below are unchanged, because the
            # transport reads them off this message.
            raise MetadataPolicyApplicationError(
                {
                    "processing": "policy transition is processing",
                    "stale": "policy activation is stale",
                    "unqualified": "policy activation is unqualified",
                }[error.condition]
            ) from error
        except Exception as error:
            # The block is wider than the activation seam: it resolves the
            # profile against every configured library and reopens each
            # resolution before the seam is reached, and a resolution that fails
            # lands here too. Contention is the only thing the seam names, and
            # it is matched above; everything else, a failed resolution
            # included, is honestly reported as an activation that is
            # unavailable. Both branches chain the cause, so no failure loses
            # its origin.
            raise MetadataPolicyApplicationError(
                "policy activation is unavailable"
            ) from error

    def transition(self) -> PolicyTransition | None:
        try:
            return self._repository.metadata_policy_transition()
        except Exception as error:
            raise MetadataPolicyApplicationError(
                "policy transition is unavailable"
            ) from error

    def retry(self, transition_id: object, retried_at: object) -> PolicyTransition:
        if (
            type(transition_id) is not str
            or type(retried_at) is not int
            or retried_at < 0
        ):
            raise MetadataPolicyApplicationError("policy transition is invalid")
        try:
            return self._repository.retry_metadata_policy_transition(
                transition_id, retried_at
            )
        except PolicyContentionError as error:
            # Same seam as ``activate``, and staleness is the only condition it
            # signals here. Any other condition would be a contention this retry
            # cannot act on, so it stays unavailable rather than borrowing a
            # staleness it cannot demonstrate.
            if error.condition == "stale":
                raise MetadataPolicyApplicationError(
                    "policy transition is stale"
                ) from error
            raise MetadataPolicyApplicationError(
                "policy transition is unavailable"
            ) from error
        except Exception as error:
            raise MetadataPolicyApplicationError(
                "policy transition is unavailable"
            ) from error

    def acknowledge(
        self, transition_id: object, acknowledged_at: object
    ) -> PolicyTransition:
        if (
            type(transition_id) is not str
            or type(acknowledged_at) is not int
            or acknowledged_at < 0
        ):
            raise MetadataPolicyApplicationError("policy transition is invalid")
        try:
            return self._repository.acknowledge_metadata_policy_transition(
                transition_id, acknowledged_at
            )
        except PolicyContentionError as error:
            # The change was replaced, never existed, or is still running, so
            # sending the same request again cannot succeed (#2579).
            raise MetadataPolicyApplicationError(
                "policy transition is processing"
                if error.condition == "processing"
                else "policy transition is stale"
            ) from error
        except Exception as error:
            raise MetadataPolicyApplicationError(
                "policy transition is unavailable"
            ) from error


__all__ = [
    "LibraryPolicyImpact",
    "MAX_SHADOW_SAMPLE_RESPONSE_BYTES",
    "MetadataPolicyApplicationError",
    "PolicyActivation",
    "PolicyImpactRepository",
    "PolicyNotebook",
    "PolicyPreview",
    "PolicyPreviewApplication",
    "PolicyPreviewRepository",
    "PolicyTransition",
    "ProposalPolicyBinding",
    "bind_proposal_policy",
    "preview_policy",
]
