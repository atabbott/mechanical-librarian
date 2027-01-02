"""Read-only projections of admitted rich metadata proposals.

This module does not admit new evidence or schedule effects. It turns one exact
report/proposal pair into a bounded explanation of the owner policy, with only
the option-specific retained-evidence checks needed for manual preview.
"""

from __future__ import annotations

from mechanical_librarian.domain.audiobook_corroboration import admitted_audiobook_identity

import hashlib
import json
import re
from dataclasses import dataclass, replace
from collections.abc import Sequence
from typing import Final, Literal, TypeGuard, cast

from mechanical_librarian.domain.agreed_series import (
    agreed_series,
    lists_numbered_apart,
    numbers_book_within_itself,
    source_title_gives_another_number,
    title_gives_another_number,
)
from mechanical_librarian.domain.title_scope import names_other_edition
from mechanical_librarian.domain.audiobook_decision_qualification import (
    identity_for_effect,
    qualified_policy_bases,
)
from mechanical_librarian.domain.field_outcomes import (
    language_equivalence_class,
    language_is_unknown,
    language_names_one,
)
from mechanical_librarian.domain.field_value_comparison import (
    DESCRIPTION_VISIBLE_CUTOFFS,
    SYNOPSIS_MARKUP_TAG,
    audiobook_format_only_genres,
    canonical_text,
    cut_off_synopsis,
    description_extends,
    marketing_copy,
    catalogue_note,
    mostly_quoted_praise,
    one_text_form,
    plain_audiobook_synopsis,
    promotional_announcement,
    recognized_synopsis_placeholder,
    synopsis_header,
    synopsis_missing,
    values_match,
)
from mechanical_librarian.domain.evidence_bounds import without_spelling_marks
from mechanical_librarian.domain.genre_list import (
    GenreList,
    replace_genres,
    starter_genre_list,
    tidy_genres,
)
from mechanical_librarian.domain.kindle_inspection import automatic_excluded_format
from mechanical_librarian.domain.metadata_policy import ResolvedMetadataPolicy, destinations_for
from mechanical_librarian.domain.metadata_report import (
    AUDIO_FILE_FORMATS,
    MAX_TAGS,
    ClaimKind,
    ClaimScope,
    FieldState,
    IdentifierRelation,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidenceKind,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetField,
    TargetFieldState,
    TargetSeries,
    WorkIdentityContradiction,
    field_evidence_providers,
    isbn_family,
    normalize_title,
    names_no_value,
    title_key,
    provider_candidate_work_identity_contradiction,
    report_work_identity_context,
)
from mechanical_librarian.domain.proposal_set import (
    FILE_PAGE_ISBN_REASON,
    FILE_STATED_ISBN_REASON,
    RECORDING_ASSOCIATED_ISBN_REASON,
    VERIFIED_MANIFESTATION_ISBN_REASON,
    BibliographicSelectionKind,
    LevelEvidence,
    ProposalAlternative,
    ProposalAssessment,
    ProposalOutcome,
    ProposalResult,
    ProposalSet,
    ProposalValue,
    ProposalValueKind,
    bibliographic_tokens,
    canonical_target_fields,
    case_series_names,
    contains_exact_component,
    level_evidence,
    level_fill_evidence,
    malformed_identifier,
    only_another_book,
    other_book_references,
    ordinary_provider_description_source_is_safe,
    provider_candidate_represents_target_series_work,
    provider_candidate_represents_target_work,
    segment_corroboration,
    series_bundle_dominates,
    series_name_equivalence_key,
    subtitle_restates_series,
)
from mechanical_librarian.domain.proven_record import (
    EMPTY_TARGET_STATES,
    Record,
    any_failed_lookup_kind,
    author_grouping,
    failed_lookup_kind,
    first_refusal,
    holds_several_books,
    item_language_values,
    item_languages,
    language_classes,
    own_identifier_lookup,
    proof_records,
    proven_record_refusal,
    record_contradicts_book,
    record_proves_book,
    source_language_differs,
    source_language_values,
    stated_languages,
)
from mechanical_librarian.domain.rich_metadata_qualification import (
    F20_PASSING_AUTOMATIC_OPTIONS,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

RICH_PREVIEW_DESTINATIONS: Final = {
    "subtitle": TargetDestination.SUBTITLE,
    "series": TargetDestination.SERIES,
    "genres": TargetDestination.GENRES,
    "tags": TargetDestination.TAGS,
    "description_fill": TargetDestination.DESCRIPTION,
    "isbn_form": TargetDestination.ISBN,
    "asin": TargetDestination.ASIN,
    "explicit": TargetDestination.EXPLICIT,
}
_EMPTY: Final = frozenset(
    {TargetFieldState.MISSING, TargetFieldState.NULL, TargetFieldState.EMPTY}
)
# The fill options that take the series the evidence agrees on.
_FIRST_SERIES_OPTIONS: Final = frozenset({"primary_narrative", "source_order"})
_ISBN13: Final = re.compile(r"^97[89][0-9]{10}$")
_SUBTITLE_SEPARATORS: Final = (": ", " — ", " – ", " - ")
_DESCRIPTION_AUTHORITY_ORDER: Final = (
    "hardcover",
    "google_books",
    "open_library",
)


class RichMetadataPreviewError(ValueError):
    """The exact immutable preview inputs do not belong together."""


@dataclass(frozen=True, slots=True)
class _RetainedClaim:
    claim: object
    provider: object | None
    candidate: object | None


@dataclass(frozen=True, slots=True)
class _AutomaticWorkEvidence:
    alternatives: tuple[ProposalAlternative, ...]
    references: dict[str, tuple[str, ...]]
    audiobook: bool = False
    sources: tuple[ProviderCandidate, ...] = ()
    # Some alternative lost every source to the language gate (#1317).
    language_withheld: bool = False
    # Why no alternative may fill an empty field, when none may (#1311).
    refusal: str | None = None
    # The genre lists that still compete with an empty field's fill (#1311).
    competing: tuple[ProposalAlternative, ...] | None = None


def _retained_claims(
    report: MetadataReport, level: LevelEvidence | None = None
) -> dict[str, _RetainedClaim]:
    """Index only evidence retained by this exact report; opaque IDs never infer.

    The level derivation also indexes the retained refused answers its level
    admits (#1355, S10), so their claims back the level set's alternatives.
    """
    values: dict[str, _RetainedClaim] = {}
    for claim in report.local_claims:
        _remember_claim(values, claim.reference, _RetainedClaim(claim, None, None))
    for provider in field_evidence_providers(report):
        for candidate in (
            provider.candidates if level is None else level.candidates(provider)
        ):
            for claim in candidate.claims:
                _remember_claim(values, claim.reference, _RetainedClaim(claim, provider, candidate))
    return values


def _remember_claim(values: dict[str, _RetainedClaim], reference: object, value: _RetainedClaim) -> None:
    if type(reference) is not str or reference in values:
        raise RichMetadataPreviewError("rich preview evidence binding is invalid")
    values[reference] = value


def _automatic_work_evidence(
    report: MetadataReport,
    result: ProposalResult,
    retained_claims: dict[str, _RetainedClaim],
    level: LevelEvidence | None = None,
) -> _AutomaticWorkEvidence:
    """Keep automatic field evidence backed by the exact target work.

    In the level derivation a level admission counts as the target work
    (#1355, S10); the live derivation passes no level.
    """

    if result.destination is TargetDestination.DESCRIPTION and (
        _target_empty(report, TargetDestination.DESCRIPTION)
        or _ebook_description_missing(report)
    ):
        # A record proven only by its main title and authors fills what no other
        # record does, and never takes the place of one that would (#3075).
        first = _fill_evidence(
            report, result, retained_claims, level, "description", main_title=False
        )
        if (
            report.audio is not None
            or _automatic_description_candidate(result, first, retained_claims)[0]
            is not None
        ):
            return first
        return _fill_evidence(report, result, retained_claims, level, "description")

    def represents(provider: ProviderObservation, candidate: ProviderCandidate) -> bool:
        if level is None:
            return provider_candidate_represents_target_work(report, provider, candidate)
        return level.represents(provider, candidate)

    alternatives: list[ProposalAlternative] = []
    references: dict[str, tuple[str, ...]] = {}
    for alternative in result.alternatives:
        admitted = tuple(
            reference
            for reference in alternative.evidence_references
            if (retained := retained_claims.get(reference)) is not None
            and type(retained.provider) is ProviderObservation
            and type(retained.candidate) is ProviderCandidate
            and represents(retained.provider, retained.candidate)
        )
        if admitted:
            alternatives.append(alternative)
            references[alternative.alternative_id] = admitted
    evidence = _AutomaticWorkEvidence(
        tuple(alternatives),
        references,
        report.audio is not None,
        tuple(
            candidate
            for provider in field_evidence_providers(report)
            for candidate in (
                provider.candidates if level is None else level.candidates(provider)
            )
            if represents(provider, candidate)
        ),
    )
    if result.destination is TargetDestination.DESCRIPTION:
        return _language_gated(report, evidence, retained_claims, taxonomy=False)
    return evidence


def _automatic_genre_evidence(
    report: MetadataReport,
    result: ProposalResult,
    retained_claims: dict[str, _RetainedClaim],
    level: LevelEvidence | None = None,
    *,
    main_title: bool = True,
) -> _AutomaticWorkEvidence:
    """Remove only genre evidence that explicitly contradicts the target work.

    The level derivation classifies through its level's initials fold
    (#1355, S10); the live derivation keeps the classifier's default.

    An empty field takes the one-proven-record rule (#1311): only a list that
    passes it may fill, and every list main keeps still competes, so a source
    that offers another list for this book still leaves the choice to you.
    """
    if not _target_empty(report, TargetDestination.GENRES):
        return _uncontradicted_genre_evidence(report, result, retained_claims, level)
    # A record the book's own ISBN or ASIN lookup returned and that proves
    # the book contradicts no empty field, so its list still competes (#1311).
    kept = _uncontradicted_genre_evidence(
        report,
        result,
        retained_claims,
        level,
        identifier_lookups=True,
        main_title=main_title,
    )
    filled = _fill_evidence(
        report, result, retained_claims, level, "genres", main_title=main_title
    )
    competing = tuple(
        alternative
        for alternative in kept.alternatives
        if not (
            report.file.format in AUDIO_FILE_FORMATS
            and audiobook_format_only_genres(alternative.value.value)
        )
    )
    return replace(
        filled,
        competing=kept.alternatives,
        refusal=(
            "ambiguous_evidence"
            if not filled.alternatives and len(competing) > 1
            else filled.refusal
        ),
    )


def _uncontradicted_genre_evidence(
    report: MetadataReport,
    result: ProposalResult,
    retained_claims: dict[str, _RetainedClaim],
    level: LevelEvidence | None,
    *,
    identifier_lookups: bool = False,
    main_title: bool = True,
) -> _AutomaticWorkEvidence:
    """Main's genre evidence: every list some record does not contradict.

    With ``identifier_lookups``, for an empty field, the empty-fill reading
    decides (`_competes_for_empty_genres`, #1311).
    """
    context = report_work_identity_context(report)
    alternatives: list[ProposalAlternative] = []
    references: dict[str, tuple[str, ...]] = {}
    for alternative in result.alternatives:
        admitted = tuple(
            reference
            for reference in alternative.evidence_references
            if (retained := retained_claims.get(reference)) is None
            or type(retained.provider) is not ProviderObservation
            or type(retained.candidate) is not ProviderCandidate
            or context is None
            or (
                _competes_for_empty_genres(
                    report,
                    retained.provider,
                    retained.candidate,
                    level,
                    main_title=main_title,
                )
                if identifier_lookups
                else (
                    provider_candidate_work_identity_contradiction(
                        retained.candidate, *context
                    )
                    if level is None
                    else level.contradiction(retained.candidate, *context)
                )
                is not WorkIdentityContradiction.EXPLICIT
            )
        )
        if admitted:
            alternatives.append(alternative)
            references[alternative.alternative_id] = admitted
    return _language_gated(
        report,
        _AutomaticWorkEvidence(tuple(alternatives), references),
        retained_claims,
        taxonomy=True,
    )


def _competes_for_empty_genres(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
    level: LevelEvidence | None,
    *,
    main_title: bool,
) -> bool:
    """Whether a record's genre list competes for an empty field (#1311).

    A record the empty-fill reading does not contradict competes. One that
    only the book's own ISBN or ASIN lookup keeps from contradicting the book
    competes only where it also proves the book; otherwise it neither fills
    nor competes, as on main.
    """
    if not record_contradicts_book(
        report, provider, candidate, level, identifier_lookups=False
    ):
        return True
    return own_identifier_lookup(report, provider, candidate) and record_proves_book(
        report, provider, candidate, level, main_title=main_title
    )


def _target_empty(report: MetadataReport, destination: TargetDestination) -> bool:
    return any(
        field.destination is destination and field.state in EMPTY_TARGET_STATES
        for field in report.target.fields
    )


def _missing_synopsis(value: object) -> bool:
    """Whether a text holds no description: a placeholder, or cut off."""
    return cut_off_synopsis(value) or synopsis_missing(value, None)


def _ebook_description_missing(report: MetadataReport) -> bool:
    """Whether an ebook's description is a placeholder or a cut-off text.

    It is filled as an empty one is, so it needs the same proven record
    (#1311, #2992).
    """
    return report.audio is None and any(
        field.destination is TargetDestination.DESCRIPTION
        and field.state is TargetFieldState.VALUE
        and _missing_synopsis(field.value)
        for field in report.target.fields
    )


def _cited_records(
    references: tuple[str, ...], retained_claims: dict[str, _RetainedClaim]
) -> tuple[Record, ...]:
    """The provider records whose claims these references cite, in order."""
    return tuple(
        dict.fromkeys(
            (retained.provider, retained.candidate)
            for reference in references
            if (retained := retained_claims.get(reference)) is not None
            and type(retained.provider) is ProviderObservation
            and type(retained.candidate) is ProviderCandidate
        )
    )


def _fill_evidence(
    report: MetadataReport,
    result: ProposalResult,
    retained_claims: dict[str, _RetainedClaim],
    level: LevelEvidence | None,
    field: Literal["description", "genres"],
    *,
    main_title: bool = True,
) -> _AutomaticWorkEvidence:
    """An empty description or genres field's automatic evidence (#1311).

    An alternative takes part when `proven_record_refusal` passes for the
    records it cites, after an audiobook's language gate has withheld its
    other-language sources (#1317). Each cites only its proven records'
    claims, as a description did on main.
    """
    known = frozenset() if report.audio is None else item_languages(report)
    taxonomy = field == "genres"
    alternatives: list[ProposalAlternative] = []
    references: dict[str, tuple[str, ...]] = {}
    refusals: list[str] = []
    for alternative in result.alternatives:
        cited = tuple(
            reference
            for reference in alternative.evidence_references
            if (held := retained_claims.get(reference)) is not None
            and type(held.provider) is ProviderObservation
            and type(held.candidate) is ProviderCandidate
        )
        kept = tuple(
            reference
            for reference in cited
            if not known
            or not source_language_differs(
                cast(ProviderCandidate, retained_claims[reference].candidate),
                known,
                taxonomy=taxonomy,
            )
        )
        if cited and not kept:
            refusals.append("candidate_language_differs")
            continue
        records = _cited_records(kept, retained_claims)
        reason = proven_record_refusal(
            report, records, field, level=level, main_title=main_title
        )
        if reason is not None:
            refusals.append(reason)
            continue
        alternatives.append(alternative)
        references[alternative.alternative_id] = _proof_references(
            kept,
            retained_claims,
            proof_records(report, records, level=level, main_title=main_title),
        )
    sources = tuple(
        candidate
        for provider in field_evidence_providers(report)
        for candidate in (
            provider.candidates if level is None else level.candidates(provider)
        )
        if record_proves_book(
            report, provider, candidate, level, main_title=main_title
        )
        and not (
            known and source_language_differs(candidate, known, taxonomy=taxonomy)
        )
    )
    return _AutomaticWorkEvidence(
        tuple(alternatives),
        references,
        report.audio is not None,
        sources,
        refusal=None if alternatives else first_refusal(refusals),
    )


def _language_gated(
    report: MetadataReport,
    evidence: _AutomaticWorkEvidence,
    retained_claims: dict[str, _RetainedClaim],
    *,
    taxonomy: bool,
) -> _AutomaticWorkEvidence:
    """Withhold an audiobook's genre or synopsis sources in another language.

    The item's language is known from its own language claims or, with none,
    from its library's one declared language (#1315); with neither, nothing is
    gated. Its citations leave automatic election, an alternative left with
    none is withheld, and it stays choosable (#1317).

    A store files every edition under its own language's genre labels, so a
    genre source differs when it states another language or resolved in a
    marketplace whose catalogue is in none of the item's. A synopsis is the
    edition's own text: a stated language decides, and the marketplace only
    when the source states none.
    """
    known = frozenset() if report.audio is None else item_languages(report)
    if not known:
        return evidence

    def differs(reference: str) -> bool:
        held = retained_claims.get(reference)
        return (
            held is not None
            and type(held.candidate) is ProviderCandidate
            and source_language_differs(held.candidate, known, taxonomy=taxonomy)
        )

    alternatives: list[ProposalAlternative] = []
    references: dict[str, tuple[str, ...]] = {}
    for alternative in evidence.alternatives:
        kept = tuple(
            reference
            for reference in evidence.references[alternative.alternative_id]
            if not differs(reference)
        )
        if kept:
            alternatives.append(alternative)
            references[alternative.alternative_id] = kept
    return _AutomaticWorkEvidence(
        tuple(alternatives),
        references,
        evidence.audiobook,
        tuple(
            source
            for source in evidence.sources
            if not source_language_differs(source, known, taxonomy=taxonomy)
        ),
        len(alternatives) < len(evidence.alternatives),
    )


def _language_unreadable(value: str) -> bool:
    """Whether a value names something, and no language this product reads."""
    return (
        bool(value.strip())
        and not language_is_unknown(value)
        and language_equivalence_class(value) is None
    )


@dataclass(frozen=True, slots=True)
class RichFieldPreview:
    field: str
    option: str
    target_state: str
    current_value: object
    outcome: str
    desired_value: object | None
    reason: str | None
    narrowed_for_target: bool = False
    qualified_value: object | None = None
    source_candidate_id: str | None = None
    source_evidence_references: tuple[str, ...] = ()
    source_combination_ids: tuple[str, ...] = ()

    def to_data(self) -> dict[str, object]:
        return {
            "current_value": self.current_value,
            "desired_value": self.desired_value,
            "field": self.field,
            "narrowed_for_target": self.narrowed_for_target,
            "option": self.option,
            "outcome": self.outcome,
            "reason": self.reason,
            "qualified_value": self.qualified_value,
            "target_state": self.target_state,
        }


@dataclass(frozen=True, slots=True)
class SourcelessGenreTidy:
    """A book's own genres read through the list, with no source beside them."""

    candidate_id: str
    genres: tuple[str, ...]
    # The failed lookup it waits for: nothing is written until it answers.
    waits_for: ProviderQueryKind | None


# What a genres field records while such a lookup has not answered.
_FAILED_LOOKUP_REASONS: Final = {
    ProviderQueryKind.ISBN: "provider_failure_isbn",
    ProviderQueryKind.WORK: "provider_failure_work",
    ProviderQueryKind.ASIN: "provider_failure_asin",
}


@dataclass(frozen=True, slots=True)
class RichMetadataPreview:
    report_id: str
    proposal_set_id: str
    resolved_policy_id: str
    fields: tuple[RichFieldPreview, ...]

    def to_data(self) -> dict[str, object]:
        return {"fields": [field.to_data() for field in self.fields], "proposal_set_id": self.proposal_set_id, "report_id": self.report_id, "resolved_policy_id": self.resolved_policy_id}


def compile_rich_metadata_preview(
    policy: ResolvedMetadataPolicy,
    report: MetadataReport,
    proposal: ProposalSet,
    genre_list: GenreList,
    *,
    work_identity_level: WorkIdentityLevel = WorkIdentityLevel.IDENTIFIER,
) -> RichMetadataPreview:
    """Compile a no-effect preview from one exact, already-admitted pair.

    ``genre_list`` is the list the set was read with: genres are tidied and
    replaced through it (ADR-0118, decision 9).

    A wider ``work_identity_level`` projects a level set (#1355, S10): its
    level admissions back their alternatives. The live projection passes none,
    and reads a level only for the empty fields the set took from it (#2899).
    """
    if (
        type(policy) is not ResolvedMetadataPolicy
        or type(report) is not MetadataReport
        or type(proposal) is not ProposalSet
        or proposal.report_id != report.report_id
        or proposal.target_fingerprint != report.target.fingerprint
        or proposal.resolved_policy_id != policy.resolved_id
        or policy.library != report.target.library
    ):
        raise RichMetadataPreviewError("rich preview binding is invalid")
    targets = {field.destination: field for field in report.target.fields}
    results = {result.destination: result for result in proposal.results}
    options = dict(policy.options)
    destinations = destinations_for(policy, proposal.media_kind)
    set_level = level_evidence(report, work_identity_level)
    levels = {
        destination: set_level or level_fill_evidence(report, proposal, destination)
        for destination in RICH_PREVIEW_DESTINATIONS.values()
    }
    set_claims = _retained_claims(report, set_level)
    previews = tuple(
        _project_at(
            field,
            options[field],
            destinations[field],
            targets[destination],
            results[destination],
            proposal,
            report,
            set_claims
            if levels[destination] is set_level
            else _retained_claims(report, levels[destination]),
            levels[destination],
            genre_list,
        )
        for field, destination in RICH_PREVIEW_DESTINATIONS.items()
    )
    return RichMetadataPreview(report.report_id, proposal.proposal_set_id, policy.resolved_id, previews)


def select_automatic_taxonomy_candidate(
    report: MetadataReport,
    result: ProposalResult,
    field: str,
    option: str,
    level: LevelEvidence | None = None,
) -> tuple[ProposalAlternative | None, _AutomaticWorkEvidence]:
    """Select qualified taxonomy evidence without changing a preserved target.

    An ebook's genre list that fills without a record proven only by its main
    title and authors keeps filling beside one (#3075).
    """
    if field == "genres" and report.audio is None:
        candidate, evidence = _taxonomy_candidate(
            report, result, field, option, level, main_title=False
        )
        if candidate is not None:
            return candidate, evidence
    return _taxonomy_candidate(report, result, field, option, level)


def _taxonomy_candidate(
    report: MetadataReport,
    result: ProposalResult,
    field: str,
    option: str,
    level: LevelEvidence | None,
    *,
    main_title: bool = True,
) -> tuple[ProposalAlternative | None, _AutomaticWorkEvidence]:
    retained = _retained_claims(report, level)
    evidence = (
        _automatic_genre_evidence(
            report, result, retained, level, main_title=main_title
        )
        if field == "genres"
        else _automatic_work_evidence(report, result, retained, level)
    )
    pool = (
        evidence.alternatives if evidence.competing is None else evidence.competing
    )
    candidate = (
        audiobook_tag_union_candidate(report, result, option)
        if field == "tags" and report.audio is not None and option in {"fill_empty", "add"}
        else _nested_audiobook_tags(evidence, retained)
        if field == "tags" and report.audio is not None
        else _one_list_candidate(
            result,
            # A format-only audiobook genre list is no candidate (#1250), so it
            # neither elects nor makes a real genre list ambiguous.
            tuple(
                alternative
                for alternative in pool
                if not audiobook_format_only_genres(alternative.value.value)
            )
            if field == "genres" and report.file.format in AUDIO_FILE_FORMATS
            else pool,
        )
    )
    # Only a list that may fill an empty field is chosen from those competing.
    if (
        evidence.competing is not None
        and candidate is not None
        and candidate not in evidence.alternatives
    ):
        candidate = None
    return candidate, evidence


def unaccepted_recording_genre_fill(
    report: MetadataReport,
    option: str,
    result: ProposalResult,
    level: LevelEvidence | None = None,
) -> ProposalAlternative | None:
    """The genre list written beside an audiobook with no accepted recording.

    A genre list describes the work, so the current list's format words are
    replaced when exactly one source list is offered and Automatic would elect
    it, from a record that does not contradict the work (ADR-0073 amendment,
    #2898). The list must be in the book's language, which its files, its
    library or its current value names, or with none of them its source. A list
    that holds a format word itself still asks: its source mixes other labels
    into its genres: the list leaves the format word out, so the records the
    list cites are read for it. `result` is the set's genres result, read
    through its genre list.
    Nothing else is automatic there.
    """
    if report.audio is None or admitted_audiobook_identity(report):
        return None
    current = canonical_target_fields(report.target.fields)[TargetDestination.GENRES]
    if not audiobook_format_only_genres(_data_value(current.value)):
        return None
    offered = _one_list_candidate(
        result,
        tuple(
            alternative
            for alternative in result.alternatives
            if not audiobook_format_only_genres(alternative.value.value)
        ),
    )
    if offered is None or cites_format_words(
        report, offered.evidence_references, level
    ):
        return None
    elected, evidence = select_automatic_taxonomy_candidate(
        report, result, "genres", option, level
    )
    if elected != offered:
        return None
    retained = _retained_claims(report, level)
    sources = tuple(
        source
        for reference in evidence.references[offered.alternative_id]
        if reference in retained
        and type(source := retained[reference].candidate) is ProviderCandidate
    )
    if _language_evidence_unreadable(report, sources):
        return None
    named = _current_languages(report)
    known = item_languages(report) or named or _source_languages(report, sources)
    if (
        not known
        # A current value naming another language leaves the book's own open.
        or not named <= known
        or not all(language_names_one(base) for base, _ in known)
    ):
        return None
    if any(
        source_language_differs(source, known, taxonomy=True) for source in sources
    ):
        return None
    return offered


def sourceless_genre_tidy(
    report: MetadataReport,
    proposal: ProposalSet,
    option: str,
    genre_list: GenreList,
) -> SourcelessGenreTidy | None:
    """The genres Tidy and add writes on a book no source offers genres for.

    Only the names the book holds are read, through ``genre_list``, the list
    ``proposal`` was read with: renamed, or removed where the list leaves them
    out (ADR-0118 decision 9, ADR-0087 Amendment 2). None when the set offers
    any genres, which Automatic decides from or leaves to the owner, when the
    book holds no genres, when the list changes none of them, and on a book
    Automatic does not act on. The value cites nothing, so its identity binds
    the set, the names held and the names written, and the preview and the
    write authority both derive it here.
    """
    if (
        option != "add"
        or automatic_excluded_format(report.file.format)
        or (report.audio is not None and not admitted_audiobook_identity(report))
        or proposal.report_id != report.report_id
        or any(
            result.destination is TargetDestination.GENRES and result.alternatives
            for result in proposal.results
        )
    ):
        return None
    target = canonical_target_fields(report.target.fields)[TargetDestination.GENRES]
    if target.state is not TargetFieldState.VALUE:
        return None
    present = cast("tuple[str, ...]", target.value)
    tidied = tidy_genres(present, (), genre_list)
    if tidied == present or (
        report.audio is not None and audiobook_format_only_genres(tidied)
    ):
        return None
    identity = json.dumps(
        {
            "held": list(present),
            "kind": "sourceless_genre_tidy_v1",
            "proposal_set_id": proposal.proposal_set_id,
            "written": list(tidied),
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    return SourcelessGenreTidy(
        "alternative_" + hashlib.sha256(identity.encode("utf-8")).hexdigest(),
        tidied,
        any_failed_lookup_kind(report),
    )


def _sourceless_tidy_preview(
    field: str,
    option: str,
    target: TargetField,
    proposal: ProposalSet,
    report: MetadataReport,
    current: object,
    genre_list: GenreList,
) -> RichFieldPreview | None:
    """Tidy and add beside no offered genres, or None where it changes nothing.

    It waits while a lookup of the book failed, since that source may still
    give a genre.
    """
    tidy = sourceless_genre_tidy(report, proposal, option, genre_list)
    if tidy is None:
        return None
    if tidy.waits_for is not None:
        return _abstain(
            field,
            option,
            target,
            current,
            _FAILED_LOOKUP_REASONS.get(tidy.waits_for, "no_candidate"),
        )
    if len(tidy.genres) > MAX_TAGS:
        return _abstain(field, option, target, current, "target_projection_oversized")
    return RichFieldPreview(
        field,
        option,
        target.state.value,
        current,
        "projected",
        _data_value(tidy.genres),
        None,
        False,
        None,
        tidy.candidate_id,
    )


def cites_format_words(
    report: MetadataReport,
    references: Sequence[str],
    level: LevelEvidence | None = None,
) -> bool:
    """Whether a record the references cite names a format word, such as
    "Audiobook", among its genres.

    The genre list leaves format words out of the genres it reads, so a source
    that mixes them into its genres is found from its own record: a provider
    record's genres, or the local genres stated beside a cited one (#2898).
    """
    retained = _retained_claims(report, level)
    cited = [retained[reference] for reference in references if reference in retained]
    names = [
        claim.value
        for source in cited
        if type(source.candidate) is ProviderCandidate
        for claim in source.candidate.claims
        if claim.kind is ClaimKind.GENRE
    ] + [
        claim.canonical
        for source in cited
        if type(source.claim) is LocalClaim
        for claim in report.local_claims
        if claim.kind is ClaimKind.GENRE and claim.basis == source.claim.basis
    ]
    return any(audiobook_format_only_genres((name,)) for name in names)


def _language_evidence_unreadable(
    report: MetadataReport, sources: tuple[ProviderCandidate, ...]
) -> bool:
    """Whether the item, its files or a source may name a language nobody can read."""
    current = canonical_target_fields(report.target.fields)[TargetDestination.LANGUAGE]
    values = (
        *item_language_values(report),
        *(value for source in sources for value in source_language_values(source)),
        *((current.value,) if type(current.value) is str else ()),
    )
    claims: list[LocalClaim | ProviderClaim] = [*report.local_claims]
    for source in sources:
        claims.extend(source.claims)
    return (
        current.state not in {*_EMPTY, TargetFieldState.VALUE}
        or any(
            claim.kind is ClaimKind.LANGUAGE
            and claim.state not in {FieldState.VALID, FieldState.ABSENT}
            for claim in claims
        )
        or any(map(_language_unreadable, values))
    )


def _source_languages(
    report: MetadataReport, sources: tuple[ProviderCandidate, ...]
) -> frozenset[tuple[str, str | None]]:
    """The one language the sources state, for a book that names none itself.

    A library that declares several languages holds no other, so a source naming
    one it does not declare leaves the language open.
    """
    stated = frozenset(
        language for source in sources for language in stated_languages(source)
    )
    declared = language_classes(report.library_languages)
    if len(stated) != 1 or (declared and not stated <= declared):
        return frozenset()
    return stated


def _current_languages(
    report: MetadataReport,
) -> frozenset[tuple[str, str | None]]:
    """The language the item's current value names, if it names one."""
    current = canonical_target_fields(report.target.fields)[TargetDestination.LANGUAGE]
    language = (
        language_equivalence_class(current.value)
        if type(current.value) is str
        else None
    )
    return frozenset() if language is None else frozenset({language})


def _project(
    field: str,
    option: str,
    destination: str,
    target: TargetField,
    result: ProposalResult,
    proposal: ProposalSet,
    report: MetadataReport,
    retained_claims: dict[str, _RetainedClaim],
) -> RichFieldPreview:
    """One field's live projection; replay tools pin this signature."""
    # Replays of other fields never read the list; genres read the shipped one.
    return _project_at(
        field,
        option,
        destination,
        target,
        result,
        proposal,
        report,
        retained_claims,
        None,
        starter_genre_list(),
    )


def _project_at(
    field: str,
    option: str,
    destination: str,
    target: TargetField,
    result: ProposalResult,
    proposal: ProposalSet,
    report: MetadataReport,
    retained_claims: dict[str, _RetainedClaim],
    level: LevelEvidence | None,
    genre_list: GenreList,
) -> RichFieldPreview:
    if (
        report.audio is not None
        and not admitted_audiobook_identity(report)
        and destination == "automatic"
        and (
            field != "genres"
            or unaccepted_recording_genre_fill(report, option, result, level) is None
        )
    ):
        destination = "ask"
    current = _data_value(target.value)
    # An audiobook genre list naming only the recording's format says nothing
    # about the work, so it is empty-equivalent like an unknown language (#1250).
    format_only_genres = (
        field == "genres"
        and proposal.media_kind == "audiobook"
        and audiobook_format_only_genres(current)
    )
    preview = _unprojectable_preview(
        field, option, destination, target, result, proposal, current, format_only_genres
    )
    if preview is not None:
        return preview
    automatic_work = None
    taxonomy_candidate = None
    if destination == "automatic":
        if field in {"genres", "tags"}:
            taxonomy_candidate, automatic_work = select_automatic_taxonomy_candidate(
                report, result, field, option, level
            )
        elif field == "description_fill":
            automatic_work = _automatic_work_evidence(
                report, result, retained_claims, level
            )
    if (
        automatic_work is not None
        and result.alternatives
        and not automatic_work.alternatives
    ):
        return _abstain(
            field,
            option,
            target,
            current,
            (
                automatic_work.refusal
                if automatic_work.refusal is not None
                else "candidate_language_differs"
                if automatic_work.language_withheld
                else "target_work_contradicted"
                if field == "genres"
                else "target_work_applicability_unproved"
            ),
        )
    if field == "subtitle" and option == "corroborated_split":
        return _subtitle_bundle(field, option, target, result, proposal, report)
    if field == "description_fill":
        return _description_fill_preview(
            field, option, target, result, proposal, retained_claims, automatic_work, current
        )
    if field == "explicit":
        return _explicit_preview(field, option, target, result, proposal, current)
    if field == "isbn_form":
        return _isbn(field, option, target, result, report)
    if field == "asin":
        others = other_book_references(report)
        if any(only_another_book(report, value, others) for value in result.alternatives):
            return _abstain(field, option, target, current, "target_work_contradicted")
        return _asin(field, option, target, result, retained_claims)
    candidate = (
        _combination_member(proposal, TargetDestination.SERIES)
        if field == "series" and option == "primary_narrative"
        else _series_candidate(
            result,
            audiobook=proposal.media_kind == "audiobook",
            current=current,
            option=option,
            destination=destination,
        )
        if field == "series"
        else taxonomy_candidate
        if field in {"genres", "tags"} and destination == "automatic"
        else _one_list_candidate(result)
        if field in {"genres", "tags"}
        else _descriptive_audiobook_subtitle(result, report)
        if field == "subtitle" and proposal.media_kind == "audiobook"
        else _candidate(result)
    )
    if field == "series" and destination == "automatic":
        reason = _automatic_series_abstention(
            report, result, candidate, retained_claims, target, level
        )
        agreed = _agreed_series_fill(
            field,
            option,
            target,
            result,
            proposal,
            report,
            level,
            None if reason is not None else candidate,
            retained_claims,
            genre_list,
        )
        if agreed is not None:
            return agreed
        # An ebook gets every series of the list (ADR-0119, #3074).
        if (
            reason is None
            and candidate is not None
            and proposal.media_kind != "audiobook"
            and target.state in EMPTY_TARGET_STATES
        ):
            reason = _whole_list_refusal(
                report, result, candidate, retained_claims, level
            )
        if reason is not None:
            return _abstain(field, option, target, current, reason)
    if field == "subtitle" and destination == "automatic":
        reason = (
            # Marketing copy is never a subtitle, on either medium; it stays
            # a choice (#1317, #2992).
            "no_candidate"
            if candidate is not None and marketing_copy(candidate.value.value)
            else _automatic_subtitle_abstention(report, candidate)
        )
        # A value that only restates the series is never written for the
        # owner, filled or replaced; it stays a choice (#1616).
        if (
            reason is None
            and candidate is not None
            and subtitle_restates_series(
                candidate.value.value, case_series_names(report, proposal)
            )
        ):
            reason = "subtitle_restates_series"
        if reason is not None:
            return _abstain(field, option, target, current, reason)
    if candidate is None and field == "genres" and destination == "automatic":
        tidied = _sourceless_tidy_preview(
            field, option, target, proposal, report, current, genre_list
        )
        if tidied is not None:
            return tidied
    if candidate is None:
        reason = _no_candidate_reason(field, destination, result, proposal, automatic_work)
        return RichFieldPreview(
            field, option, target.state.value, current, "abstain", None, reason
        )
    references = (
        candidate.evidence_references
        if automatic_work is None
        else automatic_work.references.get(
            candidate.alternative_id, candidate.evidence_references
        )
    )
    if (
        field == "series"
        and destination == "automatic"
        and target.state in EMPTY_TARGET_STATES
    ):
        # The records of the first proof that fills, as the abstention reads it.
        references = next(
            cited
            for main_title in (False, True)
            if (
                cited := _series_fill(
                    report, candidate, retained_claims, level, main_title=main_title
                )[1]
            )
            or main_title
        )
    if field == "subtitle" and destination == "automatic":
        # The corroborating local claim is the decisive eligibility evidence;
        # the durable record cites it alongside the provider claim.
        references = tuple(
            sorted(
                {
                    *references,
                    *_corroborating_subtitle_references(report, candidate),
                }
            )
        )
    return _candidate_preview(
        field,
        option,
        destination,
        target,
        proposal,
        candidate,
        references,
        current,
        format_only_genres,
        genre_list,
    )


def _agreed_series_fill(
    field: str,
    option: str,
    target: TargetField,
    result: ProposalResult,
    proposal: ProposalSet,
    report: MetadataReport,
    level: LevelEvidence | None,
    chosen: ProposalAlternative | None,
    retained_claims: dict[str, _RetainedClaim],
    genre_list: GenreList,
) -> RichFieldPreview | None:
    """The empty series the evidence agrees on, unless ``chosen`` starts with it
    already (ADR-0097, the agreed series amendment).

    It fills with the one agreed series, taken from an offered list that starts
    with it. For an ebook that list holds nothing else. Where it is offered only
    with others, the one list that holds them is written whole when all of it
    may be (ADR-0119, #3074), and otherwise the choice is the owner's. The one
    series cites every record that gives it, whichever list each is in, so the
    record that proves the book is always among them.
    """
    if target.state not in EMPTY_TARGET_STATES or option not in _FIRST_SERIES_OPTIONS:
        return None
    agreed = agreed_series(report, level)
    if agreed is None:
        return None
    offers = tuple(
        alternative
        for alternative in result.alternatives
        if alternative.value.kind is ProposalValueKind.SERIES
        and agreed.leads(cast("tuple[TargetSeries, ...]", alternative.value.value))
    )
    if proposal.media_kind != "audiobook":
        alone = tuple(
            offer
            for offer in offers
            if len(cast("tuple[TargetSeries, ...]", offer.value.value)) == 1
        )
        if offers and not alone:
            if chosen in offers:
                return None
            offer = offers[0]
            if (
                _automatic_series_abstention(
                    report, result, offer, retained_claims, target, level
                )
                or _whole_list_refusal(report, result, offer, retained_claims, level)
            ) is not None:
                return _abstain(
                    field,
                    option,
                    target,
                    _data_value(target.value),
                    "series_several_offered",
                )
            return _candidate_preview(
                field,
                option,
                "automatic",
                target,
                proposal,
                offer,
                _series_fill(report, offer, retained_claims, level)[1],
                None,
                False,
                genre_list,
            )
        offers = alone
    if not offers or chosen in offers:
        return None
    # The offer most sources give; its identifier only settles a tie between
    # lists that start with the same series.
    offer = min(
        offers,
        key=lambda value: (-len(value.correlations), value.alternative_id),
    )
    # Two records proven to be this book that give different series ask,
    # however many sources agree on one of them (#3014). One proven only by its
    # main title and authors disputes only what fills through such a proof.
    reason = (
        "series_conflicting_membership"
        if _proven_series_disagrees(
            report,
            result,
            offer,
            retained_claims,
            level,
            main_title=agreed_series(report, level, main_title=False) is None,
        )
        else None
        if proposal.media_kind == "audiobook"
        else _whole_list_refusal(report, result, offer, retained_claims, level)
    )
    if reason is not None:
        return _abstain(field, option, target, _data_value(target.value), reason)
    return RichFieldPreview(
        field,
        option,
        target.state.value,
        _data_value(target.value),
        "projected",
        _data_value((offer.value.value[0],)),
        None,
        False,
        None,
        offer.alternative_id,
        agreed.references(),
        _candidate_combination_ids(proposal, offer),
    )


def _unprojectable_preview(
    field: str,
    option: str,
    destination: str,
    target: TargetField,
    result: ProposalResult,
    proposal: ProposalSet,
    current: object,
    format_only_genres: bool,
) -> RichFieldPreview | None:
    """The abstain or preserved preview for a field that never projects; None goes on."""
    if field == "explicit" and option == "unsupported":
        return RichFieldPreview(
            field,
            option,
            target.state.value,
            current,
            "abstain",
            None,
            "explicit_unsupported",
        )
    if destination == "ignore":
        return RichFieldPreview(
            field,
            option,
            target.state.value,
            current,
            "abstain",
            None,
            "policy_ignored",
        )
    if (
        destination == "automatic"
        and f"{field}:{option}" not in F20_PASSING_AUTOMATIC_OPTIONS
        # A recording's authority is its own. An option the ebook envelope
        # never qualified is projectable here only while an F46 record
        # qualifies it for audiobooks, and only on one (#967).
        and not (
            proposal.media_kind == "audiobook"
            and f"{field}:{option}" in qualified_policy_bases()
        )
    ):
        return RichFieldPreview(
            field,
            option,
            target.state.value,
            current,
            "abstain",
            None,
            "automatic_unqualified",
        )
    if target.state not in _EMPTY and target.state is not TargetFieldState.VALUE:
        return RichFieldPreview(
            field,
            option,
            target.state.value,
            current,
            "abstain",
            None,
            "target_state_unusable",
        )
    if field == "tags" and option == "off":
        return RichFieldPreview(
            field, option, target.state.value, current, "abstain", None, "policy_off"
        )
    # A current ISBN or ASIN that is not a valid one is never kept as if it
    # were: the empty path's evidence may replace it (#2429).
    if target.state is TargetFieldState.VALUE and not malformed_identifier(target) and (
        (field == "subtitle" and option != "replace_descriptive")
        or (
            field == "isbn_form"
            and (
                # Prefer ISBN-13 may write an ebook's ISBN-10 as its ISBN-13
                # (#2992); `_isbn` keeps it otherwise.
                (proposal.media_kind != "audiobook" and not (
                    option == "prefer_isbn13" and is_isbn10(current)
                ))
                or any(alt.value.value == current for alt in result.alternatives)
            )
        )
        or (
            # An ebook's placeholder or cut-off description is missing text, as
            # an audiobook's is; any other is kept (#2992).
            field == "description_fill"
            and option != "replace_safe_plain_text"
            and proposal.media_kind != "audiobook"
            and not _missing_synopsis(current)
        )
        or (field == "asin" and proposal.media_kind != "audiobook")
        or (
            field in {"genres", "tags"}
            and option == "fill_empty"
            and not format_only_genres
        )
        or (
            field == "series"
            and destination == "automatic"
            and option not in {"add_qualified", "replace_qualified"}
        )
    ):
        return _preserved(field, option, target, current)
    if (
        field == "subtitle"
        and option == "replace_descriptive"
        and target.state is TargetFieldState.VALUE
        and not promotional_announcement(current)
    ):
        return _preserved(field, option, target, current)
    # An ebook's empty subtitle is filled under Fill empty alone, as the
    # ebook record names only that and replace (#2992).
    if (
        field == "subtitle"
        and option == "replace_descriptive"
        and destination == "automatic"
        and proposal.media_kind != "audiobook"
        and target.state is not TargetFieldState.VALUE
    ):
        return _abstain(field, option, target, current, "automatic_unqualified")
    return None


def _description_fill_preview(
    field: str,
    option: str,
    target: TargetField,
    result: ProposalResult,
    proposal: ProposalSet,
    retained_claims: dict[str, _RetainedClaim],
    automatic_work: _AutomaticWorkEvidence | None,
    current: object,
) -> RichFieldPreview:
    """The whole description-fill decision, the #1317 rules included."""
    ebook = proposal.media_kind != "audiobook"
    if target.state is not TargetFieldState.VALUE or (
        ebook and option == "replace_safe_plain_text"
    ):
        return _description(
            field, option, target, result, retained_claims, automatic_work
        )
    cut_off = cut_off_synopsis(current)
    if (
        not ebook
        and not plain_audiobook_synopsis(current)
        and not _markup_only_synopsis(current)
        and not cut_off
    ):
        return _abstain(field, option, target, current, "target_state_unusable")
    if automatic_work is not None:
        refusal = _description_source_refusal(automatic_work)
        if refusal is not None:
            return _abstain(field, option, target, current, refusal)
    # A placeholder incumbent is missing knowledge under either option
    # (#1317).
    if recognized_synopsis_placeholder(current):
        return _description(
            field, option, target, result, retained_claims, automatic_work
        )
    # A cut-off incumbent gives way only to the synopsis it opens (#1317).
    if cut_off:
        projection = _description(
            field, option, target, result, retained_claims, automatic_work
        )
        if projection.outcome == "projected" and description_extends(
            current, projection.desired_value
        ):
            return projection
        if ebook:
            return _preserved(field, option, target, current)
        return _abstain(field, option, target, current, "target_state_unusable")
    # "Replace safe plain text" drops a boilerplate header the same
    # synopsis follows; comparison already reads past it (#1317).
    if option == "replace_safe_plain_text" and synopsis_header(current):
        projection = _description(
            field, option, target, result, retained_claims, automatic_work
        )
        if projection.outcome == "projected" and values_match(
            TargetDestination.DESCRIPTION, current, projection.desired_value
        ):
            return projection
    return _preserved(field, option, target, current)


def _explicit_preview(
    field: str,
    option: str,
    target: TargetField,
    result: ProposalResult,
    proposal: ProposalSet,
    current: object,
) -> RichFieldPreview:
    if proposal.media_kind != "audiobook" or option != "adult_product":
        return _abstain(field, option, target, current, "explicit_unsupported")
    candidates = tuple(
        a
        for a in result.alternatives
        if a.value.kind is ProposalValueKind.BOOLEAN and a.value.value is True
    )
    if len(candidates) != 1:
        return _preserved(field, option, target, current)
    candidate = candidates[0]
    if current is True:
        return _preserved(field, option, target, current)
    if current is not None and type(current) is not bool:
        return _abstain(field, option, target, current, "target_state_unusable")
    return RichFieldPreview(
        field,
        option,
        target.state.value,
        current,
        "projected",
        True,
        "adult_product",
        False,
        None,
        candidate.alternative_id,
        candidate.evidence_references,
    )


def _no_candidate_reason(
    field: str,
    destination: str,
    result: ProposalResult,
    proposal: ProposalSet,
    automatic_work: _AutomaticWorkEvidence | None,
) -> str:
    """The abstention reason when no candidate exists (#1250)."""
    lists = (
        ()
        if automatic_work is None
        else tuple(
            alternative.value.value
            for alternative in automatic_work.alternatives
            if alternative.value.kind is ProposalValueKind.LIST
        )
    )
    # Only format-only audiobook genre lists: each is no candidate (#1250).
    reason = (
        "no_candidate"
        if field == "genres"
        and destination == "automatic"
        and proposal.media_kind == "audiobook"
        and lists
        and all(audiobook_format_only_genres(value) for value in lists)
        else _candidate_reason(result)
    )
    return reason


def _candidate_preview(
    field: str,
    option: str,
    destination: str,
    target: TargetField,
    proposal: ProposalSet,
    candidate: ProposalAlternative,
    references: tuple[str, ...],
    current: object,
    format_only_genres: bool,
    genre_list: GenreList,
) -> RichFieldPreview:
    """The chosen candidate as the projected, no-op or abstain preview."""
    desired = _data_value(candidate.value.value)
    if field in {"genres", "tags"}:
        if candidate.value.kind is not ProposalValueKind.LIST or (
            field == "genres"
            and proposal.media_kind == "audiobook"
            and destination == "automatic"
            and audiobook_format_only_genres(candidate.value.value)
        ):
            return _abstain(field, option, target, current, "no_candidate")
        if field == "genres" and option in {"add", "replace"}:
            present = (
                cast("tuple[str, ...]", target.value)
                if target.state is TargetFieldState.VALUE
                else ()
            )
            offered = cast("tuple[str, ...]", candidate.value.value)
            desired = (
                tidy_genres(present, offered, genre_list)
                if option == "add"
                else replace_genres(present, offered, genre_list)
            )
        elif option == "add" and target.state is TargetFieldState.VALUE:
            desired = (
                tuple(_add_audiobook_taxonomy_members(current, desired))
                if proposal.media_kind == "audiobook"
                else tuple(
                    (
                        *target.value,
                        *(
                            item
                            for item in candidate.value.value
                            if not _held(item, target.value)
                        ),
                    )
                )
            )
        elif (
            option == "fill_empty"
            and target.state not in _EMPTY
            and not format_only_genres
        ):
            return _preserved(field, option, target, current)
        elif option not in {"fill_empty", "add", "replace"}:
            return _abstain(field, option, target, current, "policy_option_unavailable")
        if len(desired) > MAX_TAGS:
            return _abstain(
                field, option, target, current, "target_projection_oversized"
            )
    elif field == "series":
        if candidate.value.kind is not ProposalValueKind.SERIES:
            return _abstain(field, option, target, current, "no_candidate")
        if option == "add_qualified" and target.state is TargetFieldState.VALUE:
            desired = (
                tuple(_add_series_associations(current, desired))
                if proposal.media_kind == "audiobook"
                else [*current, *(item for item in desired if not _held(item, current))]
            )
        # An ebook's empty field takes every series of the list (ADR-0119,
        # #3074); an audiobook's takes the first.
        first_only = (
            proposal.media_kind == "audiobook"
            or target.state not in EMPTY_TARGET_STATES
        )
        if first_only and option == "all_qualified":
            desired = (candidate.value.value[0],)
            if _data_value(desired) == current:
                return RichFieldPreview(
                    field,
                    option,
                    target.state.value,
                    current,
                    "no_op",
                    current,
                    "unchanged",
                )
            return RichFieldPreview(
                field,
                option,
                target.state.value,
                current,
                "projected",
                _data_value(desired),
                None,
                True,
                _data_value(candidate.value.value),
                candidate.alternative_id,
                candidate.evidence_references,
                _candidate_combination_ids(proposal, candidate),
            )
        if first_only and option == "primary_narrative":
            member = _combination_member(proposal, TargetDestination.SERIES)
            if member is None:
                return _abstain(
                    field, option, target, current, "atomic_bundle_unavailable"
                )
            desired = (member.value.value[0],)
        if first_only and option in {"source_order", "primary_narrative"}:
            desired = (candidate.value.value[0],)
    if _data_value(desired) == current:
        return RichFieldPreview(
            field, option, target.state.value, current, "no_op", current, "unchanged"
        )
    return RichFieldPreview(
        field,
        option,
        target.state.value,
        current,
        "projected",
        _data_value(desired),
        None,
        False,
        None,
        candidate.alternative_id,
        references,
        _candidate_combination_ids(proposal, candidate),
    )


def _candidate(result: ProposalResult) -> ProposalAlternative | None:
    if (
        result.outcome is ProposalOutcome.PROPOSE_CHANGE
        and len(result.alternatives) == 1
        and result.selected_alternative_id == result.alternatives[0].alternative_id
        and result.alternatives[0].assessment is not ProposalAssessment.PRESERVES_TARGET
    ):
        return result.alternatives[0]
    return None


# The reasons an ISBN election names: a verified manifestation, a recording's
# associated ISBN, or one the file states with a second witness (#2253). Each
# projects the same way.
_ELECTED_ISBN_REASONS = frozenset(
    {
        (VERIFIED_MANIFESTATION_ISBN_REASON,),
        (RECORDING_ASSOCIATED_ISBN_REASON,),
        (FILE_STATED_ISBN_REASON,),
        (FILE_PAGE_ISBN_REASON,),
    }
)


def _selected_verified_manifestation_isbn_candidate(
    result: ProposalResult,
) -> ProposalAlternative | None:
    """Return the explicitly elected ISBN while retaining competing offers."""
    if (
        result.outcome is not ProposalOutcome.PROPOSE_CHANGE
        or result.reasons not in _ELECTED_ISBN_REASONS
        or result.selected_alternative_id is None
    ):
        return None
    for alternative in result.alternatives:
        if (
            alternative.alternative_id == result.selected_alternative_id
            and alternative.value.kind is ProposalValueKind.TEXT
            and alternative.assessment is not ProposalAssessment.PRESERVES_TARGET
        ):
            return alternative
    return None


def _series_candidate(result: ProposalResult, *, audiobook: bool = False, current: object = None, option: str | None = None, destination: str | None = None) -> ProposalAlternative | None:
    """Series projection may narrow an admitted target-preserving alternative."""
    if len(result.alternatives) != 1:
        return None
    alternative = result.alternatives[0]
    if alternative.value.kind is not ProposalValueKind.SERIES:
        return None
    if result.outcome is ProposalOutcome.PROPOSE_CHANGE:
        return _candidate(result)
    if (
        audiobook
        and destination == "automatic"
        and option == "replace_qualified"
        and alternative.value.value
        and result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
        and result.reasons == ("insufficient_independent_corroboration",)
        and type(current) in {list, tuple}
        and not any(
            series_name_equivalence_key(incumbent["name"])
            == series_name_equivalence_key(member["name"])
            and incumbent["sequence"] != member["sequence"]
            for incumbent in current
            for member in _data_value(alternative.value.value)
        )
    ):
        return alternative
    if (
        audiobook
        and result.reasons == ("insufficient_independent_corroboration",)
        and type(current) in {list, tuple}
        and all(
            _held(member, _data_value(alternative.value.value)) for member in current
        )
    ):
        return alternative
    if (
        result.outcome is ProposalOutcome.KEEP
        and alternative.assessment is ProposalAssessment.PRESERVES_TARGET
    ):
        return alternative
    return None


def _descriptive_audiobook_subtitle(result: ProposalResult, report: MetadataReport) -> ProposalAlternative | None:
    retained = _retained_claims(report)
    candidates = [candidate for candidate in result.alternatives
                  if candidate.value.kind is ProposalValueKind.TEXT
                  # Marketing copy is never a subtitle (#1317); a series
                  # restatement is withheld later, in `_project` (#1616).
                  and not marketing_copy(candidate.value.value)
                  and any((held := retained.get(reference)) is not None
                          and type(held.claim) is ProviderClaim
                          and held.claim.kind is ClaimKind.SUBTITLE
                          and held.claim.state is FieldState.VALID
                          and held.claim.scope is ClaimScope.WORK
                          and provider_candidate_represents_target_series_work(report, held.provider, held.candidate)
                          for reference in candidate.evidence_references)]
    return candidates[0] if len(candidates) == 1 else None


def _automatic_subtitle_abstention(
    report: MetadataReport,
    candidate: ProposalAlternative | None,
) -> str | None:
    """Fill an empty subtitle automatically only when a second source attests it.

    Provider catalogues split combined titles and carry series-affiliation
    lines as subtitles; without independent corroboration the projection
    cannot distinguish a printed subtitle from a catalogue artifact, so it
    stays an owner decision. The candidate itself must state a subtitle, and
    the corroboration must come from a source other than the candidate's own:
    a local subtitle claim, or a colon segment of another source's work title.
    """
    if candidate is None or type(candidate.value.value) is not str:
        return None
    retained = _retained_claims(report)
    if report.audio is not None and any(
        (held := retained.get(reference)) is not None
        and type(held.claim) is ProviderClaim and held.claim.kind is ClaimKind.SUBTITLE
        and held.claim.state is FieldState.VALID and held.claim.scope is ClaimScope.WORK
        and provider_candidate_represents_target_series_work(report, held.provider, held.candidate)
        for reference in candidate.evidence_references
    ):
        return None
    if not any(
        reference.startswith("provider_")
        and (held := retained.get(reference)) is not None
        and held.claim.kind is ClaimKind.SUBTITLE
        for reference in candidate.evidence_references
    ):
        return "subtitle_local_corroboration_required"
    references, withheld = _subtitle_corroboration(report, candidate)
    if withheld is not None:
        return withheld
    if references:
        return None
    return "subtitle_local_corroboration_required"


def _subtitle_corroboration(
    report: MetadataReport,
    candidate: ProposalAlternative,
) -> tuple[tuple[str, ...], str | None]:
    """The independent claims attesting the candidate, or the guard withholding.

    The segment half is decided by the domain's shared `segment_corroboration`,
    the same call the subtitle election makes, so the projection and the
    election cannot drift apart.
    """
    value = candidate.value.value
    if type(value) is not str:
        return (), None
    desired = title_key(value)
    explicit = tuple(
        claim.reference
        for claim in report.local_claims
        if claim.kind is ClaimKind.SUBTITLE
        and claim.state is FieldState.VALID
        and type(observed := claim.canonical or claim.observed) is str
        and observed
        and title_key(observed) == desired
    )
    if explicit:
        return tuple(sorted(explicit)), None
    corroboration = segment_corroboration(report, value, candidate.correlations)
    if corroboration.withheld_reason is not None:
        return (), corroboration.withheld_reason
    return (
        tuple(sorted({segment.reference for segment in corroboration.segments})),
        None,
    )


def _corroborating_subtitle_references(
    report: MetadataReport,
    candidate: ProposalAlternative,
) -> tuple[str, ...]:
    """The independent claims that attest the candidate's exact value."""
    return _subtitle_corroboration(report, candidate)[0]


def _title_holds_the_one_series(
    report: MetadataReport, result: ProposalResult
) -> bool:
    """Whether one series is offered, no source disagrees with it, and the
    current title states its name (#3000)."""
    title = canonical_target_fields(report.target.fields)[TargetDestination.TITLE].value
    if (
        result.outcome is not ProposalOutcome.UNRESOLVED_CHOICE
        or result.reasons != ("no_safe_bibliographic_combination",)
        or len(result.alternatives) != 1
        or type(title) is not str
    ):
        return False
    offered = cast("tuple[TargetSeries, ...]", result.alternatives[0].value.value)
    return len(offered) == 1 and contains_exact_component(
        bibliographic_tokens(title), bibliographic_tokens(offered[0].name)
    )


def _automatic_series_abstention(
    report: MetadataReport,
    result: ProposalResult,
    candidate: ProposalAlternative | None,
    retained_claims: dict[str, _RetainedClaim],
    target: TargetField,
    level: LevelEvidence | None = None,
) -> str | None:
    """Reject only unsafe evidence that could have elected this series value.

    An empty field takes the one-proven-record rule (#1311); a list of several
    series there still needs every record proven (ADR-0119). A populated
    field keeps the rule that every cited record is proven.
    """
    if candidate is None:
        if result.outcome is not ProposalOutcome.UNRESOLVED_CHOICE and any(
            claim.kind in {ClaimKind.SERIES, ClaimKind.SERIES_SEQUENCE}
            and claim.state in {FieldState.MALFORMED, FieldState.OVERSIZED}
            for provider in field_evidence_providers(report)
            for source in provider.candidates
            for claim in source.claims
        ):
            return "series_membership_incomplete"
        if _title_holds_the_one_series(report, result):
            return "series_repeats_title"
        return (
            "series_conflicting_membership"
            if result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
            else None
        )
    relevant = tuple(
        retained
        for reference in candidate.evidence_references
        if (retained := retained_claims.get(reference)) is not None
        and type(retained.provider) is ProviderObservation
        and type(retained.candidate) is ProviderCandidate
    )
    if not relevant:
        return "series_provider_evidence_required"
    relevant_candidates = {
        (retained.provider.provider, retained.candidate.identity)
        for retained in relevant
    }
    selected_sources = tuple(
        source
        for provider in field_evidence_providers(report)
        for source in provider.candidates
        if (provider.provider, source.identity) in relevant_candidates
    )
    if any(
        claim.kind in {ClaimKind.SERIES, ClaimKind.SERIES_SEQUENCE}
        and claim.state in {FieldState.MALFORMED, FieldState.OVERSIZED}
        for source in selected_sources
        for claim in source.claims
    ) or any(
        state not in {FieldState.VALID, FieldState.ABSENT, None}
        for source in selected_sources
        for _, state in _series_membership_positions(tuple(
            claim for claim in source.claims
            if claim.kind in {ClaimKind.SERIES, ClaimKind.SERIES_SEQUENCE}
        ))
    ):
        return "series_membership_incomplete"
    records = _cited_records(candidate.evidence_references, retained_claims)
    failed = failed_lookup_kind(report, records)
    if failed is not None:
        return f"series_provider_failure_{failed.value}"
    if any(
        claim.kind is ClaimKind.SERIES_SEQUENCE
        and claim.state is not FieldState.VALID
        and not (claim.state is FieldState.ABSENT and claim.value is None)
        for retained in relevant
        if type(claim := retained.claim) is ProviderClaim
    ):
        return "series_membership_incomplete"
    if target.state in EMPTY_TARGET_STATES:
        # A record proven only by its main title and authors adds a series and
        # disputes none that fills without it (#3075).
        for main_title in (False, True):
            reason, _ = _series_fill(
                report, candidate, retained_claims, level, main_title=main_title
            )
            if reason is None and _proven_series_disagrees(
                report,
                result,
                candidate,
                retained_claims,
                level,
                main_title=main_title,
            ):
                reason = "series_conflicting_membership"
            if reason is None:
                return None
        return reason
    if any(
        not provider_candidate_represents_target_series_work(report, provider, source)
        for provider in field_evidence_providers(report)
        for source in provider.candidates
        if (provider.provider, source.identity) in relevant_candidates
    ):
        return "target_work_applicability_unproved"
    return None


def _series_fill(
    report: MetadataReport,
    candidate: ProposalAlternative,
    retained_claims: dict[str, _RetainedClaim],
    level: LevelEvidence | None,
    *,
    main_title: bool = True,
) -> tuple[str | None, tuple[str, ...]]:
    """An empty series value's refusal and the references its fill cites (#1311).

    The fill cites only the records that prove it, beside any local claim.
    """
    offered = tuple(cast("tuple[TargetSeries, ...]", candidate.value.value))
    every = len(offered) != 1
    records = _cited_records(candidate.evidence_references, retained_claims)
    reason = proven_record_refusal(
        report,
        records,
        "series",
        level=level,
        offered=offered,
        every=every,
        main_title=main_title,
    )
    if reason is None and not every and title_gives_another_number(report, offered[0]):
        reason = "series_conflicting_membership"
    if reason is not None:
        return reason, ()
    cited = proof_records(
        report,
        records,
        level=level,
        every=every,
        field="series",
        main_title=main_title,
    )
    return None, _proof_references(
        candidate.evidence_references, retained_claims, cited
    )


def _proven_series_disagrees(
    report: MetadataReport,
    result: ProposalResult,
    candidate: ProposalAlternative,
    retained_claims: dict[str, _RetainedClaim],
    level: LevelEvidence | None,
    *,
    main_title: bool,
) -> bool:
    """Whether a record that is this book gives a series the candidate lacks.

    The candidate can be the only series of a safe combination because the
    other one's name or number stands in the title, which says nothing against
    it (#3014). A series that could not itself fill the field is no
    disagreement. An ebook's list, written whole, is none with itself: one that
    names a series and its trilogy keeps both (ADR-0119, #3074).
    """
    return any(
        not series_bundle_dominates(
            candidate.value, ProposalValue(ProposalValueKind.SERIES, (series,))
        )
        and not title_gives_another_number(report, series)
        and proven_record_refusal(
            report,
            _cited_records(other.evidence_references, retained_claims),
            "series",
            level=level,
            offered=(series,),
            main_title=main_title,
        )
        is None
        for other in result.alternatives
        if other.value.kind is ProposalValueKind.SERIES
        and (report.audio is not None or other.alternative_id != candidate.alternative_id)
        for series in cast("tuple[TargetSeries, ...]", other.value.value)
    )


def _whole_list_refusal(
    report: MetadataReport,
    result: ProposalResult,
    candidate: ProposalAlternative,
    retained_claims: dict[str, _RetainedClaim],
    level: LevelEvidence | None,
) -> str | None:
    """Why an ebook's offered list may not be written whole, or None (#3074).

    No series of it may list a dramatised, adapted or split edition. One
    series alone is otherwise whole. Several are written only where no other
    offer holds a series they lack, no cited record or title gives one another
    number, none groups an author's books, nothing says the book is a volume of
    several, and Audiobookshelf keeps each apart by its name.
    """
    offered = cast("tuple[TargetSeries, ...]", candidate.value.value)
    if any(names_other_edition(series.name) for series in offered):
        return "series_other_edition"
    if len(offered) == 1:
        return None
    records = _cited_records(candidate.evidence_references, retained_claims)
    if any(
        not series_bundle_dominates(candidate.value, other.value)
        for other in result.alternatives
        # A list naming a series and its trilogy is no dispute with itself.
        if other.alternative_id != candidate.alternative_id
    ) or (
        any(title_gives_another_number(report, series) for series in offered)
        or source_title_gives_another_number(report, offered, level)
        or lists_numbered_apart(records, offered)
    ):
        return "series_conflicting_membership"
    if any(author_grouping(report, records, series.name) for series in offered):
        return "series_author_grouping"
    if numbers_book_within_itself(report, offered) or holds_several_books(
        report, records, offered, level
    ):
        return "series_several_books"
    names = {canonical_text(TargetDestination.SERIES, item.name) for item in offered}
    return None if len(names) == len(offered) else "series_several_offered"


def _proof_references(
    references: tuple[str, ...],
    retained_claims: dict[str, _RetainedClaim],
    records: tuple[Record, ...],
) -> tuple[str, ...]:
    """The references of these records' claims, and every non-record reference."""
    held = set(records)
    return tuple(
        reference
        for reference in references
        if (retained := retained_claims.get(reference)) is None
        or type(retained.provider) is not ProviderObservation
        or type(retained.candidate) is not ProviderCandidate
        or (retained.provider, retained.candidate) in held
    )


def series_claim_pairs(
    kinds: tuple[ClaimKind, ...],
) -> tuple[tuple[int, int | None], ...]:
    """Pair each series name with only its adjacent sequence slot.

    ``kinds`` are one candidate's series and sequence claim kinds in raw
    order. Each pair indexes a name and the sequence directly before it, else
    the one directly after, or None. The slot directly after a name is its
    own even when it already has one before it, so in ``seq, name, seq,
    name`` the second name pairs with nothing.
    """
    pairs: list[tuple[int, int | None]] = []
    index = 0
    while index < len(kinds):
        prior = index if kinds[index] is ClaimKind.SERIES_SEQUENCE else None
        if prior is not None:
            index += 1
        if index >= len(kinds) or kinds[index] is not ClaimKind.SERIES:
            index += 1
            continue
        series = index
        index += 1
        following = (
            index
            if index < len(kinds) and kinds[index] is ClaimKind.SERIES_SEQUENCE
            else None
        )
        if following is not None:
            index += 1
        pairs.append((series, following if prior is None else prior))
    return tuple(pairs)


def _series_membership_positions(
    claims: tuple[ProviderClaim, ...],
) -> tuple[tuple[str, FieldState | None], ...]:
    """Each valid series name with the state of its paired sequence slot."""
    return tuple(
        (
            series_name_equivalence_key(series.value),
            (
                FieldState.VALID
                if sequence is not None
                and sequence.state is FieldState.VALID
                and sequence.value is not None
                else None if sequence is None else sequence.state
            ),
        )
        for series_index, sequence_index in series_claim_pairs(
            tuple(claim.kind for claim in claims)
        )
        for series, sequence in [
            (
                claims[series_index],
                None if sequence_index is None else claims[sequence_index],
            )
        ]
        if series.state is FieldState.VALID and series.value is not None
    )


def audiobook_tag_union_candidate(
    report: MetadataReport, result: ProposalResult, option: str
) -> ProposalAlternative | None:
    """Reconstruct the same bounded typed union for preview and persisted effects."""
    if (
        report.audio is None
        or result.destination is not TargetDestination.TAGS
        or option not in {"fill_empty", "add"}
    ):
        return None
    retained = _retained_claims(report)
    evidence = _automatic_work_evidence(report, result, retained)
    alternatives = evidence.alternatives
    sources = evidence.sources
    if not alternatives or any(
        a.value.kind is not ProposalValueKind.LIST for a in alternatives
    ):
        return None
    if any(
        claim.kind is ClaimKind.TAG
        and claim.state not in {FieldState.VALID, FieldState.ABSENT}
        for source in sources
        for claim in source.claims
    ):
        return None
    values: list[str] = []
    references: set[str] = set()
    for source in sources:
        for claim in sorted(source.claims, key=lambda c: c.raw_order):
            if (
                claim.kind is ClaimKind.TAG
                and claim.state is FieldState.VALID
                and claim.value is not None
                and not names_no_value(claim.value)
            ):
                references.add(claim.reference)
                if not any(
                    values_match(TargetDestination.TAGS, claim.value, value)
                    for value in values
                ):
                    values.append(claim.value)
    if not values or len(values) > MAX_TAGS:
        return None
    first = alternatives[0]
    return ProposalAlternative.create(
        type(first.value)(ProposalValueKind.LIST, tuple(values)),
        first.assessment,
        tuple(sorted(references)),
        tuple(sorted({c for a in alternatives for c in a.correlations})),
        first.scope,
    )


def _nested_audiobook_tags(
    evidence: _AutomaticWorkEvidence,
    retained: dict[str, _RetainedClaim],
) -> ProposalAlternative | None:
    """Choose an existing containing typed list, never synthesize a union."""
    alternatives = evidence.alternatives
    if not alternatives or any(a.value.kind is not ProposalValueKind.LIST for a in alternatives):
        return None
    sources = [retained[r].candidate for a in alternatives for r in evidence.references[a.alternative_id]]
    if any(claim.kind is ClaimKind.TAG and claim.state not in {FieldState.VALID, FieldState.ABSENT}
           for source in sources for claim in source.claims):
        return None
    containing = [a for a in alternatives if all(
        any(values_match(TargetDestination.TAGS, value, other) for value in a.value.value)
        for b in alternatives for other in b.value.value
    )]
    return min(containing, key=lambda a: a.alternative_id) if containing else None


def _one_list_candidate(
    result: ProposalResult,
    alternatives: tuple[ProposalAlternative, ...] | None = None,
) -> ProposalAlternative | None:
    values = tuple(
        value
        for value in (
            result.alternatives if alternatives is None else alternatives
        )
        if value.value.kind is ProposalValueKind.LIST
    )
    return values[0] if len(values) == 1 else None


def _candidate_reason(result: ProposalResult) -> str:
    if result.outcome in {ProposalOutcome.UNRESOLVED_CHOICE, ProposalOutcome.ACCEPTABLE_CHOICE} or len(result.alternatives) > 1:
        return "ambiguous_evidence"
    return "no_candidate"


def _typed_alternatives(
    result: ProposalResult, kind: ProposalValueKind
) -> tuple[ProposalAlternative, ...]:
    return tuple(
        alternative
        for alternative in result.alternatives
        if alternative.value.kind is kind
        and alternative.assessment is not ProposalAssessment.PRESERVES_TARGET
    )


def _one_typed_candidate(
    result: ProposalResult, kind: ProposalValueKind
) -> tuple[ProposalAlternative | None, str | None]:
    selected = _candidate(result)
    if selected is not None:
        return (selected, None) if selected.value.kind is kind else (None, "no_candidate")
    alternatives = _typed_alternatives(result, kind)
    if len(alternatives) == 1:
        return alternatives[0], None
    return None, "ambiguous_evidence" if len(alternatives) > 1 else "no_candidate"


def _markup_only_synopsis(value: object) -> bool:
    """Whether a valid incumbent holds markup and no text at all (#1250)."""
    if type(value) is not str:
        return False
    try:
        text = canonical_text(TargetDestination.DESCRIPTION, value)
    except ValueError:
        return False
    return not SYNOPSIS_MARKUP_TAG.sub("", text).strip()


def _eligible_ebook_synopsis(value: object) -> TypeGuard[str]:
    """Automatic-only whole-value marker rejection; retain source bytes.

    A source's own placeholder is no description, on an ebook as on an
    audiobook (#3015).
    """
    return (
        plain_audiobook_synopsis(value)
        and not recognized_synopsis_placeholder(value)
        and re.fullmatch(
            r"(?:\(duplicate\)|[0-9]+ pages\s*;\s*[0-9]+ cm)",
            canonical_text(TargetDestination.DESCRIPTION, value),
        )
        is None
    )


def _description_source_refusal(evidence: _AutomaticWorkEvidence) -> str | None:
    """Refuse a source record holding two descriptions.

    An unsafe or cut-off source is left out of the candidates instead, on both
    media, so another source may still fill (#1317, #2992).
    """
    for source in evidence.sources:
        descriptions = {canonical_text(TargetDestination.DESCRIPTION, claim.value) for claim in source.claims if claim.kind is ClaimKind.DESCRIPTION and claim.state is FieldState.VALID and type(claim.value) is str}
        if len(descriptions) > 1:
            return "ambiguous_evidence"
    return None


def _automatic_description_candidate(
    result: ProposalResult,
    evidence: _AutomaticWorkEvidence,
    retained_claims: dict[str, _RetainedClaim],
) -> tuple[ProposalAlternative | None, tuple[str, ...], str | None]:
    refusal = _description_source_refusal(evidence)
    if refusal is not None:
        return None, (), refusal
    candidates: list[tuple[ProposalAlternative, tuple[str, ...]]] = []
    for alternative in evidence.alternatives:
        if alternative.value.kind is not ProposalValueKind.TEXT:
            continue
        references = tuple(
            reference
            for reference in evidence.references[alternative.alternative_id]
            if _ordinary_description_reference(
                reference, alternative, retained_claims, audiobook=evidence.audiobook
            )
        )
        if references:
            candidates.append((alternative, references))
    if not candidates:
        return None, (), "no_candidate"
    if evidence.audiobook:
        candidates = [
            (candidate, references)
            for candidate, references in candidates
            if type(candidate.value.value) is str
            and candidate.value.value.strip()
            and not recognized_synopsis_placeholder(candidate.value.value)
            and not mostly_quoted_praise(candidate.value.value)
            and not catalogue_note(candidate.value.value)
            and not candidate.value.value.rstrip().endswith(
                DESCRIPTION_VISIBLE_CUTOFFS
            )
        ]
        if not candidates:
            return None, (), "description_quality_floor_not_met"
    else:
        if not candidates:
            return None, (), "no_candidate"
        candidates = [
            (candidate, references)
            for candidate, references in candidates
            if _eligible_ebook_synopsis(candidate.value.value)
            and not mostly_quoted_praise(candidate.value.value)
            and not catalogue_note(candidate.value.value)
        ]
        if not candidates:
            return None, (), "description_quality_floor_not_met"
    if len(candidates) <= 1:
        if len(candidates) == 1:
            candidate, references = candidates[0]
            return candidate, references, None
        return None, (), "no_candidate"
    qualified = tuple(
        (candidate, references)
        for candidate, references in candidates
        if type(candidate.value.value) is str
        and not candidate.value.value.rstrip().endswith(DESCRIPTION_VISIBLE_CUTOFFS)
    )
    if not qualified:
        return None, (), "description_quality_floor_not_met"
    authority_order = _DESCRIPTION_AUTHORITY_ORDER
    if evidence.audiobook or all(
        retained_claims[reference].candidate is not None
        and any(
            binding.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
            and binding.scope is ClaimScope.EDITION
            for binding in retained_claims[reference].candidate.evidence
        )
        for _, references in qualified
        for reference in references
    ):
        authority_order = (*authority_order, "audible_catalog", "audnexus")
    ranked: list[tuple[int, ProposalAlternative, tuple[str, ...]]] = []
    for candidate, references in qualified:
        by_authority: dict[str, list[str]] = {}
        for reference in references:
            retained = retained_claims[reference]
            if (
                type(retained.provider) is ProviderObservation
                and retained.provider.authority in authority_order
            ):
                by_authority.setdefault(retained.provider.authority, []).append(
                    reference
                )
        if not by_authority:
            return None, (), "ambiguous_evidence"
        authority = min(
            by_authority,
            key=authority_order.index,
        )
        ranked.append(
            (
                authority_order.index(authority),
                candidate,
                tuple(by_authority[authority]),
            )
        )
    best_rank = min(rank for rank, _, _ in ranked)
    winners = tuple(item for item in ranked if item[0] == best_rank)
    if len(winners) != 1:
        # Equally preferred source records are stable text choices,
        # not independent votes or evidence that one synopsis is better.
        sources: dict[tuple[str, str], tuple[ProposalAlternative, list[str]]] = {}
        for _, candidate, references in winners:
            for reference in references:
                retained = retained_claims[reference]
                provider = cast(ProviderObservation, retained.provider)
                source = cast(ProviderCandidate, retained.candidate)
                key = (provider.provider, source.identity)
                prior = sources.get(key)
                if prior is not None and prior[0].alternative_id != candidate.alternative_id:
                    return None, (), "ambiguous_evidence"
                sources.setdefault(key, (candidate, []))[1].append(reference)
        candidate, selected = sources[min(sources)]
        return candidate, tuple(sorted(selected)), None
    _, candidate, references = winners[0]
    return candidate, references, None


def automatic_description_candidate(
    report: MetadataReport,
    result: ProposalResult,
    level: LevelEvidence | None = None,
) -> tuple[ProposalAlternative, tuple[str, ...]] | None:
    """Reconstruct synopsis selection and exact citations for persisted authority."""
    if result.destination is not TargetDestination.DESCRIPTION:
        return None
    retained = _retained_claims(report, level)
    candidate, references, _ = _automatic_description_candidate(
        result, _automatic_work_evidence(report, result, retained, level), retained,
    )
    return (candidate, references) if candidate is not None else None


def _description(
    field: str,
    option: str,
    target: TargetField,
    result: ProposalResult,
    retained_claims: dict[str, _RetainedClaim],
    automatic_evidence: _AutomaticWorkEvidence | None,
) -> RichFieldPreview:
    source_references: tuple[str, ...] | None = None
    if automatic_evidence is None:
        candidate, reason = _one_typed_candidate(result, ProposalValueKind.TEXT)
    else:
        candidate, source_references, reason = _automatic_description_candidate(
            result,
            automatic_evidence,
            retained_claims,
        )
    if candidate is None:
        return _abstain(
            field, option, target, _data_value(target.value), reason or "no_candidate"
        )
    if option not in {
        "safe_plain_text",
        "google_visible_text",
        "replace_safe_plain_text",
    }:
        return _abstain(
            field,
            option,
            target,
            _data_value(target.value),
            "policy_option_unavailable",
        )
    candidate_references = (
        candidate.evidence_references
        if source_references is None
        else source_references
    )
    if not candidate_references:
        return _abstain(
            field,
            option,
            target,
            _data_value(target.value),
            "option_evidence_unavailable",
        )
    google_references = tuple(
        reference
        for reference in candidate_references
        if _google_description_reference(reference, candidate, retained_claims)
    )
    ordinary_references = tuple(
        reference
        for reference in candidate_references
        if _ordinary_description_reference(
            reference,
            candidate,
            retained_claims,
            audiobook=automatic_evidence is not None and automatic_evidence.audiobook,
        )
    )
    if option == "google_visible_text" and not google_references:
        return _abstain(
            field,
            option,
            target,
            _data_value(target.value),
            "option_evidence_unavailable",
        )
    if (
        option in {"safe_plain_text", "replace_safe_plain_text"}
        and not ordinary_references
    ):
        return _abstain(
            field,
            option,
            target,
            _data_value(target.value),
            "option_evidence_unavailable",
        )
    source_references = (
        google_references if option == "google_visible_text" else ordinary_references
    )
    desired = _data_value(candidate.value.value)
    return RichFieldPreview(
        field,
        option,
        target.state.value,
        _data_value(target.value),
        "projected",
        desired,
        None,
        False,
        None,
        candidate.alternative_id,
        source_references,
        (),
    )


def _google_description_reference(
    reference: str,
    alternative: ProposalAlternative,
    retained_claims: dict[str, _RetainedClaim],
) -> bool:
    retained = retained_claims.get(reference)
    return bool(
        retained is not None
        and type(retained.claim) is ProviderClaim
        and retained.claim.kind is ClaimKind.DESCRIPTION
        and retained.claim.value == alternative.value.value
        and retained.provider is not None
        and retained.provider.authority == "google_books"
        and retained.candidate is not None
        and any(
            evidence.kind is ProviderEvidenceKind.DESCRIPTION_TRANSFORMATION
            and evidence.scope is ClaimScope.WORK
            and evidence.value == "google-books-html-visible-text-v1"
            for evidence in retained.candidate.evidence
        )
    )


def _ordinary_description_reference(
    reference: str,
    alternative: ProposalAlternative,
    retained_claims: dict[str, _RetainedClaim],
    *,
    audiobook: bool = False,
) -> bool:
    retained = retained_claims.get(reference)
    return bool(
        retained is not None
        and type(retained.claim) is ProviderClaim
        and retained.claim.value == alternative.value.value
        and type(retained.candidate) is ProviderCandidate
        and ordinary_provider_description_source_is_safe(
            retained.claim,
            retained.candidate,
            audiobook_work=audiobook
            and retained.provider is not None
            and retained.provider.authority in {"audnexus", "audible_catalog"},
        )
    )


def _audiobook_isbn_refusal(report: MetadataReport) -> str:
    """Explain the reached identifier election without implying absent evidence."""
    claims = tuple(
        claim
        for provider in field_evidence_providers(report)
        for candidate in (*provider.candidates, *provider.recording_lookup_candidates)
        for claim in candidate.claims
        if claim.kind is ClaimKind.ISBN
    )
    if any(
        claim.state not in {FieldState.VALID, FieldState.ABSENT} for claim in claims
    ) or any(
        provider.status
        in {
            ProviderStatus.MALFORMED,
            ProviderStatus.INCOMPLETE,
            ProviderStatus.OVERSIZED,
            ProviderStatus.CANDIDATE_LIMIT_EXCEEDED,
            ProviderStatus.QUERY_LIMIT_EXCEEDED,
        }
        for provider in field_evidence_providers(report)
    ):
        return "source_value_malformed_or_incomplete"
    families = {
        family
        for claim in claims
        if claim.state is FieldState.VALID
        and (family := isbn_family(claim.value)) is not None
    }
    if len(families) > 1:
        return "source_values_conflict"
    if families:
        return "source_value_insufficient_association"
    if any(
        provider.status
        in {
            ProviderStatus.AUTHENTICATION,
            ProviderStatus.AUTHORIZATION,
            ProviderStatus.RATE_LIMITED,
            ProviderStatus.UNAVAILABLE,
        }
        for provider in field_evidence_providers(report)
    ):
        return "source_unavailable"
    return "source_value_absent"


def is_isbn10(value: object) -> bool:
    """Whether a value is a valid ISBN written in its ten-character form."""
    return (
        type(value) is str
        and isbn_family(value) is not None
        and len(re.sub(r"[\s-]", "", value)) == 10
    )


def isbn13_of_current(
    report: MetadataReport, result: ProposalResult, current: object
) -> tuple[ProposalAlternative, str] | None:
    """The ISBN-13 an accepted source states for an ebook's current ISBN-10.

    The alternative is the same ISBN, and every record it cites is accepted for
    this edition. The file stating the ISBN-13 is not enough: a source has to
    state it (#2992).
    """
    family = isbn_family(cast("str", current))
    retained = _retained_claims(report)
    for alternative in result.alternatives:
        value = alternative.value.value
        if type(value) is not str or isbn_family(value) != family:
            continue
        written = select_isbn_representation(report, alternative, "prefer_isbn13")
        if written is not None and any(
            claim.provider is not None
            and getattr(claim.claim, "value", None) == written
            for reference in alternative.evidence_references
            if (claim := retained.get(reference)) is not None
        ):
            return alternative, written
    return None


def _isbn(
    field: str,
    option: str,
    target: TargetField,
    result: ProposalResult,
    report: MetadataReport,
) -> RichFieldPreview:
    if target.state is TargetFieldState.VALUE and is_isbn10(target.value) and report.audio is None:
        rewrite = isbn13_of_current(report, result, target.value)
        if rewrite is None:
            return _preserved(field, option, target, target.value)
        alternative, value = rewrite
        return RichFieldPreview(
            field,
            option,
            target.state.value,
            target.value,
            "projected",
            value,
            VERIFIED_MANIFESTATION_ISBN_REASON,
            False,
            None,
            alternative.alternative_id,
            alternative.evidence_references,
        )
    if (
        target.state in _EMPTY or malformed_identifier(target)
    ) and result.reasons not in _ELECTED_ISBN_REASONS:
        return _abstain(
            field,
            option,
            target,
            _data_value(target.value),
            _audiobook_isbn_refusal(report)
            if report.audio is not None
            else "manifestation_verification_required",
        )
    candidate = _selected_verified_manifestation_isbn_candidate(result)
    if candidate is None:
        return _abstain(
            field, option, target, _data_value(target.value), "no_candidate"
        )
    if option not in {"preserve_exact", "prefer_isbn13"}:
        return _abstain(
            field,
            option,
            target,
            _data_value(target.value),
            "policy_option_unavailable",
        )
    value = select_isbn_representation(report, candidate, option)
    if value is None:
        return _abstain(
            field,
            option,
            target,
            _data_value(target.value),
            "option_evidence_unavailable",
        )
    return RichFieldPreview(
        field,
        option,
        target.state.value,
        _data_value(target.value),
        "projected",
        value,
        result.reasons[0],
        False,
        None,
        candidate.alternative_id,
        candidate.evidence_references,
    )


def select_isbn_representation(
    report: MetadataReport,
    candidate: ProposalAlternative,
    option: str,
) -> str | None:
    """Select one policy-admitted exact ISBN lexical from retained evidence."""
    accepted = {
        evidence.reference
        for evidence in report.identifier_evidence
        if evidence.relation in {IdentifierRelation.ACCEPTED, IdentifierRelation.RECORDING_ASSOCIATED}
    }
    retained_claims = _retained_claims(report)
    family = isbn_family(
        candidate.value.value if type(candidate.value.value) is str else None
    )
    if family is None or not candidate.evidence_references:
        return None
    values: list[tuple[str, bool]] = []
    for reference in candidate.evidence_references:
        if reference not in accepted:
            continue
        retained = retained_claims.get(reference)
        claim = None if retained is None else retained.claim
        value = getattr(claim, "value", getattr(claim, "canonical", None))
        if (
            claim is None
            or claim.kind is not ClaimKind.ISBN
            or type(value) is not str
            or getattr(claim, "applicability", None) not in {"ebook", "unknown"}
            or isbn_family(value) != family
        ):
            return None
        values.append((value, retained.provider is None))
    if option == "preserve_exact":
        values = [value for value in values if value[1] or report.audio is not None]
    else:
        values = [
            value
            for value in values
            if _ISBN13.fullmatch(value[0]) is not None
            and isbn_family(value[0]) == value[0]
        ]
    return min((value[0] for value in values), default=None)


def _asin(
    field: str,
    option: str,
    target: TargetField,
    result: ProposalResult,
    retained_claims: dict[str, _RetainedClaim],
) -> RichFieldPreview:
    candidate, reason = _one_typed_candidate(result, ProposalValueKind.TEXT)
    if candidate is None:
        return _abstain(field, option, target, _data_value(target.value), reason or "no_candidate")
    if option not in {"preserve_exact", "ebook_manifestation"}:
        return _abstain(field, option, target, _data_value(target.value), "policy_option_unavailable")
    if option == "ebook_manifestation" and (
        not candidate.evidence_references
        or any(
            not _identifier_reference(reference, ClaimKind.ASIN, candidate, retained_claims, {"ebook"})
            for reference in candidate.evidence_references
        )
    ):
        return _abstain(field, option, target, _data_value(target.value), "option_evidence_unavailable")
    # The elected alternative and the evidence it cites travel with the
    # preview, because a qualified audiobook ASIN decision is minted from this
    # projection and has to name what it acted on (#967).
    return RichFieldPreview(
        field, option, target.state.value, _data_value(target.value), "projected",
        candidate.value.value, None, False, None,
        candidate.alternative_id, candidate.evidence_references, (),
    )


def _identifier_reference(
    reference: str,
    kind: ClaimKind,
    alternative: ProposalAlternative,
    retained_claims: dict[str, _RetainedClaim],
    applicability: set[str],
) -> bool:
    retained = retained_claims.get(reference)
    claim = None if retained is None else retained.claim
    return bool(
        claim is not None
        and claim.kind is kind
        and getattr(claim, "value", getattr(claim, "canonical", None)) == alternative.value.value
        and getattr(claim, "applicability", None) in applicability
    )


def _preserved(field: str, option: str, target: TargetField, current: object) -> RichFieldPreview:
    return RichFieldPreview(field, option, target.state.value, current, "no_op", current, "target_preserved")


def _abstain(field: str, option: str, target: TargetField, current: object, reason: str) -> RichFieldPreview:
    return RichFieldPreview(field, option, target.state.value, current, "abstain", None, reason)


def _subtitle_bundle(
    field: str,
    option: str,
    target: TargetField,
    result: ProposalResult,
    proposal: ProposalSet,
    report: MetadataReport,
) -> RichFieldPreview:
    """Expose only an admitted title/subtitle combination; never parse title text."""
    alternatives = {value.destination: {alt.alternative_id: alt for alt in value.alternatives} for value in proposal.results}
    matches = {}
    for combination in proposal.bibliographic_combinations:
        selected = {selection.destination: selection for selection in combination.selections}
        title = selected[TargetDestination.TITLE]
        subtitle = selected[TargetDestination.SUBTITLE]
        if title.kind is BibliographicSelectionKind.CANDIDATE and subtitle.kind is BibliographicSelectionKind.CANDIDATE:
            left = alternatives[TargetDestination.TITLE].get(title.alternative_id)
            right = alternatives[TargetDestination.SUBTITLE].get(subtitle.alternative_id)
            if left is not None and right is not None:
                matches[(left.alternative_id, right.alternative_id)] = (left, right)
    if len(matches) != 1:
        return _abstain(field, option, target, _data_value(target.value), "atomic_bundle_unavailable" if not matches else "ambiguous_evidence")
    title_candidate, candidate = next(iter(matches.values()))
    current_title = next(
        value for value in report.target.fields
        if value.destination is TargetDestination.TITLE
    )
    if (
        current_title.state is not TargetFieldState.VALUE
        or type(current_title.value) is not str
        or not any(
            # Spelled as the library spells it, but a spelling mark alone
            # never splits the title from its subtitle (#2554).
            without_spelling_marks(report.target.work_title)
            == without_spelling_marks(
                normalize_title(title_candidate.value.value + separator + candidate.value.value)
            )
            for separator in _SUBTITLE_SEPARATORS
        )
    ):
        return _abstain(
            field, option, target, _data_value(target.value),
            "corroborated_split_unavailable",
        )
    desired = {"title": _data_value(title_candidate.value.value), "subtitle": _data_value(candidate.value.value)}
    return RichFieldPreview(
        field, option, target.state.value, _data_value(target.value), "projected", desired, None,
        source_candidate_id=candidate.alternative_id,
        source_evidence_references=candidate.evidence_references,
        source_combination_ids=tuple(sorted(
            combination.combination_id for combination in proposal.bibliographic_combinations
            if all(any(selection.destination is destination and selection.alternative_id == alternative.alternative_id
                       for selection in combination.selections)
                   for destination, alternative in ((TargetDestination.TITLE, title_candidate), (TargetDestination.SUBTITLE, candidate)))
        )),
    )


def _combination_member(proposal: ProposalSet, destination: TargetDestination) -> ProposalAlternative | None:
    alternatives = {value.destination: {alt.alternative_id: alt for alt in value.alternatives} for value in proposal.results}
    matches = {}
    for combination in proposal.bibliographic_combinations:
        selection = next(value for value in combination.selections if value.destination is destination)
        if selection.kind is BibliographicSelectionKind.CANDIDATE:
            candidate = alternatives[destination].get(selection.alternative_id)
            if candidate is not None:
                matches[candidate.alternative_id] = candidate
    return next(iter(matches.values())) if len(matches) == 1 else None


def _candidate_combination_ids(
    proposal: ProposalSet, candidate: ProposalAlternative
) -> tuple[str, ...]:
    return tuple(
        sorted(
            combination.combination_id
            for combination in proposal.bibliographic_combinations
            if any(
                selection.kind is BibliographicSelectionKind.CANDIDATE
                and selection.alternative_id == candidate.alternative_id
                for selection in combination.selections
            )
        )
    )


def project_f20_automatic_decision_value(
    field: str,
    option: str,
    candidate_value: object,
    current_value: object = None,
    *,
    genre_list: GenreList | None = None,
) -> dict[str, object]:
    """Project one qualified proposal value to its exact target shape.

    Genres under Tidy and add or Replace are read through ``genre_list``, the
    list the set was read with, and are refused without one.
    """
    if f"{field}:{option}" not in F20_PASSING_AUTOMATIC_OPTIONS:
        raise RichMetadataPreviewError("rich automatic projection is unavailable")
    if type(candidate_value) is not dict or set(candidate_value) != {"kind", "value"}:
        raise RichMetadataPreviewError("rich automatic projection is invalid")
    if field == "series":
        values = candidate_value["value"]
        if current_value is not None or candidate_value["kind"] != "series" or type(values) is not list or not values:
            raise RichMetadataPreviewError("rich automatic projection is invalid")
        return {"kind": "series", "value": list(values)}
    if field == "isbn_form":
        if candidate_value["kind"] != "text" or type(candidate_value["value"]) is not str:
            raise RichMetadataPreviewError("rich automatic projection is invalid")
        return {"kind": "text", "value": candidate_value["value"]}
    if field == "subtitle":
        value = candidate_value["value"]
        if (
            candidate_value["kind"] != "text"
            or type(value) is not str
            # Marketing copy is never a subtitle (#2992), and Replace descriptive
            # replaces only a promotional one.
            or marketing_copy(value)
            or (
                option == "replace_descriptive"
                and current_value not in (None, "", value)
                and not promotional_announcement(current_value)
            )
        ):
            raise RichMetadataPreviewError("rich automatic projection is invalid")
        return {"kind": "text", "value": value}
    if field == "description_fill":
        if (
            candidate_value["kind"] != "text"
            or not _eligible_ebook_synopsis(candidate_value["value"])
            # A placeholder, or a cut-off text the value completes, holds
            # nothing to keep (#2992).
            or (
                current_value is not None
                and not synopsis_missing(current_value, candidate_value["value"])
            )
        ):
            raise RichMetadataPreviewError("rich automatic projection is invalid")
        return {"kind": "text", "value": candidate_value["value"]}
    if field in {"genres", "tags"}:
        values = candidate_value["value"]
        if (
            candidate_value["kind"] != "list"
            or type(values) is not list
            or not values
            or any(type(value) is not str for value in values)
        ):
            raise RichMetadataPreviewError("rich automatic projection is invalid")
        tidied = field == "genres" and option in {"add", "replace"}
        if (option == "add" or tidied) and current_value is not None and (
            type(current_value) not in {list, tuple}
            or any(type(value) is not str for value in current_value)
        ):
            raise RichMetadataPreviewError("rich automatic projection is invalid")
        if tidied:
            if genre_list is None:
                raise RichMetadataPreviewError("rich automatic projection is invalid")
            present = () if current_value is None else tuple(cast("Sequence[str]", current_value))
            values = list(
                tidy_genres(present, values, genre_list)
                if option == "add"
                else replace_genres(present, values, genre_list)
            )
        elif option == "add" and current_value is not None:
            values = [*cast("Sequence[str]", current_value), *(value for value in values if not _held(value, current_value))]
        if len(values) > MAX_TAGS:
            raise RichMetadataPreviewError("rich automatic projection is oversized")
        return {"kind": "list", "value": values}
    raise RichMetadataPreviewError("rich automatic projection is unavailable")


def project_audiobook_automatic_decision_value(
    destination: str,
    field: str,
    qualified_option: str,
    candidate_value: object,
    current_value: object,
    *,
    genre_list: GenreList | None = None,
) -> dict[str, object]:
    """Reconstruct the operation before removing its qualification suffix.

    Genres are projected as for an ebook, through ``genre_list``.
    """
    option = qualified_option.rsplit(":", 1)[0]
    if type(candidate_value) is not dict or set(candidate_value) != {"kind", "value"}:
        raise RichMetadataPreviewError("rich automatic projection is invalid")
    if field == "genres" and audiobook_format_only_genres(candidate_value["value"]):
        raise RichMetadataPreviewError("rich automatic projection is invalid")
    if field == "series" and option in {"add_qualified", "replace_qualified"}:
        values = candidate_value["value"]
        if candidate_value["kind"] != "series" or type(values) is not list or not values:
            raise RichMetadataPreviewError("rich automatic projection is invalid")
        if option == "add_qualified" and current_value is not None:
            current = _data_value(current_value)
            if type(current) not in {list, tuple}:
                raise RichMetadataPreviewError("rich automatic projection is invalid")
            values = _add_series_associations(current, values)
        projected: dict[str, object] = {"kind": "series", "value": values}
    elif field == "tags" and option == "add" and current_value is not None:
        projected = project_f20_automatic_decision_value(
            field, "replace", {
                "kind": candidate_value["kind"],
                "value": _add_audiobook_taxonomy_members(current_value, candidate_value["value"]),
            }, None,
        )
    elif field == "explicit" and option == "adult_product":
        if candidate_value["kind"] != "boolean" or candidate_value["value"] is not True or (current_value is not None and type(current_value) is not bool):
            raise RichMetadataPreviewError("rich automatic projection is invalid")
        projected = {"kind": "boolean", "value": True}
    elif field == "description_fill":
        value = candidate_value["value"]
        if candidate_value["kind"] != "text" or not plain_audiobook_synopsis(value) or recognized_synopsis_placeholder(value) or mostly_quoted_praise(value) or catalogue_note(value):
            raise RichMetadataPreviewError("rich automatic projection is invalid")
        if current_value not in (None, "", value) and not (
            synopsis_missing(current_value, value)
            or (
                option == "replace_safe_plain_text"
                and plain_audiobook_synopsis(current_value)
                and synopsis_header(current_value)
                and values_match(TargetDestination.DESCRIPTION, current_value, value)
            )
        ):
            raise RichMetadataPreviewError("rich automatic projection is invalid")
        projected = {"kind": "text", "value": value}
    elif field == "subtitle" and option == "replace_descriptive":
        value = candidate_value["value"]
        if candidate_value["kind"] != "text" or type(value) is not str or marketing_copy(value):
            raise RichMetadataPreviewError("rich automatic projection is invalid")
        if current_value not in (None, "", value) and not promotional_announcement(current_value):
            raise RichMetadataPreviewError("rich automatic projection is invalid")
        projected = {"kind": "text", "value": value}
    else:
        # An audiobook's fill writes the first series of the list (#3074).
        if field == "series" and type(candidate_value["value"]) is list:
            candidate_value = {**candidate_value, "value": candidate_value["value"][:1]}
        projected = project_f20_automatic_decision_value(
            field,
            "safe_plain_text" if option == "replace_safe_plain_text" else option,
            candidate_value,
            current_value,
            genre_list=genre_list,
        )
    identity = identity_for_effect(
        destination, field, option, _data_value(current_value), projected["value"]
    )
    if identity != f"{field}:{qualified_option}":
        raise RichMetadataPreviewError("rich automatic operation is unqualified")
    return projected


def _add_audiobook_taxonomy_members(current: object, desired: object) -> list[str]:
    """Keep incumbent taxonomy spelling when an admitted member is equivalent."""
    if (
        type(current) not in {list, tuple} or type(desired) not in {list, tuple}
        or any(type(item) is not str for item in (*current, *desired))
    ):
        raise RichMetadataPreviewError("rich automatic projection is invalid")
    return [*current, *(item for item in desired if not any(
        values_match(TargetDestination.GENRES, existing, item) for existing in current
    ))]


def _add_series_associations(current: object, desired: object) -> list[object]:
    """Retain existing displays while adding only distinct bound series pairs."""
    if type(current) not in {list, tuple} or type(desired) not in {list, tuple}:
        raise RichMetadataPreviewError("rich automatic projection is invalid")
    def identity(item: object) -> tuple[str, str | None]:
        if (
            type(item) is not dict or set(item) != {"name", "sequence"}
            or type(item["name"]) is not str
            or (item["sequence"] is not None and type(item["sequence"]) is not str)
        ):
            raise RichMetadataPreviewError("rich automatic projection is invalid")
        return series_name_equivalence_key(item["name"]), item["sequence"]
    existing = {identity(item) for item in current}
    return [*current, *(item for item in desired if identity(item) not in existing)]


def _held(item: object, members: object) -> bool:
    """Whether a list holds this member, in any stored form of its text (#2670)."""
    return one_text_form(item) in map(one_text_form, cast("Sequence[object]", members))


def _data_value(value: object) -> object:
    if isinstance(value, tuple):
        return tuple(item.to_data() if hasattr(item, "to_data") else item for item in value)
    return value


__all__ = [
    "RichFieldPreview",
    "RichMetadataPreview",
    "RichMetadataPreviewError",
    "cites_format_words",
    "compile_rich_metadata_preview",
    "project_f20_automatic_decision_value",
    "SourcelessGenreTidy",
    "is_isbn10",
    "isbn13_of_current",
    "select_isbn_representation",
    "series_claim_pairs",
    "sourceless_genre_tidy",
    "unaccepted_recording_genre_fill",
]
