"""Recorded Anthropic answers, usable and not."""

from __future__ import annotations

from typing import Any

from mechanical_librarian.adapters.reviewers.anthropic import AnthropicReviewer
from tests.support.lab_reviewers import LabCase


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
