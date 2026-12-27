"""Recorded OpenAI answers, usable and not."""

from __future__ import annotations

from typing import Any

from mechanical_librarian.adapters.reviewers.openai import OpenAIReviewer
from tests.support.lab_reviewers import LabCase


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
