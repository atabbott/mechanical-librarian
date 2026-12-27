"""Fixed-origin OpenAI Responses API transport (ADR-0109 s1, s4)."""

from __future__ import annotations

import base64

from mechanical_librarian.adapters.reviewers.lab import (
    Images,
    LabReviewer,
    token_count,
)
from mechanical_librarian.adapters.reviewers.schema_subset import OPENAI_SCHEMA
from mechanical_librarian.adapters.reviewers.transport import error_object
from mechanical_librarian.application.reviewer_contracts import OpenRouterFailure
from mechanical_librarian.application.reviewer_spending import LabUsage

# The 429 codes of a monthly limit the owner set (#2279).
_SPEND_LIMITS = frozenset(
    {
        "organization_spend_limit_exceeded",
        "project_spend_limit_exceeded",
        "api_key_spend_limit_exceeded",
    }
)
_CREDIT = frozenset({"credit_balance_exhausted", "insufficient_quota"})
# The tier every request names, standard pricing, and the names a reply may
# give it (ADR-0120).
_TIER = "default"
_STANDARD_TIERS = frozenset({"default", "standard"})
# The one retention the table's stored-input price is for.
_PRICED_RETENTION = "ttl_30m_tokens"


class OpenAIReviewer(LabReviewer):
    engine = "openai"
    origin = "https://api.openai.com"
    completion_path = "/v1/responses"
    schema_subset = OPENAI_SCHEMA

    @staticmethod
    def headers(api_key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {api_key}"}

    def model_path(self) -> str:
        return f"/v1/models/{self._model}"

    @staticmethod
    def refusal(status: int, body: bytes) -> OpenRouterFailure | None:
        """A 429's billing cause from its documented `code`, a spend limit
        before the broader `insufficient_quota` type (#2279); any other 429
        is a rate limit."""
        if status != 429:
            return None
        error = error_object(body) or {}
        code = error.get("code")
        if type(code) is not str:
            code = None
        if code in _SPEND_LIMITS:
            return "spend_limit_reached"
        if code in _CREDIT or error.get("type") == "insufficient_quota":
            return "quota_exhausted"
        return "rate_limited"

    def body(
        self,
        text: str,
        images: Images,
        max_tokens: int,
        schema_name: str,
        schema: object,
    ) -> dict[str, object]:
        content: list[dict[str, object]] = [{"type": "input_text", "text": text}]
        content.extend(
            {
                "type": "input_image",
                "image_url": f"data:{media_type};base64,"
                + base64.b64encode(payload).decode("ascii"),
                "detail": "high",
            }
            for media_type, payload in images
        )
        return {
            "input": [{"role": "user", "content": content}],
            "max_output_tokens": max_tokens,
            "model": self._model,
            "reasoning": {"effort": self._entry.effort},
            # An account's default tier may be dearer; named here, it is the
            # standard one the table prices.
            "service_tier": _TIER,
            "store": False,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": schema_name,
                    "schema": schema,
                    "strict": True,
                }
            },
        }

    def reply_text(self, response: dict[str, object]) -> str | None:
        """The one output text of the one message of a completed reply; an
        incomplete reply, a refusal or any other part is unusable."""
        output = response.get("output")
        if response.get("status") != "completed" or type(output) is not list:
            return None
        messages = [
            item
            for item in output
            if type(item) is dict and item.get("type") == "message"
        ]
        if len(messages) != 1 or any(
            type(item) is not dict or item.get("type") not in ("message", "reasoning")
            for item in output
        ):
            return None
        content = messages[0].get("content")
        if (
            type(content) is not list
            or len(content) != 1
            or type(content[0]) is not dict
            or content[0].get("type") != "output_text"
        ):
            return None
        text = content[0].get("text")
        return text if type(text) is str else None

    @staticmethod
    def usage(response: dict[str, object]) -> LabUsage | None:
        """`input_tokens` holds the cached and written tokens: the rest is
        ordinary input. A write kept longer than the priced retention, or a
        tier other than the standard one, is no report."""
        usage = response.get("usage")
        if type(usage) is not dict:
            return None
        details = usage.get("input_tokens_details")
        details = {} if details is None else details
        tier = response.get("service_tier")
        if type(details) is not dict or (
            tier is not None
            and (type(tier) is not str or tier.casefold() not in _STANDARD_TIERS)
        ):
            return None
        prompt = token_count(usage.get("input_tokens"))
        output = token_count(usage.get("output_tokens"))
        cached = token_count(details.get("cached_tokens"), optional=True)
        written = token_count(details.get("cache_write_tokens"), optional=True)
        retention = details.get("cache_write_tokens_details")
        retention = {} if retention is None else retention
        if (
            prompt is None
            or output is None
            or cached is None
            or written is None
            or type(retention) is not dict
        ):
            return None
        for name, count in retention.items():
            kept = token_count(count, optional=True)
            if kept is None or (kept > 0 and name != _PRICED_RETENTION):
                return None
        ordinary = prompt - cached - written
        if ordinary < 0:
            return None
        return LabUsage(ordinary, cached, written, output, regional=False)


__all__ = ["OpenAIReviewer"]
