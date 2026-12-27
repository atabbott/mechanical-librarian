"""Case reports and cover comparisons for policy previews."""

from __future__ import annotations

import json

from mechanical_librarian.domain.metadata_report import (
    FileFacts,
    MetadataReport,
    TargetFacts,
)
from tests.support.proposal_evidence import (
    bibliographic_report as _bibliographic_report,
)
from tests.support.proposal_evidence import bibliographic_source as _source


def _case_report(index: int) -> MetadataReport:
    source = _bibliographic_report(
        current_title="Current title",
        providers=(
            _source("catalogue", f"edition-{index}", titles=("Corrected title",)),
        ),
    )
    return MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", f"item-{index:02d}", source.target.fields
        ),
        file=FileFacts(index, f"{index:064x}", f"{index + 100:064x}"),
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=source.providers,
        cover_sources=source.cover_sources,
    )


def _record_cover_comparison(
    repository,
    report: MetadataReport,
    review_case_id: str,
    index: int,
    *,
    outcome: str,
    reason: str | None = None,
    fetching: bool = False,
    schema_version: str | None = None,
    policy_report_document: str | None = None,
    candidates: list[object] | None = None,
) -> str:
    """Record a synthetic current comparison whose policy report has a stage."""
    from mechanical_librarian.adapters.persistence.cover_considerations import (
        COVER_CONSIDERATION_SCHEMA,
    )
    from mechanical_librarian.application.cover_policy import SCHEMA_VERSION

    fills = outcome in {"fill", "replace", "suggest"}
    reference = f"cover-candidate-reference-{index}"
    policy_report = {
        "actual_target_state": "known_empty"
        if outcome in {"fill", "empty"}
        else "known_populated",
        "owner_ready": True,
        "recommended_candidate_reference": reference if fills else None,
        "schema_version": schema_version or SCHEMA_VERSION,
        "stage": {
            "choice": reference if fills else None,
            "edition_preferred": False,
            "exclusions": [],
            "groups": [],
            "issues": [reason] if reason else [],
            "language": None,
            "outcome": outcome,
            "reason": reason,
        },
        "status": "recommended" if fills else "abstained",
    }
    consideration_id = f"cover_consideration_{index:064x}"
    replay_digest = f"{index + 500:064x}"
    repository.record_cover_consideration(
        json.dumps(
            {
                "candidates": candidates
                if candidates is not None
                else [
                    {
                        "artifact_id": f"cover_artifact_{index:064x}",
                        "deterministic_citations": ["cover-citation"],
                        "deterministic_rank_key": [1],
                        "incumbent": False,
                        "reference": reference,
                        "selectable": True,
                    }
                ]
                if fills
                else [],
                "consideration_id": consideration_id,
                "policy_reference": f"cover-policy-reference-{index}",
                "policy_report_document": policy_report_document
                or json.dumps(policy_report, separators=(",", ":"), sort_keys=True),
                "provider_fetching": fetching,
                "replay_digest": replay_digest,
                "replay_reference": f"cover-replay-reference-{index}",
                "report_document": report.to_json(),
                "report_id": report.report_id,
                "review_case_id": review_case_id,
                "schema_version": COVER_CONSIDERATION_SCHEMA,
                "supersedes_id": None,
            },
            separators=(",", ":"),
            sort_keys=True,
        ),
        review_case_id=review_case_id,
        report_id=report.report_id,
        replay_digest=replay_digest,
        supersedes_id=None,
        occurred_at=10,
    )
    return consideration_id
