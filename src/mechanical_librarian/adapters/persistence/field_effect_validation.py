"""Deep validation of the persisted field-effect state.

`schema.py` calls this during open-time total validation. It deliberately
imports only persistence document leaves, so the schema spine stays acyclic
once the field-effect aggregate moves into its own module.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from functools import lru_cache
from itertools import groupby
from typing import Any, Final, cast

from mechanical_librarian.adapters.persistence import ledger_migrations
from mechanical_librarian.adapters.persistence.cover_consideration_documents import (
    expand_cover_consideration,
)
from mechanical_librarian.adapters.persistence.genre_lists import proposal_genre_list
from mechanical_librarian.adapters.providers.visible_text import read_description
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity,
)
from mechanical_librarian.domain.audiobook_decision_qualification import (
    audiobook_identity,
    identity_for_effect,
    written_audiobook_date,
)
from mechanical_librarian.domain.automatic_decision import (
    AutomaticDecision,
    audiobook_split_requested,
    audiobook_title_candidate_bundle,
    audiobook_title_subtitle_bundle,
    title_preservation_bundle,
)
from mechanical_librarian.domain.cover_automatic_decision import (
    CoverAutomaticDecision,
    parse_automatic_authority,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverSourceKind,
    CoverSourceState,
)
from mechanical_librarian.domain.cover_qualification_policy import (
    REPLACEMENT_TARGET_STATES,
    TASTE_REPLACEMENT_IDENTITY,
    TASTE_REPLACEMENT_TARGET_STATES,
    replacement_checked,
)
from mechanical_librarian.domain.cover_taste import TASTE_JUDGE_FAULTS, avoidable_tie_in
from mechanical_librarian.domain.description_advice import (
    AuthoredDescriptionDecision,
    DescriptionAdviceCandidate,
)
from mechanical_librarian.domain.field_effect import (
    FIELD_EFFECT_EVENT_SCHEMA,
    FIELD_EFFECT_FAILURES,
    TERMINAL_STATES,
    EffectAuthority,
    EffectConsent,
    FieldEffectError,
    FieldEffectNoChange,
    FieldEffectOperation,
    FieldEffectPlan,
    authority_to_data,
    field_value_version,
    project_decision_value,
)
from mechanical_librarian.domain.field_effect import (
    canonical_json as canonical_effect_json,
)
from mechanical_librarian.domain.field_value_comparison import values_match
from mechanical_librarian.domain.genre_list import GenreList
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.kindle_inspection import automatic_excluded_format
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import (
    BibliographicSelectionKind,
    ProposalAlternative,
    ProposalAssessment,
    ProposalSet,
    canonical_target_fields,
    level_fill_evidence,
    malformed_identifier,
    narrator_candidate_set_agrees,
    provider_candidate_represents_target_recording,
    provider_candidate_supports_complete_narrators,
    select_language_representation,
)
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.reviewer_decision_summary import creator_role_evidence
from mechanical_librarian.domain.rich_metadata_preview import (
    RichMetadataPreviewError,
    audiobook_tag_union_candidate,
    automatic_description_candidate,
    is_isbn10,
    isbn13_of_current,
    project_audiobook_automatic_decision_value,
    project_f20_automatic_decision_value,
    select_isbn_representation,
    sourceless_genre_tidy,
    unaccepted_recording_genre_fill,
)
from mechanical_librarian.domain.rich_metadata_qualification import (
    F20_PASSING_AUTOMATIC_OPTIONS,
)
from mechanical_librarian.domain.shadow_outcome import (
    ShadowFieldOutcome,
    ShadowOutcomeSet,
)
from mechanical_librarian.domain.validation import (
    boolean,
    bounded_integer,
    closed_document,
    literal,
    non_negative_integer,
    prefixed_hex_identity,
    text,
)

FIELD_EFFECT_CONSENT_STATE_SCHEMA: Final = "field-effect-consent-state-v2"

__all__ = [
    "CONSENT_BASES",
    "_automatic_decision_value",
    "_consent_state",
    "_validate_field_effect_state",
]

# A consent records why it exists: the owner granted it, an owner-performed
# policy activation carried it from the named predecessor (#1370), or an
# upgrade run carried it from the named predecessor, or added a destination
# its build adds for the library the named consent held (#2184).
_CONSENT_ID = prefixed_hex_identity("effect_consent_")
_owner_grant = closed_document(kind=literal("owner_grant"))
_policy_activation = closed_document(
    kind=literal("policy_activation"),
    transition_id=prefixed_hex_identity("policy_transition_"),
    carried_from=_CONSENT_ID,
)
_upgrade = closed_document(
    kind=literal("upgrade"),
    derived_epoch=non_negative_integer,
    carried_from=_CONSENT_ID,
)
_upgrade_added = closed_document(
    kind=literal("upgrade_added"),
    derived_epoch=non_negative_integer,
    held_by=_CONSENT_ID,
)
# Each basis a consent may record, by kind.
CONSENT_BASES = {
    "owner_grant": _owner_grant,
    "policy_activation": _policy_activation,
    "upgrade": _upgrade,
    "upgrade_added": _upgrade_added,
}
_consent_state = closed_document(
    "consent",
    schema_version=literal(FIELD_EFFECT_CONSENT_STATE_SCHEMA),
    basis=lambda value: any(check(value) for check in CONSENT_BASES.values()),
    current=boolean,
    updated_at=non_negative_integer,
)

# F20 categories whose preview can preserve a filled target without electing an
# alternative, so the outcome it produces cites no evidence and no combination.
# `isbn_form` is deliberately absent: its preview preserves that way only for an
# ebook, and a recording still proves preservation by reprojecting its exact
# identifier representation.
_RICH_PRESERVATION_CATEGORIES = frozenset(
    {"description_fill", "genres", "series", "subtitle", "tags"}
)


def _unaccepted_recording_genres(
    decision: AutomaticDecision, report: MetadataReport, proposal_set: ProposalSet
) -> bool:
    """The one automatic value of an audiobook with no accepted recording (#2898)."""
    if decision.policy_category != "genres" or decision.outcome != "candidate":
        return False
    fill = unaccepted_recording_genre_fill(
        report,
        decision.policy_option.split(":", 1)[0],
        next(
            result
            for result in proposal_set.results
            if result.destination is TargetDestination.GENRES
        ),
        level_fill_evidence(report, proposal_set, TargetDestination.GENRES),
    )
    return fill is not None and fill.alternative_id == decision.candidate_id


def _validate_automatic_decision_authority(
    decision: AutomaticDecision,
    case: ReviewCase,
    report: MetadataReport,
    proposal_set: ProposalSet,
    source_outcome: ShadowOutcomeSet,
) -> ShadowFieldOutcome:
    """Bind an automatic decision to the exact immutable authorities it names."""
    if (
        report.audio is not None
        and not admitted_audiobook_identity(report)
        and not _unaccepted_recording_genres(decision, report, proposal_set)
    ):
        raise FieldEffectError("authority_binding")
    # An AZW3 or MOBI work has no automatic authority until the owner has run
    # its qualification (#751, #1482).
    if automatic_excluded_format(report.file.format):
        raise FieldEffectError("authority_binding")
    target = case.target
    if (
        decision.review_case_id != case.review_case_id
        or decision.report_id != case.report_id
        or decision.proposal_set_id != case.proposal_set_id
        or decision.target_fingerprint != case.target_fingerprint
        or proposal_set.proposal_set_id != case.proposal_set_id
        or proposal_set.report_id != case.report_id
        or proposal_set.target_fingerprint != case.target_fingerprint
        or report.report_id != case.report_id
        or report.target.fingerprint != case.target_fingerprint
        or source_outcome.review_case_id != case.review_case_id
        or source_outcome.report_id != case.report_id
        or source_outcome.proposal_set_id != case.proposal_set_id
        or source_outcome.target_fingerprint != case.target_fingerprint
        or source_outcome.resolved_policy_id != decision.resolved_policy_id
        or source_outcome.policy_generation != decision.policy_generation
        or (target.get("connection"), target.get("library"), target.get("item"))
        != (report.target.connection, report.target.library, report.target.item)
    ):
        raise FieldEffectError("authority_binding")
    source = next(
        (
            field
            for field in source_outcome.outcomes
            if field.outcome_id == decision.source_outcome_id
        ),
        None,
    )
    if source is None or any(
        (
            source.proposal_id != decision.proposal_id,
            source.destination != decision.destination,
            source.disposition != decision.outcome,
            source.candidate_id != decision.candidate_id,
            source.rule_id != decision.rule_id,
            source.policy_category != decision.policy_category,
            source.policy_option != decision.policy_option,
        )
    ):
        raise FieldEffectError("authority_binding")
    split_members = tuple(
        field
        for field in source_outcome.outcomes
        if field.destination in {"title", "subtitle"}
    )
    if audiobook_split_requested(split_members) and decision.destination in {
        "title",
        "subtitle",
    }:
        expected_bundle = audiobook_title_subtitle_bundle(split_members)
        if expected_bundle is None or decision.bundle_id != expected_bundle:
            raise FieldEffectError("authority_binding")
        combination = next(
            (
                item
                for item in proposal_set.bibliographic_combinations
                if item.combination_id == source.combination_ids[0]
            ),
            None,
        )
        if combination is None:
            raise FieldEffectError("authority_binding")
        for member in split_members:
            candidate = next(
                (
                    alternative
                    for result in proposal_set.results
                    if result.destination.value == member.destination
                    for alternative in result.alternatives
                    if alternative.alternative_id == member.candidate_id
                ),
                None,
            )
            if (
                candidate is None
                or tuple(sorted(candidate.evidence_references)) != member.citation_ids
                or not any(
                    selection.destination.value == member.destination
                    and selection.kind is BibliographicSelectionKind.CANDIDATE
                    and selection.alternative_id == member.candidate_id
                    for selection in combination.selections
                )
            ):
                raise FieldEffectError("authority_binding")
    elif decision.policy_category == "title_layout":
        expected_bundle = (
            "automatic_bundle_"
            + hashlib.sha256(
                canonical_effect_json(
                    {
                        "category": "title_layout",
                        "evidence_ids": list(source.combination_ids),
                    }
                ).encode("utf-8")
            ).hexdigest()
            if source.combination_ids
            else (
                title_preservation_bundle(source)
                or audiobook_title_candidate_bundle(source)
            )
        )
        if expected_bundle is None or decision.bundle_id != expected_bundle:
            raise FieldEffectError("authority_binding")
    return source


def _automatic_decision_value(
    decision: AutomaticDecision,
    case: ReviewCase,
    report: MetadataReport,
    proposal_set: ProposalSet,
    source_outcome: ShadowOutcomeSet,
    genre_list: GenreList,
) -> object:
    """Project one persisted automatic decision to its exact target envelope.

    ``genre_list`` is the list ``proposal_set`` was read with: genres are
    tidied and replaced through it as the preview did (#1347).
    """
    if (
        audiobook_identity(decision.policy_category, decision.policy_option) is not None
        and report.audio is None
    ):
        raise FieldEffectError("authority_binding")
    if decision.outcome not in {"candidate", "keep_current"}:
        raise FieldEffectError("authority_binding")
    source = _validate_automatic_decision_authority(
        decision, case, report, proposal_set, source_outcome
    )
    target = case.target
    proposal = case.proposal(decision.destination)
    if proposal is not None and proposal["proposal_id"] != decision.proposal_id:
        proposal = None
    # Every ReviewCase proposal carries a "result" object, and TargetFacts
    # always serialises "fields" as a list of field objects.
    target_field = next(
        (
            item
            for item in cast("list[object]", target.get("fields", ()))
            if type(item) is dict and item.get("destination") == decision.destination
        ),
        None,
    )
    if (
        type(proposal) is not dict
        or type(target_field) is not dict
        or target_field.get("state") not in {"value", "null", "empty", "missing"}
    ):
        raise FieldEffectError("authority_binding")
    result = proposal.get("result")
    alternatives = result.get("alternatives") if type(result) is dict else None
    canonical_target = canonical_target_fields(report.target.fields)[
        TargetDestination(decision.destination)
    ]
    pre_value = (
        canonical_target.value
        if canonical_target.state is TargetFieldState.VALUE
        else None
    )
    if decision.outcome == "keep_current":
        identity = audiobook_identity(decision.policy_category, decision.policy_option)
        if identity is not None and identity != identity_for_effect(
            decision.destination,
            decision.policy_category,
            decision.policy_option.rsplit(":", 1)[0],
            pre_value,
            pre_value,
        ):
            raise FieldEffectError("authority_binding")
        preservation = tuple(
            value
            for value in alternatives or ()
            if type(value) is dict and value.get("assessment") == "preserves_target"
        )
        typed_preservation: tuple[ProposalAlternative, ...] = ()
        preservation_combinations: tuple[str, ...] = ()
        combination_citations: set[str] = set()
        alternative_citations: dict[str, set[str]] = {}
        identifier_preservation = False
        try:
            proposal_result = next(
                item
                for item in proposal_set.results
                if item.destination.value == decision.destination
            )
        except StopIteration:
            proposal_result = None
        if proposal_result is not None:
            typed_preservation = tuple(
                value
                for value in proposal_result.alternatives
                if value.assessment is ProposalAssessment.PRESERVES_TARGET
            )
            preservation_combinations = tuple(
                combination.combination_id
                for combination in proposal_set.bibliographic_combinations
                if any(
                    selection.destination.value == decision.destination
                    and selection.kind is BibliographicSelectionKind.PRESERVE_TARGET
                    for selection in combination.selections
                )
            )
            alternative_citations = {
                alternative.alternative_id: (
                    set(alternative.evidence_references)
                    | creator_role_evidence(
                        report, result.destination.value, alternative.to_data()
                    )[1]
                )
                # A combination may name an ignored series kept only for the
                # title decision (#2722).
                for result in proposal_set.decision_results
                for alternative in result.alternatives
            }
            combination_citations = {
                citation
                for combination in proposal_set.bibliographic_combinations
                if combination.combination_id in preservation_combinations
                for selection in combination.selections
                for citation in alternative_citations.get(
                    selection.alternative_id or "", ()
                )
            }
        if decision.policy_category == "isbn_form" and proposal_result is not None:
            try:
                candidate = next(iter(proposal_result.alternatives))
                exact_value = select_isbn_representation(
                    report, candidate, decision.policy_option.split(":", 1)[0]
                )
                identifier_preservation = exact_value is not None and values_match(
                    TargetDestination(decision.destination), pre_value, exact_value
                )
            except (StopIteration, RichMetadataPreviewError):
                identifier_preservation = False
        # More than one alternative may hold the current value, as two
        # spellings of one publisher do, and the keep cites them all (#2916).
        typed_preservation_matches = False
        if typed_preservation:
            try:
                preserved_values = tuple(
                    project_decision_value(
                        decision.destination, alternative.value.to_data()
                    )
                    for alternative in typed_preservation
                )
            except FieldEffectError:
                pass
            else:
                typed_preservation_matches = (
                    preservation
                    == tuple(value.to_data() for value in typed_preservation)
                    and all(
                        values_match(
                            TargetDestination(decision.destination), pre_value, value
                        )
                        for value in preserved_values
                    )
                    and source.citation_ids
                    == tuple(
                        sorted(
                            combination_citations.union(
                                *(
                                    alternative_citations[alternative.alternative_id]
                                    for alternative in typed_preservation
                                )
                            )
                        )
                    )
                    and source.combination_ids == preservation_combinations
                )
        # A rich no-op cites nothing: the preview preserved the target without
        # electing an alternative, so there is no typed preservation to match.
        # The whole added trust is "the target currently holds a value", which
        # is exactly what the preview asserted, and `keep_current` returns None
        # and never writes.
        rich_preservation = (
            decision.policy_category in _RICH_PRESERVATION_CATEGORIES
            and not source.citation_ids
            and not source.combination_ids
            and canonical_target.state is TargetFieldState.VALUE
        )
        # The preview preserves every filled ebook ISBN under either qualified
        # representation, whatever is proposed (`rich_metadata_preview._project`
        # returns `_preserved` for `isbn_form` on a value target unless the set
        # is an audiobook's), so its outcome elects and cites nothing (#1368).
        # A current ISBN that is not valid is never preserved that way (#2429).
        ebook_isbn_preservation = (
            report.audio is None
            and proposal_set.media_kind == "ebook"
            and decision.policy_category == "isbn_form"
            and f"isbn_form:{decision.policy_option}" in F20_PASSING_AUTOMATIC_OPTIONS
            and decision.bundle_id is None
            and not source.citation_ids
            and not source.combination_ids
            and canonical_target.state is TargetFieldState.VALUE
            and not malformed_identifier(canonical_target)
        )
        # Explicit is positive-only: preserving an absent flag grants no
        # false/clearing value and must still consume its exact no-op outcome.
        explicit_preservation = (
            report.audio is not None
            and decision.destination == "explicit"
            and decision.policy_category == "explicit"
            and decision.policy_option == "adult_product:audiobook_explicit_preserve"
            and decision.bundle_id is None
            and not source.citation_ids
            and not source.combination_ids
            and (
                canonical_target.state
                in {
                    TargetFieldState.MISSING,
                    TargetFieldState.NULL,
                    TargetFieldState.EMPTY,
                }
                or canonical_target.state is TargetFieldState.VALUE
                and type(canonical_target.value) is bool
            )
        )
        if (
            decision.candidate_id is not None
            or (
                not typed_preservation_matches
                and not identifier_preservation
                and not ebook_isbn_preservation
                and not rich_preservation
                and not explicit_preservation
            )
            or any(
                (
                    source.reason_code != "unique_supported_preservation",
                    not typed_preservation_matches
                    and not rich_preservation
                    and not explicit_preservation
                    and not (
                        decision.policy_category == "isbn_form"
                        and not source.citation_ids
                        and not source.combination_ids
                    ),
                )
            )
        ):
            raise FieldEffectError("authority_binding")
        return None
    selected = next(
        (
            item
            for item in cast("list[dict[str, object]] | None", alternatives) or ()
            if item.get("alternative_id") == decision.candidate_id
        ),
        None,
    )
    if selected is None and decision.destination == "tags" and report.audio is not None:
        option = decision.policy_option.rsplit(":", 1)[0]
        result = next(
            item
            for item in proposal_set.results
            if item.destination is TargetDestination.TAGS
        )
        union = audiobook_tag_union_candidate(report, result, option)
        if (
            decision.policy_category == "tags"
            and union is not None
            and union.alternative_id == decision.candidate_id
            and source.citation_ids == union.evidence_references
            and not source.combination_ids
        ):
            selected = union.to_data()
    if selected is None and decision.destination == "genres":
        # Tidy and add with no source beside it cites nothing: it is derived
        # again from this set, the names the book holds and the set's list.
        tidy = sourceless_genre_tidy(
            report, proposal_set, decision.policy_option.split(":", 1)[0], genre_list
        )
        if (
            decision.policy_category == "genres"
            and tidy is not None
            and tidy.waits_for is None
            and tidy.candidate_id == decision.candidate_id
            and not source.citation_ids
            and not source.combination_ids
        ):
            selected = {"value": {"kind": "list", "value": list(tidy.genres)}}
    if selected is None:
        raise FieldEffectError("authority_binding")
    if audiobook_title_candidate_bundle(
        source
    ) is not None and source.citation_ids != tuple(
        sorted(cast("list[str]", selected["evidence_references"]))
    ):
        raise FieldEffectError("authority_binding")
    if decision.destination == "description":
        result = next(
            item
            for item in proposal_set.results
            if item.destination is TargetDestination.DESCRIPTION
        )
        synopsis = automatic_description_candidate(
            report,
            result,
            level_fill_evidence(report, proposal_set, TargetDestination.DESCRIPTION),
        )
        if (
            synopsis is None
            or synopsis[0].alternative_id != decision.candidate_id
            or synopsis[1] != source.citation_ids
            or source.combination_ids
        ):
            raise FieldEffectError("authority_binding")
    if decision.destination == "narrators" and report.audio is not None:
        references = tuple(cast("list[str]", selected["evidence_references"]))
        _, role_references = creator_role_evidence(report, "narrators", selected)
        recording_supported = any(
            provider_candidate_represents_target_recording(report, provider, candidate)
            and provider_candidate_supports_complete_narrators(candidate, references)
            for provider in report.providers
            for candidate in provider.candidates
        )
        if (
            source.citation_ids != tuple(sorted(set(references) | role_references))
            or source.combination_ids
            or not (
                recording_supported or narrator_candidate_set_agrees(report, references)
            )
        ):
            raise FieldEffectError("authority_binding")
    value = selected["value"]
    if decision.policy_category == "date_precision" and type(value) is dict:
        value = {
            **value,
            "value": written_audiobook_date(decision.policy_option, value.get("value")),
        }
    if decision.policy_category == "language_rendering":
        language_candidate = next(
            (
                item
                for result in proposal_set.results
                if result.destination is TargetDestination.LANGUAGE
                for item in result.alternatives
                if item.alternative_id == decision.candidate_id
            ),
            None,
        )
        exact_value = (
            None
            if language_candidate is None
            else select_language_representation(
                report, language_candidate, decision.policy_option.split(":", 1)[0]
            )
        )
        if exact_value is None:
            raise FieldEffectError("authority_binding")
        value = {"kind": "text", "value": exact_value}
    if decision.policy_category == "isbn_form":
        try:
            result = next(
                item
                for item in proposal_set.results
                if item.destination.value == decision.destination
            )
            candidate = next(
                item
                for item in result.alternatives
                if item.alternative_id == decision.candidate_id
            )
            exact_value = select_isbn_representation(
                report, candidate, decision.policy_option.split(":", 1)[0]
            )
            # An ebook's current ISBN-10 is rewritten only as a source states
            # it, so that proof is made again (#2992).
            if report.audio is None and is_isbn10(pre_value):
                rewrite = isbn13_of_current(report, result, pre_value)
                if rewrite is not None and rewrite[0] is not candidate:
                    rewrite = None
                exact_value = None if rewrite is None else rewrite[1]
        except (StopIteration, RichMetadataPreviewError) as error:
            raise FieldEffectError("authority_binding") from error
        if exact_value is None:
            raise FieldEffectError("authority_binding")
        value = {"kind": "text", "value": exact_value}
    if (
        decision.policy_category == "subtitle"
        and decision.policy_option == "corroborated_split:audiobook_subtitle_fill"
    ):
        # The paired source validator above closes both scalar candidates and
        # their shared combination. Re-run the original split premise too.
        from mechanical_librarian.domain.rich_metadata_preview import _subtitle_bundle

        result = next(
            item
            for item in proposal_set.results
            if item.destination is TargetDestination.SUBTITLE
        )
        preview = _subtitle_bundle(
            "subtitle",
            "corroborated_split",
            canonical_target,
            result,
            proposal_set,
            report,
        )
        if (
            decision.bundle_id is None
            or preview.outcome != "projected"
            or preview.source_candidate_id != decision.candidate_id
            or preview.source_combination_ids != source.combination_ids
            or identity_for_effect(
                "subtitle",
                "subtitle",
                "corroborated_split",
                pre_value,
                project_decision_value("subtitle", value),
            )
            != audiobook_identity(decision.policy_category, decision.policy_option)
        ):
            raise FieldEffectError("authority_binding")
        return value
    if decision.policy_category in {
        "series",
        "genres",
        "tags",
        "description_fill",
        "isbn_form",
        "subtitle",
        "explicit",
    }:
        try:
            if audiobook_identity(decision.policy_category, decision.policy_option):
                value = project_audiobook_automatic_decision_value(
                    decision.destination,
                    decision.policy_category,
                    decision.policy_option,
                    value,
                    pre_value,
                    genre_list=genre_list,
                )
            else:
                value = project_f20_automatic_decision_value(
                    decision.policy_category,
                    decision.policy_option,
                    value,
                    pre_value,
                    genre_list=genre_list,
                )
        except RichMetadataPreviewError as error:
            raise FieldEffectError("authority_binding") from error
    identity = audiobook_identity(decision.policy_category, decision.policy_option)
    if (
        identity is not None
        and decision.policy_category
        not in {
            "series",
            "genres",
            "tags",
            "description_fill",
            "isbn_form",
            "subtitle",
        }
        and identity
        != identity_for_effect(
            decision.destination,
            decision.policy_category,
            decision.policy_option.rsplit(":", 1)[0],
            pre_value,
            project_decision_value(decision.destination, value),
        )
    ):
        raise FieldEffectError("authority_binding")
    return value


def cover_pre_value(report: MetadataReport) -> str | None:
    """The pre-value every cover write over ``report``'s current cover binds.

    It names the exact bytes Audiobookshelf served, as the write's own target
    read names them (``cover_`` and their SHA-256), decoded or refused by the
    decoder. The report's target value names only the cover's path, so it is
    never the binding (#1362). A known-empty cover and a declared cover that
    Audiobookshelf answered 404 for are both empty: nothing is replaced, so
    nothing is kept. Any other read holds no bytes to bind, and no write is
    planned over it.
    """
    target = canonical_target_fields(report.target.fields)[TargetDestination.COVER]
    if target.state in {
        TargetFieldState.MISSING,
        TargetFieldState.NULL,
        TargetFieldState.EMPTY,
    }:
        return None
    current = [
        source for source in report.cover_sources if source.kind is CoverSourceKind.ABS
    ]
    if target.state is TargetFieldState.VALUE and len(current) == 1:
        if current[0].bytes_digest is not None:
            return "cover_" + current[0].bytes_digest
        if current[0].state is CoverSourceState.ABSENT:
            return None
    raise FieldEffectError("authority_binding")


def _taste_decision_binding(
    connection: sqlite3.Connection,
    decision: CoverAutomaticDecision,
    consideration: dict[str, object],
    policy_report: dict[str, object],
    stage: object,
) -> None:
    """Bind a taste switch to its stored verdict and the stage it saw (K6).

    The verdict row, never the decision's copy of it, must choose this
    candidate on this comparison under the decision's version; the stage
    must still keep a fault-free cover under "When another is preferred" or
    replace the fault the decision records; and the current cover's state
    must be one the taste identity may change. Whether that version is still
    the newest and Switching still Automatic is currentness, checked at
    write time.
    """
    verdict = connection.execute(
        "SELECT consideration_id,version,document FROM cover_taste_verdicts "
        "WHERE verdict_id=?",
        (decision.verdict_id,),
    ).fetchone()
    try:
        chosen = None if verdict is None else json.loads(verdict[2])
        protection = json.loads(cast(str, consideration["policy_document"])).get(
            "current_protection"
        )
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise FieldEffectError("authority_binding") from error
    if (
        verdict is None
        or type(chosen) is not dict
        or verdict[0] != decision.consideration_id
        or verdict[1] != decision.taste_version
        or chosen.get("decision") != "choose"
        or chosen.get("candidate_reference") != decision.candidate_reference
        or type(stage) is not dict
        or not (
            (
                stage.get("outcome") == "keep"
                and stage.get("reason") is None
                and decision.reason is None
                and protection == "unprotected"
            )
            or (
                stage.get("outcome") == "replace"
                and stage.get("reason") == decision.reason
                and decision.reason in TASTE_JUDGE_FAULTS
            )
        )
        or policy_report.get("actual_target_state")
        not in TASTE_REPLACEMENT_TARGET_STATES
    ):
        raise FieldEffectError("authority_binding")


def _cover_automatic_decision_value(
    connection: sqlite3.Connection,
    decision: CoverAutomaticDecision,
    case: ReviewCase,
    report: MetadataReport,
    proposal_set: ProposalSet,
    consideration_document: str,
) -> object:
    """Bind qualified cover authority to its exact current consideration."""
    # An audiobook with no admitted recording has no automatic authority: its
    # work-route cover is an owner choice only (ADR-0073, #1642).
    if report.audio is not None and not admitted_audiobook_identity(report):
        raise FieldEffectError("authority_binding")
    if automatic_excluded_format(report.file.format):
        raise FieldEffectError("authority_binding")
    resolution = connection.execute(
        "SELECT document FROM metadata_policy_resolutions WHERE resolved_policy_id=? "
        "AND generation=? AND library_name=?",
        (
            decision.resolved_policy_id,
            decision.policy_generation,
            report.target.library,
        ),
    ).fetchone()
    if resolution is None:
        raise FieldEffectError("authority_binding")
    resolved = json.loads(resolution[0])
    if (
        resolved["options"]["cover_order"] != decision.policy_option.split(":", 1)[0]
        or resolved["destinations"]["cover_order"] != "automatic"
    ):
        raise FieldEffectError("authority_binding")
    # A replacement changes a populated cover, under the identity of its
    # actual target state: measured for a confirmed current cover (ADR-0093),
    # unconfirmed for any other (ADR-0094). Any other automatic cover
    # authority is a fill of a known-empty one.
    measured = decision.qualification_identity in REPLACEMENT_TARGET_STATES
    taste = decision.qualification_identity == TASTE_REPLACEMENT_IDENTITY
    target = canonical_target_fields(report.target.fields)[TargetDestination.COVER]
    empty = target.state in {
        TargetFieldState.MISSING,
        TargetFieldState.NULL,
        TargetFieldState.EMPTY,
    }
    if measured or taste:
        if empty:
            raise FieldEffectError("authority_binding")
    elif report.audio is not None:
        expected = identity_for_effect(
            "cover",
            "cover_order",
            "fixed_source_order",
            target.value,
            decision.artifact_id,
        )
        if decision.qualification_identity != expected or expected is None or not empty:
            raise FieldEffectError("authority_binding")
    elif decision.qualification_identity is not None or not empty:
        raise FieldEffectError("authority_binding")
    try:
        consideration = json.loads(consideration_document)
        candidate = next(
            row
            for row in consideration["candidates"]
            if row["reference"] == decision.candidate_reference
        )
        proposal = next(
            result
            for result in proposal_set.results
            if result.destination.value == "cover"
        )
        alternative = next(
            row
            for row in proposal.alternatives
            if row.alternative_id == decision.candidate_id
        )
    except (KeyError, StopIteration, TypeError, json.JSONDecodeError) as error:
        raise FieldEffectError("authority_binding") from error
    policy_report = json.loads(consideration["policy_report_document"])
    stage = policy_report.get("stage")
    if (measured or taste) and not replacement_checked(
        audiobook=report.audio is not None,
        target_state=policy_report.get("actual_target_state"),
    ):
        raise FieldEffectError("authority_binding")
    if taste:
        if avoidable_tie_in(
            consideration["candidates"], candidate, report.cover_sources
        ):
            raise FieldEffectError("authority_binding")
        _taste_decision_binding(
            connection, decision, consideration, policy_report, stage
        )
    elif (
        type(stage) is not dict
        or stage.get("outcome") != ("replace" if measured else "fill")
        or stage.get("reason") != decision.reason
        or policy_report.get("recommended_candidate_reference")
        != decision.candidate_reference
        or policy_report.get("actual_target_state")
        != (
            REPLACEMENT_TARGET_STATES[cast("str", decision.qualification_identity)]
            if measured
            else "known_empty"
        )
    ):
        raise FieldEffectError("authority_binding")
    if (
        decision.review_case_id != case.review_case_id
        or decision.report_id != case.report_id
        or decision.proposal_set_id != case.proposal_set_id
        or decision.target_fingerprint != case.target_fingerprint
        or report.report_id != case.report_id
        or report.target.fingerprint != case.target_fingerprint
        or hashlib.sha256(consideration_document.encode()).hexdigest()
        != decision.consideration_digest
        or consideration.get("consideration_id") != decision.consideration_id
        or consideration.get("replay_digest") != decision.replay_digest
        or consideration.get("policy_reference") != decision.policy_reference
        or consideration.get("provider_fetching") is not False
        # A taste switch may follow a fault-free keep, which recommends
        # nothing; its own binding checks the stage.
        or (not taste and policy_report.get("status") != "recommended")
        or candidate.get("artifact_id") != decision.artifact_id
        or candidate.get("selectable") is not True
        or candidate.get("incumbent") is not False
        or tuple(candidate.get("deterministic_rank_key", ())) != decision.rank_key
        or tuple(sorted(set(candidate.get("deterministic_citations", ()))))
        != decision.citation_ids
        or alternative.value.value != decision.artifact_id
    ):
        raise FieldEffectError("authority_binding")
    return {"kind": "cover", "value": decision.artifact_id}


class _Documents:
    """One validation's parsers, each holding the last document it parsed.

    The no-change rows are read a report at a time, so a work's case, report
    and proposal set are parsed once however many of its rows name them, and
    an outcome set once for each run of rows that names it. A refusal is never
    held: the same text refuses again exactly as
    before. ``report`` is the root's own parser where one is given, so the
    reports validated here are the ones the later walks find (#1231).
    """

    __slots__ = ("case", "outcome", "proposal", "report")

    def __init__(self, report: Callable[[str], MetadataReport] | None = None) -> None:
        self.report = report or lru_cache(maxsize=1)(MetadataReport.from_json)
        self.case = lru_cache(maxsize=1)(ReviewCase.from_json)
        self.proposal = lru_cache(maxsize=1)(ProposalSet.from_json)
        self.outcome = lru_cache(maxsize=1)(ShadowOutcomeSet.from_json)

    def proposal_of(self, case: ReviewCase, document: str) -> ProposalSet:
        """The stored proposal set, which the case already parsed when the
        stored text is the text the case holds."""
        if type(document) is str and document == case.proposal_document:
            return case.proposal_set
        return self.proposal(document)


def _validate_owner_no_change(
    connection: sqlite3.Connection,
    record: FieldEffectNoChange,
    row: tuple[str, str | None] | sqlite3.Row,
    documents: _Documents,
) -> None:
    """An owner's accept recorded with nothing to write (ADR-0105) names the
    verified write it follows, and that write, the accept and the row hold
    one value. The accept's case is derived: while it is there, the row
    names its report and work (ADR-0108)."""
    human = HumanDecision.from_json(row[0])
    if (
        record.origin != "human"
        or human.outcome != "accept"
        or human.destination == "cover"
        or human.review_case_id != record.review_case_id
        or human.destination != record.destination
        or human.target_fingerprint != record.target_fingerprint
        or human.occurred_at != record.occurred_at
        or human.follows is None
    ):
        raise FieldEffectError("persistence")
    if row[1] is not None:
        case = documents.case(row[1])
        if (
            case.report_id != record.report_id
            or case.target.get("connection") != record.connection
            or case.target.get("library") != record.library
            or case.target.get("item") != record.work_id
        ):
            raise FieldEffectError("persistence")
    followed = connection.execute(
        "SELECT document FROM field_effects WHERE decision_id=? "
        "AND state='verified' ORDER BY rowid LIMIT 1",
        (human.follows,),
    ).fetchone()
    if followed is None:
        raise FieldEffectError("persistence")
    write = FieldEffectOperation.from_json(followed[0]).plan
    # A subtitle a title plan wrote as its companion is read from the
    # companion, as `_written_plan` reads it.
    plan = (
        write.subtitle_plan()
        if record.destination == "subtitle" and write.subtitle_companion
        else write
    )
    if (
        plan is None
        or plan.authority.review_case_id != record.review_case_id
        or plan.destination != record.destination
        or field_value_version(record.destination, plan.desired_value)
        != record.target_version
        or record.target_version
        != field_value_version(
            record.destination,
            project_decision_value(record.destination, human.selected_value),
        )
    ):
        raise FieldEffectError("persistence")


def _validate_automatic_no_change(
    connection: sqlite3.Connection,
    record: FieldEffectNoChange,
    decision_document: str,
    documents: _Documents,
) -> None:
    """Automatic's no-change row agrees with the decision it names and with
    the case, report, proposals and outcome set that decision was made from.

    All of them are derived: a row whose decision is there is checked in full.
    """
    case_row = connection.execute(
        "SELECT document FROM review_cases WHERE review_case_id=?",
        (record.review_case_id,),
    ).fetchone()
    report_row = connection.execute(
        "SELECT document FROM metadata_reports WHERE report_id=?",
        (record.report_id,),
    ).fetchone()
    if case_row is None or report_row is None:
        raise FieldEffectError("persistence")
    decision = parse_automatic_authority(decision_document)
    case = documents.case(case_row[0])
    report = documents.report(report_row[0])
    proposal_row = connection.execute(
        "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
        (decision.proposal_set_id,),
    ).fetchone()
    # The outcome set of the decision's own generation: leaving
    # Automatic with the policy unchanged projects the same case again
    # under a new generation (#1568).
    outcome_row = connection.execute(
        "SELECT document FROM shadow_decision_outcomes WHERE review_case_id=? "
        "AND report_id=? AND proposal_set_id=? AND resolved_policy_id=? "
        "AND json_extract(document,'$.policy_generation')=?",
        (
            decision.review_case_id,
            decision.report_id,
            decision.proposal_set_id,
            decision.resolved_policy_id,
            decision.policy_generation if type(decision) is AutomaticDecision else None,
        ),
    ).fetchone()
    if proposal_row is None or (
        type(decision) is AutomaticDecision and outcome_row is None
    ):
        raise FieldEffectError("persistence")
    proposal_set = documents.proposal_of(case, proposal_row[0])
    source_outcome = (
        None
        if type(decision) is CoverAutomaticDecision
        else documents.outcome(outcome_row[0])
    )
    if (
        decision.destination != record.destination
        or decision.target_fingerprint != record.target_fingerprint
        or report.target.connection != record.connection
        or report.target.library != record.library
        or report.target.item != record.work_id
    ):
        raise FieldEffectError("persistence")
    # TargetFacts always serialises "fields" as a list of field objects.
    target = next(
        (
            value
            for value in cast("list[object]", case.target.get("fields", ()))
            if type(value) is dict and value.get("destination") == record.destination
        ),
        None,
    )
    # A case holds one proposal for a destination, so the others are not built.
    proposal = case.proposal(record.destination)
    if proposal is not None and proposal["proposal_id"] != decision.proposal_id:
        proposal = None
    result = proposal.get("result") if type(proposal) is dict else None
    alternatives = result.get("alternatives") if type(result) is dict else None
    if type(target) is not dict or target.get("state") not in {
        "value",
        "null",
        "empty",
        "missing",
    }:
        raise FieldEffectError("persistence")
    pre_value = target.get("value") if target["state"] == "value" else None
    if type(decision) is CoverAutomaticDecision:
        consideration_row = connection.execute(
            "SELECT consideration.document,report.document,report.document_digest,consideration.document_digest,consideration.report_id FROM current_cover_considerations current "
            "JOIN cover_considerations consideration ON consideration.consideration_id=current.consideration_id "
            "LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id "
            "WHERE current.review_case_id=? AND current.consideration_id=?",
            (decision.review_case_id, decision.consideration_id),
        ).fetchone()
        if consideration_row is None:
            raise FieldEffectError("persistence")
        value = _cover_automatic_decision_value(
            connection,
            decision,
            case,
            report,
            proposal_set,
            expand_cover_consideration(*consideration_row),
        )
    else:
        if source_outcome is None:
            raise FieldEffectError("persistence")
        value = _automatic_decision_value(
            cast(AutomaticDecision, decision),
            case,
            report,
            proposal_set,
            source_outcome,
            proposal_genre_list(
                connection, proposal_set.proposal_set_id, report.target.library
            )[1],
        )
    if decision.outcome == "keep_current":
        if value is not None:
            raise FieldEffectError("persistence")
        desired = pre_value
    else:
        # `_automatic_decision_value` already bound any other candidate, which
        # need not be one of the case's alternatives: an audiobook's tag union.
        if type(decision) is CoverAutomaticDecision and not any(
            type(item) is dict and item.get("alternative_id") == decision.candidate_id
            for item in alternatives or ()
        ):
            raise FieldEffectError("persistence")
        desired = project_decision_value(record.destination, value)
    explicit_absence_preservation = (
        type(decision) is AutomaticDecision
        and decision.destination == "explicit"
        and decision.policy_category == "explicit"
        and decision.policy_option == "adult_product:audiobook_explicit_preserve"
        and decision.outcome == "keep_current"
        and pre_value is None
        and desired is None
    )
    if (
        not explicit_absence_preservation
        and not values_match(TargetDestination(record.destination), pre_value, desired)
    ) or record.target_version != field_value_version(record.destination, pre_value):
        raise FieldEffectError("persistence")


def _validate_authored_no_change(
    record: FieldEffectNoChange,
    authored: AuthoredDescriptionDecision,
    candidate: DescriptionAdviceCandidate,
    report: MetadataReport | None,
) -> None:
    """An authored description's no-change row holds its decision's facts
    and, while the report it was compared against is there, the advice is
    the value that report showed."""
    # The advice is compared as it is written: its visible text, by the same
    # reading the write uses (#1995). Text the reader refuses was never
    # recordable.
    advised = read_description(candidate.output.description)[0]
    if (
        type(advised) is not str
        or authored.review_case_id != record.review_case_id
        or authored.report_id != record.report_id
        or authored.target_fingerprint != record.target_fingerprint
        or authored.origin != record.origin
        or record.destination != "description"
    ):
        raise FieldEffectError("persistence")
    if report is None:
        return
    target = next(
        field
        for field in report.target.fields
        if field.destination is TargetDestination.DESCRIPTION
    )
    before = target.value if target.state.value == "value" else None
    if (
        report.target.connection != record.connection
        or report.target.library != record.library
        or report.target.item != record.work_id
        or not values_match(TargetDestination.DESCRIPTION, before, advised)
        or record.target_version != field_value_version("description", before)
    ):
        raise FieldEffectError("persistence")


def _validate_no_change(
    connection: sqlite3.Connection,
    row: tuple[Any, ...] | sqlite3.Row,
    documents: _Documents,
) -> None:
    """One no-change row is canonical and agrees with the decision it names.

    An owner's decision is ledger and must be there: the row is checked
    against it always, and against its case and report while they are there.
    Automatic's decision is derived: where it is there the row is checked
    against it in full, and where a regeneration took it the row stands on
    its own shape (ADR-0108).
    """
    record = FieldEffectNoChange.create(
        decision_id=row[0],
        review_case_id=row[1],
        report_id=row[2],
        connection=row[3],
        library=row[4],
        work_id=row[5],
        destination=row[6],
        target_fingerprint=row[7],
        target_version=row[8],
        occurred_at=row[10],
        origin=row[9],
    )
    if row[9] != record.origin or row[11] != record.event_id:
        raise FieldEffectError("persistence")
    # The owner's authored description keeps the candidate it chose;
    # Automatic's names the candidate row, which must then be there.
    authored_row = connection.execute(
        "SELECT document,candidate_document FROM owner_authored_descriptions "
        "WHERE decision_id=? UNION ALL SELECT d.document,c.document "
        "FROM automatic_description_decisions d LEFT JOIN "
        "description_advice_candidates c ON c.candidate_id=d.candidate_id "
        "WHERE d.decision_id=?",
        (record.decision_id,) * 2,
    ).fetchone()
    if authored_row is not None:
        report_row = connection.execute(
            "SELECT document FROM metadata_reports WHERE report_id=?",
            (record.report_id,),
        ).fetchone()
        if record.origin != "human" and (authored_row[1] is None or report_row is None):
            raise FieldEffectError("persistence")
        _validate_authored_no_change(
            record,
            AuthoredDescriptionDecision.from_json(authored_row[0]),
            DescriptionAdviceCandidate.from_json(authored_row[1]),
            None if report_row is None else documents.report(report_row[0]),
        )
        return
    human_row = connection.execute(
        "SELECT h.document,c.document FROM human_decisions h "
        "LEFT JOIN review_cases c ON c.review_case_id=h.review_case_id "
        "WHERE h.decision_id=?",
        (record.decision_id,),
    ).fetchone()
    if human_row is not None:
        _validate_owner_no_change(connection, record, human_row, documents)
        return
    decision_row = connection.execute(
        "SELECT document FROM automatic_decisions WHERE decision_id=? "
        "UNION ALL SELECT json_extract(document,'$.decision_document') "
        "FROM automatic_cover_selections WHERE decision_id=?",
        (record.decision_id, record.decision_id),
    ).fetchone()
    if decision_row is not None:
        _validate_automatic_no_change(connection, record, decision_row[0], documents)
    elif record.origin == "human":
        raise FieldEffectError("persistence")


def _validate_no_changes(
    connection: sqlite3.Connection,
    documents: _Documents,
    held: Callable[[object], None] | None = None,
) -> None:
    """Each no-change row is canonical and agrees with the decision it names.

    The rows are checked a report at a time, so ``documents`` parses each
    work's documents once. When that refuses a row, the rows are checked again
    in the table's own order with fresh parsers, and the first refusal of that
    second walk is the one raised: a database with several defects reports the
    same one whatever order the first walk read them in.

    `held` is told each report the first walk has just checked, while
    ``documents`` still holds it. It must raise nothing.
    """
    rows = connection.execute(
        "SELECT decision_id,review_case_id,report_id,connection_name,library_name,work_id,destination,target_fingerprint,target_version,origin,occurred_at,event_id FROM field_effect_no_changes"
    ).fetchall()
    try:
        # Sorted here and not by the statement, which would sort through a
        # temporary file; `str` orders whatever a column holds.
        for report_id, named in groupby(
            sorted(rows, key=lambda row: (str(row[2]), str(row[1]))),
            key=lambda row: row[2],
        ):
            for row in named:
                _validate_no_change(connection, row, documents)
            if held is not None:
                held(report_id)
    except Exception:
        documents = _Documents()
        for row in rows:
            _validate_no_change(connection, row, documents)
        raise


def _validate_companion_decisions(
    connection: sqlite3.Connection,
    operation: FieldEffectOperation,
    companion: FieldEffectPlan,
    bundle_id: str,
    documents: _Documents,
    *,
    offline: bool = False,
    current: frozenset[str] = frozenset(),
) -> None:
    """A title plan with its subtitle companion holds what its two automatic
    decisions chose from their case, report, proposals and outcome set.

    `offline` is regenerate-derived's ledger-only admission, which reads the
    ledger beside an empty derived partition: there a live plan's missing
    decision is expected, and the run decides what becomes of the plan.
    `current` names the decisions whose authority is current.
    """
    plan = operation.plan
    # Its decisions are derived. A live plan keeps every check while its
    # authority is current; a regeneration withdraws the authority of every
    # plan it keeps, which it keeps only for its read-back, before it drops
    # the decisions (#2200). An ended one is checked against each decision
    # that is there (ADR-0108).
    live = operation.state not in TERMINAL_STATES or (
        operation.state,
        operation.failure,
    ) == ("stale", "connection")
    for member in (plan, companion):
        decision_row = connection.execute(
            "SELECT document FROM automatic_decisions WHERE decision_id=?",
            (member.authority.decision_id,),
        ).fetchone()
        if decision_row is None:
            if live and not offline and member.authority.decision_id in current:
                raise FieldEffectError("invalid_operation")
            continue
        decision = AutomaticDecision.from_json(decision_row[0])
        case_row = connection.execute(
            "SELECT document FROM review_cases WHERE review_case_id=?",
            (decision.review_case_id,),
        ).fetchone()
        report_row = connection.execute(
            "SELECT document FROM metadata_reports WHERE report_id=?",
            (decision.report_id,),
        ).fetchone()
        proposal_row = connection.execute(
            "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
            (decision.proposal_set_id,),
        ).fetchone()
        outcome_row = connection.execute(
            "SELECT document FROM shadow_decision_outcomes WHERE review_case_id=? AND report_id=? AND proposal_set_id=? AND resolved_policy_id=? "
            "AND json_extract(document,'$.policy_generation')=?",
            (
                decision.review_case_id,
                decision.report_id,
                decision.proposal_set_id,
                decision.resolved_policy_id,
                decision.policy_generation,
            ),
        ).fetchone()
        if any(
            row is None for row in (case_row, report_row, proposal_row, outcome_row)
        ):
            raise FieldEffectError("invalid_operation")
        report = documents.report(report_row[0])
        case = documents.case(case_row[0])
        value = _automatic_decision_value(
            decision,
            case,
            report,
            documents.proposal_of(case, proposal_row[0]),
            documents.outcome(outcome_row[0]),
            proposal_genre_list(
                connection, decision.proposal_set_id, report.target.library
            )[1],
        )
        target_field = canonical_target_fields(report.target.fields)[
            TargetDestination(member.destination)
        ]
        previous = (
            target_field.value if target_field.state is TargetFieldState.VALUE else None
        )
        if (
            decision.bundle_id != bundle_id
            or member.pre_value != previous
            or member.desired_value != project_decision_value(member.destination, value)
            or member.target_version
            != field_value_version(member.destination, previous)
            or member.dependency_digests != (report.target.fingerprint,)
        ):
            raise FieldEffectError("invalid_operation")


def _validate_consents(
    connection: sqlite3.Connection,
) -> dict[str, tuple[EffectConsent, bool, int]]:
    """Each consent row, canonical, by id. A carried or added consent names
    a retired predecessor of its connection, library and action, and the
    activation or run recorded as carrying it, so no carry can have widened
    what the owner granted: a carry keeps the destination, and a run adds
    only a destination the format it ran from did not have (#1370, #2184)."""
    consents: dict[str, tuple[EffectConsent, bool, int]] = {}
    bases: list[tuple[EffectConsent, dict[str, object]]] = []
    for consent_id, current, updated_at, document in connection.execute(
        "SELECT consent_id,current,updated_at,document FROM field_effect_consents"
    ):
        raw = json.loads(document)
        if (
            not _consent_state(raw)
            or (raw["current"], raw["updated_at"]) != (bool(current), updated_at)
            or canonical_effect_json(raw) != document
        ):
            raise FieldEffectError("invalid_consent")
        consent = EffectConsent.from_data(raw["consent"])
        if consent_id != consent.consent_id:
            raise FieldEffectError("invalid_consent")
        consents[consent_id] = (consent, bool(current), updated_at)
        if raw["basis"]["kind"] != "owner_grant":
            bases.append((consent, raw["basis"]))
    for consent, basis in bases:
        added = basis["kind"] == "upgrade_added"
        predecessor = consents.get(
            cast(str, basis["held_by" if added else "carried_from"])
        )
        if basis["kind"] == "policy_activation":
            recorded = connection.execute(
                "SELECT 1 FROM metadata_policy_transitions WHERE transition_id=?",
                (basis["transition_id"],),
            ).fetchone()
        else:
            recorded = connection.execute(
                "SELECT ledger_format_version_before FROM derived_regenerations "
                "WHERE derived_epoch_after=?",
                (basis["derived_epoch"],),
            ).fetchone()
        if (
            predecessor is None
            or recorded is None
            or predecessor[1]
            or (
                predecessor[0].connection,
                predecessor[0].library,
                predecessor[0].action,
            )
            != (consent.connection, consent.library, consent.action)
            or (predecessor[0].destination == consent.destination) == added
            or (
                added
                and consent.destination
                in ledger_migrations.CONSENT_ENVELOPES[recorded[0]][1]
            )
        ):
            raise FieldEffectError("invalid_consent")
    return consents


def _event_address(event: dict[str, object], document: str) -> str:
    """The id a write event's content gives it.

    `document` is what `event` was just found to write, so what it writes without
    its id is that text without the member that holds it, which another member
    always follows (#2852). Text that does not hold that member exactly once is
    written out again.
    """
    member = f'"event_id":"{event["event_id"]}",'
    addressed = (
        document.replace(member, "")
        if document.count(member) == 1
        else canonical_effect_json(
            {key: value for key, value in event.items() if key != "event_id"}
        )
    )
    return "effect_event_" + hashlib.sha256(addressed.encode()).hexdigest()


def _validate_field_effect_state(
    connection: sqlite3.Connection,
    *,
    offline: bool = False,
    parse_report: Callable[[str], MetadataReport] | None = None,
    held: Callable[[object], None] | None = None,
) -> None:
    """Fail closed on any non-canonical field-effect envelope or row mismatch.

    `offline` relaxes one live-row check for regenerate-derived's ledger-only
    admission (see `_validate_companion_decisions`); nothing else changes.
    `parse_report` is the root's own report parser, where it has one, and `held`
    is what `_validate_no_changes` tells of each report.
    """
    documents = _Documents(parse_report)
    try:
        _validate_no_changes(connection, documents, held)
        control = connection.execute(
            "SELECT singleton,paused,updated_at FROM field_effect_control"
        ).fetchall()
        if (
            len(control) != 1
            or control[0][0] != 1
            or control[0][1] not in (0, 1)
            or not non_negative_integer(control[0][2])
        ):
            raise FieldEffectError("invalid_control")

        suspension = closed_document(
            "connection",
            "destination",
            "reason",
            "scope",
            "updated_at",
            schema_version=literal("field-effect-suspension-v1"),
        )
        for (
            scope,
            connection_name,
            destination,
            reason,
            updated_at,
            document,
        ) in connection.execute(
            "SELECT scope,connection_name,destination,reason,updated_at,document "
            "FROM field_effect_suspensions"
        ):
            raw = json.loads(document)
            if (
                not suspension(raw)
                or (
                    raw["scope"],
                    raw["connection"],
                    raw["destination"],
                    raw["reason"],
                    raw["updated_at"],
                )
                != (scope, connection_name, destination, reason, updated_at)
                or canonical_effect_json(raw) != document
            ):
                raise FieldEffectError("invalid_suspension")

        authorities: dict[str, tuple[EffectAuthority, bool, int]] = {}
        authority_state = closed_document(
            schema_version=literal("field-effect-authority-state-v1"),
            current=boolean,
            updated_at=non_negative_integer,
            authority=closed_document(
                "decision_id",
                "origin",
                "outcome",
                "policy_identity",
                "qualification_identity",
                "review_case_id",
                "source",
                "target_fingerprint",
            ),
        )
        for decision_id, current, updated_at, document in connection.execute(
            "SELECT decision_id,current,updated_at,document FROM field_effect_authorities"
        ):
            raw = json.loads(document)
            if (
                not authority_state(raw)
                or (raw["current"], raw["updated_at"]) != (bool(current), updated_at)
                or canonical_effect_json(raw) != document
            ):
                raise FieldEffectError("invalid_authority")
            item = raw["authority"]
            authority = EffectAuthority(
                item["decision_id"],
                item["review_case_id"],
                item["target_fingerprint"],
                item["source"],
                item["origin"],
                item["outcome"],
                item["policy_identity"],
                item["qualification_identity"],
            )
            if decision_id != authority.decision_id or item != authority_to_data(
                authority
            ):
                raise FieldEffectError("invalid_authority")
            authorities[decision_id] = (authority, bool(current), updated_at)

        consents = _validate_consents(connection)

        current = frozenset(
            decision_id for decision_id, (_, held, _) in authorities.items() if held
        )
        operations: dict[str, FieldEffectOperation] = {}
        # Rebound below both from a parsed document and from a dict lookup.
        operation: FieldEffectOperation | None
        for row in connection.execute(
            "SELECT plan_id,decision_id,connection_name,library_name,work_id,destination,state,attempt,updated_at,document FROM field_effects"
        ):
            operation = FieldEffectOperation.from_json(row[9])
            plan = operation.plan
            expected = (
                plan.plan_id,
                plan.authority.decision_id,
                plan.connection,
                plan.library,
                plan.work_id,
                plan.destination,
                operation.state,
                operation.attempt,
                operation.updated_at,
            )
            if (
                row[:9] != expected
                or canonical_effect_json(operation.to_data()) != row[9]
                or plan.authority.decision_id not in authorities
                or plan.consent.consent_id not in consents
                or authorities[plan.authority.decision_id][0] != plan.authority
                or consents[plan.consent.consent_id][0] != plan.consent
            ):
                raise FieldEffectError("invalid_operation")
            companion = plan.subtitle_plan()
            if companion is not None and (
                companion.authority.decision_id not in authorities
                or companion.consent.consent_id not in consents
                or authorities[companion.authority.decision_id][0]
                != companion.authority
                or consents[companion.consent.consent_id][0] != companion.consent
            ):
                raise FieldEffectError("invalid_operation")
            if companion is not None and plan.subtitle_companion is not None:
                _validate_companion_decisions(
                    connection,
                    operation,
                    companion,
                    plan.subtitle_companion.bundle_id,
                    documents,
                    offline=offline,
                    current=current,
                )
            operations[plan.plan_id] = operation

        event = closed_document(
            "decision_id",
            "desired_value",
            "destination",
            "event_id",
            "origin",
            "plan_id",
            "pre_value",
            schema_version=literal(FIELD_EFFECT_EVENT_SCHEMA),
            sequence=bounded_integer(1),
            attempt=bounded_integer(0, 3),
            occurred_at=non_negative_integer,
            kind=text,
            state=text,
            failure=FIELD_EFFECT_FAILURES.__contains__,
        )
        next_sequence: dict[str, int] = {}
        last_events: dict[str, dict[str, object]] = {}
        for (
            event_id,
            plan_id,
            sequence,
            kind,
            occurred_at,
            document,
        ) in connection.execute(
            "SELECT event_id,plan_id,sequence,kind,occurred_at,document FROM field_effect_events ORDER BY plan_id,sequence"
        ):
            raw = json.loads(document)
            operation = operations.get(plan_id)
            expected_sequence = next_sequence.get(plan_id, 1)
            if (
                operation is None
                or not event(
                    {
                        **{
                            key: value
                            for key, value in raw.items()
                            if key != "subtitle_companion"
                        },
                        "schema_version": FIELD_EFFECT_EVENT_SCHEMA,
                    }
                )
                or raw.get("schema_version")
                != (
                    "field-effect-title-subtitle-event-v1"
                    if operation.plan.subtitle_companion is not None
                    else FIELD_EFFECT_EVENT_SCHEMA
                )
                or ("subtitle_companion" in raw)
                != (operation.plan.subtitle_companion is not None)
                or raw.get("subtitle_companion")
                != (
                    operation.plan.subtitle_companion.to_data()
                    if operation.plan.subtitle_companion is not None
                    else None
                )
                or (
                    raw["event_id"],
                    raw["plan_id"],
                    raw["sequence"],
                    raw["kind"],
                    raw["occurred_at"],
                )
                != (event_id, plan_id, sequence, kind, occurred_at)
                or sequence != expected_sequence
                or raw["decision_id"] != operation.plan.authority.decision_id
                or raw["origin"] != operation.plan.authority.origin
                or raw["destination"] != operation.plan.destination
                or raw["pre_value"] != operation.plan.pre_value
                or raw["desired_value"] != operation.plan.desired_value
                or raw["state"] != kind
                or canonical_effect_json(raw) != document
                or event_id != _event_address(raw, document)
            ):
                raise FieldEffectError("invalid_event")
            next_sequence[plan_id] = expected_sequence + 1
            last_events[plan_id] = raw
        if (
            set(next_sequence) != set(operations)
            or set(authorities)
            != {
                member.authority.decision_id
                for value in operations.values()
                for member in (value.plan, value.plan.subtitle_plan())
                if member is not None
            }
            or not {
                member.consent.consent_id
                for value in operations.values()
                for member in (value.plan, value.plan.subtitle_plan())
                if member is not None
            }.issubset(consents)
        ):
            raise FieldEffectError("invalid_event")
        for plan_id, operation in operations.items():
            last = last_events[plan_id]
            if (last["state"], last["attempt"], last["failure"]) != (
                operation.state,
                operation.attempt,
                operation.failure,
            ):
                raise FieldEffectError("invalid_event")

        action = closed_document(
            "action_id",
            "plan_id",
            schema_version=literal("field-effect-action-v1"),
            attempt=bounded_integer(0, 3),
            updated_at=non_negative_integer,
            kind=text,
            state=text,
        )
        actions: dict[tuple[str, str], tuple[str, int]] = {}
        for (
            action_id,
            plan_id,
            kind,
            state,
            attempt,
            updated_at,
            document,
        ) in connection.execute(
            "SELECT action_id,plan_id,kind,state,attempt,updated_at,document FROM field_effect_actions"
        ):
            raw = json.loads(document)
            if (
                plan_id not in operations
                or not action(raw)
                or (
                    raw["action_id"],
                    raw["plan_id"],
                    raw["kind"],
                    raw["state"],
                    raw["attempt"],
                    raw["updated_at"],
                )
                != (action_id, plan_id, kind, state, attempt, updated_at)
                or canonical_effect_json(raw) != document
                or action_id
                != "effect_action_"
                + hashlib.sha256(f"{plan_id}:{kind}".encode()).hexdigest()
            ):
                raise FieldEffectError("invalid_action")
            actions[(plan_id, kind)] = (state, attempt)
        for plan_id, operation in operations.items():
            targeted = actions.get((plan_id, "targeted_read"))
            if (operation.state == "reconciling") != (
                targeted is not None and targeted[0] in {"pending", "claimed"}
            ) or (
                targeted is not None
                and operation.state != "reconciling"
                and targeted[0] != "completed"
            ):
                raise FieldEffectError("invalid_action")
        for (plan_id, kind), (state, _) in actions.items():
            if kind == "forward_reevaluation" and (
                state not in {"pending", "claimed", "completed"}
                or operations[plan_id].failure != "third_value"
            ):
                raise FieldEffectError("invalid_action")

        cleanup = closed_document(
            "plan_id",
            schema_version=literal("field-effect-cleanup-v1"),
            attempt=bounded_integer(0, 3),
            updated_at=non_negative_integer,
            state=text,
        )
        cleanups: set[str] = set()
        for plan_id, state, attempt, updated_at, document in connection.execute(
            "SELECT plan_id,state,attempt,updated_at,document FROM field_effect_cleanups"
        ):
            raw = json.loads(document)
            operation = operations.get(plan_id)
            if (
                operation is None
                or operation.plan.destination != "cover"
                or operation.state not in TERMINAL_STATES
                or (operation.state, operation.failure) == ("stale", "connection")
                or not cleanup(raw)
                or (raw["plan_id"], raw["state"], raw["attempt"], raw["updated_at"])
                != (plan_id, state, attempt, updated_at)
                or canonical_effect_json(raw) != document
            ):
                raise FieldEffectError("invalid_cleanup")
            cleanups.add(plan_id)
        # A cover waiting for its connection has no cleanup until it ends (#1415).
        expected_cleanups = {
            plan_id
            for plan_id, operation in operations.items()
            if operation.plan.destination == "cover"
            and operation.state in TERMINAL_STATES
            and (operation.state, operation.failure) != ("stale", "connection")
        }
        if cleanups != expected_cleanups:
            raise FieldEffectError("invalid_cleanup")

        # An original kept for Put back is bound to the automatic plan that
        # replaced it, and every bound plan that ended unverified owes its
        # removal (#1363).
        bound: set[str] = set()
        for (
            plan_id,
            decision_id,
            connection_name,
            library_name,
            work_id,
            digest,
        ) in connection.execute(
            "SELECT plan_id,decision_id,connection_name,library_name,work_id,"
            "original_digest FROM retained_cover_bindings"
        ):
            operation = operations.get(plan_id)
            if (
                operation is None
                or operation.plan.destination != "cover"
                or operation.plan.authority.origin != "automatic_policy"
                or operation.plan.pre_value != "cover_" + digest
                or (decision_id, connection_name, library_name, work_id)
                != (
                    operation.plan.authority.decision_id,
                    operation.plan.connection,
                    operation.plan.library,
                    operation.plan.work_id,
                )
            ):
                raise FieldEffectError("invalid_retained_cover")
            bound.add(plan_id)
        removals = dict(
            connection.execute("SELECT plan_id,reason FROM retained_cover_removals")
        )
        for plan_id in bound | set(removals):
            operation = operations.get(plan_id)
            if operation is None or plan_id not in bound:
                raise FieldEffectError("invalid_retained_cover")
            # An unverified end always owes its removal; a verified switch
            # owes one only once it left the bounded list.
            reason = removals.get(plan_id)
            if operation.state == "verified":
                owed = reason in {None, "released"}
            elif operation.state in TERMINAL_STATES and (
                operation.state,
                operation.failure,
            ) != ("stale", "connection"):
                owed = reason == "unverified"
            else:
                owed = reason is None
            if not owed:
                raise FieldEffectError("invalid_retained_cover")
        # Every verified switch that kept an original is listed, and nothing
        # else is: the list order is the order of verification.
        listed = {
            row[0]
            for row in connection.execute("SELECT plan_id FROM retained_cover_listings")
        }
        if listed != {
            plan_id for plan_id in bound if operations[plan_id].state == "verified"
        }:
            raise FieldEffectError("invalid_retained_cover")
    except (
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
        sqlite3.Error,
    ) as error:
        raise MetadataReportError("database is unavailable or incompatible") from error
