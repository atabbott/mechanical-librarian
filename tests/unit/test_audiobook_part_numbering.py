"""An audiobook's part numbering is read from the numbers the service parsed.

Audiobookshelf sorts an item's files and then numbers them 1..n as `index`, so
`index` is the play position and can never show a missing or repeated part
(#1343). The numbers that can are the track and disc numbers it parsed from
each file's tags or name, chosen per set the way it chooses its own sort keys.
These read synthetic item payloads whose `index` runs 1..n through the real
item reader, then compose the files it read into the item's observations.
"""

from __future__ import annotations

import pytest

from mechanical_librarian.domain.audio_composition import compose_audio_inspections
from mechanical_librarian.domain.audio_inspection import AudioObservationKind
from tests.support.audiobookshelf_targets import (
    audiobook_snapshot as _audiobook_snapshot,
)
from tests.support.audiobookshelf_targets import synthetic_audio_file
from tests.support.inspected_tracks import _duration, _track

_GAP = AudioObservationKind.TRACK_SEQUENCE_GAP
_DISORDER = AudioObservationKind.TRACK_SEQUENCE_DISORDER

# (trackNumFromMeta, discNumFromMeta, trackNumFromFilename, discNumFromFilename,
# exclude) for each file, in the service's own list order.
_Part = tuple[int | None, int | None, int | None, int | None, bool]


def _part(
    track: int | None = None,
    disc: int | None = None,
    *,
    track_name: int | None = None,
    disc_name: int | None = None,
    exclude: bool = False,
) -> _Part:
    return (track, disc, track_name, disc_name, exclude)


def _records(parts: tuple[_Part, ...]) -> list[dict[str, object]]:
    return [
        {
            **synthetic_audio_file(f"part-{index}.m4b", inode=f"inode-{index}"),
            # The play position the service assigns after sorting: always 1..n.
            "index": index,
            "trackNumFromMeta": track,
            "discNumFromMeta": disc,
            "trackNumFromFilename": track_name,
            "discNumFromFilename": disc_name,
            **({"exclude": True} if exclude else {}),
        }
        for index, (track, disc, track_name, disc_name, exclude) in enumerate(parts, 1)
    ]


def _numbering_observations(
    parts: tuple[_Part, ...],
) -> dict[AudioObservationKind, tuple[int, ...]]:
    snapshot = _audiobook_snapshot({"audioFiles": _records(parts)})
    composed = compose_audio_inspections(
        tuple(
            _track(
                ordinal,
                (_duration(ordinal, 1_000),),
                sequence=value.sequence,
                disc=value.disc,
            )
            for ordinal, value in enumerate(snapshot.files, 1)
        )
    )
    return {
        value.kind: value.tracks
        for value in composed.observations
        if value.kind in {_GAP, _DISORDER}
    }


@pytest.mark.parametrize(
    ("parts", "expected"),
    (
        ((_part(1), _part(2), _part(4), _part(5)), {_GAP: (3,)}),
        ((_part(1), _part(2), _part(2), _part(3)), {_DISORDER: (3,)}),
        # The unnumbered file is a gap, and so is the first file after the
        # hole in the numbers that remain.
        ((_part(1), _part(), _part(3)), {_GAP: (2, 3)}),
        ((_part(1, 1), _part(2, 1), _part(1, 2), _part(2, 2)), {}),
        # A disc number that steps by two is not a disc key, so the set is one
        # group and the second disc's restart is out of order.
        ((_part(1, 1), _part(2, 1), _part(1, 3), _part(2, 3)), {_DISORDER: (3,)}),
        ((_part(1), _part(2), _part(2, exclude=True), _part(3)), {}),
        ((_part(), _part(), _part()), {}),
        (
            (
                _part(1, track_name=1),
                _part(1, track_name=2),
                _part(1, track_name=4),
            ),
            {_GAP: (3,)},
        ),
    ),
    ids=(
        "hole",
        "repeat",
        "partly-unnumbered",
        "two-discs",
        "disc-key-refused",
        "excluded-repeat",
        "none-numbered",
        "filename-has-more-distinct",
    ),
)
def test_the_parsed_part_numbers_are_judged_within_each_disc(
    parts: tuple[_Part, ...],
    expected: dict[AudioObservationKind, tuple[int, ...]],
) -> None:
    """Each case's `index` runs 1..n, so only the parsed numbers can say this."""
    assert _numbering_observations(parts) == expected
