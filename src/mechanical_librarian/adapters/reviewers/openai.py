"""Fixed-origin OpenAI Responses API transport (ADR-0109 s1, s4)."""

from __future__ import annotations

import base64

from mechanical_librarian.adapters.reviewers.lab import Images, LabReviewer
from mechanical_librarian.adapters.reviewers.schema_subset import OPENAI_SCHEMA
from mechanical_librarian.adapters.reviewers.transport import error_object
from mechanical_librarian.application.reviewer_contracts import OpenRouterFailure

# The 429 codes of a monthly limit the owner set (#2279).
_SPEND_LIMITS = frozenset(
    {
        "organization_spend_limit_exceeded",
        "project_spend_limit_exceeded",
        "api_key_spend_limit_exceeded",
    }
)
_CREDIT = frozenset({"credit_balance_exhausted", "insufficient_quota"})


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


__all__ = ["OpenAIReviewer"]
