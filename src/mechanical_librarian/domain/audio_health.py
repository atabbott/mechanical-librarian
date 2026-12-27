"""What is wrong with an audiobook's media, stated as closed observations.

An owner reading an audiobook's evidence could see every field the inspection
read and still not be told the one thing they can act on: that the recording
runs an hour short of the edition it was matched to, that its chapter cuts are
not that edition's, that its declared track order has a hole in it, or that a
file could not be read at all.  Those are properties of the *media*, not
evidence about the work, so they are named here in their own closed vocabulary
rather than added to the claim set.

Three rules hold the separation, and they are why this module exists beside
``audio_inspection`` rather than inside it:

* an observation is never a claim, a proposal, or a decision -- it names no
  target field, carries no authority, and nothing downstream reads it;
* every kind names the bound it violated, held once in ``AUDIO_HEALTH_BOUNDS``
  so the vocabulary can be enumerated and a projection cannot invent one;
* every observation cites what it was read from -- a local claim reference, a
  candidate identity, a composition kind, a declared track sequence, or a
  track ordinal -- so an owner can check the statement against the report.

``derive_audio_health`` is pure over a published report: it reads what the
report already retains and computes nothing new about the bytes.
``document_audio_health`` states the same from the report's document, for a
reader that cannot afford to build the whole report (#1343).  A provider's
running time survives into the report only for the lanes that keep an
edition-scope ``DURATION`` claim, so the truncation class is stated for those
lanes and silent for the rest rather than guessed at.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from mechanical_librarian.domain.audio_inspection import (
    ADMITTED_AUDIO_CODECS,
    MAX_AUDIO_TRACKS,
    AudioChapterComposition,
    AudioInspectionField,
    AudioObservation,
    AudioObservationKind,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    MINUTE_FLOOR_SECONDS,
    RUNTIME_BAND_TIGHT_SECONDS,
    RUNTIME_FAR_DIVISOR,
    RUNTIME_FAR_SECONDS,
    CorroborationOutcome,
    admitted_audiobook_identity,
    chapter_vector_agreement,
    complete_chapter_runtime_agreement,
    first_divergent_chapter,
    local_chapter_durations_seconds,
    local_claim_runtime_seconds,
    provider_claim_edition_asins,
    provider_claim_runtime_seconds,
    runtime_agreement,
    stated_runtime_admits,
    tight_runtime_distance,
)
from mechanical_librarian.domain.evidence_bounds import (
    MAX_SHORT_TEXT_LENGTH,
    EvidenceValueError,
    validate_text,
    without_spelling_marks,
)
from mechanical_librarian.domain.metadata_report import (
    COVER_ONLY_AUDIOBOOK_AUTHORITIES,
    AudioFacts,
    ClaimKind,
    FieldState,
    LocalClaim,
    MetadataReport,
    ProviderChapterStructure,
    ProviderClaim,
    ProviderEvidence,
    ProviderEvidenceKind,
    ProviderStatus,
    RecordingEvidence,
    TargetFacts,
    _audio_facts_from_data,
    _candidate_from_data,
    _local_claim_from_data,
    _provider_claim_from_data,
    _provider_evidence_from_data,
    _strings,
    echoed_target_values,
    field_evidence_providers,
    work_title_from_data,
)


class AudioHealthError(ValueError):
    """A media-health observation or its input is malformed."""


class AudioHealthKind(StrEnum):
    """Exactly what this build can state about an item's media, and no more.

    The vocabulary is closed so an owner can enumerate what they will ever be
    told, and so a projection cannot quietly widen it.  Nothing here names a
    target field: these are statements about files, not about the work.
    """

    RUNTIME_SHORT_OF_PROVIDER = "runtime_short_of_provider"
    RUNTIME_SHORT_OF_EVERY_EDITION = "runtime_short_of_every_edition"
    RUNTIME_LONGER_THAN_EVERY_EDITION = "runtime_longer_than_every_edition"
    CHAPTER_STRUCTURE_MISMATCH = "chapter_structure_mismatch"
    CHAPTERS_ABSENT = "chapters_absent"
    CHAPTER_TITLES_POSITIONAL = "chapter_titles_positional"
    TRACK_SEQUENCE_GAP = "track_sequence_gap"
    TRACK_SEQUENCE_DISORDER = "track_sequence_disorder"
    TRACK_DURATION_UNAVAILABLE = "track_duration_unavailable"
    CHAPTER_ATOMS_PARTIAL = "chapter_atoms_partial"
    TAG_DISAGREES_ACROSS_TRACKS = "tag_disagrees_across_tracks"
    ASIN_DISAGREES_ACROSS_TRACKS = "asin_disagrees_across_tracks"
    CONTAINER_UNEXPECTED = "container_unexpected"
    CODEC_UNEXPECTED = "codec_unexpected"
    DURATION_UNSTATED = "duration_unstated"
    STREAM_ENCRYPTED = "stream_encrypted"
    MEDIA_UNREADABLE = "media_unreadable"


def _shown_seconds(seconds: int) -> int:
    """The seconds a running time reads as: whole minutes from an hour up."""
    return round(seconds / 60) * 60 if seconds >= 3600 else seconds


def hours_minutes(seconds: int, *, exact: bool = False) -> str:
    """A running time in the owner's units: `8 h 34 min`, `1 min 30 s` (#1286).

    From an hour up it reads in whole minutes, unless ``exact``: a chapter cut
    is compared within seconds, so it keeps every second it was measured in.
    """
    shown = seconds if exact else _shown_seconds(seconds)
    hours, rest = divmod(shown, 3600)
    minutes, remainder = divmod(rest, 60)
    parts = (
        ((f"{hours} h",) if hours else ())
        + ((f"{minutes} min",) if minutes else ())
        + ((f"{remainder} s",) if remainder or not shown else ())
    )
    return " ".join(parts)


# Both every-edition kinds break one rule, from either side.
_EVERY_EDITION_BOUND: Final = (
    f"A complete recording runs within {hours_minutes(RUNTIME_FAR_SECONDS)} or "
    f"{100 // RUNTIME_FAR_DIVISOR}% of at least one edition’s stated running time."
)

# A recording this long is expected to carry more than one chapter (#1521).
CHAPTERS_EXPECTED_SECONDS: Final = 3600

# The one bound each kind violates, in the owner's words. Held in one table
# because a kind without a stated bound is an accusation without a rule, and a
# projection that composed its own wording would drift from the rule the
# derivation actually applied.
AUDIO_HEALTH_BOUNDS: Final[dict[AudioHealthKind, str]] = {
    AudioHealthKind.RUNTIME_SHORT_OF_PROVIDER: (
        "A complete recording runs within "
        f"{hours_minutes(RUNTIME_BAND_TIGHT_SECONDS)} of the edition’s stated "
        "running time."
    ),
    AudioHealthKind.RUNTIME_SHORT_OF_EVERY_EDITION: _EVERY_EDITION_BOUND,
    AudioHealthKind.RUNTIME_LONGER_THAN_EVERY_EDITION: _EVERY_EDITION_BOUND,
    AudioHealthKind.CHAPTER_STRUCTURE_MISMATCH: (
        "The recording’s chapter lengths, embedded or one per file, match the "
        "edition’s, allowing one skipped chapter at each end."
    ),
    AudioHealthKind.CHAPTERS_ABSENT: (
        "A recording an hour or longer carries more than one chapter."
    ),
    AudioHealthKind.CHAPTER_TITLES_POSITIONAL: (
        "At least one chapter title says more than its position."
    ),
    AudioHealthKind.TRACK_SEQUENCE_GAP: ("The track numbers run without a gap."),
    AudioHealthKind.TRACK_SEQUENCE_DISORDER: ("The track numbers rise in file order."),
    AudioHealthKind.TRACK_DURATION_UNAVAILABLE: (
        "Every track states its own running time."
    ),
    AudioHealthKind.CHAPTER_ATOMS_PARTIAL: (
        "Either every track carries embedded chapters or none does."
    ),
    AudioHealthKind.TAG_DISAGREES_ACROSS_TRACKS: (
        "All files of a book give the same value for each tag."
    ),
    AudioHealthKind.ASIN_DISAGREES_ACROSS_TRACKS: (
        "All files of a book give the same ASIN."
    ),
    AudioHealthKind.CONTAINER_UNEXPECTED: (
        "Each file’s container matches its file extension."
    ),
    AudioHealthKind.CODEC_UNEXPECTED: (
        "Each file’s audio stream is "
        + " or ".join(sorted(ADMITTED_AUDIO_CODECS))
        + "."
    ),
    AudioHealthKind.DURATION_UNSTATED: (
        "Each file’s container states the running time of what it holds."
    ),
    AudioHealthKind.STREAM_ENCRYPTED: ("No file is protected by DRM."),
    AudioHealthKind.MEDIA_UNREADABLE: (
        "Every file opens and reads within Mechanical Librarian’s limits."
    ),
}

# What a chapter title may hold and still say no more than its position
# (#1521): these words, a number in digits, words or Roman numerals, and words
# of the work's own title. English only.
_POSITION_WORDS: Final = frozenset(
    "chapter chapters chap chaps ch track tracks trk tr part parts pt pts "
    "disc discs disk disks cd cds side sides section sections sec sect "
    "book books bk bks volume volumes vol vols file files "
    "number numbers num no nos nr".split()
)
_JOINING_WORDS: Final = frozenset({"of", "and"})
_NUMBER_WORDS: Final = frozenset(
    "zero one two three four five six seven eight nine ten eleven twelve "
    "thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty "
    "thirty forty fifty sixty seventy eighty ninety hundred".split()
)
# Up to CCCXCIX, past any chapter count in Roman numerals, so that "mix" and
# "mild" stay words.
_ROMAN_NUMBER: Final = re.compile(r"(?=.)c{0,3}(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})")
_APOSTROPHES: Final = re.compile("['‘’`ʼ]")
_TITLE_TOKENS: Final = re.compile(r"[^\W\d_]+|\d+|[^\w\s]")

# The kinds a work's Media health holds back until their owner-run
# qualification passes on a real library: #1343's part-number kinds, which no
# retained library could replay, and its two that compare a running time with
# every edition; and #1521's two about chapters. `derive_audio_health` still states them, so the file-health listing
# reads them; only the work's own projection leaves them out.
AWAITING_OWNER_QUALIFICATION: Final[frozenset[AudioHealthKind]] = frozenset(
    {
        AudioHealthKind.RUNTIME_SHORT_OF_EVERY_EDITION,
        AudioHealthKind.RUNTIME_LONGER_THAN_EVERY_EDITION,
        AudioHealthKind.TRACK_SEQUENCE_GAP,
        AudioHealthKind.TRACK_SEQUENCE_DISORDER,
        AudioHealthKind.CHAPTERS_ABSENT,
        AudioHealthKind.CHAPTER_TITLES_POSITIONAL,
    }
)
# One citation per track is the widest an item-wide set observation gets, plus
# the handful of item-level references a truncation or chapter statement adds.
MAX_HEALTH_CITATIONS: Final = MAX_AUDIO_TRACKS + 8
# Every kind of every observation an item can carry, at one observation per
# kind per track for the set-level ones. The same shape the report's own
# observation bound uses.
MAX_HEALTH_OBSERVATIONS: Final = len(AudioHealthKind) * MAX_AUDIO_TRACKS

_SET_OBSERVATION_KINDS: Final[dict[AudioObservationKind, AudioHealthKind]] = {
    AudioObservationKind.TRACK_SEQUENCE_GAP: AudioHealthKind.TRACK_SEQUENCE_GAP,
    AudioObservationKind.TRACK_SEQUENCE_DISORDER: (
        AudioHealthKind.TRACK_SEQUENCE_DISORDER
    ),
    AudioObservationKind.TRACK_DURATION_UNAVAILABLE: (
        AudioHealthKind.TRACK_DURATION_UNAVAILABLE
    ),
    AudioObservationKind.CHAPTER_ATOMS_PARTIAL: AudioHealthKind.CHAPTER_ATOMS_PARTIAL,
    AudioObservationKind.TAG_DISAGREES_ACROSS_TRACKS: (
        AudioHealthKind.TAG_DISAGREES_ACROSS_TRACKS
    ),
    AudioObservationKind.ASIN_DISAGREES_ACROSS_TRACKS: (
        AudioHealthKind.ASIN_DISAGREES_ACROSS_TRACKS
    ),
    AudioObservationKind.CONTAINER_UNEXPECTED: AudioHealthKind.CONTAINER_UNEXPECTED,
    AudioObservationKind.CODEC_UNEXPECTED: AudioHealthKind.CODEC_UNEXPECTED,
    AudioObservationKind.DURATION_UNSTATED: AudioHealthKind.DURATION_UNSTATED,
    AudioObservationKind.STREAM_ENCRYPTED: AudioHealthKind.STREAM_ENCRYPTED,
}


@dataclass(frozen=True)
class AudioHealthObservation:
    """One typed statement about an item's media, with its citation and bound.

    ``tracks`` names the files the statement is about, empty when it is about
    the item as a whole.  ``cited`` names what it was read from and is never
    empty: an observation an owner cannot check against the report is an
    assertion, and this vocabulary states none.  ``observed`` and ``expected``
    carry the two values that make the bound concrete where there are two.
    """

    kind: AudioHealthKind
    cited: tuple[str, ...]
    tracks: tuple[int, ...] = ()
    observed: str | None = None
    expected: str | None = None

    def __post_init__(self) -> None:
        if (
            type(self.kind) is not AudioHealthKind
            or type(self.tracks) is not tuple
            or len(self.tracks) > MAX_AUDIO_TRACKS
            or any(
                type(value) is not int or not 1 <= value <= MAX_AUDIO_TRACKS
                for value in self.tracks
            )
            or list(self.tracks) != sorted(set(self.tracks))
        ):
            raise AudioHealthError("audio health observation is malformed")
        if (
            type(self.cited) is not tuple
            or not self.cited
            or len(self.cited) > MAX_HEALTH_CITATIONS
        ):
            raise AudioHealthError("audio health citation is malformed")
        try:
            for value in self.cited:
                validate_text(value, "audio health citation", MAX_SHORT_TEXT_LENGTH)
            for stated in (self.observed, self.expected):
                if stated is not None:
                    validate_text(stated, "audio health value", MAX_SHORT_TEXT_LENGTH)
        except EvidenceValueError as error:
            raise AudioHealthError("audio health observation is malformed") from error

    @property
    def bound(self) -> str:
        """The rule this observation says the media broke."""
        return AUDIO_HEALTH_BOUNDS[self.kind]

    def to_data(self) -> dict[str, object]:
        return {
            "bound": self.bound,
            "cited": list(self.cited),
            "expected": self.expected,
            "kind": self.kind.value,
            "observed": self.observed,
            "tracks": list(self.tracks),
        }


def media_unreadable_observation(track: int | None) -> AudioHealthObservation:
    """State that a file could not be read, naming it when one is known.

    A terminal item has no report at all, so this is the one class built from
    the terminal record rather than derived from retained evidence.  A
    single-file item records no ordinal and cites the item instead.
    """
    if track is not None and (
        type(track) is not int or not 1 <= track <= MAX_AUDIO_TRACKS
    ):
        raise AudioHealthError("audio health track ordinal is malformed")
    return AudioHealthObservation(
        AudioHealthKind.MEDIA_UNREADABLE,
        ("this item's audio files",) if track is None else (f"track {track}",),
        () if track is None else (track,),
    )


# The provider claims an edition is read from: what the document reader parses.
_EDITION_CLAIM_KINDS: Final = frozenset(
    {ClaimKind.ASIN.value, ClaimKind.DURATION.value}
)


@dataclass(frozen=True)
class _Edition:
    """What one retained candidate states about the recording's length."""

    identity: str
    runtime_seconds: int | None
    asins: frozenset[str]
    chapters: tuple[ProviderChapterStructure, ...]

    @classmethod
    def read(
        cls,
        identity: str,
        claims: tuple[ProviderClaim, ...],
        evidence: tuple[ProviderEvidence, ...],
    ) -> _Edition:
        return cls(
            identity,
            provider_claim_runtime_seconds(claims),
            provider_claim_edition_asins(claims),
            tuple(
                value.chapters
                for value in evidence
                if value.kind is ProviderEvidenceKind.CHAPTER_STRUCTURE
                and value.chapters is not None
            ),
        )


@dataclass(frozen=True)
class _HealthEvidence:
    """Everything the derivation reads of a report, and nothing else of it."""

    audio: AudioFacts
    local_claims: tuple[LocalClaim, ...]
    editions: tuple[_Edition, ...]
    # The audio editions Hardcover's admitted book lists, kept as witnesses
    # (ADR-0090): read only by the comparison with every edition.
    audio_editions: tuple[_Edition, ...]
    # The work's title, and whether its recording was admitted. Called only
    # when a statement turns on the answer, because a document has to be read
    # further to give it.
    work_title: Callable[[], str]
    admitted: Callable[[], bool]


def derive_audio_health(report: MetadataReport) -> tuple[AudioHealthObservation, ...]:
    """Read one published report into the media-health statements it supports.

    Pure and read-only: nothing here opens a file, dispatches a provider, or
    touches the evaluator, proposal, or decision paths.  A report with no audio
    section states nothing, and so does one whose retained evidence leaves a
    class uncomparable -- a silence is an absence of proof, never a pass.
    """
    if type(report) is not MetadataReport:
        raise AudioHealthError("audio health input is invalid")
    if report.audio is None:
        return ()
    return _observations(
        _HealthEvidence(
            report.audio,
            report.local_claims,
            tuple(
                _Edition.read(value.identity, value.claims, value.evidence)
                for observation in field_evidence_providers(report)
                for value in observation.candidates
            ),
            tuple(
                _Edition.read(value.identity, value.claims, value.evidence)
                for observation in field_evidence_providers(report)
                for value in observation.audio_editions
            ),
            lambda: report.target.work_title,
            lambda: admitted_audiobook_identity(report),
        )
    )


def document_audio_health(document: str) -> tuple[AudioHealthObservation, ...]:
    """What ``derive_audio_health`` states, from a report's own document.

    Builds only what the derivation reads, so it costs a small part of
    building the report. The document was validated whole when it was
    published; a part that no longer reads raises rather than states nothing.
    """
    try:
        root = json.loads(document)
        facts = _audio_facts_from_data(root["audio"])
        if facts is None:
            return ()
        observations = [
            observation
            for observation in root["providers"]
            if observation["authority"] not in COVER_ONLY_AUDIOBOOK_AUTHORITIES
        ]
        durations = tuple(
            _local_claim_from_data(claim)
            for claim in root["local"]["claims"]
            if claim["kind"] == ClaimKind.DURATION.value
        )
        editions = _editions_from_data(observations, "candidates")
        return _observations(
            _HealthEvidence(
                facts,
                durations,
                editions,
                _editions_from_data(observations, "audio_editions"),
                lambda: work_title_from_data(root["target"]),
                lambda: _document_admitted(
                    root, observations, facts, durations, editions
                ),
            )
        )
    except (KeyError, TypeError, ValueError) as error:
        raise AudioHealthError("audio health input is invalid") from error


def _document_admitted(
    root: dict[str, Any],
    observations: list[dict[str, Any]],
    audio: AudioFacts,
    durations: tuple[LocalClaim, ...],
    editions: tuple[_Edition, ...],
) -> bool:
    """`admitted_audiobook_identity`, building only what the answer needs.

    A running time admits most recordings, so each product whose own agrees
    with the files is built and asked first. Past that only complete chapters
    that agree, or the owner's link, can admit; the editions already read say
    whether either could, and only then is the whole evidence built (#1521).
    """
    local = local_claim_runtime_seconds(durations)
    candidates = (
        (observation["status"], candidate)
        for observation in observations
        for candidate in observation["candidates"]
    )
    agreeing = [
        candidate
        for (status, candidate), edition in zip(candidates, editions, strict=True)
        if status == ProviderStatus.CANDIDATES.value
        and runtime_agreement(
            local, edition.runtime_seconds, provider_minutes=True
        ).outcome
        is CorroborationOutcome.CORROBORATED
    ]
    if agreeing and _runtime_admits(root, audio, agreeing):
        return True
    if root["owner_link"] is None and not any(
        complete_chapter_runtime_agreement(audio, durations, chapters)
        for edition in editions
        for chapters in edition.chapters
    ):
        return False
    return admitted_audiobook_identity(RecordingEvidence.from_document(root, audio))


def _runtime_admits(
    root: dict[str, Any], audio: AudioFacts, products: list[dict[str, Any]]
) -> bool:
    claims = tuple(_local_claim_from_data(claim) for claim in root["local"]["claims"])
    target = TargetFacts.from_data(root["target"])
    languages = tuple(_strings(root["library_languages"]))
    echoed = echoed_target_values(audio, target.fields, AudioInspectionField.LANGUAGE)
    return any(
        stated_runtime_admits(
            _candidate_from_data(product), claims, target.work_title, languages, echoed
        )
        for product in products
    )


def _editions_from_data(
    observations: list[dict[str, Any]], member: str
) -> tuple[_Edition, ...]:
    return tuple(
        _Edition.read(
            candidate["identity"],
            tuple(
                _provider_claim_from_data(claim)
                for claim in candidate["claims"]
                if claim["kind"] in _EDITION_CLAIM_KINDS
            ),
            tuple(
                _provider_evidence_from_data(value)
                for value in candidate["evidence"]
                if value["kind"] == ProviderEvidenceKind.CHAPTER_STRUCTURE.value
            ),
        )
        for observation in observations
        for candidate in observation[member]
    )


def _observations(evidence: _HealthEvidence) -> tuple[AudioHealthObservation, ...]:
    observations = [
        *_runtime_observations(evidence),
        *_every_edition_observations(evidence),
        *_chapter_observations(evidence),
        *_chapter_list_observations(evidence),
        *_set_observations(evidence.audio),
    ]
    return tuple(
        sorted(
            observations[:MAX_HEALTH_OBSERVATIONS],
            key=lambda value: (value.kind.value, value.cited, value.tracks),
        )
    )


def _runtime_observations(evidence: _HealthEvidence) -> list[AudioHealthObservation]:
    """State every edition whose running time this recording is short of, once.

    Two lanes reach the same statement and the precedence between them is
    settled here, in one place, so an owner is never told the same thing twice.

    *Derived* is preferred. A retained ``DURATION`` claim can be compared now,
    including informational runtime alongside demoted work-level metadata. The
    comparison carries both running times without granting recording identity
    or metadata authority.

    *Persisted* fills the rest. Where the report has no comparable provider
    runtime, preparation's recorded comparison still names the candidate. It
    states that the runtime was not retained rather than inventing a number.

    Retained evidence wins outright. Any comparable running time the report
    still holds for an edition decides that edition, in band or short, and the
    persisted record for it states nothing -- one provider's demoted answer
    cannot accuse an edition that a second provider's surviving answer puts
    within the band. The record is read only where the report has no running
    time of its own to compare, which is the case it was written for.

    One statement per edition, whichever route reached it. Several sources can
    answer about one edition, each under an identity of its own, so an edition
    is the candidates that share an ASIN: an owner told twice that this
    recording is short of one edition learns nothing the second time and has
    no way to tell the repetition from two real findings. Every source has to
    find it short, and the running time nearest the recording is the one shown.
    """
    local = local_claim_runtime_seconds(evidence.local_claims)
    references = _runtime_references(evidence)
    editions = _joined_editions(evidence.editions)
    stated: list[AudioHealthObservation] = []
    # The candidates of every edition already settled: compared by this report
    # itself, whatever the answer, or stated from the record.
    settled: set[str] = set()
    if local is not None and references:
        for edition in editions:
            times = _stated_times(edition)
            if not times:
                continue
            settled.update(value.identity for value in edition)
            provider = min(times)
            if provider - local <= RUNTIME_BAND_TIGHT_SECONDS:
                continue
            stated.append(
                AudioHealthObservation(
                    AudioHealthKind.RUNTIME_SHORT_OF_PROVIDER,
                    (*references, *_timed_identities(edition)),
                    # The difference is the one between the two times as
                    # shown, so the three figures agree on the page.
                    observed=(
                        f"{hours_minutes(local)} of local audio, "
                        + hours_minutes(
                            _shown_seconds(provider) - _shown_seconds(local)
                        )
                        + " shorter than this edition"
                    ),
                    expected=(f"{hours_minutes(provider)} stated by this edition"),
                )
            )
    for observation in evidence.audio.observations:
        if (
            observation.kind is not AudioObservationKind.RUNTIME_SHORT_OF_PROVIDER
            or observation.candidate is None
            or observation.candidate in settled
        ):
            continue
        settled.add(observation.candidate)
        settled.update(
            value.identity
            for edition in editions
            if any(value.identity == observation.candidate for value in edition)
            for value in edition
        )
        stated.append(
            AudioHealthObservation(
                AudioHealthKind.RUNTIME_SHORT_OF_PROVIDER,
                (*references, observation.candidate),
                observed=(
                    None if local is None else f"{hours_minutes(local)} of local audio"
                ),
                expected=(
                    "a longer running time stated by this edition, which "
                    "publication did not retain"
                ),
            )
        )
    return stated


def _every_edition_observations(
    evidence: _HealthEvidence,
) -> list[AudioHealthObservation]:
    """State a recording far shorter, or far longer, than every edition (#1343).

    Every running time a candidate states has to lie past the bound on one
    side, so two sources that disagree about an edition state nothing as soon
    as either is near the recording. A candidate stating no single running
    time is not compared, and neither is a persisted comparison, which kept no
    number.

    An audio edition Hardcover lists is compared too: it is kept only when it
    runs as long as the recording, so one is enough to say nothing.

    The statement counts editions, not candidates: each source names a product
    under an identity of its own, so candidates sharing an ASIN are one.
    """
    local = local_claim_runtime_seconds(evidence.local_claims)
    compared = (*evidence.editions, *evidence.audio_editions)
    times = _stated_times(compared)
    if local is None or not times:
        return []
    shorter = local < min(times)
    if not (shorter or local > max(times)) or not all(
        _far_from(local, seconds) for seconds in times
    ):
        return []
    kind, nearest, comparative, superlative = (
        (
            AudioHealthKind.RUNTIME_SHORT_OF_EVERY_EDITION,
            min(times),
            "shorter",
            "shortest",
        )
        if shorter
        else (
            AudioHealthKind.RUNTIME_LONGER_THAN_EVERY_EDITION,
            max(times),
            "longer",
            "longest",
        )
    )
    editions = sum(
        bool(_stated_times(edition)) for edition in _joined_editions(compared)
    )
    apart = hours_minutes(abs(_shown_seconds(nearest) - _shown_seconds(local)))
    return [
        AudioHealthObservation(
            kind,
            (
                *_runtime_references(evidence),
                *_timed_identities(compared),
            ),
            observed=(
                f"{hours_minutes(local)} of local audio, {apart} {comparative} than "
                + ("the edition" if editions == 1 else f"the {superlative} edition")
            ),
            expected=(
                f"{hours_minutes(nearest)} stated by "
                + (
                    "the only edition compared"
                    if editions == 1
                    else f"the {superlative} of the {editions} editions compared"
                )
            ),
        )
    ]


def _far_from(local: int, stated: int) -> bool:
    """Whether a recording runs both ten minutes and a tenth from an edition.

    A whole minute is read as the interval it states (#1307), and the tenth is
    taken of its end nearest the recording.
    """
    distance = tight_runtime_distance(local, stated, provider_minutes=True)
    nearest = stated + (
        MINUTE_FLOOR_SECONDS if local > stated and stated % 60 == 0 else 0
    )
    return distance >= RUNTIME_FAR_SECONDS and distance * RUNTIME_FAR_DIVISOR >= nearest


def _joined_editions(
    candidates: tuple[_Edition, ...],
) -> tuple[tuple[_Edition, ...], ...]:
    """The candidates, those that share an ASIN or an identity as one edition."""
    joined: list[tuple[set[str], tuple[_Edition, ...]]] = []
    for value in candidates:
        names = {value.identity, *value.asins}
        members: tuple[_Edition, ...] = (value,)
        apart = []
        for group in joined:
            if group[0].isdisjoint(names):
                apart.append(group)
            else:
                names |= group[0]
                members = (*group[1], *members)
        joined = [*apart, (names, members)]
    return tuple(members for _, members in joined)


def _stated_times(editions: tuple[_Edition, ...]) -> tuple[int, ...]:
    return tuple(
        value.runtime_seconds for value in editions if value.runtime_seconds is not None
    )


def _timed_identities(editions: tuple[_Edition, ...]) -> tuple[str, ...]:
    return tuple(
        sorted(
            {value.identity for value in editions if value.runtime_seconds is not None}
        )
    )


def _runtime_references(evidence: _HealthEvidence) -> tuple[str, ...]:
    return tuple(
        sorted(
            claim.reference
            for claim in evidence.local_claims
            if _stated_local_runtime(claim)
        )
    )


def _chapter_observations(evidence: _HealthEvidence) -> list[AudioHealthObservation]:
    """State every retained edition whose chapter cuts this recording does not have.

    Wherever a matched edition's chapter structure was retained, it is
    compared, whether the running time or the chapters admitted the recording.
    A vector either side truncated is not comparable and states nothing.

    The two counts are always stated; the diverging cut is stated only when
    there is one to name. `first_divergent_chapter` answers `None` both when
    the cuts it could compare all agree and when the two vectors differ in
    length by more than its skip grid can absorb -- forty chapters against
    twelve align nowhere -- and in neither case is there a cut an owner could
    open the file on. The counts alone are what that item is told, which is
    exactly what the contradiction was made of.
    """
    audio = evidence.audio
    local = local_chapter_durations_seconds(audio)
    if not local:
        return []
    stated: list[AudioHealthObservation] = []
    for candidate in evidence.editions:
        for chapters in candidate.chapters:
            signal = chapter_vector_agreement(
                local,
                chapters,
                local_truncated=audio.chapters_truncated,
            )
            if signal.outcome is not CorroborationOutcome.CONTRADICTED:
                continue
            observed = (
                f"{len(local)} files, one chapter each"
                if audio.composition is AudioChapterComposition.PER_TRACK
                else f"{len(local)} embedded chapter{'' if len(local) == 1 else 's'}"
            )
            expected = _stated_chapters(len(chapters.durations_seconds))
            cut = first_divergent_chapter(local, chapters.durations_seconds)
            if cut is not None:
                ordinal, ran, stated_ordinal, stated_seconds = cut
                # Chapters are compared within seconds, so both cuts keep
                # theirs: rounded to minutes, two different cuts could read
                # the same and contradict the mismatch they prove (#1286).
                observed += f"; chapter {ordinal} runs {hours_minutes(ran, exact=True)}"
                expected += (
                    f"; chapter {stated_ordinal} runs "
                    f"{hours_minutes(stated_seconds, exact=True)}"
                )
                # The two ordinals differ when the alignment skipped an end
                # chapter on one side, which a publisher's branded intro
                # routinely causes. The side that was skipped says so, because
                # two bare chapter numbers that disagree read as a muddle
                # rather than as the comparison that was actually made.
                if ordinal > stated_ordinal:
                    observed += ", aligned past this recording’s first chapter"
                elif stated_ordinal > ordinal:
                    expected += ", aligned past the edition’s first chapter"
            stated.append(
                AudioHealthObservation(
                    AudioHealthKind.CHAPTER_STRUCTURE_MISMATCH,
                    (audio.composition.value, candidate.identity),
                    observed=observed,
                    expected=expected,
                )
            )
    return stated


def _stated_chapters(count: int) -> str:
    return f"{count} chapter{'' if count == 1 else 's'} stated by the matched edition"


def _chapter_list_observations(
    evidence: _HealthEvidence,
) -> list[AudioHealthObservation]:
    """State an admitted recording's chapter list that leaves a listener lost.

    Either a long single file holds no chapter but the whole of itself, or
    every chapter's title says no more than its position (#1521). A list that
    was truncated, lost a row or was never composed is not a complete one and
    states nothing.
    """
    audio = evidence.audio
    if audio.chapters_truncated or audio.chapter_rows_omitted:
        return []
    stated = [
        value
        for value in (_chapters_absent(evidence), _titles_positional(evidence))
        if value is not None
    ]
    return stated if stated and evidence.admitted() else []


def _chapters_absent(evidence: _HealthEvidence) -> AudioHealthObservation | None:
    audio = evidence.audio
    local = local_claim_runtime_seconds(evidence.local_claims)
    if (
        audio.composition is not AudioChapterComposition.SINGLE_FILE
        or len(audio.chapters) > 1
        or local is None
        or local < CHAPTERS_EXPECTED_SECONDS
    ):
        return None
    # The edition's count is stated only where every structure retained in
    # full agrees on it, and only where it is more than the recording may have.
    counts = {
        edition.identity: chapters.chapter_count
        for edition in evidence.editions
        for chapters in edition.chapters
        if not chapters.durations_truncated
    }
    agreed = len(set(counts.values())) == 1 and min(counts.values()) > 1
    return AudioHealthObservation(
        AudioHealthKind.CHAPTERS_ABSENT,
        (
            *_runtime_references(evidence),
            audio.composition.value,
            *(sorted(counts) if agreed else ()),
        ),
        observed=(
            f"{'1 chapter' if audio.chapters else 'No chapters'} "
            f"in {hours_minutes(local)} of local audio"
        ),
        expected=_stated_chapters(next(iter(counts.values()))) if agreed else None,
    )


def _titles_positional(evidence: _HealthEvidence) -> AudioHealthObservation | None:
    chapters = evidence.audio.chapters
    if len(chapters) < 2:
        return None
    form = _positional_form(
        tuple(chapter.title for chapter in chapters), evidence.work_title
    )
    if form is None:
        return None
    return AudioHealthObservation(
        AudioHealthKind.CHAPTER_TITLES_POSITIONAL,
        (evidence.audio.composition.value,),
        observed=f"{len(chapters)} chapters, {form}",
    )


def _positional_form(
    titles: tuple[str | None, ...], work_title: Callable[[], str]
) -> str | None:
    """How a list titles its chapters when none says more than its position.

    None when at least one title does. A chapter without a title says nothing;
    one title given to every chapter tells none of them apart.
    """
    read = [tuple(_title_words(title)) for title in titles if title is not None]
    present = [words for words in read if words]
    if not present:
        return "none with a title"
    one = len(set(present)) == 1
    if one and len(present) == len(titles):
        return "all with the same title"
    used = {word for words in present for word in words if not _numbers(word)}
    if not used:
        form = "titled only by number"
    elif used <= _POSITION_WORDS:
        form = "titled only by a word such as “Chapter” and a number"
    elif used <= _POSITION_WORDS | frozenset(_title_words(work_title())):
        form = "titled only by the book’s title and a number"
    else:
        return None
    return "only one title among them" if one else form


def _title_words(title: str) -> Iterator[str]:
    """A title's words and numbers, without case, punctuation or apostrophes.

    A symbol that is not punctuation, such as an emoji, counts as a word.
    """
    folded = unicodedata.normalize("NFKC", without_spelling_marks(title)).casefold()
    for token in _TITLE_TOKENS.findall(_APOSTROPHES.sub("", folded)):
        if token.isalnum() or unicodedata.category(token) in {"So", "Mn", "Mc", "Me"}:
            yield token


def _numbers(word: str) -> bool:
    """Whether a word is a number, or joins two of them as "of" does."""
    return (
        word.isdecimal()
        or word in _NUMBER_WORDS
        or word in _JOINING_WORDS
        or _ROMAN_NUMBER.fullmatch(word) is not None
    )


def _set_observations(audio: AudioFacts) -> list[AudioHealthObservation]:
    """Project what composing the track set noticed, with the sequences it read.

    The retained observation names ordinals; what an owner has to see beside
    them is the sequence each of those files *declared*, because a gap and a
    disorder are both statements about declared numbering rather than about
    file order.
    """
    sequences = {track.ordinal: track.sequence for track in audio.tracks}
    return [
        AudioHealthObservation(
            _SET_OBSERVATION_KINDS[observation.kind],
            _set_citations(observation, sequences),
            observation.tracks,
        )
        for observation in audio.observations
        if observation.kind in _SET_OBSERVATION_KINDS
    ]


def _set_citations(
    observation: AudioObservation, sequences: dict[int, int | None]
) -> tuple[str, ...]:
    field = () if observation.field is None else (observation.field.value,)
    cited = tuple(
        f"track {ordinal} declares sequence "
        + ("none" if sequences.get(ordinal) is None else str(sequences[ordinal]))
        for ordinal in observation.tracks
    )
    return (*field, *cited) or ("this item's audio files",)


def _stated_local_runtime(claim: LocalClaim) -> bool:
    return (
        claim.kind is ClaimKind.DURATION
        and claim.state is FieldState.VALID
        and claim.canonical is not None
    )


__all__ = [
    "AUDIO_HEALTH_BOUNDS",
    "AWAITING_OWNER_QUALIFICATION",
    "MAX_HEALTH_CITATIONS",
    "MAX_HEALTH_OBSERVATIONS",
    "AudioHealthError",
    "AudioHealthKind",
    "AudioHealthObservation",
    "derive_audio_health",
    "document_audio_health",
    "media_unreadable_observation",
]
