"""Per-track inspections built by hand, for the composition rules (#1343).

Shared by the composition and part-numbering tests through `tests/support`
(#2470).
"""

from __future__ import annotations

from mechanical_librarian.domain.audio_composition import InspectedTrack
from mechanical_librarian.domain.audio_inspection import (
    AudioChapter,
    AudioContainerFacts,
    AudioEmbeddedCover,
    AudioEvidenceSurface,
    AudioInspection,
    AudioInspectionFact,
    AudioInspectionField,
    AudioInspectionOutcome,
)
from mechanical_librarian.domain.identifiers import Fingerprint, SchemaVersion


def _source(ordinal: int) -> Fingerprint:
    return Fingerprint("sha256", SchemaVersion("local-file-v1"), f"{ordinal:064x}")


def _fact(
    ordinal: int,
    field: AudioInspectionField,
    observed: str,
    *,
    surface: AudioEvidenceSurface = AudioEvidenceSurface.ID3_USER_TEXT,
    canonical: str | None = None,
    role: str | None = None,
) -> AudioInspectionFact:
    return AudioInspectionFact(
        field,
        _source(ordinal),
        observed,
        observed if canonical is None else canonical,
        observed,
        surface,
        "valid",
        role,
    )


def _duration(ordinal: int, milliseconds: int) -> AudioInspectionFact:
    observed = f"{milliseconds // 1000}.{milliseconds % 1000:03d}"
    return _fact(
        ordinal,
        AudioInspectionField.DURATION,
        observed,
        surface=AudioEvidenceSurface.CONTAINER_FORMAT,
    )


def _track(
    ordinal: int,
    facts: tuple[AudioInspectionFact, ...] = (),
    *,
    chapters: tuple[AudioChapter, ...] = (),
    chapter_rows_omitted: bool = False,
    cover: bool = False,
    title: str | None = None,
    sequence: int | None = None,
    disc: int | None = None,
    name: str | None = None,
    synthesized: bool = False,
    repaired: bool = False,
    container_facts: AudioContainerFacts | None = None,
    file_format: str = "mp3",
) -> InspectedTrack:
    return InspectedTrack(
        ordinal,
        f"{ordinal:064x}",
        f"{ordinal + 100:064x}",
        file_format,
        name or f"{ordinal:02d}.mp3",
        AudioInspection(
            AudioInspectionOutcome.SUCCESS,
            _source(ordinal),
            facts,
            chapters,
            AudioEmbeddedCover(True, AudioEvidenceSurface.CONTAINER_STREAM)
            if cover
            else AudioEmbeddedCover(False),
            False,
            title,
            container_facts,
            chapter_rows_omitted,
        ),
        sequence,
        synthesized,
        repaired,
        disc=disc,
    )
