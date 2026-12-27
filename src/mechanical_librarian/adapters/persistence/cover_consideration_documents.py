"""Lossless SQLite representation of an expanded v7 cover consideration.

Reports are immutable canonical evidence owned by metadata_reports. Readers bind
both documents in one SQLite snapshot; application hashes always cover expansion.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable

from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.application.cover_consideration import (
    SCHEMA_VERSION as COVER_CONSIDERATION_SCHEMA,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.metadata_report import MetadataReport


def compact_cover_consideration(
    document: str,
    report_document: str,
    parse_report: Callable[[str], MetadataReport] | None = None,
) -> str:
    """Replace only an exact canonical report, inside the publication transaction."""
    try:
        value = json.loads(document)
        report = (parse_report or MetadataReport.from_json)(report_document)
        if (
            type(value) is not dict
            or value.get("schema_version") != COVER_CONSIDERATION_SCHEMA
            or value.get("report_document") != report_document
            or value.get("report_id") != report.report_id
            or "report_document_digest" in value
            or _canonical_json(value) != document
            or report.to_json() != report_document
            or not 2 <= len(document.encode("utf-8")) <= 12_582_912
        ):
            raise ValueError
        del value["report_document"]
        value["report_document_digest"] = hashlib.sha256(
            report_document.encode("utf-8")
        ).hexdigest()
        return _canonical_json(value)
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise MetadataReportError("cover consideration is invalid") from error


def _compacts_again(
    expanded: str,
    report_document: str,
    report_id: str,
    parse_report: Callable[[str], MetadataReport],
) -> bool:
    """Whether `compact_cover_consideration` certainly gives the document back.

    Asked only of an expansion just written from a canonical document that named
    this report, so writing it again would change nothing; and a report that
    parses is its own canonical text. What is left is the parse, the identity
    and the size. Anything else is not certain, and the caller then compacts it
    to refuse as it always has.
    """
    try:
        return (
            len(expanded.encode("utf-8")) <= 12_582_912
            and parse_report(report_document).report_id == report_id
        )
    except Exception:
        return False


def expand_cover_consideration(
    document: str,
    report_document: str,
    report_document_digest: str,
    document_digest: str,
    report_id: str,
    *,
    parse_report: Callable[[str], MetadataReport] | None = None,
) -> str:
    """Refuse missing or mismatched joins; never turn corrupt evidence into absence.

    `parse_report` is the start's parser, which holds the report it last read; a
    caller without one has the expansion compacted again in full.
    """
    try:
        if (
            type(document) is not str
            or not 2 <= len(document.encode("utf-8")) <= 12_582_912
            or type(report_document) is not str
            or not 2 <= len(report_document.encode("utf-8")) <= 2_097_152
        ):
            raise ValueError
        value = json.loads(document)
        if (
            type(value) is not dict
            or "report_document" in value
            or value.get("schema_version") != COVER_CONSIDERATION_SCHEMA
            or value.get("report_id") != report_id
            or value.get("report_document_digest") != report_document_digest
            or hashlib.sha256(report_document.encode("utf-8")).hexdigest()
            != report_document_digest
            or _canonical_json(value) != document
        ):
            raise ValueError
        del value["report_document_digest"]
        value["report_document"] = report_document
        expanded = _canonical_json(value)
        if (
            (
                parse_report is None
                or not _compacts_again(
                    expanded, report_document, report_id, parse_report
                )
            )
            and compact_cover_consideration(expanded, report_document, parse_report)
            != document
        ) or (hashlib.sha256(expanded.encode("utf-8")).hexdigest() != document_digest):
            raise ValueError
        return expanded
    except (
        KeyError,
        TypeError,
        ValueError,
        RecursionError,
        MetadataReportError,
    ) as error:
        raise MetadataReportError("cover consideration is unavailable") from error
