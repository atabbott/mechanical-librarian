"""The Kindle header reader over synthetic and hostile files (#751)."""

from __future__ import annotations

import struct

import pytest

from mechanical_librarian.adapters.evidence_extractors import kindle_header
from mechanical_librarian.adapters.evidence_extractors.kindle_header import (
    read_kindle_header,
)
from mechanical_librarian.domain.identifiers import Fingerprint, SchemaVersion
from mechanical_librarian.domain.kindle_inspection import (
    KINDLE_INSPECTION_SCHEMA,
    KindleEncryption,
    KindleGeneration,
    KindleHeaderLimits,
    KindleHeaderValue,
    KindleInspection,
    KindleInspectionOutcome,
    KindleRecord,
)
from tests.support.kindle_fixtures import (
    KF8_FILLER,
    KF8_HEADER_LENGTH,
    NO_INDEX,
    TEXT_FILLER,
    KindleBook,
    database,
    exth,
    exth_number,
    full_book,
    patched,
    record_offsets,
    record_zero_field,
)

SOURCE = Fingerprint("sha256", SchemaVersion("local-file-v1"), "a" * 64)


class _Reads:
    """A positional reader over fixed bytes that records every read."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.calls: list[tuple[int, int]] = []

    def __call__(self, offset: int, length: int) -> bytes:
        self.calls.append((offset, length))
        return self.data[offset : offset + length]


def _read(
    data: bytes, limits: KindleHeaderLimits | None = None
) -> tuple[KindleInspection, _Reads]:
    reads = _Reads(data)
    result = read_kindle_header(
        reads, len(data), limits or KindleHeaderLimits(), SOURCE
    )
    return result, reads


def _values(result: KindleInspection) -> list[tuple[KindleRecord, str]]:
    return [(value.record, value.text) for value in result.values]


def test_a_mobi_file_yields_each_header_value_and_its_facts() -> None:
    result, _ = _read(full_book().build())

    assert result.outcome is KindleInspectionOutcome.SUCCESS
    assert result.source == SOURCE
    assert result.facts is not None
    assert result.facts.generation is KindleGeneration.MOBI
    assert result.facts.encryption is KindleEncryption.NONE
    assert result.facts.cover_declared is True
    assert _values(result) == [
        (KindleRecord.FULL_NAME, "Synthetic Lighthouse Notes"),
        (KindleRecord.LANGUAGE, "en"),
        (KindleRecord.LONG_TITLE, "The Synthetic Lighthouse"),
        (KindleRecord.AUTHOR, "Ada Testwriter"),
        (KindleRecord.AUTHOR, "Bj\u00f6rn \u00d1and\u00fa"),
        (
            KindleRecord.DESCRIPTION,
            "A short synthetic book used only to check a header reader.",
        ),
        (KindleRecord.PUBLISHER, "Example Press"),
        (KindleRecord.ISBN, "978-0-306-40615-7"),
        (KindleRecord.ASIN, "B00SYNTHE1"),
        (KindleRecord.PUBLISHING_DATE, "2019-04-02T00:00:00+00:00"),
    ]


def test_only_the_header_the_table_and_record_zero_are_read() -> None:
    data = full_book(joint=True).build()
    offsets = record_offsets(data)

    result, reads = _read(data)

    assert result.outcome is KindleInspectionOutcome.SUCCESS
    assert reads.calls == [
        (0, 78),
        (78, 8 * len(offsets)),
        (offsets[0], offsets[1] - offsets[0]),
    ]
    read_bytes = b"".join(
        data[offset : offset + length] for offset, length in reads.calls
    )
    assert TEXT_FILLER not in read_bytes
    assert KF8_FILLER not in read_bytes


@pytest.mark.parametrize(
    ("book", "generation"),
    [
        (full_book(), KindleGeneration.MOBI),
        (full_book(version=8, header_length=KF8_HEADER_LENGTH), KindleGeneration.KF8),
        (full_book(joint=True), KindleGeneration.JOINT),
    ],
    ids=["mobi", "kf8", "joint"],
)
def test_the_format_generation_is_read_from_record_zero(
    book: KindleBook, generation: KindleGeneration
) -> None:
    result, _ = _read(book.build())

    assert result.facts is not None
    assert result.facts.generation is generation
    assert (KindleRecord.LONG_TITLE, "The Synthetic Lighthouse") in _values(result)


def test_a_boundary_of_no_index_is_not_a_joint_file() -> None:
    book = full_book()
    book.records.append(exth_number(121, NO_INDEX))

    result, _ = _read(book.build())

    assert result.facts is not None
    assert result.facts.generation is KindleGeneration.MOBI


def test_a_declared_encryption_still_yields_the_header() -> None:
    result, _ = _read(full_book(encryption=2).build())

    assert result.outcome is KindleInspectionOutcome.SUCCESS
    assert result.facts is not None
    assert result.facts.encryption is KindleEncryption.DECLARED
    assert (KindleRecord.AUTHOR, "Ada Testwriter") in _values(result)


def test_no_cover_is_declared_without_a_cover_offset_or_with_no_index() -> None:
    absent = KindleBook(records=[exth(100, b"Ada Testwriter")])
    none = KindleBook(records=[exth_number(201, NO_INDEX)])

    for book in (absent, none):
        result, _ = _read(book.build())
        assert result.facts is not None
        assert result.facts.cover_declared is False


def test_cp1252_text_decodes_under_its_declared_codepage() -> None:
    book = KindleBook(
        full_name="Caf\u00e9 \u2013 Notes".encode("cp1252"),
        codepage=1252,
        records=[exth(100, "Ren\u00e9e \u0152uvre".encode("cp1252"))],
    )

    result, _ = _read(book.build())

    assert _values(result) == [
        (KindleRecord.FULL_NAME, "Caf\u00e9 \u2013 Notes"),
        (KindleRecord.AUTHOR, "Ren\u00e9e \u0152uvre"),
    ]


def test_a_value_invalid_for_its_codepage_is_dropped_whole() -> None:
    utf8 = KindleBook(
        records=[exth(100, b"Ada \xff Testwriter"), exth(101, b"Example Press")]
    )
    # 0x81 is undefined in cp1252, so a strict decode refuses it.
    cp1252 = KindleBook(
        codepage=1252,
        records=[exth(100, b"Ada \x81 Testwriter"), exth(101, b"Example Press")],
    )

    for book in (utf8, cp1252):
        result, _ = _read(book.build())
        assert result.outcome is KindleInspectionOutcome.SUCCESS
        assert _values(result) == [
            (KindleRecord.FULL_NAME, "Synthetic Lighthouse Notes"),
            (KindleRecord.PUBLISHER, "Example Press"),
        ]


@pytest.mark.parametrize(
    ("codepage", "control"),
    [
        (65001, "\x00"),
        (65001, "\x01"),
        (65001, "\t"),
        (65001, "\n"),
        (65001, "\r"),
        (65001, "\x1f"),
        (65001, "\x7f"),
        (65001, "\u0085"),
        (65001, "\u009f"),
        (1252, "\x01"),
        (1252, "\n"),
    ],
    ids=[
        "nul",
        "c0",
        "tab",
        "line_feed",
        "carriage_return",
        "unit_separator",
        "delete",
        "c1_next_line",
        "c1_last",
        "cp1252_c0",
        "cp1252_line_feed",
    ],
)
def test_a_value_holding_a_control_character_is_dropped_whole(
    codepage: int, control: str
) -> None:
    # The claim grammar refuses every control character, and each C0 one
    # costs six bytes once the child's report escapes it, so the reader drops
    # the value before it is counted or sent.
    book = KindleBook(
        codepage=codepage,
        records=[
            exth(
                100,
                f"Ada{control}Testwriter".encode(
                    "cp1252" if codepage == 1252 else "utf-8"
                ),
            ),
            exth(101, b"Example Press"),
        ],
    )

    result, _ = _read(book.build())

    assert result.outcome is KindleInspectionOutcome.SUCCESS
    assert _values(result) == [
        (KindleRecord.FULL_NAME, "Synthetic Lighthouse Notes"),
        (KindleRecord.PUBLISHER, "Example Press"),
    ]


def test_a_report_past_the_protocol_bound_is_a_resource_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A header the bounds admit cannot reach the child's 1 MiB report once
    # control characters are dropped, so the last check is proved at a lower
    # bound: the report the child would send is measured, never cut.
    data = full_book().build()
    whole, _ = _read(data)
    size = len(whole.to_json().encode("utf-8"))

    monkeypatch.setattr(kindle_header, "MAX_KINDLE_REPORT_BYTES", size)
    assert _read(data)[0] == whole
    monkeypatch.setattr(kindle_header, "MAX_KINDLE_REPORT_BYTES", size - 1)
    assert _read(data)[0] == KindleInspection(KindleInspectionOutcome.RESOURCE_LIMIT)


def test_an_over_long_value_is_dropped_whole_and_one_at_the_bound_kept() -> None:
    at_bound = "a" * 16_384
    book = KindleBook(
        records=[
            exth(103, at_bound.encode()),
            exth(103, ("b" * 16_385).encode()),
        ]
    )

    result, _ = _read(book.build())

    assert _values(result)[1:] == [(KindleRecord.DESCRIPTION, at_bound)]


def test_values_past_sixteen_of_one_kind_are_dropped() -> None:
    book = KindleBook(
        records=[exth(100, f"Author {index}".encode()) for index in range(18)]
    )

    result, _ = _read(book.build())

    authors = [
        text for record, text in _values(result) if record is KindleRecord.AUTHOR
    ]
    assert authors == [f"Author {index}" for index in range(16)]


def test_uninterpreted_records_are_skipped_and_never_decoded() -> None:
    book = KindleBook(
        records=[exth(108, b"\xff\xfe not text"), exth(999, b"\x00" * 40)]
    )

    result, _ = _read(book.build())

    assert result.outcome is KindleInspectionOutcome.SUCCESS
    assert _values(result) == [(KindleRecord.FULL_NAME, "Synthetic Lighthouse Notes")]


def test_a_file_without_an_exth_block_reads_its_full_name() -> None:
    result, _ = _read(KindleBook(exth_flag=False).build())

    assert result.outcome is KindleInspectionOutcome.SUCCESS
    assert result.facts is not None
    assert result.facts.cover_declared is False
    assert _values(result) == [(KindleRecord.FULL_NAME, "Synthetic Lighthouse Notes")]


def test_decoded_text_past_the_header_bound_is_a_resource_limit() -> None:
    # Record 0's own bound already keeps a file's text under 262,144
    # characters, so the header bound is proved at a lower setting.
    book = KindleBook(records=[exth(103, b"c" * 60), exth(101, b"d" * 60)])

    result, _ = _read(book.build(), KindleHeaderLimits(header_characters=100))

    assert result == KindleInspection(KindleInspectionOutcome.RESOURCE_LIMIT)


def _without_gap_bytes(data: bytes, removed: int) -> bytes:
    """The same well-formed book with `removed` bytes of its table gap cut."""
    offsets = record_offsets(data)
    table_end = 78 + 8 * len(offsets)
    copy = bytearray(data[:table_end] + data[table_end + removed :])
    for index, offset in enumerate(offsets):
        struct.pack_into(">I", copy, 78 + 8 * index, offset - removed)
    return bytes(copy)


def _hostile() -> dict[str, bytes]:
    good = full_book().build()
    offsets = record_offsets(good)
    count = len(offsets)
    table_end = 78 + 8 * count
    exth_at = 16 + 232
    cases = {
        "truncated_header": good[:50],
        "truncated_table": good[: 78 + 4],
        "truncated_record_zero": good[: offsets[1] - 10],
        "wrong_type": patched(good, 60, ">I", int.from_bytes(b"TEXt", "big")),
        "wrong_creator": patched(good, 64, ">I", int.from_bytes(b"REAd", "big")),
        "no_records": patched(good, 76, ">H", 0),
        "table_past_file": patched(good, 76, ">H", 0xFFFF),
        "offset_inside_table": patched(good, 78, ">I", table_end - 4),
        "offset_past_file": patched(good, 78 + 8 * (count - 1), ">I", len(good) + 10),
        "decreasing_offsets": patched(good, 78 + 8, ">I", offsets[0] - 1),
        "overlapping_offsets": patched(good, 78 + 8, ">I", offsets[0]),
        "no_gap_before_record_zero": _without_gap_bytes(good, 2),
        "one_byte_gap_before_record_zero": _without_gap_bytes(good, 1),
        "missing_mobi_magic": record_zero_field(good, 16, ">I", 0),
        "wrong_mobi_magic": record_zero_field(
            good, 16, ">I", int.from_bytes(b"MOBX", "big")
        ),
        "header_past_record_zero": record_zero_field(good, 20, ">I", 0x0FFFFFFF),
        "header_too_short": record_zero_field(good, 20, ">I", 64),
        "missing_exth_magic": record_zero_field(good, exth_at, ">I", 0),
        "exth_length_past_record_zero": record_zero_field(
            good, exth_at + 4, ">I", 0x00FFFFFF
        ),
        "exth_count_past_block": record_zero_field(good, exth_at + 8, ">I", 40),
        "exth_record_too_short": record_zero_field(good, exth_at + 16, ">I", 4),
        "exth_record_past_block": record_zero_field(good, exth_at + 16, ">I", 0x1000),
        "undeclared_codepage": record_zero_field(good, 28, ">I", 1200),
        "full_name_past_record_zero": record_zero_field(good, 84, ">I", 0x00FFFFFF),
        "full_name_length_past_record_zero": record_zero_field(
            good, 88, ">I", 0x00FFFFFF
        ),
        "cover_offset_wrong_length": KindleBook(
            records=[exth(201, b"\x00\x00")]
        ).build(),
        "more_exth_records_than_the_bound": KindleBook(
            records=[exth(108, b"x")] * 513
        ).build(),
        "record_zero_over_its_bound": KindleBook(record_zero_padding=262_144).build(),
        "only_a_header": database(b"BOOKMOBI", [])[:78],
    }
    return cases


_HOSTILE = _hostile()


@pytest.mark.parametrize("name", sorted(_HOSTILE), ids=sorted(_HOSTILE))
def test_every_hostile_file_is_a_closed_value_free_malformed_outcome(
    name: str,
) -> None:
    result, _ = _read(_HOSTILE[name])

    assert result == KindleInspection(KindleInspectionOutcome.MALFORMED)
    assert result.to_json() == (
        '{"facts":null,"outcome":"malformed",'
        f'"schema":"{KINDLE_INSPECTION_SCHEMA}","source":null,"values":[]}}'
    )


def test_the_reader_accepts_each_structural_bound_exactly() -> None:
    at_count = KindleBook(records=[exth(108, b"x")] * 512).build()
    at_size = KindleBook(record_zero_padding=0).build()
    record_zero = record_offsets(at_size)[1] - record_offsets(at_size)[0]
    padded = KindleBook(record_zero_padding=262_144 - record_zero).build()

    for data in (at_count, padded):
        result, _ = _read(data)
        assert result.outcome is KindleInspectionOutcome.SUCCESS
    offsets = record_offsets(padded)
    assert offsets[1] - offsets[0] == 262_144


def test_a_short_read_is_malformed_even_when_the_size_says_otherwise() -> None:
    data = full_book().build()
    reads = _Reads(data[:-10])

    result = read_kindle_header(reads, len(data), KindleHeaderLimits(), SOURCE)

    # The last text record is the one cut short, which is never read.
    assert result.outcome is KindleInspectionOutcome.SUCCESS
    short = _Reads(data[: record_offsets(data)[1] - 1])
    assert read_kindle_header(
        short, len(data), KindleHeaderLimits(), SOURCE
    ) == KindleInspection(KindleInspectionOutcome.MALFORMED)


def test_a_success_round_trips_through_the_protocol() -> None:
    result, _ = _read(full_book(encryption=1, joint=True).build())

    assert KindleInspection.from_json(result.to_json()) == result


def test_the_protocol_refuses_a_refusal_that_carries_a_value() -> None:
    with pytest.raises(ValueError):
        KindleInspection(
            KindleInspectionOutcome.MALFORMED,
            values=(KindleHeaderValue(KindleRecord.AUTHOR, "Ada"),),
        )
    forged = (
        '{"facts":null,"outcome":"malformed",'
        f'"schema":"{KINDLE_INSPECTION_SCHEMA}","source":null,'
        '"values":[{"record":"exth_100","text":"Ada"}]}'
    )
    with pytest.raises(ValueError):
        KindleInspection.from_json(forged)


def test_struct_layout_of_the_fixture_matches_the_notes() -> None:
    data = full_book().build()
    record_zero = record_offsets(data)[0]

    assert data[60:68] == b"BOOKMOBI"
    assert data[record_zero + 16 : record_zero + 20] == b"MOBI"
    assert struct.unpack_from(">I", data, record_zero + 28)[0] == 65001
    assert data[record_zero + 16 + 232 : record_zero + 16 + 236] == b"EXTH"
