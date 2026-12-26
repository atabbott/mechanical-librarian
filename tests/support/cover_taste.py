"""Synthetic canonical previews for taste profile builds (#1372)."""

from __future__ import annotations

import hashlib
import io
import json
import random
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from PIL import Image

from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.application.contained_reviewer_contract import canonical_json
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationService,
)
from mechanical_librarian.application.cover_packet_semantics import (
    NormalizedCoverPreview,
    normalize_cover_preview,
)
from mechanical_librarian.application.cover_policy import CoverPolicy
from mechanical_librarian.application.cover_taste_judge_contract import (
    AdmittedTasteJudgeRequest,
    TasteJudgeImage,
    admit_taste_judge_request,
)
from mechanical_librarian.application.review_web import RecordHumanDecision
from mechanical_librarian.domain.cover_taste import (
    COVER_TASTE_PROFILE_SCHEMA,
    COVER_TASTE_VERDICT_SCHEMA,
    TasteProfile,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import ProposalSet, evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.cover_producers import _qualified_cover_report


def stored_preview(index: int, size: tuple[int, int] = (32, 48)) -> bytes:
    """A small flat-colour preview as the artifact store holds one."""
    output = io.BytesIO()
    colour = (index % 251, (index * 3) % 251, (index * 7) % 251, 255)
    Image.new("RGBA", size, colour).save(output, "PNG")
    return output.getvalue()


def noise_preview(seed: int) -> bytes:
    """A 320 × 480 noise preview: the largest a canonical preview can be."""
    rng = random.Random(seed)
    output = io.BytesIO()
    Image.frombytes("RGBA", (320, 480), rng.randbytes(320 * 480 * 4)).save(
        output, "PNG"
    )
    return output.getvalue()


def canonical(payload: bytes) -> NormalizedCoverPreview:
    """The canonical PNG a consideration records for a stored preview."""
    return normalize_cover_preview(
        payload, source_sha256=hashlib.sha256(payload).hexdigest()
    )


def record_owner_cover_decisions(
    root: Path,
    repository: SQLiteMetadataReportRepository,
    count: int,
    *,
    start: int = 0,
    before_decision: Callable[[str], None] | None = None,
    keep: bool = False,
    propose: Callable[[MetadataReport], ProposalSet] | None = None,
) -> None:
    """Record `count` owner cover choices through the real decision command.

    Each item's consideration offers its current cover and one larger
    candidate of another art; the owner chooses the candidate, or keeps the
    current cover when `keep`. `before_decision`, when given, runs with each
    case id just before its decision is recorded. `propose` evaluates each
    report (by default over the ledger's derived epoch, which a regeneration
    moves on); a store with an active policy needs it evaluated under that
    policy.
    """
    base, _ = _qualified_cover_report(root, candidate_size=(1200, 1800))
    artifacts = CoverArtifactStore(root / "artifacts")
    policy = CoverPolicy()
    repository.bind_current_cover_policy(policy.reference)
    digests = {
        source.artifact.artifact_id: source.artifact.preview_digest
        for source in base.cover_sources
        if source.artifact is not None
    }
    service = CoverConsiderationService(
        repository,
        read_preview=lambda artifact_id, _variant: artifacts.read_preview_digest(
            digests[artifact_id]
        ),
        read_preview_digest=artifacts.read_preview_digest,
        require_artifact=artifacts.require_artifact,
        clock=lambda: 100,
        policy=policy,
    )
    repository.bind_current_cover_replay(service.replay_reference)
    repository.bind_owner_cover_validation(service.require_owner_cover)
    repository.bind_cover_consideration_currentness(lambda *_: False)
    for index in range(start, start + count):
        report = MetadataReport.create(
            target=replace(base.target, item=f"item-{index}"),
            file=base.file,
            local_claims=base.local_claims,
            local_reasons=base.local_reasons,
            providers=base.providers,
            cover_sources=base.cover_sources,
        )
        repository.publish(report, lambda: True)
        proposal_set = (
            evaluate_report(report, derived_epoch=repository.derived_epoch())
            if propose is None
            else propose(report)
        )
        repository.publish_proposal(proposal_set)
        case_id = json.loads(repository.admit_review_case(proposal_set))[
            "review_case_id"
        ]
        case = ReviewCase.create_from_data(
            json.loads(repository.get_review_case(case_id))["case"]
        )
        proposal = next(row for row in case.proposals if row["destination"] == "cover")
        consideration = service.ensure(case_id, report.to_json(), proposal)
        chosen = next(
            candidate
            for candidate in consideration["candidates"]
            if not candidate["incumbent"] and candidate["selectable"]
        )
        decided_at = 200 + index
        if before_decision is not None:
            before_decision(case_id)
        RecordHumanDecision(repository, lambda: decided_at).run(  # noqa: B023 - run now
            case_id,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination="cover",
            actor="owner",
            outcome="keep_current" if keep else "accept",
            selected_value=None
            if keep
            else {"kind": "cover", "value": chosen["artifact_id"]},
            idempotency_key=f"synthetic-taste-owner-{index:04d}",
            consideration_id=str(consideration["consideration_id"]),
            cover_confirmation={
                "expected_selection_id": None,
                "confirm_unverified_match": not keep,
            },
        )


def judge_profile() -> TasteProfile:
    """A three-rule profile, as a stored version's rules read back."""
    return TasteProfile.from_rules(
        [
            {
                "number": number,
                "provenance": "model",
                "section": section,
                "text": text,
            }
            for number, section, text in (
                (1, "drawn_to", "Calm colour."),
                (2, "avoid", "Busy layouts."),
                (3, "keep_or_switch", "Keep a readable title."),
            )
        ]
    )


def judge_images(
    alternatives: int = 2, *, current: bool = True
) -> tuple[TasteJudgeImage, ...]:
    """Sealed canonical previews: the current cover first when `current`."""
    images = []
    for index in range(alternatives + int(current)):
        preview = canonical(stored_preview(index + 1))
        images.append(
            TasteJudgeImage(
                f"cover_candidate_{index:02d}",
                current and index == 0,
                preview.width,
                preview.height,
                hashlib.sha256(preview.payload).hexdigest(),
                preview.payload,
            )
        )
    return tuple(images)


def judge_request(
    alternatives: int = 2, *, current: bool = True, nonce: bytes = b"n" * 32
) -> AdmittedTasteJudgeRequest:
    """One admitted judgement over synthetic previews (#1372 PR 4)."""
    return admit_taste_judge_request(
        "ebook",
        1,
        judge_profile(),
        judge_images(alternatives, current=current),
        nonce=nonce,
    )


@dataclass
class _Library:
    repository: SQLiteMetadataReportRepository
    artifacts: CoverArtifactStore
    service: CoverConsiderationService
    cases: dict[str, str]
    considerations: dict[str, dict[str, Any]] = field(default_factory=dict)

    def item(self, consideration_id: str) -> str:
        row = self.repository._connection.execute(
            "SELECT json_extract(currentness_document,'$.item') "
            "FROM cover_considerations WHERE consideration_id=?",
            (consideration_id,),
        ).fetchone()
        return cast(str, row[0])


def _version(repository: SQLiteMetadataReportRepository, created_at: int = 0) -> int:
    """Append one owner-edited profile version holding `judge_profile`'s rules."""
    connection = repository._connection
    version = connection.execute(
        "SELECT coalesce(max(version),0)+1 FROM cover_taste_profile_versions"
    ).fetchone()[0]
    connection.execute(
        "INSERT INTO cover_taste_profile_versions VALUES(?,NULL,?,?)",
        (
            version,
            created_at,
            canonical_json(
                {
                    "removed": [],
                    "rules": [rule.to_data() for rule in judge_profile().rules],
                    "schema_version": COVER_TASTE_PROFILE_SCHEMA,
                    "source": "edit",
                    "version": version,
                }
            ),
        ),
    )
    return cast(int, version)


NOW = 1_000_000


def _stored_choose(library: _Library, item: str, now: int = NOW + 5) -> str:
    """A `choose` verdict stored through the judge repository's real
    `succeed`, bypassing J1 (which never judges an owner-answered field)."""
    store = library.repository.cover_taste_judge_store()
    consideration = library.considerations[item]
    version = library.repository._connection.execute(
        "SELECT max(version) FROM cover_taste_profile_versions"
    ).fetchone()[0]
    claimed = store.claim(
        consideration["consideration_id"], version, now, "example/vision", 50
    )
    if claimed is not None:
        judgement = claimed[0]
    else:
        # Already judged under this version: a retry attempt, running.
        judgement = "taste_judgement_" + uuid.uuid4().hex
        library.repository._connection.execute(
            "INSERT INTO cover_taste_judgements SELECT ?,consideration_id,version,"
            "'retry',judgement_id,'running',NULL,'example/vision',0,?,? "
            "FROM cover_taste_judgements WHERE consideration_id=? AND version=? "
            "ORDER BY rowid DESC LIMIT 1",
            (judgement, now, now, consideration["consideration_id"], version),
        )
        library.repository._connection.commit()
    chosen = [
        candidate["reference"]
        for candidate in consideration["candidates"]
        if not candidate["incumbent"] and candidate["selectable"]
    ][-1]
    assert store.succeed(
        judgement,
        now,
        canonical_json(
            {
                "candidate_reference": chosen,
                "candidate_set_sha256": "1" * 64,
                "confidence": 90,
                "consideration_id": consideration["consideration_id"],
                "current_marker": True,
                "decision": "choose",
                "engine": "openrouter",
                "instruction_sha256": "2" * 64,
                "model": "example/vision",
                "packet_sha256": "3" * 64,
                "profile_digest": "4" * 64,
                "rules": [1],
                "schema_sha256": "5" * 64,
                "schema_version": COVER_TASTE_VERDICT_SCHEMA,
                "version": version,
            }
        ),
    )
    return chosen


# The taste judge model the judge tests configure.
JUDGE_MODEL = "example/vision"


def _answer(request: AdmittedTasteJudgeRequest) -> str:
    """keep_current when a current cover was sent, else choose the first."""
    if request.current is not None:
        return canonical_json(
            {
                "candidate": None,
                "confidence": 92,
                "decision": "keep_current",
                "rules": [1],
            }
        )
    return canonical_json(
        {
            "candidate": request.images[0][0],
            "confidence": 64,
            "decision": "choose",
            "rules": [1],
        }
    )


def _first_version(library: _Library, rule: str) -> None:
    """A profile version as an owner edit keeps a build's facts (#1372 PR 2)."""
    library.repository._connection.execute(
        "INSERT INTO cover_taste_profile_versions VALUES(1,NULL,0,?)",
        (
            canonical_json(
                {
                    "build_id": None,
                    "built_at": 0,
                    "input": {
                        "corrections": 0,
                        "dropped": 0,
                        "eligible": 25,
                        "images": 50,
                        "included": 25,
                        "input_sha256": "0" * 64,
                        "truncated": False,
                    },
                    "left_out": 0,
                    "model": JUDGE_MODEL,
                    "removed": [],
                    "rules": [
                        {
                            "number": 1,
                            "provenance": "owner",
                            "section": "drawn_to",
                            "text": rule,
                        }
                    ],
                    "schema_version": COVER_TASTE_PROFILE_SCHEMA,
                    "source": "edit",
                    "version": 1,
                }
            ),
        ),
    )
