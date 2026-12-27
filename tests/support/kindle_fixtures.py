"""Synthetic Kindle files for the header reader's tests (#751).

Every byte here is fixed and synthetic: no real book, cover or text record is
held. The layout follows the community format notes the contract cites -- a
78-byte database header, a record table of 8-byte entries, and record 0 with a
16-byte PalmDOC header, the MOBI header at offset 16 and the EXTH block right
after it. Text records are filler the reader must never read.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field

from mechanical_librarian.adapters.evidence_extractors.isolated_kindle import (
    kindle_claims,
)
from mechanical_librarian.adapters.evidence_extractors.kindle_header import (
    read_kindle_header,
)
from mechanical_librarian.domain.identifiers import Fingerprint, SchemaVersion
from mechanical_librarian.domain.kindle_inspection import (
    KindleHeaderLimits,
    KindleHeaderSection,
)
from mechanical_librarian.domain.metadata_report import (
    FileFacts,
    MetadataReport,
    TargetFacts,
    default_target_fields,
)

MOBI_HEADER_LENGTH = 232
KF8_HEADER_LENGTH = 264
EXTH_FLAG = 0x40
NO_INDEX = 0xFFFFFFFF
# The filler of every record after record 0. A reader that returns it, or a
# test that finds it among the bytes read, read a text record.
TEXT_FILLER = b"TEXT-RECORD-NEVER-READ\x00\x00"
KF8_FILLER = b"KF8-RECORD-0-NEVER-READ\x00"


def exth(record: int, value: bytes) -> tuple[int, bytes]:
    return record, value


def exth_number(record: int, value: int) -> tuple[int, bytes]:
    return record, struct.pack(">I", value)


@dataclass
class KindleBook:
    """One synthetic file's declared facts; `build` lays it out."""

    full_name: bytes = b"Synthetic Lighthouse Notes"
    records: list[tuple[int, bytes]] = field(default_factory=list)
    codepage: int = 65001
    version: int = 6
    encryption: int = 0
    header_length: int = MOBI_HEADER_LENGTH
    exth_flag: bool = True
    text_records: int = 3
    joint: bool = False
    database_type: bytes = b"BOOKMOBI"
    mobi_magic: bytes = b"MOBI"
    exth_magic: bytes = b"EXTH"
    # A declared EXTH count other than the records written (None: written).
    exth_count: int | None = None
    # Extra bytes in record 0 after the full name.
    record_zero_padding: int = 2

    def build(self) -> bytes:
        records = list(self.records)
        if self.joint:
            records.append(exth_number(121, self.text_records + 1))
        body = b"".join(
            struct.pack(">II", number, 8 + len(value)) + value
            for number, value in records
        )
        exth_block = b""
        if self.exth_flag:
            count = len(records) if self.exth_count is None else self.exth_count
            exth_block = (
                self.exth_magic + struct.pack(">II", 12 + len(body), count) + body
            )
            exth_block += b"\x00" * (-len(exth_block) % 4)
        mobi = bytearray(self.header_length)
        mobi[0:4] = self.mobi_magic
        struct.pack_into(">I", mobi, 4, self.header_length)
        struct.pack_into(">I", mobi, 8, 2)
        struct.pack_into(">I", mobi, 12, self.codepage)
        struct.pack_into(">I", mobi, 16, 0x5EED)
        struct.pack_into(">I", mobi, 20, self.version)
        full_name_offset = 16 + self.header_length + len(exth_block)
        struct.pack_into(">I", mobi, 84 - 16, full_name_offset)
        struct.pack_into(">I", mobi, 88 - 16, len(self.full_name))
        struct.pack_into(">I", mobi, 128 - 16, EXTH_FLAG if self.exth_flag else 0)
        palmdoc = struct.pack(
            ">HHIHHHH", 2, 0, 4096, self.text_records, 4096, self.encryption, 0
        )
        record_zero = (
            palmdoc
            + bytes(mobi)
            + exth_block
            + self.full_name
            + b"\x00" * self.record_zero_padding
        )
        others = [TEXT_FILLER] * self.text_records
        if self.joint:
            others += [b"BOUNDARY", KF8_FILLER]
        return database(self.database_type, [record_zero, *others])


def database(type_creator: bytes, records: list[bytes]) -> bytes:
    """A database header, its record table, two bytes of gap and the records."""
    count = len(records)
    header = bytearray(78)
    name = b"Synthetic_Lighthouse_Notes"
    header[0 : len(name)] = name
    struct.pack_into(">IIII", header, 36, 0x5C000000, 0x5C000000, 0, 0)
    header[60:68] = type_creator
    struct.pack_into(">H", header, 76, count)
    offset = 78 + 8 * count + 2
    table = bytearray()
    for index, record in enumerate(records):
        table += struct.pack(">II", offset, 2 * index)
        offset += len(record)
    return bytes(header) + bytes(table) + b"\x00\x00" + b"".join(records)


def record_offsets(data: bytes) -> list[int]:
    count = struct.unpack_from(">H", data, 76)[0]
    return [struct.unpack_from(">I", data, 78 + 8 * index)[0] for index in range(count)]


def patched(data: bytes, offset: int, fmt: str, value: int) -> bytes:
    copy = bytearray(data)
    struct.pack_into(fmt, copy, offset, value)
    return bytes(copy)


def record_zero_field(data: bytes, offset: int, fmt: str, value: int) -> bytes:
    """Patch a field at `offset` inside record 0."""
    return patched(data, record_offsets(data)[0] + offset, fmt, value)


def full_book(**changes: object) -> KindleBook:
    """A MOBI file stating every header claim this product reads."""
    book = KindleBook(
        records=[
            exth(524, b"en"),
            exth(503, b"The Synthetic Lighthouse"),
            exth(100, b"Ada Testwriter"),
            exth(100, "Bj\u00f6rn \u00d1and\u00fa".encode()),
            exth(108, b"synthetic tool"),
            exth(103, b"A short synthetic book used only to check a header reader."),
            exth(101, b"Example Press"),
            exth(104, b"978-0-306-40615-7"),
            exth(113, b"B00SYNTHE1"),
            exth(106, b"2019-04-02T00:00:00+00:00"),
            exth_number(201, 0),
            exth_number(202, 1),
        ]
    )
    for name, value in changes.items():
        setattr(book, name, value)
    return book


def kindle_report(item: str, file_format: str, book: KindleBook) -> MetadataReport:
    """The report a prepared Kindle ebook gets from what its header states."""
    data = book.build()
    read = read_kindle_header(
        lambda offset, length: data[offset : offset + length],
        len(data),
        KindleHeaderLimits(),
        Fingerprint("sha256", SchemaVersion("local-file-v1"), "a" * 64),
    )
    assert read.facts is not None
    claims, records = kindle_claims(read.values)
    return MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", item, default_target_fields("Kindle work")
        ),
        file=FileFacts(0, "c" * 64, "d" * 64, file_format),
        local_claims=claims,
        local_reasons=("kindle_header_title",),
        providers=(),
        kindle=KindleHeaderSection(read.facts, records),
    )


__all__ = [
    "KF8_FILLER",
    "KF8_HEADER_LENGTH",
    "MOBI_HEADER_LENGTH",
    "NO_INDEX",
    "TEXT_FILLER",
    "KindleBook",
    "database",
    "exth",
    "exth_number",
    "full_book",
    "kindle_report",
    "patched",
    "record_offsets",
    "record_zero_field",
]
