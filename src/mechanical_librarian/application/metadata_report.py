"""Synchronous report orchestration and its narrow application-owned ports."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from enum import StrEnum
from typing import TYPE_CHECKING, Never, Protocol, cast

from mechanical_librarian.application.catalogue import TargetConnectionError
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    MediaMountConfiguration,
    ProviderConnectionConfiguration,
    ReportLimits,
    TargetConnectionConfiguration,
    dispatch_adapters,
)
from mechanical_librarian.application.failure_diagnostics import (
    ADAPTER_FAULT_DIAGNOSTIC,
    FailureDiagnostic,
    adapter_fault_class,
    emit_provider_events,
    merge_provider_diagnostics,
    provider_attempt_diagnostics,
    provider_dispatch_events,
    provider_item_ref,
    provider_result_diagnostics,
)
from mechanical_librarian.application.operations import StageTimer
from mechanical_librarian.application.provider_evidence import (
    ProviderIncompleteCause,
    ProviderOperationalEvidence,
)
from mechanical_librarian.domain.audio_inspection import (
    AudioChapterComposition,
    AudioInspectionField,
    AudioInspectionOutcome,
    AudioObservation,
    AudioObservationKind,
    AudioSidecarDigest,
    AudioTrackDigest,
)
from mechanical_librarian.domain.audio_sidecar_association import (
    AudioAssociationContext,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    CorroborationOutcome,
    RecordingAdmissionBasis,
    RecordingMatchBasis,
    _chapter_candidate_support,
    admitted_recording_asin,
    candidate_narrator_disjoint,
    candidate_recording_runtime_veto,
    carried_asin_claim,
    close_recording_runtime,
    companion_linked_asins,
    corroborated_recording_candidate,
    hardcover_edition_leads,
    local_claim_runtime_seconds,
    recording_lookup_hints,
    recording_unmatched,
    runtime_agreement,
    runtime_corroborated_candidate,
    runtime_short_of_stated,
    stated_runtime_admission,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity as _domain_admitted_audiobook_identity,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    recording_admission_basis as _domain_recording_admission_basis,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    recording_identity_basis as _domain_recording_identity_basis,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    recording_match_basis as _domain_recording_match_basis,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverDesignation,
    CoverProvenance,
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
    EpubCoverRecovery,
)
from mechanical_librarian.domain.failure_diagnostics import (
    FailureCategory,
    FailureComponent,
    FailureStage,
    diagnostics_are_canonical,
)
from mechanical_librarian.domain.field_outcomes import library_languages_valid
from mechanical_librarian.domain.kindle_inspection import (
    KINDLE_FILE_FORMATS,
    KINDLE_HEADER_BASIS,
    KindleHeaderSection,
)
from mechanical_librarian.domain.metadata_report import (
    ASSERTED_ASIN_BASES,
    AUDIO_DISCOVERY_TITLE_BASES,
    AUDIO_FILE_FORMATS,
    AUDIOBOOK_PROVIDER_AUTHORITIES,
    COMPANION_EBOOK_CLAIM_KINDS,
    COMPANION_ISBN_AUTHORITIES,
    COMPANION_ISBN_WORK_BASIS,
    CORROBORATED_RULE_AUTHORITY,
    COVER_ONLY_AUDIOBOOK_AUTHORITIES,
    EPUB_CREATORS_AUTHOR_BASIS,
    KINDLE_HEADER_AUTHOR_BASIS,
    LANE_TITLE_BASES,
    MAX_ASIN_DISCOVERY_LANES,
    MAX_AUDIO_EDITIONS,
    MAX_AUDIO_TRACKS,
    MAX_CANDIDATES,
    MAX_IDENTITY_REFUSED_PER_LANE,
    MAX_PROVIDER_DISCOVERY_QUERIES,
    MAX_RECORDING_LOOKUP_HINTS,
    MAX_REPORT_BYTES,
    PREPARED_EBOOK_FORMATS,
    PROVIDER_RECOVERY_ELIGIBLE_STATUSES,
    RECORDING_ADMISSION_BASES,
    TARGET_ADMISSION_BASIS,
    AudioFacts,
    CarriedRecord,
    ClaimKind,
    ClaimScope,
    CompanionEbook,
    DateLinkConfidence,
    DispatchOutcome,
    EditionEnrichmentOverflow,
    FieldState,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidence,
    ProviderEvidenceKind,
    ProviderLaneCandidate,
    ProviderLaneDispatch,
    ProviderLaneObservation,
    ProviderObservation,
    ProviderQueryKind,
    ProviderRequestAccounting,
    ProviderStatus,
    ProviderWorkIdentitySetAdmission,
    PublicationDateRelation,
    RecordingCorroboration,
    RecordingLookupHint,
    ReportSizeError,
    ReportValueError,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    WorkIdentityContradiction,
    alternative_lane_identity,
    audio_set_identity,
    candidate_asins,
    canonical_asin,
    canonical_json,
    companion_discovery_title,
    companion_isbn_books,
    companion_isbn_claims,
    companion_isbn_lane,
    complete_creator_identity_bindings,
    default_target_fields,
    derive_field_results,
    discovery_lane_identity,
    dramatised_cut_evidence,
    echoed_target_values,
    edition_marketplace_evidence,
    identifier_only_candidate,
    isbn_family,
    lane_dispatch_outcome,
    local_identifier_asins,
    normalize_title,
    planned_companion_isbn_lane,
    provider_candidate_exact_work_identity_admission,
    provider_candidate_set_exact_work_identity_admission,
    provider_candidate_set_work_identity_admission,
    provider_candidate_work_identity_contradiction,
    provider_lane_candidate_reference,
    recording_corroboration,
    recording_variant_conflict,
    spelled_another_way,
    starvation_backed,
    surviving_discovery_titles,
    target_performance_claims,
    target_work_identity_context,
    title_key,
    validate_provider_access_time,
    work_discovery_lane_payloads,
    work_ladder_diagnostics,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLink,
    OwnerLinkLookup,
    link_record_identity,
    owner_link_anchors,
)
from mechanical_librarian.domain.proposal_set import admitted_source_records
from mechanical_librarian.domain.validation import (
    nonempty_text,
    optional,
    tuple_of,
)
from mechanical_librarian.domain.work_identity import (
    CORROBORATED_TITLE_PRODUCTION,
    WorkDispatchLineage,
    WorkQuery,
    WorkTitleTransformationLineage,
    comparison_author,
    replay_provider_work_identity_admission,
    work_query_ladder,
)

if TYPE_CHECKING:
    from mechanical_librarian.application.owner_link_preparation import (
        OwnerLinkPhase,
    )


class MetadataReportError(RuntimeError):
    """A value-free operational failure at the command boundary."""


class PersistedStateRefusal(MetadataReportError):
    """Startup refuses a database another build made, with the owner's guidance.

    The one family a startup refusal raises (ADR-0108): first-boot detection
    passes it through unchanged and the container prints its message. It is a
    ``MetadataReportError``, so every open path that re-raises those carries it
    as it is.
    """


class LedgerRebuildRequired(PersistedStateRefusal):
    """The ledger is another format, or the database has no ledger record."""

    def __init__(self) -> None:
        super().__init__(
            "This database is from a build this one cannot read, so it needs a "
            "clean rebuild. Upgrades has the steps."
        )


class LedgerAltered(PersistedStateRefusal):
    """A ledger object of this build's format is missing or stored
    otherwise: the records were changed by hand or by another tool.

    The container prints it as one line, in the words ``regenerate-derived``
    uses for the same case (#2379).
    """

    def __init__(self) -> None:
        super().__init__(
            "The database's records do not match this build, so nothing was "
            "changed. Start the build that made it, or restore your backup of /data."
        )


class LedgerFromNewerBuild(PersistedStateRefusal):
    """The ledger is a later format than this build's: a newer build
    upgraded the database, so going back means that build or its restore
    point, never a clean rebuild (#2152)."""

    def __init__(self) -> None:
        super().__init__(
            "This database was upgraded by a newer build. Start that build "
            "again, or put back the restore point. Upgrades has the steps."
        )


# The command the refusal names; the upgrade waiting page sets it as code.
REGENERATE_DERIVED_COMMAND = (
    "docker compose run --rm mechanical-librarian regenerate-derived"
)


class DerivedRegenerationRequired(PersistedStateRefusal):
    """The ledger is this build's; what preparation made is another build's."""

    def __init__(self) -> None:
        super().__init__(
            "This database was prepared by another build. Stop the container, "
            f"run {REGENERATE_DERIVED_COMMAND}, "
            "then start it again. Upgrades has the steps."
        )


class DerivedIndexUpdateRequired(DerivedRegenerationRequired):
    """Only plain indexes on derived tables differ from this build's.

    ``regenerate-derived`` updates them in place, so startup names that
    command, in the same words as for another build's derived partition, and
    changes nothing (#2149).
    """


class LedgerMigrationRequired(DerivedRegenerationRequired):
    """The ledger is an earlier format this build's migrations reach.

    ``regenerate-derived`` migrates it, so startup names that command, in
    the same words as for another build's derived partition.
    """


class DatabaseBusyError(MetadataReportError):
    """Another connection held the database while it was being opened.

    Raised once the attempt's own connection is closed, so nothing changed and
    the same open can be tried again (#2963).
    """

    def __init__(self) -> None:
        super().__init__("database is unavailable or incompatible")


class ReportStorageError(MetadataReportError):
    """The report store could not publish; ``busy`` says it may succeed later.

    ``busy`` is true only for SQLite busy or locked contention after the
    publication's transaction was proven released, so nothing was written and
    the work can be retried. Every other storage failure is lasting (#2024).
    """

    def __init__(self, *, busy: bool) -> None:
        super().__init__("report publication failed")
        self.busy = busy


class ReportNotFoundError(MetadataReportError):
    """The requested immutable report is absent from retained storage."""


class ProposalNotFoundError(MetadataReportError):
    """The requested immutable proposal is absent from retained storage."""


class UnsupportedMediaError(MetadataReportError):
    pass


class ItemInspectionError(MetadataReportError):
    def __init__(self, outcome: object = None) -> None:
        super().__init__("EPUB inspection failed")
        self.outcome = outcome


class AudioItemInspectionError(ItemInspectionError):
    """One audiobook item could not be inspected, with its closed outcome.

    ``track`` names the ordinal that stopped a composed item, so an owner is
    told which of a hundred files could not be read rather than that the item
    could not be.  It is ``None`` for a single-file item, which has no ordinal
    to name, and for a bound the whole item exceeded.
    """

    def __init__(self, outcome: object = None, track: int | None = None) -> None:
        super().__init__(outcome)
        self.track = track


class ArtifactAuthorityError(MetadataReportError):
    pass


class CurrentnessError(MetadataReportError):
    pass


class TargetNotFoundError(MetadataReportError):
    """The exact target item no longer exists at the supported service API."""


class CredentialError(MetadataReportError):
    def __init__(self, message: str, *, provider: str | None = None) -> None:
        super().__init__(message)
        self.provider = provider


class CoverTimeoutError(MetadataReportError):
    """The bounded cover-acquisition aggregate deadline elapsed."""


class CoverSourceChangedError(MetadataReportError):
    """The target's declared cover changed during its raw acquisition bracket."""


class CoverReadError(MetadataReportError):
    """A raw target cover reached a closed terminal acquisition outcome."""

    def __init__(self, state: str) -> None:
        self.state = state
        super().__init__("target cover is unavailable")


@dataclass(frozen=True, slots=True)
class TargetFile:
    identity: str
    relative_path: str
    format: str
    # The track number the target itself parsed for this file, where it read
    # one, and the disc that number counts within.  They order nothing -- the
    # service's own list order is the order -- and exist so a set missing a
    # part can be observed rather than assumed (#1343).
    sequence: int | None = None
    disc: int | None = None


@dataclass(frozen=True, slots=True)
class TargetCover:
    """Opaque target cover tuple retained solely for a before/after drift check."""

    identity: str
    path: str
    item: str = ""


@dataclass(frozen=True, slots=True)
class TargetSnapshot:
    media_kind: str
    title: str | None
    files: tuple[TargetFile, ...]
    cover: TargetCover | None = None
    fields: tuple[TargetField, ...] = ()
    # The one EPUB an audiobook item holds beside its tracks, read only as
    # corroborating evidence and never prepared on its own (#1319).
    companion: TargetFile | None = None
    # The item's full file list as bare names, which tells an audiobook's own
    # files from another item's in a shared folder (#1481).  `None` when the
    # target stated none this build could read, which fails closed.
    own_file_names: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if not optional(tuple_of(nonempty_text))(self.own_file_names):
            raise MetadataReportError("target file names are invalid")
        if not self.fields:
            object.__setattr__(self, "fields", default_target_fields(self.title))
        if self.companion is not None and (
            self.media_kind != "audiobook"
            or type(self.companion) is not TargetFile
            or self.companion.format != "epub"
        ):
            raise MetadataReportError("target companion ebook is inconsistent")
        facts = TargetFacts("snapshot", "snapshot", "snapshot", self.fields)
        if self.cover is None and facts.fields[-1].state is TargetFieldState.VALUE:
            raise MetadataReportError("target cover field is inconsistent")


def _validate_recording_context(
    audio: AudioFacts | None, title: str | None, authors: tuple[str, ...]
) -> None:
    """Keep discovery and physical lookup context on the same complete boundary."""
    if (
        (audio is not None and type(audio) is not AudioFacts)
        or type(authors) is not tuple
        or any(type(value) is not str for value in authors)
        or (title is not None and type(title) is not str)
        or (title is None) != (not authors)
    ):
        raise MetadataReportError("recording context is invalid")
    if title is not None:
        normalize_title(title)
        for author in authors:
            normalize_title(author)
        if len({title_key(value) for value in authors}) != len(authors):
            raise MetadataReportError("recording context is invalid")


@dataclass(frozen=True, slots=True)
class MetadataLookup:
    """One closed provider lookup, independent of provider wire shape."""

    kind: ProviderQueryKind
    local_claims: tuple[LocalClaim, ...]
    title: str | None = None
    authors: tuple[str, ...] = ()
    matched_family: str | None = None

    audio: AudioFacts | None = None
    work_title: str | None = None
    work_authors: tuple[str, ...] = ()
    requested_asin: str | None = None
    # Set only on an audiobook's alternative WORK lane, whose title is a
    # discovery title rather than the target's own (#1255).
    title_basis: str | None = None
    # The target's narrators and series an audiobook plan carries for the
    # corroborated admission rule (#1307); `None` on every other plan.
    recording_corroboration: RecordingCorroboration | None = None
    # A retry that cannot see every exact path withholds the rule itself but
    # still walks the asserted lane's full ladder (#1307).
    corroborated_rule: bool = True
    # The library's declared languages, which an audiobook's recording-conflict
    # check holds a product to when the item states no language (#1315).
    library_languages: tuple[str, ...] = ()
    # The target's language where an `.opf` or `.nfo` echoed it: withheld as
    # belief, it still refuses a product in another language (#1481).
    echoed_languages: tuple[str, ...] = ()
    # The target's narrators an `.opf` or `.nfo` echoed: withheld as belief,
    # they still refuse a carried product crediting nobody the recording does
    # (#1481). Never support.
    echoed_narrators: tuple[str, ...] = ()
    # An audiobook's companion EPUB (#1468): its ISBN may be asked and its
    # title may be an alternative, but its claims are never compared with a
    # provider's, so they are never `local_claims`.
    companion: CompanionEbook | None = None
    # The ASINs of the audio editions Hardcover lists under the book the
    # companion ISBN names, counted against the file (#1468). An identifier
    # lane admits such a product's work as it admits an alternative title's.
    companion_linked_asins: tuple[str, ...] = ()
    # The item's owner link (#1477): a key lookup reads it on a `link` lane,
    # and an identifier link's ISBN or ASIN is a lane input like a companion
    # claim, never a local claim.
    owner_link: OwnerLinkLookup | None = None
    # Whether the item's owner link stands (#1477, ADR-0104): an identifier
    # lane then admits by no title route of the item's own, its alternative
    # discovery titles or its companion EPUB's, only by the anchor's work.
    owner_link_stands: bool = False
    # The record a `record` lane reads by its key (#1353, ADR-0111); set on
    # that lane's lookup alone.
    carried_record: CarriedRecord | None = None

    @property
    def query_claims(self) -> tuple[LocalClaim, ...]:
        """The claims an identifier query may read: the companion's ISBN only
        on the companion's own ISBN lane, the owner link's identifier only on
        its own lane."""
        link = None if self.owner_link is None else self.owner_link.claim
        if link is not None and (
            (
                self.kind is ProviderQueryKind.ISBN
                and self.matched_family == link.canonical
            )
            or (
                self.kind is ProviderQueryKind.ASIN
                and self.requested_asin == link.canonical
            )
        ):
            return (*self.local_claims, link)
        lane = companion_isbn_lane(self.companion)
        if (
            self.kind is ProviderQueryKind.ISBN
            and lane is not None
            and self.matched_family == lane.matched_family
        ):
            return (*self.local_claims, *companion_isbn_claims(self.companion))
        return self.local_claims

    def __post_init__(self) -> None:
        _validate_recording_context(self.audio, self.work_title, self.work_authors)
        if (
            self.companion is not None
            and (type(self.companion) is not CompanionEbook or self.audio is None)
        ) or (
            type(self.companion_linked_asins) is not tuple
            or any(
                type(value) is not str or canonical_asin(value) != value
                for value in self.companion_linked_asins
            )
        ):
            raise MetadataReportError("provider lookup is invalid")
        if (
            self.recording_corroboration is not None
            and (
                type(self.recording_corroboration) is not RecordingCorroboration
                or self.audio is None
            )
        ) or (
            type(self.corroborated_rule) is not bool
            or not library_languages_valid(self.library_languages)
            or not tuple_of(nonempty_text)(self.echoed_languages)
            or not tuple_of(nonempty_text)(self.echoed_narrators)
            or type(self.kind) is not ProviderQueryKind
            or type(self.local_claims) is not tuple
            or any(type(value) is not LocalClaim for value in self.local_claims)
            or type(self.authors) is not tuple
            or any(type(value) is not str for value in self.authors)
            or self.title_basis is not None
            and (
                self.title_basis not in LANE_TITLE_BASES
                or self.kind is not ProviderQueryKind.WORK
                or self.audio is None
            )
        ):
            raise MetadataReportError("provider lookup is invalid")
        if self.requested_asin is not None and (
            self.kind is not ProviderQueryKind.ASIN
            or type(self.requested_asin) is not str
            or canonical_asin(self.requested_asin) != self.requested_asin
        ):
            raise MetadataReportError("provider lookup is invalid")
        if (
            (
                self.owner_link is not None
                and type(self.owner_link) is not OwnerLinkLookup
            )
            or (type(self.owner_link_stands) is not bool)
            or (
                self.kind is ProviderQueryKind.LINK
                and (self.owner_link is None or self.owner_link.claim is not None)
            )
            or (self.kind is ProviderQueryKind.RECORD)
            != (self.carried_record is not None)
            or (
                self.carried_record is not None
                and type(self.carried_record) is not CarriedRecord
            )
        ):
            raise MetadataReportError("provider lookup is invalid")
        if self.kind is ProviderQueryKind.ISBN:
            if self.title is not None or self.authors:
                raise MetadataReportError("provider lookup is invalid")
        elif self.kind in {ProviderQueryKind.WORK, ProviderQueryKind.RECORD}:
            # A record lane is admitted against the target's exact title and
            # creators, as a WORK lane is asked with them (#1353).
            if self.title is None or not self.authors:
                raise MetadataReportError("provider lookup is invalid")
            normalize_title(self.title)
            for author in self.authors:
                normalize_title(author)
        elif self.title is not None or self.authors or self.matched_family is not None:
            raise MetadataReportError("provider lookup is invalid")


# Each dispatched provider may spend at most this much of a preparation's
# 60-second aggregate (#1248). At the default 30-second request timeout one
# unresponsive endpoint outlasts the whole window and starves every provider
# after it; at 20 seconds a stalled first attempt leaves no room for a retry,
# so the provider ends inside its share and two slow providers still leave the
# next a full share. It matches the cover attempt window and stays independent
# of how many providers are configured.
_PROVIDER_DEADLINE_SHARE_SECONDS = 20.0
MAX_ISBN_DISCOVERY_LANES = 8


@dataclass(frozen=True, slots=True)
class MetadataDiscoveryLane:
    identity: str
    kind: ProviderQueryKind
    input_references: tuple[str, ...]
    matched_family: str | None = None
    canonical_isbns: tuple[str, ...] = ()
    title: str | None = None
    authors: tuple[str, ...] = ()
    canonical_asin: str | None = None
    title_basis: str | None = None
    # Set only on an ebook's asserted WORK lane asked with the EPUB's own
    # creators because the target names no author (#1380), and on a Kindle
    # file's header lane, asked with its own title and authors (#751).
    author_basis: str | None = None

    def __post_init__(self) -> None:
        if (
            not self.identity.startswith("lane_")
            or len(self.identity) != 69
            or any(
                character not in "0123456789abcdef"
                for character in self.identity.removeprefix("lane_")
            )
            or type(self.kind) is not ProviderQueryKind
            or self.kind
            not in {
                ProviderQueryKind.ISBN,
                ProviderQueryKind.WORK,
                ProviderQueryKind.ASIN,
                ProviderQueryKind.LINK,
                ProviderQueryKind.RECORD,
            }
            or type(self.input_references) is not tuple
            or tuple(sorted(set(self.input_references))) != self.input_references
            or self.title_basis is not None
            and (
                self.title_basis not in LANE_TITLE_BASES
                or self.kind is not ProviderQueryKind.WORK
            )
            or self.author_basis is not None
            and (
                self.author_basis
                not in {EPUB_CREATORS_AUTHOR_BASIS, KINDLE_HEADER_AUTHOR_BASIS}
                or self.kind is not ProviderQueryKind.WORK
                or self.title_basis is not None
            )
        ):
            raise MetadataReportError("provider discovery lane is invalid")
        if self.kind is ProviderQueryKind.ISBN:
            if (
                self.matched_family is None
                or not self.canonical_isbns
                or self.title is not None
                or self.authors
                or self.canonical_asin is not None
            ):
                raise MetadataReportError("provider discovery lane is invalid")
        elif self.kind is ProviderQueryKind.ASIN:
            # One ASIN is one product lookup, so it is one lane. The value is
            # canonical rather than shape-filtered: an ISBN-10-shaped ASIN is a
            # genuine audiobook identifier (ADR-0061).
            if (
                self.canonical_asin is None
                or canonical_asin(self.canonical_asin) != self.canonical_asin
                or self.matched_family is not None
                or self.canonical_isbns
                or self.title is not None
                or self.authors
                or not self.input_references
            ):
                raise MetadataReportError("provider discovery lane is invalid")
        elif self.kind is ProviderQueryKind.LINK:
            # A key lookup is asked with the owner's link alone (#1477).
            if (
                self.input_references
                or self.matched_family is not None
                or self.canonical_isbns
                or self.title is not None
                or self.authors
                or self.canonical_asin is not None
            ):
                raise MetadataReportError("provider discovery lane is invalid")
        elif self.kind is ProviderQueryKind.RECORD:
            # A carried record is read by its key alone and admitted against
            # the target's exact title and creators (#1353).
            if (
                self.input_references
                or self.matched_family is not None
                or self.canonical_isbns
                or self.title is None
                or not self.authors
                or self.canonical_asin is not None
            ):
                raise MetadataReportError("provider discovery lane is invalid")
        elif (
            self.matched_family is not None
            or self.canonical_isbns
            or self.title is None
            or not self.authors
            or self.canonical_asin is not None
        ):
            raise MetadataReportError("provider discovery lane is invalid")


def _metadata_discovery_query_count(
    lanes: tuple[MetadataDiscoveryLane, ...], *, audiobook: bool = False
) -> int:
    # An audiobook's asserted lane is counted with its leading-number rung
    # (#1307), which only the catalogue walks, so the bound holds for it.
    return sum(
        len(
            work_query_ladder(
                lane.title,
                lane.authors,
                audiobook=audiobook,
                leading_number=audiobook and lane.title_basis is None,
            )
        )
        if lane.kind is ProviderQueryKind.WORK and lane.title is not None
        else 1
        for lane in lanes
    )


@dataclass(frozen=True, slots=True)
class MetadataDiscoveryPlan:
    local_claims: tuple[LocalClaim, ...]
    lanes: tuple[MetadataDiscoveryLane, ...]
    overflow: bool = False

    audio: AudioFacts | None = None
    work_title: str | None = None
    work_authors: tuple[str, ...] = ()
    recording_corroboration: RecordingCorroboration | None = None
    corroborated_rule: bool = True
    library_languages: tuple[str, ...] = ()
    echoed_languages: tuple[str, ...] = ()
    echoed_narrators: tuple[str, ...] = ()
    # See `MetadataLookup`: the companion EPUB and the ASINs its book links.
    companion: CompanionEbook | None = None
    companion_linked_asins: tuple[str, ...] = ()
    # See `MetadataLookup`: the item's owner link (#1477).
    owner_link: OwnerLinkLookup | None = None
    owner_link_stands: bool = False
    # See `MetadataLookup`: the record one binding's `record` lane reads, on
    # that binding's plan alone (`record_lookup_plan`, #1353).
    carried_record: CarriedRecord | None = None

    def __post_init__(self) -> None:
        _validate_recording_context(self.audio, self.work_title, self.work_authors)
        if type(self.owner_link_stands) is not bool:
            raise MetadataReportError("provider discovery plan is invalid")
        records = tuple(
            lane for lane in self.lanes if lane.kind is ProviderQueryKind.RECORD
        )
        if (
            self.carried_record is not None
            and type(self.carried_record) is not CarriedRecord
        ) or (
            records
            and (
                len(records) != 1
                or self.carried_record is None
                or records[0].identity != self.carried_record.lane_identity
            )
        ):
            raise MetadataReportError("provider discovery plan is invalid")
        if (
            self.companion is not None
            and (type(self.companion) is not CompanionEbook or self.audio is None)
        ) or (
            type(self.companion_linked_asins) is not tuple
            or any(
                type(value) is not str or canonical_asin(value) != value
                for value in self.companion_linked_asins
            )
        ):
            raise MetadataReportError("provider discovery plan is invalid")
        if (
            self.recording_corroboration is not None
            and (
                type(self.recording_corroboration) is not RecordingCorroboration
                or self.audio is None
            )
        ) or (
            type(self.corroborated_rule) is not bool
            or not library_languages_valid(self.library_languages)
            or not tuple_of(nonempty_text)(self.echoed_languages)
            or not tuple_of(nonempty_text)(self.echoed_narrators)
            or type(self.local_claims) is not tuple
            or any(type(value) is not LocalClaim for value in self.local_claims)
            or type(self.lanes) is not tuple
            or any(type(value) is not MetadataDiscoveryLane for value in self.lanes)
            or len(self.lanes) > MAX_ISBN_DISCOVERY_LANES + 1 + len(records)
            or _metadata_discovery_query_count(
                self.lanes, audiobook=self.audio is not None
            )
            > MAX_PROVIDER_DISCOVERY_QUERIES
            or tuple(value.identity for value in self.lanes)
            != tuple(sorted({value.identity for value in self.lanes}))
            or type(self.overflow) is not bool
            or (self.overflow and self.lanes)
        ):
            raise MetadataReportError("provider discovery plan is invalid")
        known = {value.reference for value in self.local_claims}
        companion = companion_isbn_lane(self.companion)
        # A companion claim stands behind an ISBN lane only as the companion's
        # own ISBN lane (#1468); its title and creators may stand behind the
        # WORK lane they ask and the product lanes that search fed.
        companion_references = (
            set()
            if self.companion is None
            else {value.reference for value in self.companion.claims}
        )
        if any(
            set(lane.input_references) & companion_references
            and lane.kind is ProviderQueryKind.ISBN
            and not (companion is not None and lane.identity == companion.identity)
            for lane in self.lanes
        ):
            raise MetadataReportError("provider discovery plan is invalid")
        known |= companion_references
        # The owner's identifier link stands behind its own lane (#1477).
        link_claim = None if self.owner_link is None else self.owner_link.claim
        if link_claim is not None:
            known.add(link_claim.reference)
        asin_lanes = tuple(
            lane for lane in self.lanes if lane.kind is ProviderQueryKind.ASIN
        )
        if (
            any(not set(lane.input_references).issubset(known) for lane in self.lanes)
            or (
                len(
                    {
                        lane.matched_family
                        for lane in self.lanes
                        if lane.kind is ProviderQueryKind.ISBN
                    }
                )
                != sum(lane.kind is ProviderQueryKind.ISBN for lane in self.lanes)
            )
            # One asserted WORK lane and, on an audiobook plan only, one
            # alternative beside or instead of it. A Kindle file's header lane
            # (#751) is a second ebook search beside the asserted lane.
            or sum(
                lane.kind is ProviderQueryKind.WORK
                and lane.title_basis is None
                and lane.author_basis != KINDLE_HEADER_AUTHOR_BASIS
                for lane in self.lanes
            )
            > 1
            or sum(
                lane.author_basis == KINDLE_HEADER_AUTHOR_BASIS for lane in self.lanes
            )
            > (0 if self.audio is not None else 1)
            or sum(lane.title_basis is not None for lane in self.lanes)
            > (0 if self.audio is None else 1)
            or (
                self.audio is not None
                and any(lane.author_basis is not None for lane in self.lanes)
            )
            or len(asin_lanes) > MAX_ASIN_DISCOVERY_LANES
            or len({lane.canonical_asin for lane in asin_lanes}) != len(asin_lanes)
        ):
            raise MetadataReportError("provider discovery plan is invalid")


@dataclass(frozen=True, slots=True)
class ProviderLaneResult:
    lane: MetadataDiscoveryLane
    status: ProviderStatus
    candidates: tuple[ProviderCandidate, ...] = ()
    accessed_at: str | None = None
    edition_enrichment_overflow: EditionEnrichmentOverflow | None = None
    diagnostics: tuple[FailureDiagnostic, ...] = ()
    dispatch_lineage: WorkDispatchLineage | None = None
    transformation_lineage: WorkTitleTransformationLineage | None = None

    recording_lookup_candidates: tuple[ProviderCandidate, ...] = ()
    exhausted_dispatch: tuple[WorkDispatchLineage, ...] = ()
    recording_lookup_hints: tuple[RecordingLookupHint, ...] = ()
    # Set only by a retry successor carrying a lane's persisted record over.
    dispatch: ProviderLaneDispatch | None = None
    # What an ASIN lane refused, with its claims (#1307).
    refused_products: tuple[ProviderCandidate, ...] = ()
    # Hardcover audio editions of this WORK lane's admitted books (#962), or
    # of the book the companion ISBN lane kept (#1468).
    audio_editions: tuple[ProviderCandidate, ...] = ()
    # How an ASIN lane kept each recording (#1723), as sorted (product
    # identity, admission basis) pairs. A WORK lane's route is its title
    # basis, which `provider_observation` reads off the lane.
    admission_bases: tuple[tuple[str, str], ...] = ()
    # Set only by a retry successor carrying a lane's persisted record over:
    # `admission_bases` is then that lane's own values verbatim, a WORK
    # lane's included, rather than read again off the merged products.
    admission_bases_recorded: bool = False
    # A WORK lane's refused answers (#1355): every product set admission
    # refused on the rungs it walked, de-duplicated by identity in rung order.
    identity_refused_candidates: tuple[ProviderCandidate, ...] = ()
    # Set only by a retry successor carrying a lane's persisted record over:
    # the refused identities that lane added whose records its observation
    # no longer holds, so they stay counted as truncated.
    identity_refused_dropped: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        refused = tuple(value.identity for value in self.identity_refused_candidates)
        if (
            type(self.identity_refused_candidates) is not tuple
            or any(
                type(value) is not ProviderCandidate
                for value in self.identity_refused_candidates
            )
            or type(self.identity_refused_dropped) is not tuple
            or any(type(value) is not str for value in self.identity_refused_dropped)
            or len({*refused, *self.identity_refused_dropped})
            != len(refused) + len(self.identity_refused_dropped)
            or len(refused) + len(self.identity_refused_dropped)
            > MAX_IDENTITY_REFUSED_PER_LANE
            or (
                (refused or self.identity_refused_dropped)
                and (
                    self.lane.kind is not ProviderQueryKind.WORK
                    or self.status is not ProviderStatus.NO_MATCH
                )
            )
        ):
            raise MetadataReportError("provider lane result is invalid")
        if (
            type(self.admission_bases_recorded) is not bool
            or type(self.admission_bases) is not tuple
            or any(
                type(value) is not tuple
                or len(value) != 2
                or type(value[0]) is not str
                or value[1] not in RECORDING_ADMISSION_BASES
                for value in self.admission_bases
            )
            or self.admission_bases != tuple(sorted(dict(self.admission_bases).items()))
            or (
                self.admission_bases
                and self.lane.kind is not ProviderQueryKind.ASIN
                and not (
                    self.admission_bases_recorded
                    and self.lane.kind is ProviderQueryKind.WORK
                )
            )
            or not {identity for identity, _ in self.admission_bases}.issubset(
                {value.identity for value in self.candidates}
            )
        ):
            raise MetadataReportError("provider lane result is invalid")
        if (
            type(self.audio_editions) is not tuple
            or len(self.audio_editions) > MAX_AUDIO_EDITIONS
            or any(
                type(value) is not ProviderCandidate for value in self.audio_editions
            )
            or self.audio_editions
            and (
                # A WORK lane's books, the companion ISBN's book (#1468), or
                # the book an owner's work link names (#1477).
                self.lane.kind
                not in {
                    ProviderQueryKind.WORK,
                    ProviderQueryKind.ISBN,
                    ProviderQueryKind.LINK,
                    ProviderQueryKind.RECORD,
                }
                or self.status is not ProviderStatus.CANDIDATES
                or not {value.work_identity for value in self.audio_editions}.issubset(
                    {value.identity for value in self.candidates}
                )
            )
        ):
            raise MetadataReportError("provider lane result is invalid")
        if (
            type(self.refused_products) is not tuple
            or len(self.refused_products) > MAX_CANDIDATES
            or any(
                type(value) is not ProviderCandidate for value in self.refused_products
            )
            or self.refused_products
            and (
                self.lane.kind is not ProviderQueryKind.ASIN
                or not {value.identity for value in self.refused_products}.issubset(
                    {value.identity for value in self.candidates}
                )
            )
        ):
            raise MetadataReportError("provider lane result is invalid")
        if (
            type(self.lane) is not MetadataDiscoveryLane
            or type(self.status) is not ProviderStatus
            or type(self.candidates) is not tuple
            or any(type(value) is not ProviderCandidate for value in self.candidates)
            or type(self.recording_lookup_candidates) is not tuple
            or len(self.recording_lookup_candidates) > MAX_CANDIDATES
            or any(
                type(value) is not ProviderCandidate
                for value in self.recording_lookup_candidates
            )
            or (
                self.recording_lookup_candidates
                and (
                    self.lane.kind is not ProviderQueryKind.WORK
                    or self.status is not ProviderStatus.NO_MATCH
                    or self.dispatch_lineage is not None
                    or self.transformation_lineage is not None
                )
            )
            or (self.status is ProviderStatus.CANDIDATES) != bool(self.candidates)
            or not diagnostics_are_canonical(self.diagnostics)
            or any(
                value.component is not FailureComponent.PROVIDER
                or value.stage
                not in {
                    FailureStage.EXECUTION,
                    FailureStage.IDENTITY,
                    FailureStage.LOOKUP,
                    FailureStage.REQUEST,
                    FailureStage.RESPONSE,
                }
                or value.current is not None
                for value in self.diagnostics
            )
            or (
                self.dispatch_lineage is not None
                and (
                    type(self.dispatch_lineage) is not WorkDispatchLineage
                    or self.lane.kind is not ProviderQueryKind.WORK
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
                    or self.lane.kind is not ProviderQueryKind.WORK
                )
            )
            or (
                self.edition_enrichment_overflow is not None
                and (
                    type(self.edition_enrichment_overflow)
                    is not EditionEnrichmentOverflow
                    or self.status is not ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
                    or self.candidates
                )
            )
            or type(self.exhausted_dispatch) is not tuple
            or any(
                type(value) is not WorkDispatchLineage
                for value in self.exhausted_dispatch
            )
            or (
                self.exhausted_dispatch
                and (
                    self.lane.kind is not ProviderQueryKind.WORK
                    or self.status is not ProviderStatus.NO_MATCH
                    or self.dispatch_lineage is not None
                )
            )
            or type(self.recording_lookup_hints) is not tuple
            or (
                self.recording_lookup_hints
                and (
                    self.lane.kind is not ProviderQueryKind.WORK
                    or self.lane.title_basis is not None
                    or len(self.recording_lookup_hints) > MAX_RECORDING_LOOKUP_HINTS
                    or any(
                        type(value) is not RecordingLookupHint
                        for value in self.recording_lookup_hints
                    )
                    or tuple(value.asin for value in self.recording_lookup_hints)
                    != tuple(
                        sorted({value.asin for value in self.recording_lookup_hints})
                    )
                    or not (
                        (
                            self.status is ProviderStatus.NO_MATCH
                            and self.exhausted_dispatch
                        )
                        or (
                            self.status is ProviderStatus.CANDIDATES
                            and self.dispatch_lineage is not None
                        )
                    )
                )
            )
        ):
            raise MetadataReportError("provider lane result is invalid")
        if (
            self.dispatch is not None
            and type(self.dispatch) is not ProviderLaneDispatch
        ):
            raise MetadataReportError("provider lane result is invalid")
        if self.accessed_at is not None:
            validate_provider_access_time(self.accessed_at)


def _work_discovery_lanes(
    target_fields: tuple[TargetField, ...],
    local_claims: tuple[LocalClaim, ...],
    audio: AudioFacts | None = None,
    companion: CompanionEbook | None = None,
    *,
    anchored: bool = False,
    anchor: tuple[str, tuple[str, ...]] | None = None,
) -> tuple[MetadataDiscoveryLane, ...]:
    """Build the WORK lanes both media plans share from one payload set."""
    return tuple(
        MetadataDiscoveryLane(
            payload.identity,
            ProviderQueryKind.WORK,
            payload.input_references,
            title=payload.title,
            authors=payload.authors,
            title_basis=payload.title_basis,
            author_basis=payload.author_basis,
        )
        for payload in work_discovery_lane_payloads(
            target_fields,
            local_claims,
            None if audio is None else audio.discovery_titles,
            companion,
            anchored=anchored,
            anchor=anchor,
        )
    )


def metadata_discovery_plan(
    target: TargetSnapshot,
    local_claims: tuple[LocalClaim, ...],
    *,
    library_languages: tuple[str, ...] = (),
    anchored: bool = False,
    anchor: tuple[str, tuple[str, ...]] | None = None,
) -> MetadataDiscoveryPlan:
    """Plan one ebook's discovery.

    `library_languages` ride on the plan for the providers that read them;
    neither a lane's identity nor a report's replay reads them (#1380). While
    an owner link anchors, the WORK lane asks with its `anchor` (#1477).
    """
    families: dict[str, list[LocalClaim]] = {}
    for claim in local_claims:
        # A Kindle header's ISBN is recorded unlabelled and opens no lane
        # (#751).
        if (
            claim.kind is ClaimKind.ISBN
            and claim.canonical is not None
            and claim.basis != KINDLE_HEADER_BASIS
            and (family := isbn_family(claim.canonical)) is not None
        ):
            families.setdefault(family, []).append(claim)
    if len(families) > MAX_ISBN_DISCOVERY_LANES:
        return MetadataDiscoveryPlan(
            local_claims, (), True, library_languages=library_languages
        )

    lanes: list[MetadataDiscoveryLane] = []
    for family, claims in sorted(families.items()):
        references = tuple(sorted(claim.reference for claim in claims))
        canonical_isbns = tuple(
            sorted({claim.canonical for claim in claims if claim.canonical is not None})
        )
        identity = discovery_lane_identity(
            {
                "canonical_isbns": list(canonical_isbns),
                "input_references": list(references),
                "kind": ProviderQueryKind.ISBN.value,
                "matched_family": family,
            }
        )
        lanes.append(
            MetadataDiscoveryLane(
                identity,
                ProviderQueryKind.ISBN,
                references,
                family,
                canonical_isbns,
            )
        )

    lanes.extend(
        _work_discovery_lanes(
            target.fields, local_claims, anchored=anchored, anchor=anchor
        )
    )
    ordered_lanes = tuple(sorted(lanes, key=lambda value: value.identity))
    # A Kindle header lane (#751) is only a second search: where it would
    # take the plan past its query bound it is left out, rather than costing
    # the item every search it could otherwise make.
    if _metadata_discovery_query_count(ordered_lanes) > MAX_PROVIDER_DISCOVERY_QUERIES:
        ordered_lanes = tuple(
            lane
            for lane in ordered_lanes
            if lane.author_basis != KINDLE_HEADER_AUTHOR_BASIS
        )
    if _metadata_discovery_query_count(ordered_lanes) > MAX_PROVIDER_DISCOVERY_QUERIES:
        return MetadataDiscoveryPlan(
            local_claims, (), True, library_languages=library_languages
        )
    return MetadataDiscoveryPlan(
        local_claims, ordered_lanes, library_languages=library_languages
    )


def provider_discovery_lane_order(
    plan: MetadataDiscoveryPlan,
) -> tuple[MetadataDiscoveryLane, ...]:
    """Schedule one unambiguous ISBN lane before its optional work fallback.

    An audiobook's alternative WORK lane always follows its asserted one,
    whose result decides whether the alternative is dispatched at all. An
    audiobook's product lane -- the carried one beside a search (#1316) --
    precedes every WORK lane, so a request budget or deadline that runs out
    can only ever starve the search. A carried record's lane follows every
    other, since the source's search decides whether it is asked (#1353).
    """
    eligible = _eligible_isbn_lane(plan)
    audiobook = plan.audio is not None
    if (
        eligible is None
        and plan.carried_record is None
        and all(lane.title_basis is None for lane in plan.lanes)
        and not (
            audiobook
            and any(
                lane.kind in {ProviderQueryKind.ASIN, ProviderQueryKind.ISBN}
                for lane in plan.lanes
            )
        )
    ):
        return plan.lanes
    return tuple(
        sorted(
            plan.lanes,
            key=lambda lane: (
                lane.kind is ProviderQueryKind.RECORD,
                audiobook and lane.kind is not ProviderQueryKind.ASIN,
                # The companion ISBN lane (#1468) follows any product lane
                # and precedes the searches.
                audiobook and lane.kind is ProviderQueryKind.WORK,
                eligible is not None and lane.kind is ProviderQueryKind.WORK,
                eligible is not None and lane is not eligible,
                lane.title_basis is not None,
            ),
        )
    )


def alternative_work_lane_permitted(
    plan: MetadataDiscoveryPlan, asserted: ProviderLaneResult | None
) -> bool:
    """Permit the alternative WORK lane only after an asserted lane found nothing.

    No match -- an empty ladder or one whose every product admission refused
    -- is the only asserted outcome that permits it, and a plan whose series
    collapse dropped the asserted lane permits it outright. A failure, an
    overflow or insufficient input is never reclassified as permission.
    """
    return not any(
        lane.kind is ProviderQueryKind.WORK and lane.title_basis is None
        for lane in plan.lanes
    ) or (asserted is not None and asserted.status is ProviderStatus.NO_MATCH)


def asin_fallback_lane(
    plan: MetadataDiscoveryPlan, lane: MetadataDiscoveryLane
) -> bool:
    """Whether `lane` is a title-and-author fallback beside an item's own ASIN.

    An item whose tag, sidecar or bracketed path names its product still
    carries its WORK lanes, so a wrong ASIN cannot lock it out of search
    (#1879). Only the Audible catalogue is handed them, and it asks them only
    once `asin_fallback_permitted` holds.
    """
    own = local_identifier_asins(plan.local_claims)
    return lane.kind is ProviderQueryKind.WORK and any(
        planned.kind is ProviderQueryKind.ASIN and planned.canonical_asin in own
        for planned in plan.lanes
    )


def asin_fallback_permitted(
    plan: MetadataDiscoveryPlan, results: list[ProviderLaneResult]
) -> bool:
    """Permit the fallback WORK lanes once no own-ASIN lookup kept a recording.

    Every lane for one of the item's own ASINs must have been observed and
    ended `no_match`, or answered with products of which it kept none as the
    recording (`admission_bases` empty: every one refused on the tight runtime
    band or a recording conflict). A failure, an overflow, a malformed answer
    or a missing result is never reclassified as permission. A plan with no
    own-ASIN lane -- a carried, fed or retry-narrowed one -- permits it outright.
    """
    own = local_identifier_asins(plan.local_claims)
    observed = {result.lane.identity: result for result in results}
    return all(
        (result := observed.get(lane.identity)) is not None
        and (
            result.status is ProviderStatus.NO_MATCH
            or (
                result.status is ProviderStatus.CANDIDATES
                and not result.admission_bases
            )
        )
        for lane in plan.lanes
        if lane.kind is ProviderQueryKind.ASIN and lane.canonical_asin in own
    )


def corroborated_rule_permitted(
    plan: MetadataDiscoveryPlan, results: list[ProviderLaneResult]
) -> bool:
    """Permit the asserted lane's corroborated rule once every exact path refused.

    Exact admission wins on every lane (#1307): every alternative WORK lane the
    plan carries must have been observed and ended `no_match`, and no ASIN
    lane, the carried one included, may have answered with a product, even one
    kept only as its identifier (a narrator-refused carried product, #1316). A
    failed ASIN lookup is no answer and does not block. A WORK lane that failed, was
    suppressed or is missing from `results` blocks the rule rather than
    standing in for a refusal.
    """
    observed = {result.lane.identity: result for result in results}
    return (
        plan.corroborated_rule
        and all(
            (result := observed.get(lane.identity)) is not None
            and result.status is ProviderStatus.NO_MATCH
            for lane in plan.lanes
            if lane.kind is ProviderQueryKind.WORK and lane.title_basis is not None
        )
        and not any(
            result.lane.kind is ProviderQueryKind.ASIN
            and result.status is ProviderStatus.CANDIDATES
            for result in results
        )
    )


def identifier_suppresses_discovery(
    plan: MetadataDiscoveryPlan,
    results: list[ProviderLaneResult],
    lane: MetadataDiscoveryLane,
) -> bool:
    """Keep discovery unspent only after one applicable identifier result.

    An audiobook's alternative WORK lane is always left unspent here: only
    Audible dispatches it, so every adapter that asks suppresses it (#1255).
    """
    eligible = _eligible_isbn_lane(plan)
    # A Kindle header lane (#751) is suppressed exactly as the asserted lane
    # is, and is not a second work context the identifier is read against.
    work_contexts = tuple(
        (planned.title, planned.authors)
        for planned in plan.lanes
        if planned.kind is ProviderQueryKind.WORK
        and planned.title is not None
        and planned.title_basis is None
        and planned.author_basis != KINDLE_HEADER_AUTHOR_BASIS
    )
    applicable_identifier = (
        eligible is not None
        and len(work_contexts) == 1
        and any(
            result.lane.identity == eligible.identity
            and result.status is ProviderStatus.CANDIDATES
            and bool(result.candidates)
            and all(
                provider_candidate_work_identity_contradiction(
                    candidate, work_contexts[0][0], work_contexts[0][1]
                )
                is WorkIdentityContradiction.NOT_CONTRADICTED
                for candidate in result.candidates
            )
            and provider_candidate_set_exact_work_identity_admission(
                result.candidates,
                work_contexts[0][0],
                work_contexts[0][1],
                audiobook=plan.audio is not None,
            ).admitted
            for result in results
        )
    )
    return lane.title_basis is not None or (
        lane.kind is ProviderQueryKind.WORK
        and eligible is not None
        and applicable_identifier
        and not any(
            result.lane.kind is ProviderQueryKind.ISBN
            and result.lane.identity != eligible.identity
            and result.status in PROVIDER_RECOVERY_ELIGIBLE_STATUSES
            for result in results
        )
    )


def _eligible_isbn_lane(
    plan: MetadataDiscoveryPlan,
) -> MetadataDiscoveryLane | None:
    eligible = tuple(
        lane
        for lane in plan.lanes
        if lane.kind is ProviderQueryKind.ISBN
        and lane.matched_family in usable_isbn_families(plan.local_claims)
    )
    return eligible[0] if len(eligible) == 1 else None


def audiobook_discovery_plan(
    target: TargetSnapshot,
    local_claims: tuple[LocalClaim, ...],
    *,
    audio: AudioFacts | None = None,
    library_languages: tuple[str, ...] = (),
    companion: CompanionEbook | None = None,
    anchored: bool = False,
    anchor: tuple[str, tuple[str, ...]] | None = None,
) -> MetadataDiscoveryPlan:
    """Plan one audiobook's discovery from its own identifier surfaces.

    An audiobook's identifier is an ASIN, so each distinct canonical ASIN the
    local surfaces carry becomes one marketplace-resolved product lane. An item
    with no ASIN at all -- 57.6% of the reference library measured on #925 --
    falls back to the title and author lane, which is the only way discovery
    reaches it. An item that names its product is led by that lookup, but the
    ASIN is a hint rather than the only route: where the budget has room the
    plan also carries its title and author lanes, which only the Audible
    catalogue is handed and asks only when no own-ASIN lookup kept a
    recording (#1879, `asin_fallback_permitted`).

    An ASIN the target merely asserts is not one of these surfaces and never
    suppresses the search lane: it is fed to the per-ASIN providers afterwards,
    by `audiobook_asin_feed_plan`, where the runtime band still judges what it
    returns. The alternatives rule above is about *local* identifiers only.

    The search may carry a second, alternative WORK lane from the item's first
    surviving discovery title, dispatched only when the asserted lane finds
    nothing (`alternative_work_lane_permitted`), or alone when the asserted
    title collapses to a series name the target records (#1255).
    """
    context = metadata_lookup(target, ())
    # While an owner link anchors, every lookup admits against the linked
    # record's work rather than the target's, and against nothing while no
    # anchor was read: the local values never admit a record while the
    # owner's link stands (#1477, ADR-0104).
    work_title, work_authors = (
        (anchor if anchor is not None else (None, ()))
        if anchored
        else (context.title, context.authors)
    )
    if audio is not None:
        # The plan keeps only the discovery titles a lane may ask, so every
        # lookup it hands out reads the alternative title the lane asks
        # (#1255), and a carried lookup re-verifies against it (#1316).
        # The companion EPUB's title is asked first among them (#1468).
        companion_title = companion_discovery_title(companion)
        audio = replace(
            audio,
            discovery_titles=surviving_discovery_titles(
                (
                    audio.discovery_titles
                    if companion_title is None
                    else (companion_title, *audio.discovery_titles)
                ),
                target.fields,
            ),
        )
    canonical_asins = sorted(local_identifier_asins(local_claims))
    if len(canonical_asins) > MAX_ASIN_DISCOVERY_LANES:
        return MetadataDiscoveryPlan(
            local_claims,
            (),
            True,
            audio,
            work_title,
            work_authors,
            library_languages=library_languages,
        )
    lanes: list[MetadataDiscoveryLane] = []
    for asin in canonical_asins:
        references = tuple(
            sorted(
                claim.reference
                for claim in local_claims
                if claim.kind is ClaimKind.ASIN
                and claim.basis not in ASSERTED_ASIN_BASES
                and canonical_asin(claim.canonical) == asin
            )
        )
        lanes.append(_asin_discovery_lane(asin, references))
    work = _work_discovery_lanes(
        target.fields,
        local_claims,
        audio,
        companion,
        anchored=anchored,
        anchor=anchor,
    )
    if not lanes:
        lanes.extend(work)
    # The companion EPUB's ISBN asks for the book beside whichever lanes the
    # recording's own surfaces planned (#1468). It never replaces them: an
    # ebook's identifier cannot stand in for a search for the recording, so
    # it is added only where the budget still has room, and never overflows
    # a plan that fits without it.
    isbn = (
        None
        if audio is None
        else planned_companion_isbn_lane(
            target.fields, local_claims, audio.discovery_titles, companion
        )
    )
    if isbn is not None:
        lanes.append(
            MetadataDiscoveryLane(
                isbn.identity,
                ProviderQueryKind.ISBN,
                isbn.input_references,
                isbn.matched_family,
                isbn.canonical_isbns,
            )
        )
    # Beside its own ASINs the item keeps its title-and-author lanes as a
    # fallback the Audible catalogue asks only when no own-ASIN lookup kept a
    # recording (#1879, `asin_fallback_permitted`). They are added after the
    # companion lane and all or none: a corroborated admission replays every
    # planned alternative lane, so a plan never carries a part of them, and
    # one that fits without them never overflows for them.
    if (
        audio is not None
        and work
        and any(lane.kind is ProviderQueryKind.ASIN for lane in lanes)
        and _metadata_discovery_query_count((*lanes, *work), audiobook=True)
        <= MAX_PROVIDER_DISCOVERY_QUERIES
    ):
        lanes.extend(work)
    ordered_lanes = tuple(sorted(lanes, key=lambda value: value.identity))
    if (
        _metadata_discovery_query_count(ordered_lanes, audiobook=audio is not None)
        > MAX_PROVIDER_DISCOVERY_QUERIES
    ):
        return MetadataDiscoveryPlan(
            local_claims,
            (),
            True,
            audio,
            work_title,
            work_authors,
            library_languages=library_languages,
        )
    return MetadataDiscoveryPlan(
        local_claims,
        ordered_lanes,
        audio=audio,
        work_title=work_title,
        work_authors=work_authors,
        recording_corroboration=(
            None if audio is None else recording_corroboration(target.fields)
        ),
        library_languages=library_languages,
        # The target's language where a sidecar echoed it, for the
        # recording-conflict refusal alone (#1481).
        echoed_languages=echoed_target_values(
            audio, target.fields, AudioInspectionField.LANGUAGE
        ),
        # The target's narrators where a sidecar echoed them, for the
        # carried-edition narrator refusal alone (#1481).
        echoed_narrators=echoed_target_values(
            audio, target.fields, AudioInspectionField.CONTRIBUTOR
        ),
        companion=None if audio is None else companion,
        owner_link_stands=anchored,
    )


def companion_binding_plan(
    plan: MetadataDiscoveryPlan, authority: str | None
) -> MetadataDiscoveryPlan:
    """The plan one binding is handed: the companion ISBN lane only where it
    can be answered (#1468).

    An ebook ISBN names no recording, so the lane goes only to an authority
    whose book lists audio editions to compare with the file
    (`COMPANION_ISBN_AUTHORITIES`). Every other binding is handed the plan
    without it, exactly as it was before the lane existed.

    Such an authority has no product lookup, so beside the companion lane it
    is handed no ASIN lane: the plan names exactly the lanes it serves, which
    is the plan a retry of its observation rebuilds and reconciles against.

    The title-and-author fallback beside an item's own ASIN goes only to the
    Audible catalogue (#1879, `asin_fallback_lane`): every other binding is
    handed the plan it was handed before the fallback existed.
    """
    if plan.audio is None:
        return plan
    if authority != "audible_catalog" and any(
        asin_fallback_lane(plan, lane) for lane in plan.lanes
    ):
        plan = replace(
            plan,
            lanes=tuple(
                lane for lane in plan.lanes if not asin_fallback_lane(plan, lane)
            ),
        )
    if authority in COMPANION_ISBN_AUTHORITIES:
        if not any(lane.kind is ProviderQueryKind.ISBN for lane in plan.lanes):
            return plan
        lanes = tuple(
            lane for lane in plan.lanes if lane.kind is not ProviderQueryKind.ASIN
        )
    else:
        lanes = tuple(
            lane for lane in plan.lanes if lane.kind is not ProviderQueryKind.ISBN
        )
    return plan if lanes == plan.lanes else replace(plan, lanes=lanes)


def _asin_discovery_lane(
    asin: str, references: tuple[str, ...]
) -> MetadataDiscoveryLane:
    """Build one product lane under the single lane-identity payload.

    Every ASIN lane in this product is keyed on the same three values whatever
    fed it, so a lane the target asserted and a lane a tag carried are the same
    lane when they name one ASIN off one reference set, and are distinct lanes
    otherwise. The origin is derivable from `input_references` and is
    deliberately not part of the key: keying on it would make one product two
    lookups.
    """
    return MetadataDiscoveryLane(
        discovery_lane_identity(
            {
                "canonical_asin": asin,
                "input_references": list(references),
                "kind": ProviderQueryKind.ASIN.value,
            }
        ),
        ProviderQueryKind.ASIN,
        references,
        canonical_asin=asin,
    )


def owner_link_discovery_lane(link: OwnerLinkLookup) -> MetadataDiscoveryLane:
    """The one lane an owner link is read through (#1477, ADR-0104).

    A key lookup is a `link` lane keyed on the link's digest. An edition or
    Google Books link is an ISBN lane, and a recording or Audible work link an
    ASIN lane, each asked with the link's own lane-input claim, so it is never
    the lane a local claim of the same identifier plans.
    """
    claim = link.claim
    if claim is None:
        return MetadataDiscoveryLane(
            discovery_lane_identity(
                {"kind": ProviderQueryKind.LINK.value, "link_digest": link.digest}
            ),
            ProviderQueryKind.LINK,
            (),
        )
    if claim.kind is ClaimKind.ASIN:
        return _asin_discovery_lane(link.identity, (claim.reference,))
    return MetadataDiscoveryLane(
        discovery_lane_identity(
            {
                "canonical_isbns": [link.identity],
                "input_references": [claim.reference],
                "kind": ProviderQueryKind.ISBN.value,
                "matched_family": link.identity,
            }
        ),
        ProviderQueryKind.ISBN,
        (claim.reference,),
        link.identity,
        (link.identity,),
    )


def owner_link_plan(
    plan: MetadataDiscoveryPlan, link: OwnerLinkLookup
) -> MetadataDiscoveryPlan:
    """The plan the link phase hands the link's own sources: its lane alone."""
    return replace(
        plan,
        lanes=(owner_link_discovery_lane(link),),
        overflow=False,
        owner_link=link,
    )


def record_lookup_plan(
    plan: MetadataDiscoveryPlan,
    record: CarriedRecord | None,
    context: tuple[str, tuple[str, ...]] | None,
) -> MetadataDiscoveryPlan:
    """The plan a lookup source is handed with its carried record's lane (#1353).

    The lane follows the source's search (`record_lookup_permitted`), so it is
    added only to a plan that searches: an overflowed plan, or one with no
    lane, asks nothing more. It counts as one request toward
    `MAX_PROVIDER_DISCOVERY_QUERIES`, and a plan with no room left for it
    carries none, so the search's answer stands. Its reads for creator names
    are the source session's own, as an owner link's are (ADR-0104). The
    record is admitted against the target's exact title and creators
    (`context`), so a target without them carries no lane either.
    """
    if (
        record is None
        or context is None
        or plan.overflow
        or not plan.lanes
        or _metadata_discovery_query_count(plan.lanes, audiobook=plan.audio is not None)
        + 1
        > MAX_PROVIDER_DISCOVERY_QUERIES
    ):
        return plan
    lane = MetadataDiscoveryLane(
        record.lane_identity,
        ProviderQueryKind.RECORD,
        (),
        title=context[0],
        authors=context[1],
    )
    return replace(
        plan,
        lanes=tuple(sorted((*plan.lanes, lane), key=lambda value: value.identity)),
        carried_record=record,
    )


def record_lookup_permitted(
    plan: MetadataDiscoveryPlan, results: list[ProviderLaneResult]
) -> bool:
    """Ask a carried record's lane only once the search let the record go.

    Every lane the source asked before it must have answered, with records or
    none, and none may have kept the carried record: a failed search asks
    nothing more, and a search that still lists the record needs nothing
    (#1353, ADR-0111). An edition of a carried Hardcover book lists the book
    only when the lane's whole answer is admitted as that one work against the
    title and creators the record's lane holds, as the report admits it: a
    sibling edition the variant veto refuses keeps the lookup. A plan narrowed
    to that lane alone, a retry of it, permits it outright.
    """
    record = plan.carried_record
    if record is None:
        return False
    lane = next(
        (value for value in plan.lanes if value.identity == record.lane_identity),
        None,
    )

    def lists(candidates: tuple[ProviderCandidate, ...]) -> bool:
        if any(candidate.identity == record.identity for candidate in candidates):
            return True
        if lane is None or lane.title is None:
            return False
        admission = provider_candidate_set_exact_work_identity_admission(
            candidates, lane.title, lane.authors, audiobook=plan.audio is not None
        )
        return admission.admitted and admission.work_identity == record.identity

    return all(
        result.status in {ProviderStatus.CANDIDATES, ProviderStatus.NO_MATCH}
        and not lists(result.candidates)
        for result in results
    )


def record_read_key(lookup: MetadataLookup) -> tuple[str, str | None]:
    """The key a key lookup reads, and the candidate identity its record must
    carry: an owner link's (#1477) or a carried record's (#1353)."""
    if lookup.carried_record is not None:
        return lookup.carried_record.key, lookup.carried_record.identity
    link = cast("OwnerLinkLookup", lookup.owner_link)
    return link.identity, link_record_identity(link)


def promoted_asins(
    observations: tuple[ProviderObservation, ...],
) -> tuple[str, ...]:
    """Return the edition ASINs one search pass corroborated for this recording.

    Only a search answer promotes. A candidate one of an audiobook authority's
    work lanes holds reached it through the title-and-author ladder, and
    edition-scope marketplace corroboration identifies the recording the
    runtime band admitted. A product lane's answer -- the catalogue's carried
    lookup beside its search (#1316), or an item's own ASIN lookup -- promotes
    nothing. An item that names its own product feeds nothing at all
    (`audiobook_asin_feed_plan`), so a recording its fallback search found
    (#1879) is not fed either. Informational ASIN hints alone never promote.
    """
    return tuple(
        sorted(
            {
                value
                for observation in observations
                if observation.authority in AUDIOBOOK_PROVIDER_AUTHORITIES
                for candidate in observation.candidates
                if any(
                    lane.kind is ProviderQueryKind.WORK
                    and any(
                        member.edition_identity == candidate.identity
                        for member in lane.candidates
                    )
                    for lane in observation.lanes
                )
                and any(
                    evidence.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
                    and evidence.scope is ClaimScope.EDITION
                    for evidence in candidate.evidence
                )
                for claim in candidate.claims
                if claim.scope is ClaimScope.EDITION
                and claim.kind is ClaimKind.ASIN
                and claim.state is FieldState.VALID
                and (value := canonical_asin(claim.value)) is not None
            }
        )
    )


def _asserted_asin_references(
    target: TargetSnapshot, local_claims: tuple[LocalClaim, ...]
) -> dict[str, tuple[str, ...]]:
    """Map each target-asserted canonical ASIN to the claim that records it."""
    asserted = {
        value
        for field in target.fields
        if field.destination is TargetDestination.ASIN
        and field.state is TargetFieldState.VALUE
        and type(field.value) is str
        and (value := canonical_asin(field.value)) is not None
    }
    references = {
        asin: tuple(
            sorted(
                claim.reference
                for claim in local_claims
                if claim.kind is ClaimKind.ASIN
                and claim.basis == "target_metadata"
                and canonical_asin(claim.canonical) == asin
            )
        )
        for asin in sorted(asserted)
    }
    # A lane needs an input reference the report retains, so an assertion with
    # no claim beside it feeds nothing rather than being fabricated a source.
    return {asin: value for asin, value in references.items() if value}


def _carried_asin_references(
    local_claims: tuple[LocalClaim, ...],
) -> dict[str, tuple[str, ...]]:
    """Map the admission an earlier preparation carried to the claim recording it."""
    claim = carried_asin_claim(local_claims)
    if claim is None or claim.canonical is None:
        return {}
    return {claim.canonical: (claim.reference,)}


def audiobook_carried_plan(plan: MetadataDiscoveryPlan) -> MetadataDiscoveryPlan:
    """Add the carried product lane the Audible catalogue looks up first (#1316).

    An item whose earlier preparation of the same track set admitted one
    edition carries that ASIN as a `prior_admission` claim. The catalogue
    looks it up directly in phase one, beside its search rather than instead
    of it, and `provider_discovery_lane_order` dispatches it before any WORK
    lane. The lookup only obtains evidence: `_identifier_lane_candidates`
    judges its answer as it judges any ASIN the item's surfaces did not name,
    with the narrator gate added for this origin (ADR-0088).

    A plan that already holds a product lane is an item that names its own
    product, and an overflowed plan dispatches nothing, so both are returned
    unchanged; so is a plan with nothing carried. The added lane counts toward
    `MAX_PROVIDER_DISCOVERY_QUERIES` as one request: two WORK ladders of at
    most three rungs and one lookup stay inside the bound.
    """
    carried = _carried_asin_references(plan.local_claims)
    if (
        plan.audio is None
        or plan.overflow
        or not carried
        or any(lane.kind is ProviderQueryKind.ASIN for lane in plan.lanes)
    ):
        return plan
    lanes = (
        *plan.lanes,
        *(_asin_discovery_lane(asin, refs) for asin, refs in carried.items()),
    )
    return replace(plan, lanes=tuple(sorted(lanes, key=lambda value: value.identity)))


def audiobook_asin_feed_plan(
    target: TargetSnapshot,
    plan: MetadataDiscoveryPlan,
    observations: tuple[ProviderObservation, ...],
) -> MetadataDiscoveryPlan | None:
    """Plan the second, identifier-shaped dispatch of one preparation pass.

    Per-ASIN enrichment used to depend on the recording carrying its own ASIN,
    which on the reference library is one item in four. Three more origins name
    a product without being one of the item's surfaces: the ASIN an earlier
    preparation admitted and this one carries (#1316), an ASIN the search pass
    corroborated, and one the target asserts. All are fed here, carried first,
    so the order over an item is always local, carried, promoted, asserted,
    Hardcover edition leads (#962), searched products, and the band-first
    hints last.

    The bound is the plan's own `MAX_ASIN_DISCOVERY_LANES`, counted across
    every origin, and there is no second round: this reads phase-one
    observations and is never run over its own results, so no feedback loop
    exists to bound. An item whose phase one already ran ASIN lanes feeds
    nothing -- it has its identifier, and re-asking about the same product
    would spend egress to learn what it already knows.
    """
    if plan.overflow or any(lane.kind is ProviderQueryKind.ASIN for lane in plan.lanes):
        return None
    # A plan with no search may still hold the companion ISBN lane, whose
    # book's audio editions give leads (#1468); those leads then stand on the
    # companion ISBN claims that found them.
    work_references = next(
        (
            lane.input_references
            for lane in plan.lanes
            if lane.kind is ProviderQueryKind.WORK
        ),
        next(
            (
                lane.input_references
                for lane in plan.lanes
                if lane.kind is ProviderQueryKind.ISBN
            ),
            (),
        ),
    )
    asserted = _asserted_asin_references(target, plan.local_claims)
    ordered: dict[str, tuple[str, ...]] = dict(
        _carried_asin_references(plan.local_claims)
    )
    for asin in promoted_asins(observations):
        ordered[asin] = tuple(sorted(set(ordered.get(asin, ())) | set(work_references)))
    for asin, references in asserted.items():
        # One ASIN promoted *and* asserted is one product, so it is one lane
        # whose references name both origins rather than two competing lanes.
        ordered[asin] = tuple(sorted(set(ordered.get(asin, ())) | set(references)))
    # Hardcover's counted audio editions name the recording when they
    # challenge the accepted match or no authority put one forward (#962,
    # ADR-0090). Their ASINs come before the products the search itself
    # returned, which a challenge has just said are the wrong recording.
    for asin in hardcover_edition_leads(plan.local_claims, plan.audio, observations):
        ordered[asin] = tuple(sorted(set(ordered.get(asin, ())) | set(work_references)))
    for observation in observations:
        if observation.authority not in AUDIOBOOK_PROVIDER_AUTHORITIES:
            continue
        for lane in observation.lanes:
            if lane.kind is not ProviderQueryKind.WORK:
                continue
            candidates = (
                observation.recording_lookup_candidates
                if lane.status is ProviderStatus.NO_MATCH
                else tuple(
                    candidate
                    for candidate in observation.candidates
                    if any(
                        value.edition_identity == candidate.identity
                        for value in lane.candidates
                    )
                )
            )
            for candidate in candidates:
                for claim in candidate.claims:
                    if (
                        claim.kind is ClaimKind.ASIN
                        and claim.state is FieldState.VALID
                        and (hint_asin := canonical_asin(claim.value)) is not None
                    ):
                        ordered[hint_asin] = tuple(
                            sorted(
                                set(ordered.get(hint_asin, ()))
                                | set(lane.input_references)
                            )
                        )
    # Band-first hints (#1257) come last, so a refused product's ASIN never
    # displaces a stronger origin inside the cap; and a hint inside the band
    # read exactly comes before one only the minute floor brings in (#1307).
    local = local_claim_runtime_seconds(plan.local_claims)
    hinted = [
        (hint, lane.input_references)
        for observation in observations
        if observation.authority == "audible_catalog"
        for lane in observation.lanes
        for hint in lane.recording_lookup_hints
    ]
    for hint, references in sorted(
        hinted,
        key=lambda value: (
            runtime_agreement(local, value[0].runtime_seconds).outcome
            is not CorroborationOutcome.CORROBORATED
        ),
    ):
        ordered[hint.asin] = tuple(
            sorted(set(ordered.get(hint.asin, ())) | set(references))
        )
    room = MAX_ASIN_DISCOVERY_LANES - sum(
        lane.kind is ProviderQueryKind.ASIN for lane in plan.lanes
    )
    # A lead with no input provenance is not asked: a linked Hardcover book's
    # audio editions of a title-less item with no other lane have no input
    # to stand on, and a work link carries no claim of its own (#1477).
    lanes = tuple(
        _asin_discovery_lane(asin, references)
        for asin, references in tuple(
            (asin, references) for asin, references in ordered.items() if references
        )[:room]
    )
    if not lanes:
        return None
    return MetadataDiscoveryPlan(
        plan.local_claims,
        tuple(sorted(lanes, key=lambda value: value.identity)),
        audio=plan.audio,
        work_title=plan.work_title,
        work_authors=plan.work_authors,
        recording_corroboration=plan.recording_corroboration,
        corroborated_rule=plan.corroborated_rule,
        library_languages=plan.library_languages,
        echoed_languages=plan.echoed_languages,
        echoed_narrators=plan.echoed_narrators,
        companion=plan.companion,
        owner_link=plan.owner_link,
        owner_link_stands=plan.owner_link_stands,
        companion_linked_asins=companion_linked_asins(
            plan.local_claims, plan.audio, observations, plan.companion
        ),
    )


# One provider naming the same edition twice with claims that disagree has
# stated an ambiguous identity, not a malformed or over-bound response, so the
# report says so in the category ADR-0017 already reserves for identity.
_IDENTITY_CONFLICT_DIAGNOSTIC = FailureDiagnostic(
    FailureCategory.IDENTITY,
    FailureComponent.PROVIDER,
    FailureStage.IDENTITY,
    retryable=False,
)
# A key lookup whose record the source merged into another (#1477), or a
# carried record that came back as another or failed its admission (#1353):
# the lane found no record of its own, and says why. Never retried.
OWNER_LINK_MERGED_DIAGNOSTIC = FailureDiagnostic(
    FailureCategory.IDENTITY,
    FailureComponent.PROVIDER,
    FailureStage.IDENTITY,
    retryable=False,
)


def owner_link_lane_diagnostics(
    observation: ProviderObservation, diagnostics: tuple[FailureDiagnostic, ...]
) -> tuple[FailureDiagnostic, ...]:
    """A key lookup's diagnostics, with the merged or changed record's where
    it was."""
    if (
        observation.query_kind in {ProviderQueryKind.LINK, ProviderQueryKind.RECORD}
        and observation.status is ProviderStatus.NO_MATCH
        and OWNER_LINK_MERGED_DIAGNOSTIC in observation.diagnostics
    ):
        return merge_provider_diagnostics(diagnostics, (OWNER_LINK_MERGED_DIAGNOSTIC,))
    return diagnostics


def _marketplaces(candidate: ProviderCandidate) -> set[ProviderEvidence]:
    return {
        value
        for value in candidate.evidence
        if value.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
    }


def _regional_sibling_copies(
    previous: ProviderCandidate, candidate: ProviderCandidate
) -> bool:
    """Whether two copies of one recording differ only in the marketplace.

    A per-ASIN provider asked about two regional ASINs of one recording (#1316)
    states the same recording twice, once for each region it resolved in. Its
    claims, every other piece of evidence and the marketplace count agree, so
    the copies are the same identity rather than a conflict. Any other
    disagreement is still an identity conflict.
    """
    previous_markets = _marketplaces(previous)
    candidate_markets = _marketplaces(candidate)
    return (
        len(previous_markets) == 1
        and len(candidate_markets) == 1
        and previous_markets != candidate_markets
        and previous.work_identity == candidate.work_identity
        and previous.runtime_short_of_local == candidate.runtime_short_of_local
        and previous.identity_bindings == candidate.identity_bindings
        and previous.claims == candidate.claims
        and set(previous.evidence) - previous_markets
        == set(candidate.evidence) - candidate_markets
        and len(previous.evidence) == len(candidate.evidence)
    )


def _lane_admission_bases(
    result: ProviderLaneResult, authority: str | None
) -> dict[str, str]:
    """How one lane kept each recording, where its own copy was corroborated.

    An ASIN lane states its routes as it qualified. A WORK lane at an
    audiobook authority kept a recording on the title it asked (#1723): the
    target's own on the asserted lane, otherwise its title basis. Only a full
    product whose lane copy kept edition marketplace evidence says how. A
    lane a retry successor carries over keeps its recorded values: its own
    copy's evidence is gone from the merged products, which may hold more.
    """
    if (
        result.admission_bases_recorded
        or result.lane.kind is not ProviderQueryKind.WORK
    ):
        return dict(result.admission_bases)
    if (
        authority not in AUDIOBOOK_PROVIDER_AUTHORITIES
        or result.status is not ProviderStatus.CANDIDATES
    ):
        return {}
    basis = result.lane.title_basis or TARGET_ADMISSION_BASIS
    return {
        candidate.identity: basis
        for candidate in result.candidates
        if not identifier_only_candidate(candidate)
        and edition_marketplace_evidence(candidate)
    }


# The failure an aggregate with no candidate states, most informative first.
_AGGREGATE_STATUS_PRIORITIES = (
    ProviderStatus.QUERY_LIMIT_EXCEEDED,
    ProviderStatus.CANDIDATE_LIMIT_EXCEEDED,
    ProviderStatus.MALFORMED,
    ProviderStatus.OVERSIZED,
    ProviderStatus.AUTHENTICATION,
    ProviderStatus.AUTHORIZATION,
    ProviderStatus.RATE_LIMITED,
    ProviderStatus.INCOMPLETE,
    ProviderStatus.UNAVAILABLE,
    ProviderStatus.NO_MATCH,
)


def _merged_lane_candidates(
    results: tuple[ProviderLaneResult, ...],
) -> tuple[dict[str, ProviderCandidate], bool]:
    """Merge the lanes' candidates by identity, and say whether two conflict."""
    candidates_by_identity: dict[str, ProviderCandidate] = {}
    conflict = False
    for result in results:
        for candidate in result.candidates:
            previous = candidates_by_identity.get(candidate.identity)
            if previous is None:
                candidates_by_identity[candidate.identity] = candidate
                continue
            if previous == candidate:
                continue
            if previous.work_identity != candidate.work_identity:
                conflict = True
                continue
            if _regional_sibling_copies(previous, candidate):
                # One recording reached through two of its regional ASINs:
                # the first lane's marketplace stands for the recording.
                continue
            previous_claims = set(previous.claims)
            candidate_claims = set(candidate.claims)
            previous_evidence = set(previous.evidence)
            candidate_evidence = set(candidate.evidence)
            if previous_claims.issubset(
                candidate_claims
            ) and previous_evidence.issubset(candidate_evidence):
                candidates_by_identity[candidate.identity] = candidate
            elif not (
                candidate_claims.issubset(previous_claims)
                and candidate_evidence.issubset(previous_evidence)
            ):
                conflict = True
    return candidates_by_identity, conflict


def persisted_lane_result(
    lane: MetadataDiscoveryLane,
    observation: ProviderLaneObservation,
    candidates: Mapping[str, ProviderCandidate],
    evidence: ProviderObservation,
    aggregate_accessed_at: str | None,
) -> ProviderLaneResult:
    """Carry one persisted lane over into a new observation, byte for byte.

    `evidence` is the observation the lane was read from, whose products,
    refused products and audio editions the lane keeps. A retry successor
    carries its unselected lanes this way, and preparation its link phase's
    lane beside the main phase's (#1477).
    """
    overflow = (
        evidence.edition_enrichment_overflow
        if lane.kind.value == "work"
        and observation.status is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
        else None
    )
    return ProviderLaneResult(
        lane,
        observation.status,
        tuple(candidates[item.edition_identity] for item in observation.candidates),
        aggregate_accessed_at,
        overflow,
        observation.diagnostics,
        observation.dispatch_lineage,
        observation.transformation_lineage,
        exhausted_dispatch=observation.exhausted_dispatch,
        recording_lookup_hints=observation.recording_lookup_hints,
        dispatch=observation.dispatch,
        # What an ASIN lane refused stays with the stub it explains.
        refused_products=tuple(
            product
            for product in evidence.refused_products
            if lane.kind is ProviderQueryKind.ASIN
            and any(
                item.edition_identity == product.identity
                for item in observation.candidates
            )
        ),
        # Each lane keeps how it kept its recordings (#1723): an
        # unselected lane its old values, a retried lane its new
        # dispatch's. A WORK lane's too is copied, never read again
        # off the merged products, whose evidence another lane's copy
        # may have widened, so an unselected lane stays byte for byte.
        admission_bases=tuple(
            sorted(
                (item.edition_identity, item.admission_basis)
                for item in observation.candidates
                if item.admission_basis is not None
            )
        ),
        admission_bases_recorded=True,
        # A WORK lane's refused answers stay with the lane that added
        # them (#1355): a retried lane's are its new dispatch's, and an
        # identity whose record the observation no longer holds stays
        # counted as truncated.
        identity_refused_candidates=tuple(
            candidate
            for candidate in evidence.identity_refused_candidates
            if candidate.identity in observation.identity_refused_new
        ),
        identity_refused_dropped=tuple(
            identity
            for identity in observation.identity_refused_new
            if identity
            not in {
                candidate.identity for candidate in evidence.identity_refused_candidates
            }
        ),
        # An audio edition stays with the WORK lane, or the link lane, that
        # admitted its book (#962, #1477); the aggregate drops any whose work
        # is gone.
        audio_editions=tuple(
            edition
            for edition in evidence.audio_editions
            if lane.kind
            in {
                ProviderQueryKind.WORK,
                ProviderQueryKind.ISBN,
                ProviderQueryKind.LINK,
                ProviderQueryKind.RECORD,
            }
            and observation.status is ProviderStatus.CANDIDATES
            and any(
                item.edition_identity == edition.work_identity
                for item in observation.candidates
            )
        ),
    )


def merge_phase_observations(
    parts: tuple[tuple[tuple[MetadataDiscoveryPlan, ...], ProviderObservation], ...],
) -> ProviderObservation:
    """One provider's observations of two dispatch phases, as one (#1477).

    The link phase reads the owner's link before the main phase searches, and
    one provider states one observation per report, so its lanes are carried
    over into one observation exactly as a retry successor carries a lane.
    Each part names the plans its observation was handed (the main phase's
    plan, the catalogue's and the ASIN feed's), and each lane is read from
    the plan that holds it: no combined plan is built, because the plans'
    lanes together are not one valid plan.
    """
    first = parts[0][1]
    accessed_at = next(
        (value.accessed_at for _, value in reversed(parts) if value.accessed_at),
        None,
    )
    phases: list[tuple[ProviderLaneResult, ...]] = []
    for plans, observation in parts:
        planned: dict[str, MetadataDiscoveryLane] = {}
        for plan in plans:
            for planned_lane in plan.lanes:
                planned.setdefault(planned_lane.identity, planned_lane)
        candidates = {value.identity: value for value in observation.candidates}
        phases.append(
            tuple(
                persisted_lane_result(
                    planned[lane.identity], lane, candidates, observation, accessed_at
                )
                for lane in observation.lanes
            )
        )
    diagnostics: tuple[FailureDiagnostic, ...] = ()
    for _, observation in parts:
        diagnostics = merge_provider_diagnostics(diagnostics, observation.diagnostics)
    # Each phase kept its records within the observation's bound. When they
    # together pass it, or conflict, the later phase's lanes take the
    # aggregate failure and the link record's lane keeps what it kept, so
    # the settled link facts and their anchor still replay (#1477).
    held, conflict = _merged_lane_candidates(phases[0])
    combined, combined_conflict = _merged_lane_candidates(
        tuple(result for phase in phases for result in phase)
    )
    if (
        not conflict
        and len(held) <= MAX_CANDIDATES
        and (combined_conflict or len(combined) > MAX_CANDIDATES)
    ):
        failure = (
            ProviderStatus.MALFORMED
            if combined_conflict
            else ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
        )
        phases[1:] = [
            tuple(_aggregate_failed_result(result, failure) for result in phase)
            for phase in phases[1:]
        ]
        if combined_conflict:
            diagnostics = merge_provider_diagnostics(
                diagnostics, (_IDENTITY_CONFLICT_DIAGNOSTIC,)
            )
    results = [result for phase in phases for result in phase]
    return provider_observation(
        first.provider,
        tuple(results),
        authority=first.authority,
        diagnostics=diagnostics,
        request_accounting=ProviderRequestAccounting(
            *(
                sum(
                    getattr(observation.request_accounting, field)
                    for _, observation in parts
                )
                for field in (
                    "logical_requests",
                    "initial_dispatches",
                    "retry_dispatches",
                    "replays",
                    "undispatched_incomplete",
                )
            )
        ),
    )


def _aggregate_failed_result(
    result: ProviderLaneResult, failure: ProviderStatus
) -> ProviderLaneResult:
    """A candidate-bearing lane as the observation's aggregate failure leaves it."""
    if result.status is not ProviderStatus.CANDIDATES:
        return result
    return ProviderLaneResult(
        result.lane,
        failure,
        accessed_at=result.accessed_at,
        diagnostics=(
            merge_provider_diagnostics(
                result.diagnostics, (_IDENTITY_CONFLICT_DIAGNOSTIC,)
            )
            if failure is ProviderStatus.MALFORMED
            else result.diagnostics
        ),
        dispatch=(
            None
            if result.dispatch is None
            else replace(
                result.dispatch,
                outcome=(
                    DispatchOutcome.UNAVAILABLE
                    if failure is ProviderStatus.MALFORMED
                    else DispatchOutcome.OVERFLOW
                ),
            )
        ),
    )


def provider_observation(
    provider: str,
    results: tuple[ProviderLaneResult, ...],
    *,
    authority: str | None = None,
    diagnostics: tuple[FailureDiagnostic, ...] = (),
    request_accounting: ProviderRequestAccounting = ProviderRequestAccounting(),
) -> ProviderObservation:
    access_times = {
        result.accessed_at for result in results if result.accessed_at is not None
    }
    if len(access_times) > 1:
        raise MetadataReportError("provider lane access times disagree")
    if authority != "audible_catalog" and any(
        result.recording_lookup_hints for result in results
    ):
        raise MetadataReportError("provider lane result is invalid")
    accessed_at = next(iter(access_times), None)
    refused, truncated, refused_new = _aggregate_identity_refused(results)
    candidates_by_identity, conflict = _merged_lane_candidates(results)
    aggregate_failure: ProviderStatus | None = None
    overflow_results = tuple(
        result for result in results if result.edition_enrichment_overflow is not None
    )
    if conflict or len(candidates_by_identity) > MAX_CANDIDATES:
        aggregate_failure = (
            ProviderStatus.MALFORMED
            if conflict
            else ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
        )
        results = tuple(
            _aggregate_failed_result(result, aggregate_failure) for result in results
        )
        candidates_by_identity = {}
        if conflict:
            diagnostics = merge_provider_diagnostics(
                diagnostics, (_IDENTITY_CONFLICT_DIAGNOSTIC,)
            )

    # A hint never names a product the observation retains, which another lane
    # can: an alternative title may admit what the asserted ladder refused.
    retained_asins = candidate_asins(
        (
            *candidates_by_identity.values(),
            *(
                candidate
                for result in results
                for candidate in result.recording_lookup_candidates
            ),
        )
    )
    lanes: list[ProviderLaneObservation] = []
    for result in results:
        bases = _lane_admission_bases(result, authority)
        lane_candidates = tuple(
            sorted(
                (
                    ProviderLaneCandidate(
                        provider_lane_candidate_reference(
                            provider,
                            result.lane.identity,
                            candidate.identity,
                            candidate.work_identity,
                        ),
                        candidate.identity,
                        candidate.work_identity,
                        bases.get(candidate.identity),
                    )
                    for candidate in result.candidates
                ),
                key=lambda value: value.reference,
            )
        )
        lanes.append(
            ProviderLaneObservation(
                result.lane.identity,
                result.lane.kind,
                result.status,
                result.lane.input_references,
                result.lane.matched_family,
                lane_candidates,
                result.diagnostics,
                result.dispatch_lineage,
                result.transformation_lineage,
                result.exhausted_dispatch,
                tuple(
                    hint
                    for hint in result.recording_lookup_hints
                    if hint.asin not in retained_asins
                ),
                result.dispatch,
                refused_new.get(result.lane.identity, ()),
            )
        )

    candidates = tuple(
        sorted(candidates_by_identity.values(), key=lambda value: value.identity)
    )
    if aggregate_failure is not None:
        aggregate_status = aggregate_failure
    elif candidates:
        aggregate_status = ProviderStatus.CANDIDATES
    else:
        aggregate_status = next(
            (
                status
                for status in _AGGREGATE_STATUS_PRIORITIES
                if any(result.status is status for result in results)
            ),
            ProviderStatus.INSUFFICIENT_INPUT,
        )
    overflow = (
        overflow_results[0].edition_enrichment_overflow
        if len(overflow_results) == 1
        and overflow_results[0].lane.kind is ProviderQueryKind.WORK
        and overflow_results[0].status is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
        and aggregate_status is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
        and not candidates
        and not any(result.candidates for result in results)
        else None
    )
    # An inactive aggregate claims no inputs, even where each of its lanes
    # names the claims it had too little to search with: an ebook's lone ISBN
    # lane sent to an adapter that cannot search by ISBN otherwise failed to
    # build at all (#1498).
    references = (
        ()
        if aggregate_status is ProviderStatus.INSUFFICIENT_INPUT
        else tuple(
            sorted(
                {
                    reference
                    for result in results
                    for reference in result.lane.input_references
                }
            )
        )
    )
    kind = (
        ProviderQueryKind.NONE
        if not results
        else (
            results[0].lane.kind if len(results) == 1 else ProviderQueryKind.DISCOVERY
        )
    )
    return ProviderObservation(
        provider,
        aggregate_status,
        references,
        candidates,
        kind,
        authority,
        tuple(sorted(lanes, key=lambda value: value.identity)),
        accessed_at=accessed_at,
        diagnostics=diagnostics,
        request_accounting=request_accounting,
        edition_enrichment_overflow=overflow,
        recording_lookup_candidates=tuple(
            candidate
            for result in results
            for candidate in result.recording_lookup_candidates
        ),
        refused_products=_aggregate_refused_products(results, candidates),
        audio_editions=_aggregate_audio_editions(results, candidates),
        identity_refused_candidates=refused,
        identity_refused_truncated=truncated,
    )


def aggregate_audio_editions(
    results: tuple[ProviderLaneResult, ...],
) -> tuple[ProviderCandidate, ...]:
    """The audio editions an observation of these lanes would keep (#1468)."""
    return _aggregate_audio_editions(
        results, tuple(value for result in results for value in result.candidates)
    )


def refit_companion_books(
    results: tuple[ProviderLaneResult, ...],
    plan: MetadataDiscoveryPlan,
) -> tuple[ProviderLaneResult, ...]:
    """Keep the companion books the observation's own editions still link.

    The observation keeps fewer audio editions than its lanes read when two
    lanes read one edition differently or the total passes the bound, and the
    report replays the companion rule against what it keeps (#1468). A book
    linked only by a dropped edition is dropped with it, so an honest answer
    always replays; dropping a book drops only its own editions, so this
    settles in at most one pass per book. An adapter refits what it observed,
    and a retry refits what it merged, since the retried lanes' editions can
    join or leave the aggregate.
    """
    if plan.audio is None:
        return results
    for _ in range(len(results) + MAX_AUDIO_EDITIONS + 1):
        editions = aggregate_audio_editions(results)
        changed = False
        refit: list[ProviderLaneResult] = []
        for result in results:
            if (
                result.lane.kind is not ProviderQueryKind.ISBN
                or result.status is not ProviderStatus.CANDIDATES
            ):
                refit.append(result)
                continue
            kept = companion_isbn_books(
                result.candidates, editions, plan.work_title, plan.work_authors
            )
            if kept == result.candidates:
                refit.append(result)
                continue
            changed = True
            works = {value.identity for value in kept}
            refit.append(
                replace(
                    result,
                    status=ProviderStatus.CANDIDATES
                    if kept
                    else ProviderStatus.NO_MATCH,
                    candidates=kept,
                    audio_editions=tuple(
                        value
                        for value in result.audio_editions
                        if value.work_identity in works
                    ),
                    # A recorded dispatch follows the status: an ISBN lane
                    # left with no book found nothing.
                    dispatch=None
                    if result.dispatch is None
                    else result.dispatch
                    if kept
                    else ProviderLaneDispatch(DispatchOutcome.EMPTY),
                )
            )
        results = tuple(refit)
        if not changed:
            return results
    raise MetadataReportError("provider companion books did not settle")


def _aggregate_audio_editions(
    results: tuple[ProviderLaneResult, ...],
    candidates: tuple[ProviderCandidate, ...],
) -> tuple[ProviderCandidate, ...]:
    """Keep each audio edition whose work the observation still admits (#962).

    Two lanes that read one edition differently keep neither, and an
    observation that would exceed the bound keeps none: a prefix is never a
    fair sample of which recording the editions name.
    """
    works = {candidate.identity for candidate in candidates}
    editions: dict[str, ProviderCandidate | None] = {}
    for result in results:
        for edition in result.audio_editions:
            if edition.work_identity not in works:
                continue
            previous = editions.get(edition.identity, edition)
            editions[edition.identity] = edition if previous == edition else None
    kept = tuple(
        edition
        for _identity, edition in sorted(editions.items())
        if edition is not None
    )
    return () if len(kept) > MAX_AUDIO_EDITIONS else kept


def _aggregate_identity_refused(
    results: tuple[ProviderLaneResult, ...],
) -> tuple[tuple[ProviderCandidate, ...], int, dict[str, tuple[str, ...]]]:
    """The refused WORK answers an observation keeps, and each lane's share.

    The union over the lanes in lane order, de-duplicated by identity, keeps
    its first `MAX_CANDIDATES` records and counts the rest as truncated. Each
    lane names the identities it added that no earlier lane had. Any lane
    that admitted anything means the observation keeps none (#1355).
    """
    if any(result.status is ProviderStatus.CANDIDATES for result in results):
        return (), 0, {}
    seen: set[str] = set()
    kept: list[ProviderCandidate] = []
    truncated = 0
    added: dict[str, tuple[str, ...]] = {}
    for result in results:
        new: list[str] = []
        for candidate in result.identity_refused_candidates:
            if candidate.identity in seen:
                continue
            seen.add(candidate.identity)
            new.append(candidate.identity)
            if len(kept) < MAX_CANDIDATES:
                kept.append(candidate)
            else:
                truncated += 1
        for identity in result.identity_refused_dropped:
            if identity not in seen:
                seen.add(identity)
                new.append(identity)
                truncated += 1
        if new:
            added[result.lane.identity] = tuple(sorted(new))
    return tuple(sorted(kept, key=lambda value: value.identity)), truncated, added


def _aggregate_refused_products(
    results: tuple[ProviderLaneResult, ...],
    candidates: tuple[ProviderCandidate, ...],
) -> tuple[ProviderCandidate, ...]:
    """Keep each refused product whose identity the observation still stubs.

    Another lane may have admitted the same product, whose fuller claims then
    replace the stub; a refused product is a record of a stub only (#1307).
    Two lanes that refused one product with different claims keep neither.
    """
    stubs = {
        candidate.identity: candidate
        for candidate in candidates
        if not candidate.evidence
        and candidate.claims
        and all(claim.kind is ClaimKind.ASIN for claim in candidate.claims)
    }
    refused: dict[str, ProviderCandidate | None] = {}
    for result in results:
        for product in result.refused_products:
            stub = stubs.get(product.identity)
            if (
                stub is None
                or stub.work_identity != product.work_identity
                or tuple(c.reference for c in stub.claims)
                != tuple(
                    c.reference for c in product.claims if c.kind is ClaimKind.ASIN
                )
            ):
                continue
            previous = refused.get(product.identity, product)
            refused[product.identity] = product if previous == product else None
    return tuple(
        product for _identity, product in sorted(refused.items()) if product is not None
    )


@dataclass(frozen=True, slots=True)
class InspectionResult:
    content_digest: str
    claims: tuple[LocalClaim, ...]
    cover_sources: tuple[CoverSource, ...] = ()
    rear_resource_limit: bool = False
    # Shadow evidence only: never a cover source, candidate or verification.
    cover_recovery: EpubCoverRecovery | None = None
    # What an AZW3 or MOBI header states beside its claims (#751); `None`
    # for an EPUB.
    kindle: KindleHeaderSection | None = None


@dataclass(frozen=True, slots=True)
class AudioInspectionResult:
    """One audiobook's closed local evidence set.

    There is deliberately no ``cover_sources`` member. An audiobook file's
    embedded art is recorded as presence inside ``audio`` and nothing here
    acquires, decodes, or elects it.

    The recognized-sidecar manifest travels inside ``audio``: it is what the
    evidence was read from, so it is what currentness has to re-prove.
    """

    content_digest: str
    claims: tuple[LocalClaim, ...]
    audio: AudioFacts
    # Whether a claim given up to fit the report named an ASIN off the item's
    # own surfaces (#2130).  The report does not record it, but such an item
    # still names its own edition, so no earlier admission is carried for it
    # (ADR-0088).
    own_asin_given_up: bool = False


def keeping_claims(result: AudioInspectionResult, keep: int) -> AudioInspectionResult:
    """The same evidence set with only its first ``keep`` claims (#2130).

    Claims are in the order they were read: the composed duration, the
    file's own facts, then its sidecars' facts.  A one-file item too large to
    report keeps a prefix of them, as the child's own trim does (#1798).  Its
    track and sidecar manifests then name only the claims kept, so every
    reference still resolves; nothing records what was left out, except
    that an ASIN of the item's own was among it.
    """
    if keep >= len(result.claims):
        return result
    claims = result.claims[: max(keep, 0)]
    kept = {claim.reference for claim in claims}
    return AudioInspectionResult(
        result.content_digest,
        claims,
        replace(
            result.audio,
            tracks=tuple(
                replace(
                    track,
                    claims=tuple(value for value in track.claims if value in kept),
                )
                for track in result.audio.tracks
            ),
            sidecars=tuple(
                replace(
                    entry,
                    claims=tuple(value for value in entry.claims if value in kept),
                )
                for entry in result.audio.sidecars
            ),
        ),
        result.own_asin_given_up
        or bool(local_identifier_asins(result.claims[len(claims) :])),
    )


class _AudioReportOverflow(Exception):
    """A one-file audiobook's report was over its bound once built (#2130).

    Raised to the preparation that asked for the report, which still holds
    the repository and prepares the file once more with fewer claims.
    """

    def __init__(self, error: ReportSizeError) -> None:
        super().__init__("audiobook report exceeds its byte limit")
        self.error = error


def _claims_covering_overflow(
    result: AudioInspectionResult, size: int
) -> AudioInspectionResult | None:
    """The evidence set without the claims read last that cover ``size``'s excess.

    Each claim given up takes its own serialized bytes and one separating
    comma out of the report; the manifests' references it also takes are
    margin.  ``None`` when giving up every claim would not cover it.  This is
    an estimate: the next preparation asks the providers again, and their
    answers can differ.
    """
    over = size - MAX_REPORT_BYTES
    keep = len(result.claims)
    freed = 0
    while freed < over:
        if keep == 0:
            return None
        keep -= 1
        freed += len(canonical_json(result.claims[keep].to_data()).encode("utf-8")) + 1
    return keeping_claims(result, keep)


class CoverRedirects(StrEnum):
    """How a provider cover request treats a redirect: a closed code constant.

    `docs/architecture/security.md` › Provider cover admission is the
    authority. ``NONE`` refuses every redirect; it is the default, so a
    descriptor that states nothing fails closed. ``OPEN_LIBRARY_ARCHIVE``
    follows only Open Library's fixed two-redirect route through
    ``archive.org`` to an ``ia<N>.us.archive.org`` datanode, each hop bound to
    the requested cover id. It is never configuration.
    """

    NONE = "none"
    OPEN_LIBRARY_ARCHIVE = "open_library_archive"


@dataclass(frozen=True, slots=True)
class ProviderCoverDescriptor:
    provider: str
    kind: CoverSourceKind
    source_id: str
    url: str | None
    provenance: CoverProvenance | None = None
    wait: Callable[[float | None], bool] | None = None
    redirects: CoverRedirects = CoverRedirects.NONE
    user_agent: str | None = None
    terminal_state: CoverSourceState | None = None
    # The adapter's order among its own covers of one designation: Hardcover's
    # listed editions (#1380) and an audiobook's iTunes listings (#2640). The
    # cover observer reads it after the designation. Process-local: it is
    # never persisted.
    order: int = 0


@dataclass(frozen=True, slots=True)
class WorkLadderFacts:
    """One WORK lane's ladder depth and near-miss, as its adapter walked it.

    Process-local like the operational evidence beside it: `with_lane_dispatch`
    copies both onto the lane's persisted dispatch record (#1258).
    """

    lane_identity: str
    rungs: int
    near_miss_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class ProviderResult:
    observation: ProviderObservation
    cover_descriptors: tuple[ProviderCoverDescriptor, ...] = ()
    evidence: ProviderOperationalEvidence = ProviderOperationalEvidence()
    work_ladders: tuple[WorkLadderFacts, ...] = ()


@dataclass(frozen=True, slots=True)
class ProviderFailureSnapshot:
    cover_descriptors: tuple[ProviderCoverDescriptor, ...] = ()
    evidence: ProviderOperationalEvidence = ProviderOperationalEvidence()

    def raise_from(self, cause: BaseException) -> Never:
        """Retain partial facts without changing cancellation catch semantics."""
        if isinstance(cause, asyncio.CancelledError):
            raise ProviderObservationCancelled(self) from cause
        if isinstance(cause, KeyboardInterrupt):
            raise ProviderObservationInterrupted(self) from cause
        if isinstance(cause, Exception):
            raise ProviderObservationFailure(self) from cause
        raise cause


class ProviderObservationFailure(Exception):
    def __init__(self, snapshot: ProviderFailureSnapshot) -> None:
        super().__init__("provider observation failed")
        self.snapshot = snapshot


class ProviderObservationCancelled(asyncio.CancelledError):
    def __init__(self, snapshot: ProviderFailureSnapshot) -> None:
        super().__init__("provider observation cancelled")
        self.snapshot = snapshot


class ProviderObservationInterrupted(KeyboardInterrupt):
    def __init__(self, snapshot: ProviderFailureSnapshot) -> None:
        super().__init__("provider observation interrupted")
        self.snapshot = snapshot


def merge_provider_cover_descriptor(
    previous: ProviderCoverDescriptor,
    current: ProviderCoverDescriptor,
) -> ProviderCoverDescriptor | None:
    """Merge one lane-neutral cover source or reject conflicting source facts."""
    if previous == current:
        return previous
    if (
        previous.source_id != current.source_id
        or previous.provenance is None
        or current.provenance is None
        or replace(previous, provenance=None) != replace(current, provenance=None)
        or {
            previous.provenance.designation,
            current.provenance.designation,
        }
        != {
            CoverDesignation.EXACT_EDITION,
            CoverDesignation.RELATED_EDITION,
        }
        or replace(
            previous.provenance,
            designation=CoverDesignation.RELATED_EDITION,
        )
        != replace(
            current.provenance,
            designation=CoverDesignation.RELATED_EDITION,
        )
    ):
        return None
    return replace(
        previous,
        provenance=replace(
            previous.provenance,
            designation=CoverDesignation.EXACT_EDITION,
        ),
    )


def merge_provider_cover_descriptors(
    retained: tuple[ProviderCoverDescriptor, ...],
    lane: tuple[ProviderCoverDescriptor, ...],
) -> tuple[ProviderCoverDescriptor, ...] | None:
    """Atomically admit one lane's cover descriptors into the aggregate."""
    descriptors = {value.source_id: value for value in retained}
    if len(descriptors) != len(retained):
        return None
    for descriptor in lane:
        previous = descriptors.get(descriptor.source_id)
        if previous is None:
            descriptors[descriptor.source_id] = descriptor
            continue
        merged = merge_provider_cover_descriptor(previous, descriptor)
        if merged is None:
            return None
        descriptors[descriptor.source_id] = merged
    return tuple(descriptors[key] for key in sorted(descriptors))


def join_phase_cover_descriptors(
    linked: tuple[ProviderCoverDescriptor, ...],
    main: tuple[ProviderCoverDescriptor, ...],
) -> tuple[ProviderCoverDescriptor, ...]:
    """Join the owner-link phase's cover descriptors to the main phase's (#1477).

    A record both phases reached is one cover source: its exact and related
    designations merge as one lane's would (`merge_provider_cover_descriptor`).
    Each phase asks through its own adapter instance, so the merged source
    keeps the main phase's pacer. A link-phase fact that conflicts with the
    main phase's gives way to it, so the observer is never handed one source
    twice.
    """
    if not linked:
        return main
    joined = {value.source_id: value for value in main}
    for descriptor in linked:
        previous = joined.get(descriptor.source_id)
        if previous is None:
            joined[descriptor.source_id] = descriptor
            continue
        merged = merge_provider_cover_descriptor(
            previous, replace(descriptor, wait=previous.wait)
        )
        if merged is not None:
            joined[descriptor.source_id] = merged
    return tuple(joined[key] for key in sorted(joined))


def provider_isbn_applicability(
    value: object,
    local_claims: tuple[LocalClaim, ...],
) -> str:
    """Resolve one returned ISBN family without borrowing another lane's scope."""
    family = isbn_family(value) if type(value) is str else None
    applicability = {
        claim.applicability
        for claim in local_claims
        if claim.kind is ClaimKind.ISBN
        and claim.canonical is not None
        and isbn_family(claim.canonical) == family
    }
    if "ebook" in applicability:
        return "ebook"
    if applicability == {"print"}:
        return "print"
    if "ambiguous" in applicability:
        return "ambiguous"
    return "unknown"


class TargetReader(Protocol):
    def read(self, item: str) -> TargetSnapshot: ...


class TargetCoverReader(TargetReader, Protocol):
    def read_cover(
        self, cover: TargetCover, *, deadline: float | None = None
    ) -> bytes | None: ...


class EpubInspector(Protocol):
    def inspect(
        self, mount: MediaMountConfiguration, relative_path: str, maximum_bytes: int
    ) -> InspectionResult: ...
    def unchanged(
        self,
        mount: MediaMountConfiguration,
        relative_path: str,
        expected_digest: str,
        maximum_bytes: int,
    ) -> bool: ...


class KindleInspector(Protocol):
    """Read an AZW3 or MOBI file's own header in its isolated child (#751).

    Currentness is a digest comparison, the same for every ebook file, so it
    stays with the EPUB inspector's `unchanged`.
    """

    def inspect(
        self, mount: MediaMountConfiguration, relative_path: str, maximum_bytes: int
    ) -> InspectionResult: ...


class AudioInspector(Protocol):
    """The one application-visible call behind F43's two isolated children.

    Both calls take the item's ordered tracks rather than one path: an
    audiobook's preparable unit is the item, and a single-file item is the
    one-track case of it rather than a separate shape.
    """

    def inspect(
        self,
        mount: MediaMountConfiguration,
        tracks: tuple[TargetFile, ...],
        maximum_bytes: int,
        *,
        association: AudioAssociationContext,
    ) -> AudioInspectionResult: ...
    def unchanged(
        self,
        mount: MediaMountConfiguration,
        relative_paths: tuple[str, ...],
        expected_digest: str,
        maximum_bytes: int,
        expected_sidecars: tuple[AudioSidecarDigest, ...] = (),
        expected_tracks: tuple[AudioTrackDigest, ...] = (),
        *,
        own_file_names: tuple[str, ...] | None = None,
    ) -> bool: ...


class MetadataProvider(Protocol):
    """Return complete evidence or raise a declared partial-snapshot failure.

    Cancellation and interruption carriers retain their BaseException semantics.
    """

    def observe(
        self,
        plan: MetadataDiscoveryPlan,
        *,
        deadline: float | None = None,
    ) -> ProviderResult: ...


class CoverObserver(Protocol):
    """Collect bounded report-only cover outcomes before final publication."""

    def observe_current(
        self,
        target: TargetSnapshot,
        local_sources: tuple[CoverSource, ...],
        aggregate_deadline: float | None = None,
    ) -> tuple[CoverSource, ...]: ...

    def observe(
        self,
        target: TargetSnapshot,
        providers: tuple[ProviderObservation, ...],
        local_sources: tuple[CoverSource, ...],
        descriptors: tuple[ProviderCoverDescriptor, ...] = (),
        aggregate_deadline: float | None = None,
        retained: tuple[str, str, str] | None = None,
    ) -> tuple[CoverSource, ...]: ...


class ReportRepository(Protocol):
    def publish(
        self,
        report: MetadataReport,
        currentness: Callable[[], bool],
        expected_current: str | None = None,
        after_publication: Callable[[ReportRepository, MetadataReport], bool | None]
        | None = None,
        *,
        expected_package: tuple[str | None, str, str | None, int | None, str]
        | None = None,
    ) -> str: ...
    def get(self, report_id: str) -> str: ...
    def current(
        self, connection: str, library: str, item: str, file_identity: str
    ) -> str: ...
    def current_optional(
        self, connection: str, library: str, item: str, file_identity: str
    ) -> str | None: ...
    def current_review_package(
        self, connection: str, library: str, item: str
    ) -> tuple[str | None, str, str | None, int | None, str] | None: ...
    def current_review_package_report(
        self, connection: str, library: str, item: str
    ) -> str | None: ...
    def pending_provider_recovery_outbox(
        self, *, limit: int = 100, after: tuple[int, str] | None = None
    ) -> tuple[tuple[object, ...], ...]: ...
    def complete_provider_recovery_outbox(
        self, outbox_id: str, *, delivered_at: int
    ) -> None: ...
    def retained_cover_original(
        self, connection: str, library: str, work_id: str
    ) -> tuple[str, str, str] | None: ...
    def current_owner_link(
        self, connection: str, library: str, item: str
    ) -> OwnerLink | None: ...
    def close(self) -> None: ...


def _undispatched_observation(
    binding: ProviderBinding,
    plan: MetadataDiscoveryPlan,
    status: ProviderStatus,
    lanes: tuple[MetadataDiscoveryLane, ...],
) -> ProviderObservation:
    """Record a binding this pass never asked: disabled, or not needed (#1309).

    The fallback beside an item's own ASIN is recorded only where it could
    have been sent, which an unasked binding never permits (#1879).
    """
    recorded = tuple(
        ProviderLaneObservation(
            lane.identity,
            lane.kind,
            status,
            lane.input_references,
            lane.matched_family,
            dispatch=(
                None
                if plan.audio is None
                else ProviderLaneDispatch(DispatchOutcome.NOT_DISPATCHED)
            ),
        )
        for lane in lanes
        if not asin_fallback_lane(plan, lane)
    )
    return ProviderObservation(
        binding.name,
        status,
        query_kind=(
            recorded[0].kind
            if len(recorded) == 1
            else (ProviderQueryKind.DISCOVERY if recorded else ProviderQueryKind.NONE)
        ),
        authority=binding.authority,
        lanes=recorded,
    )


def _audiosilo_not_needed(
    binding: ProviderBinding,
    plan: MetadataDiscoveryPlan,
    observations: tuple[ProviderObservation, ...],
    title: str,
) -> bool:
    """Whether AudioSilo would only repeat a recording already admitted (#1309).

    AudioSilo answers ASIN lanes only. On #1294 every one of its lookups that
    followed an Audible or Audnexus stated-runtime admission added no match and
    no field value the owner lacked, so it is asked only when neither admitted.
    A failed Audible or Audnexus answer admits nothing, so AudioSilo still runs.
    `title` is the item's own title, the one the published report's admission
    check reads, so an abridgement suffix vetoes here exactly as it does there.
    """
    return (
        binding.authority == "audiosilo"
        and plan.audio is not None
        and not plan.overflow
        and any(lane.kind is ProviderQueryKind.ASIN for lane in plan.lanes)
        and stated_runtime_admission(
            tuple(
                observation
                for observation in observations
                if observation.authority in {"audible_catalog", "audnexus"}
            ),
            plan.local_claims,
            title,
            plan.library_languages,
            plan.echoed_languages,
        )
    )


def _release_repository(
    repository: ReportRepository | None, failure: BaseException
) -> None:
    """Release the report handle without letting cleanup replace ``failure``."""
    if repository is None:
        return
    try:
        repository.close()
    except Exception as error:
        # ``ReportRepository`` declares no error type, so breadth is what
        # guarantees the caller still sees the failure they asked about. The
        # release failure is not discarded: it is noted on that failure, which
        # the caller raises with its identity and cause intact.
        failure.add_note(f"report repository release failed: {error!r}")


@dataclass(frozen=True, slots=True)
class ProviderBinding:
    name: str
    enabled: bool
    factory: Callable[[], MetadataProvider]
    authority: str | None = None
    cover_enabled: bool = False


def provider_binding(
    provider: ProviderConnectionConfiguration,
    factory: Callable[[], MetadataProvider],
) -> ProviderBinding:
    """Bind one configured provider connection, its cover switch included.

    Dispatch reads `cover_enabled` to leave a cover-only audiobook authority
    unasked while its covers are off (#1779).
    """
    return ProviderBinding(
        provider.name,
        provider.enabled,
        factory,
        provider.adapter,
        provider.cover_enabled,
    )


def binding_dispatch_plan(
    binding: ProviderBinding,
    plan: MetadataDiscoveryPlan,
    catalogue_plan: MetadataDiscoveryPlan | None,
) -> MetadataDiscoveryPlan:
    """The plan one binding is sent.

    Audible's catalogue gets its own plan when there is one, and the companion
    ISBN lane goes only where it can be answered (`companion_binding_plan`).
    Library languages only filter Hardcover's edition covers, so while its
    covers are off it is handed none and asks for no edition cover (#1778).
    """
    handed = companion_binding_plan(
        catalogue_plan
        if catalogue_plan is not None and binding.authority == "audible_catalog"
        else plan,
        binding.authority,
    )
    if binding.authority == "hardcover" and not binding.cover_enabled:
        return replace(handed, library_languages=())
    return handed


def observe_provider(
    provider_name: str,
    authority: str | None,
    provider: MetadataProvider,
    plan: MetadataDiscoveryPlan,
    *,
    deadline: float | None = None,
) -> ProviderResult:
    """Normalize the complete result while retaining initial-report failure policy."""
    try:
        result = provider.observe(plan, deadline=deadline)
    except Exception as error:
        # Unexpected dispatch faults remain unavailable lanes in an initial
        # report. One the adapter raised itself is named on each lane as an
        # adapter fault, which recovery never retries: it fails the same way
        # every time (#1498).
        snapshot = (
            error.snapshot
            if isinstance(error, ProviderObservationFailure)
            else ProviderFailureSnapshot()
        )
        fault = adapter_fault_class(error)
        fault_diagnostics = () if fault is None else (ADAPTER_FAULT_DIAGNOSTIC,)
        try:
            reading = snapshot.evidence.accessed_at
            accessed_at = (
                None if reading is None else validate_provider_access_time(reading)
            )
        except Exception:
            accessed_at = None
        # An alternative work lane is recorded only where it could have been
        # sent, so a retry never replays one the adapter would suppress: only
        # Audible dispatches it, and unconditionally only when the plan has no
        # asserted work lane (#1255). Nor is the fallback beside an item's own
        # ASIN, which waits on that lookup's answer (#1879).
        alternative_sent = authority == "audible_catalog" and not any(
            lane.kind is ProviderQueryKind.WORK and lane.title_basis is None
            for lane in plan.lanes
        )
        observation = provider_observation(
            provider_name,
            tuple(
                ProviderLaneResult(
                    lane,
                    ProviderStatus.UNAVAILABLE,
                    accessed_at=accessed_at,
                    diagnostics=fault_diagnostics,
                )
                for lane in plan.lanes
                if (lane.title_basis is None or alternative_sent)
                and not asin_fallback_lane(plan, lane)
            ),
            authority=authority,
            diagnostics=fault_diagnostics,
        )
        result = ProviderResult(
            observation,
            snapshot.cover_descriptors,
            replace(snapshot.evidence, adapter_fault=fault),
        )
    observation = result.observation
    if observation.provider != provider_name:
        raise MetadataReportError("provider result is invalid")
    return replace(
        result,
        observation=with_lane_dispatch(
            replace(
                observation,
                authority=authority,
                diagnostics=provider_result_diagnostics(observation, result.evidence),
            ),
            result,
            audio=plan.audio is not None,
        ),
    )


def with_lane_dispatch(
    observation: ProviderObservation, result: ProviderResult, *, audio: bool
) -> ProviderObservation:
    """Record how each lane of one audiobook observation was dispatched (#1258).

    `observation` carries the diagnostics the report will persist, which is
    what a starved lane is held to; `result` carries the adapter's
    process-local evidence. An incomplete lane is starved only when every
    undispatched request was stopped by the deadline and those diagnostics
    back it; a request that was sent and then ran out of time is an
    unavailable lane, never a starved one. An ebook observation is returned
    unchanged.
    """
    if not audio:
        return observation
    causes = result.evidence.incomplete_causes or ()
    deadline_only = bool(causes) and all(
        record.cause is ProviderIncompleteCause.DEADLINE for record in causes
    )
    ladders = {value.lane_identity: value for value in result.work_ladders}
    lanes = []
    for lane in observation.lanes:
        facts = ladders.get(lane.identity)
        lanes.append(
            replace(
                lane,
                dispatch=ProviderLaneDispatch(
                    cast(
                        "DispatchOutcome",
                        lane_dispatch_outcome(
                            lane,
                            starved=deadline_only
                            and starvation_backed(observation, lane),
                        ),
                    ),
                    None if facts is None else facts.rungs,
                    None if facts is None else facts.near_miss_seconds,
                ),
            )
        )
    return replace(observation, lanes=tuple(lanes))


def usable_isbn_families(local_claims: tuple[LocalClaim, ...]) -> frozenset[str]:
    """Return only exact opening ISBN families eligible for ebook lookup."""
    return frozenset(
        family
        for claim in local_claims
        if claim.kind is ClaimKind.ISBN
        and claim.canonical is not None
        and claim.applicability in {"ebook", "unknown"}
        and claim.basis == "opening_matter"
        and claim.rear_provenance is None
        and (family := isbn_family(claim.canonical)) is not None
    )


def metadata_lookup(
    target: TargetSnapshot, local_claims: tuple[LocalClaim, ...]
) -> MetadataLookup:
    families = usable_isbn_families(local_claims)
    if len(families) == 1:
        return MetadataLookup(ProviderQueryKind.ISBN, local_claims)
    if families:
        return MetadataLookup(ProviderQueryKind.NONE, local_claims)
    fields = {field.destination: field for field in target.fields}
    title = fields[TargetDestination.TITLE]
    authors = fields[TargetDestination.AUTHORS]
    if (
        title.state is not TargetFieldState.VALUE
        or type(title.value) is not str
        or authors.state is not TargetFieldState.VALUE
        or type(authors.value) is not tuple
        or not authors.value
        or any(type(value) is not str for value in authors.value)
        or len(
            {
                # Reached only once every author entry is a ``str``.
                title_key(comparison_author(cast("str", value)))
                for value in authors.value
            }
        )
        != len(authors.value)
    ):
        return MetadataLookup(ProviderQueryKind.NONE, local_claims)
    return MetadataLookup(
        ProviderQueryKind.WORK,
        local_claims,
        normalize_title(title.value),
        tuple(
            normalize_title(comparison_author(cast("str", value)))
            for value in authors.value
        ),
    )


def _identifier_lane_independent(lookup: MetadataLookup) -> bool:
    """Whether an ASIN lane asks with the item's own identifier.

    The owner's recording link names this recording as the item's own
    identifier would (#1477), and is re-checked the same way.
    """
    local = local_identifier_asins(lookup.local_claims)
    if lookup.requested_asin is None:
        return bool(local)
    link = None if lookup.owner_link is None else lookup.owner_link.claim
    return lookup.requested_asin in local or (
        link is not None
        and link.kind is ClaimKind.ASIN
        and lookup.requested_asin == link.canonical
    )


def _identifier_lane_candidates(
    observation: ProviderObservation, lookup: MetadataLookup
) -> tuple[
    tuple[ProviderCandidate, ...],
    tuple[ProviderCandidate, ...],
    tuple[tuple[str, str], ...],
]:
    """Corroboration-gate an ASIN lane the item's own surfaces did not name.

    A lane built from an embedded, sidecar, or path ASIN *is* this recording's
    identifier, so what a per-ASIN provider answers about it describes this
    recording by construction and passes through unchanged. A lane fed by a
    target assertion or by a gate promotion carries no such warrant: ADR-0061
    lets an assertion obtain enrichment evidence and never lets it settle
    identity. So the same runtime band that widens a search candidate decides
    here too, and every candidate it does not admit is demoted to exactly the
    work shape an uncorroborated search candidate gets.

    The second value is each product cut to its identifier, with every claim
    it stated and no evidence (#1307): a record of what was refused, which
    nothing reads as an admission.

    The third names, for each product this lane kept as the corroborated
    recording, the route that admitted it (#1723): `target` for a target
    route, otherwise the first alternative route in the total order.
    """
    if (
        lookup.kind is not ProviderQueryKind.ASIN
        or observation.status is not ProviderStatus.CANDIDATES
        or observation.authority not in AUDIOBOOK_PROVIDER_AUTHORITIES
    ):
        return observation.candidates, (), ()
    if _identifier_lane_independent(lookup):
        return _independent_lane_candidates(observation, lookup)
    # A carried admission is looked up again only to be re-verified, so a
    # product whose narrators the recording's own credits never name is a
    # different recording of the work and is refused here (#1316, ADR-0088).
    carried = carried_asin_claim(lookup.local_claims)
    carried_lane = carried is not None and lookup.requested_asin == carried.canonical
    narrator_refused = {
        c.identity
        for c in observation.candidates
        if carried_lane
        and candidate_narrator_disjoint(c, lookup.local_claims, lookup.echoed_narrators)
    }
    # A requested identifier and equal duration are not evidence of the work.
    work_admitted = {
        c.identity
        for c in observation.candidates
        if lookup.work_title is not None
        and lookup.work_authors
        and provider_candidate_exact_work_identity_admission(
            c,
            lookup.work_title,
            lookup.work_authors,
            audiobook=lookup.audio is not None,
        ).admitted
    }
    # The alternative work this lookup may admit against, through the one
    # helper the report's replay also reads (#1723). With no target work, the
    # search asked with the companion EPUB's own title and creators (#1468).
    # With one, it is the title the item's alternative WORK lane asks
    # (#1255): the plan's first surviving discovery title, with the target's
    # authors. While the owner's link stands none of them admits: each is
    # the item's own value, and only the anchor's work does (#1477).
    alternative = (
        None
        if lookup.owner_link_stands
        else alternative_lane_identity(
            (
                lookup.audio.discovery_titles[0]
                if lookup.audio is not None and lookup.audio.discovery_titles
                else None
            ),
            (
                (lookup.work_title, lookup.work_authors)
                if lookup.work_title is not None and lookup.work_authors
                else None
            ),
            lookup.companion,
        )
    )
    # The carried edition may first have been matched on the item's
    # alternative discovery title (#1255), so its lookup is admitted against
    # that title too. A companion title or companion work was asked by the
    # alternative lane itself, so a product it promoted is looked up again
    # against that same identity on any lane (#1468). As on the alternative
    # lane, such a product is kept only as the recording the tight band
    # corroborates; otherwise it is a stub.
    title_admitted = (
        {
            c.identity
            for c in observation.candidates
            if c.identity not in work_admitted
            and provider_candidate_exact_work_identity_admission(
                c, alternative[0], alternative[1], audiobook=True
            ).admitted
        }
        if alternative is not None
        and (alternative[2] not in AUDIO_DISCOVERY_TITLE_BASES or carried_lane)
        else set()
    )
    # An edition the corroborated rule admitted (#1307) is re-verified by the
    # same rule, read one product at a time, so a lookup of it answers as the
    # search did; such a product, too, is kept only as the corroborated
    # recording.
    corroborated_admitted = (
        {
            c.identity
            for c in observation.candidates
            if c.identity not in work_admitted
            and lookup.work_title is not None
            and lookup.work_authors
            and corroborated_recording_candidate(
                (c,),
                lookup.work_title,
                lookup.work_authors,
                lookup.local_claims,
                lookup.recording_corroboration,
                lookup.library_languages,
                lookup.echoed_languages,
            )
            is not None
        }
        if carried_lane
        and lookup.recording_corroboration is not None
        and lookup.corroborated_rule
        else set()
    )
    # A product whose ASIN the companion ISBN's own book lists as an audio
    # edition counted against this file is that book's work (#1468). Like an
    # alternative title's, it is kept only as the recording the tight band
    # corroborates, so the ISBN confirms the work and never the recording.
    linked_admitted = {
        c.identity
        for c in observation.candidates
        if c.identity not in work_admitted
        and lookup.requested_asin is not None
        and lookup.requested_asin in lookup.companion_linked_asins
        and lookup.requested_asin in _candidate_valid_asins(c)
        # Narrators the file never credits name another recording of the work.
        and not candidate_narrator_disjoint(
            c, lookup.local_claims, lookup.echoed_narrators
        )
    }
    alternative_admitted = title_admitted | corroborated_admitted | linked_admitted
    runtime_candidates = tuple(
        c
        for c in observation.candidates
        if recording_variant_conflict(
            c,
            lookup.local_claims,
            lookup.work_title or "",
            lookup.library_languages,
            lookup.echoed_languages,
        )
        is None
        and (c.identity in work_admitted or c.identity in alternative_admitted)
        and c.identity not in narrator_refused
    )
    corroborated = runtime_corroborated_candidate(
        runtime_candidates, lookup.local_claims
    )
    admitted = None if corroborated is None else corroborated[0].identity
    shaped, refused, chapters = _shape_identifier_lane_candidates(
        observation,
        lookup,
        work_admitted=work_admitted,
        narrator_refused=narrator_refused,
        alternative_admitted=alternative_admitted,
        admitted=admitted,
    )

    def route(identity: str) -> str | None:
        # A target route first, the corroborated rule among them while the
        # plan permits it; then the alternative routes in the total order.
        if (
            identity in work_admitted
            or identity in chapters
            or identity in corroborated_admitted
        ):
            return TARGET_ADMISSION_BASIS
        if identity in linked_admitted:
            return COMPANION_ISBN_WORK_BASIS
        if identity in title_admitted and alternative is not None:
            return alternative[2]
        return None

    return (
        tuple(shaped),
        tuple(sorted(refused, key=lambda value: value.identity)),
        _kept_recording_bases(tuple(shaped), route),
    )


def _independent_lane_candidates(
    observation: ProviderObservation, lookup: MetadataLookup
) -> tuple[
    tuple[ProviderCandidate, ...],
    tuple[ProviderCandidate, ...],
    tuple[tuple[str, str], ...],
]:
    """Pass an ASIN lane the item's own identifier named through unchanged.

    Each product keeps its runtime comparison and is admitted unless its
    runtime or variant names another recording. The owner's own recording
    link, made where both running times were shown, keeps one inside the
    loose band (#2220); `settle_owner_link` then drops another source's copy
    unless Audible's own product is there too.
    """
    link = lookup.owner_link
    # A plan carries its link only beside the link's own lane.
    confirmed = link is not None and link.runtime_confirmed
    passed = tuple(
        _shaped_with_runtime_comparison(
            candidate,
            (
                not candidate_recording_runtime_veto(
                    candidate, lookup.local_claims, lookup.audio
                )
                or (
                    confirmed
                    and close_recording_runtime(candidate, lookup.local_claims)
                )
            )
            and recording_variant_conflict(
                candidate,
                lookup.local_claims,
                lookup.work_title or "",
                lookup.library_languages,
                lookup.echoed_languages,
            )
            is None,
            lookup.local_claims,
            recording_hints=True,
        )
        for candidate in observation.candidates
    )
    return (
        passed,
        (),
        _kept_recording_bases(passed, lambda _identity: TARGET_ADMISSION_BASIS),
    )


def _shape_identifier_lane_candidates(
    observation: ProviderObservation,
    lookup: MetadataLookup,
    *,
    work_admitted: set[str],
    narrator_refused: set[str],
    alternative_admitted: set[str],
    admitted: str | None,
) -> tuple[list[ProviderCandidate], list[ProviderCandidate], set[str]]:
    """Shape a gated ASIN lane's products, and name its refused and chapter ones."""
    # A candidate without exact work admission keeps only its identifier
    # (#1257), with or without a title to admit against: its runtime would reach
    # stated-runtime admission downstream, and its work statements and
    # media-health comparison would describe another work. The chapter route
    # already requires exact admission and is untouched. A carried product the
    # narrator gate refused is another recording, so it is shaped the same
    # way: its runtime and cast would otherwise admit and describe this one.
    shaped: list[ProviderCandidate] = []
    refused: list[ProviderCandidate] = []
    chapters: set[str] = set()
    for candidate in observation.candidates:
        chapter = candidate.identity not in narrator_refused and (
            _chapter_candidate_support(
                candidate,
                lookup.audio,
                lookup.local_claims,
                lookup.work_title,
                lookup.work_authors,
                lookup.requested_asin,
                lookup.library_languages,
                lookup.echoed_languages,
            )
        )
        if chapter:
            chapters.add(candidate.identity)
        alternative_kept = (
            candidate.identity in alternative_admitted
            and candidate.identity == admitted
        )
        if candidate.identity in narrator_refused or (
            candidate.identity not in work_admitted
            and not chapter
            and not alternative_kept
        ):
            stub = replace(
                candidate,
                claims=tuple(c for c in candidate.claims if c.kind is ClaimKind.ASIN),
                evidence=(),
                identity_bindings=(),
                runtime_short_of_local=False,
            )
            shaped.append(stub)
            if stub.claims and len(stub.claims) < len(candidate.claims):
                refused.append(
                    replace(
                        candidate,
                        evidence=(),
                        identity_bindings=(),
                        runtime_short_of_local=False,
                    )
                )
            continue
        shaped.append(
            _shaped_with_runtime_comparison(
                candidate,
                candidate.identity == admitted or chapter,
                lookup.local_claims,
                recording_hints=True,
            )
        )
    return shaped, refused, chapters


def _kept_recording_bases(
    shaped: tuple[ProviderCandidate, ...], route: Callable[[str], str | None]
) -> tuple[tuple[str, str], ...]:
    """Name the route of each product a lane kept as the recording (#1723).

    Only a full product whose own copy kept edition marketplace evidence, the
    mark of the corroborated recording, says how it was kept.
    """
    bases: dict[str, str] = {}
    for candidate in shaped:
        if identifier_only_candidate(candidate) or not edition_marketplace_evidence(
            candidate
        ):
            continue
        basis = route(candidate.identity)
        if basis is not None:
            bases[candidate.identity] = basis
    return tuple(sorted(bases.items()))


def _candidate_valid_asins(candidate: ProviderCandidate) -> frozenset[str]:
    return frozenset(
        value
        for claim in candidate.claims
        if claim.kind is ClaimKind.ASIN
        and claim.state is FieldState.VALID
        and (value := canonical_asin(claim.value)) is not None
    )


def qualify_provider_lane(
    observation: ProviderObservation, lookup: MetadataLookup
) -> QualifiedLaneObservation:
    """Qualify one product lane's answer and name how it kept each recording.

    An ASIN lane's route is decided while it qualifies (#1723), so it travels
    with the qualified observation to the lane result. A WORK lane's route is
    its title basis, which `provider_observation` reads off the lane itself.
    """
    if lookup.kind is not ProviderQueryKind.ASIN:
        return QualifiedLaneObservation(
            qualify_provider_observation(observation, lookup)
        )
    observation = _requested_asin_checked(observation, lookup)
    shaped, refused, bases = _identifier_lane_candidates(observation, lookup)
    return QualifiedLaneObservation(
        _identifier_lane_observation(observation, lookup, shaped, refused),
        admission_bases=bases,
    )


def _requested_asin_checked(
    observation: ProviderObservation, lookup: MetadataLookup
) -> ProviderObservation:
    if (
        lookup.requested_asin is not None
        and observation.status is ProviderStatus.CANDIDATES
        and any(
            not any(
                claim.kind is ClaimKind.ASIN
                and claim.state is FieldState.VALID
                and claim.value == lookup.requested_asin
                for claim in candidate.claims
            )
            for candidate in observation.candidates
        )
    ):
        return replace(
            observation,
            status=ProviderStatus.MALFORMED,
            candidates=(),
            input_references=(),
        )
    return observation


def _identifier_lane_observation(
    observation: ProviderObservation,
    lookup: MetadataLookup,
    shaped: tuple[ProviderCandidate, ...],
    refused: tuple[ProviderCandidate, ...],
) -> ProviderObservation:
    return ProviderObservation(
        observation.provider,
        observation.status,
        observation.input_references,
        shaped,
        lookup.kind,
        observation.authority,
        accessed_at=observation.accessed_at,
        diagnostics=observation.diagnostics,
        request_accounting=observation.request_accounting,
        # ISBN lanes cannot establish the exact work title and author set.
        edition_enrichment_overflow=None,
        refused_products=refused,
    )


def _refused_work_answer(
    observation: ProviderObservation,
    recording_lookup_candidates: tuple[ProviderCandidate, ...] = (),
) -> ProviderObservation:
    """The `NO_MATCH` a refused WORK answer qualifies to.

    Live consumers read it as no match with no candidates. The answer's
    products are kept whole in `identity_refused_candidates` for ADR-0096's
    level path alone (#1355); no request is added, since they are the answer
    already received.
    """
    return ProviderObservation(
        observation.provider,
        ProviderStatus.NO_MATCH,
        (),
        (),
        ProviderQueryKind.WORK,
        observation.authority,
        accessed_at=observation.accessed_at,
        diagnostics=observation.diagnostics,
        request_accounting=observation.request_accounting,
        recording_lookup_candidates=recording_lookup_candidates,
        identity_refused_candidates=observation.candidates,
    )


def _record_lane_observation(
    observation: ProviderObservation, lookup: MetadataLookup
) -> ProviderObservation:
    """Keep a looked-up record only as a search would keep it (ADR-0111).

    Only the carried record itself is kept, and only when it passes the exact
    title-and-author admission a WORK match passes; it is then shaped as one.
    The lane's outcome is its own state: *kept* when it holds the record;
    *changed* when the record came back refused, or merged into another
    (`no_match` with the identity diagnostic); *gone* when it is not found
    (`no_match` alone); *failed* when the read failed, a status provider
    recovery retries.
    """
    record = cast("CarriedRecord", lookup.carried_record)
    if observation.status is not ProviderStatus.CANDIDATES:
        return observation
    kept = tuple(
        _shaped_with_runtime_comparison(candidate, False, lookup.local_claims)
        for candidate in observation.candidates
        if candidate.identity == record.identity
        and provider_candidate_exact_work_identity_admission(
            candidate,
            lookup.title or "",
            lookup.authors,
            audiobook=lookup.audio is not None,
        ).admitted
    )
    return ProviderObservation(
        observation.provider,
        ProviderStatus.CANDIDATES if kept else ProviderStatus.NO_MATCH,
        (),
        kept,
        ProviderQueryKind.RECORD,
        observation.authority,
        accessed_at=observation.accessed_at,
        diagnostics=(
            observation.diagnostics
            if kept
            else merge_provider_diagnostics(
                observation.diagnostics, (OWNER_LINK_MERGED_DIAGNOSTIC,)
            )
        ),
        request_accounting=observation.request_accounting,
    )


def qualify_provider_observation(
    observation: ProviderObservation,
    lookup: MetadataLookup,
    *,
    corroborate: bool = False,
    lift: bool = False,
) -> ProviderObservation:
    """Qualify one provider answer against the lookup that asked it.

    `corroborate` adds the band-first set rule and the corroborated
    admission rule (#1307) to a WORK answer's set admission, and `lift` the
    listed-translation lift (#1878). Only the catalogue's ladder walk sets
    them, on its asserted lane: `corroborate` once its exact walk admitted
    nothing, `lift` once its whole walk did.

    A title spelled another way (#2790) is the last reading of all, so an
    answer admitted that way stands only where the replay, which reads with
    everything, keeps it that way too. On the catalogue's asserted lane that
    is the walk's last pass alone: an earlier one would end the walk before
    the readings that come first.
    """
    observation = _requested_asin_checked(observation, lookup)
    if lookup.kind is ProviderQueryKind.RECORD:
        return _record_lane_observation(observation, lookup)
    if lookup.kind is not ProviderQueryKind.WORK:
        shaped, refused, _bases = _identifier_lane_candidates(observation, lookup)
        return _identifier_lane_observation(observation, lookup, shaped, refused)
    if observation.edition_enrichment_overflow is not None:
        witness = observation.edition_enrichment_overflow
        admission = replay_provider_work_identity_admission(
            local_title=lookup.title or "",
            local_authors=lookup.authors,
            provider_title=witness.title,
            provider_authors=tuple(author.value or "" for author in witness.authors),
            provider_work_identity=witness.work_identity,
            dispatch_lineage=observation.dispatch_lineage,
            audiobook=lookup.audio is not None,
        )
        # An alternative lane never carries an overflow witness (#1255).
        qualified_witness = admission.admitted and lookup.title_basis is None
        return ProviderObservation(
            observation.provider,
            ProviderStatus.CANDIDATE_LIMIT_EXCEEDED,
            (),
            (),
            ProviderQueryKind.WORK,
            observation.authority,
            accessed_at=observation.accessed_at,
            diagnostics=observation.diagnostics,
            request_accounting=observation.request_accounting,
            edition_enrichment_overflow=witness if qualified_witness else None,
            dispatch_lineage=(
                observation.dispatch_lineage if qualified_witness else None
            ),
            transformation_lineage=(
                admission.transformation if qualified_witness else None
            ),
        )
    if observation.status is not ProviderStatus.CANDIDATES:
        return ProviderObservation(
            observation.provider,
            observation.status,
            (),
            (),
            ProviderQueryKind.WORK,
            observation.authority,
            accessed_at=observation.accessed_at,
            diagnostics=observation.diagnostics,
            request_accounting=observation.request_accounting,
        )
    # Band claims reach only the asserted lane of an audiobook plan at an
    # audiobook authority (#1260): the alternative lane (#1255), ebooks and
    # every other authority keep the closed comparison alone.
    asserted_band = (
        lookup.audio is not None
        and lookup.title_basis is None
        and observation.authority in AUDIOBOOK_PROVIDER_AUTHORITIES
    )
    rule = lookup.recording_corroboration
    catalogue = asserted_band and observation.authority == CORROBORATED_RULE_AUTHORITY

    def read(
        candidates: tuple[ProviderCandidate, ...], *, corroborate: bool, lift: bool
    ) -> ProviderWorkIdentitySetAdmission:
        return provider_candidate_set_work_identity_admission(
            candidates,
            lookup.title or "",
            lookup.authors,
            observation.dispatch_lineage,
            audiobook=lookup.audio is not None,
            band_claims=lookup.local_claims if asserted_band else None,
            corroboration=rule if corroborate and catalogue else None,
            lift=lift,
            leading_number=catalogue,
            library_languages=lookup.library_languages,
            echoed_languages=lookup.echoed_languages,
            narrators=() if rule is None else rule.narrators,
        )

    set_admission = read(observation.candidates, corroborate=corroborate, lift=lift)
    premature = spelled_another_way(set_admission.transformation) and (
        (catalogue and not (corroborate and lift))
        or read(set_admission.candidates, corroborate=True, lift=True) != set_admission
    )
    if premature or not set_admission.admitted:
        return _refused_work_answer(
            observation,
            tuple(
                candidate
                for candidate in observation.candidates
                if provider_candidate_exact_work_identity_admission(
                    candidate,
                    lookup.title or "",
                    lookup.authors,
                    audiobook=lookup.audio is not None,
                ).admitted
            )
            if lookup.audio is not None
            and lookup.title_basis is None
            and observation.authority in AUDIOBOOK_PROVIDER_AUTHORITIES
            else (),
        )
    # Gate order: the work-identity admission above has already decided that
    # this candidate set names the item's title and author. Only then may the
    # runtime band widen one of them from a work statement to an edition one.
    # The band-corroborated productions invert that order for themselves
    # alone (ADR-0064, #1260): the band was a precondition of their admission,
    # so the product they admitted is tight by construction and selected here.
    # A band that does not pass falls through to the work-scope shape every
    # other authority gets, so the widening below is dead code for an ebook
    # provider: none of them is an audiobook authority and none states a
    # `DURATION` claim to compare. A product with a recording conflict is
    # never the one the band selects (#1305).
    corroborated = (
        runtime_corroborated_candidate(
            tuple(
                candidate
                for candidate in set_admission.candidates
                if recording_variant_conflict(
                    candidate,
                    lookup.local_claims,
                    lookup.work_title or "",
                    lookup.library_languages,
                    lookup.echoed_languages,
                )
                is None
            ),
            lookup.local_claims,
        )
        if observation.authority in AUDIOBOOK_PROVIDER_AUTHORITIES
        else None
    )
    selected = (
        min(set_admission.candidates, key=lambda value: value.identity)
        if corroborated is None
        else corroborated[0]
    )
    is_audio = observation.authority in AUDIOBOOK_PROVIDER_AUTHORITIES
    if lookup.title_basis is not None and (
        corroborated is None
        or not any(
            evidence.kind is ProviderEvidenceKind.ASIN_MARKETPLACE
            and evidence.scope is ClaimScope.EDITION
            for evidence in corroborated[0].evidence
        )
    ):
        # An alternative lane keeps only a band-corroborated recording with
        # its marketplace evidence; an admitted set without one is a refused
        # rung, and the ladder walks on (#1255).
        return _refused_work_answer(observation)
    filtered = tuple(
        _shaped_with_runtime_comparison(
            candidate,
            corroborated is not None and candidate.identity == corroborated[0].identity,
            lookup.local_claims,
            recording_hints=is_audio,
        )
        for candidate in (
            (selected,)
            if lookup.title_basis is not None
            else set_admission.candidates
            # An ebook keeps one iTunes listing. An audiobook keeps each that
            # matches, for its cover (#2640).
            if (
                is_audio
                and (
                    observation.authority != "itunes_search" or lookup.audio is not None
                )
            )
            or (
                lookup.audio is not None
                and all(
                    candidate.identity.startswith("hardcover-work-")
                    and candidate.identity == candidate.work_identity
                    for candidate in set_admission.candidates
                )
            )
            else (selected,)
        )
    )
    return ProviderObservation(
        observation.provider,
        ProviderStatus.CANDIDATES,
        (),
        filtered,
        ProviderQueryKind.WORK,
        observation.authority,
        accessed_at=observation.accessed_at,
        diagnostics=observation.diagnostics,
        request_accounting=observation.request_accounting,
        dispatch_lineage=observation.dispatch_lineage,
        transformation_lineage=set_admission.transformation,
    )


@dataclass(frozen=True, slots=True)
class QualifiedLaneObservation:
    """One lane's qualified observation and the ladder facts its result records.

    `exhausted_dispatch` and `diagnostics` belong to the lane result only. The
    provider aggregate lifts the refused-product count from its lanes once, in
    `provider_result_diagnostics`, so an adapter never restates it.
    """

    observation: ProviderObservation
    exhausted_dispatch: tuple[WorkDispatchLineage, ...] = ()
    diagnostics: tuple[FailureDiagnostic, ...] = ()
    recording_lookup_hints: tuple[RecordingLookupHint, ...] = ()
    rungs: int = 0
    # Set only on Audible's exhausted asserted audiobook lane (#1307): the
    # corroborated rule over the pages its ladder refused, which the adapter
    # runs only once the alternative lane has also found nothing.
    corroborated: Callable[[], QualifiedLaneObservation | None] | None = (
        dataclass_field(default=None, compare=False)
    )
    # Set only on an ASIN lane (#1723): how it kept each recording, as
    # sorted (product identity, admission basis) pairs.
    admission_bases: tuple[tuple[str, str], ...] = ()
    # Set only by a ladder walk (#1355): the products every refused rung
    # returned, de-duplicated by identity in rung order. Unset, the lane's
    # refused answers are its one qualified answer's.
    ladder_identity_refused: tuple[ProviderCandidate, ...] | None = None

    @property
    def identity_refused_candidates(self) -> tuple[ProviderCandidate, ...]:
        """The lane's refused answers, for its `ProviderLaneResult`."""
        if self.ladder_identity_refused is None:
            return self.observation.identity_refused_candidates
        return self.ladder_identity_refused


def _rung_union(
    refused: tuple[ProviderCandidate, ...], observation: ProviderObservation
) -> tuple[ProviderCandidate, ...]:
    """Add one rung's refused answers to the ladder's, in rung order."""
    seen = {value.identity for value in refused}
    return (
        *refused,
        *(
            value
            for value in observation.identity_refused_candidates
            if value.identity not in seen
        ),
    )


def observe_work_ladder(
    lookup: MetadataLookup,
    observe_rung: Callable[[WorkQuery], ProviderObservation],
    *,
    corroborate: bool = False,
    narrow: Callable[[WorkQuery], ProviderObservation] | None = None,
) -> QualifiedLaneObservation:
    """Walk one WORK lane's query ladder, qualifying each rung as it returns.

    A rung with an admitted product ends the walk. So does any terminal
    failure, which returns that rung's own qualified result: a failure is never
    reclassified as a no-match, so the refusals before it are dropped with it.
    On an audiobook plan a rung that is empty, or whose products work-identity
    admission refuses, continues to the next rung, inside the dispatch budget
    the plan already reserved for the whole ladder. When every rung was refused
    or empty, the lane records each rung's lineage in ladder order with the
    empty-rung and refused-product counts, and keeps the recording hints of the
    earliest refused rung that had any. An ebook plan still stops at the first
    rung that returned products. When no product is admitted there, or every
    rung was empty, it records the rungs it sent the same way (#1499), so a
    miss shows what was searched.

    `narrow` is the adapter's own narrowing request: a rung whose answer is
    over the candidate limit sends its narrowing successor once, and that
    answer is the lane's result.

    The asserted lane of an audiobook plan also keeps band-first lookup hints
    (#1257): the products each rung returned inside the tight runtime band that
    qualification did not keep. They survive an exhausted ladder and an
    admitted rung, never a terminal failure, and at most
    `MAX_RECORDING_LOOKUP_HINTS` are kept, earliest rung first.

    Every result counts the rungs the walk attempted, the last one included
    however it ended (#1258).

    `corroborate` is the catalogue's asserted audiobook lane (#1307). Its
    ladder ends with the leading-number rung. When every rung was empty or
    refused, the exhausted result carries `corroborated`: it qualifies each
    refused rung's page again, in ladder order, with the band-first set rule
    and the corroborated admission rule, and the first page either admits is
    the lane's result. A rule admission counts every rung the walk sent and
    keeps every rung's hints; a band-first admission, whose lineage is the
    exact path's, is recorded as that path stops. The caller runs it only
    after every exact path, the alternative lane's and every ASIN lane's
    included, admitted nothing. Every reading up to here leaves a translator
    the source listed inside its authors as one more author. Only where all
    of them admitted nothing are the same refused pages read again with the
    lift (#1878), every exact pass and then the rule's, with no request
    added, and a page's admission is recorded as its replay reads it
    (`_lifted_answer`).
    """
    corroborate = (
        corroborate
        and lookup.audio is not None
        and lookup.title_basis is None
        and lookup.recording_corroboration is not None
    )
    exhausted: list[WorkDispatchLineage] = []
    empty_rungs = 0
    refused_products = 0
    hints: tuple[ProviderCandidate, ...] = ()
    tight: list[RecordingLookupHint] = []
    refused_pages: list[tuple[int, ProviderObservation]] = []
    # Every refused rung's answers (#1355). An admitted rung or a terminal
    # failure drops them with the lane's other refusals.
    identity_refused: tuple[ProviderCandidate, ...] = ()
    observation: ProviderObservation | None = None
    for query in work_query_ladder(
        lookup.title or "",
        lookup.authors,
        audiobook=lookup.audio is not None,
        leading_number=corroborate,
    ):
        physical = observe_rung(query)
        if (
            narrow is not None
            and physical.status is ProviderStatus.CANDIDATE_LIMIT_EXCEEDED
        ):
            narrowed = qualify_provider_observation(narrow(query), lookup)
            return QualifiedLaneObservation(
                narrowed,
                rungs=len(exhausted) + 1,
                ladder_identity_refused=_rung_union(identity_refused, narrowed),
            )
        observation = qualify_provider_observation(physical, lookup)
        identity_refused = _rung_union(identity_refused, observation)
        if (
            lookup.audio is not None
            and lookup.title_basis is None
            and physical.status is ProviderStatus.CANDIDATES
            and observation.status
            in {ProviderStatus.NO_MATCH, ProviderStatus.CANDIDATES}
        ):
            tight.extend(
                recording_lookup_hints(
                    physical.candidates,
                    (*observation.candidates, *observation.recording_lookup_candidates),
                    lookup.local_claims,
                    WorkDispatchLineage.from_query(query),
                )
            )
        if physical.status is ProviderStatus.NO_MATCH:
            empty_rungs += 1
        elif (
            lookup.audio is not None
            and physical.status is ProviderStatus.CANDIDATES
            and observation.status is ProviderStatus.NO_MATCH
        ):
            refused_products += len(physical.candidates)
            hints = hints or observation.recording_lookup_candidates
            refused_pages.append((len(exhausted), physical))
        elif observation.status is ProviderStatus.CANDIDATES:
            return QualifiedLaneObservation(
                observation,
                recording_lookup_hints=_bounded_lookup_hints(
                    tight, observation, lookup.local_claims
                ),
                rungs=len(exhausted) + 1,
            )
        elif (
            lookup.audio is None
            and physical.status is ProviderStatus.CANDIDATES
            and observation.status is ProviderStatus.NO_MATCH
        ):
            # An ebook ladder ends at its first rung with products, so the
            # refused rung is the last one it sent (#1499).
            exhausted.append(WorkDispatchLineage.from_query(query))
            return QualifiedLaneObservation(
                observation,
                tuple(exhausted),
                work_ladder_diagnostics(empty_rungs, len(physical.candidates)),
                rungs=len(exhausted),
                ladder_identity_refused=identity_refused,
            )
        else:
            return QualifiedLaneObservation(observation, rungs=len(exhausted) + 1)
        exhausted.append(WorkDispatchLineage.from_query(query))
    if observation is None:
        raise MetadataReportError("work query ladder is empty")
    if lookup.audio is None:
        return QualifiedLaneObservation(
            observation,
            tuple(exhausted),
            work_ladder_diagnostics(empty_rungs, 0),
            rungs=len(exhausted),
            ladder_identity_refused=identity_refused,
        )
    observation = replace(observation, recording_lookup_candidates=hints)

    def corroborated() -> QualifiedLaneObservation | None:
        for index, physical in refused_pages:
            admitted = qualify_provider_observation(physical, lookup, corroborate=True)
            if admitted.status is ProviderStatus.CANDIDATES:
                return _refused_page_admission(
                    admitted, index, tight, exhausted, lookup
                )
        # Only once the walk as main made it admitted nothing is the lane
        # read again with the lift, from the same pages: every exact pass,
        # then the rule's (#1878). A product spelled another way waits until
        # no page admits another product (#2790).
        spelled: QualifiedLaneObservation | None = None
        for ruling in (False, True):
            for index, physical in refused_pages:
                lifted = _lifted_answer(physical, lookup, corroborate=ruling)
                if lifted is None:
                    continue
                answer = _refused_page_admission(
                    lifted, index, tight, exhausted, lookup
                )
                if not spelled_another_way(lifted.transformation_lineage):
                    return answer
                spelled = spelled or answer
        return spelled

    return QualifiedLaneObservation(
        observation,
        tuple(exhausted),
        work_ladder_diagnostics(empty_rungs, refused_products),
        _bounded_lookup_hints(tight, observation, lookup.local_claims),
        len(exhausted),
        corroborated
        if corroborate and lookup.corroborated_rule and refused_pages
        else None,
        ladder_identity_refused=identity_refused,
    )


def _refused_page_admission(
    admitted: ProviderObservation,
    index: int,
    tight: list[RecordingLookupHint],
    exhausted: list[WorkDispatchLineage],
    lookup: MetadataLookup,
) -> QualifiedLaneObservation:
    """Record one refused page's later admission as the lane's result.

    A rule admission names its own production, so its record can count
    every rung sent. A band-first admission replays as the exact path that
    admitted its one product, so it is recorded as that path would be:
    rungs and hints up to its rung, page `index` (#1307).
    """
    ruled = (
        admitted.transformation_lineage is not None
        and admitted.transformation_lineage.production == CORROBORATED_TITLE_PRODUCTION
    )
    return QualifiedLaneObservation(
        admitted,
        recording_lookup_hints=_bounded_lookup_hints(
            (
                tight
                if ruled
                else [hint for hint in tight if exhausted.index(hint.rung) <= index]
            ),
            admitted,
            lookup.local_claims,
        ),
        rungs=len(exhausted) if ruled else index + 1,
    )


def _lifted_answer(
    physical: ProviderObservation, lookup: MetadataLookup, *, corroborate: bool
) -> ProviderObservation | None:
    """One refused page read with the lift, as its lane's replay reads it.

    The report and every replay read the lane's recorded products alone,
    every reading made before the lift first (#1878). So the products the
    lift admits from the page are qualified again on their own, with the
    rule beside them as the replay has it, until that reading keeps exactly
    the products it read: what is recorded is what the replay computes.
    """
    answer = qualify_provider_observation(
        physical, lookup, corroborate=corroborate, lift=True
    )
    page: tuple[ProviderCandidate, ...] | None = None
    # Each reading keeps some of the products it read, so the page shrinks
    # until it holds.
    for _reading in range(len(physical.candidates) + 1):
        if answer.status is not ProviderStatus.CANDIDATES:
            return None
        kept = {candidate.identity for candidate in answer.candidates}
        read = tuple(c for c in physical.candidates if c.identity in kept)
        if read == page:
            return answer
        page = read
        answer = qualify_provider_observation(
            replace(physical, candidates=read), lookup, corroborate=True, lift=True
        )
    return None


def _bounded_lookup_hints(
    tight: list[RecordingLookupHint],
    final: ProviderObservation,
    local_claims: tuple[LocalClaim, ...],
) -> tuple[RecordingLookupHint, ...]:
    """Keep the earliest hints whose ASIN the lane's final result does not hold.

    A product refused on one rung and admitted on a later one is the final
    result's candidate rather than a hint. A hint inside the band read exactly
    comes before one only the minute floor brings in (#1307), so every hint
    the exact band kept is still kept.
    """
    local = local_claim_runtime_seconds(local_claims)
    held = candidate_asins((*final.candidates, *final.recording_lookup_candidates))
    kept: dict[str, RecordingLookupHint] = {}
    for hint in sorted(
        tight,
        key=lambda value: (
            runtime_agreement(local, value.runtime_seconds).outcome
            is not CorroborationOutcome.CORROBORATED
        ),
    ):
        if len(kept) == MAX_RECORDING_LOOKUP_HINTS:
            break
        if hint.asin not in held:
            kept.setdefault(hint.asin, hint)
    return tuple(kept[asin] for asin in sorted(kept))


def _shaped_with_runtime_comparison(
    candidate: ProviderCandidate,
    corroborated: bool,
    local_claims: tuple[LocalClaim, ...],
    *,
    recording_hints: bool = False,
) -> ProviderCandidate:
    """Preserve the media-health comparison before limiting edition applicability.

    Audio lookup hints retain raw duration statements for later vetoes, but
    media health still records this comparison at its original boundary.
    Corroborated candidates cannot be short within the accepted tight band.
    """
    shaped = _admitted_candidate_shape(
        candidate, corroborated, recording_hints=recording_hints
    )
    if corroborated or not runtime_short_of_stated(candidate, local_claims):
        return shaped
    return replace(shaped, runtime_short_of_local=True)


def _admitted_candidate_shape(
    candidate: ProviderCandidate, corroborated: bool, *, recording_hints: bool = False
) -> ProviderCandidate:
    """Shape one admitted candidate to the scope its evidence earned.

    Admission decides *whether* a candidate describes this item; this
    decides *how much* of what it says the report keeps. Without
    corroboration work statements survive, with informational audio ASIN and
    DURATION hints when requested. These hints grant no edition applicability.
    Corroboration retains the edition-bearing statements ADR-0061 names.

    It is shared by the two lanes that can reach an uncorroborated
    candidate -- the title-and-author search, and an ASIN lane the item's
    own surfaces did not name -- so both demote in exactly one way.
    """
    neutral_creators = tuple(
        claim
        for claim in candidate.claims
        if claim.scope is ClaimScope.WORK
        and claim.kind is ClaimKind.CREATOR
        and claim.role is None
    )
    neutral_bindings = complete_creator_identity_bindings(candidate, neutral_creators)
    reject_neutral_creators = neutral_bindings is not None and len(
        {binding.identity for binding in neutral_bindings}
    ) != len(neutral_bindings)
    reject_mixed_author_creators = _mixed_work_creator_roles(candidate)
    reject_creator_authority = reject_neutral_creators or reject_mixed_author_creators
    rejected_creator_references = (
        {claim.reference for claim in neutral_creators}
        if reject_neutral_creators
        else set()
    )
    if reject_mixed_author_creators:
        rejected_creator_references.update(
            claim.reference
            for claim in candidate.claims
            if claim.scope is ClaimScope.WORK and claim.kind is ClaimKind.CREATOR
        )
    allowed_claims = {
        ClaimKind.TITLE,
        ClaimKind.CREATOR,
        ClaimKind.SERIES,
        ClaimKind.SERIES_SEQUENCE,
        ClaimKind.DESCRIPTION,
        ClaimKind.GENRE,
        ClaimKind.TAG,
        ClaimKind.PUBLICATION_DATE,
        ClaimKind.CONTRIBUTOR,
    }
    neutral_rejection_sibling_claims = {
        ClaimKind.ISBN,
        ClaimKind.ASIN,
        ClaimKind.PUBLICATION_DATE,
    }
    allowed_evidence = {
        ProviderEvidenceKind.AUTHOR_IDENTITY,
        ProviderEvidenceKind.CONTRIBUTOR_IDENTITY,
        ProviderEvidenceKind.FIRST_PUBLICATION_DATE,
        ProviderEvidenceKind.WORK_COVER_ID,
        ProviderEvidenceKind.TAXONOMY,
        ProviderEvidenceKind.DESCRIPTION_TRANSFORMATION,
    }
    filtered_claims = tuple(
        claim
        for claim in candidate.claims
        if claim.reference not in rejected_creator_references
        and (
            (claim.scope is ClaimScope.WORK and claim.kind in allowed_claims)
            or (
                claim.scope is ClaimScope.EDITION
                and claim.kind in {ClaimKind.TITLE, ClaimKind.CREATOR}
                and candidate.work_identity != "unresolved"
                and any(
                    e.kind is ProviderEvidenceKind.EDITION_WORK_RELATION
                    and e.value == candidate.work_identity
                    for e in candidate.evidence
                )
            )
            or (
                reject_creator_authority
                and claim.scope is ClaimScope.EDITION
                and claim.kind in neutral_rejection_sibling_claims
                and claim.state is FieldState.VALID
            )
            or (
                recording_hints
                and claim.kind
                in {
                    ClaimKind.ASIN,
                    ClaimKind.ISBN,
                    ClaimKind.DURATION,
                    ClaimKind.LANGUAGE,
                }
            )
            or _corroborated_edition_claim(claim, corroborated)
        )
    )
    filtered_references = {claim.reference for claim in filtered_claims}
    return ProviderCandidate(
        candidate.identity,
        candidate.work_identity,
        filtered_claims,
        tuple(
            value
            for value in dramatised_cut_evidence(candidate)
            if (
                not (
                    reject_creator_authority
                    and value.kind
                    in {
                        ProviderEvidenceKind.AUTHOR_IDENTITY,
                        ProviderEvidenceKind.CONTRIBUTOR_IDENTITY,
                    }
                )
                and (value.scope is ClaimScope.WORK and value.kind in allowed_evidence)
                or value.kind
                in {
                    ProviderEvidenceKind.EDITION_WORK_RELATION,
                    ProviderEvidenceKind.EDITION_WORK_RELATION_CONTRADICTION,
                }
                or (
                    recording_hints
                    and value.kind
                    in {
                        ProviderEvidenceKind.EDITION_STATEMENT,
                        ProviderEvidenceKind.RECORDING_CUT,
                    }
                )
                or (
                    value.scope is ClaimScope.EDITION
                    and value.kind is ProviderEvidenceKind.PUBLICATION_DATE_TEXT
                    and value.date_normalized is not None
                    and value.date_confidence is DateLinkConfidence.UNRESOLVED
                    and (
                        not value.links
                        or any(
                            link.publication_date_relation
                            is PublicationDateRelation.MANIFESTATION_INCOMPATIBLE
                            for link in value.links
                        )
                    )
                )
                or (
                    corroborated
                    and value.scope is ClaimScope.EDITION
                    and value.kind
                    in {
                        ProviderEvidenceKind.ASIN_MARKETPLACE,
                        ProviderEvidenceKind.CHAPTER_STRUCTURE,
                    }
                )
            )
        ),
        tuple(
            binding
            for binding in candidate.identity_bindings
            if binding.claim_reference in filtered_references
        ),
    )


def _corroborated_edition_claim(claim: ProviderClaim, corroborated: bool) -> bool:
    """Whether a corroborated candidate may keep one edition-bearing claim.

    Retain bounded contributor outcomes and roles so incomplete credits cannot
    become an apparently complete narrator ensemble. Their retention grants no
    value authority. Other recording fields require a valid stated value; an
    unlabelled ISBN remains unknown rather than gaining recording applicability.
    """
    if not corroborated:
        return False
    if claim.scope is ClaimScope.WORK and claim.kind is ClaimKind.CONTRIBUTOR:
        return True
    if claim.state is not FieldState.VALID:
        return False
    if claim.scope is ClaimScope.EDITION and claim.kind is ClaimKind.ASIN:
        return canonical_asin(claim.value) is not None
    if claim.scope is ClaimScope.EDITION and claim.kind is ClaimKind.ISBN:
        return claim.applicability == "unknown"
    if claim.scope is ClaimScope.EDITION and claim.kind in {
        ClaimKind.ADULT_PRODUCT,
        ClaimKind.DURATION,
        ClaimKind.LANGUAGE,
        ClaimKind.PUBLISHER,
        ClaimKind.IMPRINT,
        ClaimKind.PUBLICATION_DATE,
    }:
        return True
    return claim.scope is ClaimScope.WORK and claim.kind is ClaimKind.SUBTITLE


def _mixed_work_creator_roles(candidate: ProviderCandidate) -> bool:
    """A typed author set cannot be projected from a mixed creator collection."""
    roles = {
        claim.role
        for claim in candidate.claims
        if claim.scope is ClaimScope.WORK and claim.kind is ClaimKind.CREATOR
    }
    return "author" in roles and len(roles) > 1


def _target_asserted_asin_claims(
    target: TargetSnapshot,
) -> tuple[LocalClaim, ...]:
    """Record the ASIN the target asserts as one claim of its own basis.

    The claim exists so the assertion can be cited: a lane fed by it names this
    reference, the report states the surface it came from, and provider
    recovery can rebuild the same lane from the retained document. It is
    deliberately no more than that -- `audiobook_discovery_plan` refuses it as
    an identifier surface, and `_identifier_lane_candidates` still makes the
    runtime band judge everything it obtains (ADR-0061).

    Only a canonical value becomes a claim. The Audiobookshelf projection
    already delivers anything else as a non-`VALUE` field with no value, so
    there is nothing here to report as malformed that the target did not.
    """
    return tuple(
        LocalClaim.create(
            kind=ClaimKind.ASIN,
            observed=field.value,
            canonical=value,
            excerpt=field.value,
            applicability="not_applicable",
            basis="target_metadata",
            checksum="not_applicable",
            applicability_basis="not_applicable",
            scope=ClaimScope.EDITION,
            occurrence=0,
        )
        for field in target.fields
        if field.destination is TargetDestination.ASIN
        and field.state is TargetFieldState.VALUE
        and type(field.value) is str
        and (value := canonical_asin(field.value)) is not None
    )


def _link_stands(link: OwnerLink | None, medium: str) -> bool:
    """Whether the item's owner link stands for this preparation (#1477).

    Any standing link supersedes the carried admission (ADR-0088 clause 1 as
    ADR-0104 amends it) and every carried record (ADR-0111): a recording link
    names the product itself, and under any link a carried record would be
    admitted on the local values, which never admit while the owner's link
    stands.
    """
    return link is not None and link.medium == medium and owner_link_anchors(link.scope)


def _prior_admission_claims(
    prior: MetadataReport | None,
    extracted: tuple[LocalClaim, ...],
    *,
    own_asin_given_up: bool = False,
) -> tuple[LocalClaim, ...]:
    """Carry the edition an earlier preparation admitted, as a claim (#1316).

    `prior` is the current report for this exact track set. What it admitted is
    decided by `admitted_recording_asin`; this only records it, so the carried
    lane can cite its source and provider recovery can rebuild it from the
    retained document. An item whose own surfaces now name an ASIN carries
    nothing: it looks its own product up. So does one whose own ASIN was given
    up to fit a one-file report (#2130): leaving a claim out of the report
    does not make the item one without an ASIN. The claim is an assertion like
    the target's own ASIN, never one of the item's identifier surfaces
    (ADR-0088).
    """
    if prior is None or own_asin_given_up or local_identifier_asins(extracted):
        return ()
    asin = admitted_recording_asin(prior)
    if asin is None:
        return ()
    return (
        LocalClaim.create(
            kind=ClaimKind.ASIN,
            observed=asin,
            canonical=asin,
            excerpt=asin,
            applicability="not_applicable",
            basis="prior_admission",
            checksum="not_applicable",
            applicability_basis="not_applicable",
            scope=ClaimScope.EDITION,
            occurrence=0,
        ),
    )


class GenerateMetadataReport:
    """Coordinate one fresh, report-only observation and durable publication."""

    def __init__(
        self,
        *,
        target: TargetReader,
        inspector: EpubInspector,
        repository_factory: Callable[[], ReportRepository],
        providers: tuple[ProviderBinding, ...],
        connection: TargetConnectionConfiguration,
        library: LibraryConfiguration,
        mount: MediaMountConfiguration | None,
        limits: ReportLimits,
        cover_observer: CoverObserver | None = None,
        audio_inspector: AudioInspector | None = None,
        publication_authority_guard: Callable[[], None] | None = None,
        publication_receipt: Callable[[ReportRepository, MetadataReport], bool | None]
        | None = None,
        require_singular_target: bool = False,
        timing: StageTimer | None = None,
        research: bool = False,
        research_slot: bool = False,
        refreshed: bool = False,
        kindle_inspector: KindleInspector | None = None,
    ) -> None:
        self._target = target
        self._inspector = inspector
        self._kindle_inspector = kindle_inspector
        self._repository_factory = repository_factory
        self._providers = providers
        self._connection = connection
        self._library = library
        self._mount = mount
        self._limits = limits
        self._cover_observer = cover_observer
        self._audio_inspector = audio_inspector
        self._publication_authority_guard = publication_authority_guard
        self._publication_receipt = publication_receipt
        self._require_singular_target = require_singular_target
        self._timing = timing or StageTimer(None)
        # A scheduled search of a finished book (ADR-0102), and whether a slot
        # time has passed since its previous publication, which tells an
        # unmatched audiobook's slot search from its weekly one (ADR-0111).
        self._research = research
        self._research_slot = research_slot
        # Work the owner started afresh while it waited carries nothing.
        self._refreshed = refreshed

    def run(
        self, item: str, file_index: int, expected_file_identity: str | None = None
    ) -> str:
        if self._mount is None:
            raise UnsupportedMediaError("unsupported media")
        initial = self._safe_read(item)
        if (
            initial.media_kind not in {"ebook", "audiobook"}
            or type(file_index) is not int
            or not 0 <= file_index < len(initial.files)
        ):
            raise UnsupportedMediaError("unsupported media")
        selected = initial.files[file_index]
        audiobook = initial.media_kind == "audiobook"
        if (
            # An AZW3 or MOBI file is prepared from its own header where a
            # header reader is composed (#751).
            (
                selected.format not in PREPARED_EBOOK_FORMATS
                or (
                    selected.format in KINDLE_FILE_FORMATS
                    and self._kindle_inspector is None
                )
            )
            if not audiobook
            # F44 admits the item the catalogue admits: one to
            # `MAX_AUDIO_TRACKS` audio files, every one of them in a container
            # format the isolated inspector understands, with an inspector
            # composed for them, selected as the whole ordered set.
            else (
                file_index != 0
                or not 1 <= len(initial.files) <= MAX_AUDIO_TRACKS
                or any(
                    value.format not in AUDIO_FILE_FORMATS for value in initial.files
                )
                or self._audio_inspector is None
            )
        ):
            raise UnsupportedMediaError("unsupported media")
        # An audiobook is prepared as one item, so the identity the catalogue
        # bound the work to is the identity of its ordered track set, which for
        # a one-track item is that track's own.
        item_identity = (
            audio_set_identity(tuple(value.identity for value in initial.files))
            if audiobook
            else selected.identity
        )
        if (
            expected_file_identity is not None
            and item_identity != expected_file_identity
        ):
            raise CurrentnessError("target file changed")

        repository: ReportRepository | None = None
        local: InspectionResult | None = None
        audio: AudioInspectionResult | None = None
        companion: CompanionEbook | None = None
        link: OwnerLink | None = None
        try:
            repository = self._repository_factory()
            current_document = repository.current_optional(
                self._connection.name, self._library.name, item, item_identity
            )
            # The item's owner link is read once, beside its current report,
            # and steers this whole preparation (#1477).
            link = repository.current_owner_link(
                self._connection.name, self._library.name, item
            )
            # The current report is keyed on this exact item identity, which
            # for an audiobook is its ordered track set: a changed set reads
            # nothing here, so it carries no earlier admission (#1316).
            prior = (
                None
                if current_document is None
                else MetadataReport.from_json(current_document)
            )
            expected_current = None if prior is None else prior.report_id

            try:
                with self._timing.measure("extraction", "none"):
                    if audiobook:
                        # ``self._audio_inspector`` was proved non-``None`` by
                        # the media gate above.
                        audio = cast("AudioInspector", self._audio_inspector).inspect(
                            self._mount,
                            initial.files,
                            self._limits.audio_source_bytes,
                            # What sidecar association reads about the
                            # target item (#1481).
                            association=AudioAssociationContext(
                                initial.title, initial.fields, initial.own_file_names
                            ),
                        )
                        # An audiobook is planned from its facts, so a result
                        # that states none is no inspection at all. Refuse it
                        # here rather than plan the item blind (#1303).
                        if (
                            type(audio) is not AudioInspectionResult
                            or type(audio.audio) is not AudioFacts
                        ):
                            raise ItemInspectionError("EPUB inspection failed")
                        if initial.companion is not None:
                            companion = self._inspect_companion(initial.companion)
                    else:
                        # The media gate proved a Kindle file has its reader.
                        local = (
                            cast("KindleInspector", self._kindle_inspector)
                            if selected.format in KINDLE_FILE_FORMATS
                            else self._inspector
                        ).inspect(
                            self._mount,
                            selected.relative_path,
                            self._limits.source_archive_bytes,
                        )
            except MetadataReportError:
                raise
            except Exception as error:
                # The inspector reads owner-supplied media off a mount, so its
                # failures are archive, filesystem, and decoding faults it does
                # not declare. All of them mean the same thing to a caller --
                # this item could not be inspected -- which is a per-item
                # outcome that leaves the rest of a batch runnable.
                raise ItemInspectionError("EPUB inspection failed") from error
        except MetadataReportError as error:
            _release_repository(repository, error)
            raise
        except Exception as error:
            # Covers the repository handle and the current-report read as well
            # as the inspection above; neither seam declares an error type, and
            # this layer owes its caller a ``MetadataReportError`` rather than a
            # raw adapter fault. The repository is released on every path.
            failure = MetadataReportError("EPUB inspection failed")
            _release_repository(repository, failure)
            raise failure from error

        target_title_claim = (
            ()
            if initial.title is None
            else (
                LocalClaim.create(
                    kind=ClaimKind.TITLE,
                    observed=initial.title,
                    canonical=normalize_title(initial.title),
                    excerpt=initial.title,
                    applicability="not_applicable",
                    basis="target_metadata",
                    checksum="not_applicable",
                    applicability_basis="not_applicable",
                    scope=ClaimScope.WORK,
                    occurrence=0,
                ),
            )
        )
        # Claims are evidence, not a set: retain the target observation first and
        # then the inspector's DOM/source occurrence order.  Content-addressed
        # references are deliberately not an ordering key.
        extracted = (
            audio.claims
            if audio is not None
            else cast("InspectionResult", local).claims
        )

        def audiobook_claims(
            evidence: AudioInspectionResult,
        ) -> tuple[LocalClaim, ...]:
            # The asserted ASIN is retained only on the audiobook path: it is
            # an audiobook identifier, and admitting it beside an EPUB's claims
            # would change every ebook report for a field no ebook lane reads.
            return (
                *target_title_claim,
                *_target_asserted_asin_claims(initial),
                *target_performance_claims(initial.fields),
                # The owner's link supersedes a carried admission (#1477):
                # the item is asked through the record the owner chose.
                *(
                    ()
                    if _link_stands(link, "audiobook")
                    else _prior_admission_claims(
                        prior,
                        evidence.claims,
                        own_asin_given_up=evidence.own_asin_given_up,
                    )
                ),
                *evidence.claims,
            )

        # A scheduled search of a finished book carries each source's matched
        # record from the current report of this file (#1353, ADR-0111). An
        # ordinary preparation, a changed file (no current report) and an
        # unmatched audiobook's weekly search carry none, nor does work the
        # owner started afresh while it waited, and the owner's standing link
        # supersedes every carry.
        records = (
            admitted_source_records(prior)
            if self._research
            and not self._refreshed
            and prior is not None
            and (self._research_slot or not recording_unmatched(prior))
            and not _link_stands(link, initial.media_kind)
            else ()
        )
        if audio is not None:
            try:
                return self._publish_audio_report(
                    repository,
                    item,
                    file_index,
                    item_identity,
                    selected,
                    initial,
                    audio,
                    audiobook_claims(audio),
                    expected_current,
                    companion,
                    link,
                    records,
                )
            except _AudioReportOverflow as overflow:
                # One file has no item budget, and claims cannot leave a
                # report whose providers were asked with them, so the file is
                # prepared once more without the claims read last (#2130).
                trimmed = _claims_covering_overflow(audio, overflow.error.size)
                if trimmed is None:
                    failure = AudioItemInspectionError(
                        AudioInspectionOutcome.RESOURCE_LIMIT
                    )
                    _release_repository(repository, failure)
                    raise failure from overflow.error
                return self._publish_audio_report(
                    repository,
                    item,
                    file_index,
                    item_identity,
                    selected,
                    initial,
                    trimmed,
                    audiobook_claims(trimmed),
                    expected_current,
                    companion,
                    link,
                    records,
                    prepared_again=True,
                    earlier_statuses=overflow.error.statuses,
                )
        combined_claims = (*target_title_claim, *extracted)
        return self._publish_ebook_report(
            repository,
            item,
            file_index,
            selected,
            initial,
            cast("InspectionResult", local),
            combined_claims,
            expected_current,
            link,
            records,
        )

    def _publish_ebook_report(
        self,
        repository: ReportRepository,
        item: str,
        file_index: int,
        selected: TargetFile,
        initial: TargetSnapshot,
        local: InspectionResult,
        combined_claims: tuple[LocalClaim, ...],
        expected_current: str | None,
        link: OwnerLink | None,
        records: tuple[CarriedRecord, ...] = (),
    ) -> str:
        """Publish one ebook report: its link phase, then its own plan."""
        base_plan = metadata_discovery_plan(
            initial, combined_claims, library_languages=self._library.languages
        )
        cover_aggregate_deadline = time.monotonic() + 60.0
        try:
            with self._timing.measure("cover", "target"):
                current_sources = (
                    local.cover_sources
                    if self._cover_observer is None
                    else self._cover_observer.observe_current(
                        initial, local.cover_sources, cover_aggregate_deadline
                    )
                )
        except BaseException as error:
            # Acquisition owns no publication; preserve cancellation and the
            # original failure while releasing the already-open repository.
            _release_repository(repository, error)
            raise
        phase = self._observe_owner_link(
            repository, link, base_plan, cover_aggregate_deadline, item, initial
        )
        plan = (
            metadata_discovery_plan(
                initial,
                combined_claims,
                library_languages=self._library.languages,
                anchored=True,
                anchor=phase.anchor,
            )
            if phase.anchored
            else base_plan
        )
        observations, descriptors = self._observe_providers(
            repository,
            plan,
            cover_aggregate_deadline,
            item,
            "discovery",
            self._main_bindings(phase),
            records=records,
            record_context=target_work_identity_context(
                TargetFacts(
                    self._connection.name, self._library.name, item, initial.fields
                )
            ),
        )
        observations = phase.merged((plan,), observations)
        descriptors = join_phase_cover_descriptors(phase.descriptors, descriptors)

        reasons = tuple(
            sorted(
                {f"{claim.basis}_{claim.kind.value}" for claim in local.claims}
                | ({"rear_resource_limit"} if local.rear_resource_limit else set())
                or {"no_opening_claims"}
            )
        )
        try:
            with self._timing.measure("cover", "provider"):
                cover_sources = (
                    local.cover_sources
                    if self._cover_observer is None
                    else self._cover_observer.observe(
                        initial,
                        tuple(observations),
                        current_sources,
                        tuple(descriptors),
                        cover_aggregate_deadline,
                        # Read when the report is assembled, so a switch
                        # listed before this preparation is offered back.
                        repository.retained_cover_original(
                            self._connection.name, self._library.name, item
                        ),
                    )
                )
            report = MetadataReport.create(
                target=TargetFacts(
                    self._connection.name,
                    self._library.name,
                    item,
                    initial.fields,
                ),
                file=FileFacts(
                    file_index,
                    selected.identity,
                    local.content_digest,
                    selected.format,
                ),
                local_claims=combined_claims,
                local_reasons=reasons,
                providers=tuple(sorted(observations, key=lambda value: value.provider)),
                field_results=derive_field_results(combined_claims),
                cover_sources=cover_sources,
                cover_recovery=local.cover_recovery,
                owner_link=phase.facts,
                carried_records=records,
                kindle=local.kindle,
            )
        except Exception as error:
            # Cleanup only: the report assembly spans domain construction over
            # everything the providers returned, and this handler exists to
            # release the repository handle rather than to classify anything.
            # The failure is re-raised unchanged, and a ``close`` that itself
            # fails no longer displaces it: the release failure is noted on it
            # instead.
            _release_repository(repository, error)
            raise
        return self._publish(repository, report, expected_current)

    def _observe_providers(
        self,
        repository: ReportRepository,
        plan: MetadataDiscoveryPlan,
        deadline: float,
        item: str,
        phase: str,
        bindings: tuple[ProviderBinding, ...] | None = None,
        catalogue_plan: MetadataDiscoveryPlan | None = None,
        prior_observations: tuple[ProviderObservation, ...] = (),
        recording_title: str = "",
        records: tuple[CarriedRecord, ...] = (),
        record_context: tuple[str, tuple[str, ...]] | None = None,
    ) -> tuple[tuple[ProviderObservation, ...], tuple[ProviderCoverDescriptor, ...]]:
        """Dispatch one discovery plan across the configured provider bindings.

        Both media branches run this one loop, so an audiobook observation is
        bounded, classified, and diagnosed exactly as an ebook one is. Each
        dispatched binding is bounded by its own share of `deadline`: at most
        `_PROVIDER_DEADLINE_SHARE_SECONDS` from its dispatch and never past the
        aggregate, so one slow provider cannot spend the window the bindings
        after it and the alternative cover fetches need (#1248). What the
        branches differ in is the plan they hand it -- ISBN and work lanes, or
        ASIN and work lanes. Both hand the descriptors it returns to the same
        cover observer.

        `bindings` narrows the dispatch to a subset of the configured ones,
        which is how the audiobook path runs its ASIN feed over exactly the
        providers that had nothing to answer in phase one. The loop itself is
        unchanged, so a fed observation is bounded and diagnosed identically.

        `catalogue_plan`, when given, is the plan the Audible catalogue is
        handed instead of `plan`: the same lanes and its carried product lane
        (#1316). Every other binding is handed `plan`, so a per-ASIN provider
        still answers nothing in phase one and is fed the carried ASIN first.

        A plan dispatches only to bindings whose authority is in its media
        kind's set: `AUDIOBOOK_DISPATCH_ADAPTERS` (ADR-0061 clause 9) or
        `EBOOK_DISPATCH_ADAPTERS` (#1486). Any other binding is skipped before
        its enabled and overflow checks, so it is never built, sent a request,
        or recorded, and neither the configured connections nor `bindings` can
        widen the set.

        A cover-only audiobook authority (iTunes Search) whose `cover_enabled`
        is false is skipped for an audiobook the same way, after its enabled
        check: its answer would supply only a cover the observer discards, so
        it is never sent the title and author (#1779).

        An audiobook's AudioSilo binding runs last, and only when no Audible
        or Audnexus observation of this pass, or of `prior_observations` (the
        phase-one answers an ASIN feed follows), admitted a recording by stated
        runtime, judged against `recording_title` (the item's own title).
        Otherwise it is recorded `not_needed` and sent nothing (#1309).

        A binding whose source carries a record (`records`, #1353) is handed
        its record lane after its search (`record_lookup_plan`), admitted
        against `record_context`; a disabled or overflowed binding never is.

        Each dispatched binding's failures, throttles and deadline stops are
        written as value-free provider events once its observation returns,
        outside the timed stage and before publication, so a report that then
        fails to publish still leaves them (#1299). `item` and `phase` only
        correlate those events.
        """
        observations: list[ProviderObservation] = []
        descriptors: list[ProviderCoverDescriptor] = []
        # One name for the two failure types this loop raises: a credential the
        # factory declared missing, and a factory that broke for any other
        # reason. Both are released and re-raised through the same statements.
        failure: MetadataReportError
        selected = self._providers if bindings is None else bindings
        if plan.audio is not None:
            # AudioSilo is decided last, once Audible and Audnexus have
            # answered, whatever order the connections were configured in.
            selected = tuple(
                sorted(selected, key=lambda value: value.authority == "audiosilo")
            )
        for binding in selected:
            binding_plan = binding_dispatch_plan(binding, plan, catalogue_plan)
            if binding.authority not in dispatch_adapters(
                audio=binding_plan.audio is not None
            ):
                continue
            if not binding.enabled:
                observations.append(
                    _undispatched_observation(
                        binding,
                        binding_plan,
                        ProviderStatus.DISABLED,
                        tuple(
                            lane
                            for lane in binding_plan.lanes
                            if lane.title_basis is None
                        ),
                    )
                )
                continue
            if (
                binding_plan.audio is not None
                and binding.authority in COVER_ONLY_AUDIOBOOK_AUTHORITIES
                and not binding.cover_enabled
            ):
                # Asked for nothing but a cover the observer would discard, it
                # is sent no title or author at all (#1779).
                continue
            if _audiosilo_not_needed(
                binding,
                binding_plan,
                (*prior_observations, *observations),
                recording_title,
            ):
                observations.append(
                    _undispatched_observation(
                        binding,
                        binding_plan,
                        ProviderStatus.NOT_NEEDED,
                        tuple(
                            lane
                            for lane in binding_plan.lanes
                            if lane.kind is ProviderQueryKind.ASIN
                        ),
                    )
                )
                continue
            if binding_plan.overflow:
                observations.append(
                    ProviderObservation(
                        binding.name,
                        ProviderStatus.QUERY_LIMIT_EXCEEDED,
                        authority=binding.authority,
                        diagnostics=provider_attempt_diagnostics(
                            (),
                            status=ProviderStatus.QUERY_LIMIT_EXCEEDED.value,
                        ),
                    )
                )
                continue
            binding_plan = record_lookup_plan(
                binding_plan,
                next(
                    (
                        value
                        for value in records
                        if value.provider == binding.name
                        and value.authority == binding.authority
                    ),
                    None,
                ),
                record_context,
            )
            try:
                provider = binding.factory()
            except CredentialError as error:
                failure = CredentialError(
                    "provider credential unavailable", provider=binding.name
                )
                _release_repository(repository, failure)
                raise failure from error
            except Exception as error:
                # The branch above already carries every credential failure the
                # factory declares. What reaches here is a factory that broke
                # for some other reason, and calling that a credential failure
                # named a provider's stored secret as the cause, marked the
                # preparation non-retryable on ``authentication``, and recorded
                # a durable authentication fault against the provider's
                # recovery health. Report it as what it is: the provider could
                # not be constructed.
                failure = MetadataReportError("provider construction failed")
                _release_repository(repository, failure)
                raise failure from error
            dispatched = time.monotonic()
            share = min(deadline, dispatched + _PROVIDER_DEADLINE_SHARE_SECONDS)
            try:
                with self._timing.measure("provider_search", "provider"):
                    result = observe_provider(
                        binding.name,
                        binding.authority,
                        provider,
                        binding_plan,
                        deadline=share,
                    )
            except Exception as error:
                _release_repository(repository, error)
                raise
            emit_provider_events(
                provider_dispatch_events,
                adapter=binding.authority,
                provider=binding.name,
                item_ref=provider_item_ref(
                    self._connection.name, self._library.name, item
                ),
                phase=phase,
                lanes=binding_plan.lanes,
                observation=result.observation,
                evidence=result.evidence,
                audio=binding_plan.audio is not None,
                elapsed_seconds=time.monotonic() - dispatched,
                deadline_seconds=max(0.0, share - dispatched),
                deadline_kind="aggregate" if share == deadline else "provider_share",
            )
            observations.append(result.observation)
            candidate_descriptors = result.cover_descriptors
            if type(candidate_descriptors) is not tuple or any(
                type(value) is not ProviderCoverDescriptor
                or value.provider != binding.name
                for value in candidate_descriptors
            ):
                failure = MetadataReportError("provider cover result is invalid")
                _release_repository(repository, failure)
                raise failure
            descriptors.extend(candidate_descriptors)
        return tuple(observations), tuple(descriptors)

    def _publish(
        self,
        repository: ReportRepository,
        report: MetadataReport,
        expected_current: str | None,
    ) -> str:
        """Revalidate, write, and read one assembled report back.

        Shared by both media branches so an audiobook report is published under
        exactly the currentness guard, receipt, and read-back an ebook one is.
        """
        try:

            def currentness() -> bool:
                if self._publication_authority_guard is not None:
                    self._publication_authority_guard()
                return require_report_current(
                    self._target,
                    self._inspector,
                    self._mount,
                    self._limits,
                    report,
                    require_singular=self._require_singular_target,
                    audio_inspector=self._audio_inspector,
                )

            publication_receipt = self._publication_receipt
            kept = False

            def receipt(bound: ReportRepository, value: MetadataReport) -> bool:
                nonlocal kept
                assert publication_receipt is not None
                kept = publication_receipt(bound, value) is True
                return kept

            with self._timing.measure("persistence", "none"):
                persisted = (
                    repository.publish(report, currentness, expected_current)
                    if publication_receipt is None
                    else repository.publish(
                        report, currentness, expected_current, receipt
                    )
                )
                # A reading that kept the item's current report stored none.
                if persisted != report.to_json() or (
                    not kept and repository.get(report.report_id) != persisted
                ):
                    raise MetadataReportError("persisted report readback failed")
            return persisted
        except TargetConnectionError:
            raise
        except CurrentnessError as error:
            raise CurrentnessError("target or media changed") from error
        except MetadataReportError:
            raise
        except Exception as error:
            # Publication runs the currentness guard, the injected receipt, and
            # the durable write and read-back through one undeclared repository
            # seam. The typed outcomes callers act on -- a lost connection and a
            # source that is no longer current -- are already re-raised above, so
            # what remains is a publication that did not complete, whatever
            # stopped it, and the cause is chained.
            raise MetadataReportError("report publication failed") from error
        finally:
            if repository is not None:
                repository.close()

    def _dispatch_audio_phases(
        self,
        repository: ReportRepository,
        phase: OwnerLinkPhase,
        plan: MetadataDiscoveryPlan,
        initial: TargetSnapshot,
        cover_aggregate_deadline: float,
        item: str,
        recording_title: str,
        records: tuple[CarriedRecord, ...] = (),
    ) -> tuple[tuple[ProviderObservation, ...], tuple[ProviderCoverDescriptor, ...]]:
        """Run an audiobook's two dispatch phases and merge the link phase in.

        Phase one is the plan over every dispatched binding, the Audible
        catalogue with its carried lane; phase two is the ASIN feed over the
        bindings that answered no lane. Each provider's link-phase
        observation then joins its main-phase one (#1477).
        """
        catalogue_plan = audiobook_carried_plan(plan)
        observations, descriptors = self._observe_providers(
            repository,
            plan,
            cover_aggregate_deadline,
            item,
            "discovery",
            self._main_bindings(phase),
            catalogue_plan=catalogue_plan,
            recording_title=recording_title,
            records=records,
            record_context=target_work_identity_context(
                TargetFacts(
                    self._connection.name, self._library.name, item, initial.fields
                )
            ),
        )
        # Hardcover's audio editions of the book a work link names are leads
        # like a search's (#1477, S18); the lanes they feed are reached
        # through the link (`owner_link_admission`).
        feed = audiobook_asin_feed_plan(
            initial,
            plan,
            (
                *(
                    value
                    for value in phase.observations
                    if value.authority == "hardcover"
                ),
                *observations,
            ),
        )
        unanswered = {value.provider for value in observations if not value.lanes}
        targets = tuple(
            binding
            for binding in self._main_bindings(phase)
            if binding.enabled and binding.name in unanswered
        )
        if feed is not None and targets:
            fed, fed_descriptors = self._observe_providers(
                repository,
                feed,
                cover_aggregate_deadline,
                item,
                "asin_feed",
                targets,
                prior_observations=observations,
                recording_title=recording_title,
            )
            replaced = {value.provider for value in fed}
            observations = (
                tuple(value for value in observations if value.provider not in replaced)
                + fed
            )
            descriptors = (
                tuple(value for value in descriptors if value.provider not in replaced)
                + fed_descriptors
            )
        observations = phase.merged(
            (plan, catalogue_plan, *(() if feed is None else (feed,))), observations
        )
        descriptors = join_phase_cover_descriptors(phase.descriptors, descriptors)
        return tuple(observations), tuple(descriptors)

    def _publish_audio_report(
        self,
        repository: ReportRepository,
        item: str,
        file_index: int,
        item_identity: str,
        selected: TargetFile,
        initial: TargetSnapshot,
        audio: AudioInspectionResult,
        combined_claims: tuple[LocalClaim, ...],
        expected_current: str | None,
        companion: CompanionEbook | None = None,
        link: OwnerLink | None = None,
        records: tuple[CarriedRecord, ...] = (),
        *,
        prepared_again: bool = False,
        earlier_statuses: tuple[ProviderStatus, ...] = (),
    ) -> str:
        """Publish one audiobook report over its own discovery plan.

        An audiobook's identifier is an ASIN, so the plan is built by
        ``audiobook_discovery_plan`` rather than the ISBN one, and it runs
        through the same provider loop an ebook does. Its cover descriptors run
        through the same bounded cover observer as well: the Audible catalog
        and iTunes Search (#1779) are the dispatched authorities that state an
        audiobook cover asset of their own, and each one's `cover_enabled` flag
        is consulted inside that observer.

        Both media branches open one 60-second monotonic aggregate per
        preparation; a one-file audiobook prepared again with fewer claims
        (#2130) opens its own for that second preparation. The incumbent cover read, every provider observation (each
        capped at a 20-second share of what remains), the ASIN feed pass and the
        alternative cover fetches all draw on it; each cover fetch attempt also
        has its own 20-second attempt window. There is no measured reason for
        an audiobook to be bounded differently from an ebook, so it is
        deliberately the same window.

        Dispatch is two phases rather than one. Phase one is the plan above,
        run over every dispatched binding; the Audible catalogue is handed it
        with the carried product lane added, looked up before its search
        (#1316). Phase two runs the ASIN feed -- the carried ASIN, the ASINs the
        first phase promoted and the one the target asserts -- over exactly the
        bindings whose phase-one observation answered no lane at all, which is
        what a per-ASIN provider records when a plan names no product for it.
        Their phase-one observation is *replaced*, never merged: one provider
        states one observation per report, and merging two would fabricate a
        provider that answered a plan it was never given.
        """
        reasons = tuple(
            sorted(
                {f"{claim.basis}_{claim.kind.value}" for claim in audio.claims}
                or {"no_local_audio_claims"}
            )
        )
        # Composition holds no target, so the drops that need one -- the
        # asserted title, authors and recorded series -- land here, on the
        # same persisted field the plan and its replay read (#1255).
        facts = replace(
            audio.audio,
            discovery_titles=surviving_discovery_titles(
                audio.audio.discovery_titles, initial.fields
            ),
        )
        base_plan = audiobook_discovery_plan(
            initial,
            combined_claims,
            audio=facts,
            library_languages=self._library.languages,
            companion=companion,
        )
        cover_aggregate_deadline = time.monotonic() + 60.0
        try:
            with self._timing.measure("cover", "target"):
                current_sources = (
                    ()
                    if self._cover_observer is None
                    else self._cover_observer.observe_current(
                        initial, (), cover_aggregate_deadline
                    )
                )
        except BaseException as error:
            # Acquisition owns no publication; preserve cancellation and the
            # original failure while releasing the already-open repository.
            _release_repository(repository, error)
            raise
        recording_title = TargetFacts(
            self._connection.name, self._library.name, item, initial.fields
        ).work_title
        phase = self._observe_owner_link(
            repository, link, base_plan, cover_aggregate_deadline, item, initial
        )
        plan = (
            audiobook_discovery_plan(
                initial,
                combined_claims,
                audio=facts,
                library_languages=self._library.languages,
                companion=companion,
                anchored=True,
                anchor=phase.anchor,
            )
            if phase.anchored
            else base_plan
        )
        observations, descriptors = self._dispatch_audio_phases(
            repository,
            phase,
            plan,
            initial,
            cover_aggregate_deadline,
            item,
            recording_title,
            records,
        )
        try:
            # An audiobook has no locally extracted cover: its embedded art is
            # recorded as presence inside ``audio`` and never decoded, so the
            # observer starts from an empty local set.
            with self._timing.measure("cover", "provider"):
                cover_sources = (
                    ()
                    if self._cover_observer is None
                    else self._cover_observer.observe(
                        initial,
                        tuple(observations),
                        current_sources,
                        tuple(descriptors),
                        cover_aggregate_deadline,
                        # Read when the report is assembled, so a switch
                        # listed before this preparation is offered back.
                        repository.retained_cover_original(
                            self._connection.name, self._library.name, item
                        ),
                    )
                )
            report = MetadataReport.create(
                target=TargetFacts(
                    self._connection.name,
                    self._library.name,
                    item,
                    initial.fields,
                ),
                file=FileFacts(
                    file_index,
                    item_identity,
                    audio.content_digest,
                    selected.format,
                ),
                local_claims=combined_claims,
                local_reasons=reasons,
                providers=tuple(sorted(observations, key=lambda value: value.provider)),
                field_results=derive_field_results(combined_claims),
                cover_sources=cover_sources,
                audio=_audio_with_runtime_observations(facts, tuple(observations)),
                companion=companion,
                library_languages=self._library.languages,
                owner_link=phase.facts,
                carried_records=records,
            )
        except ReportSizeError as error:
            # Every drop the report makes for its byte bound is already spent,
            # so what is left is the item's own evidence.  For a set of files
            # ADR-0066 names a claim set over the report ceiling the item's
            # budget failure, and it ends this item alone rather than the run
            # (#1798).  The parent inspector refuses most such sets before any
            # provider is asked; this is the rest, measured on the whole
            # report.  One file has no item budget: the first time, the
            # repository stays open and the caller prepares it once more with
            # fewer claims; a second overflow is a file too complex to read
            # (#2130).  Nothing has been published, so only the repository
            # handle is released.
            if facts.composition is AudioChapterComposition.SINGLE_FILE:
                if not prepared_again:
                    raise _AudioReportOverflow(error) from error
                # A provider that refused access on the first attempt still
                # counts when the second overflows too.
                error.statuses = (*earlier_statuses, *error.statuses)
                failure = AudioItemInspectionError(
                    AudioInspectionOutcome.RESOURCE_LIMIT
                )
            else:
                failure = AudioItemInspectionError(
                    AudioInspectionOutcome.MULTI_FILE_BUDGET_EXCEEDED
                )
            _release_repository(repository, failure)
            raise failure from error
        except Exception as error:
            _release_repository(repository, error)
            raise
        return self._publish(repository, report, expected_current)

    def _observe_owner_link(
        self,
        repository: ReportRepository,
        link: OwnerLink | None,
        plan: MetadataDiscoveryPlan,
        deadline: float,
        item: str,
        initial: TargetSnapshot,
    ) -> OwnerLinkPhase:
        """Read the item's owner link at its own sources, before any search.

        A link recorded for the other medium is not read. Otherwise the
        link's lane is dispatched to the link's sources alone, through the
        same provider loop, and settled into the report's link facts.
        """
        # Imported here: the link phase is built on this module's dispatch.
        from mechanical_librarian.application.owner_link_preparation import (
            OwnerLinkPhase,
            link_phase_plan,
            medium_changed_phase,
            settle_owner_link,
        )

        if link is None:
            return OwnerLinkPhase()
        if link.medium != ("ebook" if plan.audio is None else "audiobook"):
            return medium_changed_phase(link)
        lookup = link.lookup
        link_plan = link_phase_plan(plan, lookup)
        bindings = tuple(
            binding
            for binding in self._providers
            if binding.authority in lookup.authorities
        )
        observations, descriptors = (
            self._observe_providers(
                repository, link_plan, deadline, item, "link", bindings
            )
            if bindings
            else ((), ())
        )
        return settle_owner_link(
            lookup,
            link_plan,
            observations,
            descriptors,
            work_title=TargetFacts(
                self._connection.name, self._library.name, item, initial.fields
            ).work_title,
        )

    def _main_bindings(self, phase: OwnerLinkPhase) -> tuple[ProviderBinding, ...]:
        """Every binding but a work link's own source, which the link read."""
        return tuple(
            binding
            for binding in self._providers
            if phase.linked_source is None or binding.authority != phase.linked_source
        )

    def _inspect_companion(self, companion: TargetFile) -> CompanionEbook:
        """Read an audiobook's companion EPUB as corroboration, never as a gate.

        The recording is the preparable unit, so an EPUB beside it that cannot
        be inspected withholds only its own evidence: the report records the
        file it could not read, which keeps currentness bound to it, and the
        recording is prepared from its own media as it would be alone (#1319).
        """
        try:
            result = self._inspector.inspect(
                cast("MediaMountConfiguration", self._mount),
                companion.relative_path,
                self._limits.source_archive_bytes,
            )
        except Exception:
            # Same undeclared archive, filesystem and decoding faults as the
            # ebook branch's inspection; here they cost only this evidence.
            return CompanionEbook(companion.identity, None)
        if type(result) is not InspectionResult:
            return CompanionEbook(companion.identity, None)
        return CompanionEbook(
            companion.identity,
            result.content_digest,
            tuple(
                claim
                for claim in result.claims
                if claim.kind in COMPANION_EBOOK_CLAIM_KINDS
            ),
        )

    def _safe_read(self, item: str) -> TargetSnapshot:
        try:
            value = self._target.read(item)
        except (MetadataReportError, TargetConnectionError):
            raise
        except Exception as error:
            # The target is a protocol over a remote library server and declares
            # no error type beyond the connection failure re-raised above, so
            # transport, decoding, and shape faults all arrive untyped. They are
            # one outcome to every caller: the target could not be read.
            raise MetadataReportError("target read failed") from error
        if type(value) is not TargetSnapshot:
            raise MetadataReportError("target response is invalid")
        return value


def _audio_with_runtime_observations(
    audio: AudioFacts | None, observations: tuple[ProviderObservation, ...]
) -> AudioFacts | None:
    """Record, once per candidate, the truncation qualification measured.

    Retain the qualification result at assembly so it remains available when
    a published report has no comparable runtime. Informational duration may
    survive demotion; read-time health prefers that retained comparison over
    this fallback and emits only one statement per candidate.

    One observation per candidate identity, in identity order, so two providers
    naming the same edition state it once and a document published twice from
    one preparation is byte-identical.

    Unanimous, or silent. An identity is stated only when every candidate
    naming it is marked short; one authority answering that this edition is an
    hour longer than the recording while another answers that it is not is a
    disagreement between providers, and a disagreement is not evidence of a
    shortfall. This is decided here and not at the shaping site because
    qualification runs once per provider and never sees a second provider's
    answer, so assembly is the first place every candidate naming one edition
    is in hand. A runtime-corroborated candidate is not marked short, so a
    corroborated answer silences the identity here. Retained informational
    duration alone does not change that qualification result.
    """
    if audio is None:
        return None
    verdicts: dict[str, bool] = {}
    for observation in observations:
        for candidate in observation.candidates:
            verdicts[candidate.identity] = (
                verdicts.get(candidate.identity, True)
                and candidate.runtime_short_of_local
            )
    identities = sorted(identity for identity, short in verdicts.items() if short)
    if not identities:
        return audio
    return replace(
        audio,
        observations=(
            *audio.observations,
            *(
                AudioObservation(
                    AudioObservationKind.RUNTIME_SHORT_OF_PROVIDER, candidate=identity
                )
                for identity in identities
            ),
        ),
    )


def _audio_set_identity_or_stale(identities: tuple[str, ...]) -> str | None:
    """Name the current track set, or nothing a retained identity can equal."""
    try:
        return audio_set_identity(identities)
    except ReportValueError:
        return None


def require_report_current(
    target: TargetReader,
    inspector: EpubInspector,
    mount: MediaMountConfiguration | None,
    limits: ReportLimits,
    report: MetadataReport,
    *,
    require_singular: bool = False,
    audio_inspector: AudioInspector | None = None,
) -> bool:
    """Revalidate the exact target, media, and ABS cover bound to a report."""
    if (
        mount is None
        or type(report) is not MetadataReport
        or type(limits) is not ReportLimits
    ):
        raise CurrentnessError("target or media changed")
    audiobook = report.file.format in AUDIO_FILE_FORMATS
    if audiobook and audio_inspector is None:
        # A composition that cannot re-read the media it published a report
        # from cannot demonstrate currentness for it.
        raise CurrentnessError("target or media changed")
    try:
        final = target.read(report.target.item)
    except (MetadataReportError, TargetConnectionError):
        raise
    except Exception as error:
        # Same undeclared target seam as ``_safe_read``. Breadth is what keeps
        # this revalidation fail-closed: a read that did not succeed cannot
        # demonstrate currentness, so it must raise rather than return.
        raise MetadataReportError("target read failed") from error
    if type(final) is not TargetSnapshot:
        raise MetadataReportError("target response is invalid")
    if audiobook:
        # An audiobook is bound to its whole ordered track set, so currentness
        # compares the set: its composed identity, its per-track identities and
        # declared part numbers in order, and then every track's bytes. A track
        # added, removed, reordered, replaced, or renumbered moves one of
        # those. The part numbers are compared because the report published
        # them -- as the manifest's `sequence` and `disc`, and as the gap and
        # disorder observations composed from them -- so a set renumbered on
        # the service is a set this report no longer states.
        retained = report.audio
        identities = tuple(value.identity for value in final.files)
        if (
            final.media_kind != "audiobook"
            or final.title != report.target.current_title
            or final.fields != report.target.fields
            or retained is None
            or not retained.tracks
            or len(final.files) != len(retained.tracks)
            or identities != tuple(value.identity for value in retained.tracks)
            or tuple((value.sequence, value.disc) for value in final.files)
            != tuple((value.sequence, value.disc) for value in retained.tracks)
            or _audio_set_identity_or_stale(identities) != report.file.identity
            or final.files[0].format != report.file.format
            or (None if final.companion is None else final.companion.identity)
            != (None if report.companion is None else report.companion.identity)
        ):
            raise CurrentnessError("target or media changed")
        # A companion EPUB's claims are evidence this report states, so its
        # bytes are re-proved like the tracks'. One the report could not read
        # is bound by its identity alone: nothing was read from it.
        if (
            report.companion is not None
            and final.companion is not None
            and report.companion.content_digest is not None
            and not inspector.unchanged(
                mount,
                final.companion.relative_path,
                report.companion.content_digest,
                limits.source_archive_bytes,
            )
        ):
            raise CurrentnessError("target or media changed")
        # An audiobook's evidence is read from the files *and* from every
        # recognized sidecar beside them, so the files' own digests alone prove
        # only half the source. The inspector re-derives the recognized
        # candidate set and re-digests it through the one shared derivation
        # inspection used, and any sidecar added, removed, or edited since
        # publication makes the report stale.
        current = cast("AudioInspector", audio_inspector).unchanged(
            mount,
            tuple(value.relative_path for value in final.files),
            report.file.content_digest,
            limits.audio_source_bytes,
            retained.sidecars,
            retained.tracks,
            own_file_names=final.own_file_names,
        )
    else:
        matches = tuple(
            value for value in final.files if value.identity == report.file.identity
        )
        if (
            final.media_kind != "ebook"
            or final.title != report.target.current_title
            or final.fields != report.target.fields
            or (require_singular and len(final.files) != 1)
            or len(matches) != 1
            or matches[0].format != report.file.format
        ):
            raise CurrentnessError("target or media changed")
        current = inspector.unchanged(
            mount,
            matches[0].relative_path,
            report.file.content_digest,
            limits.source_archive_bytes,
        )
    if not current:
        raise CurrentnessError("target or media changed")
    # Bytes the decoder refused are bound by their recorded digest exactly as
    # decoded bytes are by their artifact's (#1362).
    expected_cover = next(
        (
            source.bytes_digest
            for source in report.cover_sources
            if source.kind is CoverSourceKind.ABS and source.bytes_digest is not None
        ),
        None,
    )
    expected_absent = any(
        source.kind is CoverSourceKind.ABS and source.state is CoverSourceState.ABSENT
        for source in report.cover_sources
    )
    if expected_cover is not None or expected_absent:
        reader = getattr(target, "read_cover", None)
        try:
            current_cover = (
                reader(final.cover)
                if callable(reader) and final.cover is not None
                else None
            )
        except (MetadataReportError, OSError, ValueError):
            raise CurrentnessError("target or media changed") from None
        if expected_absent and current_cover is not None:
            raise CurrentnessError("target or media changed")
        if expected_cover is not None and (
            type(current_cover) is not bytes
            or hashlib.sha256(current_cover).hexdigest() != expected_cover
        ):
            raise CurrentnessError("target or media changed")
    return True


__all__ = [
    "REGENERATE_DERIVED_COMMAND",
    "refit_companion_books",
    "MAX_ASIN_DISCOVERY_LANES",
    "MAX_PROVIDER_DISCOVERY_QUERIES",
    "AudioInspectionResult",
    "AudioInspector",
    "AudioItemInspectionError",
    "CoverObserver",
    "CoverReadError",
    "CoverRedirects",
    "CoverSourceChangedError",
    "CoverTimeoutError",
    "CredentialError",
    "CurrentnessError",
    "DerivedIndexUpdateRequired",
    "DerivedRegenerationRequired",
    "EpubInspector",
    "GenerateMetadataReport",
    "ArtifactAuthorityError",
    "InspectionResult",
    "ItemInspectionError",
    "LedgerAltered",
    "LedgerFromNewerBuild",
    "LedgerMigrationRequired",
    "LedgerRebuildRequired",
    "MetadataDiscoveryLane",
    "MetadataDiscoveryPlan",
    "MetadataLookup",
    "MetadataProvider",
    "MetadataReportError",
    "PersistedStateRefusal",
    "ProviderBinding",
    "ProviderCoverDescriptor",
    "ProviderResult",
    "ProviderFailureSnapshot",
    "ProviderObservationFailure",
    "ProviderObservationCancelled",
    "ProviderObservationInterrupted",
    "ProviderLaneResult",
    "QualifiedLaneObservation",
    "WorkLadderFacts",
    "ReportRepository",
    "ReportNotFoundError",
    "ReportStorageError",
    "TargetFile",
    "TargetNotFoundError",
    "TargetReader",
    "TargetSnapshot",
    "UnsupportedMediaError",
    "admitted_audiobook_identity",
    "recording_admission_basis",
    "recording_match_basis",
    "qualify_provider_lane",
    "alternative_work_lane_permitted",
    "asin_fallback_lane",
    "asin_fallback_permitted",
    "corroborated_rule_permitted",
    "audiobook_asin_feed_plan",
    "audiobook_carried_plan",
    "aggregate_audio_editions",
    "audiobook_discovery_plan",
    "keeping_claims",
    "merge_provider_cover_descriptor",
    "merge_provider_cover_descriptors",
    "merge_provider_diagnostics",
    "metadata_discovery_plan",
    "metadata_lookup",
    "observe_work_ladder",
    "with_lane_dispatch",
    "promoted_asins",
    "provider_isbn_applicability",
    "provider_observation",
    "qualify_provider_observation",
    "require_report_current",
]


def recording_identity_basis(report: MetadataReport) -> dict[str, str] | None:
    if type(report) is not MetadataReport:
        raise MetadataReportError("provider observation is invalid")
    return _domain_recording_identity_basis(report)


def recording_admission_basis(
    report: MetadataReport,
) -> RecordingAdmissionBasis | None:
    if type(report) is not MetadataReport:
        raise MetadataReportError("provider observation is invalid")
    return _domain_recording_admission_basis(report)


def admitted_audiobook_identity(report: MetadataReport) -> bool:
    if type(report) is not MetadataReport:
        raise MetadataReportError("provider observation is invalid")
    return _domain_admitted_audiobook_identity(report)


def recording_match_basis(report: MetadataReport) -> RecordingMatchBasis | None:
    if type(report) is not MetadataReport:
        raise MetadataReportError("provider observation is invalid")
    return _domain_recording_match_basis(report)
