"""The direct OpenAI adapter (ADR-0109 s4), over recorded Responses API
answers only: no request leaves the process."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import httpx
import pytest

from mechanical_librarian.adapters.reviewers.openai import OpenAIReviewer
from mechanical_librarian.adapters.reviewers.schema_subset import (
    OPENAI_SCHEMA,
    render_schema,
)
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterReviewerError,
)
from mechanical_librarian.domain.description_advice import DESCRIPTION_OUTPUT_SCHEMA
from tests.support.lab_reviewers import (  # noqa: F401 - shared tests run here
    CANARY,
    KEY,
    LabCase,
    build,
    refusal_code,
    run_description,
    test_a_call_past_its_deadline_is_timed_out,
    test_a_question_is_counted_once_when_it_is_sent,
    test_a_reply_past_its_bound_is_too_large_declared_or_streamed,
    test_a_transport_loss_is_one_closed_failure,
    test_an_unknown_model_or_unusable_key_builds_no_client,
    test_an_unusable_description_reply_is_malformed,
    test_another_model_in_the_lookup_is_unavailable,
    test_cover_observation_sends_the_sealed_packet_and_its_pngs,
    test_description_sends_the_sealed_text_once_and_admits_the_reply,
    test_each_status_has_one_value_free_identity_and_one_attempt,
    test_each_task_refuses_another_profile_before_any_request,
    test_taste_build_keeps_openrouters_charge_semantics,
    test_taste_judge_sends_thirteen_pngs_and_returns_the_text,
    test_the_client_ignores_the_environment_and_follows_no_redirect,
    test_the_key_check_is_one_model_lookup_on_the_fixed_origin,
)


def _reply(text: str, model: str, kind: str, usage: bool) -> dict[str, object]:
    """A recorded Responses API answer; `kind` names how it is unusable."""
    part: dict[str, object] = {"type": "output_text", "text": text, "annotations": []}
    if kind == "refusal":
        part = {"type": "refusal", "refusal": "synthetic refusal"}
    message: dict[str, object] = {
        "type": "message",
        "id": "msg_synthetic",
        "status": "completed",
        "role": "assistant",
        "content": [part, part] if kind == "two_parts" else [part],
    }
    output: list[dict[str, object]] = [
        {"type": "reasoning", "id": "rs_synthetic", "summary": []},
        message,
    ]
    if kind == "two_messages":
        output.append(message)
    if kind == "function_call":
        output.append({"type": "function_call", "name": "x", "arguments": "{}"})
    return {
        "id": "resp_synthetic",
        "object": "response",
        "status": "incomplete" if kind == "incomplete" else "completed",
        "model": model,
        "output": output,
        **(
            {"incomplete_details": {"reason": "max_output_tokens"}}
            if kind == "incomplete"
            else {}
        ),
        **(
            {"usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}}
            if usage
            else {}
        ),
    }


def _content(body: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    [message] = body["input"]
    assert message["role"] == "user"
    text, *images = message["content"]
    assert text["type"] == "input_text"
    sent: list[tuple[str, str]] = []
    for image in images:
        assert image["type"] == "input_image" and image["detail"] == "high"
        header, data = image["image_url"].split(",", 1)
        assert header.startswith("data:") and header.endswith(";base64")
        sent.append((header[len("data:") : -len(";base64")], data))
    return text["text"], sent


OPENAI = LabCase(
    reviewer=OpenAIReviewer,
    model="gpt-6-luna",
    host="api.openai.com",
    completion_path="/v1/responses",
    reply=_reply,
    model_object=lambda model: {
        "id": model,
        "object": "model",
        "created": 1,
        "owned_by": "openai",
    },
    content=_content,
    schema=lambda body: body["text"]["format"]["schema"],
    max_tokens=lambda body: body["max_output_tokens"],
    unusable=("refusal", "incomplete", "two_parts", "two_messages", "function_call"),
)


@pytest.fixture
def lab() -> LabCase:
    return OPENAI


def _error(code: object, kind: str = "invalid_request_error") -> dict[str, object]:
    """OpenAI's documented error body (developers.openai.com error codes)."""
    return {"error": {"message": CANARY, "type": kind, "param": None, "code": code}}


@pytest.mark.parametrize(
    ("status", "body", "code"),
    (
        (
            429,
            _error("credit_balance_exhausted", "insufficient_quota"),
            "quota_exhausted",
        ),
        (429, _error("credit_balance_exhausted"), "quota_exhausted"),
        # The older form: type and code both insufficient_quota.
        (429, _error("insufficient_quota", "insufficient_quota"), "quota_exhausted"),
        (429, _error(None, "insufficient_quota"), "quota_exhausted"),
        # A spend limit is checked first, whatever the broader type.
        *(
            (
                429,
                _error(f"{scope}_spend_limit_exceeded", "insufficient_quota"),
                "spend_limit_reached",
            )
            for scope in ("organization", "project", "api_key")
        ),
        (429, _error("rate_limit_exceeded", "requests"), "rate_limited"),
        (429, _error(None, "rate_limit_error"), "rate_limited"),
        (429, {"error": "insufficient_quota"}, "rate_limited"),
        # A code that is no string names nothing.
        (429, _error(["credit_balance_exhausted"]), "rate_limited"),
        (429, _error({}, "insufficient_quota"), "quota_exhausted"),
        (
            400,
            _error("credit_balance_exhausted", "insufficient_quota"),
            "request_refused",
        ),
        (400, _error(None), "request_refused"),
        (503, _error("insufficient_quota", "insufficient_quota"), "transport"),
    ),
    ids=(
        "credit-exhausted",
        "credit-exhausted-code-only",
        "insufficient-quota",
        "insufficient-quota-type-only",
        "organization-spend-limit",
        "project-spend-limit",
        "api-key-spend-limit",
        "rate-limit",
        "slow-down",
        "misshapen-error",
        "listed-code",
        "object-code",
        "credit-code-on-400",
        "unknown-400",
        "server-error",
    ),
)
def test_openai_refusals_each_have_their_own_code_without_echo(
    status: int, body: object, code: str
) -> None:
    assert refusal_code(OPENAI, status, body) == code


@pytest.mark.parametrize(
    ("model", "effort"),
    (("gpt-6-luna", "none"), ("gpt-6.1-terra", "none"), ("gpt-6.2-sol", "low")),
)
def test_each_family_sends_its_lowest_effort_strict_and_unstored(
    model: str, effort: str
) -> None:
    posted: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        posted.append(request)
        return httpx.Response(
            200,
            json=_reply(
                '{"description":"Rewritten text.","disposition":"ready"}',
                model,
                "valid",
                True,
            ),
        )

    reviewer = OpenAIReviewer(KEY, model, transport=httpx.MockTransport(handler))
    try:
        run_description(reviewer, dataclasses.replace(OPENAI, model=model))
    finally:
        reviewer.close()
    [request] = posted
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert "x-api-key" not in request.headers
    body = json.loads(request.content)
    assert set(body) == {
        "input",
        "max_output_tokens",
        "model",
        "reasoning",
        "store",
        "text",
    }
    assert body["reasoning"] == {"effort": effort}
    assert body["store"] is False
    assert body["text"] == {
        "format": {
            "type": "json_schema",
            "name": "description_rewrite",
            "schema": render_schema(
                json.loads(DESCRIPTION_OUTPUT_SCHEMA), OPENAI_SCHEMA
            ),
            "strict": True,
        }
    }


def test_the_reply_is_the_one_output_text_of_the_one_message() -> None:
    reply = _reply("{}", "gpt-6-luna", "valid", True)
    reviewer = build(OPENAI, lambda _request: httpx.Response(200, json=reply))
    try:
        assert reviewer.reply_text(reply) == "{}"
        for kind in OPENAI.unusable:
            assert reviewer.reply_text(_reply("{}", "gpt-6-luna", kind, True)) is None
        assert reviewer.reply_text({"status": "completed", "output": {}}) is None
    finally:
        reviewer.close()


def test_an_incomplete_reply_is_malformed_never_a_provider_failure() -> None:
    reviewer = build(
        OPENAI,
        lambda _request: httpx.Response(
            200, json=_reply("{}", "gpt-6-luna", "incomplete", True)
        ),
    )
    try:
        with pytest.raises(OpenRouterReviewerError, match="^malformed_response$"):
            run_description(reviewer, OPENAI)
    finally:
        reviewer.close()
