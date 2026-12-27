"""The item-level budget and provenance the composed audiobook inspector owns.

These drive the real ``IsolatedAudioInspector`` against real files on a real
mount with the isolated child replaced, so the parent's own counting, byte,
clock, and provenance decisions are proved without a probe binary present.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from mechanical_librarian.adapters.evidence_extractors import isolated_audio
from mechanical_librarian.adapters.evidence_extractors.isolated_audio import (
    IsolatedAudioInspector,
)
from mechanical_librarian.application.configuration import MediaMountConfiguration
from mechanical_librarian.application.metadata_report import (
    AudioInspectionResult,
    AudioItemInspectionError,
    TargetFile,
    keeping_claims,
)
from mechanical_librarian.application.review_pipeline import (
    audio_inspection_failure_code,
)
from mechanical_librarian.domain.audio_inspection import (
    MAX_ASSOCIATION_CHARACTERS,
    MAX_ASSOCIATION_CREATORS,
    MAX_AUDIO_TRACKS,
    MAX_CANONICAL_CHARACTERS,
    MAX_CHAPTER_TITLE_CHARACTERS,
    MAX_CHAPTERS,
    MAX_DESCRIPTION_CHARACTERS,
    MAX_FACTS,
    MAX_OBSERVED_CHARACTERS,
    MAX_PUBLIC_REPORT_BYTES,
    MAX_SIDECAR_NAME_CHARACTERS,
    MULTI_FILE_WALL_SECONDS,
    AudioChapter,
    AudioChapterComposition,
    AudioEmbeddedCover,
    AudioEvidenceSurface,
    AudioInspection,
    AudioInspectionFact,
    AudioInspectionField,
    AudioInspectionOutcome,
    AudioSidecarReading,
)
from mechanical_librarian.domain.audio_sidecar_association import (
    AudioAssociationContext,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    local_claim_runtime_seconds,
)
from mechanical_librarian.domain.identifiers import Fingerprint
from mechanical_librarian.domain.metadata_report import (
    MAX_REPORT_BYTES,
    AudioFacts,
    FileFacts,
    LocalClaim,
    MetadataReport,
    TargetFacts,
    canonical_json,
)
from tests.support.audiobook_reports import audio_target_fields

# No target record and no own-file list: association fails closed.
_NO_TARGET = AudioAssociationContext(None, (), None)

_MAXIMUM = 1_048_576
# What a UTF-8 en dash becomes when it is decoded as Latin-1 and written back,
# which is what 71 of one real 75-file item's names carry.
_MOJIBAKE_EN_DASH = "\u00e2\u0080\u0093"
_PROJECTED_EN_DASH = "\u00e2\ufffd\ufffd"
# The same two C1 controls with nothing legible beside them.
_CONTROLS = "\u0080\u0093"
_PROJECTED_CONTROLS = "\ufffd\ufffd"


class _RecordedChild:
    """Stand in for the two isolated children, recording what each track got."""

    def __init__(
        self,
        *,
        facts: Callable[[int, Fingerprint], tuple[AudioInspectionFact, ...]]
        | None = None,
        outcomes: dict[int, AudioInspectionOutcome] | None = None,
        title: str | None = None,
    ) -> None:
        self.calls: list[dict[str, object]] = []
        self._facts = facts
        self._outcomes = outcomes or {}
        self._title = title

    def __call__(
        self,
        descriptor: int,
        expected_source: Fingerprint,
        limits: object,
        *,
        sidecars: tuple[object, ...] = (),
        path_file: str = "",
        path_folder: str | None = None,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> AudioInspection:
        ordinal = len(self.calls) + 1
        self.calls.append(
            {
                "sidecars": sidecars,
                "path_file": path_file,
                "path_folder": path_folder,
                "cancelled": cancelled(),
            }
        )
        outcome = self._outcomes.get(ordinal, AudioInspectionOutcome.SUCCESS)
        if not outcome.succeeded:
            return AudioInspection(outcome, None)
        return AudioInspection(
            outcome,
            expected_source,
            (
                _duration_fact(expected_source)
                if self._facts is None
                else self._facts(ordinal, expected_source)
            ),
            title=self._title,
        )


def _duration_fact(source: Fingerprint) -> tuple[AudioInspectionFact, ...]:
    return (
        AudioInspectionFact(
            AudioInspectionField.DURATION,
            source,
            "1.000",
            "1.000",
            "1.000",
            AudioEvidenceSurface.CONTAINER_FORMAT,
        ),
    )


@pytest.fixture
def mount(tmp_path: Path) -> Iterator[MediaMountConfiguration]:
    yield MediaMountConfiguration("audiobooks", str(tmp_path), "/library", True)


def _write(mount: MediaMountConfiguration, name: str, payload: bytes) -> TargetFile:
    path = Path(mount.container_path) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return TargetFile(hashlib.sha256(name.encode()).hexdigest(), name, "mp3", len(name))


def _tracks(mount: MediaMountConfiguration, count: int) -> tuple[TargetFile, ...]:
    return tuple(
        _write(mount, f"{ordinal:02d}.mp3", f"track-{ordinal}".encode())
        for ordinal in range(1, count + 1)
    )


def test_a_set_past_the_track_bound_is_refused_before_any_file_is_opened(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    child = _RecordedChild()
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", child)
    absent = tuple(
        TargetFile(f"{index:064x}", f"{index}.mp3", "mp3")
        for index in range(MAX_AUDIO_TRACKS + 1)
    )

    with pytest.raises(AudioItemInspectionError) as raised:
        IsolatedAudioInspector().inspect(
            mount, absent, _MAXIMUM, association=_NO_TARGET
        )

    assert raised.value.outcome is AudioInspectionOutcome.MULTI_FILE_BUDGET_EXCEEDED
    assert child.calls == []


def test_a_track_past_the_item_byte_ceiling_is_a_budget_terminal(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A multi-file item's bytes are one budget, so the refusal names it.

    A one-track item keeps F43's own per-file refusal, which is a parser
    limit rather than an item budget.
    """
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", _RecordedChild())
    tracks = (
        _write(mount, "01.mp3", b"small"),
        _write(mount, "02.mp3", b"x" * 64),
    )

    with pytest.raises(AudioItemInspectionError) as raised:
        IsolatedAudioInspector().inspect(mount, tracks, 32, association=_NO_TARGET)

    assert raised.value.outcome is AudioInspectionOutcome.MULTI_FILE_BUDGET_EXCEEDED


def test_the_item_wall_stops_a_wide_set_and_names_the_time(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow share is never reported as a set too large (#2597)."""
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", _RecordedChild())
    readings = iter((0.0, 0.0, MULTI_FILE_WALL_SECONDS + 1.0, 10_000.0))
    tracks = _tracks(mount, 3)

    with pytest.raises(AudioItemInspectionError) as raised:
        IsolatedAudioInspector(lambda: next(readings)).inspect(
            mount, tracks, _MAXIMUM, association=_NO_TARGET
        )

    assert raised.value.outcome is AudioInspectionOutcome.MULTI_FILE_TIME_EXCEEDED


class _ItemWallClock:
    """A clock the test arms, so nothing here depends on a reading count."""

    def __init__(self) -> None:
        self.expired = False

    def __call__(self) -> float:
        return MULTI_FILE_WALL_SECONDS + 1.0 if self.expired else 0.0


class _CancellingChild(_RecordedChild):
    """Arm the item wall as one track's child starts, and have it cancel."""

    def __init__(self, clock: _ItemWallClock, ordinal: int) -> None:
        super().__init__(outcomes={ordinal: AudioInspectionOutcome.CANCELLATION})
        self._clock = clock
        self._ordinal = ordinal

    def __call__(
        self,
        descriptor: int,
        expected_source: Fingerprint,
        limits: object,
        *,
        sidecars: tuple[object, ...] = (),
        path_file: str = "",
        path_folder: str | None = None,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> AudioInspection:
        if len(self.calls) + 1 == self._ordinal:
            self._clock.expired = True
        return super().__call__(
            descriptor,
            expected_source,
            limits,
            sidecars=sidecars,
            path_file=path_file,
            path_folder=path_folder,
            cancelled=cancelled,
        )


def test_a_wall_that_fires_inside_a_child_is_the_time_not_the_parser(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancelled child says nothing about the file it was reading.

    The per-file wall and the item wall both reach the parent as the one
    cancelled outcome, and only the item clock tells them apart. Reported as
    `parser_refused` the owner would be told to replace a file that is fine.
    """
    clock = _ItemWallClock()
    child = _CancellingChild(clock, 2)
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", child)

    with pytest.raises(AudioItemInspectionError) as raised:
        IsolatedAudioInspector(clock).inspect(
            mount, _tracks(mount, 3), _MAXIMUM, association=_NO_TARGET
        )

    assert raised.value.outcome is AudioInspectionOutcome.MULTI_FILE_TIME_EXCEEDED
    assert raised.value.track == 2
    assert child.calls[1]["cancelled"] is True


def test_a_single_track_item_never_arms_the_item_clock(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One file was already bounded by the per-file wall F43 installed."""
    child = _RecordedChild()
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", child)
    readings = iter((0.0, 10_000.0, 10_000.0, 10_000.0))

    result = IsolatedAudioInspector(lambda: next(readings)).inspect(
        mount, _tracks(mount, 1), _MAXIMUM, association=_NO_TARGET
    )

    assert result.audio.composition is AudioChapterComposition.SINGLE_FILE
    assert child.calls[0]["cancelled"] is False


def test_one_unreadable_track_ends_the_item_under_that_track_s_own_outcome(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An item is one evidence set: a refused track publishes none of it."""
    monkeypatch.setattr(
        isolated_audio,
        "run_audio_inspector_child",
        _RecordedChild(outcomes={2: AudioInspectionOutcome.MALFORMED}),
    )

    with pytest.raises(AudioItemInspectionError) as raised:
        IsolatedAudioInspector().inspect(
            mount, _tracks(mount, 3), _MAXIMUM, association=_NO_TARGET
        )

    assert raised.value.outcome is AudioInspectionOutcome.MALFORMED
    assert raised.value.track == 2


def test_an_empty_track_is_unreadable_media_before_any_child_runs(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file with no bytes is an unavailable source, not a parser refusal.

    Handed to the probe, an empty file comes back a parse failure, which
    reaches the owner as `parser_refused` and asks them to supply a file inside
    the supported parsing limits -- advice about a file that has no bytes to
    parse. The length is known the moment the file is opened, so the item ends
    there, under the ordinal of the empty track and without paying for a child.
    """
    child = _RecordedChild()
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", child)
    tracks = _tracks(mount, 3)
    (Path(mount.container_path) / "02.mp3").write_bytes(b"")

    with pytest.raises(AudioItemInspectionError) as raised:
        IsolatedAudioInspector().inspect(
            mount, tracks, _MAXIMUM, association=_NO_TARGET
        )

    assert raised.value.outcome is AudioInspectionOutcome.UNAVAILABLE_SOURCE
    assert raised.value.track == 2
    assert audio_inspection_failure_code(raised.value.outcome) == "unreadable_media"
    # The first track's child ran; the empty track's never did.
    assert len(child.calls) == 1


def test_folder_evidence_reaches_only_the_first_track_s_child(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One folder is one surface, read once.

    Handing the sidecars to every child would multiply one document's evidence
    by the number of files beside it, and attribute each copy to a track that
    never held it.
    """
    child = _RecordedChild()
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", child)
    (Path(mount.container_path) / "folder.opf").write_text(
        "<package/>", encoding="utf-8"
    )
    tracks = _tracks(mount, 3)
    own = (*(value.relative_path for value in tracks), "folder.opf")

    IsolatedAudioInspector().inspect(
        mount, tracks, _MAXIMUM, association=AudioAssociationContext(None, (), own)
    )

    assert [bool(call["sidecars"]) for call in child.calls] == [True, False, False]
    assert [call["path_file"] for call in child.calls] == [
        "01.mp3",
        "02.mp3",
        "03.mp3",
    ]


def test_the_item_digest_composes_every_track_digest_in_manifest_order(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", _RecordedChild())

    result = IsolatedAudioInspector().inspect(
        mount, _tracks(mount, 3), _MAXIMUM, association=_NO_TARGET
    )

    digests = [value.digest for value in result.audio.tracks]
    assert digests == [
        hashlib.sha256(f"track-{ordinal}".encode()).hexdigest() for ordinal in (1, 2, 3)
    ]
    assert (
        result.content_digest
        == hashlib.sha256(canonical_json(digests).encode("utf-8")).hexdigest()
    )
    assert [value.ordinal for value in result.audio.tracks] == [1, 2, 3]
    assert [value.sequence for value in result.audio.tracks] == [6, 6, 6]


def test_every_composed_claim_resolves_under_the_tracks_that_carried_it(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    def facts(ordinal: int, source: Fingerprint) -> tuple[AudioInspectionFact, ...]:
        return (
            *_duration_fact(source),
            AudioInspectionFact(
                AudioInspectionField.SERIES,
                source,
                "Discworld" if ordinal < 3 else "Elsewhere",
                "Discworld" if ordinal < 3 else "Elsewhere",
                f"series: {'Discworld' if ordinal < 3 else 'Elsewhere'}",
                AudioEvidenceSurface.ID3_USER_TEXT,
            ),
        )

    monkeypatch.setattr(
        isolated_audio, "run_audio_inspector_child", _RecordedChild(facts=facts)
    )

    result = IsolatedAudioInspector().inspect(
        mount, _tracks(mount, 3), _MAXIMUM, association=_NO_TARGET
    )

    references = {claim.reference for claim in result.claims}
    assert all(
        reference in references
        for track in result.audio.tracks
        for reference in track.claims
    )
    shared = set(result.audio.tracks[0].claims) & set(result.audio.tracks[1].claims)
    assert shared and not shared & set(result.audio.tracks[2].claims)


def test_a_composed_claim_set_past_its_ceiling_is_a_budget_terminal(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Half an item's evidence is not the item's evidence set."""

    def facts(ordinal: int, source: Fingerprint) -> tuple[AudioInspectionFact, ...]:
        return tuple(
            AudioInspectionFact(
                AudioInspectionField.SERIES,
                source,
                f"Series {ordinal}-{index}",
                f"Series {ordinal}-{index}",
                f"Series {ordinal}-{index}",
                AudioEvidenceSurface.ID3_USER_TEXT,
            )
            for index in range(MAX_FACTS // 2)
        )

    monkeypatch.setattr(
        isolated_audio, "run_audio_inspector_child", _RecordedChild(facts=facts)
    )

    with pytest.raises(AudioItemInspectionError) as raised:
        IsolatedAudioInspector().inspect(
            mount, _tracks(mount, 3), _MAXIMUM, association=_NO_TARGET
        )

    assert raised.value.outcome is AudioInspectionOutcome.MULTI_FILE_BUDGET_EXCEEDED


class _MaximalChild:
    """A child answering 1,024 maximal chapters and ``count`` maximal facts."""

    def __init__(self, count: int) -> None:
        self._count = count

    def __call__(
        self, descriptor: int, expected_source: Fingerprint, limits: object, **_: object
    ) -> AudioInspection:
        wide = "\U0001d11e"
        answer = AudioInspection(
            AudioInspectionOutcome.SUCCESS,
            expected_source,
            tuple(
                AudioInspectionFact(
                    AudioInspectionField.DESCRIPTION,
                    expected_source,
                    f"{index:03d}{wide * (MAX_DESCRIPTION_CHARACTERS - 3)}",
                    f"{index:03d}{wide * (MAX_CANONICAL_CHARACTERS - 3)}",
                    f"{index:03d}{wide * (MAX_DESCRIPTION_CHARACTERS - 3)}",
                    AudioEvidenceSurface.ID3_USER_TEXT,
                )
                for index in range(self._count)
            ),
            tuple(
                AudioChapter(
                    index + 1, index, index + 1, wide * MAX_CHAPTER_TITLE_CHARACTERS
                )
                for index in range(MAX_CHAPTERS)
            ),
            AudioEmbeddedCover(True, AudioEvidenceSurface.CONTAINER_STREAM),
            True,
        )
        # Every answer here is one the child's own protocol admits.
        return AudioInspection.from_json(answer.to_json())


class _TimedMaximalChild(_MaximalChild):
    """The same answer, with a running time its chapters sit within.

    A set missing any track's duration publishes no chapter vector, so only a
    timed answer keeps the 1,024 chapters when two tracks compose.
    """

    def __call__(
        self, descriptor: int, expected_source: Fingerprint, limits: object, **_: object
    ) -> AudioInspection:
        answer = super().__call__(descriptor, expected_source, limits)
        timed = AudioInspection(
            answer.outcome,
            answer.source,
            (
                AudioInspectionFact(
                    AudioInspectionField.DURATION,
                    expected_source,
                    "2.000",
                    "2.000",
                    "2.000",
                    AudioEvidenceSurface.CONTAINER_FORMAT,
                ),
                *answer.facts,
            ),
            answer.chapters,
            answer.embedded_cover,
            answer.chapters_truncated,
        )
        return AudioInspection.from_json(timed.to_json())


def _floor(result: AudioInspectionResult) -> int:
    """The claims and the audio section alone, as the inspector measures them."""
    return len(
        canonical_json([claim.to_data() for claim in result.claims]).encode("utf-8")
    ) + len(canonical_json(result.audio.to_data()).encode("utf-8"))


@pytest.mark.parametrize("count", [136, 140], ids=["136-facts", "140-facts"])
def test_a_single_file_keeps_the_claims_it_read_first_that_fit(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    """One file has no item budget, so it keeps what its report holds (#2130).

    Each answer fits the child's bound; its claims and its chapters together
    are past the retained report's.  The claims read last are left out, the
    file's own as well once nothing else is left, as the child's own trim
    does (#1798), and the item is prepared with the rest.
    """
    monkeypatch.setattr(
        isolated_audio, "run_audio_inspector_child", _MaximalChild(count)
    )
    track = _tracks(mount, 1)
    with monkeypatch.context() as unbounded:
        unbounded.setattr(isolated_audio, "MAX_REPORT_BYTES", 2 * MAX_REPORT_BYTES)
        whole = IsolatedAudioInspector().inspect(
            mount, track, _MAXIMUM, association=_NO_TARGET
        )
    assert len(whole.claims) == count
    assert _floor(whole) > MAX_REPORT_BYTES

    result = IsolatedAudioInspector().inspect(
        mount, track, _MAXIMUM, association=_NO_TARGET
    )

    kept = len(result.claims)
    assert 0 < kept < count
    assert result.claims == whole.claims[:kept]
    assert [claim.observed[:3] for claim in result.claims] == [
        f"{index:03d}" for index in range(kept)
    ]
    assert result == keeping_claims(whole, kept)
    assert result.audio.tracks[0].claims == tuple(
        claim.reference for claim in result.claims
    )
    assert _floor(result) <= MAX_REPORT_BYTES
    assert _floor(keeping_claims(whole, kept + 1)) > MAX_REPORT_BYTES


def test_two_files_past_the_report_floor_are_still_a_budget_terminal(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set of files keeps its item budget: half of it is not its evidence."""
    monkeypatch.setattr(
        isolated_audio, "run_audio_inspector_child", _TimedMaximalChild(140)
    )
    fits: list[bool] = []
    measured = isolated_audio._claims_fit_beside

    def recording(claims: tuple[LocalClaim, ...], audio: AudioFacts) -> bool:
        fits.append(measured(claims, audio))
        assert audio.composition is AudioChapterComposition.EMBEDDED_CONCATENATED
        assert len(audio.chapters) == MAX_CHAPTERS
        return fits[-1]

    monkeypatch.setattr(isolated_audio, "_claims_fit_beside", recording)

    with pytest.raises(AudioItemInspectionError) as raised:
        IsolatedAudioInspector().inspect(
            mount, _tracks(mount, 2), _MAXIMUM, association=_NO_TARGET
        )

    assert raised.value.outcome is AudioInspectionOutcome.MULTI_FILE_BUDGET_EXCEEDED
    assert fits == [False]


def test_a_single_file_past_the_fact_ceiling_keeps_its_first_facts(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One file is cut to the ceiling in the order it was read (#2130)."""

    def facts(ordinal: int, source: Fingerprint) -> tuple[AudioInspectionFact, ...]:
        return tuple(
            AudioInspectionFact(
                AudioInspectionField.SERIES,
                source,
                f"Series {index}",
                f"Series {index}",
                f"Series {index}",
                AudioEvidenceSurface.ID3_USER_TEXT,
            )
            for index in range(5)
        )

    monkeypatch.setattr(
        isolated_audio, "run_audio_inspector_child", _RecordedChild(facts=facts)
    )
    monkeypatch.setattr(isolated_audio, "MAX_AUDIO_FACTS", 3)

    result = IsolatedAudioInspector().inspect(
        mount, _tracks(mount, 1), _MAXIMUM, association=_NO_TARGET
    )

    assert [claim.observed for claim in result.claims] == [
        "Series 0",
        "Series 1",
        "Series 2",
    ]
    assert [claim.occurrence for claim in result.claims] == [1, 2, 3]
    assert result.audio.tracks[0].claims == tuple(
        claim.reference for claim in result.claims
    )


def test_claims_that_fit_beside_the_audio_section_still_succeed(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same item with fewer facts reaches a report that holds it."""
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", _MaximalChild(120))

    result = IsolatedAudioInspector().inspect(
        mount, _tracks(mount, 1), _MAXIMUM, association=_NO_TARGET
    )

    assert len(result.claims) == 120
    assert (
        len(canonical_json([claim.to_data() for claim in result.claims]).encode())
        + len(canonical_json(result.audio.to_data()).encode())
        <= MAX_REPORT_BYTES
    )


_WIDE = "\U0001d11e"


def _wide_fact(
    index: int, field: AudioInspectionField, surface: AudioEvidenceSurface, source
) -> AudioInspectionFact:
    """The widest fact of its field, in four-byte characters."""
    width = (
        MAX_DESCRIPTION_CHARACTERS
        if field is AudioInspectionField.DESCRIPTION
        else MAX_OBSERVED_CHARACTERS
    )
    text = f"{index:03d}{_WIDE * (width - 3)}"
    return AudioInspectionFact(
        field,
        source,
        text,
        f"{index:03d}{_WIDE * (MAX_CANONICAL_CHARACTERS - 3)}",
        text,
        surface,
        role="narrator" if field is AudioInspectionField.CONTRIBUTOR else None,
    )


class _SidecarHeavyChild:
    """Maximal chapters, 64 file descriptions, and 8 refused documents' facts.

    It reads every document it is handed as an OPF naming another book, with
    the widest title and creators association text admits and 24 maximal
    narrators each, and answers through the child's own bound.
    """

    def __init__(self) -> None:
        self.whole: AudioInspection | None = None
        self.answer: AudioInspection | None = None

    def __call__(
        self,
        descriptor: int,
        expected_source: Fingerprint,
        limits: object,
        *,
        sidecars: tuple[tuple[str, str, int], ...] = (),
        **_: object,
    ) -> AudioInspection:
        opf = AudioEvidenceSurface.SIDECAR_OPF
        self.whole = AudioInspection(
            AudioInspectionOutcome.SUCCESS,
            expected_source,
            tuple(
                _wide_fact(
                    index,
                    AudioInspectionField.DESCRIPTION,
                    AudioEvidenceSurface.ID3_USER_TEXT,
                    expected_source,
                )
                for index in range(64)
            ),
            tuple(
                AudioChapter(
                    index + 1, index, index + 1, _WIDE * MAX_CHAPTER_TITLE_CHARACTERS
                )
                for index in range(MAX_CHAPTERS)
            ),
            AudioEmbeddedCover(True, AudioEvidenceSurface.CONTAINER_STREAM),
            True,
            sidecars=tuple(
                AudioSidecarReading(
                    name,
                    opf,
                    tuple(
                        _wide_fact(
                            reading * 24 + entry,
                            AudioInspectionField.CONTRIBUTOR,
                            opf,
                            expected_source,
                        )
                        for entry in range(24)
                    ),
                    _WIDE * MAX_ASSOCIATION_CHARACTERS,
                    tuple(
                        f"{creator:02d}{_WIDE * (MAX_ASSOCIATION_CHARACTERS - 2)}"
                        for creator in range(MAX_ASSOCIATION_CREATORS)
                    ),
                )
                for reading, (_, name, _) in enumerate(sidecars)
            ),
        )
        self.answer = AudioInspection.from_json(
            self.whole.to_json_within(MAX_PUBLIC_REPORT_BYTES)
        )
        return self.answer


def test_a_trimmed_answer_saves_an_item_whose_refused_documents_filled_it(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The trim gives up facts the parent would never publish (#1798).

    The documents name another book, so their facts and association text are
    never claims; trimming them lets the item's own facts through whole.
    """
    track = _tracks(mount, 1)
    names = tuple(
        f"{index}{'n' * (MAX_SIDECAR_NAME_CHARACTERS - 5)}.opf" for index in range(8)
    )
    for name in names:
        _write(mount, name, b"<package/>")
    child = _SidecarHeavyChild()
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", child)

    result = IsolatedAudioInspector().inspect(
        mount,
        track,
        _MAXIMUM,
        association=AudioAssociationContext(
            "The Synthetic Voyage", (), ("01.mp3", *names)
        ),
    )

    assert child.whole is not None and child.answer is not None
    assert len(child.whole.sidecars) == 8
    assert len(child.whole.to_json().encode("utf-8")) > MAX_PUBLIC_REPORT_BYTES
    kept = sum(len(value.facts) for value in child.answer.sidecars)
    assert 0 < kept < 8 * 24
    assert child.answer.facts == child.whole.facts
    assert len(result.claims) == 64
    assert {entry.name for entry in result.audio.sidecars} == set(names)
    assert all(entry.refusals for entry in result.audio.sidecars)
    # And the retained report holds the item.
    MetadataReport.create(
        target=TargetFacts("primary", "audio", "item-1", audio_target_fields()),
        file=FileFacts(0, "a" * 64, result.content_digest, "mp3"),
        local_claims=result.claims,
        local_reasons=("embedded_tag_description",),
        providers=(),
        audio=result.audio,
    )


def test_the_composed_item_gives_the_runtime_gate_one_value_to_elect(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provider path reads composed claims with no change of its own.

    Its runtime gate elects a single agreed local value, so a set publishing
    one duration per file would have corroborated nothing at all.
    """

    def facts(ordinal: int, source: Fingerprint) -> tuple[AudioInspectionFact, ...]:
        observed = f"{ordinal * 60}.000"
        return (
            AudioInspectionFact(
                AudioInspectionField.DURATION,
                source,
                observed,
                observed,
                observed,
                AudioEvidenceSurface.CONTAINER_FORMAT,
            ),
        )

    monkeypatch.setattr(
        isolated_audio, "run_audio_inspector_child", _RecordedChild(facts=facts)
    )

    result = IsolatedAudioInspector().inspect(
        mount, _tracks(mount, 3), _MAXIMUM, association=_NO_TARGET
    )

    assert local_claim_runtime_seconds(result.claims) == 360


def test_currentness_re_digests_every_track_and_notices_one_edit(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", _RecordedChild())
    tracks = _tracks(mount, 3)
    inspector = IsolatedAudioInspector()
    result = inspector.inspect(mount, tracks, _MAXIMUM, association=_NO_TARGET)
    paths = tuple(value.relative_path for value in tracks)

    assert inspector.unchanged(
        mount, paths, result.content_digest, _MAXIMUM, (), result.audio.tracks
    )

    (Path(mount.container_path) / "02.mp3").write_bytes(b"rewritten")
    assert not inspector.unchanged(
        mount, paths, result.content_digest, _MAXIMUM, (), result.audio.tracks
    )


def test_currentness_refuses_a_set_that_lost_a_track(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", _RecordedChild())
    tracks = _tracks(mount, 3)
    inspector = IsolatedAudioInspector()
    result = inspector.inspect(mount, tracks, _MAXIMUM, association=_NO_TARGET)

    assert not inspector.unchanged(
        mount,
        tuple(value.relative_path for value in tracks[:2]),
        result.content_digest,
        _MAXIMUM,
        (),
        result.audio.tracks,
    )


def test_an_item_split_across_directories_is_handed_no_folder_evidence(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Folder evidence is item-level, so a set with two folders has none.

    Track one's directory is not the item's directory when the recording is
    split over discs: reading `CD1/`'s documents and stating them as the
    item's would make evidence about half the files evidence about all of
    them. Withheld is absent, and absent is never wrong -- and revalidation
    has to agree, or the report would be current only while it disagreed with
    how it was read.
    """
    child = _RecordedChild()
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", child)
    tracks = tuple(
        _write(mount, name, name.encode())
        for name in ("CD1/01.mp3", "CD1/02.mp3", "CD2/01.mp3")
    )
    (Path(mount.container_path) / "CD1" / "metadata.json").write_text(
        "{}", encoding="utf-8"
    )
    inspector = IsolatedAudioInspector()

    result = inspector.inspect(mount, tracks, _MAXIMUM, association=_NO_TARGET)

    assert [call["sidecars"] for call in child.calls] == [(), (), ()]
    assert [call["path_folder"] for call in child.calls] == [None, None, None]
    assert result.audio.sidecars == ()
    assert inspector.unchanged(
        mount,
        tuple(value.relative_path for value in tracks),
        result.content_digest,
        _MAXIMUM,
        (),
        result.audio.tracks,
    )


def test_one_shared_directory_is_still_the_item_s_own_folder(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A set that does share a directory keeps every folder surface it had."""
    child = _RecordedChild()
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", child)
    tracks = tuple(
        _write(mount, f"Recording/{ordinal:02d}.mp3", f"track-{ordinal}".encode())
        for ordinal in (1, 2, 3)
    )
    (Path(mount.container_path) / "Recording" / "folder.opf").write_text(
        "<package/>", encoding="utf-8"
    )
    own = (*(value.relative_path.split("/")[-1] for value in tracks), "folder.opf")
    inspector = IsolatedAudioInspector()

    result = inspector.inspect(
        mount, tracks, _MAXIMUM, association=AudioAssociationContext(None, (), own)
    )

    assert [bool(call["sidecars"]) for call in child.calls] == [True, False, False]
    assert [call["path_folder"] for call in child.calls] == ["Recording", None, None]
    assert [value.name for value in result.audio.sidecars] == ["folder.opf"]
    assert inspector.unchanged(
        mount,
        tuple(value.relative_path for value in tracks),
        result.content_digest,
        _MAXIMUM,
        result.audio.sidecars,
        result.audio.tracks,
        own_file_names=own,
    )


def test_the_item_wall_bounds_revalidation_as_well_as_inspection(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-digesting three hundred files is the work inspecting them was.

    Currentness runs on every publication, proposal, and provider retry, so an
    unbounded re-digest would reopen the cost the item budget exists to close.
    The refusal is the typed terminal that names the budget, not a media
    change nobody made.
    """
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", _RecordedChild())
    tracks = _tracks(mount, 3)
    result = IsolatedAudioInspector().inspect(
        mount, tracks, _MAXIMUM, association=_NO_TARGET
    )
    readings = iter((0.0, 0.0, MULTI_FILE_WALL_SECONDS + 1.0))

    with pytest.raises(AudioItemInspectionError) as raised:
        IsolatedAudioInspector(lambda: next(readings)).unchanged(
            mount,
            tuple(value.relative_path for value in tracks),
            result.content_digest,
            _MAXIMUM,
            (),
            result.audio.tracks,
        )

    assert raised.value.outcome is AudioInspectionOutcome.MULTI_FILE_TIME_EXCEEDED
    assert raised.value.track == 2


def test_revalidating_a_single_track_item_never_arms_the_item_clock(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One file was already bounded by the per-file wall F43 installed."""
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", _RecordedChild())
    tracks = _tracks(mount, 1)
    result = IsolatedAudioInspector().inspect(
        mount, tracks, _MAXIMUM, association=_NO_TARGET
    )
    readings = iter((0.0, 10_000.0, 10_000.0))

    assert IsolatedAudioInspector(lambda: next(readings)).unchanged(
        mount,
        (tracks[0].relative_path,),
        result.content_digest,
        _MAXIMUM,
        (),
        result.audio.tracks,
    )


@pytest.mark.parametrize(
    ("count", "removed", "ordinal"),
    ((3, "02.mp3", 2), (1, "01.mp3", None)),
    ids=("one-track-of-three", "the-only-track"),
)
def test_a_track_that_cannot_be_opened_names_the_ordinal_that_refused(
    mount: MediaMountConfiguration,
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    removed: str,
    ordinal: int | None,
) -> None:
    """ "The item is unreadable" is not actionable across three hundred files.

    The open and the digest are per-track work, so the ordinal is named where
    it is still known rather than at the item boundary, which has lost it.
    A one-file item has no ordinal to name.
    """
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", _RecordedChild())
    tracks = _tracks(mount, count)
    (Path(mount.container_path) / removed).unlink()

    with pytest.raises(AudioItemInspectionError) as raised:
        IsolatedAudioInspector().inspect(
            mount, tracks, _MAXIMUM, association=_NO_TARGET
        )

    assert raised.value.outcome is AudioInspectionOutcome.UNAVAILABLE_SOURCE
    assert raised.value.track == ordinal


def test_names_the_filesystem_states_reach_the_manifest_as_a_projection(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name no bounded value admits cost a whole 75-file item its evidence.

    Every track was digested and probed, and the item ended as an untyped
    internal failure because 71 of its names carried C1 controls. The manifest
    now carries the projection, so the item is published; the child is still
    handed the file's own name, because what it reads there is evidence about
    the file rather than a value the report retains.
    """
    child = _RecordedChild()
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", child)
    names = (
        f"01 {_MOJIBAKE_EN_DASH} Part.mp3",
        f"{_CONTROLS}.mp3",
        _CONTROLS,
    )
    tracks = tuple(
        _write(mount, name, f"track-{ordinal}".encode())
        for ordinal, name in enumerate(names, 1)
    )

    result = IsolatedAudioInspector().inspect(
        mount, tracks, _MAXIMUM, association=_NO_TARGET
    )

    assert [value.name for value in result.audio.tracks] == [
        f"01 {_PROJECTED_EN_DASH} Part.mp3",
        f"{_PROJECTED_CONTROLS}.mp3",
        "track-3",
    ]
    assert [call["path_file"] for call in child.calls] == list(names)
    assert result.audio.composition is AudioChapterComposition.PER_TRACK
    assert [value.title for value in result.audio.chapters] == [
        f"01 {_PROJECTED_EN_DASH} Part",
        None,
        None,
    ]


def test_a_single_file_item_publishes_its_projected_name_too(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The defect is a name, not a track count, so one file meets it as well."""
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", _RecordedChild())
    track = _write(mount, f"Only {_MOJIBAKE_EN_DASH} Recording.mp3", b"one")

    result = IsolatedAudioInspector().inspect(
        mount, (track,), _MAXIMUM, association=_NO_TARGET
    )

    assert result.audio.composition is AudioChapterComposition.SINGLE_FILE
    assert [value.name for value in result.audio.tracks] == [
        f"Only {_PROJECTED_EN_DASH} Recording.mp3"
    ]


def test_two_inspections_of_one_projected_set_compose_the_same_manifest(
    mount: MediaMountConfiguration, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A projection that varied would re-prepare the item on every pass."""
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", _RecordedChild())
    tracks = tuple(
        _write(mount, f"{ordinal:02d} {_MOJIBAKE_EN_DASH}.mp3", f"t{ordinal}".encode())
        for ordinal in (1, 2, 3)
    )
    inspector = IsolatedAudioInspector()

    first = inspector.inspect(mount, tracks, _MAXIMUM, association=_NO_TARGET)
    second = inspector.inspect(mount, tracks, _MAXIMUM, association=_NO_TARGET)

    assert canonical_json(
        [value.to_data() for value in first.audio.tracks]
    ) == canonical_json([value.to_data() for value in second.audio.tracks])
    assert first.content_digest == second.content_digest


@pytest.mark.parametrize(
    ("paths", "title", "expected"),
    (
        (
            ("03 - The Real Title (2019) [B0XXXXXXX] - Narrator Name/book.m4b",),
            "Another Real Title",
            (("path_leaf", "The Real Title"), ("title_tag", "Another Real Title")),
        ),
        (
            ("Author/The Real Title/book.m4b",),
            "the real title",
            (("path_leaf", "The Real Title"),),
        ),
        (
            ("The Real Title/01.mp3", "The Real Title/02.mp3"),
            "Chapter One Title",
            (("path_leaf", "The Real Title"),),
        ),
        (("book.m4b",), "Another Real Title", (("title_tag", "Another Real Title"),)),
        (("CD1/01.mp3", "CD2/01.mp3"), "Another Real Title", ()),
        (("\u202eevil Title/book.m4b",), "Bad\u200bTag", ()),
        (("(2019) [tag]/book.m4b",), None, ()),
    ),
    ids=(
        "leaf_then_tag",
        "closed_equal_tag",
        "multi_track_has_no_tag",
        "mount_root_has_no_leaf",
        "split_directories",
        "hostile_names",
        "decoration_only",
    ),
)
def test_the_parent_records_discovery_titles_from_the_leaf_and_a_lone_tag(
    mount: MediaMountConfiguration,
    monkeypatch: pytest.MonkeyPatch,
    paths: tuple[str, ...],
    title: str | None,
    expected: tuple[tuple[str, str], ...],
) -> None:
    child = _RecordedChild(title=title)
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", child)
    tracks = tuple(_write(mount, path, path.encode()) for path in paths)

    result = IsolatedAudioInspector().inspect(
        mount, tracks, _MAXIMUM, association=_NO_TARGET
    )

    assert expected == tuple(
        (value.basis, value.title) for value in result.audio.discovery_titles
    )
