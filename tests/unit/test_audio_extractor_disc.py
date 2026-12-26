"""The isolated audio extractor carries each track's disc into the manifest.

Audiobookshelf states a disc beside a track number for each file of a set split
over discs, and the currentness check compares both against what the report
published (#1343). A manifest that dropped the disc would hold none where the
service states one, so every such book would read as changed. This drives the
real ``IsolatedAudioInspector`` over files the real item reader described, with
only the isolated child replaced.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from mechanical_librarian.adapters.evidence_extractors import isolated_audio
from mechanical_librarian.adapters.evidence_extractors.isolated_audio import (
    IsolatedAudioInspector,
)
from mechanical_librarian.application.configuration import MediaMountConfiguration
from mechanical_librarian.domain.audio_inspection import (
    AudioEvidenceSurface,
    AudioInspection,
    AudioInspectionFact,
    AudioInspectionField,
    AudioInspectionOutcome,
)
from mechanical_librarian.domain.audio_sidecar_association import (
    AudioAssociationContext,
)
from mechanical_librarian.domain.identifiers import Fingerprint
from tests.support.audiobookshelf_targets import (
    audiobook_snapshot,
    synthetic_audio_file,
)


def _child(
    descriptor: int,
    expected_source: Fingerprint,
    limits: object,
    *,
    sidecars: tuple[object, ...] = (),
    path_file: str = "",
    path_folder: str | None = None,
    cancelled: Callable[[], bool] = lambda: False,
) -> AudioInspection:
    return AudioInspection(
        AudioInspectionOutcome.SUCCESS,
        expected_source,
        (
            AudioInspectionFact(
                AudioInspectionField.DURATION,
                expected_source,
                "1.000",
                "1.000",
                "1.000",
                AudioEvidenceSurface.CONTAINER_FORMAT,
            ),
        ),
    )


def test_each_manifest_track_carries_the_disc_the_service_stated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(isolated_audio, "run_audio_inspector_child", _child)
    mount = MediaMountConfiguration("audiobooks", str(tmp_path), "/library", True)
    parts = ((1, 1), (2, 1), (1, 2), (2, 2))
    names = [f"Book/part-{index}.m4b" for index in range(1, len(parts) + 1)]
    snapshot = audiobook_snapshot(
        {
            "audioFiles": [
                {
                    **synthetic_audio_file(name, inode=f"inode-{index}"),
                    "index": index,
                    "trackNumFromMeta": track,
                    "discNumFromMeta": disc,
                }
                for index, (name, (track, disc)) in enumerate(
                    zip(names, parts, strict=True), 1
                )
            ]
        }
    )
    assert [(value.sequence, value.disc) for value in snapshot.files] == list(parts)
    for value in snapshot.files:
        path = tmp_path / value.relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value.identity.encode())

    result = IsolatedAudioInspector().inspect(
        mount,
        snapshot.files,
        1_048_576,
        association=AudioAssociationContext(None, (), None),
    )

    assert [(value.sequence, value.disc) for value in result.audio.tracks] == list(
        parts
    )
