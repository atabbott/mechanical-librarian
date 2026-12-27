"""Synthetic shadow review packets for decision tests (moved from
tests/unit/test_shadow_decision.py so other tests share them, #2470)."""

from __future__ import annotations

import json
from typing import Any

from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from tests.unit.shadow_packet_fixtures import synthetic_packet

__all__ = ["_packet", "_rebuild"]


def _packet(
    destination: str = "title",
    *,
    sufficiency: str = "candidate",
    provider_support: int = 2,
    local_support: int = 1,
    target_only: int = 0,
    candidate_count: int = 1,
) -> ShadowReviewPacket:
    data = json.loads(synthetic_packet().to_json())
    proposal = data["proposals"][0]
    proposal["destination"] = destination
    proposal["decision_summary"] = {
        "evidence_sufficiency": sufficiency,
        "target_only_preservation": target_only,
    }
    candidate = proposal["candidates"][0]
    if destination == "language":
        candidate["value"] = {"kind": "text", "value": "en"}
    work_field = destination in {"title", "authors"}
    candidate["scope"] = "work" if work_field else "edition"
    candidate["decision_summary"]["evidence_scope"] = candidate["scope"]
    candidate["decision_summary"]["selected_manifestation_binding"] = (
        "associated_work_only" if work_field else "established"
    )
    candidate["decision_summary"]["support"] = {
        "independent_provider_correlations": provider_support,
        "local_evidence": local_support,
        "target_only_preservation": 0,
    }
    if destination == "publishedDate":
        precision = "day"
        candidate["date_event"] = "manifestation_publication"
        candidate["date_precision"] = precision
        candidate["value"] = {
            "kind": "text",
            "value": "2024-08-04" if precision == "day" else "2024",
        }
        data["citations"][0]["fact"].update(
            {
                "date_event": "manifestation_publication",
                "date_precision": precision,
            }
        )
        candidate["decision_summary"]["publication"] = {
            "destination": destination,
            "event": "manifestation_publication",
            "logical_field": "publication",
            "paired_destination_consistency": "consistent",
            "precision": precision,
            "report_only": True,
            "write_eligibility": "unsupported",
        }
    else:
        candidate["date_event"] = None
        candidate["date_precision"] = None
        candidate["decision_summary"]["publication"] = None
    if candidate_count == 0:
        proposal["candidates"] = []
        data["correlations"] = []
    elif candidate_count == 2:
        second = json.loads(json.dumps(candidate))
        second["candidate_id"] = "alternative_5" + "5" * 63
        proposal["candidates"].append(second)
        data["correlations"][0]["candidate_ids"].append(second["candidate_id"])
    return ShadowReviewPacket(
        data["review_case_id"],
        tuple(data["proposals"]),
        tuple(data["citations"]),
        tuple(data["correlations"]),
        data["schema_version"],
        data["bibliographic_relationship_schema_version"],
        tuple(data["bibliographic_combinations"]),
    )


def _rebuild(data: dict[str, Any]) -> ShadowReviewPacket:
    return ShadowReviewPacket(
        data["review_case_id"],
        tuple(data["proposals"]),
        tuple(data["citations"]),
        tuple(data["correlations"]),
        data["schema_version"],
        data["bibliographic_relationship_schema_version"],
        tuple(data["bibliographic_combinations"]),
    )
