"""Immutable, non-authoritative outcomes produced while policy is in Preview."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import InitVar, dataclass
from typing import Final, Literal, cast

from mechanical_librarian.domain import audiobook_decision_qualification
from mechanical_librarian.domain.audio_inspection import AudioInspectionField
from mechanical_librarian.domain.audiobook_corroboration import (
    owner_band_recordings,
    recording_identity_decides,
)
from mechanical_librarian.domain.contributor_display_qualification import (
    F38_CONTRIBUTOR_DISPLAY_POLICY_CATEGORY,
    F38_CONTRIBUTOR_DISPLAY_POLICY_OPTION,
)
from mechanical_librarian.domain.field_value_comparison import title_identity_key
from mechanical_librarian.domain.kindle_inspection import automatic_excluded_format
from mechanical_librarian.domain.metadata_policy import (
    OPTION_CATALOGUE,
    ResolvedMetadataPolicy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    FieldState,
    MetadataReport,
    TargetDestination,
    TargetField,
    TargetFieldState,
    canonical_texts,
    echoed_target_values,
)
from mechanical_librarian.domain.proposal_set import (
    CONTRIBUTOR_NAME_TURNED_ROUND_REASON,
    DECORATION_TIDY_TITLE_REASONS,
    EVIDENCE_LED_TITLE_REASON,
    MAX_BIBLIOGRAPHIC_COMBINATIONS,
    MEDIA_KINDS,
    PROVIDER_CONSENSUS_CONTRIBUTOR_DISPLAY_REASON,
    PROVIDER_CONSENSUS_TITLE_REASONS,
    LevelEvidence,
    ProposalSet,
    canonical_target_fields,
    level_evidence,
    level_fill_evidence,
    malformed_identifier,
    select_language_representation,
    strip_series_names,
    title_strip_series_label,
)
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.reviewer_decision_summary import owner_link_only
from mechanical_librarian.domain.rich_metadata_preview import (
    RICH_PREVIEW_DESTINATIONS,
    RichFieldPreview,
    RichMetadataPreview,
    compile_rich_metadata_preview,
    unaccepted_recording_genre_fill,
)
from mechanical_librarian.domain.rich_metadata_qualification import (
    F20_QUALIFICATION_CANDIDATE_SHA256,
    invalid_isbn_replacement_held,
)
from mechanical_librarian.domain.shadow_decision import (
    DECISION_POLICY_SHA256,
    DECISION_POLICY_VERSION,
    ShadowDecision,
    ShadowDecisionSet,
)
from mechanical_librarian.domain.shadow_review import MAX_CITATIONS
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

ShadowOutcomeSchemaVersion = Literal["shadow-outcome-set-v12"]
SHADOW_OUTCOME_SCHEMA: Final[ShadowOutcomeSchemaVersion] = "shadow-outcome-set-v12"
MAX_SHADOW_OUTCOME_BYTES = 1_048_576

_POLICY_CATEGORY_BY_DESTINATION = {
    "authors": "contributor_names",
    "narrators": "contributor_names",
    "language": "language_rendering",
    "publishedDate": "date_precision",
    "publisher": "publisher_preference",
    "title": "title_layout",
    "subtitle": "title_layout",
    "series": "series",
    "genres": "genres",
    "tags": "tags",
    "description": "description_fill",
    "isbn": "isbn_form",
    "cover": "cover_order",
    "asin": "asin",
    "explicit": "explicit",
}
_PROVIDER_CONSENSUS_TITLE_POLICY_CATEGORY = "title"
_PROVIDER_CONSENSUS_TITLE_POLICY_OPTION = "replace_target:provider_consensus_noise"
_DECORATION_TIDY_TITLE_POLICY_OPTION = "replace_target:decoration_tidy"
_NARRATORS_REPLACE_IDENTITY = "contributor_names:canonical:audiobook_narrators_replace"


def _audiobook_policy_options() -> dict[str, tuple[str, ...]]:
    """Group each F46 identity's audiobook option under its owner category.

    An identity is one existing category's option with an audiobook reason
    appended, so a recording's tranche is nameable here without the shipped
    `OPTION_CATALOGUE` -- and therefore every persisted profile -- changing at
    all (#967).
    """
    options: dict[str, tuple[str, ...]] = {}
    for identity in sorted(audiobook_decision_qualification.F46_AUDIOBOOK_IDENTITIES):
        category, option = identity.split(":", 1)
        options[category] = (*options.get(category, ()), option)
    return options


_AUDIOBOOK_POLICY_OPTIONS = _audiobook_policy_options()
_POLICY_OPTIONS_BY_CATEGORY = {
    **OPTION_CATALOGUE,
    **{
        category: (*OPTION_CATALOGUE[category], *options)
        for category, options in _AUDIOBOOK_POLICY_OPTIONS.items()
    },
    _PROVIDER_CONSENSUS_TITLE_POLICY_CATEGORY: (
        _PROVIDER_CONSENSUS_TITLE_POLICY_OPTION,
        _DECORATION_TIDY_TITLE_POLICY_OPTION,
        "replace_target:isbn_creator_supported",
    ),
    F38_CONTRIBUTOR_DISPLAY_POLICY_CATEGORY: (
        *OPTION_CATALOGUE[F38_CONTRIBUTOR_DISPLAY_POLICY_CATEGORY],
        *_AUDIOBOOK_POLICY_OPTIONS.get(F38_CONTRIBUTOR_DISPLAY_POLICY_CATEGORY, ()),
        F38_CONTRIBUTOR_DISPLAY_POLICY_OPTION,
    ),
}
_DISPOSITIONS = frozenset(
    {
        "abstention",
        "candidate",
        "conflict",
        "ignore",
        "keep_current",
        "manual",
        "unsupported",
    }
)
CONFLICT_REASONS = frozenset(
    {
        "ambiguous_eligible_actions",
        "bibliographic_combination_unresolved",
        "isbn_title_material_conflict",
    }
)
_ISBN_ELECTION_REASONS = frozenset(
    {
        "source_value_malformed_or_incomplete",
        "source_values_conflict",
        "source_value_insufficient_association",
        "source_unavailable",
        "source_value_absent",
    }
)
# What `proven_record` refuses for an empty series, description or genres
# field (#1311), beside each field's own reasons.
_PROVEN_RECORD_REFUSALS = (
    "target_work_contradicted",
    "candidate_language_differs",
    "source_translation_or_adaptation",
    "book_part_or_excerpt",
)
_PROVIDER_FAILURES = (
    "provider_failure_isbn",
    "provider_failure_work",
    "provider_failure_asin",
)
_RICH_REFUSAL_REASONS = {
    "subtitle": frozenset(
        {
            "no_candidate",
            "ambiguous_evidence",
            "atomic_bundle_unavailable",
            "corroborated_split_unavailable",
            "subtitle_local_corroboration_required",
            "subtitle_restates_series",
            "subtitle_segment_provider_dissent",
            "subtitle_segment_decorated_consensus",
        }
    ),
    "series": frozenset(
        {
            "no_candidate",
            "ambiguous_evidence",
            "series_membership_incomplete",
            "series_conflicting_membership",
            "series_provider_evidence_required",
            "series_several_offered",
            "series_provider_failure_isbn",
            "series_provider_failure_work",
            "series_provider_failure_asin",
            "target_work_applicability_unproved",
            "atomic_bundle_unavailable",
            *_PROVEN_RECORD_REFUSALS,
            "series_position_in_collection",
            "series_author_grouping",
        }
    ),
    "genres": frozenset(
        {
            "no_candidate",
            "ambiguous_evidence",
            "candidate_language_differs",
            "target_work_contradicted",
            "policy_option_unavailable",
            "target_projection_oversized",
            "target_work_applicability_unproved",
            *_PROVEN_RECORD_REFUSALS,
            *_PROVIDER_FAILURES,
        }
    ),
    "tags": frozenset(
        {
            "no_candidate",
            "ambiguous_evidence",
            "target_work_applicability_unproved",
            "policy_option_unavailable",
            "target_projection_oversized",
            "policy_off",
        }
    ),
    "description": frozenset(
        {
            "no_candidate",
            "ambiguous_evidence",
            "candidate_language_differs",
            "target_work_applicability_unproved",
            "description_quality_floor_not_met",
            "policy_option_unavailable",
            "option_evidence_unavailable",
            *_PROVEN_RECORD_REFUSALS,
            *_PROVIDER_FAILURES,
        }
    ),
    "isbn": _ISBN_ELECTION_REASONS
    | frozenset(
        {
            "no_candidate",
            "manifestation_verification_required",
            "policy_option_unavailable",
            "option_evidence_unavailable",
            # A replacement of an invalid ISBN, held until its own record
            # exists (#2429).
            "malformed_isbn_unqualified",
        }
    ),
    "asin": frozenset(
        {
            "no_candidate",
            "ambiguous_evidence",
            "policy_option_unavailable",
            "option_evidence_unavailable",
        }
    ),
    "explicit": frozenset({"explicit_unsupported"}),
}
_RICH_REFUSAL_REASONS = {
    destination: reasons | {"automatic_unqualified", "target_state_unusable"}
    for destination, reasons in _RICH_REFUSAL_REASONS.items()
}
_RICH_REASON_CODES = frozenset().union(*_RICH_REFUSAL_REASONS.values())
_REASON_CODES = _RICH_REASON_CODES | frozenset(
    {
        "ambiguous_eligible_actions",
        "bibliographic_combination_unresolved",
        "candidate_changes_script",
        "candidate_credit_prefixed",
        "candidate_promotional_title",
        "candidate_strips_marks",
        "evidence_sufficiency_manual",
        "insufficient_support",
        "isbn_title_material_conflict",
        "no_eligible_action",
        "owner_link_unqualified",
        "target_only_preservation",
        "unique_supported_candidate",
        "unique_supported_preservation",
        "unsupported_destination",
    }
)
_SETTLED_REASONS = {
    "projected": "unique_supported_candidate",
    "no_op": "unique_supported_preservation",
}
# The rule a would-admit note names when the owner-link gate abstained (#1477).
OWNER_LINK_WOULD_ADMIT_RULE: Final = "owner_link"


class ShadowOutcomeError(ValueError):
    """A persisted Preview outcome is outside the closed decision-only contract."""


def _canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _digest(value: object) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ShadowFieldOutcome:
    outcome_id: str
    proposal_id: str
    destination: str
    policy_category: str | None
    policy_option: str | None
    policy_destination: str
    disposition: str
    action_id: str
    candidate_id: str | None
    citation_ids: tuple[str, ...]
    combination_ids: tuple[str, ...]
    reason_code: str
    rule_id: str
    qualification_candidate_id: str
    # ADR-0092's would-admit note (#1477, S26): the alternative the ungated
    # engine selects, under the owner-link rule. It grants nothing.
    would_admit: str | None = None

    def _identity_data(self) -> dict[str, object]:
        return {
            **(
                {}
                if self.would_admit is None
                else {
                    "would_admit": {
                        "alternative_reference": self.would_admit,
                        "rule": OWNER_LINK_WOULD_ADMIT_RULE,
                    }
                }
            ),
            "action_id": self.action_id,
            "candidate_id": self.candidate_id,
            "citation_ids": list(self.citation_ids),
            "combination_ids": list(self.combination_ids),
            "destination": self.destination,
            "disposition": self.disposition,
            "policy_category": self.policy_category,
            "policy_destination": self.policy_destination,
            "policy_option": self.policy_option,
            "proposal_id": self.proposal_id,
            "qualification_candidate_id": self.qualification_candidate_id,
            "reason_code": self.reason_code,
            "rule_id": self.rule_id,
        }

    def __post_init__(self) -> None:
        expected_category = _POLICY_CATEGORY_BY_DESTINATION.get(self.destination)
        # The subtitle destination is governed by two policy categories: the
        # title_layout combination witness, and the independently qualified
        # subtitle fill. Exactly one of them owns the destination per set.
        if self.destination == "subtitle" and self.policy_category == "subtitle":
            expected_category = "subtitle"
        elif (
            self.destination == "title"
            and self.policy_category == _PROVIDER_CONSENSUS_TITLE_POLICY_CATEGORY
        ):
            expected_category = _PROVIDER_CONSENSUS_TITLE_POLICY_CATEGORY
        expected_disposition = (
            "ignore"
            if self.policy_destination == "ignore"
            else "manual"
            if self.policy_destination == "ask"
            else "unsupported"
            if self.policy_destination == "unsupported"
            else "candidate"
            if self.candidate_id is not None
            else "keep_current"
            if self.reason_code == "unique_supported_preservation"
            else "conflict"
            if self.reason_code in CONFLICT_REASONS
            else "unsupported"
            if self.reason_code == "unsupported_destination"
            else "abstention"
        )
        if (
            re.fullmatch(r"shadow_outcome_[0-9a-f]{64}", self.outcome_id) is None
            or re.fullmatch(r"review_proposal_[0-9a-f]{64}", self.proposal_id) is None
            or self.destination not in {value.value for value in TargetDestination}
            or self.policy_category != expected_category
            or (
                expected_category is None
                and (
                    self.destination != "series"
                    or self.policy_option is not None
                    or self.policy_destination != "unsupported"
                )
            )
            or (
                expected_category is not None
                and self.policy_option
                not in _POLICY_OPTIONS_BY_CATEGORY[expected_category]
            )
            or self.policy_destination
            not in {"ask", "automatic", "ignore", "unsupported"}
            or self.disposition not in _DISPOSITIONS
            or self.disposition != expected_disposition
            or re.fullmatch(r"action_[0-9a-f]{64}", self.action_id) is None
            or (
                self.candidate_id is not None
                and (
                    type(self.candidate_id) is not str
                    or re.fullmatch(r"alternative_[0-9a-f]{64}", self.candidate_id)
                    is None
                )
            )
            or re.fullmatch(r"shadow_rule_[0-9a-f]{64}", self.rule_id) is None
            or re.fullmatch(
                r"qualification_candidate_[0-9a-f]{64}",
                self.qualification_candidate_id,
            )
            is None
            or self.citation_ids != tuple(sorted(set(self.citation_ids)))
            or self.combination_ids != tuple(sorted(set(self.combination_ids)))
            or len(self.citation_ids) > MAX_CITATIONS
            or len(self.combination_ids) > MAX_BIBLIOGRAPHIC_COMBINATIONS
            or any(
                type(value) is not str
                or re.fullmatch(r"[a-z][a-z0-9_-]{0,63}_[0-9a-f]{64}", value) is None
                for value in self.citation_ids
            )
            or any(
                type(value) is not str
                or re.fullmatch(r"bibliographic_combination_[0-9a-f]{64}", value)
                is None
                for value in self.combination_ids
            )
            or self.reason_code not in _REASON_CODES
            or (self.would_admit is not None)
            != (self.reason_code == "owner_link_unqualified")
            or (
                self.would_admit is not None
                and (
                    type(self.would_admit) is not str
                    or re.fullmatch(r"alternative_[0-9a-f]{64}", self.would_admit)
                    is None
                    or self.candidate_id is not None
                )
            )
            or (
                self.reason_code in _RICH_REASON_CODES
                and (
                    self.reason_code
                    not in _RICH_REFUSAL_REASONS.get(self.destination, ())
                    or (
                        self.destination == "subtitle"
                        and self.policy_category != "subtitle"
                    )
                    or self.policy_destination not in {"automatic", "ask"}
                    or self.disposition not in {"abstention", "manual"}
                )
            )
            or self.outcome_id != "shadow_outcome_" + _digest(self._identity_data())
        ):
            raise ShadowOutcomeError("shadow field outcome is invalid")

    def to_data(self) -> dict[str, object]:
        return {"outcome_id": self.outcome_id, **self._identity_data()}


def _audiobook_policy_identity(
    destination: str,
    category: object,
    option: object,
    current: object,
    desired: object,
) -> str | None:
    """Name only the qualification matching the actual bound field effect."""
    if type(category) is not str or type(option) is not str:
        return None
    return audiobook_decision_qualification.identity_for_effect(
        destination, category, option, current, desired
    )


def _audiobook_destination(identity: str | None, policy_destination: str) -> str:
    """Route a recording to the owner unless a record qualifies its identity.

    Beside a recording only the owner's band keeps, callers pass an identity
    only for a value withheld as the link's alone, so nothing is automatic
    (#2220).

    Ignore, Ask and unsupported are the owner's own routing and stay exactly as
    resolved; only Automatic is withdrawn, so an unqualified recording reaches
    the owner as `ask`/`manual` and never as a minting error (#967).
    """
    if policy_destination != "automatic":
        return policy_destination
    passing = audiobook_decision_qualification.F46_PASSING_AUTOMATIC_OPTIONS
    return "automatic" if identity is not None and identity in passing else "ask"


def _kindle_destination(report: MetadataReport, policy_destination: str) -> str:
    """Leave every change to an AZW3 or MOBI work to the owner (#751).

    These works are outside the qualified automatic matrix until the owner
    has run their qualification (#1482), so Automatic is withdrawn to Ask as
    it is for an unqualified recording; every other routing stays as
    resolved.
    """
    if policy_destination == "automatic" and automatic_excluded_format(
        report.file.format
    ):
        return "ask"
    return policy_destination


def _withdrawn_audiobook_identity(
    identity: str | None,
    carried_subtitle: object,
    current: object,
    desired: object,
    report: MetadataReport,
    proposal: ProposalSet,
    *,
    series_preserved: bool,
) -> bool:
    """Whether a qualified recording effect must reach the owner instead.

    Both guards only withdraw an identity, so the field is asked and never
    gains authority: a title replacement, in a combination or not, that deletes
    a series label while the same outcome set leaves the series unpopulated
    and unfilled, and a narrator replacement whose cast shares nobody with the
    recording's own file credits (#1252). The paired layout, whose elected
    subtitle fill is the removed segment, moves the label and keeps it.
    """
    if identity is None:
        return False
    if identity.endswith(":audiobook_title_replace"):
        removed = title_strip_series_label(
            current, desired, strip_series_names(report, proposal)
        )
        return not (
            removed is None
            or series_preserved
            or (
                type(carried_subtitle) is str
                and title_identity_key(carried_subtitle) == title_identity_key(removed)
            )
        )
    if identity == _NARRATORS_REPLACE_IDENTITY and type(desired) in {list, tuple}:
        # An `.opf` or `.nfo` narrator withheld as Audiobookshelf's record
        # echoed back still guards: the guard only refuses, so it reads the
        # target's narrators in its place, as it read the claim before (#1481).
        local = tuple(
            claim.canonical
            for claim in report.local_claims
            if claim.kind is ClaimKind.CONTRIBUTOR
            and claim.role == "narrator"
            and claim.state is FieldState.VALID
            and claim.canonical is not None
        ) + echoed_target_values(
            report.audio, report.target.fields, AudioInspectionField.CONTRIBUTOR
        )
        return audiobook_decision_qualification.narrator_cast_disjoint(
            local, tuple(cast("list[str]", desired))
        )
    return False


def _rich_field_decision(
    preview: RichFieldPreview,
    *,
    category: str,
    destination: str,
    policy_destination: str,
    option: str,
    requested_destination: str | None,
    link_only: bool,
    owner_band: bool,
) -> tuple[str, str, str | None, str | None]:
    """A rich field's disposition, reason, candidate and would-admit note.

    The policy preview reads the same answer, so it never shows a write the
    stored outcome leaves to the owner (#2231).
    """
    candidate_id = (
        preview.source_candidate_id if preview.outcome == "projected" else None
    )
    # Shadow-first (#1477, S26): a value only records the owner's link or its
    # anchor reached decides nothing automatically. The owner may still choose
    # it; ADR-0092's note names it.
    would_admit = None
    if link_only and policy_destination == "automatic" and candidate_id is not None:
        would_admit, candidate_id = candidate_id, None
    # Replacing a current ISBN that is not valid waits for its own
    # qualification record: until then Automatic abstains and says why, and the
    # owner may still choose it. It says so even where a recording's own
    # tranche already leaves it to the owner (ADR-0080 amendment, #2429).
    held = (
        destination == "isbn"
        and (requested_destination or policy_destination) == "automatic"
        and candidate_id is not None
        and preview.target_state == TargetFieldState.VALUE.value
        and type(preview.current_value) is str
        and malformed_identifier(
            TargetField(
                TargetDestination.ISBN,
                TargetFieldState.VALUE,
                preview.current_value,
            )
        )
        and invalid_isbn_replacement_held()
    )
    if held and policy_destination == "automatic":
        candidate_id = None
    disposition = (
        "ignore"
        if policy_destination == "ignore"
        else "manual"
        if policy_destination == "ask"
        else "unsupported"
        if policy_destination == "unsupported"
        else "candidate"
        if candidate_id is not None
        else "keep_current"
        if preview.outcome == "no_op"
        else "abstention"
    )
    reason_code = (
        "unique_supported_candidate"
        if disposition == "candidate"
        else "unique_supported_preservation"
        if disposition == "keep_current"
        else "unsupported_destination"
        if disposition == "unsupported"
        else "no_eligible_action"
    )
    if would_admit is not None:
        reason_code = "owner_link_unqualified"
    elif held:
        reason_code = "malformed_isbn_unqualified"
    elif (
        (requested_destination or policy_destination) == "automatic"
        and disposition in {"abstention", "manual"}
        and preview.reason in _RICH_REFUSAL_REASONS[destination]
    ):
        reason_code = preview.reason
    elif requested_destination == "automatic" and policy_destination == "ask":
        # Where Automatic is offered for the change and only the owner's link
        # stops it, the settled value keeps its reason, as a decision's does
        # (#2220).
        reason_code = (
            _SETTLED_REASONS.get(preview.outcome, reason_code)
            if owner_band
            and f"{category}:{option}"
            in audiobook_decision_qualification.F46_PASSING_AUTOMATIC_OPTIONS
            else "automatic_unqualified"
        )
    return disposition, reason_code, candidate_id, would_admit


def _rich_field_outcome(
    preview: RichFieldPreview,
    *,
    category: str,
    destination: str,
    policy_destination: str,
    proposal_id: str,
    catalogue_sha256: str,
    policy_option: str | None = None,
    requested_destination: str | None = None,
    link_only: bool = False,
    owner_band: bool = False,
) -> ShadowFieldOutcome:
    # The acting option is the preview's own unless a recording's tranche
    # identity is the one governing this destination.
    option = preview.option if policy_option is None else policy_option
    disposition, reason_code, candidate_id, would_admit = _rich_field_decision(
        preview,
        category=category,
        destination=destination,
        policy_destination=policy_destination,
        option=option,
        requested_destination=requested_destination,
        link_only=link_only,
        owner_band=owner_band,
    )
    action_id = "action_" + _digest(
        {
            "candidate_id": candidate_id,
            "destination": destination,
            "manifest_sha256": F20_QUALIFICATION_CANDIDATE_SHA256,
            "option": preview.option,
            "outcome": preview.outcome,
            "proposal_id": proposal_id,
        }
    )
    rule_id = "shadow_rule_" + _digest(
        {
            "category": category,
            "decision_policy_sha256": DECISION_POLICY_SHA256,
            "decision_policy_version": DECISION_POLICY_VERSION,
            "destination": policy_destination,
            "option": option,
        }
    )
    citation_ids = tuple(sorted(preview.source_evidence_references))
    combination_ids = tuple(sorted(preview.source_combination_ids))
    qualification_candidate_id = "qualification_candidate_" + _digest(
        {
            "action_id": action_id,
            "candidate_id": candidate_id,
            "catalogue_sha256": catalogue_sha256,
            "citation_ids": list(citation_ids),
            "combination_ids": list(combination_ids),
            "rule_id": rule_id,
        }
    )
    field_data = {
        "action_id": action_id,
        "candidate_id": candidate_id,
        "citation_ids": list(citation_ids),
        "combination_ids": list(combination_ids),
        "destination": destination,
        "disposition": disposition,
        "policy_category": category,
        "policy_destination": policy_destination,
        "policy_option": option,
        "proposal_id": proposal_id,
        "qualification_candidate_id": qualification_candidate_id,
        "reason_code": reason_code,
        "rule_id": rule_id,
        **(
            {}
            if would_admit is None
            else {
                "would_admit": {
                    "alternative_reference": would_admit,
                    "rule": OWNER_LINK_WOULD_ADMIT_RULE,
                }
            }
        ),
    }
    return ShadowFieldOutcome(
        "shadow_outcome_" + _digest(field_data),
        proposal_id,
        destination,
        category,
        option,
        policy_destination,
        disposition,
        action_id,
        candidate_id,
        citation_ids,
        combination_ids,
        reason_code,
        rule_id,
        qualification_candidate_id,
        would_admit,
    )


@dataclass(frozen=True, slots=True)
class _ReasonRoutedProposals:
    """Proposals a single title or contributor reason re-routes."""

    independent_title: frozenset[str]
    provider_consensus_title: frozenset[str]
    decoration_tidy_title: frozenset[str]
    provider_consensus_contributor_display: frozenset[str]
    contributor_turned_round: frozenset[str]


def _reason_routed_proposals(case: ReviewCase) -> _ReasonRoutedProposals:
    """Which proposals a single reason routes to a non-default category."""
    provider_consensus_contributor_display_proposals: set[str] = set()
    provider_consensus_title_proposals: set[str] = set()
    decoration_tidy_title_proposals: set[str] = set()
    independent_title_proposals: set[str] = set()
    contributor_turned_round_proposals: set[str] = set()
    for value in case.proposals:
        result = cast("dict[str, object]", value["result"])
        reasons = result["reasons"]
        if value["destination"] == "title" and reasons == [EVIDENCE_LED_TITLE_REASON]:
            independent_title_proposals.add(cast("str", value["proposal_id"]))
        if (
            value["destination"] == "title"
            and type(reasons) is list
            and len(reasons) == 1
            and reasons[0] in PROVIDER_CONSENSUS_TITLE_REASONS
        ):
            provider_consensus_title_proposals.add(cast("str", value["proposal_id"]))
        if (
            value["destination"] == "title"
            and type(reasons) is list
            and len(reasons) == 1
            and reasons[0] in DECORATION_TIDY_TITLE_REASONS
        ):
            decoration_tidy_title_proposals.add(cast("str", value["proposal_id"]))
        if (
            value["destination"] in {"authors", "narrators"}
            and type(reasons) is list
            and reasons == [PROVIDER_CONSENSUS_CONTRIBUTOR_DISPLAY_REASON]
        ):
            provider_consensus_contributor_display_proposals.add(
                cast("str", value["proposal_id"])
            )
        if value["destination"] == "authors" and reasons == [
            CONTRIBUTOR_NAME_TURNED_ROUND_REASON
        ]:
            contributor_turned_round_proposals.add(cast("str", value["proposal_id"]))
    return _ReasonRoutedProposals(
        independent_title=frozenset(independent_title_proposals),
        provider_consensus_title=frozenset(provider_consensus_title_proposals),
        decoration_tidy_title=frozenset(decoration_tidy_title_proposals),
        provider_consensus_contributor_display=frozenset(
            provider_consensus_contributor_display_proposals
        ),
        contributor_turned_round=frozenset(contributor_turned_round_proposals),
    )


@dataclass(frozen=True, slots=True)
class _RichRouting:
    """The rich routing settled before any decision is projected (#1252)."""

    rich_destinations: set[str]
    rich: dict[str, RichFieldPreview]
    rich_fields: tuple[tuple[str, str], ...]
    rich_routes: dict[str, tuple[str, str | None]]
    series_preserved: bool
    carried_subtitle: object
    # Rich categories whose projected value cites only records the owner's
    # link or its anchor reached (#1477, S26).
    link_only: frozenset[str] = frozenset()
    # Whether only the owner's running-time band keeps a recording (#2220).
    owner_band: bool = False


def _current_values(report: MetadataReport) -> dict[str, object]:
    """The canonical current value of each destination, by name."""
    return {
        key.value: value.to_data()["value"]
        if value.state is TargetFieldState.VALUE
        else None
        for key, value in canonical_target_fields(report.target.fields).items()
    }


def _unaccepted_recording_genres(
    report: MetadataReport,
    option: str,
    preview: RichFieldPreview,
    level: LevelEvidence | None,
) -> bool:
    """Whether the genre fill beside an unaccepted recording is this value's."""
    fill = unaccepted_recording_genre_fill(report, option, level)
    return fill is not None and fill.alternative_id == preview.source_candidate_id


def _rich_routing(
    preview: RichMetadataPreview,
    report: MetadataReport,
    proposal: ProposalSet,
    *,
    destinations: dict[str, str],
    options: dict[str, str],
    current_values: dict[str, object],
    media_kind: str,
    work_identity_level: WorkIdentityLevel = WorkIdentityLevel.IDENTIFIER,
) -> _RichRouting:
    # The rich projection owns these destinations end to end, so the
    # deterministic decision policy's answer for them is not read at all.
    # A recording's ASIN joins them: its tranche is projected from the
    # retained gate-corroborated alternative, never from a decision policy
    # that does not support the destination (#967).
    rich_destinations = {"series", "genres", "tags", "description", "isbn"}
    if media_kind == "audiobook":
        rich_destinations = rich_destinations | {"asin", "explicit"}
    rich = {value.field: value for value in preview.fields}
    # Each rich destination's routing is settled before any decision is
    # projected, because a recording's title strip reads whether the same
    # outcome set elects a series fill (#1252).
    rich_fields = (
        ("series", "series"),
        ("genres", "genres"),
        ("tags", "tags"),
        ("description_fill", "description"),
        ("isbn_form", "isbn"),
        *(
            (("asin", "asin"), ("explicit", "explicit"))
            if media_kind == "audiobook"
            else ()
        ),
    )
    # A projected value is left to the owner when it cites only records the
    # link reached, or when a member of its list only they support (#2331).
    link_only = frozenset(
        category
        for category, value in rich.items()
        if value.outcome == "projected"
        and owner_link_only(
            report,
            value.source_evidence_references,
            RICH_PREVIEW_DESTINATIONS[category],
            value.desired_value,
            value.current_value,
        )
    )
    # Beside a recording only the owner's band keeps, a rich value is asked,
    # except one only the link reached: that keeps its route, and
    # `_rich_field_decision` withholds it naming the link (#2220).
    owner_band = bool(owner_band_recordings(report))
    level = level_evidence(report, work_identity_level)
    rich_routes: dict[str, tuple[str, str | None]] = {}
    for rich_category, rich_field in rich_fields:
        rich_destination = destinations[rich_category]
        rich_option: str | None = None
        if media_kind == "audiobook":
            identity = _audiobook_policy_identity(
                rich_field,
                rich_category,
                options[rich_category],
                current_values[rich_field],
                rich[rich_category].desired_value,
            )
            rich_destination = _audiobook_destination(
                identity
                if recording_identity_decides(report)
                or (owner_band and rich_category in link_only)
                or (
                    rich_category == "genres"
                    and _unaccepted_recording_genres(
                        report,
                        options["genres"],
                        rich["genres"],
                        level
                        or level_fill_evidence(
                            report, proposal, TargetDestination.GENRES
                        ),
                    )
                )
                else None,
                rich_destination,
            )
            rich_option = None if identity is None else identity.split(":", 1)[1]
        rich_destination = _kindle_destination(report, rich_destination)
        rich_routes[rich_category] = (rich_destination, rich_option)
    series_preserved = bool(current_values["series"]) or (
        rich_routes["series"][0] == "automatic"
        and rich["series"].outcome == "projected"
        and rich["series"].source_candidate_id is not None
    )
    # A paired layout moves a stripped title segment into the subtitle fill
    # the same outcome set elects, so that segment is carried, not deleted.
    split_subtitle = (
        rich["subtitle"].desired_value.get("subtitle")
        if options["subtitle"] == "corroborated_split"
        and type(rich["subtitle"].desired_value) is dict
        else rich["subtitle"].desired_value
    )
    subtitle_identity = (
        _audiobook_policy_identity(
            "subtitle",
            "subtitle",
            options["subtitle"],
            current_values["subtitle"],
            split_subtitle,
        )
        if media_kind == "audiobook"
        else None
    )
    subtitle_destination = destinations["subtitle"]
    if media_kind == "audiobook":
        subtitle_destination = _audiobook_destination(
            subtitle_identity if not owner_band or "subtitle" in link_only else None,
            subtitle_destination,
        )
    subtitle_destination = _kindle_destination(report, subtitle_destination)
    rich_routes["subtitle"] = (
        subtitle_destination,
        None if subtitle_identity is None else subtitle_identity.split(":", 1)[1],
    )
    carried_subtitle = (
        split_subtitle
        if options["subtitle"] == "corroborated_split"
        and rich["subtitle"].outcome == "projected"
        and subtitle_destination == "automatic"
        else None
    )
    return _RichRouting(
        rich_destinations=rich_destinations,
        rich=rich,
        rich_fields=rich_fields,
        rich_routes=rich_routes,
        series_preserved=series_preserved,
        carried_subtitle=carried_subtitle,
        link_only=link_only,
        owner_band=owner_band,
    )


def rich_fields_left_to_owner(
    preview: RichMetadataPreview,
    policy: ResolvedMetadataPolicy,
    report: MetadataReport,
    proposal: ProposalSet,
) -> dict[str, str]:
    """The changes a rich preview projects that Automatic leaves to the owner.

    Each is named by policy category with the reason its stored outcome
    records, so a policy preview shows what Automatic will do (#2231).
    """
    destinations, options = dict(policy.destinations), dict(policy.options)
    routing = _rich_routing(
        preview,
        report,
        proposal,
        destinations=destinations,
        options=options,
        current_values=_current_values(report),
        media_kind=proposal.media_kind,
    )
    left: dict[str, str] = {}
    for category, destination in (*routing.rich_fields, ("subtitle", "subtitle")):
        field = routing.rich[category]
        if field.outcome != "projected" or destinations[category] != "automatic":
            continue
        route, option = routing.rich_routes[category]
        disposition, reason_code, *_ = _rich_field_decision(
            field,
            category=category,
            destination=destination,
            policy_destination=route,
            option=field.option if option is None else option,
            requested_destination="automatic",
            link_only=category in routing.link_only,
            owner_band=routing.owner_band,
        )
        if disposition != "candidate":
            left[category] = reason_code
    return left


def _decision_policy_route(
    decision: ShadowDecision,
    *,
    routed: _ReasonRoutedProposals,
    routing: _RichRouting,
    destinations: dict[str, str],
    options: dict[str, str],
    current_values: dict[str, object],
    report: MetadataReport,
    proposal: ProposalSet,
    media_kind: str,
) -> tuple[str | None, str | None, str]:
    """The governing policy category, option and destination for a decision."""
    category: str | None = _POLICY_CATEGORY_BY_DESTINATION.get(decision.destination)
    policy_option: str | None
    if decision.proposal_id in routed.independent_title:
        category = "title"
        policy_destination = destinations["title_layout"]
        policy_option = "replace_target:isbn_creator_supported"
    elif decision.proposal_id in routed.provider_consensus_title:
        category = _PROVIDER_CONSENSUS_TITLE_POLICY_CATEGORY
        policy_destination = destinations["title_layout"]
        policy_option = _PROVIDER_CONSENSUS_TITLE_POLICY_OPTION
    elif decision.proposal_id in routed.decoration_tidy_title:
        category = _PROVIDER_CONSENSUS_TITLE_POLICY_CATEGORY
        policy_destination = destinations["title_layout"]
        policy_option = _DECORATION_TIDY_TITLE_POLICY_OPTION
    elif decision.proposal_id in routed.provider_consensus_contributor_display:
        policy_destination = destinations["contributor_names"]
        policy_option = options["contributor_names"]
        if policy_option == "canonical":
            category = F38_CONTRIBUTOR_DISPLAY_POLICY_CATEGORY
            policy_option = F38_CONTRIBUTOR_DISPLAY_POLICY_OPTION
        else:
            policy_destination = "ask"
    elif decision.proposal_id in routed.contributor_turned_round:
        # A turned-round name writes under the owner's own contributor option;
        # Preserve keeps every name as it is written, so it asks (#2250).
        policy_option = options["contributor_names"]
        policy_destination = (
            destinations["contributor_names"] if policy_option == "canonical" else "ask"
        )
    else:
        policy_destination = (
            "unsupported" if category is None else destinations[category]
        )
        policy_option = None if category is None else options[category]
    if media_kind == "audiobook":
        category = _POLICY_CATEGORY_BY_DESTINATION.get(decision.destination)
        policy_option = None if category is None else options[category]
        current = current_values[decision.destination]
        selected = next(
            (
                alternative
                for result in proposal.results
                if result.destination.value == decision.destination
                for alternative in result.alternatives
                if alternative.alternative_id == decision.candidate_id
            ),
            None,
        )
        desired = (
            current
            if decision.recommendation == "recommend_keep_current"
            else (None if selected is None else selected.value.to_data()["value"])
        )
        if (
            decision.destination == "language"
            and selected is not None
            and decision.recommendation == "recommend_candidate"
            and type(policy_option) is str
        ):
            desired = select_language_representation(report, selected, policy_option)
        identity = _audiobook_policy_identity(
            decision.destination, category, policy_option, current, desired
        )
        if policy_destination == "automatic" and _withdrawn_audiobook_identity(
            identity,
            routing.carried_subtitle,
            current,
            desired,
            report,
            proposal,
            series_preserved=routing.series_preserved,
        ):
            identity = None
        if identity is not None:
            category, policy_option = identity.split(":", 1)
        else:
            identity = None
        # Beside a recording only the owner's band keeps, a value only the link
        # reached keeps its route too: its decision already withholds it, so it
        # asks the owner as it does inside the tight band (#2220).
        policy_destination = _audiobook_destination(
            identity
            if recording_identity_decides(report)
            or (decision.would_admit is not None and routing.owner_band)
            else None,
            policy_destination,
        )
    policy_destination = _kindle_destination(report, policy_destination)
    return category, policy_option, policy_destination


def _would_admit_reference(value: object) -> str | None:
    """The alternative a stored would-admit note names, read closed."""
    if value is None:
        return None
    if (
        type(value) is not dict
        or set(value) != {"alternative_reference", "rule"}
        or value["rule"] != OWNER_LINK_WOULD_ADMIT_RULE
        or type(value["alternative_reference"]) is not str
    ):
        raise ValueError("would-admit note is invalid")
    return value["alternative_reference"]


def _title_without_authority(
    decision: ShadowDecision,
    *,
    category: str | None,
    policy_destination: str,
    media_kind: str,
) -> bool:
    """Whether Automatic has nothing to write this new title under.

    A title that carries no combination is written only by an elected ebook
    title operation, which has its own category, or as a recording's uniquely
    supported title. Storage refuses any other and suspends automatic titles
    for every book, so it is left to the owner instead (#2635).
    """
    return (
        decision.destination == "title"
        and decision.recommendation == "recommend_candidate"
        and not decision.combination_ids
        and category == "title_layout"
        and policy_destination == "automatic"
        and not (
            media_kind == "audiobook"
            and decision.reason_code == "unique_supported_candidate"
        )
    )


def _decision_field_outcome(
    decision: ShadowDecision,
    *,
    catalogue_sha256: str,
    category: str | None,
    policy_option: str | None,
    policy_destination: str,
    withheld: bool = False,
) -> ShadowFieldOutcome:
    """The disposition and identity of one decision's outcome.

    A withheld decision abstains, naming no candidate.
    """
    candidate_id = None if withheld else decision.candidate_id
    reason_code = "no_eligible_action" if withheld else decision.reason_code
    if policy_destination == "ignore":
        disposition = "ignore"
    elif policy_destination == "ask":
        disposition = "manual"
    elif policy_destination == "unsupported" or category is None:
        disposition = "unsupported"
    elif withheld:
        disposition = "abstention"
    elif decision.recommendation == "recommend_candidate":
        disposition = "candidate"
    elif decision.recommendation == "recommend_keep_current":
        disposition = "keep_current"
    elif reason_code in CONFLICT_REASONS:
        disposition = "conflict"
    elif reason_code == "unsupported_destination":
        disposition = "unsupported"
    else:
        disposition = "abstention"
    rule_data = {
        "category": category,
        "decision_policy_sha256": DECISION_POLICY_SHA256,
        "decision_policy_version": DECISION_POLICY_VERSION,
        "destination": policy_destination,
        "option": policy_option,
    }
    rule_id = "shadow_rule_" + _digest(rule_data)
    qualification_candidate_id = "qualification_candidate_" + _digest(
        {
            "action_id": decision.action_id,
            "candidate_id": candidate_id,
            "catalogue_sha256": catalogue_sha256,
            "citation_ids": list(decision.citation_ids),
            "combination_ids": list(decision.combination_ids),
            "rule_id": rule_id,
        }
    )
    field_data = {
        "action_id": decision.action_id,
        "candidate_id": candidate_id,
        "citation_ids": list(decision.citation_ids),
        "combination_ids": list(decision.combination_ids),
        "destination": decision.destination,
        "disposition": disposition,
        "policy_category": category,
        "policy_destination": policy_destination,
        "policy_option": policy_option,
        "proposal_id": decision.proposal_id,
        "qualification_candidate_id": qualification_candidate_id,
        "reason_code": reason_code,
        "rule_id": rule_id,
        **(
            {}
            if decision.would_admit is None
            else {
                "would_admit": {
                    "alternative_reference": decision.would_admit,
                    "rule": OWNER_LINK_WOULD_ADMIT_RULE,
                }
            }
        ),
    }
    field_outcome = ShadowFieldOutcome(
        "shadow_outcome_" + _digest(field_data),
        decision.proposal_id,
        decision.destination,
        category,
        policy_option,
        policy_destination,
        disposition,
        decision.action_id,
        candidate_id,
        decision.citation_ids,
        decision.combination_ids,
        reason_code,
        rule_id,
        qualification_candidate_id,
        decision.would_admit,
    )
    return field_outcome


_SPLIT_LEAVES_SUBTITLE: Final = "corroborated_split:audiobook_subtitle_preserve"
_SPLIT_FILLS_SUBTITLE: Final = "corroborated_split:audiobook_subtitle_fill"


def _title_letters(title: object) -> str:
    """A title's letters and digits in their comparison form."""
    if type(title) is not str:
        return ""
    return "".join(
        character for character in title_identity_key(title) if character.isalnum()
    )


def _title_may_be_split(
    title: ShadowFieldOutcome | None,
    current: object,
    proposal: ProposalSet,
    *,
    stored_subtitle: object,
) -> bool:
    """Whether the elected title changes the current one's letters or digits, so
    it may be the title half of a split and lose the subtitle (#2810). Only a
    change of case, spacing or punctuation certainly loses nothing, or one that
    leaves out exactly what the stored subtitle says (#2838)."""
    if title is None or title.candidate_id is None:
        return False
    whole, stored = _title_letters(current), _title_letters(stored_subtitle)
    return any(
        whole not in {elected, elected + stored}
        for result in proposal.results
        if result.destination.value == "title"
        for alternative in result.alternatives
        if alternative.alternative_id == title.candidate_id
        for elected in (_title_letters(alternative.value.to_data()["value"]),)
    )


def _rich_and_subtitle_outcomes(
    case: ReviewCase,
    routing: _RichRouting,
    *,
    destinations: dict[str, str],
    options: dict[str, str],
    catalogue_sha256: str,
    media_kind: str,
    title_layout_subtitle: ShadowFieldOutcome | None,
    title_may_be_split: bool,
) -> list[ShadowFieldOutcome]:
    """The rich-field outcomes, then the subtitle's governing outcome."""
    rich, rich_fields, rich_routes = (
        routing.rich,
        routing.rich_fields,
        routing.rich_routes,
    )
    fields: list[ShadowFieldOutcome] = []
    # `ReviewCase.proposals` builds every entry itself, so "proposal_id" is
    # always the `"review_proposal_" + sha256` string it composed.
    proposals = {
        value["destination"]: cast("str", value["proposal_id"])
        for value in case.proposals
    }
    for category, destination in rich_fields:
        rich_destination, rich_option = rich_routes[category]
        fields.append(
            _rich_field_outcome(
                rich[category],
                category=category,
                destination=destination,
                policy_destination=rich_destination,
                requested_destination=destinations[category],
                proposal_id=proposals[destination],
                catalogue_sha256=catalogue_sha256,
                policy_option=rich_option,
                link_only=category in routing.link_only,
                owner_band=routing.owner_band,
            )
        )
    # The subtitle destination has two governing categories. An acting
    # title_layout combination (a candidate on the subtitle witness) keeps
    # the destination: the bundled identity authority already covers it.
    # Otherwise, when the owner routed the subtitle category to Automatic,
    # the independently qualified subtitle fill owns the destination.
    audiobook_split = (
        media_kind == "audiobook" and options["subtitle"] == "corroborated_split"
    )
    if audiobook_split or (
        destinations["subtitle"] == "automatic"
        and (
            title_layout_subtitle is None
            or title_layout_subtitle.disposition != "candidate"
        )
    ):
        subtitle_destination, subtitle_option = rich_routes["subtitle"]
        if title_may_be_split and (
            subtitle_option == _SPLIT_LEAVES_SUBTITLE
            # A stored subtitle on Ignore has no option of its own (#2838).
            or (audiobook_split and subtitle_option is None)
        ):
            # The subtitle keeps its value because it is ignored or the split is
            # not confirmed, not because there is nothing to split. The option
            # names the fill the title needs, and so holds the title back.
            subtitle_option = _SPLIT_FILLS_SUBTITLE
        fields.append(
            _rich_field_outcome(
                rich["subtitle"],
                category="subtitle",
                destination="subtitle",
                requested_destination=destinations["subtitle"],
                policy_destination=subtitle_destination,
                proposal_id=proposals["subtitle"],
                catalogue_sha256=catalogue_sha256,
                policy_option=subtitle_option,
                link_only="subtitle" in routing.link_only,
                owner_band=routing.owner_band,
            )
        )
    elif title_layout_subtitle is not None:
        fields.append(title_layout_subtitle)
    return fields


@dataclass(frozen=True, slots=True)
class ShadowOutcomeSet:
    outcome_set_id: str
    review_case_id: str
    report_id: str
    proposal_set_id: str
    target_fingerprint: str
    resolved_policy_id: str
    policy_profile_id: str
    policy_generation: int
    source_decision_set_id: str
    decision_policy_version: str
    decision_policy_sha256: str
    catalogue_sha256: str
    outcomes: tuple[ShadowFieldOutcome, ...]
    schema_version: str = SHADOW_OUTCOME_SCHEMA
    posture: str = "preview"
    authority: str = "none"
    # The document this set was read from, which must be exactly the one it
    # writes. The set writes itself once to check both that and its identity.
    read_from: InitVar[str | None] = None

    @classmethod
    def create(
        cls,
        case: ReviewCase,
        decisions: ShadowDecisionSet,
        policy: ResolvedMetadataPolicy,
        policy_generation: int,
        report: MetadataReport,
        proposal: ProposalSet,
        *,
        media_kind: str,
        work_identity_level: WorkIdentityLevel = WorkIdentityLevel.IDENTIFIER,
    ) -> "ShadowOutcomeSet":
        """Project one case's decisions under the policy that governs it.

        `media_kind` is stated by the caller rather than inferred here: what a
        projection may do to a recording is the whole subject of F46, so the
        seam that holds the case says which kind it holds and this refuses any
        disagreement (#967).

        A wider ``work_identity_level`` projects a level set's decisions, whose
        rich fields read that level's admissions (#1355, S10). Nothing stores
        such a set; only its would-admit notes are kept.
        """
        if (
            type(case) is not ReviewCase
            or type(decisions) is not ShadowDecisionSet
            or type(policy) is not ResolvedMetadataPolicy
            or type(report) is not MetadataReport
            or type(proposal) is not ProposalSet
            or type(policy_generation) is not int
            or policy_generation < 1
            or type(media_kind) is not str
            or media_kind not in MEDIA_KINDS
            or media_kind != case.media_kind
            or decisions.review_case_id != case.review_case_id
            or report.report_id != case.report_id
            or proposal.proposal_set_id != case.proposal_set_id
            or proposal.to_json() != case.proposal_document
            or policy.resolved_id
            != json.loads(case.proposal_document)["resolved_policy_id"]
        ):
            raise ShadowOutcomeError("shadow outcome source is invalid")
        destinations = dict(policy.destinations)
        options = dict(policy.options)
        current_values = _current_values(report)
        fields: list[ShadowFieldOutcome] = []
        title_layout_subtitle: ShadowFieldOutcome | None = None
        routed = _reason_routed_proposals(case)
        routing = _rich_routing(
            # The live projection's call is exactly as it was.
            compile_rich_metadata_preview(policy, report, proposal)
            if work_identity_level is WorkIdentityLevel.IDENTIFIER
            else compile_rich_metadata_preview(
                policy, report, proposal, work_identity_level=work_identity_level
            ),
            report,
            proposal,
            destinations=destinations,
            options=options,
            current_values=current_values,
            media_kind=media_kind,
            work_identity_level=work_identity_level,
        )
        for decision in decisions.decisions:
            if decision.destination in routing.rich_destinations:
                continue
            category, policy_option, policy_destination = _decision_policy_route(
                decision,
                routed=routed,
                routing=routing,
                destinations=destinations,
                options=options,
                current_values=current_values,
                report=report,
                proposal=proposal,
                media_kind=media_kind,
            )
            field_outcome = _decision_field_outcome(
                decision,
                catalogue_sha256=decisions.catalogue_sha256,
                category=category,
                policy_option=policy_option,
                policy_destination=policy_destination,
                withheld=_title_without_authority(
                    decision,
                    category=category,
                    policy_destination=policy_destination,
                    media_kind=media_kind,
                ),
            )
            if decision.destination == "subtitle":
                # A subtitle stands alone unless a split carries it, and a split
                # is written only when both settings are Automatic; so Ask me
                # and Ignore on Subtitle govern it whatever Title and subtitle
                # is set to (#2729). Automatic takes the subtitle fill below.
                if field_outcome.disposition != "candidate" and destinations[
                    "subtitle"
                ] in {"ask", "ignore"}:
                    field_outcome = _decision_field_outcome(
                        decision,
                        catalogue_sha256=decisions.catalogue_sha256,
                        category="subtitle",
                        policy_option=options["subtitle"],
                        policy_destination=destinations["subtitle"],
                    )
                title_layout_subtitle = field_outcome
            else:
                fields.append(field_outcome)
        fields.extend(
            _rich_and_subtitle_outcomes(
                case,
                routing,
                destinations=destinations,
                options=options,
                catalogue_sha256=decisions.catalogue_sha256,
                media_kind=media_kind,
                title_layout_subtitle=title_layout_subtitle,
                title_may_be_split=_title_may_be_split(
                    next(
                        (field for field in fields if field.destination == "title"),
                        None,
                    ),
                    current_values["title"],
                    proposal,
                    # Automatic and Ask me decide the pair, so only a subtitle
                    # with no effect of its own may already hold the words.
                    stored_subtitle=current_values["subtitle"]
                    if routing.rich_routes["subtitle"][1] is None
                    else None,
                ),
            )
        )
        core = {
            "authority": "none",
            "catalogue_sha256": decisions.catalogue_sha256,
            "decision_policy_sha256": DECISION_POLICY_SHA256,
            "decision_policy_version": DECISION_POLICY_VERSION,
            "outcomes": [value.to_data() for value in fields],
            "policy_generation": policy_generation,
            "policy_profile_id": policy.profile_id,
            "posture": "preview",
            "proposal_set_id": case.proposal_set_id,
            "report_id": case.report_id,
            "resolved_policy_id": policy.resolved_id,
            "review_case_id": case.review_case_id,
            "schema_version": SHADOW_OUTCOME_SCHEMA,
            "source_decision_set_id": decisions.decision_set_id,
            "target_fingerprint": case.target_fingerprint,
        }
        return cls(
            "shadow_outcome_set_" + _digest(core),
            case.review_case_id,
            case.report_id,
            case.proposal_set_id,
            case.target_fingerprint,
            policy.resolved_id,
            policy.profile_id,
            policy_generation,
            decisions.decision_set_id,
            DECISION_POLICY_VERSION,
            DECISION_POLICY_SHA256,
            decisions.catalogue_sha256,
            tuple(fields),
        )

    def _identity_data(self) -> dict[str, object]:
        return {
            "authority": self.authority,
            "catalogue_sha256": self.catalogue_sha256,
            "decision_policy_sha256": self.decision_policy_sha256,
            "decision_policy_version": self.decision_policy_version,
            "outcomes": [value.to_data() for value in self.outcomes],
            "policy_generation": self.policy_generation,
            "policy_profile_id": self.policy_profile_id,
            "posture": self.posture,
            "proposal_set_id": self.proposal_set_id,
            "report_id": self.report_id,
            "resolved_policy_id": self.resolved_policy_id,
            "review_case_id": self.review_case_id,
            "schema_version": self.schema_version,
            "source_decision_set_id": self.source_decision_set_id,
            "target_fingerprint": self.target_fingerprint,
        }

    def __post_init__(self, read_from: str | None) -> None:
        if (
            self.schema_version != SHADOW_OUTCOME_SCHEMA
            or self.posture != "preview"
            or self.authority != "none"
            or re.fullmatch(r"shadow_outcome_set_[0-9a-f]{64}", self.outcome_set_id)
            is None
            or re.fullmatch(r"review_case_[0-9a-f]{64}", self.review_case_id) is None
            or re.fullmatch(r"report_[0-9a-f]{64}", self.report_id) is None
            or re.fullmatch(r"proposal_set_[0-9a-f]{64}", self.proposal_set_id) is None
            or re.fullmatch(r"[0-9a-f]{64}", self.target_fingerprint) is None
            or re.fullmatch(r"resolved_policy_[0-9a-f]{64}", self.resolved_policy_id)
            is None
            or re.fullmatch(r"policy_[0-9a-f]{64}", self.policy_profile_id) is None
            or type(self.policy_generation) is not int
            or self.policy_generation < 1
            or re.fullmatch(
                r"shadow_decision_set_[0-9a-f]{64}", self.source_decision_set_id
            )
            is None
            or self.decision_policy_version != DECISION_POLICY_VERSION
            or self.decision_policy_sha256 != DECISION_POLICY_SHA256
            or re.fullmatch(r"[0-9a-f]{64}", self.catalogue_sha256) is None
            or type(self.outcomes) is not tuple
            or not self.outcomes
            or any(type(value) is not ShadowFieldOutcome for value in self.outcomes)
            or len({value.destination for value in self.outcomes}) != len(self.outcomes)
            or len({value.proposal_id for value in self.outcomes}) != len(self.outcomes)
            or any(
                value.rule_id
                != "shadow_rule_"
                + _digest(
                    {
                        "category": value.policy_category,
                        "decision_policy_sha256": DECISION_POLICY_SHA256,
                        "decision_policy_version": DECISION_POLICY_VERSION,
                        "destination": value.policy_destination,
                        "option": value.policy_option,
                    }
                )
                or value.qualification_candidate_id
                != "qualification_candidate_"
                + _digest(
                    {
                        "action_id": value.action_id,
                        "candidate_id": value.candidate_id,
                        "catalogue_sha256": self.catalogue_sha256,
                        "citation_ids": list(value.citation_ids),
                        "combination_ids": list(value.combination_ids),
                        "rule_id": value.rule_id,
                    }
                )
                for value in self.outcomes
            )
        ):
            raise ShadowOutcomeError("shadow outcome set is invalid")
        document, addressed = canonical_texts(self.to_data(), "outcome_set_id")
        if self.outcome_set_id != "shadow_outcome_set_" + hashlib.sha256(
            addressed.encode("utf-8")
        ).hexdigest() or (read_from is not None and document != read_from):
            raise ShadowOutcomeError("shadow outcome set is invalid")

    def to_data(self) -> dict[str, object]:
        return {"outcome_set_id": self.outcome_set_id, **self._identity_data()}

    def to_json(self) -> str:
        return _canonical(self.to_data())

    @classmethod
    def from_json(cls, serialized: str) -> "ShadowOutcomeSet":
        if (
            type(serialized) is not str
            or len(serialized.encode("utf-8")) > MAX_SHADOW_OUTCOME_BYTES
        ):
            raise ShadowOutcomeError("shadow outcome document is invalid")
        raw: object = None
        try:
            raw = json.loads(serialized)
            if type(raw) is not dict:
                raise ValueError
            fields = tuple(
                ShadowFieldOutcome(
                    value["outcome_id"],
                    value["proposal_id"],
                    value["destination"],
                    value["policy_category"],
                    value["policy_option"],
                    value["policy_destination"],
                    value["disposition"],
                    value["action_id"],
                    value["candidate_id"],
                    tuple(value["citation_ids"]),
                    tuple(value["combination_ids"]),
                    value["reason_code"],
                    value["rule_id"],
                    value["qualification_candidate_id"],
                    _would_admit_reference(value.get("would_admit")),
                )
                for value in raw["outcomes"]
            )
            return cls(
                raw["outcome_set_id"],
                raw["review_case_id"],
                raw["report_id"],
                raw["proposal_set_id"],
                raw["target_fingerprint"],
                raw["resolved_policy_id"],
                raw["policy_profile_id"],
                raw["policy_generation"],
                raw["source_decision_set_id"],
                raw["decision_policy_version"],
                raw["decision_policy_sha256"],
                raw["catalogue_sha256"],
                fields,
                raw["schema_version"],
                raw["posture"],
                raw["authority"],
                serialized,
            )
        except (
            KeyError,
            TypeError,
            ValueError,
            RecursionError,
            json.JSONDecodeError,
            ShadowOutcomeError,
        ) as error:
            # A text that is not its own canonical writing is refused for that
            # before any part of it is read, so that is the cause it names.
            cause: BaseException = error
            try:
                if type(raw) is dict and serialized != _canonical(raw):
                    cause = ValueError()
            except RecursionError as deep:
                cause = deep
            raise ShadowOutcomeError("shadow outcome document is invalid") from cause


__all__ = [
    "MAX_SHADOW_OUTCOME_BYTES",
    "SHADOW_OUTCOME_SCHEMA",
    "ShadowFieldOutcome",
    "ShadowOutcomeError",
    "ShadowOutcomeSet",
    "rich_fields_left_to_owner",
]
