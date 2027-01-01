"""The taste judge end to end, on OpenRouter (#1372 PR 4, A11, A12).

Fields are prepared by the real producers, the engine is selected through
the real reviewer access operations, and the profile's second version is an
owner edit over HTTP. Since PR 4b a `choose` verdict is a suggestion that
To decide lists, and the owner's answer counts toward Confirmed.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.operational_evidence import SupportBundle
from mechanical_librarian.adapters.reviewers.openrouter import OpenRouterAccountStatus
from mechanical_librarian.application.contained_reviewer_contract import (
    canonical_json,
)
from mechanical_librarian.application.cover_taste_build import CoverTasteBuildService
from mechanical_librarian.application.cover_taste_judge import CoverTasteJudgeService
from mechanical_librarian.application.cover_taste_judge_contract import (
    AdmittedTasteJudgeRequest,
    TasteJudgeReply,
)
from mechanical_librarian.application.operations import support_preparation_incidents
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.application.reviewer_access import (
    OpenRouterFactory,
    ReviewerAccessOperations,
)
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterReviewerError,
    QuestionCharge,
)
from mechanical_librarian.domain.cover_taste import (
    TASTE_JUDGE_SETTLE_SECONDS,
)
from tests.support.cover_selections import ALL_COVER_SELECTIONS
from tests.support.cover_taste import JUDGE_MODEL, _answer, _first_version, _Library
from tests.support.cover_taste_builds import _Built, _client
from tests.support.cover_taste_judgements import _choose
from tests.support.cover_taste_library import WORKS, _library
from tests.support.question_charges import charged

MODEL = JUDGE_MODEL
NOW = 30 * 86_400
SENTINEL = "Drawn to JUDGEQUILL painted art."


@dataclass
class _JudgeOpenRouter:
    key: str
    model: str
    requests: list[AdmittedTasteJudgeRequest] = field(default_factory=list)
    answer: Callable[[AdmittedTasteJudgeRequest], object] = _answer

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

    def run_taste_judge(
        self,
        _profile: bytes,
        request: AdmittedTasteJudgeRequest,
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> TasteJudgeReply:
        def ask() -> TasteJudgeReply:
            if sent is not None:
                sent()
            self.requests.append(request)
            answer = self.answer(request)
            if isinstance(answer, BaseException):
                raise answer
            return TasteJudgeReply(cast(str, answer), True)

        return charged(charge, ask)

    def close(self) -> None:
        return None


@dataclass
class _Judged:
    library: _Library
    access: ReviewerAccessOperations
    service: CoverTasteJudgeService
    clients: list[_JudgeOpenRouter]
    clock: list[int]

    def run(self, now: int) -> None:
        self.clock[0] = now
        while self.service.wake(now):
            pass

    def requests(self) -> list[AdmittedTasteJudgeRequest]:
        return [request for client in self.clients for request in client.requests]

    def rows(self, sql: str) -> list[tuple[object, ...]]:
        return self.library.repository._connection.execute(sql).fetchall()


@contextmanager
def _judged(
    root: Path,
    *,
    rule: str = "Calm colour.",
) -> Iterator[_Judged]:
    library = _library(
        root, {name: WORKS[name] for name in ("keep", "wrong_shape", "unreadable")}
    )
    clients: list[_JudgeOpenRouter] = []

    def factory(key: str, model: str) -> _JudgeOpenRouter:
        client = _JudgeOpenRouter(key, model)
        if clients:
            client.answer = clients[0].answer
        clients.append(client)
        return client

    access = ReviewerAccessOperations(
        library.repository.reviewer_access_store(),
        openrouter_factory=cast("OpenRouterFactory", factory),
    )
    try:
        revision = access.read().revision
        access.test_taste_model("synthetic-key", MODEL, "cover_taste_judge")
        access.configure_openrouter(
            expected_revision=revision,
            api_key="synthetic-key",
            model=MODEL,
            task="cover_taste_judge",
        )
        clients.clear()
        _first_version(library, rule)
        clock = [NOW]
        store = library.repository.cover_taste_judge_store()
        service = CoverTasteJudgeService(
            lambda: store,
            access,
            library.artifacts.read_preview_digest,
            daily_limit=50,
            clock=lambda: clock[0],
        )
        yield _Judged(library, access, service, clients, clock)
    finally:
        library.repository.close()


def test_a_judge_out_of_credit_pauses_its_service_until_it_answers(
    tmp_path: Path,
) -> None:
    """On a service only taste uses, one refused judgement stops the rest.
    Its work stays due, however often it is refused, so there is always a
    check to start them again, and no work is lost (#2817)."""
    with _judged(tmp_path) as judged:
        judged.access._clock = lambda: judged.clock[0]
        counted = (
            "SELECT requests,stopped FROM reviewer_task_requests "
            "WHERE task='cover_taste_judge'"
        )
        judged.clients.append(_JudgeOpenRouter("synthetic-key", MODEL))
        judged.clients[0].answer = lambda _request: OpenRouterReviewerError(
            "quota_exhausted"
        )
        judged.run(NOW)
        for waited in (600, 1_800, 3_599):
            judged.run(NOW + waited)
        assert len(judged.requests()) == 1
        assert judged.rows(counted) == [(1, None)]
        [pause] = judged.access.paused_services()
        assert pause == {
            "service": "openrouter",
            "reason": "quota_exhausted",
            "next_check_at": None,
        }
        # More refusals than there are works.
        for refusals, waited in enumerate((3_600, 10_800, 25_200, 54_000), 2):
            judged.run(NOW + waited - 1)
            assert len(judged.requests()) == refusals - 1
            judged.run(NOW + waited + 600)
            assert len(judged.requests()) == refusals
        assert set(judged.rows("SELECT state,failure FROM cover_taste_judgements")) == {
            ("requested", None)
        }
        judged.clients[0].answer = _answer
        judged.run(NOW + 86_400 * 2)
        assert len(judged.requests()) == 5 + 3
        assert len(_verdicts(judged)) == 3
        assert judged.access.paused_services() == ()
        # Each judgement counts once for the upgrade notice.
        assert judged.rows(
            "SELECT requests FROM reviewer_requests WHERE task='cover_taste_judge'"
        ) == [(3,)]


def _verdicts(judged: _Judged) -> list[dict[str, object]]:
    return [
        json.loads(cast(str, document))
        for (document,) in judged.rows(
            "SELECT document FROM cover_taste_verdicts ORDER BY rowid"
        )
    ]


def test_fields_are_judged_once_and_a_new_version_rejudges_only_suggestions(
    tmp_path: Path,
) -> None:
    with _judged(tmp_path) as judged:
        unchanged = (
            "SELECT (SELECT count(*) FROM " + ALL_COVER_SELECTIONS + "),"
            "(SELECT count(*) FROM human_decisions),"
            "(SELECT group_concat(currentness_document) FROM cover_considerations)"
        )
        before = judged.rows(unchanged)
        judged.run(NOW)
        assert len(judged.requests()) == 3
        verdicts = _verdicts(judged)
        assert sorted(str(verdict["decision"]) for verdict in verdicts) == [
            "choose",
            "keep_current",
            "keep_current",
        ]
        for verdict in verdicts:
            assert (verdict["engine"], verdict["model"], verdict["version"]) == (
                "openrouter",
                MODEL,
                1,
            )
            assert verdict["current_marker"] is True
            assert not str(verdict["candidate_reference"] or "").startswith(
                "taste_choice_"
            )
        assert judged.rows(
            "SELECT requests,stopped FROM reviewer_task_requests "
            "WHERE task='cover_taste_judge'"
        ) == [(3, None)]
        # It influences nothing yet.
        assert judged.rows(unchanged) == before

        # The owner edits the profile: version 2 settles, then only the
        # field whose verdict chose another cover is judged again.
        store = judged.library.repository.cover_taste_store()
        built = CoverTasteBuildService(
            lambda: store,
            judged.access,
            judged.library.artifacts.read_preview_digest,
            daily_limit=1,
            clock=lambda: NOW + 300,
        )
        with _client(
            _Built(tmp_path, judged.library.repository, judged.access, built, [])
        ) as (http, headers):
            response = http.post(
                "/api/v1/covers/taste/rules",
                json={"version": 1, "action": "edit", "number": 1, "text": "Bold art."},
                headers=headers,
            )
            assert response.status_code == 200, response.text
        edited_at = judged.rows(
            "SELECT created_at FROM cover_taste_profile_versions WHERE version=2"
        )[0][0]
        judged.clients.clear()
        judged.run(cast(int, edited_at) + TASTE_JUDGE_SETTLE_SECONDS - 1)
        assert judged.requests() == []
        judged.run(cast(int, edited_at) + TASTE_JUDGE_SETTLE_SECONDS)
        [request] = judged.requests()
        assert request.current is None and request.version == 2
        [*_, latest] = _verdicts(judged)
        assert (latest["version"], latest["decision"]) == (2, "choose")


def test_a_suggestion_is_listed_shown_confirmed_and_learned_from(
    tmp_path: Path,
) -> None:
    """#1372 PR 4b end to end: a `choose` verdict is listed under To decide
    and shown on its work; the owner's pick of that card is the ordinary
    accept, counts as confirmed, and the next build reads it as chosen."""
    with _judged(tmp_path) as judged:
        judged.run(NOW)
        [(item, reference)] = [
            (
                next(
                    name
                    for name, consideration in judged.library.considerations.items()
                    if consideration["consideration_id"] == verdict["consideration_id"]
                ),
                cast(str, verdict["candidate_reference"]),
            )
            for verdict in _verdicts(judged)
            if verdict["decision"] == "choose"
        ]
        case_id = judged.library.cases[item]
        store = judged.library.repository.cover_taste_store()
        built = CoverTasteBuildService(
            lambda: store,
            judged.access,
            judged.library.artifacts.read_preview_digest,
            daily_limit=1,
            clock=lambda: NOW + 60,
        )
        with _client(
            _Built(tmp_path, judged.library.repository, judged.access, built, [])
        ) as (http, _headers):
            decide = http.get("/api/v1/covers", params={"view": "decide"}).json()
            [row] = [row for row in decide["items"] if row["review_case_id"] == case_id]
            assert row["group"] == "proposal"
            # Confidence 64 is below the Strong threshold of 90.
            assert row["suggestion"]["taste"] == {"strength": "likely"}
            # The work's detail, as the composed application reads it: the
            # transport test app has no cover comparison reader.
            detail = InspectCurrentReviewCase(
                judged.library.repository, judged.library.service
            ).run(case_id)
            [cover] = [
                field
                for field in cast("list[dict[str, object]]", detail["fields"])
                if field["destination"] == "cover"
            ]
            suggestion = cast("dict[str, object]", cover["cover_taste_suggestion"])
            assert suggestion["candidate_reference"] == reference
            assert (suggestion["version"], suggestion["strength"]) == (1, "likely")
            assert suggestion["rules"] == [
                {"number": 1, "section": "drawn_to", "text": "Calm colour."}
            ]
            assert suggestion["version_in_use"] == 1
            taste = http.get("/api/v1/covers/taste").json()
            assert taste["judge"]["configured"] is True
            assert taste["judge"]["failed"] == 0
            assert taste["confirmed"] == {"confirmed": 0, "suggested": 0}

            _choose(judged.library, item, reference, NOW + 30)

            decide = http.get("/api/v1/covers", params={"view": "decide"}).json()
            assert case_id not in {row["review_case_id"] for row in decide["items"]}
            taste = http.get("/api/v1/covers/taste").json()
            assert taste["confirmed"] == {"confirmed": 1, "suggested": 1}
        decisions = store.decisions()
        assert [
            (decision.chosen_reference, decision.correction)
            for decision in decisions
            if decision.chosen_reference == reference
        ] == [(reference, False)]


def test_a_refused_verdict_stores_nothing(tmp_path: Path) -> None:
    with _judged(tmp_path) as judged:
        # Never one of the references sent: refused, never repaired.
        judged.clients.append(_JudgeOpenRouter("k", MODEL))
        judged.clients[0].answer = lambda _request: canonical_json(
            {
                "candidate": "taste_choice_" + "0" * 64,
                "confidence": 99,
                "decision": "choose",
                "rules": [1],
            }
        )
        judged.run(NOW)
        assert _verdicts(judged) == []
        assert {
            row
            for row in judged.rows("SELECT state,failure FROM cover_taste_judgements")
        } == {("failed", "invalid_output")}


def test_judge_content_never_reaches_operational_output(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    with _judged(tmp_path, rule=SENTINEL) as judged:
        answers = iter(
            (
                RuntimeError(f"echo {SENTINEL}"),
                "not json " + SENTINEL,
            )
        )
        judged.clients.append(_JudgeOpenRouter("k", MODEL))
        judged.clients[0].answer = lambda request: (
            next(answers, None) or _answer(request)
        )
        judged.run(NOW)
        judged.run(NOW + 600)
        requests = judged.requests()
        assert len(requests) == 3
        references = {
            reference
            for request in requests
            for pair in request.references
            for reference in pair
        }
        verdicts = [
            cast(str, document)
            for (document,) in judged.rows("SELECT document FROM cover_taste_verdicts")
        ]
        assert verdicts
        bundle = (
            SupportBundle(
                (
                    (
                        "operational_incidents",
                        lambda: support_preparation_incidents(
                            judged.library.repository.operational_snapshot()
                        ),
                    ),
                )
            )
            .export()
            .decode()
        )
        failures = json.dumps(judged.rows("SELECT * FROM cover_taste_judgements"))
        status = json.dumps(
            judged.library.repository.operational_snapshot(), default=str
        )
    captured = capsys.readouterr()
    for name, text in {
        "stdout": captured.out,
        "stderr": captured.err,
        "log": caplog.text,
        "support bundle": bundle,
        "failure history": failures,
        "status": status,
    }.items():
        assert "JUDGEQUILL" not in text, name
        assert "taste_choice_" not in text, name
        assert "data:image" not in text, name
        for reference in references:
            assert reference not in text, name
        for verdict in verdicts:
            assert verdict not in text, name
    assert '"unavailable"' in failures and '"invalid_output"' in failures


@dataclass
class _JudgeLab(_JudgeOpenRouter):
    """A lab adapter for one pinned model; it records each profile sent."""

    engine: str = ""
    profiles: list[bytes] = field(default_factory=list)

    def check(self) -> None:
        return None

    def run_taste_judge(
        self,
        profile: bytes,
        request: AdmittedTasteJudgeRequest,
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> TasteJudgeReply:
        self.profiles.append(profile)
        return super().run_taste_judge(profile, request, charge=charge, sent=sent)


def test_a_lab_judge_records_its_engine_and_pinned_model(tmp_path: Path) -> None:
    """Each verdict names the lab and the family's exact model, and every
    request carries the lab profile (ADR-0109 s2, s4)."""
    from mechanical_librarian.application.reviewer_contracts import lab_profile

    library = _library(
        tmp_path, {name: WORKS[name] for name in ("keep", "wrong_shape", "unreadable")}
    )
    labs: list[_JudgeLab] = []

    def lab_factory(engine: str, key: str, model: str) -> _JudgeLab:
        labs.append(_JudgeLab(key, model, engine=engine))
        return labs[-1]

    def no_openrouter(*_args: object) -> object:
        raise AssertionError("a lab judgement opens no OpenRouter client")

    access = ReviewerAccessOperations(
        library.repository.reviewer_access_store(),
        openrouter_factory=cast("OpenRouterFactory", no_openrouter),
        lab_factory=cast("Any", lab_factory),
    )
    try:
        access.configure_lab(
            "openai",
            access.read().revision,
            "synthetic-lab-key",
            "gpt_luna",
            "cover_taste_judge",
        )
        labs.clear()
        _first_version(library, "Calm colour.")
        store = library.repository.cover_taste_judge_store()
        service = CoverTasteJudgeService(
            lambda: store,
            access,
            library.artifacts.read_preview_digest,
            daily_limit=50,
            clock=lambda: NOW,
        )
        while service.wake(NOW):
            pass
        assert len(labs) == 3
        assert {(lab.engine, lab.key, lab.model) for lab in labs} == {
            ("openai", "synthetic-lab-key", "gpt-6-luna")
        }
        assert {profile for lab in labs for profile in lab.profiles} == {
            lab_profile("openai", "gpt-6-luna", "cover_taste_judge")
        }
        verdicts = [
            json.loads(cast(str, document))
            for (document,) in library.repository._connection.execute(
                "SELECT document FROM cover_taste_verdicts ORDER BY rowid"
            )
        ]
        assert len(verdicts) == 3
        assert {(verdict["engine"], verdict["model"]) for verdict in verdicts} == {
            ("openai", "gpt-6-luna")
        }
    finally:
        library.repository.close()


@dataclass
class _PricedJudgeLab(_JudgeLab):
    """A lab whose question has a known worst case and cost, so a monthly
    limit weighs it rather than refusing it unpriced."""

    def run_taste_judge(
        self,
        profile: bytes,
        request: AdmittedTasteJudgeRequest,
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> TasteJudgeReply:
        def ask() -> TasteJudgeReply:
            self.requests.append(request)
            return TasteJudgeReply(_answer(request), True)

        return charged(charge, ask, worst_case=1_000_000, cost=500_000)


def test_a_suggestion_held_by_the_monthly_limit_stays_held_when_claimed_again(
    tmp_path: Path,
) -> None:
    """A cadence judgement the monthly limit held is deferred, and its next
    claim is no Try again: it is held again, never sent exempt (ADR-0120
    S11). Only the owner's Try again goes out past the hold."""
    library = _library(
        tmp_path, {name: WORKS[name] for name in ("keep", "wrong_shape", "unreadable")}
    )
    labs: list[_PricedJudgeLab] = []

    def lab_factory(engine: str, key: str, model: str) -> _PricedJudgeLab:
        labs.append(_PricedJudgeLab(key, model, engine=engine))
        return labs[-1]

    clock = [NOW]
    access = ReviewerAccessOperations(
        library.repository.reviewer_access_store(),
        openrouter_factory=cast("OpenRouterFactory", lambda *_args: None),
        lab_factory=cast("Any", lab_factory),
        clock=lambda: clock[0],
    )
    try:
        access.configure_lab(
            "openai",
            access.read().revision,
            "synthetic-lab-key",
            "gpt_luna",
            "cover_taste_judge",
        )
        _first_version(library, "Calm colour.")
        store = library.repository.cover_taste_judge_store()
        service = CoverTasteJudgeService(
            lambda: store,
            access,
            library.artifacts.read_preview_digest,
            daily_limit=50,
            clock=lambda: clock[0],
        )
        access.set_monthly_limit(1000, 0)
        access.answer_spending("without")
        # Past each outage pause, so every held judgement is claimed again.
        for step in range(6):
            clock[0] = NOW + step * 20_000
            while service.wake(clock[0]):
                pass
        assert sum(len(lab.requests) for lab in labs) == 0
        assert library.repository._connection.execute(
            "SELECT DISTINCT state,trigger FROM cover_taste_judgements"
        ).fetchall() == [("requested", "cadence")]
    finally:
        library.repository.close()


def test_the_press_sends_held_suggestions_at_the_next_wake_when_nothing_else_waits(
    tmp_path: Path,
) -> None:
    """S-only: with only cover suggestions waiting, the owner's press sends
    them, up to the limit, at the next wake rather than after the hold's
    pause; without the press they stay held."""
    library = _library(
        tmp_path, {name: WORKS[name] for name in ("keep", "wrong_shape", "unreadable")}
    )
    labs: list[_PricedJudgeLab] = []

    def lab_factory(engine: str, key: str, model: str) -> _PricedJudgeLab:
        labs.append(_PricedJudgeLab(key, model, engine=engine))
        return labs[-1]

    clock = [NOW]
    access = ReviewerAccessOperations(
        library.repository.reviewer_access_store(),
        openrouter_factory=cast("OpenRouterFactory", lambda *_args: None),
        lab_factory=cast("Any", lab_factory),
        clock=lambda: clock[0],
    )
    try:
        access.configure_lab(
            "openai",
            access.read().revision,
            "synthetic-lab-key",
            "gpt_luna",
            "cover_taste_judge",
        )
        _first_version(library, "Calm colour.")
        store = library.repository.cover_taste_judge_store()
        service = CoverTasteJudgeService(
            lambda: store,
            access,
            library.artifacts.read_preview_digest,
            daily_limit=50,
            clock=lambda: clock[0],
        )
        view = access.set_monthly_limit(1000, 0)
        access.answer_spending("without")
        while service.wake(clock[0]):
            pass
        clock[0] += 1
        assert not service.wake(clock[0])
        assert sum(len(lab.requests) for lab in labs) == 0
        assert access.spending().taste.suggestions_held
        pressed = access.ask_until_the_limit(view.revision)
        assert pressed.waiting is None
        clock[0] += 1
        while service.wake(clock[0]):
            pass
        assert sum(len(lab.requests) for lab in labs) == 3
        assert not access.spending().taste.suggestions_held
    finally:
        library.repository.close()


def _held_suggestions(tmp_path: Path) -> tuple[Any, list[int], Any, Any, Any]:
    """Three suggestions held by the owner's 'without', with a $1,000 limit:
    the library, the clock, the access, the judge and its store."""
    library = _library(
        tmp_path, {name: WORKS[name] for name in ("keep", "wrong_shape", "unreadable")}
    )
    clock = [NOW]
    access = ReviewerAccessOperations(
        library.repository.reviewer_access_store(),
        openrouter_factory=cast("OpenRouterFactory", lambda *_args: None),
        lab_factory=cast(
            "Any",
            lambda engine, key, model: _PricedJudgeLab(key, model, engine=engine),
        ),
        clock=lambda: clock[0],
    )
    access.configure_lab(
        "openai",
        access.read().revision,
        "synthetic-lab-key",
        "gpt_luna",
        "cover_taste_judge",
    )
    _first_version(library, "Calm colour.")
    store = library.repository.cover_taste_judge_store()
    service = CoverTasteJudgeService(
        lambda: store,
        access,
        library.artifacts.read_preview_digest,
        daily_limit=50,
        clock=lambda: clock[0],
    )
    access.set_monthly_limit(1000, 0)
    access.answer_spending("without")
    while service.wake(clock[0]):
        pass
    assert access.spending().taste.suggestions_held
    return library, clock, access, service, store


def test_the_press_says_at_once_that_suggestions_no_longer_wait(tmp_path: Path) -> None:
    """S-only: the press's own answer, and every read after it, no longer say
    cover suggestions wait, before the judge's next wake."""
    library, _clock, access, _service, _store = _held_suggestions(tmp_path)
    try:
        pressed = access.ask_until_the_limit(access.spending().revision)
        assert not pressed.taste.suggestions_held
        assert not access.spending().taste.suggestions_held
    finally:
        library.repository.close()


def test_suggestions_are_not_said_to_wait_once_their_model_is_off(
    tmp_path: Path,
) -> None:
    """With no suggestions model nothing can wait for the limit: the view
    says none wait at once."""
    library, _clock, access, _service, _store = _held_suggestions(tmp_path)
    try:
        access.select_none(
            expected_revision=access.read().revision, task="cover_taste_judge"
        )
        assert not access.spending().taste.suggestions_held
    finally:
        library.repository.close()


def test_the_judge_clears_held_suggestions_when_nothing_is_due(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the owner decided every held field, the judge finds nothing due
    and the view no longer says suggestions wait."""
    library, clock, access, service, store = _held_suggestions(tmp_path)
    try:
        monkeypatch.setattr(store, "due", lambda *_args: ())
        monkeypatch.setattr(store, "due_one", lambda *_args: None)
        clock[0] += 1_000
        assert not service.wake(clock[0])
        assert not access.spending().taste.suggestions_held
    finally:
        library.repository.close()
