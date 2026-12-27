"""Publish a judged work again, and keep its current cover."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_policy import (
    ResolvedMetadataPolicy,
    human_review_destinations,
)
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase


def _republished(repository: Any, report: MetadataReport) -> tuple[str, MetadataReport]:
    """Publish `report`'s work again with another publisher and admit it as
    a new review case; return that case and the report it reviews."""
    target = report.target
    fields = tuple(
        TargetField(field.destination, TargetFieldState.VALUE, "Another Publisher")
        if field.destination.value == "publisher"
        else field
        for field in target.fields
    )
    successor = MetadataReport.create(
        target=replace(target, fields=fields),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        cover_sources=report.cover_sources,
    )
    row = repository._connection.execute(
        "SELECT resolution.document FROM metadata_policy_state state "
        "JOIN metadata_policy_resolutions resolution "
        "ON resolution.generation=state.generation AND resolution.library_name=? "
        "WHERE state.singleton=1",
        (target.library,),
    ).fetchone()
    resolved = ResolvedMetadataPolicy.from_data(json.loads(row[0]))
    repository.publish(successor, lambda: True, expected_current=report.report_id)
    proposal_set = evaluate_report(
        successor, resolved.resolved_id, human_review_destinations(resolved)
    )
    repository.publish_proposal(proposal_set)
    case_id = json.loads(repository.admit_review_case(proposal_set))["review_case_id"]
    return case_id, successor


def _keep_cover(prepared: Any, expected_selection_id: str | None) -> None:
    """The owner keeps the current cover, over a switch when one is named."""
    repository = prepared.repository
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(prepared.review_case_id))["case"]
    )
    proposal = next(row for row in case.proposals if row["destination"] == "cover")
    document = repository.current_cover_consideration_document(prepared.review_case_id)
    repository.record_human_decision(
        HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination="cover",
            actor="owner",
            outcome="keep_current",
            selected_value=None,
            idempotency_key="synthetic-owner-keeps-cover-0001",
            occurred_at=11,
        ),
        cover_consideration_id=json.loads(document)["consideration_id"],
        cover_confirmation={
            "expected_selection_id": expected_selection_id,
            "confirm_unverified_match": False,
        },
    )
