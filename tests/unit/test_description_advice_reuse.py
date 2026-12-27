"""A description rewrite the reviewer already answered is not asked again.

Each case reads the same synthetic report in a fresh database, as a
regeneration or clean rebuild leaves it, beside one kept-answer store
(#2150, ADR-0112).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.reviewer_answers import (
    SQLiteReviewerAnswerStore,
)
from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewRequest,
    canonical_json,
)
from mechanical_librarian.application.description_advice import (
    DescriptionAdviceService,
)
from mechanical_librarian.application.reviewer_contracts import openrouter_profile
from mechanical_librarian.domain.description_advice import (
    DescriptionAdviceBinding,
    DescriptionAdviceCandidate,
    DescriptionAdviceSettings,
    description_digest,
)
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.description_advice import (
    DESCRIPTION_MODEL,
    _current_case,
    select_openrouter_description,
)


class _Reviewer:
    """Answers each description request with `text`, counting requests;
    `during` runs while it is asked, after the question was sent."""

    def __init__(self, text: str = "A rewritten synthetic description.") -> None:
        self.text = text
        self.requests: list[ContainedReviewRequest] = []
        self.during: Callable[[], object] = lambda: None

    def __call__(self, profile, instruction, inputs, schema, images) -> str:
        request = ContainedReviewRequest(
            instruction.decode(), inputs.decode(), schema.decode()
        )
        self.requests.append(request)
        self.during()
        return canonical_json(
            {
                "request_sha256": request.digest,
                "result": {"description": self.text, "disposition": "ready"},
            }
        )


def _prepare(
    root: Path,
    answers: SQLiteReviewerAnswerStore,
    reviewer: _Reviewer,
    *,
    retry: bool = False,
    reuse_only: bool = False,
    counted: list[int] | None = None,
    while_asked: Callable[[Any], object] | None = None,
    current: Callable[[], bool] = lambda: True,
) -> DescriptionAdviceCandidate | None:
    """Prepare one description in a new store; `counted` receives the
    store's count of live reviewer requests, as the upgrade notice reads it
    (#2155). `while_asked` runs on the advice store while the reviewer is
    asked, and the case is current while `current` says so."""
    root.mkdir(mode=0o700)
    repository = open_repository(root / "reports.sqlite")
    report, category, option, _ = _automatic_no_change_inputs("description_preserved")
    existing = _automatic_decisions(
        SimpleNamespace(repository=repository), report, category, option, qualified=True
    )
    deterministic = next(
        (decision for decision in existing if decision.destination == "description"),
        None,
    ) or _current_case(repository)
    access = select_openrouter_description(repository, reviewer)
    settings = DescriptionAdviceSettings(automatic_application=True)
    store = repository.description_advice_store()
    if while_asked is not None:
        reviewer.during = lambda: while_asked(store)
    store.bind_settings(settings)
    store.bind_identity(
        lambda engine, _model: (
            (
                DESCRIPTION_MODEL,
                hashlib.sha256(openrouter_profile(DESCRIPTION_MODEL)).hexdigest(),
            )
            if engine == "openrouter"
            else None
        )
    )
    identity = access.current_description_rewrite_identity()
    assert identity is not None
    binding = DescriptionAdviceBinding(
        review_case_id=deterministic.review_case_id,
        report_id=report.report_id,
        proposal_set_id=deterministic.proposal_set_id,
        target_fingerprint=report.target.fingerprint,
        policy_generation=repository._connection.execute(
            "SELECT generation FROM metadata_policy_state"
        ).fetchone()[0],
        access_revision=identity[0],
        preferences_digest=description_digest(settings.model_dump()),
    )
    try:
        return DescriptionAdviceService(
            store, access, store.current_settings, lambda: 10, answers=answers
        ).prepare(
            report,
            binding,
            lambda: current() and store.binding_is_current(binding),
            retry=retry,
            reuse_only=reuse_only,
        )
    finally:
        if counted is not None:
            counted.extend(
                requests
                for (requests,) in repository._connection.execute(
                    "SELECT COALESCE(SUM(requests),0) FROM reviewer_requests "
                    "WHERE task='description_rewrite'"
                )
            )
        repository.close()


def _kept(answers: SQLiteReviewerAnswerStore) -> list[tuple[str, str, str]]:
    return [
        (task, key, answers.get(task, key) or "")
        for task, key in answers._connection.execute(
            "SELECT task,key FROM reviewer_answers ORDER BY task,key"
        )
    ]


def _events(captured: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in captured.splitlines() if line]


@pytest.fixture
def answers(tmp_path: Path):
    store = SQLiteReviewerAnswerStore.open(tmp_path / "reviewer-answers.sqlite")
    try:
        yield store
    finally:
        store.close()


def _same_answer(
    left: DescriptionAdviceCandidate, right: DescriptionAdviceCandidate
) -> None:
    for name in (
        "request_digest",
        "instruction_digest",
        "schema_digest",
        "preferences_digest",
        "profile_digest",
        "engine",
        "model",
        "output",
    ):
        assert getattr(left, name) == getattr(right, name), name


def test_a_kept_answer_is_used_without_a_request(
    tmp_path: Path, answers: SQLiteReviewerAnswerStore
) -> None:
    asked = _Reviewer()
    counted: list[int] = []
    live = _prepare(tmp_path / "first", answers, asked, counted=counted)
    assert live is not None and len(asked.requests) == 1
    kept = _kept(answers)
    assert [task for task, _key, _text in kept] == ["description_rewrite"]

    silent = _Reviewer()
    reused = _prepare(tmp_path / "again", answers, silent, counted=counted)
    assert reused is not None and silent.requests == []
    # The upgrade notice counts the live request, never the kept answer.
    assert counted == [1, 0]
    _same_answer(reused, live)
    assert reused.attempt_id != live.attempt_id
    assert _kept(answers) == kept


def test_a_kept_answer_that_fails_admission_is_deleted_and_asked_again(
    tmp_path: Path,
    answers: SQLiteReviewerAnswerStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _prepare(tmp_path / "first", answers, _Reviewer()) is not None
    ((task, key, _text),) = _kept(answers)
    planted = canonical_json(
        {"request_sha256": "0" * 64, "result": {"description": "Planted words."}}
    )
    answers.put(task, key, planted)  # type: ignore[arg-type]  # reason: the row's task is description_rewrite
    capsys.readouterr()

    asked = _Reviewer("A second synthetic rewrite.")
    candidate = _prepare(tmp_path / "again", answers, asked)
    assert candidate is not None and len(asked.requests) == 1
    assert candidate.output.description == "A second synthetic rewrite."
    captured = capsys.readouterr().err
    assert "Planted" not in captured
    assert _events(captured) == [
        {
            "event": "reviewer_answer_store",
            "level": "warning",
            "reviewer_task": "description_rewrite",
            "store_fault": "answer_refused",
        }
    ]
    assert "A second synthetic rewrite." in answers.get(task, key)  # type: ignore[arg-type,operator]  # reason: the live answer was kept under the same key


def test_a_retry_asks_and_replaces_the_kept_answer(
    tmp_path: Path, answers: SQLiteReviewerAnswerStore
) -> None:
    assert _prepare(tmp_path / "first", answers, _Reviewer()) is not None
    ((task, key, _text),) = _kept(answers)
    asked = _Reviewer("A retried synthetic rewrite.")
    counted: list[int] = []
    candidate = _prepare(
        tmp_path / "again", answers, asked, retry=True, counted=counted
    )
    assert candidate is not None and len(asked.requests) == 1
    # The owner's Try again is not a question the upgrade asked (#2155).
    assert counted == [0]
    assert "A retried synthetic rewrite." in answers.get(task, key)  # type: ignore[arg-type,operator]  # reason: the retry's answer replaced the kept one


def test_a_book_matching_check_is_unchanged(
    tmp_path: Path, answers: SQLiteReviewerAnswerStore
) -> None:
    """With `reuse_only` no attempt starts, so a kept answer is not read."""
    assert _prepare(tmp_path / "first", answers, _Reviewer()) is not None
    silent = _Reviewer()
    assert _prepare(tmp_path / "again", answers, silent, reuse_only=True) is None
    assert silent.requests == []


def test_a_question_sent_before_a_restart_is_counted_once(
    tmp_path: Path, answers: SQLiteReviewerAnswerStore
) -> None:
    """A restart that interrupts the attempt while the reviewer is asked
    leaves the attempt's recording refused, but the question was sent, so it
    is counted (#2189); before, the count rolled back with the recording."""
    asked = _Reviewer()
    counted: list[int] = []
    with pytest.raises(ValueError, match="^description attempt is not running$"):
        _prepare(
            tmp_path / "first",
            answers,
            asked,
            counted=counted,
            while_asked=lambda store: store.interrupt_recovered(10),
        )
    assert len(asked.requests) == 1
    assert counted == [1]


def test_a_question_refused_before_it_is_sent_is_not_counted(
    tmp_path: Path, answers: SQLiteReviewerAnswerStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reviewer whose lookup refuses the model sends no question."""
    from mechanical_librarian.application.reviewer_contracts import (
        OpenRouterReviewerError,
    )
    from tests.support.description_advice import DescriptionOpenRouter

    def refused(*_args: object, sent: object = None) -> str:
        raise OpenRouterReviewerError("model_unavailable")

    monkeypatch.setattr(DescriptionOpenRouter, "run_description", refused)
    counted: list[int] = []
    assert _prepare(tmp_path / "first", answers, _Reviewer(), counted=counted) is None
    assert counted == [0]


def test_a_question_whose_case_went_stale_is_still_counted(
    tmp_path: Path, answers: SQLiteReviewerAnswerStore
) -> None:
    """A case that changes while the reviewer is asked admits no candidate;
    the question it sent is counted all the same."""
    live = [True]
    asked = _Reviewer()
    counted: list[int] = []

    def change(_store: object) -> None:
        live[0] = False

    assert (
        _prepare(
            tmp_path / "first",
            answers,
            asked,
            counted=counted,
            while_asked=change,
            current=lambda: live[0],
        )
        is None
    )
    assert len(asked.requests) == 1
    assert counted == [1]


def test_a_count_the_store_cannot_make_still_admits_the_answer(
    tmp_path: Path, answers: SQLiteReviewerAnswerStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count is advisory: a store fault in it leaves the answer and its
    candidate as they would be."""
    from mechanical_librarian.adapters.persistence.reviewer_access import (
        ReviewerAccessStore,
    )
    from mechanical_librarian.application.metadata_report import (
        MetadataReportError,
    )

    def unavailable(_self: object, _task: str) -> None:
        raise MetadataReportError("reviewer request count is unavailable")

    monkeypatch.setattr(ReviewerAccessStore, "count_reviewer_request", unavailable)
    counted: list[int] = []
    candidate = _prepare(tmp_path / "first", answers, _Reviewer(), counted=counted)
    assert candidate is not None
    assert candidate.output.description == "A rewritten synthetic description."
    assert counted == [0]
