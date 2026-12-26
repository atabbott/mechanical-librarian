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
``document_audio_health`` states the same from three parts of the report's
document, for a reader that cannot afford the whole report (#1343).  A provider's
running time survives into the report only for the lanes that keep an
edition-scope ``DURATION`` claim, so the truncation class is stated for those
lanes and silent for the rest rather than guessed at.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from mechanical_librarian.domain.audio_inspection import (
    ADMITTED_AUDIO_CODECS,
    MAX_AUDIO_TRACKS,
    AudioObservation,
    AudioObservationKind,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    MINUTE_FLOOR_SECONDS,
    RUNTIME_BAND_TIGHT_SECONDS,
    RUNTIME_FAR_DIVISOR,
    RUNTIME_FAR_SECONDS,
    CorroborationOutcome,
    chapter_vector_agreement,
    first_divergent_chapter,
    local_chapter_durations_seconds,
    local_claim_runtime_seconds,
    provider_claim_edition_asins,
    provider_claim_runtime_seconds,
    tight_runtime_distance,
)
from mechanical_librarian.domain.evidence_bounds import (
    MAX_SHORT_TEXT_LENGTH,
    EvidenceValueError,
    validate_text,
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
    _audio_facts_from_data,
    _local_claim_from_data,
    _provider_claim_from_data,
    _provider_evidence_from_data,
    field_evidence_providers,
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
        "The embedded chapter lengths match the edition’s, allowing one "
        "skipped chapter at each end."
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
# The kinds a work's Media health holds back until the owner-run qualification
# of #1343 passes on a real library: the part-number kinds, which no retained
# library could replay, and the two that compare a running time with every
# edition. `derive_audio_health` still states them, so the file-health listing
# reads them; only the work's own projection leaves them out.
AWAITING_OWNER_QUALIFICATION: Final[frozenset[AudioHealthKind]] = frozenset(
    {
        AudioHealthKind.RUNTIME_SHORT_OF_EVERY_EDITION,
        AudioHealthKind.RUNTIME_LONGER_THAN_EVERY_EDITION,
        AudioHealthKind.TRACK_SEQUENCE_GAP,
        AudioHealthKind.TRACK_SEQUENCE_DISORDER,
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
        )
    )


def document_audio_health(
    audio: str | None, local_claims: str, providers: str
) -> tuple[AudioHealthObservation, ...]:
    """What ``derive_audio_health`` states, from a report document's own JSON.

    Takes the document's ``$.audio``, ``$.local.claims`` and ``$.providers``,
    and builds only what the derivation reads, so it costs a small part of
    parsing the report. The document was validated whole when it was
    published; a part that no longer reads raises rather than states nothing.
    """
    if audio is None:
        return ()
    try:
        facts = _audio_facts_from_data(json.loads(audio))
        if facts is None:
            return ()
        observations = [
            observation
            for observation in json.loads(providers)
            if observation["authority"] not in COVER_ONLY_AUDIOBOOK_AUTHORITIES
        ]
        evidence = _HealthEvidence(
            facts,
            tuple(
                _local_claim_from_data(claim)
                for claim in json.loads(local_claims)
                if claim["kind"] == ClaimKind.DURATION.value
            ),
            _editions_from_data(observations, "candidates"),
            _editions_from_data(observations, "audio_editions"),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise AudioHealthError("audio health input is invalid") from error
    return _observations(evidence)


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

    The chapter structure a provider states survives publication only on a
    corroborated candidate, so this class fires exactly on the items whose
    identity was settled by structure. A vector either side truncated is not
    comparable and states nothing.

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
            observed = f"{len(local)} embedded chapters"
            expected = (
                f"{len(chapters.durations_seconds)} chapters "
                "stated by the matched edition"
            )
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
