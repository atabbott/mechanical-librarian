"""Fixed-origin Anthropic Messages API transport (ADR-0109 s1, s4)."""

from __future__ import annotations

import base64
from typing import Final

from mechanical_librarian.adapters.reviewers.lab import Images, LabReviewer
from mechanical_librarian.adapters.reviewers.schema_subset import ANTHROPIC_SCHEMA
from mechanical_librarian.adapters.reviewers.transport import error_object
from mechanical_librarian.application.reviewer_contracts import OpenRouterFailure

# The Messages API version every request names.
ANTHROPIC_VERSION: Final = "2026-10-21"
# Content blocks a reply may carry beside its one text: thinking is never
# read.
_IGNORED_BLOCKS = frozenset({"thinking", "redacted_thinking"})


class AnthropicReviewer(LabReviewer):
    engine = "anthropic"
    origin = "https://api.anthropic.com"
    completion_path = "/v1/messages"
    schema_subset = ANTHROPIC_SCHEMA

    @staticmethod
    def headers(api_key: str) -> dict[str, str]:
        return {"x-api-key": api_key, "anthropic-version": ANTHROPIC_VERSION}

    def model_path(self) -> str:
        return f"/v1/models/{self._model}"

    @staticmethod
    def refusal(status: int, body: bytes) -> OpenRouterFailure | None:
        """A spend cap's documented 429 code, and a credit balance at zero:
        its 400 names `credit_balance_too_low` or says so in its message
        (#2279). An organisation or workspace limit's 400 has no documented
        body, so it stays the service's own refusal."""
        error = error_object(body)
        if error is None:
            return None
        details = error.get("details")
        code = details.get("error_code") if type(details) is dict else None
        message = error.get("message")
        if status == 400 and (
            code == "credit_balance_too_low"
            or (
                type(message) is str
                and "credit balance is too low" in message.casefold()
            )
        ):
            return "quota_exhausted"
        if status == 429 and code == "enforced_spend_limit_reached":
            return "spend_limit_reached"
        return None

    def body(
        self,
        text: str,
        images: Images,
        max_tokens: int,
        schema_name: str,
        schema: object,
    ) -> dict[str, object]:
        content: list[dict[str, object]] = [{"type": "text", "text": text}]
        content.extend(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type,
                    "data": base64.b64encode(payload).decode("ascii"),
                },
            }
            for media_type, payload in images
        )
        body: dict[str, object] = {
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": content}],
            "model": self._model,
            "output_config": {
                "effort": self._entry.effort,
                "format": {"type": "json_schema", "schema": schema},
            },
        }
        # A model that cannot turn thinking off runs with the parameter left
        # out, at the lowest effort.
        if self._entry.thinking in {"disabled", "between_tools"}:
            body["thinking"] = {"type": self._entry.thinking}
        return body

    def reply_text(self, response: dict[str, object]) -> str | None:
        """The one text block of a finished reply; a refusal, a reply cut
        off at the token ceiling, or any other block is unusable."""
        content = response.get("content")
        if response.get("stop_reason") != "end_turn" or type(content) is not list:
            return None
        texts: list[str] = []
        for block in content:
            kind = block.get("type") if type(block) is dict else None
            if kind == "text" and type(block.get("text")) is str:
                texts.append(block["text"])
            elif type(kind) is not str or kind not in _IGNORED_BLOCKS:
                return None
        return texts[0] if len(texts) == 1 else None


__all__ = ["ANTHROPIC_VERSION", "AnthropicReviewer"]
