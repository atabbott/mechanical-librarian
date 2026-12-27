"""The Kindle header reader through its real isolated child (#751).

Each case spawns the confined child with the descriptor, as preparation
does, so the bounds hold in the process that reads owner media and a refusal
crosses the protocol carrying no value.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

import pytest

from mechanical_librarian.adapters.evidence_extractors import isolated_kindle
from mechanical_librarian.adapters.evidence_extractors.isolated_kindle import (
    IsolatedKindleInspector,
)
from mechanical_librarian.adapters.evidence_extractors.process import (
    run_kindle_inspector_child,
)
from mechanical_librarian.application.configuration import MediaMountConfiguration
from mechanical_librarian.application.metadata_report import ItemInspectionError
from mechanical_librarian.domain.identifiers import Fingerprint, SchemaVersion
from mechanical_librarian.domain.kindle_inspection import (
    KINDLE_HEADER_BASIS,
    KindleGeneration,
    KindleHeaderLimits,
    KindleInspection,
    KindleInspectionOutcome,
    KindleRecord,
)
from mechanical_librarian.domain.metadata_report import ClaimKind
from tests.support.kindle_fixtures import KindleBook, exth, full_book, record_offsets


def _child(data: bytes) -> KindleInspection:
    with tempfile.TemporaryFile() as handle:
        handle.write(data)
        handle.flush()
        source = Fingerprint(
            "sha256", SchemaVersion("local-file-v1"), hashlib.sha256(data).hexdigest()
        )
        return run_kindle_inspector_child(handle.fileno(), source, KindleHeaderLimits())


def test_the_child_reads_a_whole_header() -> None:
    result = _child(full_book(joint=True).build())

    assert result.outcome is KindleInspectionOutcome.SUCCESS
    assert result.facts is not None
    assert result.facts.generation is KindleGeneration.JOINT
    assert (KindleRecord.LONG_TITLE, "The Synthetic Lighthouse") in {
        (value.record, value.text) for value in result.values
    }


def test_the_child_holds_the_exth_record_bound() -> None:
    at_bound = _child(KindleBook(records=[exth(108, b"x")] * 512).build())
    past = _child(KindleBook(records=[exth(108, b"x")] * 513).build())

    assert at_bound.outcome is KindleInspectionOutcome.SUCCESS
    assert past == KindleInspection(KindleInspectionOutcome.MALFORMED)


def test_the_child_holds_the_record_zero_bound() -> None:
    plain = KindleBook(record_zero_padding=0).build()
    length = record_offsets(plain)[1] - record_offsets(plain)[0]
    at_bound = KindleBook(record_zero_padding=262_144 - length).build()
    past = KindleBook(record_zero_padding=262_145 - length).build()

    assert _child(at_bound).outcome is KindleInspectionOutcome.SUCCESS
    assert _child(past) == KindleInspection(KindleInspectionOutcome.MALFORMED)


def test_the_child_holds_the_record_count_bound() -> None:
    # 65,535 is the most a two-byte count states: the whole table is read,
    # and only record 0 after it.
    result = _child(KindleBook(text_records=65_534).build())

    assert result.outcome is KindleInspectionOutcome.SUCCESS


def test_the_child_holds_the_value_bounds() -> None:
    at_bound = "a" * 16_384
    result = _child(
        KindleBook(
            records=[
                exth(103, at_bound.encode()),
                exth(103, ("b" * 16_385).encode()),
                *(exth(100, f"Author {index}".encode()) for index in range(17)),
            ]
        ).build()
    )

    descriptions = [
        value.text
        for value in result.values
        if value.record is KindleRecord.DESCRIPTION
    ]
    authors = [
        value.text for value in result.values if value.record is KindleRecord.AUTHOR
    ]
    assert descriptions == [at_bound]
    assert authors == [f"Author {index}" for index in range(16)]


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\x00" * 78,
        full_book(database_type=b"TEXtREAd").build(),
        full_book(mobi_magic=b"MOBX").build(),
        full_book(exth_magic=b"EXTX").build(),
        full_book(codepage=1200).build(),
    ],
    ids=["empty", "zero_header", "wrong_type", "mobi_magic", "exth_magic", "codepage"],
)
def test_a_refusal_crosses_the_protocol_with_no_value(data: bytes) -> None:
    result = _child(data)

    assert result == KindleInspection(KindleInspectionOutcome.MALFORMED)
    assert result.source is None
    assert result.facts is None
    assert result.values == ()


def _mounted(data: bytes, directory: Path) -> MediaMountConfiguration:
    (directory / "book.azw3").write_bytes(data)
    os.chmod(directory / "book.azw3", 0o444)
    return MediaMountConfiguration("books", str(directory), str(directory), True)


def test_the_inspector_digests_the_file_and_returns_header_claims() -> None:
    data = full_book().build()
    with tempfile.TemporaryDirectory() as root:
        mount = _mounted(data, Path(root))

        result = IsolatedKindleInspector().inspect(mount, "book.azw3", 1 << 20)

    assert result.content_digest == hashlib.sha256(data).hexdigest()
    assert result.claims
    assert {claim.basis for claim in result.claims} == {KINDLE_HEADER_BASIS}
    assert ClaimKind.TITLE in {claim.kind for claim in result.claims}
    assert result.kindle is not None
    assert tuple(reference for reference, _ in result.kindle.claim_records) == tuple(
        claim.reference for claim in result.claims
    )


def test_the_inspector_refuses_a_malformed_header_with_its_outcome() -> None:
    with tempfile.TemporaryDirectory() as root:
        mount = _mounted(full_book(database_type=b"TEXtREAd").build(), Path(root))

        with pytest.raises(ItemInspectionError) as raised:
            IsolatedKindleInspector().inspect(mount, "book.azw3", 1 << 20)

    assert raised.value.outcome is KindleInspectionOutcome.MALFORMED


def test_the_inspector_refuses_a_file_past_the_source_bound() -> None:
    with tempfile.TemporaryDirectory() as root:
        mount = _mounted(full_book().build(), Path(root))

        with pytest.raises(ItemInspectionError) as raised:
            IsolatedKindleInspector().inspect(mount, "book.azw3", 16)

    assert raised.value.outcome is KindleInspectionOutcome.RESOURCE_LIMIT


def test_a_header_of_control_characters_crosses_the_protocol() -> None:
    # About 175,000 cp1252 control characters are within every header bound,
    # but escaped they took the child's report past 1 MiB, so the parent saw a
    # child failure and the owner was told to scan again. They are dropped
    # at the reader instead, as the claim grammar would drop them.
    data = KindleBook(
        codepage=1252,
        records=[
            exth(503, b"The Synthetic Lighthouse"),
            *[exth(103, b"\x01" * 11_700)] * 15,
        ],
    ).build()

    result = _child(data)

    assert result.outcome is KindleInspectionOutcome.SUCCESS
    assert [value.record for value in result.values] == [
        KindleRecord.FULL_NAME,
        KindleRecord.LONG_TITLE,
    ]
    with tempfile.TemporaryDirectory() as root:
        mount = _mounted(data, Path(root))

        inspected = IsolatedKindleInspector().inspect(mount, "book.azw3", 1 << 20)

    assert [(claim.kind, claim.canonical) for claim in inspected.claims] == [
        (ClaimKind.TITLE, "The Synthetic Lighthouse")
    ]


def test_a_file_changed_while_its_header_was_read_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The child reads the descriptor while the parent holds it; a file whose
    # bytes move before the parent digests it again was not the file read.
    data = full_book().build()
    real_child = run_kindle_inspector_child

    with tempfile.TemporaryDirectory() as root:
        mount = _mounted(data, Path(root))
        path = Path(root) / "book.azw3"

        def child_then_rewrite(
            descriptor: int, source: Fingerprint, limits: KindleHeaderLimits
        ) -> KindleInspection:
            result = real_child(descriptor, source, limits)
            os.chmod(path, 0o644)
            with path.open("r+b") as handle:
                handle.seek(len(data) - 1)
                handle.write(bytes([data[-1] ^ 0xFF]))
            return result

        monkeypatch.setattr(
            isolated_kindle, "run_kindle_inspector_child", child_then_rewrite
        )

        with pytest.raises(ItemInspectionError) as raised:
            IsolatedKindleInspector().inspect(mount, "book.azw3", 1 << 20)

    assert raised.value.outcome is KindleInspectionOutcome.UNSTABLE_SOURCE
