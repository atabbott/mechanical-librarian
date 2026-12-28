"""Judge a taste library with a fake engine, and read what it suggests."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from mechanical_librarian.application.contained_reviewer_contract import canonical_json
from mechanical_librarian.application.cover_taste_build import CoverTasteBuildService
from mechanical_librarian.application.cover_taste_judge import CoverTasteJudgeService
from mechanical_librarian.application.cover_taste_judge_contract import (
    AdmittedTasteJudgeRequest,
    TasteJudgeReply,
)
from mechanical_librarian.application.review_web import (
    InspectCurrentReviewCase,
    RecordHumanDecision,
)
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.cover_taste import _Library, _version
from tests.support.cover_taste_library import WORKS, _library
from tests.support.question_charges import LedgerCharge, charged

NOW = 1_000_000


# item -> (decision, confidence, rules); a missing item's check fails.
Plan = dict[str, tuple[str, int, list[int]]]


class _Client:
    """Answers by `plan`; each question is charged in the library's own
    ledger as it is sent, at `now` (ADR-0120)."""

    def __init__(self, library: _Library, plan: Plan, now: int = NOW) -> None:
        self.library = library
        self.plan = plan
        self.now = now

    def run_taste_judge(
        self,
        profile: bytes,
        request: AdmittedTasteJudgeRequest,
        *,
        sent: Callable[[], object] | None = None,
        owner: bool = False,
    ) -> TasteJudgeReply:
        charge = LedgerCharge(
            self.library.repository.reviewer_access_store(),
            "cover_taste_judge",
            lambda: self.now,
            50,
        )
        return charged(charge, lambda: self._answer(profile, request, sent=sent))

    def _answer(
        self,
        _profile: bytes,
        request: AdmittedTasteJudgeRequest,
        *,
        sent: Callable[[], object] | None = None,
    ) -> TasteJudgeReply:
        if sent is not None:
            sent()
        real = {reference for _opaque, reference in request.references}
        item = next(
            item
            for item, consideration in self.library.considerations.items()
            if real
            <= {candidate["reference"] for candidate in consideration["candidates"]}
        )
        if item not in self.plan:
            # An unusable reply fails the check without pausing the pass.
            return TasteJudgeReply("not a verdict", True)
        decision, confidence, rules = self.plan[item]
        chosen = next(
            opaque for opaque, _real in request.references if opaque != request.current
        )
        return TasteJudgeReply(
            canonical_json(
                {
                    "candidate": chosen if decision == "choose" else None,
                    "confidence": confidence,
                    "decision": decision,
                    "rules": rules,
                }
            ),
            True,
        )

    def close(self) -> None:
        pass


class _Access:
    def __init__(self, client: _Client) -> None:
        self.client = client

    def current_taste_judge_model(self) -> str | None:
        return "example/vision"

    def current_taste_build_model(self) -> str | None:
        return None

    def suggestions_cleared(self, due: int) -> bool:
        return True

    def no_suggestions_due(self) -> None:
        return None

    def open_taste_judge(self, *, cleared: bool = False):
        return "openrouter", "example/vision", b"profile", self.client

    def counting(self, _task: str) -> Callable[[], None]:
        return lambda: None


def _judge(library: _Library, plan: Plan, now: int = NOW) -> None:
    """Judge every due field once at `now`."""
    store = library.repository.cover_taste_judge_store()
    service = CoverTasteJudgeService(
        lambda: store,
        _Access(_Client(library, plan, now)),  # type: ignore[arg-type]  # reason: the methods the service reads
        library.artifacts.read_preview_digest,
        daily_limit=50,
        clock=lambda: now,
    )
    for _ in range(len(WORKS) + 1):
        if not service.wake(now):
            return
    raise AssertionError("the pass did not end")


def _taste(library: _Library, now: int = NOW) -> CoverTasteBuildService:
    store = library.repository.cover_taste_store()
    return CoverTasteBuildService(
        lambda: store,
        _Access(_Client(library, {})),  # type: ignore[arg-type]  # reason: the methods the service reads
        library.artifacts.read_preview_digest,
        daily_limit=8,
        judge_daily_limit=50,
        clock=lambda: now,
    )


def _choose(library: _Library, item: str, reference: str | None, at: int) -> None:
    """The owner keeps the current cover (None) or chooses `reference`."""
    repository = library.repository
    case_id = library.cases[item]
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )
    proposal = next(row for row in case.proposals if row["destination"] == "cover")
    consideration = library.considerations[item]
    chosen = next(
        (
            candidate
            for candidate in consideration["candidates"]
            if candidate["reference"] == reference
        ),
        None,
    )
    RecordHumanDecision(repository, lambda: at).run(
        case_id,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination="cover",
        actor="owner",
        outcome="keep_current" if chosen is None else "accept",
        selected_value=None
        if chosen is None
        else {"kind": "cover", "value": chosen["artifact_id"]},
        idempotency_key=f"suggestion-answer-{item}-0001",
        consideration_id=str(consideration["consideration_id"]),
        cover_confirmation={
            "expected_selection_id": None,
            "confirm_unverified_match": chosen is not None,
        },
    )


def _suggested(library: _Library, item: str) -> str:
    """The real reference the newest verdict on the item's comparison chose."""
    row = library.repository._connection.execute(
        "SELECT json_extract(document,'$.candidate_reference') FROM cover_taste_verdicts "
        "WHERE consideration_id=? ORDER BY rowid DESC LIMIT 1",
        (library.considerations[item]["consideration_id"],),
    ).fetchone()
    return cast(str, row[0])


def _other(library: _Library, item: str, *not_these: str) -> str:
    return next(
        candidate["reference"]
        for candidate in library.considerations[item]["candidates"]
        if not candidate["incumbent"]
        and candidate["selectable"]
        and candidate["reference"] not in not_these
    )


def _detail_suggestion(library: _Library, item: str) -> object:
    detail = InspectCurrentReviewCase(library.repository, library.service).run(
        library.cases[item]
    )
    return next(
        row
        for row in cast("list[dict[str, object]]", detail["fields"])
        if row["destination"] == "cover"
    )["cover_taste_suggestion"]


@pytest.fixture
def library(tmp_path: Path):
    value = _library(
        tmp_path,
        {
            name: WORKS[name]
            for name in ("keep", "keep_many", "wrong_shape", "below_floor")
        },
    )
    _version(value.repository)
    try:
        yield value
    finally:
        value.repository.close()
