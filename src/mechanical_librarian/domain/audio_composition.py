"""Compose one audiobook item's inspected tracks into a single evidence set.

Every function here is pure: it is handed the closed ``AudioInspection`` each
isolated child returned, plus the target facts the parent already proved about
each file, and returns closed domain values.  Nothing here opens a file, spawns
a process, or reads a clock -- the budget that governs those lives with the
parent that owns them.

The composition rules exist because an item is the unit an owner has, and a
track is not.  A recording split across 352 files states one running time, one
chapter structure, and one set of tags; publishing 352 durations would give the
runtime gate nothing it could elect, and publishing the first track's alone
would state a running time no recording has.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import pairwise

from mechanical_librarian.domain.audio_inspection import (
    ADMITTED_AUDIO_CODECS,
    ADMITTED_AUDIO_CONTAINERS,
    MAX_CHAPTER_TITLE_CHARACTERS,
    MAX_CHAPTERS,
    MAX_DURATION_MILLISECONDS,
    PROTECTED_SAMPLE_ENTRY_TAGS,
    AudioChapter,
    AudioChapterComposition,
    AudioEmbeddedCover,
    AudioEvidenceSurface,
    AudioInspection,
    AudioInspectionFact,
    AudioInspectionField,
    AudioObservation,
    AudioObservationKind,
    AudioTrackDigest,
    normalize_duration_seconds,
)
from mechanical_librarian.domain.evidence_bounds import (
    REPLACEMENT_CHARACTER,
    EvidenceValueError,
    validate_projection_text,
)

# The surface a folder carries rather than a file.  It is interpreted once for
# the whole item -- the parent hands it to the first track's child only -- so it
# belongs to no track and carries no track provenance.  A folder-level
# sidecar's facts are the same kind of evidence, and reach composition as an
# `InspectedTrack`'s `folder_facts`; a sidecar named for a track is that
# track's own and carries its provenance (#1481).
_FOLDER_SURFACES = frozenset({AudioEvidenceSurface.PATH_FOLDER})


@dataclass(frozen=True, slots=True)
class InspectedTrack:
    """One track the parent opened, digested, probed, and interpreted."""

    ordinal: int
    identity: str
    digest: str
    format: str
    name: str
    inspection: AudioInspection
    sequence: int | None = None
    # Facts of the name's projection, carried rather than inferred from the
    # string: a filesystem may state ``track-1`` or a literal U+FFFD itself.
    name_synthesized: bool = False
    name_repaired: bool = False
    # Associated folder-level sidecar facts, carried by the first track only.
    folder_facts: tuple[AudioInspectionFact, ...] = ()
    # The disc the declared `sequence` counts within, where one was read.
    disc: int | None = None


@dataclass(frozen=True, slots=True)
class ComposedAudio:
    """One item's composed evidence, before its facts become claims.

    ``provenance`` is aligned with ``facts``: entry *i* names the track
    ordinals that carried fact *i*, and is empty for a folder-level fact.  The
    caller turns the facts into claims and writes their references back onto
    ``tracks``, which is the only step that needs a claim identity to exist.
    """

    facts: tuple[AudioInspectionFact, ...]
    provenance: tuple[tuple[int, ...], ...]
    chapters: tuple[AudioChapter, ...]
    chapters_truncated: bool
    embedded_cover: AudioEmbeddedCover
    composition: AudioChapterComposition
    observations: tuple[AudioObservation, ...]
    tracks: tuple[AudioTrackDigest, ...]
    chapter_rows_omitted: bool

    def __post_init__(self) -> None:
        if type(self.chapter_rows_omitted) is not bool:
            raise ValueError("audio chapter omission is invalid")


def compose_audio_inspections(tracks: tuple[InspectedTrack, ...]) -> ComposedAudio:
    """Reduce one item's ordered per-track inspections to one evidence set."""
    if not tracks:
        raise ValueError("audio composition needs at least one track")
    durations = tuple(_track_duration(value.inspection) for value in tracks)
    facts, provenance = _compose_facts(tracks, durations)
    chapters, truncated, composition, atoms_partial = _compose_chapters(
        tracks, durations
    )
    manifest = tuple(
        AudioTrackDigest(
            track.ordinal,
            track.identity,
            track.digest,
            track.format,
            track.name,
            track.sequence,
            duration,
            disc=track.disc,
        )
        for track, duration in zip(tracks, durations, strict=True)
    )
    return ComposedAudio(
        facts,
        provenance,
        chapters,
        truncated,
        _compose_cover(tracks),
        composition,
        _observations(tracks, durations, facts, provenance, atoms_partial),
        manifest,
        composition is not AudioChapterComposition.PER_TRACK
        and any(track.inspection.chapter_rows_omitted for track in tracks),
    )


def claim_reference_index(
    composed: ComposedAudio, references: tuple[str, ...]
) -> dict[tuple[str, str, str, str | None, str, str | None], str]:
    """Map each composed fact's value key to the claim created from it.

    A sidecar's kept facts are matched back to their claims through this, so
    a manifest entry can name the claims its document contributed (#1481).
    """
    if len(references) != len(composed.facts):
        raise ValueError("audio claim references do not match the composed facts")
    return {
        fact_value_key(fact): reference
        for fact, reference in zip(composed.facts, references, strict=True)
    }


def attach_claim_references(
    composed: ComposedAudio, references: tuple[str, ...]
) -> tuple[AudioTrackDigest, ...]:
    """Record which composed claims each track carried.

    ``references`` is aligned with ``composed.facts``, which is the order the
    caller created claims in.  A claim listed under several ordinals is one
    claim: identical evidence read from every track is one observation about
    the work, not one per file.
    """
    if len(references) != len(composed.facts):
        raise ValueError("audio claim references do not match the composed facts")
    carried: dict[int, list[str]] = {track.ordinal: [] for track in composed.tracks}
    for reference, ordinals in zip(references, composed.provenance, strict=True):
        for ordinal in ordinals:
            values = carried[ordinal]
            if reference not in values:
                values.append(reference)
    return tuple(
        AudioTrackDigest(
            track.ordinal,
            track.identity,
            track.digest,
            track.format,
            track.name,
            track.sequence,
            track.duration_milliseconds,
            tuple(carried[track.ordinal]),
            track.disc,
        )
        for track in composed.tracks
    )


def _track_duration(inspection: AudioInspection) -> int | None:
    """Read one track's own running time from the container-format fact."""
    for fact in inspection.facts:
        if (
            fact.field is AudioInspectionField.DURATION
            and fact.surface is AudioEvidenceSurface.CONTAINER_FORMAT
            and fact.canonical_value is not None
        ):
            whole, _, fraction = fact.canonical_value.partition(".")
            return int(whole) * 1000 + int(fraction)
    return None


def fact_value_key(
    fact: AudioInspectionFact,
) -> tuple[str, str, str, str | None, str, str | None]:
    """The key composition collapses identical evidence under."""
    return (
        fact.field.value,
        fact.surface.value,
        fact.observed_value,
        fact.canonical_value,
        fact.state,
        fact.role,
    )


def _compose_facts(
    tracks: tuple[InspectedTrack, ...], durations: tuple[int | None, ...]
) -> tuple[tuple[AudioInspectionFact, ...], tuple[tuple[int, ...], ...]]:
    """Collapse identical evidence and retain disagreeing evidence as its own.

    Two tracks stating the same narrator have made one observation about the
    work; two tracks stating different ASINs have made two, and electing
    between them here would decide with local evidence what only the provider
    path can decide.  So the first collapses and the second is retained whole,
    each claim carrying the ordinals that stated it.
    """
    order: list[AudioInspectionFact] = []
    positions: dict[tuple[str, str, str, str | None, str, str | None], int] = {}
    carried: list[list[int]] = []
    for track in tracks:
        for fact, folder in (
            *(
                (value, value.surface in _FOLDER_SURFACES)
                for value in track.inspection.facts
            ),
            *((value, True) for value in track.folder_facts),
        ):
            if fact.field is AudioInspectionField.DURATION:
                # Per-track running times are recorded on the manifest, never
                # as claims: one item states one duration.
                continue
            key = fact_value_key(fact)
            position = positions.get(key)
            if position is None:
                positions[key] = len(order)
                order.append(fact)
                carried.append([] if folder else [track.ordinal])
                continue
            ordinals = carried[position]
            if not folder and track.ordinal not in ordinals:
                ordinals.append(track.ordinal)
    composed = _composed_duration(tracks, durations)
    facts = tuple(order) if composed is None else (composed, *order)
    provenance = tuple(tuple(value) for value in carried)
    return facts, (provenance if composed is None else ((), *provenance))


def _composed_duration(
    tracks: tuple[InspectedTrack, ...], durations: tuple[int | None, ...]
) -> AudioInspectionFact | None:
    """State the item's one running time, or state none at all.

    A set missing any track's duration has no item running time to state: the
    sum of what is present is a shorter recording than the one on the mount,
    and publishing it would corroborate the wrong edition.  Nothing is
    published instead, and the observation says why.
    """
    if any(value is None for value in durations):
        return None
    if len(tracks) == 1:
        return next(
            (
                fact
                for fact in tracks[0].inspection.facts
                if fact.field is AudioInspectionField.DURATION
                and fact.surface is AudioEvidenceSurface.CONTAINER_FORMAT
            ),
            None,
        )
    total = sum(value for value in durations if value is not None)
    observed = f"{total // 1000}.{total % 1000:03d}"
    source = tracks[0].inspection.source
    if source is None:
        return None
    try:
        canonical = normalize_duration_seconds(observed)
        return AudioInspectionFact(
            AudioInspectionField.DURATION,
            # The composed duration belongs to the item, and an item has no
            # fingerprint of its own at this layer.  The first track's is the
            # one source every reader of this fact can resolve.
            source,
            observed,
            canonical,
            observed,
            AudioEvidenceSurface.CONTAINER_FORMAT,
        )
    except ValueError:
        # A summed running time past the domain's own seven-day ceiling states
        # no recording, so the item publishes none and says so.
        return None


def _compose_chapters(
    tracks: tuple[InspectedTrack, ...], durations: tuple[int | None, ...]
) -> tuple[tuple[AudioChapter, ...], bool, AudioChapterComposition, bool]:
    """Build the item's one chapter vector from what the tracks carry.

    Concatenation is only honest where every track carries atoms: a vector
    mixing one track's real chapters with another's whole-file span would
    read as a chapter structure the recording does not have.  Where the atoms
    are partial, every track becomes one chapter and the observation records
    that atoms were dropped.

    Every offset in the vector is a sum of the track durations before it, so a
    set missing any duration has no offsets to place its chapters at.  Nothing
    is published for such a set rather than a vector built on a track counted
    as zero seconds long, which would overlap its neighbour or state a chapter
    of no length; the observations still say the atoms existed.

    For the same reason a track whose atoms reach past its own running time
    composes as carrying none: offsetting such an atom would place it inside
    the next track's span, so the item would publish chapters that overlap.
    """
    if len(tracks) == 1:
        inspection = tracks[0].inspection
        return (
            inspection.chapters,
            inspection.chapters_truncated,
            AudioChapterComposition.SINGLE_FILE,
            False,
        )
    with_atoms = tuple(
        bool(track.inspection.chapters) and _atoms_within_track(track, duration)
        for track, duration in zip(tracks, durations, strict=True)
    )
    truncated = any(track.inspection.chapters_truncated for track in tracks)
    if any(duration is None for duration in durations):
        return ((), False, AudioChapterComposition.PER_TRACK, any(with_atoms))
    offsets = _offsets(durations)
    spans: list[tuple[int, int, str | None]]
    if all(with_atoms):
        spans = [
            (
                offset + chapter.start_milliseconds,
                offset + chapter.end_milliseconds,
                chapter.title,
            )
            for offset, track in zip(offsets, tracks, strict=True)
            for chapter in track.inspection.chapters
        ]
        composition = AudioChapterComposition.EMBEDDED_CONCATENATED
        partial = False
    else:
        spans = [
            (offset, offset + (duration or 0), _chapter_title(track))
            for offset, duration, track in zip(offsets, durations, tracks, strict=True)
        ]
        composition = AudioChapterComposition.PER_TRACK
        partial = any(with_atoms)
    if any(end > MAX_DURATION_MILLISECONDS for _start, end, _title in spans):
        # A chapter ending past the domain's own seven-day ceiling names a
        # position in no recording, exactly as a summed running time past it
        # does.  The item publishes no vector rather than a refused one.
        return ((), False, AudioChapterComposition.PER_TRACK, any(with_atoms))
    return (
        tuple(
            AudioChapter(ordinal, start, end, title)
            for ordinal, (start, end, title) in enumerate(spans[:MAX_CHAPTERS], 1)
        ),
        truncated or len(spans) > MAX_CHAPTERS,
        composition,
        partial,
    )


def _atoms_within_track(track: InspectedTrack, duration: int | None) -> bool:
    """Say whether one track's atoms stay inside the file they were read from.

    A container can state a chapter that ends after the recording does.  Within
    one file that is the file's own claim about itself; offset into an item it
    becomes a chapter reaching into the next track, so the set is composed as
    though the track carried no atoms at all.  A track with no running time is
    not judged here -- a set missing one publishes no vector anyway.
    """
    if duration is None:
        return True
    return all(
        chapter.start_milliseconds <= duration and chapter.end_milliseconds <= duration
        for chapter in track.inspection.chapters
    )


def _offsets(durations: tuple[int | None, ...]) -> tuple[int, ...]:
    values: list[int] = []
    running = 0
    for duration in durations:
        values.append(running)
        running += duration or 0
    return tuple(values)


def _chapter_title(track: InspectedTrack) -> str | None:
    """Name one track's chapter by the recording, then by the exported file.

    The manifest name is already a projection, so a file whose name carried
    nothing of its own reaches here as its own position and a file that lost
    part of one reaches here with replacement characters where those
    codepoints were.  Neither is anything the recording or the exported file
    said, so the chapter is left unnamed rather than titled after this build's
    own repair -- an absent title is read as absent, and a wrong one is read
    as the recording's.  Both are read from the projection's own record, so a
    file the filesystem really named ``track-1`` or with a literal U+FFFD
    keeps the title its name states.
    """
    if track.inspection.title is not None:
        return track.inspection.title
    if track.name_synthesized:
        return None
    stem = track.name.rsplit(".", 1)[0]
    if track.name_repaired and not stem.replace(REPLACEMENT_CHARACTER, "").strip():
        return None
    try:
        return validate_projection_text(
            stem, "audio chapter title", MAX_CHAPTER_TITLE_CHARACTERS
        )
    except EvidenceValueError:
        return None


def _compose_cover(tracks: tuple[InspectedTrack, ...]) -> AudioEmbeddedCover:
    """Record that the item carries art, and which of its files hold it."""
    carrying = tuple(
        track.ordinal for track in tracks if track.inspection.embedded_cover.present
    )
    if not carrying:
        return AudioEmbeddedCover(False)
    surface = next(
        track.inspection.embedded_cover.surface
        for track in tracks
        if track.inspection.embedded_cover.present
    )
    return AudioEmbeddedCover(True, surface, carrying)


def _observations(
    tracks: tuple[InspectedTrack, ...],
    durations: tuple[int | None, ...],
    facts: tuple[AudioInspectionFact, ...],
    provenance: tuple[tuple[int, ...], ...],
    atoms_partial: bool,
) -> tuple[AudioObservation, ...]:
    values: list[AudioObservation] = []
    values.extend(_sequence_observations(tracks))
    values.extend(_container_observations(tracks))
    unstated = frozenset(_tracks_stating_no_duration(tracks))
    missing = tuple(
        track.ordinal
        for track, duration in zip(tracks, durations, strict=True)
        if duration is None and track.ordinal not in unstated
    )
    if missing:
        # The observation names the tracks whose running time was unavailable,
        # so it is recorded only when there are such tracks.  A set where every
        # track stated one and the sum still published no claim -- a total past
        # the domain's seven-day ceiling -- has no track to name, and the
        # vocabulary is closed: the absent DURATION claim and the absent
        # chapter vector already state it.
        #
        # A track whose container stated no running time at all is named by
        # `duration_unstated` instead and excluded here.  Both kinds are true
        # of it, and stating both would tell an owner the same thing twice in
        # two vocabularies; the one that names the cause is the one kept, and
        # what is left here is the track that stated a running time this domain
        # could not hold.
        values.append(
            AudioObservation(AudioObservationKind.TRACK_DURATION_UNAVAILABLE, missing)
        )
    if atoms_partial:
        values.append(
            AudioObservation(
                AudioObservationKind.CHAPTER_ATOMS_PARTIAL,
                tuple(track.ordinal for track in tracks if track.inspection.chapters),
            )
        )
    values.extend(_disagreement_observations(facts, provenance))
    return tuple(values)


def _tracks_stating_no_duration(tracks: tuple[InspectedTrack, ...]) -> tuple[int, ...]:
    """Name every track whose container wrote down no running time at all."""
    return tuple(
        track.ordinal
        for track in tracks
        if track.inspection.container_facts is not None
        and not track.inspection.container_facts.duration_stated
    )


def _container_observations(
    tracks: tuple[InspectedTrack, ...],
) -> tuple[AudioObservation, ...]:
    """Say where a file's own headers departed from what this build admits.

    The child states the facts and never the kinds: it reads one file and has
    no ordinal to name, so which track departed and how is composed here, where
    the whole set is in hand.  A track whose inspection carried no container
    facts -- a failed one, or a report from a child that predates them -- is
    silent rather than unexpected.

    Four departures, each with the bound it broke:

    * the container is not the one the admitted extension names, which is how
      an `.m4b` that is really an MP3 reaches an owner who thinks otherwise;
    * the stream codec is outside `ADMITTED_AUDIO_CODECS`;
    * the container stated no running time, so nothing downstream can compare
      this recording's length to anything;
    * the sample entry is a protected one, so the bytes are not this build's
      to read and every other fact about them is provisional.

    None of them refuses the item.  They are statements an owner acts on.
    """
    unexpected_container: list[int] = []
    unexpected_codec: list[int] = []
    encrypted: list[int] = []
    for track in tracks:
        facts = track.inspection.container_facts
        if facts is None:
            continue
        expected = ADMITTED_AUDIO_CONTAINERS.get(track.format.lower())
        if facts.container is not None and (
            expected is None or facts.container != expected
        ):
            unexpected_container.append(track.ordinal)
        if facts.codec is not None and facts.codec not in ADMITTED_AUDIO_CODECS:
            unexpected_codec.append(track.ordinal)
        if facts.codec_tag is not None and (
            facts.codec_tag.lower() in PROTECTED_SAMPLE_ENTRY_TAGS
        ):
            encrypted.append(track.ordinal)
    unstated = _tracks_stating_no_duration(tracks)
    return tuple(
        AudioObservation(kind, tuple(ordinals))
        for kind, ordinals in (
            (AudioObservationKind.CONTAINER_UNEXPECTED, unexpected_container),
            (AudioObservationKind.CODEC_UNEXPECTED, unexpected_codec),
            (AudioObservationKind.DURATION_UNSTATED, list(unstated)),
            (AudioObservationKind.STREAM_ENCRYPTED, encrypted),
        )
        if ordinals
    )


def _sequence_observations(
    tracks: tuple[InspectedTrack, ...],
) -> tuple[AudioObservation, ...]:
    """Say whether the target's declared part numbers are whole and ordered.

    These are what a later slice reads to decide whether a file set is missing
    a part; nothing here refuses an item for them.  A set that declares no
    track number at all has said nothing to disagree with.

    Track numbers count within a disc, so they are judged per disc, and a set
    with no disc is one group (#1343).  A gap is every unnumbered track, plus,
    on each disc, the first track in file order that states the number after a
    hole in that disc's numbers; a disc's first number is its base and is not
    judged.  Disorder is a track whose number is not above the previous
    numbered track of its disc in file order, or whose disc is below the
    previous track's that states one.  A repeated number breaks the rising
    order, not the run, so it is disorder and never also a gap.
    """
    if all(track.sequence is None for track in tracks):
        return ()
    discs: dict[int | None, list[tuple[int, int]]] = {}
    for track in tracks:
        if track.sequence is not None:
            discs.setdefault(track.disc, []).append((track.ordinal, track.sequence))
    gaps = {track.ordinal for track in tracks if track.sequence is None}
    disorder: set[int] = set()
    for numbered in discs.values():
        numbers = sorted({number for _ordinal, number in numbered})
        for previous, number in pairwise(numbers):
            if number - previous > 1:
                gaps.add(
                    next(ordinal for ordinal, value in numbered if value == number)
                )
        disorder.update(
            ordinal
            for (_previous_ordinal, previous), (ordinal, number) in pairwise(numbered)
            if number <= previous
        )
    stated_discs = tuple(
        (track.ordinal, track.disc) for track in tracks if track.disc is not None
    )
    disorder.update(
        ordinal
        for (_previous_ordinal, previous), (ordinal, disc) in pairwise(stated_discs)
        if disc < previous
    )
    return tuple(
        AudioObservation(kind, tuple(sorted(ordinals)))
        for kind, ordinals in (
            (AudioObservationKind.TRACK_SEQUENCE_GAP, gaps),
            (AudioObservationKind.TRACK_SEQUENCE_DISORDER, disorder),
        )
        if ordinals
    )


def _disagreement_observations(
    facts: tuple[AudioInspectionFact, ...],
    provenance: tuple[tuple[int, ...], ...],
) -> tuple[AudioObservation, ...]:
    """Name the surfaces on which two tracks of one item said different things.

    A track that says nothing about a field has not disagreed with one that
    does: silence is absent evidence.  Only two tracks that both spoke and
    spoke differently are a disagreement.
    """
    spoken: dict[
        tuple[AudioInspectionField, AudioEvidenceSurface],
        dict[int, set[tuple[str, str | None, str, str | None]]],
    ] = {}
    for fact, ordinals in zip(facts, provenance, strict=True):
        if fact.basis == "sidecar":
            # A sidecar named for a track is a document beside it, not a tag
            # of it, so it states no cross-track tag disagreement.
            continue
        for ordinal in ordinals:
            spoken.setdefault((fact.field, fact.surface), {}).setdefault(
                ordinal, set()
            ).add(
                (
                    fact.observed_value,
                    fact.canonical_value,
                    fact.state,
                    fact.role,
                )
            )
    values: list[AudioObservation] = []
    for (field, _surface), per_track in sorted(
        spoken.items(), key=lambda item: (item[0][0].value, item[0][1].value)
    ):
        if len({frozenset(value) for value in per_track.values()}) > 1:
            values.append(
                AudioObservation(
                    AudioObservationKind.TAG_DISAGREES_ACROSS_TRACKS,
                    tuple(sorted(per_track)),
                    field,
                )
            )
    asins: dict[int, set[str]] = {}
    for fact, ordinals in zip(facts, provenance, strict=True):
        if (
            fact.field is not AudioInspectionField.ASIN
            or fact.canonical_value is None
            or fact.basis == "sidecar"
        ):
            continue
        for ordinal in ordinals:
            asins.setdefault(ordinal, set()).add(fact.canonical_value)
    # Across tracks, not within one: a file whose embedded tag and whose own
    # file name state different ASINs disagrees with itself on surfaces the
    # provider path already keeps apart, and every track carrying that same
    # pair has said the same thing.  Only two tracks stating different sets
    # are a cross-track disagreement, which is why the sets are compared
    # rather than their union counted -- and a one-track item has no second
    # track to differ from.
    if len({frozenset(value) for value in asins.values()}) > 1:
        values.append(
            AudioObservation(
                AudioObservationKind.ASIN_DISAGREES_ACROSS_TRACKS,
                tuple(sorted(asins)),
                AudioInspectionField.ASIN,
            )
        )
    return tuple(values)


__all__ = [
    "ComposedAudio",
    "InspectedTrack",
    "attach_claim_references",
    "claim_reference_index",
    "fact_value_key",
    "compose_audio_inspections",
]
