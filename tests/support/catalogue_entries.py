"""The catalogue item a report was read from, and one stored evaluation."""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import replace

from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.preparation_pipeline import entry as _entry
from tests.support.review_cases import _report


def _publish_proposal_set(connection: sqlite3.Connection, seed: str) -> str:
    """Persist one real evaluator output a work can be admitted against.

    A work that completes without a case still names the proposal set it found
    nothing to ask about, so a fixture that advances the proposal stage has to
    hand it one (#966).
    """
    report = _report(title=f"Proposed {seed}", file_identity=seed)
    document = report.to_json()
    connection.execute(
        "INSERT OR IGNORE INTO metadata_reports(report_id,connection_name,library_name,"
        "item_id,file_identity,content_digest,schema_version,document_digest,document) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (
            report.report_id,
            report.target.connection,
            report.target.library,
            report.target.item,
            report.file.identity,
            report.file.content_digest,
            report.schema_version,
            hashlib.sha256(document.encode()).hexdigest(),
            document,
        ),
    )
    proposal = evaluate_report(report)
    connection.execute(
        "INSERT OR IGNORE INTO proposal_sets(proposal_set_id,report_id,policy_version,document) "
        "VALUES(?,?,?,?)",
        (
            proposal.proposal_set_id,
            report.report_id,
            proposal.policy_version,
            proposal.to_json(),
        ),
    )
    return proposal.proposal_set_id


def _report_entry(report: MetadataReport) -> CatalogueEntry:
    """The catalogue item ``report`` was read from, in its own library."""
    return replace(
        _entry(report.target.item, report.file.identity),
        library=report.target.library,
    )


def _audio_entry(item_id: str, file_identity: str) -> CatalogueEntry:
    return CatalogueEntry(
        "primary",
        "fiction",
        "lib-1",
        item_id,
        1,
        "Recorded work",
        ("Example Author",),
        False,
        False,
        "singular-supported",
        file_identity,
        f"/{item_id}.m4b",
        "m4b",
        "audiobooks",
    )
