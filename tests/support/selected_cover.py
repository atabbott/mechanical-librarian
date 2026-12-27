"""A cover the owner chose, with everything its write needs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, NamedTuple, cast

from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.application.cover_policy import CoverPolicy
from mechanical_librarian.domain.cover_evidence import (
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
)
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.cover_packet_cases import _report
from tests.support.cover_producers import _preview, _source, adapter_cover_value


class _SelectedCover(NamedTuple):
    """A real current consideration, its selected candidate and the owner
    decision choosing it, over a fresh store; nothing is recorded yet."""

    sources: tuple[CoverSource, CoverSource]
    report: MetadataReport
    repository: SQLiteMetadataReportRepository
    artifacts: CoverArtifactStore
    case: ReviewCase
    proposal: dict[str, object]
    policy: CoverPolicy
    consideration_now: list[int]
    consideration_service: CoverConsiderationService
    consideration: dict[str, object]
    selected: Any
    selected_value: dict[str, Any]
    decision: HumanDecision
    review_case_id: str


def _selected_cover(
    root: Path, *, current_404: bool = False, current_refused: str | None = None
) -> _SelectedCover:
    """With ``current_404`` Audiobookshelf answers 404 for the declared cover;
    with ``current_refused`` the decoder refused the bytes it served, whose
    digest that is."""
    incumbent_preview = _preview(1)
    alternative_preview = _preview(2)
    sources = (
        _source(1, incumbent_preview, incumbent=True),
        _source(2, alternative_preview, embedded=True),
    )
    base = _report(
        (
            CoverSource(
                sources[0].source_id, CoverSourceKind.ABS, CoverSourceState.ABSENT
            ),
            sources[1],
        )
        if current_404
        else (
            CoverSource(
                sources[0].source_id,
                CoverSourceKind.ABS,
                CoverSourceState.DECODE_FAILED,
                original_digest=current_refused,
            ),
            sources[1],
        )
        if current_refused is not None
        else sources
    )
    fields = tuple(
        TargetField(
            field.destination,
            TargetFieldState.VALUE,
            adapter_cover_value(),
        )
        if field.destination is TargetDestination.COVER
        else field
        for field in base.target.fields
    )
    report = MetadataReport.create(
        target=TargetFacts(
            base.target.connection,
            base.target.library,
            base.target.item,
            fields,
        ),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        cover_sources=base.cover_sources,
    )

    repository = open_repository(root / "application.sqlite3")
    artifacts = CoverArtifactStore(root / "artifacts")
    for index, (source, preview) in enumerate(
        zip(
            sources,
            (incumbent_preview, alternative_preview),
            strict=True,
        ),
        1,
    ):
        assert source.artifact is not None
        artifacts.stage(source.artifact, f"original-{index}".encode(), preview)

    repository.publish(report, lambda: True)
    proposal_set = evaluate_report(report)
    repository.publish_proposal(proposal_set)
    review_case_id = json.loads(repository.admit_review_case(proposal_set))[
        "review_case_id"
    ]
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(review_case_id))["case"]
    )
    proposal = next(
        value for value in case.proposals if value["destination"] == "cover"
    )
    policy = CoverPolicy()
    repository.bind_current_cover_policy(policy.reference)
    consideration_now = [100]
    consideration_service = CoverConsiderationService(
        repository,
        read_preview=lambda artifact_id, _variant: artifacts.read_preview_digest(
            next(
                source.artifact.preview_digest
                for source in sources
                if source.artifact is not None
                and source.artifact.artifact_id == artifact_id
            )
        ),
        read_preview_digest=artifacts.read_preview_digest,
        require_artifact=artifacts.require_artifact,
        clock=lambda: consideration_now[0],
        policy=policy,
    )
    repository.bind_current_cover_replay(consideration_service.replay_reference)
    repository.bind_owner_cover_validation(consideration_service.require_owner_cover)

    repository.bind_cover_consideration_currentness(lambda *_: False)
    consideration = consideration_service.ensure(
        review_case_id, report.to_json(), proposal
    )
    selected = next(
        candidate
        for candidate in consideration["candidates"]
        if not candidate["incumbent"] and candidate["selectable"]
    )
    selected_value = {
        "kind": "cover",
        "value": selected["artifact_id"],
    }
    decision = HumanDecision.create(
        case,
        proposal_id=cast(str, proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination="cover",
        actor="owner",
        outcome="accept",
        selected_value=selected_value,
        idempotency_key="cover-activation-0001",
        occurred_at=101,
    )
    return _SelectedCover(
        sources,
        report,
        repository,
        artifacts,
        case,
        proposal,
        policy,
        consideration_now,
        consideration_service,
        consideration,
        selected,
        selected_value,
        decision,
        review_case_id,
    )
