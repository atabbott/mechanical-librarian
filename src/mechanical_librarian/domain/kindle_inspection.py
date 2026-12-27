"""Closed values the isolated Kindle header reader returns (#751).

The reader reads a MOBI or AZW3 file's database header, its record table and
record 0, and nothing else. This module names what crosses the child boundary
and what a report keeps of it: the decoded header values by the record they
were read from, and three closed facts. No refusal carries a value.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import ClassVar, Final, Mapping

from mechanical_librarian.domain.identifiers import Fingerprint, SchemaVersion

KINDLE_INSPECTION_SCHEMA: Final = "kindle-inspection-v1"
KINDLE_HEADER_LIMIT_PROFILE: Final = "kindle-header-limits-v1"
# The primary ebook formats a header reader prepares. KFX, `.azw`, `.prc` and
# `.pdb` are not among them: the target indexes none of them as an ebook.
KINDLE_FILE_FORMATS: Final = frozenset({"azw3", "mobi"})
# The claim basis, and the owner-facing source, of every header value.
KINDLE_HEADER_BASIS: Final = "kindle_header"
# The protocol document's own ceiling, one value at a time well inside it.
MAX_KINDLE_REPORT_BYTES: Final = 1_048_575
# File health's kind for an ebook whose header declares encryption (#2845),
# beside the audiobook kinds of `AudioHealthKind`.
EBOOK_ENCRYPTED: Final = "ebook_encrypted"


class KindleInspectionOutcome(StrEnum):
    SUCCESS = "success"
    MALFORMED = "malformed"
    RESOURCE_LIMIT = "resource_limit"
    TIMEOUT = "timeout"
    CANCELLATION = "cancellation"
    UNAVAILABLE_SOURCE = "unavailable_source"
    UNSTABLE_SOURCE = "unstable_source"
    CHILD_FAILURE = "child_failure"
    INTERNAL_FAILURE = "internal_failure"

    @property
    def succeeded(self) -> bool:
        return self is KindleInspectionOutcome.SUCCESS


class KindleEncryption(StrEnum):
    """What the PalmDOC header declares; nothing here reads encrypted text."""

    NONE = "none"
    DECLARED = "declared"


class KindleGeneration(StrEnum):
    MOBI = "mobi"
    KF8 = "kf8"
    # A MOBI header that names a KF8 boundary record. The boundary is never
    # followed.
    JOINT = "joint"


class KindleRecord(StrEnum):
    """The header surfaces a value is read from; EXTH by record number."""

    FULL_NAME = "full_name"
    AUTHOR = "exth_100"
    PUBLISHER = "exth_101"
    DESCRIPTION = "exth_103"
    ISBN = "exth_104"
    PUBLISHING_DATE = "exth_106"
    ASIN = "exth_113"
    LONG_TITLE = "exth_503"
    ASIN_ALTERNATE = "exth_504"
    LANGUAGE = "exth_524"


# The only EXTH records interpreted. Every other record is skipped by its
# length and never decoded.
EXTH_TEXT_RECORDS: Mapping[int, KindleRecord] = MappingProxyType(
    {
        100: KindleRecord.AUTHOR,
        101: KindleRecord.PUBLISHER,
        103: KindleRecord.DESCRIPTION,
        104: KindleRecord.ISBN,
        106: KindleRecord.PUBLISHING_DATE,
        113: KindleRecord.ASIN,
        503: KindleRecord.LONG_TITLE,
        504: KindleRecord.ASIN_ALTERNATE,
        524: KindleRecord.LANGUAGE,
    }
)
EXTH_KF8_BOUNDARY: Final = 121
EXTH_COVER_OFFSET: Final = 201
# The groups the per-kind value bound counts in: both ASIN records are one
# kind, and so are the two title surfaces.
RECORD_GROUPS: Mapping[KindleRecord, str] = MappingProxyType(
    {
        KindleRecord.FULL_NAME: "title",
        KindleRecord.LONG_TITLE: "title",
        KindleRecord.AUTHOR: "creator",
        KindleRecord.PUBLISHER: "publisher",
        KindleRecord.DESCRIPTION: "description",
        KindleRecord.ISBN: "isbn",
        KindleRecord.PUBLISHING_DATE: "publication_date",
        KindleRecord.ASIN: "asin",
        KindleRecord.ASIN_ALTERNATE: "asin",
        KindleRecord.LANGUAGE: "language",
    }
)


@dataclass(frozen=True, slots=True)
class KindleHeaderLimits:
    """The design-stage review's bounds; each is a hard cap, never raised."""

    record_count: int = 65_535
    record_zero_bytes: int = 262_144
    exth_records: int = 512
    value_characters: int = 16_384
    header_characters: int = 262_144
    values_per_kind: int = 16
    wall_seconds: int = 60

    HARD_CAPS: ClassVar[Mapping[str, int]] = MappingProxyType(
        {
            "record_count": 65_535,
            "record_zero_bytes": 262_144,
            "exth_records": 512,
            "value_characters": 16_384,
            "header_characters": 262_144,
            "values_per_kind": 16,
            "wall_seconds": 60,
        }
    )

    def __post_init__(self) -> None:
        for name, cap in self.HARD_CAPS.items():
            value = getattr(self, name)
            if type(value) is not int or not 1 <= value <= cap:
                raise ValueError("Kindle header limits are invalid")

    def to_data(self) -> dict[str, object]:
        return {
            "profile": KINDLE_HEADER_LIMIT_PROFILE,
            **{name: getattr(self, name) for name in self.HARD_CAPS},
        }

    @classmethod
    def from_data(cls, value: object) -> KindleHeaderLimits:
        if (
            type(value) is not dict
            or set(value) != {"profile", *cls.HARD_CAPS}
            or value["profile"] != KINDLE_HEADER_LIMIT_PROFILE
        ):
            raise ValueError("Kindle header limits are invalid")
        return cls(**{name: value[name] for name in cls.HARD_CAPS})


@dataclass(frozen=True, slots=True)
class KindleHeaderFacts:
    """The closed facts one readable header states."""

    encryption: KindleEncryption
    generation: KindleGeneration
    cover_declared: bool

    def __post_init__(self) -> None:
        if (
            type(self.encryption) is not KindleEncryption
            or type(self.generation) is not KindleGeneration
            or type(self.cover_declared) is not bool
        ):
            raise ValueError("Kindle header facts are invalid")

    def to_data(self) -> dict[str, object]:
        return {
            "cover_declared": self.cover_declared,
            "encryption": self.encryption.value,
            "generation": self.generation.value,
        }

    @classmethod
    def from_data(cls, value: object) -> KindleHeaderFacts:
        if type(value) is not dict or set(value) != {
            "cover_declared",
            "encryption",
            "generation",
        }:
            raise ValueError("Kindle header facts are invalid")
        return cls(
            KindleEncryption(value["encryption"]),
            KindleGeneration(value["generation"]),
            value["cover_declared"],
        )


@dataclass(frozen=True, slots=True)
class KindleHeaderValue:
    """One strictly decoded header value and the record it was read from."""

    record: KindleRecord
    text: str

    def __post_init__(self) -> None:
        if (
            type(self.record) is not KindleRecord
            or type(self.text) is not str
            or not 1
            <= len(self.text)
            <= KindleHeaderLimits.HARD_CAPS["value_characters"]
        ):
            raise ValueError("Kindle header value is invalid")


@dataclass(frozen=True, slots=True)
class KindleInspection:
    """One child run's closed result. A refusal carries its outcome alone."""

    outcome: KindleInspectionOutcome
    source: Fingerprint | None = None
    facts: KindleHeaderFacts | None = None
    values: tuple[KindleHeaderValue, ...] = ()

    def __post_init__(self) -> None:
        if type(self.outcome) is not KindleInspectionOutcome:
            raise ValueError("Kindle inspection is invalid")
        if self.outcome.succeeded:
            if (
                type(self.source) is not Fingerprint
                or type(self.facts) is not KindleHeaderFacts
                or type(self.values) is not tuple
                or any(type(value) is not KindleHeaderValue for value in self.values)
            ):
                raise ValueError("Kindle inspection is invalid")
            groups: dict[str, int] = {}
            for value in self.values:
                group = RECORD_GROUPS[value.record]
                groups[group] = groups.get(group, 0) + 1
            if (
                any(
                    count > KindleHeaderLimits.HARD_CAPS["values_per_kind"]
                    for count in groups.values()
                )
                or sum(len(value.text) for value in self.values)
                > (KindleHeaderLimits.HARD_CAPS["header_characters"])
            ):
                raise ValueError("Kindle inspection is invalid")
        elif self.source is not None or self.facts is not None or self.values:
            raise ValueError("Kindle inspection refusal carries a value")

    def to_json(self) -> str:
        return json.dumps(
            {
                "facts": None if self.facts is None else self.facts.to_data(),
                "outcome": self.outcome.value,
                "schema": KINDLE_INSPECTION_SCHEMA,
                "source": None
                if self.source is None
                else {
                    "algorithm": self.source.algorithm,
                    "digest": self.source.digest,
                    "schema": self.source.schema.value,
                },
                "values": [
                    {"record": value.record.value, "text": value.text}
                    for value in self.values
                ],
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, serialized: str) -> KindleInspection:
        if (
            type(serialized) is not str
            or len(serialized.encode("utf-8")) > MAX_KINDLE_REPORT_BYTES
        ):
            raise ValueError("Kindle inspection protocol is invalid")
        try:
            value = json.loads(serialized)
            if (
                type(value) is not dict
                or set(value) != {"facts", "outcome", "schema", "source", "values"}
                or value["schema"] != KINDLE_INSPECTION_SCHEMA
                or type(value["values"]) is not list
            ):
                raise ValueError
            source_data = value["source"]
            source = None
            if source_data is not None:
                if type(source_data) is not dict or set(source_data) != {
                    "algorithm",
                    "digest",
                    "schema",
                }:
                    raise ValueError
                source = Fingerprint(
                    source_data["algorithm"],
                    SchemaVersion(source_data["schema"]),
                    source_data["digest"],
                )
            values: list[KindleHeaderValue] = []
            for item in value["values"]:
                if type(item) is not dict or set(item) != {"record", "text"}:
                    raise ValueError
                values.append(
                    KindleHeaderValue(KindleRecord(item["record"]), item["text"])
                )
            result = cls(
                KindleInspectionOutcome(value["outcome"]),
                source,
                None
                if value["facts"] is None
                else KindleHeaderFacts.from_data(value["facts"]),
                tuple(values),
            )
        except (KeyError, TypeError, ValueError, RecursionError) as error:
            raise ValueError("Kindle inspection protocol is invalid") from error
        if result.to_json() != serialized:
            raise ValueError("Kindle inspection protocol is not canonical")
        return result


@dataclass(frozen=True, slots=True)
class KindleHeaderSection:
    """What a report keeps of one header: its facts, and each claim's record."""

    facts: KindleHeaderFacts
    # (local claim reference, the record it was read from), in claim order.
    claim_records: tuple[tuple[str, KindleRecord], ...] = ()

    def __post_init__(self) -> None:
        if (
            type(self.facts) is not KindleHeaderFacts
            or type(self.claim_records) is not tuple
            or any(
                type(entry) is not tuple
                or len(entry) != 2
                or type(entry[0]) is not str
                or not entry[0].startswith("local_")
                or type(entry[1]) is not KindleRecord
                for entry in self.claim_records
            )
            or len({entry[0] for entry in self.claim_records})
            != len(self.claim_records)
        ):
            raise ValueError("Kindle header section is invalid")

    def to_data(self) -> dict[str, object]:
        return {
            "claim_records": [
                {"record": record.value, "reference": reference}
                for reference, record in self.claim_records
            ],
            "facts": self.facts.to_data(),
        }

    @classmethod
    def from_data(cls, value: object) -> KindleHeaderSection:
        if (
            type(value) is not dict
            or set(value) != {"claim_records", "facts"}
            or type(value["claim_records"]) is not list
        ):
            raise ValueError("Kindle header section is invalid")
        entries: list[tuple[str, KindleRecord]] = []
        for item in value["claim_records"]:
            if type(item) is not dict or set(item) != {"record", "reference"}:
                raise ValueError("Kindle header section is invalid")
            entries.append((item["reference"], KindleRecord(item["record"])))
        return cls(KindleHeaderFacts.from_data(value["facts"]), tuple(entries))


def automatic_excluded_format(file_format: object) -> bool:
    """Whether a report's file format stays outside the qualified automatic matrix.

    A Kindle header is prepared and reviewed, but nothing it leads to is
    decided automatically until the owner-run qualification (#1482) passes.
    """
    return file_format in KINDLE_FILE_FORMATS


__all__ = [
    "EXTH_COVER_OFFSET",
    "EXTH_KF8_BOUNDARY",
    "EXTH_TEXT_RECORDS",
    "KINDLE_FILE_FORMATS",
    "KINDLE_HEADER_BASIS",
    "KINDLE_HEADER_LIMIT_PROFILE",
    "KINDLE_INSPECTION_SCHEMA",
    "KindleEncryption",
    "KindleGeneration",
    "KindleHeaderFacts",
    "KindleHeaderLimits",
    "KindleHeaderSection",
    "KindleHeaderValue",
    "KindleInspection",
    "KindleInspectionOutcome",
    "KindleRecord",
    "RECORD_GROUPS",
    "automatic_excluded_format",
]
