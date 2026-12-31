"""Closed, neutral metadata-evidence report for one selected EPUB."""

from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from dataclasses import InitVar, dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
from functools import lru_cache
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Callable, Literal, Mapping, Self, TypedDict, cast

from mechanical_librarian.domain.audio_inspection import (
    MAX_AUDIO_TRACKS,
    MAX_DURATION_MILLISECONDS,
    MAX_OBSERVED_CHARACTERS,
    AudioChapter,
    AudioChapterComposition,
    AudioEmbeddedCover,
    AudioEvidenceSurface,
    AudioInspectionField,
    AudioInspectionLimits,
    AudioObservation,
    AudioObservationKind,
    AudioPerformanceType,
    AudioSidecarBinding,
    AudioSidecarByteOrderMark,
    AudioSidecarByteOrderMarkFact,
    AudioSidecarDigest,
    AudioSidecarKind,
    AudioSidecarRefusal,
    AudioSidecarShadow,
    AudioSidecarShadowField,
    AudioSidecarStrippedLimit,
    AudioTrackDigest,
    normalize_duration_seconds,
)
from mechanical_librarian.domain.audio_inspection import (
    MAX_CHAPTERS as MAX_AUDIO_CHAPTERS,
)
from mechanical_librarian.domain.audio_inspection import (
    MAX_FACTS as MAX_AUDIO_FACTS,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
    CoverContext,
    CoverContextField,
    CoverDesignation,
    CoverEvidenceError,
    CoverFinalHost,
    CoverProvenance,
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
    CoverTruncationReason,
    EpubCoverRecovery,
    publication_ready,
)
from mechanical_librarian.domain.cover_rules import CoverMeasures
from mechanical_librarian.domain.edition_words import (
    DRAMATIZED,
    closing_edition_cut,
    edition_kind,
)
from mechanical_librarian.domain.epub_inspection import (
    DateEvent,
    DatePrecision,
)
from mechanical_librarian.domain.epub_inspection import (
    normalize_date_value as _normalize_date_value,
)
from mechanical_librarian.domain.evidence_bounds import (
    EvidenceValueError,
    formatted_description_text,
    validate_formatted_description,
    validate_incumbent_description,
    validate_projection_text,
    validate_role_projection,
    validate_source_description,
    without_spelling_marks,
)
from mechanical_librarian.domain.failure_diagnostics import (
    FailureCategory,
    FailureComponent,
    FailureDiagnostic,
    FailureStage,
    diagnostics_are_canonical,
)
from mechanical_librarian.domain.field_outcomes import library_languages_valid
from mechanical_librarian.domain.kindle_inspection import (
    KINDLE_FILE_FORMATS,
    KINDLE_HEADER_BASIS,
    KindleHeaderSection,
)
from mechanical_librarian.domain.validation import (
    bounded_integer,
    literal,
    non_negative_integer,
)
from mechanical_librarian.domain.work_identity import (
    BAND_TITLE_PRODUCTIONS,
    CORROBORATED_TITLE_APPLICATION,
    CORROBORATED_TITLE_PRODUCTION,
    PRODUCER_CREDIT_SUFFIXES,
    PROVIDER_UNABRIDGED_APPLICATION,
    SCRIPT_SPELLING_PRODUCTION,
    WorkDispatchLineage,
    WorkDispatchRung,
    WorkIdentityAdmission,
    WorkTitleTransformationFamily,
    WorkTitleTransformationLineage,
    _creator_display_pair_possible,
    admit_provider_work_identity,
    closed_author_multiset_equal,
    closed_creator_display_possibility,
    comparison_author,
    direct_work_title_election_matches,
    fold_lone_apostrophes,
    initials_folded_name,
    listed_translator_name,
    narrowing_work_query,
    producer_dramatises,
    replay_provider_work_identity_admission,
    split_credit_suffix,
    title_states_dramatisation,
    without_unabridged_suffix,
    work_dispatch_lineage_from_data,
    work_query_ladder,
    work_title_has_variant_marker,
    work_title_transformation_lineage_from_data,
)
from mechanical_librarian.domain.work_identity import (
    _closed_equal as _closed_title_equal,
)

if TYPE_CHECKING:
    from mechanical_librarian.domain.owner_link import OwnerLinkLookup

# v87: a Hardcover January 1 date states its year alone and keeps its supplied
# text, where v86 read it as a full date, so a v86 report cannot be read as
# current (#2218). v88: an owner link says whether the owner saw both running
# times when they chose it (`runtime_confirmed`, #2220). v89: a translator a
# source lists inside its authors is a translator claim keeping the credit as
# listed (`listed_credit`), no longer an author (#1878). v90: an audiobook's
# iTunes lane keeps every listing that matches, where v89 refused a page of
# several, so a set v89 kept as refused no longer replays (#2640). v91: an AZW3
# or MOBI file's header section (`local.kindle`) and the `kindle_header` basis
# (#751). v92: a product whose title or authors another spelling makes equal is
# admitted (`script_spelling`), so a set v91 refused no longer replays (#2790).
# v93: an Audible listing keeps whether it is abridged (`recording_cut`), which
# refuses a set v92 admitted for a title labelled the other way (#2797).
# v94: thirteen digits are an ISBN only under 978 or 979, and an owner link read
# by ISBN to one that is not reads `not_an_isbn` (#2452).
# v95: each manifest track states its declared disc, and sequence is the
# declared track number, not the play position (#1343).
# v96: a Hardcover genre is read from its readers' votes and states how many it
# has (`votes`), where v95 read a book's first 32 taggings (#1347).
REPORT_SCHEMA = "metadata-report-v96"
COMPARISON_VERSION = "closed-title-creator-publication-work-identity-v8"
# The physical SQLite schema separately fingerprints this exact report shape,
# so any earlier development database fails closed under the clean-schema rule.
MAX_REPORT_BYTES = 2_097_152
MAX_CANDIDATES = 5
# The genres a record names a dramatisation by, folded as compared, and the
# edition statements that name one (#1880).
DRAMA_GENRES = frozenset({"radio drama", "audio drama", "hörspiel"})
_DRAMATISED_EDITION_STATEMENTS = DRAMA_GENRES | {
    "dramatized",
    "dramatised",
    "dramatization",
    "dramatisation",
}
# What a listing or a title's label can say of how a recording was cut (#2797).
RECORDING_CUTS = frozenset({"abridged", "unabridged"})
# Refused edition identities one WORK lane can add to its observation's
# retained set (#1355): every rung of the longest ladder, four, each
# answering at most `MAX_CANDIDATES` products.
MAX_IDENTITY_REFUSED_PER_LANE = 4 * MAX_CANDIDATES
# What retained refused WORK answers may add to a report's canonical document
# (#1355); report construction drops them before anything else.
MAX_IDENTITY_REFUSED_BYTES = 524_288
# Hardcover audio editions one observation retains (#962). Only editions that
# credit a narrator and state a runtime inside the tight band of the recording
# are kept, and a work has a handful at most.
MAX_AUDIO_EDITIONS = 16
# Band-first recording-lookup hints an item keeps (#1257). #1246 found at most 2
# refused tight-band products per item on the retained snapshot.
MAX_RECORDING_LOOKUP_HINTS = 2
_RECORDING_LOOKUP_HINT_BASIS = "runtime_within_tight_band"
MAX_PROVIDER_EVIDENCE = 128
# One provider chapter vector holds at most the chapter count the local
# inspector itself admits (ADR-0063), so neither side of a comparison can be
# longer than the other can ever be.  At five candidates a full vector costs
# roughly 30 KB of the 2 MiB document, which is why it is the one bounded
# structure on `ProviderEvidence` rather than a free-form value.
MAX_PROVIDER_CHAPTER_DURATIONS = 1_024
MAX_AUDIO_SIDECARS = AudioInspectionLimits.HARD_CAPS["sidecar_documents"]
# Whole seconds. Provider runtimes arrive minute-granular, so an agreement band
# rather than equality is the only comparison that can be true of both sides.
# This decides whether a stated duration claim links to a local one at all.
# The corroboration gate's own `RUNTIME_BAND_TIGHT_SECONDS` is a separate
# parameter that states the same number today and is retuned separately
# (ADR-0064, #967).
DURATION_AGREEMENT_BAND_SECONDS = 90
# The marketplaces an ASIN lookup may resolve in, US first. ADR-0061 makes ASIN
# a marketplace-scoped identifier, so the resolving marketplace travels with the
# evidence rather than being assumed.
AUDIOBOOK_MARKETPLACES = (
    "us",
    "uk",
    "de",
    "fr",
    "au",
    "in",
    "ca",
    "jp",
    "it",
    "es",
)
# The language bases each marketplace's catalogue is in; Canada's carries
# English and French. Read as a library's search order (#1315) and as the
# language a regional product's text is in (#1317).
AUDIOBOOK_MARKETPLACE_LANGUAGES: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "us": ("en",),
        "uk": ("en",),
        "de": ("de",),
        "fr": ("fr",),
        "au": ("en",),
        "in": ("en",),
        "ca": ("en", "fr"),
        "jp": ("ja",),
        "it": ("it",),
        "es": ("es",),
    }
)
# The four authorities that observe a recording rather than a printed edition.
# Only these state a running time, a narrator, or a marketplace, so only these
# reach the corroboration gate that widens a work admission to an edition one.
AUDIOBOOK_PROVIDER_AUTHORITIES = frozenset(
    {"audible_catalog", "audiosilo", "audnexus", "itunes_search"}
)
# The audiobook authorities asked for a cover alone (ADR-0061 clause 9, #1779).
# Their observation stays in an audio report so its cover binds, but nothing
# else reads it there: see `provider_supplies_field_evidence`.
COVER_ONLY_AUDIOBOOK_AUTHORITIES = frozenset({"itunes_search"})
MAX_CONTRIBUTIONS = 16
MAX_SERIES = 16
MAX_TAGS = 32
# The most votes a genre claim states; a source's count above it is not one.
MAX_GENRE_VOTES = 2_147_483_647
MAX_SCALAR_CHARACTERS = 512
MAX_DESCRIPTION_CHARACTERS = 16_384
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_REPORT_ID = re.compile(r"^report_[0-9a-f]{64}$")
_REFERENCE = re.compile(r"^(?:local|provider)_[0-9a-f]{64}$")
_EXPLICIT_TIMESTAMP_OFFSET = re.compile(r"(?:Z|[+-]\d{2}:\d{2})$")
_LANE_IDENTITY = re.compile(r"^lane_[0-9a-f]{64}$")
_LANE_CANDIDATE_REFERENCE = re.compile(r"^lane_candidate_[0-9a-f]{64}$")
# The whole shape of a canonical ASIN and nothing else: ten upper-case ASCII
# alphanumerics.  ADR-0061 admits ISBN-10-shaped ASINs without prefix filtering
# -- 17 of the reference library's 103 known ASINs are shaped that way and all
# are genuine -- so a `B0` filter here would refuse real identifiers.
_CANONICAL_ASIN = re.compile(r"^[0-9A-Z]{10}$")
_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_PROVIDER_ACCESS_TIME = re.compile(
    r"^[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])"
    r"T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]\.[0-9]{6}Z$"
)


class ReportValueError(ValueError):
    """A report or report input is outside the closed 0.4 contract."""


class ReportSizeError(ReportValueError):
    """A report being built is over `MAX_REPORT_BYTES` after every drop.

    Typed apart so a caller can name an item too large to report (#1798)
    without catching any other report refusal.  ``size`` is the report's
    measured byte length, so a one-file audiobook can be prepared again with
    claims that cover what is over (#2130). It carries the providers'
    statuses, because a provider that refused access is still the run's
    concern when the item it was asked about cannot be reported.
    """

    def __init__(
        self,
        message: str,
        size: int,
        statuses: tuple[ProviderStatus, ...] = (),
    ) -> None:
        super().__init__(message)
        self.size = size
        self.statuses = statuses


def provider_access_time(timestamp: float) -> str:
    """Return one canonical UTC access time from an injected epoch clock."""
    if type(timestamp) not in {int, float} or isinstance(timestamp, bool):
        raise ReportValueError("provider access clock is invalid")
    try:
        finite = math.isfinite(timestamp)
    except OverflowError:
        finite = False
    if not finite:
        raise ReportValueError("provider access clock is invalid")
    try:
        observed = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise ReportValueError("provider access clock is invalid") from None
    return observed.isoformat(timespec="microseconds").replace("+00:00", "Z")


def validate_provider_access_time(value: object) -> str:
    """Validate the exact persisted provider-access timestamp language."""
    if type(value) is not str or _PROVIDER_ACCESS_TIME.fullmatch(value) is None:
        raise ReportValueError("provider access time is invalid")
    try:
        observed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise ReportValueError("provider access time is invalid") from None
    if observed.isoformat(timespec="microseconds").replace("+00:00", "Z") != value:
        raise ReportValueError("provider access time is invalid")
    return value


class ClaimKind(StrEnum):
    TITLE = "title"
    SUBTITLE = "subtitle"
    CREATOR = "creator"
    CONTRIBUTOR = "contributor"
    SERIES = "series"
    SERIES_SEQUENCE = "series_sequence"
    ISBN = "isbn"
    ASIN = "asin"
    PUBLICATION_DATE = "publication_date"
    DATE_EVENT = "date_event"
    CONTEXTUAL_CREDIT = "contextual_credit"
    PUBLISHER = "publisher"
    DESCRIPTION = "description"
    LANGUAGE = "language"
    SUBJECT = "subject"
    IMPRINT = "imprint"
    GENRE = "genre"
    TAG = "tag"
    DURATION = "duration"
    PERFORMANCE_TYPE = "performance_type"
    ADULT_PRODUCT = "adult_product"


class ProviderEvidenceKind(StrEnum):
    AUTHOR_IDENTITY = "author_identity"
    CONTRIBUTOR_IDENTITY = "contributor_identity"
    REVISION = "revision"
    LAST_MODIFIED = "last_modified"
    OCLC = "oclc"
    LCCN = "lccn"
    WIKIDATA = "wikidata"
    SUBJECT = "subject"
    PERSON = "person"
    PLACE = "place"
    TIME = "time"
    DEWEY_CLASSIFICATION = "dewey_classification"
    LC_CLASSIFICATION = "lc_classification"
    PHYSICAL_FORMAT = "physical_format"
    PAGE_COUNT = "page_count"
    PAGINATION = "pagination"
    PUBLICATION_PLACE = "publication_place"
    COPYRIGHT_DATE = "copyright_date"
    PUBLICATION_DATE_TEXT = "publication_date_text"
    EDITION_WORK_RELATION = "edition_work_relation"
    EDITION_WORK_RELATION_CONTRADICTION = "edition_work_relation_contradiction"
    FIRST_PUBLICATION_DATE = "first_publication_date"
    EDITION_COVER_ID = "edition_cover_id"
    WORK_COVER_ID = "work_cover_id"
    RESPONSIBILITY_STATEMENT = "responsibility_statement"
    DISTRIBUTOR = "distributor"
    EDITION_STATEMENT = "edition_statement"
    TRANSLATION_STATEMENT = "translation_statement"
    EDITION_DESCRIPTION = "edition_description"
    SEARCH_PUBLISHER = "search_publisher"
    SEARCH_PUBLICATION_DATE = "search_publication_date"
    SEARCH_LANGUAGE = "search_language"
    SEARCH_EDITION = "search_edition"
    TAXONOMY = "taxonomy"
    DESCRIPTION_TRANSFORMATION = "description_transformation"
    # The marketplace an ASIN lookup actually resolved in. An ASIN is
    # marketplace-scoped, so provenance that omits the marketplace names no
    # identity at all.
    ASIN_MARKETPLACE = "asin_marketplace"
    # A recording's bounded structure: chapter count, total runtime, and the
    # per-chapter duration vector the corroboration rules align against.
    CHAPTER_STRUCTURE = "chapter_structure"
    # Whether a listing says its recording is abridged or unabridged. Audible
    # calls dramatised recordings unabridged, so this is compared with a
    # title's own abridged or unabridged label and with nothing else (#2797).
    RECORDING_CUT = "recording_cut"


class DateLinkConfidence(StrEnum):
    """Whether a provider date is safely linked to its stated event and scope."""

    EXPLICIT = "explicit"
    UNRESOLVED = "unresolved"


class WorkIdentityContradiction(StrEnum):
    """Whether complete retained work evidence contradicts the exact target."""

    EXPLICIT = "explicit_contradiction"
    NOT_CONTRADICTED = "not_contradicted"
    UNAVAILABLE = "unavailable"


class FieldState(StrEnum):
    """Closed outcome vocabulary for each local metadata field."""

    VALID = "valid"
    ABSENT = "absent"
    MALFORMED = "malformed"
    OVERSIZED = "oversized"
    UNSUPPORTED = "unsupported"
    UNTYPED = "untyped"
    INAPPLICABLE = "inapplicable"


class FieldSource(StrEnum):
    EPUB = "epub"
    TARGET_METADATA = "target_metadata"
    AUDIO_TAG = "audio_tag"
    AUDIO_SIDECAR = "audio_sidecar"
    AUDIO_PATH = "audio_path"
    PRIOR_ADMISSION = "prior_admission"
    KINDLE_HEADER = "kindle_header"


# Which local-claim bases each owner-facing source buckets.  This mapping is
# the only definition of the set: `CLAIM_BASES` is derived from it below and
# `LocalClaim` refuses any basis outside it, so a basis cannot exist without an
# owner-facing source that `derive_field_results` will bucket it under.
_SOURCE_CLAIM_BASES: Mapping[FieldSource, frozenset[str]] = MappingProxyType(
    {
        FieldSource.EPUB: frozenset({"opening_matter", "package_metadata"}),
        FieldSource.TARGET_METADATA: frozenset({"target_metadata"}),
        FieldSource.AUDIO_TAG: frozenset({"embedded_tag"}),
        FieldSource.AUDIO_SIDECAR: frozenset({"sidecar"}),
        FieldSource.AUDIO_PATH: frozenset({"path"}),
        FieldSource.PRIOR_ADMISSION: frozenset({"prior_admission"}),
        FieldSource.KINDLE_HEADER: frozenset({KINDLE_HEADER_BASIS}),
    }
)
CLAIM_BASES = frozenset(
    basis for bases in _SOURCE_CLAIM_BASES.values() for basis in bases
)
# A book file's own title is read without its soft hyphens (#2522, #751).
_FILE_TITLE_BASES = (
    _SOURCE_CLAIM_BASES[FieldSource.EPUB]
    | _SOURCE_CLAIM_BASES[FieldSource.KINDLE_HEADER]
)
# An owner link's identifier (#1477, ADR-0104) is a claim too, but only as a
# lane input: like a companion EPUB's claims it never enters a report's local
# claims, so it has no owner-facing source and is never a field value.
OWNER_LINK_CLAIM_BASIS = "owner_link"
# The bases whose ASIN was stated *about* a recording rather than read off it:
# the one the target asserts, and the one an earlier preparation of the same
# track set admitted and this one carries forward (#1316). Neither is one of the
# item's own identifier surfaces, so neither settles identity or is offered as
# a local value; each only names a product to look up, whose answer the runtime
# band and the narrator gate still judge (ADR-0061, ADR-0088).
ASSERTED_ASIN_BASES = frozenset({"target_metadata", "prior_admission"})


class TargetDestination(StrEnum):
    TITLE = "title"
    SUBTITLE = "subtitle"
    AUTHORS = "authors"
    NARRATORS = "narrators"
    SERIES = "series"
    GENRES = "genres"
    PUBLISHED_YEAR = "publishedYear"
    PUBLISHED_DATE = "publishedDate"
    PUBLISHER = "publisher"
    DESCRIPTION = "description"
    ISBN = "isbn"
    ASIN = "asin"
    LANGUAGE = "language"
    EXPLICIT = "explicit"
    TAGS = "tags"
    COVER = "cover"


class TargetFieldState(StrEnum):
    VALUE = "value"
    MISSING = "missing"
    NULL = "null"
    EMPTY = "empty"
    UNLOADED = "unloaded"
    MALFORMED = "malformed"
    OVERSIZED = "oversized"


@dataclass(frozen=True, slots=True)
class TargetSeries:
    name: str
    sequence: str | None = None

    def __post_init__(self) -> None:
        _projection_text(self.name, "target series name", MAX_SCALAR_CHARACTERS)
        if self.sequence is not None:
            _projection_text(
                self.sequence, "target series sequence", MAX_SCALAR_CHARACTERS
            )

    def to_data(self) -> dict[str, str | None]:
        return {"name": self.name, "sequence": self.sequence}


@dataclass(frozen=True, slots=True)
class RecordingCorroboration:
    """What the corroborated admission rule reads off the target (#1307).

    The recording's own narrators and series memberships as the target
    records them. Its local claims travel beside it, so this holds only what
    the claims do not.
    """

    narrators: tuple[str, ...] = ()
    series: tuple[TargetSeries, ...] = ()

    def __post_init__(self) -> None:
        if (
            type(self.narrators) is not tuple
            or any(type(value) is not str or not value for value in self.narrators)
            or type(self.series) is not tuple
            or any(type(value) is not TargetSeries for value in self.series)
        ):
            raise ReportValueError("recording corroboration is invalid")


def recording_corroboration(
    fields: tuple[TargetField, ...],
) -> RecordingCorroboration:
    """Read the target's narrators and series for the corroborated rule (#1307)."""
    narrators: tuple[str, ...] = ()
    series: tuple[TargetSeries, ...] = ()
    for field in fields:
        if field.state is not TargetFieldState.VALUE or type(field.value) is not tuple:
            continue
        if field.destination is TargetDestination.NARRATORS:
            narrators = tuple(
                value for value in field.value if type(value) is str and value
            )
        elif field.destination is TargetDestination.SERIES:
            series = tuple(
                value for value in field.value if type(value) is TargetSeries
            )
    return RecordingCorroboration(narrators, series)


@dataclass(frozen=True, slots=True)
class TargetField:
    destination: TargetDestination
    state: TargetFieldState
    value: str | bool | tuple[str, ...] | tuple[TargetSeries, ...] | None = None
    # Whether writing this description's value back reproduces the form the
    # library stores it in (#1424). Only a description value can be restorable,
    # and only a description carries the flag.
    restorable: bool = False
    # The description's formatted copy, Mechanical Librarian's own
    # serialisation of the stored markup from a closed set of tags (#1995,
    # ADR-0107). Only a description value carries one.
    formatted: str | None = None

    def __post_init__(self) -> None:
        if (
            type(self.destination) is not TargetDestination
            or type(self.state) is not TargetFieldState
            or type(self.restorable) is not bool
            or (
                (self.restorable or self.formatted is not None)
                and (
                    self.destination is not TargetDestination.DESCRIPTION
                    or self.state is not TargetFieldState.VALUE
                )
            )
        ):
            raise ReportValueError("target field is invalid")
        if self.formatted is not None:
            _formatted_text(self.formatted, "target formatted description", self.value)
        if self.state is not TargetFieldState.VALUE:
            if self.value is not None:
                raise ReportValueError("nonvalue target field has a value")
            return
        if self.destination is TargetDestination.EXPLICIT:
            if type(self.value) is not bool:
                raise ReportValueError("target explicit field is invalid")
            return
        if self.destination is TargetDestination.SERIES:
            if (
                type(self.value) is not tuple
                or not self.value
                or len(self.value) > MAX_SERIES
                or any(type(item) is not TargetSeries for item in self.value)
            ):
                raise ReportValueError("target series field is invalid")
            return
        if self.destination in {
            TargetDestination.AUTHORS,
            TargetDestination.NARRATORS,
            TargetDestination.GENRES,
            TargetDestination.TAGS,
        }:
            maximum = (
                MAX_CONTRIBUTIONS
                if self.destination
                in {
                    TargetDestination.AUTHORS,
                    TargetDestination.NARRATORS,
                }
                else MAX_TAGS
            )
            if (
                type(self.value) is not tuple
                or not self.value
                or len(self.value) > maximum
                or any(type(item) is not str for item in self.value)
            ):
                raise ReportValueError("target list field is invalid")
            for item in self.value:
                _projection_text(item, "target list value", MAX_SCALAR_CHARACTERS)
            return
        if type(self.value) is not str or not self.value:
            raise ReportValueError("target scalar field is invalid")
        if self.destination is TargetDestination.DESCRIPTION:
            try:
                validate_incumbent_description(
                    self.value, "target scalar value", MAX_DESCRIPTION_CHARACTERS
                )
            except EvidenceValueError as error:
                raise ReportValueError("target scalar value is invalid") from error
        else:
            _projection_text(self.value, "target scalar value", MAX_SCALAR_CHARACTERS)

    def to_data(self) -> dict[str, object]:
        value: object = self.value
        # `__post_init__` rejects a SERIES field whose value is anything but a
        # non-empty tuple of TargetSeries.
        if self.destination is TargetDestination.SERIES and self.value is not None:
            value = [
                item.to_data() for item in cast("tuple[TargetSeries, ...]", self.value)
            ]
        elif type(self.value) is tuple:
            value = list(self.value)
        data: dict[str, object] = {
            "destination": self.destination.value,
            "state": self.state.value,
            "value": value,
        }
        if self.destination is TargetDestination.DESCRIPTION:
            data["restorable"] = self.restorable
            data["formatted"] = self.formatted
        return data


@dataclass(frozen=True, slots=True)
class FieldSourceResult:
    source: FieldSource
    state: FieldState

    def __post_init__(self) -> None:
        if type(self.source) is not FieldSource or type(self.state) is not FieldState:
            raise ReportValueError("field source result is invalid")

    def to_data(self) -> dict[str, str]:
        return {"source": self.source.value, "state": self.state.value}


@dataclass(frozen=True, slots=True)
class RearClaimProvenance:
    resource_identity: str
    spine_ordinal: int
    tail_slot: int
    marker: str
    citation: str

    def __post_init__(self) -> None:
        if (
            _DIGEST.fullmatch(self.resource_identity) is None
            or type(self.spine_ordinal) is not int
            or self.spine_ordinal < 1
            or type(self.tail_slot) is not int
            or not 1 <= self.tail_slot <= 8
        ):
            raise ReportValueError("rear claim provenance is invalid")
        _projection_text(self.marker, "rear marker", 64)
        _projection_text(self.citation, "rear citation", 280)

    def to_data(self) -> dict[str, object]:
        return {
            "citation": self.citation,
            "marker": self.marker,
            "resource_identity": self.resource_identity,
            "spine_ordinal": self.spine_ordinal,
            "tail_slot": self.tail_slot,
        }


@dataclass(frozen=True, slots=True)
class FieldResult:
    """Closed aggregate state for one field, independent of source claims."""

    kind: ClaimKind
    state: FieldState
    sources: tuple[FieldSourceResult, ...] = ()

    def __post_init__(self) -> None:
        if type(self.kind) is not ClaimKind or type(self.state) is not FieldState:
            raise ReportValueError("field result is invalid")
        if (
            type(self.sources) is not tuple
            or any(type(value) is not FieldSourceResult for value in self.sources)
            or (
                self.sources
                and tuple(value.source for value in self.sources) != tuple(FieldSource)
            )
        ):
            raise ReportValueError("field result sources are invalid")

    def to_data(self) -> dict[str, object]:
        return {
            "kind": self.kind.value,
            "state": self.state.value,
            "sources": [value.to_data() for value in self.sources],
        }


class ProviderStatus(StrEnum):
    DISABLED = "disabled"
    INSUFFICIENT_INPUT = "insufficient_input"
    CANDIDATES = "candidates"
    NO_MATCH = "no_match"
    AUTHENTICATION = "authentication"
    AUTHORIZATION = "authorization"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    INCOMPLETE = "incomplete"
    MALFORMED = "malformed"
    OVERSIZED = "oversized"
    CANDIDATE_LIMIT_EXCEEDED = "candidate_limit_exceeded"
    QUERY_LIMIT_EXCEEDED = "query_limit_exceeded"
    # AudioSilo is asked only when no Audible or Audnexus answer in the same
    # pass admitted a recording by stated runtime (#1309, ADR-0061 clause 9).
    NOT_NEEDED = "not_needed"


# A lane that ended in one of these may answer differently when it is asked
# again, so provider recovery retries it and a carried admission survives it.
PROVIDER_RECOVERY_ELIGIBLE_STATUSES = frozenset(
    {
        ProviderStatus.AUTHENTICATION,
        ProviderStatus.AUTHORIZATION,
        ProviderStatus.RATE_LIMITED,
        ProviderStatus.UNAVAILABLE,
        ProviderStatus.INCOMPLETE,
    }
)


class DispatchOutcome(StrEnum):
    """How one audiobook lane's dispatch ended (#1258).

    An outcome rather than a stage, so it never reads as an ADR-0017 diagnostic
    stage or a stage-timing one. `empty_or_refused` is the honest outcome of a
    WORK lane whose provider does not record refusals.
    """

    ADMITTED = "admitted"
    EMPTY = "empty"
    REFUSED = "refused"
    OVERFLOW = "overflow"
    UNAVAILABLE = "unavailable"
    STARVED = "starved"
    NOT_DISPATCHED = "not_dispatched"
    EMPTY_OR_REFUSED = "empty_or_refused"


# The one outcome each lane status allows, beside the two statuses that need
# more than the status: a no-match lane's ladder and an incomplete lane's cause.
_DISPATCH_OUTCOMES = {
    ProviderStatus.CANDIDATES: DispatchOutcome.ADMITTED,
    ProviderStatus.CANDIDATE_LIMIT_EXCEEDED: DispatchOutcome.OVERFLOW,
    ProviderStatus.INCOMPLETE: DispatchOutcome.UNAVAILABLE,
    ProviderStatus.UNAVAILABLE: DispatchOutcome.UNAVAILABLE,
    ProviderStatus.RATE_LIMITED: DispatchOutcome.UNAVAILABLE,
    ProviderStatus.AUTHENTICATION: DispatchOutcome.UNAVAILABLE,
    ProviderStatus.AUTHORIZATION: DispatchOutcome.UNAVAILABLE,
    ProviderStatus.MALFORMED: DispatchOutcome.UNAVAILABLE,
    ProviderStatus.OVERSIZED: DispatchOutcome.UNAVAILABLE,
    ProviderStatus.INSUFFICIENT_INPUT: DispatchOutcome.NOT_DISPATCHED,
    ProviderStatus.DISABLED: DispatchOutcome.NOT_DISPATCHED,
    ProviderStatus.NOT_NEEDED: DispatchOutcome.NOT_DISPATCHED,
}


@dataclass(frozen=True, slots=True)
class ProviderRequestAccounting:
    """Closed aggregate-safe accounting for one provider observation."""

    logical_requests: int = 0
    initial_dispatches: int = 0
    retry_dispatches: int = 0
    replays: int = 0
    undispatched_incomplete: int = 0

    def __post_init__(self) -> None:
        values = (
            self.logical_requests,
            self.initial_dispatches,
            self.retry_dispatches,
            self.replays,
            self.undispatched_incomplete,
        )
        if any(type(value) is not int or value < 0 for value in values):
            raise ReportValueError("provider request accounting is invalid")
        if self.logical_requests != (
            self.initial_dispatches + self.replays + self.undispatched_incomplete
        ):
            raise ReportValueError(
                "provider logical request accounting is inconsistent"
            )
        if self.retry_dispatches and not self.initial_dispatches:
            raise ReportValueError("provider retry request accounting is inconsistent")

    def to_data(self) -> dict[str, int]:
        return {
            "initial_dispatches": self.initial_dispatches,
            "logical_requests": self.logical_requests,
            "replays": self.replays,
            "retry_dispatches": self.retry_dispatches,
            "undispatched_incomplete": self.undispatched_incomplete,
        }


class ProviderQueryKind(StrEnum):
    NONE = "none"
    DISCOVERY = "discovery"
    ISBN = "isbn"
    WORK = "work"
    ASIN = "asin"
    # An owner link's record read by its key (#1477, ADR-0104): a Hardcover
    # book id, an Open Library key or an Inventaire URI.
    LINK = "link"
    # A carried record read by its key once a scheduled search let it go
    # (#1353, ADR-0111): never an owner link's lane.
    RECORD = "record"


PROVIDER_LANE_KINDS = frozenset(
    {
        ProviderQueryKind.ISBN,
        ProviderQueryKind.WORK,
        ProviderQueryKind.ASIN,
        ProviderQueryKind.LINK,
        ProviderQueryKind.RECORD,
    }
)
# The sources whose matched record a scheduled search looks up by its key
# before letting it go (#1353, ADR-0111), each with the grammar of the
# candidate identity it carries: a Hardcover book, an Open Library edition,
# an Inventaire work.
RECORD_LOOKUP_SOURCES = frozenset({"hardcover", "open_library", "inventaire"})
_CARRIED_RECORD_IDENTITY = {
    "hardcover": re.compile(r"hardcover-work-[0-9]{10}"),
    "open_library": re.compile(r"open-library-edition-OL[1-9][0-9]{0,11}M"),
    "inventaire": re.compile(
        r"inventaire-work-(?:wd-Q[1-9][0-9]{0,11}|inv-[0-9a-f]{32})"
    ),
}


@dataclass(frozen=True, slots=True)
class CarriedRecord:
    """The one record a source matched in the current report of this file.

    Carried into the next scheduled search's report as a fact of its own, so
    that search's `record` lane, a provider-retry successor and replay all
    read it from the report (#1353, ADR-0111).
    """

    provider: str
    authority: str
    identity: str

    def __post_init__(self) -> None:
        if (
            type(self.provider) is not str
            or re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", self.provider) is None
            or self.authority not in RECORD_LOOKUP_SOURCES
            or type(self.identity) is not str
            or _CARRIED_RECORD_IDENTITY[self.authority].fullmatch(self.identity) is None
        ):
            raise ReportValueError("carried record is invalid")

    @property
    def key(self) -> str:
        """What the source reads the record by: a book id, an edition key or
        an entity URI."""
        if self.authority == "hardcover":
            return str(int(self.identity.removeprefix("hardcover-work-")))
        if self.authority == "open_library":
            return "/books/" + self.identity.removeprefix("open-library-edition-")
        return self.identity.removeprefix("inventaire-work-").replace("-", ":", 1)

    @property
    def lane_identity(self) -> str:
        return discovery_lane_identity(
            {
                "kind": ProviderQueryKind.RECORD.value,
                "provider": self.provider,
                "record": self.identity,
            }
        )

    def to_data(self) -> dict[str, str]:
        return {
            "authority": self.authority,
            "identity": self.identity,
            "provider": self.provider,
        }


def carried_record_identity(authority: str, candidate: ProviderCandidate) -> str | None:
    """The record a lookup source carries for this candidate (#1353, ADR-0111).

    The candidate itself when it is in the grammar the source carries, else
    the work it belongs to: a Hardcover edition stands for its book. None when
    neither is a record the source can read by key.
    """
    grammar = _CARRIED_RECORD_IDENTITY[authority]
    return next(
        (
            value
            for value in (candidate.identity, candidate.work_identity)
            if grammar.fullmatch(value) is not None
        ),
        None,
    )


def carried_record_from_data(value: object) -> CarriedRecord:
    item = _object(value, {"authority", "identity", "provider"})
    return CarriedRecord(item["provider"], item["authority"], item["identity"])


PROVIDER_AUTHORITIES = frozenset(
    {
        None,
        "audible_catalog",
        "audiosilo",
        "audnexus",
        "google_books",
        "hardcover",
        "itunes_search",
        "inventaire",
        "open_library",
    }
)


class Comparison(StrEnum):
    AGREEMENT = "agreement"
    DISAGREEMENT = "disagreement"
    INCOMPATIBLE = "incompatible"
    NOT_COMPARABLE = "not_comparable"


class ComparisonMethod(StrEnum):
    """Closed explanation for one deterministic comparison outcome."""

    NONE = "none"
    EXACT = "exact"
    CLOSED_FIELD_NORMALIZATION = "closed_field_normalization"
    UNICODE_CASE_WHITESPACE = "unicode_case_whitespace"
    TYPOGRAPHIC_PUNCTUATION = "typographic_punctuation"
    CONSERVATIVE_COMMA_INVERSION = "conservative_comma_inversion"
    STRUCTURAL_IDENTITY_BINDING = "structural_identity_binding"
    DATE_PRECISION_COMPATIBILITY = "date_precision_compatibility"
    # Two running times that name the same recording within the agreement band.
    # Only a `DURATION` claim reaches it, and only an audiobook provider states
    # one, so no ebook comparison changes shape.
    DURATION_BAND_AGREEMENT = "duration_band_agreement"


class PublicationDateRelation(StrEnum):
    """Closed relation between two bounded publication-date observations."""

    EXACT = "exact"
    MONTH_COMPATIBLE = "month_compatible"
    YEAR_COMPATIBLE = "year_compatible"
    FINER_CONFLICT = "finer_conflict"
    EVENT_INCOMPATIBLE = "event_incompatible"
    MANIFESTATION_INCOMPATIBLE = "manifestation_incompatible"


class IdentifierRelation(StrEnum):
    """Closed relationship between an ISBN claim and the selected ebook."""

    ACCEPTED = "accepted"
    ASSOCIATED = "associated"
    RECORDING_ASSOCIATED = "recording_associated"
    UNRELATED = "unrelated"
    INVALID = "invalid"
    UNRESOLVED = "unresolved"


class IdentifierEvidenceBasis(StrEnum):
    """Closed, deterministic reason for an ISBN relationship."""

    RECORDING_ASSOCIATED = "recording_associated"
    EXPLICIT_EBOOK = "explicit_ebook"
    LOCAL_SOURCE_AGREEMENT = "local_source_agreement"
    PROVIDER_IDENTIFIER_AGREEMENT = "provider_identifier_agreement"
    PROVIDER_WORK_IDENTITY = "provider_work_identity"
    PROVIDER_OTHER_WORK = "provider_other_work"
    INVALID_IDENTIFIER = "invalid_identifier"
    INSUFFICIENT_CONTEXT = "insufficient_context"


@dataclass(frozen=True, slots=True)
class IdentifierEvidence:
    """Public-safe ISBN relationship derived from retained claim provenance."""

    reference: str
    relation: IdentifierRelation
    basis: IdentifierEvidenceBasis
    related_references: tuple[str, ...] = ()
    provider: str | None = None
    candidate_identity: str | None = None
    work_identity: str | None = None

    def __post_init__(self) -> None:
        allowed_bases = {
            IdentifierRelation.RECORDING_ASSOCIATED: {
                IdentifierEvidenceBasis.RECORDING_ASSOCIATED
            },
            IdentifierRelation.ACCEPTED: {
                IdentifierEvidenceBasis.EXPLICIT_EBOOK,
                IdentifierEvidenceBasis.LOCAL_SOURCE_AGREEMENT,
                IdentifierEvidenceBasis.PROVIDER_IDENTIFIER_AGREEMENT,
            },
            IdentifierRelation.ASSOCIATED: {
                IdentifierEvidenceBasis.PROVIDER_WORK_IDENTITY,
            },
            IdentifierRelation.UNRELATED: {
                IdentifierEvidenceBasis.PROVIDER_OTHER_WORK,
            },
            IdentifierRelation.INVALID: {
                IdentifierEvidenceBasis.INVALID_IDENTIFIER,
            },
            IdentifierRelation.UNRESOLVED: {
                IdentifierEvidenceBasis.INSUFFICIENT_CONTEXT,
            },
        }
        if (
            _REFERENCE.fullmatch(self.reference) is None
            or type(self.relation) is not IdentifierRelation
            or type(self.basis) is not IdentifierEvidenceBasis
            or self.basis not in allowed_bases.get(self.relation, set())
            or type(self.related_references) is not tuple
            or tuple(sorted(set(self.related_references))) != self.related_references
            or self.reference in self.related_references
            or any(
                _REFERENCE.fullmatch(value) is None for value in self.related_references
            )
        ):
            raise ReportValueError("identifier evidence is invalid")
        provider_values = (
            self.provider,
            self.candidate_identity,
            self.work_identity,
        )
        if self.reference.startswith("local_"):
            if any(value is not None for value in provider_values):
                raise ReportValueError(
                    "local identifier evidence has provider identity"
                )
        elif not self.reference.startswith("provider_") or any(
            value is None for value in provider_values
        ):
            raise ReportValueError("provider identifier evidence lacks identity")
        else:
            _name(self.provider, "identifier evidence provider")
            _text(
                self.candidate_identity,
                "identifier evidence candidate identity",
                128,
            )
            _text(self.work_identity, "identifier evidence work identity", 128)

    def to_data(self) -> dict[str, object]:
        return {
            "basis": self.basis.value,
            "candidate_identity": self.candidate_identity,
            "provider": self.provider,
            "reference": self.reference,
            "related_references": list(self.related_references),
            "relation": self.relation.value,
            "work_identity": self.work_identity,
        }


class ClaimScope(StrEnum):
    WORK = "work"
    EDITION = "edition"


@dataclass(frozen=True, slots=True)
class ComparisonLink:
    local_reference: str | None
    outcome: Comparison
    method: ComparisonMethod = ComparisonMethod.NONE
    publication_date_relation: PublicationDateRelation | None = None
    shared_date_precision: DatePrecision | None = None

    def __post_init__(self) -> None:
        date_relation = self.publication_date_relation
        date_precision = self.shared_date_precision
        if date_relation is None:
            date_valid = date_precision is None
        else:
            date_valid = type(date_relation) is PublicationDateRelation and (
                (
                    date_relation is PublicationDateRelation.EXACT
                    and date_precision
                    in {
                        DatePrecision.YEAR,
                        DatePrecision.MONTH,
                        DatePrecision.DAY,
                    }
                )
                or (
                    date_relation is PublicationDateRelation.FINER_CONFLICT
                    and date_precision
                    in {
                        None,
                        DatePrecision.YEAR,
                        DatePrecision.MONTH,
                        DatePrecision.DAY,
                    }
                )
                or (
                    date_relation is PublicationDateRelation.MONTH_COMPATIBLE
                    and date_precision is DatePrecision.MONTH
                )
                or (
                    date_relation is PublicationDateRelation.YEAR_COMPATIBLE
                    and date_precision is DatePrecision.YEAR
                )
                or (
                    date_relation
                    in {
                        PublicationDateRelation.EVENT_INCOMPATIBLE,
                        PublicationDateRelation.MANIFESTATION_INCOMPATIBLE,
                    }
                    and date_precision is None
                )
            )
        if (
            (
                self.local_reference is not None
                and (
                    _REFERENCE.fullmatch(self.local_reference) is None
                    or not self.local_reference.startswith("local_")
                )
            )
            or (
                self.local_reference is None
                and date_relation
                is not PublicationDateRelation.MANIFESTATION_INCOMPATIBLE
            )
            or type(self.outcome) is not Comparison
            or type(self.method) is not ComparisonMethod
            or not date_valid
            or (
                self.outcome is Comparison.AGREEMENT
                and self.method is ComparisonMethod.NONE
            )
            or (
                self.outcome is not Comparison.AGREEMENT
                and self.method is not ComparisonMethod.NONE
            )
            or (
                date_relation
                in {
                    PublicationDateRelation.EXACT,
                    PublicationDateRelation.MONTH_COMPATIBLE,
                    PublicationDateRelation.YEAR_COMPATIBLE,
                }
                and self.outcome is not Comparison.AGREEMENT
            )
            or (
                date_relation is PublicationDateRelation.FINER_CONFLICT
                and self.outcome is not Comparison.DISAGREEMENT
            )
            or (
                date_relation
                in {
                    PublicationDateRelation.EVENT_INCOMPATIBLE,
                    PublicationDateRelation.MANIFESTATION_INCOMPATIBLE,
                }
                and self.outcome is not Comparison.NOT_COMPARABLE
            )
        ):
            raise ReportValueError("comparison link is invalid")

    def to_data(self) -> dict[str, str | None]:
        return {
            "local_reference": self.local_reference,
            "method": self.method.value,
            "outcome": self.outcome.value,
            "publication_date_relation": (
                None
                if self.publication_date_relation is None
                else self.publication_date_relation.value
            ),
            "shared_date_precision": (
                None
                if self.shared_date_precision is None
                else self.shared_date_precision.value
            ),
        }


def _comparison_reference_sort_key(value: str | None) -> tuple[int, str]:
    return (0, "") if value is None else (1, value)


def canonical_json(value: object) -> str:
    try:
        return json.dumps(
            value, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
    except (TypeError, ValueError, RecursionError) as error:
        raise ReportValueError("report value is not serializable") from error


def canonical_texts(
    data: dict[str, object], identity: str, **written: str
) -> tuple[str, str]:
    """A document's canonical text, and that text without its identity member.

    A document that names itself is addressed by the second, so each member is
    written once for both. `written` holds the canonical text of a member the
    caller has already written; that member's value in `data` is not read.
    """
    members = {
        name: f'"{name}":{written[name] if name in written else canonical_json(data[name])}'
        for name in sorted(data)
    }
    document = "{" + ",".join(members.values()) + "}"
    del members[identity]
    return document, "{" + ",".join(members.values()) + "}"


def stable_reference(prefix: str, value: object) -> str:
    if prefix not in {"local", "provider"}:
        raise ReportValueError("claim reference prefix is invalid")
    return (
        f"{prefix}_{hashlib.sha256(canonical_json(value).encode('utf-8')).hexdigest()}"
    )


def provider_lane_candidate_reference(
    provider: str,
    lane_identity: str,
    edition_identity: str,
    work_identity: str,
) -> str:
    return (
        "lane_candidate_"
        + hashlib.sha256(
            canonical_json(
                {
                    "edition_identity": edition_identity,
                    "lane_identity": lane_identity,
                    "provider": provider,
                    "work_identity": work_identity,
                }
            ).encode("utf-8")
        ).hexdigest()
    )


def normalize_title(value: str) -> str:
    if type(value) is not str:
        raise ReportValueError("title is invalid")
    return _normalized_title(value)


# One reading compares the same few titles many times over.
@lru_cache(maxsize=256)
def _normalized_title(value: str) -> str:
    normalized = " ".join(unicodedata.normalize("NFC", value).split())
    # The marks spelling uses are kept as written; every other control or
    # format character, and a value of nothing but marks, is refused (#2554).
    _text(without_spelling_marks(normalized).strip(), "title", 512)
    if len(normalized) > 512:
        raise ReportValueError("title is invalid")
    try:
        validate_projection_text(normalized, "title", 512)
    except EvidenceValueError as error:
        raise ReportValueError("title is not public-safe") from error
    return normalized


def title_key(value: str) -> str:
    """The form two titles or names are compared in: `normalize_title`'s,
    case-folded, without the marks spelling uses (#2554, ADR-0018)."""
    return " ".join(without_spelling_marks(normalize_title(value)).split()).casefold()


def names_no_value(name: str | None) -> bool:
    """Whether a source's name holds text no value of a field can (#2948).

    A source may send a character that a title or a name refuses, such as a
    zero-width space. A tag of that kind is left out of its source's list. A
    person or a series is not: the rest of that list would misstate the book,
    so its source gives none.
    """
    if name is None:
        return False
    try:
        normalize_title(name)
    except ReportValueError:
        return True
    return False


SOFT_HYPHEN = "\u00ad"


def normalize_file_title(value: str) -> str | None:
    """The title or subtitle a book file states, or ``None`` when it states
    none this product can keep (#2522).

    A soft hyphen only marks where a word may break, so it is dropped. The
    other spelling marks are kept as spelled, as in a library or source
    title (#2554). A title holding any other invisible formatting character
    is left out, as is one too long to keep.
    """
    try:
        return normalize_title(value.replace(SOFT_HYPHEN, ""))
    except ReportValueError:
        return None


def searched_name(value: str) -> str:
    """One stored author in the form a search asks for it (#2636).

    `normalize_title`'s form without its refusals: the library may store a
    name no search could ask for, and its report is still built.
    """
    return " ".join(unicodedata.normalize("NFC", comparison_author(value)).split())


def normalize_date_value(value: str) -> tuple[str, DatePrecision]:
    """Validate one ISO-like lexical date without increasing its precision."""
    try:
        return _normalize_date_value(value)
    except ValueError as error:
        raise ReportValueError("date lexical value is invalid") from error


def stated_date_value(
    lexical: str, precision: DatePrecision | None
) -> tuple[str, DatePrecision]:
    """Read a supplied date, as its year where that is all its January 1 states.

    Hardcover gives only full dates and uses January 1 for an unknown month
    and day (#2218). Such a date keeps its supplied text beside the year.
    """
    normalized, actual = normalize_date_value(lexical)
    if (
        precision is DatePrecision.YEAR
        and actual is DatePrecision.DAY
        and normalized.endswith("-01-01")
    ):
        return normalized[:4], DatePrecision.YEAR
    return normalized, actual


def publication_date_is_voting(value: str, precision: DatePrecision) -> bool:
    """Accept only source lexicals whose retained precision can vote."""
    if type(precision) is not DatePrecision:
        raise ReportValueError("date precision is inconsistent")
    _, actual = stated_date_value(value, precision)
    if actual is not precision:
        raise ReportValueError("date precision is inconsistent")
    return (
        precision is not DatePrecision.TIMESTAMP
        or _EXPLICIT_TIMESTAMP_OFFSET.search(value) is not None
    )


def validate_observed_title(value: object) -> str:
    try:
        exact = validate_projection_text(value, "observed title", 512)
    except EvidenceValueError as error:
        raise ReportValueError("observed title is not public-safe") from error
    normalize_title(exact)
    return exact


def _current_title(title: TargetField) -> str | None:
    if title.state is not TargetFieldState.VALUE:
        return None
    if type(title.value) is not str:
        raise ReportValueError("target title is inconsistent")
    return validate_observed_title(title.value)


def _work_title(field: TargetField) -> str:
    title = _current_title(field)
    return "" if title is None else normalize_title(title)


@dataclass(frozen=True, slots=True)
class TargetFacts:
    connection: str
    library: str
    item: str
    fields: tuple[TargetField, ...]

    def __post_init__(self) -> None:
        _name(self.connection, "connection")
        _name(self.library, "library")
        _text(self.item, "item", 512)
        if (
            type(self.fields) is not tuple
            or any(type(value) is not TargetField for value in self.fields)
            or tuple(value.destination for value in self.fields)
            != tuple(TargetDestination)
        ):
            raise ReportValueError("target fields are invalid")

    @property
    def current_title(self) -> str | None:
        return _current_title(self.fields[0])

    @property
    def work_title(self) -> str:
        """The current title in the form searches and title claims use (#2636).

        One Unicode form and single spaces; empty when there is no title.
        """
        return _work_title(self.fields[0])

    @property
    def fingerprint(self) -> str:
        data = {
            "connection": self.connection,
            "fields": [value.to_data() for value in self.fields],
            "item": self.item,
            "library": self.library,
        }
        return hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()

    def to_data(self) -> dict[str, object]:
        return {
            "connection": self.connection,
            "fields": [value.to_data() for value in self.fields],
            "item": self.item,
            "library": self.library,
        }

    @classmethod
    def from_data(cls, raw: object) -> Self:
        """Strictly reconstruct the public target envelope from canonical data."""
        try:
            value = _object(raw, {"connection", "fields", "item", "library"})
            return cls(
                value["connection"],
                value["library"],
                value["item"],
                tuple(_target_field_from_data(item) for item in _list(value["fields"])),
            )
        except (KeyError, TypeError, ValueError, ReportValueError) as error:
            raise ReportValueError("target facts are invalid") from error


def default_target_fields(title: str | None) -> tuple[TargetField, ...]:
    values: list[TargetField] = []
    for destination in TargetDestination:
        if destination is TargetDestination.TITLE and title is not None:
            values.append(
                TargetField(
                    destination,
                    TargetFieldState.VALUE,
                    validate_observed_title(title),
                )
            )
        else:
            values.append(TargetField(destination, TargetFieldState.MISSING))
    return tuple(values)


AUDIO_FILE_FORMATS = frozenset({"m4b", "m4a", "mp3"})
# The primary ebook files a report is prepared from: an EPUB, or an AZW3 or
# MOBI read from its own header (#751).
PREPARED_EBOOK_FORMATS = frozenset({"epub"}) | KINDLE_FILE_FORMATS
SUPPORTED_FILE_FORMATS = PREPARED_EBOOK_FORMATS | AUDIO_FILE_FORMATS
AUDIO_SET_SCHEMA = "audiobookshelf-audio-set-v1"


def audio_set_identity(identities: tuple[str, ...]) -> str:
    """Name the ordered set of audio files one report was prepared from.

    A one-track set is its own track's identity, unchanged: a single-file
    audiobook is the same preparable unit it was before multi-file items were
    admitted, and giving it a new identity would restate every existing report
    as a different one.  Beyond one track the identity is the ordered list, so
    adding, removing, reordering, or replacing any track moves it exactly once.
    """
    if type(identities) is not tuple or not identities:
        raise ReportValueError("audio set identity is invalid")
    for value in identities:
        if _DIGEST.fullmatch(value) is None:
            raise ReportValueError("audio set identity is invalid")
    if len(identities) == 1:
        return identities[0]
    return hashlib.sha256(
        canonical_json({"schema": AUDIO_SET_SCHEMA, "tracks": list(identities)}).encode(
            "utf-8"
        )
    ).hexdigest()


def audio_set_content_digest(digests: tuple[str, ...]) -> str:
    """Digest the ordered content of every track as one item content digest."""
    if type(digests) is not tuple or not digests:
        raise ReportValueError("audio set content digest is invalid")
    for value in digests:
        if _DIGEST.fullmatch(value) is None:
            raise ReportValueError("audio set content digest is invalid")
    if len(digests) == 1:
        return digests[0]
    return hashlib.sha256(canonical_json(list(digests)).encode("utf-8")).hexdigest()


# The two item surfaces a discovery title is read from, in the order a plan
# prefers them: the folder leaf, then the single-file title tag (#1255).
AUDIO_DISCOVERY_TITLE_BASES = ("path_leaf", "title_tag")
# The companion EPUB's own title (#1468): the publisher's metadata, so it is
# asked before the folder leaf and the title tag. It is never part of the
# audio section, which states only what the audio files themselves carry.
COMPANION_TITLE_BASIS = "companion_title"
DISCOVERY_TITLE_BASES = (COMPANION_TITLE_BASIS, *AUDIO_DISCOVERY_TITLE_BASES)
# The WORK lane an audiobook asks from its companion EPUB's own title and
# creators when the target states no complete work (#1468). It is planned in
# place of the asserted lane, never beside it, and like an alternative it
# keeps only a recording the runtime band corroborates.
COMPANION_WORK_BASIS = "companion_work"
LANE_TITLE_BASES = (*DISCOVERY_TITLE_BASES, COMPANION_WORK_BASIS)
# The WORK lane an ebook asks with its EPUB's own creators when the target
# names no author (#1380). It is the asserted lane over the target's title; the
# basis keeps it a different lane from one keyed on the target's authors.
EPUB_CREATORS_AUTHOR_BASIS = "epub_creators"
# The WORK lane an AZW3 or MOBI file asks with its own header's title and
# authors beside the target's (#751). It is a second search, never the
# asserted lane, and admits against the values it asked with.
KINDLE_HEADER_AUTHOR_BASIS = KINDLE_HEADER_BASIS
MAX_EPUB_CREATOR_AUTHORS = 4
# How one lane kept a product as the recording (#1723). `target` is the
# target's own identity: the asserted WORK lane, or an ASIN lane's
# independent, work-admitted, chapter-supported or corroborated route. The
# others name the alternative identity the lane admitted it on.
TARGET_ADMISSION_BASIS = "target"
# The companion ISBN's own book lists the product as an audio edition (#1468).
COMPANION_ISBN_WORK_BASIS = "companion_isbn_work"
# The one total order of the alternative routes: the strongest checkable link
# first. Build, derivation, read and measurement all use it.
ALTERNATIVE_ADMISSION_BASES = (
    COMPANION_ISBN_WORK_BASIS,
    COMPANION_WORK_BASIS,
    COMPANION_TITLE_BASIS,
    *AUDIO_DISCOVERY_TITLE_BASES,
)
RECORDING_ADMISSION_BASES = frozenset(
    {TARGET_ADMISSION_BASIS, *ALTERNATIVE_ADMISSION_BASES}
)


@dataclass(frozen=True, slots=True)
class AudioDiscoveryTitle:
    """One query-only alternative title read from the item's own surfaces.

    Discovery input only: it is never a local claim, a field result, or a
    proposal value, and it asserts no identity. A provider candidate it finds
    is retained only when it admits against this title and the runtime band
    corroborates it.
    """

    basis: str
    title: str

    def __post_init__(self) -> None:
        if type(self.basis) is not str or self.basis not in DISCOVERY_TITLE_BASES:
            raise ReportValueError("audio discovery title is invalid")
        _projection_text(self.title, "audio discovery title", MAX_OBSERVED_CHARACTERS)
        if normalize_title(self.title) != self.title:
            raise ReportValueError("audio discovery title is invalid")

    def to_data(self) -> dict[str, str]:
        return {"basis": self.basis, "title": self.title}


@dataclass(frozen=True, slots=True)
class AudioFacts:
    """The bounded structured audio section of one audiobook report.

    Chapters are structure, not claims: they name no target field, are never
    compared, and can never become a proposal.  The embedded cover is a
    presence fact for the same reason -- it grants no acquisition authority and
    is deliberately not a ``CoverSource``.

    ``sidecars`` is not evidence either: it is the currentness witness for the
    documents beside the file that evidence was read from, so an added,
    removed, or edited sidecar makes this report stale.  ``tracks`` is the same
    kind of witness for the audio files themselves, and additionally carries
    the per-file provenance of every composed claim.  It always names at least
    one file: an audio section states evidence read from the item's audio, and
    a section naming no source is a section nothing can be checked against.

    ``observations`` names what composing the set noticed about the set.  None
    of them is evidence about the work, and the vocabulary is closed.

    ``discovery_titles`` holds at most one title per surface, folder leaf
    first, no two of them the same title.  They shape one alternative WORK
    query and nothing else.
    """

    chapters: tuple[AudioChapter, ...] = ()
    chapters_truncated: bool = False
    embedded_cover: AudioEmbeddedCover = AudioEmbeddedCover(False)
    sidecars: tuple[AudioSidecarDigest, ...] = ()
    composition: AudioChapterComposition = AudioChapterComposition.SINGLE_FILE
    tracks: tuple[AudioTrackDigest, ...] = ()
    observations: tuple[AudioObservation, ...] = ()
    chapter_rows_omitted: bool = False
    discovery_titles: tuple[AudioDiscoveryTitle, ...] = ()

    def __post_init__(self) -> None:
        if (
            type(self.chapters) is not tuple
            or len(self.chapters) > MAX_AUDIO_CHAPTERS
            or any(type(value) is not AudioChapter for value in self.chapters)
            or type(self.chapters_truncated) is not bool
            or type(self.chapter_rows_omitted) is not bool
            or type(self.embedded_cover) is not AudioEmbeddedCover
        ):
            raise ReportValueError("audio facts are invalid")
        if tuple(value.ordinal for value in self.chapters) != tuple(
            range(1, len(self.chapters) + 1)
        ):
            raise ReportValueError("audio chapter ordinals are invalid")
        names = tuple(value.name for value in self.sidecars)
        if (
            type(self.sidecars) is not tuple
            or len(self.sidecars) > MAX_AUDIO_SIDECARS
            or any(type(value) is not AudioSidecarDigest for value in self.sidecars)
            or names != tuple(sorted(set(names)))
            # Item-wide, what readings without a byte-order mark add is held
            # to the same bound as the facts themselves (#1796).
            or sum(
                len(value.byte_order_mark.facts)
                for value in self.sidecars
                if value.byte_order_mark is not None
            )
            > MAX_AUDIO_FACTS
        ):
            raise ReportValueError("audio sidecar manifest is invalid")
        if (
            type(self.composition) is not AudioChapterComposition
            or type(self.tracks) is not tuple
            or not 1 <= len(self.tracks) <= MAX_AUDIO_TRACKS
            or any(type(value) is not AudioTrackDigest for value in self.tracks)
            or tuple(value.ordinal for value in self.tracks)
            != tuple(range(1, len(self.tracks) + 1))
            or any(value.format not in AUDIO_FILE_FORMATS for value in self.tracks)
        ):
            raise ReportValueError("audio track manifest is invalid")
        if (self.composition is AudioChapterComposition.SINGLE_FILE) != (
            len(self.tracks) == 1
        ):
            # One file composes to `single_file` and nothing else does, so the
            # kind and the manifest can never state different set sizes.  An
            # empty manifest was refused above: an audio section is evidence
            # read from files, and one naming none of them names no source for
            # the digest and provenance checks below to hold against.
            raise ReportValueError("audio composition does not match its tracks")
        if (
            type(self.observations) is not tuple
            or len(self.observations) > len(AudioObservationKind) * MAX_AUDIO_TRACKS
            or any(type(value) is not AudioObservation for value in self.observations)
            or any(
                ordinal > len(self.tracks)
                for value in self.observations
                for ordinal in value.tracks
            )
            or any(ordinal > len(self.tracks) for ordinal in self.embedded_cover.tracks)
        ):
            raise ReportValueError("audio observations are invalid")
        titles = self.discovery_titles
        if (
            type(titles) is not tuple
            or any(type(value) is not AudioDiscoveryTitle for value in titles)
            or [DISCOVERY_TITLE_BASES.index(value.basis) for value in titles]
            != sorted({DISCOVERY_TITLE_BASES.index(value.basis) for value in titles})
            or any(
                _closed_title_equal(value.title, other.title)
                for index, value in enumerate(titles)
                for other in titles[index + 1 :]
            )
        ):
            raise ReportValueError("audio discovery titles are invalid")

    def to_data(self) -> dict[str, object]:
        return {
            "chapters": [value.to_data() for value in self.chapters],
            "chapters_truncated": self.chapters_truncated,
            "chapter_rows_omitted": self.chapter_rows_omitted,
            "composition": self.composition.value,
            "discovery_titles": [value.to_data() for value in self.discovery_titles],
            "embedded_cover": self.embedded_cover.to_data(),
            "observations": [value.to_data() for value in self.observations],
            "sidecars": [value.to_data() for value in self.sidecars],
            "tracks": [value.to_data() for value in self.tracks],
        }


def audio_record_rungs(audio: AudioFacts) -> tuple[AudioFacts, ...]:
    """The audio section, smaller at each step, for a byte bound to choose from.

    What readings without a byte-order mark add is never believed (#1796), so
    it is the first thing a bound takes: the section as it is, then with every
    record's facts emptied and marked omitted, then with every record removed.
    A section with no record has one step.
    """
    if all(entry.byte_order_mark is None for entry in audio.sidecars):
        return (audio,)
    return (
        audio,
        replace(
            audio,
            sidecars=tuple(
                entry
                if entry.byte_order_mark is None or not entry.byte_order_mark.facts
                else replace(
                    entry,
                    byte_order_mark=replace(
                        entry.byte_order_mark, facts=(), facts_omitted=True
                    ),
                )
                for entry in audio.sidecars
            ),
        ),
        replace(
            audio,
            sidecars=tuple(
                replace(entry, byte_order_mark=None) for entry in audio.sidecars
            ),
        ),
    )


@dataclass(frozen=True, slots=True)
class FileFacts:
    selected_index: int
    identity: str
    content_digest: str
    format: str = "epub"

    def __post_init__(self) -> None:
        if (
            type(self.selected_index) is not int
            or not 0 <= self.selected_index <= 10_000
        ):
            raise ReportValueError("selected file index is invalid")
        if (
            _DIGEST.fullmatch(self.identity) is None
            or _DIGEST.fullmatch(self.content_digest) is None
        ):
            raise ReportValueError("selected file identity is invalid")
        if self.format not in SUPPORTED_FILE_FORMATS:
            raise ReportValueError("selected file format is unsupported")

    def to_data(self) -> dict[str, object]:
        return {
            "content_digest": self.content_digest,
            "format": self.format,
            "identity": self.identity,
            "selected_index": self.selected_index,
        }


# The claim kinds an audiobook's companion EPUB contributes (#1319): the ones
# that name the work and its publication, read as corroboration only.
COMPANION_EBOOK_CLAIM_KINDS = frozenset(
    {ClaimKind.TITLE, ClaimKind.CREATOR, ClaimKind.ISBN, ClaimKind.PUBLISHER}
)


@dataclass(frozen=True, slots=True)
class CompanionEbook:
    """The EPUB an audiobook item holds beside its tracks (#1319).

    It is corroborating local evidence about the recording's work, never the
    preparable unit and never a source of proposed values: its claims live
    here rather than among the report's local claims, so nothing that reads
    those claims -- proposals, discovery, admission -- reads an ebook's ISBN
    or title as the recording's own. `content_digest` is `None` exactly when
    the EPUB could not be inspected; the recording is prepared regardless.
    """

    identity: str
    content_digest: str | None
    claims: tuple[LocalClaim, ...] = ()

    def __post_init__(self) -> None:
        if _DIGEST.fullmatch(self.identity) is None or (
            self.content_digest is not None
            and (
                type(self.content_digest) is not str
                or _DIGEST.fullmatch(self.content_digest) is None
            )
        ):
            raise ReportValueError("companion ebook identity is invalid")
        if (
            type(self.claims) is not tuple
            or any(
                type(value) is not LocalClaim
                or value.kind not in COMPANION_EBOOK_CLAIM_KINDS
                or value.basis not in _SOURCE_CLAIM_BASES[FieldSource.EPUB]
                for value in self.claims
            )
            or (self.content_digest is None and self.claims)
        ):
            raise ReportValueError("companion ebook claims are invalid")
        references = tuple(value.reference for value in self.claims)
        if len(set(references)) != len(references):
            raise ReportValueError("companion ebook claim references are duplicated")

    def to_data(self) -> dict[str, object]:
        return {
            "claims": [value.to_data() for value in self.claims],
            "content_digest": self.content_digest,
            "identity": self.identity,
        }


@dataclass(frozen=True, slots=True)
class LocalClaim:
    reference: str
    kind: ClaimKind
    observed: str
    canonical: str | None
    excerpt: str
    applicability: str
    basis: str
    checksum: str
    applicability_basis: str
    scope: ClaimScope
    state: FieldState = FieldState.VALID
    role: str | None = None
    rear_provenance: RearClaimProvenance | None = None
    occurrence: int = 0
    date_event: DateEvent | None = None
    date_precision: DatePrecision | None = None

    def __post_init__(self) -> None:
        if _REFERENCE.fullmatch(
            self.reference
        ) is None or not self.reference.startswith("local_"):
            raise ReportValueError("local claim reference is invalid")
        if (
            type(self.kind) is not ClaimKind
            or type(self.state) is not FieldState
            or type(self.scope) is not ClaimScope
        ):
            raise ReportValueError("local claim kind is invalid")
        # The target asserts exactly three things this product reads as
        # claims: the title it displays, the ASIN an owner or an earlier tool
        # bound to the item, and a dramatisation its authors or genres name
        # (#1880). All are assertions rather than readings of the media, so
        # nothing here settles identity on them; the ASIN is admitted so the
        # audiobook path can obtain enrichment evidence the runtime band then
        # judges (ADR-0061), and the dramatisation only refuses.
        if self.basis == "target_metadata" and (
            self.kind
            not in {ClaimKind.TITLE, ClaimKind.ASIN, ClaimKind.PERFORMANCE_TYPE}
            or self.kind is ClaimKind.PERFORMANCE_TYPE
            and self.canonical != AudioPerformanceType.DRAMATIZED.value
        ):
            raise ReportValueError("target metadata claim kind is invalid")
        # A carried admission and an owner link each name one edition and
        # nothing else (#1316, #1477).
        if self.basis == OWNER_LINK_CLAIM_BASIS and (
            self.kind not in {ClaimKind.ISBN, ClaimKind.ASIN}
            or self.scope is not ClaimScope.EDITION
        ):
            raise ReportValueError("owner link claim kind is invalid")
        if self.basis == "prior_admission" and (
            self.kind is not ClaimKind.ASIN or self.scope is not ClaimScope.EDITION
        ):
            raise ReportValueError("prior admission claim kind is invalid")
        if self.role is not None:
            if self.kind not in {
                ClaimKind.CREATOR,
                ClaimKind.CONTRIBUTOR,
                ClaimKind.CONTEXTUAL_CREDIT,
            }:
                raise ReportValueError("local claim role is invalid")
            try:
                validate_role_projection(self.role)
            except EvidenceValueError as error:
                raise ReportValueError("local claim role is invalid") from error
        if (
            self.rear_provenance is not None
            and type(self.rear_provenance) is not RearClaimProvenance
        ):
            raise ReportValueError("rear claim provenance is invalid")
        rear_kinds = {
            ClaimKind.TITLE,
            ClaimKind.SUBTITLE,
            ClaimKind.CREATOR,
            ClaimKind.CONTRIBUTOR,
            ClaimKind.SERIES,
            ClaimKind.SERIES_SEQUENCE,
            ClaimKind.ISBN,
            ClaimKind.PUBLICATION_DATE,
            ClaimKind.DATE_EVENT,
            ClaimKind.CONTEXTUAL_CREDIT,
            ClaimKind.PUBLISHER,
            ClaimKind.IMPRINT,
        }
        if self.rear_provenance is not None and (
            self.basis != "opening_matter" or self.kind not in rear_kinds
        ):
            raise ReportValueError("rear claim provenance is inapplicable")
        if type(self.occurrence) is not int or not 0 <= self.occurrence <= 1_000_000:
            raise ReportValueError("local claim occurrence is invalid")
        maximum = (
            512
            if self.kind in {ClaimKind.TITLE, ClaimKind.SUBTITLE, ClaimKind.DESCRIPTION}
            # A record's author is bounded as a target value, not a tag.
            or self.kind is ClaimKind.PERFORMANCE_TYPE
            and self.basis == "target_metadata"
            else 280
        )
        _projection_text(self.observed, "observed claim", maximum)
        if self.canonical is not None:
            _projection_text(self.canonical, "canonical claim", 512)
        _projection_text(self.excerpt, "claim excerpt", maximum)
        if self.observed not in self.excerpt:
            raise ReportValueError("claim excerpt does not support its observation")
        if self.applicability not in {
            "ebook",
            "print",
            "unknown",
            "ambiguous",
            "not_applicable",
        }:
            raise ReportValueError("claim applicability is invalid")
        if self.basis not in CLAIM_BASES and self.basis != OWNER_LINK_CLAIM_BASIS:
            raise ReportValueError("claim basis is invalid")
        if self.checksum not in {
            "valid_isbn_10",
            "valid_isbn_13",
            "invalid",
            "not_applicable",
        }:
            raise ReportValueError("claim checksum is invalid")
        if self.applicability_basis not in {
            "ebook",
            "paperback",
            "hardcover",
            "print",
            "unlabelled",
            "ambiguous",
            "not_applicable",
        }:
            raise ReportValueError("claim applicability basis is invalid")
        if self.kind is not ClaimKind.ISBN and (
            self.checksum != "not_applicable"
            or self.applicability != "not_applicable"
            or self.applicability_basis != "not_applicable"
        ):
            raise ReportValueError("non-identifier claim has identifier fields")
        if self.kind is ClaimKind.ISBN and (
            self.checksum.startswith("valid_") != (self.canonical is not None)
            or self.applicability == "not_applicable"
            or self.applicability_basis == "not_applicable"
        ):
            raise ReportValueError("ISBN claim typing is inconsistent")
        if (
            self.kind is ClaimKind.ISBN
            and self.canonical is not None
            and not _valid_isbn(self.canonical, self.checksum)
        ):
            raise ReportValueError("ISBN claim checksum is inconsistent")
        is_date = self.kind in {ClaimKind.PUBLICATION_DATE, ClaimKind.DATE_EVENT}
        if is_date != (type(self.date_event) is DateEvent):
            raise ReportValueError("local date claim typing is inconsistent")
        if (
            (
                is_date
                and self.state is FieldState.VALID
                and (
                    type(self.date_precision) is not DatePrecision
                    or self.canonical is None
                )
            )
            or (
                is_date
                and self.state is not FieldState.VALID
                and (self.canonical is not None or self.date_precision is not None)
            )
            or (not is_date and self.date_precision is not None)
        ):
            raise ReportValueError("local date precision is inconsistent")
        if is_date and self.state is FieldState.VALID:
            try:
                normalized_date = normalize_date_value(self.observed)
            except ReportValueError as error:
                raise ReportValueError(
                    "local date precision is inconsistent"
                ) from error
            if normalized_date != (self.canonical, self.date_precision):
                raise ReportValueError("local date precision is inconsistent")
        if (
            self.kind is ClaimKind.PUBLICATION_DATE
            and self.date_event is not DateEvent.MANIFESTATION_PUBLICATION
        ):
            raise ReportValueError("local publication date event is inconsistent")
        if is_date and self.scope is not claim_scope(self.kind, self.date_event):
            raise ReportValueError("local date claim scope is inconsistent")
        sentinel = _sentinel_state(self.observed)
        if sentinel is not None and (
            self.state is not sentinel or self.canonical is not None
        ):
            raise ReportValueError("source sentinel claim is inconsistent")
        if (
            self.state is FieldState.VALID
            and self.kind in {ClaimKind.TITLE, ClaimKind.SUBTITLE}
            and self.canonical
            != normalize_title(
                # A book file's title reads without its soft hyphens (#2522).
                self.observed.replace(SOFT_HYPHEN, "")
                if self.basis in _FILE_TITLE_BASES
                else self.observed
            )
        ):
            raise ReportValueError("title claim normalization is inconsistent")
        expected = stable_reference("local", self._reference_data())
        if self.reference != expected:
            raise ReportValueError("local claim reference is inconsistent")

    @classmethod
    def create(
        cls,
        *,
        kind: ClaimKind,
        observed: str,
        canonical: str | None,
        excerpt: str,
        applicability: str,
        basis: str = "opening_matter",
        checksum: str,
        applicability_basis: str,
        scope: ClaimScope | None = None,
        state: FieldState = FieldState.VALID,
        role: str | None = None,
        rear_provenance: RearClaimProvenance | None = None,
        occurrence: int = 0,
        date_event: DateEvent | None = None,
        date_precision: DatePrecision | None = None,
    ) -> Self:
        resolved_scope = scope if scope is not None else claim_scope(kind, date_event)
        value = {
            "applicability": applicability,
            "basis": basis,
            "canonical": canonical,
            "checksum": checksum,
            "excerpt": excerpt,
            "kind": kind.value,
            "observed": observed,
            "applicability_basis": applicability_basis,
            "state": state.value if type(state) is FieldState else "",
            "scope": (
                resolved_scope.value if type(resolved_scope) is ClaimScope else ""
            ),
            "role": role,
            "rear_provenance": None
            if rear_provenance is None
            else rear_provenance.to_data(),
            "occurrence": occurrence,
            "date_event": None if date_event is None else date_event.value,
            "date_precision": (
                None if date_precision is None else date_precision.value
            ),
        }
        return cls(
            stable_reference("local", value),
            kind,
            observed,
            canonical,
            excerpt,
            applicability,
            basis,
            checksum,
            applicability_basis,
            resolved_scope,
            state,
            role,
            rear_provenance,
            occurrence,
            date_event,
            date_precision,
        )

    def _reference_data(self) -> dict[str, object]:
        return {
            "applicability": self.applicability,
            "basis": self.basis,
            "canonical": self.canonical,
            "checksum": self.checksum,
            "excerpt": self.excerpt,
            "kind": self.kind.value,
            "observed": self.observed,
            "applicability_basis": self.applicability_basis,
            "state": self.state.value,
            "scope": self.scope.value,
            "role": self.role,
            "rear_provenance": None
            if self.rear_provenance is None
            else self.rear_provenance.to_data(),
            "occurrence": self.occurrence,
            "date_event": (None if self.date_event is None else self.date_event.value),
            "date_precision": (
                None if self.date_precision is None else self.date_precision.value
            ),
        }

    def to_data(self) -> dict[str, object]:
        return {
            "reference": self.reference,
            "state": self.state.value,
            **self._reference_data(),
        }


@dataclass(frozen=True, slots=True)
class ProviderClaim:
    reference: str
    kind: ClaimKind
    value: str | None
    state: FieldState
    scope: ClaimScope
    applicability: str
    role: str | None = None
    raw_order: int = 0
    links: tuple[ComparisonLink, ...] = ()
    date_event: DateEvent | None = None
    date_precision: DatePrecision | None = None
    date_lexical: str | None = None
    date_confidence: DateLinkConfidence | None = None
    # A rendered description's formatted copy (#1995, ADR-0107). The claim's
    # identity and every comparison read its visible text only.
    formatted: str | None = None
    # A translator a source listed inside its authors, as the source listed
    # it: "Name - translator" (#1878). The claim's value is the name before
    # the suffix; like `formatted`, the claim's identity never reads it.
    listed_credit: str | None = None
    # How many readers gave a genre its name, where the source counts them
    # (#1347). Like `formatted`, the claim's identity never reads it.
    votes: int | None = None

    def __post_init__(self) -> None:
        if _REFERENCE.fullmatch(
            self.reference
        ) is None or not self.reference.startswith("provider_"):
            raise ReportValueError("provider claim reference is invalid")
        if self.listed_credit is not None and (
            self.kind is not ClaimKind.CONTRIBUTOR
            or self.role != "translator"
            or self.state is not FieldState.VALID
            or type(self.listed_credit) is not str
            or len(self.listed_credit) > MAX_SCALAR_CHARACTERS
            or listed_translator_name(self.listed_credit) != self.value
        ):
            raise ReportValueError("provider claim listed credit is invalid")
        if self.votes is not None and (
            self.kind is not ClaimKind.GENRE
            or self.state is not FieldState.VALID
            or type(self.votes) is not int
            or not 1 <= self.votes <= MAX_GENRE_VOTES
        ):
            raise ReportValueError("provider claim votes are invalid")
        if self.formatted is not None:
            if (
                self.kind is not ClaimKind.DESCRIPTION
                or self.state is not FieldState.VALID
            ):
                raise ReportValueError("provider claim formatting is invalid")
            _formatted_text(
                self.formatted, "provider formatted description", self.value
            )
        if type(self.kind) is not ClaimKind:
            raise ReportValueError("provider claim is invalid")
        if (
            self.applicability
            not in {"ebook", "print", "unknown", "ambiguous", "not_applicable"}
            or type(self.state) is not FieldState
            or type(self.raw_order) is not int
            or self.raw_order < 0
            or type(self.scope) is not ClaimScope
            or type(self.links) is not tuple
            or any(type(link) is not ComparisonLink for link in self.links)
        ):
            raise ReportValueError("provider claim scope is invalid")
        if self.role is not None:
            if self.kind not in {ClaimKind.CREATOR, ClaimKind.CONTRIBUTOR}:
                raise ReportValueError("provider claim role is invalid")
            try:
                validate_role_projection(self.role)
            except EvidenceValueError as error:
                raise ReportValueError("provider claim role is invalid") from error
        if self.state is FieldState.VALID:
            if self.value is None:
                raise ReportValueError("valid provider claim has no value")
            if self.kind is ClaimKind.DESCRIPTION:
                _description_text(
                    self.value, "provider claim value", MAX_DESCRIPTION_CHARACTERS
                )
            else:
                _projection_text(
                    self.value, "provider claim value", MAX_SCALAR_CHARACTERS
                )
        elif self.value is not None:
            raise ReportValueError("nonvalid provider claim has a value")
        if (
            self.kind is ClaimKind.ISBN
            and self.value is not None
            and not valid_isbn(self.value)
        ):
            raise ReportValueError("provider ISBN claim is invalid")
        if (
            self.kind is ClaimKind.ASIN
            and self.value is not None
            # One grammar for the whole identifier family: the same canonical
            # form the ASIN discovery lane is built from. ADR-0061 clause 4
            # admits ISBN-10-shaped ASINs, so a `B0` filter here would refuse
            # 17 of the reference library's 103 genuine identifiers.
            and canonical_asin(self.value) != self.value
        ):
            raise ReportValueError("provider ASIN claim is invalid")
        if self.kind is ClaimKind.ADULT_PRODUCT and (
            self.scope is not ClaimScope.EDITION
            or self.applicability != "not_applicable"
            or self.state is FieldState.VALID
            and self.value not in {"true", "false"}
        ):
            raise ReportValueError("provider adult product claim is invalid")
        is_date = self.kind is ClaimKind.PUBLICATION_DATE
        if is_date != (type(self.date_event) is DateEvent):
            raise ReportValueError("provider date claim typing is inconsistent")
        if is_date != (type(self.date_confidence) is DateLinkConfidence):
            raise ReportValueError("provider date claim confidence is inconsistent")
        if (
            is_date
            and self.state is FieldState.VALID
            and (
                type(self.date_precision) is not DatePrecision
                or type(self.date_lexical) is not str
                or (self.value, self.date_precision)
                != stated_date_value(self.date_lexical, self.date_precision)
            )
        ) or (
            (not is_date or self.state is not FieldState.VALID)
            and (self.date_precision is not None or self.date_lexical is not None)
        ):
            raise ReportValueError("provider date claim precision is inconsistent")
        if is_date and (
            (self.scope, self.date_event)
            not in {
                (ClaimScope.EDITION, DateEvent.MANIFESTATION_PUBLICATION),
                (ClaimScope.WORK, DateEvent.WORK_FIRST_PUBLICATION),
            }
            or self.date_confidence is not DateLinkConfidence.EXPLICIT
        ):
            raise ReportValueError("provider publication date linkage is inconsistent")
        references = tuple(link.local_reference for link in self.links)
        if references != tuple(
            sorted(set(references), key=_comparison_reference_sort_key)
        ):
            raise ReportValueError("provider comparison links are invalid")
        if any(
            (link.publication_date_relation is None) == is_date for link in self.links
        ):
            raise ReportValueError("provider date comparison links are inconsistent")
        if self.state is FieldState.VALID and self.kind in {
            ClaimKind.TITLE,
            ClaimKind.SUBTITLE,
        }:
            validate_observed_title(self.value)

    @classmethod
    def create(
        cls,
        *,
        provider: str,
        candidate: str,
        kind: ClaimKind,
        value: str | None,
        state: FieldState,
        scope: ClaimScope,
        applicability: str,
        role: str | None = None,
        raw_order: int = 0,
        links: tuple[ComparisonLink, ...] = (),
        date_event: DateEvent | None = None,
        date_precision: DatePrecision | None = None,
        date_lexical: str | None = None,
        date_confidence: DateLinkConfidence | None = None,
    ) -> Self:
        if kind is ClaimKind.ASIN and state is FieldState.VALID and type(value) is str:
            value = value.upper()
        if kind is ClaimKind.PUBLICATION_DATE:
            date_event = (
                DateEvent.MANIFESTATION_PUBLICATION
                if date_event is None
                else date_event
            )
            date_confidence = (
                DateLinkConfidence.EXPLICIT
                if date_confidence is None
                else date_confidence
            )
            if state is FieldState.VALID and value is not None:
                date_lexical = value if date_lexical is None else date_lexical
                normalized, inferred_precision = stated_date_value(
                    date_lexical, date_precision
                )
                value = normalized
                date_precision = (
                    inferred_precision if date_precision is None else date_precision
                )
        data = _provider_reference_data(
            provider,
            candidate,
            kind,
            value,
            state,
            scope,
            applicability,
            role,
            raw_order,
            date_event,
            date_precision,
            date_lexical,
            date_confidence,
        )
        return cls(
            stable_reference("provider", data),
            kind,
            value,
            state,
            scope,
            applicability,
            role,
            raw_order,
            links,
            date_event,
            date_precision,
            date_lexical,
            date_confidence,
        )

    def to_data(self) -> dict[str, object]:
        return {
            "kind": self.kind.value,
            "reference": self.reference,
            "applicability": self.applicability,
            "role": self.role,
            "state": self.state.value,
            "raw_order": self.raw_order,
            "scope": self.scope.value,
            "links": [link.to_data() for link in self.links],
            "value": self.value,
            "date_event": (None if self.date_event is None else self.date_event.value),
            "date_precision": (
                None if self.date_precision is None else self.date_precision.value
            ),
            "date_lexical": self.date_lexical,
            "date_confidence": (
                None if self.date_confidence is None else self.date_confidence.value
            ),
            **(
                {"formatted": self.formatted}
                if self.kind is ClaimKind.DESCRIPTION
                else {}
            ),
            # Written only when set, so every other claim reads as before.
            **(
                {"listed_credit": self.listed_credit}
                if self.listed_credit is not None
                else {}
            ),
            **({"votes": self.votes} if self.votes is not None else {}),
        }


def listed_translator_claim(claim: ProviderClaim, credit: str) -> ProviderClaim:
    """Attach the credit a source listed to the translator claim it became.

    Only a valid translator claim stating exactly the name before the
    credit's translator suffix carries it (#1878); any other claim is kept
    as it is, so a malformed name stays an ordinary structured translator.
    """
    if (
        claim.kind is not ClaimKind.CONTRIBUTOR
        or claim.role != "translator"
        or claim.state is not FieldState.VALID
        or type(credit) is not str
        or len(credit) > MAX_SCALAR_CHARACTERS
        or listed_translator_name(credit) != claim.value
    ):
        return claim
    return replace(claim, listed_credit=credit)


@dataclass(frozen=True, slots=True)
class ProviderChapterStructure:
    """One recording's bounded structure as a provider stated it.

    Durations are whole seconds because that is the coarsest granularity any
    admitted provider states and the finest either side can be trusted at; the
    vector is capped at the same chapter count the local inspector admits, with
    an explicit overflow flag, because a report document that cannot be
    published is evidence nobody has.
    """

    chapter_count: int
    runtime_seconds: int
    durations_seconds: tuple[int, ...] = ()
    durations_truncated: bool = False

    def __post_init__(self) -> None:
        if (
            type(self.chapter_count) is not int
            or not 0 <= self.chapter_count <= 2_147_483_647
            or type(self.runtime_seconds) is not int
            or not 0 <= self.runtime_seconds <= 604_800
            or type(self.durations_truncated) is not bool
            or type(self.durations_seconds) is not tuple
            or len(self.durations_seconds) > MAX_PROVIDER_CHAPTER_DURATIONS
            or any(
                type(value) is not int or not 0 <= value <= 604_800
                for value in self.durations_seconds
            )
        ):
            raise ReportValueError("provider chapter structure is invalid")
        if self.durations_truncated:
            if len(self.durations_seconds) != MAX_PROVIDER_CHAPTER_DURATIONS:
                raise ReportValueError("provider chapter overflow is inconsistent")
        elif len(self.durations_seconds) not in {0, self.chapter_count}:
            raise ReportValueError("provider chapter vector is inconsistent")
        if self.durations_truncated and self.chapter_count <= len(
            self.durations_seconds
        ):
            raise ReportValueError("provider chapter overflow is inconsistent")

    def to_data(self) -> dict[str, object]:
        return {
            "chapter_count": self.chapter_count,
            "durations_seconds": list(self.durations_seconds),
            "durations_truncated": self.durations_truncated,
            "runtime_seconds": self.runtime_seconds,
        }


@dataclass(frozen=True, slots=True)
class ProviderEvidence:
    kind: ProviderEvidenceKind
    value: str
    scope: ClaimScope
    role: str | None = None
    date_event: DateEvent | None = None
    date_precision: DatePrecision | None = None
    date_normalized: str | None = None
    date_confidence: DateLinkConfidence | None = None
    source_ordinal: int = 0
    links: tuple[ComparisonLink, ...] = ()
    taxonomy_type: str | None = None
    chapters: ProviderChapterStructure | None = None

    def __post_init__(self) -> None:
        if (
            type(self.kind) is not ProviderEvidenceKind
            or type(self.scope) is not ClaimScope
        ):
            raise ReportValueError("provider rich evidence is invalid")
        if (
            type(self.source_ordinal) is not int
            or not 0 <= self.source_ordinal <= 2_147_483_647
            or type(self.links) is not tuple
            or any(type(value) is not ComparisonLink for value in self.links)
            or tuple(value.local_reference for value in self.links)
            != tuple(
                sorted(
                    {value.local_reference for value in self.links},
                    key=_comparison_reference_sort_key,
                )
            )
        ):
            raise ReportValueError("provider rich evidence source ordinal is invalid")
        if self.kind is ProviderEvidenceKind.EDITION_DESCRIPTION:
            _description_text(
                self.value, "provider rich evidence value", MAX_SCALAR_CHARACTERS
            )
        else:
            _projection_text(
                self.value, "provider rich evidence value", MAX_SCALAR_CHARACTERS
            )
        if self.kind is ProviderEvidenceKind.TAXONOMY:
            _projection_text(
                self.taxonomy_type, "provider taxonomy type", MAX_SCALAR_CHARACTERS
            )
        elif self.taxonomy_type is not None:
            raise ReportValueError("provider taxonomy type is invalid")
        if (
            self.kind is ProviderEvidenceKind.EDITION_WORK_RELATION_CONTRADICTION
            and self.value != "contradictory_or_multiple"
        ):
            raise ReportValueError("provider work relation contradiction is invalid")
        if (
            self.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
            and self.value not in AUDIOBOOK_MARKETPLACES
        ):
            raise ReportValueError("provider ASIN marketplace is invalid")
        if (
            self.kind is ProviderEvidenceKind.RECORDING_CUT
            and self.value not in RECORDING_CUTS
        ):
            raise ReportValueError("provider recording cut is invalid")
        if self.kind is ProviderEvidenceKind.CHAPTER_STRUCTURE:
            if type(self.chapters) is not ProviderChapterStructure or self.value != str(
                self.chapters.runtime_seconds
            ):
                raise ReportValueError("provider chapter structure is invalid")
        elif self.chapters is not None:
            raise ReportValueError("provider chapter structure is misbound")
        if self.kind is ProviderEvidenceKind.CONTRIBUTOR_IDENTITY:
            if self.role is None:
                raise ReportValueError("provider rich evidence role is invalid")
            try:
                validate_role_projection(self.role)
            except EvidenceValueError as error:
                raise ReportValueError(
                    "provider rich evidence role is invalid"
                ) from error
        elif self.role is not None:
            raise ReportValueError("provider rich evidence role is invalid")
        date_events = {
            ProviderEvidenceKind.COPYRIGHT_DATE: DateEvent.COPYRIGHT,
            ProviderEvidenceKind.FIRST_PUBLICATION_DATE: (
                DateEvent.WORK_FIRST_PUBLICATION
            ),
            ProviderEvidenceKind.LAST_MODIFIED: DateEvent.MODIFICATION,
        }
        is_publication_text = self.kind is ProviderEvidenceKind.PUBLICATION_DATE_TEXT
        expected_event = date_events.get(self.kind)
        if is_publication_text and self.date_event is None:
            expected_event = DateEvent.UNKNOWN
        if expected_event is not None and self.date_event is None:
            object.__setattr__(self, "date_event", expected_event)
        if (
            expected_event is not None or is_publication_text
        ) and self.date_confidence is None:
            object.__setattr__(
                self,
                "date_confidence",
                (
                    DateLinkConfidence.UNRESOLVED
                    if is_publication_text
                    else DateLinkConfidence.EXPLICIT
                ),
            )
        if (
            expected_event is not None or is_publication_text
        ) and self.date_normalized is None:
            try:
                normalized, precision = stated_date_value(
                    self.value, self.date_precision
                )
            except ReportValueError:
                pass
            else:
                object.__setattr__(self, "date_normalized", normalized)
                if self.date_precision is None:
                    object.__setattr__(self, "date_precision", precision)
        is_date = expected_event is not None or is_publication_text
        if is_date != (type(self.date_event) is DateEvent):
            raise ReportValueError("provider date evidence typing is inconsistent")
        if is_date:
            expected_confidence = (
                DateLinkConfidence.UNRESOLVED
                if is_publication_text
                else DateLinkConfidence.EXPLICIT
            )
            if (
                (
                    is_publication_text
                    and self.date_event
                    not in {
                        DateEvent.UNKNOWN,
                        DateEvent.MANIFESTATION_PUBLICATION,
                    }
                )
                or (not is_publication_text and self.date_event is not expected_event)
                or self.date_confidence is not expected_confidence
                or (self.date_precision is None) != (self.date_normalized is None)
                or (
                    self.date_normalized is not None
                    and stated_date_value(self.value, self.date_precision)
                    != (self.date_normalized, self.date_precision)
                )
            ):
                raise ReportValueError("provider date evidence is inconsistent")
        elif any(
            value is not None
            for value in (
                self.date_precision,
                self.date_normalized,
                self.date_confidence,
            )
        ):
            raise ReportValueError("provider date evidence is inconsistent")
        if any(link.publication_date_relation is None for link in self.links) or (
            not is_date and self.links
        ):
            raise ReportValueError("provider date evidence links are inconsistent")
        if any(link.local_reference is None for link in self.links) and not (
            is_publication_text
            and self.date_normalized is not None
            and type(self.date_precision) is DatePrecision
            and self.date_event is DateEvent.MANIFESTATION_PUBLICATION
            and self.date_confidence is DateLinkConfidence.UNRESOLVED
        ):
            raise ReportValueError("provider date evidence links are inconsistent")

    def to_data(self) -> dict[str, object]:
        return {
            "kind": self.kind.value,
            "role": self.role,
            "scope": self.scope.value,
            "value": self.value,
            "date_event": (None if self.date_event is None else self.date_event.value),
            "date_precision": (
                None if self.date_precision is None else self.date_precision.value
            ),
            "date_normalized": self.date_normalized,
            "date_confidence": (
                None if self.date_confidence is None else self.date_confidence.value
            ),
            "source_ordinal": self.source_ordinal,
            "links": [value.to_data() for value in self.links],
            "taxonomy_type": self.taxonomy_type,
            "chapters": None if self.chapters is None else self.chapters.to_data(),
        }


@dataclass(frozen=True, slots=True)
class ProviderIdentityBinding:
    """One structurally parsed provider name-to-identity relationship."""

    claim_reference: str
    identity: str
    scope: ClaimScope
    role: str | None
    source_ordinal: int = 0

    def __post_init__(self) -> None:
        if (
            _REFERENCE.fullmatch(self.claim_reference) is None
            or not self.claim_reference.startswith("provider_")
            or type(self.scope) is not ClaimScope
            or self.role not in {None, "author"}
            or type(self.source_ordinal) is not int
            or not 0 <= self.source_ordinal <= 2_147_483_647
        ):
            raise ReportValueError("provider identity binding is invalid")
        _text(self.identity, "provider identity binding identity", 128)
        if self.role is not None:
            try:
                validate_role_projection(self.role)
            except EvidenceValueError as error:
                raise ReportValueError(
                    "provider identity binding role is invalid"
                ) from error

    def to_data(self) -> dict[str, object]:
        return {
            "claim_reference": self.claim_reference,
            "identity": self.identity,
            "role": self.role,
            "scope": self.scope.value,
            "source_ordinal": self.source_ordinal,
        }


@dataclass(frozen=True, slots=True)
class EditionEnrichmentOverflow:
    """Work-only evidence retained after a bounded edition probe overflows."""

    work_identity: str
    title: str
    authors: tuple[ProviderClaim, ...]
    identity_bindings: tuple[ProviderIdentityBinding, ...]

    def __post_init__(self) -> None:
        _text(self.work_identity, "edition overflow work identity", 128)
        _projection_text(self.title, "edition overflow title", MAX_SCALAR_CHARACTERS)
        if (
            type(self.authors) is not tuple
            or not self.authors
            or any(
                type(value) is not ProviderClaim
                or value.kind is not ClaimKind.CREATOR
                or value.scope is not ClaimScope.WORK
                or value.state is not FieldState.VALID
                or value.role != "author"
                for value in self.authors
            )
            or tuple(value.raw_order for value in self.authors)
            != tuple(range(len(self.authors)))
            or type(self.identity_bindings) is not tuple
            or len(self.identity_bindings) != len(self.authors)
        ):
            raise ReportValueError("edition overflow authors are invalid")
        expected = tuple(
            ProviderIdentityBinding(
                author.reference, binding.identity, ClaimScope.WORK, "author", index
            )
            for index, (author, binding) in enumerate(
                zip(self.authors, self.identity_bindings, strict=True)
            )
        )
        if self.identity_bindings != expected:
            raise ReportValueError("edition overflow identity bindings are invalid")
        references = tuple(author.reference for author in self.authors)
        identities = tuple(binding.identity for binding in self.identity_bindings)
        names = tuple(title_key(author.value or "") for author in self.authors)
        if (
            len(set(references)) != len(references)
            or len(set(identities)) != len(identities)
            or len(set(names)) != len(names)
        ):
            raise ReportValueError("edition overflow authors are contradictory")

    def to_data(self) -> dict[str, object]:
        return {
            "authors": [value.to_data() for value in self.authors],
            "identity_bindings": [value.to_data() for value in self.identity_bindings],
            "title": self.title,
            "work_identity": self.work_identity,
        }


@dataclass(frozen=True, slots=True)
class ProviderCandidate:
    identity: str
    work_identity: str
    claims: tuple[ProviderClaim, ...]
    evidence: tuple[ProviderEvidence, ...] = ()
    identity_bindings: tuple[ProviderIdentityBinding, ...] = ()
    # Not a claim and not evidence: the provider stated no such thing.  This
    # records that qualification compared this candidate's stated running time
    # to the recording on the mount and found the recording more than the
    # tight band shorter -- a comparison it makes *before* demotion strips an
    # uncorroborated candidate's edition-scope `DURATION` claim, which is why
    # nothing downstream could ask the question again.  It carries no number
    # for the same reason a demoted candidate carries no runtime: the value
    # belonged to the edition scope that was not earned.
    runtime_short_of_local: bool = False

    def __post_init__(self) -> None:
        _text(self.identity, "provider candidate identity", 128)
        _text(self.work_identity, "provider candidate work identity", 128)
        if type(self.runtime_short_of_local) is not bool:
            raise ReportValueError("provider candidate runtime comparison is invalid")
        if type(self.claims) is not tuple or any(
            type(value) is not ProviderClaim for value in self.claims
        ):
            raise ReportValueError("provider candidate claims are invalid")
        references = tuple(value.reference for value in self.claims)
        if len(set(references)) != len(references):
            raise ReportValueError("provider candidate claim references are duplicated")
        if tuple(value.raw_order for value in self.claims) != tuple(
            sorted(value.raw_order for value in self.claims)
        ):
            raise ReportValueError(
                "provider candidate claims are not in raw source order"
            )
        claims_by_reference = {value.reference: value for value in self.claims}
        if (
            type(self.identity_bindings) is not tuple
            or len(self.identity_bindings) > MAX_CONTRIBUTIONS
            or any(
                type(value) is not ProviderIdentityBinding
                for value in self.identity_bindings
            )
            or len(set(self.identity_bindings)) != len(self.identity_bindings)
            or len({value.claim_reference for value in self.identity_bindings})
            != len(self.identity_bindings)
            or len(
                {
                    (value.scope, value.role, value.source_ordinal)
                    for value in self.identity_bindings
                }
            )
            != len(self.identity_bindings)
            or self.identity_bindings
            != tuple(
                sorted(
                    self.identity_bindings,
                    key=lambda value: (
                        value.scope.value,
                        value.role or "",
                        value.source_ordinal,
                        value.identity,
                        value.claim_reference,
                    ),
                )
            )
        ):
            raise ReportValueError("provider identity bindings are invalid")
        for binding in self.identity_bindings:
            claim = claims_by_reference.get(binding.claim_reference)
            if (
                claim is None
                or claim.kind is not ClaimKind.CREATOR
                or claim.state is not FieldState.VALID
                or claim.value is None
                or claim.scope is not binding.scope
                or claim.role != binding.role
            ):
                raise ReportValueError("provider identity binding is misbound")
        # Evidence is only meaningful when it remains bound to this exact
        # edition/work pair.  Keep these invariants here so replay and every
        # downstream consumer reject a forged cross-candidate attachment.
        edition_only = {
            ProviderEvidenceKind.EDITION_WORK_RELATION,
            ProviderEvidenceKind.EDITION_WORK_RELATION_CONTRADICTION,
            ProviderEvidenceKind.EDITION_COVER_ID,
            ProviderEvidenceKind.PAGE_COUNT,
            ProviderEvidenceKind.PAGINATION,
            ProviderEvidenceKind.PHYSICAL_FORMAT,
            ProviderEvidenceKind.PUBLICATION_DATE_TEXT,
            ProviderEvidenceKind.COPYRIGHT_DATE,
            ProviderEvidenceKind.RESPONSIBILITY_STATEMENT,
            ProviderEvidenceKind.DISTRIBUTOR,
            ProviderEvidenceKind.EDITION_STATEMENT,
            ProviderEvidenceKind.TRANSLATION_STATEMENT,
            ProviderEvidenceKind.EDITION_DESCRIPTION,
            # A marketplace and a running structure are properties of one
            # recorded manifestation, exactly as `DURATION` is.
            ProviderEvidenceKind.ASIN_MARKETPLACE,
            ProviderEvidenceKind.CHAPTER_STRUCTURE,
            ProviderEvidenceKind.RECORDING_CUT,
        }
        work_only = {
            ProviderEvidenceKind.WORK_COVER_ID,
            ProviderEvidenceKind.FIRST_PUBLICATION_DATE,
            ProviderEvidenceKind.AUTHOR_IDENTITY,
            ProviderEvidenceKind.CONTRIBUTOR_IDENTITY,
            ProviderEvidenceKind.SEARCH_PUBLISHER,
            ProviderEvidenceKind.SEARCH_PUBLICATION_DATE,
            ProviderEvidenceKind.SEARCH_LANGUAGE,
            ProviderEvidenceKind.SEARCH_EDITION,
            ProviderEvidenceKind.TAXONOMY,
            ProviderEvidenceKind.DESCRIPTION_TRANSFORMATION,
        }
        work_relations = tuple(
            value
            for value in self.evidence
            if value.kind is ProviderEvidenceKind.EDITION_WORK_RELATION
        )
        work_relation_contradictions = tuple(
            value
            for value in self.evidence
            if value.kind is ProviderEvidenceKind.EDITION_WORK_RELATION_CONTRADICTION
        )
        # One candidate is one recording, so it has one structure and one cut
        # and resolved in one marketplace. Two of any is a merge fault, and the
        # vector is also the only unbounded-looking value the document carries.
        if any(
            sum(value.kind is kind for value in self.evidence) > 1
            for kind in (
                ProviderEvidenceKind.CHAPTER_STRUCTURE,
                ProviderEvidenceKind.ASIN_MARKETPLACE,
                ProviderEvidenceKind.RECORDING_CUT,
            )
        ):
            raise ReportValueError("provider audio structure evidence is duplicated")
        if (
            len(work_relations) > 1
            or len(work_relation_contradictions) > 1
            or (work_relation_contradictions and len(work_relations) != 1)
            or (
                work_relation_contradictions
                and (
                    any(value.scope is ClaimScope.WORK for value in self.claims)
                    or any(value.scope is ClaimScope.WORK for value in self.evidence)
                    or any(
                        value.scope is ClaimScope.WORK
                        for value in self.identity_bindings
                    )
                )
            )
            or any(
                (value.kind in edition_only and value.scope is not ClaimScope.EDITION)
                or (value.kind in work_only and value.scope is not ClaimScope.WORK)
                or (
                    value.kind is ProviderEvidenceKind.EDITION_WORK_RELATION
                    and value.value != self.work_identity
                )
                for value in self.evidence
            )
        ):
            raise ReportValueError("provider rich evidence is misbound")
        if (
            type(self.evidence) is not tuple
            or len(self.evidence) > MAX_PROVIDER_EVIDENCE
            or any(type(value) is not ProviderEvidence for value in self.evidence)
            or len(set(self.evidence)) != len(self.evidence)
            or self.evidence
            != tuple(
                sorted(
                    self.evidence,
                    key=lambda value: (
                        value.scope.value,
                        value.kind.value,
                        value.value,
                        value.role or "",
                        ("" if value.date_event is None else value.date_event.value),
                        (
                            ""
                            if value.date_precision is None
                            else value.date_precision.value
                        ),
                        value.date_normalized or "",
                        value.taxonomy_type or "",
                        (
                            ""
                            if value.date_confidence is None
                            else value.date_confidence.value
                        ),
                        value.source_ordinal,
                    ),
                )
            )
        ):
            raise ReportValueError("provider rich evidence is invalid")

    def to_data(self) -> dict[str, object]:
        return {
            "claims": [value.to_data() for value in self.claims],
            "evidence": [value.to_data() for value in self.evidence],
            "identity": self.identity,
            "identity_bindings": [value.to_data() for value in self.identity_bindings],
            "runtime_short_of_local": self.runtime_short_of_local,
            "work_identity": self.work_identity,
        }


def _provider_evidence_order(value: ProviderEvidence) -> tuple[str | int, ...]:
    return (
        value.scope.value,
        value.kind.value,
        value.value,
        value.role or "",
        "" if value.date_event is None else value.date_event.value,
        "" if value.date_precision is None else value.date_precision.value,
        value.date_normalized or "",
        value.taxonomy_type or "",
        "" if value.date_confidence is None else value.date_confidence.value,
        value.source_ordinal,
    )


def canonical_provider_evidence(
    evidence: list[ProviderEvidence],
) -> tuple[ProviderEvidence, ...]:
    """Order one candidate's evidence exactly as the report document requires.

    Source ordinals are allocated before canonical ordering so a repeated
    provider value stays independently attributable to this candidate.
    """
    ordered = tuple(
        sorted(
            (
                replace(value, source_ordinal=index)
                for index, value in enumerate(evidence)
            ),
            key=_provider_evidence_order,
        )
    )
    if len(ordered) > MAX_PROVIDER_EVIDENCE:
        raise ValueError("provider rich evidence exceeds its bound")
    return ordered


@dataclass(frozen=True, slots=True)
class ProviderLaneCandidate:
    reference: str
    edition_identity: str
    work_identity: str
    # How this lane kept the product as the recording (#1723): set only where
    # this lane's own copy was corroborated, and `None` everywhere else.
    admission_basis: str | None = None

    def __post_init__(self) -> None:
        if _LANE_CANDIDATE_REFERENCE.fullmatch(self.reference) is None:
            raise ReportValueError("provider lane candidate reference is invalid")
        _text(self.edition_identity, "provider candidate identity", 128)
        _text(self.work_identity, "provider candidate work identity", 128)
        if self.admission_basis is not None and (
            type(self.admission_basis) is not str
            or self.admission_basis not in RECORDING_ADMISSION_BASES
        ):
            raise ReportValueError("provider admission basis is invalid")

    def to_data(self) -> dict[str, str | None]:
        return {
            "admission_basis": self.admission_basis,
            "edition_identity": self.edition_identity,
            "reference": self.reference,
            "work_identity": self.work_identity,
        }


@dataclass(frozen=True, slots=True)
class RecordingLookupHint:
    """One refused product's ASIN, kept only so it can be looked up (#1257).

    A WORK rung returned the product inside the tight runtime band, and
    work-identity admission refused it. The hint asserts nothing about the
    work or the recording: it records the ASIN, the runtime the product stated
    and the rung that returned it, and the identifier feed asks the per-ASIN
    lanes about it, where admission is unchanged.
    """

    asin: str
    runtime_seconds: int
    rung: WorkDispatchLineage

    def __post_init__(self) -> None:
        if (
            type(self.asin) is not str
            or canonical_asin(self.asin) != self.asin
            or not bounded_integer(1, MAX_DURATION_MILLISECONDS // 1000)(
                self.runtime_seconds
            )
            or type(self.rung) is not WorkDispatchLineage
        ):
            raise ReportValueError("recording lookup hint is invalid")

    def to_data(self) -> dict[str, object]:
        return {
            "asin": self.asin,
            "basis": _RECORDING_LOOKUP_HINT_BASIS,
            "rung": self.rung.to_data(),
            "runtime_seconds": self.runtime_seconds,
        }


@dataclass(frozen=True, slots=True)
class ProviderLaneDispatch:
    """One audiobook lane's dispatch outcome, ladder depth and near-miss (#1258).

    Pure observation: it holds a closed outcome and two integers and nothing a
    decision reads. `rungs` counts the WORK rungs the lane attempted, and
    `near_miss_seconds` is the provider-minus-local runtime of the nearest
    title-matching product the loose band contradicted. The report states
    which lanes may carry each and replays both.
    """

    outcome: DispatchOutcome
    rungs: int | None = None
    near_miss_seconds: int | None = None

    def __post_init__(self) -> None:
        if (
            type(self.outcome) is not DispatchOutcome
            or (self.rungs is not None and not non_negative_integer(self.rungs))
            or (
                self.near_miss_seconds is not None
                and type(self.near_miss_seconds) is not int
            )
        ):
            raise ReportValueError("provider lane dispatch is invalid")

    def to_data(self) -> dict[str, object]:
        return {
            "near_miss_seconds": self.near_miss_seconds,
            "outcome": self.outcome.value,
            "rungs": self.rungs,
        }


def lane_dispatch_outcome(
    lane: ProviderLaneObservation, *, starved: bool
) -> DispatchOutcome | None:
    """Map one lane onto the outcome its status, ladder and cause allow.

    Only an incomplete lane can be starved, and whether it was is the caller's
    fact. A no-match WORK lane is refused or empty only where it walked its
    whole ladder; a provider that keeps no ladder cannot say which.
    """
    if lane.status is ProviderStatus.INCOMPLETE and starved:
        return DispatchOutcome.STARVED
    if lane.status is not ProviderStatus.NO_MATCH:
        return _DISPATCH_OUTCOMES.get(lane.status)
    if lane.kind is not ProviderQueryKind.WORK:
        return DispatchOutcome.EMPTY
    if not lane.exhausted_dispatch:
        return DispatchOutcome.EMPTY_OR_REFUSED
    if any(
        value.category is FailureCategory.WORK_IDENTITY_REFUSED
        for value in lane.diagnostics
    ):
        return DispatchOutcome.REFUSED
    return DispatchOutcome.EMPTY


_STARVATION_DIAGNOSTIC = (FailureCategory.TIMEOUT, FailureStage.REQUEST, False)
# The diagnostics an aggregate-byte and a dispatch-count cause become.
_BUDGET_DIAGNOSTICS = frozenset(
    {
        (FailureCategory.OVERSIZED_RESPONSE, FailureStage.RESPONSE, False),
        (FailureCategory.LOOKUP_CONSTRUCTION, FailureStage.LOOKUP, False),
    }
)


def starvation_backed(
    provider: ProviderObservation, lane: ProviderLaneObservation
) -> bool:
    """Say whether the persisted diagnostics can back a starved lane (#1258).

    The deadline's undispatched request is a non-retryable request timeout,
    stated on the lane by a provider that keeps per-lane causes and on the
    provider otherwise. A provider that also stopped for its byte or dispatch
    budget cannot say the deadline alone stopped the lane.
    """
    provider_keys = {
        (value.category, value.stage, value.retryable) for value in provider.diagnostics
    }
    lane_keys = {
        (value.category, value.stage, value.retryable) for value in lane.diagnostics
    }
    return _STARVATION_DIAGNOSTIC in provider_keys | lane_keys and not (
        provider_keys & _BUDGET_DIAGNOSTICS
    )


def provider_dispatch_class(observation: ProviderObservation) -> DispatchOutcome:
    """Derive one provider's dispatch class from its aggregate status and lanes.

    The aggregate status already ranks the lanes, so this only splits the two
    statuses a lane outcome refines: a refusal outranks an empty ladder, and
    one starved lane makes an incomplete provider starved.
    """
    outcomes = {
        lane.dispatch.outcome for lane in observation.lanes if lane.dispatch is not None
    }
    if observation.status is ProviderStatus.NO_MATCH:
        return next(
            (
                value
                for value in (DispatchOutcome.REFUSED, DispatchOutcome.EMPTY)
                if value in outcomes
            ),
            DispatchOutcome.EMPTY_OR_REFUSED,
        )
    if observation.status is ProviderStatus.INCOMPLETE:
        return (
            DispatchOutcome.STARVED
            if DispatchOutcome.STARVED in outcomes
            else DispatchOutcome.UNAVAILABLE
        )
    if observation.status is ProviderStatus.QUERY_LIMIT_EXCEEDED:
        return DispatchOutcome.NOT_DISPATCHED
    return _DISPATCH_OUTCOMES[observation.status]


@dataclass(frozen=True, slots=True)
class ProviderLaneObservation:
    identity: str
    kind: ProviderQueryKind
    status: ProviderStatus
    input_references: tuple[str, ...] = ()
    matched_family: str | None = None
    candidates: tuple[ProviderLaneCandidate, ...] = ()
    diagnostics: tuple[FailureDiagnostic, ...] = ()
    dispatch_lineage: WorkDispatchLineage | None = None
    transformation_lineage: WorkTitleTransformationLineage | None = None
    exhausted_dispatch: tuple[WorkDispatchLineage, ...] = ()
    recording_lookup_hints: tuple[RecordingLookupHint, ...] = ()
    dispatch: ProviderLaneDispatch | None = None
    # The refused edition identities this WORK lane added to its observation's
    # `identity_refused_candidates` (#1355), retained or truncated, sorted;
    # identities an earlier lane added are not repeated.
    identity_refused_new: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        self._validate_lane()
        self._validate_dispatch()
        refused = self.identity_refused_new
        if type(refused) is not tuple or (
            refused
            and (
                self.kind is not ProviderQueryKind.WORK
                or self.status is not ProviderStatus.NO_MATCH
                or len(refused) > MAX_IDENTITY_REFUSED_PER_LANE
                or any(type(value) is not str for value in refused)
                or refused != tuple(sorted(set(refused)))
            )
        ):
            raise ReportValueError("provider lane refused identities are invalid")
        for value in refused:
            _text(value, "provider lane refused identity", 128)

    def _validate_dispatch(self) -> None:
        """Hold one dispatch record to the outcome its lane allows (#1258)."""
        dispatch = self.dispatch
        if dispatch is not None and (
            type(dispatch) is not ProviderLaneDispatch
            or dispatch.outcome
            is not lane_dispatch_outcome(
                self, starved=dispatch.outcome is DispatchOutcome.STARVED
            )
            or (
                self.kind is not ProviderQueryKind.WORK
                and (
                    dispatch.rungs is not None or dispatch.near_miss_seconds is not None
                )
            )
        ):
            raise ReportValueError("provider lane dispatch is invalid")

    def _validate_lane(self) -> None:
        if (
            _LANE_IDENTITY.fullmatch(self.identity) is None
            or self.kind not in PROVIDER_LANE_KINDS
            or type(self.status) is not ProviderStatus
        ):
            raise ReportValueError("provider lane is invalid")
        if (
            type(self.input_references) is not tuple
            or tuple(sorted(set(self.input_references))) != self.input_references
            or any(
                _REFERENCE.fullmatch(value) is None or not value.startswith("local_")
                for value in self.input_references
            )
        ):
            raise ReportValueError("provider lane input references are invalid")
        if self.kind is ProviderQueryKind.ISBN:
            if (
                type(self.matched_family) is not str
                or re.fullmatch(r"97[89][0-9]{10}", self.matched_family) is None
                or not self.input_references
            ):
                raise ReportValueError("provider ISBN lane is invalid")
        elif self.kind in {ProviderQueryKind.LINK, ProviderQueryKind.RECORD}:
            # A link lane is asked with the owner's link alone (#1477), and a
            # record lane with the report's carried record alone (#1353).
            if self.matched_family is not None or self.input_references:
                raise ReportValueError("provider link lane inputs are invalid")
        elif self.matched_family is not None or not self.input_references:
            # A WORK or ASIN lane carries no ISBN family, and every lane names
            # the local claims it was dispatched from.
            raise ReportValueError("provider lane inputs are invalid")
        if (
            type(self.candidates) is not tuple
            or any(
                type(value) is not ProviderLaneCandidate for value in self.candidates
            )
            or tuple(value.reference for value in self.candidates)
            != tuple(sorted({value.reference for value in self.candidates}))
            or (self.status is ProviderStatus.CANDIDATES) != bool(self.candidates)
            or not diagnostics_are_canonical(self.diagnostics)
            or any(
                value.component is not FailureComponent.PROVIDER
                or _PROVIDER_DIAGNOSTIC_STAGES.get(value.category) is not value.stage
                or value.current is not None
                for value in self.diagnostics
            )
            or (
                self.dispatch_lineage is not None
                and (
                    type(self.dispatch_lineage) is not WorkDispatchLineage
                    or self.kind is not ProviderQueryKind.WORK
                    or self.status
                    not in {
                        ProviderStatus.CANDIDATES,
                        ProviderStatus.CANDIDATE_LIMIT_EXCEEDED,
                    }
                )
            )
            or (
                self.transformation_lineage is not None
                and (
                    type(self.transformation_lineage)
                    is not WorkTitleTransformationLineage
                    or self.dispatch_lineage is None
                    or self.kind is not ProviderQueryKind.WORK
                    or self.status
                    not in {
                        ProviderStatus.CANDIDATES,
                        ProviderStatus.CANDIDATE_LIMIT_EXCEEDED,
                    }
                )
            )
        ):
            raise ReportValueError("provider lane candidates are invalid")
        if type(self.exhausted_dispatch) is not tuple or any(
            type(value) is not WorkDispatchLineage for value in self.exhausted_dispatch
        ):
            raise ReportValueError("provider lane exhausted dispatch is invalid")
        if not self.exhausted_dispatch:
            # Admission refusal is a ladder fact, so only a lane that walked
            # its whole ladder can state it.
            if any(
                value.category is FailureCategory.WORK_IDENTITY_REFUSED
                for value in self.diagnostics
            ):
                raise ReportValueError("provider lane refusal is invalid")
            self._validate_recording_lookup_hints()
            return
        # Every dispatched rung was either empty or returned products that
        # work-identity admission refused, and the lane states how many of
        # each: empty rungs, and refused products rather than refused rungs.
        empty_rungs = next(
            (
                value.count
                for value in self.diagnostics
                if value.category is FailureCategory.EMPTY_NO_MATCH
            ),
            0,
        )
        refused_products = next(
            (
                value.count
                for value in self.diagnostics
                if value.category is FailureCategory.WORK_IDENTITY_REFUSED
            ),
            0,
        )
        refused_rungs = len(self.exhausted_dispatch) - empty_rungs
        if (
            self.kind is not ProviderQueryKind.WORK
            or self.status is not ProviderStatus.NO_MATCH
            or self.dispatch_lineage is not None
            or self.transformation_lineage is not None
            or len(set(self.exhausted_dispatch)) != len(self.exhausted_dispatch)
            or refused_rungs < 0
            or (refused_rungs > 0) != (refused_products > 0)
            or refused_products < refused_rungs
            or self.diagnostics
            != work_ladder_diagnostics(empty_rungs, refused_products)
        ):
            raise ReportValueError("provider lane exhausted dispatch is invalid")
        self._validate_recording_lookup_hints()

    def _validate_recording_lookup_hints(self) -> None:
        """Keep hints on the two lanes that can state them (#1257).

        A walked-out WORK lane states them from its refused rungs, and an
        admitted one from its own rung or an earlier one.
        """
        hints = self.recording_lookup_hints
        if type(hints) is not tuple or (
            hints
            and (
                any(type(value) is not RecordingLookupHint for value in hints)
                or len(hints) > MAX_RECORDING_LOOKUP_HINTS
                or tuple(value.asin for value in hints)
                != tuple(sorted({value.asin for value in hints}))
                or self.kind is not ProviderQueryKind.WORK
                or (
                    self.status is ProviderStatus.NO_MATCH
                    and (
                        not self.exhausted_dispatch
                        or any(
                            value.rung not in self.exhausted_dispatch for value in hints
                        )
                        or not any(
                            value.category is FailureCategory.WORK_IDENTITY_REFUSED
                            for value in self.diagnostics
                        )
                    )
                )
                or (
                    self.status is ProviderStatus.CANDIDATES
                    and self.dispatch_lineage is None
                )
                or self.status
                not in {ProviderStatus.NO_MATCH, ProviderStatus.CANDIDATES}
            )
        ):
            raise ReportValueError("provider lane recording lookup hints are invalid")

    def to_data(self) -> dict[str, object]:
        return {
            "candidates": [value.to_data() for value in self.candidates],
            "identity": self.identity,
            "input_references": list(self.input_references),
            "kind": self.kind.value,
            "matched_family": self.matched_family,
            "status": self.status.value,
            "diagnostics": [value.to_data() for value in self.diagnostics],
            "dispatch_lineage": (
                None
                if self.dispatch_lineage is None
                else self.dispatch_lineage.to_data()
            ),
            "transformation_lineage": (
                None
                if self.transformation_lineage is None
                else self.transformation_lineage.to_data()
            ),
            "exhausted_dispatch": [
                value.to_data() for value in self.exhausted_dispatch
            ],
            "recording_lookup_hints": [
                value.to_data() for value in self.recording_lookup_hints
            ],
            "dispatch": None if self.dispatch is None else self.dispatch.to_data(),
            "identity_refused_new": list(self.identity_refused_new),
        }


def work_ladder_diagnostics(
    empty_rungs: int, refused_products: int
) -> tuple[FailureDiagnostic, ...]:
    """State one exhausted WORK ladder's empty rungs and refused products."""
    return tuple(
        value
        for value in (
            FailureDiagnostic(
                FailureCategory.EMPTY_NO_MATCH,
                FailureComponent.PROVIDER,
                FailureStage.RESPONSE,
                retryable=False,
                count=empty_rungs,
            ),
            FailureDiagnostic(
                FailureCategory.WORK_IDENTITY_REFUSED,
                FailureComponent.PROVIDER,
                FailureStage.IDENTITY,
                retryable=False,
                count=refused_products,
            ),
        )
        if value.count
    )


@dataclass(frozen=True, slots=True)
class ProviderConvergence:
    work_identity: str
    lane_identities: tuple[str, ...]

    def __post_init__(self) -> None:
        _text(self.work_identity, "provider convergence work identity", 128)
        if (
            type(self.lane_identities) is not tuple
            or len(self.lane_identities) < 2
            or tuple(sorted(set(self.lane_identities))) != self.lane_identities
            or any(
                _LANE_IDENTITY.fullmatch(value) is None
                for value in self.lane_identities
            )
        ):
            raise ReportValueError("provider convergence is invalid")

    def to_data(self) -> dict[str, object]:
        return {
            "lane_identities": list(self.lane_identities),
            "work_identity": self.work_identity,
        }


# A provider in one of these was never asked, so it claims no inputs.
_INACTIVE_PROVIDER_STATUSES = frozenset(
    {
        ProviderStatus.DISABLED,
        ProviderStatus.INSUFFICIENT_INPUT,
        ProviderStatus.NOT_NEEDED,
    }
)

_PROVIDER_DIAGNOSTIC_STAGES = {
    FailureCategory.ADAPTER_FAULT: FailureStage.EXECUTION,
    FailureCategory.AUTHENTICATION: FailureStage.RESPONSE,
    FailureCategory.BURST_THROTTLE: FailureStage.RESPONSE,
    FailureCategory.CANDIDATE_LIMIT_EXCEEDED: FailureStage.RESPONSE,
    FailureCategory.CANCELLATION: FailureStage.EXECUTION,
    FailureCategory.DAILY_QUOTA_EXHAUSTED: FailureStage.RESPONSE,
    FailureCategory.EMPTY_NO_MATCH: FailureStage.RESPONSE,
    FailureCategory.HTTP_NON_SUCCESS: FailureStage.RESPONSE,
    FailureCategory.IDENTITY: FailureStage.IDENTITY,
    FailureCategory.LOOKUP_CONSTRUCTION: FailureStage.LOOKUP,
    FailureCategory.MALFORMED_RESPONSE: FailureStage.RESPONSE,
    FailureCategory.OVERSIZED_RESPONSE: FailureStage.RESPONSE,
    FailureCategory.PROVIDER_DECLARED_ERROR: FailureStage.RESPONSE,
    FailureCategory.QUOTA_RATE_LIMIT: FailureStage.RESPONSE,
    FailureCategory.REGION_UNAVAILABLE: FailureStage.RESPONSE,
    FailureCategory.SCHEMA_CONSTRUCTION: FailureStage.SCHEMA,
    FailureCategory.TIMEOUT: FailureStage.REQUEST,
    FailureCategory.TRANSPORT: FailureStage.REQUEST,
    FailureCategory.UNKNOWN: FailureStage.RESPONSE,
    FailureCategory.WORK_IDENTITY_REFUSED: FailureStage.IDENTITY,
}


@dataclass(frozen=True, slots=True)
class ProviderObservation:
    provider: str
    status: ProviderStatus
    input_references: tuple[str, ...] = ()
    candidates: tuple[ProviderCandidate, ...] = ()
    query_kind: ProviderQueryKind = ProviderQueryKind.NONE
    authority: str | None = None
    lanes: tuple[ProviderLaneObservation, ...] = ()
    convergence: tuple[ProviderConvergence, ...] = ()
    accessed_at: str | None = None
    diagnostics: tuple[FailureDiagnostic, ...] = ()
    request_accounting: ProviderRequestAccounting = ProviderRequestAccounting()
    edition_enrichment_overflow: EditionEnrichmentOverflow | None = None
    dispatch_lineage: WorkDispatchLineage | None = None
    transformation_lineage: WorkTitleTransformationLineage | None = None

    recording_lookup_candidates: tuple[ProviderCandidate, ...] = ()
    # A product an ASIN lane refused, retained with the claims its stub in
    # `candidates` lost (#1307). Never read for admission: it records what was
    # refused, so a report can say a tight product was refused by title.
    refused_products: tuple[ProviderCandidate, ...] = ()
    # Hardcover audio editions of an admitted work that credit a narrator and
    # state a runtime inside the tight band of the recording (#962, ADR-0089).
    # Never read for admission or as field evidence: a Hardcover edition is
    # never an independent source, since an Audible exclusive's facts can only
    # have come from Audible. It only witnesses which recording the file is.
    audio_editions: tuple[ProviderCandidate, ...] = ()
    # A WORK answer that set admission refused, kept whole for ADR-0096's
    # level path (#1355): the union over the rungs and lanes that refused,
    # at most `MAX_CANDIDATES`, and how many more the bound or the report's
    # byte budget dropped. Never read by set admission, productions, live
    # consumers or `candidates`; only the level seam reads it, through its
    # set rule, and a truncated set admits nothing there.
    identity_refused_candidates: tuple[ProviderCandidate, ...] = ()
    identity_refused_truncated: int = 0

    def __post_init__(self) -> None:
        _name(self.provider, "provider")
        if (
            type(self.status) is not ProviderStatus
            or type(self.query_kind) is not ProviderQueryKind
            or self.authority not in PROVIDER_AUTHORITIES
        ):
            raise ReportValueError("provider status is invalid")
        if self.accessed_at is not None:
            validate_provider_access_time(self.accessed_at)
        if type(self.request_accounting) is not ProviderRequestAccounting:
            raise ReportValueError("provider request accounting is invalid")
        if self.dispatch_lineage is not None and (
            type(self.dispatch_lineage) is not WorkDispatchLineage
            or self.query_kind is not ProviderQueryKind.WORK
            or self.status
            not in {
                ProviderStatus.CANDIDATES,
                ProviderStatus.CANDIDATE_LIMIT_EXCEEDED,
            }
            or self.lanes
        ):
            raise ReportValueError("provider work dispatch lineage is invalid")
        if self.transformation_lineage is not None and (
            type(self.transformation_lineage) is not WorkTitleTransformationLineage
            or self.dispatch_lineage is None
            or self.query_kind is not ProviderQueryKind.WORK
            or self.status
            not in {
                ProviderStatus.CANDIDATES,
                ProviderStatus.CANDIDATE_LIMIT_EXCEEDED,
            }
            or self.lanes
        ):
            raise ReportValueError("provider work transformation lineage is invalid")
        if not diagnostics_are_canonical(self.diagnostics) or any(
            value.component is not FailureComponent.PROVIDER
            or _PROVIDER_DIAGNOSTIC_STAGES.get(value.category) is not value.stage
            or value.current is not None
            for value in self.diagnostics
        ):
            raise ReportValueError("provider diagnostics are invalid")
        if (
            type(self.input_references) is not tuple
            or tuple(sorted(set(self.input_references))) != self.input_references
            or any(
                _REFERENCE.fullmatch(value) is None or not value.startswith("local_")
                for value in self.input_references
            )
        ):
            raise ReportValueError("provider input references are invalid")
        if (
            type(self.candidates) is not tuple
            or len(self.candidates) > MAX_CANDIDATES
            or any(type(value) is not ProviderCandidate for value in self.candidates)
        ):
            raise ReportValueError("provider candidates are invalid")
        # The iTunes work rules read a listing by its identity, and only this
        # authority's listings are kept out of an audiobook's fields (#2640).
        if self.authority != "itunes_search" and any(
            value.identity.startswith("itunes-collection-") for value in self.candidates
        ):
            raise ReportValueError("provider candidate names another source")
        identities = tuple(value.identity for value in self.candidates)
        if identities != tuple(sorted(set(identities))):
            raise ReportValueError(
                "provider candidates are not in canonical identity order"
            )
        self._validate_retained_side_candidates()
        if (self.status is ProviderStatus.CANDIDATES) != bool(self.candidates):
            raise ReportValueError("provider status and candidates disagree")
        self._validate_edition_overflow()
        if self.status in _INACTIVE_PROVIDER_STATUSES and self.input_references:
            raise ReportValueError("inactive provider cannot claim inputs")
        if any(
            claim.reference
            != stable_reference(
                "provider",
                _provider_reference_data(
                    self.provider,
                    candidate.identity,
                    claim.kind,
                    claim.value,
                    claim.state,
                    claim.scope,
                    claim.applicability,
                    claim.role,
                    claim.raw_order,
                    claim.date_event,
                    claim.date_precision,
                    claim.date_lexical,
                    claim.date_confidence,
                ),
            )
            for candidate in (
                *self.candidates,
                *self.recording_lookup_candidates,
                *self.refused_products,
                *self.audio_editions,
                *self.identity_refused_candidates,
            )
            for claim in candidate.claims
        ):
            raise ReportValueError("provider candidate claim reference is inconsistent")
        if (
            type(self.lanes) is not tuple
            or any(type(value) is not ProviderLaneObservation for value in self.lanes)
            or tuple(value.identity for value in self.lanes)
            != tuple(sorted({value.identity for value in self.lanes}))
        ):
            raise ReportValueError("provider lanes are invalid")
        if self.lanes:
            expected_kind = (
                self.lanes[0].kind
                if len(self.lanes) == 1
                else ProviderQueryKind.DISCOVERY
            )
            if self.query_kind is not expected_kind:
                raise ReportValueError("provider aggregate query kind is inconsistent")
            expected_inputs = tuple(
                sorted(
                    {
                        reference
                        for lane in self.lanes
                        for reference in lane.input_references
                    }
                )
            )
            # An inactive aggregate claims no inputs, so its lanes' inputs are
            # not its own: a disabled provider's, or one whose every lane had
            # too little to search with (#1498).
            if (
                self.status not in _INACTIVE_PROVIDER_STATUSES
                and self.input_references != expected_inputs
            ):
                raise ReportValueError("provider aggregate inputs are inconsistent")
        lane_references = tuple(
            candidate.reference for lane in self.lanes for candidate in lane.candidates
        )
        if len(set(lane_references)) != len(lane_references):
            raise ReportValueError("provider lane candidate references are duplicated")
        if any(
            candidate.reference
            != provider_lane_candidate_reference(
                self.provider,
                lane.identity,
                candidate.edition_identity,
                candidate.work_identity,
            )
            for lane in self.lanes
            for candidate in lane.candidates
        ):
            raise ReportValueError("provider lane candidate reference is inconsistent")
        candidates_by_identity = {
            candidate.identity: candidate for candidate in self.candidates
        }
        if any(
            candidate.edition_identity not in candidates_by_identity
            or candidates_by_identity[candidate.edition_identity].work_identity
            != candidate.work_identity
            for lane in self.lanes
            for candidate in lane.candidates
        ):
            raise ReportValueError("provider lane candidates are inconsistent")
        lanes_by_work: dict[str, set[str]] = {}
        for lane in self.lanes:
            for candidate in lane.candidates:
                if candidate.work_identity == "unresolved":
                    continue
                lanes_by_work.setdefault(candidate.work_identity, set()).add(
                    lane.identity
                )
        expected_convergence = tuple(
            ProviderConvergence(work_identity, tuple(sorted(lane_identities)))
            for work_identity, lane_identities in sorted(lanes_by_work.items())
            if len(lane_identities) > 1
        )
        if self.convergence:
            if self.convergence != expected_convergence:
                raise ReportValueError("provider convergence is inconsistent")
        elif expected_convergence:
            object.__setattr__(self, "convergence", expected_convergence)

    def _validate_edition_overflow(self) -> None:
        """Hold an overflow witness to the one WORK lane that overflowed."""
        if self.edition_enrichment_overflow is not None and (
            type(self.edition_enrichment_overflow) is not EditionEnrichmentOverflow
            or self.status is not ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
            or self.candidates
            or self.convergence
            or (
                self.lanes
                and len(
                    tuple(
                        lane
                        for lane in self.lanes
                        if lane.kind is ProviderQueryKind.WORK
                        and lane.status is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
                        and not lane.candidates
                    )
                )
                != 1
            )
            or any(lane.candidates for lane in self.lanes)
        ):
            raise ReportValueError("edition overflow witness is invalid")
        if self.edition_enrichment_overflow is not None and any(
            author.links
            or author
            != ProviderClaim.create(
                provider=self.provider,
                candidate=self.edition_enrichment_overflow.work_identity,
                kind=ClaimKind.CREATOR,
                value=author.value,
                state=author.state,
                scope=ClaimScope.WORK,
                applicability=author.applicability,
                role="author",
                raw_order=author.raw_order,
            )
            for author in self.edition_enrichment_overflow.authors
        ):
            raise ReportValueError(
                "edition overflow witness references are inconsistent"
            )

    def _validate_retained_side_candidates(self) -> None:
        """Validate the records kept beside `candidates`, never read as them.

        Recording-lookup candidates, refused ASIN products, Hardcover audio
        editions and refused WORK answers (#1355) each name their own
        provenance; none is ever a candidate of the observation.
        """
        if (
            type(self.recording_lookup_candidates) is not tuple
            or len(self.recording_lookup_candidates) > MAX_CANDIDATES
            or any(
                type(value) is not ProviderCandidate
                for value in self.recording_lookup_candidates
            )
        ):
            raise ReportValueError("recording lookup candidates are invalid")
        lookup_identities = tuple(
            value.identity for value in self.recording_lookup_candidates
        )
        if lookup_identities != tuple(sorted(set(lookup_identities))):
            raise ReportValueError("recording lookup candidates are not canonical")
        if self.recording_lookup_candidates:
            work_lanes = tuple(
                lane for lane in self.lanes if lane.kind is ProviderQueryKind.WORK
            )
            if (
                self.authority not in AUDIOBOOK_PROVIDER_AUTHORITIES
                or self.edition_enrichment_overflow is not None
                or self.dispatch_lineage is not None
                or self.transformation_lineage is not None
                or (
                    not self.lanes
                    and (
                        self.query_kind is not ProviderQueryKind.WORK
                        or self.status is not ProviderStatus.NO_MATCH
                        or self.candidates
                    )
                )
                # Hints come from the asserted lane, which the report pins;
                # an audiobook's alternative lane may stand beside it.
                or (
                    self.lanes
                    and (
                        not 1 <= len(work_lanes) <= 2
                        or not any(
                            lane.status is ProviderStatus.NO_MATCH
                            and not lane.candidates
                            and lane.dispatch_lineage is None
                            and lane.transformation_lineage is None
                            for lane in work_lanes
                        )
                    )
                )
            ):
                raise ReportValueError("recording lookup provenance is invalid")
        self._validate_refused_products()
        self._validate_audio_editions()
        self._validate_identity_refused()

    def _validate_identity_refused(self) -> None:
        """Hold refused WORK answers to the lanes that refused them (#1355).

        The set is kept only while no lane admitted anything, at most
        `MAX_CANDIDATES` records in canonical identity order. Each lane names
        the identities it added; their union is exactly the retained records
        plus the truncated count, so a forged or dropped record never reads
        back. A lane-less observation is one lane's qualified answer, which
        is never truncated.
        """
        retained = self.identity_refused_candidates
        truncated = self.identity_refused_truncated
        if type(self.lanes) is not tuple or any(
            type(value) is not ProviderLaneObservation for value in self.lanes
        ):
            raise ReportValueError("provider lanes are invalid")
        if (
            type(retained) is not tuple
            or len(retained) > MAX_CANDIDATES
            or any(type(value) is not ProviderCandidate for value in retained)
            or type(truncated) is not int
            or truncated < 0
        ):
            raise ReportValueError("refused work answers are invalid")
        identities = tuple(value.identity for value in retained)
        if identities != tuple(sorted(set(identities))):
            raise ReportValueError("refused work answers are not canonical")
        added = tuple(
            identity for lane in self.lanes for identity in lane.identity_refused_new
        )
        if not retained and not truncated and not added:
            return
        if (
            self.candidates
            or any(lane.status is ProviderStatus.CANDIDATES for lane in self.lanes)
            or self.query_kind
            not in {ProviderQueryKind.WORK, ProviderQueryKind.DISCOVERY}
        ):
            raise ReportValueError("refused work answer provenance is invalid")
        if not self.lanes:
            if truncated or self.status is not ProviderStatus.NO_MATCH:
                raise ReportValueError("refused work answer provenance is invalid")
            return
        if (
            len(set(added)) != len(added)
            or len(added) != len(retained) + truncated
            or not set(identities).issubset(added)
        ):
            raise ReportValueError("refused work answers do not match their lanes")

    def _validate_refused_products(self) -> None:
        """Bind each refused product to the ASIN-only stub it was cut to (#1307)."""
        if (
            type(self.refused_products) is not tuple
            or len(self.refused_products) > MAX_CANDIDATES
            or any(
                type(value) is not ProviderCandidate for value in self.refused_products
            )
        ):
            raise ReportValueError("refused products are invalid")
        identities = tuple(value.identity for value in self.refused_products)
        if identities != tuple(sorted(set(identities))):
            raise ReportValueError("refused products are not canonical")
        if not self.refused_products:
            return
        stubs = {value.identity: value for value in self.candidates}
        if self.authority not in AUDIOBOOK_PROVIDER_AUTHORITIES or not (
            self.query_kind is ProviderQueryKind.ASIN
            or any(lane.kind is ProviderQueryKind.ASIN for lane in self.lanes)
        ):
            raise ReportValueError("refused product provenance is invalid")
        for product in self.refused_products:
            stub = stubs.get(product.identity)
            if (
                stub is None
                # Only finalization's own publication-date text (#1307).
                or any(
                    value.kind is not ProviderEvidenceKind.PUBLICATION_DATE_TEXT
                    for value in product.evidence
                )
                or product.identity_bindings
                or product.runtime_short_of_local
                or stub.evidence
                or stub.work_identity != product.work_identity
                or not stub.claims
                or any(claim.kind is not ClaimKind.ASIN for claim in stub.claims)
                or tuple(claim.reference for claim in stub.claims)
                != tuple(
                    claim.reference
                    for claim in product.claims
                    if claim.kind is ClaimKind.ASIN
                )
                or len(product.claims) == len(stub.claims)
            ):
                raise ReportValueError("refused product does not match its stub")

    def _validate_audio_editions(self) -> None:
        """Bind each audio edition to an admitted Hardcover work (#962)."""
        if (
            type(self.audio_editions) is not tuple
            or len(self.audio_editions) > MAX_AUDIO_EDITIONS
            or any(
                type(value) is not ProviderCandidate for value in self.audio_editions
            )
        ):
            raise ReportValueError("audio editions are invalid")
        identities = tuple(value.identity for value in self.audio_editions)
        if identities != tuple(sorted(set(identities))):
            raise ReportValueError("audio editions are not canonical")
        if not self.audio_editions:
            return
        works = {
            value.work_identity
            for value in self.candidates
            if value.identity == value.work_identity
            and value.identity.startswith("hardcover-work-")
        }
        # An adapter's own answer is bound to its authority after it returns.
        if (
            self.authority not in {None, "hardcover"}
            or self.status is not ProviderStatus.CANDIDATES
        ):
            raise ReportValueError("audio edition provenance is invalid")
        for edition in self.audio_editions:
            kinds = [claim.kind for claim in edition.claims]
            if (
                not edition.identity.startswith("hardcover-edition-")
                or edition.work_identity not in works
                or edition.evidence
                or edition.identity_bindings
                or edition.runtime_short_of_local
                or any(
                    claim.state is not FieldState.VALID
                    or claim.scope is not claim_scope(claim.kind)
                    or claim.kind
                    not in {ClaimKind.ASIN, ClaimKind.DURATION, ClaimKind.CONTRIBUTOR}
                    or (claim.kind is ClaimKind.CONTRIBUTOR)
                    != (claim.role == "narrator")
                    for claim in edition.claims
                )
                or kinds.count(ClaimKind.DURATION) != 1
                or kinds.count(ClaimKind.ASIN) > 1
                or ClaimKind.CONTRIBUTOR not in kinds
            ):
                raise ReportValueError("audio edition is invalid")

    def to_data(self) -> dict[str, object]:
        return {
            "candidates": [value.to_data() for value in self.candidates],
            "audio_editions": [value.to_data() for value in self.audio_editions],
            "recording_lookup_candidates": [
                value.to_data() for value in self.recording_lookup_candidates
            ],
            "refused_products": [value.to_data() for value in self.refused_products],
            "identity_refused_candidates": [
                value.to_data() for value in self.identity_refused_candidates
            ],
            "identity_refused_truncated": self.identity_refused_truncated,
            "input_references": list(self.input_references),
            "provider": self.provider,
            "query_kind": self.query_kind.value,
            "status": self.status.value,
            "authority": self.authority,
            "accessed_at": self.accessed_at,
            "convergence": [value.to_data() for value in self.convergence],
            "diagnostics": [value.to_data() for value in self.diagnostics],
            "request_accounting": self.request_accounting.to_data(),
            "lanes": [value.to_data() for value in self.lanes],
            "edition_enrichment_overflow": (
                None
                if self.edition_enrichment_overflow is None
                else self.edition_enrichment_overflow.to_data()
            ),
            "dispatch_lineage": (
                None
                if self.dispatch_lineage is None
                else self.dispatch_lineage.to_data()
            ),
            "transformation_lineage": (
                None
                if self.transformation_lineage is None
                else self.transformation_lineage.to_data()
            ),
        }


def echoed_target_values(
    audio: AudioFacts | None,
    fields: tuple[TargetField, ...],
    field: AudioInspectionField,
) -> tuple[str, ...]:
    """The target's values for a field an `.opf` or `.nfo` echoed (#1481).

    Echo withholding withholds belief, never a refusal. A reader that can
    only refuse -- the recording-conflict language check, the narrator guard
    on a qualified replacement -- reads these beside the local claims, so an
    echoed value refuses exactly as the sidecar's own claim did before it
    was withheld. An echo equals the target's value by definition, and these
    are never belief: no reader that counts support reads them.
    """
    if audio is None or not any(field in entry.echoed for entry in audio.sidecars):
        return ()
    destination = {
        AudioInspectionField.LANGUAGE: TargetDestination.LANGUAGE,
        AudioInspectionField.CONTRIBUTOR: TargetDestination.NARRATORS,
    }.get(field)
    value = next(
        (
            item.value
            for item in fields
            if item.destination is destination and item.state is TargetFieldState.VALUE
        ),
        None,
    )
    if type(value) is str:
        return (value,) if value else ()
    if type(value) is not tuple:
        return ()
    # Only the narrators a document repeated were withheld, so only those
    # stand in for it; the manifest records their positions (#1481).
    positions = sorted(
        {position for entry in audio.sidecars for position in entry.echoed_narrators}
    )
    return tuple(
        item
        for item in (value[position] for position in positions if position < len(value))
        if type(item) is str and item
    )


def _states_dramatisation(candidate: ProviderCandidate) -> bool:
    """Whether a product's publisher, title or subtitle says so (#2787).

    A subtitle can be such a label and nothing else.
    """
    stated = [
        (claim.kind, claim.value)
        for claim in candidate.claims
        if claim.state is FieldState.VALID and claim.value is not None
    ]
    return any(
        (kind is ClaimKind.PUBLISHER and producer_dramatises(value))
        or (
            kind in {ClaimKind.TITLE, ClaimKind.SUBTITLE}
            and title_states_dramatisation(value)
        )
        or (kind is ClaimKind.SUBTITLE and edition_kind(value) == DRAMATIZED)
        for kind, value in stated
    )


def dramatised_cut_evidence(
    candidate: ProviderCandidate,
) -> tuple[ProviderEvidence, ...]:
    """A product's evidence, whichever of its claims the report keeps.

    The publisher or subtitle may be all that says a product listed as
    unabridged is a dramatisation, and a copy no running time confirms loses
    both. So every copy's cut is kept as Audible's is, compared with a title's
    own label and never with a dramatised recording (#2787). Two copies of one
    record stay alike, so the lanes that found them still join.
    """
    stated = [
        value
        for value in candidate.evidence
        if value.kind is ProviderEvidenceKind.RECORDING_CUT
        or value.kind is ProviderEvidenceKind.EDITION_STATEMENT
        and _stated_format(value.value) in RECORDING_CUTS
    ]
    # One recording states one cut; a source that states more keeps them all.
    if (
        len(stated) != 1
        or stated[0].kind is ProviderEvidenceKind.RECORDING_CUT
        or not _states_dramatisation(candidate)
    ):
        return candidate.evidence
    cut = replace(
        stated[0],
        kind=ProviderEvidenceKind.RECORDING_CUT,
        value=_stated_format(stated[0].value),
    )
    return tuple(
        sorted(
            (cut if value is stated[0] else value for value in candidate.evidence),
            key=_provider_evidence_order,
        )
    )


def _stated_format(statement: str) -> str:
    """An edition statement as compared: folded, and in English (#2784).

    An invisible spelling mark never hides an edition word (ADR-0018).
    """
    folded = without_spelling_marks(statement).strip().casefold()
    return edition_kind(folded) or folded


def recording_variant_conflict(
    candidate: ProviderCandidate,
    local_claims: tuple[LocalClaim, ...],
    local_title: str,
    library_languages: tuple[str, ...] = (),
    echoed_languages: tuple[str, ...] = (),
) -> str | None:
    """Compare explicit recording facts without filling unknown variant facts.

    A recording that states no language of its own is held to the languages
    its library declares (#1315): a product stating a language outside every
    one of them is refused, with its own reason so a reader can tell it from
    a claim conflict. One declared language is therefore exactly a language
    claim, and several accept any of them without choosing one.

    `echoed_languages` is the target's language when an `.opf` or `.nfo`
    stated it and the claim was withheld as an echo (#1481). It refuses as
    the withheld claim did; see `echoed_target_values`.
    """
    from mechanical_librarian.domain.field_outcomes import (
        language_identity,
        language_outcomes_compatible,
    )

    def known(value: str | None) -> bool:
        return (
            value is not None
            and (identity := language_identity(value)) is not None
            and identity.base != "und"
        )

    languages = [
        claim.value
        for claim in candidate.claims
        if claim.kind is ClaimKind.LANGUAGE
        and claim.state is FieldState.VALID
        and known(claim.value)
    ]
    local_languages = [
        claim.canonical
        for claim in local_claims
        if claim.kind is ClaimKind.LANGUAGE
        and claim.state is FieldState.VALID
        and known(claim.canonical)
    ] + [value for value in echoed_languages if known(value)]
    if any(
        not language_outcomes_compatible(left, right)
        for left in local_languages
        for right in languages
        if left is not None and right is not None
    ):
        return "recording_language_conflict"
    if (
        not local_languages
        and library_languages
        and any(
            right is not None
            and not any(
                language_outcomes_compatible(left, right) for left in library_languages
            )
            for right in languages
        )
    ):
        return "recording_language_outside_library"
    formats = [
        _stated_format(e.value)
        for e in candidate.evidence
        if e.kind is ProviderEvidenceKind.EDITION_STATEMENT
    ]
    known_formats = {
        value for value in formats if value in {"abridged", "unabridged", "full cast"}
    }
    stated = re.search(
        r"\((abridged|unabridged|full cast)\)$",
        without_spelling_marks(local_title).rstrip(),
        re.I,
    )
    local_variant = (
        closing_edition_cut(local_title)
        if stated is None
        else stated.group(1).casefold()
    )
    listed_cuts = {
        e.value
        for e in candidate.evidence
        if e.kind is ProviderEvidenceKind.RECORDING_CUT
    }
    if (
        len(known_formats) > 1
        or (
            local_variant in {"abridged", "unabridged", "full cast"}
            and known_formats
            and local_variant not in known_formats
        )
        or (
            local_variant in RECORDING_CUTS
            and listed_cuts
            and local_variant not in listed_cuts
        )
    ):
        return "recording_variant_conflict"
    # A dramatisation and a reading are different recordings (#1880): a
    # local claim of either refuses a product stating the other. Stores list
    # dramatisations as unabridged, so that alone does not state a reading
    # where the product says it is a dramatisation (#2787).
    performances = {
        claim.canonical
        for claim in local_claims
        if claim.kind is ClaimKind.PERFORMANCE_TYPE and claim.state is FieldState.VALID
    }
    statements = {unicodedata.normalize("NFC", value) for value in formats}
    if (
        "dramatized" in performances
        and statements & {"unabridged", "abridged"}
        and not _states_dramatisation(candidate)
        or (
            performances & {"unabridged", "abridged"}
            or local_variant in {"unabridged", "abridged"}
        )
        and statements & _DRAMATISED_EDITION_STATEMENTS
    ):
        return "recording_dramatization_conflict"
    return None


def _unmarked_title(value: str) -> str:
    return normalize_title(without_spelling_marks(value))


def _matched_audiobook_variant(
    candidate: ProviderCandidate,
    local_title: str,
    local_authors: tuple[str, ...],
    title: str,
    authors: tuple[str, ...],
    *,
    as_listed: bool = False,
) -> bool:
    return (
        _unmarked_title(local_title) == _unmarked_title(title)
        and (
            re.search(r"\(abridged\)$", _unmarked_title(local_title), re.I) is not None
            or closing_edition_cut(local_title) == "abridged"
        )
        and len(local_authors) == len(authors)
        and sorted(creator_comparison_key(value) for value in local_authors)
        == sorted(creator_comparison_key(value) for value in authors)
        and not any(
            claim.kind is ClaimKind.CONTRIBUTOR
            and claim.role in {"abridger", "adapter", "translator"}
            # Read as listed, a listed translator is one more author (#1878).
            and not (as_listed and claim.listed_credit is not None)
            for claim in candidate.claims
        )
        and not any(
            e.kind is ProviderEvidenceKind.EDITION_WORK_RELATION_CONTRADICTION
            for e in candidate.evidence
        )
        and recording_variant_conflict(candidate, (), local_title) is None
    )


def provider_candidate_work_identity_admission(
    candidate: ProviderCandidate,
    local_title: str,
    local_authors: tuple[str, ...],
    dispatch_lineage: WorkDispatchLineage | None,
    *,
    audiobook: bool = False,
    runtime_tight: bool = False,
    leading_number: bool = False,
    translation_lifted: bool = False,
) -> WorkIdentityAdmission:
    """Apply the closed WORK qualification floor to one retained candidate.

    `runtime_tight` is set only on an audiobook plan's asserted lane, so
    `local_title` is then the asserted title: a band-first title production
    never admits a product that explicitly contradicts it (#1260).

    `translation_lifted` is set only where `listed_translation_admissible`
    admitted the product (#1878): its listed translator does not veto.

    On an audiobook, a product listing a translator among its authors is
    first read as an earlier build read it, the translator one more author
    and the local authors as stored (`listed_reading_admission`): what that
    admits is admitted. Otherwise a local translator credit is left out
    only where the product lists that translator (#1878).
    """
    if audiobook and _listed_translators(candidate):
        admission = listed_reading_admission(
            candidate,
            local_title,
            local_authors,
            dispatch_lineage,
            runtime_tight=runtime_tight,
            leading_number=leading_number,
        )
        if admission.admitted:
            return admission
        local_authors = listed_translation_local_authors(candidate, local_authors)
    return _work_identity_reading(
        candidate,
        local_title,
        local_authors,
        dispatch_lineage,
        audiobook=audiobook,
        runtime_tight=runtime_tight,
        leading_number=leading_number,
        lifted=audiobook and translation_lifted,
    )


def listed_reading_admission(
    candidate: ProviderCandidate,
    local_title: str,
    local_authors: tuple[str, ...],
    dispatch_lineage: WorkDispatchLineage | None,
    *,
    runtime_tight: bool = False,
    leading_number: bool = False,
) -> WorkIdentityAdmission:
    """An audiobook product's admission as an earlier build read it (#1878).

    Its listed translators are authors as listed (`listed_credit_authors`)
    and veto nothing, and the local authors are compared as stored: exactly
    the comparison made before the translator was read, Latin and initials
    folds included. Refused for a product that lists no translator.
    """
    if not _listed_translators(candidate) or not local_authors:
        return WorkIdentityAdmission(False)
    return _work_identity_reading(
        candidate,
        local_title,
        local_authors,
        dispatch_lineage,
        audiobook=True,
        runtime_tight=runtime_tight,
        leading_number=leading_number,
        as_listed=True,
    )


def _unabridged_listing_admission(
    local_title: str,
    local_authors: tuple[str, ...],
    listed_title: str,
    listed_authors: tuple[str, ...],
    work_identity: str,
    variant_excluded: bool,
    dispatch_lineage: WorkDispatchLineage | None,
) -> WorkIdentityAdmission:
    """An audiobook's iTunes listing read without its closing " (Unabridged)".

    The rest of the title and the complete authors must match exactly, on a
    dispatch the local title's own ladder can emit, as every replay requires.
    The listing's title claim keeps what the store sent, and the lineage
    records the ending as ignored (ADR-0061 clause 9, #2640).
    """
    bare = without_unabridged_suffix(listed_title)
    if bare is None:
        return WorkIdentityAdmission(False)
    exact = replay_provider_work_identity_admission(
        local_title=local_title,
        local_authors=local_authors,
        provider_title=bare,
        provider_authors=listed_authors,
        provider_work_identity=work_identity,
        dispatch_lineage=dispatch_lineage,
        variant_excluded=variant_excluded,
        audiobook=True,
    )
    if not exact.admitted or exact.transformation is not None:
        return WorkIdentityAdmission(False)
    return WorkIdentityAdmission(
        True, WorkTitleTransformationLineage((PROVIDER_UNABRIDGED_APPLICATION,))
    )


def _work_identity_reading(
    candidate: ProviderCandidate,
    local_title: str,
    local_authors: tuple[str, ...],
    dispatch_lineage: WorkDispatchLineage | None,
    *,
    audiobook: bool,
    runtime_tight: bool,
    leading_number: bool,
    lifted: bool = False,
    as_listed: bool = False,
) -> WorkIdentityAdmission:
    """One reading of `provider_candidate_work_identity_admission` (#1878)."""
    claims = (
        _linked_edition_work_identity_claims(
            candidate, local_title, lifted=lifted, as_listed=as_listed
        )
        if audiobook
        else None
    ) or _provider_candidate_work_identity_claims(
        candidate, lifted=lifted, as_listed=as_listed
    )
    if claims is None:
        return WorkIdentityAdmission(False)
    title, authors, work_identity, variant_excluded = claims
    if audiobook and _matched_audiobook_variant(
        candidate, local_title, local_authors, title, authors, as_listed=as_listed
    ):
        return WorkIdentityAdmission(True)
    ordered = tuple(sorted(candidate.claims, key=lambda claim: claim.raw_order))
    # Each stated series name with the position claim that directly follows
    # it, `None` where that position is not a valid value.
    memberships = tuple(
        (
            name.value,
            sequence.value if sequence.state is FieldState.VALID else None,
        )
        for name, sequence in zip(ordered, ordered[1:], strict=False)
        if name.kind is ClaimKind.SERIES
        and sequence.kind is ClaimKind.SERIES_SEQUENCE
        and name.scope is ClaimScope.WORK
        and sequence.scope is ClaimScope.WORK
        and name.state is FieldState.VALID
        and name.value is not None
        and sequence.raw_order == name.raw_order + 1
    )
    admission = replay_provider_work_identity_admission(
        local_title=local_title,
        local_authors=local_authors,
        provider_title=title,
        provider_authors=authors,
        provider_work_identity=work_identity,
        dispatch_lineage=dispatch_lineage,
        variant_excluded=variant_excluded,
        provider_series=tuple(
            (name, sequence)
            for name, sequence in memberships
            if sequence is not None
            and sum(claim.kind is ClaimKind.SERIES for claim in ordered) == 1
            and not any(
                claim.kind is ClaimKind.SUBTITLE
                and claim.state is not FieldState.ABSENT
                and not (
                    claim.state is FieldState.VALID
                    and claim.value == f"{name}, Book {sequence}"
                )
                for claim in ordered
            )
        ),
        provider_series_memberships=memberships,
        # Each stated series name no position claim directly follows.
        provider_series_names=tuple(
            claim.value
            for index, claim in enumerate(ordered)
            if claim.kind is ClaimKind.SERIES
            and claim.scope is ClaimScope.WORK
            and claim.state is FieldState.VALID
            and claim.value is not None
            and not (
                index + 1 < len(ordered)
                and ordered[index + 1].kind is ClaimKind.SERIES_SEQUENCE
                and ordered[index + 1].scope is ClaimScope.WORK
                and ordered[index + 1].raw_order == claim.raw_order + 1
            )
        ),
        audiobook=audiobook,
        runtime_tight=runtime_tight,
        leading_number=leading_number,
    )
    if not admission.admitted and audiobook and _store_listings((candidate,)):
        return _unabridged_listing_admission(
            local_title,
            local_authors,
            title,
            authors,
            work_identity,
            variant_excluded,
            dispatch_lineage,
        )
    if (
        admission.transformation is not None
        and admission.transformation.production in BAND_TITLE_PRODUCTIONS
        and provider_candidate_work_identity_contradiction(
            candidate, local_title, local_authors, lifted=lifted, as_listed=as_listed
        )
        is WorkIdentityContradiction.EXPLICIT
    ):
        return WorkIdentityAdmission(False)
    return admission


def provider_candidate_exact_work_identity_admission(
    candidate: ProviderCandidate,
    local_title: str,
    local_authors: tuple[str, ...],
    *,
    audiobook: bool = False,
) -> WorkIdentityAdmission:
    """Admit one candidate against the exact target work without dispatch replay.

    On an audiobook, a product listing a translator among its authors is read
    as an earlier build read it, the translator one more author
    (`listed_exact_reading_admission`), and never with the lift (#1878).
    """
    if audiobook and _listed_translators(candidate):
        return listed_exact_reading_admission(candidate, local_title, local_authors)
    return _exact_work_identity_reading(
        candidate, local_title, local_authors, audiobook=audiobook
    )


def listed_exact_reading_admission(
    candidate: ProviderCandidate, local_title: str, local_authors: tuple[str, ...]
) -> WorkIdentityAdmission:
    """`listed_reading_admission` without dispatch replay (#1878)."""
    if not _listed_translators(candidate) or not local_authors:
        return WorkIdentityAdmission(False)
    return _exact_work_identity_reading(
        candidate, local_title, local_authors, audiobook=True, as_listed=True
    )


def _exact_work_identity_reading(
    candidate: ProviderCandidate,
    local_title: str,
    local_authors: tuple[str, ...],
    *,
    audiobook: bool,
    as_listed: bool = False,
) -> WorkIdentityAdmission:
    """One reading of `provider_candidate_exact_work_identity_admission`."""
    claims = _provider_candidate_work_identity_claims(candidate, as_listed=as_listed)
    if claims is None:
        return WorkIdentityAdmission(False)
    title, authors, work_identity, variant_excluded = claims
    if audiobook and _matched_audiobook_variant(
        candidate, local_title, local_authors, title, authors, as_listed=as_listed
    ):
        return WorkIdentityAdmission(True)
    return admit_provider_work_identity(
        local_title=local_title,
        local_authors=local_authors,
        provider_title=title,
        provider_authors=authors,
        provider_work_identity=work_identity,
        variant_excluded=variant_excluded,
        audiobook=audiobook,
    )


def target_work_identity_context(
    target: TargetFacts,
) -> tuple[str, tuple[str, ...]] | None:
    """Return the exact normalized target title and complete creator set."""
    if type(target) is not TargetFacts:
        return None
    fields = {field.destination: field for field in target.fields}
    title = fields[TargetDestination.TITLE]
    authors = fields[TargetDestination.AUTHORS]
    if (
        title.state is not TargetFieldState.VALUE
        or type(title.value) is not str
        or authors.state is not TargetFieldState.VALUE
        or type(authors.value) is not tuple
        or not authors.value
        or not all(type(value) is str for value in authors.value)
    ):
        return None
    normalized_title = normalize_title(title.value)
    normalized_authors = tuple(
        normalize_title(comparison_author(value))
        for value in cast("tuple[str, ...]", authors.value)
    )
    if (
        not normalized_title
        or any(not value for value in normalized_authors)
        or len({title_key(value) for value in normalized_authors})
        != len(normalized_authors)
    ):
        return None
    return normalized_title, normalized_authors


def target_performance_claims(
    fields: tuple[TargetField, ...],
) -> tuple[LocalClaim, ...]:
    """The dramatisation an audiobook's record states, as its own claims.

    An author ending in a producer suffix, or a genre that folds exactly to
    a drama genre, is one `dramatized` claim per distinct value, authors
    first. The value stays as the record stores it.
    """
    values = {field.destination: field for field in fields}
    observed: list[str] = []
    for destination in (TargetDestination.AUTHORS, TargetDestination.GENRES):
        field = values.get(destination)
        if (
            field is None
            or field.state is not TargetFieldState.VALUE
            or type(field.value) is not tuple
        ):
            continue
        for value in field.value:
            if type(value) is not str or value in observed:
                continue
            if (
                split_credit_suffix(value, PRODUCER_CREDIT_SUFFIXES)
                if destination is TargetDestination.AUTHORS
                else " ".join(
                    unicodedata.normalize("NFC", without_spelling_marks(value)).split()
                ).casefold()
                in DRAMA_GENRES
            ):
                observed.append(value)
    return tuple(
        LocalClaim.create(
            kind=ClaimKind.PERFORMANCE_TYPE,
            observed=value,
            canonical=AudioPerformanceType.DRAMATIZED.value,
            excerpt=value,
            applicability="not_applicable",
            basis="target_metadata",
            checksum="not_applicable",
            applicability_basis="not_applicable",
            scope=ClaimScope.EDITION,
            occurrence=0,
        )
        for value in observed
    )


@dataclass(frozen=True, slots=True)
class WorkLanePayload:
    """One WORK lane's identity payload, the only binding a lane's title has.

    The asserted lane carries no `title_basis`, so its payload is the one
    every earlier report keyed it on. An alternative lane names the surface
    its title was read from, which keeps it a different lane from an asserted
    lane over the same text.
    """

    title: str
    authors: tuple[str, ...]
    input_references: tuple[str, ...]
    title_basis: str | None = None
    author_basis: str | None = None
    # The asserted lane asked with an owner link's anchor (#1477): the linked
    # record's title and creators in place of the target's. It is the
    # asserted lane in every other respect.
    anchor: bool = False

    @property
    def identity(self) -> str:
        payload: dict[str, object] = {
            "authors": list(self.authors),
            "input_references": list(self.input_references),
            "kind": ProviderQueryKind.WORK.value,
            "title": self.title,
        }
        if self.anchor:
            payload["anchor"] = OWNER_LINK_CLAIM_BASIS
        if self.title_basis is not None:
            payload["title_basis"] = self.title_basis
        if self.author_basis is not None:
            payload["author_basis"] = self.author_basis
        return discovery_lane_identity(payload)


def surviving_discovery_titles(
    titles: tuple[AudioDiscoveryTitle, ...], fields: tuple[TargetField, ...]
) -> tuple[AudioDiscoveryTitle, ...]:
    """Drop every discovery title that would only repeat a query already made.

    A title equal to the asserted title, to an asserted author, to a series
    name the target records, or to an earlier entry adds nothing a second
    lane could ask, so it is not kept.
    """
    values = {field.destination: field for field in fields}
    excluded: list[str] = []
    for destination in (TargetDestination.TITLE, TargetDestination.AUTHORS):
        field = values.get(destination)
        if field is not None and type(field.value) is str:
            excluded.append(field.value)
        elif field is not None and type(field.value) is tuple:
            excluded.extend(value for value in field.value if type(value) is str)
    excluded.extend(_target_series_names(fields))
    kept: list[AudioDiscoveryTitle] = []
    for value in titles:
        if not any(
            _closed_title_equal(value.title, other)
            for other in (*excluded, *(entry.title for entry in kept))
        ):
            kept.append(value)
    return tuple(kept)


def _target_series_names(fields: tuple[TargetField, ...]) -> tuple[str, ...]:
    return tuple(
        series.name
        for field in fields
        if field.destination is TargetDestination.SERIES and type(field.value) is tuple
        for series in field.value
        if type(series) is TargetSeries
    )


def work_discovery_lane_payloads(
    fields: tuple[TargetField, ...],
    local_claims: tuple[LocalClaim, ...],
    discovery_titles: tuple[AudioDiscoveryTitle, ...] | None = None,
    companion: CompanionEbook | None = None,
    *,
    anchored: bool = False,
    anchor: tuple[str, tuple[str, ...]] | None = None,
) -> tuple[WorkLanePayload, ...]:
    """Return the WORK lanes one plan dispatches and one report replays.

    An item whose owner link anchors (#1477, ADR-0104) asks one WORK lane,
    with the linked record's title and creators in place of every asserted,
    alternative and fallback lane, and none while that record is unread.

    The asserted lane is the target's own title and complete author set, read
    from the target-title claim. `discovery_titles` is `None` for an ebook,
    which has no alternative. On an audiobook the first surviving discovery
    title adds one alternative lane over the same authors and references, and
    when the asserted title's first rung is a series name the target records
    (series collapse) the alternative replaces the asserted lane rather than
    joining it.
    """
    if anchored:
        anchor_references = tuple(
            sorted(
                claim.reference
                for claim in local_claims
                if claim.kind is ClaimKind.TITLE and claim.basis == "target_metadata"
            )
        )
        if anchor is None or not anchor_references:
            return ()
        return (WorkLanePayload(anchor[0], anchor[1], anchor_references, anchor=True),)
    values = {field.destination: field for field in fields}
    title = values[TargetDestination.TITLE]
    authors = values[TargetDestination.AUTHORS]
    complete_work = (
        title.state is TargetFieldState.VALUE
        and type(title.value) is str
        and authors.state is TargetFieldState.VALUE
        and type(authors.value) is tuple
        and bool(authors.value)
        and all(type(value) is str for value in authors.value)
        and len(
            {
                title_key(comparison_author(cast("str", value)))
                for value in authors.value
            }
        )
        == len(authors.value)
    )
    if not complete_work:
        # The one seam for the search fallbacks: an audiobook whose target
        # names no complete work asks with its companion EPUB's (#1468), and
        # an ebook whose target names no author with its EPUB's creators
        # (#1380).
        fallback = (
            epub_creators_payload(fields, local_claims)
            if discovery_titles is None
            else companion_work_payload(companion)
        )
        # A Kindle file's header lane (#751) asks beside whatever the target
        # could ask, here alone when it could ask nothing.
        header = (
            kindle_header_payload(local_claims, fallback)
            if discovery_titles is None
            else None
        )
        return tuple(value for value in (fallback, header) if value is not None)
    # ``complete_work`` is exactly the conjunction that proved the title is a
    # ``str`` and the authors are a non-empty tuple of ``str``.
    normalized_title = normalize_title(cast("str", title.value))
    normalized_authors = tuple(
        normalize_title(comparison_author(value))
        for value in cast("tuple[str, ...]", authors.value)
    )
    references = tuple(
        sorted(
            claim.reference
            for claim in local_claims
            if claim.kind is ClaimKind.TITLE and claim.basis == "target_metadata"
        )
    )
    asserted = (
        WorkLanePayload(normalized_title, normalized_authors, references)
        if references
        else None
    )
    if discovery_titles is None:
        # An ebook asks its asserted lane and, from a Kindle file, its
        # header's title and authors where they differ (#751).
        header = kindle_header_payload(local_claims, asserted)
        return tuple(value for value in (asserted, header) if value is not None)
    if asserted is None:
        return ()
    # The companion EPUB's title is asked first among the alternatives
    # (#1468); it survives, or not, exactly as the audio surfaces do.
    companion_title = (
        None if discovery_titles is None else companion_discovery_title(companion)
    )
    surviving = (
        ()
        if discovery_titles is None
        else surviving_discovery_titles(
            (
                discovery_titles
                if companion_title is None
                else (companion_title, *discovery_titles)
            ),
            fields,
        )
    )
    if not surviving:
        return (asserted,)
    # A companion title names the claim it was read from, which is what keeps
    # its lane a different lane from an audio surface over the same text.
    alternative_references = (
        tuple(sorted((*references, cast("str", companion_title_reference(companion)))))
        if surviving[0].basis == COMPANION_TITLE_BASIS
        else references
    )
    alternative = WorkLanePayload(
        surviving[0].title,
        normalized_authors,
        alternative_references,
        surviving[0].basis,
    )
    first = work_query_ladder(normalized_title, normalized_authors, audiobook=True)[:1]
    # A title with no query rung (a bare position such as "Part II") cannot
    # be asked at all, so it collapses exactly as a series-equal one does.
    collapsed = not first or any(
        query.rung is WorkDispatchRung.NORMALIZED
        and _closed_title_equal(query.title, name)
        for query in first
        for name in _target_series_names(fields)
    )
    return (alternative,) if collapsed else (asserted, alternative)


# The one authority an audiobook's companion ISBN lane is asked of (#1468).
# An ISBN names the ebook edition, never the recording, so the lane is only
# useful where the book it names lists audio editions to compare with the
# file: Hardcover. ADR-0061 dispatches no other book provider an audiobook
# could ask, apart from Open Library, whose answer would only repeat its work
# lane.
COMPANION_ISBN_AUTHORITIES = frozenset({"hardcover"})


@dataclass(frozen=True, slots=True)
class CompanionIsbnLanePayload:
    """The one ISBN lane an audiobook's companion EPUB contributes (#1468).

    It is planned from the companion's ISBN claims, never from the report's
    local claims, so the ebook's identifier finds the book without ever
    standing as the recording's own.
    """

    matched_family: str
    canonical_isbns: tuple[str, ...]
    input_references: tuple[str, ...]

    @property
    def identity(self) -> str:
        return discovery_lane_identity(
            {
                "canonical_isbns": list(self.canonical_isbns),
                "input_references": list(self.input_references),
                "kind": ProviderQueryKind.ISBN.value,
                "matched_family": self.matched_family,
            }
        )


def companion_isbn_lane(
    companion: CompanionEbook | None,
) -> CompanionIsbnLanePayload | None:
    """Return the companion's ISBN lane, or `None` when it names no one family.

    Several families are several books (a box set, a reprint's own number), and
    the lane asks for exactly one book, so they plan nothing.
    """
    if companion is None:
        return None
    families: dict[str, list[LocalClaim]] = {}
    for claim in companion.claims:
        if (
            claim.kind is ClaimKind.ISBN
            and claim.state is FieldState.VALID
            and claim.canonical is not None
            and (family := isbn_family(claim.canonical)) is not None
        ):
            families.setdefault(family, []).append(claim)
    if len(families) != 1:
        return None
    ((family, claims),) = families.items()
    return CompanionIsbnLanePayload(
        family,
        tuple(sorted({cast("str", claim.canonical) for claim in claims})),
        tuple(sorted(claim.reference for claim in claims)),
    )


def companion_stated_isbn(companion: CompanionEbook | None) -> str | None:
    """The ISBN the companion EPUB states for the book its lane asks (#1723).

    It is shown as the EPUB states it, without hyphens or spaces and keeping
    a final X: its ISBN-13 when it states one, otherwise its ISBN-10, the
    first in claim order within the lane's family. The lane's family is
    always the ISBN-13 form, which the EPUB may never state.
    """
    lane = companion_isbn_lane(companion)
    if lane is None or companion is None:
        return None
    stated = tuple(
        _comparison_value(ClaimKind.ISBN, cast("str", claim.canonical))
        for claim in companion.claims
        if claim.reference in lane.input_references
    )
    return next(
        (value for value in stated if len(value) == 13),
        next((value for value in stated if len(value) == 10), None),
    )


# One audiobook plan asks at most this many provider queries; a plan that
# would ask more carries no lane at all.
MAX_PROVIDER_DISCOVERY_QUERIES = 9
# An audiobook carries far fewer identifier surfaces than an EPUB does, and
# each distinct ASIN costs one product lookup per marketplace tried, so the
# ASIN fan-out is bounded tighter than the ISBN one.
MAX_ASIN_DISCOVERY_LANES = 4


def local_identifier_asins(local_claims: tuple[LocalClaim, ...]) -> frozenset[str]:
    """Return the canonical ASINs the item's own surfaces carry.

    A target assertion is deliberately not one of them, and neither is an
    admission carried from an earlier preparation (#1316). The tag, the
    sidecar, and the path were read off the recording; the other two were
    stated about it, and ADR-0061 keeps those apart everywhere identity is at
    stake.
    """
    return frozenset(
        value
        for claim in local_claims
        if claim.kind is ClaimKind.ASIN
        and claim.basis not in ASSERTED_ASIN_BASES
        and (value := canonical_asin(claim.canonical)) is not None
    )


def planned_companion_isbn_lane(
    fields: tuple[TargetField, ...],
    local_claims: tuple[LocalClaim, ...],
    discovery_titles: tuple[AudioDiscoveryTitle, ...],
    companion: CompanionEbook | None,
) -> CompanionIsbnLanePayload | None:
    """Return the companion ISBN lane an audiobook plan carries, or `None`.

    The one budget rule the plan applies and a report replays (#1724). The
    lane is added beside the recording's own lanes only where the query
    budget still has room after them: one lookup per local identifier ASIN,
    or else the plan's WORK ladders with the asserted lane's leading-number
    rung. A plan whose ASINs overflow carries no lane at all.
    """
    lane = companion_isbn_lane(companion)
    if lane is None:
        return None
    asins = local_identifier_asins(local_claims)
    if len(asins) > MAX_ASIN_DISCOVERY_LANES:
        return None
    base = len(asins) or sum(
        len(
            work_query_ladder(
                payload.title,
                payload.authors,
                audiobook=True,
                leading_number=payload.title_basis is None,
            )
        )
        for payload in work_discovery_lane_payloads(
            fields, local_claims, discovery_titles, companion
        )
    )
    return lane if base + 1 <= MAX_PROVIDER_DISCOVERY_QUERIES else None


def companion_isbn_claims(
    companion: CompanionEbook | None,
) -> tuple[LocalClaim, ...]:
    """The companion claims its ISBN lane asks with, for the query alone."""
    lane = companion_isbn_lane(companion)
    if lane is None or companion is None:
        return ()
    return tuple(
        claim for claim in companion.claims if claim.reference in lane.input_references
    )


def companion_isbn_books(
    candidates: tuple[ProviderCandidate, ...],
    audio_editions: tuple[ProviderCandidate, ...],
    title: str | None,
    authors: tuple[str, ...],
) -> tuple[ProviderCandidate, ...]:
    """The books a companion ISBN lane keeps (#1468).

    A companion EPUB is not always the recording's own book (a study guide, a
    companion volume), so the book its ISBN names is kept only when it is
    this work by the target's own title and authors, or when it lists an audio
    edition counted against this file: a narrator credit and a running time
    in the tight band. Either way it is kept at work shape, never as the ebook
    edition the ISBN names.
    """
    linked = {edition.work_identity for edition in audio_editions}
    return tuple(
        candidate
        for candidate in candidates
        if candidate.identity == candidate.work_identity
        and (
            candidate.identity in linked
            or (
                title is not None
                and bool(authors)
                and provider_candidate_exact_work_identity_admission(
                    candidate, title, authors, audiobook=True
                ).admitted
            )
        )
    )


def epub_creators_payload(
    fields: tuple[TargetField, ...], local_claims: tuple[LocalClaim, ...]
) -> WorkLanePayload | None:
    """The WORK lane an ebook asks when its target names no author (#1380).

    The target's title is asked with the EPUB's own creators: valid package
    creator claims with no role or an author role, never a contextual credit,
    when there are one to four of them and they are distinct. These are the
    item's own claims, so the lane is planned for every ebook provider.
    """
    values = {field.destination: field for field in fields}
    title = values[TargetDestination.TITLE]
    if (
        title.state is not TargetFieldState.VALUE
        or type(title.value) is not str
        or values[TargetDestination.AUTHORS].state is TargetFieldState.VALUE
    ):
        return None
    titles = tuple(
        claim
        for claim in local_claims
        if claim.kind is ClaimKind.TITLE and claim.basis == "target_metadata"
    )
    creators = tuple(
        claim
        for claim in local_claims
        if claim.kind is ClaimKind.CREATOR
        and claim.basis == "package_metadata"
        and claim.state is FieldState.VALID
        and claim.canonical is not None
        and (claim.role is None or claim.role.casefold() in {"aut", "author"})
    )
    normalized_title = normalize_title(title.value)
    authors = tuple(normalize_title(claim.canonical or "") for claim in creators)
    if (
        not titles
        or not normalized_title
        or not 1 <= len(authors) <= MAX_EPUB_CREATOR_AUTHORS
        or any(not value for value in authors)
        or len({title_key(value) for value in authors}) != len(authors)
    ):
        return None
    return WorkLanePayload(
        normalized_title,
        authors,
        tuple(sorted(claim.reference for claim in (*titles, *creators))),
        author_basis=EPUB_CREATORS_AUTHOR_BASIS,
    )


def kindle_header_payload(
    local_claims: tuple[LocalClaim, ...],
    asserted: WorkLanePayload | None,
) -> WorkLanePayload | None:
    """The WORK lane a Kindle file's own header title and authors ask (#751).

    The header states one title and its authors (EXTH 503 or the full name,
    and EXTH 100). The lane needs that title and one to four distinct valid
    authors, and it is planned only when it would ask something the asserted
    lane does not: a different title, or different authors.
    """
    titles = tuple(
        claim
        for claim in local_claims
        if claim.kind is ClaimKind.TITLE
        and claim.basis == KINDLE_HEADER_BASIS
        and claim.state is FieldState.VALID
        and claim.canonical is not None
    )
    creators = tuple(
        claim
        for claim in local_claims
        if claim.kind is ClaimKind.CREATOR
        and claim.basis == KINDLE_HEADER_BASIS
        and claim.state is FieldState.VALID
        and claim.canonical is not None
    )
    if len(titles) != 1:
        return None
    title = normalize_title(cast("str", titles[0].canonical))
    authors = tuple(
        normalize_title(comparison_author(cast("str", claim.canonical)))
        for claim in creators
    )
    if (
        not title
        or not 1 <= len(authors) <= MAX_EPUB_CREATOR_AUTHORS
        or any(not value for value in authors)
        or len({title_key(value) for value in authors}) != len(authors)
    ):
        return None
    if (
        asserted is not None
        and _closed_title_equal(title, asserted.title)
        and sorted(title_key(value) for value in authors)
        == sorted(title_key(value) for value in asserted.authors)
    ):
        return None
    return WorkLanePayload(
        title,
        authors,
        tuple(sorted(claim.reference for claim in (*titles, *creators))),
        author_basis=KINDLE_HEADER_AUTHOR_BASIS,
    )


def companion_work_payload(
    companion: CompanionEbook | None,
) -> WorkLanePayload | None:
    """The WORK lane a companion EPUB's own title and creators ask (#1468).

    It is discovery identity only: the claims it is read from stay in the
    companion and are never local claims, so nothing proposes them. A lane
    needs one title and a complete, distinct creator set, as the target's own
    lane does.
    """
    if companion is None:
        return None
    titles = tuple(
        claim
        for claim in companion.claims
        if claim.kind is ClaimKind.TITLE and claim.state is FieldState.VALID
    )
    # An EPUB creator with a role other than author (an illustrator, a
    # narrator) names no one the work is by.
    creators = tuple(
        claim
        for claim in companion.claims
        if claim.kind is ClaimKind.CREATOR
        and claim.state is FieldState.VALID
        and (claim.role is None or claim.role.casefold() in {"aut", "author"})
    )
    if len(titles) != 1 or titles[0].canonical is None or not creators:
        return None
    title = normalize_title(titles[0].canonical)
    authors = tuple(normalize_title(claim.canonical or "") for claim in creators)
    if (
        not title
        or any(not value for value in authors)
        or len({title_key(value) for value in authors}) != len(authors)
    ):
        return None
    return WorkLanePayload(
        title,
        authors,
        tuple(sorted(claim.reference for claim in (*titles, *creators))),
        COMPANION_WORK_BASIS,
    )


def companion_discovery_title(
    companion: CompanionEbook | None,
) -> AudioDiscoveryTitle | None:
    """The companion EPUB's own title, as a query-only discovery title (#1468).

    It is the publisher's metadata for the book, so it is asked before the
    folder leaf and the title tag. Like them it is never a claim or a value.
    """
    if companion is None:
        return None
    titles = tuple(claim for claim in companion.claims if claim.kind is ClaimKind.TITLE)
    if (
        len(titles) != 1
        or titles[0].state is not FieldState.VALID
        or titles[0].canonical is None
    ):
        return None
    title = normalize_title(titles[0].canonical)
    if not title:
        return None
    try:
        return AudioDiscoveryTitle(COMPANION_TITLE_BASIS, title)
    except ReportValueError:
        return None


def plan_alternative_discovery_title(
    fields: tuple[TargetField, ...],
    discovery_titles: tuple[AudioDiscoveryTitle, ...],
    companion: CompanionEbook | None,
) -> AudioDiscoveryTitle | None:
    """The first discovery title a plan keeps, read back from a report (#1723).

    A plan keeps the companion title first, then the audio surfaces, minus
    every title that would only repeat a query already made; a report's audio
    section states the audio surfaces alone. This is the title an
    alternative WORK lane asks and a carried lookup is admitted against.
    """
    companion_title = companion_discovery_title(companion)
    surviving = surviving_discovery_titles(
        (
            discovery_titles
            if companion_title is None
            else (companion_title, *discovery_titles)
        ),
        fields,
    )
    return surviving[0] if surviving else None


def alternative_lane_identity(
    first: AudioDiscoveryTitle | None,
    work: tuple[str, tuple[str, ...]] | None,
    companion: CompanionEbook | None,
) -> tuple[str, tuple[str, ...], str] | None:
    """The alternative work an ASIN lane may admit a product against (#1723).

    It is the one shared seam for the build and for the report's replay. With
    no complete target work, it is the companion EPUB's own title and creators
    (#1468). Otherwise it is the plan's first surviving discovery title with
    the target's authors (#1255), named by the surface it was read from. The
    title and its basis come back with the authors, so a caller can say which
    route admitted a product.
    """
    if work is None:
        fallback = companion_work_payload(companion)
        return (
            None
            if fallback is None
            else (fallback.title, fallback.authors, COMPANION_WORK_BASIS)
        )
    if first is None:
        return None
    return first.title, work[1], first.basis


def edition_marketplace_evidence(candidate: ProviderCandidate) -> bool:
    """Whether a candidate keeps edition marketplace evidence.

    Only a recording the runtime band corroborated keeps it (ADR-0061).
    """
    return any(
        value.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
        and value.scope is ClaimScope.EDITION
        for value in candidate.evidence
    )


def identifier_only_candidate(candidate: ProviderCandidate) -> bool:
    """Whether a candidate kept nothing beyond its ASIN claims: a stub."""
    return all(claim.kind is ClaimKind.ASIN for claim in candidate.claims)


def candidate_admission_basis(
    provider: ProviderObservation, candidate: ProviderCandidate
) -> str | None:
    """How one observation kept one product as the recording (#1723).

    It is derived from the product's lane candidates in that observation and
    never stored: `target` when any lane kept it on the target's own
    identity, otherwise the first alternative route in the total order any
    lane states, and `None` when no lane states one.
    """
    values = {
        member.admission_basis
        for lane in provider.lanes
        for member in lane.candidates
        if member.edition_identity == candidate.identity
        and member.admission_basis is not None
    }
    if TARGET_ADMISSION_BASIS in values:
        return TARGET_ADMISSION_BASIS
    return next(
        (value for value in ALTERNATIVE_ADMISSION_BASES if value in values), None
    )


def companion_title_reference(companion: CompanionEbook | None) -> str | None:
    """The reference of the companion title claim a discovery title came from."""
    if companion_discovery_title(companion) is None or companion is None:
        return None
    return next(
        claim.reference for claim in companion.claims if claim.kind is ClaimKind.TITLE
    )


def provider_candidate_work_identity_contradiction(
    candidate: ProviderCandidate,
    target_title: str,
    target_authors: tuple[str, ...],
    *,
    fold_initials: bool = False,
    partial_authors: bool = False,
    lifted: bool = False,
    as_listed: bool = False,
) -> WorkIdentityContradiction:
    """Classify only explicit contradiction from one complete work identity.

    `fold_initials` is ADR-0096's level path only (#1355, #1780): a pair whose
    title queries intersect and whose creator sets agree once dotted initials
    are folded is then `UNAVAILABLE`, never `NOT_CONTRADICTED`.
    `partial_authors` is the `title_and_creator` level path only (#1355): when
    one author list contains the other (`creator_list_relation` gives
    `nested`), the record is compared against its own author list, so its
    title and work identity checks still run, and the verdict is `EXPLICIT`
    or `UNAVAILABLE`, never `NOT_CONTRADICTED`. Every live caller keeps both
    defaults, so its verdicts are unchanged. `lifted` reads a product whose
    listed translator `listed_translation_admissible` set aside, and
    `as_listed` one read as its source listed it (#1878).
    """
    if type(fold_initials) is not bool or type(partial_authors) is not bool:
        raise ReportValueError("work identity contradiction input is invalid")
    # A name that cannot be read cannot be compared, and must not stop a
    # record of another book from counting as one (#2948).
    if any(
        claim.scope is ClaimScope.WORK
        and claim.kind is ClaimKind.CREATOR
        and names_no_value(claim.value)
        for claim in candidate.claims
    ):
        return WorkIdentityContradiction.EXPLICIT
    claims = _provider_candidate_work_identity_claims(
        candidate, lifted=lifted, as_listed=as_listed
    )
    if (
        claims is None
        or type(target_title) is not str
        or not target_title
        or type(target_authors) is not tuple
        or not target_authors
        or any(type(value) is not str or not value for value in target_authors)
        or len({title_key(value) for value in target_authors}) != len(target_authors)
        or work_title_has_variant_marker(target_title)
    ):
        return WorkIdentityContradiction.UNAVAILABLE
    title, authors, work_identity, variant_excluded = claims
    if variant_excluded or len({title_key(value) for value in authors}) != len(authors):
        return WorkIdentityContradiction.UNAVAILABLE
    # A nested author list is compared against itself: only the title, the
    # provider work identity and the variant checks can still contradict.
    nested = (
        partial_authors
        and creator_list_relation(target_authors, authors, fold_initials=fold_initials)
        == "nested"
    )
    compared_authors = authors if nested else target_authors
    admission = admit_provider_work_identity(
        local_title=target_title,
        local_authors=compared_authors,
        provider_title=title,
        provider_authors=authors,
        provider_work_identity=work_identity,
        allow_reordered_authors=True,
    )
    if admission.admitted:
        return (
            WorkIdentityContradiction.UNAVAILABLE
            if nested
            else WorkIdentityContradiction.NOT_CONTRADICTED
        )
    target_queries = {
        without_spelling_marks(query.title).casefold()
        for query in work_query_ladder(target_title, compared_authors)
    }
    candidate_queries = {
        without_spelling_marks(query.title).casefold()
        for query in work_query_ladder(title, authors)
    }
    return (
        WorkIdentityContradiction.UNAVAILABLE
        if target_queries & candidate_queries
        and (
            creator_sequence_methods(authors, compared_authors)
            or closed_creator_display_possibility(compared_authors, authors)
            or (
                fold_initials
                and _creators_agree_by_initials_fold(authors, compared_authors)
            )
        )
        else WorkIdentityContradiction.EXPLICIT
    )


def _creators_agree_by_initials_fold(
    left: tuple[str, ...], right: tuple[str, ...]
) -> bool:
    """Whether two creator lists name one set once dotted initials fold (#1780)."""

    def folded(values: tuple[str, ...]) -> frozenset[str]:
        keys = [creator_comparison_key(value) for value in values]
        return frozenset(initials_folded_name(key) or key for key in keys)

    left_keys, right_keys = folded(left), folded(right)
    # A fold that merges two listed creators proves nothing (the collapse
    # guard of `work_identity_levels`).
    return (
        len(left_keys) == len(left)
        and len(right_keys) == len(right)
        and left_keys == right_keys
    )


def creator_list_relation(
    target: tuple[str, ...], record: tuple[str, ...], *, fold_initials: bool
) -> Literal["same", "nested", "overlap", "disjoint"]:
    """How a record's author list relates to a target's, creator by creator (#1355).

    Each side is deduplicated by `creator_comparison_key`, first occurrence
    kept. Two creators agree when their keys are equal, when the closed
    creator comparison (without comma inversion) or a middle name or initial
    stated on one side only makes them one, or, with `fold_initials`, when
    their names agree once dotted initials fold; a fold that merges two
    creators on either side is not tried for the pair of lists (the collapse
    guard of `work_identity_levels`). A maximum one-to-one matching of
    agreeing creators decides: `same` when the lists are equally long and
    every creator is matched, `nested` when they differ in length and every
    creator of the shorter one is matched, `overlap` when at least one pair
    matches otherwise, and `disjoint` when none does.
    """
    if type(fold_initials) is not bool or any(
        type(side) is not tuple
        or not side
        or any(type(value) is not str or not value for value in side)
        for side in (target, record)
    ):
        raise ReportValueError("creator list relation input is invalid")

    def unique(side: tuple[str, ...]) -> tuple[str, ...]:
        kept: dict[str, str] = {}
        for value in side:
            kept.setdefault(creator_comparison_key(value), value)
        return tuple(kept.values())

    left, right = unique(target), unique(record)
    folded = tuple(
        tuple(
            initials_folded_name(key) or key
            for key in (creator_comparison_key(value) for value in side)
        )
        for side in (left, right)
    )
    fold = fold_initials and all(len(set(keys)) == len(keys) for keys in folded)

    def agree(left_index: int, right_index: int) -> bool:
        target_value, record_value = left[left_index], right[right_index]
        return (
            creator_comparison_key(target_value) == creator_comparison_key(record_value)
            or _comparison_method(ClaimKind.CREATOR, record_value, target_value)
            is not ComparisonMethod.NONE
            or _creator_display_pair_possible(target_value, record_value)
            or (fold and folded[0][left_index] == folded[1][right_index])
        )

    matched: dict[int, int] = {}

    def assign(left_index: int, seen: set[int]) -> bool:
        for right_index in range(len(right)):
            if right_index in seen or not agree(left_index, right_index):
                continue
            seen.add(right_index)
            previous = matched.get(right_index)
            if previous is None or assign(previous, seen):
                matched[right_index] = left_index
                return True
        return False

    pairs = sum(assign(index, set()) for index in range(len(left)))
    if pairs == len(left) == len(right):
        return "same"
    if len(left) != len(right) and pairs == min(len(left), len(right)):
        return "nested"
    return "overlap" if pairs else "disjoint"


def provider_candidate_series_identity_matches(
    candidate: ProviderCandidate,
    local_title: str,
    local_authors: tuple[str, ...],
) -> bool:
    """Compare ISBN-backed series identity, without granting WORK admission.

    The caller must independently prove the complete target-backed ISBN lane.
    Decorations are attested by this candidate only; they create no claims,
    values, dispatch lineage, or authority for another metadata destination.
    """
    claims = _provider_candidate_work_identity_claims(candidate)
    if claims is None:
        return False
    title, authors, _work_identity, variant_excluded = claims
    if (
        candidate.work_identity in {"", "unresolved"}
        or variant_excluded
        or work_title_has_variant_marker(local_title)
        or any(
            claim.state is not FieldState.VALID or not claim.value
            for claim in candidate.claims
            if claim.scope is ClaimScope.WORK and claim.kind is ClaimKind.TITLE
        )
        or not creator_sequence_methods(authors, local_authors)
    ):
        return False
    if (
        _comparison_method(ClaimKind.TITLE, title, local_title)
        is not ComparisonMethod.NONE
    ):
        return True
    edition_titles = tuple(
        claim
        for claim in candidate.claims
        if claim.scope is ClaimScope.EDITION and claim.kind is ClaimKind.TITLE
    )
    if (
        len(edition_titles) == 1
        and edition_titles[0].state is FieldState.VALID
        and edition_titles[0].value == local_title
    ):
        return True
    matches = direct_work_title_election_matches(local_title, local_authors)
    if len(matches) != 1:
        return False
    match = matches[0]
    return (
        match.family is WorkTitleTransformationFamily.PARENTHESIZED_SERIES_NAME
        and match.clean_title == title
        and not direct_work_title_election_matches(match.clean_title, local_authors)
        and any(
            claim.scope is ClaimScope.WORK
            and claim.kind is ClaimKind.SERIES
            and claim.state is FieldState.VALID
            and claim.value == match.preserved_component
            for claim in candidate.claims
        )
    )


def _linked_edition_work_identity_claims(
    candidate: ProviderCandidate,
    local_title: str,
    *,
    lifted: bool = False,
    as_listed: bool = False,
) -> tuple[str, tuple[str, ...], str, bool] | None:
    """Use a retained edition title only through its single explicit work link."""
    work = _provider_candidate_work_identity_claims(
        candidate, lifted=lifted, as_listed=as_listed
    )
    work_creators = tuple(
        c
        for c in candidate.claims
        if c.scope is ClaimScope.WORK
        and c.kind is ClaimKind.CREATOR
        and c.role == "author"
    )
    bindings = complete_creator_identity_bindings(candidate, work_creators)
    author_identities = {
        e.value
        for e in candidate.evidence
        if e.scope is ClaimScope.WORK
        and e.kind is ProviderEvidenceKind.CONTRIBUTOR_IDENTITY
        and e.role == "author"
    }
    if bindings is None or {b.identity for b in bindings} != author_identities:
        return None
    if not {
        e.value
        for e in candidate.evidence
        if e.kind is ProviderEvidenceKind.AUTHOR_IDENTITY
    }.issubset(author_identities):
        return None
    relations = tuple(
        e
        for e in candidate.evidence
        if e.kind is ProviderEvidenceKind.EDITION_WORK_RELATION
    )
    titles = tuple(
        c
        for c in candidate.claims
        if c.scope is ClaimScope.EDITION and c.kind is ClaimKind.TITLE
    )
    creators = tuple(
        c
        for c in candidate.claims
        if c.scope is ClaimScope.EDITION and c.kind is ClaimKind.CREATOR
    )
    if (
        work is None
        or work[3]
        or candidate.work_identity == "unresolved"
        or len(relations) != 1
        or relations[0].value != candidate.work_identity
        or any(
            e.kind is ProviderEvidenceKind.EDITION_WORK_RELATION_CONTRADICTION
            for e in candidate.evidence
        )
        or len(titles) != 1
        or titles[0].state is not FieldState.VALID
        or titles[0].value is None
        or title_key(titles[0].value) != title_key(local_title)
        or any(
            c.state not in {FieldState.VALID, FieldState.ABSENT, FieldState.UNSUPPORTED}
            for c in creators
        )
        or any(
            c.state is FieldState.VALID
            and (
                c.value is None
                or title_key(c.value) not in {title_key(a) for a in work[1]}
            )
            for c in creators
        )
    ):
        return None
    return titles[0].value, work[1], candidate.work_identity, False


def _provider_candidate_work_identity_claims(
    candidate: ProviderCandidate, *, lifted: bool = False, as_listed: bool = False
) -> tuple[str, tuple[str, ...], str, bool] | None:
    """Return one complete candidate work claim set, or reject it closed.

    `lifted` sets a listed translator aside in the veto alone (#1878).
    `as_listed` reads the product's authors as its source listed them
    (`listed_credit_authors`), each listed translator one more author and
    no veto, as an earlier build read them (#1878).
    """
    titles = tuple(
        claim.value
        for claim in candidate.claims
        if claim.scope is ClaimScope.WORK
        and claim.kind is ClaimKind.TITLE
        and claim.state is FieldState.VALID
        and claim.value is not None
    )
    typed = tuple(
        claim
        for claim in candidate.claims
        if claim.scope is ClaimScope.WORK
        and claim.kind is ClaimKind.CREATOR
        and claim.role == "author"
    )
    neutral = tuple(
        claim
        for claim in candidate.claims
        if claim.scope is ClaimScope.WORK
        and claim.kind is ClaimKind.CREATOR
        and claim.role is None
    )
    creators = typed if typed else neutral
    listed = listed_credit_authors(candidate) if as_listed else ()
    if listed:
        # The placeholder a listing naming no other author carries stands for
        # no author once its translator is read as one; an unreadable credit
        # stays, so the comparison still refuses it as main does.
        creators = tuple(
            claim for claim in typed if claim.state is not FieldState.ABSENT
        )
        lifted = True
    variant_excluded = provider_candidate_has_work_identity_veto(
        candidate, lifted=lifted
    )
    if (
        type(candidate) is not ProviderCandidate
        or len(titles) != 1
        or not (creators or listed)
        or bool(typed)
        and bool(neutral)
        or any(
            claim.state is not FieldState.VALID
            or claim.value is None
            or names_no_value(claim.value)
            for claim in creators
        )
        or neutral
        and complete_creator_identity_bindings(candidate, neutral) is None
    ):
        return None
    return (
        titles[0],
        listed or tuple(cast("str", claim.value) for claim in creators),
        (
            candidate.identity
            if candidate.work_identity == "unresolved"
            else candidate.work_identity
        ),
        variant_excluded,
    )


def provider_candidate_identity_title_claims(
    candidate: ProviderCandidate, *, as_listed: bool = False
) -> tuple[str, str | None, tuple[str, ...]] | None:
    """Read the title, one subtitle and authors the corroborated rule compares.

    The same complete work claim set exact admission reads, with the one valid
    work subtitle the product states beside it, or ``None`` for a product that
    states no complete set or carries a work-identity veto (#1307).
    `as_listed` reads its authors as its source listed them (#1878).
    """
    claims = _provider_candidate_work_identity_claims(candidate, as_listed=as_listed)
    if claims is None or claims[3]:
        return None
    subtitles = tuple(
        claim.value
        for claim in candidate.claims
        if claim.scope is ClaimScope.WORK
        and claim.kind is ClaimKind.SUBTITLE
        and claim.state is FieldState.VALID
        and claim.value is not None
    )
    return claims[0], subtitles[0] if len(subtitles) == 1 else None, claims[1]


def _listed_translators(candidate: ProviderCandidate) -> tuple[ProviderClaim, ...]:
    return tuple(
        claim
        for claim in candidate.claims
        if claim.scope is ClaimScope.WORK
        and claim.kind is ClaimKind.CONTRIBUTOR
        and claim.listed_credit is not None
    )


def listed_credit_authors(candidate: ProviderCandidate) -> tuple[str, ...]:
    """A product's authors as its source listed them, or `()` (#1878).

    Its author credits and every translator it listed among them, each as
    listed and in the source's order: the list an earlier build compared
    the item's authors with, when the translator was one more author. Empty
    for a product that lists no translator.
    """
    listed = _listed_translators(candidate)
    if not listed:
        return ()
    return tuple(
        claim.listed_credit if claim.listed_credit is not None else claim.value
        for claim in sorted(
            (
                *listed,
                *(
                    claim
                    for claim in candidate.claims
                    if claim.scope is ClaimScope.WORK
                    and claim.kind is ClaimKind.CREATOR
                    and claim.role == "author"
                    and claim.value is not None
                ),
            ),
            key=lambda claim: claim.raw_order,
        )
        if claim.value is not None
    )


def listed_translation_local_authors(
    candidate: ProviderCandidate, local_authors: tuple[str, ...]
) -> tuple[str, ...]:
    """The local authors one product is compared with, in stored order (#1878).

    A local credit ending in a translator suffix is left out only where the
    product lists that same translator among its authors; any other local
    credit, and every credit against a product listing no translator, is
    compared as stored.
    """
    names = tuple(
        claim.value
        for claim in _listed_translators(candidate)
        if claim.value is not None
    )
    return tuple(
        value
        for value in local_authors
        if not (
            (name := listed_translator_name(value)) is not None
            and any(closed_author_multiset_equal((name,), (other,)) for other in names)
        )
    )


def provider_candidate_has_work_identity_veto(
    candidate: ProviderCandidate, *, lifted: bool = False
) -> bool:
    """Whether a product names an abridged, adapted or translated work.

    `lifted` sets aside only a translator the source listed inside its
    authors (#1878), for the callers that admitted it under
    `listed_translation_admissible`; a structured translator, an abridger,
    an adapter and a title variant always veto.
    """
    return any(
        claim.scope is ClaimScope.WORK
        and claim.kind is ClaimKind.CONTRIBUTOR
        and claim.role in {"abridger", "adapter", "translator"}
        and not (lifted and claim.listed_credit is not None)
        for claim in candidate.claims
    ) or any(
        work_title_has_variant_marker(
            claim.value, subtitle=claim.kind is ClaimKind.SUBTITLE
        )
        for claim in candidate.claims
        if claim.kind in {ClaimKind.TITLE, ClaimKind.SUBTITLE}
        and claim.state is FieldState.VALID
        and claim.value is not None
    )


@dataclass(frozen=True, slots=True)
class ProviderWorkIdentitySetAdmission:
    admitted: bool
    candidates: tuple[ProviderCandidate, ...] = ()
    work_identity: str | None = None
    transformation: WorkTitleTransformationLineage | None = None


def provider_candidate_set_work_identity_admission(
    candidates: tuple[ProviderCandidate, ...],
    local_title: str,
    local_authors: tuple[str, ...],
    dispatch_lineage: WorkDispatchLineage | None,
    *,
    audiobook: bool = False,
    band_claims: tuple[LocalClaim, ...] | None = None,
    corroboration: RecordingCorroboration | None = None,
    leading_number: bool = False,
    library_languages: tuple[str, ...] = (),
    echoed_languages: tuple[str, ...] = (),
    narrators: tuple[str, ...] = (),
    lift: bool = True,
) -> ProviderWorkIdentitySetAdmission:
    """Admit exactly one work identity and one lineage from a candidate set.

    `band_claims` are the item's local claims on an audiobook plan's asserted
    WORK lane from an audiobook authority, and `None` everywhere else. Only a
    set refused without them is tried again with the band-corroborated
    productions, each candidate inside the tight band of the item's runtime
    and without a recording conflict, so every set admitted without them
    keeps its candidates and lineage (#1260).

    `corroboration` is passed beside `band_claims` on the Audible catalogue's
    asserted lane alone (#1307). Only a set the band productions still refuse
    reaches it, so it never changes a set admitted without it. Where two or
    more products were admitted one by one, the band-first set rule may keep
    the one tight product; where none was, the corroborated admission rule
    may admit one. Either way the admitted set is that one product, and it
    replays as one: band-first through the path that admitted it alone, the
    rule through `band_corroborated_title_relation`.

    The band reads a provider's whole-minute runtime exactly first and as a
    floor (ADR-0064 as amended) only when that admits nothing, so a set the
    exact band admitted keeps its candidates and lineage (#1307).

    `leading_number` is Audible's asserted audiobook lane, the one lane that
    dispatches the `leading_number_stripped` rung (#1307).

    `library_languages` reach only the band's recording-conflict check, so they
    never change a set admitted without the band (#1315). `echoed_languages`
    reach the same check alone (#1481).

    Each reading first reads the set as an earlier build did (#1878): a
    product that reading admits, its listed translator one more author
    (`listed_reading_admission`), is admitted that way and never vetoed.
    Only where all those readings refuse, the rule included, and `lift`
    holds, is the set read again with a listed translator set aside where
    `listed_translation_admissible` admits the product against the target's
    `narrators`: the band readings, then the rule. A set admitted before so
    keeps its candidates and lineage. Every replay reads with `lift`; the
    catalogue's walk only once its lane admitted nothing without it.
    """

    def as_listed(
        tight: Callable[[ProviderCandidate], bool],
    ) -> Callable[[ProviderCandidate], bool]:
        def read(candidate: ProviderCandidate) -> bool:
            return (
                audiobook
                and listed_reading_admission(
                    candidate,
                    local_title,
                    local_authors,
                    dispatch_lineage,
                    runtime_tight=tight(candidate),
                    leading_number=leading_number,
                ).admitted
            )

        return read

    def admit(
        tight: Callable[[ProviderCandidate], bool],
        lifted: Callable[[ProviderCandidate], bool] = lambda _candidate: False,
        *,
        respelled: bool = False,
    ) -> ProviderWorkIdentitySetAdmission:
        before = as_listed(tight)
        return _provider_candidate_set_work_identity_admission(
            candidates,
            lambda candidate: provider_candidate_work_identity_admission(
                candidate,
                local_title,
                local_authors,
                dispatch_lineage,
                audiobook=audiobook,
                runtime_tight=tight(candidate),
                leading_number=leading_number,
                translation_lifted=lifted(candidate),
            ),
            audiobook=audiobook,
            lifted=lambda candidate: before(candidate) or lifted(candidate),
            respelled=respelled,
        )

    def another_spelling() -> ProviderWorkIdentitySetAdmission:
        """The last reading of all: titles spelled another way (#2790).

        It admits none where another product would be admitted alone, so two
        that tie in an earlier reading still refuse the set.
        """
        found = admit(lambda _candidate: False, respelled=True)
        for other in candidates if found.admitted else ():
            if (
                other not in found.candidates
                and provider_candidate_set_work_identity_admission(
                    (other,),
                    local_title,
                    local_authors,
                    dispatch_lineage,
                    audiobook=audiobook,
                    band_claims=band_claims,
                    corroboration=corroboration,
                    leading_number=leading_number,
                    library_languages=library_languages,
                    echoed_languages=echoed_languages,
                    narrators=narrators,
                    lift=True,
                ).admitted
            ):
                return ProviderWorkIdentitySetAdmission(False)
        return found

    unwidened = admit(lambda _candidate: False)
    if unwidened.admitted:
        return unwidened
    if band_claims is None:
        return another_spelling()
    # Imported here: the corroboration module imports this one, and it alone
    # owns the tight band (ADR-0064).
    from mechanical_librarian.domain.audiobook_corroboration import (
        CorroborationOutcome,
        candidate_runtime_seconds,
        listed_translation_admissible,
        local_claim_runtime_seconds,
        runtime_agreement,
    )

    local = local_claim_runtime_seconds(band_claims)
    if local is None:
        return another_spelling()

    def tight_reading(
        provider_minutes: bool,
    ) -> Callable[[ProviderCandidate], bool]:
        def tight(candidate: ProviderCandidate) -> bool:
            return (
                runtime_agreement(
                    local,
                    candidate_runtime_seconds(candidate),
                    provider_minutes=provider_minutes,
                ).outcome
                is CorroborationOutcome.CORROBORATED
                and recording_variant_conflict(
                    candidate,
                    band_claims,
                    local_title,
                    library_languages,
                    echoed_languages,
                )
                is None
            )

        return tight

    claims = band_claims

    def listed(candidate: ProviderCandidate) -> bool:
        return audiobook and listed_translation_admissible(
            candidate,
            local_title,
            local_authors,
            claims,
            narrators,
            library_languages,
            echoed_languages,
        )

    tight = tight_reading(True)

    def corroborated_reading(
        lifted: Callable[[ProviderCandidate], bool],
    ) -> ProviderWorkIdentitySetAdmission:
        if corroboration is None or not audiobook:
            return ProviderWorkIdentitySetAdmission(False)
        return _corroborated_set_admission(
            candidates,
            local_title,
            local_authors,
            dispatch_lineage,
            claims,
            corroboration,
            tight,
            library_languages,
            echoed_languages,
            as_listed(tight),
            lifted,
            narrators,
        )

    # Every reading made before the lift runs first, the rule included, so
    # a lifted product never displaces what they admit (#1878).
    readings: tuple[Callable[[], ProviderWorkIdentitySetAdmission], ...] = (
        lambda: admit(tight_reading(False)),
        lambda: admit(tight),
        lambda: corroborated_reading(lambda _candidate: False),
    )
    if lift and audiobook:
        readings = (
            *readings,
            lambda: admit(tight_reading(False), listed),
            lambda: admit(tight, listed),
            lambda: corroborated_reading(listed),
        )
    for reading in readings:
        admission = reading()
        if admission.admitted:
            return admission
    return another_spelling()


def _corroborated_set_admission(
    candidates: tuple[ProviderCandidate, ...],
    local_title: str,
    local_authors: tuple[str, ...],
    dispatch_lineage: WorkDispatchLineage | None,
    band_claims: tuple[LocalClaim, ...],
    corroboration: RecordingCorroboration,
    tight: Callable[[ProviderCandidate], bool],
    library_languages: tuple[str, ...],
    echoed_languages: tuple[str, ...] = (),
    as_listed: Callable[[ProviderCandidate], bool] = lambda _candidate: False,
    listed: Callable[[ProviderCandidate], bool] = lambda _candidate: False,
    narrators: tuple[str, ...] = (),
) -> ProviderWorkIdentitySetAdmission:
    """Try the band-first set rule, then the corroborated rule (#1307).

    The band-first rule first reads the products admitted as an earlier
    build read them, a product `as_listed` admits with its listed
    translator one more author. Only when it keeps none is it read again
    with a product `listed` admits, its listed translator set aside (#1878),
    so a second listing of the same recording that lists the translator
    never takes away the product the rule chose before. The corroborated
    rule reads a listed translator as one more author, as before (#1878),
    and runs only where the earlier reading admitted no product one by one.
    """
    from mechanical_librarian.domain.audiobook_corroboration import (
        band_first_candidate,
        corroborated_recording_candidate,
    )

    refused = ProviderWorkIdentitySetAdmission(False)
    if dispatch_lineage is None or type(candidates) is not tuple:
        return refused
    if any(type(candidate) is not ProviderCandidate for candidate in candidates):
        return refused
    eligible = tuple(
        candidate
        for candidate in candidates
        if not provider_candidate_has_work_identity_veto(candidate, lifted=True)
    )

    def admitted_by(
        lifted: Callable[[ProviderCandidate], bool],
    ) -> tuple[ProviderCandidate, ...]:
        return tuple(
            candidate
            for candidate in candidates
            if not provider_candidate_has_work_identity_veto(
                candidate, lifted=as_listed(candidate) or lifted(candidate)
            )
            and (
                admission := provider_candidate_work_identity_admission(
                    candidate,
                    local_title,
                    local_authors,
                    dispatch_lineage,
                    audiobook=True,
                    runtime_tight=tight(candidate),
                    leading_number=True,
                    translation_lifted=lifted(candidate),
                )
            ).admitted
            and not spelled_another_way(admission.transformation)
        )

    before = admitted_by(lambda _candidate: False)
    with_lift = admitted_by(listed)
    for admitted in (before, with_lift if with_lift != before else ()):
        if not admitted:
            continue
        chosen = band_first_candidate(
            admitted,
            local_title,
            band_claims,
            corroboration,
            library_languages,
            echoed_languages,
        )
        if chosen is None:
            continue
        # The one tight product replays alone through the path that admitted
        # it, so the lane records it and its own lineage, read as the report
        # replays it, beside the corroboration (#1878).
        return provider_candidate_set_work_identity_admission(
            (chosen,),
            local_title,
            local_authors,
            dispatch_lineage,
            audiobook=True,
            band_claims=band_claims,
            corroboration=corroboration,
            leading_number=True,
            library_languages=library_languages,
            echoed_languages=echoed_languages,
            narrators=narrators,
        )
    if before:
        return refused
    chosen = corroborated_recording_candidate(
        eligible,
        local_title,
        local_authors,
        band_claims,
        corroboration,
        library_languages,
        echoed_languages,
    )
    if chosen is None:
        return refused
    queries = work_query_ladder(
        local_title, local_authors, audiobook=True, leading_number=True
    )
    permitted = {WorkDispatchLineage.from_query(query) for query in queries} | {
        WorkDispatchLineage.from_query(narrowing_work_query(query)) for query in queries
    }
    if dispatch_lineage not in permitted:
        return refused
    return ProviderWorkIdentitySetAdmission(
        True,
        (chosen,),
        chosen.identity
        if chosen.work_identity == "unresolved"
        else chosen.work_identity,
        WorkTitleTransformationLineage((CORROBORATED_TITLE_APPLICATION,)),
    )


def _corroborated_lane(lane: ProviderLaneObservation) -> bool:
    """Say whether a lane admitted through the corroborated rule (#1307)."""
    return (
        lane.transformation_lineage is not None
        and lane.transformation_lineage.production == CORROBORATED_TITLE_PRODUCTION
    )


# The one authority whose asserted lane walks the leading-number rung and
# admits through the corroborated rule (#1307).
CORROBORATED_RULE_AUTHORITY = "audible_catalog"


def lane_work_ladder(
    authority: str | None, payload: WorkLanePayload
) -> tuple[WorkDispatchLineage, ...]:
    """The audiobook ladder one planned WORK lane walks at one authority.

    The catalogue's asserted lane alone adds the leading-number rung (#1307).
    """
    return tuple(
        WorkDispatchLineage.from_query(query)
        for query in work_query_ladder(
            payload.title,
            payload.authors,
            audiobook=True,
            leading_number=authority == CORROBORATED_RULE_AUTHORITY
            and payload.title_basis is None,
        )
    )


def _ebook_ladder_record(
    payload: WorkLanePayload, lane: ProviderLaneObservation
) -> tuple[WorkDispatchLineage, ...] | None:
    """The rungs an exhausted ebook WORK lane must record (#1499).

    Every rung when all were empty; otherwise the rungs up to the first one
    with products, which work-identity admission refused.
    """
    ladder = tuple(
        WorkDispatchLineage.from_query(query)
        for query in work_query_ladder(payload.title, payload.authors)
    )
    refused = any(
        value.category is FailureCategory.WORK_IDENTITY_REFUSED
        for value in lane.diagnostics
    )
    if not refused:
        return ladder
    sent = len(lane.exhausted_dispatch)
    empty = next(
        (
            value.count
            for value in lane.diagnostics
            if value.category is FailureCategory.EMPTY_NO_MATCH
        ),
        0,
    )
    if not 1 <= sent <= len(ladder) or empty != sent - 1:
        return None
    return ladder[:sent]


def provider_candidate_set_exact_work_identity_admission(
    candidates: tuple[ProviderCandidate, ...],
    local_title: str,
    local_authors: tuple[str, ...],
    *,
    audiobook: bool = False,
) -> ProviderWorkIdentitySetAdmission:
    """Admit one exact candidate work without requiring WORK dispatch lineage."""

    def admit(respelled: bool) -> ProviderWorkIdentitySetAdmission:
        return _provider_candidate_set_work_identity_admission(
            candidates,
            lambda candidate: provider_candidate_exact_work_identity_admission(
                candidate, local_title, local_authors, audiobook=audiobook
            ),
            audiobook=audiobook,
            lifted=lambda candidate: (
                listed_exact_reading_admission(
                    candidate, local_title, local_authors
                ).admitted
            ),
            respelled=respelled,
        )

    as_spelled = admit(False)
    return as_spelled if as_spelled.admitted else admit(True)


def _store_listings(candidates: tuple[ProviderCandidate, ...]) -> bool:
    """Whether every candidate is an iTunes listing, which names no work."""
    return all(
        candidate.work_identity == "unresolved"
        and re.fullmatch(r"itunes-collection-[0-9]{1,13}", candidate.identity)
        for candidate in candidates
    )


def spelled_another_way(lineage: WorkTitleTransformationLineage | None) -> bool:
    """Whether a product agreed only by another spelling of its script (#2790)."""
    return lineage is not None and lineage.production == SCRIPT_SPELLING_PRODUCTION


def _provider_candidate_set_work_identity_admission(
    candidates: tuple[ProviderCandidate, ...],
    admit_candidate: Callable[[ProviderCandidate], WorkIdentityAdmission],
    *,
    audiobook: bool = False,
    lifted: Callable[[ProviderCandidate], bool] = lambda _candidate: False,
    respelled: bool = False,
) -> ProviderWorkIdentitySetAdmission:
    """Apply one semantic admission entry point to an exact candidate set.

    A product that agrees only by another spelling (#2790) is left out unless
    `respelled` holds, which a caller sets only once every other reading of
    the set refused, so it never displaces or blocks another product.

    A product `lifted` holds does not block its work identity for a
    translator its source listed inside its authors (#1878).

    An audiobook's iTunes listings supply covers alone, and the store names no
    work, so several matching listings are several covers of the one book, not
    several works (ADR-0061 clause 9, #2640). Their lineage names the one
    production that any of them needed.
    """
    if type(candidates) is not tuple or any(
        type(candidate) is not ProviderCandidate for candidate in candidates
    ):
        return ProviderWorkIdentitySetAdmission(False)
    if (
        audiobook
        and candidates
        and all(
            re.fullmatch(r"hardcover-work-[0-9]{10}", c.identity)
            and c.identity == c.work_identity
            and all(claim.scope is ClaimScope.WORK for claim in c.claims)
            for c in candidates
        )
    ):
        admissions = tuple(admit_candidate(c) for c in candidates)
        if len(candidates) <= 5 and all(
            a.admitted and a.transformation is None for a in admissions
        ):
            return ProviderWorkIdentitySetAdmission(True, candidates)
        return ProviderWorkIdentitySetAdmission(False)
    qualified: dict[
        str, list[tuple[ProviderCandidate, WorkTitleTransformationLineage | None]]
    ] = {}
    blocked_work_identities: set[str] = set()
    for candidate in candidates:
        work_identity = (
            candidate.identity
            if candidate.work_identity == "unresolved"
            else candidate.work_identity
        )
        if provider_candidate_has_work_identity_veto(
            candidate, lifted=audiobook and lifted(candidate)
        ):
            blocked_work_identities.add(work_identity)
            continue
        admission = admit_candidate(candidate)
        if admission.admitted and (
            respelled or not spelled_another_way(admission.transformation)
        ):
            qualified.setdefault(work_identity, []).append(
                (candidate, admission.transformation)
            )
    for identity in blocked_work_identities:
        qualified.pop(identity, None)
    lineages = {
        transformation
        for values in qualified.values()
        for _candidate, transformation in values
    }
    if audiobook and qualified and _store_listings(candidates):
        kept = tuple(value for values in qualified.values() for value, _ in values)
        productions = lineages - {None}
        if len(kept) > MAX_CANDIDATES or len(productions) > 1:
            return ProviderWorkIdentitySetAdmission(False)
        return ProviderWorkIdentitySetAdmission(
            True, kept, transformation=next(iter(productions), None)
        )
    if len(qualified) != 1 or len(lineages) != 1:
        return ProviderWorkIdentitySetAdmission(False)
    work_identity, values = next(iter(qualified.items()))
    return ProviderWorkIdentitySetAdmission(
        True,
        tuple(candidate for candidate, _transformation in values),
        work_identity,
        next(iter(lineages)),
    )


def _identity_refused_set_admitted(
    provider: ProviderObservation, target: TargetFacts, audiobook: bool
) -> bool:
    """Whether exact work-identity set admission admits a retained refused set.

    Read against the target's stored title and authors, each compared
    without a producer suffix (#1880), with the closed comparison and no
    dispatch lineage, the way an untruncated set is checked
    at readback (#1355): a set it admits was never a refusal, so a report
    never keeps it as one.
    """
    authors = next(
        (
            value.value
            for value in target.fields
            if value.destination is TargetDestination.AUTHORS
            and value.state is TargetFieldState.VALUE
        ),
        None,
    )
    return provider_candidate_set_exact_work_identity_admission(
        provider.identity_refused_candidates,
        # As stored: the live qualifier's own comparison folds form and spacing,
        # and a wider form here would refuse sets it kept (#2636).
        target.current_title or "",
        (
            tuple(
                comparison_author(value) for value in cast("tuple[str, ...]", authors)
            )
            if type(authors) is tuple and all(type(value) is str for value in authors)
            else ()
        ),
        audiobook=audiobook,
    ).admitted


def _identity_refused_bytes(providers: tuple[ProviderObservation, ...]) -> int:
    """What the retained refused WORK answers add to the canonical document."""
    return sum(
        len(
            canonical_json(
                [value.to_data() for value in provider.identity_refused_candidates]
            ).encode("utf-8")
        )
        - 2
        for provider in providers
    )


def _drop_identity_refused(
    provider: ProviderObservation, count: int
) -> ProviderObservation:
    """Drop the last `count` retained refused answers, counting each truncated."""
    kept = provider.identity_refused_candidates
    return replace(
        provider,
        identity_refused_candidates=kept[: len(kept) - count],
        identity_refused_truncated=provider.identity_refused_truncated + count,
    )


def _drop_last_identity_refused(
    providers: tuple[ProviderObservation, ...],
) -> tuple[ProviderObservation, ...] | None:
    """Drop one retained refused answer, last provider and candidate first."""
    for index in reversed(range(len(providers))):
        if providers[index].identity_refused_candidates:
            return (
                *providers[:index],
                _drop_identity_refused(providers[index], 1),
                *providers[index + 1 :],
            )
    return None


def _bounded_identity_refused(
    providers: tuple[ProviderObservation, ...], target: TargetFacts, audiobook: bool
) -> tuple[ProviderObservation, ...]:
    """Keep only the refused answers a report may retain (#1355).

    A lane-less observation, one lane's qualified answer handed over whole,
    keeps none: no lane accounts for them. An untruncated set that set
    admission would admit is truncated whole, so readback's check that no
    retained set admits holds for every producer. Then the records are
    dropped, last provider and candidate first, until they add at most
    `MAX_IDENTITY_REFUSED_BYTES`; report construction drops more the same way
    before the report would exceed `MAX_REPORT_BYTES`.
    """
    providers = tuple(
        replace(provider, identity_refused_candidates=())
        if not provider.lanes
        else _drop_identity_refused(provider, len(provider.identity_refused_candidates))
        if provider.identity_refused_candidates
        and not provider.identity_refused_truncated
        and _identity_refused_set_admitted(provider, target, audiobook)
        else provider
        for provider in providers
    )
    while _identity_refused_bytes(providers) > MAX_IDENTITY_REFUSED_BYTES:
        fewer = _drop_last_identity_refused(providers)
        if fewer is None:
            break
        providers = fewer
    return providers


def _target_backed_work_lookup(
    target: TargetFacts,
    provider: ProviderObservation,
) -> bool:
    if provider.query_kind is not ProviderQueryKind.WORK or provider.input_references:
        return False
    fields = {field.destination: field for field in target.fields}
    title = fields[TargetDestination.TITLE]
    authors = fields[TargetDestination.AUTHORS]
    return (
        title.state is TargetFieldState.VALUE
        and type(title.value) is str
        and authors.state is TargetFieldState.VALUE
        and type(authors.value) is tuple
        and bool(authors.value)
        and all(type(value) is str for value in authors.value)
        # The guard above establishes that this AUTHORS field holds strings
        # rather than TargetSeries values.
        and len(
            {
                title_key(comparison_author(value))
                for value in cast("tuple[str, ...]", authors.value)
            }
        )
        == len(authors.value)
    )


def _unbound_manifestation_link_allowed(
    target: TargetFacts,
    provider: ProviderObservation,
    evidence: ProviderEvidence,
    link: ComparisonLink,
) -> bool:
    return (
        link.local_reference is None
        and link.outcome is Comparison.NOT_COMPARABLE
        and link.method is ComparisonMethod.NONE
        and link.publication_date_relation
        is PublicationDateRelation.MANIFESTATION_INCOMPATIBLE
        and link.shared_date_precision is None
        and evidence.kind is ProviderEvidenceKind.PUBLICATION_DATE_TEXT
        and evidence.date_normalized is not None
        and type(evidence.date_precision) is DatePrecision
        and evidence.date_event is DateEvent.MANIFESTATION_PUBLICATION
        and evidence.date_confidence is DateLinkConfidence.UNRESOLVED
        and _target_backed_work_lookup(target, provider)
    )


def _validate_sidecar_claims(
    audio: AudioFacts,
    local_claims: tuple[LocalClaim, ...],
    fields: tuple[TargetField, ...],
) -> None:
    """Hold a sidecar manifest's claim provenance to what the report carries.

    A document names only `sidecar` claims this report carries.  And no claim
    from an `.opf` or `.nfo` document repeats the target's own record: such a
    value is Audiobookshelf's record echoed back, withheld before it can
    become a claim, so no consumer can count the target twice (#1481).
    """
    if not audio.sidecars:
        return
    from mechanical_librarian.domain.audio_sidecar_association import (
        AudioAssociationContext,
        target_echo,
    )

    claims = {claim.reference: claim for claim in local_claims}
    context = AudioAssociationContext(None, fields, None)
    for entry in audio.sidecars:
        stated = tuple(
            claims[reference]
            for reference in entry.claims
            if reference in claims and claims[reference].basis == "sidecar"
        )
        if len(stated) != len(entry.claims):
            raise ReportValueError("audio sidecar claim provenance is unresolved")
        if any(
            position >= len(context.narrators) for position in entry.echoed_narrators
        ):
            raise ReportValueError("audio sidecar echoed narrator is unresolved")
        if entry.kind not in {AudioSidecarKind.OPF, AudioSidecarKind.NFO}:
            continue
        series_names = tuple(
            claim.canonical
            for claim in stated
            if claim.kind is ClaimKind.SERIES and claim.canonical is not None
        )
        for claim in stated:
            if claim.canonical is not None and target_echo(
                context,
                AudioInspectionField(claim.kind.value),
                claim.canonical,
                series_names,
            ):
                raise ReportValueError("audio sidecar claim echoes the target")


MAX_ANCHOR_CREATORS = 4


def owner_link_anchor_values(
    candidate: ProviderCandidate,
) -> tuple[str, tuple[str, ...]] | None:
    """The linked record's work title and creators, as the anchor asks them.

    Read from the same complete work claim set exact admission reads, then
    normalized and bounded as a WORK lane's title and authors are. A record
    that states no complete set anchors nothing (#1477).
    """
    claims = _provider_candidate_work_identity_claims(candidate)
    if claims is None:
        return None
    title = normalize_title(claims[0])
    creators: list[str] = []
    for value in claims[1]:
        name = normalize_title(value)
        if name and title_key(name) not in {title_key(other) for other in creators}:
            creators.append(name)
    if not title or not creators:
        return None
    return title, tuple(creators[:MAX_ANCHOR_CREATORS])


@dataclass(frozen=True, slots=True)
class OwnerLinkFacts:
    """What one preparation read through the item's owner link (#1477).

    The four lookup values are the link's digest, which the report binds, so
    a changed link makes a new report. `outcome` is what the read found,
    `reason` names a failed edition or recording re-check, also one that waits
    for Audible's answer (#2349), and `anchor` is the linked record's title and
    creators the other sources were asked with.
    `runtime_confirmed` is the lookup's own: the owner saw the recording's
    running time, so the loose band kept it (#2220).
    """

    medium: str
    scope: str
    provider: str | None
    identity: str
    outcome: str
    reason: str | None = None
    anchor: tuple[str, tuple[str, ...]] | None = None
    runtime_confirmed: bool = False

    def __post_init__(self) -> None:
        # Imported here: the link module reads this one's identifier grammar.
        from mechanical_librarian.domain.owner_link import (
            OwnerLinkContradiction,
            OwnerLinkError,
            OwnerLinkOutcome,
        )

        try:
            self.lookup  # noqa: B018 - the lookup validates its own values
        except (OwnerLinkError, ValueError) as error:
            raise ReportValueError("owner link facts are invalid") from error
        reasons: set[str | None] = {None}
        if self.outcome == OwnerLinkOutcome.CONTRADICTED:
            reasons = {value.value for value in OwnerLinkContradiction}
        elif self.outcome == OwnerLinkOutcome.UNAVAILABLE:
            # The running time a copy was refused on before Audible answered.
            reasons.add(OwnerLinkContradiction.RUNTIME.value)
        if (
            self.outcome not in {value.value for value in OwnerLinkOutcome}
            or self.reason not in reasons
            or (self.anchor is not None and self.outcome != "admitted")
        ):
            raise ReportValueError("owner link facts are invalid")
        if self.anchor is not None:
            title, creators = (
                self.anchor
                if type(self.anchor) is tuple and len(self.anchor) == 2
                else (None, None)
            )
            if (
                type(title) is not str
                or not title
                or normalize_title(title) != title
                or type(creators) is not tuple
                or not 1 <= len(creators) <= MAX_ANCHOR_CREATORS
                or any(
                    type(value) is not str
                    or not value
                    or normalize_title(value) != value
                    for value in creators
                )
                or len({title_key(value) for value in creators}) != len(creators)
            ):
                raise ReportValueError("owner link anchor is invalid")
            _projection_text(title, "owner link anchor title", MAX_SCALAR_CHARACTERS)
            for value in creators:
                _projection_text(
                    value, "owner link anchor creator", MAX_SCALAR_CHARACTERS
                )

    @property
    def lookup(self) -> OwnerLinkLookup:
        from mechanical_librarian.domain.owner_link import (
            OwnerLinkLookup,
            OwnerLinkScope,
        )

        return OwnerLinkLookup(
            self.medium,
            OwnerLinkScope(self.scope),
            self.provider,
            self.identity,
            self.runtime_confirmed,
        )

    def reads(self, lookup: OwnerLinkLookup) -> bool:
        """Whether this read was of that link: its record, in its band."""
        return self.lookup == lookup

    @property
    def digest(self) -> str:
        return self.lookup.digest

    @property
    def stands(self) -> bool:
        """Whether the link steers this report: read for this medium, of a
        scope that anchors. While it stands, only its anchor is compared with,
        and a record that matches only the local values is not admitted, even
        when no anchor was read (#1477, ADR-0104)."""
        if self.outcome == "medium_changed":
            return False
        # Imported here: the link module reads this one's identifier grammar.
        from mechanical_librarian.domain.owner_link import (
            OwnerLinkScope,
            owner_link_anchors,
        )

        return owner_link_anchors(OwnerLinkScope(self.scope))

    def to_data(self) -> dict[str, object]:
        return {
            "anchor": None
            if self.anchor is None
            else {"creators": list(self.anchor[1]), "title": self.anchor[0]},
            "digest": self.digest,
            "identity": self.identity,
            "medium": self.medium,
            "outcome": self.outcome,
            "provider": self.provider,
            "reason": self.reason,
            "runtime_confirmed": self.runtime_confirmed,
            "scope": self.scope,
        }


def owner_link_facts_from_data(value: object) -> OwnerLinkFacts | None:
    """Read a report's `owner_link` member, as the report parser does."""
    if value is None:
        return None
    item = _object(
        value,
        {
            "anchor",
            "digest",
            "identity",
            "medium",
            "outcome",
            "provider",
            "reason",
            "runtime_confirmed",
            "scope",
        },
    )
    anchor = None
    if item["anchor"] is not None:
        values = _object(item["anchor"], {"creators", "title"})
        anchor = (values["title"], tuple(_strings(values["creators"])))
    facts = OwnerLinkFacts(
        item["medium"],
        item["scope"],
        item["provider"],
        item["identity"],
        item["outcome"],
        item["reason"],
        anchor,
        item["runtime_confirmed"],
    )
    if facts.digest != item["digest"]:
        raise ReportValueError("owner link digest is inconsistent")
    return facts


def owner_link_lanes(
    report: MetadataReport | RecordingEvidence,
) -> tuple[tuple[ProviderObservation, ProviderLaneObservation], ...]:
    """Every lane the report's owner link was read through (#1477).

    A key lookup's lane is a `link` lane; an identifier link's lanes are the
    ISBN or ASIN lanes asked with its lane-input claim.
    """
    claim = None if report.owner_link is None else report.owner_link.lookup.claim
    reference = None if claim is None else claim.reference
    return tuple(
        (provider, lane)
        for provider in report.providers
        for lane in provider.lanes
        if lane.kind is ProviderQueryKind.LINK
        or (reference is not None and reference in lane.input_references)
    )


def report_work_identity_context(
    report: MetadataReport,
) -> tuple[str, tuple[str, ...]] | None:
    """The title and creators a report's records are compared with (#1477).

    The owner link's anchor while the link stands, which is `None` when no
    anchor was read: the local values never admit a record while the owner's
    link stands (ADR-0104). Otherwise the target's own exact title and
    complete creator set.
    """
    if report.owner_link is not None and report.owner_link.stands:
        return report.owner_link.anchor
    return target_work_identity_context(report.target)


@dataclass(frozen=True, slots=True)
class MetadataReport:
    report_id: str
    target: TargetFacts
    file: FileFacts
    local_claims: tuple[LocalClaim, ...]
    local_status: str
    local_reasons: tuple[str, ...]
    providers: tuple[ProviderObservation, ...]
    field_results: tuple[FieldResult, ...]
    identifier_evidence: tuple[IdentifierEvidence, ...]
    cover_sources: tuple[CoverSource, ...] = ()
    schema_version: str = REPORT_SCHEMA
    comparison_version: str = COMPARISON_VERSION
    audio: AudioFacts | None = None
    # The library's declared languages when the report was prepared (#1315).
    # Every admission read of this report applies them, so they travel with it.
    library_languages: tuple[str, ...] = ()
    companion: CompanionEbook | None = None
    # Shadow evidence of a cover recovered from a malformed EPUB declaration
    # (#1357). It is never a cover source and only an EPUB report states one.
    cover_recovery: EpubCoverRecovery | None = None
    # What preparation read through the item's owner link (#1477), or `None`
    # when the item had no current link.
    owner_link: OwnerLinkFacts | None = None
    # The records a scheduled search carried from the current report of the
    # same file, one per source at most, sorted by provider (#1353).
    carried_records: tuple[CarriedRecord, ...] = ()
    # What an AZW3 or MOBI file's own header states beside its claims (#751).
    kindle: KindleHeaderSection | None = None
    # The document this report was read from, which must be exactly the one it
    # writes. The report writes itself once to check both that and its identity.
    read_from: InitVar[str | None] = None

    def _validate_companion_lanes(self, is_audio: bool) -> None:
        """Replay what an audiobook's companion EPUB contributed (#1468).

        Its ISBN lane is the one the companion plans, at Hardcover alone, and
        keeps only the books the companion rule keeps. Where the plan's budget
        had room for it, every Hardcover observation carries it, whatever its
        status (#1724); where it had none, no observation may. A companion
        claim stands behind no other ISBN lane; the WORK lanes it asks are
        replayed with the plan's other WORK lanes.
        """
        companion_references = (
            set()
            if self.companion is None
            else {claim.reference for claim in self.companion.claims}
        )
        planned = (
            planned_companion_isbn_lane(
                self.target.fields,
                self.local_claims,
                self.audio.discovery_titles,
                self.companion,
            )
            if is_audio and self.audio is not None
            else None
        )
        title_values = {field.destination: field.value for field in self.target.fields}
        authors_value = title_values.get(TargetDestination.AUTHORS)
        authors = (
            tuple(searched_name(value) for value in authors_value if type(value) is str)
            if type(authors_value) is tuple
            else ()
        )
        for provider in self.providers:
            candidates = {value.identity: value for value in provider.candidates}
            for lane in provider.lanes:
                companion_lane = (
                    lane.kind is ProviderQueryKind.ISBN
                    and planned is not None
                    and lane.identity == planned.identity
                )
                if (
                    is_audio
                    and lane.kind is ProviderQueryKind.ISBN
                    and (
                        not companion_lane
                        or provider.authority not in COMPANION_ISBN_AUTHORITIES
                    )
                ):
                    raise ReportValueError("provider companion lane is invalid")
                if (
                    set(lane.input_references) & companion_references
                    and lane.kind is ProviderQueryKind.ISBN
                    and not companion_lane
                ):
                    raise ReportValueError("provider companion lane is invalid")
                if not companion_lane or lane.status is not ProviderStatus.CANDIDATES:
                    continue
                kept = tuple(
                    candidates[value.edition_identity] for value in lane.candidates
                )
                if (
                    companion_isbn_books(
                        kept,
                        provider.audio_editions,
                        self.target.work_title or None,
                        authors,
                    )
                    != kept
                ):
                    raise ReportValueError("provider companion books are invalid")
            if (
                planned is not None
                and provider.authority in COMPANION_ISBN_AUTHORITIES
                and not any(
                    lane.identity == planned.identity for lane in provider.lanes
                )
            ):
                raise ReportValueError("provider companion lane is missing")

    def __post_init__(self, read_from: str | None) -> None:
        is_audio = self._validate_sections()
        target_title, target_authors = self._target_work_values()
        planned, ebook_planned = self._planned_work_lanes(target_authors)
        asserted = next(
            (
                identity
                for identity, value in planned.items()
                if value.title_basis is None
            ),
            None,
        )
        for provider in self.providers:
            self._validate_work_lane_plan(
                provider, planned, asserted, target_title, target_authors, is_audio
            )
            self._validate_work_lane_admissions(
                provider, planned, ebook_planned, target_title, target_authors
            )
            self._validate_ladder_records(provider, planned, ebook_planned, is_audio)
        self._validate_lane_dispatch(planned)
        self._validate_derived_results()
        self._validate_lane_references(is_audio)
        self._validate_owner_link({**planned, **ebook_planned})
        self._validate_record_lookups()
        self._validate_admission_bases(planned)
        self._validate_identity_refused()
        # An observation that names a candidate is a comparison, and a
        # comparison is only readable against the thing it was made with. A
        # citation naming an identity this report does not retain would be
        # presented as a matched edition an owner could go and look at, so it
        # is refused here rather than read later. Demotion to work scope keeps
        # the candidate, so preparation's own records still resolve; only an
        # identity that is in no lane at all fails.
        if self.audio is not None:
            retained = {
                candidate.identity
                for provider in self.providers
                for candidate in provider.candidates
            }
            if any(
                observation.candidate is not None
                and observation.candidate not in retained
                for observation in self.audio.observations
            ):
                raise ReportValueError("audio observation cites an unknown candidate")
        # `_validate_derived_results` has just found the results to be the ones
        # these claims derive, whose text is remembered.
        document, addressed = canonical_texts(
            self._data(()),
            "report_id",
            field_results=_field_results_written(_claim_states(self.local_claims))[1],
        )
        if self.report_id != _report_address(addressed):
            raise ReportValueError("report identity is inconsistent")
        size = len(document.encode("utf-8"))
        if size > MAX_REPORT_BYTES:
            raise ReportSizeError(
                "report exceeds its byte limit",
                size,
                tuple(provider.status for provider in self.providers),
            )
        if read_from is not None and document != read_from:
            raise ReportValueError("report document is not canonical")

    def _validate_sections(self) -> bool:
        """Check each section's own shape; return whether the file is audio."""
        if (
            _REPORT_ID.fullmatch(self.report_id) is None
            or type(self.target) is not TargetFacts
            or type(self.file) is not FileFacts
        ):
            raise ReportValueError("report identity or target is invalid")
        # Only audiobook matching reads them, so an ebook report states none.
        if not library_languages_valid(self.library_languages) or (
            self.library_languages and self.file.format not in AUDIO_FILE_FORMATS
        ):
            raise ReportValueError("report library languages are invalid")
        is_audio = self.file.format in AUDIO_FILE_FORMATS
        if (
            self.audio is not None and type(self.audio) is not AudioFacts
        ) or is_audio != (self.audio is not None):
            raise ReportValueError("audio section does not match the selected file")
        # A plan's audio facts may carry the companion title among its
        # discovery titles (#1468); a report's states only what its audio
        # files carry.
        if self.audio is not None and any(
            value.basis == COMPANION_TITLE_BASIS
            for value in self.audio.discovery_titles
        ):
            raise ReportValueError("audio discovery titles are invalid")
        if self.companion is not None and (
            type(self.companion) is not CompanionEbook or self.audio is None
        ):
            raise ReportValueError("companion ebook does not match the selected file")
        if self.cover_recovery is not None and (
            type(self.cover_recovery) is not EpubCoverRecovery
            or self.file.format != "epub"
        ):
            raise ReportValueError("cover recovery does not match the selected file")
        if self.schema_version != REPORT_SCHEMA:
            raise ReportValueError("report schema is unsupported")
        if self.comparison_version != COMPARISON_VERSION:
            raise ReportValueError("report comparison version is unsupported")
        if type(self.local_claims) is not tuple or any(
            type(value) is not LocalClaim for value in self.local_claims
        ):
            raise ReportValueError("local claims are invalid")
        references = tuple(value.reference for value in self.local_claims)
        if len(set(references)) != len(references):
            raise ReportValueError("local claim references are duplicated")
        self._validate_kindle()
        # Only an audiobook reads the record's dramatisation, and it states
        # exactly what the record names (#1880).
        if tuple(
            value
            for value in self.local_claims
            if value.basis == "target_metadata"
            and value.kind is ClaimKind.PERFORMANCE_TYPE
        ) != (target_performance_claims(self.target.fields) if is_audio else ()):
            raise ReportValueError("target performance claims are inconsistent")
        if self.audio is not None:
            # Per-file provenance is only provenance if it resolves.  A track
            # naming a claim this report does not carry, or a content digest
            # that is not the composition of the tracks listed, would describe
            # an evidence set nobody could reconstruct from the document.  An
            # audio section always names at least one track, so this holds over
            # every audiobook report rather than over the ones that listed any.
            if any(
                reference not in set(references)
                for track in self.audio.tracks
                for reference in track.claims
            ):
                raise ReportValueError("audio track claim provenance is unresolved")
            _validate_sidecar_claims(self.audio, self.local_claims, self.target.fields)
            if self.file.content_digest != audio_set_content_digest(
                tuple(track.digest for track in self.audio.tracks)
            ):
                raise ReportValueError("audio content digest does not compose")
        has_opening_candidate = any(
            value.basis == "opening_matter" for value in self.local_claims
        )
        if (
            self.local_status not in {"candidate", "no_candidate"}
            or (self.local_status == "candidate") != has_opening_candidate
        ):
            raise ReportValueError("local candidate status is invalid")
        if (
            type(self.local_reasons) is not tuple
            or not self.local_reasons
            or tuple(sorted(set(self.local_reasons))) != self.local_reasons
        ):
            raise ReportValueError("local reasons are invalid")
        for value in self.local_reasons:
            _name(value, "local reason")
        if type(self.providers) is not tuple or any(
            type(value) is not ProviderObservation for value in self.providers
        ):
            raise ReportValueError("provider observations are invalid")
        # F43 slice 1 refused a provider observation on an audio report because
        # no audiobook provider existed. ADR-0061 admits four, so `v32` carries
        # them: the document is the same shape for both media, and what an
        # audiobook does or does not dispatch is a pipeline decision rather than
        # a property of the retained evidence. Until the activation packet lands
        # the pipeline still stops an audiobook before any provider, so this
        # section is empty in practice rather than by refusal.
        names = tuple(value.provider for value in self.providers)
        if names != tuple(sorted(set(names))):
            raise ReportValueError("provider observations are not in canonical order")
        return is_audio

    def _validate_kindle(self) -> None:
        """A Kindle file's header section names exactly its header claims (#751).

        Every `kindle_header` claim names the record it was read from, and
        only a report prepared from an AZW3 or MOBI file holds either.
        """
        header_claims = tuple(
            value.reference
            for value in self.local_claims
            if value.basis == KINDLE_HEADER_BASIS
        )
        if self.kindle is None:
            if header_claims or self.file.format in KINDLE_FILE_FORMATS:
                raise ReportValueError("Kindle header does not match the selected file")
            return
        if (
            type(self.kindle) is not KindleHeaderSection
            or self.file.format not in KINDLE_FILE_FORMATS
            or tuple(reference for reference, _ in self.kindle.claim_records)
            != header_claims
        ):
            raise ReportValueError("Kindle header does not match the selected file")

    def _target_work_values(self) -> tuple[str, tuple[str, ...]]:
        """The title and authors this report's WORK lanes admitted against.

        The owner link's anchor where the report read one (#1477), otherwise
        the target's own title and value authors.
        """
        if self.owner_link is not None and self.owner_link.anchor is not None:
            return self.owner_link.anchor
        target_title = self.target.work_title
        target_authors_value = next(
            (
                target_field.value
                for target_field in self.target.fields
                if target_field.destination is TargetDestination.AUTHORS
                and target_field.state is TargetFieldState.VALUE
            ),
            None,
        )
        target_authors = (
            tuple(
                searched_name(value)
                for value in cast("tuple[str, ...]", target_authors_value)
            )
            if type(target_authors_value) is tuple
            and all(type(value) is str for value in target_authors_value)
            else ()
        )
        return target_title, target_authors

    def _planned_work_lanes(
        self, target_authors: tuple[str, ...]
    ) -> tuple[dict[str, WorkLanePayload], dict[str, WorkLanePayload]]:
        """The audiobook and ebook WORK lanes this report replays against."""
        if self._owner_link_anchors():
            anchored = {
                payload.identity: payload
                for payload in work_discovery_lane_payloads(
                    self.target.fields,
                    self.local_claims,
                    anchored=True,
                    anchor=cast("OwnerLinkFacts", self.owner_link).anchor,
                )
            }
            return (anchored, {}) if self.audio is not None else ({}, anchored)
        # An audiobook report replays the WORK lanes its plan could carry, so
        # a lane identity names exactly the title it was dispatched with.
        planned = (
            {}
            if self.audio is None
            else {
                payload.identity: payload
                for payload in work_discovery_lane_payloads(
                    self.target.fields,
                    self.local_claims,
                    self.audio.discovery_titles,
                    self.companion,
                )
            }
        )
        # An ebook plan has one WORK lane, its own title. An exhausted lane's
        # record replays from it (#1499), and so does a lane asked with the
        # EPUB's creators, which admits against them (#1380), and a Kindle
        # file's header lane, which admits against its own values (#751).
        ebook_planned = (
            {
                payload.identity: payload
                for payload in work_discovery_lane_payloads(
                    self.target.fields, self.local_claims
                )
            }
            if self.audio is None
            and (
                not target_authors
                or self.kindle is not None
                or any(
                    lane.exhausted_dispatch for p in self.providers for lane in p.lanes
                )
            )
            else {}
        )
        return planned, ebook_planned

    def _owner_link_anchors(self) -> bool:
        """Whether the report's WORK lanes were asked with its link's anchor."""
        return self.owner_link is not None and self.owner_link.stands

    def _validate_owner_link(self, work_plan: dict[str, WorkLanePayload]) -> None:
        """Replay what the report read through its owner link (#1477).

        Link lanes go only to the link's own sources, with its own lookup;
        the outcome is what those lanes found; an anchor is the work of a
        record they admitted; and while a link anchors, every WORK lane was
        asked with that anchor, or none was asked at all.
        """
        facts = self.owner_link
        link_lanes = owner_link_lanes(self)
        if facts is None:
            if link_lanes:
                raise ReportValueError("provider link lane has no owner link")
            return
        if type(facts) is not OwnerLinkFacts:
            raise ReportValueError("owner link facts are invalid")
        # Imported here: the link module reads this one's identifier grammar.
        from mechanical_librarian.domain.owner_link import (
            DIRECT_LOOKUP_PROVIDERS,
            OwnerLinkScope,
            link_record_identity,
        )

        lookup = facts.lookup
        medium = "audiobook" if self.audio is not None else "ebook"
        if (facts.medium != medium) != (facts.outcome == "medium_changed") or (
            facts.outcome == "medium_changed" and link_lanes
        ):
            raise ReportValueError("owner link medium is inconsistent")
        claim = lookup.claim
        direct = (
            lookup.scope is OwnerLinkScope.WORK
            and lookup.provider in DIRECT_LOOKUP_PROVIDERS
        )
        expected = link_record_identity(lookup)
        kept: list[ProviderCandidate] = []
        for provider, lane in link_lanes:
            if provider.authority not in lookup.authorities or (
                lane.kind is ProviderQueryKind.LINK
                if claim is not None
                else lane.kind is not ProviderQueryKind.LINK
            ):
                raise ReportValueError("provider link lane is invalid")
            if claim is not None and (
                lane.kind.value != claim.kind.value
                or lane.input_references != (claim.reference,)
                or (
                    lane.kind is ProviderQueryKind.ISBN
                    and lane.matched_family != claim.canonical
                )
            ):
                raise ReportValueError("provider link lane is invalid")
            candidates = {value.identity: value for value in provider.candidates}
            for member in lane.candidates:
                candidate = candidates[member.edition_identity]
                if expected is not None and expected not in {
                    candidate.identity,
                    candidate.work_identity,
                }:
                    raise ReportValueError("provider link lane names another record")
                kept.append(candidate)
        statuses = {lane.status for _, lane in link_lanes}
        unasked = {ProviderStatus.DISABLED, ProviderStatus.NOT_NEEDED}
        answered = {ProviderStatus.CANDIDATES, ProviderStatus.NO_MATCH, *unasked}
        merged = any(
            value.category is FailureCategory.IDENTITY
            and lane.status is ProviderStatus.NO_MATCH
            for _, lane in link_lanes
            for value in lane.diagnostics
        )
        outcome = facts.outcome
        if (
            (outcome == "admitted") != bool(kept)
            or (outcome == "merged" and (not merged or not direct))
            or (
                outcome == "missing"
                and (
                    ProviderStatus.NO_MATCH not in statuses
                    or not statuses <= {ProviderStatus.NO_MATCH, *unasked}
                )
            )
            or (outcome == "unavailable" and statuses <= answered)
            or (outcome == "source_disabled" and not statuses <= unasked)
            # A link read by ISBN to thirteen digits that are no ISBN asks no
            # source (`authorities` is empty), so it reads only this (#2452).
            or (outcome == "not_an_isbn")
            != (lookup.not_an_isbn and outcome != "medium_changed")
            or (outcome == "contradicted" and ProviderStatus.CANDIDATES in statuses)
        ):
            raise ReportValueError("owner link outcome does not replay")
        if facts.anchor is not None and facts.anchor not in {
            owner_link_anchor_values(value) for value in kept
        }:
            raise ReportValueError("owner link anchor does not replay")
        if lookup.scope is OwnerLinkScope.WORK and any(
            provider.authority == lookup.provider
            and any((provider, lane) not in link_lanes for lane in provider.lanes)
            for provider in self.providers
        ):
            raise ReportValueError("linked source was asked past its link")
        if self._owner_link_anchors() and any(
            lane.kind is ProviderQueryKind.WORK and lane.identity not in work_plan
            for provider in self.providers
            for lane in provider.lanes
        ):
            raise ReportValueError("provider work lane is not anchored")

    def _validate_record_lookups(self) -> None:
        """Replay each `record` lane against its carried record (#1353).

        A standing owner link carries nothing. A source's one record lane
        reads that source's carried record, which no other lane of its
        observation holds, and keeps only that record, and only where it
        passes the exact title-and-author admission a search match passes.
        """
        records = self.carried_records
        if (
            type(records) is not tuple
            or any(type(value) is not CarriedRecord for value in records)
            or tuple(value.provider for value in records)
            != tuple(sorted({value.provider for value in records}))
            or (records and self.owner_link is not None and self.owner_link.stands)
        ):
            raise ReportValueError("carried records are invalid")
        carried = {value.provider: value for value in records}
        context = report_work_identity_context(self)
        for provider in self.providers:
            lanes = tuple(
                lane for lane in provider.lanes if lane.kind is ProviderQueryKind.RECORD
            )
            if not lanes:
                continue
            record = carried.get(provider.provider)
            if (
                len(lanes) != 1
                or record is None
                or record.authority != provider.authority
                or lanes[0].identity != record.lane_identity
            ):
                raise ReportValueError("provider record lane is invalid")
            candidates = {value.identity: value for value in provider.candidates}
            if any(
                member.edition_identity == record.identity
                for lane in provider.lanes
                if lane is not lanes[0]
                for member in lane.candidates
            ) or any(
                member.edition_identity != record.identity
                or context is None
                or not provider_candidate_exact_work_identity_admission(
                    candidates[member.edition_identity],
                    *context,
                    audiobook=self.audio is not None,
                ).admitted
                for member in lanes[0].candidates
            ):
                raise ReportValueError("provider record lane does not replay")

    def _validate_work_lane_plan(
        self,
        provider: ProviderObservation,
        planned: dict[str, WorkLanePayload],
        asserted: str | None,
        target_title: str,
        target_authors: tuple[str, ...],
        is_audio: bool,
    ) -> None:
        """Replay one observation's WORK lanes against the plan."""
        work_identities = {
            lane.identity
            for lane in provider.lanes
            if lane.kind is ProviderQueryKind.WORK
        }
        if self.audio is not None and work_identities:
            if not work_identities.issubset(planned):
                raise ReportValueError("provider work lane is unknown")
            # An alternative lane is absent when it was suppressed; the
            # asserted lane, where the plan has one, never is.
            if any(
                identity not in work_identities
                and planned[identity].title_basis is None
                for identity in planned
            ):
                raise ReportValueError("provider work lanes do not match the plan")
        if provider.recording_lookup_candidates:
            lookup_lanes = tuple(
                lane
                for lane in provider.lanes
                if lane.kind is ProviderQueryKind.WORK
                and (asserted is None or lane.identity == asserted)
            )
            if len(lookup_lanes) != 1 or not lookup_lanes[0].input_references:
                raise ReportValueError("recording lookup lane is missing")
            lane = lookup_lanes[0]
            work_inputs = {
                claim.reference
                for claim in self.local_claims
                if claim.kind is ClaimKind.TITLE
                and claim.basis == "target_metadata"
                and claim.canonical == self.target.work_title
            }
            if (
                not set(lane.input_references).issubset(work_inputs)
                or lane.identity != asserted
                or lane.status is not ProviderStatus.NO_MATCH
            ):
                raise ReportValueError("recording lookup lane is inconsistent")
        if provider.recording_lookup_candidates and (
            not is_audio
            or any(
                not provider_candidate_exact_work_identity_admission(
                    candidate,
                    target_title or "",
                    target_authors,
                    audiobook=self.audio is not None,
                ).admitted
                for candidate in provider.recording_lookup_candidates
            )
        ):
            raise ReportValueError("recording lookup work identity is inconsistent")
        candidates = {value.identity: value for value in provider.candidates}
        for lane in provider.lanes:
            payload = planned.get(lane.identity)
            if (
                payload is None
                or payload.title_basis is None
                or lane.status is not ProviderStatus.CANDIDATES
            ):
                continue
            lane_candidates = tuple(
                candidates[value.edition_identity] for value in lane.candidates
            )
            # The alternative lane retains one band-corroborated recording,
            # which is what keeps its marketplace evidence.
            if len(lane_candidates) != 1 or not any(
                value.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
                and value.scope is ClaimScope.EDITION
                for value in lane_candidates[0].evidence
            ):
                raise ReportValueError("provider alternative candidate is invalid")

    def _validate_work_lane_admissions(
        self,
        provider: ProviderObservation,
        planned: dict[str, WorkLanePayload],
        ebook_planned: dict[str, WorkLanePayload],
        target_title: str,
        target_authors: tuple[str, ...],
    ) -> None:
        """Replay what each WORK lane of one observation admitted."""
        candidates = {value.identity: value for value in provider.candidates}
        witness = provider.edition_enrichment_overflow
        if witness is not None:
            work_lanes = tuple(
                lane
                for lane in provider.lanes
                if lane.kind is ProviderQueryKind.WORK
                and lane.status is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
            )
            lineage = (
                work_lanes[0].transformation_lineage
                if len(work_lanes) == 1
                else provider.transformation_lineage
            )
            dispatch = (
                work_lanes[0].dispatch_lineage
                if len(work_lanes) == 1
                else provider.dispatch_lineage
            )
            # A Kindle header lane's witness was admitted against the values
            # it asked with (#751).
            header = (
                ebook_planned.get(work_lanes[0].identity)
                if len(work_lanes) == 1
                else None
            )
            if header is not None and header.author_basis != (
                KINDLE_HEADER_AUTHOR_BASIS
            ):
                header = None
            admission = replay_provider_work_identity_admission(
                local_title=(target_title or "") if header is None else header.title,
                local_authors=target_authors if header is None else header.authors,
                provider_title=witness.title,
                provider_authors=tuple(
                    author.value or "" for author in witness.authors
                ),
                provider_work_identity=witness.work_identity,
                dispatch_lineage=dispatch,
                audiobook=self.audio is not None,
            )
            if (
                not admission.admitted
                or admission.transformation != lineage
                or any(
                    (payload := planned.get(lane.identity)) is not None
                    and payload.title_basis is not None
                    for lane in work_lanes
                )
            ):
                raise ReportValueError("edition overflow witness does not match target")
        work_lanes = tuple(
            lane
            for lane in provider.lanes
            if lane.kind is ProviderQueryKind.WORK
            and lane.status is ProviderStatus.CANDIDATES
        )
        # Band claims reach only the asserted lane of an audiobook plan at
        # an audiobook authority, so a band-corroborated lineage anywhere
        # else does not replay (#1260).
        band_claims = (
            self.local_claims
            if self.audio is not None
            and provider.authority in AUDIOBOOK_PROVIDER_AUTHORITIES
            else None
        )
        # The corroborated rule reads only the catalogue's asserted lane,
        # beside its band claims (#1307).
        corroboration = (
            recording_corroboration(self.target.fields)
            if band_claims is not None
            and provider.authority == CORROBORATED_RULE_AUTHORITY
            else None
        )
        # The target's narrators a listed translation is read against (#1878),
        # exactly as the plan carried them.
        target_narrators = (
            recording_corroboration(self.target.fields).narrators
            if band_claims is not None
            else ()
        )
        if (
            not work_lanes
            and provider.query_kind is ProviderQueryKind.WORK
            and provider.status is ProviderStatus.CANDIDATES
        ):
            set_admission = provider_candidate_set_work_identity_admission(
                provider.candidates,
                target_title or "",
                target_authors,
                provider.dispatch_lineage,
                audiobook=self.audio is not None,
                band_claims=band_claims,
                corroboration=corroboration,
                leading_number=corroboration is not None,
                library_languages=self.library_languages,
                echoed_languages=echoed_target_values(
                    self.audio, self.target.fields, AudioInspectionField.LANGUAGE
                ),
                narrators=target_narrators,
            )
            if (
                not set_admission.admitted
                or set_admission.candidates != provider.candidates
                or set_admission.transformation != provider.transformation_lineage
            ):
                raise ReportValueError("provider work identity lineage is inconsistent")
        for lane in work_lanes:
            lane_candidates = tuple(
                candidates[value.edition_identity] for value in lane.candidates
            )
            # An alternative lane admits against the title it asked with.
            payload = planned.get(lane.identity)
            creators = ebook_planned.get(lane.identity)
            set_admission = provider_candidate_set_work_identity_admission(
                lane_candidates,
                (
                    payload.title
                    if payload is not None and payload.title_basis is not None
                    else creators.title
                    if creators is not None
                    and creators.author_basis == KINDLE_HEADER_AUTHOR_BASIS
                    else target_title or ""
                ),
                # The companion fallback (#1468) and the EPUB-creator
                # fallback (#1380) ask with creators the target lacks.
                (
                    payload.authors
                    if payload is not None
                    and payload.title_basis == COMPANION_WORK_BASIS
                    else creators.authors
                    if creators is not None and creators.author_basis is not None
                    else target_authors
                ),
                lane.dispatch_lineage,
                audiobook=self.audio is not None,
                band_claims=(
                    band_claims
                    if payload is not None and payload.title_basis is None
                    else None
                ),
                corroboration=(
                    corroboration
                    if payload is not None and payload.title_basis is None
                    else None
                ),
                leading_number=corroboration is not None
                and payload is not None
                and payload.title_basis is None,
                library_languages=self.library_languages,
                echoed_languages=echoed_target_values(
                    self.audio, self.target.fields, AudioInspectionField.LANGUAGE
                ),
                narrators=target_narrators,
            )
            if (
                not set_admission.admitted
                or set_admission.candidates != lane_candidates
                or set_admission.transformation != lane.transformation_lineage
            ):
                raise ReportValueError("provider work identity lineage is inconsistent")

    def _validate_derived_results(self) -> None:
        """Field results, identifier evidence and cover sources re-derive."""
        if (
            type(self.field_results) is not tuple
            or any(type(value) is not FieldResult for value in self.field_results)
            or tuple(value.kind for value in self.field_results) != tuple(ClaimKind)
            or self.field_results != derive_field_results(self.local_claims)
        ):
            raise ReportValueError("field results are inconsistent")
        if (
            type(self.identifier_evidence) is not tuple
            or any(
                type(value) is not IdentifierEvidence
                for value in self.identifier_evidence
            )
            or self.identifier_evidence
            != derive_identifier_evidence(
                self.local_claims, self.providers, self.target, self.audio
            )
        ):
            raise ReportValueError("identifier evidence is inconsistent")
        try:
            if not publication_ready(self.cover_sources):
                raise ReportValueError("cover evidence is incomplete")
        except CoverEvidenceError as error:
            raise ReportValueError("cover evidence is invalid") from error

    def _validate_ladder_records(
        self,
        provider: ProviderObservation,
        planned: dict[str, WorkLanePayload],
        ebook_planned: dict[str, WorkLanePayload],
        is_audio: bool,
    ) -> None:
        """Replay one observation's exhausted ladders and lookup hints."""
        # An exhausted lane walked its own title's whole audiobook ladder,
        # in ladder order, so its lineages replay from the plan alone. An
        # ebook ladder ends at its first rung with products, so its record
        # is the whole ladder when every rung was empty, and otherwise the
        # ladder up to the one refused rung (#1499).
        for lane in provider.lanes:
            if not lane.exhausted_dispatch:
                continue
            payload = (planned if is_audio else ebook_planned).get(lane.identity)
            if (
                payload is None
                or (
                    is_audio
                    and (
                        provider.authority not in AUDIOBOOK_PROVIDER_AUTHORITIES
                        or lane.exhausted_dispatch
                        != lane_work_ladder(provider.authority, payload)
                    )
                )
                or (
                    not is_audio
                    and lane.exhausted_dispatch != _ebook_ladder_record(payload, lane)
                )
            ):
                raise ReportValueError("provider exhausted dispatch is inconsistent")
        # A recording-lookup hint (#1257) replays from the asserted lane's
        # own ladder and the item's own runtime, and never names a product
        # the observation already retains.
        for lane in provider.lanes:
            if not lane.recording_lookup_hints:
                continue
            payload = planned.get(lane.identity)
            # Only Audible produces hints; any other authority's is forged.
            if (
                self.audio is None
                or provider.authority != "audible_catalog"
                or payload is None
                or payload.title_basis is not None
            ):
                raise ReportValueError("recording lookup hint provenance is invalid")
            ladder = lane_work_ladder(provider.authority, payload)
            if any(hint.rung not in ladder for hint in lane.recording_lookup_hints) or (
                lane.status is ProviderStatus.CANDIDATES
                # A rule admission follows the whole ladder (#1307), so
                # every rung's hints stand beside it.
                and not _corroborated_lane(lane)
                and (
                    lane.dispatch_lineage not in ladder
                    or any(
                        ladder.index(hint.rung) > ladder.index(lane.dispatch_lineage)
                        for hint in lane.recording_lookup_hints
                    )
                )
            ):
                raise ReportValueError("recording lookup hint rung is inconsistent")
            held = candidate_asins(
                (*provider.candidates, *provider.recording_lookup_candidates)
            )
            if any(hint.asin in held for hint in lane.recording_lookup_hints):
                raise ReportValueError(
                    "recording lookup hint duplicates a retained product"
                )
            # Imported here: the corroboration module imports this one, and
            # it alone owns the tight band (ADR-0064).
            from mechanical_librarian.domain.audiobook_corroboration import (
                CorroborationOutcome,
                local_claim_runtime_seconds,
                runtime_agreement,
            )

            local = local_claim_runtime_seconds(self.local_claims)
            if local is None or any(
                runtime_agreement(
                    local, hint.runtime_seconds, provider_minutes=True
                ).outcome
                is not CorroborationOutcome.CORROBORATED
                for hint in lane.recording_lookup_hints
            ):
                raise ReportValueError(
                    "recording lookup hint is outside the tight band"
                )
        # One asserted lane per provider, so the bound is per observation.
        if (
            sum(len(lane.recording_lookup_hints) for lane in provider.lanes)
            > MAX_RECORDING_LOOKUP_HINTS
        ):
            raise ReportValueError("recording lookup hints exceed their bound")

    def _validate_lane_references(self, is_audio: bool) -> None:
        """Every lane input and comparison names a claim this report holds."""
        known = {value.reference for value in self.local_claims}
        self._validate_companion_lanes(is_audio)
        # A companion claim is a lane input only, never a local claim (#1468),
        # and so is an identifier link's lookup claim (#1477).
        link_claim = None if self.owner_link is None else self.owner_link.lookup.claim
        lane_known = (
            known
            | (
                set()
                if self.companion is None
                else {claim.reference for claim in self.companion.claims}
            )
            | (set() if link_claim is None else {link_claim.reference})
        )
        if any(
            not set(provider.input_references).issubset(lane_known)
            for provider in self.providers
        ):
            raise ReportValueError("provider inputs do not reference local claims")
        if any(
            not set(lane.input_references).issubset(lane_known)
            for provider in self.providers
            for lane in provider.lanes
        ):
            raise ReportValueError("provider lane inputs do not reference local claims")
        provider_claims = tuple(
            claim
            for provider in self.providers
            for candidate in provider.candidates
            for claim in candidate.claims
        )
        if len({claim.reference for claim in provider_claims}) != len(
            provider_claims
        ) or any(
            not {link.local_reference for link in claim.links}.issubset(known)
            for claim in provider_claims
        ):
            raise ReportValueError("provider candidate claim references are invalid")
        if any(
            link.local_reference not in known
            and not _unbound_manifestation_link_allowed(
                self.target,
                provider,
                evidence,
                link,
            )
            for provider in self.providers
            for candidate in (
                *provider.candidates,
                *provider.recording_lookup_candidates,
            )
            for evidence in candidate.evidence
            for link in evidence.links
        ):
            raise ReportValueError(
                "provider evidence comparison references are invalid"
            )
        if any(
            not {link.local_reference for link in claim.links}.issubset(known)
            for provider in self.providers
            for candidate in (
                *provider.recording_lookup_candidates,
                *provider.refused_products,
                *provider.audio_editions,
            )
            for claim in candidate.claims
        ):
            raise ReportValueError("recording lookup claim references are invalid")
        expected: ProviderCandidate | str
        for provider in self.providers:
            for candidate in (
                *provider.candidates,
                *provider.recording_lookup_candidates,
                *provider.refused_products,
                *provider.audio_editions,
            ):
                expected = finalize_candidate_comparisons(
                    candidate,
                    self.local_claims,
                    provider.provider,
                    allow_unbound_manifestation_link=(
                        _target_backed_work_lookup(self.target, provider)
                    ),
                )
                if candidate != expected:
                    raise ReportValueError("provider comparison links are inconsistent")

    def _validate_identity_refused(self) -> None:
        """Read retained refused WORK answers back as their producer kept them.

        Each is finalized against the local claims like a live candidate, the
        records stay inside their byte budget, a lane-less observation keeps
        none, and an untruncated set is one set admission still refuses
        (#1355), so a forged record never reads back as a refusal.
        """
        if _identity_refused_bytes(self.providers) > MAX_IDENTITY_REFUSED_BYTES:
            raise ReportValueError("refused work answers exceed their byte budget")
        for provider in self.providers:
            retained = provider.identity_refused_candidates
            if not retained:
                continue
            if not provider.lanes or any(
                candidate
                != finalize_candidate_comparisons(
                    candidate,
                    self.local_claims,
                    provider.provider,
                    allow_unbound_manifestation_link=(
                        _target_backed_work_lookup(self.target, provider)
                    ),
                )
                for candidate in retained
            ):
                raise ReportValueError("refused work answers are inconsistent")
            if not provider.identity_refused_truncated and (
                _identity_refused_set_admitted(
                    provider, self.target, self.audio is not None
                )
            ):
                raise ReportValueError("refused work answers are admitted")

    def _validate_admission_bases(self, planned: dict[str, WorkLanePayload]) -> None:
        """Replay how each lane kept a recording, lane by lane (#1723).

        A value is that lane's own route: `target` on the asserted WORK lane,
        exactly the payload's title basis on an alternative WORK lane, and on
        an ASIN lane a route that replays against the lane's own queried ASIN.
        A value implies the lane's own copy was corroborated, and a merge only
        ever keeps a superset, so the retained product is a full recording
        with edition marketplace evidence. Completeness is read per product:
        a corroborated recording at an audiobook authority is kept by at least
        one lane that says how.
        """
        # Imported here: the corroboration module imports this one.
        from mechanical_librarian.domain.audiobook_corroboration import (
            asin_lane_admission_basis_replays,
        )

        is_audio = self.audio is not None
        link_claim = None if self.owner_link is None else self.owner_link.lookup.claim
        for provider in self.providers:
            candidates = {value.identity: value for value in provider.candidates}
            for lane in provider.lanes:
                payload = planned.get(lane.identity)
                for member in lane.candidates:
                    value = member.admission_basis
                    candidate = candidates.get(member.edition_identity)
                    alternative_work = (
                        lane.kind is ProviderQueryKind.WORK
                        and payload is not None
                        and payload.title_basis is not None
                        and lane.status is ProviderStatus.CANDIDATES
                    )
                    if value is None:
                        # The alternative lane keeps only its corroborated
                        # recording, so its one product always says how.
                        if alternative_work:
                            raise ReportValueError(
                                "provider admission basis is missing"
                            )
                        continue
                    if (
                        not is_audio
                        or provider.authority not in AUDIOBOOK_PROVIDER_AUTHORITIES
                        or lane.kind
                        not in {ProviderQueryKind.WORK, ProviderQueryKind.ASIN}
                        or lane.status is not ProviderStatus.CANDIDATES
                        or candidate is None
                        or not candidate.claims
                        or identifier_only_candidate(candidate)
                        or not edition_marketplace_evidence(candidate)
                    ):
                        raise ReportValueError("provider admission basis is invalid")
                    if lane.kind is ProviderQueryKind.WORK:
                        expected = (
                            TARGET_ADMISSION_BASIS
                            if payload is None or payload.title_basis is None
                            else payload.title_basis
                        )
                        if value != expected:
                            raise ReportValueError(
                                "provider admission basis does not replay"
                            )
                        continue
                    if not asin_lane_admission_basis_replays(
                        value,
                        lane,
                        candidate,
                        target=self.target,
                        local_claims=self.local_claims,
                        audio=self.audio,
                        providers=self.providers,
                        companion=self.companion,
                        library_languages=self.library_languages,
                        work=report_work_identity_context(self),
                        owner_link_asin=(
                            link_claim.canonical
                            if link_claim is not None
                            and link_claim.kind is ClaimKind.ASIN
                            and link_claim.reference in lane.input_references
                            else None
                        ),
                    ):
                        raise ReportValueError(
                            "provider admission basis does not replay"
                        )
        if not is_audio:
            return
        for provider in self.providers:
            if (
                provider.authority not in AUDIOBOOK_PROVIDER_AUTHORITIES
                or not provider.lanes
            ):
                continue
            for candidate in provider.candidates:
                if (
                    not identifier_only_candidate(candidate)
                    and edition_marketplace_evidence(candidate)
                    and candidate_admission_basis(provider, candidate) is None
                ):
                    raise ReportValueError("provider admission basis is missing")

    def _validate_lane_dispatch(self, planned: dict[str, WorkLanePayload]) -> None:
        """Replay every lane's dispatch record, one rule at a time (#1258).

        Each rule runs over every lane before the next starts, so the first
        rule a report breaks is the one it is refused for.
        """
        lanes = tuple(
            (provider, lane) for provider in self.providers for lane in provider.lanes
        )
        if any(
            (lane.dispatch is None) is (self.audio is not None) for _, lane in lanes
        ):
            raise ReportValueError("provider lane dispatch presence is invalid")
        if self.audio is None:
            return
        # A rule admission stands only where every exact path refused (#1307):
        # every planned alternative lane was asked and ended `no_match`, and
        # no ASIN lane answered with a product, stubs included.
        alternatives = tuple(
            identity
            for identity, payload in planned.items()
            if payload.title_basis is not None
        )
        for provider in self.providers:
            if not any(_corroborated_lane(lane) for lane in provider.lanes):
                continue
            statuses = {lane.identity: lane.status for lane in provider.lanes}
            if any(
                statuses.get(identity) is not ProviderStatus.NO_MATCH
                for identity in alternatives
            ) or any(
                lane.kind is ProviderQueryKind.ASIN
                and lane.status is ProviderStatus.CANDIDATES
                for lane in provider.lanes
            ):
                raise ReportValueError("corroborated admission precedes an exact path")
        for _, lane in lanes:
            lane._validate_dispatch()
        if any(
            cast("ProviderLaneDispatch", lane.dispatch).outcome
            is DispatchOutcome.STARVED
            and not starvation_backed(provider, lane)
            for provider, lane in lanes
        ):
            raise ReportValueError("provider lane starvation is unbacked")
        counted = tuple(
            (provider, lane, cast("ProviderLaneDispatch", lane.dispatch))
            for provider, lane in lanes
            if cast("ProviderLaneDispatch", lane.dispatch).rungs is not None
        )
        if any(
            provider.authority != "audible_catalog"
            or lane.kind is not ProviderQueryKind.WORK
            or lane.identity not in planned
            for provider, lane, _ in counted
        ):
            raise ReportValueError("provider lane rungs provenance is invalid")
        for provider, lane, dispatch in counted:
            payload = planned[lane.identity]
            ladder = lane_work_ladder(provider.authority, payload)
            rungs = cast("int", dispatch.rungs)
            if dispatch.outcome is DispatchOutcome.NOT_DISPATCHED:
                expected = rungs == 0
            elif dispatch.outcome in {DispatchOutcome.EMPTY, DispatchOutcome.REFUSED}:
                expected = rungs == len(lane.exhausted_dispatch)
            elif dispatch.outcome is DispatchOutcome.ADMITTED and _corroborated_lane(
                lane
            ):
                # The rule reads only after the whole ladder was sent (#1307).
                expected = rungs == len(ladder)
            elif dispatch.outcome is DispatchOutcome.ADMITTED:
                # A band-first admission (#1307) replays as the exact path
                # that admitted its one product, so it is recorded as that
                # path stops.
                expected = (
                    lane.dispatch_lineage in ladder
                    and rungs == ladder.index(lane.dispatch_lineage) + 1
                )
            else:
                expected = 1 <= rungs <= len(ladder)
            if not expected:
                raise ReportValueError("provider lane rungs do not replay")
        # Imported here: the corroboration module imports this one, and it
        # alone owns the loose band (ADR-0064).
        from mechanical_librarian.domain.audiobook_corroboration import (
            RUNTIME_BAND_LOOSE_SECONDS,
            local_claim_runtime_seconds,
        )

        local = local_claim_runtime_seconds(self.local_claims)
        misses = tuple(
            (provider, lane, lane.dispatch.near_miss_seconds)
            for provider, lane in lanes
            if lane.dispatch is not None and lane.dispatch.near_miss_seconds is not None
        )
        if any(
            provider.authority != "audible_catalog"
            or (asked := planned.get(lane.identity)) is None
            or asked.title_basis is not None
            or local is None
            for provider, lane, _ in misses
        ):
            raise ReportValueError("provider lane near-miss provenance is invalid")
        if any(abs(value) <= RUNTIME_BAND_LOOSE_SECONDS for _, _, value in misses):
            raise ReportValueError("provider lane near-miss is inside the loose band")
        if any(
            abs(value) > MAX_DURATION_MILLISECONDS // 1000 for _, _, value in misses
        ):
            raise ReportValueError("provider lane near-miss exceeds its bound")

    @classmethod
    def create(
        cls,
        *,
        target: TargetFacts,
        file: FileFacts,
        local_claims: tuple[LocalClaim, ...],
        local_reasons: tuple[str, ...],
        providers: tuple[ProviderObservation, ...],
        field_results: tuple[FieldResult, ...] | None = None,
        identifier_evidence: tuple[IdentifierEvidence, ...] | None = None,
        cover_sources: tuple[CoverSource, ...] = (),
        audio: AudioFacts | None = None,
        companion: CompanionEbook | None = None,
        library_languages: tuple[str, ...] = (),
        cover_recovery: EpubCoverRecovery | None = None,
        owner_link: OwnerLinkFacts | None = None,
        carried_records: tuple[CarriedRecord, ...] = (),
        kindle: KindleHeaderSection | None = None,
    ) -> Self:
        local_status = (
            "candidate"
            if any(value.basis == "opening_matter" for value in local_claims)
            else "no_candidate"
        )
        providers = tuple(
            replace(
                provider,
                recording_lookup_candidates=tuple(
                    finalize_candidate_comparisons(
                        candidate,
                        local_claims,
                        provider.provider,
                        allow_unbound_manifestation_link=(
                            _target_backed_work_lookup(target, provider)
                        ),
                    )
                    for candidate in provider.recording_lookup_candidates
                ),
                refused_products=tuple(
                    finalize_candidate_comparisons(
                        candidate,
                        local_claims,
                        provider.provider,
                        allow_unbound_manifestation_link=(
                            _target_backed_work_lookup(target, provider)
                        ),
                    )
                    for candidate in provider.refused_products
                ),
                audio_editions=tuple(
                    finalize_candidate_comparisons(
                        candidate,
                        local_claims,
                        provider.provider,
                        allow_unbound_manifestation_link=(
                            _target_backed_work_lookup(target, provider)
                        ),
                    )
                    for candidate in provider.audio_editions
                ),
                candidates=tuple(
                    finalize_candidate_comparisons(
                        candidate,
                        local_claims,
                        provider.provider,
                        allow_unbound_manifestation_link=(
                            _target_backed_work_lookup(target, provider)
                        ),
                    )
                    for candidate in provider.candidates
                ),
                identity_refused_candidates=tuple(
                    finalize_candidate_comparisons(
                        candidate,
                        local_claims,
                        provider.provider,
                        allow_unbound_manifestation_link=(
                            _target_backed_work_lookup(target, provider)
                        ),
                    )
                    for candidate in provider.identity_refused_candidates
                ),
            )
            for provider in providers
        )
        providers = _bounded_identity_refused(providers, target, audio is not None)
        results = (
            field_results
            if field_results is not None
            else derive_field_results(local_claims)
        )
        # Retained refused WORK answers are the first thing the report's byte
        # bound takes (#1355), last provider and candidate first, and then a
        # record of what a reading without a byte-order mark adds (#1796):
        # every site that creates a report, a provider-retry successor
        # included, comes here.
        rungs = (audio,) if audio is None else audio_record_rungs(audio)
        for rung in rungs:
            identifiers = (
                identifier_evidence
                if identifier_evidence is not None
                else derive_identifier_evidence(local_claims, providers, target, rung)
            )
            while True:
                data = _report_data(
                    "",
                    target,
                    file,
                    local_claims,
                    local_status,
                    local_reasons,
                    providers,
                    results,
                    identifiers,
                    cover_sources,
                    rung,
                    companion,
                    library_languages,
                    cover_recovery,
                    owner_link,
                    carried_records,
                    kindle,
                )
                data.pop("report_id")
                address = report_content_address(data)
                within = (
                    len(canonical_json({**data, "report_id": address}).encode("utf-8"))
                    <= MAX_REPORT_BYTES
                )
                fewer = None if within else _drop_last_identity_refused(providers)
                if fewer is None:
                    break
                providers = fewer
            if rung is rungs[-1] or within:
                break
        return cls(
            address,
            target,
            file,
            local_claims,
            local_status,
            local_reasons,
            providers,
            results,
            identifiers,
            cover_sources,
            audio=rung,
            companion=companion,
            library_languages=library_languages,
            cover_recovery=cover_recovery,
            owner_link=owner_link,
            carried_records=carried_records,
            kindle=kindle,
        )

    def to_data(self) -> dict[str, object]:
        return self._data(self.field_results)

    def _data(self, field_results: tuple[FieldResult, ...]) -> dict[str, object]:
        return _report_data(
            self.report_id,
            self.target,
            self.file,
            self.local_claims,
            self.local_status,
            self.local_reasons,
            self.providers,
            field_results,
            self.identifier_evidence,
            self.cover_sources,
            self.audio,
            self.companion,
            self.library_languages,
            self.cover_recovery,
            self.owner_link,
            self.carried_records,
            self.kindle,
        )

    def to_json(self) -> str:
        return canonical_json(self.to_data())

    @classmethod
    def from_json(cls, serialized: str) -> MetadataReport:
        try:
            # The size guard encodes the document, so it belongs inside the
            # conversion boundary: an unpaired surrogate makes ``encode`` raise
            # ``UnicodeEncodeError``, and outside this block that escaped as
            # itself and made the declared ``ReportValueError`` contract a
            # half-truth callers could not narrow to.
            if (
                type(serialized) is not str
                or not serialized
                or len(serialized.encode("utf-8")) > MAX_REPORT_BYTES
            ):
                raise ReportValueError("report document is invalid")
            source = json.loads(
                serialized,
                object_pairs_hook=_unique_object,
                parse_constant=_reject_number,
            )
            return _report_from_data(source, serialized)
        except ReportValueError:
            raise
        except (
            KeyError,
            TypeError,
            ValueError,
            UnicodeError,
            RecursionError,
            json.JSONDecodeError,
        ) as error:
            raise ReportValueError("report document is invalid") from error


@dataclass(frozen=True, slots=True)
class RecordingEvidence:
    """The parts of a report that decide whether its recording was admitted.

    Admission reads these and nothing else, so a reader that holds only the
    report's document can decide it as the report does, for a fraction of the
    cost of reading the whole report (#1521).
    """

    target: TargetFacts
    local_claims: tuple[LocalClaim, ...]
    providers: tuple[ProviderObservation, ...]
    audio: AudioFacts | None
    library_languages: tuple[str, ...]
    owner_link: OwnerLinkFacts | None

    @classmethod
    def from_document(cls, root: dict[str, Any], audio: AudioFacts) -> Self:
        """Read the rest from a published document's own members."""
        return cls(
            TargetFacts.from_data(root["target"]),
            tuple(
                _local_claim_from_data(item) for item in _list(root["local"]["claims"])
            ),
            tuple(_provider_from_data(item) for item in _list(root["providers"])),
            audio,
            tuple(_strings(root["library_languages"])),
            owner_link_facts_from_data(root["owner_link"]),
        )


def work_title_from_data(target: dict[str, Any]) -> str:
    """`TargetFacts.work_title`, from a report's `target` member alone."""
    return _work_title(_target_field_from_data(target["fields"][0]))


def provider_supplies_field_evidence(
    report: MetadataReport | RecordingEvidence, observation: ProviderObservation
) -> bool:
    """Whether a report reads this observation as evidence beyond its cover.

    A cover-only authority on an audio report supplies no field value, backing,
    field result, recording fact or running time (#1779). Only the cover
    observer and cover identity read its observation there.
    """
    return (
        report.audio is None
        or observation.authority not in COVER_ONLY_AUDIOBOOK_AUTHORITIES
    )


def field_evidence_providers(
    report: MetadataReport | RecordingEvidence,
) -> tuple[ProviderObservation, ...]:
    """The report's observations that `provider_supplies_field_evidence` admits."""
    return tuple(
        observation
        for observation in report.providers
        if provider_supplies_field_evidence(report, observation)
    )


def derive_field_results(
    local_claims: tuple[LocalClaim, ...],
) -> tuple[FieldResult, ...]:
    """Summarise observed field states without making claims a decision surface."""
    # The results depend only on which states each kind's bases stated.
    return _field_results(_claim_states(local_claims))


def _claim_states(
    local_claims: tuple[LocalClaim, ...],
) -> frozenset[tuple[ClaimKind, str, FieldState]]:
    return frozenset((claim.kind, claim.basis, claim.state) for claim in local_claims)


# As `_field_results`: at most 256 of one fixed set of kinds, a few KB each.
@lru_cache(maxsize=256)
def _field_results_written(
    local_claims: frozenset[tuple[ClaimKind, str, FieldState]],
) -> tuple[list[dict[str, object]], str]:
    """The data and canonical text of what `_field_results` gives. The data is
    shared, so it is only ever compared with."""
    data = [value.to_data() for value in _field_results(local_claims)]
    return data, canonical_json(data)


# Remembered across reports: every part of a result is immutable.
@lru_cache(maxsize=256)
def _field_results(
    local_claims: frozenset[tuple[ClaimKind, str, FieldState]],
) -> tuple[FieldResult, ...]:
    precedence = (
        FieldState.MALFORMED,
        FieldState.OVERSIZED,
        FieldState.UNSUPPORTED,
        FieldState.UNTYPED,
        FieldState.INAPPLICABLE,
        FieldState.VALID,
    )
    states: dict[ClaimKind, set[FieldState]] = {}
    source_states: dict[tuple[ClaimKind, FieldSource], set[FieldState]] = {}
    for kind, basis, state in local_claims:
        states.setdefault(kind, set()).add(state)
        for source, bases in _SOURCE_CLAIM_BASES.items():
            if basis in bases:
                source_states.setdefault((kind, source), set()).add(state)

    def first(found: set[FieldState] | None) -> FieldState:
        return next(
            (state for state in precedence if found and state in found),
            FieldState.ABSENT,
        )

    def source_state(kind: ClaimKind, source: FieldSource) -> FieldState:
        # The ABS-asserted surface carries only the kinds `LocalClaim` admits a
        # `target_metadata` basis for. Reporting every other kind as
        # `unsupported` rather than `absent` keeps "this surface cannot carry
        # the field" distinct from "this surface carried nothing". The reading
        # follows the claims rather than a second list of kinds: a surface that
        # actually stated this field is reported from what it stated. A carried
        # admission (#1316) can only ever carry an ASIN.
        found = source_states.get((kind, source))
        if (
            source is FieldSource.TARGET_METADATA
            and kind is not ClaimKind.TITLE
            and found is None
        ) or (source is FieldSource.PRIOR_ADMISSION and kind is not ClaimKind.ASIN):
            return FieldState.UNSUPPORTED
        return first(found)

    return tuple(
        FieldResult(
            kind,
            first(states.get(kind)),
            tuple(
                FieldSourceResult(source, source_state(kind, source))
                for source in FieldSource
            ),
        )
        for kind in ClaimKind
    )


class _ProviderIdentityFields(TypedDict):
    """The provider attribution keys `IdentifierEvidence` accepts by keyword."""

    provider: str
    candidate_identity: str
    work_identity: str


def recording_association_references(
    local_claims: tuple[LocalClaim, ...],
    providers: tuple[ProviderObservation, ...],
    target: TargetFacts | None,
    audio: AudioFacts | None,
    provider_name: str,
    candidate: ProviderCandidate,
) -> tuple[str, ...]:
    """Bind associated ISBNs to item identity or independent exact work evidence.

    This field-evidence predicate does not widen recording admission. Runtime is
    never an independent work or item-identifier anchor.
    """
    provider = next(
        (
            p
            for p in providers
            if p.provider == provider_name and candidate in p.candidates
        ),
        None,
    )
    if (
        audio is None
        or target is None
        or provider is None
        or provider.authority not in AUDIOBOOK_PROVIDER_AUTHORITIES
        or provider.status is not ProviderStatus.CANDIDATES
    ):
        return ()
    recording = tuple(
        e
        for e in candidate.evidence
        if e.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
        and e.scope is ClaimScope.EDITION
    )
    asins = tuple(
        c
        for c in candidate.claims
        if c.kind is ClaimKind.ASIN
        and c.state is FieldState.VALID
        and canonical_asin(c.value) is not None
    )
    if not recording or len(asins) != 1:
        return ()
    # Item identity binds from an ASIN read off the recording's own embedded
    # tags and from nothing else: not a sidecar, not a path (#1481).
    item = tuple(
        c.reference
        for c in local_claims
        if c.kind is ClaimKind.ASIN
        and c.state is FieldState.VALID
        and c.basis == "embedded_tag"
        and canonical_asin(c.canonical) == asins[0].value
    )
    # A translator the source listed among the authors never vetoes the
    # recording its own embedded ASIN names: that route compares no authors,
    # so a recording matched before the translator became one stays matched
    # (#1878, accepted 2026-12-24).
    if item and not provider_candidate_has_work_identity_veto(candidate, lifted=True):
        return tuple(sorted((*item, asins[0].reference)))
    context = target_work_identity_context(target)
    if context is None:
        return ()
    # A product read as its source listed it compares its listed translator
    # as one more author, as before (#1878).
    as_listed = listed_exact_reading_admission(candidate, *context).admitted
    if provider_candidate_has_work_identity_veto(candidate, lifted=as_listed):
        return ()
    admission = provider_candidate_set_exact_work_identity_admission(
        provider.candidates, *context, audiobook=audio is not None
    )
    if not admission.admitted or candidate not in admission.candidates:
        return ()
    # Exact typed claims consumed by admission; report binds target and media.
    work = tuple(
        c.reference
        for c in candidate.claims
        if c.scope is ClaimScope.WORK
        and c.state is FieldState.VALID
        and (
            c.kind is ClaimKind.TITLE
            or c.kind is ClaimKind.CREATOR
            and c.role in {None, "author"}
            or as_listed
            and c.listed_credit is not None
        )
    )
    return tuple(sorted((asins[0].reference, *work)))


def derive_identifier_evidence(
    local_claims: tuple[LocalClaim, ...],
    providers: tuple[ProviderObservation, ...],
    target: TargetFacts | None = None,
    audio: AudioFacts | None = None,
) -> tuple[IdentifierEvidence, ...]:
    """Classify every ISBN claim without discarding its original evidence."""
    local_isbns = tuple(claim for claim in local_claims if claim.kind is ClaimKind.ISBN)
    provider_isbns = tuple(
        (provider.provider, candidate, claim)
        for provider in providers
        for candidate in provider.candidates
        for claim in candidate.claims
        if claim.kind is ClaimKind.ISBN
    )
    local_families = {
        claim.reference: isbn_family(claim.canonical)
        for claim in local_isbns
        if claim.state is FieldState.VALID and claim.canonical is not None
    }
    provider_families = {
        claim.reference: isbn_family(claim.value)
        for _, _, claim in provider_isbns
        if claim.state is FieldState.VALID and claim.value is not None
    }

    family_sources: dict[str, set[str]] = {}
    family_local_claims: dict[str, list[LocalClaim]] = {}
    claim: LocalClaim | ProviderClaim
    related: tuple[str, ...] | list[str]
    for claim in local_isbns:
        family = local_families.get(claim.reference)
        if family is None:
            continue
        family_sources.setdefault(family, set()).add(claim.basis)
        family_local_claims.setdefault(family, []).append(claim)

    local_acceptance: dict[str, IdentifierEvidenceBasis] = {}
    for family, claims in family_local_claims.items():
        for claim in claims:
            if claim.applicability == "ebook" and claim.applicability_basis == "ebook":
                local_acceptance[claim.reference] = (
                    IdentifierEvidenceBasis.EXPLICIT_EBOOK
                )
        if family_sources[family] >= {"package_metadata", "opening_matter"} and all(
            claim.applicability == "unknown"
            and claim.applicability_basis == "unlabelled"
            for claim in claims
        ):
            for claim in claims:
                local_acceptance[claim.reference] = (
                    IdentifierEvidenceBasis.LOCAL_SOURCE_AGREEMENT
                )

    accepted_local_references = {
        family: [
            claim.reference for claim in claims if claim.reference in local_acceptance
        ]
        for family, claims in family_local_claims.items()
    }
    accepted_local_families = {
        family for family, references in accepted_local_references.items() if references
    }

    accepted_family_works: dict[tuple[str, str], dict[str, list[str]]] = {}
    for provider, candidate, claim in provider_isbns:
        family = provider_families.get(claim.reference)
        if (
            family in accepted_local_families
            and candidate.work_identity != "unresolved"
        ):
            accepted_family_works.setdefault((provider, family), {}).setdefault(
                candidate.work_identity, []
            ).append(claim.reference)

    accepted_works: dict[str, set[str]] = {}
    provider_work_anchor_references: dict[tuple[str, str], list[str]] = {}
    for (provider, _), work_references in accepted_family_works.items():
        if len(work_references) != 1:
            continue
        work_identity, references = next(iter(work_references.items()))
        accepted_works.setdefault(provider, set()).add(work_identity)
        provider_work_anchor_references.setdefault(
            (provider, work_identity), []
        ).extend(references)

    provider_by_family: dict[
        str, list[tuple[str, ProviderCandidate, ProviderClaim]]
    ] = {}
    for provider, candidate, claim in provider_isbns:
        family = provider_families.get(claim.reference)
        if family is not None:
            provider_by_family.setdefault(family, []).append(
                (provider, candidate, claim)
            )

    evidence: list[IdentifierEvidence] = []
    for claim in local_isbns:
        family = local_families.get(claim.reference)
        if family is None:
            evidence.append(
                IdentifierEvidence(
                    claim.reference,
                    IdentifierRelation.INVALID,
                    IdentifierEvidenceBasis.INVALID_IDENTIFIER,
                )
            )
            continue
        acceptance_basis = local_acceptance.get(claim.reference)
        if acceptance_basis is not None:
            related = tuple(
                sorted(
                    other.reference
                    for other in family_local_claims[family]
                    if other.reference in local_acceptance
                    and other.reference != claim.reference
                    and other.basis != claim.basis
                )
            )
            evidence.append(
                IdentifierEvidence(
                    claim.reference,
                    IdentifierRelation.ACCEPTED,
                    acceptance_basis,
                    related,
                )
            )
            continue
        matching = provider_by_family.get(family, [])
        associated = [
            provider_claim.reference
            for provider, candidate, provider_claim in matching
            if candidate.work_identity in accepted_works.get(provider, set())
        ]
        if associated:
            evidence.append(
                IdentifierEvidence(
                    claim.reference,
                    IdentifierRelation.ASSOCIATED,
                    IdentifierEvidenceBasis.PROVIDER_WORK_IDENTITY,
                    tuple(sorted(associated)),
                )
            )
        elif any(accepted_works.get(provider) for provider, _, _ in matching):
            evidence.append(
                IdentifierEvidence(
                    claim.reference,
                    IdentifierRelation.UNRELATED,
                    IdentifierEvidenceBasis.PROVIDER_OTHER_WORK,
                    tuple(sorted(item.reference for _, _, item in matching)),
                )
            )
        else:
            evidence.append(
                IdentifierEvidence(
                    claim.reference,
                    IdentifierRelation.UNRESOLVED,
                    IdentifierEvidenceBasis.INSUFFICIENT_CONTEXT,
                )
            )

    for provider, candidate, claim in provider_isbns:
        family = provider_families.get(claim.reference)
        identity: _ProviderIdentityFields = {
            "provider": provider,
            "candidate_identity": candidate.identity,
            "work_identity": candidate.work_identity,
        }
        if family is None:
            evidence.append(
                IdentifierEvidence(
                    claim.reference,
                    IdentifierRelation.INVALID,
                    IdentifierEvidenceBasis.INVALID_IDENTIFIER,
                    **identity,
                )
            )
        elif claim.applicability == "unknown" and (
            recording_references := recording_association_references(
                local_claims, providers, target, audio, provider, candidate
            )
        ):
            evidence.append(
                IdentifierEvidence(
                    claim.reference,
                    IdentifierRelation.RECORDING_ASSOCIATED,
                    IdentifierEvidenceBasis.RECORDING_ASSOCIATED,
                    recording_references,
                    **identity,
                )
            )
        elif family in accepted_local_families:
            if claim.applicability == "ebook":
                evidence.append(
                    IdentifierEvidence(
                        claim.reference,
                        IdentifierRelation.ACCEPTED,
                        IdentifierEvidenceBasis.PROVIDER_IDENTIFIER_AGREEMENT,
                        tuple(sorted(accepted_local_references[family])),
                        **identity,
                    )
                )
            else:
                evidence.append(
                    IdentifierEvidence(
                        claim.reference,
                        IdentifierRelation.ASSOCIATED,
                        IdentifierEvidenceBasis.PROVIDER_WORK_IDENTITY,
                        tuple(sorted(accepted_local_references[family])),
                        **identity,
                    )
                )
        elif candidate.work_identity in accepted_works.get(provider, set()):
            related = provider_work_anchor_references.get(
                (provider, candidate.work_identity), []
            )
            evidence.append(
                IdentifierEvidence(
                    claim.reference,
                    IdentifierRelation.ASSOCIATED,
                    IdentifierEvidenceBasis.PROVIDER_WORK_IDENTITY,
                    tuple(sorted(related)),
                    **identity,
                )
            )
        elif accepted_works.get(provider):
            related = [
                reference
                for work in accepted_works[provider]
                for reference in provider_work_anchor_references[(provider, work)]
            ]
            evidence.append(
                IdentifierEvidence(
                    claim.reference,
                    IdentifierRelation.UNRELATED,
                    IdentifierEvidenceBasis.PROVIDER_OTHER_WORK,
                    tuple(sorted(related)),
                    **identity,
                )
            )
        else:
            evidence.append(
                IdentifierEvidence(
                    claim.reference,
                    IdentifierRelation.UNRESOLVED,
                    IdentifierEvidenceBasis.INSUFFICIENT_CONTEXT,
                    **identity,
                )
            )
    return tuple(evidence)


def isbn_family(value: str | None) -> str | None:
    if value is None:
        return None
    compact = _comparison_value(ClaimKind.ISBN, value)
    if _valid_isbn(compact, "valid_isbn_13"):
        return compact
    if not _valid_isbn(compact, "valid_isbn_10"):
        return None
    stem = "978" + compact[:9]
    checksum = (
        10
        - sum(
            (1 if index % 2 == 0 else 3) * int(character)
            for index, character in enumerate(stem)
        )
        % 10
    ) % 10
    return stem + str(checksum)


def canonical_asin(value: str | None) -> str | None:
    """Return one canonical ASIN, or ``None`` when the value is not one.

    Ten upper-case ASCII alphanumerics and nothing else. ADR-0061 admits
    ISBN-10-shaped ASINs without a prefix filter, so this deliberately does not
    look for ``B0``: on the reference library 17 of 103 known ASINs are shaped
    that way and every one of them is a genuine audiobook identifier.
    """
    if type(value) is not str:
        return None
    upper = value.strip().upper()
    return upper if _CANONICAL_ASIN.fullmatch(upper) is not None else None


def candidate_asins(candidates: tuple[ProviderCandidate, ...]) -> frozenset[str]:
    """Return the canonical ASINs these candidates' valid ASIN claims state."""
    return frozenset(
        value
        for candidate in candidates
        for claim in candidate.claims
        if claim.kind is ClaimKind.ASIN
        and claim.state is FieldState.VALID
        and (value := canonical_asin(claim.value)) is not None
    )


def _provider_reference_data(
    provider: str,
    candidate: str,
    kind: ClaimKind,
    value: str | None,
    state: FieldState,
    scope: ClaimScope,
    applicability: str,
    role: str | None,
    raw_order: int,
    date_event: DateEvent | None,
    date_precision: DatePrecision | None,
    date_lexical: str | None,
    date_confidence: DateLinkConfidence | None,
) -> dict[str, object]:
    return {
        "applicability": applicability,
        "candidate": candidate,
        "kind": kind.value,
        "provider": provider,
        "raw_order": raw_order,
        "role": role,
        "scope": scope.value,
        "state": state.value,
        "value": value,
        "date_event": None if date_event is None else date_event.value,
        "date_precision": None if date_precision is None else date_precision.value,
        "date_lexical": date_lexical,
        "date_confidence": (None if date_confidence is None else date_confidence.value),
    }


def claim_scope(
    kind: ClaimKind,
    date_event: DateEvent | None = None,
) -> ClaimScope:
    if type(kind) is not ClaimKind:
        raise ReportValueError("claim kind is invalid")
    if date_event is not None and type(date_event) is not DateEvent:
        raise ReportValueError("date event is invalid")
    if kind is ClaimKind.DATE_EVENT and date_event in {
        DateEvent.WORK_FIRST_PUBLICATION,
        DateEvent.CREATION,
    }:
        return ClaimScope.WORK
    return (
        ClaimScope.EDITION
        if kind
        in {
            ClaimKind.ISBN,
            ClaimKind.ASIN,
            ClaimKind.PUBLICATION_DATE,
            ClaimKind.DATE_EVENT,
            ClaimKind.CONTEXTUAL_CREDIT,
            ClaimKind.PUBLISHER,
            ClaimKind.IMPRINT,
            ClaimKind.LANGUAGE,
            # A running time and a performance treatment are properties of one
            # recorded manifestation, never of the work it renders.
            ClaimKind.DURATION,
            ClaimKind.PERFORMANCE_TYPE,
            ClaimKind.ADULT_PRODUCT,
        }
        else ClaimScope.WORK
    )


def publication_date_relation(
    *,
    left_value: str,
    left_event: DateEvent,
    left_precision: DatePrecision,
    right_value: str,
    right_event: DateEvent,
    right_precision: DatePrecision,
    manifestation_compatible: bool = True,
) -> tuple[PublicationDateRelation, DatePrecision | None]:
    """Compare two typed dates without manufacturing missing precision."""
    if (
        left_event is not DateEvent.MANIFESTATION_PUBLICATION
        or right_event is not DateEvent.MANIFESTATION_PUBLICATION
    ):
        return PublicationDateRelation.EVENT_INCOMPATIBLE, None
    if not manifestation_compatible:
        return PublicationDateRelation.MANIFESTATION_INCOMPATIBLE, None
    left = _date_components(left_value, left_precision)
    right = _date_components(right_value, right_precision)
    if left_precision is DatePrecision.TIMESTAMP:
        _comparison_value(ClaimKind.PUBLICATION_DATE, left_value)
    if right_precision is DatePrecision.TIMESTAMP:
        _comparison_value(ClaimKind.PUBLICATION_DATE, right_value)
    shared: DatePrecision | None = None
    if left[0] == right[0]:
        shared = DatePrecision.YEAR
        if len(left) >= 2 and len(right) >= 2 and left[1] == right[1]:
            shared = DatePrecision.MONTH
            if len(left) >= 3 and len(right) >= 3 and left[2] == right[2]:
                shared = DatePrecision.DAY
    minimum = min(len(left), len(right))
    compatible = left[:minimum] == right[:minimum]
    if not compatible:
        return PublicationDateRelation.FINER_CONFLICT, shared
    if len(left) == len(right):
        return PublicationDateRelation.EXACT, shared
    if shared is DatePrecision.MONTH:
        return PublicationDateRelation.MONTH_COMPATIBLE, shared
    if shared is DatePrecision.YEAR:
        return PublicationDateRelation.YEAR_COMPATIBLE, shared
    return PublicationDateRelation.FINER_CONFLICT, shared


def _date_components(value: str, precision: DatePrecision) -> tuple[str, ...]:
    normalized, actual = normalize_date_value(value)
    if actual is not precision:
        raise ReportValueError("date precision is inconsistent")
    if precision is DatePrecision.YEAR:
        return (normalized[:4],)
    if precision is DatePrecision.MONTH:
        return (normalized[:4], normalized[5:7])
    return (normalized[:4], normalized[5:7], normalized[8:10])


def _date_comparison_link(
    local_reference: str | None,
    relation: PublicationDateRelation,
    shared_precision: DatePrecision | None,
) -> ComparisonLink:
    if relation in {
        PublicationDateRelation.EXACT,
        PublicationDateRelation.MONTH_COMPATIBLE,
        PublicationDateRelation.YEAR_COMPATIBLE,
    }:
        outcome = Comparison.AGREEMENT
        method = (
            ComparisonMethod.EXACT
            if relation is PublicationDateRelation.EXACT
            else ComparisonMethod.DATE_PRECISION_COMPATIBILITY
        )
    elif relation is PublicationDateRelation.FINER_CONFLICT:
        outcome = Comparison.DISAGREEMENT
        method = ComparisonMethod.NONE
    else:
        outcome = Comparison.NOT_COMPARABLE
        method = ComparisonMethod.NONE
    return ComparisonLink(
        local_reference,
        outcome,
        method,
        relation,
        shared_precision,
    )


def _publication_date_links(
    *,
    value: str,
    event: DateEvent,
    precision: DatePrecision,
    local: tuple[LocalClaim, ...],
    manifestation_compatible: bool,
    allow_unbound_manifestation_link: bool = False,
) -> tuple[ComparisonLink, ...]:
    links: list[ComparisonLink] = []
    for claim in local:
        if (
            claim.kind not in {ClaimKind.PUBLICATION_DATE, ClaimKind.DATE_EVENT}
            or claim.state is not FieldState.VALID
            or claim.canonical is None
            or type(claim.date_event) is not DateEvent
            or type(claim.date_precision) is not DatePrecision
            or not publication_date_is_voting(claim.observed, claim.date_precision)
        ):
            continue
        relation, shared = publication_date_relation(
            left_value=value,
            left_event=event,
            left_precision=precision,
            right_value=claim.canonical,
            right_event=claim.date_event,
            right_precision=claim.date_precision,
            manifestation_compatible=manifestation_compatible,
        )
        links.append(_date_comparison_link(claim.reference, relation, shared))
    if not links and (
        event is not DateEvent.MANIFESTATION_PUBLICATION or not manifestation_compatible
    ):
        relation = (
            PublicationDateRelation.EVENT_INCOMPATIBLE
            if event is not DateEvent.MANIFESTATION_PUBLICATION
            else PublicationDateRelation.MANIFESTATION_INCOMPATIBLE
        )
        anchors = tuple(
            claim
            for claim in local
            if claim.kind is ClaimKind.ISBN
            and claim.state is FieldState.VALID
            and claim.canonical is not None
            and claim.applicability in {"ebook", "unknown"}
        )
        if not anchors:
            anchors = tuple(
                claim
                for claim in local
                if claim.kind in {ClaimKind.TITLE, ClaimKind.CREATOR}
                and claim.state is FieldState.VALID
                and claim.canonical is not None
            )
        if anchors:
            links.extend(
                _date_comparison_link(claim.reference, relation, None)
                for claim in anchors
            )
        elif (
            allow_unbound_manifestation_link
            and relation is PublicationDateRelation.MANIFESTATION_INCOMPATIBLE
        ):
            links.append(_date_comparison_link(None, relation, None))
    return tuple(
        sorted(
            links,
            key=lambda link: _comparison_reference_sort_key(link.local_reference),
        )
    )


def comparison_links(
    provider: ProviderClaim, local: tuple[LocalClaim, ...]
) -> tuple[ComparisonLink, ...]:
    """Compute one immutable comparison outcome for each same-kind local claim."""
    if provider.kind is ClaimKind.PUBLICATION_DATE:
        if (
            provider.state is not FieldState.VALID
            or provider.value is None
            or type(provider.date_event) is not DateEvent
            or type(provider.date_precision) is not DatePrecision
        ):
            return ()
        return _publication_date_links(
            value=provider.value,
            event=provider.date_event,
            precision=provider.date_precision,
            local=local,
            manifestation_compatible=True,
        )
    links: list[ComparisonLink] = []
    for claim in local:
        if claim.kind is not provider.kind:
            continue
        if (
            provider.state is not FieldState.VALID
            or provider.value is None
            or claim.state is not FieldState.VALID
            or claim.canonical is None
            or claim.scope is not provider.scope
            or claim.applicability != provider.applicability
            or claim.role != provider.role
        ):
            outcome = Comparison.NOT_COMPARABLE
            method = ComparisonMethod.NONE
        elif (
            method := _comparison_method(
                provider.kind,
                provider.value,
                # A book file's title is compared as it reads, without its
                # soft hyphens (#2522).
                claim.observed.replace(SOFT_HYPHEN, "")
                if claim.kind in {ClaimKind.TITLE, ClaimKind.SUBTITLE}
                and claim.basis in _FILE_TITLE_BASES
                else claim.observed,
            )
        ) is not ComparisonMethod.NONE:
            outcome = Comparison.AGREEMENT
        elif provider.kind in {ClaimKind.ISBN, ClaimKind.ASIN}:
            outcome = Comparison.INCOMPATIBLE
            method = ComparisonMethod.NONE
        else:
            outcome = Comparison.DISAGREEMENT
            method = ComparisonMethod.NONE
        links.append(ComparisonLink(claim.reference, outcome, method))
    # Every link here was built from a local claim reference, so no link in this
    # list carries the unbound `local_reference is None` form.
    return tuple(sorted(links, key=lambda link: cast("str", link.local_reference)))


_NO_BREAK_SPACE = ord("\u00a0")
_TYPOGRAPHIC_TRANSLATION = str.maketrans(
    {
        "\u00a0": " ",
        "\u2013": "-",
        "\u2014": "-",
    }
)
# A listing that leaves one fold out splits this table (#1522): the no-break
# space belongs to spacing, the rest to quotation marks and dashes.
_TYPOGRAPHIC_SPACED_TRANSLATION = {
    character: mapped
    for character, mapped in _TYPOGRAPHIC_TRANSLATION.items()
    if character != _NO_BREAK_SPACE
}
_NO_BREAK_SPACE_TRANSLATION = {
    _NO_BREAK_SPACE: _TYPOGRAPHIC_TRANSLATION[_NO_BREAK_SPACE]
}
_NAME_SUFFIX = re.compile(
    r"^(?:jr|sr|i{2,3}|iv|v|esq|mbe|obe|cbe|kbe|qc|kc|ph\.?d|m\.?d|dphil|dsc)$",
    re.IGNORECASE,
)
_ORGANIZATION_MARKER = re.compile(
    r"\b(?:association|committee|company|corporation|foundation|group|inc\.?|"
    r"house|institute|librar(?:y|ies)|ltd\.?|llc|media|orchestra|press|"
    r"productions?|publishing|records|society|studios?|team|university)\b",
    re.IGNORECASE,
)
_AMBIGUOUS_NAME_JOIN = re.compile(r"(?:\s(?:and|&)\s|[;/])", re.IGNORECASE)
_METHOD_STRENGTH = {
    ComparisonMethod.EXACT: 0,
    ComparisonMethod.CLOSED_FIELD_NORMALIZATION: 1,
    ComparisonMethod.UNICODE_CASE_WHITESPACE: 1,
    ComparisonMethod.TYPOGRAPHIC_PUNCTUATION: 2,
    ComparisonMethod.CONSERVATIVE_COMMA_INVERSION: 3,
    ComparisonMethod.STRUCTURAL_IDENTITY_BINDING: 4,
    ComparisonMethod.DATE_PRECISION_COMPATIBILITY: 5,
    ComparisonMethod.DURATION_BAND_AGREEMENT: 6,
}
_PRINT_FORMAT_CONTRADICTIONS = frozenset(
    {
        "board book",
        "hardback",
        "hardcover",
        "library binding",
        "mass market paperback",
        "paperback",
        "print",
        "print book",
        "softback",
        "softcover",
    }
)


def manifestation_publication_compatible(
    candidate: ProviderCandidate,
    local: tuple[LocalClaim, ...],
) -> bool:
    """Bind dates through an ISBN family or retained recording admission.

    Audiobook adapters initially retain the source's typed release statement.
    Application admission removes both its date and marketplace when recording
    support is insufficient; this predicate does not establish ISBN format.
    """
    if any(
        evidence.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
        and evidence.scope is ClaimScope.EDITION
        for evidence in candidate.evidence
    ) and any(
        claim.kind is ClaimKind.ASIN
        and claim.state is FieldState.VALID
        and canonical_asin(claim.value) is not None
        for claim in candidate.claims
    ):
        return True
    if not _manifestation_isbn_families_intersect(candidate, local):
        return False
    return _manifestation_publication_consistent(candidate)


def manifestation_publication_contradicted(
    candidate: ProviderCandidate,
    local: tuple[LocalClaim, ...],
) -> bool:
    """Whether a manifestation sharing the local ISBN family contradicts it.

    This is `manifestation_publication_compatible` without its ISBN-family
    gate: a record whose ISBN merely differs from, or is absent beside, the
    local one is not contradicted, because another edition of the same work
    states another ISBN (#1355, S6; ADR-0096).
    """
    return _manifestation_isbn_families_intersect(
        candidate, local
    ) and not _manifestation_publication_consistent(candidate)


def _manifestation_isbn_families_intersect(
    candidate: ProviderCandidate,
    local: tuple[LocalClaim, ...],
) -> bool:
    local_families = {
        family
        for claim in local
        if claim.kind is ClaimKind.ISBN
        and claim.state is FieldState.VALID
        and claim.canonical is not None
        and claim.applicability in {"ebook", "unknown"}
        and (family := isbn_family(claim.canonical)) is not None
    }
    provider_families = {
        family
        for claim in candidate.claims
        if claim.kind is ClaimKind.ISBN
        and claim.state is FieldState.VALID
        and claim.value is not None
        and claim.scope is ClaimScope.EDITION
        and claim.applicability in {"ebook", "unknown"}
        and (family := isbn_family(claim.value)) is not None
    }
    return bool(local_families.intersection(provider_families))


def _manifestation_publication_consistent(candidate: ProviderCandidate) -> bool:
    if any(
        evidence.kind is ProviderEvidenceKind.PHYSICAL_FORMAT
        and evidence.scope is ClaimScope.EDITION
        and title_key(evidence.value) in _PRINT_FORMAT_CONTRADICTIONS
        for evidence in candidate.evidence
    ):
        return False
    if any(
        evidence.kind is ProviderEvidenceKind.EDITION_WORK_RELATION_CONTRADICTION
        for evidence in candidate.evidence
    ):
        return False
    return not any(
        evidence.kind is ProviderEvidenceKind.EDITION_WORK_RELATION
        and evidence.scope is ClaimScope.EDITION
        and evidence.value != candidate.work_identity
        for evidence in candidate.evidence
    )


def finalize_candidate_comparisons(
    candidate: ProviderCandidate,
    local: tuple[LocalClaim, ...],
    provider: str | None = None,
    *,
    allow_unbound_manifestation_link: bool = False,
) -> ProviderCandidate:
    """Finalize candidate-aware links and safely bind publication observations."""
    compatible = manifestation_publication_compatible(candidate, local)
    retained_claims = [
        claim
        for claim in candidate.claims
        if claim.kind is not ClaimKind.PUBLICATION_DATE
    ]
    evidence = list(candidate.evidence)
    next_source_ordinal = (
        max((value.source_ordinal for value in evidence), default=-1) + 1
    )
    for claim in candidate.claims:
        if claim.kind is not ClaimKind.PUBLICATION_DATE:
            continue
        if (
            claim.scope is ClaimScope.WORK
            and claim.date_event is DateEvent.WORK_FIRST_PUBLICATION
        ):
            retained_claims.append(claim)
            continue
        if claim.state is not FieldState.VALID:
            retained_claims.append(claim)
            continue
        if (
            compatible
            and claim.value is not None
            and type(claim.date_event) is DateEvent
            and type(claim.date_precision) is DatePrecision
            and type(claim.date_lexical) is str
            and publication_date_is_voting(claim.date_lexical, claim.date_precision)
        ):
            retained_claims.append(claim)
            continue
        if claim.date_lexical is not None:
            evidence.append(
                ProviderEvidence(
                    ProviderEvidenceKind.PUBLICATION_DATE_TEXT,
                    claim.date_lexical,
                    ClaimScope.EDITION,
                    date_event=DateEvent.MANIFESTATION_PUBLICATION,
                    date_precision=claim.date_precision,
                    date_confidence=DateLinkConfidence.UNRESOLVED,
                    source_ordinal=next_source_ordinal,
                )
            )
            next_source_ordinal += 1

    promoted_evidence: list[ProviderEvidence] = []
    for value in evidence:
        if (
            value.kind is ProviderEvidenceKind.PUBLICATION_DATE_TEXT
            and value.date_normalized is not None
            and type(value.date_precision) is DatePrecision
            and compatible
            and provider is not None
            and publication_date_is_voting(value.value, value.date_precision)
        ):
            retained_claims.append(
                ProviderClaim.create(
                    provider=provider,
                    candidate=candidate.identity,
                    kind=ClaimKind.PUBLICATION_DATE,
                    value=value.date_normalized,
                    state=FieldState.VALID,
                    scope=ClaimScope.EDITION,
                    applicability="not_applicable",
                    raw_order=max(
                        (claim.raw_order for claim in retained_claims),
                        default=-1,
                    )
                    + 1,
                    date_event=DateEvent.MANIFESTATION_PUBLICATION,
                    date_precision=value.date_precision,
                    date_lexical=value.value,
                    date_confidence=DateLinkConfidence.EXPLICIT,
                )
            )
            continue
        if (
            value.kind is ProviderEvidenceKind.PUBLICATION_DATE_TEXT
            and value.date_normalized is not None
        ):
            value = replace(
                value,
                date_event=DateEvent.MANIFESTATION_PUBLICATION,
                date_confidence=DateLinkConfidence.UNRESOLVED,
            )
        if (
            value.date_normalized is not None
            and type(value.date_event) is DateEvent
            and type(value.date_precision) is DatePrecision
        ):
            value = replace(
                value,
                links=_publication_date_links(
                    value=value.date_normalized,
                    event=value.date_event,
                    precision=value.date_precision,
                    local=(
                        local
                        if publication_date_is_voting(value.value, value.date_precision)
                        else tuple(
                            claim
                            for claim in local
                            if claim.kind
                            not in {
                                ClaimKind.PUBLICATION_DATE,
                                ClaimKind.DATE_EVENT,
                            }
                        )
                    ),
                    manifestation_compatible=(
                        compatible
                        if value.kind is ProviderEvidenceKind.PUBLICATION_DATE_TEXT
                        else True
                    ),
                    allow_unbound_manifestation_link=(
                        allow_unbound_manifestation_link
                        and value.kind is ProviderEvidenceKind.PUBLICATION_DATE_TEXT
                    ),
                ),
            )
        elif value.links:
            value = replace(value, links=())
        promoted_evidence.append(value)

    provisional = replace(
        candidate,
        claims=tuple(sorted(retained_claims, key=lambda value: value.raw_order)),
        evidence=tuple(
            sorted(
                promoted_evidence,
                key=lambda value: (
                    value.scope.value,
                    value.kind.value,
                    value.value,
                    value.role or "",
                    ("" if value.date_event is None else value.date_event.value),
                    (
                        ""
                        if value.date_precision is None
                        else value.date_precision.value
                    ),
                    value.date_normalized or "",
                    value.taxonomy_type or "",
                    (
                        ""
                        if value.date_confidence is None
                        else value.date_confidence.value
                    ),
                    value.source_ordinal,
                ),
            )
        ),
    )
    claims = tuple(
        replace(
            claim,
            links=(
                _creator_comparison_links(provisional, claim, local)
                if claim.kind is ClaimKind.CREATOR
                else comparison_links(claim, local)
            ),
        )
        for claim in provisional.claims
    )
    return replace(provisional, claims=claims)


def _creator_comparison_links(
    candidate: ProviderCandidate,
    provider: ProviderClaim,
    local: tuple[LocalClaim, ...],
) -> tuple[ComparisonLink, ...]:
    compatible_provider = tuple(
        claim
        for claim in candidate.claims
        if claim.kind is ClaimKind.CREATOR
        and claim.scope is provider.scope
        and claim.role == provider.role
    )
    local_groups: dict[tuple[str, ClaimScope, str | None], list[LocalClaim]] = {}
    for claim in local:
        if claim.kind is ClaimKind.CREATOR:
            local_groups.setdefault((claim.basis, claim.scope, claim.role), []).append(
                claim
            )
    agreements: dict[str, ComparisonMethod] = {}
    if (
        provider.role == "author"
        and compatible_provider
        and all(
            claim.state is FieldState.VALID and claim.value is not None
            for claim in compatible_provider
        )
    ):
        provider_values = tuple(
            claim.value for claim in compatible_provider if claim.value is not None
        )
        for (_, scope, role), group in local_groups.items():
            if (
                scope is not provider.scope
                or role != provider.role
                or not group
                or any(
                    claim.state is not FieldState.VALID
                    or claim.canonical is None
                    or claim.applicability != provider.applicability
                    for claim in group
                )
            ):
                continue
            local_values = tuple(
                claim.observed for claim in group if claim.canonical is not None
            )
            complete_bindings = complete_creator_identity_bindings(
                candidate, compatible_provider
            )
            if complete_bindings is not None:
                bound_matches = _bound_creator_sequence_match(
                    candidate,
                    compatible_provider,
                    local_values,
                )
                bound_match = bound_matches.get(provider.reference)
                if bound_match is not None:
                    local_index, method = bound_match
                    agreements[group[local_index].reference] = method
            else:
                methods = creator_sequence_methods(provider_values, local_values)
                if methods:
                    provider_index = compatible_provider.index(provider)
                    agreements[group[provider_index].reference] = methods[
                        provider_index
                    ]

    links: list[ComparisonLink] = []
    for claim in local:
        if claim.kind is not ClaimKind.CREATOR:
            continue
        method = agreements.get(claim.reference, ComparisonMethod.NONE)
        if method is not ComparisonMethod.NONE:
            outcome = Comparison.AGREEMENT
        elif (
            provider.state is not FieldState.VALID
            or provider.value is None
            or claim.state is not FieldState.VALID
            or claim.canonical is None
            or claim.scope is not provider.scope
            or claim.applicability != provider.applicability
            or claim.role != provider.role
        ):
            outcome = Comparison.NOT_COMPARABLE
        else:
            outcome = Comparison.DISAGREEMENT
        links.append(ComparisonLink(claim.reference, outcome, method))
    # Every link here was built from a local claim reference, so no link in this
    # list carries the unbound `local_reference is None` form.
    return tuple(sorted(links, key=lambda link: cast("str", link.local_reference)))


def _bound_creator_sequence_match(
    candidate: ProviderCandidate,
    provider_claims: tuple[ProviderClaim, ...],
    local_values: tuple[str, ...],
) -> dict[str, tuple[int, ComparisonMethod]]:
    claims_by_reference = {claim.reference: claim for claim in provider_claims}
    bindings = complete_creator_identity_bindings(candidate, provider_claims)
    if bindings is None:
        return {}
    ordered_identities: list[str] = []
    aliases: dict[str, list[ProviderClaim]] = {}
    for binding in bindings:
        claim = claims_by_reference[binding.claim_reference]
        if (
            binding.scope is not claim.scope
            or binding.role != claim.role
            or claim.value is None
        ):
            return {}
        if binding.identity not in aliases:
            ordered_identities.append(binding.identity)
            aliases[binding.identity] = []
        aliases[binding.identity].append(claim)
    if len(ordered_identities) != len(local_values):
        return {}
    if _has_creator_duplicates(local_values):
        return {}
    if any(
        len(claims)
        != len(
            {
                creator_comparison_key(claim.value)
                for claim in claims
                if claim.value is not None
            }
        )
        for claims in aliases.values()
    ):
        return {}
    identities_by_value: dict[str, str] = {}
    for identity, claims in aliases.items():
        for claim in claims:
            if claim.value is None:
                return {}
            key = creator_comparison_key(claim.value)
            owner = identities_by_value.setdefault(key, identity)
            if owner != identity:
                return {}
    matches: dict[str, tuple[int, ComparisonMethod]] = {}
    for local_index, (identity, local_value) in enumerate(
        zip(ordered_identities, local_values, strict=True)
    ):
        alias_methods = {
            claim.reference: _comparison_method(
                ClaimKind.CREATOR,
                claim.value,
                local_value,
                allow_comma_inversion=len(local_values) == 1,
            )
            for claim in aliases[identity]
            if claim.value is not None
        }
        if not any(
            method is not ComparisonMethod.NONE for method in alias_methods.values()
        ):
            return {}
        matches.update(
            {
                reference: (
                    local_index,
                    method
                    if method is not ComparisonMethod.NONE
                    else ComparisonMethod.STRUCTURAL_IDENTITY_BINDING,
                )
                for reference, method in alias_methods.items()
            }
        )
    return matches


def complete_creator_identity_bindings(
    candidate: ProviderCandidate,
    claims: tuple[ProviderClaim, ...],
) -> tuple[ProviderIdentityBinding, ...] | None:
    """Return authoritative bindings only for one completely covered claim set."""
    if not claims:
        return None
    bindings = tuple(
        sorted(
            (
                binding
                for binding in candidate.identity_bindings
                if binding.scope is claims[0].scope and binding.role == claims[0].role
            ),
            key=lambda binding: (
                binding.source_ordinal,
                binding.identity,
                binding.claim_reference,
            ),
        )
    )
    if len(bindings) != len(claims) or {
        binding.claim_reference for binding in bindings
    } != {claim.reference for claim in claims}:
        return None
    return bindings


def creator_sequence_methods(
    provider_values: tuple[str, ...],
    local_values: tuple[str, ...],
) -> tuple[ComparisonMethod, ...]:
    """Compare complete ordered creators through the closed lexical vocabulary."""
    if (
        len(provider_values) != len(local_values)
        or not provider_values
        or _has_creator_duplicates(provider_values)
        or _has_creator_duplicates(local_values)
    ):
        return ()
    methods = tuple(
        _comparison_method(
            ClaimKind.CREATOR,
            provider_value,
            local_value,
            allow_comma_inversion=len(provider_values) == 1,
        )
        for provider_value, local_value in zip(
            provider_values, local_values, strict=True
        )
    )
    if ComparisonMethod.NONE in methods:
        return ()
    return methods


def _comparison_method(
    kind: ClaimKind,
    provider_value: str,
    local_value: str,
    *,
    allow_comma_inversion: bool = False,
) -> ComparisonMethod:
    if provider_value == local_value:
        return ComparisonMethod.EXACT
    if kind is ClaimKind.DURATION:
        # A running time is the one claim two sources state at different
        # granularities and still mean the same recording: an audiobook
        # provider publishes minutes, the container states milliseconds. Only
        # an audiobook provider produces a `DURATION` claim, so no ebook
        # comparison reaches this branch.
        return _duration_band_method(provider_value, local_value)
    if kind not in {ClaimKind.TITLE, ClaimKind.SUBTITLE, ClaimKind.CREATOR}:
        return (
            ComparisonMethod.CLOSED_FIELD_NORMALIZATION
            if _comparison_value(kind, provider_value)
            == _comparison_value(kind, local_value)
            else ComparisonMethod.NONE
        )
    subtitle = kind is ClaimKind.SUBTITLE
    provider_typographic = _typographic_text(provider_value)
    local_typographic = _typographic_text(local_value)
    if kind in {ClaimKind.TITLE, ClaimKind.SUBTITLE} and (
        work_title_has_variant_marker(provider_value, subtitle=subtitle)
        or work_title_has_variant_marker(local_value, subtitle=subtitle)
    ):
        return ComparisonMethod.NONE
    provider_normalized = _comparison_text(provider_value)
    local_normalized = _comparison_text(local_value)
    if provider_normalized == local_normalized:
        return ComparisonMethod.UNICODE_CASE_WHITESPACE
    if (
        provider_typographic is not None
        and local_typographic is not None
        and provider_typographic == local_typographic
    ):
        return ComparisonMethod.TYPOGRAPHIC_PUNCTUATION
    if (
        allow_comma_inversion
        and kind is ClaimKind.CREATOR
        and provider_typographic is not None
        and local_typographic is not None
        and (
            _comma_inverted(provider_value) == local_typographic
            or _comma_inverted(local_value) == provider_typographic
        )
    ):
        return ComparisonMethod.CONSERVATIVE_COMMA_INVERSION
    return ComparisonMethod.NONE


def duration_milliseconds(value: str) -> int | None:
    """Read one canonical duration into whole milliseconds, or ``None``."""
    try:
        canonical = normalize_duration_seconds(value)
    except (TypeError, ValueError):
        return None
    whole, _, fraction = canonical.partition(".")
    return int(whole) * 1000 + int(fraction)


def _duration_band_method(provider_value: str, local_value: str) -> ComparisonMethod:
    provider_milliseconds = duration_milliseconds(provider_value)
    local_milliseconds = duration_milliseconds(local_value)
    if provider_milliseconds is None or local_milliseconds is None:
        return ComparisonMethod.NONE
    if (
        abs(provider_milliseconds - local_milliseconds)
        <= DURATION_AGREEMENT_BAND_SECONDS * 1000
    ):
        return ComparisonMethod.DURATION_BAND_AGREEMENT
    return ComparisonMethod.NONE


class CreatorFold(StrEnum):
    """One step of ADR-0018's creator comparison, which a listing can leave out.

    Leaving one out shows whether a group of forms needs it (#1522): every
    default path applies all of them.
    """

    COMPOSITION = "composition"
    CASE = "case"
    SPACING = "spacing"
    PUNCTUATION = "punctuation"
    NAME_ORDER = "name_order"


def _comparison_text(value: str, *, skip: CreatorFold | None = None) -> str:
    # ADR-0018 step 3 also removes the marks spelling uses (#2554).
    value = without_spelling_marks(value)
    normalized = (
        value
        if skip is CreatorFold.COMPOSITION
        else unicodedata.normalize("NFC", value)
    )
    if skip is not CreatorFold.CASE:
        normalized = normalized.casefold()
    if skip is CreatorFold.SPACING:
        return normalized.strip(" ")
    return " ".join(part for part in re.split(r"[\t\n\r\f\v ]+", normalized) if part)


def _typographic_text(value: str, *, skip: CreatorFold | None = None) -> str | None:
    # A no-break space reads as a space under the spacing fold, not under
    # quotation marks and dashes, so each group names the difference it has.
    if skip is CreatorFold.PUNCTUATION:
        return _comparison_text(value.translate(_NO_BREAK_SPACE_TRANSLATION), skip=skip)
    translation = (
        _TYPOGRAPHIC_SPACED_TRANSLATION
        if skip is CreatorFold.SPACING
        else _TYPOGRAPHIC_TRANSLATION
    )
    paired = {
        "\u2018": ("'", True),
        "\u2019": ("'", False),
        "\u201c": ('"', True),
        "\u201d": ('"', False),
    }
    stack: list[str] = []
    translated: list[str] = []
    # ADR-0018 step 4 as amended by #1307: an apostrophe between letters
    # needs no partner.
    for character in fold_lone_apostrophes(value):
        quote = paired.get(character)
        if quote is None:
            translated.append(character.translate(translation))
            continue
        mark, opening = quote
        if opening:
            stack.append(mark)
        elif not stack or stack.pop() != mark:
            return None
        translated.append(mark)
    if stack:
        return None
    return _comparison_text("".join(translated), skip=skip)


def creator_comparison_key(value: str) -> str:
    """Return the closed comparison key used to reject creator duplicates."""
    return _typographic_text(value) or _comparison_text(value)


def creator_name_key(value: str, *, skip: CreatorFold | None = None) -> str:
    """One stored creator form's listing key: ADR-0018's comparison with its
    comma inversion applied to every form, not only to a sole author (#1522).

    By default it is `comma_inverted_name(value) or
    creator_comparison_key(value)`; `skip` leaves one step out.
    """
    return (
        _comma_inverted(value, skip=skip)
        or _typographic_text(value, skip=skip)
        or _comparison_text(value, skip=skip)
    )


def _has_creator_duplicates(values: tuple[str, ...]) -> bool:
    return len({creator_comparison_key(value) for value in values}) != len(values)


def comma_inverted_name(value: str) -> str | None:
    """Return one personal `Family, Given` name in display order, if it is one.

    Organisations, joined names, name suffixes and non-personal tokens give
    None, so a source's comma is read as an inversion only for one person.
    """
    return _comma_inverted(value)


def _comma_inverted(value: str, *, skip: CreatorFold | None = None) -> str | None:
    if value.count(",") != 1:
        return None
    typographic = _typographic_text(value, skip=skip)
    if typographic is None or typographic.count(",") != 1:
        return None
    family, given = (
        _comparison_text(part, skip=skip) for part in typographic.split(",", 1)
    )
    if (
        not family
        or not given
        or len(family) > 128
        or len(given) > 128
        or _ORGANIZATION_MARKER.search(value)
        or _AMBIGUOUS_NAME_JOIN.search(value)
        or not _personal_name_side(family)
        or not _personal_name_side(given)
        or any(
            _NAME_SUFFIX.fullmatch(token.rstrip("."))
            for token in (*family.split(), *given.split())
        )
        # Without the spacing fold only `Family, Given` reads as an inversion,
        # so other spacing around the comma is named spacing (#1522).
        or (skip is CreatorFold.SPACING and typographic != f"{family}, {given}")
    ):
        return None
    # Without the name order fold the name keeps its order, read as one
    # `Family, Given` form, so only the order is left to tell apart (#1522).
    if skip is CreatorFold.NAME_ORDER:
        return f"{family}, {given}"
    return f"{given} {family}"


def _personal_name_side(value: str) -> bool:
    tokens = value.split()
    return (
        1 <= len(tokens) <= 8
        and any(unicodedata.category(character).startswith("L") for character in value)
        and all(
            unicodedata.category(character)[0] in {"L", "M"}
            or character in {" ", ".", "'", "-"}
            for character in value
        )
    )


def _comparison_value(kind: ClaimKind, value: str) -> str:
    if kind is ClaimKind.ISBN:
        return "".join(
            character for character in value if character.isdigit() or character in "Xx"
        ).upper()
    if kind is ClaimKind.PUBLICATION_DATE:
        normalized, precision = normalize_date_value(value)
        if precision is DatePrecision.TIMESTAMP:
            instant = datetime.fromisoformat(normalized)
            if not publication_date_is_voting(value, precision):
                raise ReportValueError(
                    "comparison timestamp requires an explicit offset"
                )
            return instant.astimezone(timezone.utc).isoformat()
        return normalized
    if kind is ClaimKind.DESCRIPTION:
        _description_text(value, "comparison description", MAX_DESCRIPTION_CHARACTERS)
        return " ".join(unicodedata.normalize("NFC", value).split()).casefold()
    if kind in {ClaimKind.DURATION, ClaimKind.PERFORMANCE_TYPE}:
        # Both already arrive in exactly one canonical spelling -- a
        # millisecond-precision seconds string and a closed token -- so the
        # title normaliser, which is written for prose, must not touch them.
        _projection_text(value, "comparison audio value", MAX_SCALAR_CHARACTERS)
        return value
    return title_key(value)


def report_content_address(identity_data: dict[str, object]) -> str:
    """The report id that a report's data, without that id, addresses."""
    return _report_address(canonical_json(identity_data))


def _report_address(document: str) -> str:
    return f"report_{hashlib.sha256(document.encode('utf-8')).hexdigest()}"


def _report_data(
    report_id: str,
    target: TargetFacts,
    file: FileFacts,
    local_claims: tuple[LocalClaim, ...],
    local_status: str,
    local_reasons: tuple[str, ...],
    providers: tuple[ProviderObservation, ...],
    field_results: tuple[FieldResult, ...],
    identifier_evidence: tuple[IdentifierEvidence, ...],
    cover_sources: tuple[CoverSource, ...],
    audio: AudioFacts | None = None,
    companion: CompanionEbook | None = None,
    library_languages: tuple[str, ...] = (),
    cover_recovery: EpubCoverRecovery | None = None,
    owner_link: OwnerLinkFacts | None = None,
    carried_records: tuple[CarriedRecord, ...] = (),
    kindle: KindleHeaderSection | None = None,
) -> dict[str, object]:
    return {
        "audio": None if audio is None else audio.to_data(),
        "carried_records": [value.to_data() for value in carried_records],
        "companion": None if companion is None else companion.to_data(),
        "file": file.to_data(),
        "library_languages": list(library_languages),
        "field_results": [value.to_data() for value in field_results],
        "identifier_evidence": [value.to_data() for value in identifier_evidence],
        "local": {
            "claims": [value.to_data() for value in local_claims],
            "cover_recovery": (
                None if cover_recovery is None else cover_recovery.to_data()
            ),
            "kindle": None if kindle is None else kindle.to_data(),
            "reasons": list(local_reasons),
            "status": local_status,
        },
        "owner_link": None if owner_link is None else owner_link.to_data(),
        "providers": [value.to_data() for value in providers],
        "report_id": report_id,
        "schema_version": REPORT_SCHEMA,
        "comparison_version": COMPARISON_VERSION,
        "covers": [value.to_data() for value in cover_sources],
        "target": target.to_data(),
    }


def _report_from_data(value: object, read_from: str) -> MetadataReport:
    # A predecessor document is refused for what it is before any section of
    # it is read under the current vocabulary, including the root key set,
    # which v62 widened with the library languages (#1315) and v63 with the
    # companion ebook (#1319).
    if type(value) is dict and value.get("schema_version") != REPORT_SCHEMA:
        raise ReportValueError("report schema is unsupported")
    root = _object(
        value,
        {
            "audio",
            "carried_records",
            "companion",
            "comparison_version",
            "covers",
            "field_results",
            "file",
            "identifier_evidence",
            "library_languages",
            "local",
            "owner_link",
            "providers",
            "report_id",
            "schema_version",
            "target",
        },
    )
    target = _object(
        root["target"],
        {
            "connection",
            "fields",
            "item",
            "library",
        },
    )
    file = _object(
        root["file"], {"content_digest", "format", "identity", "selected_index"}
    )
    local = _object(
        root["local"], {"claims", "cover_recovery", "kindle", "reasons", "status"}
    )
    claims = tuple(_local_claim_from_data(item) for item in _list(local["claims"]))
    providers = tuple(_provider_from_data(item) for item in _list(root["providers"]))
    # A valid report states exactly the results its claims derive, so stored
    # ones are read only when they are something else, to refuse them.
    field_results = derive_field_results(claims)
    if root["field_results"] != _field_results_written(_claim_states(claims))[0]:
        field_results = tuple(
            _field_result_from_data(item) for item in _list(root["field_results"])
        )
    identifier_evidence = tuple(
        _identifier_evidence_from_data(item)
        for item in _list(root["identifier_evidence"])
    )
    reasons = tuple(_strings(local["reasons"]))
    covers = tuple(_cover_source_from_data(item) for item in _list(root["covers"]))
    target_facts = TargetFacts(
        target["connection"],
        target["library"],
        target["item"],
        tuple(_target_field_from_data(item) for item in _list(target["fields"])),
    )
    return MetadataReport(
        root["report_id"],
        target_facts,
        FileFacts(
            file["selected_index"],
            file["identity"],
            file["content_digest"],
            file["format"],
        ),
        claims,
        local["status"],
        reasons,
        providers,
        field_results,
        identifier_evidence,
        covers,
        root["schema_version"],
        root["comparison_version"],
        _audio_facts_from_data(root["audio"]),
        tuple(_strings(root["library_languages"])),
        _companion_from_data(root["companion"]),
        None
        if local["cover_recovery"] is None
        else EpubCoverRecovery.from_data(local["cover_recovery"]),
        owner_link_facts_from_data(root["owner_link"]),
        tuple(
            carried_record_from_data(item) for item in _list(root["carried_records"])
        ),
        None
        if local["kindle"] is None
        else KindleHeaderSection.from_data(local["kindle"]),
        read_from=read_from,
    )


def _companion_from_data(value: object) -> CompanionEbook | None:
    if value is None:
        return None
    item = _object(value, {"claims", "content_digest", "identity"})
    return CompanionEbook(
        item["identity"],
        item["content_digest"],
        tuple(_local_claim_from_data(claim) for claim in _list(item["claims"])),
    )


def _audio_facts_from_data(value: object) -> AudioFacts | None:
    if value is None:
        return None
    item = _object(
        value,
        {
            "chapters",
            "chapters_truncated",
            "chapter_rows_omitted",
            "composition",
            "discovery_titles",
            "embedded_cover",
            "observations",
            "sidecars",
            "tracks",
        },
    )
    cover = _object(item["embedded_cover"], {"present", "surface", "tracks"})
    try:
        return AudioFacts(
            tuple(
                _audio_chapter_from_data(chapter) for chapter in _list(item["chapters"])
            ),
            item["chapters_truncated"],
            AudioEmbeddedCover(
                cover["present"],
                None
                if cover["surface"] is None
                else AudioEvidenceSurface(cover["surface"]),
                tuple(_integers(cover["tracks"])),
            ),
            tuple(
                _audio_sidecar_from_data(sidecar) for sidecar in _list(item["sidecars"])
            ),
            AudioChapterComposition(item["composition"]),
            tuple(_audio_track_from_data(track) for track in _list(item["tracks"])),
            tuple(
                _audio_observation_from_data(observation)
                for observation in _list(item["observations"])
            ),
            item["chapter_rows_omitted"],
            tuple(
                AudioDiscoveryTitle(entry["basis"], entry["title"])
                for entry in (
                    _object(value, {"basis", "title"})
                    for value in _list(item["discovery_titles"])
                )
            ),
        )
    except ValueError as error:
        raise ReportValueError("audio facts are invalid") from error


def _integers(value: object) -> tuple[int, ...]:
    values = _list(value)
    if any(type(item) is not int for item in values):
        raise ReportValueError("audio track ordinals are invalid")
    return tuple(cast("list[int]", values))


def _audio_track_from_data(value: object) -> AudioTrackDigest:
    item = _object(
        value,
        {
            "claims",
            "digest",
            "disc",
            "duration_milliseconds",
            "format",
            "identity",
            "name",
            "ordinal",
            "sequence",
        },
    )
    try:
        return AudioTrackDigest(
            item["ordinal"],
            item["identity"],
            item["digest"],
            item["format"],
            item["name"],
            item["sequence"],
            item["duration_milliseconds"],
            tuple(_strings(item["claims"])),
            item["disc"],
        )
    except ValueError as error:
        raise ReportValueError("audio track manifest is invalid") from error


def _audio_observation_from_data(value: object) -> AudioObservation:
    item = _object(value, {"candidate", "field", "kind", "tracks"})
    try:
        return AudioObservation(
            AudioObservationKind(item["kind"]),
            _integers(item["tracks"]),
            None if item["field"] is None else AudioInspectionField(item["field"]),
            item["candidate"],
        )
    except ValueError as error:
        raise ReportValueError("audio observations are invalid") from error


def _audio_sidecar_from_data(value: object) -> AudioSidecarDigest:
    item = _object(
        value,
        {
            "binding",
            "byte_order_mark",
            "claims",
            "digest",
            "disputed",
            "echoed",
            "echoed_narrators",
            "kind",
            "name",
            "refusals",
            "shadow",
        },
    )
    try:
        return AudioSidecarDigest(
            item["name"],
            item["digest"],
            AudioSidecarKind(item["kind"]),
            AudioSidecarBinding(item["binding"]),
            tuple(AudioSidecarRefusal(value) for value in _strings(item["refusals"])),
            tuple(_strings(item["claims"])),
            tuple(AudioInspectionField(value) for value in _strings(item["disputed"])),
            tuple(AudioInspectionField(value) for value in _strings(item["echoed"])),
            tuple(
                AudioSidecarShadow(
                    AudioSidecarShadowField(shadow["field"]),
                    shadow["observed"],
                    shadow["canonical"],
                )
                for shadow in (
                    _object(entry, {"canonical", "field", "observed"})
                    for entry in _list(item["shadow"])
                )
            ),
            _integers(item["echoed_narrators"]),
            _byte_order_mark_from_data(item["byte_order_mark"]),
        )
    except ValueError as error:
        raise ReportValueError("audio sidecar manifest is invalid") from error


def _byte_order_mark_from_data(value: object) -> AudioSidecarByteOrderMark | None:
    """A manifest entry's closed record of a reading without its mark (#1796)."""
    if value is None:
        return None
    item = _object(value, {"facts", "facts_omitted", "omitted", "refusals"})
    return AudioSidecarByteOrderMark(
        tuple(AudioSidecarRefusal(code) for code in _strings(item["refusals"])),
        tuple(
            AudioSidecarByteOrderMarkFact(
                AudioInspectionField(fact["field"]),
                fact["observed"],
                fact["canonical"],
                fact["role"],
            )
            for fact in (
                _object(entry, {"canonical", "field", "observed", "role"})
                for entry in _list(item["facts"])
            )
        ),
        item["facts_omitted"],
        None if item["omitted"] is None else AudioSidecarStrippedLimit(item["omitted"]),
    )


def _audio_chapter_from_data(value: object) -> AudioChapter:
    item = _object(
        value, {"end_milliseconds", "ordinal", "start_milliseconds", "title"}
    )
    try:
        return AudioChapter(
            item["ordinal"],
            item["start_milliseconds"],
            item["end_milliseconds"],
            item["title"],
        )
    except ValueError as error:
        raise ReportValueError("audio chapter is invalid") from error


def _target_field_from_data(value: object, *, flagged: bool = True) -> TargetField:
    # A report of an earlier schema is read in its own shape, without the
    # description's restore flag and formatted copy
    # (scripts/qualification_state_bridge.py).
    described = (
        flagged and type(value) is dict and value.get("destination") == "description"
    )
    item = _object(
        value,
        {"destination", "state", "value"}
        | ({"restorable", "formatted"} if described else set()),
    )
    destination = TargetDestination(item["destination"])
    state = TargetFieldState(item["state"])
    raw = item["value"]
    parsed: str | bool | tuple[str, ...] | tuple[TargetSeries, ...] | None = None
    if state is TargetFieldState.VALUE:
        if destination is TargetDestination.SERIES:
            parsed = tuple(
                TargetSeries(
                    series["name"],
                    series["sequence"],
                )
                for source in _list(raw)
                for series in [_object(source, {"name", "sequence"})]
            )
        elif destination in {
            TargetDestination.AUTHORS,
            TargetDestination.NARRATORS,
            TargetDestination.GENRES,
            TargetDestination.TAGS,
        }:
            parsed = tuple(_strings(raw))
        else:
            parsed = raw
    elif raw is not None:
        raise ReportValueError("nonvalue target field has a value")
    restorable = item.get("restorable", False)
    formatted = item.get("formatted")
    if (
        type(restorable) is not bool
        or formatted is not None
        and type(formatted) is not str
    ):
        raise ReportValueError("target field is invalid")
    return TargetField(destination, state, parsed, restorable, formatted)


def _field_result_from_data(value: object) -> FieldResult:
    item = _object(value, {"kind", "state", "sources"})
    return FieldResult(
        ClaimKind(item["kind"]),
        FieldState(item["state"]),
        tuple(
            FieldSourceResult(
                FieldSource(source["source"]), FieldState(source["state"])
            )
            for source in _list(item["sources"])
        ),
    )


def _identifier_evidence_from_data(value: object) -> IdentifierEvidence:
    item = _object(
        value,
        {
            "basis",
            "candidate_identity",
            "provider",
            "reference",
            "related_references",
            "relation",
            "work_identity",
        },
    )
    return IdentifierEvidence(
        item["reference"],
        IdentifierRelation(item["relation"]),
        IdentifierEvidenceBasis(item["basis"]),
        tuple(_strings(item["related_references"])),
        item["provider"],
        item["candidate_identity"],
        item["work_identity"],
    )


def _cover_source_from_data(value: object) -> CoverSource:
    item = _object(
        value,
        {
            "artifact",
            "final_host",
            "kind",
            "original_digest",
            "provenance",
            "source_id",
            "state",
            "timeout_scope",
        },
    )
    artifact = None
    if item["artifact"] is not None:
        fields = dict(
            _object(
                item["artifact"],
                {
                    "artifact_id",
                    "height",
                    "measures",
                    "media_type",
                    "original_digest",
                    "perceptual_hash",
                    "preview_digest",
                    "preview_variant",
                    "width",
                },
            )
        )
        measures = fields.pop("measures")
        artifact = CoverArtifact(
            **fields,
            measures=None if measures is None else CoverMeasures.from_data(measures),
        )
    provenance = None
    if item["provenance"] is not None:
        source = _object(
            item["provenance"],
            {
                "context",
                "designation",
                "edition_identity",
                "provider",
                "truncation_reason",
                "work_identity",
            },
        )
        provenance = CoverProvenance(
            source["provider"],
            CoverDesignation(source["designation"]),
            source["work_identity"],
            source["edition_identity"],
            tuple(
                CoverContext(
                    CoverContextField(context["field"]),
                    context["value"],
                )
                for context in (
                    _object(value, {"field", "value"}) for value in source["context"]
                )
            ),
            (
                None
                if source["truncation_reason"] is None
                else CoverTruncationReason(source["truncation_reason"])
            ),
        )
    return CoverSource(
        item["source_id"],
        CoverSourceKind(item["kind"]),
        CoverSourceState(item["state"]),
        artifact,
        item["timeout_scope"],
        provenance,
        None if item["final_host"] is None else CoverFinalHost(item["final_host"]),
        item["original_digest"],
    )


def _local_claim_from_data(value: object) -> LocalClaim:
    item = _object(
        value,
        {
            "applicability",
            "applicability_basis",
            "basis",
            "canonical",
            "checksum",
            "date_event",
            "date_precision",
            "excerpt",
            "kind",
            "observed",
            "reference",
            "state",
            "scope",
            "role",
            "rear_provenance",
            "occurrence",
        },
    )
    provenance = item["rear_provenance"]
    return LocalClaim(
        item["reference"],
        ClaimKind(item["kind"]),
        item["observed"],
        item["canonical"],
        item["excerpt"],
        item["applicability"],
        item["basis"],
        item["checksum"],
        item["applicability_basis"],
        ClaimScope(item["scope"]),
        FieldState(item["state"]),
        item["role"],
        None
        if provenance is None
        else RearClaimProvenance(
            **_object(
                provenance,
                {
                    "citation",
                    "marker",
                    "resource_identity",
                    "spine_ordinal",
                    "tail_slot",
                },
            )
        ),
        item["occurrence"],
        None if item["date_event"] is None else DateEvent(item["date_event"]),
        None
        if item["date_precision"] is None
        else DatePrecision(item["date_precision"]),
    )


def _provider_from_data(value: object) -> ProviderObservation:
    item = _object(
        value,
        {
            "accessed_at",
            "audio_editions",
            "authority",
            "candidates",
            "recording_lookup_candidates",
            "refused_products",
            "convergence",
            "diagnostics",
            "dispatch_lineage",
            "edition_enrichment_overflow",
            "identity_refused_candidates",
            "identity_refused_truncated",
            "input_references",
            "lanes",
            "provider",
            "query_kind",
            "request_accounting",
            "status",
            "transformation_lineage",
        },
    )
    candidates = tuple(
        _candidate_from_data(candidate) for candidate in _list(item["candidates"])
    )
    return ProviderObservation(
        item["provider"],
        ProviderStatus(item["status"]),
        tuple(_strings(item["input_references"])),
        candidates,
        ProviderQueryKind(item["query_kind"]),
        item["authority"],
        tuple(_provider_lane_from_data(value) for value in _list(item["lanes"])),
        tuple(
            _provider_convergence_from_data(value)
            for value in _list(item["convergence"])
        ),
        item["accessed_at"],
        tuple(
            FailureDiagnostic.from_json(canonical_json(value))
            for value in _list(item["diagnostics"])
        ),
        _request_accounting(item["request_accounting"]),
        (
            None
            if item["edition_enrichment_overflow"] is None
            else _edition_enrichment_overflow_from_data(
                item["edition_enrichment_overflow"]
            )
        ),
        (
            None
            if item["dispatch_lineage"] is None
            else work_dispatch_lineage_from_data(item["dispatch_lineage"])
        ),
        (
            None
            if item["transformation_lineage"] is None
            else work_title_transformation_lineage_from_data(
                item["transformation_lineage"]
            )
        ),
        recording_lookup_candidates=tuple(
            _candidate_from_data(candidate)
            for candidate in _list(item["recording_lookup_candidates"])
        ),
        refused_products=tuple(
            _candidate_from_data(candidate)
            for candidate in _list(item["refused_products"])
        ),
        audio_editions=tuple(
            _candidate_from_data(candidate)
            for candidate in _list(item["audio_editions"])
        ),
        identity_refused_candidates=tuple(
            _candidate_from_data(candidate)
            for candidate in _list(item["identity_refused_candidates"])
        ),
        identity_refused_truncated=item["identity_refused_truncated"],
    )


def _edition_enrichment_overflow_from_data(value: object) -> EditionEnrichmentOverflow:
    item = _object(value, {"authors", "identity_bindings", "title", "work_identity"})
    return EditionEnrichmentOverflow(
        item["work_identity"],
        item["title"],
        tuple(_provider_claim_from_data(author) for author in _list(item["authors"])),
        tuple(
            _provider_identity_binding_from_data(binding)
            for binding in _list(item["identity_bindings"])
        ),
    )


def _request_accounting(value: object) -> ProviderRequestAccounting:
    item = _object(
        value,
        {
            "initial_dispatches",
            "logical_requests",
            "replays",
            "retry_dispatches",
            "undispatched_incomplete",
        },
    )
    try:
        return ProviderRequestAccounting(**item)
    except (TypeError, ReportValueError):
        raise ReportValueError("provider request accounting is invalid") from None


def _provider_lane_from_data(value: object) -> ProviderLaneObservation:
    item = _object(
        value,
        {
            "candidates",
            "diagnostics",
            "dispatch",
            "exhausted_dispatch",
            "identity",
            "identity_refused_new",
            "input_references",
            "kind",
            "matched_family",
            "dispatch_lineage",
            "recording_lookup_hints",
            "status",
            "transformation_lineage",
        },
    )
    return ProviderLaneObservation(
        item["identity"],
        ProviderQueryKind(item["kind"]),
        ProviderStatus(item["status"]),
        tuple(_strings(item["input_references"])),
        item["matched_family"],
        tuple(
            _provider_lane_candidate_from_data(candidate)
            for candidate in _list(item["candidates"])
        ),
        tuple(
            FailureDiagnostic.from_json(canonical_json(value))
            for value in _list(item["diagnostics"])
        ),
        (
            None
            if item["dispatch_lineage"] is None
            else work_dispatch_lineage_from_data(item["dispatch_lineage"])
        ),
        (
            None
            if item["transformation_lineage"] is None
            else work_title_transformation_lineage_from_data(
                item["transformation_lineage"]
            )
        ),
        tuple(
            work_dispatch_lineage_from_data(value)
            for value in _list(item["exhausted_dispatch"])
        ),
        tuple(
            _recording_lookup_hint_from_data(value)
            for value in _list(item["recording_lookup_hints"])
        ),
        (
            None
            if item["dispatch"] is None
            else _provider_lane_dispatch_from_data(item["dispatch"])
        ),
        tuple(_strings(item["identity_refused_new"])),
    )


def _provider_lane_dispatch_from_data(value: object) -> ProviderLaneDispatch:
    item = _object(value, {"near_miss_seconds", "outcome", "rungs"})
    return ProviderLaneDispatch(
        DispatchOutcome(item["outcome"]), item["rungs"], item["near_miss_seconds"]
    )


def _recording_lookup_hint_from_data(value: object) -> RecordingLookupHint:
    item = _object(value, {"asin", "basis", "rung", "runtime_seconds"})
    if not literal(_RECORDING_LOOKUP_HINT_BASIS)(item["basis"]):
        raise ReportValueError("recording lookup hint is invalid")
    return RecordingLookupHint(
        item["asin"],
        item["runtime_seconds"],
        work_dispatch_lineage_from_data(item["rung"]),
    )


def _provider_lane_candidate_from_data(value: object) -> ProviderLaneCandidate:
    item = _object(
        value, {"admission_basis", "edition_identity", "reference", "work_identity"}
    )
    return ProviderLaneCandidate(
        item["reference"],
        item["edition_identity"],
        item["work_identity"],
        item["admission_basis"],
    )


def _provider_convergence_from_data(value: object) -> ProviderConvergence:
    item = _object(value, {"lane_identities", "work_identity"})
    return ProviderConvergence(
        item["work_identity"], tuple(_strings(item["lane_identities"]))
    )


def _candidate_from_data(value: object) -> ProviderCandidate:
    item = _object(
        value,
        {
            "claims",
            "evidence",
            "identity",
            "identity_bindings",
            "runtime_short_of_local",
            "work_identity",
        },
    )
    return ProviderCandidate(
        item["identity"],
        item["work_identity"],
        tuple(_provider_claim_from_data(claim) for claim in _list(item["claims"])),
        tuple(
            _provider_evidence_from_data(evidence)
            for evidence in _list(item["evidence"])
        ),
        tuple(
            _provider_identity_binding_from_data(binding)
            for binding in _list(item["identity_bindings"])
        ),
        item["runtime_short_of_local"],
    )


def _provider_claim_from_data(value: object) -> ProviderClaim:
    described = type(value) is dict and value.get("kind") == ClaimKind.DESCRIPTION.value
    # Present only on a listed translator (#1878); an explicit null is refused.
    listed = type(value) is dict and "listed_credit" in value
    # Present only on a genre whose source counts its votes (#1347).
    voted = type(value) is dict and "votes" in value
    item = _object(
        value,
        {
            "applicability",
            "date_confidence",
            "date_event",
            "date_lexical",
            "date_precision",
            "kind",
            "links",
            "raw_order",
            "reference",
            "role",
            "scope",
            "state",
            "value",
        }
        | ({"formatted"} if described else set())
        | ({"listed_credit"} if listed else set())
        | ({"votes"} if voted else set()),
    )
    formatted = item.get("formatted")
    if formatted is not None and type(formatted) is not str:
        raise ReportValueError("provider claim formatting is invalid")
    listed_credit = item.get("listed_credit")
    if listed and type(listed_credit) is not str:
        raise ReportValueError("provider claim listed credit is invalid")
    votes = item.get("votes")
    if voted and type(votes) is not int:
        raise ReportValueError("provider claim votes are invalid")
    links = tuple(_comparison_link_from_data(link) for link in _list(item["links"]))
    return ProviderClaim(
        item["reference"],
        ClaimKind(item["kind"]),
        item["value"],
        FieldState(item["state"]),
        ClaimScope(item["scope"]),
        item["applicability"],
        item["role"],
        item["raw_order"],
        links,
        None if item["date_event"] is None else DateEvent(item["date_event"]),
        None
        if item["date_precision"] is None
        else DatePrecision(item["date_precision"]),
        item["date_lexical"],
        (
            None
            if item["date_confidence"] is None
            else DateLinkConfidence(item["date_confidence"])
        ),
        formatted,
        listed_credit,
        votes,
    )


def _provider_identity_binding_from_data(
    value: object,
) -> ProviderIdentityBinding:
    item = _object(
        value,
        {
            "claim_reference",
            "identity",
            "role",
            "scope",
            "source_ordinal",
        },
    )
    return ProviderIdentityBinding(
        item["claim_reference"],
        item["identity"],
        ClaimScope(item["scope"]),
        item["role"],
        item["source_ordinal"],
    )


def _provider_evidence_from_data(value: object) -> ProviderEvidence:
    item = _object(
        value,
        {
            "chapters",
            "date_confidence",
            "date_event",
            "date_normalized",
            "date_precision",
            "kind",
            "links",
            "role",
            "scope",
            "source_ordinal",
            "taxonomy_type",
            "value",
        },
    )
    return ProviderEvidence(
        ProviderEvidenceKind(item["kind"]),
        item["value"],
        ClaimScope(item["scope"]),
        item["role"],
        None if item["date_event"] is None else DateEvent(item["date_event"]),
        None
        if item["date_precision"] is None
        else DatePrecision(item["date_precision"]),
        item["date_normalized"],
        (
            None
            if item["date_confidence"] is None
            else DateLinkConfidence(item["date_confidence"])
        ),
        item["source_ordinal"],
        tuple(_comparison_link_from_data(link) for link in _list(item["links"])),
        item["taxonomy_type"],
        _provider_chapter_structure_from_data(item["chapters"]),
    )


def _provider_chapter_structure_from_data(
    value: object,
) -> ProviderChapterStructure | None:
    if value is None:
        return None
    item = _object(
        value,
        {
            "chapter_count",
            "durations_seconds",
            "durations_truncated",
            "runtime_seconds",
        },
    )
    return ProviderChapterStructure(
        item["chapter_count"],
        item["runtime_seconds"],
        tuple(_list(item["durations_seconds"])),
        item["durations_truncated"],
    )


def _comparison_link_from_data(value: object) -> ComparisonLink:
    item = _object(
        value,
        {
            "local_reference",
            "method",
            "outcome",
            "publication_date_relation",
            "shared_date_precision",
        },
    )
    return ComparisonLink(
        item["local_reference"],
        Comparison(item["outcome"]),
        ComparisonMethod(item["method"]),
        (
            None
            if item["publication_date_relation"] is None
            else PublicationDateRelation(item["publication_date_relation"])
        ),
        (
            None
            if item["shared_date_precision"] is None
            else DatePrecision(item["shared_date_precision"])
        ),
    )


def _object(value: object, keys: set[str]) -> dict[str, Any]:
    if type(value) is not dict or set(value) != keys:
        raise ReportValueError("report object is malformed")
    return value


def _list(value: object) -> list[Any]:
    if type(value) is not list:
        raise ReportValueError("report list is malformed")
    return value


def _strings(value: object) -> list[str]:
    result = _list(value)
    if any(type(item) is not str for item in result):
        raise ReportValueError("report string list is malformed")
    return result


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ReportValueError("report object contains a duplicate field")
        result[key] = value
    return result


def _reject_number(_: str) -> float:
    raise ReportValueError("report number is invalid")


def _name(value: object, label: str) -> None:
    if type(value) is not str or _NAME.fullmatch(value) is None:
        raise ReportValueError(f"{label} is invalid")


def _text(value: object, label: str, maximum: int) -> None:
    if (
        type(value) is not str
        or not value
        or len(value) > maximum
        or value.strip() != value
        or "\x00" in value
        or any(
            unicodedata.category(character) in {"Cc", "Cf", "Cs"} for character in value
        )
    ):
        raise ReportValueError(f"{label} is invalid")


def _projection_text(value: object, label: str, maximum: int) -> None:
    try:
        validate_projection_text(value, label, maximum)
    except EvidenceValueError as error:
        raise ReportValueError(f"{label} is invalid") from error


def _description_text(value: object, label: str, maximum: int) -> None:
    """Admit a source's plain-text description with its line breaks (#2637)."""
    try:
        validate_source_description(value, label, maximum)
    except EvidenceValueError as error:
        raise ReportValueError(f"{label} is invalid") from error


def _formatted_text(value: object, label: str, text: object) -> None:
    """Admit a formatted copy only beside the visible text it reads as."""
    try:
        copy = validate_formatted_description(value, label, MAX_DESCRIPTION_CHARACTERS)
    except EvidenceValueError as error:
        raise ReportValueError(f"{label} is invalid") from error
    if formatted_description_text(copy) != text:
        raise ReportValueError(f"{label} is invalid")


def _sentinel_state(value: str) -> FieldState | None:
    if re.fullmatch(r"unsafe-source-text-sha256:[0-9a-f]{64}", value):
        return FieldState.UNSUPPORTED
    if re.fullmatch(r"oversized-source-text-sha256:[0-9a-f]{64}", value):
        return FieldState.OVERSIZED
    return None


def isbn13_check_digit_valid(value: str) -> bool:
    """Whether thirteen ASCII digits carry a valid EAN-13 check digit.

    Under any prefix: this alone is no ISBN, which also starts 978 or 979
    (#2452). An owner link stored before that rule is read by it.
    """
    if not (len(value) == 13 and value.isascii() and value.isdigit()):
        return False
    expected = (
        10
        - sum(
            (1 if index % 2 == 0 else 3) * int(character)
            for index, character in enumerate(value[:12])
        )
        % 10
    ) % 10
    return int(value[-1]) == expected


def valid_isbn(value: str) -> bool:
    """Whether `value` is exactly an ISBN-10 or an ISBN-13, as stated."""
    return _valid_isbn(value, "valid_isbn_10") or _valid_isbn(value, "valid_isbn_13")


def _valid_isbn(value: str, checksum: str) -> bool:
    if checksum == "valid_isbn_13":
        # Thirteen digits are an ISBN only under the 978 and 979 prefixes;
        # any other is an EAN-13 product code (#2452).
        return value.startswith(("978", "979")) and isbn13_check_digit_valid(value)
    if (
        checksum == "valid_isbn_10"
        and len(value) == 10
        and value[:9].isascii()
        and value[:9].isdigit()
        and (value[-1].isascii() and value[-1].isdigit() or value[-1] == "X")
    ):
        return (
            sum(
                (10 - index) * (10 if character == "X" else int(character))
                for index, character in enumerate(value)
            )
            % 11
            == 0
        )
    return False


__all__ = [
    "AUDIO_SET_SCHEMA",
    "CORROBORATED_RULE_AUTHORITY",
    "COVER_ONLY_AUDIOBOOK_AUTHORITIES",
    "RecordingCorroboration",
    "RecordingEvidence",
    "lane_work_ladder",
    "provider_candidate_identity_title_claims",
    "recording_corroboration",
    "AUDIOBOOK_MARKETPLACES",
    "AUDIOBOOK_MARKETPLACE_LANGUAGES",
    "DURATION_AGREEMENT_BAND_SECONDS",
    "MAX_AUDIO_SIDECARS",
    "MAX_AUDIO_TRACKS",
    "audio_set_content_digest",
    "audio_set_identity",
    "MAX_PROVIDER_CHAPTER_DURATIONS",
    "ProviderChapterStructure",
    "canonical_asin",
    "duration_milliseconds",
    "ClaimKind",
    "ClaimScope",
    "COMPARISON_VERSION",
    "Comparison",
    "ComparisonLink",
    "ComparisonMethod",
    "CreatorFold",
    "EditionEnrichmentOverflow",
    "FieldResult",
    "FieldState",
    "FileFacts",
    "LocalClaim",
    "MAX_AUDIO_EDITIONS",
    "MAX_CANDIDATES",
    "MAX_RECORDING_LOOKUP_HINTS",
    "IdentifierEvidence",
    "IdentifierEvidenceBasis",
    "IdentifierRelation",
    "MAX_REPORT_BYTES",
    "audio_record_rungs",
    "AUDIO_FILE_FORMATS",
    "SUPPORTED_FILE_FORMATS",
    "PROVIDER_AUTHORITIES",
    "PROVIDER_LANE_KINDS",
    "report_content_address",
    "CLAIM_BASES",
    "AUDIO_DISCOVERY_TITLE_BASES",
    "AudioDiscoveryTitle",
    "AudioFacts",
    "COMPANION_EBOOK_CLAIM_KINDS",
    "CarriedRecord",
    "CompanionEbook",
    "RECORD_LOOKUP_SOURCES",
    "carried_record_from_data",
    "MetadataReport",
    "ProviderCandidate",
    "ProviderClaim",
    "ProviderEvidence",
    "ProviderEvidenceKind",
    "ProviderIdentityBinding",
    "DateLinkConfidence",
    "PublicationDateRelation",
    "ProviderConvergence",
    "ProviderLaneCandidate",
    "ProviderLaneDispatch",
    "ProviderLaneObservation",
    "ProviderObservation",
    "DispatchOutcome",
    "lane_dispatch_outcome",
    "provider_dispatch_class",
    "starvation_backed",
    "RecordingLookupHint",
    "candidate_asins",
    "provider_candidate_exact_work_identity_admission",
    "provider_candidate_work_identity_admission",
    "spelled_another_way",
    "provider_candidate_set_exact_work_identity_admission",
    "provider_candidate_set_work_identity_admission",
    "ProviderWorkIdentitySetAdmission",
    "ProviderQueryKind",
    "ProviderStatus",
    "PROVIDER_RECOVERY_ELIGIBLE_STATUSES",
    "ASSERTED_ASIN_BASES",
    "WorkIdentityContradiction",
    "REPORT_SCHEMA",
    "ReportSizeError",
    "ReportValueError",
    "TargetDestination",
    "TargetFacts",
    "TargetField",
    "TargetFieldState",
    "TargetSeries",
    "provider_candidate_has_work_identity_veto",
    "provider_candidate_work_identity_contradiction",
    "target_work_identity_context",
    "canonical_json",
    "canonical_texts",
    "claim_scope",
    "comparison_links",
    "complete_creator_identity_bindings",
    "creator_comparison_key",
    "creator_name_key",
    "creator_list_relation",
    "finalize_candidate_comparisons",
    "manifestation_publication_compatible",
    "publication_date_relation",
    "default_target_fields",
    "derive_identifier_evidence",
    "field_evidence_providers",
    "provider_supplies_field_evidence",
    "isbn13_check_digit_valid",
    "isbn_family",
    "normalize_date_value",
    "normalize_title",
    "publication_date_is_voting",
    "provider_lane_candidate_reference",
    "stable_reference",
    "valid_isbn",
    "validate_observed_title",
    "WorkLanePayload",
    "surviving_discovery_titles",
    "work_discovery_lane_payloads",
    "work_ladder_diagnostics",
    "COMPANION_ISBN_AUTHORITIES",
    "COMPANION_TITLE_BASIS",
    "DISCOVERY_TITLE_BASES",
    "COMPANION_WORK_BASIS",
    "LANE_TITLE_BASES",
    "EPUB_CREATORS_AUTHOR_BASIS",
    "KINDLE_HEADER_AUTHOR_BASIS",
    "PREPARED_EBOOK_FORMATS",
    "kindle_header_payload",
    "MAX_EPUB_CREATOR_AUTHORS",
    "ALTERNATIVE_ADMISSION_BASES",
    "COMPANION_ISBN_WORK_BASIS",
    "RECORDING_ADMISSION_BASES",
    "TARGET_ADMISSION_BASIS",
    "alternative_lane_identity",
    "candidate_admission_basis",
    "edition_marketplace_evidence",
    "identifier_only_candidate",
    "plan_alternative_discovery_title",
    "companion_work_payload",
    "epub_creators_payload",
    "CompanionIsbnLanePayload",
    "companion_discovery_title",
    "companion_isbn_books",
    "companion_isbn_claims",
    "companion_stated_isbn",
    "companion_isbn_lane",
    "companion_title_reference",
    "local_identifier_asins",
    "MAX_ASIN_DISCOVERY_LANES",
    "MAX_PROVIDER_DISCOVERY_QUERIES",
    "planned_companion_isbn_lane",
]


def discovery_lane_identity(payload: dict[str, object]) -> str:
    """Bind discovery and retained-evidence admission to the same lane payload."""
    return "lane_" + hashlib.sha256(canonical_json(payload).encode()).hexdigest()
