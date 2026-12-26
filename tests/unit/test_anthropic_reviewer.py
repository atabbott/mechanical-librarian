"""The direct Anthropic adapter (ADR-0109 s4), over recorded Messages API
responses only: no request leaves the process."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import httpx
import pytest

from mechanical_librarian.adapters.reviewers.anthropic import (
    ANTHROPIC_VERSION,
    AnthropicReviewer,
)
from mechanical_librarian.adapters.reviewers.schema_subset import (
    ANTHROPIC_SCHEMA,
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
    """A recorded Messages API answer; `kind` names how it is unusable."""
    content: list[dict[str, object]] = [
        {"type": "thinking", "thinking": "", "signature": "c2lnbmF0dXJl"},
        {"type": "text", "text": text},
    ]
    if kind == "two_texts":
        content.append({"type": "text", "text": text})
    if kind == "tool_use":
        content.append({"type": "tool_use", "id": "toolu_1", "name": "x", "input": {}})
    if kind == "no_text":
        content = [{"type": "redacted_thinking", "data": "cmVkYWN0ZWQ="}]
    return {
        "id": "msg_synthetic",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": content,
        "stop_reason": kind if kind in {"refusal", "max_tokens"} else "end_turn",
        "stop_sequence": None,
        **({"usage": {"input_tokens": 10, "output_tokens": 5}} if usage else {}),
    }


def _content(body: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    [message] = body["messages"]
    assert message["role"] == "user"
    text, *images = message["content"]
    assert text["type"] == "text"
    assert all(
        image["type"] == "image" and image["source"]["type"] == "base64"
        for image in images
    )
    return text["text"], [
        (image["source"]["media_type"], image["source"]["data"]) for image in images
    ]


ANTHROPIC = LabCase(
    reviewer=AnthropicReviewer,
    model="claude-sonnet-5-5",
    host="api.anthropic.com",
    completion_path="/v1/messages",
    reply=_reply,
    model_object=lambda model: {
        "type": "model",
        "id": model,
        "display_name": "Synthetic",
        "created_at": "2026-01-01T00:00:00Z",
    },
    content=_content,
    schema=lambda body: body["output_config"]["format"]["schema"],
    max_tokens=lambda body: body["max_tokens"],
    unusable=("refusal", "max_tokens", "two_texts", "tool_use", "no_text"),
)


@pytest.fixture
def lab() -> LabCase:
    return ANTHROPIC


def _error(kind: str, message: str, code: str | None = None) -> dict[str, object]:
    """Anthropic's documented error body (platform.claude.com/docs/en/api/errors)."""
    error: dict[str, object] = {"type": kind, "message": message}
    if code is not None:
        error["details"] = {"error_code": code}
    return {"type": "error", "error": error, "request_id": "req_synthetic"}


@pytest.mark.parametrize(
    ("status", "body", "code"),
    (
        # A prepaid balance at zero, as widely reported (#2279 evidence).
        (
            400,
            _error(
                "invalid_request_error",
                "Your credit balance is too low to access the Anthropic API. " + CANARY,
            ),
            "quota_exhausted",
        ),
        (
            400,
            _error("invalid_request_error", CANARY, "credit_balance_too_low"),
            "quota_exhausted",
        ),
        (402, _error("billing_error", CANARY), "quota_exhausted"),
        (
            429,
            _error("rate_limit_error", CANARY, "enforced_spend_limit_reached"),
            "spend_limit_reached",
        ),
        (429, _error("rate_limit_error", CANARY), "rate_limited"),
        (429, _error("rate_limit_error", CANARY, "another_code"), "rate_limited"),
        # An organisation or workspace spend limit's 400 has no documented
        # body, so it is the service's own refusal (S12).
        (400, _error("invalid_request_error", CANARY), "request_refused"),
        (
            400,
            _error("invalid_request_error", CANARY, "credit_balance_too_low")
            | {"error": "credit balance is too low"},
            "request_refused",
        ),
        (529, _error("overloaded_error", CANARY), "transport"),
        (
            500,
            _error("api_error", "credit balance is too low", "credit_balance_too_low"),
            "transport",
        ),
    ),
    ids=(
        "credit-message",
        "credit-code",
        "billing",
        "spend-limit",
        "rate-limit",
        "rate-limit-other-code",
        "unknown-400",
        "misshapen-error",
        "overloaded",
        "server-error",
    ),
)
def test_anthropic_refusals_each_have_their_own_code_without_echo(
    status: int, body: object, code: str
) -> None:
    assert refusal_code(ANTHROPIC, status, body) == code


@pytest.mark.parametrize(
    ("model", "thinking"),
    (
        ("claude-haiku-5-5", {"type": "disabled"}),
        ("claude-sonnet-5-5", {"type": "between_tools"}),
        ("claude-opus-5-5", None),
    ),
)
def test_each_family_sends_its_pinned_posture_and_only_its_headers(
    model: str, thinking: dict[str, str] | None
) -> None:
    """The lowest effort and the family's thinking pin; Opus cannot turn
    thinking off, so the parameter is left out. Nothing else is sent."""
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

    reviewer = AnthropicReviewer(KEY, model, transport=httpx.MockTransport(handler))
    try:
        run_description(reviewer, dataclasses.replace(ANTHROPIC, model=model))
    finally:
        reviewer.close()
    [request] = posted
    assert request.headers["x-api-key"] == KEY
    assert request.headers["anthropic-version"] == ANTHROPIC_VERSION == "2026-10-21"
    assert "authorization" not in request.headers
    body = json.loads(request.content)
    expected_keys = {"max_tokens", "messages", "model", "output_config"}
    assert set(body) == expected_keys | ({"thinking"} if thinking else set())
    assert body.get("thinking") == thinking
    assert body["output_config"] == {
        "effort": "low",
        "format": {
            "type": "json_schema",
            "schema": render_schema(
                json.loads(DESCRIPTION_OUTPUT_SCHEMA), ANTHROPIC_SCHEMA
            ),
        },
    }
    # No sampling parameter: this API version refuses them.
    assert not {"temperature", "top_p", "top_k"} & set(body)


def test_thinking_blocks_are_never_read_and_one_text_is_the_reply() -> None:
    reply = _reply("{}", "claude-sonnet-5-5", "valid", True)
    reviewer = build(ANTHROPIC, lambda _request: httpx.Response(200, json=reply))
    try:
        assert reviewer.reply_text(reply) == "{}"
        for kind in ANTHROPIC.unusable:
            assert (
                reviewer.reply_text(_reply("{}", "claude-sonnet-5-5", kind, True))
                is None
            )
        assert reviewer.reply_text({"stop_reason": "end_turn", "content": {}}) is None
    finally:
        reviewer.close()


def test_a_refused_reply_is_malformed_never_a_provider_failure() -> None:
    reviewer = build(
        ANTHROPIC,
        lambda _request: httpx.Response(
            200, json=_reply("{}", "claude-sonnet-5-5", "refusal", True)
        ),
    )
    try:
        with pytest.raises(OpenRouterReviewerError, match="^malformed_response$"):
            run_description(reviewer, ANTHROPIC)
    finally:
        reviewer.close()
