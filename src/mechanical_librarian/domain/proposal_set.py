"""Pure, fixed-policy proposal evaluation for one exact metadata report."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import unicodedata
from collections import Counter
from dataclasses import InitVar, dataclass, replace
from decimal import Decimal
from enum import StrEnum
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Final,
    Iterable,
    Iterator,
    Literal,
    Mapping,
    Self,
    Sequence,
    cast,
)

from mechanical_librarian.domain.audio_inspection import AudioInspectionField
from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity,
    candidate_edition_asin,
    carried_asin_precedence,
    recording_runtime_refused,
    target_current_asin,
    unconfirmed_audio_editions,
    verified_carried_asin,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverDesignation,
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
)
from mechanical_librarian.domain.dropped_volume import (
    label_numbers,
    labels_number_two_volumes,
    leaves_only_the_series,
    only_numbers_a_volume,
    series_name_in_own_title,
    tail_numbers_a_volume,
    volume_labels,
    volume_numbers_and_name,
)
from mechanical_librarian.domain.epub_inspection import DateEvent, DatePrecision
from mechanical_librarian.domain.evidence_bounds import (
    EvidenceValueError,
    validate_projection_text,
    without_spelling_marks,
)
from mechanical_librarian.domain.field_outcomes import (
    language_canonical_name,
    language_canonical_tag,
    language_equivalence_class,
    language_identity,
    language_is_unknown,
    language_outcomes_compatible,
    languages_exclude,
    publisher_statement_valid,
)
from mechanical_librarian.domain.field_value_comparison import (
    audiobook_format_only_genres,
    audiobookshelf_author_order,
    canonical_text,
    creator_list_reordered,
    description_alternative_immaterial,
    genre_alternative_immaterial,
    one_text_form,
    plain_audiobook_synopsis,
    recognized_synopsis_placeholder,
    stated_calendar_date,
    title_article_key,
    title_has_leading_article,
    title_identity_key,
    title_leading_article,
    values_match,
    with_library_spelling,
    without_format_characters,
)
from mechanical_librarian.domain.genre_list import GenreList, starter_genre_list
from mechanical_librarian.domain.letter_case import single_case, title_single_case
from mechanical_librarian.domain.main_title import (
    added_text,
    numbered_series,
    read_title,
)
from mechanical_librarian.domain.main_title import name_key as series_name_key
from mechanical_librarian.domain.metadata_policy import OPTION_CATALOGUE
from mechanical_librarian.domain.metadata_report import (
    ASSERTED_ASIN_BASES,
    AUDIO_FILE_FORMATS,
    AUDIOBOOK_PROVIDER_AUTHORITIES,
    CORROBORATED_RULE_AUTHORITY,
    RECORD_LOOKUP_SOURCES,
    CarriedRecord,
    ClaimKind,
    ClaimScope,
    Comparison,
    FieldState,
    IdentifierEvidence,
    IdentifierRelation,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidenceKind,
    ProviderIdentityBinding,
    ProviderLaneObservation,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    RecordingCorroboration,
    ReportValueError,
    TargetDestination,
    TargetField,
    TargetFieldState,
    TargetSeries,
    WorkIdentityContradiction,
    canonical_asin,
    canonical_json,
    carried_record_identity,
    comma_inverted_name,
    complete_creator_identity_bindings,
    creator_comparison_key,
    creator_list_relation,
    creator_sequence_methods,
    derive_identifier_evidence,
    discovery_lane_identity,
    echoed_target_values,
    field_evidence_providers,
    isbn_family,
    listed_credit_authors,
    manifestation_publication_compatible,
    manifestation_publication_contradicted,
    names_no_value,
    normalize_date_value,
    normalize_title,
    owner_link_lanes,
    provider_candidate_exact_work_identity_admission,
    provider_candidate_has_work_identity_veto,
    provider_candidate_identity_title_claims,
    provider_candidate_series_identity_matches,
    provider_candidate_set_exact_work_identity_admission,
    provider_candidate_set_work_identity_admission,
    provider_candidate_work_identity_contradiction,
    provider_supplies_field_evidence,
    publication_date_is_voting,
    recording_association_references,
    recording_corroboration,
    recording_variant_conflict,
    report_work_identity_context,
    searched_name,
    title_key,
    work_discovery_lane_payloads,
)
from mechanical_librarian.domain.provider_value_language import (
    established_work_languages,
    open_library_value_exclusion,
)
from mechanical_librarian.domain.script_spelling import PLAIN_LETTERS, standard_width
from mechanical_librarian.domain.title_scope import same_scope
from mechanical_librarian.domain.work_identity import (
    WorkTitleElectionMatch,
    WorkTitleTransformationFamily,
    comparison_author,
    direct_work_title_election_matches,
    initials_folded_name,
    other_language_position,
    series_label_name,
    series_label_segment,
    work_query_ladder,
    work_title_election_matches,
)
from mechanical_librarian.domain.work_identity_levels import (
    LevelAdmission,
    WorkIdentityLevel,
    level_admission,
    omnibus_against_volume,
)
from mechanical_librarian.domain.written_form import (
    GENERIC_SUBTITLES,
    STRAIGHT_QUOTES,
    DecorationFamily,
    TitleDecoration,
    edition_named,
    names_may_be_one_person,
    names_written_alike,
    page_heading,
    people_written_alike,
    reads_as_series,
    title_decorations,
    written_span,
)
from mechanical_librarian.domain.written_form import (
    title_key as written_title_key,
)

if TYPE_CHECKING:
    from mechanical_librarian.domain.cover_evidence import CoverArtifact

PROPOSAL_SCHEMA = "proposal-set-v9"
# What the proposals in one set were formed for. F47 owns the writes, so this
# is what tells a decision recorded against an audiobook apart from one that
# may be applied, and it is bound into the set's identity rather than derived
# beside it (#966).
MEDIA_KINDS = ("ebook", "audiobook")
POLICY_VERSION = "fixed-conservative-v74"
# The ASIN grammar a stored value is read by: ten ASCII letters and digits, in
# either case.
_STORED_ASIN = re.compile(r"[A-Za-z0-9]{10}")


def malformed_identifier(target: TargetField) -> bool:
    """Whether a current ISBN or ASIN is stored text that is not a valid one.

    It is read as it is stored (#2429): the empty path's evidence offers a
    valid one in its place, and nothing preserves it as if it were one.
    """
    if target.state is not TargetFieldState.VALUE or type(target.value) is not str:
        return False
    if target.destination is TargetDestination.ISBN:
        return isbn_family(target.value) is None
    return (
        target.destination is TargetDestination.ASIN
        and _STORED_ASIN.fullmatch(target.value) is None
    )


BIBLIOGRAPHIC_RELATIONSHIP_SCHEMA = "bibliographic-relationships-v1"
MAX_BIBLIOGRAPHIC_COMBINATIONS = 256
MAX_PROPOSAL_BYTES = 2_097_152
HARDCOVER_AUTHORITY = "hardcover"
_AUDNEXUS_AUTHORITY: Final = "audnexus"
# A list proposal holds at most this many members, a genre list's reading too.
_MOST_GENRES: Final = 32
# The votes a genre needs where its source counts its readers' (ADR-0118).
FEWEST_GENRE_VOTES: Final = 3
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_REPORT_ID = re.compile(r"^report_[0-9a-f]{64}$")
_PROPOSAL_SET_ID = re.compile(r"^proposal_set_[0-9a-f]{64}$")
_ALTERNATIVE_ID = re.compile(r"^alternative_[0-9a-f]{64}$")
_COMBINATION_ID = re.compile(r"^bibliographic_combination_[0-9a-f]{64}$")
_REPRESENTATION_ID = re.compile(r"^representation_[0-9a-f]{64}$")
_EVIDENCE_REFERENCE = re.compile(
    r"^(?:local|provider|evidence|abs|epub|hardcover|open_library|inventaire|audible_catalog|itunes_search|retained)_[0-9a-f]{64}$"
)
_CORRELATION = re.compile(r"^correlation_[0-9a-f]{64}$")
_REASON = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class ProposalValueError(ValueError):
    """A ProposalSet value is outside the fixed contract."""


class ProposalOutcome(StrEnum):
    PROPOSE_CHANGE = "propose_change"
    ACCEPTABLE_CHOICE = "acceptable_choice"
    UNRESOLVED_CHOICE = "unresolved_choice"
    KEEP = "keep"
    REJECT = "reject"
    DEFER = "defer"
    INELIGIBLE = "ineligible"


class ProposalValueKind(StrEnum):
    TEXT = "text"
    BOOLEAN = "boolean"
    LIST = "list"
    SERIES = "series"
    COVER = "cover"


class ProposalScope(StrEnum):
    WORK = "work"
    EDITION = "edition"
    COVER = "cover"


class ProposalAssessment(StrEnum):
    PRESERVES_TARGET = "preserves_target"
    FILLS_EMPTY = "fills_empty"
    REPLACES_TARGET = "replaces_target"


class BibliographicSelectionKind(StrEnum):
    CANDIDATE = "candidate"
    PRESERVE_TARGET = "preserve_target"


_BIBLIOGRAPHIC_DESTINATIONS = (
    TargetDestination.TITLE,
    TargetDestination.SUBTITLE,
    TargetDestination.SERIES,
)


_DESTINATION_VALUE_SCOPES: dict[
    TargetDestination, frozenset[tuple[ProposalValueKind, ProposalScope]]
] = {
    TargetDestination.TITLE: frozenset({(ProposalValueKind.TEXT, ProposalScope.WORK)}),
    TargetDestination.SUBTITLE: frozenset(
        {
            (ProposalValueKind.TEXT, ProposalScope.WORK),
            (ProposalValueKind.TEXT, ProposalScope.EDITION),
        }
    ),
    TargetDestination.AUTHORS: frozenset(
        {(ProposalValueKind.LIST, ProposalScope.WORK)}
    ),
    TargetDestination.NARRATORS: frozenset(
        {(ProposalValueKind.LIST, ProposalScope.EDITION)}
    ),
    TargetDestination.SERIES: frozenset(
        {(ProposalValueKind.SERIES, ProposalScope.WORK)}
    ),
    TargetDestination.GENRES: frozenset({(ProposalValueKind.LIST, ProposalScope.WORK)}),
    # Published year is retained target context for the single canonical
    # publication-date result.  It must never carry an independent candidate.
    TargetDestination.PUBLISHED_YEAR: frozenset(),
    TargetDestination.PUBLISHED_DATE: frozenset(
        {
            (ProposalValueKind.TEXT, ProposalScope.WORK),
            (ProposalValueKind.TEXT, ProposalScope.EDITION),
        }
    ),
    TargetDestination.PUBLISHER: frozenset(
        {(ProposalValueKind.TEXT, ProposalScope.EDITION)}
    ),
    TargetDestination.DESCRIPTION: frozenset(
        {(ProposalValueKind.TEXT, ProposalScope.WORK)}
    ),
    TargetDestination.ISBN: frozenset(
        {(ProposalValueKind.TEXT, ProposalScope.EDITION)}
    ),
    TargetDestination.ASIN: frozenset(
        {(ProposalValueKind.TEXT, ProposalScope.EDITION)}
    ),
    TargetDestination.LANGUAGE: frozenset(
        {(ProposalValueKind.TEXT, ProposalScope.EDITION)}
    ),
    TargetDestination.EXPLICIT: frozenset(
        {(ProposalValueKind.BOOLEAN, ProposalScope.EDITION)}
    ),
    TargetDestination.TAGS: frozenset({(ProposalValueKind.LIST, ProposalScope.WORK)}),
    TargetDestination.COVER: frozenset(
        {(ProposalValueKind.COVER, ProposalScope.COVER)}
    ),
}

_DESTINATION_DATE_SEMANTICS: dict[
    TargetDestination,
    frozenset[tuple[DateEvent | None, DatePrecision | None]],
] = {
    destination: (
        frozenset(
            {
                (DateEvent.MANIFESTATION_PUBLICATION, DatePrecision.YEAR),
                (DateEvent.MANIFESTATION_PUBLICATION, DatePrecision.MONTH),
                (DateEvent.MANIFESTATION_PUBLICATION, DatePrecision.DAY),
                (DateEvent.WORK_FIRST_PUBLICATION, DatePrecision.YEAR),
                (DateEvent.WORK_FIRST_PUBLICATION, DatePrecision.MONTH),
                (DateEvent.WORK_FIRST_PUBLICATION, DatePrecision.DAY),
            }
        )
        if destination is TargetDestination.PUBLISHED_DATE
        else frozenset({(None, None)})
    )
    for destination in TargetDestination
}

_TITLE_CONSENSUS_FAMILIES = (
    WorkTitleTransformationFamily.BRACKET_SOURCE_TAG,
    WorkTitleTransformationFamily.EXPLICIT_IDENTIFIER,
    WorkTitleTransformationFamily.PARENTHESIZED_BARE_NUMBER,
    WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME,
    WorkTitleTransformationFamily.PARENTHESIZED_YEAR,
    WorkTitleTransformationFamily.SUBTITLE_SEGMENT,
)
# The title the sources agree on, written as they write it (#2250, rule 3). It
# writes under the provider-consensus title option.
SOURCES_AGREE_TITLE_REASON = "sources_agree_title"
PROVIDER_CONSENSUS_TITLE_REASONS = frozenset(
    {
        *(
            f"provider_consensus_title_{family.value}"
            for family in _TITLE_CONSENSUS_FAMILIES
        ),
        SOURCES_AGREE_TITLE_REASON,
    }
)
DECORATION_EQUIVALENT_TITLE_REASONS = frozenset(
    f"decoration_equivalent_{family.value}" for family in _TITLE_CONSENSUS_FAMILIES
)
# The current title less series, sales or kind-of-book text that two sources
# leave out, whatever text the others add (#3076). It shares the tidy option.
ADDED_TEXT_TITLE_REASON = "decoration_tidy_added_text"
# ADR-0067's tidy tranche and the clean titles of #2250 rule 4, which share
# its option and name the decoration removed.
DECORATION_TIDY_TITLE_REASONS = frozenset(
    {
        *(f"decoration_tidy_{family.value}" for family in _TITLE_CONSENSUS_FAMILIES),
        *(f"decoration_tidy_{family.value}" for family in DecorationFamily),
        ADDED_TEXT_TITLE_REASON,
    }
)
# The current title stays: the sources state it most, or only decorate it
# (#2250, rule 2).
CURRENT_TITLE_MOST_STATED_REASON = "current_title_most_stated"
# Every source states the current title and only the file still holds the one
# it replaced (#3099).
FILE_TITLE_REPLACED_REASON = "file_title_replaced"
# Never shorten a title over an edition or to the book's own series name.
TITLE_EDITION_NAMED_REASON = "title_edition_named"
TITLE_IS_SERIES_NAME_REASON = "title_is_series_name"
# The current authors are the sources' written differently, or the current
# list is the one they state most (#2250, rule 5).
CONTRIBUTOR_NAMES_WRITTEN_ALIKE_REASON = "contributor_names_written_alike"
# A current `Family, Given` name turned round as a source writes it.
CONTRIBUTOR_NAME_TURNED_ROUND_REASON = "contributor_name_turned_round"
DECORATION_TIDY_SERIES_UNPRESERVED_REASON = "decoration_tidy_series_unpreserved"
DECORATION_EQUIVALENCE_PROVIDER_DISSENT_REASON = (
    "decoration_equivalence_provider_dissent"
)
DECORATION_EQUIVALENCE_DECORATED_CONSENSUS_REASON = (
    "decoration_equivalence_decorated_consensus"
)
SUBTITLE_SEGMENT_UNCORROBORATED_REASON = "subtitle_segment_uncorroborated"
SUBTITLE_SEGMENT_PROVIDER_DISSENT_REASON = "subtitle_segment_provider_dissent"
SUBTITLE_SEGMENT_DECORATED_CONSENSUS_REASON = "subtitle_segment_decorated_consensus"
PROVIDER_CONSENSUS_CONTRIBUTOR_DISPLAY_REASON = "provider_consensus_contributor_display"
EVIDENCE_LED_TITLE_REASON = "isbn_creator_supported_title"
VERIFIED_MANIFESTATION_ISBN_REASON = "verified_manifestation_isbn"
RECORDING_ASSOCIATED_ISBN_REASON = "recording_associated_isbn"
MANIFESTATION_ISBN_VERIFICATION_REQUIRED_REASON = "manifestation_verification_required"
# An empty ebook ISBN the file itself states, with a second witness: a record
# of the same book stating it, or else the package and the copyright page
# together. Each is a separate reason (ADR-0080 amendment, #2253).
FILE_STATED_ISBN_REASON = "file_stated_isbn"
FILE_PAGE_ISBN_REASON = "file_page_isbn"
WORK_ALTERNATIVE_IMMATERIAL_REASON = "work_alternative_immaterial"
# A populated description or genre list that passes the floor. Under a policy
# option that only fills empty fields it stays choosable but is not queued; the
# attention facts read the option (#1310).
POPULATED_VALUE_MEETS_FLOOR_REASON = "populated_value_meets_floor"
# A current language one class's display name only spells differently (#1314).
LANGUAGE_DISPLAY_NAME_REASON = "language_display_name"
# Two independent sources name one other language than an ebook's current one,
# and no source names the current one or a third (#2256).
LANGUAGE_SOURCES_CONTRADICT_REASON = "language_sources_contradict_current"
_LANGUAGE_REPLACEMENT_REASONS = (
    (LANGUAGE_DISPLAY_NAME_REASON,),
    (LANGUAGE_SOURCES_CONTRADICT_REASON,),
)

_OUTCOME_REASON_SETS: dict[ProposalOutcome, frozenset[tuple[str, ...]]] = {
    ProposalOutcome.PROPOSE_CHANGE: frozenset(
        {
            ("unique_safe_cover",),
            (EVIDENCE_LED_TITLE_REASON,),
            ("unique_typed_candidate",),
            *_LANGUAGE_REPLACEMENT_REASONS,
            ("explicit_author_corroborates_untyped_creator",),
            ("local_attested_subtitle",),
            (VERIFIED_MANIFESTATION_ISBN_REASON,),
            (RECORDING_ASSOCIATED_ISBN_REASON,),
            (FILE_STATED_ISBN_REASON,),
            (FILE_PAGE_ISBN_REASON,),
            *((reason,) for reason in PROVIDER_CONSENSUS_TITLE_REASONS),
            *((reason,) for reason in DECORATION_TIDY_TITLE_REASONS),
            (PROVIDER_CONSENSUS_CONTRIBUTOR_DISPLAY_REASON,),
            (CONTRIBUTOR_NAME_TURNED_ROUND_REASON,),
        }
    ),
    ProposalOutcome.ACCEPTABLE_CHOICE: frozenset({("field_policy_acceptable_choice",)}),
    ProposalOutcome.UNRESOLVED_CHOICE: frozenset(
        {
            ("competing_evidence",),
            ("isbn_title_material_conflict",),
            (MANIFESTATION_ISBN_VERIFICATION_REQUIRED_REASON,),
            (
                "competing_evidence",
                "provider_consensus_title_series_unpreserved",
            ),
            ("competing_evidence", "provider_consensus_title_colon_unused"),
            ("competing_evidence", DECORATION_TIDY_SERIES_UNPRESERVED_REASON),
            ("competing_evidence", DECORATION_EQUIVALENCE_PROVIDER_DISSENT_REASON),
            ("competing_evidence", DECORATION_EQUIVALENCE_DECORATED_CONSENSUS_REASON),
            ("competing_evidence", SUBTITLE_SEGMENT_UNCORROBORATED_REASON),
            ("competing_evidence", SUBTITLE_SEGMENT_PROVIDER_DISSENT_REASON),
            ("competing_evidence", SUBTITLE_SEGMENT_DECORATED_CONSENSUS_REASON),
            *(
                tuple(sorted((base, refusal)))
                for base in ("competing_evidence", "isbn_title_material_conflict")
                for refusal in (
                    TITLE_EDITION_NAMED_REASON,
                    TITLE_IS_SERIES_NAME_REASON,
                    DECORATION_EQUIVALENCE_PROVIDER_DISSENT_REASON,
                    DECORATION_TIDY_SERIES_UNPRESERVED_REASON,
                )
            ),
            ("date_refinement_requires_corroboration", "unique_typed_candidate"),
            ("date_year_conflict", "unique_typed_candidate"),
            ("insufficient_independent_corroboration",),
            ("field_policy_conflict",),
            ("no_safe_bibliographic_combination",),
            ("current_cover_verified", "owner_cover_choice_required"),
            ("cover_gallery_incomplete", "owner_cover_choice_required"),
            (
                "current_cover_unavailable",
                "current_cover_unverified",
                "owner_cover_choice_required",
            ),
            ("populated_subjective_field",),
            ("work_publication_cannot_replace",),
            ("competing_evidence", WORK_ALTERNATIVE_IMMATERIAL_REASON),
            ("populated_subjective_field", WORK_ALTERNATIVE_IMMATERIAL_REASON),
            ("populated_subjective_field", POPULATED_VALUE_MEETS_FLOOR_REASON),
            ("competing_evidence", POPULATED_VALUE_MEETS_FLOOR_REASON),
        }
    ),
    ProposalOutcome.KEEP: frozenset(
        {
            ("current_cover_verified",),
            ("field_policy_preservation",),
            ("positive_preservation_evidence",),
            *((reason,) for reason in DECORATION_EQUIVALENT_TITLE_REASONS),
            (CURRENT_TITLE_MOST_STATED_REASON,),
            (FILE_TITLE_REPLACED_REASON,),
            (CONTRIBUTOR_NAMES_WRITTEN_ALIKE_REASON,),
        }
    ),
    ProposalOutcome.REJECT: frozenset({("policy_reject",)}),
    ProposalOutcome.DEFER: frozenset(
        {
            ("cover_gallery_incomplete",),
            ("current_cover_unverified",),
            ("identifier_applicability_unresolved",),
            ("no_positive_preservation_evidence",),
        }
    ),
    ProposalOutcome.INELIGIBLE: frozenset(
        {
            ("generic_provider_subtitle",),
            ("identifier_validity_invalid",),
            ("no_supported_evidence", SUBTITLE_SEGMENT_UNCORROBORATED_REASON),
            ("no_supported_evidence",),
            ("policy_ignored",),
            ("audiobook_cover_withheld",),
            ("redundant_publication_context",),
            ("target_state_unusable",),
        }
    ),
}

_POLICY_DESTINATIONS: dict[str, frozenset[TargetDestination]] = {
    # A subtitle follows Subtitle alone; a split still needs both (#2729).
    "title_layout": frozenset({TargetDestination.TITLE}),
    "date_precision": frozenset({TargetDestination.PUBLISHED_DATE}),
    "language_rendering": frozenset({TargetDestination.LANGUAGE}),
    "contributor_names": frozenset(
        {TargetDestination.AUTHORS, TargetDestination.NARRATORS}
    ),
    "publisher_preference": frozenset({TargetDestination.PUBLISHER}),
    "subtitle": frozenset({TargetDestination.SUBTITLE}),
    "series": frozenset({TargetDestination.SERIES}),
    "genres": frozenset({TargetDestination.GENRES}),
    "tags": frozenset({TargetDestination.TAGS}),
    "description_fill": frozenset({TargetDestination.DESCRIPTION}),
    "isbn_form": frozenset({TargetDestination.ISBN}),
    "cover_order": frozenset({TargetDestination.COVER}),
    "asin": frozenset({TargetDestination.ASIN}),
    "explicit": frozenset({TargetDestination.EXPLICIT}),
}


@dataclass(frozen=True, slots=True)
class ProposalValue:
    kind: ProposalValueKind
    value: str | bool | tuple[str, ...] | tuple[TargetSeries, ...]

    def __post_init__(self) -> None:
        if type(self.kind) is not ProposalValueKind:
            raise ProposalValueError("proposal value is invalid")
        if self.kind in {ProposalValueKind.TEXT, ProposalValueKind.COVER}:
            if type(self.value) is not str:
                raise ProposalValueError("proposal value is invalid")
            if self.kind is ProposalValueKind.COVER:
                if re.fullmatch(r"^cover_[0-9a-f]{64}$", self.value) is None:
                    raise ProposalValueError("proposal cover value is invalid")
            else:
                _projection(self.value.replace("\n", " "), 16_384)
        elif self.kind is ProposalValueKind.BOOLEAN:
            if type(self.value) is not bool:
                raise ProposalValueError("proposal boolean value is invalid")
        elif self.kind is ProposalValueKind.LIST:
            if (
                type(self.value) is not tuple
                or not self.value
                or len(self.value) > 32
                or any(type(item) is not str for item in self.value)
            ):
                raise ProposalValueError("proposal list value is invalid")
            for item in self.value:
                _projection(item, 512)
        elif (
            type(self.value) is not tuple
            or not self.value
            or len(self.value) > 16
            or any(type(item) is not TargetSeries for item in self.value)
        ):
            raise ProposalValueError("proposal series value is invalid")

    def to_data(self) -> dict[str, object]:
        value: object = self.value
        if self.kind is ProposalValueKind.SERIES:
            value = [item.to_data() for item in self.value]  # type: ignore[union-attr]
        elif type(value) is tuple:
            value = list(value)
        return {"kind": self.kind.value, "value": value}


@dataclass(frozen=True, slots=True)
class ProposalAlternative:
    alternative_id: str
    value: ProposalValue
    assessment: ProposalAssessment
    evidence_references: tuple[str, ...]
    correlations: tuple[str, ...]
    scope: ProposalScope
    date_event: DateEvent | None = None
    date_precision: DatePrecision | None = None

    def __post_init__(self) -> None:
        if (
            _ALTERNATIVE_ID.fullmatch(self.alternative_id) is None
            or type(self.value) is not ProposalValue
            or type(self.assessment) is not ProposalAssessment
            or type(self.scope) is not ProposalScope
            or type(self.evidence_references) is not tuple
            or not self.evidence_references
            or self.evidence_references != tuple(sorted(set(self.evidence_references)))
            or any(
                _EVIDENCE_REFERENCE.fullmatch(value) is None
                for value in self.evidence_references
            )
            or type(self.correlations) is not tuple
            or not self.correlations
            or self.correlations != tuple(sorted(set(self.correlations)))
            or any(_CORRELATION.fullmatch(value) is None for value in self.correlations)
            or (self.date_event is None) != (self.date_precision is None)
            or (
                self.date_event is not None
                and (
                    type(self.date_event) is not DateEvent
                    or type(self.date_precision) is not DatePrecision
                )
            )
        ):
            raise ProposalValueError("proposal alternative is invalid")
        if self.alternative_id != _alternative_id(
            self.value,
            self.assessment,
            self.evidence_references,
            self.correlations,
            self.scope,
            self.date_event,
            self.date_precision,
        ):
            raise ProposalValueError("proposal alternative identity is inconsistent")

    @classmethod
    def create(
        cls,
        value: ProposalValue,
        assessment: ProposalAssessment,
        evidence_references: tuple[str, ...],
        correlations: tuple[str, ...],
        scope: ProposalScope,
        date_event: DateEvent | None = None,
        date_precision: DatePrecision | None = None,
    ) -> Self:
        references = tuple(sorted(set(evidence_references)))
        grouped = tuple(sorted(set(correlations)))
        return cls(
            _alternative_id(
                value,
                assessment,
                references,
                grouped,
                scope,
                date_event,
                date_precision,
            ),
            value,
            assessment,
            references,
            grouped,
            scope,
            date_event,
            date_precision,
        )

    def to_data(self) -> dict[str, object]:
        return {
            "alternative_id": self.alternative_id,
            "assessment": self.assessment.value,
            "correlations": list(self.correlations),
            "evidence_references": list(self.evidence_references),
            "scope": self.scope.value,
            "value": self.value.to_data(),
            "date_event": (None if self.date_event is None else self.date_event.value),
            "date_precision": (
                None if self.date_precision is None else self.date_precision.value
            ),
        }


@dataclass(frozen=True, slots=True)
class BibliographicSelection:
    destination: TargetDestination
    kind: BibliographicSelectionKind
    alternative_id: str | None
    target_field_fingerprint: str | None

    def __post_init__(self) -> None:
        if (
            self.destination not in _BIBLIOGRAPHIC_DESTINATIONS
            or type(self.kind) is not BibliographicSelectionKind
            or (
                self.kind is BibliographicSelectionKind.CANDIDATE
                and (
                    type(self.alternative_id) is not str
                    or _ALTERNATIVE_ID.fullmatch(self.alternative_id) is None
                    or self.target_field_fingerprint is not None
                )
            )
            or (
                self.kind is BibliographicSelectionKind.PRESERVE_TARGET
                and (
                    self.alternative_id is not None
                    or type(self.target_field_fingerprint) is not str
                    or _DIGEST.fullmatch(self.target_field_fingerprint) is None
                )
            )
        ):
            raise ProposalValueError("bibliographic selection is invalid")

    @classmethod
    def candidate(
        cls,
        destination: TargetDestination,
        alternative_id: str,
    ) -> Self:
        return cls(
            destination,
            BibliographicSelectionKind.CANDIDATE,
            alternative_id,
            None,
        )

    @classmethod
    def preserve(
        cls,
        target: TargetField,
    ) -> Self:
        return cls(
            target.destination,
            BibliographicSelectionKind.PRESERVE_TARGET,
            None,
            _target_field_fingerprint(target),
        )

    def to_data(self) -> dict[str, object]:
        return {
            "alternative_id": self.alternative_id,
            "destination": self.destination.value,
            "kind": self.kind.value,
            "target_field_fingerprint": self.target_field_fingerprint,
        }


@dataclass(frozen=True, slots=True)
class BibliographicCombination:
    combination_id: str
    selections: tuple[BibliographicSelection, ...]
    source_representations: tuple[str, ...]

    def __post_init__(self) -> None:
        if (
            _COMBINATION_ID.fullmatch(self.combination_id) is None
            or type(self.selections) is not tuple
            or tuple(value.destination for value in self.selections)
            != _BIBLIOGRAPHIC_DESTINATIONS
            or any(
                type(value) is not BibliographicSelection for value in self.selections
            )
            or type(self.source_representations) is not tuple
            or not self.source_representations
            or self.source_representations
            != tuple(sorted(set(self.source_representations)))
            or any(
                _REPRESENTATION_ID.fullmatch(value) is None
                for value in self.source_representations
            )
        ):
            raise ProposalValueError("bibliographic combination is invalid")
        if self.combination_id != _bibliographic_combination_id(
            self.selections,
            self.source_representations,
        ):
            raise ProposalValueError(
                "bibliographic combination identity is inconsistent"
            )

    @classmethod
    def create(
        cls,
        selections: tuple[BibliographicSelection, ...],
        source_representations: tuple[str, ...],
    ) -> Self:
        sources = tuple(sorted(set(source_representations)))
        return cls(
            _bibliographic_combination_id(selections, sources),
            selections,
            sources,
        )

    @property
    def member_key(self) -> tuple[tuple[str, str, str | None, str | None], ...]:
        return tuple(
            (
                value.destination.value,
                value.kind.value,
                value.alternative_id,
                value.target_field_fingerprint,
            )
            for value in self.selections
        )

    def to_data(self) -> dict[str, object]:
        return {
            "combination_id": self.combination_id,
            "selections": [value.to_data() for value in self.selections],
            "source_representations": list(self.source_representations),
        }


@dataclass(frozen=True, slots=True)
class ProposalResult:
    destination: TargetDestination
    outcome: ProposalOutcome
    alternatives: tuple[ProposalAlternative, ...]
    selected_alternative_id: str | None
    reasons: tuple[str, ...]
    dependencies: tuple[TargetDestination, ...] = ()

    def __post_init__(self) -> None:
        order = {value: index for index, value in enumerate(TargetDestination)}
        if (
            type(self.destination) is not TargetDestination
            or type(self.outcome) is not ProposalOutcome
            or type(self.alternatives) is not tuple
            or len(self.alternatives) > 256
            or any(
                type(value) is not ProposalAlternative for value in self.alternatives
            )
            or self.alternatives
            != tuple(sorted(self.alternatives, key=lambda value: value.alternative_id))
            or len({value.alternative_id for value in self.alternatives})
            != len(self.alternatives)
            or type(self.reasons) is not tuple
            or not self.reasons
            or self.reasons != tuple(sorted(set(self.reasons)))
            or any(_REASON.fullmatch(value) is None for value in self.reasons)
            or type(self.dependencies) is not tuple
            or self.destination in self.dependencies
            or self.dependencies
            != tuple(sorted(set(self.dependencies), key=order.__getitem__))
        ):
            raise ProposalValueError("proposal result is invalid")
        if any(
            (alternative.value.kind, alternative.scope)
            not in _DESTINATION_VALUE_SCOPES[self.destination]
            for alternative in self.alternatives
        ):
            raise ProposalValueError(
                "proposal alternative is incompatible with destination"
            )
        if self.destination is not TargetDestination.DESCRIPTION and any(
            type(alternative.value.value) is str and "\n" in alternative.value.value
            for alternative in self.alternatives
        ):
            # Only a description holds line breaks (#2637).
            raise ProposalValueError(
                "proposal alternative is incompatible with destination"
            )
        if self.destination is TargetDestination.LANGUAGE and len(
            {
                (
                    _observation_key(self.destination, value.value),
                    value.scope,
                    value.date_event,
                    value.date_precision,
                )
                for value in self.alternatives
            }
        ) != len(self.alternatives):
            raise ProposalValueError(
                "language alternatives are not equivalence-class grouped"
            )
        expected_dates = _DESTINATION_DATE_SEMANTICS[self.destination]
        if any(
            (alternative.date_event, alternative.date_precision) not in expected_dates
            for alternative in self.alternatives
        ):
            raise ProposalValueError(
                "proposal alternative date is incompatible with destination"
            )
        for alternative in self.alternatives:
            if alternative.date_event is None:
                continue
            if (alternative.scope, alternative.date_event) not in {
                (ProposalScope.WORK, DateEvent.WORK_FIRST_PUBLICATION),
                (ProposalScope.EDITION, DateEvent.MANIFESTATION_PUBLICATION),
            }:
                raise ProposalValueError(
                    "proposal alternative date scope is incompatible"
                )
            if (
                alternative.value.kind is not ProposalValueKind.TEXT
                or type(alternative.value.value) is not str
            ):
                raise ProposalValueError(
                    "proposal alternative date is incompatible with destination"
                )
            try:
                normalized, precision = normalize_date_value(alternative.value.value)
            except ValueError as error:
                raise ProposalValueError(
                    "proposal alternative date is incompatible with destination"
                ) from error
            if (
                normalized != alternative.value.value
                or precision is not alternative.date_precision
            ):
                raise ProposalValueError(
                    "proposal alternative date is incompatible with destination"
                )
        if self.reasons not in _OUTCOME_REASON_SETS[self.outcome]:
            raise ProposalValueError("proposal reasons are incompatible with outcome")
        selected = {value.alternative_id for value in self.alternatives}
        if self.outcome is ProposalOutcome.PROPOSE_CHANGE:
            selected_alternative = next(
                (
                    value
                    for value in self.alternatives
                    if value.alternative_id == self.selected_alternative_id
                ),
                None,
            )
            if (
                (
                    len(self.alternatives) != 1
                    and not (
                        (
                            self.destination is TargetDestination.ISBN
                            and self.reasons
                            in {
                                (VERIFIED_MANIFESTATION_ISBN_REASON,),
                                (RECORDING_ASSOCIATED_ISBN_REASON,),
                            }
                        )
                        or (
                            self.destination is TargetDestination.TITLE
                            and self.reasons == (EVIDENCE_LED_TITLE_REASON,)
                        )
                    )
                )
                or self.selected_alternative_id is None
                or self.selected_alternative_id not in selected
                or selected_alternative is None
                or selected_alternative.assessment
                is ProposalAssessment.PRESERVES_TARGET
                or (
                    self.destination is TargetDestination.LANGUAGE
                    and (
                        selected_alternative.assessment
                        is ProposalAssessment.REPLACES_TARGET
                    )
                    != (self.reasons in _LANGUAGE_REPLACEMENT_REASONS)
                )
                or (
                    self.reasons in _LANGUAGE_REPLACEMENT_REASONS
                    and (
                        self.destination is not TargetDestination.LANGUAGE
                        or len(self.alternatives) != 1
                    )
                )
            ):
                raise ProposalValueError("proposal selection is inconsistent")
        elif self.outcome is ProposalOutcome.ACCEPTABLE_CHOICE:
            if (
                self.destination
                not in {
                    TargetDestination.LANGUAGE,
                    TargetDestination.PUBLISHER,
                }
                or len(self.alternatives) < 2
                or self.selected_alternative_id is not None
                or any(
                    value.assessment is ProposalAssessment.PRESERVES_TARGET
                    for value in self.alternatives
                )
                or (
                    self.destination is TargetDestination.LANGUAGE
                    and any(
                        value.assessment is ProposalAssessment.REPLACES_TARGET
                        for value in self.alternatives
                    )
                )
                or not _field_policy_accepts_all(self.destination, self.alternatives)
            ):
                raise ProposalValueError("proposal selection is inconsistent")
        elif self.outcome is ProposalOutcome.UNRESOLVED_CHOICE:
            if (
                not self.alternatives
                or self.selected_alternative_id is not None
                or (
                    self.reasons == ("field_policy_conflict",)
                    and (
                        self.destination
                        not in {
                            TargetDestination.LANGUAGE,
                            TargetDestination.PUBLISHER,
                        }
                        or not _field_policy_conflicts(
                            self.destination, self.alternatives
                        )
                    )
                )
            ):
                raise ProposalValueError("proposal selection is inconsistent")
        elif self.outcome is ProposalOutcome.KEEP:
            if (
                not self.alternatives
                or not any(
                    value.assessment is ProposalAssessment.PRESERVES_TARGET
                    for value in self.alternatives
                )
                or self.selected_alternative_id is not None
                or (
                    self.destination is TargetDestination.LANGUAGE
                    and self.reasons != ("field_policy_preservation",)
                )
                or (
                    self.reasons == ("field_policy_preservation",)
                    and (
                        self.destination
                        not in {
                            TargetDestination.LANGUAGE,
                            TargetDestination.PUBLISHER,
                        }
                        or not _field_policy_accepts_all(
                            self.destination, self.alternatives
                        )
                        or (
                            self.destination is TargetDestination.LANGUAGE
                            and any(
                                value.assessment
                                is not ProposalAssessment.PRESERVES_TARGET
                                for value in self.alternatives
                            )
                        )
                    )
                )
                or (
                    self.reasons != ("field_policy_preservation",)
                    and (
                        len(self.alternatives) != 1
                        or self.alternatives[0].assessment
                        is not ProposalAssessment.PRESERVES_TARGET
                    )
                )
            ):
                raise ProposalValueError("proposal selection is inconsistent")
        elif self.alternatives or self.selected_alternative_id is not None:
            raise ProposalValueError("proposal selection is inconsistent")

    def to_data(self) -> dict[str, object]:
        return {
            "alternatives": [value.to_data() for value in self.alternatives],
            "dependencies": [value.value for value in self.dependencies],
            "destination": self.destination.value,
            "outcome": self.outcome.value,
            "reasons": list(self.reasons),
            "selected_alternative_id": self.selected_alternative_id,
        }


@dataclass(frozen=True, slots=True)
class ProposalSet:
    proposal_set_id: str
    report_id: str
    target_fingerprint: str
    results: tuple[ProposalResult, ...]
    resolved_policy_id: str
    bibliographic_combinations: tuple[BibliographicCombination, ...] = ()
    media_kind: str = "ebook"
    schema_version: str = PROPOSAL_SCHEMA
    policy_version: str = POLICY_VERSION
    # The ledger's derived epoch the set was evaluated at (ADR-0108). The
    # document names it only above 0, so ids made before it existed hold.
    derived_epoch: int = 0
    # The result an ignored subtitle or series would have had on Ask me, kept
    # only for the title decision (#2722, #2729). Owner surfaces read
    # `results`, where the field is `policy_ignored` and offers nothing.
    policy_withheld: tuple[ProposalResult, ...] = ()
    # The empty fields taken from the owner's wider Book matching level, named
    # only when there are some (ADR-0096, #2899).
    level_fills: LevelFills | None = None
    # What the library's genre list reads the report's genre names as, named
    # only where that differs from the shipped list, so a set and the level
    # offers derived from it are never shared by two readings (#1347).
    genre_reading: str | None = None
    # The set's canonical text, when `create` has just written it to name it.
    written: InitVar[str | None] = None

    def __post_init__(self, written: str | None) -> None:
        if (
            _PROPOSAL_SET_ID.fullmatch(self.proposal_set_id) is None
            or type(self.derived_epoch) is not int
            or self.derived_epoch < 0
            or _REPORT_ID.fullmatch(self.report_id) is None
            or _DIGEST.fullmatch(self.target_fingerprint) is None
            or self.media_kind not in MEDIA_KINDS
            or self.schema_version != PROPOSAL_SCHEMA
            or self.policy_version != POLICY_VERSION
            or type(self.resolved_policy_id) is not str
            or re.fullmatch(r"resolved_policy_[0-9a-f]{64}", self.resolved_policy_id)
            is None
            or type(self.results) is not tuple
            or tuple(value.destination for value in self.results)
            != tuple(TargetDestination)
            or (
                self.level_fills is not None
                and type(self.level_fills) is not LevelFills
            )
            or (
                self.genre_reading is not None
                and (
                    type(self.genre_reading) is not str
                    or _DIGEST.fullmatch(self.genre_reading) is None
                )
            )
            or type(self.bibliographic_combinations) is not tuple
            or len(self.bibliographic_combinations) > MAX_BIBLIOGRAPHIC_COMBINATIONS
            or any(
                type(value) is not BibliographicCombination
                for value in self.bibliographic_combinations
            )
            or self.bibliographic_combinations
            != tuple(
                sorted(
                    self.bibliographic_combinations,
                    key=lambda value: value.combination_id,
                )
            )
            or len({value.member_key for value in self.bibliographic_combinations})
            != len(self.bibliographic_combinations)
        ):
            raise ProposalValueError("proposal set is invalid")
        stored = {value.destination: value for value in self.results}
        if (
            type(self.policy_withheld) is not tuple
            or any(type(value) is not ProposalResult for value in self.policy_withheld)
            or tuple(value.destination for value in self.policy_withheld)
            != tuple(
                value
                for value in _WITHHELD_DESTINATIONS
                if value in {entry.destination for entry in self.policy_withheld}
            )
            or len(self.policy_withheld)
            != len({value.destination for value in self.policy_withheld})
            or any(
                not _policy_ignored(stored[value.destination]) or _policy_ignored(value)
                for value in self.policy_withheld
            )
        ):
            raise ProposalValueError("proposal set is invalid")
        publication_event = (
            DateEvent.WORK_FIRST_PUBLICATION
            if self.media_kind == "audiobook"
            else DateEvent.MANIFESTATION_PUBLICATION
        )
        if any(
            alternative.date_event is not publication_event
            for result in self.results
            if result.destination is TargetDestination.PUBLISHED_DATE
            for alternative in result.alternatives
        ):
            raise ProposalValueError(
                "proposal publication event is incompatible with media kind"
            )
        alternatives = {
            result.destination: {
                alternative.alternative_id for alternative in result.alternatives
            }
            for result in self.decision_results
        }
        if any(
            selection.kind is BibliographicSelectionKind.CANDIDATE
            and selection.alternative_id not in alternatives[selection.destination]
            for combination in self.bibliographic_combinations
            for selection in combination.selections
        ):
            raise ProposalValueError("bibliographic combination candidate is invalid")
        results = {value.destination: value for value in self.decision_results}
        generic_subtitle_preservation = (
            results[TargetDestination.SUBTITLE].outcome is ProposalOutcome.INELIGIBLE
            and results[TargetDestination.SUBTITLE].reasons
            == ("generic_provider_subtitle",)
            and results[TargetDestination.TITLE].outcome is ProposalOutcome.KEEP
            and any(
                value.assessment is ProposalAssessment.PRESERVES_TARGET
                for value in results[TargetDestination.TITLE].alternatives
            )
        )
        if any(
            not any(
                selection.kind is BibliographicSelectionKind.CANDIDATE
                for selection in combination.selections
            )
            and not generic_subtitle_preservation
            for combination in self.bibliographic_combinations
        ):
            raise ProposalValueError("bibliographic combination is invalid")
        document = (self.to_json() if written is None else written).encode("utf-8")
        if self.proposal_set_id != _proposal_set_id(document):
            raise ProposalValueError("proposal set identity is inconsistent")
        if len(document) > MAX_PROPOSAL_BYTES:
            raise ProposalValueError("proposal set exceeds its byte limit")

    @classmethod
    def create(
        cls,
        *,
        report_id: str,
        target_fingerprint: str,
        results: tuple[ProposalResult, ...],
        resolved_policy_id: str,
        bibliographic_combinations: tuple[BibliographicCombination, ...] = (),
        media_kind: str = "ebook",
        derived_epoch: int = 0,
        policy_withheld: tuple[ProposalResult, ...] = (),
        level_fills: LevelFills | None = None,
        genre_reading: str | None = None,
    ) -> Self:
        if type(derived_epoch) is not int or derived_epoch < 0:
            raise ProposalValueError("proposal set is invalid")
        combinations = tuple(
            sorted(
                bibliographic_combinations,
                key=lambda value: value.combination_id,
            )
        )
        written = canonical_json(
            _proposal_data(
                report_id,
                target_fingerprint,
                results,
                resolved_policy_id,
                combinations,
                media_kind,
                derived_epoch,
                policy_withheld,
                level_fills,
                genre_reading,
            )
        )
        return cls(
            _proposal_set_id(written.encode("utf-8")),
            report_id,
            target_fingerprint,
            results,
            resolved_policy_id,
            combinations,
            media_kind,
            derived_epoch=derived_epoch,
            policy_withheld=policy_withheld,
            level_fills=level_fills,
            genre_reading=genre_reading,
            written=written,
        )

    @property
    def decision_results(self) -> tuple[ProposalResult, ...]:
        """The results the title decision reads: an ignored subtitle or series
        as it would be on Ask me (#2722). Never offered to the owner."""
        withheld = {value.destination: value for value in self.policy_withheld}
        return tuple(withheld.get(value.destination, value) for value in self.results)

    def results_set_id(self) -> str:
        """The id a set of these results alone would have."""
        if (
            not self.bibliographic_combinations
            and not self.policy_withheld
            and self.level_fills is None
            and self.genre_reading is None
        ):
            # It is these results alone, and its id was checked against them.
            return self.proposal_set_id
        return proposal_set_content_address(
            _proposal_data(
                self.report_id,
                self.target_fingerprint,
                self.results,
                self.resolved_policy_id,
                (),
                self.media_kind,
                self.derived_epoch,
            )
        )

    def relationship_data(self) -> dict[str, object]:
        """The set's versioned relationships, as its document holds them."""
        return _relationship_data(self.bibliographic_combinations)

    def to_data(self) -> dict[str, object]:
        return _proposal_data(
            self.report_id,
            self.target_fingerprint,
            self.results,
            self.resolved_policy_id,
            self.bibliographic_combinations,
            self.media_kind,
            self.derived_epoch,
            self.policy_withheld,
            self.level_fills,
            self.genre_reading,
        )

    def to_json(self) -> str:
        return canonical_json(self.to_data())

    @classmethod
    def from_json(cls, serialized: str) -> ProposalSet:
        try:
            size = len(serialized.encode("utf-8"))
        except (AttributeError, UnicodeError) as error:
            raise ProposalValueError("proposal document is invalid") from error
        if type(serialized) is not str or not serialized or size > MAX_PROPOSAL_BYTES:
            raise ProposalValueError("proposal document is invalid")
        try:
            raw = json.loads(
                serialized,
                object_pairs_hook=_unique_object,
                parse_constant=_reject_number,
            )
            value = _proposal_from_data(raw)
        except ProposalValueError:
            raise
        except (
            KeyError,
            TypeError,
            ValueError,
            UnicodeError,
            RecursionError,
            json.JSONDecodeError,
        ) as error:
            raise ProposalValueError("proposal document is invalid") from error
        # A set is named by the digest of its canonical text.
        if value.proposal_set_id != _proposal_set_id(serialized.encode("utf-8")):
            raise ProposalValueError("proposal document is not canonical")
        return value


@dataclass(frozen=True, slots=True)
class LevelFills:
    """The empty fields a live set takes from a wider Book matching level.

    The owner chose the level, so an empty description, genre list or series
    that only the level's admissions fill is decided from them (ADR-0096,
    #2899; ADR-0097, #1748). Every
    other result of the set is the ``identifier`` one.
    """

    level: WorkIdentityLevel
    destinations: tuple[TargetDestination, ...]

    def __post_init__(self) -> None:
        if (
            type(self.level) is not WorkIdentityLevel
            or self.level is WorkIdentityLevel.IDENTIFIER
            or type(self.destinations) is not tuple
            or not self.destinations
            or self.destinations
            != tuple(
                value for value in LEVEL_FILL_DESTINATIONS if value in self.destinations
            )
        ):
            raise ProposalValueError("proposal level fills are invalid")

    @classmethod
    def from_data(cls, raw: object) -> Self:
        stored = _object(raw, {"destinations", "work_identity_level"})
        try:
            return cls(
                WorkIdentityLevel(stored["work_identity_level"]),
                tuple(
                    TargetDestination(value) for value in _list(stored["destinations"])
                ),
            )
        except ValueError as error:
            raise ProposalValueError("proposal level fills are invalid") from error

    def to_data(self) -> dict[str, object]:
        return {
            "destinations": [value.value for value in self.destinations],
            "work_identity_level": self.level.value,
        }


@dataclass(frozen=True, slots=True)
class _Observed:
    value: ProposalValue
    references: tuple[str, ...]
    correlation: str
    scope: ProposalScope
    representation: str
    date_event: DateEvent | None = None
    date_precision: DatePrecision | None = None
    corroborated_untyped_creator: bool = False


def ignored_policy_targets(
    destinations: Mapping[str, str] | None,
) -> frozenset[TargetDestination]:
    """The targets a policy's destinations leave alone, whatever is proposed."""
    if destinations is None:
        return frozenset()
    if (
        type(destinations) is not dict
        or set(destinations) != set(OPTION_CATALOGUE)
        or any(
            type(value) is not str
            or value not in {"ask", "ignore", "automatic", "unsupported"}
            for value in destinations.values()
        )
    ):
        raise ProposalValueError("proposal policy destinations are invalid")
    return frozenset(
        destination
        for destination in TargetDestination
        if (
            owners := tuple(
                field
                for field, values in _POLICY_DESTINATIONS.items()
                if destination in values
            )
        )
        and all(destinations[field] == "ignore" for field in owners)
    )


# An ignored subtitle or series is cut down only after the title combinations
# are formed, so the title is decided as with that field on Ask me (#2722).
_WITHHELD_DESTINATIONS: Final = (TargetDestination.SUBTITLE, TargetDestination.SERIES)
# The only fields a live set may take from a wider Book matching level, and only
# while they are empty (ADR-0096, #2899). A series only when the evidence agrees
# on it (ADR-0097, #1748).
LEVEL_FILL_DESTINATIONS: Final = (
    TargetDestination.DESCRIPTION,
    TargetDestination.GENRES,
    TargetDestination.SERIES,
)


def _policy_ignored(result: ProposalResult) -> bool:
    return result.outcome is ProposalOutcome.INELIGIBLE and result.reasons == (
        "policy_ignored",
    )


def _apply_policy_destination(
    result: ProposalResult, ignored: frozenset[TargetDestination]
) -> ProposalResult:
    if result.destination not in ignored:
        return result
    return ProposalResult(
        result.destination,
        ProposalOutcome.INELIGIBLE,
        (),
        None,
        ("policy_ignored",),
        result.dependencies,
    )


def _stored_as(stored: object, value: str) -> bool:
    """Whether the library holds exactly this text, letter case included."""
    return type(stored) is str and one_text_form(stored) == one_text_form(value)


def canonical_target_fields(
    fields: tuple[TargetField, ...],
) -> dict[TargetDestination, TargetField]:
    """Project the one canonical publication current without changing its source.

    ``publishedYear`` remains a retained compatibility field in the report, but
    the review contract has one publication fact. Consumers use this view for
    current-value comparison while report fingerprints still bind the exact
    provider snapshot.
    """
    targets = {value.destination: value for value in fields}
    date_target = targets[TargetDestination.PUBLISHED_DATE]
    year_target = targets[TargetDestination.PUBLISHED_YEAR]
    if (
        date_target.state is not TargetFieldState.VALUE
        and year_target.state is TargetFieldState.VALUE
        and type(year_target.value) is str
    ):
        targets[TargetDestination.PUBLISHED_DATE] = TargetField(
            TargetDestination.PUBLISHED_DATE,
            TargetFieldState.VALUE,
            year_target.value,
        )
    return targets


class AudiobookReviewScope(StrEnum):
    """Recomputed admission, never an independent persisted authority flag."""

    WORK = "work"
    RECORDING = "recording"


def _supported_work_source(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
    level: LevelEvidence | None = None,
) -> bool:
    # A level admission is the level's exact work source (#1355, S10).
    if level is not None and level.admits(provider, candidate):
        return True
    context = report_work_identity_context(report)
    return (
        context is not None
        and provider_candidate_exact_work_identity_admission(
            candidate, *context, audiobook=True
        ).admitted
        and provider_candidate_represents_target_work(report, provider, candidate)
    )


def admitted_source_records(report: MetadataReport) -> tuple[CarriedRecord, ...]:
    """The record each lookup source matched in this report, to carry (#1353).

    A source carries the one record that is its exact work source here
    (`_supported_work_source`): a Hardcover book (an edition stands for its
    book), an Open Library edition or an Inventaire work. A source that
    matched more than one record, or none, carries nothing, unless one of
    them is the record this report carried, which it carries again. The
    caller reads the current report of the same file and leaves every carry
    out while the owner's link stands (ADR-0111).
    """
    carried: list[CarriedRecord] = []
    for provider in report.providers:
        authority = provider.authority
        if authority is None or authority not in RECORD_LOOKUP_SOURCES:
            continue
        matched = {
            carried_record_identity(authority, candidate) or candidate.identity
            for candidate in provider.candidates
            if _supported_work_source(report, provider, candidate)
        }
        kept = matched & {
            record.identity
            for record in report.carried_records
            if record.provider == provider.provider
        }
        if len(kept) == 1:
            matched = kept
        if len(matched) != 1:
            continue
        try:
            carried.append(CarriedRecord(provider.provider, authority, matched.pop()))
        except ReportValueError:
            # A record no key reads (an Open Library work without an
            # edition) cannot be looked up, so it is not carried.
            continue
    return tuple(sorted(carried, key=lambda value: value.provider))


def audiobook_review_scope(report: MetadataReport) -> AudiobookReviewScope | None:
    """Distinguish useful book evidence from admitted recording identity.

    Book evidence is whatever the work route offers (`_work_route_offers`):
    a title that only restates the current value gives the owner nothing to
    decide (#1253).
    """
    if report.audio is None:
        return None
    if admitted_audiobook_identity(report):
        return AudiobookReviewScope.RECORDING
    if _work_route_offers(report, canonical_target_fields(report.target.fields)):
        return AudiobookReviewScope.WORK
    return None


def _work_route_offers(
    report: MetadataReport,
    targets: dict[TargetDestination, TargetField],
    level: LevelEvidence | None = None,
) -> frozenset[TargetDestination]:
    """The fields witnessed book evidence answers while the recording is unresolved.

    Every value comes from an exact work source (`_supported_work_source`),
    so a target with no title or no authors has no work route at all:
    - a description, genre list or series the work states (#1253);
    - a title that cleans up the current one (#1253);
    - the work's first publication date (#1642);
    - narrators, for an empty field only, from Hardcover audio editions
      Audible cannot confirm (#1642, `unconfirmed_audio_editions`);
    - a cover under the work-route cover rule (`_work_cover_sources`).
    The subtitle stays out, because a recording's subtitle is edition
    evidence. The caller has established that no recording is admitted.
    """
    offers = {
        destination
        for destination in (
            TargetDestination.DESCRIPTION,
            TargetDestination.GENRES,
            TargetDestination.SERIES,
        )
        if _observations(report, destination, level)
    }
    if any(
        _work_title_cleanup(targets[TargetDestination.TITLE], observed.value)
        for observed in _observations(report, TargetDestination.TITLE, level)
    ):
        offers.add(TargetDestination.TITLE)
    if _date_observations(report):
        offers.add(TargetDestination.PUBLISHED_DATE)
    if _target_explicitly_empty(targets[TargetDestination.NARRATORS]) and (
        _observations(report, TargetDestination.NARRATORS)
    ):
        offers.add(TargetDestination.NARRATORS)
    if _work_cover_sources(report, targets[TargetDestination.COVER]):
        offers.add(TargetDestination.COVER)
    return frozenset(offers)


def _target_explicitly_empty(target: TargetField) -> bool:
    """Whether a field is known to hold nothing, never merely unreadable.

    A malformed, unloaded or oversized field is not empty: the work route
    offers no value into a field it cannot read.
    """
    return target.state in {
        TargetFieldState.MISSING,
        TargetFieldState.NULL,
        TargetFieldState.EMPTY,
    } or (target.state is TargetFieldState.VALUE and target.value in ((), [], ""))


# A cover the work route may offer replaces only an incumbent shorter than
# this on its shorter edge, as the audiobook cover replacement rule does.
_WORK_COVER_INCUMBENT_EDGE = 300


def _work_cover_sources(
    report: MetadataReport, target: TargetField
) -> tuple[CoverSource, ...]:
    """Provider covers the work route offers for an unresolved recording (#1642).

    The current cover must be empty, or a retrieved local cover known to be
    under 300 px on its shorter edge. A candidate must be portrait or square,
    no more than twice as tall as it is wide, and bound to a candidate that
    is an exact work source for this item.
    """
    if report.audio is None or admitted_audiobook_identity(report):
        return ()
    if target.state is TargetFieldState.VALUE:
        incumbents = tuple(
            source.artifact
            for source in report.cover_sources
            if source.kind is CoverSourceKind.ABS
            and source.state is CoverSourceState.RETRIEVED
            and source.artifact is not None
        )
        if len(incumbents) != 1 or (
            min(incumbents[0].width, incumbents[0].height) >= _WORK_COVER_INCUMBENT_EDGE
        ):
            return ()
    elif target.state not in {
        TargetFieldState.MISSING,
        TargetFieldState.NULL,
        TargetFieldState.EMPTY,
    }:
        return ()

    return tuple(
        source
        for source in report.cover_sources
        if source.kind is not CoverSourceKind.ABS
        and source.state is CoverSourceState.RETRIEVED
        and source.artifact is not None
        and source.artifact.width <= source.artifact.height <= 2 * source.artifact.width
        and _cover_bound_to_work_source(report, source)
    )


def _cover_bound_to_work_source(report: MetadataReport, source: CoverSource) -> bool:
    """Whether a provider cover belongs to a candidate that is an exact work source.

    A listed edition names an edition no candidate is, so it binds by its book
    alone, as cover identity binds it (#1778); every other edition cover must
    name its candidate.
    """
    provenance = source.provenance
    return provenance is not None and any(
        _supported_work_source(report, provider, candidate)
        for provider in report.providers
        if provider.provider == provenance.provider
        for candidate in provider.candidates
        if candidate.work_identity == provenance.work_identity
        and (
            provenance.edition_identity is None
            or provenance.designation is CoverDesignation.LISTED_EDITION
            or candidate.identity == provenance.edition_identity
        )
    )


def work_route_cover_sources(report: MetadataReport) -> tuple[CoverSource, ...]:
    """The provider covers the work route offers, beside the current cover (#1642).

    Empty unless the report is an audiobook with no admitted recording whose
    current cover the work-route cover rule allows replacing. Every cover
    surface for such an audiobook (gallery, consideration, owner decision)
    keeps to the library's own cover plus this set.
    """
    if type(report) is not MetadataReport:
        raise ProposalValueError("proposal report is invalid")
    return _work_cover_sources(
        report,
        canonical_target_fields(report.target.fields)[TargetDestination.COVER],
    )


def work_route_cover_offered(report: MetadataReport) -> bool:
    """Whether an audiobook with no admitted recording is offered a cover.

    The one test every cover gate asks for such an audiobook: its work route
    offers a cover as an owner choice, never automatically, and never opens
    description advice (#1642).
    """
    return bool(work_route_cover_sources(report))


# An umlaut may also be dropped by spelling it out ("Raeuber" for "Räuber"):
# read with the "e" after it, both have the same letters (#2790).
_UMLAUTS_WITH_E: Final = str.maketrans({letter: f"{letter}e" for letter in "äöüÄÖÜ"})


def _umlauts_with_e(text: str) -> str:
    return unicodedata.normalize("NFC", text).translate(_UMLAUTS_WITH_E)


def _mark_clusters(text: str) -> list[tuple[str, list[str]]]:
    """Each NFD base character with the combining marks that follow it.

    Blank space reads as single spaces, so it never hides a dropped mark (#2670),
    and a spelling mark is not there at all, so it never splits a word.
    """
    clusters: list[tuple[str, list[str]]] = []
    unmarked = " ".join(without_spelling_marks(text).split())
    for character in unicodedata.normalize("NFD", unmarked):
        if not unicodedata.category(character).startswith("M"):
            lower = character.lower()
            plain = PLAIN_LETTERS.get(lower)
            if plain is not None:
                # The letter is its own mark, so "Chlopi" drops one that
                # "Chłopi" carries, and "Weiss" one "Weiß" carries (#2555).
                clusters.append((plain[0], [lower]))
                clusters.extend((letter, []) for letter in plain[1:])
                continue
            clusters.append((lower if len(lower) == 1 else character, []))
        elif clusters:
            clusters[-1][1].append(character)
        else:
            clusters.append(("", [character]))
    return clusters


def _aligned_letters(current: list[str], candidate: list[str]) -> dict[int, int]:
    blocks = difflib.SequenceMatcher(
        None, current, candidate, autojunk=False
    ).get_matching_blocks()
    return {
        block.a + offset: block.b + offset
        for block in blocks
        for offset in range(block.size)
    }


def _keeps_every_mark(current: str, candidate: str) -> bool:
    """Whether every mark the current title carries stays on the same letter.

    Letters are paired by aligning the mark-folded titles, as the work
    admission compares them; a letter the alignment drops, or pairs
    differently when read from either end, loses its marks.
    """
    return _clusters_keep_marks(_mark_clusters(current), _mark_clusters(candidate))


def _clusters_keep_marks(
    ours: list[tuple[str, list[str]]], theirs: list[tuple[str, list[str]]]
) -> bool:
    ours_bases = [base for base, _ in ours]
    theirs_bases = [base for base, _ in theirs]
    forward = _aligned_letters(ours_bases, theirs_bases)
    backward = _aligned_letters(ours_bases[::-1], theirs_bases[::-1])
    for index, (_, marks) in enumerate(ours):
        if not marks:
            continue
        paired = forward.get(index)
        reverse = backward.get(len(ours) - 1 - index)
        if paired is None or reverse is None or paired != len(theirs) - 1 - reverse:
            return False
        kept = list(theirs[paired][1])
        for mark in marks:
            if mark not in kept:
                return False
            kept.remove(mark)
    return True


def _folded_bases(text: str) -> list[str]:
    return [base for base, _ in _mark_clusters(text)]


def mark_stripped_member(current: str, candidate: str) -> bool:
    """Whether a candidate spells the current member with fewer of its marks.

    The two must read the same with every mark folded away, while the current
    member carries a mark the candidate drops or moves. A candidate that only
    adds marks is not mark-stripped (#1283). One that spells out an umlaut
    drops it (#2790).
    """

    def dropped(held: str, offered: str) -> bool:
        return _folded_bases(held) == _folded_bases(offered) and not (
            _keeps_every_mark(held, offered)
        )

    return dropped(current, candidate) or dropped(
        _umlauts_with_e(current), _umlauts_with_e(candidate)
    )


def _letter_clusters(text: str) -> list[tuple[str, list[str]]]:
    return [cluster for cluster in _mark_clusters(text) if cluster[0].isalnum()]


def mark_stripped_letters(current: str, candidate: str) -> bool:
    """Whether a candidate drops a mark from the current value's letters, read
    with punctuation and spacing set aside, so a changed apostrophe or dash
    cannot hide it: "L’Etranger" for "L'Étranger" (#2555). An umlaut spelled
    out is dropped too: "Mueller" for "Müller" (#2790)."""

    def dropped(held: str, offered: str) -> bool:
        ours, theirs = _letter_clusters(held), _letter_clusters(offered)
        return [base for base, _ in ours] == [base for base, _ in theirs] and not (
            _clusters_keep_marks(ours, theirs)
        )

    return dropped(current, candidate) or dropped(
        _umlauts_with_e(current), _umlauts_with_e(candidate)
    )


def same_name_letters(name: str, other: str) -> bool:
    """Whether two forms of a name have the same letters, whatever their marks,
    width, punctuation, spacing or order: "Toemas de la Fuente" and
    "Fuente, Tömas de la" (#2820)."""

    def letters(text: str) -> list[str]:
        return sorted(base for base, _ in _letter_clusters(standard_width(text)))

    return letters(name) == letters(other) or letters(_umlauts_with_e(name)) == letters(
        _umlauts_with_e(other)
    )


def _word_letters(text: str) -> tuple[list[tuple[str, list[str]]], set[int], set[int]]:
    """A text's letter and digit clusters, with the indexes that begin and
    end a word."""
    letters: list[tuple[str, list[str]]] = []
    starts: set[int] = set()
    ends: set[int] = set()
    in_word = False
    for cluster in _mark_clusters(text):
        if cluster[0].isalnum():
            if not in_word:
                starts.add(len(letters))
            letters.append(cluster)
            in_word = True
        else:
            if in_word:
                ends.add(len(letters) - 1)
            in_word = False
    if in_word:
        ends.add(len(letters) - 1)
    return letters, starts, ends


def _letter_runs(current: str, candidate: str) -> list[list[tuple[str, list[str]]]]:
    """The whole words of the current title that read as the candidate's
    letters, so a label, number or article beside them is set aside."""
    ours, starts, ends = _word_letters(current)
    bases = [base for base, _ in _letter_clusters(candidate)]
    size = len(bases)
    if not size:
        return []
    return [
        ours[start : start + size]
        for start in sorted(starts)
        if start + size - 1 in ends
        and [base for base, _ in ours[start : start + size]] == bases
    ]


def _words(text: str) -> list[list[tuple[str, list[str]]]]:
    letters, starts, ends = _word_letters(text)
    return [
        letters[start : end + 1]
        for start, end in zip(sorted(starts), sorted(ends), strict=True)
    ]


def _word_loses_marks(current: str, candidate: str) -> bool:
    """Whether a word of the current title that carries a mark appears in the
    candidate only without it, so words the candidate adds around it cannot
    hide the loss: "Die Rauber: Ein Schauspiel" for "Die Räuber". A word of
    one letter counts only between the words it stands beside, so "Voyage a
    Paris: Roman" drops the mark of "Voyage à Paris" (#2809) while a
    translation's "A" is not read as the French "à": "A Journey to Paris"."""
    ours, theirs = _words(current), _words(candidate)
    for index, word in enumerate(ours):
        if not any(marks for _, marks in word):
            continue
        start, end = (
            (index, index + 1) if len(word) > 1 else (max(index - 1, 0), index + 2)
        )
        phrase = [[base for base, _ in part] for part in ours[start:end]]
        if len(word) < 2 and len(phrase) < 2:
            continue
        same = [
            theirs[at + index - start]
            for at in range(len(theirs) - len(phrase) + 1)
            if [[base for base, _ in part] for part in theirs[at : at + len(phrase)]]
            == phrase
        ]
        if same and not any(_clusters_keep_marks(word, other) for other in same):
            return True
    return False


def mark_stripped_title(current: str, candidate: str) -> bool:
    """Whether a candidate title drops a mark from the current title's words,
    also when the current title carries a label, number or article beside
    them, or the candidate adds words to them: "Die Rauber" for "Die Räuber
    (epub)" or "01 - Die Räuber", "Die Rauber (Roman)" for "Die Räuber"
    (#2555). "Die Raeuber" and "Ｄｉｅ Ｒａｕｂｅｒ" drop it as well (#2790)."""
    current, candidate = standard_width(current), standard_width(candidate)

    def dropped(held: str, offered: str) -> bool:
        theirs = _letter_clusters(offered)
        runs = _letter_runs(held, offered)
        return (
            bool(runs) and not any(_clusters_keep_marks(run, theirs) for run in runs)
        ) or _word_loses_marks(held, offered)

    return dropped(current, candidate) or dropped(
        _umlauts_with_e(current), _umlauts_with_e(candidate)
    )


_BRACKETED: Final = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")


def _letter_scripts(text: str) -> frozenset[str]:
    """The scripts a text's letters are written in, by their Unicode names;
    Han, Hiragana and Katakana read as one, since Japanese mixes them."""
    scripts: set[str] = set()
    # NFKC first, so mathematical and other compatibility letters read as
    # the letters they stand for.
    for character in unicodedata.normalize("NFKC", text):
        if not character.isalpha():
            continue
        words = unicodedata.name(character, "").split()
        if words[:1] in (["FULLWIDTH"], ["HALFWIDTH"]):
            words = words[1:]
        if not words:
            continue
        script = words[0]
        scripts.add("CJK" if script in {"HIRAGANA", "KATAKANA"} else script)
    return frozenset(scripts)


def script_changed_title(current: str, candidate: str) -> bool:
    """Whether a candidate title is written in none of the current title's
    scripts: "Chaika" for "Чайка" or "Чайка (epub)", "The Seagull" for "Чайка"
    (#2555). A title with no letters, such as "1984", changes no script."""
    theirs = _letter_scripts(candidate)
    # A bracketed label such as "(epub)" does not lend the title its script,
    # though a candidate that is the label's own words keeps the title's text.
    ours = _letter_scripts(_BRACKETED.sub(" ", current)) or _letter_scripts(current)
    return (
        bool(ours)
        and bool(theirs)
        and ours.isdisjoint(theirs)
        and not _letter_runs(current, candidate)
    )


def _incumbent_spellings(
    current: tuple[str, ...], candidate: tuple[str, ...]
) -> tuple[str, ...]:
    """Keep each current member's spelling where the candidate strips its marks.

    Each candidate member pairs with the first unpaired current member that
    reads the same with marks folded away, so a current member pairs at most
    once and never with a different member; a mark-stripped pair keeps the
    current spelling, and every other member keeps the candidate's (#1283).
    """
    unpaired = list(current)
    members: list[str] = []
    for member in candidate:
        match = next(
            (
                incumbent
                for incumbent in unpaired
                if _folded_bases(incumbent) == _folded_bases(member)
                or _folded_bases(_umlauts_with_e(incumbent))
                == _folded_bases(_umlauts_with_e(member))
            ),
            None,
        )
        if match is not None:
            unpaired.remove(match)
        members.append(
            match
            if match is not None and mark_stripped_member(match, member)
            else member
        )
    return tuple(members)


def _work_title_cleanup(target: TargetField, value: ProposalValue) -> bool:
    """Whether a witnessed work title cleans up the current title (#1253).

    A cleanup fills an absent title, or differs from the current one without
    removing or moving any combining mark the current title carries and by
    more than quote form or another spelling of its script (#2790). Anything
    else preserves the current title on the work route.
    """
    if target.state is not TargetFieldState.VALUE:
        return True
    current, candidate = target.value, value.value
    if (
        type(current) is not str
        or type(candidate) is not str
        or _matches(TargetDestination.TITLE, current, value)
        or with_library_spelling(TargetDestination.TITLE, current, candidate) == current
    ):
        return False
    if not _keeps_every_mark(current, candidate):
        return False
    return not values_match(
        TargetDestination.TITLE,
        current.translate(STRAIGHT_QUOTES),
        candidate.translate(STRAIGHT_QUOTES),
    )


def _genre_reading(
    report: MetadataReport, genre_list: GenreList | None, held: bool | None
) -> str | None:
    """The digest of what `genre_list` reads each genre name the report's
    sources send as, and of the order it gives those genres in, or None where
    the shipped list reads them all alike and in the same order.

    With `held`, set where Automatic decides genres from the names the work
    holds (#1347 S8), it reads those names too: apart from the sent ones, and
    telling a name it does not know from one it leaves out, since Tidy and add
    keeps the first and drops the second. A list other than the shipped one
    with `held` unstated is refused: it is never read as False.
    """
    starter = starter_genre_list()
    if genre_list is None or genre_list is starter:
        return None
    if type(held) is not bool:
        raise ProposalValueError("proposal held genre reading is unstated")
    held_names = (
        sorted(
            {
                value
                for field in report.target.fields
                if field.destination is TargetDestination.GENRES
                and field.state is TargetFieldState.VALUE
                and isinstance(field.value, tuple)
                for value in field.value
                if type(value) is str
            }
        )
        if held
        else []
    )
    held_read = [
        (name, None if read is None else list(read))
        for name in held_names
        for read in (genre_list.read(name),)
    ]
    names = {
        claim.value
        for provider in report.providers
        for candidate in (
            *provider.candidates,
            *provider.identity_refused_candidates,
        )
        for claim in candidate.claims
        if (
            claim.kind is ClaimKind.GENRE
            or (claim.kind is ClaimKind.TAG and provider.authority == "audnexus")
        )
        and type(claim.value) is str
    } | {
        claim.canonical
        for claim in report.local_claims
        if claim.kind is ClaimKind.GENRE and type(claim.canonical) is str
    }
    read = [(name, list(genre_list.read(name) or ())) for name in sorted(names)]
    # A genre removed and added again moves to the end: each name reads as
    # before, and an offer that joins several names does not.
    order = list(genre_list.genres_of(names))
    if (
        order == list(starter.genres_of(names))
        and all(genres == list(starter.read(name) or ()) for name, genres in read)
        and all(
            genres == (None if (was := starter.read(name)) is None else list(was))
            for name, genres in held_read
        )
    ):
        return None
    return hashlib.sha256(
        canonical_json(
            {"order": order, "read": read} | ({"held": held_read} if held_read else {})
        ).encode("utf-8")
    ).hexdigest()


def evaluate_report(
    report: MetadataReport,
    resolved_policy_id: str | None = None,
    policy_destinations: Mapping[str, str] | None = None,
    *,
    work_identity_level: WorkIdentityLevel = WorkIdentityLevel.IDENTIFIER,
    derived_epoch: int = 0,
    genre_list: GenreList | None = None,
    level_fills: LevelFills | None = None,
    reads_held_genres: bool | None = None,
    keeps_disputed_titles: bool = True,
) -> ProposalSet:
    """Evaluate one exact report without I/O, configuration, or provider calls.

    ``derived_epoch`` is the ledger's epoch the set is addressed over
    (ADR-0108); every caller in ``src`` names it. ``genre_list`` is the
    library's list the genres are read through, the shipped one when None;
    every caller in ``src`` but the title-only cover check names it (#1347).
    ``reads_held_genres`` says whether the resolved policy has Automatic
    decide genres from the names the work holds; a list other than the
    shipped one needs it stated, except under the built-in policy, whose own
    resolution says (#1347 S8).

    At ``identifier`` this is the live derivation, whatever level is
    configured. A wider ``work_identity_level`` derives the level set (#1355,
    S10): the level's admissions count as representing the work for S7's
    destinations only, and nothing else differs. ``level_fills`` replays a live
    set that takes empty fields from that level (#2899).

    ``keeps_disputed_titles`` off leaves out the two rules of #2999, and the
    written-form rules on an audiobook (#2992), for the cover check: they
    settle the title, not whose covers the sources hold.
    """
    if level_fills is not None:
        if work_identity_level is not WorkIdentityLevel.IDENTIFIER:
            raise ProposalValueError("proposal level fills are invalid")
        live, level_set = (
            evaluate_report(
                report,
                resolved_policy_id,
                policy_destinations,
                work_identity_level=value,
                derived_epoch=derived_epoch,
                genre_list=genre_list,
                reads_held_genres=reads_held_genres,
                keeps_disputed_titles=keeps_disputed_titles,
            )
            for value in (work_identity_level, level_fills.level)
        )
        return with_level_fills(live, level_set, level_fills)
    if type(report) is not MetadataReport:
        raise ProposalValueError("proposal report is invalid")
    level = level_evidence(report, work_identity_level)
    withheld = ignored_policy_targets(policy_destinations) & frozenset(
        _WITHHELD_DESTINATIONS
    )
    ignored = ignored_policy_targets(policy_destinations) - withheld
    targets = canonical_target_fields(report.target.fields)
    results: dict[TargetDestination, ProposalResult] = {}
    observed_by_destination: dict[TargetDestination, tuple[_Observed, ...]] = {}
    title_associations: dict[str, str] = {}
    title_before: ProposalResult | None = None
    others = other_book_references(report)
    work_only = report.audio is not None and not admitted_audiobook_identity(report)
    for destination in TargetDestination:
        if destination in {
            TargetDestination.PUBLISHED_YEAR,
            TargetDestination.PUBLISHED_DATE,
            TargetDestination.COVER,
        }:
            continue
        if destination is TargetDestination.GENRES:
            results[destination] = _apply_policy_destination(
                _genre_result(
                    report,
                    targets,
                    level,
                    work_only,
                    starter_genre_list() if genre_list is None else genre_list,
                    others,
                ),
                ignored,
            )
            continue
        observations = _observations(report, destination, level)
        if work_only and destination is TargetDestination.TITLE:
            # Book evidence offers only a cleanup; any other title it states
            # is no alternative to the current one (#1253).
            observations = tuple(
                value
                for value in observations
                if _work_title_cleanup(targets[destination], value.value)
                or _matches(destination, targets[destination].value, value.value)
            )
        if destination in _BIBLIOGRAPHIC_DESTINATIONS:
            observed_by_destination[destination] = observations
        result = _evaluate(
            destination,
            targets[destination],
            observations,
            report,
            _dependencies(destination),
            level,
        )
        if destination is TargetDestination.SERIES:
            result = _resolve_series_subset(
                result, targets[destination], observations, report
            )
        if destination is TargetDestination.ISBN:
            result = _isbn_result(report, targets[destination], observations, result)
        if destination is TargetDestination.SUBTITLE:
            result = _subtitle_result(
                report, targets[destination], observations, result
            )
        if destination is TargetDestination.TITLE:
            offered = result
            result, title_associations, title_before = _title_result(
                report, targets, result, observations, keeps_disputed_titles
            )
            decided = _never_against_the_link(report, targets, result, offered)
            if decided is not result:
                result, title_associations, title_before = decided, {}, None
        offered = result
        if destination in {TargetDestination.AUTHORS, TargetDestination.NARRATORS} and (
            (
                result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
                and result.reasons == ("competing_evidence",)
            )
            or result.outcome is ProposalOutcome.KEEP
        ):
            result = _provider_consensus_contributor_display_election(
                report, targets, destination, result
            )
            result = _written_form_contributor_election(
                report, targets, destination, result
            )
        if destination is TargetDestination.AUTHORS:
            result = _never_against_the_link(report, targets, result, offered)
        if destination is TargetDestination.NARRATORS and result.outcome in {
            ProposalOutcome.PROPOSE_CHANGE,
            ProposalOutcome.ACCEPTABLE_CHOICE,
        }:
            result = _narrator_corroboration_guard(report, result)
        # Values that never name this item still decide the outcome above, so
        # leaving them out can only narrow it; they are just not offered (#1497).
        # A title is left alone here: the bibliographic combinations below
        # are worked out from it as decided, and its unoffered values are
        # withheld only after them (#1497).
        unoffered = (
            frozenset()
            if destination is TargetDestination.TITLE
            else _unoffered_references(report, destination, level)
        )
        if unoffered:
            result = _withhold_unoffered(result, unoffered, targets[destination])
        result = _never_from_another_book(report, result, others)
        results[destination] = _apply_policy_destination(result, ignored)
    publication = _publication_results(report, targets)
    results.update(
        (
            destination,
            _apply_policy_destination(
                _never_from_another_book(report, result, others), ignored
            ),
        )
        for destination, result in publication.items()
    )
    results[TargetDestination.COVER] = _apply_policy_destination(
        _cover_result(report, targets[TargetDestination.COVER]), ignored
    )
    # A title the evidence keeps lets a same-name series stand beside it, even
    # where the work route masks that title below (#1253); an ignored title
    # leaves the current one in place, so it counts as kept.
    title_kept = (
        results[TargetDestination.TITLE].outcome is ProposalOutcome.KEEP
        or TargetDestination.TITLE in ignored
    )
    if work_only:
        # Book evidence answers only the fields the work route offers
        # (#1253, #1642); every other field stays masked. Description and
        # genres stay open on every work route, so a current value with no
        # evidence keeps its owner controls (#1253).
        offers = _work_route_offers(report, targets, level) | {
            TargetDestination.DESCRIPTION,
            TargetDestination.GENRES,
        }
        cleanup = TargetDestination.TITLE in offers
        series = TargetDestination.SERIES in offers
        for destination in TargetDestination:
            if destination not in offers:
                results[destination] = ProposalResult(
                    destination,
                    ProposalOutcome.INELIGIBLE,
                    (),
                    None,
                    ("no_supported_evidence",),
                    _dependencies(destination),
                )
        if cleanup or series:
            observed_by_destination = {
                destination: observed_by_destination[destination]
                for destination in (TargetDestination.TITLE, TargetDestination.SERIES)
            }
        else:
            observed_by_destination = {}
            title_associations = {}
        results[TargetDestination.DESCRIPTION] = _bound_immaterial_work_alternatives(
            results[TargetDestination.DESCRIPTION],
            targets[TargetDestination.DESCRIPTION],
        )
    combinations, unresolved = _bibliographic_combinations(
        targets,
        results,
        observed_by_destination,
        title_associations,
        title_kept,
    )
    if (
        title_kept
        and TargetDestination.TITLE in unresolved
        and any(
            value.assessment is ProposalAssessment.PRESERVES_TARGET
            for value in results[TargetDestination.SERIES].alternatives
        )
        and all(
            value.assessment is ProposalAssessment.PRESERVES_TARGET
            for value in results[TargetDestination.SUBTITLE].alternatives
        )
        and not _bibliographic_combinations(
            *_before_series_held(targets, results),
            observed_by_destination,
            title_associations,
            title_kept,
        )[1]
    ):
        # Filling the series never unsettles a title that is kept (#3088). One
        # field without a safe combination leaves all three to the owner, so
        # the series keeps its own result too. A subtitle on offer still asks.
        unresolved = ()
    if title_before is not None and TargetDestination.TITLE in unresolved:
        # A written-form title no safe combination can carry is not decided:
        # the title goes back to what the elections before it left, with every
        # option, and the combinations are worked out from that (#2250).
        results[TargetDestination.TITLE] = _apply_policy_destination(
            title_before, ignored
        )
        combinations, unresolved = _bibliographic_combinations(
            targets,
            results,
            observed_by_destination,
            {},
            results[TargetDestination.TITLE].outcome is ProposalOutcome.KEEP
            or TargetDestination.TITLE in ignored,
        )
    for destination in unresolved:
        result = results[destination]
        if result.alternatives and result.reasons != (EVIDENCE_LED_TITLE_REASON,):
            results[destination] = _bibliographic_unresolved(result)
    combinations = _withhold_unoffered_title(
        report, targets, results, combinations, level
    )
    results[TargetDestination.DESCRIPTION] = _populated_value_meets_floor(
        results[TargetDestination.DESCRIPTION], targets[TargetDestination.DESCRIPTION]
    )
    # Only now is an ignored subtitle or series cut down: the title above was
    # decided as with it on Ask me, and that result is kept for the decision
    # alone (#2722, #2729).
    policy_withheld = tuple(
        results[destination]
        for destination in _WITHHELD_DESTINATIONS
        if destination in withheld and not _policy_ignored(results[destination])
    )
    for destination in withheld:
        results[destination] = _apply_policy_destination(results[destination], withheld)
    ordered = tuple(results[value] for value in TargetDestination)
    if resolved_policy_id is None:
        # The production default is a real resolved built-in profile for this
        # exact report library.  Higher layers pass an explicit resolved id.
        from mechanical_librarian.domain.metadata_policy import (
            MetadataPolicyProfile,
            resolve_policy,
        )
        from mechanical_librarian.domain.metadata_policy import (
            reads_held_genres as reads_held,
        )

        builtin = resolve_policy(MetadataPolicyProfile.builtin(), report.target.library)
        resolved_policy_id = builtin.resolved_id
        reads_held_genres = reads_held(builtin)
    return ProposalSet.create(
        report_id=report.report_id,
        target_fingerprint=report.target.fingerprint,
        results=ordered,
        resolved_policy_id=resolved_policy_id,
        bibliographic_combinations=combinations,
        media_kind=(
            "audiobook" if report.file.format in AUDIO_FILE_FORMATS else "ebook"
        ),
        derived_epoch=derived_epoch,
        policy_withheld=policy_withheld,
        genre_reading=_genre_reading(report, genre_list, reads_held_genres),
    )


def other_book_references(report: MetadataReport) -> frozenset[str]:
    """The claims of every record that names another book than the linked one."""
    if report.owner_link is None or not report.owner_link.stands:
        return frozenset()
    return frozenset(
        claim.reference
        for provider in report.providers
        for candidate in provider.candidates
        if names_another_book_than_the_link(report, provider, candidate)
        for claim in candidate.claims
    )


def _never_from_another_book(
    report: MetadataReport, result: ProposalResult, others: frozenset[str]
) -> ProposalResult:
    """Leave a value to the owner when only records of another book than the
    linked one support it (#2936).

    An ASIN the file states too is no more this book's: the file is what named
    the other book.
    """
    selected = next(
        (
            alternative
            for alternative in result.alternatives
            if alternative.alternative_id == result.selected_alternative_id
        ),
        None,
    )
    if (
        not others
        or result.outcome is not ProposalOutcome.PROPOSE_CHANGE
        or selected is None
    ):
        return result
    return _asks(result) if only_another_book(report, selected, others) else result


def only_another_book(
    report: MetadataReport, alternative: ProposalAlternative, others: frozenset[str]
) -> bool:
    """Whether every record a value cites names another book than the linked one."""
    file_claims = {
        claim.reference for claim in report.local_claims if claim.kind is ClaimKind.ASIN
    }
    cited = set(alternative.evidence_references) - file_claims
    return bool(cited) and cited <= others


def _asks(result: ProposalResult) -> ProposalResult:
    return ProposalResult(
        result.destination,
        ProposalOutcome.UNRESOLVED_CHOICE,
        result.alternatives,
        None,
        ("competing_evidence",),
        result.dependencies,
    )


def _never_against_the_link(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    result: ProposalResult,
    offered: ProposalResult,
) -> ProposalResult:
    """Ask for a title or authors decided against the book the owner linked.

    `offered` is the result before the elections, which still holds every
    choice. Authors the linked record names without a role are offered and
    never decided (ADR-0104, #2936).
    """
    if (
        report.owner_link is None
        or not report.owner_link.stands
        or result.outcome not in {ProposalOutcome.KEEP, ProposalOutcome.PROPOSE_CHANGE}
    ):
        return result
    selected = next(
        (
            alternative
            for alternative in result.alternatives
            if alternative.alternative_id == result.selected_alternative_id
        ),
        None,
    )
    decided = (
        targets[result.destination].value if selected is None else selected.value.value
    )
    if result.destination is TargetDestination.TITLE:
        asks = type(decided) is str and _linked_title_dissents(
            report, decided, _book_series_names(report, targets)
        )
    else:
        asks = (
            type(decided) is tuple
            and any(
                not people_written_alike(authors, cast("tuple[str, ...]", decided))
                for authors in _linked_work_authors(report)
            )
        ) or (
            selected is not None
            and _untyped_linked_creators(report).issuperset(
                selected.evidence_references
            )
        )
    if not asks:
        return result
    return _asks(offered if offered.alternatives else result)


def _genre_result(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    level: LevelEvidence | None,
    work_only: bool,
    genre_list: GenreList,
    others: frozenset[str],
) -> ProposalResult:
    """One genres result, read through `genre_list`.

    Lists of another book than the linked one never join its own (#2936).
    """
    destination = TargetDestination.GENRES
    target = targets[destination]
    observations = _list_observations(report, destination, level, genre_list, others)
    result = _evaluate(
        destination, target, observations, report, _dependencies(destination), level
    )
    unoffered = _unoffered_references(report, destination, level)
    if unoffered:
        result = _withhold_unoffered(result, unoffered, target)
    if work_only:
        result = _bound_immaterial_work_alternatives(result, target)
    result = _never_from_another_book(report, result, others)
    return _populated_value_meets_floor(result, target)


def _title_result(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    result: ProposalResult,
    observations: tuple[_Observed, ...],
    keeps_disputed: bool,
) -> tuple[ProposalResult, dict[str, str], ProposalResult | None]:
    """The title elections in order, each only on what the last left open.

    The ISBN-led election, provider consensus and decoration equivalence run
    as before; the written-form rules (#2250) only on what they leave
    unresolved. Returns the result, its title associations, and the result
    before the written-form rules when they changed it.
    """
    result = _evidence_led_title_election(report, result, keeps_disputed=keeps_disputed)
    if result.outcome is ProposalOutcome.UNRESOLVED_CHOICE and result.reasons == (
        "competing_evidence",
    ):
        result = _provider_consensus_title_election(report, targets, result)
    if result.outcome is ProposalOutcome.UNRESOLVED_CHOICE and result.reasons == (
        "competing_evidence",
    ):
        result, associations = _decoration_equivalence_election(
            report, targets, result, observations
        )
        if associations:
            return result, associations, None
    elected, associations = _written_form_title_election(
        report, targets, result, observations, keeps_disputed
    )
    if elected.outcome is ProposalOutcome.UNRESOLVED_CHOICE and keeps_disputed:
        elected, associations = _added_text_title_election(
            report, targets, elected, observations
        )
    if _written_form_drops_volume(report, targets, elected):
        elected, associations = result, {}
    if keeps_disputed and elected.outcome is not ProposalOutcome.PROPOSE_CHANGE:
        elected, associations = _replaced_file_title_election(
            report, targets, result, elected, observations
        ) or (elected, associations)
    return elected, associations, None if elected is result else result


def _written_form_drops_volume(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    elected: ProposalResult,
) -> bool:
    """Whether a written-form election would take the volume number off the
    current title and keep only the series' name: that stays the owner's
    choice however many sources agree (#2768)."""
    current = targets[TargetDestination.TITLE].value
    selected = next(
        (
            alternative.value.value
            for alternative in elected.alternatives
            if alternative.alternative_id == elected.selected_alternative_id
        ),
        None,
    )
    return (
        elected.outcome is ProposalOutcome.PROPOSE_CHANGE
        and type(current) is str
        and type(selected) is str
        and leaves_only_the_series(current, selected, _stated_series_names(report))
    )


def with_level_fills(
    live: ProposalSet, level_set: ProposalSet, fills: LevelFills
) -> ProposalSet:
    """The live set with its filled fields' results from the level's set."""
    return ProposalSet.create(
        report_id=live.report_id,
        target_fingerprint=live.target_fingerprint,
        results=tuple(
            wider if value.destination in fills.destinations else value
            for value, wider in zip(live.results, level_set.results, strict=True)
        ),
        resolved_policy_id=live.resolved_policy_id,
        bibliographic_combinations=live.bibliographic_combinations,
        media_kind=live.media_kind,
        derived_epoch=live.derived_epoch,
        policy_withheld=live.policy_withheld,
        level_fills=fills,
        genre_reading=live.genre_reading,
    )


def keeps_combinations(live: ProposalSet, results: tuple[ProposalResult, ...]) -> bool:
    """Whether these results still hold every value the live combinations name.

    Taking a series from the level must not undo the title combinations the
    ``identifier`` set formed (#1748).
    """
    held = {
        value.destination: {
            alternative.alternative_id for alternative in value.alternatives
        }
        for value in results
    }
    return all(
        selection.alternative_id is None
        or selection.destination not in held
        or selection.alternative_id in held[selection.destination]
        for combination in live.bibliographic_combinations
        for selection in combination.selections
    )


def level_fill_evidence(
    report: MetadataReport, proposal: ProposalSet, destination: TargetDestination
) -> LevelEvidence | None:
    """The level evidence behind one result of a live set, if it has any."""
    fills = proposal.level_fills
    if fills is None or destination not in fills.destinations:
        return None
    return level_evidence(report, fills.level)


def _isbn_result(
    report: MetadataReport,
    target: TargetField,
    observations: tuple[_Observed, ...],
    result: ProposalResult,
) -> ProposalResult:
    """Refine an ISBN outcome by identifier rejection and manifestation proof."""
    destination = TargetDestination.ISBN
    if (
        not observations
        and result.outcome is ProposalOutcome.INELIGIBLE
        and result.reasons == ("no_supported_evidence",)
        and (reason := _isbn_rejection_reason(report.identifier_evidence)) is not None
    ):
        result = ProposalResult(
            destination,
            (
                ProposalOutcome.DEFER
                if reason == "identifier_applicability_unresolved"
                else ProposalOutcome.INELIGIBLE
            ),
            (),
            None,
            (reason,),
            _dependencies(destination),
        )
    if (
        report.audio is not None
        or target.state
        in {
            TargetFieldState.MISSING,
            TargetFieldState.NULL,
            TargetFieldState.EMPTY,
        }
        or malformed_identifier(target)
    ) and result.alternatives:
        result = _verified_manifestation_isbn_election(report, result)
    return result


def _subtitle_result(
    report: MetadataReport,
    target: TargetField,
    observations: tuple[_Observed, ...],
    result: ProposalResult,
) -> ProposalResult:
    """Refine a subtitle outcome by provider genericity and segment corroboration."""
    destination = TargetDestination.SUBTITLE
    if (
        not observations
        and result.outcome is ProposalOutcome.INELIGIBLE
        and result.reasons == ("no_supported_evidence",)
        and _has_generic_provider_subtitle(report)
    ):
        result = ProposalResult(
            destination,
            ProposalOutcome.INELIGIBLE,
            (),
            None,
            ("generic_provider_subtitle",),
            _dependencies(destination),
        )
    if (
        result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
        and result.reasons == ("competing_evidence",)
        and (
            report.audio is not None
            or target.state
            in {
                TargetFieldState.MISSING,
                TargetFieldState.NULL,
                TargetFieldState.EMPTY,
            }
        )
        and (elected := _segment_corroborated_subtitle(report, result.alternatives))
        != (None, None)
    ):
        attested, elected_reason = elected
        result = (
            ProposalResult(
                destination,
                ProposalOutcome.PROPOSE_CHANGE,
                (attested,),
                attested.alternative_id,
                (cast(str, elected_reason),),
                _dependencies(destination),
            )
            if attested is not None
            # A withheld corroboration states its own guard on the same
            # seam the uncorroborated diagnostic uses.
            else _unresolved(result, cast(str, elected_reason))
        )
    elif (
        (
            result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
            and result.reasons == ("competing_evidence",)
            or result.outcome is ProposalOutcome.INELIGIBLE
            and result.reasons == ("no_supported_evidence",)
        )
        and (
            report.audio is not None
            or target.state
            in {
                TargetFieldState.MISSING,
                TargetFieldState.NULL,
                TargetFieldState.EMPTY,
            }
        )
        and _has_uncorroborated_subtitle_segment(report, result.alternatives)
    ):
        result = ProposalResult(
            destination,
            result.outcome,
            result.alternatives,
            None,
            tuple(sorted({*result.reasons, SUBTITLE_SEGMENT_UNCORROBORATED_REASON})),
            result.dependencies,
        )
    return result


def _populated_value_meets_floor(
    result: ProposalResult, target: TargetField
) -> ProposalResult:
    """Mark a populated subjective value that passes the floor (#1310).

    A description passes when it is plain text with no markup, visible cut-off
    or placeholder; a genre list when it is not format-only. One alternative or
    several competing ones make no difference: a fill-only option never
    replaces a populated value either way. Below the floor
    every alternative stays material, as ADR-0069 reads it. The field stays the
    owner's to choose; the attention facts decide, from the policy option,
    whether it is queued.
    """
    if (
        result.outcome is not ProposalOutcome.UNRESOLVED_CHOICE
        or result.reasons
        not in {("competing_evidence",), ("populated_subjective_field",)}
        or target.state is not TargetFieldState.VALUE
    ):
        return result
    current = target.value
    if result.destination is TargetDestination.DESCRIPTION:
        if not plain_audiobook_synopsis(current) or recognized_synopsis_placeholder(
            current
        ):
            return result
    elif audiobook_format_only_genres(current):
        return result
    return ProposalResult(
        result.destination,
        result.outcome,
        result.alternatives,
        result.selected_alternative_id,
        (*result.reasons, POPULATED_VALUE_MEETS_FLOOR_REASON),
        result.dependencies,
    )


def _bound_immaterial_work_alternatives(
    result: ProposalResult, target: TargetField
) -> ProposalResult:
    """Mark a work-route choice whose every alternative only trims or extends.

    The field stays the owner's to choose; the reason only keeps it from
    counting as a field that needs attention (#1253).
    """
    immaterial = (
        description_alternative_immaterial
        if result.destination is TargetDestination.DESCRIPTION
        else genre_alternative_immaterial
    )
    if (
        result.outcome is not ProposalOutcome.UNRESOLVED_CHOICE
        or result.reasons
        not in {("competing_evidence",), ("populated_subjective_field",)}
        or target.state is not TargetFieldState.VALUE
        or not all(
            immaterial(target.value, alternative.value.value)
            for alternative in result.alternatives
            if alternative.assessment is not ProposalAssessment.PRESERVES_TARGET
        )
    ):
        return result
    return ProposalResult(
        result.destination,
        result.outcome,
        result.alternatives,
        result.selected_alternative_id,
        (*result.reasons, WORK_ALTERNATIVE_IMMATERIAL_REASON),
        result.dependencies,
    )


def _unoffered_references(
    report: MetadataReport,
    destination: TargetDestination,
    level: LevelEvidence | None = None,
) -> frozenset[str]:
    """Return claims whose values are never offered for this destination (#1497).

    An Open Library title or description that contradicts the work's
    established language, and a Hardcover author list that is the book's own
    author names with at least one of them only with its words rotated.
    """
    if destination in {TargetDestination.TITLE, TargetDestination.DESCRIPTION}:
        languages = established_work_languages(report)
        if not languages:
            return frozenset()
        kind = (
            ClaimKind.TITLE
            if destination is TargetDestination.TITLE
            else ClaimKind.DESCRIPTION
        )
        return frozenset(
            claim.reference
            for provider in report.providers
            for candidate in _level_candidates(provider, destination, level)
            for claim in candidate.claims
            if claim.kind is kind
            and claim.state is FieldState.VALID
            and type(claim.value) is str
            and open_library_value_exclusion(
                provider.authority, candidate, destination, claim.value, languages
            )
            is not None
        )
    if destination is not TargetDestination.AUTHORS:
        return frozenset()
    local = {
        " ".join(without_spelling_marks(claim.canonical).split()).casefold()
        for claim in report.local_claims
        if claim.kind is ClaimKind.CREATOR
        and claim.role == "author"
        and claim.state is FieldState.VALID
        and type(claim.canonical) is str
    }
    unoffered: set[str] = set()
    for provider in report.providers:
        if provider.authority != HARDCOVER_AUTHORITY:
            continue
        for candidate in _level_candidates(provider, destination, level):
            # One candidate's authors are one list: it is left out when it
            # names as many authors as the book, at least one is a rotated
            # book author name and every other is a book author name as it
            # stands, so no coauthor carries a rotated name back in and no
            # shorter list is hidden.
            authors = [
                claim
                for claim in candidate.claims
                if claim.kind is ClaimKind.CREATOR
                and claim.role == "author"
                and claim.state is FieldState.VALID
            ]
            names = [claim.value for claim in authors]
            if (
                len(names) == len(local)
                and all(type(name) is str for name in names)
                and any(_rotated_local_author(cast(str, name), local) for name in names)
                and all(
                    " ".join(without_spelling_marks(cast(str, name)).casefold().split())
                    in local
                    or _rotated_local_author(cast(str, name), local)
                    for name in names
                )
            ):
                unoffered.update(claim.reference for claim in authors)
    return frozenset(unoffered)


def _rotated_local_author(value: str, local: set[str]) -> bool:
    words = without_spelling_marks(value).casefold().split()
    return (
        len(words) <= 16
        and " ".join(words) not in local
        and any(
            " ".join((*words[index:], *words[:index])) in local
            for index in range(1, len(words))
        )
    )


def _withhold_unoffered_title(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    results: dict[TargetDestination, ProposalResult],
    combinations: tuple[BibliographicCombination, ...],
    level: LevelEvidence | None = None,
) -> tuple[BibliographicCombination, ...]:
    """Withhold unoffered titles once the combinations stand (#1497).

    The combinations were worked out from every title, so each veto a
    left-out title carries still holds. A combination that selects a
    withheld title goes, and a subtitle or series change that only such a
    combination allowed asks the owner instead. Nothing is ever admitted.
    """
    unoffered = _unoffered_references(report, TargetDestination.TITLE, level)
    if not unoffered:
        return combinations
    before = results[TargetDestination.TITLE]
    withheld = _withhold_unoffered(
        before, unoffered, targets[TargetDestination.TITLE], keep_alone=False
    )
    dropped = {value.alternative_id for value in before.alternatives} - {
        value.alternative_id for value in withheld.alternatives
    }
    results[TargetDestination.TITLE] = _keep_alone_title(withheld, unoffered)
    if not dropped:
        return combinations
    kept = tuple(
        combination
        for combination in combinations
        if not any(
            selection.kind is BibliographicSelectionKind.CANDIDATE
            and selection.alternative_id in dropped
            for selection in combination.selections
        )
    )

    def selected(
        values: tuple[BibliographicCombination, ...], destination: TargetDestination
    ) -> set[str]:
        return {
            cast(str, selection.alternative_id)
            for combination in values
            for selection in combination.selections
            if selection.destination is destination
            and selection.kind is BibliographicSelectionKind.CANDIDATE
        }

    for destination in (TargetDestination.SUBTITLE, TargetDestination.SERIES):
        result = results[destination]
        if (
            result.outcome
            in {ProposalOutcome.PROPOSE_CHANGE, ProposalOutcome.ACCEPTABLE_CHOICE}
            and result.selected_alternative_id in selected(combinations, destination)
            and result.selected_alternative_id not in selected(kept, destination)
        ):
            results[destination] = _bibliographic_unresolved(result)
    return kept


def _keep_alone_title(
    result: ProposalResult, unoffered: frozenset[str]
) -> ProposalResult:
    """Keep a title whose only choice left is its current value (#1497)."""
    if (
        not unoffered
        or result.outcome is not ProposalOutcome.UNRESOLVED_CHOICE
        or result.reasons
        not in {("competing_evidence",), ("isbn_title_material_conflict",)}
        or len(result.alternatives) != 1
        or result.alternatives[0].assessment is not ProposalAssessment.PRESERVES_TARGET
    ):
        return result
    return ProposalResult(
        result.destination,
        ProposalOutcome.KEEP,
        result.alternatives,
        None,
        ("positive_preservation_evidence",),
        result.dependencies,
    )


def _withhold_unoffered(
    result: ProposalResult,
    unoffered: frozenset[str],
    target: TargetField,
    *,
    keep_alone: bool = True,
) -> ProposalResult:
    """Leave out alternatives only unoffered claims support, never widening."""
    kept = tuple(
        value
        for value in result.alternatives
        if value.assessment is ProposalAssessment.PRESERVES_TARGET
        or not unoffered.issuperset(value.evidence_references)
    )
    if len(kept) == len(result.alternatives):
        return result
    if result.outcome not in {
        ProposalOutcome.PROPOSE_CHANGE,
        ProposalOutcome.ACCEPTABLE_CHOICE,
        ProposalOutcome.UNRESOLVED_CHOICE,
    }:
        return ProposalResult(
            result.destination,
            result.outcome,
            kept,
            None,
            result.reasons,
            result.dependencies,
        )
    if not any(
        value.assessment is not ProposalAssessment.PRESERVES_TARGET for value in kept
    ):
        # Nothing else is left to choose: the current value stays, which is
        # no write (#1497).
        if kept and not keep_alone:
            return ProposalResult(
                result.destination,
                ProposalOutcome.UNRESOLVED_CHOICE,
                kept,
                None,
                result.reasons
                if result.outcome is ProposalOutcome.UNRESOLVED_CHOICE
                else ("competing_evidence",),
                result.dependencies,
            )
        if kept:
            return ProposalResult(
                result.destination,
                ProposalOutcome.KEEP,
                kept,
                None,
                ("positive_preservation_evidence",),
                result.dependencies,
            )
        defer = target.state is TargetFieldState.VALUE
        return ProposalResult(
            result.destination,
            ProposalOutcome.DEFER if defer else ProposalOutcome.INELIGIBLE,
            (),
            None,
            (
                "no_positive_preservation_evidence"
                if defer
                else "no_supported_evidence",
            ),
            result.dependencies,
        )
    selected = result.selected_alternative_id
    if selected is not None and selected not in {
        value.alternative_id for value in kept
    }:
        return ProposalResult(
            result.destination,
            ProposalOutcome.UNRESOLVED_CHOICE,
            kept,
            None,
            ("competing_evidence",),
            result.dependencies,
        )
    return ProposalResult(
        result.destination,
        result.outcome,
        kept,
        selected,
        result.reasons,
        result.dependencies,
    )


def _observations(
    report: MetadataReport,
    destination: TargetDestination,
    level: LevelEvidence | None = None,
) -> tuple[_Observed, ...]:
    if destination is TargetDestination.EXPLICIT:
        return tuple(
            _Observed(
                ProposalValue(ProposalValueKind.BOOLEAN, claim.value == "true"),
                (claim.reference,),
                _provider_correlation(provider),
                ProposalScope.EDITION,
                _provider_representation(provider, candidate),
            )
            for provider in field_evidence_providers(report)
            for candidate in provider.candidates
            if recording_association_references(
                report.local_claims,
                field_evidence_providers(report),
                report.target,
                report.audio,
                provider.provider,
                candidate,
            )
            for claim in candidate.claims
            if claim.kind is ClaimKind.ADULT_PRODUCT
            and claim.scope is ClaimScope.EDITION
            and claim.state is FieldState.VALID
            and claim.value == "true"
        )
    if destination in {
        TargetDestination.AUTHORS,
        TargetDestination.NARRATORS,
        TargetDestination.GENRES,
        TargetDestination.TAGS,
    }:
        return _list_observations(report, destination, level)
    if destination is TargetDestination.SERIES:
        return _series_observations(report, level)
    mapping = {
        TargetDestination.TITLE: (ClaimKind.TITLE, ClaimScope.WORK),
        TargetDestination.PUBLISHER: (ClaimKind.PUBLISHER, ClaimScope.EDITION),
        TargetDestination.DESCRIPTION: (ClaimKind.DESCRIPTION, ClaimScope.WORK),
        TargetDestination.ISBN: (ClaimKind.ISBN, ClaimScope.EDITION),
        TargetDestination.ASIN: (ClaimKind.ASIN, ClaimScope.EDITION),
        TargetDestination.LANGUAGE: (ClaimKind.LANGUAGE, ClaimScope.EDITION),
    }
    kind, scope = mapping.get(destination, (ClaimKind.SUBTITLE, ClaimScope.WORK))
    kinds = (
        {ClaimKind.PUBLISHER, ClaimKind.IMPRINT}
        if destination is TargetDestination.PUBLISHER
        else {kind}
    )
    local_scope = (
        ClaimScope.WORK if destination is TargetDestination.SUBTITLE else scope
    )
    provider_scope = (
        ClaimScope.EDITION if destination is TargetDestination.SUBTITLE else scope
    )
    work_only = report.audio is not None and not admitted_audiobook_identity(report)
    values: list[_Observed] = []
    claim: LocalClaim | ProviderClaim
    for claim in report.local_claims:
        if (
            not work_only
            and claim.kind in kinds
            and claim.scope is local_scope
            and claim.state is FieldState.VALID
            and claim.canonical is not None
            and claim.basis not in ASSERTED_ASIN_BASES
            and _eligible_identifier(destination, claim.canonical, claim.applicability)
            and _eligible_identifier_reference(report, destination, claim.reference)
            and _eligible_description(destination, claim.canonical)
            and _eligible_field_value(destination, claim.canonical)
            # The book's own package carries the same generic label a
            # provider does, and it is no more a subtitle there (#1496).
            and not _generic_subtitle(report, destination, claim.canonical)
            and (
                destination is not TargetDestination.TITLE
                or _local_title_is_unambiguous(report, claim)
            )
        ):
            values.append(
                _Observed(
                    _value(destination, claim.canonical),
                    (claim.reference,),
                    _local_correlation(report),
                    _scope(claim.scope),
                    _local_representation(claim.basis),
                )
            )
    edition_asins = destination is TargetDestination.ASIN and report.audio is not None
    withheld = carried_asin_precedence(report) if edition_asins else frozenset()
    current_asin = target_current_asin(report) if edition_asins else None
    carried_asin = verified_carried_asin(report) if edition_asins else None
    level = level if destination in LEVEL_READ_DESTINATIONS else None
    for provider in field_evidence_providers(report):
        for candidate in _level_candidates(provider, destination, level):
            if work_only and not _supported_work_source(
                report, provider, candidate, level
            ):
                continue
            if (provider.provider, candidate.identity) in withheld:
                continue
            # Sibling ASINs of one recording are one edition (#1316).
            edition_asin = (
                candidate_edition_asin(provider, candidate, current_asin, carried_asin)
                if edition_asins
                else None
            )
            for claim in candidate.claims:
                if (
                    edition_asins
                    and claim.kind is ClaimKind.ASIN
                    and canonical_asin(claim.value) != edition_asin
                ):
                    continue
                if (
                    claim.kind in kinds
                    and (
                        claim.scope is provider_scope
                        or (
                            destination is TargetDestination.SUBTITLE
                            and claim.scope is ClaimScope.WORK
                            and report.audio is not None
                            and provider.authority in AUDIOBOOK_PROVIDER_AUTHORITIES
                            and provider_candidate_represents_target_recording(
                                report, provider, candidate
                            )
                        )
                    )
                    and claim.state is FieldState.VALID
                    and claim.value is not None
                    and _eligible_identifier(
                        destination, claim.value, claim.applicability
                    )
                    and _eligible_identifier_reference(
                        report, destination, claim.reference
                    )
                    and _eligible_provider_manifestation(
                        destination, claim, provider, candidate
                    )
                    and _eligible_provider_description(
                        destination, claim.value, candidate
                    )
                    and not _generic_subtitle(report, destination, claim.value)
                    and _eligible_field_value(destination, claim.value)
                    and (
                        destination is not TargetDestination.TITLE
                        or _provider_title_is_unambiguous(
                            candidate,
                            claim,
                        )
                    )
                    and (
                        destination is not TargetDestination.PUBLISHER
                        or manifestation_publication_compatible(
                            candidate,
                            report.local_claims,
                        )
                        and (
                            _accepted_provider_manifestation_anchor(
                                report,
                                provider.provider,
                                candidate,
                            )
                            or provider_candidate_represents_target_recording(
                                report, provider, candidate
                            )
                        )
                    )
                ):
                    values.append(
                        _Observed(
                            _value(destination, claim.value),
                            (claim.reference,),
                            _provider_correlation(provider),
                            _scope(claim.scope),
                            _provider_representation(provider, candidate),
                        )
                    )
    return tuple(values)


def _generic_subtitle(
    report: MetadataReport, destination: TargetDestination, value: str
) -> bool:
    return (
        destination is TargetDestination.SUBTITLE
        and next(
            field.state
            in {
                TargetFieldState.MISSING,
                TargetFieldState.NULL,
                TargetFieldState.EMPTY,
            }
            for field in report.target.fields
            if field.destination is destination
        )
        and _comparison(destination, value) in GENERIC_SUBTITLES
    )


@dataclass(frozen=True, slots=True)
class SubtitleSegmentEvidence:
    """One colon segment stripped from a WORK-scope title claim.

    A segment is never an observation of its own: it inherits the source
    correlation and the WORK scope of the claim it was stripped from and can
    only corroborate a subtitle alternative that a different source states.
    """

    reference: str
    correlation: str
    value: str
    clean_title: str
    scope: ProposalScope = ProposalScope.WORK


def subtitle_segment_evidence(
    report: MetadataReport, value: str | None = None
) -> tuple[SubtitleSegmentEvidence, ...]:
    """Return every colon segment of a WORK title claim, local or provider."""
    sought = None if value is None else title_key(value)
    segments: list[SubtitleSegmentEvidence] = []
    sources: list[tuple[str, str, str | None]] = [
        (
            claim.reference,
            _local_correlation(report),
            claim.canonical or claim.observed,
        )
        for claim in report.local_claims
        if claim.kind is ClaimKind.TITLE
        and claim.scope is ClaimScope.WORK
        and claim.state is FieldState.VALID
    ]
    sources.extend(
        (claim.reference, _provider_correlation(provider), claim.value)
        for provider in field_evidence_providers(report)
        for candidate in provider.candidates
        for claim in candidate.claims
        if claim.kind is ClaimKind.TITLE
        and claim.scope is ClaimScope.WORK
        and claim.state is FieldState.VALID
    )
    for reference, correlation, observed in sources:
        if type(observed) is not str or not observed:
            continue
        for match in work_title_election_matches(observed, ()):
            if (
                match.family is not WorkTitleTransformationFamily.SUBTITLE_SEGMENT
                or match.preserved_component is None
            ):
                continue
            component = match.preserved_component
            if sought is not None and title_key(component) != sought:
                continue
            segments.append(
                SubtitleSegmentEvidence(
                    reference, correlation, component, match.clean_title
                )
            )
    return tuple(segments)


@dataclass(frozen=True, slots=True)
class SegmentCorroboration:
    """The cross-source segments that attest a subtitle, or why they cannot."""

    segments: tuple[SubtitleSegmentEvidence, ...] = ()
    withheld_reason: str | None = None


def segment_corroboration(
    report: MetadataReport,
    value: str,
    candidate_correlations: tuple[str, ...],
) -> SegmentCorroboration:
    """Decide whether stripped title segments corroborate one subtitle value.

    Both the election and the automatic projection call this, so the two
    surfaces cannot drift. Corroboration needs a segment from a source other
    than the one stating the subtitle, no provider stating a different
    subtitle, and at least as many provider authorities on the plain forms the
    segments were stripped from as on the decorated forms carrying the segment.
    """
    segments = subtitle_segment_evidence(report, value)
    if not segments:
        return SegmentCorroboration()
    cross = tuple(
        segment
        for segment in segments
        if segment.correlation not in candidate_correlations
    )
    if not cross:
        # A segment from the candidate's own source is not corroboration.
        return SegmentCorroboration()
    sought = _comparison(TargetDestination.SUBTITLE, value)
    if any(
        _comparison(TargetDestination.SUBTITLE, claim.value) != sought
        for provider in field_evidence_providers(report)
        for candidate in provider.candidates
        for claim in candidate.claims
        if claim.kind is ClaimKind.SUBTITLE
        and claim.state is FieldState.VALID
        and claim.value is not None
    ):
        return SegmentCorroboration(
            withheld_reason=SUBTITLE_SEGMENT_PROVIDER_DISSENT_REASON
        )
    local_correlation = _local_correlation(report)
    decorated = frozenset(
        segment.correlation
        for segment in segments
        if segment.correlation != local_correlation
    )
    plain_forms = frozenset(
        _comparison(TargetDestination.TITLE, segment.clean_title)
        for segment in segments
        if segment.correlation != local_correlation
    )
    authorities = _provider_work_title_authorities(report)
    plain = frozenset(
        authority
        for form in plain_forms
        for authority in authorities.get(form, frozenset())
    )
    local = (
        1
        if any(segment.correlation == local_correlation for segment in segments)
        else 0
    )
    if not decorated or len(decorated) + local > len(plain):
        # The segment reads as integral title text: no provider carries it, or
        # the form carrying it is stated at least as widely as the form without.
        return SegmentCorroboration(
            withheld_reason=SUBTITLE_SEGMENT_DECORATED_CONSENSUS_REASON
        )
    return SegmentCorroboration(segments=cross)


def _segment_corroborated_subtitle(
    report: MetadataReport, alternatives: tuple[ProposalAlternative, ...]
) -> tuple[ProposalAlternative | None, str | None]:
    """Elect the one competing subtitle the book's own metadata attests.

    Provider catalogues disagree on how a combined title splits; the packaged
    subtitle claim records the printed form, so among competing candidates the
    one it matches exactly is the safe election. Zero or multiple attested
    values keep the choice with the owner, as does a colon segment: on this seam
    it only names the corroboration guard that closed the choice.
    """
    attested = {
        title_key(observed)
        for claim in report.local_claims
        if claim.kind is ClaimKind.SUBTITLE
        and claim.state is FieldState.VALID
        and type(observed := claim.canonical or claim.observed) is str
        and observed
    }
    attested.update(
        title_key(segment.value) for segment in subtitle_segment_evidence(report)
    )
    if not attested:
        return None, None
    matching = tuple(
        alternative
        for alternative in alternatives
        if alternative.value.kind is ProposalValueKind.TEXT
        and type(alternative.value.value) is str
        and title_key(alternative.value.value) in attested
    )
    distinct = {
        title_key(cast(str, alternative.value.value)) for alternative in matching
    }
    if len(distinct) != 1:
        return None, None
    # Elect only a provider-backed candidate: subtitle observations built from
    # the book's own packaged claims carry work scope, and the local claim is
    # the corroboration, never the elected provider value itself.
    for alternative in matching:
        if alternative.scope is not ProposalScope.EDITION:
            continue
        if not any(
            reference.startswith("provider_")
            for reference in alternative.evidence_references
        ):
            continue
        value = cast(str, alternative.value.value)
        if _explicit_subtitle_references(report, value):
            return alternative, "local_attested_subtitle"
        # A segment never elects a competing subtitle: every distinct competing
        # value is a provider subtitle claim, which the dissent guard closes.
        # Corroboration runs only to report the guard that closed it; the fill
        # itself belongs to the automatic projection.
        corroboration = segment_corroboration(report, value, alternative.correlations)
        if corroboration.withheld_reason is not None:
            return None, corroboration.withheld_reason
    return None, None


def _explicit_subtitle_references(report: MetadataReport, value: str) -> frozenset[str]:
    """Return local subtitle claims that independently attest one value."""
    sought = title_key(value)
    return frozenset(
        claim.reference
        for claim in report.local_claims
        if claim.kind is ClaimKind.SUBTITLE
        and claim.state is FieldState.VALID
        and type(observed := claim.canonical or claim.observed) is str
        and observed
        and title_key(observed) == sought
    )


def _has_uncorroborated_subtitle_segment(
    report: MetadataReport, alternatives: tuple[ProposalAlternative, ...]
) -> bool:
    """Keep a title suffix visible when no independent subtitle uses it."""
    segments = subtitle_segment_evidence(report)
    if not segments:
        return False
    return not any(
        alternative.value.kind is ProposalValueKind.TEXT
        and type(alternative.value.value) is str
        and alternative.scope is ProposalScope.EDITION
        and all(
            reference.startswith("provider_")
            for reference in alternative.evidence_references
        )
        and any(
            segment.correlation not in alternative.correlations
            for segment in subtitle_segment_evidence(report, alternative.value.value)
        )
        for alternative in alternatives
    )


def _title_variant_identities(
    claims: tuple[tuple[ClaimKind, str | None, str], ...],
) -> dict[str, frozenset[str]]:
    """Retain explicit variant identities; absent and overlapping sets do not dissent."""
    identities: dict[str, set[str]] = {}
    for kind, role, value in claims:
        if kind is ClaimKind.LANGUAGE:
            language = language_equivalence_class(value)
            if language is not None:
                base, script = language
                identities.setdefault("language", set()).add(base)
                if script is not None:
                    identities.setdefault("language_script", set()).add(
                        f"{base}-{script}"
                    )
        elif kind in {ClaimKind.CREATOR, ClaimKind.CONTRIBUTOR} and role in {
            "translator",
            "adapter",
            "abridger",
        }:
            identities.setdefault(role, set()).add(creator_comparison_key(value))
    return {role: frozenset(values) for role, values in identities.items()}


def _stated_series_names(report: MetadataReport) -> tuple[str, ...]:
    """Every series name the library, the file and the sources state."""
    target = canonical_target_fields(report.target.fields)[TargetDestination.SERIES]
    values = [value.value.value for value in _series_observations(report)]
    if target.state is TargetFieldState.VALUE:
        values.append(cast("tuple[TargetSeries, ...]", target.value))
    return tuple(
        member.name
        for value in values
        for member in cast("tuple[TargetSeries, ...]", value)
    )


def _only_the_current_title(
    report: MetadataReport, result: ProposalResult, isbn_titles: set[str]
) -> bool:
    """Whether a kept title has no other to choose, and every record the book's
    own ISBN found states it (#2999).

    Records of other books disagree with the book, but none of their titles is
    offered, so a question would hold the current title alone. It still asks
    when a record of the book's own ISBN states another title, when a record
    that agrees is of another edition or leaves out an author, and when the
    book the owner linked goes by another title.
    """
    if (
        result.outcome is not ProposalOutcome.KEEP
        or len(result.alternatives) != 1
        or result.alternatives[0].assessment is not ProposalAssessment.PRESERVES_TARGET
        or type(current := result.alternatives[0].value.value) is not str
        or not isbn_titles <= {written_title_key(current)}
    ):
        return False
    targets = canonical_target_fields(report.target.fields)
    return not (
        _agreeing_records_differ(report, _title_witnesses(report, current)[1])
        or _linked_title_dissents(report, current, _book_series_names(report, targets))
    )


def _evidence_led_title_election(
    report: MetadataReport, result: ProposalResult, *, keeps_disputed: bool = True
) -> ProposalResult:
    """Test the ISBN-linked title boundary independently of companion elections."""
    if report.file.format in AUDIO_FILE_FORMATS or not result.alternatives:
        return result
    local_author_claims = tuple(
        claim
        for claim in report.local_claims
        if claim.kind is ClaimKind.CREATOR
        and claim.role == "author"
        and claim.scope is ClaimScope.WORK
        and claim.basis == "package_metadata"
    )
    if not local_author_claims or any(
        claim.state is not FieldState.VALID or not claim.canonical
        for claim in local_author_claims
    ):
        return result
    local_authors = tuple(claim.observed for claim in local_author_claims)
    # Opening occurrences are observations, not a complete ordered author list.
    opening_authors = tuple(
        claim.observed
        for claim in report.local_claims
        if claim.kind is ClaimKind.CREATOR
        and claim.role == "author"
        and claim.scope is ClaimScope.WORK
        and claim.basis == "opening_matter"
        and claim.state is FieldState.VALID
        and claim.canonical
    )
    target_authors = next(
        (
            cast(tuple[str, ...], field.value)
            for field in report.target.fields
            if field.destination is TargetDestination.AUTHORS
            and field.state is TargetFieldState.VALUE
        ),
        None,
    )
    supported: set[str] = set()
    isbn_bound = False
    conflict = False
    # The titles of the records the book's own ISBN found.
    isbn_titles: set[str] = set()
    titles: set[str] = set()
    # Only a dropped article is the same title; two articles disagree (#1496).
    articles: set[str] = set()
    variant_claims = {
        role: {values}
        for role, values in _title_variant_identities(
            tuple(
                (c.kind, c.role, c.canonical)
                for c in report.local_claims
                if c.state is FieldState.VALID
                and type(c.canonical) is str
                and c.basis in {"package_metadata", "opening_matter"}
            )
        ).items()
    }
    for provider in field_evidence_providers(report):
        works: set[str] = set()
        for candidate in provider.candidates:
            claims = tuple(c for c in candidate.claims if c.state is FieldState.VALID)
            for role, identities in _title_variant_identities(
                tuple((c.kind, c.role, c.value) for c in claims if type(c.value) is str)
            ).items():
                variant_claims.setdefault(role, set()).add(identities)
            titles.update(
                title_article_key(c.value)
                for c in claims
                if c.kind is ClaimKind.TITLE and type(c.value) is str
            )
            articles.update(
                article
                for c in claims
                if c.kind is ClaimKind.TITLE
                and type(c.value) is str
                and (article := title_leading_article(c.value)) is not None
            )
            author_claims = tuple(
                c
                for c in candidate.claims
                if c.kind is ClaimKind.CREATOR
                and c.role == "author"
                and c.scope is ClaimScope.WORK
            )
            authors = (
                tuple(c.value for c in author_claims if type(c.value) is str)
                if all(
                    c.state is FieldState.VALID and type(c.value) is str
                    for c in author_claims
                )
                else ()
            )
            # Missing evidence does not dissent, but cannot support election.
            if authors and (
                not creator_sequence_methods(authors, local_authors)
                or any(
                    not any(
                        creator_sequence_methods((author,), (observed,))
                        for author in authors
                    )
                    for observed in opening_authors
                )
                or (
                    type(target_authors) is tuple
                    and not creator_sequence_methods(authors, target_authors)
                )
            ):
                conflict = True
            if candidate.work_identity != "unresolved":
                works.add(candidate.work_identity)
            for lane in provider.lanes:
                if (
                    lane.kind is not ProviderQueryKind.ISBN
                    or not _target_backed_lookup_contains(
                        report, provider, candidate, required_lane=lane
                    )
                ):
                    continue
                if not any(
                    c.state is FieldState.VALID
                    and c.checksum in {"valid_isbn_10", "valid_isbn_13"}
                    and c.basis in {"package_metadata", "opening_matter"}
                    and c.applicability in {"ebook", "print", "unknown"}
                    for c in _isbn_family_claims(report, lane.matched_family)
                ):
                    continue
                if not any(
                    c.kind is ClaimKind.ISBN
                    and type(c.value) is str
                    and isbn_family(c.value) == lane.matched_family
                    for c in claims
                ):
                    continue
                isbn_bound = True
                isbn_titles.update(
                    written_title_key(c.value)
                    for c in claims
                    if c.kind is ClaimKind.TITLE and type(c.value) is str
                )
                if (
                    provider.authority is None
                    or not creator_sequence_methods(authors, local_authors)
                    or candidate.work_identity == "unresolved"
                ):
                    continue
                supported.update(
                    c.reference
                    for c in claims
                    if c.kind is ClaimKind.TITLE and c.scope is ClaimScope.WORK
                )
        conflict = conflict or len(works) > 1
    if not isbn_bound or not titles:
        return result
    articles.update(
        article
        for c in report.local_claims
        if c.kind is ClaimKind.TITLE
        and c.state is FieldState.VALID
        and c.basis == "opening_matter"
        and c.canonical
        and title_article_key(c.canonical) in titles
        and (article := title_leading_article(c.canonical)) is not None
    )
    conflict = (
        conflict
        or len(titles) > 1
        or len(articles) > 1
        or any(
            first.isdisjoint(second)
            for values in variant_claims.values()
            for first in values
            for second in values
        )
    )
    title = next(iter(titles)) if len(titles) == 1 else ""
    # Content title disagreement is material; package and target strings are
    # correctable observations rather than work-identity vetoes.
    conflict = conflict or any(
        c.kind is ClaimKind.TITLE
        and c.state is FieldState.VALID
        and c.basis == "opening_matter"
        and c.canonical
        and title_article_key(c.canonical) != title
        for c in report.local_claims
    )
    if (
        conflict
        and keeps_disputed
        and _only_the_current_title(report, result, isbn_titles)
    ):
        return result
    if conflict:
        return ProposalResult(
            result.destination,
            ProposalOutcome.UNRESOLVED_CHOICE,
            result.alternatives,
            None,
            ("isbn_title_material_conflict",),
            result.dependencies,
        )
    if not supported or not title:
        return result
    selected = tuple(
        a
        for a in result.alternatives
        if type(a.value.value) is str
        and title_article_key(a.value.value) == title
        and supported.intersection(a.evidence_references)
        and a.assessment is ProposalAssessment.REPLACES_TARGET
    )
    if not selected:
        return result
    current = canonical_target_fields(report.target.fields)[TargetDestination.TITLE]
    if type(current.value) is str and leaves_only_the_series(
        current.value,
        cast("str", selected[0].value.value),
        _stated_series_names(report),
    ):
        return ProposalResult(
            result.destination,
            ProposalOutcome.UNRESOLVED_CHOICE,
            result.alternatives,
            None,
            ("isbn_title_material_conflict",),
            result.dependencies,
        )
    return ProposalResult(
        TargetDestination.TITLE,
        ProposalOutcome.PROPOSE_CHANGE,
        result.alternatives,
        min(a.alternative_id for a in selected),
        (EVIDENCE_LED_TITLE_REASON,),
        result.dependencies,
    )


def _provider_consensus_title_election(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    result: ProposalResult,
) -> ProposalResult:
    """Elect one provider-only clean title from one reversible local decoration."""
    target = targets[TargetDestination.TITLE]
    if target.state is not TargetFieldState.VALUE or type(target.value) is not str:
        return result
    local_titles = {
        claim.canonical
        for claim in report.local_claims
        if claim.kind is ClaimKind.TITLE
        and claim.scope is ClaimScope.WORK
        and claim.state is FieldState.VALID
        and claim.canonical is not None
        and claim.basis != "target_metadata"
    }
    if len(local_titles) != 1:
        return result
    local_title = next(iter(local_titles))
    if not _stored_as(target.value, local_title):
        return result
    matches = work_title_election_matches(local_title, ())
    if len(matches) != 1:
        return result
    match = matches[0]
    provider_title_claims = tuple(
        (provider, claim.value)
        for provider in field_evidence_providers(report)
        for candidate in provider.candidates
        for claim in candidate.claims
        if claim.kind is ClaimKind.TITLE
        and claim.state is FieldState.VALID
        and claim.value is not None
    )
    provider_titles = tuple(
        (provider, claim.value)
        for provider in field_evidence_providers(report)
        if provider.authority is not None
        for candidate in provider.candidates
        for claim in candidate.claims
        if claim.kind is ClaimKind.TITLE
        and claim.scope is ClaimScope.WORK
        and claim.state is FieldState.VALID
        and claim.value is not None
    )
    if (
        len(provider_titles) < 2
        or any(value != match.clean_title for _, value in provider_title_claims)
        or len({_provider_correlation(provider) for provider, _ in provider_titles}) < 2
    ):
        return result
    # Abstain only where this election would otherwise have fired: a report
    # whose providers do not agree on the clean form is not this election's,
    # and its decoration is decided by the equivalence class instead.
    if (
        match.family is WorkTitleTransformationFamily.SUBTITLE_SEGMENT
        and not _subtitle_component_is_preserved(
            match.preserved_component, report, targets
        )
    ):
        return _unresolved(result, "provider_consensus_title_colon_unused")
    if (
        match.family is WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME
        and not _series_component_is_preserved(
            match.preserved_component, report, targets
        )
    ):
        return _unresolved(result, "provider_consensus_title_series_unpreserved")
    candidates = tuple(
        alternative
        for alternative in result.alternatives
        if alternative.value.kind is ProposalValueKind.TEXT
        and alternative.value.value == match.clean_title
        and alternative.scope is ProposalScope.WORK
        and alternative.assessment is ProposalAssessment.REPLACES_TARGET
        and all(
            reference.startswith("provider_")
            for reference in alternative.evidence_references
        )
        and len(alternative.correlations) >= 2
    )
    if len(candidates) != 1:
        return result
    candidate = candidates[0]
    return ProposalResult(
        TargetDestination.TITLE,
        ProposalOutcome.PROPOSE_CHANGE,
        (candidate,),
        candidate.alternative_id,
        (f"provider_consensus_title_{match.family.value}",),
        _dependencies(TargetDestination.TITLE),
    )


def _decoration_equivalence_election(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    result: ProposalResult,
    observations: tuple[_Observed, ...],
) -> tuple[ProposalResult, dict[str, str]]:
    """Collapse two provider-backed titles equal up to one closed decoration.

    Both forms are attested by providers, so neither is local noise; the class
    has one canonical member, the plain form. The current value decides the
    direction: holding the plain form is a keep with no writes, holding the
    decorated form is the tidy tranche. Anything the closed grammar does not
    match in exactly one step stays the owner's decision.
    """
    target = targets[TargetDestination.TITLE]
    if target.state is not TargetFieldState.VALUE or type(target.value) is not str:
        return result, {}
    if len(result.alternatives) != 2:
        # A class is exactly one plain and one decorated provider-backed form.
        return result, {}
    if any(
        alternative.value.kind is not ProposalValueKind.TEXT
        or type(alternative.value.value) is not str
        or alternative.scope is not ProposalScope.WORK
        or not any(
            reference.startswith("provider_")
            for reference in alternative.evidence_references
        )
        for alternative in result.alternatives
    ):
        return result, {}
    preserving = tuple(
        alternative
        for alternative in result.alternatives
        if alternative.assessment is ProposalAssessment.PRESERVES_TARGET
    )
    if len(preserving) != 1:
        return result, {}
    if not _stored_as(target.value, cast(str, preserving[0].value.value)):
        # Preservation folds letter case; the class does not. A current
        # value that is not literally a class member is neither kept as
        # equivalent nor tidied, since the write would recase the owner's title.
        return result, {}
    pair = _decoration_equivalence_pair(result.alternatives)
    if pair is None:
        return result, {}
    plain, decorated, match = pair
    if (
        match.family is WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME
        and decorated.assessment is ProposalAssessment.PRESERVES_TARGET
        and not _series_component_is_preserved(
            match.preserved_component, report, targets
        )
    ):
        return _unresolved(result, DECORATION_TIDY_SERIES_UNPRESERVED_REASON), {}
    plain_key = _comparison(TargetDestination.TITLE, cast(str, plain.value.value))
    decorated_key = _comparison(
        TargetDestination.TITLE, cast(str, decorated.value.value)
    )
    # Width and dissent both read the raw provider claims, not the admitted
    # alternatives: a decorated form stated by a candidate WORK admission
    # rejected still attests that form, and counting an alternative's
    # correlations would miss it.
    authorities = _provider_work_title_authorities(report)
    if set(authorities) - {plain_key, decorated_key}:
        return _unresolved(result, DECORATION_EQUIVALENCE_PROVIDER_DISSENT_REASON), {}
    if len(authorities.get(plain_key, frozenset())) < len(
        authorities.get(decorated_key, frozenset())
    ):
        return _unresolved(
            result, DECORATION_EQUIVALENCE_DECORATED_CONSENSUS_REASON
        ), {}
    # The election proves tuple membership only, not additional title evidence.
    associations = {
        observation.representation: plain.alternative_id
        for observation in observations
        if observation.scope is decorated.scope
        and _observation_key(TargetDestination.TITLE, observation.value)
        == _observation_key(TargetDestination.TITLE, decorated.value)
    }
    if plain.assessment is ProposalAssessment.PRESERVES_TARGET:
        return ProposalResult(
            TargetDestination.TITLE,
            ProposalOutcome.KEEP,
            (plain,),
            None,
            (f"decoration_equivalent_{match.family.value}",),
            _dependencies(TargetDestination.TITLE),
        ), associations
    return ProposalResult(
        TargetDestination.TITLE,
        ProposalOutcome.PROPOSE_CHANGE,
        (plain,),
        plain.alternative_id,
        (f"decoration_tidy_{match.family.value}",),
        _dependencies(TargetDestination.TITLE),
    ), associations


def _decoration_equivalence_pair(
    alternatives: tuple[ProposalAlternative, ...],
) -> tuple[ProposalAlternative, ProposalAlternative, WorkTitleElectionMatch] | None:
    """Return (plain, decorated, match) for a one-step decoration pair."""
    pairs: list[
        tuple[ProposalAlternative, ProposalAlternative, WorkTitleElectionMatch]
    ] = []
    for decorated in alternatives:
        plain = next(value for value in alternatives if value is not decorated)
        matches = direct_work_title_election_matches(
            cast(str, decorated.value.value), ()
        )
        if len(matches) != 1:
            # Stacked decorations never collapse: the grammar must reach the
            # plain form in exactly one closed step.
            continue
        # The grammar step is exact: removing the decoration must yield the
        # plain alternative byte for byte. Folding case or whitespace here
        # would tidy a form the review grammar never adjudicated, and the
        # write would carry a recasing no reviewer approved. The dissent and
        # width guards below still count under the closed comparison.
        if matches[0].clean_title == cast(str, plain.value.value):
            pairs.append((plain, decorated, matches[0]))
    return pairs[0] if len(pairs) == 1 else None


def _provider_work_title_authorities(
    report: MetadataReport,
) -> dict[str, frozenset[str]]:
    """Map every valid provider WORK title claim to the authorities stating it.

    Every candidate counts, admitted or not: a title claim is an attestation of
    that form regardless of whether WORK admission kept its candidate.
    """
    values: dict[str, set[str]] = {}
    for provider in field_evidence_providers(report):
        for candidate in provider.candidates:
            for claim in candidate.claims:
                if (
                    claim.kind is ClaimKind.TITLE
                    and claim.scope is ClaimScope.WORK
                    and claim.state is FieldState.VALID
                    and claim.value is not None
                ):
                    values.setdefault(
                        _comparison(TargetDestination.TITLE, claim.value), set()
                    ).add(_provider_correlation(provider))
    return {key: frozenset(value) for key, value in values.items()}


@dataclass(frozen=True, slots=True)
class _WrittenTitles:
    """Every source's work title, by written-form key (#2250).

    `stated` counts every valid WORK title claim of every record, as the
    decoration dissent guard reads them; `supported` only records that carry
    this book's authors, and `isbn_backed` those of them the file's own ISBN
    lane found. Each maps a key to the provider correlations stating it. A
    local claim is never a source.
    """

    stated: dict[str, frozenset[str]]
    supported: dict[str, frozenset[str]]
    isbn_backed: dict[str, frozenset[str]]
    spellings: dict[str, frozenset[str]]


def _record_carries_book_authors(
    candidate: ProviderCandidate,
    book_authors: tuple[tuple[str, ...], ...],
) -> bool:
    """Whether a record's complete authors are the book's.

    The lists are compared person by person (#2901), as ADR-0096 compares a
    record's creators: in any order, one to one, with the dotted-initials
    fold and a middle name or initial stated on one side only. A name on the
    book's list that the record credits in another role (a translator,
    narrator or illustrator) is left out of the book's side; any other name
    either side lacks still fails.
    """
    claims = tuple(
        claim
        for claim in candidate.claims
        if claim.kind is ClaimKind.CREATOR
        and claim.role == "author"
        and claim.scope is ClaimScope.WORK
    )
    if not claims or any(
        claim.state is not FieldState.VALID or type(claim.value) is not str
        for claim in claims
    ):
        return False
    authors = tuple(cast("str", claim.value) for claim in claims)
    credited = tuple(
        claim.value
        for claim in candidate.claims
        if claim.kind in {ClaimKind.CREATOR, ClaimKind.CONTRIBUTOR}
        and claim.role not in {None, "author"}
        and claim.scope is ClaimScope.WORK
        and claim.state is FieldState.VALID
        and type(claim.value) is str
        and not any(names_written_alike(claim.value, author) for author in authors)
    )

    def same_people(values: tuple[str, ...]) -> bool:
        if creator_sequence_methods(authors, values):
            return True
        book = tuple(
            value
            for value in values
            if not any(names_written_alike(value, name) for name in credited)
        )
        return bool(book) and (
            creator_list_relation(book, authors, fold_initials=True) == "same"
        )

    return bool(book_authors) and all(same_people(values) for values in book_authors)


def _book_author_lists(
    report: MetadataReport, targets: Mapping[TargetDestination, TargetField]
) -> tuple[tuple[str, ...], ...]:
    """The author lists the file and the library give this book."""
    local_authors = tuple(
        claim.observed
        for claim in report.local_claims
        if claim.kind is ClaimKind.CREATOR
        and claim.role == "author"
        and claim.scope is ClaimScope.WORK
        and claim.basis == "package_metadata"
        and claim.state is FieldState.VALID
        and claim.canonical
    )
    target = targets[TargetDestination.AUTHORS]
    return tuple(
        values
        for values in (
            local_authors,
            cast("tuple[str, ...]", target.value)
            if target.state is TargetFieldState.VALUE
            and type(target.value) is tuple
            and all(type(value) is str for value in target.value)
            else (),
        )
        if values
    )


def _written_titles(
    report: MetadataReport, targets: Mapping[TargetDestination, TargetField]
) -> _WrittenTitles:
    book_authors = _book_author_lists(report, targets)
    stated: dict[str, set[str]] = {}
    supported: dict[str, set[str]] = {}
    isbn_backed: dict[str, set[str]] = {}
    spellings: dict[str, set[str]] = {}
    for provider in field_evidence_providers(report):
        # Audnexus repeats Audible's record, so the two count once (#2992).
        correlation = _correlation(
            "provider:"
            + ONE_WITNESS.get(provider.authority or "", provider.authority or "unknown")
        )
        for candidate in provider.candidates:
            book = provider.authority is not None and _record_carries_book_authors(
                candidate, book_authors
            )
            isbn = book and any(
                lane.kind is ProviderQueryKind.ISBN
                and _target_backed_lookup_contains(
                    report, provider, candidate, required_lane=lane
                )
                for lane in provider.lanes
            )
            for claim in candidate.claims:
                if (
                    claim.kind is not ClaimKind.TITLE
                    or claim.scope is not ClaimScope.WORK
                    or claim.state is not FieldState.VALID
                    or type(claim.value) is not str
                ):
                    continue
                key = written_title_key(claim.value)
                stated.setdefault(key, set()).add(correlation)
                spellings.setdefault(key, set()).add(claim.value)
                if book:
                    supported.setdefault(key, set()).add(correlation)
                if isbn:
                    isbn_backed.setdefault(key, set()).add(correlation)

    def frozen(values: dict[str, set[str]]) -> dict[str, frozenset[str]]:
        return {key: frozenset(value) for key, value in values.items()}

    return _WrittenTitles(
        frozen(stated), frozen(supported), frozen(isbn_backed), frozen(spellings)
    )


def _books_own_series(
    report: MetadataReport, targets: Mapping[TargetDestination, TargetField]
) -> tuple[TargetSeries, ...]:
    """Every series the library and the book itself state."""
    target = targets[TargetDestination.SERIES]
    return tuple(
        member
        for member in (
            *(
                target.value
                if target.state is TargetFieldState.VALUE
                and type(target.value) is tuple
                else ()
            ),
            *(
                member
                for observed in _series_observations(report)
                if observed.correlation == _local_correlation(report)
                and observed.value.kind is ProposalValueKind.SERIES
                for member in cast("tuple[TargetSeries, ...]", observed.value.value)
            ),
        )
        if type(member) is TargetSeries
    )


def _book_series_names(
    report: MetadataReport, targets: Mapping[TargetDestination, TargetField]
) -> Callable[[str], bool]:
    """Whether text names a series this book's own evidence states."""
    keys = frozenset(
        series_name_equivalence_key(member.name)
        for member in _books_own_series(report, targets)
    )

    def names_series(text: str) -> bool:
        return any(
            value and series_name_equivalence_key(value) in keys
            for value in (text, series_label_name(text))
        )

    return names_series


def _opening_authors(report: MetadataReport) -> tuple[str, ...]:
    """The authors the book's own opening pages name."""
    return tuple(
        claim.observed
        for claim in report.local_claims
        if claim.kind is ClaimKind.CREATOR
        and claim.role == "author"
        and claim.scope is ClaimScope.WORK
        and claim.basis == "opening_matter"
        and claim.state is FieldState.VALID
        and claim.canonical
    )


def _lacks_opening_author(
    candidate: ProviderCandidate, opening_authors: tuple[str, ...]
) -> bool:
    """Whether a record that names authors leaves out one the book's own pages
    name, which is material as ADR-0075's election holds."""
    authors = tuple(
        claim.value
        for claim in candidate.claims
        if claim.kind is ClaimKind.CREATOR
        and claim.role == "author"
        and claim.scope is ClaimScope.WORK
        and claim.state is FieldState.VALID
        and type(claim.value) is str
    )
    return bool(authors) and any(
        not any(creator_sequence_methods((author,), (observed,)) for author in authors)
        for observed in opening_authors
    )


def _variant_identities_disagree(
    report: MetadataReport, candidates: Iterable[ProviderCandidate]
) -> bool:
    """Whether the book and these records name languages, translators, adapters
    or abridgers with none in common."""
    identities: dict[str, list[frozenset[str]]] = {}
    for group in (
        tuple(
            (claim.kind, claim.role, claim.canonical)
            for claim in report.local_claims
            if claim.state is FieldState.VALID
            and type(claim.canonical) is str
            and claim.basis in {"package_metadata", "opening_matter"}
        ),
        *(
            tuple(
                (claim.kind, claim.role, claim.value)
                for claim in candidate.claims
                if claim.state is FieldState.VALID and type(claim.value) is str
            )
            for candidate in candidates
        ),
    ):
        for role, values in _title_variant_identities(group).items():
            identities.setdefault(role, []).append(values)
    return any(
        first.isdisjoint(second)
        for values in identities.values()
        for first in values
        for second in values
    )


def _title_witnesses(
    report: MetadataReport, current: str
) -> tuple[frozenset[str], tuple[ProviderCandidate, ...]]:
    """The sources with a record that states another title than the current
    one, and every record that states the current one alone (#2999)."""
    key = written_title_key(current)
    disagreeing: set[str] = set()
    agreeing: list[ProviderCandidate] = []
    for provider in field_evidence_providers(report):
        for candidate in provider.candidates:
            stated = {
                written_title_key(claim.value)
                for claim in candidate.claims
                if claim.kind is ClaimKind.TITLE
                and claim.state is FieldState.VALID
                and type(claim.value) is str
            }
            if stated - {key}:
                disagreeing.add(_provider_correlation(provider))
            elif stated:
                agreeing.append(candidate)
    return frozenset(disagreeing), tuple(agreeing)


def _agreeing_records_differ(
    report: MetadataReport, agreeing: tuple[ProviderCandidate, ...]
) -> bool:
    """Whether a record that states the book's title is still of another
    edition: it leaves out an author the opening pages name, or differs from
    the book in language, translator, adapter or abridger."""
    opening_authors = _opening_authors(report)
    return any(
        _lacks_opening_author(candidate, opening_authors) for candidate in agreeing
    ) or _variant_identities_disagree(report, agreeing)


def _written_form_material_variance(
    report: MetadataReport, names_series: Callable[[str], bool]
) -> bool:
    """Whether anything but how the title is written sets the sources apart.

    The ISBN-led election's conflict also covers a provider naming two works,
    an author the book's opening pages name that a record does not, and
    explicit language, translator, adapter or abridger identities that
    disagree; the written-form rules never decide over any of them. Two work
    records from one provider count as two works unless they are one book
    entered twice (#2901, `_one_work_entered_twice`).
    """
    opening_authors = _opening_authors(report)
    for provider in field_evidence_providers(report):
        works = {
            candidate.work_identity
            for candidate in provider.candidates
            if candidate.work_identity != "unresolved"
        }
        if len(works) > 1 and not _one_work_entered_twice(provider, names_series):
            return True
        if any(
            _lacks_opening_author(candidate, opening_authors)
            for candidate in provider.candidates
        ):
            return True
    return _variant_identities_disagree(
        report,
        (
            candidate
            for provider in field_evidence_providers(report)
            for candidate in provider.candidates
        ),
    )


# Decorations that state no series or position: a longer form by one of
# these can never be another volume.
_PLAIN_DECORATION_FAMILIES = frozenset(
    {DecorationFamily.GENERIC_TAIL, DecorationFamily.SALES_BLURB_SEGMENT}
)


def _longer_form_of(
    longer: str,
    shorter: str,
    names_series: Callable[[str], bool],
    *,
    series_text: bool,
) -> bool:
    """Whether `longer` is `shorter` plus one closed decoration that names no
    edition, or plus a subtitle after a colon that names no edition and
    numbers no volume (#2901). Without `series_text`, only a decoration that
    states no series or position counts, and a subtitle neither follows the
    book's own series name nor reads as series text."""
    if leaves_only_the_series(longer, shorter, ()):
        # "Example Title: Book 2" may be another volume of "Example Title".
        return False
    key = written_title_key(shorter)
    if any(
        written_title_key(decoration.clean_title) == key
        and not edition_named(decoration.removed)
        and (series_text or decoration.family in _PLAIN_DECORATION_FAMILIES)
        for decoration in _closed_decorations(longer, names_series)
    ):
        return True
    head, colon, tail = longer.partition(":")
    return bool(
        colon
        and tail.strip()
        and written_title_key(head) == key
        and not edition_named(tail)
        and not tail_numbers_a_volume(tail)
        and (
            series_text
            or not (
                names_series(head)
                or names_series(tail.strip())
                or reads_as_series(tail.strip(), names_series)
            )
        )
    )


def _one_work_entered_twice(
    provider: ProviderObservation, names_series: Callable[[str], bool]
) -> bool:
    """Whether a provider's work records are one book entered more than once.

    Every record states one work title and a complete author list, every
    pair names the same people (ADR-0096's person-by-person comparison), and
    every pair of titles is written alike or one is the other's longer form
    by a subtitle or a generic tail. A different title, series text or a
    numbered tail, an edition word, or a record without an author list keeps
    them two works (#2901).
    """
    records: list[tuple[str, tuple[str, ...]]] = []
    for candidate in provider.candidates:
        if candidate.work_identity == "unresolved":
            continue
        titles = tuple(
            claim.value
            for claim in candidate.claims
            if claim.kind is ClaimKind.TITLE
            and claim.scope is ClaimScope.WORK
            and claim.state is FieldState.VALID
            and type(claim.value) is str
        )
        authors = tuple(
            claim
            for claim in candidate.claims
            if claim.kind is ClaimKind.CREATOR
            and claim.role == "author"
            and claim.scope is ClaimScope.WORK
        )
        if (
            len(titles) != 1
            or not authors
            or any(
                claim.state is not FieldState.VALID or type(claim.value) is not str
                for claim in authors
            )
        ):
            return False
        records.append(
            (
                titles[0],
                tuple(cast("str", claim.value) for claim in authors),
            )
        )
    return all(
        (
            written_title_key(first_title) == written_title_key(second_title)
            or _longer_form_of(
                first_title, second_title, names_series, series_text=False
            )
            or _longer_form_of(
                second_title, first_title, names_series, series_text=False
            )
        )
        and creator_list_relation(first_authors, second_authors, fold_initials=True)
        == "same"
        for index, (first_title, first_authors) in enumerate(records)
        for second_title, second_authors in records[index + 1 :]
    )


def _current_title_kept(
    current_key: str, titles: _WrittenTitles, names_series: Callable[[str], bool]
) -> bool:
    """Rule 2: two independent sources state the current title and outnumber
    every other, or every other title is the current one plus one decoration
    that names no edition and a source states the current one."""
    others = set(titles.stated) - {current_key}
    support = len(titles.supported.get(current_key, ()))
    if support >= 2 and all(support > len(titles.stated[key]) for key in others):
        return True
    return (
        support >= 1
        and bool(others)
        and all(
            any(
                written_title_key(decoration.clean_title) == current_key
                and not edition_named(decoration.removed)
                for spelling in titles.spellings[key]
                for decoration in _closed_decorations(spelling, names_series)
            )
            for key in others
        )
    )


def _one_source_disagrees(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    current: str,
    titles: _WrittenTitles,
) -> bool:
    """Whether no more than one source states another title than the current
    one, while the file and at least two sources state it (#2999).

    The file's own metadata states the current title and nothing in the file
    states another. Two independent sources state it on records that carry the
    book's authors, one of them found by the book's own ISBN. The records of
    the source that disagrees set nothing apart; those that agree still must
    not differ from the book in language, translator, adapter or abridger, or
    leave out an author its opening pages name, whatever authors they credit.
    """
    key = written_title_key(current)
    support = titles.supported.get(key, frozenset())
    file_titles = {
        (claim.basis, written_title_key(claim.canonical))
        for claim in report.local_claims
        if claim.kind is ClaimKind.TITLE
        and claim.state is FieldState.VALID
        and claim.canonical
        and claim.basis != "target_metadata"
    }
    if (
        len(support) < 2
        or not titles.isbn_backed.get(key)
        or ("package_metadata", key) not in file_titles
        or any(stated != key for _, stated in file_titles)
    ):
        return False
    disagreeing, agreeing = _title_witnesses(report, current)
    return len(disagreeing) <= 1 and not _agreeing_records_differ(report, agreeing)


def _closed_decorations(
    title: str, names_series: Callable[[str], bool]
) -> tuple[TitleDecoration, ...]:
    """The one-step decorations rules 3 and 4 may remove from a title.

    A bracketed segment counts only when it reads as series text, or names an
    edition so the edition refusal can name it: "(Unabridged)" or "(Penguin
    Classics)" is part of the title as far as these rules know.
    """
    return tuple(
        decoration
        for decoration in title_decorations(title, names_series)
        if decoration.family is not DecorationFamily.PARENTHESIZED_SERIES_NAME
        or reads_as_series(decoration.removed, names_series)
        or edition_named(decoration.removed)
    )


_BRACKETED_SEGMENT = re.compile(r"[(\[]([^()\[\]]+)[)\]]")


def _dropped_brackets(current: str, key: str) -> tuple[str, ...]:
    """The bracketed segments of the current title the agreed title leaves
    out: its words occur fewer times, as whole words, in the agreed title
    than in the current one, so "Mission (I)" drops "I" and "Example Title
    (Title)" drops "Title"."""
    current_key = written_title_key(current)

    def count(words: str, text: str) -> int:
        return len(re.findall(rf"(?<!\w){re.escape(words)}(?!\w)", text))

    return tuple(
        segment
        for segment in _BRACKETED_SEGMENT.findall(current)
        if (words := written_title_key(segment))
        and count(words, key) < count(words, current_key)
    )


def _written_title_choice(
    current: str,
    titles: _WrittenTitles,
    names_series: Callable[[str], bool],
    series_kept: Callable[[str | None], bool],
) -> tuple[str, str] | None:
    """The key and reason rules 3 and 4 elect, or the reason they refuse with
    and an empty key; None when neither applies.

    Rule 3 takes whatever title two records from the book's own ISBN agree
    on, as ADR-0075's election does, except one that only drops a bracket
    that is not series text, or a bracketed series the book does not keep.
    Records found any other way agree only on the current title written
    differently, less one closed decoration.
    """
    current_key = written_title_key(current)
    decorations = _closed_decorations(current, names_series)
    if len(titles.stated) == 1:
        (key,) = titles.stated
        spellings = titles.spellings[key]
        removed = next(
            (
                decoration
                for decoration in decorations
                if written_title_key(decoration.clean_title) == key
            ),
            None,
        )
        isbn_backed = len(titles.isbn_backed.get(key, ())) >= 2
        if (
            key != current_key
            and len(titles.supported.get(key, ())) >= 2
            and (isbn_backed or removed is not None)
        ):
            if edition_named(current) and not any(map(edition_named, spellings)):
                return "", TITLE_EDITION_NAMED_REASON
            if any(map(names_series, spellings)):
                return "", TITLE_IS_SERIES_NAME_REASON
            if removed is not None and not _decoration_series_kept(
                removed, series_kept
            ):
                return "", DECORATION_TIDY_SERIES_UNPRESERVED_REASON
            for segment in (
                () if removed is not None else _dropped_brackets(current, key)
            ):
                # Bracketed text that is not series text is part of the title.
                if not reads_as_series(segment, names_series):
                    return None
                if not series_kept(series_label_name(segment) or segment):
                    return "", DECORATION_TIDY_SERIES_UNPRESERVED_REASON
            return key, SOURCES_AGREE_TITLE_REASON
    current_width = len(titles.stated.get(current_key, ()))
    clean = []
    for decoration in decorations:
        key = written_title_key(decoration.clean_title)
        support = len(titles.supported.get(key, ()))
        series = decoration.series_name is not None and names_series(
            decoration.series_name
        )
        if key != current_key and support >= max(1 if series else 2, current_width):
            clean.append((key, decoration))
    if len(clean) != 1:
        return None
    key, decoration = clean[0]
    if edition_named(decoration.removed):
        return "", TITLE_EDITION_NAMED_REASON
    if names_series(decoration.clean_title):
        return "", TITLE_IS_SERIES_NAME_REASON
    if not _decoration_series_kept(decoration, series_kept):
        return "", DECORATION_TIDY_SERIES_UNPRESERVED_REASON
    if set(titles.stated) - {current_key, key}:
        return "", DECORATION_EQUIVALENCE_PROVIDER_DISSENT_REASON
    return key, f"decoration_tidy_{decoration.family.value}"


# Decorations that carry a series or a position: removing one loses it unless
# the book keeps the series.
_SERIES_TEXT_FAMILIES = frozenset(
    {
        DecorationFamily.PARENTHESIZED_SERIES_NAME,
        DecorationFamily.PARENTHESIZED_BARE_NUMBER,
        DecorationFamily.SERIES_SEGMENT,
    }
)


def _decoration_series_kept(
    decoration: TitleDecoration, series_kept: Callable[[str | None], bool]
) -> bool:
    """Whether removing series text or a position keeps that series, as
    ADR-0067's tidy requires; any other decoration needs no series."""
    return decoration.family not in _SERIES_TEXT_FAMILIES or series_kept(
        decoration.series_name
    )


def _written_title_alternative(
    result: ProposalResult, key: str, titles: _WrittenTitles, current: str
) -> ProposalAlternative | None:
    """The elected title as a source writes it, citing every source that
    writes it alike; the current title's letters where all write capitals.

    Only a spelling some source states is written: a spelling only the book's
    own pages state is never chosen over the sources'.
    """
    alike = tuple(
        alternative
        for alternative in result.alternatives
        if alternative.value.kind is ProposalValueKind.TEXT
        and type(alternative.value.value) is str
        and alternative.assessment is ProposalAssessment.REPLACES_TARGET
        and alternative.scope is ProposalScope.WORK
        and alternative.value.value in titles.spellings[key]
    )
    if not alike:
        return None
    # One not all in capitals (#2728), then a source's spelling the current
    # title already holds, then the spelling most sources write.
    chosen = min(
        alike,
        key=lambda value: (
            title_single_case(cast("str", value.value.value)) == "Lu",
            cast("str", value.value.value) not in current,
            -len(value.correlations),
            value.alternative_id,
        ),
    )
    value: str | None = cast("str", chosen.value.value)
    if all(spelling.isupper() for spelling in titles.spellings[key]):
        value = written_span(current, cast("str", value))
    if value is None:
        return None
    return ProposalAlternative.create(
        _value(TargetDestination.TITLE, value),
        ProposalAssessment.REPLACES_TARGET,
        tuple(sorted({ref for value in alike for ref in value.evidence_references})),
        tuple(sorted({c for value in alike for c in value.correlations})),
        ProposalScope.WORK,
    )


# Reasons an earlier election asks with because writing the clean title would
# lose a subtitle or a series. The written-form rules never decide over them.
_WRITTEN_FORM_TITLE_GUARDS = frozenset(
    {
        "provider_consensus_title_colon_unused",
        "provider_consensus_title_series_unpreserved",
        DECORATION_TIDY_SERIES_UNPRESERVED_REASON,
    }
)


def _written_series_kept(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    names_series: Callable[[str], bool],
) -> Callable[[str | None], bool]:
    """Whether a series that title text names stays with the book: the
    series ADR-0067's tidy keeps, or one the book's own evidence states. A
    bare position names none, so removing it is never safe."""

    def kept(name: str | None) -> bool:
        return name is not None and (
            _series_component_is_preserved(name, report, targets) or names_series(name)
        )

    return kept


def _opening_titles_agree(
    report: MetadataReport,
    key: str,
    names_series: Callable[[str], bool],
    series_kept: Callable[[str | None], bool],
) -> bool:
    """Whether every title the book's opening pages state is the elected one,
    written alike or with one closed decoration the book keeps. A heading
    naming any other title is material, as ADR-0075's election holds."""
    for claim in report.local_claims:
        if (
            claim.kind is not ClaimKind.TITLE
            or claim.state is not FieldState.VALID
            or claim.basis != "opening_matter"
            or type(claim.canonical) is not str
            or not claim.canonical
        ):
            continue
        heading = claim.canonical
        if written_title_key(heading) != key and not any(
            written_title_key(decoration.clean_title) == key
            and _decoration_series_kept(decoration, series_kept)
            for decoration in _closed_decorations(heading, names_series)
        ):
            return False
    return True


def _linked_title_dissents(
    report: MetadataReport, decided: str, names_series: Callable[[str], bool]
) -> bool:
    """Whether the book the owner linked goes by another title than this one.

    Counting sources never outvotes the owner's link: a file that carries
    another book's ISBN brings in records that agree with the file (#2893). A
    title written alike, or one decoration away, is the same title unless that
    decoration names an edition or tells one volume of a series from another.
    """
    if report.owner_link is None or not report.owner_link.stands:
        return False

    series = _stated_series_names(report)

    def reads_as(title: str, key: str) -> bool:
        return written_title_key(title) == key or any(
            written_title_key(decoration.clean_title) == key
            and not edition_named(decoration.removed)
            and not leaves_only_the_series(title, decoration.clean_title, series)
            for decoration in _closed_decorations(title, names_series)
        )

    return any(
        not reads_as(title, written_title_key(decided))
        and not reads_as(decided, written_title_key(title))
        for title in _linked_work_titles(report)
    )


def _written_form_title_election(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    result: ProposalResult,
    observations: tuple[_Observed, ...],
    keeps_disputed: bool = True,
) -> tuple[ProposalResult, dict[str, str]]:
    """Decide a title that asks only because of how it is written.

    #2250 rules 2 to 4 run only on a title the elections above leave
    unresolved, so each title they decide is decided as before. An audiobook's
    title is decided by the same rules and written under the audiobook title
    operation its effect names (#2992), except for the cover check, where a
    source that names another work still counts.
    """
    if report.audio is not None and not keeps_disputed:
        return result, {}
    if (
        result.outcome is not ProposalOutcome.UNRESOLVED_CHOICE
        or not {"competing_evidence", "isbn_title_material_conflict"}.intersection(
            result.reasons
        )
        or _WRITTEN_FORM_TITLE_GUARDS.intersection(result.reasons)
    ):
        return result, {}
    target = targets[TargetDestination.TITLE]
    if target.state is not TargetFieldState.VALUE or type(target.value) is not str:
        return result, {}
    names_series = _book_series_names(report, targets)
    current = target.value
    titles = _written_titles(report, targets)
    current_key = written_title_key(current)
    one_disagrees = keeps_disputed and _one_source_disagrees(
        report, targets, current, titles
    )
    if not one_disagrees and _written_form_material_variance(report, names_series):
        return result, {}
    # A title only the book itself states, such as one its contents name, is
    # never outvoted or dropped by how the sources write theirs; except that
    # the book's own longer form of a current title two sources state, with
    # no source stating another, does not outvote it (#2901).
    agreed = len(titles.supported.get(current_key, ())) >= 2 and not (
        set(titles.stated) - {current_key}
    )
    if not one_disagrees and any(
        type(alternative.value.value) is str
        and written_title_key(alternative.value.value)
        not in {current_key, *titles.stated}
        and not (
            agreed
            and _longer_form_of(
                alternative.value.value, current, names_series, series_text=True
            )
        )
        for alternative in result.alternatives
    ):
        return result, {}
    if one_disagrees or _current_title_kept(current_key, titles, names_series):
        preserving = tuple(
            alternative
            for alternative in result.alternatives
            if alternative.assessment is ProposalAssessment.PRESERVES_TARGET
        )
        if len(preserving) != 1:
            return result, {}
        kept, keys = preserving[0], {current_key}
        outcome, reason = ProposalOutcome.KEEP, CURRENT_TITLE_MOST_STATED_REASON
    else:
        series_kept = _written_series_kept(report, targets, names_series)
        choice = _written_title_choice(current, titles, names_series, series_kept)
        if choice is None:
            return result, {}
        key, reason = choice
        if not key:
            base = (
                "isbn_title_material_conflict"
                if "isbn_title_material_conflict" in result.reasons
                else "competing_evidence"
            )
            return ProposalResult(
                TargetDestination.TITLE,
                ProposalOutcome.UNRESOLVED_CHOICE,
                result.alternatives,
                None,
                tuple(sorted((base, reason))),
                result.dependencies,
            ), {}
        if not _opening_titles_agree(report, key, names_series, series_kept):
            return result, {}
        elected = _written_title_alternative(result, key, titles, current)
        if elected is None:
            return result, {}
        kept, keys = elected, {key, current_key}
        outcome = ProposalOutcome.PROPOSE_CHANGE
    if _linked_title_dissents(report, cast("str", kept.value.value), names_series):
        return result, {}
    # Like the decoration class: every observation of a title written alike
    # belongs to the decided alternative's combinations.
    associations = {
        observation.representation: kept.alternative_id
        for observation in observations
        if observation.scope is kept.scope
        and type(observation.value.value) is str
        and written_title_key(observation.value.value) in keys
    }
    return ProposalResult(
        TargetDestination.TITLE,
        outcome,
        (kept,),
        kept.alternative_id if outcome is ProposalOutcome.PROPOSE_CHANGE else None,
        (reason,),
        _dependencies(TargetDestination.TITLE),
    ), associations


def _provider_consensus_contributor_display_election(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    destination: TargetDestination,
    result: ProposalResult,
) -> ProposalResult:
    """Elect an exact provider display only from existing contributor agreement."""
    target = targets[destination]
    if (
        target.state is not TargetFieldState.VALUE
        or type(target.value) is not tuple
        or any(type(value) is not str for value in target.value)
    ):
        return result
    observations = _list_observations(report, destination)
    local_displays = _local_contributor_displays(report, destination, observations)
    if len(local_displays) != 1:
        return result
    local_claims = local_displays[0]
    local_value = tuple(cast("str", claim.canonical) for claim in local_claims)
    if len(target.value) != len(local_value) or not all(
        map(_stored_as, target.value, local_value)
    ):
        return result
    provider_displays = _provider_contributor_displays(
        report, destination, observations
    )
    authority_displays = tuple(
        display for display in provider_displays if display[0].authority is not None
    )
    if (
        len(authority_displays) < 2
        or len({value for _, _, value in provider_displays}) != 1
        or len(
            {_provider_correlation(provider) for provider, _, _ in authority_displays}
        )
        < 2
    ):
        return result
    provider_value = authority_displays[0][2]
    if provider_value == local_value:
        return result
    if (
        destination is TargetDestination.AUTHORS
        and audiobookshelf_author_order(target.value, provider_value) != provider_value
    ):
        # Audiobookshelf would store another order or other capitals.
        return result
    if not all(
        _provider_contributor_claims_agree(provider_claims, local_claims)
        for _, provider_claims, _ in authority_displays
    ):
        return result
    elected = ProposalAlternative.create(
        _value(destination, provider_value),
        ProposalAssessment.REPLACES_TARGET,
        (
            *(
                claim.reference
                for _, claims, _ in provider_displays
                for claim in claims
            ),
            *(claim.reference for claim in local_claims),
        ),
        (
            *(_provider_correlation(provider) for provider, _, _ in provider_displays),
            _local_correlation(report),
        ),
        _contributor_scope(destination),
    )
    return ProposalResult(
        destination,
        ProposalOutcome.PROPOSE_CHANGE,
        (elected,),
        elected.alternative_id,
        (PROVIDER_CONSENSUS_CONTRIBUTOR_DISPLAY_REASON,),
        _dependencies(destination),
    )


def _added_text_title_election(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    result: ProposalResult,
    observations: tuple[_Observed, ...],
) -> tuple[ProposalResult, dict[str, str]]:
    """Decide a title the sources differ over only by text around it (#3076).

    Runs on what the written-form rules leave unresolved. Every title a source
    or the book gives must have the same main title, or be a page heading or
    an author's name the book's own pages show, which names no book. Then:

    - the current title stays when every other title only adds text to it and
      a source states it, or states it with nothing but a series, sales text
      or a kind of book;
    - the title two sources state is written when the current one only adds
      such text to it, no title is given by more sources, and the library or
      the book itself states the series and number the added text names.

    Text that names an edition, a volume or another book asks, and so does a
    real subtitle the current title would lose or no source leaves out.
    """
    target = targets[TargetDestination.TITLE]
    if (
        not {"competing_evidence", "isbn_title_material_conflict"}.intersection(
            result.reasons
        )
        or target.state is not TargetFieldState.VALUE
        or type(target.value) is not str
    ):
        return result, {}
    current = target.value
    names_series = _book_series_names(report, targets)
    if _written_form_material_variance(report, names_series):
        return result, {}
    titles = _written_titles(report, targets)
    rivals = _rival_titles(report, targets, result, titles)
    series = _stated_series_names(report)
    beside = {rival: added_text(rival, current, series) for rival in rivals}
    if (
        any(
            titles.supported.get(written_title_key(rival))
            and (
                written_title_key(rival) == written_title_key(current)
                or not text.own_words
            )
            for rival, text in beside.items()
            if text is not None
        )
        and None not in beside.values()
    ):
        kept = tuple(
            alternative
            for alternative in result.alternatives
            if alternative.assessment is ProposalAssessment.PRESERVES_TARGET
        )
        outcome, reason = ProposalOutcome.KEEP, CURRENT_TITLE_MOST_STATED_REASON
    else:
        key = _title_without_added_text(
            _books_own_series(report, targets), current, rivals, titles, series
        )
        elected = (
            None
            if key is None
            else _written_title_alternative(result, key, titles, current)
        )
        kept = () if elected is None else (elected,)
        outcome, reason = ProposalOutcome.PROPOSE_CHANGE, ADDED_TEXT_TITLE_REASON
    if len(kept) != 1 or _linked_title_dissents(
        report, cast("str", kept[0].value.value), names_series
    ):
        return result, {}
    keys = {written_title_key(title) for title in (current, *rivals)}
    return ProposalResult(
        TargetDestination.TITLE,
        outcome,
        kept,
        kept[0].alternative_id if outcome is ProposalOutcome.PROPOSE_CHANGE else None,
        (reason,),
        _dependencies(TargetDestination.TITLE),
    ), {
        observation.representation: kept[0].alternative_id
        for observation in observations
        if observation.scope is kept[0].scope
        and type(observation.value.value) is str
        and written_title_key(observation.value.value) in keys
    }


def _replaced_file_title_election(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    result: ProposalResult,
    elected: ProposalResult,
    observations: tuple[_Observed, ...],
) -> tuple[ProposalResult, dict[str, str]] | None:
    """Keep an ebook's title that only the file's older title speaks against.

    Automatic writes a title and the file keeps the one it replaced, so the next
    read would ask about a title nothing new disputes (#3099). The title stays
    when a record with the book's authors, found by its own ISBN, states it, or
    the rules before kept it on two sources. Every other title must be this one
    with text more or less. A file or source that gives another name, another
    edition, or a series or number the library does not hold still asks.
    """
    target = targets[TargetDestination.TITLE]
    preserving = tuple(
        alternative
        for alternative in result.alternatives
        if alternative.assessment is ProposalAssessment.PRESERVES_TARGET
    )
    if (
        report.audio is not None
        or len(preserving) != 1
        or target.state is not TargetFieldState.VALUE
        or type(target.value) is not str
    ):
        return None
    current = target.value
    key = written_title_key(current)
    titles = _written_titles(report, targets)
    if not (
        elected.outcome is ProposalOutcome.KEEP
        and len(titles.supported.get(key, ())) > 1
    ) and (not titles.isbn_backed.get(key) or set(titles.stated) != {key}):
        return None
    names_series = _book_series_names(report, targets)
    series = targets[TargetDestination.SERIES]
    held = (
        cast("tuple[TargetSeries, ...]", series.value)
        if series.state is TargetFieldState.VALUE
        else ()
    )
    numbers = frozenset[str]().union(
        *(label_numbers(value.sequence or "") for value in held)
    )
    replaced = {
        claim.canonical
        for claim in report.local_claims
        if claim.kind is ClaimKind.TITLE
        and claim.state is FieldState.VALID
        and claim.canonical
        and claim.basis != "target_metadata"
        and written_title_key(claim.canonical) != key
    }
    if (
        not replaced
        or any(
            not _one_title_longer(old, current)
            or edition_named(old) != edition_named(current)
            or not same_scope(old, current)
            or (label_numbers(old) ^ label_numbers(current)) - numbers
            or title_strip_series_label(
                old, current, _stated_series_names(report), held
            )
            is not None
            for old in replaced.union(
                *(titles.spellings[other] for other in titles.stated if other != key)
            )
        )
        or _written_form_material_variance(report, names_series)
        or _linked_title_dissents(report, current, names_series)
    ):
        return None
    return ProposalResult(
        TargetDestination.TITLE,
        ProposalOutcome.KEEP,
        preserving,
        None,
        (FILE_TITLE_REPLACED_REASON,),
        _dependencies(TargetDestination.TITLE),
    ), {
        observation.representation: preserving[0].alternative_id
        for observation in observations
        if observation.scope is preserving[0].scope
        and type(observation.value.value) is str
        and written_title_key(observation.value.value) == key
    }


def _one_title_longer(one: str, other: str) -> bool:
    """Whether one title holds the other's words as one run, or both have one
    main title beside their labels."""
    one, other = (without_format_characters(title) for title in (one, other))
    return (
        any(True for _ in _word_runs(one, other))
        or any(True for _ in _word_runs(other, one))
        or read_title(one).main == read_title(other).main != ()
    )


def _rival_titles(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    result: ProposalResult,
    titles: _WrittenTitles,
) -> tuple[str, ...]:
    """Every title the sources and the book give, but a page's heading or an
    author's name that only the book's own pages show."""
    pages = {
        claim.canonical
        for claim in report.local_claims
        if claim.kind is ClaimKind.TITLE
        and claim.state is FieldState.VALID
        and claim.basis == "opening_matter"
        and claim.canonical
    }
    people = {name for names in _book_author_lists(report, targets) for name in names}
    stated = {spelling for values in titles.spellings.values() for spelling in values}
    offered = {
        alternative.value.value
        for alternative in result.alternatives
        if type(alternative.value.value) is str
        and alternative.assessment is not ProposalAssessment.PRESERVES_TARGET
    }
    return tuple(
        sorted(
            stated
            | {
                title
                for title in offered | pages
                if title not in pages
                or not (
                    page_heading(title)
                    or any(names_written_alike(title, name) for name in people)
                )
            }
        )
    )


def _title_without_added_text(
    own_series: tuple[TargetSeries, ...],
    current: str,
    rivals: tuple[str, ...],
    titles: _WrittenTitles,
    series: tuple[str, ...],
) -> str | None:
    """The key of the title two sources state that the current one and every
    other only add text to, or None."""
    held = {
        (series_name_key(member.name), number)
        for member in own_series
        for number in (None, *label_numbers(member.sequence or ""))
    }
    found = set()
    for clean in rivals:
        key = written_title_key(clean)
        support = len(titles.supported.get(key, ()))
        dropped = added_text(current, clean, series)
        if (
            key != written_title_key(current)
            and support >= 2
            and all(
                support >= len(stated)
                for other, stated in titles.stated.items()
                if other != key
            )
            and dropped is not None
            and not dropped.own_words
            and all(
                (name, number) in held
                for name, numbers in dropped.series
                for number in (None, *numbers)
            )
            and series_name_key(clean) not in map(series_name_key, series)
            and all(added_text(rival, clean, series) is not None for rival in rivals)
        ):
            found.add(key)
    return found.pop() if len(found) == 1 else None


def _name_letters(name: str) -> str:
    """A name's letters, accents kept, for telling a turned name from its
    source: case, spaces and full stops aside. `lower`, not `casefold`, so
    "ß" stays apart from "ss"."""
    return "".join(
        character
        for character in unicodedata.normalize("NFC", name).lower()
        if not character.isspace() and character != "."
    )


def _written_form_contributor_election(
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
    destination: TargetDestination,
    result: ProposalResult,
) -> ProposalResult:
    """Decide authors that ask only because of how names are written (#2250).

    Rule 5, for both media, only where provider-consensus display (F38) left
    the authors unresolved. The current list stays when every source states
    it written differently, or when at least two independent sources state it
    and outnumber every other list. A current `Family, Given` name is turned
    round as a source writes that same name.
    """
    if destination is TargetDestination.NARRATORS:
        return _joined_narrators_kept(targets[destination], result)
    target = targets[destination]
    if (
        destination is not TargetDestination.AUTHORS
        or result.outcome is not ProposalOutcome.UNRESOLVED_CHOICE
        or result.reasons != ("competing_evidence",)
        or target.state is not TargetFieldState.VALUE
        or type(target.value) is not tuple
        or not all(type(value) is str for value in target.value)
    ):
        return result
    current = cast("tuple[str, ...]", target.value)
    observations = _list_observations(report, destination)
    displays = tuple(
        display
        for display in _provider_contributor_displays(report, destination, observations)
        if display[0].authority is not None
    )
    # Written-alike is not transitive ("Robin Example" matches both "Robin F.
    # Example" and "Robin G. Example", which do not match each other), so no
    # grouping depends on the order sources arrive in: the sources supporting
    # the current list must all match one another, and each other list is
    # counted with every source that matches it.
    stated = tuple(
        (_provider_correlation(provider), value) for provider, _, value in displays
    )
    # A list naming the same people in another order states the current one
    # (#2901); the current order is what stays.
    supporting = tuple(
        (source, value)
        for source, value in stated
        if people_written_alike(value, current)
    )
    others = tuple(
        value for _, value in stated if not people_written_alike(value, current)
    )
    if (
        not supporting
        or any(
            not people_written_alike(first, second)
            for _, first in supporting
            for _, second in supporting
        )
        or any(
            type(alternative.value.value) is tuple
            and not any(
                people_written_alike(
                    cast("tuple[str, ...]", alternative.value.value), value
                )
                for value in (current, *(value for _, value in stated))
            )
            for alternative in result.alternatives
        )
    ):
        # A list only the book itself states is never outvoted or dropped.
        return result
    width = len({source for source, _ in supporting})
    if others and (
        width < 2
        or any(
            len(
                {
                    source
                    for source, value in stated
                    if people_written_alike(value, other)
                }
            )
            >= width
            for other in others
        )
    ):
        return result
    # A `Family, Given` name is turned round only into a list some source
    # states letter for letter, accents included, and only on two sources or
    # on the record the book's own ISBN found (#2901).
    own = tuple(comma_inverted_name(name) or name for name in current)
    turned = current
    if own != current and not others:
        spoken = {
            value
            for _, value in supporting
            if len(value) == len(own)
            and all(
                _name_letters(first) == _name_letters(second)
                for first, second in zip(value, own, strict=True)
            )
        }
        own_isbn = width == 1 and any(
            _isbn_record_states(report, provider, claims)
            for provider, claims, value in displays
            if value in spoken
        )
        if (width < 2 and not own_isbn) or len(spoken) != 1:
            return result
        turned = spoken.pop()
    if (
        destination is TargetDestination.AUTHORS
        and audiobookshelf_author_order(target.value, turned) != turned
    ):
        # Audiobookshelf would store another order or other capitals.
        return result
    # Nor does counting outvote the authors of the book the owner linked.
    if any(
        not people_written_alike(authors, turned)
        for authors in _linked_work_authors(report)
    ):
        return result
    if turned == current or others:
        preserving = tuple(
            alternative
            for alternative in result.alternatives
            if alternative.assessment is ProposalAssessment.PRESERVES_TARGET
        )
        if len(preserving) != 1:
            return result
        return ProposalResult(
            destination,
            ProposalOutcome.KEEP,
            preserving,
            None,
            (CONTRIBUTOR_NAMES_WRITTEN_ALIKE_REASON,),
            _dependencies(destination),
        )
    local = tuple(
        claims
        for claims in _local_contributor_displays(report, destination, observations)
        if tuple(cast("str", claim.canonical) for claim in claims) == current
    )
    elected = ProposalAlternative.create(
        _value(destination, turned),
        ProposalAssessment.REPLACES_TARGET,
        tuple(
            sorted(
                {
                    *(claim.reference for _, claims, _ in displays for claim in claims),
                    *(claim.reference for claims in local for claim in claims),
                }
            )
        ),
        tuple(
            sorted(
                {
                    *(_provider_correlation(provider) for provider, _, _ in displays),
                    *((_local_correlation(report),) if local else ()),
                }
            )
        ),
        _contributor_scope(destination),
    )
    return ProposalResult(
        destination,
        ProposalOutcome.PROPOSE_CHANGE,
        (elected,),
        elected.alternative_id,
        (CONTRIBUTOR_NAME_TURNED_ROUND_REASON,),
        _dependencies(destination),
    )


def _joined_narrators_kept(
    target: TargetField, result: ProposalResult
) -> ProposalResult:
    """Keep a narrator list every other offer writes as one string (#2901).

    A recording's tag often holds the cast as one value, the names joined by
    a comma or a semicolon. When every value offered beside the current list
    is that list joined so, in the same order and written alike, it names
    the same people and the current list stays, with no write. A string
    naming anyone else, or in another order, still asks.
    """
    if (
        result.outcome is not ProposalOutcome.UNRESOLVED_CHOICE
        or result.reasons != ("competing_evidence",)
        or target.state is not TargetFieldState.VALUE
        or type(target.value) is not tuple
        or len(target.value) < 2
        or not all(type(value) is str for value in target.value)
    ):
        return result
    current = cast("tuple[str, ...]", target.value)
    joined = {written_title_key(separator.join(current)) for separator in (", ", "; ")}
    preserving = tuple(
        alternative
        for alternative in result.alternatives
        if alternative.assessment is ProposalAssessment.PRESERVES_TARGET
    )
    if len(preserving) != 1 or not all(
        alternative is preserving[0]
        or (
            type(alternative.value.value) is tuple
            and len(alternative.value.value) == 1
            and type(alternative.value.value[0]) is str
            and written_title_key(alternative.value.value[0]) in joined
        )
        for alternative in result.alternatives
    ):
        return result
    return ProposalResult(
        TargetDestination.NARRATORS,
        ProposalOutcome.KEEP,
        preserving,
        None,
        (CONTRIBUTOR_NAMES_WRITTEN_ALIKE_REASON,),
        _dependencies(TargetDestination.NARRATORS),
    )


def _edition_link_stands(report: MetadataReport) -> bool:
    """Whether the owner's link names the book's edition, and so its ISBN."""
    link = report.owner_link
    return link is not None and link.stands and link.scope == "edition"


def _isbn_record_states(
    report: MetadataReport,
    provider: ProviderObservation,
    claims: tuple[ProviderClaim, ...],
) -> bool:
    """Whether the record stating these claims is one the book's own ISBN
    found, through a lane `_target_backed_lookup_contains` accepts.

    The owner's edition link names the book's ISBN, so only the linked record
    counts while it stands: the file's ISBN may be another book's (#2893).
    """
    references = {claim.reference for claim in claims}
    if _edition_link_stands(report):
        return any(
            references <= {claim.reference for claim in candidate.claims}
            and owner_link_holds(report, provider.provider, candidate)
            for candidate in provider.candidates
        )
    return any(
        references <= {claim.reference for claim in candidate.claims}
        and any(
            lane.kind is ProviderQueryKind.ISBN
            and _target_backed_lookup_contains(
                report, provider, candidate, required_lane=lane
            )
            for lane in provider.lanes
        )
        for candidate in provider.candidates
    )


def provider_candidate_supports_complete_narrators(
    candidate: ProviderCandidate, evidence_references: tuple[str, ...]
) -> bool:
    """Bind the selected ensemble to every retained, correctly attributed credit.

    A translator the source listed inside its authors is no credit of the
    cast (#1878).
    """
    credits = _cast_credits(candidate)
    return bool(credits) and all(
        claim.state is FieldState.VALID
        and claim.role == "narrator"
        and type(claim.value) is str
        and canonical_text(TargetDestination.NARRATORS, claim.value)
        not in {"full cast", "full-cast", "various narrators"}
        and claim.reference in evidence_references
        for claim in credits
    )


def _cast_credits(candidate: ProviderCandidate) -> tuple[ProviderClaim, ...]:
    """Every contributor credit but a translator listed among the authors."""
    return tuple(
        claim
        for claim in candidate.claims
        if claim.kind is ClaimKind.CONTRIBUTOR and claim.listed_credit is None
    )


def _plausible_narrator_candidates(
    report: MetadataReport, provider: ProviderObservation
) -> tuple[ProviderCandidate, ...]:
    """Retain each source-bound plausible recording, including lookup witnesses."""
    context = report_work_identity_context(report)
    if (
        report.audio is None
        or context is None
        or provider.authority not in AUDIOBOOK_PROVIDER_AUTHORITIES
    ):
        return ()
    members = {candidate.identity: candidate for candidate in provider.candidates}
    members.update(
        (candidate.identity, candidate)
        for candidate in provider.recording_lookup_candidates
    )
    return tuple(
        candidate
        for candidate in members.values()
        if recording_variant_conflict(
            candidate,
            report.local_claims,
            report.target.work_title,
            report.library_languages,
            _echoed_languages(report),
        )
        is None
        and not recording_runtime_refused(report, provider, candidate)
        and (
            (
                candidate in provider.candidates
                and provider_candidate_represents_target_work(
                    report, provider, candidate
                )
            )
            or (
                candidate in provider.recording_lookup_candidates
                and provider_candidate_exact_work_identity_admission(
                    candidate, *context, audiobook=True
                ).admitted
            )
        )
    )


def narrator_candidate_set_agrees(
    report: MetadataReport, evidence_references: tuple[str, ...]
) -> bool:
    """Recompute complete cast agreement over every plausible retained product.

    One product a source answers through two connections is one product (#2697).
    """
    products = tuple(
        (provider.authority, candidate)
        for provider in field_evidence_providers(report)
        for candidate in _plausible_narrator_candidates(report, provider)
    )
    plausible = tuple(candidate for _authority, candidate in products)
    distinct = {(authority, candidate.identity) for authority, candidate in products}
    if len(distinct) < 2 or not all(
        provider_candidate_supports_complete_narrators(candidate, evidence_references)
        for candidate in plausible
    ):
        return False
    casts = [
        tuple(claim.value for claim in _cast_credits(candidate))
        for candidate in plausible
    ]
    return all(
        values_match(TargetDestination.NARRATORS, casts[0], value)
        for value in casts[1:]
    )


def _echoed_languages(report: MetadataReport) -> tuple[str, ...]:
    """The target's language where a sidecar echoed it, for refusals (#1481)."""
    return echoed_target_values(
        report.audio, report.target.fields, AudioInspectionField.LANGUAGE
    )


def _narrator_corroboration_guard(
    report: MetadataReport, result: ProposalResult
) -> ProposalResult:
    """Hold a narrator cast that only one source ever stated.

    Who read a recording is the fact an audiobook item is most often wrong
    about, and one provider naming a cast the file itself never mentions is a
    single source rather than agreement. The owner still sees the alternative
    and can accept it; the proposal only stops calling it settled (#966).
    A cast from an audio edition, all a recording with no admitted identity
    is offered, is always one catalogue's word, so it is never settled (#1642).

    An `.opf` or `.nfo` narrator that repeats Audiobookshelf's record is
    withheld as an echo and is not the file's mention, so it no longer
    settles such a cast: this guard tightens, holding it for the owner as for
    an item with no sidecar (#1481).
    """
    if report.audio is not None and not admitted_audiobook_identity(report):
        return ProposalResult(
            result.destination,
            ProposalOutcome.UNRESOLVED_CHOICE,
            result.alternatives,
            None,
            ("insufficient_independent_corroboration",),
            result.dependencies,
        )
    if len(result.alternatives) == 1 and any(
        provider_candidate_represents_target_recording(report, provider, candidate)
        and provider_candidate_supports_complete_narrators(
            candidate, result.alternatives[0].evidence_references
        )
        for provider in field_evidence_providers(report)
        for candidate in provider.candidates
    ):
        return result
    if len(result.alternatives) == 1 and narrator_candidate_set_agrees(
        report, result.alternatives[0].evidence_references
    ):
        return result
    if any(
        claim.kind is ClaimKind.CONTRIBUTOR
        and claim.role == "narrator"
        and claim.state is FieldState.VALID
        for claim in report.local_claims
    ) or any(len(value.correlations) > 1 for value in result.alternatives):
        return result
    return ProposalResult(
        result.destination,
        ProposalOutcome.UNRESOLVED_CHOICE,
        result.alternatives,
        None,
        ("insufficient_independent_corroboration",),
        result.dependencies,
    )


def _contributor_scope(destination: TargetDestination) -> ProposalScope:
    return (
        ProposalScope.WORK
        if destination is TargetDestination.AUTHORS
        else ProposalScope.EDITION
    )


def _contributor_claim_shape(
    destination: TargetDestination,
) -> tuple[ClaimKind, ClaimScope, str]:
    if destination is TargetDestination.AUTHORS:
        return ClaimKind.CREATOR, ClaimScope.WORK, "author"
    # Every source states a narrator as a WORK-scope contributor, because that
    # is the scope `claim_scope` gives ClaimKind.CONTRIBUTOR, and the runtime
    # corroboration band retains exactly those claims as statements about this
    # recording. Reading EDITION here observed nothing at all (#966).
    return ClaimKind.CONTRIBUTOR, ClaimScope.WORK, "narrator"


def _local_contributor_displays(
    report: MetadataReport,
    destination: TargetDestination,
    observations: tuple[_Observed, ...],
) -> tuple[tuple[LocalClaim, ...], ...]:
    kind, scope, role = _contributor_claim_shape(destination)
    displays: list[tuple[LocalClaim, ...]] = []
    for basis in sorted(
        {
            claim.basis
            for claim in report.local_claims
            if claim.basis not in ASSERTED_ASIN_BASES
        }
    ):
        claims = tuple(
            claim
            for claim in report.local_claims
            if claim.basis == basis
            and claim.kind is kind
            and claim.scope is scope
            and claim.role == role
        )
        if not claims or any(
            claim.state is not FieldState.VALID
            or claim.canonical is None
            or names_no_value(claim.canonical)
            for claim in claims
        ):
            continue
        value = _value(
            destination, tuple(cast("str", claim.canonical) for claim in claims)
        )
        if any(
            observed.representation == _local_representation(basis)
            and observed.value == value
            and observed.references == tuple(claim.reference for claim in claims)
            for observed in observations
        ):
            displays.append(claims)
    return tuple(displays)


def _provider_contributor_displays(
    report: MetadataReport,
    destination: TargetDestination,
    observations: tuple[_Observed, ...],
) -> tuple[tuple[ProviderObservation, tuple[ProviderClaim, ...], tuple[str, ...]], ...]:
    kind, scope, role = _contributor_claim_shape(destination)
    displays: list[
        tuple[ProviderObservation, tuple[ProviderClaim, ...], tuple[str, ...]]
    ] = []
    for provider in field_evidence_providers(report):
        for candidate in provider.candidates:
            claims = tuple(
                claim
                for claim in candidate.claims
                if claim.kind is kind and claim.scope is scope and claim.role == role
            )
            if not claims or any(
                claim.state is not FieldState.VALID
                or claim.value is None
                or names_no_value(claim.value)
                for claim in claims
            ):
                continue
            value = tuple(cast("str", claim.value) for claim in claims)
            proposal_value = _value(destination, value)
            if any(
                observed.representation == _provider_representation(provider, candidate)
                and observed.value == proposal_value
                and observed.references == tuple(claim.reference for claim in claims)
                for observed in observations
            ):
                displays.append((provider, claims, value))
    return tuple(displays)


def _provider_contributor_claims_agree(
    provider_claims: tuple[ProviderClaim, ...],
    local_claims: tuple[LocalClaim, ...],
) -> bool:
    return len(provider_claims) == len(local_claims) and all(
        any(
            link.local_reference == local.reference
            and link.outcome is Comparison.AGREEMENT
            for link in provider.links
        )
        for provider, local in zip(provider_claims, local_claims, strict=True)
    )


def _series_component_is_preserved(
    component: str | None,
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
) -> bool:
    if component is None:
        return False
    # A component of a valid title can be marks alone, which `title_key`
    # refuses; it then matches no series name (#2554).
    key = " ".join(without_spelling_marks(component).split()).casefold()
    target = targets[TargetDestination.SERIES]
    if target.state is TargetFieldState.VALUE and type(target.value) is tuple:
        if any(
            type(value) is TargetSeries and title_key(value.name) == key
            for value in target.value
        ):
            return True
    return any(
        observed.value.kind is ProposalValueKind.SERIES
        and any(
            title_key(value.name) == key
            for value in cast("tuple[TargetSeries, ...]", observed.value.value)
        )
        for observed in _series_observations(report)
    )


def _subtitle_component_is_preserved(
    component: str | None,
    report: MetadataReport,
    targets: Mapping[TargetDestination, TargetField],
) -> bool:
    if component is None:
        return False
    target = targets[TargetDestination.SUBTITLE]
    if target.state is TargetFieldState.VALUE and _stored_as(target.value, component):
        return True
    alternatives = _alternatives(
        TargetDestination.SUBTITLE,
        target,
        _observations(report, TargetDestination.SUBTITLE),
        report,
    )
    return any(
        alternative.value.kind is ProposalValueKind.TEXT
        and alternative.value.value == component
        and alternative.scope is ProposalScope.EDITION
        and all(
            reference.startswith("provider_")
            for reference in alternative.evidence_references
        )
        for alternative in alternatives
    )


def _has_generic_provider_subtitle(report: MetadataReport) -> bool:
    return any(
        claim.kind is ClaimKind.SUBTITLE
        and claim.scope is ClaimScope.EDITION
        and claim.state is FieldState.VALID
        and claim.value is not None
        and claim.applicability == "ebook"
        and _generic_subtitle(report, TargetDestination.SUBTITLE, claim.value)
        for provider in field_evidence_providers(report)
        for candidate in provider.candidates
        for claim in candidate.claims
    )


def _unconfirmed_edition_narrators(report: MetadataReport) -> tuple[_Observed, ...]:
    """Narrator casts of audio editions Audible cannot confirm (#1642).

    An edition is read only under a book that is itself an exact work source.
    Its narrators are edition evidence, and every edition of one provider
    shares that provider's one correlation, so two editions never vote.
    """
    values: list[_Observed] = []
    for provider, edition in unconfirmed_audio_editions(report):
        if not any(
            candidate.identity == edition.work_identity
            and _supported_work_source(report, provider, candidate)
            for candidate in provider.candidates
        ):
            continue
        claims = tuple(
            claim
            for claim in edition.claims
            if claim.kind is ClaimKind.CONTRIBUTOR
            and claim.role == "narrator"
            and claim.state is FieldState.VALID
            and claim.value is not None
        )
        if claims:
            values.append(
                _Observed(
                    _value(
                        TargetDestination.NARRATORS,
                        tuple(cast("str", claim.value) for claim in claims),
                    ),
                    tuple(claim.reference for claim in claims),
                    _provider_correlation(provider),
                    ProposalScope.EDITION,
                    _provider_representation(provider, edition),
                )
            )
    return tuple(values)


def _list_observations(
    report: MetadataReport,
    destination: TargetDestination,
    level: LevelEvidence | None = None,
    genre_list: GenreList | None = None,
    others: frozenset[str] = frozenset(),
) -> tuple[_Observed, ...]:
    """One observation per source list; genres are read through `genre_list`,
    which only they take, and the lists `others` states stand apart."""
    if destination is TargetDestination.AUTHORS:
        kind, role, scope = ClaimKind.CREATOR, "author", ClaimScope.WORK
    elif destination is TargetDestination.NARRATORS:
        kind, role, scope = ClaimKind.CONTRIBUTOR, "narrator", ClaimScope.WORK
    elif destination is TargetDestination.GENRES:
        kind, role, scope = ClaimKind.GENRE, None, ClaimScope.WORK
    else:
        kind, role, scope = ClaimKind.TAG, None, ClaimScope.WORK
    # A narrator claim is stated at WORK scope and read as EDITION evidence:
    # who read this recording is a fact about the recording, and the allowed
    # narrator value shape says so (#966).
    observed_scope = (
        ProposalScope.EDITION
        if destination is TargetDestination.NARRATORS
        else _scope(scope)
    )
    work_only = report.audio is not None and not admitted_audiobook_identity(report)
    values = _local_list_observations(
        report,
        destination,
        kind,
        role,
        scope,
        observed_scope,
        work_only,
        genre_list,
    )
    if work_only and destination is TargetDestination.NARRATORS:
        return _unconfirmed_edition_narrators(report)
    values.extend(
        _provider_list_observations(
            report,
            destination,
            kind,
            role,
            scope,
            observed_scope,
            work_only,
            level,
            genre_list,
        )
    )
    if genre_list is not None:
        apart = [value for value in values if others.issuperset(value.references)]
        own = [value for value in values if value not in apart]
        return (
            *_combined_genres(own, genre_list),
            *_combined_genres(apart, genre_list),
        )
    if destination is TargetDestination.AUTHORS:
        # Neutral package metadata is not an author assertion. Admit its complete
        # set only when an already-admitted explicit set supplies the role.
        neutral = tuple(
            claim
            for claim in report.local_claims
            if claim.basis == "package_metadata"
            and claim.kind is ClaimKind.CREATOR
            and claim.scope is ClaimScope.WORK
        )
        if (
            neutral
            and all(
                claim.role is None
                and claim.state is FieldState.VALID
                and claim.canonical is not None
                for claim in neutral
            )
            and not any(
                claim.basis == "package_metadata"
                and claim.kind is ClaimKind.CONTRIBUTOR
                and claim.scope is ClaimScope.WORK
                and claim.role in {None, "author", "pseudonym", "collective"}
                for claim in report.local_claims
            )
        ):
            names = tuple(cast("str", claim.canonical) for claim in neutral)
            keys = tuple(creator_comparison_key(name) for name in names)
            untyped = _untyped_linked_creators(report)
            if len(set(keys)) == len(keys) and any(
                not untyped.issuperset(observation.references)
                and tuple(
                    creator_comparison_key(name)
                    for name in cast("tuple[str, ...]", observation.value.value)
                )
                == keys
                for observation in values
            ):
                values.append(
                    _Observed(
                        _value(destination, names),
                        tuple(claim.reference for claim in neutral),
                        _local_correlation(report),
                        ProposalScope.WORK,
                        _local_representation("package_metadata"),
                    )
                )
        values.extend(_corroborated_untyped_author_observations(report))
    return tuple(values)


def _local_list_observations(
    report: MetadataReport,
    destination: TargetDestination,
    kind: ClaimKind,
    role: str | None,
    scope: ClaimScope,
    observed_scope: ProposalScope,
    work_only: bool,
    genre_list: GenreList | None = None,
) -> list[_Observed]:
    """One list observation per local basis."""
    values: list[_Observed] = []
    bases = tuple(
        sorted(
            {
                claim.basis
                for claim in report.local_claims
                if claim.basis not in ASSERTED_ASIN_BASES
            }
        )
    )
    for basis in () if work_only else bases:
        basis_claims = tuple(
            claim for claim in report.local_claims if claim.basis == basis
        )
        if destination is TargetDestination.AUTHORS and any(
            claim.scope is ClaimScope.WORK
            and (
                (
                    claim.kind is ClaimKind.CREATOR
                    and claim.state is FieldState.VALID
                    and claim.role != "author"
                )
                or (
                    claim.kind is ClaimKind.CONTRIBUTOR
                    and claim.role in {None, "author", "pseudonym", "collective"}
                )
            )
            for claim in basis_claims
        ):
            continue
        if destination is TargetDestination.NARRATORS and any(
            claim.kind is ClaimKind.CONTRIBUTOR
            and claim.state is FieldState.VALID
            and claim.role is None
            for claim in basis_claims
        ):
            continue
        members = tuple(
            claim
            for claim in basis_claims
            if claim.kind is kind
            and claim.scope is scope
            and claim.role == role
            and not (
                destination is TargetDestination.AUTHORS
                and _controlled_creator_placeholder(claim)
            )
        )
        if any(
            claim.state is not FieldState.VALID
            or claim.canonical is None
            or (genre_list is None and names_no_value(claim.canonical))
            for claim in members
        ):
            continue
        claims = tuple(
            claim
            for claim in members
            if claim.state is FieldState.VALID and claim.canonical is not None
        )
        # Every member of `claims` was filtered on `claim.canonical is not None`
        # just above, so each canonical value here is a string.
        if destination is TargetDestination.AUTHORS and len(
            {creator_comparison_key(cast("str", claim.canonical)) for claim in claims}
        ) != len(claims):
            continue
        if genre_list is not None:
            listed = _listed_genres(
                tuple(
                    (cast("str", claim.canonical), claim.reference, None)
                    for claim in claims
                ),
                genre_list,
            )
            if listed is not None:
                values.append(
                    _Observed(
                        _value(destination, listed[0]),
                        listed[1],
                        _local_correlation(report),
                        observed_scope,
                        _local_representation(basis),
                    )
                )
            continue
        if claims:
            values.append(
                _Observed(
                    _value(
                        destination,
                        tuple(cast("str", claim.canonical) for claim in claims),
                    ),
                    tuple(claim.reference for claim in claims),
                    _local_correlation(report),
                    observed_scope,
                    _local_representation(basis),
                )
            )
    return values


def _provider_list_observations(
    report: MetadataReport,
    destination: TargetDestination,
    kind: ClaimKind,
    role: str | None,
    scope: ClaimScope,
    observed_scope: ProposalScope,
    work_only: bool,
    level: LevelEvidence | None,
    genre_list: GenreList | None = None,
) -> list[_Observed]:
    """One list observation per provider candidate.

    Read through a genre list, an Audnexus candidate's tags count as genre
    names beside its genres (ADR-0118, decision 5).
    """
    values: list[_Observed] = []
    level = level if destination in LEVEL_READ_DESTINATIONS else None
    for provider in field_evidence_providers(report):
        candidates = _level_candidates(provider, destination, level)
        if destination is TargetDestination.NARRATORS and report.audio is not None:
            ordinary_ids = {candidate.identity for candidate in candidates}
            candidates = (
                *candidates,
                *(
                    candidate
                    for candidate in _plausible_narrator_candidates(report, provider)
                    if candidate.identity not in ordinary_ids
                ),
            )
        for candidate in candidates:
            if work_only and not _supported_work_source(
                report, provider, candidate, level
            ):
                continue
            if (
                destination is TargetDestination.NARRATORS
                and report.audio is not None
                and (
                    recording_variant_conflict(
                        candidate,
                        report.local_claims,
                        report.target.work_title,
                        report.library_languages,
                        _echoed_languages(report),
                    )
                    is not None
                    or recording_runtime_refused(report, provider, candidate)
                )
            ):
                continue
            if destination is TargetDestination.AUTHORS and _mixed_author_creator_roles(
                candidate
            ):
                continue
            if destination is TargetDestination.AUTHORS and any(
                claim.kind is ClaimKind.CONTRIBUTOR
                and claim.scope is ClaimScope.WORK
                and claim.role in {None, "author", "pseudonym", "collective"}
                for claim in candidate.claims
            ):
                continue
            if destination is TargetDestination.NARRATORS and any(
                claim.kind is ClaimKind.CONTRIBUTOR
                and claim.state is FieldState.VALID
                and claim.role is None
                for claim in candidate.claims
            ):
                continue
            # Hardcover often names an author without saying so. The record
            # the owner linked still offers them, as its anchor reads them.
            stated_role = (
                None
                if destination is TargetDestination.AUTHORS
                and owner_link_holds(report, provider.provider, candidate)
                and _complete_provider_creator_set(candidate, None) is not None
                else role
            )
            members = tuple(
                claim
                for claim in candidate.claims
                if (
                    claim.kind is kind
                    or genre_list is not None
                    and claim.kind is ClaimKind.TAG
                    and provider.authority == _AUDNEXUS_AUTHORITY
                )
                and claim.scope is scope
                and claim.role == stated_role
            )
            if destination is TargetDestination.TAGS:
                members = tuple(
                    claim for claim in members if not names_no_value(claim.value)
                )
            if any(
                claim.state is not FieldState.VALID
                or claim.value is None
                or (genre_list is None and names_no_value(claim.value))
                for claim in members
            ):
                continue
            claims = tuple(
                claim
                for claim in members
                if claim.state is FieldState.VALID and claim.value is not None
            )
            if (
                destination is TargetDestination.AUTHORS
                and not _provider_author_bindings_allow_observation(candidate, claims)
            ):
                continue
            # Every member of `claims` was filtered on `claim.value is not None`
            # just above, so each provider value here is a string.
            if destination is TargetDestination.AUTHORS and len(
                {creator_comparison_key(cast("str", claim.value)) for claim in claims}
            ) != len(claims):
                continue
            if genre_list is not None:
                listed = _listed_genres(
                    tuple(
                        (cast("str", claim.value), claim.reference, claim.votes)
                        for claim in claims
                    ),
                    genre_list,
                )
                if listed is not None:
                    values.append(
                        _Observed(
                            _value(destination, listed[0]),
                            listed[1],
                            _provider_correlation(provider),
                            observed_scope,
                            _provider_representation(provider, candidate),
                        )
                    )
                continue
            if claims:
                values.append(
                    _Observed(
                        _value(
                            destination,
                            tuple(cast("str", claim.value) for claim in claims),
                        ),
                        tuple(claim.reference for claim in claims),
                        _provider_correlation(provider),
                        observed_scope,
                        _provider_representation(provider, candidate),
                    )
                )
    return values


def _listed_genres(
    named: tuple[tuple[str, str, int | None], ...], genre_list: GenreList
) -> tuple[tuple[str, ...], tuple[str, ...]] | None:
    """One source's genres in list order and the claims that gave them.

    Each claim is its name, its reference and its votes, None where the source
    counts none.

    Where the source counts its readers' votes, a genre has those of every
    name that means it, and is read with at least three and more than half
    those of the most voted genre: one or two readers name a genre by mistake
    too often to act on. A source whose names give no genre, or more than a
    list holds, offers nothing (ADR-0118, decisions 5 and 12).
    """
    readings = tuple(
        (genre_list.read(name) or (), reference, count)
        for name, reference, count in named
    )
    votes: Counter[str] = Counter()
    for read, _, count in readings:
        votes.update(dict.fromkeys(read, count or 0))
    most = max(votes.values(), default=0)
    agreed = {
        genre
        for read, _, count in readings
        for genre in read
        if count is None
        or (votes[genre] >= FEWEST_GENRE_VOTES and 2 * votes[genre] > most)
    }
    genres = genre_list.genres_of(agreed)
    if not genres or len(genres) > _MOST_GENRES:
        return None
    return genres, tuple(
        reference for read, reference, _ in readings if agreed.intersection(read)
    )


def _combined_genres(
    values: list[_Observed], genre_list: GenreList
) -> tuple[_Observed, ...]:
    """Give sources that share a genre, directly or through another, one list.

    Each observation states every genre of its group in list order, so the
    group becomes one alternative carrying each source's evidence. Sources
    that share none stay apart (ADR-0118, decision 6). A group whose genres
    would overrun a list stays apart too.
    """
    group = list(range(len(values)))

    def root(index: int) -> int:
        while group[index] != index:
            index = group[index]
        return index

    for index, value in enumerate(values):
        for other in range(index):
            if set(cast("tuple[str, ...]", value.value.value)) & set(
                cast("tuple[str, ...]", values[other].value.value)
            ):
                group[root(index)] = root(other)
    members: dict[int, set[str]] = {}
    for index, value in enumerate(values):
        members.setdefault(root(index), set()).update(
            cast("tuple[str, ...]", value.value.value)
        )
    combined: list[_Observed] = []
    for index, value in enumerate(values):
        genres = genre_list.genres_of(members[root(index)])
        combined.append(
            value
            if len(genres) > _MOST_GENRES
            else replace(value, value=_value(TargetDestination.GENRES, genres))
        )
    return tuple(combined)


def _corroborated_untyped_author_observations(
    report: MetadataReport,
) -> tuple[_Observed, ...]:
    """Pair only one complete neutral creator set with a distinct author set."""
    authors = tuple(
        (provider, candidate, claims, bindings)
        for provider in field_evidence_providers(report)
        for candidate in provider.candidates
        if _target_backed_lookup_contains(report, provider, candidate)
        if (set_value := _complete_provider_creator_set(candidate, "author"))
        is not None
        for claims, bindings in (set_value,)
    )
    untyped = tuple(
        (provider, candidate, claims, bindings)
        for provider in field_evidence_providers(report)
        for candidate in provider.candidates
        if _target_backed_lookup_contains(report, provider, candidate)
        if (set_value := _complete_provider_creator_set(candidate, None)) is not None
        for claims, bindings in (set_value,)
        if bindings is not None
    )
    observations: list[_Observed] = []
    for author_provider, author_candidate, author_claims, author_bindings in authors:
        for (
            neutral_provider,
            neutral_candidate,
            neutral_claims,
            neutral_bindings,
        ) in untyped:
            if (
                author_provider.authority is None
                or neutral_provider.authority is None
                or author_provider.authority == neutral_provider.authority
                or author_provider.provider == neutral_provider.provider
            ):
                continue
            if not _creator_sets_match(
                author_claims,
                author_bindings,
                neutral_claims,
                neutral_bindings,
            ):
                continue
            observations.append(
                _Observed(
                    _value(
                        TargetDestination.AUTHORS,
                        tuple(
                            claim.value
                            for claim in author_claims
                            if claim.value is not None
                        ),
                    ),
                    tuple(
                        claim.reference for claim in (*author_claims, *neutral_claims)
                    ),
                    _correlation(
                        "creator-corroboration:"
                        + ":".join(
                            sorted(
                                (author_provider.authority, neutral_provider.authority)
                            )
                        )
                    ),
                    ProposalScope.WORK,
                    _representation(
                        canonical_json(
                            {
                                "author": _provider_representation(
                                    author_provider, author_candidate
                                ),
                                "untyped": _provider_representation(
                                    neutral_provider, neutral_candidate
                                ),
                            }
                        )
                    ),
                    corroborated_untyped_creator=True,
                )
            )
    return tuple(observations)


def _complete_provider_creator_set(
    candidate: ProviderCandidate,
    role: str | None,
    *,
    allow_narrators: bool = False,
) -> (
    tuple[tuple[ProviderClaim, ...], tuple[ProviderIdentityBinding, ...] | None] | None
):
    creators = tuple(
        claim
        for claim in candidate.claims
        if claim.kind is ClaimKind.CREATOR and claim.scope is ClaimScope.WORK
    )
    if (
        not creators
        or any(
            claim.role != role
            or claim.state is not FieldState.VALID
            or claim.value is None
            for claim in creators
        )
        or any(
            claim.kind is ClaimKind.CONTRIBUTOR
            and claim.scope is ClaimScope.WORK
            # A recording's narrators, and a translator its source listed
            # inside its authors (#1878), name no author.
            and not (
                allow_narrators
                and (claim.role == "narrator" or claim.listed_credit is not None)
            )
            for claim in candidate.claims
        )
        or len({creator_comparison_key(claim.value or "") for claim in creators})
        != len(creators)
    ):
        return None
    bindings = complete_creator_identity_bindings(candidate, creators)
    if (
        any(
            binding.scope is ClaimScope.WORK and binding.role == role
            for binding in candidate.identity_bindings
        )
        and bindings is None
    ):
        return None
    if bindings is not None and len({binding.identity for binding in bindings}) != len(
        bindings
    ):
        return None
    return creators, bindings


def _mixed_author_creator_roles(candidate: ProviderCandidate) -> bool:
    """Never project an author subset from a mixed WORK creator collection."""
    roles = {
        claim.role
        for claim in candidate.claims
        if claim.scope is ClaimScope.WORK and claim.kind is ClaimKind.CREATOR
    }
    return "author" in roles and len(roles) > 1


def _target_backed_lookup_contains(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
    *,
    required_lane: ProviderLaneObservation | None = None,
) -> bool:
    """Require a successful candidate lane backed by the exact report target."""
    local_claims = {claim.reference: claim for claim in report.local_claims}
    targets = {field.destination: field for field in report.target.fields}
    title = targets[TargetDestination.TITLE]
    authors = targets[TargetDestination.AUTHORS]
    expected_title = (
        normalize_title(title.value)
        if title.state is TargetFieldState.VALUE and type(title.value) is str
        else None
    )
    # The `all(type(value) is str ...)` guard below establishes that this AUTHORS
    # field holds a tuple of strings rather than a tuple of TargetSeries.
    expected_authors = (
        tuple(
            normalize_title(comparison_author(value))
            for value in cast("tuple[str, ...]", authors.value)
        )
        if authors.state is TargetFieldState.VALUE
        and type(authors.value) is tuple
        and authors.value
        and all(type(value) is str for value in authors.value)
        and len(
            {
                title_key(comparison_author(value))
                for value in cast("tuple[str, ...]", authors.value)
            }
        )
        == len(authors.value)
        else ()
    )
    target_title_references = tuple(
        sorted(
            claim.reference
            for claim in report.local_claims
            if claim.kind is ClaimKind.TITLE and claim.basis == "target_metadata"
        )
    )
    target_titles_are_exact = (
        all(
            (claim := local_claims.get(reference)) is not None
            and claim.kind is ClaimKind.TITLE
            and claim.basis == "target_metadata"
            and claim.state is FieldState.VALID
            and type(claim.canonical) is str
            and title_key(claim.canonical) == title_key(expected_title)
            for reference in target_title_references
        )
        if expected_title is not None
        else False
    )
    return any(
        lane.status is ProviderStatus.CANDIDATES
        and any(
            member.edition_identity == candidate.identity
            and member.work_identity == candidate.work_identity
            for member in lane.candidates
        )
        and (
            (
                lane.kind is ProviderQueryKind.ISBN
                and lane.input_references
                == tuple(
                    sorted(
                        claim.reference
                        for claim in _isbn_family_claims(
                            report,
                            lane.matched_family,
                        )
                    )
                )
                and lane.identity
                == discovery_lane_identity(
                    {
                        # `_isbn_family_claims` only yields claims whose
                        # canonical value is not None.
                        "canonical_isbns": sorted(
                            cast(
                                "set[str]",
                                {
                                    claim.canonical
                                    for claim in _isbn_family_claims(
                                        report,
                                        lane.matched_family,
                                    )
                                },
                            )
                        ),
                        "input_references": list(lane.input_references),
                        "kind": ProviderQueryKind.ISBN.value,
                        "matched_family": lane.matched_family,
                    }
                )
            )
            or (
                lane.kind is ProviderQueryKind.WORK
                and expected_title is not None
                and expected_authors
                and lane.input_references == target_title_references
                and target_titles_are_exact
                and _candidate_set_replays_work_qualification(
                    provider,
                    lane,
                    candidate,
                    expected_title,
                    expected_authors,
                    audiobook=report.audio is not None,
                    band_claims=_asserted_lane_band_claims(report, provider, lane),
                    corroboration=_asserted_lane_corroboration(report, provider, lane),
                    library_languages=report.library_languages,
                    echoed_languages=_echoed_languages(report),
                    narrators=_asserted_lane_narrators(report, provider, lane),
                )
                and lane.identity
                == discovery_lane_identity(
                    {
                        "authors": list(expected_authors),
                        "input_references": list(target_title_references),
                        "kind": ProviderQueryKind.WORK.value,
                        "title": expected_title,
                    }
                )
            )
            # A record kept through a lookup is target-backed by repeating the
            # exact admission it was kept by (#1353, ADR-0111).
            or (
                lane.kind is ProviderQueryKind.RECORD
                and expected_title is not None
                and bool(expected_authors)
                and any(
                    record.provider == provider.provider
                    and record.identity == candidate.identity
                    and record.lane_identity == lane.identity
                    for record in report.carried_records
                )
                and provider_candidate_exact_work_identity_admission(
                    candidate,
                    expected_title,
                    expected_authors,
                    audiobook=report.audio is not None,
                ).admitted
            )
        )
        for lane in provider.lanes
        if required_lane is None or lane == required_lane
    )


def _link_backed_lookup_contains(
    report: MetadataReport, provider: ProviderObservation, candidate: ProviderCandidate
) -> bool:
    """Whether the owner's link, or a search for the linked book, found a record.

    The link's own lookup and the search its anchor asked back a record as a
    lookup by the file's own title and authors does (ADR-0104, #2893). The
    report admits no other WORK lane while a link anchors it.
    """
    link = report.owner_link
    return (
        link is not None
        and link.stands
        and link.anchor is not None
        and (
            owner_link_holds(report, provider.provider, candidate)
            or any(
                lane.kind is ProviderQueryKind.WORK
                and any(
                    member.edition_identity == candidate.identity
                    for member in lane.candidates
                )
                for lane in provider.lanes
            )
        )
    )


def _linked_records(report: MetadataReport) -> tuple[ProviderCandidate, ...]:
    """The records the owner's link was read as."""
    return tuple(
        candidate
        for observation, lane in owner_link_lanes(report)
        for candidate in observation.candidates
        if candidate.identity in {value.edition_identity for value in lane.candidates}
    )


def _untyped_linked_creators(report: MetadataReport) -> frozenset[str]:
    """The names the linked records give without saying what the person did.

    They are offered as authors and never decided, and they say nothing about
    what a file's own names without a role are (ADR-0104, #2936).
    """
    return frozenset(
        claim.reference
        for candidate in _linked_records(report)
        for claim in candidate.claims
        if claim.kind is ClaimKind.CREATOR and claim.role is None
    )


def _linked_work_titles(report: MetadataReport) -> tuple[str, ...]:
    """The anchor's title, or every title the link's own records state."""
    link = report.owner_link
    if link is not None and link.anchor is not None:
        return (link.anchor[0],)
    return tuple(
        title
        for candidate in _linked_records(report)
        for title in _level_work_claims(candidate, ClaimKind.TITLE)
    )


def _linked_work_authors(report: MetadataReport) -> tuple[tuple[str, ...], ...]:
    """The standing link's authors: the anchor's, or each list its records
    state. A record that states no authors adds none."""
    link = report.owner_link
    if link is None or not link.stands:
        return ()
    if link.anchor is not None:
        return (link.anchor[1],)
    return tuple(
        authors
        for candidate in _linked_records(report)
        if (authors := tuple(_level_work_claims(candidate, ClaimKind.CREATOR)))
    )


def _authorless_linked_edition(
    report: MetadataReport, provider: ProviderObservation, candidate: ProviderCandidate
) -> bool:
    """Whether a record is the ebook edition the owner linked, with no author.

    Open Library's ISBN lookup states no authors, so the linked edition fails
    an exact title and author match that nothing in it contradicts. The
    owner's choice stands for the authors (#2893). The title must still be the
    anchor's or, with none read, the one every source holding the linked ISBN
    states, and the lookup must have kept one record.
    """
    link = report.owner_link
    titles = _level_work_claims(candidate, ClaimKind.TITLE)
    return (
        link is not None
        and report.audio is None
        and owner_link_holds(report, provider.provider, candidate)
        and all(
            claim.state in {FieldState.ABSENT, FieldState.UNSUPPORTED}
            for claim in candidate.claims
            if claim.kind is ClaimKind.CREATOR
        )
        and len(titles) == 1
        and {title_key(title) for title in _linked_work_titles(report)}
        == {title_key(titles[0])}
        and not provider_candidate_has_work_identity_veto(candidate)
        and all(
            len(lane.candidates) == 1
            for observation, lane in owner_link_lanes(report)
            if observation is provider and lane.candidates
        )
        and not any(
            item.kind is ProviderEvidenceKind.EDITION_WORK_RELATION_CONTRADICTION
            for item in candidate.evidence
        )
    )


def _isbn_family_claims(
    report: MetadataReport,
    family: str | None,
) -> tuple[LocalClaim, ...]:
    return tuple(
        claim
        for claim in report.local_claims
        if claim.kind is ClaimKind.ISBN
        and claim.canonical is not None
        and isbn_family(claim.canonical) == family
    )


def _candidate_set_replays_work_qualification(
    provider: ProviderObservation,
    lane: ProviderLaneObservation,
    candidate: ProviderCandidate,
    expected_title: str,
    expected_authors: tuple[str, ...],
    *,
    audiobook: bool = False,
    band_claims: tuple[LocalClaim, ...] | None = None,
    corroboration: RecordingCorroboration | None = None,
    library_languages: tuple[str, ...] = (),
    echoed_languages: tuple[str, ...] = (),
    narrators: tuple[str, ...] = (),
) -> bool:
    """Replay one unambiguous WORK candidate set before granting authority."""
    candidates_by_identity = {value.identity: value for value in provider.candidates}
    if any(
        value.edition_identity not in candidates_by_identity
        for value in lane.candidates
    ):
        return False
    lane_candidates = tuple(
        candidates_by_identity[value.edition_identity] for value in lane.candidates
    )
    admission = provider_candidate_set_work_identity_admission(
        lane_candidates,
        expected_title,
        expected_authors,
        lane.dispatch_lineage,
        audiobook=audiobook,
        band_claims=band_claims,
        corroboration=corroboration,
        leading_number=corroboration is not None,
        library_languages=library_languages,
        echoed_languages=echoed_languages,
        narrators=narrators,
    )
    return (
        admission.admitted
        and admission.candidates == lane_candidates
        and candidate in admission.candidates
        and admission.transformation == lane.transformation_lineage
    )


def _asserted_lane_band_claims(
    report: MetadataReport,
    provider: ProviderObservation,
    lane: ProviderLaneObservation,
) -> tuple[LocalClaim, ...] | None:
    """Read the claims a band-corroborated admission replays against (#1260).

    Only an audiobook plan's asserted WORK lane at an audiobook authority has
    them, exactly as report construction and report validation pass them.
    """
    return (
        report.local_claims
        if report.audio is not None
        and provider.authority in AUDIOBOOK_PROVIDER_AUTHORITIES
        and any(
            payload.identity == lane.identity and payload.title_basis is None
            for payload in work_discovery_lane_payloads(
                report.target.fields,
                report.local_claims,
                report.audio.discovery_titles,
                report.companion,
            )
        )
        else None
    )


def _asserted_lane_corroboration(
    report: MetadataReport,
    provider: ProviderObservation,
    lane: ProviderLaneObservation,
) -> RecordingCorroboration | None:
    """Read what a corroborated-rule admission replays against (#1307).

    Only the catalogue's asserted lane has it, beside its band claims, exactly
    as report construction and report validation pass it.
    """
    return (
        recording_corroboration(report.target.fields)
        if provider.authority == CORROBORATED_RULE_AUTHORITY
        and _asserted_lane_band_claims(report, provider, lane) is not None
        else None
    )


def _asserted_lane_narrators(
    report: MetadataReport,
    provider: ProviderObservation,
    lane: ProviderLaneObservation,
) -> tuple[str, ...]:
    """Read the target narrators a listed translation replays against (#1878).

    Beside the band claims alone, exactly as report construction and report
    validation pass them.
    """
    return (
        recording_corroboration(report.target.fields).narrators
        if _asserted_lane_band_claims(report, provider, lane) is not None
        else ()
    )


def provider_candidate_represents_target_work(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
) -> bool:
    """Prove one retained candidate describes the target work through its lane.

    The title and creators compared with are the report's own
    (`report_work_identity_context`), the linked record's where the owner's
    link gives an anchor (#1477).
    """
    if not provider_supplies_field_evidence(report, provider):
        return False
    if provider_candidate_represents_target_recording(report, provider, candidate):
        return True
    if (
        report.audio is not None
        and provider in report.providers
        and provider.authority in AUDIOBOOK_PROVIDER_AUTHORITIES
        and candidate in provider.candidates
        and not names_another_book_than_the_link(
            report, provider, candidate, strict=True
        )
        and any(
            claim.kind is ClaimKind.ASIN
            and claim.state is FieldState.VALID
            and claim.value is not None
            and canonical_asin(claim.value) == claim.value
            and any(
                local.kind is ClaimKind.ASIN
                and local.basis not in ASSERTED_ASIN_BASES
                and canonical_asin(local.canonical) == claim.value
                for local in report.local_claims
            )
            for claim in candidate.claims
        )
    ):
        return True
    work = report_work_identity_context(report)
    if _authorless_linked_edition(report, provider, candidate):
        return True
    if (
        work is not None
        and report.audio is not None
        and provider in report.providers
        and provider.authority in AUDIOBOOK_PROVIDER_AUTHORITIES
        and provider.status is ProviderStatus.CANDIDATES
        and candidate in provider.candidates
    ):
        asins = tuple(
            claim for claim in candidate.claims if claim.kind is ClaimKind.ASIN
        )
        if (
            len(asins) == 1
            and asins[0].state is FieldState.VALID
            and asins[0].scope is ClaimScope.EDITION
            and type(asins[0].value) is str
            and canonical_asin(asins[0].value) == asins[0].value
            and any(
                lane.kind is ProviderQueryKind.ASIN
                and lane.status is ProviderStatus.CANDIDATES
                and any(
                    member.edition_identity == candidate.identity
                    and member.work_identity == candidate.work_identity
                    for member in lane.candidates
                )
                and lane.identity
                == discovery_lane_identity(
                    {
                        "canonical_asin": asins[0].value,
                        "input_references": list(lane.input_references),
                        "kind": ProviderQueryKind.ASIN.value,
                    }
                )
                for lane in provider.lanes
            )
            and provider_candidate_exact_work_identity_admission(
                candidate, *work, audiobook=True
            ).admitted
        ):
            return True
    if work is None or not (
        _target_backed_lookup_contains(report, provider, candidate)
        or _link_backed_lookup_contains(report, provider, candidate)
    ):
        return False
    expected_title, expected_authors = work
    candidates_by_identity = {value.identity: value for value in provider.candidates}
    for lane in provider.lanes:
        if (
            lane.status is not ProviderStatus.CANDIDATES
            or not any(
                member.edition_identity == candidate.identity
                and member.work_identity == candidate.work_identity
                for member in lane.candidates
            )
            or any(
                value.edition_identity not in candidates_by_identity
                for value in lane.candidates
            )
        ):
            continue
        lane_candidates = tuple(
            candidates_by_identity[value.edition_identity] for value in lane.candidates
        )
        if lane.kind in {ProviderQueryKind.RECORD, ProviderQueryKind.LINK}:
            admission = provider_candidate_set_exact_work_identity_admission(
                lane_candidates,
                expected_title,
                expected_authors,
                audiobook=report.audio is not None,
            )
            lineage_matches = True
        elif lane.kind is ProviderQueryKind.ISBN:
            provider_isbn_families = tuple(
                family
                for claim in candidate.claims
                if claim.kind is ClaimKind.ISBN
                and claim.state is FieldState.VALID
                and claim.scope is ClaimScope.EDITION
                and type(claim.value) is str
                and (family := isbn_family(claim.value)) is not None
            )
            if not (
                lane.matched_family is not None
                and provider_isbn_families
                and all(
                    family == lane.matched_family for family in provider_isbn_families
                )
            ):
                continue
            admission = provider_candidate_set_exact_work_identity_admission(
                lane_candidates,
                expected_title,
                expected_authors,
                audiobook=report.audio is not None,
            )
            lineage_matches = True
        elif lane.kind is ProviderQueryKind.WORK:
            admission = provider_candidate_set_work_identity_admission(
                lane_candidates,
                expected_title,
                expected_authors,
                lane.dispatch_lineage,
                audiobook=report.audio is not None,
                band_claims=_asserted_lane_band_claims(report, provider, lane),
                corroboration=(
                    corroboration := _asserted_lane_corroboration(
                        report, provider, lane
                    )
                ),
                leading_number=corroboration is not None,
                library_languages=report.library_languages,
                echoed_languages=_echoed_languages(report),
                narrators=_asserted_lane_narrators(report, provider, lane),
            )
            lineage_matches = admission.transformation == lane.transformation_lineage
        else:
            continue
        if (
            admission.admitted
            and admission.candidates == lane_candidates
            and candidate in admission.candidates
            and lineage_matches
        ):
            return True
    return False


CreatorComparison = Literal["closed", "initials_fold"]
LevelRefusal = Literal["refused", "ambiguous", "truncated"]
_CREATOR_OR_CONTRIBUTOR_CLAIMS = frozenset({ClaimKind.CREATOR, ClaimKind.CONTRIBUTOR})
_CREATOR_OR_CONTRIBUTOR_EVIDENCE = frozenset(
    {ProviderEvidenceKind.AUTHOR_IDENTITY, ProviderEvidenceKind.CONTRIBUTOR_IDENTITY}
)


@dataclass(frozen=True, slots=True)
class LevelAdmissionRecord:
    """One candidate's verdict at one ADR-0096 level (#1355, S5).

    Exactly one of ``admission`` and ``refusal`` is set. ``ambiguous`` is the
    set rule's refusal: candidates of more than one provider work identity met
    the level in one set (S6). ``truncated`` refuses every retained refused
    answer of an observation whose set lost records to its bound or the
    report's byte budget, since the survivors cannot be shown to be one work
    (S6 rule 3). ``creator_comparison`` is lineage only: it says
    whether the admission needed the dotted-initials fold (S13).
    """

    admission: LevelAdmission | None
    refusal: LevelRefusal | None
    creator_comparison: CreatorComparison = "closed"

    def __post_init__(self) -> None:
        if (
            (self.admission is None) == (self.refusal is None)
            or (
                self.admission is not None
                and type(self.admission) is not LevelAdmission
            )
            or self.refusal not in {None, "refused", "ambiguous", "truncated"}
            or self.creator_comparison not in {"closed", "initials_fold"}
            or (self.admission is None and self.creator_comparison != "closed")
        ):
            raise ReportValueError("level admission record is invalid")


def candidate_title_and_creator_evidence(
    candidate: ProviderCandidate,
    local_claims: tuple[LocalClaim, ...] | tuple[object, ...],
    *,
    fold_initials: bool = False,
) -> tuple[bool, bool, bool]:
    """Title agreement, creator agreement and creator disagreement of a record.

    Agreement is an AGREEMENT link, or a creator or contributor value the item
    states under the closed creator key; with ``fold_initials`` (ADR-0096's
    level path only) also one that agrees once dotted initials fold, so a
    respelled-initials record is not called contradicting (#1790).
    """
    title_agreement = False
    agreement = False
    disagreement = False
    for claim in candidate.claims:
        outcomes = {link.outcome for link in claim.links}
        if claim.kind is ClaimKind.TITLE:
            title_agreement = title_agreement or Comparison.AGREEMENT in outcomes
        if claim.kind in _CREATOR_OR_CONTRIBUTOR_CLAIMS:
            agreement = agreement or Comparison.AGREEMENT in outcomes
            disagreement = disagreement or Comparison.DISAGREEMENT in outcomes
    for item in candidate.evidence:
        if item.kind not in _CREATOR_OR_CONTRIBUTOR_EVIDENCE:
            continue
        outcomes = {link.outcome for link in item.links}
        agreement = agreement or Comparison.AGREEMENT in outcomes
        disagreement = disagreement or Comparison.DISAGREEMENT in outcomes
    # Both comprehensions filter on the attribute they then read, so the
    # retained claims carry a value and the local claims are ``LocalClaim``.
    retained = {
        creator_comparison_key(cast("str", claim.value))
        for claim in candidate.claims
        if (
            getattr(claim, "kind", None) in _CREATOR_OR_CONTRIBUTOR_CLAIMS
            and getattr(claim, "value", None) is not None
        )
    }
    local = {
        creator_comparison_key(cast("LocalClaim", claim).observed)
        for claim in local_claims
        if (
            getattr(claim, "kind", None) in _CREATOR_OR_CONTRIBUTOR_CLAIMS
            and getattr(claim, "canonical", None) is not None
        )
    }
    agreement = agreement or bool(retained & local)
    if fold_initials and not agreement:
        agreement = bool(
            {initials_folded_name(key) or key for key in retained}
            & {initials_folded_name(key) or key for key in local}
        )
    return title_agreement, agreement, disagreement


def owner_link_holds(
    report: MetadataReport, provider: str, candidate: ProviderCandidate
) -> bool:
    """Whether the record is the one the owner's link was read as."""
    link = getattr(report, "owner_link", None)
    return (
        link is not None
        and link.outcome == "admitted"
        and any(
            observation.provider == provider
            and any(
                member.edition_identity == candidate.identity
                for member in lane.candidates
            )
            for observation, lane in owner_link_lanes(report)
        )
    )


def unrelated_identifiers(
    report: MetadataReport,
    provider: str,
    candidate: ProviderCandidate,
    bound: tuple[IdentifierEvidence, ...],
) -> list[str]:
    """The bound identifiers that say a record is another book.

    The file's ISBN never says that of the linked record itself: a file that
    names another book is often why the owner linked it (ADR-0104 decision 5).
    """
    if owner_link_holds(report, provider, candidate):
        return []
    return [
        item.reference
        for item in bound
        if item.relation is IdentifierRelation.UNRELATED
    ]


def report_title_and_creator_evidence(
    report: MetadataReport,
    provider: str,
    candidate: ProviderCandidate,
    *,
    fold_initials: bool = False,
) -> tuple[bool, bool, bool]:
    """`candidate_title_and_creator_evidence` against what the report compares with.

    While the owner's link stands that is its anchor, never the file's own
    values, which are often why the owner linked the book (ADR-0104 decision
    5). With no anchor read, the linked record has nothing to agree or
    disagree with, and every other record is still held to the file's values,
    so an unread link never clears a contradiction.
    """
    link = getattr(report, "owner_link", None)
    anchor = link.anchor if link is not None and link.stands else None
    if anchor is None:
        if owner_link_holds(report, provider, candidate):
            return False, False, False
        return candidate_title_and_creator_evidence(
            candidate,
            getattr(report, "local_claims", ()),
            fold_initials=fold_initials,
        )
    title, authors = anchor

    def keys(values: Iterable[str]) -> set[str]:
        found = {creator_comparison_key(value) for value in values}
        if fold_initials:
            return {initials_folded_name(key) or key for key in found}
        return found

    creators = keys(_level_work_claims(candidate, ClaimKind.CREATOR))
    anchored = keys(authors)
    return (
        title_key(title)
        in {
            title_key(value) for value in _level_work_claims(candidate, ClaimKind.TITLE)
        },
        bool(creators & anchored),
        bool(creators - anchored),
    )


def provider_candidate_bound_identifiers(
    report: MetadataReport, provider: str, candidate: ProviderCandidate
) -> tuple[IdentifierEvidence, ...]:
    """The identifier evidence the report binds to exactly this candidate."""
    return tuple(
        item
        for item in report.identifier_evidence
        if item.provider == provider
        and item.candidate_identity == candidate.identity
        and item.work_identity == candidate.work_identity
    )


def _target_stored_authors(report: MetadataReport) -> tuple[str, ...]:
    """The target's AUTHORS value as stored, in order, each compared without a
    producer suffix (#1880); empty when not a value."""
    for field in report.target.fields:
        if field.destination is TargetDestination.AUTHORS:
            if field.state is TargetFieldState.VALUE and type(field.value) is tuple:
                return tuple(
                    searched_name(value) for value in field.value if type(value) is str
                )
            return ()
    return ()


def _level_work_claims(candidate: ProviderCandidate, kind: ClaimKind) -> list[str]:
    return [
        claim.value
        for claim in sorted(candidate.claims, key=lambda claim: claim.raw_order)
        if claim.kind is kind
        and claim.scope is ClaimScope.WORK
        and claim.state is FieldState.VALID
        and type(claim.value) is str
        and (kind is not ClaimKind.CREATOR or claim.role in {None, "author"})
    ]


@dataclass(frozen=True, slots=True)
class LevelIdentityInputs:
    """The target and record a wider level compares (#1355, S5).

    The target is the report's stored title and AUTHORS in one Unicode form
    and spacing (#2670), never a query spelling. The record is its single
    valid work title (``None`` unless it states exactly one) and its valid
    work author creators in raw order, each once; on an audiobook, a
    translator its source listed among the authors is one of them, as listed
    (#1878). The level seam reads exactly these, so an offline replay reads
    the same inputs through this one function.
    """

    target_title: str | None
    target_authors: tuple[str, ...]
    record_title: str | None
    record_creators: tuple[str, ...]


def level_identity_inputs(
    report: MetadataReport, candidate: ProviderCandidate
) -> LevelIdentityInputs:
    """The stored target and the record one wider level compares (#1355).

    While the owner's link stands, the target is its anchor, and nothing
    while no anchor was read: a wider level never admits a record on the
    item's own title and authors that the anchored search would refuse
    (#1477, ADR-0104 decision 5).
    """
    titles = _level_work_claims(candidate, ClaimKind.TITLE)
    # On an audiobook a translator the source listed among the authors is
    # one more creator, as before #1878, so a wider level admits exactly
    # what it admitted then.
    listed = listed_credit_authors(candidate) if report.audio is not None else ()
    link = report.owner_link
    target_title, target_authors = (
        (report.target.work_title or None, _target_stored_authors(report))
        if link is None or not link.stands
        else (None, ())
        if link.anchor is None
        else link.anchor
    )
    return LevelIdentityInputs(
        target_title,
        target_authors,
        titles[0] if len(titles) == 1 else None,
        tuple(
            dict.fromkeys(listed or _level_work_claims(candidate, ClaimKind.CREATOR))
        ),
    )


def _level_bound_identifiers(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
) -> tuple[IdentifierEvidence, ...]:
    """The identifier evidence bound to a record on the level path (S6).

    A live candidate's is the report's own. A retained refused answer has
    none there, since the report classifies only live candidates (#1355), so
    the same classification runs here as if that one record were the
    provider's answer; an observation keeping refused answers has no live
    candidate. It is never written into the report.
    """
    if candidate not in provider.identity_refused_candidates:
        return provider_candidate_bound_identifiers(
            report, provider.provider, candidate
        )
    beside = ProviderObservation(
        provider.provider,
        ProviderStatus.CANDIDATES,
        (),
        (candidate,),
        ProviderQueryKind.WORK,
        provider.authority,
    )
    return tuple(
        item
        for item in derive_identifier_evidence(
            report.local_claims,
            tuple(beside if value is provider else value for value in report.providers),
            report.target,
            report.audio,
        )
        if item.provider == provider.provider
        and item.candidate_identity == candidate.identity
        and item.work_identity == candidate.work_identity
    )


def level_contradiction(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
    level: WorkIdentityLevel,
) -> bool:
    """Whether retained evidence contradicts a record at one wider level (S6).

    Any of: the classifier's explicit contradiction read with the initials
    fold, and at ``title_and_creator`` with partial author lists (a record
    whose author list contains the target's stored AUTHORS, or is contained
    in them, is compared against its own list); at ``title_and_creator``
    only, author lists that overlap while each names a creator the other
    lacks, whatever claim set the record states (#1355); an unrelated
    identifier bound to a record other than the linked one, or an
    edition-work contradiction; an
    accepted manifestation whose publication is contradicted (an ISBN that
    merely differs is not a contradiction); an audiobook recording variant
    conflict; or a creator disagreement with no agreement, the fold counting
    as agreement. ``identifier`` adds no level path, so it is refused.
    """
    if type(level) is not WorkIdentityLevel or level is WorkIdentityLevel.IDENTIFIER:
        raise ReportValueError("work identity level is invalid")
    wide = level is WorkIdentityLevel.TITLE_AND_CREATOR
    inputs = level_identity_inputs(report, candidate)
    target_title = inputs.target_title
    target_authors = inputs.target_authors
    if (
        target_title is not None
        and target_authors
        and provider_candidate_work_identity_contradiction(
            candidate,
            target_title,
            target_authors,
            fold_initials=True,
            partial_authors=wide,
            as_listed=report.audio is not None
            and bool(listed_credit_authors(candidate)),
        )
        is WorkIdentityContradiction.EXPLICIT
    ):
        return True
    record_creators = inputs.record_creators
    if (
        wide
        and target_authors
        and record_creators
        and creator_list_relation(target_authors, record_creators, fold_initials=True)
        == "overlap"
    ):
        return True
    bound = _level_bound_identifiers(report, provider, candidate)
    if unrelated_identifiers(report, provider.provider, candidate, bound) or any(
        item.kind is ProviderEvidenceKind.EDITION_WORK_RELATION_CONTRADICTION
        for item in candidate.evidence
    ):
        return True
    if any(
        item.relation is IdentifierRelation.ACCEPTED for item in bound
    ) and manifestation_publication_contradicted(candidate, report.local_claims):
        return True
    if (
        report.audio is not None
        and recording_variant_conflict(
            candidate,
            report.local_claims,
            target_title or "",
            report.library_languages,
            _echoed_languages(report),
        )
        is not None
    ):
        return True
    _title, agreement, disagreement = report_title_and_creator_evidence(
        report, provider.provider, candidate, fold_initials=True
    )
    return disagreement and not agreement


def _level_work_key(candidate: ProviderCandidate) -> str:
    return (
        candidate.identity
        if candidate.work_identity in {"", "unresolved"}
        else candidate.work_identity
    )


def _level_candidate_sets(
    provider: ProviderObservation, candidate: ProviderCandidate
) -> tuple[tuple[ProviderCandidate, ...], ...]:
    """Every retained lane set holding the candidate, else the provider's set.

    A retained refused answer's set is the observation's refused set
    (#1355): the union its lanes refused, which no lane admitted.
    """
    if candidate in provider.identity_refused_candidates:
        return (provider.identity_refused_candidates,)
    retained = {value.identity: value for value in provider.candidates}
    sets = tuple(
        tuple(
            retained[member.edition_identity]
            for member in lane.candidates
            if member.edition_identity in retained
        )
        for lane in provider.lanes
        if any(
            member.edition_identity == candidate.identity
            and member.work_identity == candidate.work_identity
            for member in lane.candidates
        )
    )
    if sets:
        return sets
    return (provider.candidates if candidate in provider.candidates else (candidate,),)


def _candidate_level_admission(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
    level: WorkIdentityLevel,
    *,
    fold_initials: bool,
) -> LevelAdmission | None:
    inputs = level_identity_inputs(report, candidate)
    target_title = inputs.target_title
    target_authors = inputs.target_authors
    if not target_authors:
        return None
    record_title = inputs.record_title
    record_creators = inputs.record_creators
    omnibus = (
        target_title is not None
        and record_title is not None
        and (
            omnibus_against_volume(record_title, target_title)
            or omnibus_against_volume(target_title, record_title)
        )
    )
    return level_admission(
        level,
        target_title,
        target_authors,
        record_title,
        record_creators,
        omnibus_against_volume=omnibus,
        contradicted=level_contradiction(report, provider, candidate, level),
        fold_initials=fold_initials,
    )


def provider_candidate_level_admission(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
    level: WorkIdentityLevel,
) -> LevelAdmissionRecord | None:
    """ADR-0096's one level-admission seam for provider records (#1355, S5).

    ``None`` at ``identifier``. At a wider level every candidate is evaluated,
    including one ``provider_candidate_represents_target_work`` already admits.
    The target is the report's stored title and AUTHORS, never a query
    spelling, so an item with no stored author gets no level admission and an
    inverted query-only creator form never reaches the predicate (#1380). The
    record is its single valid work title and its valid work author creators;
    on an audiobook a translator its source listed among the authors is one
    more creator and vetoes nothing, as before #1878, so a level admits
    exactly what it admitted then.
    S6's set rule runs over every retained set holding the candidate: a work
    identity with a vetoed sibling is refused, and when candidates of more
    than one work identity meet the level in one set, none is admitted. A
    retained refused answer's set is its observation's refused set, and an
    observation whose set was truncated admits none of it.
    """
    if type(level) is not WorkIdentityLevel:
        raise ReportValueError("work identity level is invalid")
    if level is WorkIdentityLevel.IDENTIFIER:
        return None
    if (
        provider.identity_refused_truncated
        and candidate in provider.identity_refused_candidates
    ):
        return LevelAdmissionRecord(None, "truncated")
    key = _level_work_key(candidate)
    # A translator listed among an audiobook's authors is one more creator
    # here (`level_identity_inputs`), so it vetoes nothing (#1878).
    lifted = report.audio is not None
    for members in _level_candidate_sets(provider, candidate):
        vetoed = {
            _level_work_key(value)
            for value in members
            if provider_candidate_has_work_identity_veto(value, lifted=lifted)
        }
        if key in vetoed or provider_candidate_has_work_identity_veto(
            candidate, lifted=lifted
        ):
            return LevelAdmissionRecord(None, "refused")
        meeting = {
            _level_work_key(value)
            for value in members
            if _level_work_key(value) not in vetoed
            and _candidate_level_admission(
                report, provider, value, level, fold_initials=True
            )
            is not None
        }
        if key in meeting and len(meeting) > 1:
            return LevelAdmissionRecord(None, "ambiguous")
    admission = _candidate_level_admission(
        report, provider, candidate, level, fold_initials=True
    )
    if admission is None:
        return LevelAdmissionRecord(None, "refused")
    closed = _candidate_level_admission(
        report, provider, candidate, admission.level, fold_initials=False
    )
    return LevelAdmissionRecord(
        admission, None, "closed" if closed is not None else "initials_fold"
    )


# The destinations a wider Book matching level reads (ADR-0096, S7). Every
# other destination is manifestation scope or advice and stays at
# ``identifier`` at every configured level.
LEVEL_READ_DESTINATIONS: Final = frozenset(
    {
        TargetDestination.TITLE,
        TargetDestination.SUBTITLE,
        TargetDestination.AUTHORS,
        TargetDestination.DESCRIPTION,
        TargetDestination.GENRES,
        TargetDestination.TAGS,
        TargetDestination.SERIES,
        TargetDestination.COVER,
    }
)


@dataclass(frozen=True, slots=True)
class LevelEvidence:
    """What one wider Book matching level adds to a report's work evidence.

    S10's level derivation reads this and nothing else (#1355). ``refused``
    holds, per report observation in order, the retained refused WORK answers
    S5 admits after S6's set rule. ``admitted`` holds, per observation, the
    identities of live candidates S5 admits that the live rule does not
    represent; a candidate the live rule represents already counts, so it is
    never listed. ``comparisons`` maps each listed candidate's claim
    references to its creator comparison, for lineage (S13).
    """

    report: MetadataReport
    level: WorkIdentityLevel
    refused: tuple[tuple[ProviderCandidate, ...], ...]
    admitted: tuple[frozenset[str], ...]
    comparisons: Mapping[str, CreatorComparison]

    def _index(self, provider: ProviderObservation) -> int | None:
        return next(
            (
                index
                for index, value in enumerate(self.report.providers)
                if value is provider
            ),
            None,
        )

    def candidates(
        self, provider: ProviderObservation
    ) -> tuple[ProviderCandidate, ...]:
        """The observation's live candidates, then its level-admitted refused ones."""
        index = self._index(provider)
        if index is None:
            return provider.candidates
        return (*provider.candidates, *self.refused[index])

    def admits(
        self, provider: ProviderObservation, candidate: ProviderCandidate
    ) -> bool:
        """Whether only the level admits this candidate as the target work."""
        index = self._index(provider)
        return index is not None and (
            candidate.identity in self.admitted[index]
            and candidate in provider.candidates
            or candidate in self.refused[index]
        )

    def represents(
        self, provider: ProviderObservation, candidate: ProviderCandidate
    ) -> bool:
        """The live represents rule, widened by this level's admissions."""
        return self.admits(provider, candidate) or (
            candidate in provider.candidates
            and provider_candidate_represents_target_work(
                self.report, provider, candidate
            )
        )

    def contradiction(
        self,
        candidate: ProviderCandidate,
        target_title: str,
        target_authors: tuple[str, ...],
    ) -> WorkIdentityContradiction:
        """The level path's contradiction classifier (S10).

        It reads the initials fold, and at ``title_and_creator`` partial
        author lists, as ``level_contradiction`` does (#1355).
        """
        return provider_candidate_work_identity_contradiction(
            candidate,
            target_title,
            target_authors,
            fold_initials=True,
            partial_authors=self.level is WorkIdentityLevel.TITLE_AND_CREATOR,
        )

    def references(self) -> frozenset[str]:
        """Every claim reference of a candidate only this level admits."""
        return frozenset(self.comparisons)


def level_evidence(
    report: MetadataReport, level: WorkIdentityLevel
) -> LevelEvidence | None:
    """The level's admissions over one report, ``None`` at ``identifier`` (S10).

    Each candidate is decided by ``provider_candidate_level_admission``, so S6's
    set rule and every refusal apply exactly as for covers. Only observations
    that supply field evidence are read.
    """
    if type(report) is not MetadataReport or type(level) is not WorkIdentityLevel:
        raise ProposalValueError("level evidence input is invalid")
    if level is WorkIdentityLevel.IDENTIFIER:
        return None
    refused: list[tuple[ProviderCandidate, ...]] = []
    admitted: list[frozenset[str]] = []
    comparisons: dict[str, CreatorComparison] = {}
    for provider in report.providers:
        if not provider_supplies_field_evidence(report, provider):
            refused.append(())
            admitted.append(frozenset())
            continue
        live: set[str] = set()
        for candidate in provider.candidates:
            if provider_candidate_represents_target_work(report, provider, candidate):
                continue
            record = provider_candidate_level_admission(
                report, provider, candidate, level
            )
            if record is not None and record.admission is not None:
                live.add(candidate.identity)
                comparisons.update(
                    (claim.reference, record.creator_comparison)
                    for claim in candidate.claims
                )
        kept: list[ProviderCandidate] = []
        for candidate in provider.identity_refused_candidates:
            record = provider_candidate_level_admission(
                report, provider, candidate, level
            )
            if record is not None and record.admission is not None:
                kept.append(candidate)
                comparisons.update(
                    (claim.reference, record.creator_comparison)
                    for claim in candidate.claims
                )
        refused.append(tuple(kept))
        admitted.append(frozenset(live))
    return LevelEvidence(report, level, tuple(refused), tuple(admitted), comparisons)


def _level_candidates(
    provider: ProviderObservation,
    destination: TargetDestination,
    level: LevelEvidence | None,
) -> tuple[ProviderCandidate, ...]:
    if level is None or destination not in LEVEL_READ_DESTINATIONS:
        return provider.candidates
    return level.candidates(provider)


def names_another_book_than_the_link(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
    *,
    strict: bool = False,
) -> bool:
    """Whether a record's title or authors contradict the book the owner linked.

    A file that carries another book's ISBN or ASIN is often why the owner
    linked it (ADR-0104), so the records that number finds decide nothing
    beside the link. A linked record that names no authors is compared by its
    title alone, and another volume of the series is another book (#2936).
    Unless `strict`, which proving a recording is, a title or a name that is
    only written differently, and a partial list of the authors, name the same
    book.
    """
    link = report.owner_link
    if (
        link is None
        or not link.stands
        or owner_link_holds(report, provider.provider, candidate)
        or link.scope == "edition"
        and _states_isbn(candidate, link.identity)
    ):
        return False
    authors = tuple(_level_work_claims(candidate, ClaimKind.CREATOR))
    anchor = link.anchor
    series = _claimed_series_names(report)
    if anchor is not None and not strict:
        stated = provider_candidate_identity_title_claims(candidate)
        anchor = (
            stated[0]
            if stated is not None and _titles_read_alike(stated[0], anchor[0], series)
            else anchor[0],
            authors
            if people_written_alike(authors, anchor[1], names_may_be_one_person)
            else anchor[1],
        )
    if (
        anchor is not None
        and provider_candidate_work_identity_contradiction(
            candidate,
            *anchor,
            fold_initials=not strict,
            partial_authors=not strict,
        )
        is WorkIdentityContradiction.EXPLICIT
    ):
        return True
    titles = _level_work_claims(candidate, ClaimKind.TITLE)
    linked = _linked_work_titles(report)
    if not titles or not linked:
        return False
    # Titles are compared as searches ask for them, whoever wrote the book, so
    # only a title that no search for the linked one would ask is another's.
    names_authors = link.anchor is not None and bool(authors)
    return all(
        # A volume number is another book whatever series the evidence names.
        any(
            leaves_only_the_series(title, other, names)
            or leaves_only_the_series(other, title, names)
            for names in (series, ())
        )
        or _titles_number_two_volumes(title, other)
        or not names_authors
        and not _asked_titles(title) & _asked_titles(other)
        and (strict or not _titles_read_alike(title, other, series))
        for title in titles
        for other in linked
    )


# "Harbour Saga 1: The Glass Tide" and "Glass Tide, The".
_NUMBERED_PREFIX = re.compile(r"(?P<label>[^:]*\d)\s*:\s*(?P<title>[^:]+)")
_CLOSING_ARTICLE = re.compile(r"(?P<title>.+), (?P<article>the|an?)", re.IGNORECASE)


def _titles_read_alike(left: str, right: str, series: tuple[str, ...]) -> bool:
    """Whether two titles by one author are one title written differently.

    One may lack the other's leading article or a label about the series. A
    label counts for another book where it names an edition, where only a
    volume number stands beside the title or the series' own name, and where
    the two titles' labels hold different numbers.
    """
    keys = frozenset(series_name_equivalence_key(name) for name in series)

    def forms(title: str) -> Iterator[tuple[str, frozenset[str]]]:
        yield title, frozenset()
        if (closing := _CLOSING_ARTICLE.fullmatch(title)) is not None:
            yield f"{closing['article']} {closing['title']}", frozenset()
        labels = [
            (decoration.removed, decoration.clean_title)
            for decoration in _closed_decorations(
                title, lambda name: series_name_equivalence_key(name) in keys
            )
        ]
        if (numbered := _NUMBERED_PREFIX.fullmatch(title)) is not None:
            labels.append((numbered["label"], numbered["title"]))
        for label, rest in labels:
            if not (
                edition_named(label)
                or only_numbers_a_volume(label)
                or leaves_only_the_series(title, rest, series)
            ):
                yield rest, label_numbers(label)

    return any(
        title_article_key(one) == title_article_key(other)
        and len({title_leading_article(one), title_leading_article(other)} - {None}) < 2
        and (not numbers or not others or numbers == others)
        for one, numbers in forms(left)
        for other, others in forms(right)
    )


def _titles_number_two_volumes(left: str, right: str) -> bool:
    """Whether two titles are one name beside different numbers in one series:
    "The Glass Harbour (Harbour Saga, #2)" and "The Glass Harbour: Book 3"."""

    def labels(title: str) -> dict[tuple[str, str], None]:
        read: dict[tuple[str, str], None] = {}
        for label, rest in volume_labels(title):
            try:
                read[title_article_key(rest), label] = None
            except ReportValueError:
                # "[Harbour Saga 02] The Glass Harbour" leaves no title.
                continue
        return read

    others = labels(right)
    return any(
        one == other and labels_number_two_volumes(label, other_label)
        for one, label in labels(left)
        for other, other_label in others
    )


def _states_isbn(candidate: ProviderCandidate, isbn: str) -> bool:
    return any(
        claim.kind is ClaimKind.ISBN
        and claim.state is FieldState.VALID
        and isbn_family(claim.value) == isbn_family(isbn)
        for claim in candidate.claims
    )


def _claimed_series_names(report: MetadataReport) -> tuple[str, ...]:
    """Every series name the library, the file or any record states, whether or
    not the record is this book's."""
    target = canonical_target_fields(report.target.fields)[TargetDestination.SERIES]
    held = target.value if type(target.value) is tuple else ()
    return (
        *(value.name for value in held if type(value) is TargetSeries),
        *(
            claim.canonical
            for claim in report.local_claims
            if claim.kind is ClaimKind.SERIES and claim.canonical
        ),
        *(
            claim.value
            for provider in report.providers
            for candidate in provider.candidates
            for claim in candidate.claims
            if claim.kind is ClaimKind.SERIES and claim.value
        ),
    )


def _asked_titles(title: str) -> frozenset[str]:
    """The forms of a title that a search for it asks."""
    return frozenset(
        without_spelling_marks(query.title).casefold()
        for query in work_query_ladder(title, (title,))
    )


def provider_candidate_represents_target_recording(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
) -> bool:
    """Reuse retained recording admission without requiring correct target text.

    Marketplace evidence survives an audiobook identifier lookup only when an
    item-surface ASIN or independent runtime/chapter evidence admits it. A
    target assertion alone loses that evidence during report construction.
    """
    return (
        report.audio is not None
        and provider_supplies_field_evidence(report, provider)
        and not names_another_book_than_the_link(
            report, provider, candidate, strict=True
        )
        and recording_variant_conflict(
            candidate,
            report.local_claims,
            report.target.work_title,
            report.library_languages,
            _echoed_languages(report),
        )
        is None
        and not recording_runtime_refused(report, provider, candidate)
        and not any(
            recording_runtime_refused(report, source, other)
            and any(
                claim.kind is ClaimKind.ASIN
                and claim.state is FieldState.VALID
                and any(
                    value.kind is ClaimKind.ASIN and value.value == claim.value
                    for value in candidate.claims
                )
                for claim in other.claims
            )
            for source in field_evidence_providers(report)
            if source.authority in AUDIOBOOK_PROVIDER_AUTHORITIES
            for other in (*source.candidates, *source.recording_lookup_candidates)
        )
        and provider in report.providers
        and provider.authority in AUDIOBOOK_PROVIDER_AUTHORITIES
        and provider.status is ProviderStatus.CANDIDATES
        and candidate in provider.candidates
        and _complete_provider_creator_set(candidate, "author", allow_narrators=True)
        is not None
        and any(
            claim.kind is ClaimKind.TITLE
            and claim.scope is ClaimScope.WORK
            and claim.state is FieldState.VALID
            for claim in candidate.claims
        )
        and any(
            value.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
            and value.scope is ClaimScope.EDITION
            for value in candidate.evidence
        )
    )


def provider_candidate_represents_target_series_work(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
) -> bool:
    """Keep strict WORK admission first, with a series-only ISBN fallback.

    The fallback compares a record with the book's title and authors: the
    linked work's while the owner's link stands, since the file's own may name
    another book, as its ISBN may (#2893).
    """
    if provider_candidate_represents_target_work(report, provider, candidate):
        return True
    targets = {field.destination: field for field in report.target.fields}
    title = targets[TargetDestination.TITLE]
    authors = targets[TargetDestination.AUTHORS]
    link = report.owner_link
    if link is not None and link.stands:
        if link.anchor is None:
            return False
        work_title, work_authors = link.anchor
    elif (
        title.state is not TargetFieldState.VALUE
        or type(title.value) is not str
        or not title.value
        or authors.state is not TargetFieldState.VALUE
        or type(authors.value) is not tuple
        or not authors.value
        or not all(type(value) is str and value for value in authors.value)
    ):
        return False
    else:
        work_title = report.target.work_title
        work_authors = cast("tuple[str, ...]", authors.value)
    by_identity = {value.identity: value for value in provider.candidates}
    for lane in provider.lanes:
        if (
            lane.kind is not ProviderQueryKind.ISBN
            or lane.status is not ProviderStatus.CANDIDATES
            or lane.matched_family is None
            or not lane.input_references
            or not lane.candidates
            or any(
                member.edition_identity not in by_identity for member in lane.candidates
            )
        ):
            continue
        sources = tuple(
            by_identity[member.edition_identity] for member in lane.candidates
        )
        if (
            candidate not in sources
            or len({source.work_identity for source in sources}) != 1
            or any(
                source.work_identity in {"", "unresolved"}
                or member.work_identity != source.work_identity
                for member, source in zip(lane.candidates, sources, strict=True)
            )
        ):
            continue
        if not all(
            _target_backed_lookup_contains(report, provider, source, required_lane=lane)
            and (
                families := tuple(
                    isbn_family(claim.value)
                    for claim in source.claims
                    if claim.kind is ClaimKind.ISBN
                    and claim.scope is ClaimScope.EDITION
                    and claim.state is FieldState.VALID
                    and type(claim.value) is str
                )
            )
            and all(family == lane.matched_family for family in families)
            and provider_candidate_series_identity_matches(
                source,
                work_title,
                tuple(searched_name(value) for value in work_authors),
            )
            for source in sources
        ):
            continue
        return True
    return False


def _creator_sets_match(
    authors: tuple[ProviderClaim, ...],
    author_bindings: tuple[ProviderIdentityBinding, ...] | None,
    untyped: tuple[ProviderClaim, ...],
    untyped_bindings: tuple[ProviderIdentityBinding, ...] | None,
) -> bool:
    if len(authors) != len(untyped) or untyped_bindings is None:
        return False
    names_match = tuple(
        creator_comparison_key(claim.value or "") for claim in authors
    ) == tuple(creator_comparison_key(claim.value or "") for claim in untyped)
    if author_bindings is not None:
        identities_match = tuple(
            binding.identity for binding in author_bindings
        ) == tuple(binding.identity for binding in untyped_bindings)
        if identities_match:
            return names_match
        # Provider adapters retain their opaque, provider-namespaced person
        # identifiers.  Different namespaces are not a cross-provider identity
        # registry, so the closed name comparison is the permitted fallback.
    return names_match


def _provider_author_bindings_allow_observation(
    candidate: ProviderCandidate,
    claims: tuple[ProviderClaim, ...],
) -> bool:
    bindings = complete_creator_identity_bindings(candidate, claims)
    if bindings is None:
        return True
    return len({binding.identity for binding in bindings}) == len(bindings)


def _controlled_creator_placeholder(claim: LocalClaim) -> bool:
    """Recognize the exact package-author sentinel without changing evidence."""
    return (
        claim.kind is ClaimKind.CREATOR
        and claim.scope is ClaimScope.WORK
        and claim.role == "author"
        and claim.basis == "package_metadata"
        and claim.state is FieldState.VALID
        and claim.canonical is not None
        and " ".join(unicodedata.normalize("NFKC", claim.canonical).split()).casefold()
        == "unknown"
    )


def series_bundle_dominates(candidate: ProposalValue, other: ProposalValue) -> bool:
    """Compare source bundles without rewriting their names or positions."""
    if (
        candidate.kind is not ProposalValueKind.SERIES
        or other.kind is not ProposalValueKind.SERIES
    ):
        return False
    # ProposalValue validates the correlated TargetSeries tuple for this kind.
    candidate_memberships = cast("tuple[TargetSeries, ...]", candidate.value)
    other_memberships = cast("tuple[TargetSeries, ...]", other.value)
    memberships = {
        series_name_equivalence_key(item.name): item.sequence
        for item in candidate_memberships
    }
    if len(memberships) != len(candidate_memberships):
        return False
    for item in other_memberships:
        name = series_name_equivalence_key(item.name)
        if name not in memberships:
            return False
        position = memberships[name]
        if item.sequence is None or item.sequence == position:
            continue
        if (
            position is None
            or not all(
                re.fullmatch(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", value)
                for value in (position, item.sequence)
            )
            or Decimal(position) != Decimal(item.sequence)
        ):
            return False
    return True


def _resolve_series_subset(
    result: ProposalResult,
    target: TargetField,
    observations: tuple[_Observed, ...],
    report: MetadataReport,
) -> ProposalResult:
    """Elect only a unique existing bundle that covers every alternative."""
    if (
        result.outcome is not ProposalOutcome.UNRESOLVED_CHOICE
        or len(result.alternatives) < 2
    ):
        return result
    dominant = tuple(
        candidate
        for candidate in result.alternatives
        if all(
            series_bundle_dominates(candidate.value, other.value)
            for other in result.alternatives
        )
    )
    if len(dominant) != 1:
        return result
    references = set(dominant[0].evidence_references)
    return _evaluate(
        TargetDestination.SERIES,
        target,
        tuple(
            observed
            for observed in observations
            if set(observed.references) <= references
        ),
        report,
        result.dependencies,
    )


def _series_observations(
    report: MetadataReport, level: LevelEvidence | None = None
) -> tuple[_Observed, ...]:
    # A recording without admitted identity reads only witnessed book sources,
    # as `_observations` and `_list_observations` do (#1253).
    work_only = report.audio is not None and not admitted_audiobook_identity(report)
    values: list[_Observed] = []
    source_claims: tuple[LocalClaim, ...] | tuple[ProviderClaim, ...]
    for basis in (
        ()
        if work_only
        else tuple(
            sorted(
                {
                    claim.basis
                    for claim in report.local_claims
                    if claim.basis not in ASSERTED_ASIN_BASES
                }
            )
        )
    ):
        source_claims = tuple(
            claim
            for claim in report.local_claims
            if claim.basis == basis
            and claim.scope is ClaimScope.WORK
            and claim.kind in {ClaimKind.SERIES, ClaimKind.SERIES_SEQUENCE}
        )
        observed = series_from_claims(source_claims)
        if observed is not None:
            values.append(
                _Observed(
                    ProposalValue(ProposalValueKind.SERIES, observed),
                    tuple(claim.reference for claim in source_claims),
                    _local_correlation(report),
                    ProposalScope.WORK,
                    _local_representation(basis),
                )
            )
    for provider in field_evidence_providers(report):
        for candidate in _level_candidates(provider, TargetDestination.SERIES, level):
            if work_only and not _supported_work_source(
                report, provider, candidate, level
            ):
                continue
            source_claims = tuple(
                claim
                for claim in candidate.claims
                if claim.scope is ClaimScope.WORK
                and claim.kind in {ClaimKind.SERIES, ClaimKind.SERIES_SEQUENCE}
            )
            observed = series_from_claims(source_claims)
            if observed is not None:
                values.append(
                    _Observed(
                        ProposalValue(ProposalValueKind.SERIES, observed),
                        tuple(claim.reference for claim in source_claims),
                        _provider_correlation(provider),
                        ProposalScope.WORK,
                        _provider_representation(provider, candidate),
                    )
                )
    return tuple(values)


def series_from_claims(
    claims: tuple[LocalClaim | ProviderClaim, ...],
) -> tuple[TargetSeries, ...] | None:
    series_count = sum(claim.kind is ClaimKind.SERIES for claim in claims)
    if not series_count:
        return None
    result: list[TargetSeries] = []
    index = 0
    while index < len(claims):
        sequence_claim: LocalClaim | ProviderClaim | None = None
        if claims[index].kind is ClaimKind.SERIES_SEQUENCE:
            sequence_claim = claims[index]
            index += 1
            if index >= len(claims):
                return None
        name_claim = claims[index]
        # `claims` only ever holds LocalClaim or ProviderClaim, so failing the
        # exact LocalClaim test leaves a ProviderClaim.
        name = (
            name_claim.canonical
            if type(name_claim) is LocalClaim
            else cast("ProviderClaim", name_claim).value
        )
        if (
            name_claim.kind is not ClaimKind.SERIES
            or name_claim.state is not FieldState.VALID
            or name is None
            or names_no_value(name)
        ):
            return None
        index += 1
        sequence: str | None = None
        if (
            sequence_claim is None
            and index < len(claims)
            and claims[index].kind is ClaimKind.SERIES_SEQUENCE
        ):
            sequence_claim = claims[index]
            index += 1
        if sequence_claim is not None:
            sequence_value = (
                sequence_claim.canonical
                if type(sequence_claim) is LocalClaim
                else cast("ProviderClaim", sequence_claim).value
            )
            if sequence_claim.state is FieldState.VALID:
                if sequence_value is None or names_no_value(sequence_value):
                    return None
                sequence = sequence_value
            elif not (
                sequence_claim.state is FieldState.ABSENT and sequence_value is None
            ):
                return None
        elif series_count > 1:
            # Multiple names are only safe when every source occurrence has
            # its own explicit sequence slot, including an absent one.
            return None
        result.append(TargetSeries(name, sequence))
    return tuple(result)


def _date_observations(report: MetadataReport) -> tuple[_Observed, ...]:
    """Publication dates, as an audiobook's work or an ebook's edition states them.

    A file's own date tag is a manifestation date, so it never votes on an
    audiobook. On the work route only an exact work source speaks for the
    date (#1642). Hardcover states a work date only for that route; an
    admitted recording keeps the sources it had.
    """
    values: list[_Observed] = []
    event = (
        DateEvent.WORK_FIRST_PUBLICATION
        if report.audio is not None
        else DateEvent.MANIFESTATION_PUBLICATION
    )
    scope = ClaimScope.WORK if report.audio is not None else ClaimScope.EDITION
    work_context = report_work_identity_context(report)
    work_only = report.audio is not None and not admitted_audiobook_identity(report)
    claim: LocalClaim | ProviderClaim
    for claim in report.local_claims:
        if (
            claim.kind is ClaimKind.PUBLICATION_DATE
            and claim.scope is scope
            and claim.state is FieldState.VALID
            and claim.canonical is not None
            and claim.date_event is event
            and type(claim.date_precision) is DatePrecision
        ):
            try:
                parsed, precision = normalize_date_value(claim.canonical)
            except ValueError:
                continue
            if precision is claim.date_precision and publication_date_is_voting(
                claim.observed, precision
            ):
                values.append(
                    _Observed(
                        ProposalValue(ProposalValueKind.TEXT, parsed),
                        (claim.reference,),
                        _local_correlation(report),
                        _scope(scope),
                        _local_representation(claim.basis),
                        claim.date_event,
                        precision,
                    )
                )
    for provider in field_evidence_providers(report):
        for candidate in provider.candidates:
            if (
                report.audio is None
                and work_context is not None
                and not provider_candidate_represents_target_recording(
                    report, provider, candidate
                )
                and provider_candidate_work_identity_contradiction(
                    candidate, *work_context
                )
                is WorkIdentityContradiction.EXPLICIT
            ):
                continue
            if (
                report.audio is not None
                and not provider_candidate_represents_target_work(
                    report, provider, candidate
                )
            ):
                continue
            if work_only and not _supported_work_source(report, provider, candidate):
                continue
            if (
                report.audio is not None
                and not work_only
                and provider.authority == HARDCOVER_AUTHORITY
            ):
                continue
            for claim in candidate.claims:
                if (
                    claim.kind is ClaimKind.PUBLICATION_DATE
                    and claim.scope is scope
                    and claim.state is FieldState.VALID
                    and claim.value is not None
                    and claim.date_event is event
                    and type(claim.date_precision) is DatePrecision
                    and type(claim.date_lexical) is str
                    and publication_date_is_voting(
                        claim.date_lexical, claim.date_precision
                    )
                ):
                    values.append(
                        _Observed(
                            ProposalValue(ProposalValueKind.TEXT, claim.value),
                            (claim.reference,),
                            _provider_correlation(provider),
                            _scope(scope),
                            _provider_representation(provider, candidate),
                            claim.date_event,
                            claim.date_precision,
                        )
                    )
    return tuple(values)


def _publication_results(
    report: MetadataReport, targets: dict[TargetDestination, TargetField]
) -> dict[TargetDestination, ProposalResult]:
    date_target = targets[TargetDestination.PUBLISHED_DATE]
    year_target = targets[TargetDestination.PUBLISHED_YEAR]
    publication_values = _date_observations(report)
    direct_dates = tuple(
        _Observed(
            ProposalValue(
                ProposalValueKind.TEXT,
                str(value.value.value)[:10],
            ),
            value.references,
            value.correlation,
            value.scope,
            value.representation,
            value.date_event,
            DatePrecision.DAY,
        )
        for value in publication_values
        if (
            type(value.value.value) is str
            and value.date_precision
            in {
                DatePrecision.DAY,
                DatePrecision.TIMESTAMP,
            }
        )
    )
    month_dates = tuple(
        _Observed(
            ProposalValue(
                ProposalValueKind.TEXT,
                str(value.value.value)[:7],
            ),
            value.references,
            value.correlation,
            value.scope,
            value.representation,
            value.date_event,
            DatePrecision.MONTH,
        )
        for value in publication_values
        if (
            type(value.value.value) is str
            and value.date_precision
            in {
                DatePrecision.MONTH,
                DatePrecision.DAY,
                DatePrecision.TIMESTAMP,
            }
        )
    )
    years = tuple(
        _Observed(
            ProposalValue(ProposalValueKind.TEXT, str(value.value.value)[:4]),
            value.references,
            value.correlation,
            value.scope,
            value.representation,
            value.date_event,
            DatePrecision.YEAR,
        )
        for value in publication_values
    )
    recording_date_references = {
        claim.reference
        for provider in field_evidence_providers(report)
        for candidate in provider.candidates
        if provider_candidate_represents_target_recording(report, provider, candidate)
        for claim in candidate.claims
        if claim.kind is ClaimKind.PUBLICATION_DATE
    }
    dates = (
        publication_values
        if report.audio is not None
        or any(
            recording_date_references.intersection(value.references)
            for value in publication_values
        )
        else _strongest_independently_corroborated_date(
            publication_values,
            direct_dates,
            month_dates,
            years,
            frozenset(
                _provider_correlation(provider)
                for provider in field_evidence_providers(report)
                if provider.authority is not None
            ),
            _local_correlation(report),
        )
    )
    date_result = _evaluate(
        TargetDestination.PUBLISHED_DATE,
        date_target,
        _keeping_fuller_date(date_target, dates, publication_values),
        report,
    )
    year_result = ProposalResult(
        TargetDestination.PUBLISHED_YEAR,
        ProposalOutcome.INELIGIBLE,
        (),
        None,
        ("redundant_publication_context",),
    )
    if (
        date_result.selected_alternative_id is not None
        and year_target.state is TargetFieldState.VALUE
        and type(year_target.value) is str
    ):
        selected = next(
            value
            for value in date_result.alternatives
            if value.alternative_id == date_result.selected_alternative_id
        )
        if str(selected.value.value)[:4] != year_target.value:
            date_result = _unresolved(date_result, "date_year_conflict")
    return {
        TargetDestination.PUBLISHED_DATE: date_result,
        TargetDestination.PUBLISHED_YEAR: year_result,
    }


def _keeping_fuller_date(
    target: TargetField, dates: tuple[_Observed, ...], stated: tuple[_Observed, ...]
) -> tuple[_Observed, ...]:
    """State the library's own date where it agrees and is more exact (#2674).

    A year or month the sources agree on says nothing against the fuller date
    the library holds, so it preserves that date rather than replacing it. The
    library's date agrees only when nothing `stated` names another month or
    day, which the shared year in `dates` no longer shows.
    """
    held = (
        stated_calendar_date(target.value)
        if target.state is TargetFieldState.VALUE
        else None
    )
    if held is None:
        return dates
    text, precision = held
    if not all(
        _date_compatible_with_projection(value, text, precision) for value in stated
    ):
        return dates
    return tuple(
        replace(
            value,
            value=ProposalValue(ProposalValueKind.TEXT, text),
            date_precision=precision,
        )
        if type(value.value.value) is str and text.startswith(f"{value.value.value}-")
        else value
        for value in dates
    )


def _strongest_independently_corroborated_date(
    source: tuple[_Observed, ...],
    days: tuple[_Observed, ...],
    months: tuple[_Observed, ...],
    years: tuple[_Observed, ...],
    provider_authorities: frozenset[str],
    local_correlation: str,
) -> tuple[_Observed, ...]:
    possible: list[tuple[_Observed, ...]] = []
    for precision, observations, length in (
        (DatePrecision.DAY, days, 10),
        (DatePrecision.MONTH, months, 7),
        (DatePrecision.YEAR, years, 4),
    ):
        projected = {str(value.value.value)[:length] for value in observations}
        if len(projected) != 1:
            continue
        candidate = next(iter(projected))
        if not all(
            _date_compatible_with_projection(value, candidate, precision)
            for value in source
        ):
            continue
        correlations = {value.correlation for value in observations}
        if (
            local_correlation in correlations
            and len(correlations.intersection(provider_authorities)) >= 2
        ):
            possible.append(observations)
    return possible[0] if possible else ()


def _date_compatible_with_projection(
    observation: _Observed,
    candidate: str,
    precision: DatePrecision,
) -> bool:
    if (
        type(observation.value.value) is not str
        or type(observation.date_precision) is not DatePrecision
    ):
        return False
    shared_length = min(
        {
            DatePrecision.YEAR: 4,
            DatePrecision.MONTH: 7,
            DatePrecision.DAY: 10,
            DatePrecision.TIMESTAMP: 10,
        }[observation.date_precision],
        {
            DatePrecision.YEAR: 4,
            DatePrecision.MONTH: 7,
            DatePrecision.DAY: 10,
        }[precision],
    )
    return observation.value.value[:shared_length] == candidate[:shared_length]


def _undecodable_retained_alternatives(
    considered: tuple[CoverSource, ...],
    target: TargetField,
    decoded: dict[str, list[Any]],
) -> list[ProposalAlternative]:
    """The way back to a replaced original the decoder refused (#1362).

    It is named by its bytes' digest, the same form as an artifact id, which
    the guarded writer reads from the retained store. Like a decoded original
    it is offered only over a populated cover, and never when it is the
    current cover itself.
    """
    if target.state is not TargetFieldState.VALUE:
        return []
    current = {
        source.bytes_digest
        for source in considered
        if source.kind is CoverSourceKind.ABS
    }
    return [
        ProposalAlternative.create(
            ProposalValue(ProposalValueKind.COVER, "cover_" + source.original_digest),
            ProposalAssessment.REPLACES_TARGET,
            (source.source_id,),
            (_correlation("cover:" + source.kind.value),),
            ProposalScope.COVER,
        )
        for source in considered
        if source.kind is CoverSourceKind.RETAINED
        and source.artifact is None
        and source.original_digest is not None
        and source.original_digest not in current
        and source.original_digest not in decoded
    ]


def _considered_cover_sources(
    report: MetadataReport, target: TargetField
) -> tuple[CoverSource, ...] | None:
    """Return the cover sources this proposal considers, or None when withheld."""
    considered = report.cover_sources
    if report.file.format in AUDIO_FILE_FORMATS and not any(
        provider_candidate_represents_target_recording(report, provider, candidate)
        for provider in report.providers
        for candidate in provider.candidates
    ):
        # With no recording, only the covers the work route offers are
        # considered, beside the current cover itself (#1642).
        offered = _work_cover_sources(report, target)
        if not offered:
            return None
        # A work cover still pending keeps the gallery incomplete (#1642).
        considered = tuple(
            source
            for source in considered
            if source.kind in {CoverSourceKind.ABS, CoverSourceKind.RETAINED}
            or source in offered
            or (
                source.state
                not in {CoverSourceState.RETRIEVED, CoverSourceState.ABSENT}
                and _cover_bound_to_work_source(report, source)
            )
        )
    return considered


def _cover_alternatives(
    considered: tuple[CoverSource, ...], target: TargetField
) -> tuple[ProposalAlternative, ...]:
    """Group the retrieved cover sources into ordered proposal alternatives."""
    # A retained original is only ever a way back to a replaced cover: it is
    # offered over a populated cover and never fills an empty one (#1363, D2).
    retrieved = [
        source
        for source in considered
        if source.state is CoverSourceState.RETRIEVED
        and source.artifact is not None
        and (
            source.kind is not CoverSourceKind.RETAINED
            or target.state is TargetFieldState.VALUE
        )
    ]
    grouped: dict[str, list[Any]] = {}
    for source in retrieved:
        # `retrieved` was filtered on `source.artifact is not None`.
        grouped.setdefault(
            cast("CoverArtifact", source.artifact).original_digest, []
        ).append(source)
    alternatives: list[ProposalAlternative] = []
    for digest in sorted(grouped):
        sources = grouped[digest]
        artifact = sources[0].artifact
        if artifact is None:
            continue
        preserves = any(source.kind is CoverSourceKind.ABS for source in sources)
        assessment = (
            ProposalAssessment.PRESERVES_TARGET
            if target.state is TargetFieldState.VALUE and preserves
            else ProposalAssessment.FILLS_EMPTY
            if target.state is not TargetFieldState.VALUE
            else ProposalAssessment.REPLACES_TARGET
        )
        alternatives.append(
            ProposalAlternative.create(
                ProposalValue(ProposalValueKind.COVER, artifact.artifact_id),
                assessment,
                tuple(source.source_id for source in sources),
                tuple(
                    _correlation(
                        "cover:"
                        + (
                            source.provenance.provider
                            if source.provenance is not None
                            else source.kind.value
                        )
                    )
                    for source in sources
                ),
                ProposalScope.COVER,
            )
        )
    alternatives.extend(_undecodable_retained_alternatives(considered, target, grouped))
    return tuple(sorted(alternatives, key=lambda value: value.alternative_id))


def _cover_result(report: MetadataReport, target: TargetField) -> ProposalResult:
    considered = _considered_cover_sources(report, target)
    if considered is None:
        return ProposalResult(
            TargetDestination.COVER,
            ProposalOutcome.INELIGIBLE,
            (),
            None,
            ("audiobook_cover_withheld",),
        )
    ordered = _cover_alternatives(considered, target)
    if target.state in {
        TargetFieldState.UNLOADED,
        TargetFieldState.MALFORMED,
        TargetFieldState.OVERSIZED,
    }:
        return ProposalResult(
            TargetDestination.COVER,
            ProposalOutcome.INELIGIBLE,
            (),
            None,
            ("target_state_unusable",),
        )
    if target.state is TargetFieldState.VALUE:
        return _populated_cover_result(ordered)
    return _empty_cover_result(ordered, considered)


def _populated_cover_result(
    ordered: tuple[ProposalAlternative, ...],
) -> ProposalResult:
    """Decide a populated cover: keep, review, or defer the current one."""
    current = next(
        (
            value
            for value in ordered
            if value.assessment is ProposalAssessment.PRESERVES_TARGET
        ),
        None,
    )
    if current is not None:
        alternatives_for_review = tuple(
            value
            for value in ordered
            if value.assessment is not ProposalAssessment.PRESERVES_TARGET
        )
        if alternatives_for_review:
            return ProposalResult(
                TargetDestination.COVER,
                ProposalOutcome.UNRESOLVED_CHOICE,
                ordered,
                None,
                ("current_cover_verified", "owner_cover_choice_required"),
            )
        return ProposalResult(
            TargetDestination.COVER,
            ProposalOutcome.KEEP,
            (current,),
            None,
            ("current_cover_verified",),
        )
    candidates = tuple(
        value
        for value in ordered
        if value.assessment is not ProposalAssessment.PRESERVES_TARGET
    )
    if candidates:
        return ProposalResult(
            TargetDestination.COVER,
            ProposalOutcome.UNRESOLVED_CHOICE,
            candidates,
            None,
            (
                "current_cover_unavailable",
                "current_cover_unverified",
                "owner_cover_choice_required",
            ),
        )
    return ProposalResult(
        TargetDestination.COVER,
        ProposalOutcome.DEFER,
        (),
        None,
        ("current_cover_unverified",),
    )


def _empty_cover_result(
    ordered: tuple[ProposalAlternative, ...], considered: tuple[CoverSource, ...]
) -> ProposalResult:
    """Decide an empty cover: fill it, wait for the gallery, or ask the owner."""
    candidates = tuple(
        value
        for value in ordered
        if value.assessment is not ProposalAssessment.PRESERVES_TARGET
    )
    # A retained original never fills an empty cover, so one the decoder
    # refused leaves nothing pending.
    incomplete = any(
        source.kind not in {CoverSourceKind.ABS, CoverSourceKind.RETAINED}
        and source.state not in {CoverSourceState.RETRIEVED, CoverSourceState.ABSENT}
        for source in considered
    )
    if len(candidates) == 1 and not incomplete:
        return ProposalResult(
            TargetDestination.COVER,
            ProposalOutcome.PROPOSE_CHANGE,
            candidates,
            candidates[0].alternative_id,
            ("unique_safe_cover",),
        )
    if not candidates and not incomplete:
        return ProposalResult(
            TargetDestination.COVER,
            ProposalOutcome.INELIGIBLE,
            (),
            None,
            ("no_supported_evidence",),
        )
    if incomplete:
        if candidates:
            return ProposalResult(
                TargetDestination.COVER,
                ProposalOutcome.UNRESOLVED_CHOICE,
                candidates,
                None,
                ("cover_gallery_incomplete", "owner_cover_choice_required"),
            )
        return ProposalResult(
            TargetDestination.COVER,
            ProposalOutcome.DEFER,
            (),
            None,
            ("cover_gallery_incomplete",),
        )
    return ProposalResult(
        TargetDestination.COVER,
        ProposalOutcome.UNRESOLVED_CHOICE,
        candidates,
        None,
        ("competing_evidence",),
    )


def _evaluate(
    destination: TargetDestination,
    target: TargetField,
    observations: tuple[_Observed, ...],
    report: MetadataReport,
    dependencies: tuple[TargetDestination, ...] = (),
    level: LevelEvidence | None = None,
) -> ProposalResult:
    if (
        destination is TargetDestination.LANGUAGE
        and type(target.value) is str
        and language_is_unknown(target.value)
    ):
        target = TargetField(destination, TargetFieldState.MISSING)
    alternatives = _alternatives(destination, target, observations, report, level)
    if (
        destination is TargetDestination.LANGUAGE
        and target.state is TargetFieldState.VALUE
        and type(target.value) is str
        and len(alternatives) > 1
    ):
        # Beside another language, one that only respells the current value
        # is no choice of its own (#1496).
        alternatives = tuple(
            value
            for value in alternatives
            if value.assessment is not ProposalAssessment.REPLACES_TARGET
            or type(value.value.value) is not str
            or not language_outcomes_compatible(target.value, value.value.value)
        )
    if _language_respelling(destination, target, alternatives):
        return ProposalResult(
            destination,
            ProposalOutcome.PROPOSE_CHANGE,
            alternatives,
            alternatives[0].alternative_id,
            (LANGUAGE_DISPLAY_NAME_REASON,),
            dependencies,
        )
    contradicting = _language_sources_contradict(
        destination, target, observations, alternatives, report
    )
    if contradicting is not None:
        return ProposalResult(
            destination,
            ProposalOutcome.PROPOSE_CHANGE,
            (contradicting,),
            contradicting.alternative_id,
            (LANGUAGE_SOURCES_CONTRADICT_REASON,),
            dependencies,
        )
    if target.state in {
        TargetFieldState.UNLOADED,
        TargetFieldState.MALFORMED,
        TargetFieldState.OVERSIZED,
    }:
        return ProposalResult(
            destination,
            ProposalOutcome.INELIGIBLE,
            (),
            None,
            ("target_state_unusable",),
            dependencies,
        )
    if not alternatives:
        outcome = (
            ProposalOutcome.DEFER
            if target.state is TargetFieldState.VALUE
            else ProposalOutcome.INELIGIBLE
        )
        reason = (
            "no_positive_preservation_evidence"
            if outcome is ProposalOutcome.DEFER
            else "no_supported_evidence"
        )
        return ProposalResult(destination, outcome, (), None, (reason,), dependencies)
    if destination in {
        TargetDestination.LANGUAGE,
        TargetDestination.PUBLISHER,
    } and _field_policy_conflicts(destination, alternatives):
        return ProposalResult(
            destination,
            ProposalOutcome.UNRESOLVED_CHOICE,
            alternatives,
            None,
            ("field_policy_conflict",),
            dependencies,
        )
    if len(alternatives) != 1:
        if destination in {
            TargetDestination.LANGUAGE,
            TargetDestination.PUBLISHER,
        }:
            if target.state is TargetFieldState.VALUE and any(
                value.assessment is ProposalAssessment.PRESERVES_TARGET
                for value in alternatives
            ):
                return ProposalResult(
                    destination,
                    ProposalOutcome.KEEP,
                    alternatives,
                    None,
                    ("field_policy_preservation",),
                    dependencies,
                )
            return ProposalResult(
                destination,
                ProposalOutcome.ACCEPTABLE_CHOICE,
                alternatives,
                None,
                ("field_policy_acceptable_choice",),
                dependencies,
            )
        return ProposalResult(
            destination,
            ProposalOutcome.UNRESOLVED_CHOICE,
            alternatives,
            None,
            ("competing_evidence",),
            dependencies,
        )
    alternative = alternatives[0]
    if alternative.assessment is ProposalAssessment.PRESERVES_TARGET:
        reason = (
            "field_policy_preservation"
            if destination is TargetDestination.LANGUAGE
            else "positive_preservation_evidence"
        )
        return ProposalResult(
            destination,
            ProposalOutcome.KEEP,
            alternatives,
            None,
            (reason,),
            dependencies,
        )
    subjective = destination in {
        TargetDestination.GENRES,
        TargetDestination.TAGS,
        TargetDestination.DESCRIPTION,
    }
    # An identifier that is not a valid one is decided as an empty field is,
    # its alternatives still replacing it (#2429).
    if target.state is TargetFieldState.VALUE and not malformed_identifier(target):
        if subjective:
            return ProposalResult(
                destination,
                ProposalOutcome.UNRESOLVED_CHOICE,
                alternatives,
                None,
                ("populated_subjective_field",),
                dependencies,
            )
        if alternative.scope is ProposalScope.WORK and destination in {
            TargetDestination.PUBLISHED_DATE,
            TargetDestination.PUBLISHED_YEAR,
        }:
            return ProposalResult(
                destination,
                ProposalOutcome.UNRESOLVED_CHOICE,
                alternatives,
                None,
                ("work_publication_cannot_replace",),
                dependencies,
            )
        if len(alternative.correlations) < 2:
            return ProposalResult(
                destination,
                ProposalOutcome.UNRESOLVED_CHOICE,
                alternatives,
                None,
                ("insufficient_independent_corroboration",),
                dependencies,
            )
    return ProposalResult(
        destination,
        ProposalOutcome.PROPOSE_CHANGE,
        alternatives,
        alternative.alternative_id,
        (
            "explicit_author_corroborates_untyped_creator"
            if destination is TargetDestination.AUTHORS
            and any(
                observed.corroborated_untyped_creator
                and set(observed.references) <= set(alternative.evidence_references)
                for observed in observations
            )
            else "unique_typed_candidate",
        ),
        dependencies,
    )


def select_language_representation(
    report: MetadataReport, candidate: ProposalAlternative, option: str
) -> str | None:
    """Return the value an elected language alternative writes (#1314).

    The alternative already states its class's canonical display name, or
    the form its own evidence admitted when the table cannot name the class.
    It is returned only while every one of its sources still states that
    class, so a value is never borrowed from unrelated evidence.
    """
    if option != "display_name" or type(candidate.value.value) is not str:
        return None
    identity = language_equivalence_class(candidate.value.value)
    if identity is None:
        return None
    references = set(candidate.evidence_references)
    observations = tuple(
        value
        for value in _observations(report, TargetDestination.LANGUAGE)
        if set(value.references) <= references
    )
    if not references or references != {
        reference for value in observations for reference in value.references
    }:
        return None
    if any(
        type(value.value.value) is not str
        or language_equivalence_class(value.value.value) != identity
        for value in observations
    ):
        return None
    name = language_canonical_name(candidate.value.value)
    if name is not None:
        return name
    # Only a canonical spelling is ever written; `EN-SHUI` is read, never
    # stated (#2251).
    value = candidate.value.value
    return value if language_canonical_tag(value) == value else None


def _field_policy_accepts_all(
    destination: TargetDestination,
    alternatives: tuple[ProposalAlternative, ...],
) -> bool:
    values = tuple(
        value.value.value
        for value in alternatives
        if value.value.kind is ProposalValueKind.TEXT and type(value.value.value) is str
    )
    if len(values) != len(alternatives):
        return False
    if destination is TargetDestination.PUBLISHER:
        return all(publisher_statement_valid(value) for value in values)
    if destination is TargetDestination.LANGUAGE:
        return all(language_identity(value) is not None for value in values) and all(
            language_outcomes_compatible(left, right)
            for index, left in enumerate(values)
            for right in values[index + 1 :]
        )
    return False


def _language_respelling(
    destination: TargetDestination,
    target: TargetField,
    alternatives: tuple[ProposalAlternative, ...],
) -> bool:
    """A current language the sole alternative only spells differently (#1314)."""
    return (
        destination is TargetDestination.LANGUAGE
        and target.state is TargetFieldState.VALUE
        and type(target.value) is str
        and len(alternatives) == 1
        and alternatives[0].assessment is ProposalAssessment.REPLACES_TARGET
        and type(alternatives[0].value.value) is str
        and language_outcomes_compatible(target.value, alternatives[0].value.value)
    )


def _language_sources_contradict(
    destination: TargetDestination,
    target: TargetField,
    observations: tuple[_Observed, ...],
    alternatives: tuple[ProposalAlternative, ...],
    report: MetadataReport,
) -> ProposalAlternative | None:
    """The language a book's sources state in place of its current one (#2256).

    Every source that states a language names this one, and at least two
    independent sources do so on a record the book's own ISBN reached that
    names this book's title and author. A record that leaves either open is no
    witness: it may be the original edition of a translation carrying its ISBN.
    The observations are read rather than the
    alternatives, because one that only respells the current value is no longer
    an alternative here. The file's own package stating the current language does
    not count for it, because Audiobookshelf read the current value there.
    """
    if (
        destination is not TargetDestination.LANGUAGE
        or target.state is not TargetFieldState.VALUE
        or type(target.value) is not str
        or (current := language_equivalence_class(target.value)) is None
    ):
        return None
    local = _local_correlation(report)
    stated: dict[bool, set[tuple[str, str | None] | None]] = {True: set(), False: set()}
    for observed in observations:
        stated[observed.correlation == local].add(
            language_equivalence_class(cast("str", observed.value.value))
        )
    if len(stated[False]) != 1:
        return None
    (named,) = stated[False]
    if (
        named is None
        or not languages_exclude(named[0], current[0])
        or stated[True] - {named, current}
    ):
        return None
    context = report_work_identity_context(report)
    claims: list[LocalClaim | ProviderClaim] = [*report.local_claims]
    for provider in field_evidence_providers(report):
        for candidate in provider.candidates:
            claims.extend(candidate.claims)
    # A value nobody can read, the file's own included, may name a third.
    unreadable = any(
        claim.kind is ClaimKind.LANGUAGE
        and claim.scope is ClaimScope.EDITION
        and claim.state not in {FieldState.VALID, FieldState.ABSENT}
        for claim in claims
    )
    if context is None or unreadable:
        return None
    # An edition link names the book's own ISBN; the file's may be another's.
    linked = _edition_link_stands(report)
    # An audiobook's witness is a record confirmed for its recording, and
    # Audnexus repeats Audible's (#2992).
    witnesses = {
        _provider_correlation(provider)
        if report.audio is None
        else ONE_WITNESS.get(provider.authority or "", provider.authority)
        for provider in field_evidence_providers(report)
        for candidate in provider.candidates
        if any(
            claim.kind is ClaimKind.LANGUAGE
            and claim.scope is ClaimScope.EDITION
            and claim.state is FieldState.VALID
            # A record stating "undetermined" names no language.
            and type(claim.value) is str
            and language_equivalence_class(claim.value) == named
            for claim in candidate.claims
        )
        and (
            provider_candidate_represents_target_recording(report, provider, candidate)
            if report.audio is not None
            else owner_link_holds(report, provider.provider, candidate)
            if linked
            else _accepted_provider_manifestation_anchor(
                report, provider.provider, candidate
            )
        )
        and provider_candidate_work_identity_contradiction(candidate, *context)
        is WorkIdentityContradiction.NOT_CONTRADICTED
    }
    if len(witnesses) < 2:
        return None
    return next(
        (
            value
            for value in alternatives
            if type(value.value.value) is str
            and language_equivalence_class(value.value.value) == named
        ),
        None,
    )


def _field_policy_conflicts(
    destination: TargetDestination,
    alternatives: tuple[ProposalAlternative, ...],
) -> bool:
    return not _field_policy_accepts_all(destination, alternatives) or (
        destination is TargetDestination.LANGUAGE
        and any(
            value.assessment is ProposalAssessment.REPLACES_TARGET
            for value in alternatives
        )
    )


def _series_in_current_order(
    destination: TargetDestination,
    target: TargetField,
    proposal_value: ProposalValue,
    proposal_values: tuple[ProposalValue, ...],
) -> tuple[ProposalValue, bool]:
    """The series alternative in the current order, and whether it moved."""
    if (
        destination is TargetDestination.SERIES
        and target.state is TargetFieldState.VALUE
        and type(target.value) is tuple
        and _series_memberships(target.value)
        == _series_memberships(proposal_value.value)
    ):
        # A list that holds the current memberships in another order
        # names the same series, so it is offered in the current order,
        # each membership as a source spells it: a source that reorders
        # its list between reads never reopens a written series (#2364).
        # Every grouped list is put in that order before one is taken, so
        # which source reordered never decides the spelling. A membership
        # takes its own spelling first and otherwise the least equivalent
        # one left, so two spellings of one series never swap places.
        current_series = cast("tuple[TargetSeries, ...]", target.value)
        in_current_order: list[ProposalValue] = []
        for listed in proposal_values:
            offered = list(cast("tuple[TargetSeries, ...]", listed.value))
            ordered: list[TargetSeries | None] = [None] * len(current_series)
            for index, current in enumerate(current_series):
                if current in offered:
                    offered.remove(current)
                    ordered[index] = current
            for index, current in enumerate(current_series):
                if ordered[index] is None:
                    match = min(
                        (
                            item
                            for item in offered
                            if _series_order((item,)) == _series_order((current,))
                        ),
                        key=lambda item: (item.name, item.sequence or ""),
                    )
                    offered.remove(match)
                    ordered[index] = match
            in_current_order.append(
                ProposalValue(
                    ProposalValueKind.SERIES,
                    tuple(item for item in ordered if item is not None),
                )
            )
        reordered = min(
            in_current_order, key=lambda listed: canonical_json(listed.to_data())
        )
        return reordered, reordered != proposal_value
    return proposal_value, False


def _respelled_people(
    destination: TargetDestination,
    target: TargetField,
    proposal_value: ProposalValue,
    values: list[_Observed],
    report: MetadataReport,
) -> tuple[ProposalValue, bool]:
    """The value one authors or narrators alternative states, and whether it
    was respelled to the target's own: a stored listed translator kept
    (#1878), an incumbent spelling (#1283), the order Audiobookshelf keeps
    (#1252, #2880) or a
    producer-credited author's stored credit (#1880).
    """
    respelled = False
    kept = _stored_translators_kept(destination, target, proposal_value, values, report)
    if kept is not None:
        proposal_value = kept
        respelled = True
    if (
        destination in {TargetDestination.AUTHORS, TargetDestination.NARRATORS}
        and target.state is TargetFieldState.VALUE
        and type(target.value) is tuple
        and type(proposal_value.value) is tuple
    ):
        # A candidate that only strips a current member's marks names the
        # same people less exactly, so it states the current spelling and
        # preserves it. Any other candidate keeps its own value; one that
        # strips a mark is never automatic (#1283).
        spellings = _value(
            destination,
            _incumbent_spellings(
                cast("tuple[str, ...]", target.value),
                cast("tuple[str, ...]", proposal_value.value),
            ),
        )
        if spellings != proposal_value and (
            _matches(destination, target.value, spellings)
            or (
                destination is TargetDestination.AUTHORS
                and creator_list_reordered(target.value, spellings.value)
            )
        ):
            proposal_value = spellings
            respelled = True
    if (
        destination is TargetDestination.AUTHORS
        and target.state is TargetFieldState.VALUE
        and type(proposal_value.value) is tuple
        and (
            ordered := audiobookshelf_author_order(
                target.value, cast("tuple[str, ...]", proposal_value.value)
            )
        )
        != proposal_value.value
    ):
        # Audiobookshelf keeps a book's authors in their order and adds new
        # names after them, so the alternative states that order (#2880). The
        # same authors in another order then preserve the field, and are one
        # alternative with any source that names them in its order (#1252,
        # #2074).
        proposal_value = _value(destination, ordered)
        respelled = True
    if (
        destination is TargetDestination.AUTHORS
        and target.state is TargetFieldState.VALUE
        and type(target.value) is tuple
        and all(type(value) is str for value in target.value)
        and type(proposal_value.value) is tuple
        and (
            folded := tuple(
                comparison_author(value)
                for value in cast("tuple[str, ...]", target.value)
            )
        )
        != target.value
        and (
            folded_spellings := _value(
                destination,
                _incumbent_spellings(
                    folded, cast("tuple[str, ...]", proposal_value.value)
                ),
            )
        )
        is not None
        and (
            _matches(destination, folded, folded_spellings)
            or (
                report.audio is not None
                and creator_list_reordered(folded, folded_spellings.value)
            )
        )
    ):
        # Admission compares a producer-credited author by the name
        # before the suffix, but the record keeps the stored credit: a
        # candidate naming only that name states the stored value and
        # preserves it, so no write strips the suffix (#1880).
        proposal_value = _value(
            destination, tuple(cast("tuple[str, ...]", target.value))
        )
        respelled = True
    return proposal_value, respelled


def _title_spelling(values: Sequence[_Observed]) -> ProposalValue:
    """The spelling one title is offered in, of all that its evidence gives.

    The article belongs to the title as read, so a form that carries it is the
    title; the bare form is never offered (#1496). Of spellings that differ
    only by small and capital letters the one most distinct sources give
    stands, a tie going to one that uses both; a title all in capitals stands
    only when nothing spells it otherwise (#2728).
    """
    spelled: dict[str, tuple[ProposalValue, set[str]]] = {}
    for value in values:
        title = cast("str", value.value.value)
        spelled.setdefault(title, (value.value, set()))[1].add(value.correlation)
    titles = [title for title in spelled if title_has_leading_article(title)]
    titles = titles or list(spelled)
    titles = [title for title in titles if title_single_case(title) != "Lu"] or titles

    def order(title: str) -> str:
        return canonical_json(spelled[title][0].to_data())

    first = min(titles, key=order).casefold()
    chosen = min(
        (title for title in titles if title.casefold() == first),
        key=lambda title: (
            -len(spelled[title][1]),
            single_case(title) is not None,
            order(title),
        ),
    )
    return spelled[chosen][0]


def _alternatives(
    destination: TargetDestination,
    target: TargetField,
    observations: tuple[_Observed, ...],
    report: MetadataReport,
    level: LevelEvidence | None = None,
) -> tuple[ProposalAlternative, ...]:
    grouped: dict[
        tuple[
            str,
            ProposalScope,
            DateEvent | None,
            DatePrecision | None,
        ],
        list[_Observed],
    ] = {}
    for value in observations:
        # A value that states the library's own another way counts with those
        # that state it as it is (#2790).
        read = value.value
        if target.state is TargetFieldState.VALUE:
            own = with_library_spelling(destination, target.value, read.value)
            if own != read.value:
                read = _value(destination, cast("str | tuple[str, ...]", own))
        grouped.setdefault(
            (
                _observation_key(destination, read),
                value.scope,
                value.date_event,
                value.date_precision,
            ),
            [],
        ).append(value)
    if destination is TargetDestination.TITLE:
        grouped = _merge_dropped_article_groups(grouped)
    entries: list[tuple[ProposalValue, ProposalAssessment, list[_Observed], bool]] = []
    for key in sorted(
        grouped,
        key=lambda item: (
            item[0],
            item[1].value,
            "" if item[2] is None else item[2].value,
            "" if item[3] is None else item[3].value,
        ),
    ):
        values = grouped[key]
        proposal_values = tuple(value.value for value in values)
        if destination is TargetDestination.DESCRIPTION:
            ordinary_provider_values = _ordinary_description_values(
                report, values, level
            )
            if ordinary_provider_values:
                proposal_values = ordinary_provider_values
        if destination is TargetDestination.ISBN:
            isbn13_values = tuple(
                value
                for value in proposal_values
                if type(value.value) is str and isbn_family(value.value) == value.value
            )
            if isbn13_values:
                proposal_values = isbn13_values
        proposal_value = (
            _title_spelling(values)
            if destination is TargetDestination.TITLE
            else min(proposal_values, key=lambda value: canonical_json(value.to_data()))
        )
        article_kept = False
        if (
            destination is TargetDestination.TITLE
            and (own := _library_article_title(target, proposal_value)) is not None
            and (
                _matches(destination, target.value, _value(destination, own))
                or not _states_an_article(proposal_value, grouped.values())
            )
        ):
            # Only the current title carries the article, so its form stands
            # for the bare one (#1496).
            proposal_value = _value(destination, own)
            article_kept = True
        if destination is TargetDestination.SERIES:
            # One list in several orders keeps the order the most distinct
            # sources give (#2216).
            sources: dict[tuple[tuple[str, str | None], ...], set[str]] = {}
            for value in values:
                sources.setdefault(_series_order(value.value.value), set()).add(
                    value.correlation
                )
            proposal_value = min(
                proposal_values,
                key=lambda value: (
                    -len(sources[_series_order(value.value)]),
                    canonical_json(value.to_data()),
                ),
            )
        proposal_value, respelled = _series_in_current_order(
            destination, target, proposal_value, proposal_values
        )
        proposal_value, people_respelled = _respelled_people(
            destination, target, proposal_value, values, report
        )
        respelled = respelled or people_respelled or article_kept
        if target.state is TargetFieldState.VALUE:
            kept = with_library_spelling(
                destination, target.value, proposal_value.value
            )
            if destination is TargetDestination.AUTHORS and type(kept) is tuple:
                # A name now in the library's spelling is one the book has,
                # so it takes its place in Audiobookshelf's order (#2880).
                kept = audiobookshelf_author_order(
                    target.value, cast("tuple[str, ...]", kept)
                )
            if kept != proposal_value.value:
                proposal_value = _value(
                    destination, cast("str | tuple[str, ...]", kept)
                )
                respelled = True
        if (
            destination is TargetDestination.LANGUAGE
            and type(proposal_value.value) is str
            and (name := language_canonical_name(proposal_value.value)) is not None
        ):
            # Every grouped form names one class, so the alternative states
            # the class's canonical display name (#1314). Only that exact
            # spelling preserves a current value; another spelling of the
            # same class is a respelling, decided like a fill (#1496).
            proposal_value = ProposalValue(ProposalValueKind.TEXT, name)
            preserves = target.state is TargetFieldState.VALUE and _stored_as(
                target.value, name
            )
        elif (
            destination is TargetDestination.LANGUAGE
            and type(proposal_value.value) is str
            and (tag := language_canonical_tag(proposal_value.value)) is not None
        ):
            # A class with no display name states its tag in canonical case,
            # whichever case the evidence used (#2251).
            proposal_value = ProposalValue(ProposalValueKind.TEXT, tag)
            preserves = target.state is TargetFieldState.VALUE and _stored_as(
                target.value, tag
            )
        else:
            preserves = target.state is TargetFieldState.VALUE and _matches(
                destination, target.value, proposal_value
            )
        if preserves:
            assessment = ProposalAssessment.PRESERVES_TARGET
        elif target.state is TargetFieldState.VALUE:
            assessment = ProposalAssessment.REPLACES_TARGET
        else:
            assessment = ProposalAssessment.FILLS_EMPTY
        entries.append((proposal_value, assessment, values, respelled))
    # A respelled or reordered preservation states a value another group may
    # already hold; equal values are one alternative carrying both groups'
    # evidence.
    respelled_keys = {
        _entry_key(value, values)
        for value, _, values, respelled in entries
        if respelled
    }
    merged: dict[tuple[object, ...], int] = {}
    combined: list[tuple[ProposalValue, ProposalAssessment, list[_Observed]]] = []
    for proposal_value, assessment, values, _ in entries:
        entry_key = _entry_key(proposal_value, values)
        if entry_key in respelled_keys and entry_key in merged:
            combined[merged[entry_key]][2].extend(values)
            continue
        merged[entry_key] = len(combined)
        combined.append((proposal_value, assessment, list(values)))
    alternatives = [
        ProposalAlternative.create(
            proposal_value,
            assessment,
            tuple(reference for value in values for reference in value.references),
            tuple(value.correlation for value in values),
            values[0].scope,
            values[0].date_event,
            values[0].date_precision,
        )
        for proposal_value, assessment, values in combined
    ]
    return tuple(sorted(alternatives, key=lambda value: value.alternative_id))


def _name_words(value: str) -> frozenset[str]:
    """The words of one creator name, compared as creator names are."""
    return frozenset(re.findall(r"\w+", creator_comparison_key(value)))


def _stored_translators_kept(
    destination: TargetDestination,
    target: TargetField,
    proposal_value: ProposalValue,
    values: list[_Observed],
    report: MetadataReport,
) -> ProposalValue | None:
    """The authors alternative with every stored listed translator kept (#1878).

    Audible and Audnexus list a translator inside a product's authors, and
    that credit is a translator claim, not an author. A stored author whom
    the products behind one alternative credit that way, and whom the
    alternative does not name, is added back after its authors in stored
    order, so the alternative never removes them (accepted 2026-12-24);
    `None` when none is. A stored author is that translator when it holds
    every word of the translator's name, whatever else it says: "Name -
    translator", "Name (Translator)" or an inverted "Surname, Given" all
    stay. Keeping is the safe side, so a wider match only keeps more.
    """
    if (
        destination is not TargetDestination.AUTHORS
        or report.audio is None
        or target.state is not TargetFieldState.VALUE
        or type(target.value) is not tuple
        or not all(type(value) is str for value in target.value)
        or type(proposal_value.value) is not tuple
    ):
        return None
    references = {reference for value in values for reference in value.references}
    translators = {
        _name_words(claim.value)
        for provider in report.providers
        for candidate in provider.candidates
        if any(claim.reference in references for claim in candidate.claims)
        for claim in candidate.claims
        if claim.listed_credit is not None and claim.value is not None
    }
    named = {
        creator_comparison_key(value)
        for value in cast("tuple[str, ...]", proposal_value.value)
    }
    missing = tuple(
        value
        for value in cast("tuple[str, ...]", target.value)
        if any(words and words <= _name_words(value) for words in translators)
        and creator_comparison_key(value) not in named
    )
    if not missing:
        return None
    return _value(
        destination, (*cast("tuple[str, ...]", proposal_value.value), *missing)
    )


def _entry_key(value: ProposalValue, values: list[_Observed]) -> tuple[object, ...]:
    return (
        canonical_json(value.to_data()),
        values[0].scope,
        values[0].date_event,
        values[0].date_precision,
    )


def _value(
    destination: TargetDestination, value: str | tuple[str, ...]
) -> ProposalValue:
    if type(value) is tuple:
        normalized = tuple(normalize_title(item) for item in value)
        return ProposalValue(ProposalValueKind.LIST, normalized)
    # The tuple branch above returned, so only the `str` half of the parameter
    # union reaches here.
    if destination in {
        TargetDestination.TITLE,
        TargetDestination.SUBTITLE,
    }:
        value = normalize_title(cast("str", value))
    elif destination is TargetDestination.ASIN:
        value = cast("str", value).upper()
    return ProposalValue(ProposalValueKind.TEXT, value)


def _matches(
    destination: TargetDestination,
    target: object,
    candidate: ProposalValue,
) -> bool:
    if destination is TargetDestination.SERIES:
        return _series_values_match(target, candidate.value)
    return values_match(destination, target, candidate.value)


def _series_values_match(target: object, candidate: object) -> bool:
    if type(target) is not tuple or type(candidate) is not tuple:
        return False
    return _series_order(target) == _series_order(candidate)


def _series_order(value: object) -> tuple[tuple[str, str | None], ...]:
    """One series list's memberships as compared, in its own order."""
    return tuple(
        (series_name_equivalence_key(item.name), item.sequence)
        for item in cast("tuple[TargetSeries, ...]", value)
    )


def _series_memberships(value: object) -> tuple[tuple[str, str | None], ...]:
    """One series list's memberships as compared, whatever their order."""
    return tuple(
        sorted(
            _series_order(value),
            key=lambda item: (item[0], item[1] is not None, item[1] or ""),
        )
    )


def _comparison(destination: TargetDestination, value: str) -> str:
    return canonical_text(destination, value)


def _title_article_fold(value: ProposalValue) -> tuple[str, str | None] | None:
    """Split one title's comparison form into its article-free rest and article."""
    if type(value.value) is not str:
        return None
    first, _, rest = _comparison(TargetDestination.TITLE, value.value).partition(" ")
    if first in {"the", "a", "an"} and rest:
        return rest, first
    return _comparison(TargetDestination.TITLE, value.value), None


_GroupKey = tuple[str, "ProposalScope", "DateEvent | None", "DatePrecision | None"]


def _dropped_article_alternative(
    alternatives: tuple[ProposalAlternative, ...], observation: _Observed
) -> ProposalAlternative | None:
    """Find the one article-form alternative a bare title observation joined."""
    fold = _title_article_fold(observation.value)
    if fold is None or fold[1] is not None:
        return None
    matches = [
        alternative
        for alternative in alternatives
        if alternative.scope is observation.scope
        and (other := _title_article_fold(alternative.value)) is not None
        and other[0] == fold[0]
        and other[1] is not None
    ]
    return matches[0] if len(matches) == 1 else None


def _merge_dropped_article_groups(
    grouped: dict[_GroupKey, list[_Observed]],
) -> dict[_GroupKey, list[_Observed]]:
    """Join a bare title's group to the one article form it drops (#1496).

    A title that leads with a different article is a different title, so a
    bare form beside two article forms stays its own value.
    """
    folds: dict[tuple[object, ...], dict[str | None, list[_GroupKey]]] = {}
    for key, values in grouped.items():
        fold = _title_article_fold(values[0].value)
        if fold is not None:
            folds.setdefault((fold[0], *key[1:]), {}).setdefault(fold[1], []).append(
                key
            )
    merged = dict(grouped)
    for forms in folds.values():
        articles = [article for article in forms if article is not None]
        if None not in forms or len(articles) != 1 or len(forms[articles[0]]) != 1:
            continue
        (article_key,) = forms[articles[0]]
        for bare_key in forms[None]:
            merged[article_key] = [*merged[article_key], *merged.pop(bare_key)]
    return merged


def _observation_key(destination: TargetDestination, value: ProposalValue) -> str:
    # `ProposalValue.__post_init__` binds each kind to its value shape: a tuple
    # value is TargetSeries for the SERIES destination and str everywhere else.
    if destination is TargetDestination.SERIES:
        # The same memberships in another order are the same list (#2216).
        normalized: object = _series_memberships(value.value)
    elif type(value.value) is tuple:
        normalized = tuple(
            _comparison(destination, item)
            for item in cast("tuple[str, ...]", value.value)
        )
    elif destination is TargetDestination.LANGUAGE and type(value.value) is str:
        normalized = language_equivalence_class(value.value) or value.value
    elif destination is TargetDestination.PUBLISHER and type(value.value) is str:
        normalized = value.value
    elif destination is TargetDestination.ISBN and type(value.value) is str:
        normalized = isbn_family(value.value) or value.value
    elif type(value.value) is str:
        normalized = _comparison(destination, value.value)
    else:
        normalized = value.value
    return canonical_json({"kind": value.kind.value, "value": normalized})


def series_name_equivalence_key(value: str) -> str:
    """Collapse only the recorded display decorations for series election."""
    words = _comparison(TargetDestination.SERIES, value).split()
    if len(words) > 1 and words[:1] == ["the"]:
        words = words[1:]
    if len(words) > 1 and words[-1:] in (["trilogy"], ["series"]):
        words = words[:-1]
    return " ".join(words)


_TRAILING_SERIES_POSITION = re.compile(
    r"[\t\n\r\f\v ,:-]*(?:(?:book|volume|vol\.?|part|no\.?)[\t\n\r\f\v ]*)?#?"
    r"[\t\n\r\f\v ]*[0-9]{1,3}(?:\.[0-9]{1,2})?[\t\n\r\f\v \u00ad\u061c\u200c-\u200f\u2060\ufeff]*$",
    re.IGNORECASE,
)


def case_series_names(report: MetadataReport, proposal: ProposalSet) -> tuple[str, ...]:
    """Every series name one case states: the target's, its sources' and its
    series alternatives', which is the evidence a series-restating subtitle is
    read by (#1616). A subtitle alternative never names one here, so one
    subtitle alternative cannot withhold another."""
    return _stated_series_names(report) + tuple(
        member.name
        for result in proposal.decision_results
        if result.destination is TargetDestination.SERIES
        for alternative in result.alternatives
        for member in cast("tuple[TargetSeries, ...]", alternative.value.value)
    )


def strip_series_names(
    report: MetadataReport, proposal: ProposalSet
) -> tuple[str, ...]:
    """The series names a title strip is read by: the case's, and the name of
    each subtitle alternative the closed series grammar reads as a label
    ("Saga" from "Saga, Book 4"), so a case whose only series evidence is
    that label still names it (#1616). Only subtitle alternatives name one."""
    labelled = (
        series_label_name(alternative.value.value)
        for result in proposal.results
        if result.destination is TargetDestination.SUBTITLE
        for alternative in result.alternatives
        if type(alternative.value.value) is str
        and series_label_segment(alternative.value.value)
    )
    return case_series_names(report, proposal) + tuple(
        name for name in labelled if name
    )


# An underscore then a space stands for a colon in some catalogue titles
# ("Title_ A Saga Novel") and splits parts like one (#1616).
_TITLE_PART_BOUNDARY = re.compile(r"[()\[\]]|:|_ | [-–—] |[,;]")
# What parts one label from another; a comma stands inside one ("Saga, Book 4").
_LABEL_BOUNDARY = re.compile(r"[()\[\]]|:|_ | [-–—] ")
# Closing words a title may leave off a series name.
_SERIES_KIND_WORDS = frozenset(
    "chronicles cycle mysteries novels saga sequence series trilogy".split()
)
# Words a label may add to the series name it gives.
_LABEL_WORDS = _SERIES_KIND_WORDS | frozenset(
    "a adventure an in mystery novel novella of story tale the thriller".split()
)
_TITLE_ENCLOSURE = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]")


def _part_key(text: str, key: Callable[[str], str]) -> str | None:
    """Key one part of a valid title, or None when the part is blank or unkeyable."""
    if not text.strip():
        return None
    try:
        return key(text)
    except ReportValueError:
        return None


def _label_keys(series_names: Iterable[str]) -> set[str]:
    """The keys a label's words are read by: each series name, and the name less
    a closing "Saga", "Cycle" or the like, which a title may leave out (#3086).
    One word alone is no name: "Saltmarsh" is not "Saltmarsh Chronicles"."""
    keys: set[str] = set()
    for name in series_names:
        if key := _part_key(name, series_name_equivalence_key):
            keys.add(key)
            words = key.split()
            if len(words) > 2 and words[-1] in _SERIES_KIND_WORDS:
                keys.add(" ".join(words[:-1]))
    return keys


def _numbers_a_volume(part: str) -> bool:
    """Whether title text is a volume number and no more ("03", "3/3", "Book
    Three"), or numbers a series it names ("Tide Cycle Book Three")."""
    if not volume_numbers_and_name(part)[0]:
        return False
    numbered = numbered_series(part.strip())
    return only_numbers_a_volume(part) or (numbered is not None and numbered[1])


def _series_label_text(segment: str, keys: set[str], seen: dict[str, bool]) -> bool:
    """Whether removed title text is, or holds, a series label.

    It does when it, its enclosure-free form, an enclosure's content or any one
    part between separators and enclosures reads as a label by the closed
    series grammar or ends in another language's position
    (`other_language_position`), is a volume number or numbers a series
    (`_numbers_a_volume`), or names a case series less any trailing position, or when
    its words hold a case series name's words as one contiguous run. `seen`
    holds one call's verdict per part, so a part repeated across many removed
    texts of a crafted title is read once.
    """
    parts = [
        segment,
        _TITLE_ENCLOSURE.sub(" ", segment),
        *(inner or other for inner, other in _TITLE_ENCLOSURE.findall(segment)),
        *_TITLE_PART_BOUNDARY.split(segment),
    ]
    for part in parts:
        if part not in seen:
            seen[part] = bool(part.strip()) and (
                series_label_segment(part)
                or other_language_position(part)
                or _numbers_a_volume(part)
                or (
                    bool(keys)
                    and _part_key(
                        # One space at a time: the pattern is slow on a run.
                        _TRAILING_SERIES_POSITION.sub("", " ".join(part.split())),
                        series_name_equivalence_key,
                    )
                    in keys
                )
            )
        if seen[part]:
            return True
    if not keys:
        return False
    folded = _part_key(
        segment, lambda text: _comparison(TargetDestination.SERIES, text)
    )
    words = re.findall(r"\w+", folded or "")
    return any(
        words[index : index + len(run)] == run
        for run in (re.findall(r"\w+", key) for key in keys)
        if run
        for index in range(len(words) - len(run) + 1)
    )


def _title_runs(current: str, wanted: frozenset[str]) -> Iterator[tuple[str, str, str]]:
    """Each contiguous run of a title's segments that reads as a wanted title.

    A run comes with the text before it and the text after it, in order of its
    first then last segment. It stops growing once its normalized text outgrows
    the longest wanted key, so keying stays near linear in the breaks of a
    crafted title.
    """
    longest = max(map(len, wanted))
    # Each break is the span a segment boundary drops: a separator itself, or
    # nothing before an opening and after a closing enclosure mark.
    breaks = [
        (0, 0),
        *(
            (boundary.start(), boundary.start())
            if boundary.group() in "(["
            else (boundary.end(), boundary.end())
            if boundary.group() in ")]"
            else boundary.span()
            for boundary in _TITLE_PART_BOUNDARY.finditer(current)
        ),
        (len(current), len(current)),
    ]
    for first in range(len(breaks) - 1):
        for last in range(first + 1, len(breaks)):
            run = current[breaks[first][1] : breaks[last][0]]
            # The key drops format characters, so they never count here (#2515).
            # Past that, normalization and casefolding never shorten a run, and
            # extending it never shortens it either, so a longer run cannot match.
            shown = unicodedata.normalize("NFC", without_format_characters(run))
            if len(" ".join(shown.split())) > longest:
                break
            if _part_key(run, title_identity_key) in wanted:
                yield current[: breaks[first][0]], run, current[breaks[last][1] :]


def _states_an_article(
    bare: ProposalValue, groups: Iterable[Sequence[_Observed]]
) -> bool:
    """Whether any source states a bare title with an article."""
    rest = _title_article_fold(bare)
    return rest is not None and any(
        (fold := _title_article_fold(values[0].value)) is not None
        and fold[1] is not None
        and fold[0] == rest[0]
        for values in groups
    )


def _library_article_title(target: TargetField, bare: ProposalValue) -> str | None:
    """The current title's own form of a bare title, when only it has an article.

    The current title may carry the article alone or beside other text, such as
    a series label or a format note, which the form leaves out (#1496, #2724).
    A current title that leads the same words with two articles names neither.
    """
    if target.state is not TargetFieldState.VALUE or type(target.value) is not str:
        return None
    fold = _title_article_fold(bare)
    if fold is None or fold[1] is not None:
        return None
    current = " ".join(target.value.split())
    forms = {
        title_identity_key(run): run.strip()
        for _, run, _ in _title_runs(
            current, frozenset(f"{article} {fold[0]}" for article in ("the", "a", "an"))
        )
    }
    return next(iter(forms.values())) if len(forms) == 1 else None


def _word_runs(current: str, desired: str) -> Iterator[tuple[str, str]]:
    """The text before and after each place where a title's words hold another
    title's words as one run: "03 " and "" for "03 Ember" and "Ember"."""
    words = [
        (found.group().casefold(), found.start(), found.end())
        for found in re.finditer(r"\w+", current)
    ]
    wanted = re.findall(r"\w+", desired.casefold())
    for first in range(len(words) - len(wanted) + 1 if wanted else 0):
        run = words[first : first + len(wanted)]
        if [word for word, _, _ in run] == wanted:
            yield current[: run[0][1]], current[run[-1][2] :]


def _held_elsewhere(
    label: str, held: tuple[TargetSeries, ...], desired: str | None
) -> bool:
    """Whether the library's series, or the new title, say what one label says.

    A series does when its name holds every word of the label's, or all but the
    words a label adds ("Novel", "Saga"), and it holds each volume number the
    label gives. A label that gives only a number names no series, so any series
    with that number will do.
    """
    volumes, name = volume_numbers_and_name(label)
    if desired is not None:
        kept_volumes, kept_name = volume_numbers_and_name(desired)
        if name <= kept_name and volumes <= kept_volumes:
            return True
    for series in held:
        held_name = volume_numbers_and_name(series.name)[1]
        if (
            not name
            or name <= held_name
            or (held_name and held_name <= name <= held_name | _LABEL_WORDS)
        ) and volumes <= label_numbers(series.sequence or ""):
            return True
    return False


def title_strip_series_label(
    current: object,
    desired: object,
    series_names: tuple[str, ...],
    held: tuple[TargetSeries, ...] = (),
) -> str | None:
    """Name the series label a title replacement deletes and the library's series
    do not hold, if it deletes one.

    `current` splits into ordered segments at each separator (a colon, an
    underscore then a space, a spaced dash, a comma or a semicolon) and each
    enclosure (parentheses or brackets).
    Where `desired` equals, under `title_identity_key`, one contiguous run of
    those segments, the text before and the text after that run are removed.
    Otherwise it may be a run of the words of `current`, as "Ember" is of "03
    Ember" (#3098). Each removed text deletes a series label when
    `_series_label_text` reads one in it. Where `desired` is no run at all, as
    when the old title is only the series name (#3086), each label of `current`
    that `desired` does not also give is deleted.

    `held` are the series the library holds now. A label is kept when they say
    what it says (`_held_elsewhere`). The first deleted label that they do not
    hold is named, taking runs in order of their first then last segment and
    each run's left side before its right. Text that is blank or unkeyable names
    nothing, so the predicate never raises on a valid title and never names text
    a caller cannot key (#1252). A run stops growing once its normalized text
    outgrows the desired key, so keying stays near linear in the breaks of a
    crafted title.
    """
    if type(current) is not str or type(desired) is not str:
        return None
    # Read with single spaces, so the separators are found as spelled (#2670).
    current = " ".join(current.split())
    wanted = _part_key(desired, title_identity_key)
    if not wanted:
        return None
    runs = [
        (before, after)
        for before, _, after in _title_runs(current, frozenset({wanted}))
    ] or list(
        _word_runs(
            unicodedata.normalize("NFC", without_format_characters(current)), wanted
        )
    )
    removed = [side for run in runs for side in run]
    given = None
    if not runs:
        removed, given = _LABEL_BOUNDARY.split(current), desired
    keys = _label_keys(series_names)
    seen: dict[str, bool] = {}
    for segment in removed:
        text = segment.strip()
        whole = _TITLE_ENCLOSURE.fullmatch(text)
        named = (whole.group(1) or whole.group(2) or "").strip() if whole else text
        # The named text is keyed by callers, so text no key reads is no strip.
        if (
            not text
            or _part_key(named, title_identity_key) is None
            or not _series_label_text(text, keys, seen)
        ):
            continue
        labels = [
            part
            for part in _LABEL_BOUNDARY.split(text)
            if _series_label_text(part, keys, seen)
        ]
        if not all(_held_elsewhere(part, held, given) for part in labels or [text]):
            return named
    return None


_SERIES_NUMBER = (
    r"(?:[0-9]{1,3}(?:\.[0-9]{1,2})?"
    r"|one|two|three|four|five|six|seven|eight|nine|ten|[ivx]{1,4})"
)
_SERIES_ORDINAL = (
    r"(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth"
    r"|[0-9]{1,2}(?:st|nd|rd|th))"
)
_SERIES_POSITION_WORD = r"(?:book|volume|vol\.?|part|no\.?)"
_RESTATEMENT_LEADING_POSITION = re.compile(
    rf"^{_SERIES_POSITION_WORD} ?#? ?{_SERIES_NUMBER} (?:of|in) ", re.IGNORECASE
)
_RESTATEMENT_LEADING_ARTICLE = re.compile(
    rf"^(?:an?|the) (?:{_SERIES_ORDINAL} )?", re.IGNORECASE
)
_RESTATEMENT_ARTICLE_ONLY = re.compile(r"^(?:an?|the) ", re.IGNORECASE)
_RESTATEMENT_TRAILING_NOUN = re.compile(
    r" (?:novel|novella|novelette|story|book)$",
    re.IGNORECASE,
)
_RESTATEMENT_TRAILING_POSITION = re.compile(
    rf"[ ,:-]{{1,3}}(?:{_SERIES_POSITION_WORD} ?)?#? ?{_SERIES_NUMBER}$",
    re.IGNORECASE,
)


def subtitle_restates_series(value: object, series_names: tuple[str, ...]) -> bool:
    """Whether a subtitle value only restates the case's series (#1616).

    It does when the whole value reads as a label by the closed series grammar
    ("Saga, Book 3", "Saga #2"), or when, once a closed frame is removed, it
    names a case series under `series_name_equivalence_key`. The frame is a
    leading position ("Book 3 of", "Book One in"), a leading article with an
    optional ordinal only together with a trailing "Novel", "Novella",
    "Novelette", "Story" or "Book" ("A Saga Novel", "The Third Saga Novel"),
    and a trailing position ("Saga 4", "A Saga Novella 2"), each removed until
    nothing more comes off. Nothing else is inferred: "A Tale of Saga" and
    "The Complete Saga Story Collection" are no restatement, and a value never
    raises.
    """
    if type(value) is not str:
        return False
    # A spelling mark never stops a value from restating the series (#2554).
    text = " ".join(without_spelling_marks(value).split()).strip(" ,:;-")
    if not text:
        return False
    if series_label_segment(text):
        return True
    keys = {
        key
        for name in series_names
        if (key := _part_key(name, series_name_equivalence_key))
    }
    if not keys:
        return False

    def named(candidate: str) -> bool:
        return _part_key(candidate, series_name_equivalence_key) in keys

    # Identity is asked before each removal, so a series whose own name ends
    # in a frame word ("Saltmarsh Story") or starts with an ordinal ("First
    # Law") is never cut short.
    core = text
    while True:
        if named(core):
            return True
        before = core
        core = _RESTATEMENT_LEADING_POSITION.sub("", core)
        if _RESTATEMENT_TRAILING_NOUN.search(core):
            for article in (_RESTATEMENT_ARTICLE_ONLY, _RESTATEMENT_LEADING_ARTICLE):
                framed = article.sub("", core)
                if named(framed) or named(_RESTATEMENT_TRAILING_NOUN.sub("", framed)):
                    return True
            core = _RESTATEMENT_LEADING_ARTICLE.sub("", core)
            core = _RESTATEMENT_TRAILING_NOUN.sub("", core)
        core = _RESTATEMENT_TRAILING_POSITION.sub("", core).strip(" ,:;-")
        if core == before:
            return False


def _eligible_identifier(
    destination: TargetDestination, value: str, applicability: str
) -> bool:
    if destination is TargetDestination.ISBN:
        return applicability in {"ebook", "unknown"}
    if destination is TargetDestination.ASIN:
        # One ASIN grammar for the whole system: the proposal path asks the
        # same question the claim path already answers (#957, #966).
        return canonical_asin(value) is not None
    return True


def _eligible_provider_manifestation(
    destination: TargetDestination,
    claim: ProviderClaim,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
) -> bool:
    """Whether one provider claim is stated about this exact manifestation.

    A subtitle and an ASIN belong to a manifestation, not to a work, so a
    bibliographic provider only speaks for one when it has typed the claim as
    an ebook's. An audiobook authority types nothing, because it has a single
    product to describe and the ASIN it states is that product's identifier.
    What binds that statement to *this* recording is the runtime corroboration
    band, and a retained EDITION-scope marketplace evidence is exactly the
    band's verdict: it survives into the report only for a corroborated
    candidate, or the lane was built from the item's own ASIN, which is the
    identifier by construction (ADR-0061).  Reading it here is reusing that
    admission, not repeating it (ADR-0061, ADR-0064, #966).
    """
    if destination not in {TargetDestination.SUBTITLE, TargetDestination.ASIN}:
        return True
    if claim.applicability == "ebook":
        return True
    if destination is TargetDestination.SUBTITLE and any(
        name.kind is ClaimKind.SERIES
        and sequence.kind is ClaimKind.SERIES_SEQUENCE
        and name.state is FieldState.VALID
        and sequence.state is FieldState.VALID
        and sequence.raw_order == name.raw_order + 1
        and claim.value == f"{name.value}, Book {sequence.value}"
        for name, sequence in zip(candidate.claims, candidate.claims[1:], strict=False)
    ):
        return False
    return (
        (
            destination is TargetDestination.ASIN
            and claim.scope is ClaimScope.EDITION
            or destination is TargetDestination.SUBTITLE
            and claim.scope is ClaimScope.WORK
        )
        and provider.authority in AUDIOBOOK_PROVIDER_AUTHORITIES
        and any(
            value.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
            and value.scope is ClaimScope.EDITION
            for value in candidate.evidence
        )
    )


def _eligible_identifier_reference(
    report: MetadataReport,
    destination: TargetDestination,
    reference: str,
) -> bool:
    if destination is not TargetDestination.ISBN:
        return True
    return any(
        evidence.reference == reference
        and evidence.relation
        in {IdentifierRelation.ACCEPTED, IdentifierRelation.RECORDING_ASSOCIATED}
        for evidence in report.identifier_evidence
    )


def _isbn_rejection_reason(
    evidence: tuple[IdentifierEvidence, ...],
) -> str | None:
    """Keep a retained ISBN eligibility rejection distinct from missing evidence."""
    relations = {item.relation for item in evidence}
    if IdentifierRelation.UNRESOLVED in relations:
        return "identifier_applicability_unresolved"
    if relations == {IdentifierRelation.INVALID}:
        return "identifier_validity_invalid"
    return None


def _accepted_provider_manifestation_anchor(
    report: MetadataReport,
    provider: str,
    candidate: ProviderCandidate,
) -> bool:
    accepted_references = {
        evidence.reference
        for evidence in report.identifier_evidence
        if evidence.relation is IdentifierRelation.ACCEPTED
        and evidence.provider == provider
        and evidence.candidate_identity == candidate.identity
        and evidence.work_identity == candidate.work_identity
    }
    return any(
        claim.kind is ClaimKind.ISBN
        and claim.scope is ClaimScope.EDITION
        and claim.state is FieldState.VALID
        and claim.value is not None
        and claim.applicability == "ebook"
        and claim.reference in accepted_references
        for claim in candidate.claims
    )


def _verified_provider_manifestation_identity(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
) -> bool:
    """Verify retained exact-edition identity independently of image retrieval."""
    if candidate.work_identity == "unresolved":
        return False
    if any(
        evidence.provider == provider.provider
        and evidence.candidate_identity == candidate.identity
        and evidence.work_identity == candidate.work_identity
        and evidence.relation is IdentifierRelation.UNRELATED
        for evidence in report.identifier_evidence
    ):
        return False
    return manifestation_publication_compatible(candidate, report.local_claims) and any(
        source.provenance is not None
        and source.provenance.designation is CoverDesignation.EXACT_EDITION
        and source.provenance.provider == provider.provider
        and source.provenance.edition_identity == candidate.identity
        and source.provenance.work_identity == candidate.work_identity
        for source in report.cover_sources
    )


def _accepted_provider_manifestation_isbn_anchor(
    report: MetadataReport,
    provider: ProviderObservation,
    candidate: ProviderCandidate,
    claim: ProviderClaim,
) -> bool:
    """Require the elected provider ISBN claim's exact accepted evidence."""
    if (
        report.audio is not None
        and claim.kind is ClaimKind.ISBN
        and claim.state is FieldState.VALID
        and claim.applicability == "unknown"
    ):
        return any(
            e.relation is IdentifierRelation.RECORDING_ASSOCIATED
            and e.reference == claim.reference
            and e.provider == provider.provider
            and e.candidate_identity == candidate.identity
            and e.work_identity == candidate.work_identity
            for e in report.identifier_evidence
        )
    if (
        claim.kind is not ClaimKind.ISBN
        or claim.scope is not ClaimScope.EDITION
        or claim.state is not FieldState.VALID
        or claim.value is None
        or claim.applicability != "ebook"
    ):
        return False
    return _verified_provider_manifestation_identity(
        report, provider, candidate
    ) and any(
        evidence.relation is IdentifierRelation.ACCEPTED
        and evidence.provider == provider.provider
        and evidence.candidate_identity == candidate.identity
        and evidence.work_identity == candidate.work_identity
        and evidence.reference == claim.reference
        for evidence in report.identifier_evidence
    )


def _verified_manifestation_isbn_election(
    report: MetadataReport,
    result: ProposalResult,
) -> ProposalResult:
    """Elect only the ISBN family whose own provider claim is accepted.

    The helper is a single-caller extraction with a directly testable contract:
    it keeps the manifestation-specific election separate from generic proposal
    uniqueness, so a local claim or an accepted sibling cannot widen it.
    """
    claims = {
        claim.reference: (provider, candidate, claim)
        for provider in field_evidence_providers(report)
        for candidate in provider.candidates
        for claim in candidate.claims
    }
    qualified: dict[str, ProposalAlternative] = {}
    for alternative in result.alternatives:
        family = isbn_family(
            alternative.value.value
            if alternative.value.kind is ProposalValueKind.TEXT
            and type(alternative.value.value) is str
            else None
        )
        if family is None:
            continue
        if any(
            isbn_family(claim.value) == family
            and not names_another_book_than_the_link(
                report, provider, candidate, strict=True
            )
            and _accepted_provider_manifestation_isbn_anchor(
                report, provider, candidate, claim
            )
            for reference in alternative.evidence_references
            if (bound := claims.get(reference)) is not None
            for provider, candidate, claim in (bound,)
        ):
            qualified[family] = alternative
    if len(qualified) == 1:
        alternative = next(iter(qualified.values()))
        if alternative.assessment is ProposalAssessment.PRESERVES_TARGET:
            return result
        return ProposalResult(
            TargetDestination.ISBN,
            ProposalOutcome.PROPOSE_CHANGE,
            result.alternatives,
            alternative.alternative_id,
            (
                RECORDING_ASSOCIATED_ISBN_REASON
                if report.audio is not None
                else VERIFIED_MANIFESTATION_ISBN_REASON,
            ),
            result.dependencies,
        )
    if not qualified and report.audio is None and len(result.alternatives) == 1:
        alternative = result.alternatives[0]
        reason = _file_stated_isbn_reason(report, alternative)
        if reason is not None:
            if alternative.assessment is ProposalAssessment.PRESERVES_TARGET:
                return result
            return ProposalResult(
                TargetDestination.ISBN,
                ProposalOutcome.PROPOSE_CHANGE,
                result.alternatives,
                alternative.alternative_id,
                (reason,),
                result.dependencies,
            )
    return ProposalResult(
        TargetDestination.ISBN,
        ProposalOutcome.UNRESOLVED_CHOICE,
        result.alternatives,
        None,
        (MANIFESTATION_ISBN_VERIFICATION_REQUIRED_REASON,),
        result.dependencies,
    )


def _file_stated_isbn_reason(
    report: MetadataReport,
    alternative: ProposalAlternative,
) -> str | None:
    """The reason an ebook ISBN the file states is elected (ADR-0080, #2253).

    ``None`` when any condition fails: not a placeholder, no other ISBN stated at the back of the book, the
    file's own accepted claim of the family, no print or ambiguous label of
    it in the file, no record of it that is unrelated, names another
    book or cannot be compared with a complete work identity, and a second
    witness. The caller checks that the ISBN is the only family on offer for
    an ebook.

    A file that carries another book's ISBN is often why the owner linked the
    work (ADR-0104). So while the link stands its records are compared with the
    linked book, and the file alone is no witness.
    """
    family = isbn_family(
        alternative.value.value
        if alternative.value.kind is ProposalValueKind.TEXT
        and type(alternative.value.value) is str
        else None
    )
    if family is None or _placeholder_isbn_family(family):
        return None
    evidence = {value.reference: value for value in report.identifier_evidence}
    stated = tuple(
        claim
        for claim in report.local_claims
        if claim.kind is ClaimKind.ISBN and claim.state is FieldState.VALID
    )
    # The back of the book is read without telling which edition a label
    # names, so another ISBN stated there may be the ebook's.
    if any(
        claim.rear_provenance is not None and isbn_family(claim.canonical) != family
        for claim in stated
    ):
        return None
    local = tuple(claim for claim in stated if isbn_family(claim.canonical) == family)
    if not any(
        claim.reference in alternative.evidence_references
        and (bound := evidence.get(claim.reference)) is not None
        and bound.relation is IdentifierRelation.ACCEPTED
        for claim in local
    ) or any(claim.applicability in {"print", "ambiguous"} for claim in local):
        return None
    context = report_work_identity_context(report)
    witnessed = False
    for provider in field_evidence_providers(report):
        for candidate in provider.candidates:
            claims = tuple(
                claim
                for claim in candidate.claims
                if claim.kind is ClaimKind.ISBN
                and claim.state is FieldState.VALID
                and isbn_family(claim.value) == family
            )
            if not claims:
                continue
            # The edition the owner linked by this ISBN is the book, even where
            # the record names no authors to compare.
            linked = _edition_link_stands(report) and owner_link_holds(
                report, provider.provider, candidate
            )
            if (context is None and not linked) or any(
                (bound := evidence.get(claim.reference)) is not None
                and bound.relation is IdentifierRelation.UNRELATED
                for claim in claims
            ):
                return None
            verdict = (
                WorkIdentityContradiction.NOT_CONTRADICTED
                if linked or context is None
                else provider_candidate_work_identity_contradiction(candidate, *context)
            )
            if verdict is WorkIdentityContradiction.EXPLICIT:
                return None
            if verdict is WorkIdentityContradiction.NOT_CONTRADICTED and any(
                claim.scope is ClaimScope.EDITION
                and (bound := evidence.get(claim.reference)) is not None
                and bound.relation
                in {IdentifierRelation.ACCEPTED, IdentifierRelation.ASSOCIATED}
                and bound.provider == provider.provider
                and bound.candidate_identity == candidate.identity
                for claim in claims
            ):
                witnessed = True
    if witnessed:
        return FILE_STATED_ISBN_REASON
    if report.owner_link is not None and report.owner_link.stands:
        return None
    if any(claim.basis == "package_metadata" for claim in local) and any(
        claim.basis == "opening_matter" and claim.rear_provenance is None
        for claim in local
    ):
        return FILE_PAGE_ISBN_REASON
    return None


def _placeholder_isbn_family(family: str) -> bool:
    """Whether an ISBN-13 family is a placeholder rather than a book's ISBN.

    Every repeated-digit ISBN-10 passes its checksum, and so does the counting
    sequence, so templates and test files carry them in both the package and
    the copyright page. Thirteen digits outside 978 and 979 are no ISBN at all
    (#2452), so no family reaches here with another prefix.
    """
    body = family[3:12]
    return len(set(body)) == 1 or body in {"123456789", "012345678", "987654321"}


def _eligible_description(destination: TargetDestination, value: str) -> bool:
    return destination is not TargetDestination.DESCRIPTION or (
        "<" not in value and ">" not in value
    )


def ordinary_provider_description_source_is_safe(
    claim: ProviderClaim,
    candidate: ProviderCandidate,
    *,
    audiobook_work: bool = False,
) -> bool:
    """Recognize one exact ordinary provider description source."""
    return (
        type(claim) is ProviderClaim
        and type(candidate) is ProviderCandidate
        and claim in candidate.claims
        and claim.kind is ClaimKind.DESCRIPTION
        and claim.scope is ClaimScope.WORK
        and claim.state is FieldState.VALID
        and type(claim.value) is str
        and _eligible_description(TargetDestination.DESCRIPTION, claim.value)
        and not any(
            evidence.kind is ProviderEvidenceKind.DESCRIPTION_TRANSFORMATION
            and evidence.scope is ClaimScope.WORK
            and not (
                evidence.value == "html-visible-text-v1"
                and (
                    audiobook_work
                    or any(
                        binding.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
                        and binding.scope is ClaimScope.EDITION
                        for binding in candidate.evidence
                    )
                )
            )
            for evidence in candidate.evidence
        )
    )


def _eligible_provider_description(
    destination: TargetDestination,
    value: str,
    candidate: ProviderCandidate,
) -> bool:
    if _eligible_description(destination, value):
        return True
    descriptions = tuple(
        claim
        for claim in candidate.claims
        if claim.kind is ClaimKind.DESCRIPTION
        and claim.scope is ClaimScope.WORK
        and claim.state is FieldState.VALID
        and claim.value is not None
    )
    return len(descriptions) == 1 and any(
        evidence.kind is ProviderEvidenceKind.DESCRIPTION_TRANSFORMATION
        and evidence.scope is ClaimScope.WORK
        and evidence.value == "google-books-html-visible-text-v1"
        for evidence in candidate.evidence
    )


def _ordinary_description_values(
    report: MetadataReport,
    observations: list[_Observed],
    level: LevelEvidence | None = None,
) -> tuple[ProposalValue, ...]:
    references = {
        reference for observed in observations for reference in observed.references
    }
    return tuple(
        _value(TargetDestination.DESCRIPTION, claim.value)
        for provider in field_evidence_providers(report)
        for candidate in _level_candidates(
            provider, TargetDestination.DESCRIPTION, level
        )
        for claim in candidate.claims
        if claim.reference in references
        and claim.value is not None
        and ordinary_provider_description_source_is_safe(claim, candidate)
        and (
            provider_candidate_represents_target_work(report, provider, candidate)
            if level is None
            else level.represents(provider, candidate)
        )
    )


def _eligible_field_value(destination: TargetDestination, value: str) -> bool:
    if destination is TargetDestination.LANGUAGE:
        return not language_is_unknown(value)
    return destination is not TargetDestination.PUBLISHER or publisher_statement_valid(
        value
    )


def _scope(value: ClaimScope) -> ProposalScope:
    return ProposalScope.WORK if value is ClaimScope.WORK else ProposalScope.EDITION


def _local_title_is_unambiguous(
    report: MetadataReport,
    selected: LocalClaim,
) -> bool:
    return (
        sum(
            claim.kind is ClaimKind.TITLE
            and claim.scope is selected.scope
            and claim.basis == selected.basis
            and claim.state is FieldState.VALID
            and claim.canonical is not None
            for claim in report.local_claims
        )
        == 1
    )


def _provider_title_is_unambiguous(
    candidate: ProviderCandidate,
    selected: ProviderClaim,
) -> bool:
    scoped = tuple(
        claim
        for claim in candidate.claims
        if claim.kind is ClaimKind.TITLE
        and claim.scope is selected.scope
        and claim.state is FieldState.VALID
        and claim.value is not None
    )
    manifestation = tuple(
        claim
        for claim in candidate.claims
        if claim.kind is ClaimKind.TITLE
        and claim.scope is ClaimScope.EDITION
        and claim.state is FieldState.VALID
        and claim.value is not None
    )
    return len(scoped) == 1 and (
        not manifestation
        or (
            len(manifestation) == 1
            and _comparison(
                TargetDestination.TITLE,
                manifestation[0].value or "",
            )
            == _comparison(
                TargetDestination.TITLE,
                selected.value or "",
            )
        )
    )


def _local_representation(basis: str) -> str:
    return _representation("local:" + basis)


def _provider_representation(
    provider: ProviderObservation,
    candidate: ProviderCandidate,
) -> str:
    return _representation(
        canonical_json(
            {
                "authority": provider.authority,
                "candidate": candidate.identity,
                "provider": provider.provider,
                "work": candidate.work_identity,
            }
        )
    )


def _representation(value: str) -> str:
    return "representation_" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _target_field_fingerprint(target: TargetField) -> str:
    return hashlib.sha256(canonical_json(target.to_data()).encode("utf-8")).hexdigest()


def _bibliographic_combination_id(
    selections: tuple[BibliographicSelection, ...],
    source_representations: tuple[str, ...],
) -> str:
    return (
        "bibliographic_combination_"
        + hashlib.sha256(
            canonical_json(
                {
                    "relationship_schema_version": (BIBLIOGRAPHIC_RELATIONSHIP_SCHEMA),
                    "selections": [value.to_data() for value in selections],
                    "source_representations": list(source_representations),
                }
            ).encode("utf-8")
        ).hexdigest()
    )


def _before_series_held(
    targets: dict[TargetDestination, TargetField],
    results: dict[TargetDestination, ProposalResult],
) -> tuple[
    dict[TargetDestination, TargetField], dict[TargetDestination, ProposalResult]
]:
    """The same evidence read while the library's series field was still empty."""
    series = TargetDestination.SERIES
    alternatives = tuple(
        sorted(
            (
                ProposalAlternative.create(
                    value.value,
                    ProposalAssessment.FILLS_EMPTY,
                    value.evidence_references,
                    value.correlations,
                    value.scope,
                )
                for value in results[series].alternatives
            ),
            key=lambda value: value.alternative_id,
        )
    )
    return (
        {**targets, series: TargetField(series, TargetFieldState.MISSING)},
        {
            **results,
            series: ProposalResult(
                series,
                ProposalOutcome.UNRESOLVED_CHOICE,
                alternatives,
                None,
                ("competing_evidence",),
                _dependencies(series),
            )
            if alternatives
            else results[series],
        },
    )


def _bibliographic_combinations(
    targets: dict[TargetDestination, TargetField],
    results: dict[TargetDestination, ProposalResult],
    observations: dict[TargetDestination, tuple[_Observed, ...]],
    title_associations: Mapping[str, str],
    title_kept: bool,
) -> tuple[
    tuple[BibliographicCombination, ...],
    tuple[TargetDestination, ...],
]:
    """Every safe combination of title, subtitle and series, and the fields no
    safe one carries.

    A series the book's own title names counts only when no other series can be
    taken (#3000): it never competes with one the title does not repeat.
    """
    values, unresolved = _safe_combinations(
        targets, results, observations, title_associations, title_kept, {}
    )
    if not title_kept or any(
        selection.destination is TargetDestination.SERIES
        and selection.kind is BibliographicSelectionKind.CANDIDATE
        for value in values
        for selection in value.selections
    ):
        return values, unresolved
    record_titles: dict[str, set[str]] = {}
    for observation in observations.get(TargetDestination.TITLE, ()):
        if type(observation.value.value) is str:
            record_titles.setdefault(observation.representation, set()).add(
                observation.value.value
            )
    named, still_unresolved = _safe_combinations(
        targets, results, observations, title_associations, title_kept, record_titles
    )
    return (named, still_unresolved) if named else (values, unresolved)


def _safe_combinations(
    targets: dict[TargetDestination, TargetField],
    results: dict[TargetDestination, ProposalResult],
    observations: dict[TargetDestination, tuple[_Observed, ...]],
    title_associations: Mapping[str, str],
    title_kept: bool,
    record_titles: Mapping[str, set[str]],
) -> tuple[
    tuple[BibliographicCombination, ...],
    tuple[TargetDestination, ...],
]:
    alternative_index = {
        destination: {
            (
                _observation_key(destination, alternative.value),
                alternative.scope,
            ): alternative
            for alternative in results[destination].alternatives
        }
        for destination in _BIBLIOGRAPHIC_DESTINATIONS
    }
    members: dict[
        str,
        dict[TargetDestination, set[str]],
    ] = {}
    sources_by_alternative: dict[
        TargetDestination,
        dict[str, set[str]],
    ] = {destination: {} for destination in _BIBLIOGRAPHIC_DESTINATIONS}
    for destination in _BIBLIOGRAPHIC_DESTINATIONS:
        for observation in observations.get(destination, ()):
            alternative = alternative_index[destination].get(
                (
                    _observation_key(destination, observation.value),
                    observation.scope,
                )
            )
            if alternative is None and destination is TargetDestination.TITLE:
                alternative = _dropped_article_alternative(
                    results[destination].alternatives, observation
                )
            direct = alternative is not None
            if alternative is None and destination is TargetDestination.TITLE:
                associated_id = title_associations.get(observation.representation)
                alternative = next(
                    (
                        value
                        for value in results[destination].alternatives
                        if value.alternative_id == associated_id
                    ),
                    None,
                )
            if alternative is None:
                continue
            members.setdefault(observation.representation, {}).setdefault(
                destination,
                set(),
            ).add(alternative.alternative_id)
            if direct:
                sources_by_alternative[destination].setdefault(
                    alternative.alternative_id,
                    set(),
                ).add(observation.representation)

    attempted: set[TargetDestination] = set()
    combinations: dict[
        tuple[tuple[str, str, str | None, str | None], ...],
        tuple[tuple[BibliographicSelection, ...], set[str]],
    ] = {}
    generic_subtitle_rejection = (
        results[TargetDestination.SUBTITLE].outcome is ProposalOutcome.INELIGIBLE
        and results[TargetDestination.SUBTITLE].reasons
        == ("generic_provider_subtitle",)
        # The preservation branch below emits an all-PRESERVE combination, which
        # the ProposalSet invariant tolerates only when the title is kept. An
        # unresolved title with a preserving alternative otherwise raises.
        and results[TargetDestination.TITLE].outcome is ProposalOutcome.KEEP
    )
    for representation, represented in sorted(members.items()):
        own_titles = frozenset(record_titles.get(representation, ()))
        component_destinations = represented.keys() & {
            TargetDestination.SUBTITLE,
            TargetDestination.SERIES,
        }
        generic_title_preservation = (
            generic_subtitle_rejection
            and not component_destinations
            and set(represented) == {TargetDestination.TITLE}
        )
        if not component_destinations and not generic_title_preservation:
            continue
        if any(len(values) != 1 for values in represented.values()):
            attempted.update(represented)
            continue
        selections = _selections_for_representation(
            targets,
            results,
            represented,
        )
        if any(
            value.kind is BibliographicSelectionKind.CANDIDATE for value in selections
        ):
            attempted.update(represented)
            _retain_safe_combination(
                combinations,
                selections,
                {representation},
                targets,
                results,
                title_kept,
                own_titles,
            )
        elif generic_title_preservation:
            _retain_safe_combination(
                combinations,
                selections,
                {representation},
                targets,
                results,
                title_kept,
                own_titles,
            )

        component_members: dict[TargetDestination, set[str]] = {
            destination: values
            for destination, values in represented.items()
            if destination in {TargetDestination.SUBTITLE, TargetDestination.SERIES}
        }
        for title in results[TargetDestination.TITLE].alternatives:
            if len(title.correlations) < 2:
                continue
            independent_sources = sources_by_alternative[TargetDestination.TITLE].get(
                title.alternative_id, set()
            )
            if len(independent_sources) < 2:
                continue
            cross_source = dict(component_members)
            cross_source[TargetDestination.TITLE] = {title.alternative_id}
            cross_selections = _selections_for_representation(
                targets,
                results,
                cross_source,
            )
            if any(
                value.kind is BibliographicSelectionKind.CANDIDATE
                for value in cross_selections
            ):
                attempted.update(cross_source)
                _retain_safe_combination(
                    combinations,
                    cross_selections,
                    {representation, *independent_sources},
                    targets,
                    results,
                    title_kept,
                    own_titles,
                )

    if len(combinations) > MAX_BIBLIOGRAPHIC_COMBINATIONS:
        return (), _BIBLIOGRAPHIC_DESTINATIONS

    values = tuple(
        sorted(
            (
                BibliographicCombination.create(
                    selections,
                    tuple(sorted(sources)),
                )
                for selections, sources in combinations.values()
            ),
            key=lambda value: value.combination_id,
        )
    )
    unresolved = () if values or not attempted else _BIBLIOGRAPHIC_DESTINATIONS
    return values, unresolved


def _selections_for_representation(
    targets: dict[TargetDestination, TargetField],
    results: dict[TargetDestination, ProposalResult],
    represented: dict[TargetDestination, set[str]],
) -> tuple[BibliographicSelection, ...]:
    return tuple(
        _selection_for_representation(
            targets[destination],
            results[destination],
            represented.get(destination),
        )
        for destination in _BIBLIOGRAPHIC_DESTINATIONS
    )


def _selection_for_representation(
    target: TargetField,
    result: ProposalResult,
    represented: set[str] | None,
) -> BibliographicSelection:
    if represented is None:
        return BibliographicSelection.preserve(target)
    alternative_id = next(iter(represented))
    alternative = next(
        value for value in result.alternatives if value.alternative_id == alternative_id
    )
    if alternative.assessment is ProposalAssessment.PRESERVES_TARGET:
        return BibliographicSelection.preserve(target)
    return BibliographicSelection.candidate(
        target.destination,
        alternative_id,
    )


def _retain_safe_combination(
    combinations: dict[
        tuple[tuple[str, str, str | None, str | None], ...],
        tuple[tuple[BibliographicSelection, ...], set[str]],
    ],
    selections: tuple[BibliographicSelection, ...],
    sources: set[str],
    targets: dict[TargetDestination, TargetField],
    results: dict[TargetDestination, ProposalResult],
    title_kept: bool,
    record_titles: frozenset[str],
) -> None:
    if _duplicates_bibliographic_component(
        selections, targets, results, title_kept, record_titles
    ):
        return
    key = tuple(
        (
            value.destination.value,
            value.kind.value,
            value.alternative_id,
            value.target_field_fingerprint,
        )
        for value in selections
    )
    existing = combinations.get(key)
    if existing is None:
        combinations[key] = (selections, set(sources))
    else:
        existing[1].update(sources)


def _duplicates_bibliographic_component(
    selections: tuple[BibliographicSelection, ...],
    targets: dict[TargetDestination, TargetField],
    results: dict[TargetDestination, ProposalResult],
    title_kept: bool,
    record_titles: frozenset[str] = frozenset(),
) -> bool:
    """Whether the title already states the subtitle, series name or number
    beside it.

    A series that fills an empty field may stand beside a kept title that is
    its name (#1099), or that holds the name as part of the book's own title,
    as the record that gives the series writes it too (`record_titles`, #3000).
    """
    alternatives = {
        result.destination: {
            alternative.alternative_id: alternative
            for alternative in result.alternatives
        }
        for result in results.values()
    }
    selected = {value.destination: value for value in selections}
    title_selection = selected[TargetDestination.TITLE]
    title_value = _selected_bibliographic_value(
        title_selection,
        targets,
        alternatives,
    )
    if type(title_value) is not str:
        return False
    title_tokens = bibliographic_tokens(title_value)
    if not title_tokens:
        return False
    for destination in (
        TargetDestination.SUBTITLE,
        TargetDestination.SERIES,
    ):
        component_selection = selected[destination]
        if (
            title_selection.kind is BibliographicSelectionKind.PRESERVE_TARGET
            and component_selection.kind is BibliographicSelectionKind.PRESERVE_TARGET
        ):
            continue
        component = _selected_bibliographic_value(
            component_selection,
            targets,
            alternatives,
        )
        component_values = (
            (component,)
            if type(component) is str
            else tuple(
                item
                for value in component
                for item in (
                    *(
                        ()
                        if (
                            title_selection.kind
                            is BibliographicSelectionKind.PRESERVE_TARGET
                            and title_kept
                            and component_selection.kind
                            is BibliographicSelectionKind.CANDIDATE
                            and targets[destination].state
                            in {
                                TargetFieldState.MISSING,
                                TargetFieldState.NULL,
                                TargetFieldState.EMPTY,
                            }
                            and (
                                bibliographic_tokens(value.name) == title_tokens
                                or _series_named_in_title(
                                    title_value, value.name, record_titles
                                )
                            )
                        )
                        else (value.name,)
                    ),
                    *(
                        ()
                        if value.sequence is None
                        else (
                            value.sequence,
                            f"{value.name} {value.sequence}",
                        )
                    ),
                )
            )
            if (destination is TargetDestination.SERIES and type(component) is tuple)
            else ()
        )
        if any(
            contains_exact_component(
                title_tokens,
                bibliographic_tokens(value),
            )
            for value in component_values
        ):
            return True
    return False


def _series_named_in_title(
    title: str, name: str, record_titles: frozenset[str]
) -> bool:
    return series_name_in_own_title(title, name) and any(
        series_name_in_own_title(stated, name) for stated in record_titles
    )


def _selected_bibliographic_value(
    selection: BibliographicSelection,
    targets: dict[TargetDestination, TargetField],
    alternatives: dict[
        TargetDestination,
        dict[str, ProposalAlternative],
    ],
) -> object:
    if selection.kind is BibliographicSelectionKind.PRESERVE_TARGET:
        return targets[selection.destination].value
    alternative = alternatives[selection.destination].get(
        selection.alternative_id or ""
    )
    return None if alternative is None else alternative.value.value


def bibliographic_tokens(value: str) -> tuple[str, ...]:
    return tuple(
        token.casefold()
        for token in re.findall(
            r"[^\W_]+", without_spelling_marks(normalize_title(value))
        )
    )


def contains_exact_component(
    title: tuple[str, ...],
    component: tuple[str, ...],
) -> bool:
    return bool(component) and any(
        title[index : index + len(component)] == component
        for index in range(len(title) - len(component) + 1)
    )


def _bibliographic_unresolved(result: ProposalResult) -> ProposalResult:
    return ProposalResult(
        result.destination,
        ProposalOutcome.UNRESOLVED_CHOICE,
        result.alternatives,
        None,
        ("no_safe_bibliographic_combination",),
        result.dependencies,
    )


def _dependencies(
    destination: TargetDestination,
) -> tuple[TargetDestination, ...]:
    if destination is TargetDestination.TITLE:
        return (TargetDestination.SUBTITLE, TargetDestination.SERIES)
    if destination is TargetDestination.SUBTITLE:
        return (TargetDestination.TITLE,)
    if destination is TargetDestination.SERIES:
        return (TargetDestination.TITLE,)
    return ()


def _unresolved(result: ProposalResult, reason: str) -> ProposalResult:
    return ProposalResult(
        result.destination,
        ProposalOutcome.UNRESOLVED_CHOICE,
        result.alternatives,
        None,
        tuple(sorted(set((*result.reasons, reason)))),
        result.dependencies,
    )


def _correlation(value: str) -> str:
    return "correlation_" + hashlib.sha256(value.encode("utf-8")).hexdigest()


def _local_correlation(report: MetadataReport) -> str:
    """Name the local source one report's own claims were read from.

    A correlation is how a proposal says two observations came from the same
    place, and the owner reads the label. A recording's tags are not an epub's
    metadata, so an audiobook says so (#966).
    """
    return _correlation(
        "local:selected_audio"
        if report.file.format in AUDIO_FILE_FORMATS
        else "local:selected_epub"
    )


# Audnexus republishes Audible's catalogue, so the two are one witness.
ONE_WITNESS: Final = {"audnexus": "audible_catalog"}


def _provider_correlation(provider: ProviderObservation) -> str:
    return _correlation("provider:" + (provider.authority or "unknown"))


def _alternative_id(
    value: ProposalValue,
    assessment: ProposalAssessment,
    references: tuple[str, ...],
    correlations: tuple[str, ...],
    scope: ProposalScope,
    date_event: DateEvent | None,
    date_precision: DatePrecision | None,
) -> str:
    return (
        "alternative_"
        + hashlib.sha256(
            canonical_json(
                {
                    "assessment": assessment.value,
                    "correlations": list(correlations),
                    "evidence_references": list(references),
                    "scope": scope.value,
                    "value": value.to_data(),
                    "date_event": (None if date_event is None else date_event.value),
                    "date_precision": (
                        None if date_precision is None else date_precision.value
                    ),
                }
            ).encode("utf-8")
        ).hexdigest()
    )


def proposal_set_content_address(identity_data: dict[str, object]) -> str:
    """The proposal set id that a proposal document's data addresses."""
    return _proposal_set_id(canonical_json(identity_data).encode("utf-8"))


def _proposal_set_id(document: bytes) -> str:
    return f"proposal_set_{hashlib.sha256(document).hexdigest()}"


def _relationship_data(
    bibliographic_combinations: tuple[BibliographicCombination, ...],
) -> dict[str, object]:
    return {
        "bibliographic_combinations": [
            value.to_data() for value in bibliographic_combinations
        ],
        "schema_version": BIBLIOGRAPHIC_RELATIONSHIP_SCHEMA,
    }


def _proposal_data(
    report_id: str,
    target_fingerprint: str,
    results: tuple[ProposalResult, ...],
    resolved_policy_id: str,
    bibliographic_combinations: tuple[BibliographicCombination, ...],
    media_kind: str,
    derived_epoch: int,
    policy_withheld: tuple[ProposalResult, ...] = (),
    level_fills: LevelFills | None = None,
    genre_reading: str | None = None,
) -> dict[str, object]:
    return {
        **({} if genre_reading is None else {"genre_reading": genre_reading}),
        **({"derived_epoch": derived_epoch} if derived_epoch > 0 else {}),
        **({} if level_fills is None else {"level_fills": level_fills.to_data()}),
        "media_kind": media_kind,
        **(
            {"policy_withheld": [value.to_data() for value in policy_withheld]}
            if policy_withheld
            else {}
        ),
        "policy_version": POLICY_VERSION,
        "resolved_policy_id": resolved_policy_id,
        "relationships": _relationship_data(bibliographic_combinations),
        "report": {
            "report_id": report_id,
            "target_fingerprint": target_fingerprint,
        },
        "results": [value.to_data() for value in results],
        "schema_version": PROPOSAL_SCHEMA,
    }


def _proposal_from_data(raw: object) -> ProposalSet:
    keys = {
        "media_kind",
        "policy_version",
        "resolved_policy_id",
        "relationships",
        "report",
        "results",
        "schema_version",
    }
    # An epoch is named only above 0: a document naming 0 is not canonical.
    epoch = raw.get("derived_epoch", 0) if type(raw) is dict else 0
    if type(raw) is dict and "derived_epoch" in raw:
        keys.add("derived_epoch")
        if type(epoch) is not int or epoch < 1:
            raise ProposalValueError("proposal document is invalid")
    # Withheld results are named only when there are some.
    if type(raw) is dict and "policy_withheld" in raw:
        keys.add("policy_withheld")
        if not _list(raw["policy_withheld"]):
            raise ProposalValueError("proposal document is invalid")
    fills = None
    if type(raw) is dict and "level_fills" in raw:
        keys.add("level_fills")
        fills = LevelFills.from_data(raw["level_fills"])
    if type(raw) is dict and "genre_reading" in raw:
        keys.add("genre_reading")
        if type(raw["genre_reading"]) is not str:
            raise ProposalValueError("proposal document is invalid")
    root = _object(raw, keys)
    report = _object(
        root["report"],
        {"report_id", "target_fingerprint"},
    )
    relationships = _object(
        root["relationships"],
        {"bibliographic_combinations", "schema_version"},
    )
    if relationships["schema_version"] != BIBLIOGRAPHIC_RELATIONSHIP_SCHEMA:
        raise ProposalValueError("proposal document is invalid")
    results = tuple(_result_from_data(value) for value in _list(root["results"]))
    combinations = tuple(
        _bibliographic_combination_from_data(value)
        for value in _list(relationships["bibliographic_combinations"])
    )
    proposal_set = ProposalSet.create(
        report_id=report["report_id"],
        target_fingerprint=report["target_fingerprint"],
        results=results,
        resolved_policy_id=root["resolved_policy_id"],
        bibliographic_combinations=combinations,
        media_kind=root["media_kind"],
        derived_epoch=epoch,
        policy_withheld=tuple(
            _result_from_data(value) for value in _list(root.get("policy_withheld", []))
        ),
        level_fills=fills,
        genre_reading=root.get("genre_reading"),
    )
    if (
        root["schema_version"] != proposal_set.schema_version
        or root["policy_version"] != proposal_set.policy_version
    ):
        raise ProposalValueError("proposal document is invalid")
    return proposal_set


def _bibliographic_combination_from_data(
    raw: object,
) -> BibliographicCombination:
    value = _object(
        raw,
        {
            "combination_id",
            "selections",
            "source_representations",
        },
    )
    return BibliographicCombination(
        value["combination_id"],
        tuple(
            _bibliographic_selection_from_data(item)
            for item in _list(value["selections"])
        ),
        tuple(_strings(value["source_representations"])),
    )


def _bibliographic_selection_from_data(
    raw: object,
) -> BibliographicSelection:
    value = _object(
        raw,
        {
            "alternative_id",
            "destination",
            "kind",
            "target_field_fingerprint",
        },
    )
    return BibliographicSelection(
        TargetDestination(value["destination"]),
        BibliographicSelectionKind(value["kind"]),
        value["alternative_id"],
        value["target_field_fingerprint"],
    )


def _result_from_data(raw: object) -> ProposalResult:
    value = _object(
        raw,
        {
            "alternatives",
            "dependencies",
            "destination",
            "outcome",
            "reasons",
            "selected_alternative_id",
        },
    )
    return ProposalResult(
        TargetDestination(value["destination"]),
        ProposalOutcome(value["outcome"]),
        tuple(_alternative_from_data(item) for item in _list(value["alternatives"])),
        value["selected_alternative_id"],
        tuple(_strings(value["reasons"])),
        tuple(TargetDestination(item) for item in _strings(value["dependencies"])),
    )


def proposal_alternative_from_data(raw: object) -> ProposalAlternative:
    """Read one stored alternative, as a level offer row holds it (#1355)."""
    try:
        return _alternative_from_data(raw)
    except (KeyError, TypeError, ValueError) as error:
        raise ProposalValueError("proposal alternative is invalid") from error


def _alternative_from_data(raw: object) -> ProposalAlternative:
    value = _object(
        raw,
        {
            "alternative_id",
            "assessment",
            "correlations",
            "date_event",
            "date_precision",
            "evidence_references",
            "scope",
            "value",
        },
    )
    return ProposalAlternative(
        value["alternative_id"],
        _value_from_data(value["value"]),
        ProposalAssessment(value["assessment"]),
        tuple(_strings(value["evidence_references"])),
        tuple(_strings(value["correlations"])),
        ProposalScope(value["scope"]),
        None if value["date_event"] is None else DateEvent(value["date_event"]),
        (
            None
            if value["date_precision"] is None
            else DatePrecision(value["date_precision"])
        ),
    )


def _value_from_data(raw: object) -> ProposalValue:
    value = _object(raw, {"kind", "value"})
    kind = ProposalValueKind(value["kind"])
    source = value["value"]
    if kind is ProposalValueKind.LIST:
        source = tuple(_strings(source))
    elif kind is ProposalValueKind.SERIES:
        source = tuple(
            TargetSeries(
                item["name"],
                item["sequence"],
            )
            for item in (
                _object(raw_item, {"name", "sequence"}) for raw_item in _list(source)
            )
        )
    return ProposalValue(kind, source)


def _object(value: object, keys: set[str]) -> dict[str, Any]:
    if type(value) is not dict or set(value) != keys:
        raise ProposalValueError("proposal document shape is invalid")
    return value


def _list(value: object) -> list[Any]:
    if type(value) is not list:
        raise ProposalValueError("proposal document list is invalid")
    return value


def _strings(value: object) -> list[str]:
    values = _list(value)
    if any(type(item) is not str for item in values):
        raise ProposalValueError("proposal document string list is invalid")
    return values


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ProposalValueError("proposal document has duplicate keys")
        value[key] = item
    return value


def _reject_number(value: str) -> None:
    raise ProposalValueError("proposal document number is invalid")


def _projection(value: object, maximum: int) -> str:
    try:
        return validate_projection_text(value, "proposal value", maximum)
    except EvidenceValueError as error:
        raise ProposalValueError("proposal value is invalid") from error


__all__ = [
    "BIBLIOGRAPHIC_RELATIONSHIP_SCHEMA",
    "malformed_identifier",
    "admitted_source_records",
    "LEVEL_READ_DESTINATIONS",
    "LEVEL_FILL_DESTINATIONS",
    "LevelEvidence",
    "LevelFills",
    "LevelAdmissionRecord",
    "LevelIdentityInputs",
    "report_title_and_creator_evidence",
    "unrelated_identifiers",
    "level_contradiction",
    "level_identity_inputs",
    "provider_candidate_bound_identifiers",
    "provider_candidate_level_admission",
    "level_evidence",
    "keeps_combinations",
    "level_fill_evidence",
    "with_level_fills",
    "proposal_alternative_from_data",
    "DECORATION_EQUIVALENCE_DECORATED_CONSENSUS_REASON",
    "DECORATION_EQUIVALENCE_PROVIDER_DISSENT_REASON",
    "DECORATION_EQUIVALENT_TITLE_REASONS",
    "DECORATION_TIDY_SERIES_UNPRESERVED_REASON",
    "DECORATION_TIDY_TITLE_REASONS",
    "FILE_PAGE_ISBN_REASON",
    "FILE_STATED_ISBN_REASON",
    "LANGUAGE_SOURCES_CONTRADICT_REASON",
    "BibliographicCombination",
    "BibliographicSelection",
    "BibliographicSelectionKind",
    "MAX_BIBLIOGRAPHIC_COMBINATIONS",
    "MAX_PROPOSAL_BYTES",
    "POLICY_VERSION",
    "PROVIDER_CONSENSUS_CONTRIBUTOR_DISPLAY_REASON",
    "MEDIA_KINDS",
    "proposal_set_content_address",
    "PROPOSAL_SCHEMA",
    "SUBTITLE_SEGMENT_DECORATED_CONSENSUS_REASON",
    "SUBTITLE_SEGMENT_PROVIDER_DISSENT_REASON",
    "SUBTITLE_SEGMENT_UNCORROBORATED_REASON",
    "SegmentCorroboration",
    "SubtitleSegmentEvidence",
    "ProposalAlternative",
    "ProposalAssessment",
    "ProposalOutcome",
    "ProposalResult",
    "ProposalScope",
    "ProposalSet",
    "ProposalValue",
    "ProposalValueError",
    "ProposalValueKind",
    "bibliographic_tokens",
    "case_series_names",
    "evaluate_report",
    "ignored_policy_targets",
    "mark_stripped_letters",
    "mark_stripped_member",
    "mark_stripped_title",
    "names_another_book_than_the_link",
    "only_another_book",
    "other_book_references",
    "same_name_letters",
    "script_changed_title",
    "provider_candidate_represents_target_work",
    "segment_corroboration",
    "series_bundle_dominates",
    "strip_series_names",
    "subtitle_restates_series",
    "subtitle_segment_evidence",
    "title_strip_series_label",
    "work_route_cover_offered",
    "work_route_cover_sources",
]
