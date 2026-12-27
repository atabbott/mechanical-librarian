"""Metadata policy drafts, and activations that meet a changed work."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.metadata_policy import PolicyNotebook
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.preparation_pipeline import PRODUCER as _PRODUCER
from tests.support.preparation_pipeline import entry as _entry
from tests.support.review_cases import _report


def _draft() -> MetadataPolicyProfile:
    options = dict(DEFAULT_OPTIONS)
    options["date_precision"] = "full_date"
    return MetadataPolicyProfile.create(
        "Reviewed policy",
        options,
        {
            field: "ignore"
            if field == "tags"
            else ("unsupported" if field == "explicit" else "ask")
            for field in OPTION_CATALOGUE
        },
    )


def _current_case_with_completed_work(path: Path, report: MetadataReport | None = None):
    repository = open_repository(path)
    report = _report() if report is None else report
    repository.publish(report, lambda: True)
    old = evaluate_report(report)
    repository.publish_proposal(old)
    admitted = json.loads(repository.admit_review_case(old))
    repository.request_review_scan(
        report.target.connection, report.target.library, "lib-1", _PRODUCER, 10
    )
    discovery = repository.claim_review_pipeline_action(11)
    assert discovery is not None
    repository.complete_review_discovery(
        discovery,
        1,
        "a" * 64,
        (
            replace(
                _entry(report.target.item, report.file.identity),
                library=report.target.library,
            ),
        ),
        12,
    )
    action = repository.claim_review_pipeline_action(13)
    assert action is not None
    repository.advance_review_pipeline_action(action, report.report_id, 14)
    action = repository.claim_review_pipeline_action(15)
    assert action is not None
    repository.advance_review_pipeline_action(action, None, 16)
    action = repository.claim_review_pipeline_action(17)
    assert action is not None
    repository.advance_review_pipeline_action(action, old.proposal_set_id, 18)
    action = repository.claim_review_pipeline_action(19)
    assert action is not None
    repository.advance_review_pipeline_action(action, admitted["review_case_id"], 20)
    action = repository.claim_review_pipeline_action(21)
    assert action is not None
    repository.advance_review_pipeline_action(action, None, 22)
    repository.claim_review_pipeline_action(23)
    return repository, report, old, admitted["review_case_id"]


def _partly_failed_activation(path: Path, route: str):
    """Activate while the only item's work moves to a newer report (#1369).

    `provider` fails the item at activation, because its provider work already
    carries the newer report; `extraction` fails it when the restarted
    extraction publishes one.
    """
    repository, report, _, old_case_id = _current_case_with_completed_work(path)
    newer = _report("Changed title", "c", "d")
    if route == "provider":
        repository.publish(newer, lambda: True, None, lambda value, exact: None)
        repository._connection.execute(
            "UPDATE review_preparation_work SET stage='provider',state='queued',"
            "report_id=?,outcome=NULL,updated_at=24",
            (newer.report_id,),
        )
    else:
        repository._connection.execute(
            "UPDATE review_preparation_work SET stage='extraction',state='queued',"
            "attempt=0,recovery_attempt=0,report_id=NULL,proposal_set_id=NULL,"
            "review_case_id=NULL,failure_code=NULL,outcome=NULL,updated_at=24"
        )
    repository._connection.execute(
        "UPDATE review_preparation_scans SET state='processing',updated_at=24"
    )
    repository._connection.commit()
    draft = _draft()
    repository.create_metadata_policy_draft(draft.canonical_json)
    notebook = PolicyNotebook(repository, (report.target.library,), {})
    transition = notebook.activate(
        draft.policy_id,
        MetadataPolicyProfile.builtin().policy_id,
        25,
        expected_active_generation=1,
    ).transition
    assert transition is not None
    if route == "extraction":
        extraction = repository.claim_review_pipeline_action(26)
        assert extraction is not None
        repository.publish(
            newer,
            lambda: True,
            None,
            lambda value, exact: value.complete_review_extraction_publication(
                extraction, exact.report_id, 27
            ),
        )
    failed = repository.metadata_policy_transition()
    assert failed is not None
    assert ("completed_with_failures", 0, 1, 1) == (
        failed.state,
        failed.completed,
        failed.failed,
        failed.total,
    )
    return repository, notebook, report, newer, draft, failed, old_case_id
