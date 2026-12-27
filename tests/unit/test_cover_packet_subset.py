"""A packet narrowed to the pictures with no kept observation is admitted.

The validator recomputes the candidates' order, so the narrowed packet takes
that order again rather than the full packet's; it keeps only its own
candidates' duplicate omissions (#2277, ADR-0112).
"""

from __future__ import annotations

import hashlib
import json

import pytest

from mechanical_librarian.application.cover_packet_semantics import (
    bind_cover_packet,
    canonical_packet_json,
    read_cover_packet_document,
    subset_cover_packet,
)
from mechanical_librarian.application.cover_packets import prepare_cover_packet
from tests.support.cover_packet_cases import _report
from tests.support.cover_producers import _preview, _source


def _gallery(
    others: tuple[int, ...],
) -> tuple[str, tuple[tuple[str, str, bytes], ...]]:
    """The current cover, the `others` pictures (odd from Hardcover, even
    from Open Library), and an embedded copy of the first of them."""
    payloads = {index: _preview(index) for index in (0, *others)}
    sources = [_source(0, payloads[0], incumbent=True)]
    sources.extend(_source(index, payloads[index]) for index in others)
    sources.append(_source(99, payloads[others[0]], embedded=True))
    by_artifact = {
        source.artifact.artifact_id: payloads[others[0] if index == 99 else index]
        for index, source in zip((0, *others, 99), sources, strict=True)
        if source.artifact is not None
    }
    packet = prepare_cover_packet(
        _report(tuple(sources)).to_json(),
        lambda artifact, _variant: by_artifact[artifact],
    )
    return packet.document, tuple(
        (value.reference, value.digest, value.payload) for value in packet.images
    )


def _naive(document: str, kept: frozenset[str]) -> str:
    """The packet filtered to `kept` in the full packet's order."""
    value = json.loads(document)
    candidates = [
        candidate
        for candidate in value["candidates"]
        if candidate["transport_sha256"] in kept
    ]
    references = {candidate["reference"] for candidate in candidates}
    body = {
        "candidates": candidates,
        "omissions": [
            omission
            for omission in value["omissions"]
            if omission["reason"] == "duplicate_preview"
            and omission["retained_reference"] in references
        ],
        "schema_version": value["schema_version"],
    }
    return canonical_packet_json(
        {
            **body,
            "packet_reference": "cover_packet_"
            + hashlib.sha256(canonical_packet_json(body).encode()).hexdigest(),
        }
    )


@pytest.mark.parametrize(
    ("position", "full_order_admitted"),
    ((0, True), (1, False), (2, False), (3, False), (4, True), (5, True)),
    ids=(
        "first",
        "second",
        "third",
        "fourth",
        "fifth",
        "sixth",
    ),
)
def test_a_narrowed_packet_is_reordered_and_bound(
    position: int, full_order_admitted: bool
) -> None:
    document, images = _gallery((1, 2, 3, 4, 5))
    full = json.loads(document)["candidates"]
    dropped = images[position][1]
    kept = frozenset(digest for _r, digest, _p in images if digest != dropped)
    subset = subset_cover_packet(document, images, kept)
    bind_cover_packet(subset.document, subset.images)
    candidates = json.loads(subset.document)["candidates"]
    # The same candidates, each unchanged.
    assert sorted(candidates, key=lambda value: value["reference"]) == sorted(
        (value for value in full if value["transport_sha256"] != dropped),
        key=lambda value: value["reference"],
    )
    assert [value[1] for value in subset.images] == [
        value["transport_sha256"] for value in candidates
    ]
    # Negative control: where the validator's order for the remaining pictures
    # is not the full packet's, the packet left in that order is refused.
    naive = _naive(document, kept)
    if full_order_admitted:
        read_cover_packet_document(naive)
        assert subset.document == naive
    else:
        with pytest.raises(ValueError):
            read_cover_packet_document(naive)
        assert subset.document != naive


def test_a_narrowed_full_gallery_drops_its_shortlist_and_keeps_its_duplicates() -> None:
    document, images = _gallery((1, 3, 5, 7, 9, 11, 13, 15, 2, 4, 6, 8))
    full = json.loads(document)
    assert len(images) == 12
    assert {value["reason"] for value in full["omissions"]} == {
        "duplicate_preview",
        "shortlist_limit",
    }
    kept = frozenset(digest for _r, digest, _p in images[2:])
    subset = subset_cover_packet(document, images, kept)
    value = json.loads(subset.document)
    assert len(subset.images) == 10
    assert [omission["reason"] for omission in value["omissions"]] == [
        "duplicate_preview"
    ]


def test_a_narrowed_packet_without_the_duplicated_picture_has_no_omissions() -> None:
    document, images = _gallery((1, 2, 3))
    duplicated = next(
        candidate["transport_sha256"]
        for candidate in json.loads(document)["candidates"]
        if len(candidate["source_bindings"]) == 2
    )
    kept = frozenset(digest for _r, digest, _p in images if digest != duplicated)
    assert (
        json.loads(subset_cover_packet(document, images, kept).document)["omissions"]
        == []
    )


def test_a_narrowed_packet_refuses_a_picture_it_does_not_hold() -> None:
    document, images = _gallery((1, 2))
    with pytest.raises(ValueError):
        subset_cover_packet(document, images, frozenset())
