"""A question's charge is open in the ledger before the question leaves.

Each of the four limited tasks is asked through reviewer access and the real
adapter of each engine, over a MockTransport. The handler reads the ledger
from a second connection when the completion arrives, so it sees only what
was committed: the question counted and its charge open. The service then
fails, and the charge is settled unconfirmed at its worst case (ADR-0120).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from mechanical_librarian.adapters.persistence.reviewer_access import (
    ReviewerAccessStore,
)
from mechanical_librarian.adapters.persistence.schema import _create_schema
from mechanical_librarian.adapters.reviewers.anthropic import AnthropicReviewer
from mechanical_librarian.adapters.reviewers.openai import OpenAIReviewer
from mechanical_librarian.adapters.reviewers.openrouter import OpenRouterReviewer
from mechanical_librarian.application.reviewer_access import ReviewerAccessOperations
from mechanical_librarian.application.reviewer_contracts import OpenRouterReviewerError
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_INSTRUCTION,
    DESCRIPTION_OUTPUT_SCHEMA,
)
from tests.support.cover_taste import judge_request
from tests.support.lab_reviewers import description_packet
from tests.support.openrouter_answers import _key, _models, _taste_request
from tests.support.reviewer_access_doubles import _Lab, _OpenRouter

_TASKS = (
    "cover_observation",
    "description_rewrite",
    "cover_taste_build",
    "cover_taste_judge",
)
_FAMILIES = {"anthropic": "claude_sonnet", "openai": "gpt_luna"}
_LABS = {"anthropic": AnthropicReviewer, "openai": OpenAIReviewer}


def _catalogue() -> dict[str, object]:
    catalogue = _models()
    entry = cast("list[dict[str, object]]", catalogue["data"])[0]
    entry["pricing"] = {"prompt": "0.000001", "completion": "0.000002"}
    return catalogue


def _ledger(database: Path) -> tuple[int, list[tuple[str, int]]]:
    """The open charges and daily counts a second connection reads."""
    other = sqlite3.connect(database)
    try:
        (charges,) = other.execute(
            "SELECT count(*) FROM reviewer_open_charges"
        ).fetchone()
        counts = other.execute(
            "SELECT task,requests FROM reviewer_task_requests ORDER BY task"
        ).fetchall()
    finally:
        other.close()
    return charges, counts


def _operations(
    database: Path, engine: str, task: str, handler: Callable[..., httpx.Response]
) -> ReviewerAccessOperations:
    """Reviewer access with `task` on `engine`, chosen through the fakes and
    then asked through the real adapter."""
    connection = sqlite3.connect(database, isolation_level=None)
    _create_schema(connection)
    operations = ReviewerAccessOperations(
        ReviewerAccessStore(connection),
        openrouter_factory=lambda key, model: _OpenRouter(key, model, []),
        lab_factory=cast("Any", lambda e, key, model: _Lab(e, key, model, [])),
    )
    if engine == "openrouter":
        operations.configure_openrouter(
            expected_revision=1,
            api_key="openrouter-key",
            model="example/vision",
            task=cast("Any", task),
        )
    else:
        operations.configure_lab(
            cast("Any", engine),
            1,
            f"{engine}-key",
            cast("Any", _FAMILIES[engine]),
            cast("Any", task),
        )
    transport = httpx.MockTransport(handler)
    operations._openrouter_factory = lambda key, model: OpenRouterReviewer(
        key, model, transport=transport
    )
    operations._lab_factory = cast(
        "Any",
        lambda e, key, model: _LABS[e](key, model, transport=transport),
    )
    return operations


def _ask(operations: ReviewerAccessOperations, task: str) -> object:
    if task == "cover_observation":
        from mechanical_librarian.application.cover_observation import (
            observe_cover_packet,
        )
        from tests.support.cover_packet_cases import _packet_case

        packet, images = _packet_case(2)
        dispatch = operations.dispatch_cover_observation()
        return observe_cover_packet(
            dispatch.profile, packet.document.encode(), images, dispatch.runner
        )
    if task == "description_rewrite":
        dispatch = operations.dispatch_description_rewrite()
        return dispatch.runner(
            dispatch.profile,
            DESCRIPTION_INSTRUCTION.encode(),
            description_packet().encode(),
            DESCRIPTION_OUTPUT_SCHEMA.encode(),
            (),
        )
    if task == "cover_taste_build":
        _model, profile, build = operations.open_taste_build()
        return build.run_taste_build(profile, _taste_request())
    _engine, _name, profile, judge = operations.open_taste_judge()
    return judge.run_taste_judge(profile, judge_request())


@pytest.mark.parametrize("task", _TASKS)
@pytest.mark.parametrize("engine", ("openrouter", "anthropic", "openai"))
def test_a_questions_charge_is_committed_before_it_is_sent(
    tmp_path: Path, engine: str, task: str
) -> None:
    database = tmp_path / "access.sqlite"
    seen: list[tuple[int, list[tuple[str, int]]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            payload = _key() if request.url.path == "/api/v1/key" else _catalogue()
            return httpx.Response(200, json=payload)
        seen.append(_ledger(database))
        return httpx.Response(500, content=b"synthetic outage")

    operations = _operations(database, engine, task, handler)
    with pytest.raises(OpenRouterReviewerError):
        _ask(operations, task)
    assert seen == [(1, [(task, 1)])]
    other = sqlite3.connect(database)
    try:
        assert other.execute(
            "SELECT count(*) FROM reviewer_open_charges"
        ).fetchone() == (0,)
        [(spent_task, spent_engine, questions, unconfirmed, amount)] = other.execute(
            "SELECT task,engine,questions,unconfirmed_questions,unconfirmed "
            "FROM reviewer_spending"
        ).fetchall()
    finally:
        other.close()
    assert (spent_task, spent_engine, questions, unconfirmed) == (task, engine, 1, 1)
    assert amount > 0
