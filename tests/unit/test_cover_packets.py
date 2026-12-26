from __future__ import annotations

import hashlib
import io
import json
import re
import struct
import sys
import zlib
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest import mock

import pytest
from PIL import Image, ImageCms

from mechanical_librarian.application.cover_policy import (
    SCHEMA_VERSION as COVER_POLICY_REPORT_SCHEMA,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
    CoverContext,
    CoverContextField,
    CoverDesignation,
    CoverFinalHost,
    CoverProvenance,
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
    cover_source_id,
)
from mechanical_librarian.domain.cover_rules import (
    COLOUR_BINS,
    LAYOUT_VALUES,
    CoverMeasures,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    Comparison,
    FieldState,
    FileFacts,
    IdentifierRelation,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderEvidenceKind,
    ProviderLaneCandidate,
    ProviderLaneObservation,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    TargetSeries,
    default_target_fields,
    provider_lane_candidate_reference,
)
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.audiobook_reports import asserted_asin_report
from tests.support.cover_producers import _preview, _source
from tests.support.cover_reviewer_results import _observer_result

ROOT = Path(__file__).parents[2]
sys.path.insert(0, str(ROOT / "workbench"))

from mechanical_librarian_workbench import (  # type: ignore[import-not-found]  # noqa: E402  # reason: the workbench package is added to sys.path at import time above; the gate's mypy_path covers src/ only.
    CoverIdentityRequest,
    WorkbenchContext,
    WorkbenchFailure,
    WorkbenchOperations,
    execute,
)

from mechanical_librarian.application import (  # noqa: E402
    cover_identity,
)
from mechanical_librarian.application import (  # noqa: E402
    cover_packets as packet_builder,
)
from mechanical_librarian.application.contained_reviewer_contract import (  # noqa: E402
    ContainedReviewRequest,
    admit_cover_review_request,
    canonical_json,
)
from mechanical_librarian.application.cover_identity import (  # noqa: E402
    _CLASSIFIER_REFERENCE,
    SCHEMA_VERSION,
    _preview_reference,
    classify_cover_identity,
)
from mechanical_librarian.application.cover_observation import (  # noqa: E402
    INSTRUCTION,
    LEGACY_INSTRUCTION_SHA256,
    LEGACY_OUTPUT_SCHEMA_VERSION,
    LEGACY_TAXONOMY,
    LEGACY_TAXONOMY_REFERENCE,
    PREVIOUS_INSTRUCTION_SHA256,
    PREVIOUS_SCHEMA_VERSION,
    RETAINED_V3_INSTRUCTION_SHA256,
    TAXONOMY,
    TAXONOMY_DOCUMENT,
    TAXONOMY_REFERENCE,
    _observer_reference,
    _output_schema,
    observe_cover_packet,
)
from mechanical_librarian.application.cover_observation import (  # noqa: E402
    SCHEMA_VERSION as OBSERVATION_SCHEMA_VERSION,
)
from mechanical_librarian.application.cover_packets import (  # noqa: E402
    MAX_COVER_PREVIEWS,
    PreparedCoverPacket,
    _Candidate,
    cover_source_reference,
    prepare_cover_packet,
)
from mechanical_librarian.application.cover_policy import (  # noqa: E402
    CoverPolicy,
    _observation_rows,
    adjudicate_cover_policy,
)


def _animated_preview() -> bytes:
    output = io.BytesIO()
    first = Image.new("RGBA", (4, 4), (20, 40, 60, 255))
    second = Image.new("RGBA", (4, 4), (80, 100, 120, 255))
    first.save(
        output,
        "PNG",
        save_all=True,
        append_images=[second],
        duration=100,
        loop=0,
    )
    payload = output.getvalue()
    with Image.open(io.BytesIO(payload)) as image:
        if image.n_frames != 2:
            raise AssertionError("animated PNG construction failed")
    return payload


def _report(sources: tuple[CoverSource, ...]) -> MetadataReport:
    return MetadataReport.create(
        target=TargetFacts(
            "synthetic", "books", "item", default_target_fields("Synthetic title")
        ),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(),
        local_reasons=("no_opening_claims",),
        providers=(),
        cover_sources=tuple(sorted(sources, key=lambda value: value.source_id)),
    )


def _packet_case(
    count: int = 2,
) -> tuple[PreparedCoverPacket, tuple[tuple[str, str, bytes], ...]]:
    payloads = tuple(_preview(index) for index in range(1, count + 1))
    sources = tuple(
        _source(index, payload) for index, payload in enumerate(payloads, 1)
    )
    report = _report(sources)
    by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(sources, payloads, strict=True)
        if source.artifact is not None
    }
    packet = prepare_cover_packet(
        report.to_json(), lambda artifact, _variant: by_artifact[artifact]
    )
    images = tuple(
        (value.reference, value.digest, value.payload) for value in packet.images
    )
    return packet, images


def _classify_identity(
    report_document: str,
    packet_document: str,
    images: tuple[tuple[str, str, bytes], ...],
    read_preview,
):
    return classify_cover_identity(
        report_document,
        packet_document,
        images,
        read_preview=read_preview,
        work_identity_level=WorkIdentityLevel.IDENTIFIER,
    )


def _rebind_packet(value: dict[str, object]) -> str:
    body = {
        "candidates": value["candidates"],
        "omissions": value["omissions"],
        "schema_version": value["schema_version"],
    }
    value["packet_reference"] = (
        "cover_packet_"
        + hashlib.sha256(
            json.dumps(
                body, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            ).encode()
        ).hexdigest()
    )
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _expanded_packet(packet: str, count: int, *, size: int | None = None):
    value = json.loads(packet)
    template = value["candidates"][0]
    candidates = []
    images = []
    for index in range(1, count + 1):
        payload = _preview(index, size=size)
        source_digest = hashlib.sha256(payload).hexdigest()
        normalized = packet_builder.normalize_cover_preview(
            payload, source_sha256=source_digest
        )
        reference = "cover_ref_" + f"{index:064x}"
        source_bindings = [
            {
                "preview_sha256": source_digest,
                "reference": reference,
            }
        ]
        transport_reference = packet_builder.cover_transport_reference(
            reference, source_bindings, normalized.digest
        )
        candidate = json.loads(json.dumps(template))
        candidate.update(
            {
                "incumbent": False,
                "preview_bytes": len(normalized.payload),
                "preview_sha256": source_digest,
                "reference": reference,
                "source_bindings": source_bindings,
                "transport_reference": transport_reference,
                "transport_sha256": normalized.digest,
            }
        )
        candidates.append(candidate)
        images.append((transport_reference, normalized.digest, normalized.payload))
    value["candidates"] = candidates
    value["omissions"] = []
    return _rebind_packet(value), tuple(images)


def _group_candidate(
    index: int,
    *,
    size: int | None = None,
    duplicates: int = 1,
    width: int = 1000,
    height: int = 1000,
    preview_width: int = 1,
    preview_height: int = 1,
):
    source_payload = _preview(
        index, size=size, width=preview_width, height=preview_height
    )
    first = _source(index, source_payload, embedded=True)
    source_digest = hashlib.sha256(source_payload).hexdigest()
    payload = source_payload
    if size is None:
        payload = packet_builder.normalize_cover_preview(
            source_payload, source_sha256=source_digest
        ).payload
    sources = [first]
    references = ["cover_ref_" + f"{index * 10:064x}"]
    for member in range(1, duplicates):
        sources.append(
            CoverSource(
                cover_source_id(CoverSourceKind.EPUB, f"group-{index}-member-{member}"),
                CoverSourceKind.EPUB,
                CoverSourceState.RETRIEVED,
                first.artifact,
            )
        )
        references.append("cover_ref_" + f"{index * 10 + member:064x}")
    return packet_builder._Candidate(
        reference=references[0],
        digest=hashlib.sha256(payload).hexdigest(),
        source_digest=source_digest,
        payload=payload,
        width=width,
        height=height,
        preview_width=preview_width,
        preview_height=preview_height,
        incumbent=False,
        sources=sources,
        references=references,
    )


def _admit_produced(packet) -> object:
    return admit_cover_review_request(
        "Inspect.",
        packet.document,
        '{"additionalProperties":false,"properties":{},"type":"object"}',
        tuple(
            (value.reference, value.digest, value.payload) for value in packet.images
        ),
    )


def test_normalized_transport_has_platform_independent_exact_bytes() -> None:
    source = io.BytesIO()
    Image.new("RGBA", (1, 1), (1, 2, 3, 4)).save(source, "PNG")
    source_payload = source.getvalue()

    normalized = packet_builder.normalize_cover_preview(
        source_payload,
        source_sha256=hashlib.sha256(source_payload).hexdigest(),
    )

    expected = bytes.fromhex(
        "89504e470d0a1a0a0000000d494844520000000100000001"
        "08060000001f15c48900000010494441547801010500faff"
        "00010203040019000bb9b0e3eb0000000049454e44ae426082"
    )
    assert normalized.payload == expected
    assert (
        normalized.digest
        == "ade26d473c75b874b4db5ffbf620097659fce1ceae14797efe22dc2e3729e829"
    )
    assert (normalized.width, normalized.height) == (1, 1)
    with Image.open(io.BytesIO(normalized.payload)) as decoded:
        assert decoded.tobytes() == b"\x01\x02\x03\x04"


def test_normalized_transport_uses_fixed_stored_blocks_across_rows() -> None:
    source = io.BytesIO()
    Image.new("RGBA", (100, 200), (5, 10, 15, 20)).save(source, "PNG")
    source_payload = source.getvalue()

    normalized = packet_builder.normalize_cover_preview(
        source_payload,
        source_sha256=hashlib.sha256(source_payload).hexdigest(),
    )

    assert len(normalized.payload) == 80_273
    assert (
        normalized.digest
        == "6edd73f4fa023d64ab145abb3b0170c49f08db1d7ee18aefcfa7d40d8401e928"
    )
    idat_length = struct.unpack(">I", normalized.payload[33:37])[0]
    assert normalized.payload[37:41] == b"IDAT"
    compressed = normalized.payload[41 : 41 + idat_length]
    assert compressed[:7] == b"\x78\x01\x00\xff\xff\x00\x00"
    assert compressed[2 + 5 + 65_535 : 2 + 5 + 65_535 + 5] == b"\x01\x49\x39\xb6\xc6"
    scanlines = zlib.decompress(compressed)
    assert len(scanlines) == 80_200
    for offset in range(0, len(scanlines), 401):
        assert scanlines[offset] == 0
        assert scanlines[offset + 1 : offset + 401] == bytes((5, 10, 15, 20)) * 100

    largest_source = io.BytesIO()
    Image.new("RGBA", (320, 480), (5, 10, 15, 20)).save(largest_source, "PNG")
    largest_payload = largest_source.getvalue()
    largest = packet_builder.normalize_cover_preview(
        largest_payload,
        source_sha256=hashlib.sha256(largest_payload).hexdigest(),
    )
    assert len(largest.payload) == 614_993
    assert (
        len(largest.payload) * MAX_COVER_PREVIEWS
        <= packet_builder.MAX_COVER_PACKET_BYTES
    )


def test_iccp_preview_is_normalized_for_transport() -> None:
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    source_payload = _preview(17, width=7, height=9, icc_profile=profile)
    source = _source(17, source_payload)
    assert source.artifact is not None

    packet = prepare_cover_packet(
        _report((source,)).to_json(),
        lambda _artifact, _variant: source_payload,
    )

    candidate = json.loads(packet.document)["candidates"][0]
    image = packet.images[0]
    assert candidate["preview_sha256"] == source.artifact.preview_digest
    assert candidate["transport_sha256"] == image.digest
    assert candidate["transport_reference"] == image.reference
    assert image.payload != source_payload
    with (
        Image.open(io.BytesIO(source_payload)) as original,
        Image.open(io.BytesIO(image.payload)) as normalized,
    ):
        assert normalized.mode == "RGBA"
        assert normalized.size == original.size
        assert normalized.tobytes() == original.tobytes()

    chunk_types: list[bytes] = []
    offset = 8
    while offset < len(image.payload):
        length = struct.unpack(">I", image.payload[offset : offset + 4])[0]
        chunk_types.append(image.payload[offset + 4 : offset + 8])
        offset += 12 + length
    assert chunk_types == [b"IHDR", b"IDAT", b"IEND"]
    _admit_produced(packet)

    repeated = prepare_cover_packet(
        _report((source,)).to_json(),
        lambda _artifact, _variant: source_payload,
    )
    assert repeated.document == packet.document
    assert repeated.images == packet.images


def test_normalized_transport_rejects_binding_and_source_substitution() -> None:
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    first_payload = _preview(21, width=5, height=6, icc_profile=profile)
    second_payload = _preview(22, width=5, height=6, icc_profile=profile)
    first_source = _source(21, first_payload)
    second_source = _source(22, second_payload)
    first_report = _report((first_source,))
    packet = prepare_cover_packet(first_report.to_json(), lambda *_: first_payload)
    schema = '{"additionalProperties":false,"properties":{},"type":"object"}'
    images = tuple(
        (value.reference, value.digest, value.payload) for value in packet.images
    )

    changed = json.loads(packet.document)
    changed["candidates"][0]["source_bindings"][0]["preview_sha256"] = hashlib.sha256(
        second_payload
    ).hexdigest()
    with pytest.raises(Exception, match="response_format"):
        admit_cover_review_request("Inspect.", _rebind_packet(changed), schema, images)

    foreign = bytearray(images[0][2])
    foreign[-13] ^= 1
    with pytest.raises(Exception, match="response_format"):
        admit_cover_review_request(
            "Inspect.",
            packet.document,
            schema,
            ((images[0][0], images[0][1], bytes(foreign)),),
        )

    with pytest.raises(ValueError, match="report binding"):
        classify_cover_identity(
            _report((second_source,)).to_json(),
            packet.document,
            images,
            read_preview=lambda *_: second_payload,
            work_identity_level=WorkIdentityLevel.IDENTIFIER,
        )


@pytest.fixture(scope="module")
def hostile_source_payloads() -> dict[str, bytes]:
    """One hostile source payload per malformed PNG shape, keyed by shape."""

    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    valid = _preview(25, width=4, height=4, icc_profile=profile)
    return {
        "animated": _animated_preview(),
        "trailing": valid + b"trailing",
        "wrong_mode": _preview(25, width=4, height=4, mode="RGB", icc_profile=profile),
        "oversized_dimensions": _preview(25, width=321, height=1, icc_profile=profile),
        "corrupt_crc": valid[:29] + bytes([valid[29] ^ 1]) + valid[30:],
    }


@pytest.mark.parametrize(
    "shape",
    ("animated", "trailing", "wrong_mode", "oversized_dimensions", "corrupt_crc"),
)
def test_normalization_fails_closed_on_hostile_source_shapes(
    hostile_source_payloads: dict[str, bytes], shape: str
) -> None:
    payload = hostile_source_payloads[shape]
    source = _source(25, payload)
    with pytest.raises(ValueError, match="normalization failed"):
        prepare_cover_packet(_report((source,)).to_json(), lambda *_: payload)


def test_only_cover_entry_accepts_exact_packet_bound_images() -> None:
    packet, exact = _packet_case()

    admitted = admit_cover_review_request(
        "Inspect.",
        packet.document,
        '{"additionalProperties":false,"properties":{},"type":"object"}',
        exact,
    )
    assert [(value.reference, value.digest) for value in admitted.images] == [
        (value.reference, value.digest) for value in packet.images
    ]


@pytest.mark.parametrize(
    "mismatch",
    (
        lambda exact: exact[:-1],
        lambda exact: tuple(reversed(exact)),
        lambda exact: ((exact[0][0], exact[1][1], exact[0][2]), exact[1]),
        lambda exact: (
            exact
            + (
                (
                    "cover_ref_" + "f" * 64,
                    hashlib.sha256(_preview(3)).hexdigest(),
                    _preview(3),
                ),
            )
        ),
    ),
    ids=("dropped", "reordered", "swapped_digest", "appended"),
)
def test_only_cover_entry_rejects_images_unbound_to_the_packet(mismatch) -> None:
    packet, exact = _packet_case()

    with pytest.raises(Exception, match="response_format"):
        admit_cover_review_request(
            "instruction", packet.document, "{}", mismatch(exact)
        )


@pytest.fixture(scope="module")
def exact_preview_packet() -> tuple[
    PreparedCoverPacket, tuple[tuple[str, str, bytes], ...]
]:
    """One single-candidate cover packet and its exactly bound transport image."""

    return _packet_case(1)


@pytest.fixture(scope="module")
def malformed_preview_bindings(
    exact_preview_packet: tuple[
        PreparedCoverPacket, tuple[tuple[str, str, bytes], ...]
    ],
) -> dict[str, tuple[str, tuple[tuple[str, str, bytes], ...]]]:
    """A rebound `(document, images)` pair per malformed preview case name."""

    packet, packet_images = exact_preview_packet
    original = json.loads(packet.document)
    reference = original["candidates"][0]["reference"]
    valid = packet_images[0][2]

    def bound(
        payload: bytes, *, preview_width: int = 1, preview_height: int = 1
    ) -> tuple[str, tuple[tuple[str, str, bytes], ...]]:
        value = json.loads(json.dumps(original))
        digest = hashlib.sha256(payload).hexdigest()
        source_bindings = value["candidates"][0]["source_bindings"]
        transport_reference = packet_builder.cover_transport_reference(
            reference, source_bindings, digest
        )
        value["candidates"][0].update(
            {
                "preview_bytes": len(payload),
                "preview_height": preview_height,
                "preview_width": preview_width,
                "transport_reference": transport_reference,
                "transport_sha256": digest,
            }
        )
        return _rebind_packet(value), ((transport_reference, digest, payload),)

    def corrupt_idat(payload: bytes) -> bytes:
        changed = bytearray(payload)
        offset = 8
        while offset < len(changed):
            length = struct.unpack(">I", changed[offset : offset + 4])[0]
            chunk_type = bytes(changed[offset + 4 : offset + 8])
            data_start = offset + 8
            data_end = data_start + length
            if chunk_type == b"IDAT":
                changed[data_start] ^= 0xFF
                changed[data_end : data_end + 4] = struct.pack(
                    ">I", zlib.crc32(chunk_type + changed[data_start:data_end])
                )
                return bytes(changed)
            offset = data_end + 4
        raise AssertionError("test PNG has no IDAT")

    def oversized_header(payload: bytes) -> bytes:
        changed = bytearray(payload)
        changed[16:20] = struct.pack(">I", 321)
        changed[29:33] = struct.pack(">I", zlib.crc32(changed[12:29]))
        return bytes(changed)

    def chunks(payload: bytes) -> list[tuple[bytes, bytes]]:
        values: list[tuple[bytes, bytes]] = []
        offset = 8
        while offset < len(payload):
            length = struct.unpack(">I", payload[offset : offset + 4])[0]
            chunk_type = payload[offset + 4 : offset + 8]
            data_start = offset + 8
            data_end = data_start + length
            values.append((chunk_type, payload[data_start:data_end]))
            offset = data_end + 4
        return values

    def render(values: list[tuple[bytes, bytes]]) -> bytes:
        result = bytearray(b"\x89PNG\r\n\x1a\n")
        for chunk_type, data in values:
            result.extend(struct.pack(">I", len(data)))
            result.extend(chunk_type)
            result.extend(data)
            result.extend(struct.pack(">I", zlib.crc32(chunk_type + data)))
        return bytes(result)

    canonical_chunks = chunks(valid)
    idat_index = next(
        index for index, value in enumerate(canonical_chunks) if value[0] == b"IDAT"
    )
    idat_data = canonical_chunks[idat_index][1]
    split = max(1, len(idat_data) // 2)
    nonconsecutive_idat = render(
        [
            *canonical_chunks[:idat_index],
            (b"IDAT", idat_data[:split]),
            (b"vpAg", b"bounded"),
            (b"IDAT", idat_data[split:]),
            *canonical_chunks[idat_index + 1 :],
        ]
    )
    consecutive_idat = render(
        [
            *canonical_chunks[:idat_index],
            (b"IDAT", idat_data[:split]),
            (b"IDAT", idat_data[split:]),
            *canonical_chunks[idat_index + 1 :],
        ]
    )
    trailing_idat_stream = render(
        [
            *canonical_chunks[:idat_index],
            (b"IDAT", idat_data + b"trailing"),
            *canonical_chunks[idat_index + 1 :],
        ]
    )
    concatenated_idat_streams = render(
        [
            *canonical_chunks[:idat_index],
            (b"IDAT", idat_data + idat_data),
            *canonical_chunks[idat_index + 1 :],
        ]
    )
    plte = (b"PLTE", b"\x00\x00\x00")
    plte_after_idat = render([*canonical_chunks[:-1], plte, canonical_chunks[-1]])
    duplicate_plte = render(
        [
            *canonical_chunks[:idat_index],
            plte,
            plte,
            *canonical_chunks[idat_index:],
        ]
    )
    lowercase_reserved = render(
        [
            *canonical_chunks[:idat_index],
            (b"vpag", b"bounded"),
            *canonical_chunks[idat_index:],
        ]
    )
    unknown_critical = render(
        [
            *canonical_chunks[:idat_index],
            (b"ABCD", b"bounded"),
            *canonical_chunks[idat_index:],
        ]
    )
    ihdr_not_first = render([(b"vpAg", b"bounded"), *canonical_chunks])
    duplicate_ihdr = render(
        [
            canonical_chunks[0],
            canonical_chunks[0],
            *canonical_chunks[1:],
        ]
    )
    iend_before_data = render(
        [
            canonical_chunks[0],
            canonical_chunks[-1],
            *canonical_chunks[1:-1],
        ]
    )
    trns_before_idat = render(
        [
            *canonical_chunks[:idat_index],
            (b"tRNS", b"\x00"),
            *canonical_chunks[idat_index:],
        ]
    )
    gamma_after_idat = render(
        [
            *canonical_chunks[:-1],
            (b"gAMA", struct.pack(">I", 45_455)),
            canonical_chunks[-1],
        ]
    )

    icc_profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    valid_icc = _preview(1, icc_profile=icc_profile)

    malformed = {
        "animated": _animated_preview(),
        "forged_signature": b"\x89PNG\r\n\x1a\nforged",
        "truncated": valid[:-4],
        "corrupt_crc": valid[:29] + bytes([valid[29] ^ 1]) + valid[30:],
        "trailing_bytes": valid + b"trailing",
        "wrong_mode": _preview(1, mode="RGB"),
        "decompression_failure": corrupt_idat(valid),
        "decompression_bomb_dimensions": oversized_header(valid),
        "nonconsecutive_idat": nonconsecutive_idat,
        "trailing_idat_stream": trailing_idat_stream,
        "concatenated_idat_streams": concatenated_idat_streams,
        "plte_after_idat": plte_after_idat,
        "duplicate_plte": duplicate_plte,
        "lowercase_reserved_bit": lowercase_reserved,
        "unknown_critical_chunk": unknown_critical,
        "ihdr_not_first": ihdr_not_first,
        "duplicate_ihdr": duplicate_ihdr,
        "iend_before_idat": iend_before_data,
        "trns_before_idat": trns_before_idat,
        "gamma_after_idat": gamma_after_idat,
        "icc_profile": valid_icc,
        "consecutive_idat": consecutive_idat,
    }
    bindings = {name: bound(payload) for name, payload in malformed.items()}
    bindings["declared_preview_width"] = bound(valid, preview_width=2)
    return bindings


@pytest.mark.parametrize(
    "case",
    (
        "animated",
        "forged_signature",
        "truncated",
        "corrupt_crc",
        "trailing_bytes",
        "wrong_mode",
        "decompression_failure",
        "decompression_bomb_dimensions",
        "nonconsecutive_idat",
        "trailing_idat_stream",
        "concatenated_idat_streams",
        "plte_after_idat",
        "duplicate_plte",
        "lowercase_reserved_bit",
        "unknown_critical_chunk",
        "ihdr_not_first",
        "duplicate_ihdr",
        "iend_before_idat",
        "trns_before_idat",
        "gamma_after_idat",
        "icc_profile",
        "consecutive_idat",
        "declared_preview_width",
    ),
)
def test_admission_rejects_every_malformed_rgba_png_preview(
    malformed_preview_bindings: dict[
        str, tuple[str, tuple[tuple[str, str, bytes], ...]]
    ],
    case: str,
) -> None:
    document, images = malformed_preview_bindings[case]
    schema = '{"additionalProperties":false,"properties":{},"type":"object"}'
    with pytest.raises(Exception, match="response_format"):
        admit_cover_review_request("Inspect.", document, schema, images)


def test_admission_fully_decodes_exact_rgba_png_preview(
    exact_preview_packet: tuple[
        PreparedCoverPacket, tuple[tuple[str, str, bytes], ...]
    ],
) -> None:
    packet, _packet_images = exact_preview_packet
    admitted_document = json.loads(packet.document)
    assert (
        admitted_document["candidates"][0]["width"],
        admitted_document["candidates"][0]["height"],
    ) == (301, 451)
    assert (
        admitted_document["candidates"][0]["preview_width"],
        admitted_document["candidates"][0]["preview_height"],
    ) == (1, 1)


def test_original_dimensions_retain_technical_quality_order() -> None:
    packet = packet_builder._finalize_cover_packet(
        [
            _group_candidate(1, width=100, height=100),
            _group_candidate(2, width=1000, height=1000),
        ],
        [],
    )
    admitted = _admit_produced(packet)
    document = json.loads(packet.document)

    assert [(value["width"], value["height"]) for value in document["candidates"]] == [
        (1000, 1000),
        (100, 100),
    ]
    assert [
        (value["preview_width"], value["preview_height"])
        for value in document["candidates"]
    ] == [(1, 1), (1, 1)]
    assert len(admitted.images) == 2


def test_duplicate_group_aggregates_best_original_dimensions_canonically() -> None:
    duplicate_payload = _preview(31)
    other_payload = _preview(32)

    def embedded(
        token: str,
        kind: CoverSourceKind,
        payload: bytes,
        width: int,
        height: int,
    ) -> CoverSource:
        artifact = CoverArtifact.create(
            ("original-" + token).encode(), payload, "image/png", width, height
        )
        return CoverSource(
            cover_source_id(kind, token),
            kind,
            CoverSourceState.RETRIEVED,
            artifact,
            provenance=CoverProvenance(
                kind.value,
                CoverDesignation.WORK,
                "work-" + token,
            ),
            final_host=(
                CoverFinalHost.US_ARCHIVE
                if kind is CoverSourceKind.OPEN_LIBRARY
                else None
            ),
        )

    low = embedded(
        "duplicate-low",
        CoverSourceKind.HARDCOVER,
        duplicate_payload,
        600,
        900,
    )
    high = embedded(
        "duplicate-high",
        CoverSourceKind.OPEN_LIBRARY,
        duplicate_payload,
        2000,
        3000,
    )
    other = embedded(
        "separate",
        CoverSourceKind.HARDCOVER,
        other_payload,
        1500,
        3000,
    )
    by_artifact = {
        low.artifact.artifact_id: duplicate_payload,  # type: ignore[union-attr]
        high.artifact.artifact_id: duplicate_payload,  # type: ignore[union-attr]
        other.artifact.artifact_id: other_payload,  # type: ignore[union-attr]
    }
    documents = []
    for sources in ((low, high, other), (other, high, low), (high, low, other)):
        packet = prepare_cover_packet(
            _report(sources).to_json(),
            lambda artifact, _variant: by_artifact[artifact],
        )
        _admit_produced(packet)
        documents.append(packet.document)
    assert documents == [documents[0]] * 3

    document = json.loads(documents[0])
    assert (
        document["candidates"][0]["width"],
        document["candidates"][0]["height"],
    ) == (2000, 3000)
    assert (
        document["candidates"][1]["width"],
        document["candidates"][1]["height"],
    ) == (1500, 3000)


def test_incumbent_duplicate_keeps_abs_artifact_in_either_source_order() -> None:
    duplicate_payload = _preview(33)
    alternative_payload = _preview(34)

    def source(
        token: str,
        kind: CoverSourceKind,
        payload: bytes,
        width: int,
        height: int,
    ) -> CoverSource:
        artifact = CoverArtifact.create(
            ("original-" + token).encode(), payload, "image/png", width, height
        )
        return CoverSource(
            cover_source_id(kind, token),
            kind,
            CoverSourceState.RETRIEVED,
            artifact,
            provenance=(
                None
                if kind is CoverSourceKind.ABS
                else CoverProvenance(
                    kind.value,
                    CoverDesignation.WORK,
                    "work-" + token,
                )
            ),
            final_host=(
                CoverFinalHost.US_ARCHIVE
                if kind is CoverSourceKind.OPEN_LIBRARY
                else None
            ),
        )

    incumbent = source("incumbent", CoverSourceKind.ABS, duplicate_payload, 300, 450)
    duplicate = source(
        "duplicate", CoverSourceKind.OPEN_LIBRARY, duplicate_payload, 2000, 3000
    )
    alternative = source(
        "alternative", CoverSourceKind.HARDCOVER, alternative_payload, 1000, 1500
    )
    assert incumbent.artifact is not None
    by_artifact = {
        candidate.artifact.artifact_id: payload
        for candidate, payload in (
            (incumbent, duplicate_payload),
            (duplicate, duplicate_payload),
            (alternative, alternative_payload),
        )
        if candidate.artifact is not None
    }

    documents = []
    for sources in (
        (incumbent, duplicate, alternative),
        (duplicate, incumbent, alternative),
    ):
        packet = prepare_cover_packet(
            _report(sources).to_json(),
            lambda artifact, _variant: by_artifact[artifact],
        )
        _admit_produced(packet)
        documents.append(json.loads(packet.document))

    assert documents == [documents[0]] * 2
    candidates = documents[0]["candidates"]
    incumbent_candidate = next(value for value in candidates if value["incumbent"])
    alternative_candidate = next(
        value for value in candidates if not value["incumbent"]
    )
    assert (
        incumbent_candidate["reference"],
        incumbent_candidate["preview_sha256"],
        incumbent_candidate["width"],
        incumbent_candidate["height"],
    ) == (
        packet_builder.cover_source_reference(
            _report((incumbent, duplicate, alternative)).report_id,
            incumbent.source_id,
        ),
        incumbent.artifact.preview_digest,
        300,
        450,
    )
    assert (alternative_candidate["width"], alternative_candidate["height"]) == (
        1000,
        1500,
    )


def test_digest_group_counts_every_source_kind_for_diversity() -> None:
    def candidate(
        index: int,
        members: tuple[tuple[CoverSourceKind, CoverDesignation | None], ...],
    ) -> packet_builder._Candidate:
        source_payload = _preview(index)
        source_digest = hashlib.sha256(source_payload).hexdigest()
        payload = packet_builder.normalize_cover_preview(
            source_payload, source_sha256=source_digest
        ).payload
        artifact = CoverArtifact.create(
            f"diversity-original-{index}".encode(),
            source_payload,
            "image/png",
            1000,
            1000,
        )
        sources: list[CoverSource] = []
        references: list[str] = []
        for member, (kind, designation) in enumerate(members):
            provenance = None
            if designation is not None:
                provenance = CoverProvenance(
                    kind.value,
                    designation,
                    f"diversity-work-{index}-{member}",
                    (
                        f"diversity-edition-{index}-{member}"
                        if designation is CoverDesignation.EXACT_EDITION
                        else None
                    ),
                )
            sources.append(
                CoverSource(
                    cover_source_id(kind, f"diversity-source-{index}-{member}"),
                    kind,
                    CoverSourceState.RETRIEVED,
                    artifact,
                    provenance=provenance,
                    final_host=(
                        CoverFinalHost.US_ARCHIVE
                        if kind is CoverSourceKind.OPEN_LIBRARY
                        else None
                    ),
                )
            )
            references.append("cover_ref_" + f"{index * 10 + member:064x}")
        return packet_builder._Candidate(
            reference=references[0],
            digest=hashlib.sha256(payload).hexdigest(),
            source_digest=source_digest,
            payload=payload,
            width=1000,
            height=1000,
            preview_width=1,
            preview_height=1,
            incumbent=members[0][0] is CoverSourceKind.ABS,
            sources=sources,
            references=references,
        )

    def candidates() -> list[packet_builder._Candidate]:
        values = [
            candidate(
                1,
                (
                    (CoverSourceKind.ABS, None),
                    (CoverSourceKind.OPEN_LIBRARY, CoverDesignation.WORK),
                ),
            )
        ]
        values.extend(
            candidate(
                index, ((CoverSourceKind.HARDCOVER, CoverDesignation.EXACT_EDITION),)
            )
            for index in range(2, 5)
        )
        values.extend(
            candidate(
                index, ((CoverSourceKind.OPEN_LIBRARY, CoverDesignation.EXACT_EDITION),)
            )
            for index in range(5, 8)
        )
        values.extend(
            (
                candidate(8, ((CoverSourceKind.HARDCOVER, CoverDesignation.DEFAULT),)),
                candidate(9, ((CoverSourceKind.OPEN_LIBRARY, CoverDesignation.WORK),)),
            )
        )
        return values

    documents = []
    for permutation in (
        candidates(),
        list(reversed(candidates())),
        candidates()[3:] + candidates()[:3],
    ):
        packet = packet_builder._finalize_cover_packet(permutation, [])
        _admit_produced(packet)
        documents.append(packet.document)
    assert documents == [documents[0]] * 3

    document = json.loads(documents[0])
    incumbent_kinds = {
        value["source_kind"] for value in document["candidates"][0]["provenance"]
    }
    assert incumbent_kinds == {"abs", "open_library"}
    assert len(document["candidates"]) == 9
    selected_kinds = {
        value["source_kind"]
        for candidate in document["candidates"]
        for value in candidate["provenance"]
    }
    assert selected_kinds == {"abs", "hardcover", "open_library"}


def test_cover_entry_rejects_images_bound_to_non_packet_input() -> None:
    payload = _preview(1)
    binding = (
        (
            "cover_ref_" + "a" * 64,
            hashlib.sha256(payload).hexdigest(),
            payload,
        ),
    )
    forged = json.dumps(
        {"schema_version": "some-other-input-v1"},
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    with pytest.raises(Exception, match="response_format"):
        admit_cover_review_request("instruction", forged.decode(), "{}", binding)


def test_packet_retains_incumbent_deduplicates_and_shortlists_deterministically() -> (
    None
):
    payloads = [_preview(index) for index in range(10)]
    sources = [_source(0, payloads[0], incumbent=True)]
    sources.extend(_source(index, payloads[index]) for index in range(1, 9))
    duplicate = _source(9, payloads[1], embedded=True)
    sources.append(duplicate)
    report = _report(tuple(sources))
    by_artifact: dict[str, bytes] = {}
    for source in sources:
        artifact = source.artifact
        assert artifact is not None
        by_artifact[artifact.artifact_id] = (
            payloads[1]
            if source is duplicate
            else next(
                value
                for value in payloads
                if hashlib.sha256(value).hexdigest() == artifact.preview_digest
            )
        )

    first = prepare_cover_packet(
        report.to_json(), lambda artifact, _variant: by_artifact[artifact]
    )
    second = prepare_cover_packet(
        report.to_json(), lambda artifact, _variant: by_artifact[artifact]
    )
    packet = json.loads(first.document)

    assert first.document == second.document
    assert len(first.images) == 9
    assert len(first.images) <= MAX_COVER_PREVIEWS
    assert packet["candidates"][0]["incumbent"]
    assert [value["transport_reference"] for value in packet["candidates"]] == [
        value.reference for value in first.images
    ]
    assert "duplicate_preview" in {value["reason"] for value in packet["omissions"]}
    assert "Synthetic title" not in first.document


def test_a_full_gallery_shortlists_twelve_and_keeps_the_incumbent() -> None:
    """Two local and twelve provider covers, eight of them Hardcover's (#1380)."""
    payloads = [_preview(index, width=index + 1) for index in range(14)]
    sources = [
        _source(0, payloads[0], incumbent=True),
        _source(1, payloads[1], embedded=True),
    ]
    for index in range(2, 10):
        sources.append(
            CoverSource(
                cover_source_id(CoverSourceKind.HARDCOVER, f"hardcover:listed:{index}"),
                CoverSourceKind.HARDCOVER,
                CoverSourceState.RETRIEVED,
                CoverArtifact.create(
                    f"listed-{index}".encode(), payloads[index], "image/png", 400, 600
                ),
                provenance=CoverProvenance(
                    "hardcover",
                    CoverDesignation.LISTED_EDITION,
                    "hardcover-work-0000000007",
                    f"hardcover-edition-{index:010d}",
                ),
            )
        )
    for index in range(10, 14):
        sources.append(
            CoverSource(
                cover_source_id(CoverSourceKind.OPEN_LIBRARY, f"open-library:{index}"),
                CoverSourceKind.OPEN_LIBRARY,
                CoverSourceState.RETRIEVED,
                CoverArtifact.create(
                    f"open-{index}".encode(), payloads[index], "image/png", 300, 450
                ),
                provenance=CoverProvenance(
                    "open-library", CoverDesignation.WORK, f"OL{index}W"
                ),
                final_host=CoverFinalHost.US_ARCHIVE,
            )
        )
    by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(sources, payloads, strict=True)
        if source.artifact is not None
    }
    packet = prepare_cover_packet(
        _report(tuple(sources)).to_json(),
        lambda artifact, _variant: by_artifact[artifact],
    )
    document = json.loads(packet.document)

    assert len(packet.images) == MAX_COVER_PREVIEWS == 12
    assert document["candidates"][0]["incumbent"]
    assert [value["reason"] for value in document["omissions"]].count(
        "shortlist_limit"
    ) == 2
    designations = {
        item["designation"]
        for candidate in document["candidates"]
        for item in candidate["provenance"]
    }
    assert "listed_edition" not in designations
    assert "related_edition" in designations


def test_a_full_gallery_cuts_listed_editions_before_a_book_cover() -> None:
    """Hardcover's book cover outlasts its unconfirmed edition covers (#1778).

    A listed edition projects as `related_edition`, which ranks above a
    `default` cover, but it can never be confirmed while the book cover can.
    So the shortlist keeps every other cover before a listed-only one, and
    the kept covers stay in the order the packet validator recomputes.
    """
    payloads = [_preview(index, width=index + 1) for index in range(14)]
    sources = [
        _source(0, payloads[0], incumbent=True),
        _source(1, payloads[1], embedded=True),
        CoverSource(
            cover_source_id(CoverSourceKind.HARDCOVER, "hardcover:default:2"),
            CoverSourceKind.HARDCOVER,
            CoverSourceState.RETRIEVED,
            CoverArtifact.create(b"default-2", payloads[2], "image/png", 400, 600),
            provenance=CoverProvenance(
                "hardcover", CoverDesignation.DEFAULT, "hardcover-work-0000000007"
            ),
        ),
    ]
    for index in range(3, 10):
        sources.append(
            CoverSource(
                cover_source_id(CoverSourceKind.HARDCOVER, f"hardcover:listed:{index}"),
                CoverSourceKind.HARDCOVER,
                CoverSourceState.RETRIEVED,
                CoverArtifact.create(
                    f"listed-{index}".encode(), payloads[index], "image/png", 400, 600
                ),
                provenance=CoverProvenance(
                    "hardcover",
                    CoverDesignation.LISTED_EDITION,
                    "hardcover-work-0000000007",
                    f"hardcover-edition-{index:010d}",
                ),
            )
        )
    for index in range(10, 14):
        sources.append(
            CoverSource(
                cover_source_id(CoverSourceKind.OPEN_LIBRARY, f"open-library:{index}"),
                CoverSourceKind.OPEN_LIBRARY,
                CoverSourceState.RETRIEVED,
                CoverArtifact.create(
                    f"open-{index}".encode(), payloads[index], "image/png", 300, 450
                ),
                provenance=CoverProvenance(
                    "open-library", CoverDesignation.WORK, f"OL{index}W"
                ),
                final_host=CoverFinalHost.US_ARCHIVE,
            )
        )
    by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(sources, payloads, strict=True)
        if source.artifact is not None
    }
    report = _report(tuple(sources))
    # `prepare_cover_packet` binds its own document, so a kept order the
    # validator would not recompute fails here.
    packet = prepare_cover_packet(
        report.to_json(), lambda artifact, _variant: by_artifact[artifact]
    )
    document = json.loads(packet.document)
    cut = {
        value["reference"]
        for value in document["omissions"]
        if value["reason"] == "shortlist_limit"
    }

    assert len(packet.images) == 12
    assert document["candidates"][0]["incumbent"]
    assert ["default"] == [
        item["designation"]
        for candidate in document["candidates"]
        for item in candidate["provenance"]
        if item["designation"] == "default"
    ]
    assert 2 == len(cut)
    assert cut <= {
        cover_source_reference(report.report_id, source.source_id)
        for source in sources
        if source.provenance is not None
        and source.provenance.designation is CoverDesignation.LISTED_EDITION
    }


def test_an_embedded_cover_sharing_a_listed_editions_image_is_not_listed_only() -> None:
    """A preview the EPUB also carries is never cut as listed-only (#1778).

    The embedded cover deduplicates with a Hardcover listed edition of the
    same image. The combined preview keeps its local evidence, so a full
    gallery does not cut it before the listed-only covers.
    """
    payload = _preview(1)
    embedded = _source(1, payload, embedded=True)
    listed = CoverSource(
        cover_source_id(CoverSourceKind.HARDCOVER, "hardcover:listed:2"),
        CoverSourceKind.HARDCOVER,
        CoverSourceState.RETRIEVED,
        CoverArtifact.create(b"listed-2", payload, "image/png", 400, 600),
        provenance=CoverProvenance(
            "hardcover",
            CoverDesignation.LISTED_EDITION,
            "hardcover-work-0000000007",
            "hardcover-edition-0000000002",
        ),
    )

    def candidate(*sources: CoverSource) -> _Candidate:
        return _Candidate(
            "cover_ref_" + "a" * 64,
            "b" * 64,
            "c" * 64,
            payload,
            400,
            600,
            400,
            600,
            False,
            list(sources),
            [],
        )

    assert candidate(listed).listed_only
    assert not candidate(embedded, listed).listed_only
    assert not candidate(embedded).listed_only


def test_changed_preview_and_overbound_incumbent_fail_closed() -> None:
    source = _source(0, _preview(0), incumbent=True)
    report = _report((source,))
    with pytest.raises(ValueError, match="digest changed"):
        prepare_cover_packet(report.to_json(), lambda *_: _preview(9))

    overbound = _source(0, _preview(0, size=1_048_577), incumbent=True)
    with pytest.raises(ValueError, match="incumbent exceeds"):
        prepare_cover_packet(
            _report((overbound,)).to_json(),
            lambda *_: overbound.artifact and _preview(0, size=1_048_577),
        )


def test_image_order_and_digests_bind_the_request_identity() -> None:
    first_packet, first_images = _packet_case()
    second_packet, second_images = _packet_case(3)
    schema = json.dumps(
        {"additionalProperties": False, "properties": {}, "type": "object"},
        separators=(",", ":"),
        sort_keys=True,
    )
    request = admit_cover_review_request(
        "Inspect.", first_packet.document, schema, first_images
    )
    changed = admit_cover_review_request(
        "Inspect.", second_packet.document, schema, second_images
    )
    assert request.digest != changed.digest


def test_image_count_and_aggregate_byte_limits_are_absolute() -> None:
    schema = json.dumps(
        {"additionalProperties": False, "properties": {}, "type": "object"},
        separators=(",", ":"),
        sort_keys=True,
    )

    packet, _ = _packet_case()
    document, images = _expanded_packet(packet.document, 12)
    assert (
        len(admit_cover_review_request("Inspect.", document, schema, images).images)
        == 12
    )
    over_count_document, over_count_images = _expanded_packet(packet.document, 13)
    with pytest.raises(Exception, match="response_format"):
        admit_cover_review_request(
            "Inspect.", over_count_document, schema, over_count_images
        )
    over_bytes_document, over_bytes_images = _expanded_packet(
        packet.document, 9, size=1_048_576
    )
    admitted = admit_cover_review_request(
        "Inspect.", over_bytes_document, schema, over_bytes_images
    )
    assert len(admitted.images) == 9
    assert sum(len(value[2]) for value in over_bytes_images) <= 8_388_608
    with pytest.raises(TypeError):
        ContainedReviewRequest("Inspect.", '{"packet":true}', schema, images)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("field", "mutate"),
    (
        (
            "packet_reference",
            lambda value: value.__setitem__("packet_reference", "cover_packet_bad"),
        ),
        (
            "packet_binding",
            lambda value: value.__setitem__(
                "packet_reference", "cover_packet_" + "0" * 64
            ),
        ),
        (
            "omission",
            lambda value: value.__setitem__(
                "omissions",
                [{"reason": "invented", "reference": "cover_ref_" + "f" * 64}],
            ),
        ),
        (
            "omission_schema",
            lambda value: value.__setitem__(
                "omissions",
                [
                    {
                        "extra": True,
                        "reason": "shortlist_limit",
                        "reference": "cover_ref_" + "f" * 64,
                    }
                ],
            ),
        ),
        ("dimension", lambda value: value["candidates"][0].__setitem__("width", 0)),
        (
            "incumbent",
            lambda value: value["candidates"][0].__setitem__("incumbent", True),
        ),
        (
            "provenance",
            lambda value: value["candidates"][0]["provenance"][0].__setitem__(
                "provider", " invalid"
            ),
        ),
        (
            "byte_fact",
            lambda value: value["candidates"][0].__setitem__("preview_bytes", 31),
        ),
    ),
    ids=(
        "packet_reference",
        "packet_binding",
        "omission",
        "omission_schema",
        "dimension",
        "incumbent",
        "provenance",
        "byte_fact",
    ),
)
def test_full_packet_parser_rejects_malformed_fields_and_invariants(
    field, mutate
) -> None:
    packet, images = _packet_case()
    schema = '{"additionalProperties":false,"properties":{},"type":"object"}'
    value = json.loads(packet.document)
    mutate(value)
    document = (
        json.dumps(value, separators=(",", ":"), sort_keys=True)
        if field in {"packet_reference", "packet_binding"}
        else _rebind_packet(value)
    )
    with pytest.raises(Exception, match="response_format"):
        admit_cover_review_request("Inspect.", document, schema, images)


def test_context_projection_uses_exact_domain_privacy_and_unicode_policy() -> None:
    packet, images = _packet_case()
    schema = '{"additionalProperties":false,"properties":{},"type":"object"}'

    def with_context(value: str) -> str:
        document = json.loads(packet.document)
        document["candidates"][0]["provenance"][0]["context"] = [
            {"field": "publisher", "value": value}
        ]
        return _rebind_packet(document)

    admitted = admit_cover_review_request(
        "Inspect.", with_context("Éditions 東京"), schema, images
    )
    assert "Éditions 東京" in admitted.input_document


@pytest.mark.parametrize(
    "value",
    (
        "/private/library/title.epub",
        "api_key=privatevalue",
        "safe\u202eunsafe",
        "safe\u2028unsafe",
        "safe\ufdd0unsafe",
    ),
    ids=(
        "private_path",
        "credential",
        "bidi",
        "semantic_separator",
        "forbidden_unicode",
    ),
)
def test_context_projection_rejects_private_and_forbidden_unicode(value: str) -> None:
    packet, images = _packet_case()
    schema = '{"additionalProperties":false,"properties":{},"type":"object"}'
    document = json.loads(packet.document)
    document["candidates"][0]["provenance"][0]["context"] = [
        {"field": "publisher", "value": value}
    ]
    with pytest.raises(Exception, match="response_format"):
        admit_cover_review_request("Inspect.", _rebind_packet(document), schema, images)


def test_conjoint_candidate_and_image_reorder_is_rejected() -> None:
    packet, images = _packet_case(3)
    document = json.loads(packet.document)
    document["candidates"].reverse()
    reordered = tuple(reversed(images))
    with pytest.raises(Exception, match="response_format"):
        admit_cover_review_request(
            "Inspect.",
            _rebind_packet(document),
            '{"additionalProperties":false,"properties":{},"type":"object"}',
            reordered,
        )


_OMITTED_REFERENCE = "cover_ref_" + "f" * 64


def _document_with(base: str, omission: dict[str, object]) -> str:
    value = json.loads(base)
    value["omissions"] = [omission]
    return _rebind_packet(value)


@pytest.mark.parametrize(
    "reason",
    (
        "source_absent",
        "source_animated_or_multiframe",
        "source_decode_failed",
        "source_invalid_declaration",
        "source_oversized",
        "source_rejected",
        "source_source_changed",
        "source_timeout",
        "source_truncated",
        "source_unavailable",
        "source_unsafe_remote",
        "source_unsupported_format",
    ),
)
def test_source_omission_reasons_are_admitted_with_bound_images(reason: str) -> None:
    schema = '{"additionalProperties":false,"properties":{},"type":"object"}'
    packet, images = _packet_case()
    admitted = admit_cover_review_request(
        "Inspect.",
        _document_with(
            packet.document,
            {
                "reason": reason,
                "reference": _OMITTED_REFERENCE,
            },
        ),
        schema,
        images,
    )
    assert admitted.images[0].digest == images[0][1]


def test_omission_reasons_require_and_accept_reachable_preconditions() -> None:
    schema = '{"additionalProperties":false,"properties":{},"type":"object"}'
    packet, images = _packet_case()

    reachable = (
        (
            packet.document,
            images,
            {
                "preview_bytes": 1_048_577,
                "reason": "preview_byte_limit",
                "reference": _OMITTED_REFERENCE,
            },
        ),
    )
    for base, bound_images, omission in reachable:
        admit_cover_review_request(
            "Inspect.", _document_with(base, omission), schema, bound_images
        )

    duplicate_packet = packet_builder._finalize_cover_packet(
        [_group_candidate(1, duplicates=2)], []
    )
    _admit_produced(duplicate_packet)
    capped_document, capped_images = _expanded_packet(packet.document, 12)
    admit_cover_review_request(
        "Inspect.",
        _document_with(
            capped_document,
            {
                "preview_bytes": 32,
                "reason": "shortlist_limit",
                "reference": _OMITTED_REFERENCE,
            },
        ),
        schema,
        capped_images,
    )


@pytest.mark.parametrize(
    "omission",
    (
        lambda _retained: {
            "preview_bytes": 32,
            "reason": "shortlist_limit",
            "reference": _OMITTED_REFERENCE,
        },
        lambda _retained: {
            "preview_bytes": 32,
            "reason": "aggregate_byte_limit",
            "reference": _OMITTED_REFERENCE,
        },
        lambda _retained: {
            "preview_bytes": 32,
            "reason": "preview_byte_limit",
            "reference": _OMITTED_REFERENCE,
        },
        lambda retained: {
            "preview_sha256": "0" * 64,
            "reason": "duplicate_preview",
            "reference": _OMITTED_REFERENCE,
            "retained_reference": retained["reference"],
        },
    ),
    ids=(
        "shortlist_limit",
        "aggregate_byte_limit",
        "preview_byte_limit",
        "duplicate_preview",
    ),
)
def test_unreachable_omission_reasons_are_rejected(omission) -> None:
    schema = '{"additionalProperties":false,"properties":{},"type":"object"}'
    packet, images = _packet_case()
    retained = json.loads(packet.document)["candidates"][0]
    with pytest.raises(Exception, match="response_format"):
        admit_cover_review_request(
            "Inspect.",
            _document_with(packet.document, omission(retained)),
            schema,
            images,
        )


def test_digest_equal_indistinguishable_provenance_is_emitted_once() -> None:
    payload = _preview(7)
    first = _source(7, payload)
    second = CoverSource(
        cover_source_id(first.kind, "same-semantics-other-source"),
        first.kind,
        first.state,
        first.artifact,
        provenance=first.provenance,
    )
    report = _report((first, second))
    assert first.artifact is not None
    packet = prepare_cover_packet(report.to_json(), lambda *_: payload)
    document = json.loads(packet.document)
    assert len(document["candidates"]) == 1
    assert len(document["candidates"][0]["provenance"]) == 1
    assert document["omissions"][0]["reason"] == "duplicate_preview"
    admitted = admit_cover_review_request(
        "Inspect.",
        packet.document,
        '{"additionalProperties":false,"properties":{},"type":"object"}',
        tuple(
            (value.reference, value.digest, value.payload) for value in packet.images
        ),
    )
    assert len(admitted.images) == 1


def test_duplicate_group_retained_representative_binds_after_selection() -> None:
    packet = packet_builder._finalize_cover_packet(
        [_group_candidate(1, duplicates=2)], []
    )
    admitted = _admit_produced(packet)
    document = json.loads(packet.document)
    assert len(admitted.images) == 1
    assert document["omissions"] == [
        {
            "preview_sha256": document["candidates"][0]["preview_sha256"],
            "reason": "duplicate_preview",
            "reference": "cover_ref_" + f"{11:064x}",
            "retained_reference": document["candidates"][0]["reference"],
        }
    ]


def test_duplicate_source_bindings_require_a_complete_omission_audit() -> None:
    packet = packet_builder._finalize_cover_packet(
        [_group_candidate(1, duplicates=2)], []
    )
    document = json.loads(packet.document)
    document["omissions"] = []
    images = tuple(
        (value.reference, value.digest, value.payload) for value in packet.images
    )

    with pytest.raises(Exception, match="response_format"):
        admit_cover_review_request(
            "Inspect.",
            _rebind_packet(document),
            '{"additionalProperties":false,"properties":{},"type":"object"}',
            images,
        )


def test_duplicate_group_excluded_by_preview_limit_has_no_unbound_representative() -> (
    None
):
    packet = packet_builder._finalize_cover_packet(
        [
            _group_candidate(1),
            _group_candidate(2, size=1_048_577, duplicates=2, width=1, height=1),
        ],
        [],
    )
    _admit_produced(packet)
    document = json.loads(packet.document)
    assert [value["reason"] for value in document["omissions"]] == [
        "preview_byte_limit",
        "preview_byte_limit",
    ]
    assert "duplicate_preview" not in packet.document


def test_duplicate_group_excluded_by_aggregate_limit_has_no_unbound_representative() -> (
    None
):
    retained = [_group_candidate(index) for index in range(1, 9)]
    packet = packet_builder._finalize_cover_packet(
        [*retained, _group_candidate(20, duplicates=2, width=1, height=1)],
        [],
    )
    _admit_produced(packet)
    document = json.loads(packet.document)
    assert len(document["candidates"]) == 9
    assert [value["reason"] for value in document["omissions"]] == ["duplicate_preview"]
    assert sum(value["preview_bytes"] for value in document["candidates"]) <= 8_388_608


def test_duplicate_group_excluded_by_shortlist_has_no_unbound_representative() -> None:
    retained = [_group_candidate(index) for index in range(1, 13)]
    packet = packet_builder._finalize_cover_packet(
        [*retained, _group_candidate(20, duplicates=2, width=1, height=1)],
        [],
    )
    _admit_produced(packet)
    document = json.loads(packet.document)
    assert len(document["candidates"]) == 12
    assert [value["reason"] for value in document["omissions"]] == [
        "shortlist_limit",
        "shortlist_limit",
    ]
    assert "duplicate_preview" not in packet.document


def test_every_closed_value_is_admitted_without_policy_projection() -> None:
    packet, images = _packet_case(5)

    def all_values(value: dict[str, object]) -> None:
        observations = value["observations"]
        assert isinstance(observations, list)
        for name, values in TAXONOMY:
            labels = tuple(label for label, _definition in values)
            for index, observation in enumerate(observations):
                observation[name] = labels[index % len(labels)]

    report = observe_cover_packet(
        b"synthetic-profile",
        packet.document.encode(),
        images,
        lambda *args: _observer_result(*args, mutate=all_values),
    )
    observations = json.loads(report.document)["observations"]
    for name, values in TAXONOMY:
        assert {value[name] for value in observations} == {
            label for label, _definition in values
        }
    assert all(
        set(value)
        == {
            "candidate_reference",
            "preview_sha256",
            "preview_variant",
            *(name for name, _values in TAXONOMY),
        }
        for value in observations
    )


def test_expanded_prompt_and_schema_are_pinned_inside_the_profile_contract() -> None:
    references = ("cover_ref_" + "a" * 64, "cover_ref_" + "b" * 64)
    schema = _output_schema(references)

    assert len(INSTRUCTION.encode()) == 4027
    assert hashlib.sha256(INSTRUCTION.encode()).hexdigest() == (
        "d872692b3aca75ee0f81fbc436680a001f823e8f560d2e27a66c903b04a8e176"
    )
    assert len(schema.encode()) == 1811
    assert hashlib.sha256(schema.encode()).hexdigest() == (
        "19218f63770004a1255b60838fde7ba8bf4451f675a6d68f52a4dfb35966e18b"
    )


def test_closed_observations_bind_every_exact_preview_and_hide_source_values() -> None:
    packet, images = _packet_case(3)
    profile = b"synthetic-profile"
    instructions: list[str] = []

    def reviewer(*args: object) -> str:
        instruction = args[1]
        assert isinstance(instruction, bytes)
        instructions.append(instruction.decode())
        return _observer_result(*args)

    report = observe_cover_packet(profile, packet.document.encode(), images, reviewer)
    value = json.loads(report.document)

    assert TAXONOMY_DOCUMENT in instructions[0]
    assert (
        "a dominant image with a simple supporting layout is minimal" in instructions[0]
    )
    assert isinstance(TAXONOMY, tuple) and all(
        isinstance(values, tuple) and all(isinstance(item, tuple) for item in values)
        for _name, values in TAXONOMY
    )
    assert value["schema_version"] == OBSERVATION_SCHEMA_VERSION
    assert value["taxonomy_reference"] == TAXONOMY_REFERENCE
    assert (
        value["cover_packet_reference"]
        == json.loads(packet.document)["packet_reference"]
    )
    assert len(value["observations"]) == 3
    packet_candidates = {
        item["reference"]: item for item in json.loads(packet.document)["candidates"]
    }
    for observation in value["observations"]:
        candidate = packet_candidates[observation["candidate_reference"]]
        assert observation["preview_sha256"] == candidate["preview_sha256"]
        assert observation["preview_variant"] == candidate["preview_variant"]
        assert observation["composition"] in {"minimal", "dense", "unknown"}
        assert observation["placeholder"] in {"absent", "present", "unknown"}
        assert observation["reproduction"] in {"clean", "degraded", "unknown"}
        assert observation["thumbnail_legibility"] in {
            "legible",
            "illegible",
            "unknown",
        }
    assert "Synthetic title" not in report.document
    assert "source-" not in report.document
    assert re.search(r"^cover_observer_[0-9a-f]{64}$", value["observer_reference"])


def _invented(value: dict[str, object]) -> None:
    observations = value["observations"]
    assert isinstance(observations, list)
    observations[0]["candidate_reference"] = "cover_ref_" + "f" * 64


def _duplicate(value: dict[str, object]) -> None:
    observations = value["observations"]
    assert isinstance(observations, list)
    observations[1]["candidate_reference"] = observations[0]["candidate_reference"]


def _hostile(value: dict[str, object]) -> None:
    observations = value["observations"]
    assert isinstance(observations, list)
    observations[0]["medium"] = "/private/hostile-value"


def _mutating_observer(mutation: object) -> Callable[..., str]:
    return lambda *args: _observer_result(*args, mutate=mutation)


def _unbound_observer(*args: Any) -> str:
    value = json.loads(_observer_result(*args))
    value["input_sha256"] = "0" * 64
    return canonical_json(value)


@pytest.mark.parametrize(
    ("observer", "match"),
    (
        (_mutating_observer(_invented), None),
        (_mutating_observer(_duplicate), None),
        (_mutating_observer(_hostile), None),
        # The unbound result is rejected on its packet binding rather than on
        # the observation contents the three mutations violate.
        (_unbound_observer, "binding"),
    ),
    ids=("invented", "duplicate", "hostile", "unbound"),
)
def test_invented_duplicate_hostile_and_unbound_results_fail_closed(
    observer: Callable[..., str], match: str | None
) -> None:
    packet, images = _packet_case()

    with pytest.raises(ValueError, match=match):
        observe_cover_packet(
            b"synthetic-profile",
            packet.document.encode(),
            images,
            observer,
        )


@pytest.mark.parametrize(
    "dimension",
    (
        "placeholder",
        "reproduction",
        "overlay_marking",
        "format_branding",
        "explicit_imagery",
        "cover_text_language",
        "series_styling",
        "thumbnail_legibility",
    ),
)
def test_new_observation_dimensions_reject_values_outside_the_vocabulary(
    dimension: str,
) -> None:
    packet, images = _packet_case()

    def hostile(value: dict[str, object]) -> None:
        observations = value["observations"]
        assert isinstance(observations, list)
        observations[0][dimension] = "/private/hostile-value"

    with pytest.raises(ValueError, match="output"):
        observe_cover_packet(
            b"synthetic-profile",
            packet.document.encode(),
            images,
            _mutating_observer(hostile),
        )


def test_observation_report_persists_only_bound_retry_evidence() -> None:
    packet, images = _packet_case()

    def retried(*args: object) -> str:
        envelope = json.loads(_observer_result(*args))
        envelope["attempt_evidence"] = [
            {
                "diagnostic_bytes": 17,
                "diagnostic_sha256": "a" * 64,
                "dispatched": True,
                "failure_code": "local_cli_abort",
            },
            {"dispatched": True},
        ]
        return canonical_json(envelope)

    report = json.loads(
        observe_cover_packet(
            b"synthetic-profile", packet.document.encode(), images, retried
        ).document
    )
    assert report["attempt_evidence"] == [
        {
            "diagnostic_bytes": 17,
            "diagnostic_sha256": "a" * 64,
            "dispatched": True,
            "failure_code": "local_cli_abort",
        },
        {"dispatched": True},
    ]


def test_identity_reauthenticates_every_source_to_the_normalized_transport() -> None:
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    plain = _preview(40, width=7, height=9)
    profiled = _preview(40, width=7, height=9, icc_profile=profile)
    sources = (
        _source(40, plain, embedded=True),
        _source(41, profiled, embedded=True),
    )
    report = _report(sources)
    payload_by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(sources, (plain, profiled), strict=True)
        if source.artifact is not None
    }
    packet = prepare_cover_packet(
        report.to_json(),
        lambda artifact, _variant: payload_by_artifact[artifact],
    )
    images = tuple(
        (value.reference, value.digest, value.payload) for value in packet.images
    )
    result = json.loads(
        classify_cover_identity(
            report.to_json(),
            packet.document,
            images,
            read_preview=lambda artifact, _variant: payload_by_artifact[artifact],
            work_identity_level=WorkIdentityLevel.IDENTIFIER,
        ).document
    )
    assert len(result["candidates"]) == 1
    assert result["candidates"][0]["outcome"] == "verified_manifestation_match"

    different_payloads = (_preview(50), _preview(51))
    different_sources = (
        _source(50, different_payloads[0], embedded=True),
        _source(51, different_payloads[1], embedded=True),
    )
    different_report = _report(different_sources)
    different_by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(different_sources, different_payloads, strict=True)
        if source.artifact is not None
    }
    separate = prepare_cover_packet(
        different_report.to_json(),
        lambda artifact, _variant: different_by_artifact[artifact],
    )
    separate_document = json.loads(separate.document)
    ordered_sources = different_report.cover_sources
    representative_reference = packet_builder.cover_source_reference(
        different_report.report_id, ordered_sources[0].source_id
    )
    representative = next(
        value
        for value in separate_document["candidates"]
        if value["reference"] == representative_reference
    )
    other_source = ordered_sources[1]
    assert other_source.artifact is not None
    other_reference = packet_builder.cover_source_reference(
        different_report.report_id, other_source.source_id
    )
    representative["source_bindings"] = sorted(
        [
            *representative["source_bindings"],
            {
                "preview_sha256": other_source.artifact.preview_digest,
                "reference": other_reference,
            },
        ],
        key=lambda value: (value["reference"], value["preview_sha256"]),
    )
    representative["width"] = max(
        source.artifact.width
        for source in ordered_sources
        if source.artifact is not None
    )
    representative["height"] = max(
        source.artifact.height
        for source in ordered_sources
        if source.artifact is not None
    )
    representative["transport_reference"] = packet_builder.cover_transport_reference(
        representative["reference"],
        representative["source_bindings"],
        representative["transport_sha256"],
    )
    separate_document["candidates"] = [representative]
    separate_document["omissions"] = [
        {
            "preview_sha256": other_source.artifact.preview_digest,
            "reason": "duplicate_preview",
            "reference": other_reference,
            "retained_reference": representative_reference,
        }
    ]
    original_image = next(
        value
        for value in separate.images
        if value.digest == representative["transport_sha256"]
    )
    forged_images = (
        (
            representative["transport_reference"],
            original_image.digest,
            original_image.payload,
        ),
    )

    with pytest.raises(ValueError, match="transport binding"):
        classify_cover_identity(
            different_report.to_json(),
            _rebind_packet(separate_document),
            forged_images,
            read_preview=(lambda artifact, _variant: different_by_artifact[artifact]),
            work_identity_level=WorkIdentityLevel.IDENTIFIER,
        )


def _typed_discovery_identity_case(
    *,
    local_creators: tuple[str, ...],
    provider_creators: tuple[str, ...],
    lane_kind: ProviderQueryKind | None = ProviderQueryKind.ISBN,
    unrelated_isbn_mapping: bool = False,
) -> tuple[str, str, tuple[tuple[str, str, bytes], ...], bytes]:
    payload = _preview(33)
    source = _source(3, payload)
    local_claims = (
        LocalClaim.create(
            kind=ClaimKind.TITLE,
            observed="Synthetic title",
            canonical="Synthetic title",
            excerpt="Synthetic title",
            applicability="not_applicable",
            basis="target_metadata",
            checksum="not_applicable",
            applicability_basis="not_applicable",
        ),
        *tuple(
            LocalClaim.create(
                kind=ClaimKind.CREATOR,
                observed=value,
                canonical=value,
                excerpt=value,
                applicability="not_applicable",
                checksum="not_applicable",
                applicability_basis="not_applicable",
                role="author",
                occurrence=index,
            )
            for index, value in enumerate(local_creators)
        ),
        LocalClaim.create(
            kind=ClaimKind.ISBN,
            observed="9780306406157",
            canonical="9780306406157",
            excerpt="ISBN 9780306406157",
            applicability="unknown",
            checksum="valid_isbn_13",
            applicability_basis="unlabelled",
        ),
    )
    claims = (
        ProviderClaim.create(
            provider="hardcover",
            candidate="edition-3",
            kind=ClaimKind.TITLE,
            value="Synthetic title",
            state=FieldState.VALID,
            scope=ClaimScope.WORK,
            applicability="not_applicable",
        ),
        *tuple(
            ProviderClaim.create(
                provider="hardcover",
                candidate="edition-3",
                kind=ClaimKind.CREATOR,
                value=value,
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
                role="author",
                raw_order=index + 1,
            )
            for index, value in enumerate(provider_creators)
        ),
    )
    candidate = ProviderCandidate(
        "edition-3",
        "work-3",
        claims,
    )
    candidates: tuple[ProviderCandidate, ...] = (candidate,)
    lanes: tuple[ProviderLaneObservation, ...] = ()
    input_references: tuple[str, ...] = ()
    if lane_kind is not None:
        mapped_candidate = candidate
        if unrelated_isbn_mapping:
            mapped_candidate = ProviderCandidate(
                "edition-4",
                "work-4",
                (),
            )
            candidates = (candidate, mapped_candidate)
        isbn_identity = "lane_" + "a" * 64
        work_identity = "lane_" + "b" * 64
        isbn_candidate = (
            mapped_candidate
            if lane_kind is ProviderQueryKind.ISBN or unrelated_isbn_mapping
            else None
        )
        # A successful WORK lane requires complete target-author authority and
        # replayable dispatch lineage. This fixture only tests ISBN mapping.
        work_candidate = None

        def lane(
            identity: str,
            kind: ProviderQueryKind,
            item: ProviderCandidate | None,
            inputs: tuple[str, ...],
        ) -> ProviderLaneObservation:
            return ProviderLaneObservation(
                identity,
                kind,
                ProviderStatus.CANDIDATES
                if item is not None
                else ProviderStatus.NO_MATCH,
                inputs,
                "9780306406157" if kind is ProviderQueryKind.ISBN else None,
                ()
                if item is None
                else (
                    ProviderLaneCandidate(
                        provider_lane_candidate_reference(
                            "hardcover", identity, item.identity, item.work_identity
                        ),
                        item.identity,
                        item.work_identity,
                    ),
                ),
            )

        lanes = (
            lane(
                isbn_identity,
                ProviderQueryKind.ISBN,
                isbn_candidate,
                (local_claims[-1].reference,),
            ),
            lane(
                work_identity,
                ProviderQueryKind.WORK,
                work_candidate,
                (local_claims[0].reference,),
            ),
        )
        input_references = tuple(
            sorted(
                {
                    reference
                    for lane_value in lanes
                    for reference in lane_value.input_references
                }
            )
        )
    report = MetadataReport.create(
        target=TargetFacts(
            "synthetic", "books", "item", default_target_fields("Synthetic title")
        ),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=local_claims,
        local_reasons=("package_metadata_creator",),
        providers=(
            ProviderObservation(
                "hardcover",
                ProviderStatus.CANDIDATES,
                input_references,
                candidates,
                ProviderQueryKind.DISCOVERY,
                "hardcover",
                lanes=lanes,
            ),
        ),
        cover_sources=(source,),
    )
    packet = prepare_cover_packet(report.to_json(), lambda *_: payload)
    images = tuple(
        (item.reference, item.digest, item.payload) for item in packet.images
    )
    return report.to_json(), packet.document, images, payload


@pytest.mark.parametrize(
    ("local_creators", "provider_creators", "expected"),
    (
        (("Ada Author", "Bea Author"), ("Ada Author", "Bea Author"), "plausible_match"),
        (("Ada Author", "Bea Author"), ("Ada Author",), "plausible_match"),
        (("Ada Author",), ("Different Author",), "unknown"),
        (("Ada Author",), (), "plausible_match"),
    ),
    ids=("both_agree", "one_of_two_agrees", "none_agree", "no_provider_creators"),
)
def test_typed_discovery_creator_evidence_uses_any_agreement_over_pairwise_noise(
    local_creators: tuple[str, ...],
    provider_creators: tuple[str, ...],
    expected: str,
) -> None:
    report, packet, images, payload = _typed_discovery_identity_case(
        local_creators=local_creators,
        provider_creators=provider_creators,
    )
    result = json.loads(
        _classify_identity(report, packet, images, lambda *_: payload).document
    )
    assert result["candidates"][0]["outcome"] == expected


@pytest.mark.parametrize(
    ("lane_kind", "unrelated_isbn_mapping", "expected"),
    (
        (ProviderQueryKind.WORK, False, "plausible_match"),
        (ProviderQueryKind.ISBN, False, "plausible_match"),
        (ProviderQueryKind.WORK, True, "unknown"),
        (None, False, "plausible_match"),
    ),
    ids=("work_lane", "isbn_lane", "unrelated_isbn_mapping", "no_lanes"),
)
def test_typed_lane_mapping_requires_the_matched_candidate_in_an_isbn_lane(
    lane_kind: ProviderQueryKind | None,
    unrelated_isbn_mapping: bool,
    expected: str,
) -> None:
    report, packet, images, payload = _typed_discovery_identity_case(
        local_creators=(),
        provider_creators=(),
        lane_kind=lane_kind,
        unrelated_isbn_mapping=unrelated_isbn_mapping,
    )
    value = json.loads(
        _classify_identity(report, packet, images, lambda *_: payload).document
    )
    assert value["candidates"][0]["outcome"] == expected


def _classify_sources(
    report: object, sources: tuple[CoverSource, ...]
) -> tuple[str, list[str], list[str]]:
    """The identifier classification alone, as these cases pin it.

    The duck-typed reports here carry only what the identifier rules read; the
    level facts #1355 appends (`_level_outcome`) are pinned in
    `test_cover_identity_levels.py` and the listed-edition tests.
    """
    with mock.patch.object(
        cover_identity,
        "_level_outcome",
        side_effect=lambda _report, _matches, identifier, _level, **_: identifier,
    ):
        return cover_identity._classify_sources(
            cast(MetadataReport, report), sources, WorkIdentityLevel.IDENTIFIER
        )


def test_source_bound_epub_cover_is_verified_manifestation() -> None:
    source = _source(3, _preview(3), embedded=True)
    assert _classify_sources(
        SimpleNamespace(
            providers=(), identifier_evidence=(), local_claims=(), owner_link=None
        ),
        (source,),
    ) == ("verified_manifestation_match", ["source_bound_epub_cover"], [])

    incumbent = _source(4, _preview(4), incumbent=True)
    assert _classify_sources(
        SimpleNamespace(
            providers=(), identifier_evidence=(), local_claims=(), owner_link=None
        ),
        (incumbent,),
    ) == ("unknown", ["no_provider_identity"], [])


def test_title_supported_provider_discovery_is_plausible_despite_edition_noise() -> (
    None
):
    source = _source(3, _preview(3))
    assert source.provenance is not None
    agreement = SimpleNamespace(outcome=Comparison.AGREEMENT)
    disagreement = SimpleNamespace(outcome=Comparison.DISAGREEMENT)
    candidate = SimpleNamespace(
        identity=source.provenance.edition_identity,
        work_identity=source.provenance.work_identity,
        claims=(
            SimpleNamespace(kind=ClaimKind.TITLE, links=(agreement, disagreement)),
            SimpleNamespace(kind=ClaimKind.LANGUAGE, links=(disagreement,)),
            SimpleNamespace(kind=ClaimKind.PUBLISHER, links=(disagreement,)),
        ),
        evidence=(
            SimpleNamespace(
                kind=ProviderEvidenceKind.FIRST_PUBLICATION_DATE,
                links=(disagreement,),
            ),
        ),
    )
    report = SimpleNamespace(
        audio=None,
        providers=(
            SimpleNamespace(
                provider=source.provenance.provider,
                candidates=(candidate,),
                query_kind=ProviderQueryKind.DISCOVERY,
            ),
        ),
        identifier_evidence=(),
        owner_link=None,
        local_claims=(),
    )
    assert _classify_sources(report, (source,)) == (
        "plausible_match",
        [
            "provider_identity_without_explicit_identifier",
            "retained_title_agreement",
        ],
        [],
    )
    work_report = SimpleNamespace(
        audio=None,
        providers=(
            SimpleNamespace(
                provider=source.provenance.provider,
                candidates=(candidate,),
                query_kind=ProviderQueryKind.WORK,
            ),
        ),
        identifier_evidence=(),
        owner_link=None,
        local_claims=(),
    )
    assert _classify_sources(work_report, (source,)) == (
        "unknown",
        ["retained_title_evidence_insufficient"],
        [],
    )


def test_explicit_creator_disagreement_vetoes_title_supported_plausible_match() -> None:
    source = _source(3, _preview(3))
    assert source.provenance is not None
    agreement = SimpleNamespace(outcome=Comparison.AGREEMENT)
    disagreement = SimpleNamespace(outcome=Comparison.DISAGREEMENT)
    candidate = SimpleNamespace(
        identity=source.provenance.edition_identity,
        work_identity=source.provenance.work_identity,
        claims=(
            SimpleNamespace(kind=ClaimKind.TITLE, links=(agreement,)),
            SimpleNamespace(kind=ClaimKind.CREATOR, links=(disagreement,)),
            SimpleNamespace(kind=ClaimKind.CONTRIBUTOR, links=(disagreement,)),
        ),
        evidence=(
            SimpleNamespace(
                kind=ProviderEvidenceKind.CONTRIBUTOR_IDENTITY,
                links=(disagreement,),
            ),
        ),
    )
    report = SimpleNamespace(
        audio=None,
        providers=(
            SimpleNamespace(
                provider=source.provenance.provider,
                candidates=(candidate,),
                query_kind=ProviderQueryKind.DISCOVERY,
            ),
        ),
        identifier_evidence=(),
        owner_link=None,
        local_claims=(),
    )
    assert _classify_sources(report, (source,)) == (
        "unknown",
        ["retained_creator_or_contributor_disagreement"],
        [],
    )


def test_creator_or_contributor_evidence_agreement_defeats_disagreement_noise() -> None:
    source = _source(3, _preview(3))
    assert source.provenance is not None
    agreement = SimpleNamespace(outcome=Comparison.AGREEMENT)
    disagreement = SimpleNamespace(outcome=Comparison.DISAGREEMENT)
    candidate = SimpleNamespace(
        identity=source.provenance.edition_identity,
        work_identity=source.provenance.work_identity,
        claims=(SimpleNamespace(kind=ClaimKind.TITLE, links=(agreement,)),),
        evidence=(
            SimpleNamespace(
                kind=ProviderEvidenceKind.AUTHOR_IDENTITY,
                links=(agreement, disagreement),
            ),
            SimpleNamespace(
                kind=ProviderEvidenceKind.CONTRIBUTOR_IDENTITY,
                links=(disagreement,),
            ),
        ),
    )
    report = SimpleNamespace(
        audio=None,
        providers=(
            SimpleNamespace(
                provider=source.provenance.provider,
                candidates=(candidate,),
                query_kind=ProviderQueryKind.DISCOVERY,
            ),
        ),
        identifier_evidence=(),
        owner_link=None,
        local_claims=(),
    )
    assert _classify_sources(report, (source,))[0] == "plausible_match"


def test_missing_creator_is_neutral_for_title_supported_plausible_match() -> None:
    source = _source(3, _preview(3))
    assert source.provenance is not None
    agreement = SimpleNamespace(outcome=Comparison.AGREEMENT)
    candidate = SimpleNamespace(
        identity=source.provenance.edition_identity,
        work_identity=source.provenance.work_identity,
        claims=(SimpleNamespace(kind=ClaimKind.TITLE, links=(agreement,)),),
        evidence=(),
    )
    report = SimpleNamespace(
        audio=None,
        providers=(
            SimpleNamespace(
                provider=source.provenance.provider,
                candidates=(candidate,),
                query_kind=ProviderQueryKind.DISCOVERY,
            ),
        ),
        identifier_evidence=(),
        owner_link=None,
        local_claims=(),
    )
    assert _classify_sources(report, (source,))[0] == "plausible_match"


def test_every_outcome_is_closed_and_does_not_project_hostile_values() -> None:
    payload = _preview(3)
    source = _source(3, payload)
    assert source.provenance is not None
    candidate = SimpleNamespace(
        identity=source.provenance.edition_identity,
        work_identity=source.provenance.work_identity,
        claims=(),
        evidence=(),
    )
    accepted = SimpleNamespace(
        provider=source.provenance.provider,
        candidate_identity=candidate.identity,
        work_identity=candidate.work_identity,
        relation=IdentifierRelation.ACCEPTED,
        reference="provider_" + "a" * 64,
    )
    report = SimpleNamespace(
        audio=None,
        providers=(
            SimpleNamespace(
                provider=source.provenance.provider, candidates=(candidate,)
            ),
        ),
        identifier_evidence=(accepted,),
        owner_link=None,
        local_claims=(),
    )
    with mock.patch(
        "mechanical_librarian.application.cover_identity.manifestation_publication_compatible",
        return_value=True,
    ):
        assert _classify_sources(report, (source,))[0] == "verified_manifestation_match"
    work_source = replace(
        source,
        provenance=replace(
            source.provenance, designation=CoverDesignation.WORK, edition_identity=None
        ),
    )
    associated = SimpleNamespace(
        **{**accepted.__dict__, "relation": IdentifierRelation.ASSOCIATED}
    )
    assert (
        _classify_sources(
            SimpleNamespace(
                audio=None,
                providers=report.providers,
                identifier_evidence=(associated,),
                owner_link=None,
            ),
            (work_source,),
        )[0]
        == "verified_work_match"
    )
    default_source = replace(
        work_source,
        provenance=replace(
            cast(CoverProvenance, work_source.provenance),
            designation=CoverDesignation.DEFAULT,
        ),
    )
    assert (
        _classify_sources(
            SimpleNamespace(
                audio=None,
                providers=report.providers,
                identifier_evidence=(associated,),
                owner_link=None,
            ),
            (default_source,),
        )[0]
        == "verified_work_match"
    )
    assert (
        _classify_sources(
            SimpleNamespace(
                audio=None,
                providers=report.providers,
                identifier_evidence=(),
                owner_link=None,
            ),
            (source,),
        )[0]
        == "unknown"
    )
    assert (
        _classify_sources(
            SimpleNamespace(audio=None, providers=(), identifier_evidence=()), (source,)
        )[0]
        == "unknown"
    )
    contradiction = SimpleNamespace(
        kind=ProviderEvidenceKind.EDITION_WORK_RELATION_CONTRADICTION
    )
    conflicting = SimpleNamespace(
        **{**candidate.__dict__, "evidence": (contradiction,)}
    )
    assert (
        _classify_sources(
            SimpleNamespace(
                audio=None,
                providers=(
                    SimpleNamespace(
                        provider=source.provenance.provider, candidates=(conflicting,)
                    ),
                ),
                identifier_evidence=(),
                owner_link=None,
            ),
            (source,),
        )[0]
        == "conflict"
    )


def test_deterministic_contradictions_and_title_supported_discovery() -> None:
    source = _source(3, _preview(3))
    assert source.provenance is not None
    candidate = SimpleNamespace(
        identity=source.provenance.edition_identity,
        work_identity=source.provenance.work_identity,
        claims=(),
        evidence=(),
    )
    identifier = SimpleNamespace(
        provider=source.provenance.provider,
        candidate_identity=candidate.identity,
        work_identity=candidate.work_identity,
        relation=IdentifierRelation.UNRELATED,
        reference="provider_" + "a" * 64,
    )
    provider = SimpleNamespace(
        provider=source.provenance.provider,
        candidates=(candidate,),
    )
    report = SimpleNamespace(
        audio=None,
        providers=(provider,),
        identifier_evidence=(identifier,),
        owner_link=None,
        local_claims=(),
    )
    assert _classify_sources(report, (source,)) == (
        "conflict",
        ["unrelated_identifier"],
        [identifier.reference],
    )

    disagreement = SimpleNamespace(
        outcome=Comparison.DISAGREEMENT,
        local_reference="local_" + "b" * 64,
    )
    mixed_agreement = SimpleNamespace(
        outcome=Comparison.AGREEMENT,
        local_reference="local_" + "f" * 64,
    )
    title = SimpleNamespace(
        kind=ClaimKind.TITLE,
        links=(disagreement, mixed_agreement),
        reference="provider_" + "c" * 64,
    )
    conflicting = SimpleNamespace(**{**candidate.__dict__, "claims": (title,)})
    report = SimpleNamespace(
        audio=None,
        providers=(
            SimpleNamespace(
                provider=source.provenance.provider,
                candidates=(conflicting,),
            ),
        ),
        identifier_evidence=(),
        owner_link=None,
        local_claims=(),
    )
    assert _classify_sources(report, (source,)) == (
        "plausible_match",
        [
            "provider_identity_without_explicit_identifier",
            "retained_title_agreement",
        ],
        [],
    )

    date_disagreement = SimpleNamespace(
        outcome=Comparison.DISAGREEMENT,
        local_reference="local_" + "9" * 64,
    )
    date_evidence = SimpleNamespace(
        kind=ProviderEvidenceKind.FIRST_PUBLICATION_DATE,
        links=(date_disagreement,),
    )
    conflicting_date = SimpleNamespace(
        **{
            **candidate.__dict__,
            "claims": (
                SimpleNamespace(
                    kind=ClaimKind.TITLE,
                    links=(mixed_agreement,),
                    reference="provider_" + "8" * 64,
                ),
            ),
            "evidence": (date_evidence,),
        }
    )
    report = SimpleNamespace(
        audio=None,
        providers=(
            SimpleNamespace(
                provider=source.provenance.provider,
                candidates=(conflicting_date,),
            ),
        ),
        identifier_evidence=(),
        owner_link=None,
        local_claims=(),
    )
    assert _classify_sources(report, (source,)) == (
        "plausible_match",
        [
            "provider_identity_without_explicit_identifier",
            "retained_title_agreement",
        ],
        [],
    )

    agreement = SimpleNamespace(
        outcome=Comparison.AGREEMENT,
        local_reference="local_" + "d" * 64,
    )
    agreeing = SimpleNamespace(
        **{
            **candidate.__dict__,
            "claims": (
                SimpleNamespace(
                    kind=ClaimKind.TITLE,
                    links=(agreement,),
                    reference="provider_" + "e" * 64,
                ),
            ),
        }
    )
    report = SimpleNamespace(
        audio=None,
        providers=(
            SimpleNamespace(
                provider=source.provenance.provider,
                candidates=(agreeing,),
            ),
        ),
        identifier_evidence=(),
        owner_link=None,
        local_claims=(),
    )
    assert _classify_sources(report, (source,)) == (
        "plausible_match",
        [
            "provider_identity_without_explicit_identifier",
            "retained_title_agreement",
        ],
        [],
    )

    accepted = SimpleNamespace(
        **{**identifier.__dict__, "relation": IdentifierRelation.ACCEPTED}
    )
    report = SimpleNamespace(
        audio=None,
        providers=(provider,),
        identifier_evidence=(accepted,),
        owner_link=None,
        local_claims=(),
    )
    with mock.patch(
        "mechanical_librarian.application.cover_identity.manifestation_publication_compatible",
        return_value=False,
    ):
        assert _classify_sources(report, (source,)) == (
            "conflict",
            ["manifestation_publication_incompatible"],
            [accepted.reference],
        )


def test_report_binds_exact_packet_candidates_and_emits_only_opaque_references() -> (
    None
):
    payloads = tuple(_preview(index) for index in range(1, 3))
    sources = tuple(
        _source(index, payload) for index, payload in enumerate(payloads, start=1)
    )
    report_document = _report(sources).to_json()
    report = MetadataReport.from_json(report_document)
    by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(sources, payloads, strict=True)
        if source.artifact is not None
    }
    packet = prepare_cover_packet(
        report_document, lambda artifact, _variant: by_artifact[artifact]
    )
    images = tuple(
        (item.reference, item.digest, item.payload) for item in packet.images
    )
    with mock.patch(
        "mechanical_librarian.application.cover_identity.MetadataReport.from_json",
        return_value=report,
    ):
        document = _classify_identity(
            report_document,
            packet.document,
            images,
            lambda artifact, _variant: by_artifact[artifact],
        ).document
    value = json.loads(document)
    assert value["schema_version"] == SCHEMA_VERSION
    assert (
        value["cover_packet_reference"]
        == json.loads(packet.document)["packet_reference"]
    )
    assert value["work_target_reference"].startswith("work_target_ref_")
    assert len(value["candidates"]) == 2
    assert all(row["outcome"] == "unknown" for row in value["candidates"])
    assert all(
        row["preview_reference"].startswith("cover_preview_ref_")
        for row in value["candidates"]
    )
    assert "Synthetic title" not in document
    assert "source-" not in document

    epub_payload = _preview(8)
    epub_source = _source(8, epub_payload, embedded=True)
    epub_report = _report((epub_source,))
    epub_packet = prepare_cover_packet(epub_report.to_json(), lambda *_: epub_payload)
    epub_images = tuple(
        (item.reference, item.digest, item.payload) for item in epub_packet.images
    )
    epub_document = json.loads(
        _classify_identity(
            epub_report.to_json(),
            epub_packet.document,
            epub_images,
            lambda *_: epub_payload,
        ).document
    )
    assert epub_document["candidates"][0]["outcome"] == "verified_manifestation_match"
    assert epub_document["candidates"][0]["reasons"] == ["source_bound_epub_cover"]

    shared_payload = _preview(9)
    foreign_source = _source(9, shared_payload)
    current_source = _source(10, shared_payload)
    foreign_report = _report((foreign_source,))
    current_report = _report((current_source,))
    assert foreign_source.artifact is not None
    foreign_packet = prepare_cover_packet(
        foreign_report.to_json(), lambda *_: shared_payload
    )
    foreign_images = tuple(
        (item.reference, item.digest, item.payload) for item in foreign_packet.images
    )
    with pytest.raises(ValueError, match="report binding"):
        classify_cover_identity(
            current_report.to_json(),
            foreign_packet.document,
            foreign_images,
            read_preview=lambda *_: shared_payload,
            work_identity_level=WorkIdentityLevel.IDENTIFIER,
        )


def test_typed_scenario_executes_and_redacts_invalid_report() -> None:
    payloads = tuple(_preview(index) for index in range(1, 3))
    sources = tuple(
        _source(index, payload) for index, payload in enumerate(payloads, start=1)
    )
    report = _report(sources)
    by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(sources, payloads, strict=True)
        if source.artifact is not None
    }

    def operation(*_args: object) -> str:
        return '{"ok":true}'

    operations = WorkbenchOperations(
        *(operation for _ in WorkbenchOperations.__dataclass_fields__)
    )
    operations = replace(
        operations,
        reopen_metadata_report=lambda *_: report.to_json(),
        reopen_cover_preview=(
            lambda _db, _artifacts, _report, artifact, _variant: by_artifact[artifact]
        ),
    )
    with WorkbenchContext.temporary() as context:
        result = execute(context, CoverIdentityRequest(report.report_id), operations)
        document = json.loads(
            context.path("artifacts/" + result.artifacts[0]).read_text(encoding="utf-8")
        )
        assert result.name == "cover-identity-report"
        assert len(document["candidates"]) == 2

        invalid = replace(
            operations,
            reopen_metadata_report=(
                lambda *_: '{"private":"/untrusted/private/value"}'
            ),
        )
        with pytest.raises(WorkbenchFailure) as caught:
            execute(context, CoverIdentityRequest(report.report_id), invalid)
        assert caught.value.category == "invalid"
        assert "private" not in str(caught.value)


def _policy_documents(count: int = 3):
    profile_payload = b'{"profile":"synthetic"}'
    payloads = tuple(_preview(index) for index in range(1, count + 1))
    sources = tuple(
        _source(index, payload) for index, payload in enumerate(payloads, 1)
    )
    report = _report(sources)
    by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(sources, payloads, strict=True)
        if source.artifact is not None
    }
    packet = prepare_cover_packet(
        report.to_json(), lambda artifact, _variant: by_artifact[artifact]
    )
    images = tuple(
        (value.reference, value.digest, value.payload) for value in packet.images
    )
    packet_value = json.loads(packet.document)
    candidates = packet_value["candidates"]
    identity = {
        "candidates": [
            {
                "candidate_reference": candidate["reference"],
                "evidence_references": [],
                "outcome": "verified_work_match",
                "preview_reference": _preview_reference(
                    packet_value["packet_reference"], candidate
                ),
                "reasons": ["work_identity_verified"],
            }
            for candidate in candidates
        ],
        "classifier_reference": _CLASSIFIER_REFERENCE,
        "cover_packet_reference": packet_value["packet_reference"],
        "report_reference": "report_" + "a" * 64,
        "schema_version": SCHEMA_VERSION,
        "work_identity_level": "identifier",
        "work_target_reference": "work_target_ref_" + "b" * 64,
    }
    references = tuple(candidate["reference"] for candidate in candidates)
    observation = {
        "attempt_evidence": [{"dispatched": True}],
        "cover_packet_reference": packet_value["packet_reference"],
        "instruction_sha256": hashlib.sha256(INSTRUCTION.encode()).hexdigest(),
        "observations": [
            {
                "candidate_reference": candidate["reference"],
                **{name: values[0][0] for name, values in TAXONOMY},
                "preview_sha256": candidate["preview_sha256"],
                "preview_variant": candidate["preview_variant"],
            }
            for candidate in candidates
        ],
        "observer_reference": _observer_reference(
            profile_payload,
            hashlib.sha256(INSTRUCTION.encode()).hexdigest(),
            hashlib.sha256(_output_schema(references).encode()).hexdigest(),
        ),
        "output_schema_sha256": hashlib.sha256(
            _output_schema(references).encode()
        ).hexdigest(),
        "schema_version": OBSERVATION_SCHEMA_VERSION,
        "taxonomy_reference": TAXONOMY_REFERENCE,
    }
    return (
        report.to_json(),
        packet,
        images,
        identity,
        observation,
        references,
        lambda artifact, _variant: by_artifact[artifact],
    )


def _adjudicate(
    policy: CoverPolicy = CoverPolicy(),
    *,
    identity_mutation: object | None = None,
    observation_mutation: object | None = None,
    observation_available: bool = True,
    profile_payload: bytes = b'{"profile":"synthetic"}',
    provider_fetching: bool = False,
) -> dict[str, Any]:
    (
        report_document,
        packet,
        images,
        identity,
        observation,
        _references,
        read_preview,
    ) = _policy_documents()
    if identity_mutation is not None:
        assert callable(identity_mutation)
        identity_mutation(identity)
    if observation_mutation is not None:
        assert callable(observation_mutation)
        observation_mutation(observation)
    with mock.patch(
        "mechanical_librarian.application.cover_policy.classify_cover_identity",
        return_value=SimpleNamespace(document=canonical_json(identity)),
    ):
        result = adjudicate_cover_policy(
            report_document,
            packet.document,
            images,
            canonical_json(observation) if observation_available else None,
            policy,
            profile_payload=(profile_payload if observation_available else None),
            read_preview=read_preview,
            work_identity_level=WorkIdentityLevel.IDENTIFIER,
            provider_fetching=provider_fetching,
        )
    return json.loads(result.document)


def test_closed_policy_is_content_bound_and_plain_policy_uses_packet_order() -> None:
    report = _adjudicate()
    assert report["status"] == "recommended"
    assert (
        report["recommended_candidate_reference"]
        == report["acceptable_candidate_references"][0]
    )
    assert report["reasons"] == ["deterministic_confirmed_order"]
    assert report["schema_version"] == COVER_POLICY_REPORT_SCHEMA
    assert report["actual_target_state"] == "known_empty"
    assert report["owner_ready"] is True
    assert report["observation_taxonomy_reference"] == TAXONOMY_REFERENCE
    assert CoverPolicy().reference != CoverPolicy(avoid_promotional_text=True).reference
    with pytest.raises(ValueError):
        CoverPolicy(avoid_promotional_text=1)


def test_the_report_stage_fills_an_empty_target_or_reports_why_it_did_not() -> None:
    # An empty target with confirmed candidates is filled with the stage's choice.
    filled = _adjudicate()
    assert filled["reasons"] == ["deterministic_confirmed_order"]
    assert (filled["stage"]["outcome"], filled["stage"]["reason"]) == ("fill", None)
    assert filled["stage"]["choice"] == filled["recommended_candidate_reference"]
    # While a provider is still fetching, the stage stands but recommends nothing.
    fetching = _adjudicate(provider_fetching=True)
    assert fetching["reasons"] == ["provider_fetching"]
    assert fetching["recommended_candidate_reference"] is None
    assert fetching["stage"]["outcome"] == "fill"

    def _unconfirmed(identity: dict[str, Any]) -> None:
        for candidate in identity["candidates"]:
            candidate["outcome"] = "unknown"

    # With no confirmed candidate there is nothing to fill from.
    empty = _adjudicate(identity_mutation=_unconfirmed)
    assert empty["reasons"] == ["no_confirmed_candidates"]
    assert empty["recommended_candidate_reference"] is None
    assert (empty["stage"]["outcome"], empty["stage"]["choice"]) == ("empty", None)


def _language_source(
    index: int,
    original: bytes,
    language: str | None,
    *,
    incumbent: bool = False,
    preview: int | None = None,
) -> tuple[CoverSource, bytes]:
    payload = _preview(index if preview is None else preview)
    kind = CoverSourceKind.ABS if incumbent else CoverSourceKind.HARDCOVER
    return (
        CoverSource(
            cover_source_id(kind, f"source-{index}"),
            kind,
            CoverSourceState.RETRIEVED,
            CoverArtifact.create(original, payload, "image/png", 900, 900),
            provenance=None
            if incumbent
            else CoverProvenance(
                kind.value,
                CoverDesignation.EXACT_EDITION,
                f"work-{index}",
                f"edition-{index}",
                context=()
                if language is None
                else (CoverContext(CoverContextField.LANGUAGE, language),),
            ),
        ),
        payload,
    )


def _language_stage(
    library_languages: tuple[str, ...], current_label: str | None = "fr"
) -> tuple[dict[str, Any], str]:
    """Adjudicate a real audiobook report whose current cover and one candidate are French.

    Only audiobook reports carry library languages. The current cover shares
    its original with a provider source labelled ``current_label``; one other
    candidate is French and one has no language label.
    """
    built = (
        _language_source(1, b"original-current", None, incumbent=True),
        _language_source(2, b"original-current", current_label, preview=1),
        _language_source(3, b"original-french", "fr"),
        _language_source(4, b"original-plain", None),
    )
    base = asserted_asin_report(provider_duration="58200.000")
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        audio=base.audio,
        cover_sources=tuple(
            sorted((source for source, _ in built), key=lambda value: value.source_id)
        ),
        library_languages=library_languages,
    )
    french = cover_source_reference(report.report_id, built[2][0].source_id)
    return _verified_stage(report, built), french


def _verified_stage(
    report: MetadataReport, built: tuple[tuple[CoverSource, bytes], ...]
) -> dict[str, Any]:
    """Adjudicate a real report's stage with every candidate a verified work match."""
    by_artifact = {
        cast("CoverArtifact", source.artifact).artifact_id: payload
        for source, payload in built
    }
    packet = prepare_cover_packet(
        report.to_json(), lambda artifact, _variant: by_artifact[artifact]
    )
    packet_value = json.loads(packet.document)
    identity = {
        "candidates": [
            {
                "candidate_reference": candidate["reference"],
                "evidence_references": [],
                "outcome": "verified_work_match",
                "preview_reference": _preview_reference(
                    packet_value["packet_reference"], candidate
                ),
                "reasons": ["work_identity_verified"],
            }
            for candidate in packet_value["candidates"]
        ],
        "classifier_reference": _CLASSIFIER_REFERENCE,
        "cover_packet_reference": packet_value["packet_reference"],
        "report_reference": "report_" + "a" * 64,
        "schema_version": SCHEMA_VERSION,
        "work_identity_level": WorkIdentityLevel.IDENTIFIER.value,
        "work_target_reference": "work_target_ref_" + "b" * 64,
    }
    with mock.patch(
        "mechanical_librarian.application.cover_policy.classify_cover_identity",
        return_value=SimpleNamespace(document=canonical_json(identity)),
    ):
        result = adjudicate_cover_policy(
            report.to_json(),
            packet.document,
            tuple(
                (value.reference, value.digest, value.payload)
                for value in packet.images
            ),
            None,
            CoverPolicy(),
            read_preview=lambda artifact, _variant: by_artifact[artifact],
            work_identity_level=WorkIdentityLevel.IDENTIFIER,
        )
    return cast("dict[str, Any]", json.loads(result.document)["stage"])


@pytest.mark.parametrize(
    ("library_languages", "flagged"),
    (
        # Outside the library's languages: the French candidate is excluded,
        # and the current cover, whose original a French source shows, has the
        # edition-language fault with the language named.
        (("en",), True),
        # A compatible library language flags nothing.
        (("fr",), False),
        # With no library languages the rule does nothing (#1363 Q4).
        ((), False),
    ),
)
def test_the_edition_language_rule_reads_the_library_languages(
    library_languages: tuple[str, ...], flagged: bool
) -> None:
    stage, french = _language_stage(library_languages)
    excluded = {
        item["reference"]
        for item in stage["exclusions"]
        if item["exclusion"] == "edition_language"
    }
    assert (french in excluded) is flagged
    assert ("edition_language" in stage["issues"]) is flagged
    assert stage["language"] == ("French" if flagged else None)


@pytest.mark.parametrize(
    ("current_label", "language"),
    (("Elvish", "Elvish"), (None, None)),
    ids=("label_with_no_known_name", "unlabelled"),
)
def test_the_current_covers_language_is_its_own_sources_label(
    current_label: str | None, language: str | None
) -> None:
    # A label no language name is known for is given as the source states it
    # (#1363 Q4). A current cover whose own source labels none has no language
    # issue, although another candidate is French.
    stage, french = _language_stage(("en",), current_label)
    assert {"exclusion": "edition_language", "reference": french} in stage["exclusions"]
    assert ("edition_language" in stage["issues"]) is (language is not None)
    assert stage["language"] == language


def _picture_source(
    index: int,
    size: tuple[int, int],
    *,
    picture: int | None = None,
    incumbent: bool = False,
    measures: CoverMeasures | None = None,
) -> tuple[CoverSource, bytes]:
    """One original at ``size``; sources naming one ``picture`` share its preview."""
    payload = _preview(index if picture is None else picture)
    source = _source(index, payload, incumbent=incumbent)
    return (
        replace(
            source,
            artifact=CoverArtifact.create(
                f"original-{index}".encode(),
                payload,
                "image/png",
                *size,
                measures=measures,
            ),
        ),
        payload,
    )


def test_two_originals_of_one_picture_and_size_fill_an_empty_cover() -> None:
    built = (
        _picture_source(1, (600, 900)),
        _picture_source(2, (600, 900), picture=1),
    )
    stage = _verified_stage(_report(tuple(source for source, _ in built)), built)
    assert stage["outcome"] == "fill"
    assert stage["choice"] is not None


def test_the_largest_copy_of_the_current_picture_cures_an_undersized_cover() -> None:
    # Two other originals show the current cover's picture. The reviewed cover
    # of another picture is larger still, but it has no measures, so nothing
    # says it is a copy of the current one.
    measures = CoverMeasures(
        "0" * 16, "0" * 16, (1,) * COLOUR_BINS, (0,) * LAYOUT_VALUES
    )
    largest = _picture_source(3, (1200, 1800), picture=1, measures=measures)
    built = (
        _picture_source(1, (200, 300), incumbent=True, measures=measures),
        _picture_source(2, (600, 900), picture=1, measures=measures),
        largest,
        _picture_source(4, (1400, 2100)),
    )
    report = _report(tuple(source for source, _ in built))
    stage = _verified_stage(report, built)
    assert (stage["outcome"], stage["reason"]) == ("replace", "below_floor")
    assert stage["choice"] == cover_source_reference(
        report.report_id, largest[0].source_id
    )


_TRILOGY = "The Example Trilogy"
_VOLUME = "Example Book One"


def _omnibus_record(
    index: int, work_title: str, edition_title: str | None = None
) -> ProviderCandidate:
    identity = f"hardcover-edition-{index}"
    titles = ((work_title, ClaimScope.WORK), (edition_title, ClaimScope.EDITION))
    return ProviderCandidate(
        identity,
        f"hardcover-work-{index}",
        tuple(
            ProviderClaim.create(
                provider="hardcover",
                candidate=identity,
                kind=ClaimKind.TITLE,
                value=title,
                state=FieldState.VALID,
                scope=scope,
                applicability="not_applicable",
                raw_order=order,
            )
            for order, (title, scope) in enumerate(titles)
            if title is not None
        ),
    )


def _omnibus_source(
    index: int,
    width: int,
    height: int,
    *,
    embedded: bool = False,
    designation: CoverDesignation = CoverDesignation.EXACT_EDITION,
    record: int | None = None,
) -> tuple[CoverSource, bytes]:
    payload = _preview(index)
    kind = CoverSourceKind.EPUB if embedded else CoverSourceKind.HARDCOVER
    return (
        CoverSource(
            cover_source_id(kind, f"{kind.value}:omnibus:{index}"),
            kind,
            CoverSourceState.RETRIEVED,
            CoverArtifact.create(
                f"original-{index}".encode(), payload, "image/png", width, height
            ),
            provenance=None
            if embedded
            else CoverProvenance(
                "hardcover",
                designation,
                f"hardcover-work-{record or index}",
                None
                if designation is CoverDesignation.WORK
                else f"hardcover-edition-{record or index}",
            ),
        ),
        payload,
    )


def _omnibus_stage(
    title: str,
    sequence: str | None,
    library: str | None = None,
    volume: str = _VOLUME,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Adjudicate a real ebook report with an empty cover and seven candidates.

    Each provider cover is bound to its own provider record: (a) titled as the
    omnibus, (b) titled as one volume and the largest, so first in order, (c)
    titled as one volume for its work but as the omnibus for its edition, and
    (d) titled as the omnibus for its work, so no title majority holds the
    stage, but as one volume for its edition. (e) is the file's own cover,
    bound to no record. (f) is a work cover whose record is titled like (c): a
    work cover is read by its work title only. (g) is a related edition cover
    bound to (d)'s record (a provider returns at most five), read like (d).
    """
    built = (
        _omnibus_source(1, 600, 900),
        _omnibus_source(2, 1000, 1500),
        _omnibus_source(3, 500, 750),
        _omnibus_source(4, 400, 600),
        _omnibus_source(5, 350, 525, embedded=True),
        _omnibus_source(6, 450, 675, designation=CoverDesignation.WORK),
        _omnibus_source(
            7, 420, 630, designation=CoverDesignation.RELATED_EDITION, record=4
        ),
    )
    local = tuple(
        LocalClaim.create(
            kind=ClaimKind.SERIES_SEQUENCE,
            observed=value,
            canonical=value,
            excerpt=value,
            scope=ClaimScope.WORK,
            basis="package_metadata",
            applicability="not_applicable",
            checksum="not_applicable",
            applicability_basis="not_applicable",
        )
        for value in (() if sequence is None else (sequence,))
    )
    fields = tuple(
        TargetField(
            TargetDestination.SERIES,
            TargetFieldState.VALUE,
            (TargetSeries("Example", library),),
        )
        if library is not None and field.destination is TargetDestination.SERIES
        else field
        for field in default_target_fields(title)
    )
    report = MetadataReport.create(
        target=TargetFacts("synthetic", "books", "item", fields),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=local,
        local_reasons=("no_opening_claims",),
        providers=(
            ProviderObservation(
                "hardcover",
                ProviderStatus.CANDIDATES,
                candidates=(
                    _omnibus_record(1, _TRILOGY),
                    _omnibus_record(2, volume),
                    _omnibus_record(3, volume, _TRILOGY),
                    _omnibus_record(4, _TRILOGY, volume),
                    _omnibus_record(6, volume, _TRILOGY),
                ),
                query_kind=ProviderQueryKind.DISCOVERY,
                authority="hardcover",
            ),
        ),
        cover_sources=tuple(
            sorted((source for source, _ in built), key=lambda value: value.source_id)
        ),
    )
    references = tuple(
        cover_source_reference(report.report_id, source.source_id)
        for source, _ in built
    )
    return _verified_stage(report, built), references


@pytest.mark.parametrize(
    ("title", "sequence", "library", "omnibus", "outcome"),
    (
        # The library title names a collection and no one volume, and neither
        # the file nor the library states a single position: an omnibus.
        (_TRILOGY, None, None, True, "fill"),
        # A range position is no single volume's.
        (_TRILOGY, "1-3", "1-3", True, "fill"),
        # A single local series position makes the file one volume.
        (_TRILOGY, "2", None, False, "fill"),
        (_TRILOGY, "2.5", None, False, "fill"),
        # So does a single position in the library's own series.
        (_TRILOGY, None, "2", False, "fill"),
        # A collection-marked title that names one volume is that volume. No
        # record carries this title, so the title result holds the stage.
        ("The Example Trilogy, Book 2", None, None, False, "hold"),
        # A title with no collection mark is never an omnibus.
        ("The Example Bridge", None, None, False, "hold"),
    ),
    ids=(
        "omnibus",
        "range_positions",
        "local_position",
        "local_decimal_position",
        "library_position",
        "volume_cue",
        "unmarked_title",
    ),
)
def test_the_omnibus_rule_reads_the_library_title_and_the_bound_records(
    title: str, sequence: str | None, library: str | None, omnibus: bool, outcome: str
) -> None:
    """#2385: an omnibus never takes one member volume's cover (ADR-0093 rule 5)."""
    stage, (whole, volume, _edition, member, _own, work, related) = _omnibus_stage(
        title, sequence, library
    )
    assert stage["outcome"] == outcome
    if omnibus:
        # (b), (d), (f) and (g) are volumes' covers: (c)'s, (d)'s and (g)'s
        # edition titles are read first, (f)'s is not, and (e) is bound to no
        # titled record.
        assert sorted(stage["exclusions"], key=lambda item: item["reference"]) == [
            {"exclusion": "omnibus_volume", "reference": reference}
            for reference in sorted((volume, member, work, related))
        ]
        assert stage["choice"] == whole
    else:
        assert stage["exclusions"] == []
        assert stage["choice"] == (volume if outcome == "fill" else None)


@pytest.mark.parametrize(
    "volume",
    (
        "The Example Trilogy, Book 1",
        "The Example Trilogy, Book One",
        "Example Book One (The Example Trilogy #1)",
        "The Example Trilogy, Vol. 1",
    ),
)
def test_a_volume_record_that_names_its_set_still_titles_one_volume(
    volume: str,
) -> None:
    """#2385: a record title is read as the library title is, so a title that
    names its set and one volume in it titles that volume (ADR-0093 rule 5)."""
    stage, (whole, first, _edition, member, _own, work, related) = _omnibus_stage(
        _TRILOGY, None, volume=volume
    )
    assert stage["outcome"] == "fill"
    assert sorted(stage["exclusions"], key=lambda item: item["reference"]) == [
        {"exclusion": "omnibus_volume", "reference": reference}
        for reference in sorted((first, member, work, related))
    ]
    assert stage["choice"] == whole


@pytest.mark.parametrize(
    ("title", "record_titles", "outcome"),
    (
        # Two records name two other books, so the title is a material
        # conflict and the owner settles it before any cover is taken.
        ("Current Title", ("Another Book", "Third Book"), "hold"),
        # One uncorroborated record is no material conflict.
        ("Current Title", ("Another Book",), "fill"),
        # A book with no library title has none for a record to differ from.
        (None, ("Another Book", "Third Book"), "fill"),
    ),
    ids=("two_other_books", "one_uncorroborated_record", "no_library_title"),
)
def test_only_a_material_title_conflict_holds_the_cover(
    title: str | None, record_titles: tuple[str, ...], outcome: str
) -> None:
    """ADR-0093: a library title naming another book holds cover selection."""
    built = tuple(
        _omnibus_source(index, 600, 900)
        for index, _ in enumerate(record_titles, start=1)
    )
    fields = tuple(
        TargetField(field.destination, TargetFieldState.VALUE, "Example Press")
        if field.destination is TargetDestination.PUBLISHER
        else field
        for field in default_target_fields(title)
    )
    report = MetadataReport.create(
        target=TargetFacts("synthetic", "books", "item", fields),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(),
        local_reasons=("no_opening_claims",),
        providers=(
            ProviderObservation(
                "hardcover",
                ProviderStatus.CANDIDATES,
                candidates=tuple(
                    _omnibus_record(index, record_title)
                    for index, record_title in enumerate(record_titles, start=1)
                ),
                query_kind=ProviderQueryKind.DISCOVERY,
                authority="hardcover",
            ),
        ),
        cover_sources=tuple(
            sorted((source for source, _ in built), key=lambda value: value.source_id)
        ),
    )
    stage = _verified_stage(report, built)
    assert stage["outcome"] == outcome
    assert (stage["reason"] == "title_names_other_work") is (outcome == "hold")


@pytest.mark.parametrize(
    ("dimension", "value"),
    (
        ("placeholder", "present"),
        ("reproduction", "degraded"),
        ("overlay_marking", "present"),
        ("format_branding", "audiobook"),
        ("explicit_imagery", "explicit"),
        ("cover_text_language", "non_english"),
        ("series_styling", "omnibus_or_set"),
        ("thumbnail_legibility", "illegible"),
    ),
)
def test_new_observation_dimensions_cannot_change_policy(
    dimension: str, value: str
) -> None:
    baseline = _adjudicate()
    changed = _adjudicate(
        observation_mutation=lambda document: document["observations"][0].update(
            {dimension: value}
        )
    )

    for name in (
        "acceptable_candidate_references",
        "recommended_candidate_reference",
        "reasons",
        "status",
    ):
        assert changed[name] == baseline[name]


def test_active_provider_fetching_retains_ranked_candidates_but_abstains() -> None:
    report = _adjudicate(provider_fetching=True)

    assert report["status"] == "abstained"
    assert report["recommended_candidate_reference"] is None
    assert len(report["acceptable_candidate_references"]) == 3
    assert report["reasons"] == ["provider_fetching"]


def _use_legacy_observation(value: dict[str, object], schema_version: str) -> None:
    observations = value["observations"]
    assert isinstance(observations, list)
    names = tuple(name for name, _values in LEGACY_TAXONOMY)
    for row in observations:
        assert isinstance(row, dict)
        for name in tuple(row):
            if name not in {
                "candidate_reference",
                "preview_sha256",
                "preview_variant",
                *names,
            }:
                row.pop(name)
    references = tuple(row["candidate_reference"] for row in observations)
    schema_document = _output_schema(
        references,
        taxonomy=LEGACY_TAXONOMY,
        schema_version=LEGACY_OUTPUT_SCHEMA_VERSION,
    )
    schema_sha256 = hashlib.sha256(schema_document.encode()).hexdigest()
    instruction_sha256 = (
        LEGACY_INSTRUCTION_SHA256
        if schema_version == "cover-observation-report-v1"
        else PREVIOUS_INSTRUCTION_SHA256
    )
    if schema_version == "cover-observation-report-v1":
        value.pop("attempt_evidence")
    value.update(
        instruction_sha256=instruction_sha256,
        observer_reference=_observer_reference(
            b'{"profile":"synthetic"}',
            instruction_sha256,
            schema_sha256,
            LEGACY_TAXONOMY_REFERENCE,
        ),
        output_schema_sha256=schema_sha256,
        schema_version=schema_version,
        taxonomy_reference=LEGACY_TAXONOMY_REFERENCE,
    )


@pytest.mark.parametrize(
    "schema_version", ("cover-observation-report-v1", PREVIOUS_SCHEMA_VERSION)
)
def test_legacy_observation_versions_remain_admitted(schema_version: str) -> None:
    legacy = _adjudicate(
        observation_mutation=lambda value: _use_legacy_observation(
            value, schema_version
        )
    )
    assert legacy["status"] == "recommended"
    assert legacy["observation_taxonomy_reference"] == LEGACY_TAXONOMY_REFERENCE


def test_observation_versions_and_attempt_evidence_fail_closed() -> None:
    with pytest.raises(ValueError):
        _adjudicate(profile_payload=b'{"profile":"different"}')
    with pytest.raises(ValueError):
        _adjudicate(
            observation_mutation=lambda value: (
                value.pop("attempt_evidence"),
                value.update(schema_version="cover-observation-report-v1"),
            )
        )
    with pytest.raises(ValueError):
        _adjudicate(observation_mutation=lambda value: value.pop("attempt_evidence"))
    with pytest.raises(ValueError):
        _adjudicate(
            observation_mutation=lambda value: value.update(
                attempt_evidence=[
                    {
                        "diagnostic_bytes": 17,
                        "diagnostic_sha256": int("1" * 64),
                        "dispatched": True,
                        "failure_code": "local_cli_abort",
                    },
                    {"dispatched": True},
                ]
            )
        )


def _aborted_attempt(diagnostic_bytes: int) -> dict[str, object]:
    return {
        "diagnostic_bytes": diagnostic_bytes,
        "diagnostic_sha256": "a" * 64,
        "dispatched": True,
        "failure_code": "local_cli_abort",
    }


@pytest.mark.parametrize("diagnostic_bytes", (1, 2_147_483_647))
def test_an_answer_that_took_a_second_attempt_is_admitted(
    diagnostic_bytes: int,
) -> None:
    def retried(value: dict[str, Any]) -> None:
        value["attempt_evidence"] = [
            _aborted_attempt(diagnostic_bytes),
            {"dispatched": True},
        ]

    assert _adjudicate(observation_mutation=retried)["status"] == "recommended"


@pytest.mark.parametrize(
    "attempts",
    (
        [],
        [{"dispatched": True}] * 3,
        [_aborted_attempt(2_147_483_648), {"dispatched": True}],
    ),
    ids=("no_attempt", "three_attempts", "diagnostic_past_the_bound"),
)
def test_attempt_evidence_outside_the_one_retry_is_refused(
    attempts: list[dict[str, object]],
) -> None:
    with pytest.raises(ValueError, match="cover observation report is invalid"):
        _adjudicate(
            observation_mutation=lambda value: value.update(attempt_evidence=attempts)
        )


def test_observation_error_precedence_is_stable_across_document_schema_and_profile() -> (
    None
):
    _, packet, _, _, observation, references, _ = _policy_documents()
    packet_value = json.loads(packet.document)
    candidates = packet_value["candidates"]

    def read(document: str, profile: object) -> dict[str, object]:
        return _observation_rows(
            document,
            packet_value["packet_reference"],
            candidates,
            references,
            cast("Any", profile),
        )

    def rejects(document: str, profile: object, message: str) -> None:
        with pytest.raises(ValueError, match=f"^{re.escape(message)}$"):
            read(document, profile)

    current = canonical_json(observation)
    invalid_documents = (
        "{",
        "[]",
        current.replace(
            '{"attempt_evidence":', '{"attempt_evidence":[],"attempt_evidence":', 1
        ),
        json.dumps(observation),
    )
    for document in invalid_documents:
        for profile in (None, object(), b'{"profile":"synthetic"}'):
            rejects(document, profile, "cover observation document is invalid")

    for schema_value in (
        None,
        1,
        "cover-observation-report-v999",
        RETAINED_V3_INSTRUCTION_SHA256,
    ):
        invalid_schema = dict(observation)
        if schema_value is None:
            invalid_schema.pop("schema_version")
        else:
            invalid_schema["schema_version"] = schema_value
        for profile in (None, object(), b'{"profile":"synthetic"}'):
            rejects(
                canonical_json(invalid_schema),
                profile,
                "cover observation report is invalid",
            )

    matching_profile = b'{"profile":"synthetic"}'
    for schema_version in (
        "cover-observation-report-v1",
        PREVIOUS_SCHEMA_VERSION,
        OBSERVATION_SCHEMA_VERSION,
    ):
        recognized = json.loads(canonical_json(observation))
        if schema_version != OBSERVATION_SCHEMA_VERSION:
            _use_legacy_observation(recognized, schema_version)
        malformed = dict(recognized)
        malformed.pop("observations")
        for document in (canonical_json(malformed), canonical_json(recognized)):
            for profile in (None, object()):
                rejects(document, profile, "cover observation profile is invalid")
        rejects(
            canonical_json(malformed),
            matching_profile,
            "cover observation report is invalid",
        )
        assert (
            read(canonical_json(recognized), matching_profile)["schema_version"]
            == schema_version
        )
        rejects(
            canonical_json(recognized),
            b'{"profile":"different"}',
            "cover observation report is invalid",
        )


@pytest.mark.parametrize(
    ("name", "policy", "mutation"),
    (
        (
            "promotional present",
            CoverPolicy(avoid_promotional_text=True),
            lambda value: value["observations"][0].update(promotional_text="present"),
        ),
        (
            "promotional unknown",
            CoverPolicy(avoid_promotional_text=True),
            lambda value: value["observations"][0].update(promotional_text="unknown"),
        ),
        (
            "tie-in present",
            CoverPolicy(avoid_tie_in_branding=True),
            lambda value: value["observations"][0].update(tie_in_branding="present"),
        ),
        (
            "tie-in unknown",
            CoverPolicy(avoid_tie_in_branding=True),
            lambda value: value["observations"][0].update(tie_in_branding="unknown"),
        ),
        (
            "minimal preferred",
            CoverPolicy(prefer_minimal_composition=True),
            lambda value: value["observations"][2].update(composition="minimal"),
        ),
        (
            "composition unknown",
            CoverPolicy(prefer_minimal_composition=True),
            lambda value: value["observations"][0].update(composition="unknown"),
        ),
    ),
    ids=(
        "promotional_present",
        "promotional_unknown",
        "tie_in_present",
        "tie_in_unknown",
        "minimal_preferred",
        "composition_unknown",
    ),
)
def test_each_closed_policy_value_is_advisory_to_deterministic_authority(
    name: str, policy, mutation
) -> None:
    report = _adjudicate(policy, observation_mutation=mutation)
    assert report["status"] == "recommended"
    assert report["reasons"] == ["deterministic_confirmed_order"]
    assert len(report["acceptable_candidate_references"]) == 3
    assert name


def test_identity_and_empty_policy_sets_fail_closed() -> None:
    conflict = _adjudicate(
        identity_mutation=lambda value: value["candidates"][0].update(
            outcome="conflict"
        )
    )
    assert len(conflict["acceptable_candidate_references"]) == 2
    assert conflict["reasons"] == ["deterministic_confirmed_order"]

    unknown_excluded = _adjudicate(
        identity_mutation=lambda value: value["candidates"][0].update(outcome="unknown")
    )
    assert unknown_excluded["status"] == "recommended"
    assert len(unknown_excluded["acceptable_candidate_references"]) == 2
    assert unknown_excluded["reasons"] == ["deterministic_confirmed_order"]

    none_known = _adjudicate(
        identity_mutation=lambda value: [
            candidate.update(outcome="unknown") for candidate in value["candidates"]
        ]
    )
    assert none_known["status"] == "abstained"
    assert none_known["reasons"] == ["no_confirmed_candidates"]

    mixed_exclusions = _adjudicate(
        identity_mutation=lambda value: (
            value["candidates"][0].update(outcome="unknown"),
            value["candidates"][1].update(outcome="conflict"),
        )
    )
    assert mixed_exclusions["status"] == "recommended"
    assert len(mixed_exclusions["acceptable_candidate_references"]) == 1
    assert mixed_exclusions["reasons"] == ["deterministic_confirmed_order"]

    none_eligible = _adjudicate(
        identity_mutation=lambda value: [
            candidate.update(outcome="conflict") for candidate in value["candidates"]
        ]
    )
    assert none_eligible["status"] == "abstained"
    assert none_eligible["reasons"] == ["no_confirmed_candidates"]

    none_acceptable = _adjudicate(
        CoverPolicy(avoid_promotional_text=True),
        observation_mutation=lambda value: [
            observation.update(promotional_text="present")
            for observation in value["observations"]
        ],
    )
    assert none_acceptable["status"] == "recommended"
    assert none_acceptable["reasons"] == ["deterministic_confirmed_order"]


@pytest.mark.parametrize("tie_in", ("absent", "present", "unknown"))
@pytest.mark.parametrize("promotional", ("absent", "present", "unknown"))
def test_combined_advisory_policy_never_changes_deterministic_authority(
    promotional: str, tie_in: str
) -> None:
    policy = CoverPolicy(
        avoid_promotional_text=True,
        avoid_tie_in_branding=True,
    )
    report = _adjudicate(
        policy,
        observation_mutation=lambda value: value["observations"][0].update(
            promotional_text=promotional,
            tie_in_branding=tie_in,
        ),
    )
    assert report["status"] == "recommended"
    assert len(report["acceptable_candidate_references"]) == 3
    assert report["reasons"] == ["deterministic_confirmed_order"]


def test_unavailable_real_observations_leave_deterministic_authority_available() -> (
    None
):
    report = _adjudicate(observation_available=False)
    assert report["status"] == "recommended"
    assert report["reasons"] == ["deterministic_confirmed_order"]
    assert len(report["acceptable_candidate_references"]) == 3
    assert report["observation_report_sha256"] is None
    assert report["recommended_candidate_reference"] is not None


def test_identity_is_recomputed_from_exact_report_evidence() -> None:
    (
        report_document,
        packet,
        images,
        _identity,
        observation,
        _references,
        read_preview,
    ) = _policy_documents()
    report = json.loads(
        adjudicate_cover_policy(
            report_document,
            packet.document,
            images,
            canonical_json(observation),
            CoverPolicy(),
            profile_payload=b'{"profile":"synthetic"}',
            read_preview=read_preview,
            work_identity_level=WorkIdentityLevel.IDENTIFIER,
        ).document
    )
    assert report["status"] == "abstained"
    assert report["reasons"] == ["no_confirmed_candidates"]


@pytest.mark.parametrize(
    "mutation",
    (
        lambda observation: observation.update(
            observer_reference="cover_observer_" + "0" * 64
        ),
        lambda observation: observation.update(
            taxonomy_reference="cover_taxonomy_" + "0" * 64
        ),
        lambda observation: observation["observations"][0].update(
            candidate_reference="cover_ref_" + "0" * 64
        ),
        lambda observation: observation["observations"].__setitem__(
            1, observation["observations"][0]
        ),
        lambda observation: observation["observations"][0].update(
            preview_sha256="0" * 64
        ),
        lambda observation: observation["observations"][0].update(
            medium="/private/hostile"
        ),
        lambda observation: observation.update(
            attempt_evidence=[
                {
                    "diagnostic_bytes": 1,
                    "diagnostic_sha256": "a" * 64,
                    "dispatched": True,
                    "failure_code": "runtime",
                },
                {"dispatched": True},
            ]
        ),
    ),
    ids=(
        "unknown_observer",
        "unknown_taxonomy",
        "invented_candidate",
        "duplicate_observation",
        "mismatched_preview",
        "hostile_medium",
        "unretriable_attempt_evidence",
    ),
)
def test_unknown_invented_duplicate_or_mismatched_inputs_fail_closed(mutation) -> None:
    (
        report_document,
        packet,
        images,
        identity,
        observation,
        _references,
        read_preview,
    ) = _policy_documents()
    mutation(observation)
    with mock.patch(
        "mechanical_librarian.application.cover_policy.classify_cover_identity",
        return_value=SimpleNamespace(document=canonical_json(identity)),
    ):
        with pytest.raises(ValueError):
            adjudicate_cover_policy(
                report_document,
                packet.document,
                images,
                canonical_json(observation),
                CoverPolicy(),
                profile_payload=b'{"profile":"synthetic"}',
                read_preview=read_preview,
                work_identity_level=WorkIdentityLevel.IDENTIFIER,
            )


def _audiobook_cover_source(
    index: int,
    payload: bytes,
    kind: CoverSourceKind,
    provider: str,
    perceptual_hash: str | None,
) -> CoverSource:
    return CoverSource(
        cover_source_id(kind, f"audio-source-{index}"),
        kind,
        CoverSourceState.RETRIEVED,
        CoverArtifact.create(
            f"audio-original-{index}".encode(),
            payload,
            "image/png",
            300 + index,
            450 + index,
            perceptual_hash,
        ),
        provenance=CoverProvenance(
            provider,
            CoverDesignation.RELATED_EDITION,
            "unresolved",
            f"{provider}-edition-{index}",
        ),
    )


def _audiobook_report(sources: tuple[CoverSource, ...]) -> MetadataReport:
    from tests.support.audiobook_reports import admitted_audiobook_report

    base = admitted_audiobook_report()
    return MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        audio=base.audio,
        cover_sources=tuple(sorted(sources, key=lambda value: value.source_id)),
    )


def _audiobook_identity_rows(
    report: MetadataReport,
    sources: tuple[CoverSource, ...],
    payloads: tuple[bytes, ...],
) -> list[dict[str, Any]]:
    by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(sources, payloads, strict=True)
        if source.artifact is not None
    }

    def read_preview(artifact: str, _variant: str) -> bytes:
        return by_artifact[artifact]

    packet = prepare_cover_packet(report.to_json(), read_preview)
    images = tuple(
        (value.reference, value.digest, value.payload) for value in packet.images
    )
    document = json.loads(
        classify_cover_identity(
            report.to_json(),
            packet.document,
            images,
            read_preview=read_preview,
            work_identity_level=WorkIdentityLevel.IDENTIFIER,
        ).document
    )
    return cast("list[dict[str, Any]]", document["candidates"])


def _audiobook_identity_reasons(
    left_hash: str | None,
    right_hash: str | None,
    *,
    right_provider: str = "store",
    right_kind: CoverSourceKind = CoverSourceKind.ITUNES_SEARCH,
    build=_audiobook_report,
) -> dict[str, list[str]]:
    payloads = (_preview(31), _preview(32))
    sources = (
        _audiobook_cover_source(
            31, payloads[0], CoverSourceKind.AUDIBLE_CATALOG, "audible", left_hash
        ),
        _audiobook_cover_source(
            32, payloads[1], right_kind, right_provider, right_hash
        ),
    )
    return {
        row["candidate_reference"]: row["reasons"]
        for row in _audiobook_identity_rows(build(sources), sources, payloads)
    }


def test_two_audiobook_authorities_agreeing_on_one_cover_corroborate_the_work() -> None:
    reasons = _audiobook_identity_reasons("0f1e2d3c4b5a6978", "0f1e2d3c4b5a6979")

    assert 2 == len(reasons)
    for value in reasons.values():
        assert "cover_hash_within_distance" in value


def test_two_audiobook_authorities_picturing_different_art_contradict() -> None:
    reasons = _audiobook_identity_reasons("0000000000000000", "ffffffffffffffff")

    assert 2 == len(reasons)
    for value in reasons.values():
        assert "cover_hash_outside_distance" in value


@pytest.mark.parametrize(
    ("provider", "kind"),
    [
        ("audible", CoverSourceKind.AUDIBLE_CATALOG),
        ("hardcover", CoverSourceKind.HARDCOVER),
    ],
    ids=["same_authority", "book_source"],
)
def test_one_audiobook_authority_alone_states_no_cover_corroboration(
    provider: str, kind: CoverSourceKind
) -> None:
    """The rule compares two independent audiobook authorities, never one with
    itself and never one with a source whose cover is a book's."""
    reasons = _audiobook_identity_reasons(
        "0f1e2d3c4b5a6978",
        "0f1e2d3c4b5a6979",
        right_provider=provider,
        right_kind=kind,
    )

    assert 2 == len(reasons)
    for value in reasons.values():
        assert not any(item.startswith("cover_hash_") for item in value)


def test_each_verified_cover_names_the_evidence_that_verified_it() -> None:
    """Two sources each state the recording's ASIN in a claim of their own."""
    from tests.support.audiobook_reports import (
        admitted_audiobook_report,
        audio_local_claims,
        qualified_audiobook,
    )

    base = admitted_audiobook_report(
        additional_providers=(
            qualified_audiobook(audio_local_claims(), provider="registry"),
        )
    )
    payloads = (_preview(33), _preview(34))
    sources = tuple(
        replace(
            _audiobook_cover_source(
                index, payload, CoverSourceKind.AUDIBLE_CATALOG, provider.provider, None
            ),
            provenance=CoverProvenance(
                provider.provider,
                CoverDesignation.RELATED_EDITION,
                provider.candidates[0].work_identity,
                provider.candidates[0].identity,
            ),
        )
        for index, payload, provider in zip(
            (33, 34), payloads, base.providers, strict=True
        )
    )
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        audio=base.audio,
        cover_sources=tuple(sorted(sources, key=lambda value: value.source_id)),
    )

    first, second = _audiobook_identity_rows(report, sources, payloads)

    for row in (first, second):
        assert ["retained_recording_admission"] == row["reasons"]
        assert 1 == len(row["evidence_references"])
    assert first["evidence_references"] != second["evidence_references"]


def test_a_cover_without_a_perceptual_hash_forms_no_pair() -> None:
    reasons = _audiobook_identity_reasons("0f1e2d3c4b5a6978", None)

    for value in reasons.values():
        assert not any(item.startswith("cover_hash_") for item in value)


def test_an_ebook_report_never_states_a_cover_corroboration_reason() -> None:
    def ebook(sources: tuple[CoverSource, ...]) -> MetadataReport:
        return _report(sources)

    reasons = _audiobook_identity_reasons(
        "0f1e2d3c4b5a6978", "0f1e2d3c4b5a6979", build=ebook
    )

    for value in reasons.values():
        assert not any(item.startswith("cover_hash_") for item in value)


def test_format_branding_clarification_preserves_visual_positive_and_collision_rules():
    assert "Format_branding is visual only: ignore metadata." in INSTRUCTION
    assert "text_edition requires explicit" in INSTRUCTION
    assert (
        "print/paperback/hardcover/ebook/Kindle/text-format words or logo; otherwise absent."
        in INSTRUCTION
    )
    assert (
        "Ordinary\ncovers, title/author/publisher/logos/series, bestseller/award/adaptation/tie-in badges alone\nare not text_edition."
        in INSTRUCTION
    )
    assert len(INSTRUCTION.encode()) <= 4096


def test_a_work_route_packet_names_a_pending_work_cover() -> None:
    """The gallery says why it is incomplete (#1642)."""
    from mechanical_librarian.application.cover_packets import cover_source_reference
    from mechanical_librarian.domain.cover_evidence import (
        CoverDesignation,
        CoverProvenance,
        CoverSource,
        CoverSourceKind,
        CoverSourceState,
        cover_source_id,
    )
    from tests.support.hardcover_work_route import (
        WORK,
        hardcover_work_report,
        work_cover_source,
    )

    payload = _preview(71)
    pending = CoverSource(
        cover_source_id(CoverSourceKind.HARDCOVER, "hardcover:work:pending"),
        CoverSourceKind.HARDCOVER,
        CoverSourceState.TIMEOUT,
        timeout_scope="attempted",
        provenance=CoverProvenance("hardcover", CoverDesignation.DEFAULT, WORK),
    )
    report = hardcover_work_report(
        cover_sources=(work_cover_source(preview=payload), pending)
    )
    prepared = prepare_cover_packet(report.to_json(), lambda *_key: payload)
    omissions = json.loads(prepared.document)["omissions"]
    assert {
        "reason": "source_timeout",
        "reference": cover_source_reference(report.report_id, pending.source_id),
    } in omissions


def test_a_retained_original_never_reaches_the_reviewer_packet() -> None:
    """The original a switch replaced is the owner's way back only (#1363, D2)."""
    payloads = (_preview(1), _preview(2), _preview(3))
    incumbent, alternative = (
        _source(1, payloads[0], incumbent=True),
        _source(2, payloads[1]),
    )
    retained_artifact = CoverArtifact.create(
        b"retained-original", payloads[2], "image/png", 303, 453
    )
    retained = CoverSource(
        cover_source_id(CoverSourceKind.RETAINED, "effect_plan_" + "b" * 64),
        CoverSourceKind.RETAINED,
        CoverSourceState.RETRIEVED,
        retained_artifact,
    )
    as_provider = _source(3, payloads[2])
    by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(
            (incumbent, alternative, retained, as_provider),
            (*payloads, payloads[2]),
            strict=True,
        )
        if source.artifact is not None
    }

    def packet_images(*sources: CoverSource) -> int:
        packet = prepare_cover_packet(
            _report(sources).to_json(),
            lambda artifact, _variant: by_artifact[artifact],
        )
        return len(packet.images)

    assert packet_images(incumbent, alternative, retained) == 2
    # Negative control: the same image from any other source is reviewed.
    assert packet_images(incumbent, alternative, as_provider) == 3


@pytest.mark.parametrize("current", (True, False), ids=("replaced", "empty"))
def test_a_retained_original_is_a_cover_alternative_only_over_a_cover(
    current: bool,
) -> None:
    """The proposal set offers the original back, and never to fill (#1363, D2).

    The full proposal evaluation runs, so a retained source's evidence
    reference must be one the proposal set admits.
    """
    from mechanical_librarian.domain.metadata_report import (
        TargetDestination,
        TargetField,
        TargetFieldState,
    )
    from mechanical_librarian.domain.proposal_set import (
        ProposalAssessment,
        evaluate_report,
    )

    payloads = (_preview(1), _preview(2))
    incumbent = _source(1, payloads[0], incumbent=True)
    retained = CoverSource(
        cover_source_id(CoverSourceKind.RETAINED, "effect_plan_" + "b" * 64),
        CoverSourceKind.RETAINED,
        CoverSourceState.RETRIEVED,
        CoverArtifact.create(b"retained-original", payloads[1], "image/png", 300, 450),
    )
    base = _report((incumbent, retained))
    assert incumbent.artifact is not None and retained.artifact is not None
    fields = tuple(
        TargetField(
            TargetDestination.COVER,
            TargetFieldState.VALUE,
            incumbent.artifact.artifact_id,
        )
        if field.destination is TargetDestination.COVER and current
        else field
        for field in base.target.fields
    )
    report = MetadataReport.create(
        target=TargetFacts("synthetic", "books", "item", fields),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        cover_sources=base.cover_sources,
    )

    (cover,) = (
        result
        for result in evaluate_report(report).results
        if result.destination is TargetDestination.COVER
    )

    offered = {
        alternative.value.value: alternative for alternative in cover.alternatives
    }
    if not current:
        assert retained.artifact.artifact_id not in offered
        return
    back = offered[retained.artifact.artifact_id]
    assert back.assessment is ProposalAssessment.REPLACES_TARGET
    assert back.evidence_references == (retained.source_id,)


@pytest.mark.parametrize("current", (True, False), ids=("over_a_cover", "empty"))
def test_a_retained_original_a_listed_edition_also_shows_is_one_alternative(
    current: bool,
) -> None:
    """A found book's listed edition cover and the retained original of the
    same image are one alternative, cited by both, and only over a populated
    cover; over an empty one the edition alone fills it (#1363, #1778)."""
    from mechanical_librarian.adapters.cover_artifacts import decode_cover
    from mechanical_librarian.domain.cover_evidence import (
        CoverDesignation,
        CoverProvenance,
    )
    from mechanical_librarian.domain.metadata_report import (
        TargetDestination,
        TargetFieldState,
    )
    from mechanical_librarian.domain.proposal_set import evaluate_report
    from tests.support.cover_images import synthetic_image
    from tests.support.hardcover_work_route import (
        WORK,
        hardcover_work_report,
        work_cover_source,
    )

    # A small current cover the edition's would replace.
    incumbent = CoverSource(
        cover_source_id(CoverSourceKind.ABS, "incumbent"),
        CoverSourceKind.ABS,
        CoverSourceState.RETRIEVED,
        decode_cover(synthetic_image("PNG", (80, 120))).artifact,
    )
    listed = replace(
        work_cover_source(600, 900, index=2),
        provenance=CoverProvenance(
            "hardcover",
            CoverDesignation.LISTED_EDITION,
            WORK,
            "hardcover-edition-0000000031",
        ),
    )
    assert listed.artifact is not None
    retained = CoverSource(
        cover_source_id(CoverSourceKind.RETAINED, "effect_plan_" + "b" * 64),
        CoverSourceKind.RETAINED,
        CoverSourceState.RETRIEVED,
        listed.artifact,
    )
    report = hardcover_work_report(
        cover_sources=(incumbent, listed, retained) if current else (listed, retained),
        states=None if current else {TargetDestination.COVER: TargetFieldState.MISSING},
    )

    (cover,) = (
        result
        for result in evaluate_report(report).results
        if result.destination is TargetDestination.COVER
    )

    offered = [
        alternative
        for alternative in cover.alternatives
        if alternative.value.value == listed.artifact.artifact_id
    ]
    assert len(offered) == 1
    (alternative,) = offered
    assert listed.source_id in alternative.evidence_references
    assert (retained.source_id in alternative.evidence_references) is current


def test_a_retained_original_the_decoder_refused_is_never_an_omission() -> None:
    """The owner's way back is never reviewer input (#1362, S18)."""
    payloads = (_preview(1), _preview(2))
    sources = (_source(1, payloads[0]), _source(2, payloads[1]))
    retained = CoverSource(
        cover_source_id(CoverSourceKind.RETAINED, "effect_plan_" + "a" * 64),
        CoverSourceKind.RETAINED,
        CoverSourceState.DECODE_FAILED,
        original_digest="9" * 64,
    )
    # Control: any other source the decoder refused is still named.
    refused = CoverSource(
        cover_source_id(CoverSourceKind.EPUB, "refused"),
        CoverSourceKind.EPUB,
        CoverSourceState.DECODE_FAILED,
    )
    report = _report((*sources, retained, refused))
    by_artifact = {
        source.artifact.artifact_id: payload
        for source, payload in zip(sources, payloads, strict=True)
        if source.artifact is not None
    }

    packet = prepare_cover_packet(
        report.to_json(), lambda artifact, _variant: by_artifact[artifact]
    )

    named = {value["reference"] for value in json.loads(packet.document)["omissions"]}
    assert cover_source_reference(report.report_id, refused.source_id) in named
    assert cover_source_reference(report.report_id, retained.source_id) not in named
    assert retained.source_id not in packet.document
