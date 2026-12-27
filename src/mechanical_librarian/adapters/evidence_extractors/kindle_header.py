"""Bounded reader for a MOBI or AZW3 file's own header (#751).

It makes exactly three positional reads -- the 78-byte database header, the
record table and record 0 -- and never reads a text record, an image, the KF8
part of a joint file or anything else. Every offset and length the file states
is checked against the bytes actually read, and any violation is one closed
``malformed`` outcome carrying no value.

The layout facts come from community format notes (the MobileRead wiki's
"MOBI" and "PDB" pages); no third-party reader's code is used. This module is
loaded by the isolated EPUB child entry point and runs only there.
"""

from __future__ import annotations

import os
import re
import stat
import struct
from collections.abc import Callable

from mechanical_librarian.domain.identifiers import Fingerprint, SchemaVersion
from mechanical_librarian.domain.kindle_inspection import (
    EXTH_COVER_OFFSET,
    EXTH_KF8_BOUNDARY,
    EXTH_TEXT_RECORDS,
    MAX_KINDLE_REPORT_BYTES,
    RECORD_GROUPS,
    KindleEncryption,
    KindleGeneration,
    KindleHeaderFacts,
    KindleHeaderLimits,
    KindleHeaderValue,
    KindleInspection,
    KindleInspectionOutcome,
    KindleRecord,
)

DATABASE_HEADER_BYTES = 78
_TYPE_CREATOR = b"BOOKMOBI"
# The Palm database layout puts two bytes of gap between the record table
# and the first record.
_RECORD_GAP_BYTES = 2
# Record 0: the 16-byte PalmDOC header, then the MOBI header at offset 16.
_MOBI_AT = 16
# The last MOBI header field read is the EXTH flag word at offset 128, so a
# header shorter than that cannot state what this reader needs.
_MINIMUM_HEADER_LENGTH = 132 - _MOBI_AT
_EXTH_FLAG = 0x40
_NO_INDEX = 0xFFFFFFFF
_CODECS = {1252: "cp1252", 65001: "utf-8"}
# The most bytes one value of `value_characters` can take in either codepage.
_BYTES_PER_CHARACTER = 4
# C0, DEL and C1. The claim grammar refuses a value holding any of them, and
# each C0 character costs six bytes once the child's report escapes it, so a
# header of them could pass the report's bound while within every other.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f]")


class _Malformed(Exception):
    """The file violates the layout; it carries nothing."""


class _OverLimit(Exception):
    """The header's decoded text passed its bound."""


def _exact(read: Callable[[int, int], bytes], offset: int, length: int) -> bytes:
    value = read(offset, length)
    if type(value) is not bytes or len(value) != length:
        raise _Malformed
    return value


def _u16(data: bytes, offset: int) -> int:
    return int(struct.unpack_from(">H", data, offset)[0])


def _u32(data: bytes, offset: int) -> int:
    return int(struct.unpack_from(">I", data, offset)[0])


def _record_zero(
    read: Callable[[int, int], bytes], size: int, limits: KindleHeaderLimits
) -> bytes:
    if size < DATABASE_HEADER_BYTES:
        raise _Malformed
    header = _exact(read, 0, DATABASE_HEADER_BYTES)
    if header[60:68] != _TYPE_CREATOR:
        raise _Malformed
    count = _u16(header, 76)
    table_end = DATABASE_HEADER_BYTES + 8 * count
    if not 1 <= count <= limits.record_count or table_end > size:
        raise _Malformed
    table = _exact(read, DATABASE_HEADER_BYTES, 8 * count)
    offsets = [_u32(table, 8 * index) for index in range(count)]
    previous = table_end + _RECORD_GAP_BYTES - 1
    for offset in offsets:
        if offset <= previous or offset >= size:
            raise _Malformed
        previous = offset
    end = offsets[1] if count > 1 else size
    length = end - offsets[0]
    if length > limits.record_zero_bytes or length < _MOBI_AT + 4:
        raise _Malformed
    return _exact(read, offsets[0], length)


def _decode(data: bytes, codec: str, limits: KindleHeaderLimits) -> str | None:
    """Strictly decode one value, or drop it whole.

    A value holding a control character is dropped too: no claim could keep
    it, and nothing is repaired.
    """
    if not data or len(data) > limits.value_characters * _BYTES_PER_CHARACTER:
        return None
    try:
        text = data.decode(codec, "strict")
    except UnicodeDecodeError:
        return None
    if _CONTROL.search(text) is not None:
        return None
    return text if 1 <= len(text) <= limits.value_characters else None


def _number(data: bytes) -> int:
    if len(data) != 4:
        raise _Malformed
    return _u32(data, 0)


def _parse(
    record_zero: bytes, limits: KindleHeaderLimits
) -> tuple[KindleHeaderFacts, tuple[KindleHeaderValue, ...]]:
    size = len(record_zero)
    encryption = _u16(record_zero, 12)
    if record_zero[_MOBI_AT : _MOBI_AT + 4] != b"MOBI" or size < _MOBI_AT + 8:
        raise _Malformed
    header_length = _u32(record_zero, _MOBI_AT + 4)
    header_end = _MOBI_AT + header_length
    if header_length < _MINIMUM_HEADER_LENGTH or header_end > size:
        raise _Malformed
    codec = _CODECS.get(_u32(record_zero, 28))
    if codec is None:
        raise _Malformed
    version = _u32(record_zero, 36)
    name_offset = _u32(record_zero, 84)
    name_length = _u32(record_zero, 88)
    if name_offset + name_length > size:
        raise _Malformed
    values: list[KindleHeaderValue] = []
    counts: dict[str, int] = {}
    decoded = 0

    def keep(record: KindleRecord, data: bytes) -> None:
        nonlocal decoded
        group = RECORD_GROUPS[record]
        if counts.get(group, 0) >= limits.values_per_kind:
            return
        text = _decode(data, codec, limits)
        if text is None:
            return
        decoded += len(text)
        if decoded > limits.header_characters:
            raise _OverLimit
        counts[group] = counts.get(group, 0) + 1
        values.append(KindleHeaderValue(record, text))

    keep(KindleRecord.FULL_NAME, record_zero[name_offset : name_offset + name_length])
    boundary = False
    cover = False
    if _u32(record_zero, 128) & _EXTH_FLAG:
        start = header_end
        if start + 12 > size or record_zero[start : start + 4] != b"EXTH":
            raise _Malformed
        block_end = start + _u32(record_zero, start + 4)
        records = _u32(record_zero, start + 8)
        if block_end < start + 12 or block_end > size or records > limits.exth_records:
            raise _Malformed
        position = start + 12
        for _ in range(records):
            if position + 8 > block_end:
                raise _Malformed
            number = _u32(record_zero, position)
            length = _u32(record_zero, position + 4)
            if length < 8 or position + length > block_end:
                raise _Malformed
            data = record_zero[position + 8 : position + length]
            if number == EXTH_KF8_BOUNDARY:
                boundary = _number(data) != _NO_INDEX
            elif number == EXTH_COVER_OFFSET:
                cover = _number(data) != _NO_INDEX
            elif (record := EXTH_TEXT_RECORDS.get(number)) is not None:
                keep(record, data)
            position += length
    generation = (
        KindleGeneration.KF8
        if version >= 8
        else KindleGeneration.JOINT
        if boundary
        else KindleGeneration.MOBI
    )
    facts = KindleHeaderFacts(
        KindleEncryption.NONE if encryption == 0 else KindleEncryption.DECLARED,
        generation,
        cover,
    )
    return facts, tuple(values)


def read_kindle_header(
    read: Callable[[int, int], bytes],
    size: int,
    limits: KindleHeaderLimits,
    source: Fingerprint,
) -> KindleInspection:
    """Read one header through `read(offset, length)`, closed on every path."""
    try:
        facts, values = _parse(_record_zero(read, size, limits), limits)
    except (_Malformed, struct.error):
        return KindleInspection(KindleInspectionOutcome.MALFORMED)
    except _OverLimit:
        return KindleInspection(KindleInspectionOutcome.RESOURCE_LIMIT)
    inspection = KindleInspection(
        KindleInspectionOutcome.SUCCESS, source, facts, values
    )
    # The report the child would send is measured, never cut: one past the
    # protocol's bound is a resource limit, not a child failure.
    if len(inspection.to_json().encode("utf-8")) > MAX_KINDLE_REPORT_BYTES:
        return KindleInspection(KindleInspectionOutcome.RESOURCE_LIMIT)
    return inspection


def inspect_kindle_descriptor(
    descriptor: int, context: dict[str, object]
) -> KindleInspection:
    """The child's whole Kindle capability over its one passed descriptor.

    The context is the EPUB child's closed envelope; `limits` is the Kindle
    profile. Nothing here opens a path, snapshots the file or writes.
    """
    try:
        limits = KindleHeaderLimits.from_data(context["limits"])
        expected = context["expected_source"]
        if type(expected) is not dict or set(expected) != {
            "algorithm",
            "digest",
            "schema",
        }:
            raise ValueError("invalid child context")
        source = Fingerprint(
            str(expected["algorithm"]),
            SchemaVersion(str(expected["schema"])),
            str(expected["digest"]),
        )
        information = os.fstat(descriptor)
        if not stat.S_ISREG(information.st_mode):
            return KindleInspection(KindleInspectionOutcome.UNAVAILABLE_SOURCE)
        return read_kindle_header(
            lambda offset, length: os.pread(descriptor, length, offset),
            information.st_size,
            limits,
            source,
        )
    except MemoryError:
        return KindleInspection(KindleInspectionOutcome.RESOURCE_LIMIT)
    except OSError:
        return KindleInspection(KindleInspectionOutcome.UNAVAILABLE_SOURCE)
    except (KeyError, TypeError, ValueError):
        return KindleInspection(KindleInspectionOutcome.INTERNAL_FAILURE)


__all__ = [
    "DATABASE_HEADER_BYTES",
    "inspect_kindle_descriptor",
    "read_kindle_header",
]
