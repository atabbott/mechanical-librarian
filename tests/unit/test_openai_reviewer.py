"""The direct OpenAI adapter (ADR-0109 s4), over recorded Responses API
answers only: no request leaves the process."""

from __future__ import annotations

import dataclasses
import json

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
from mechanical_librarian.application.reviewer_spending import LabUsage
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
    test_a_replys_usage_settles_its_charge_once,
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
from tests.support.openai_answers import OPENAI, _reply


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
        "service_tier",
        "store",
        "text",
    }
    assert body["reasoning"] == {"effort": effort}
    assert body["service_tier"] == "default"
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


@pytest.mark.parametrize(
    ("details", "tier", "read"),
    (
        (None, None, LabUsage(10, 0, 0, 5, regional=False)),
        (
            {"cached_tokens": 4, "cache_write_tokens": 3},
            "default",
            LabUsage(3, 4, 3, 5, regional=False),
        ),
        (
            {
                "cache_write_tokens": 3,
                "cache_write_tokens_details": {"ttl_30m_tokens": 3},
            },
            "DEFAULT",
            LabUsage(7, 0, 3, 5, regional=False),
        ),
        (
            {
                "cache_write_tokens": 3,
                "cache_write_tokens_details": {"ttl_24h_tokens": 3},
            },
            None,
            None,
        ),
        ({"cached_tokens": 11}, None, None),
        (None, "flex", None),
        (None, "priority", None),
        (None, 1, None),
    ),
)
def test_the_usage_reader_reports_only_what_the_table_prices(
    details: dict[str, object] | None, tier: object, read: LabUsage | None
) -> None:
    """The cached and written tokens are taken out of `input_tokens`; a
    write kept past the priced retention, more cached tokens than input,
    or a tier other than the standard one is no report (ADR-0120)."""
    response: dict[str, object] = {
        "usage": {
            "input_tokens": 10,
            "output_tokens": 5,
            "input_tokens_details": details,
        },
        "service_tier": tier,
    }
    assert OpenAIReviewer.usage(response) == read
