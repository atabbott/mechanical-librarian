"""The composed service with cover taste on, over a fake OpenRouter."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.adapters.reviewers.openrouter import OpenRouterAccountStatus
from mechanical_librarian.application.configuration import ReviewWebConfiguration
from mechanical_librarian.application.cover_taste_build import CoverTasteBuildService
from mechanical_librarian.application.cover_taste_contract import (
    AdmittedTasteBuildRequest,
    TasteBuildReply,
)
from mechanical_librarian.application.cover_taste_judge_contract import (
    AdmittedTasteJudgeRequest,
    TasteJudgeReply,
)
from mechanical_librarian.application.reviewer_access import ReviewerAccessOperations
from mechanical_librarian.application.reviewer_contracts import QuestionCharge
from tests.support.question_charges import charged
from tests.unit.review_app_fixture import (
    TEST_REACT_BUILD_IDENTITY,
    create_transport_test_app,
)

ORIGIN = "https://review.test"


NOW = 20 * 86_400 + 600


SENTINEL = "Drawn to SENTINELQUILL illustrated art."


@dataclass
class _TasteOpenRouter:
    """OpenRouter for one model: it records each request and answers a profile."""

    key: str
    model: str
    requests: list[AdmittedTasteBuildRequest] = field(default_factory=list)
    answer: object = None
    # Where a client joins once it writes a profile, so the questions that
    # check a new one on the owner's picks stay out of it.
    opened: list[_TasteOpenRouter] | None = None
    # Which of a pick's two covers each check ends on; abstains by default.
    verdict: Callable[[AdmittedTasteJudgeRequest], TasteJudgeReply] | None = None

    def probe(self) -> OpenRouterAccountStatus:
        return OpenRouterAccountStatus(
            tier="paid",
            model=self.model,
            input_modalities=("text", "image"),
            output_modalities=("text",),
            structured_outputs=True,
            observed_at=1,
            prompt_price="0.000003",
            completion_price="0.000015",
            image_price="0.0048",
        )

    def run_taste_build(
        self,
        _profile: bytes,
        request: AdmittedTasteBuildRequest,
        *,
        charge: QuestionCharge,
    ) -> TasteBuildReply:
        return charged(charge, lambda: self._answer(request))

    def _answer(self, request: AdmittedTasteBuildRequest) -> TasteBuildReply:
        self.requests.append(request)
        if self.opened is not None and not any(one is self for one in self.opened):
            self.opened.append(self)
        if isinstance(self.answer, Exception):
            raise self.answer
        return TasteBuildReply(
            {
                "sections": {
                    "drawn_to": [SENTINEL],
                    "avoid": [],
                    "trade_offs": ["Prefers a sharper copy of the same art."],
                    "keep_or_switch": [],
                }
            },
            True,
        )

    def run_taste_judge(
        self,
        _profile: bytes,
        request: AdmittedTasteJudgeRequest,
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> TasteJudgeReply:
        return charged(charge, lambda: (self.verdict or _abstains)(request))

    def close(self) -> None:
        return None


def _abstains(_request: AdmittedTasteJudgeRequest) -> TasteJudgeReply:
    return TasteJudgeReply(
        '{"decision":"abstain","candidate":null,"confidence":50,"rules":[1]}', True
    )


@dataclass
class _Built:
    root: Path
    repository: SQLiteMetadataReportRepository
    access: ReviewerAccessOperations
    service: CoverTasteBuildService
    openrouter: list[_TasteOpenRouter]


@contextmanager
def _client(built: _Built) -> Iterator[tuple[TestClient, dict[str, str]]]:
    password = built.root / "owner.hash"
    password.write_text(PasswordHasher().hash("correct horse"), encoding="utf-8")
    os.chmod(password, 0o600)
    app = create_transport_test_app(
        built.repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin=ORIGIN,
            owner_password_hash_file=str(password),
            session_lifetime_seconds=600,
        ),
        clock=lambda: NOW,
        reviewer_access=built.access,
        cover_taste=built.service,
    )
    with TestClient(app, base_url=ORIGIN) as client:
        login = client.post(
            "/api/v1/session/login",
            json={"password": "correct horse"},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200, login.text
        yield (
            client,
            {
                "Origin": ORIGIN,
                "X-CSRF-Token": login.json()["csrf_token"],
                "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
            },
        )
