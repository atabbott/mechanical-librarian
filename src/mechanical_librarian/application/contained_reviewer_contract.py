"""Reviewer request and result contracts: the bounded request each engine
receives and the closed result document it must return."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Literal, get_args

from mechanical_librarian.application.cover_packet_semantics import (
    MAX_COVER_PREVIEW_BYTES as MAX_IMAGE_BYTES,
)
from mechanical_librarian.application.cover_packet_semantics import (
    bind_cover_packet,
)

MAX_INPUT_BYTES = 1_048_576
MAX_SCHEMA_BYTES = 65_536
# The reasons a cover consideration may report for an unavailable reviewer:
# the browser's two resource limits. A stale model is not one. No production
# path reports it (a profile that breaks any cover limit is refused whole as
# profile_contract_mismatch, and composition passes no reason), and the
# response schema and browser state exactly these two.
CoverUnavailableReason = Literal[
    "profile contract requires memory_bytes=1073741824",
    "profile contract requires process_limit=32",
]
_COVER_PROFILE_CONTRACT_REASONS: frozenset[str] = frozenset(
    get_args(CoverUnavailableReason)
)
_COVER_REFERENCE = re.compile(r"^cover_transport_ref_[0-9a-f]{64}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


class ContainedReviewerError(RuntimeError):
    """A value-free failure at the contained-reviewer trust boundary."""

    _CODES = frozenset(
        {
            "auth",
            "cancel",
            "local_cli_abort",
            "malformed_output",
            "profile",
            "profile_contract_mismatch",
            "response_format",
            "runtime",
            "setup",
            "spawn",
            "timeout",
        }
    )

    def __init__(self, code: str, *, count: int = 0, digest: str | None = None) -> None:
        if (
            code not in self._CODES
            or type(count) is not int
            or not 0 <= count <= 2_147_483_647
        ):
            raise ValueError("invalid contained-reviewer failure")
        if digest is not None and re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise ValueError("invalid contained-reviewer failure")
        self.code = code
        self.count = count
        self.digest = digest
        super().__init__(code)


def is_cover_profile_contract_reason(value: str | None) -> bool:
    """Accept only fixed value-free unavailable reasons at the projection seam."""
    return value is None or value in _COVER_PROFILE_CONTRACT_REASONS


@dataclass(frozen=True, slots=True)
class _CoverReviewImage:
    """One opaque, digest-bound PNG input; no caller path or URL is admitted."""

    reference: str
    digest: str
    payload: bytes

    def __post_init__(self) -> None:
        if (
            _COVER_REFERENCE.fullmatch(self.reference) is None
            or _DIGEST.fullmatch(self.digest) is None
            or type(self.payload) is not bytes
            or not 1 <= len(self.payload) <= MAX_IMAGE_BYTES
            or hashlib.sha256(self.payload).hexdigest() != self.digest
            or not self.payload.startswith(b"\x89PNG\r\n\x1a\n")
        ):
            raise ContainedReviewerError("response_format")


@dataclass(frozen=True, slots=True)
class ContainedReviewRequest:
    """Sanitized image-free input and one closed JSON result schema."""

    instruction: str
    input_document: str
    output_schema: str

    def __post_init__(self) -> None:
        try:
            input_value = json.loads(
                self.input_document,
                object_pairs_hook=unique_json_object,
                parse_constant=_reject_json_constant,
            )
            schema_value = json.loads(
                self.output_schema,
                object_pairs_hook=unique_json_object,
                parse_constant=_reject_json_constant,
            )
            if (
                type(self.instruction) is not str
                or not 1 <= len(self.instruction.encode("utf-8")) <= 4096
                or any(
                    ord(value) < 32 and value not in "\n\t"
                    for value in self.instruction
                )
                or not 2 <= len(self.input_document.encode("utf-8")) <= MAX_INPUT_BYTES
                or not 2 <= len(self.output_schema.encode("utf-8")) <= MAX_SCHEMA_BYTES
                or canonical_json(input_value) != self.input_document
                or canonical_json(schema_value) != self.output_schema
                or type(input_value) is not dict
                or type(schema_value) is not dict
            ):
                raise ValueError
        except (
            json.JSONDecodeError,
            RecursionError,
            TypeError,
            UnicodeError,
            ValueError,
        ) as error:
            raise ContainedReviewerError("response_format") from error

    @property
    def digest(self) -> str:
        return hashlib.sha256(
            canonical_json(
                {
                    "input": self.input_document,
                    "instruction": self.instruction,
                    "images": [],
                    "output_schema": self.output_schema,
                }
            ).encode("utf-8")
        ).hexdigest()


@dataclass(frozen=True, slots=True, init=False)
class _CoverReviewRequest:
    """Fully parsed cover packet plus its exact ordered private images."""

    instruction: str
    input_document: str
    output_schema: str
    images: tuple[_CoverReviewImage, ...]

    def __new__(cls) -> "_CoverReviewRequest":
        raise TypeError("cover requests require full packet admission")

    @classmethod
    def _admit(
        cls,
        base: ContainedReviewRequest,
        images: tuple[_CoverReviewImage, ...],
    ) -> "_CoverReviewRequest":
        request = object.__new__(cls)
        object.__setattr__(request, "instruction", base.instruction)
        object.__setattr__(request, "input_document", base.input_document)
        object.__setattr__(request, "output_schema", base.output_schema)
        object.__setattr__(request, "images", images)
        return request

    @property
    def digest(self) -> str:
        return hashlib.sha256(
            canonical_json(
                {
                    "input": self.input_document,
                    "instruction": self.instruction,
                    "images": [
                        {"reference": value.reference, "sha256": value.digest}
                        for value in self.images
                    ],
                    "output_schema": self.output_schema,
                }
            ).encode("utf-8")
        ).hexdigest()


def admit_cover_review_request(
    instruction: str,
    packet_document: str,
    output_schema: str,
    image_payloads: tuple[tuple[str, str, bytes], ...],
) -> _CoverReviewRequest:
    """Fully validate one exact current cover-review packet and its image mapping."""
    try:
        base = ContainedReviewRequest(instruction, packet_document, output_schema)
        admitted = bind_cover_packet(packet_document, image_payloads)
        images = tuple(_CoverReviewImage(*value) for value in admitted.images)
        return _CoverReviewRequest._admit(base, images)
    except (
        json.JSONDecodeError,
        RecursionError,
        TypeError,
        UnicodeError,
        ValueError,
    ) as error:
        raise ContainedReviewerError("response_format") from error


@dataclass(frozen=True, slots=True)
class ContainedReviewResult:
    document: str
    digest: str

    def __post_init__(self) -> None:
        try:
            value = json.loads(self.document, object_pairs_hook=unique_json_object)
            if (
                type(value) is not dict
                or canonical_json(value) != self.document
                or hashlib.sha256(self.document.encode("utf-8")).hexdigest()
                != self.digest
            ):
                raise ValueError
        except (json.JSONDecodeError, RecursionError, TypeError, ValueError) as error:
            raise ContainedReviewerError("malformed_output") from error


def unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> object:
    raise ValueError(value)


__all__ = [
    "ContainedReviewRequest",
    "ContainedReviewResult",
    "ContainedReviewerError",
    "CoverUnavailableReason",
    "admit_cover_review_request",
    "canonical_json",
]
