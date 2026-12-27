"""Real cover producer and SQLite publication for retention proofs, and a
measured automatic cover choice."""

from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.domain import cover_qualification_policy
from mechanical_librarian.domain.cover_automatic_decision import CoverAutomaticDecision
from mechanical_librarian.domain.cover_qualification_policy import (
    MEASURED_REPLACEMENT_IDENTITY,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.audiobook_covers import SYNTHETIC_MEASURED_RECORD
from tests.support.cover_producers import _qualified_cover_report


@contextmanager
def retained_cover_case(
    root: Path,
) -> Iterator[
    tuple[
        SQLiteMetadataReportRepository,
        CoverConsiderationService,
        ReviewCase,
        MetadataReport,
    ]
]:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    report, _ = _qualified_cover_report(root)
    sources = report.cover_sources
    artifacts = CoverArtifactStore(root / "artifacts")
    repository = open_repository(root / "application.sqlite3")
    try:
        repository.publish(report, lambda: True)
        proposal = evaluate_report(report)
        repository.publish_proposal(proposal)
        case_id = json.loads(repository.admit_review_case(proposal))["review_case_id"]
        case = ReviewCase.create_from_data(
            json.loads(repository.get_review_case(case_id))["case"]
        )
        service = CoverConsiderationService(
            repository,
            read_preview=lambda artifact_id, _variant: next(
                artifacts.preview(source.artifact)
                for source in sources
                if source.artifact is not None
                and source.artifact.artifact_id == artifact_id
            ),
            read_preview_digest=artifacts.read_preview_digest,
            clock=lambda: 10,
        )
        service.ensure(
            case_id,
            report.to_json(),
            next(value for value in case.proposals if value["destination"] == "cover"),
        )
        yield repository, service, case, report
    finally:
        repository.close()


def add_owner_retry_events(connection: sqlite3.Connection, occurred_at: int) -> None:
    """One owner retry event for every cover consideration, then commit.

    A preparation that asked no reviewer has no Activity row (#2320); the
    owner's retry of the same comparison has one, which reads its report.
    The product records a retry on a new consideration; Activity does not
    check that pairing, so tests reuse the one they have.
    """
    rows = connection.execute(
        "SELECT consideration_id,review_case_id FROM cover_considerations"
    ).fetchall()
    for consideration_id, review_case_id in rows:
        document = _canonical_json(
            {
                "consideration_id": consideration_id,
                "decision_id": None,
                "kind": "owner_retry_prepared",
                "occurred_at": occurred_at,
                "review_case_id": review_case_id,
                "schema_version": "cover-consideration-event-v1",
            }
        )
        connection.execute(
            "INSERT INTO cover_consideration_events(event_id,consideration_id,"
            "review_case_id,kind,decision_id,occurred_at,document) "
            "VALUES(?,?,?,'owner_retry_prepared',NULL,?,?)",
            (
                "cover_consideration_event_"
                + hashlib.sha256(document.encode()).hexdigest(),
                consideration_id,
                review_case_id,
                occurred_at,
                document,
            ),
        )
    connection.commit()


NEW = "cover_" + "9" * 64


@pytest.fixture(autouse=True)
def _measured_record(monkeypatch: pytest.MonkeyPatch) -> None:
    # A switch of a populated cover is the measured rules' replacement, which
    # only a qualification record admits; this stands in for one (#1363).
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )


def _automatic_cover(suffix: str = "0") -> CoverAutomaticDecision:
    fixture = Path(__file__).parents[1] / "fixtures/cover-authority-v2.json"
    raw = json.loads(json.loads(fixture.read_text())["decisions"][0])
    arguments = {
        name: raw.get(name)
        for name in inspect.signature(CoverAutomaticDecision.create).parameters
    }
    arguments.update(
        rank_key=tuple(raw["rank_key"]),
        citation_ids=tuple(raw["citation_ids"]),
        policy_option="fixed_source_order:measured_replacement",
        qualification_identity=MEASURED_REPLACEMENT_IDENTITY,
        reason="below_floor",
        artifact_id=NEW,
        candidate_id="alternative_" + (suffix * 64)[:64],
    )
    return CoverAutomaticDecision.create(**arguments)
