"""Fake reviewer models for the qualifier, and the replies they give."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripts import model_qualifier as mq
from scripts import qualifier_pack as qp

from tests.support.qualifier_packs import _answer_everything

KEY = "sk-or-synthetic-key-0123456789"


CANDIDATE = "example/candidate-model"


REFERENCES = mq.reference_models()


REWRITE = "A calm invented story about a lighthouse at a party."


def _verdict(body: dict[str, Any]) -> dict[str, Any]:
    """Choose the largest cover that is not current: the owner's art here."""
    packet = json.loads(body["messages"][0]["content"][0]["text"].split(SEALED)[1])
    others = [c for c in packet["candidates"] if not c["current"]]
    best = max(others, key=lambda c: c["width"] * c["height"])
    return {
        "candidate": best["reference"],
        "confidence": 80,
        "decision": "choose",
        "rules": [1],
    }


SEALED = "\nSealed packet:\n"


class Fake:
    """OpenRouter as a MockTransport, recording every exchange.

    ``replies`` maps (model, schema name) to a function of the request body
    returning the reply content, so one model can misbehave on one task.
    """

    def __init__(
        self,
        *,
        charge: object = 0.001,
        status: int = 200,
        pricing: dict[str, str] | None = None,
    ) -> None:
        self.exchanges: list[tuple[str, str, str | None]] = []
        self.bodies: list[dict[str, Any]] = []
        self.charge = charge
        self.status = status
        self.pricing = pricing or {
            "prompt": "0.000001",
            "completion": "0.000002",
            "request": "0",
            "image": "0",
        }
        self.replies: dict[tuple[str, str], Callable[[dict[str, Any]], str]] = {}
        self.on_post: Callable[[dict[str, Any]], None] | None = None
        self.text_only: set[str] = set()

    def __call__(self) -> httpx.BaseTransport:
        return httpx.MockTransport(self.respond)

    def _catalogue(self) -> httpx.Response:
        models = sorted({CANDIDATE, *REFERENCES.values()})
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": model,
                        "architecture": {
                            "input_modalities": ["text"]
                            if model in self.text_only
                            else ["text", "image"],
                            "output_modalities": ["text"],
                        },
                        "supported_parameters": ["structured_outputs"],
                        "pricing": self.pricing,
                    }
                    for model in models
                ]
            },
        )

    def respond(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/key":
            self.exchanges.append(("GET", request.url.path, None))
            return httpx.Response(200, json={"data": {"is_free_tier": False}})
        if request.url.path == "/api/v1/models":
            self.exchanges.append(("GET", request.url.path, None))
            return self._catalogue()
        assert request.method == "POST"
        body = json.loads(request.content)
        name = body["response_format"]["json_schema"]["name"]
        self.exchanges.append(("POST", body["model"], name))
        self.bodies.append(body)
        if self.on_post is not None:
            self.on_post(body)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"code": self.status}})
        reply = self.replies.get((body["model"], name), _DEFAULT_REPLIES[name])
        usage = {} if self.charge is None else {"cost": self.charge}
        return httpx.Response(
            200,
            json={
                "id": "generation",
                "model": body["model"],
                "usage": usage,
                "choices": [{"message": {"content": reply(body)}}],
            },
        )

    def posts(self, model: str | None = None, name: str | None = None) -> int:
        return sum(
            method == "POST"
            and (model is None or who == model)
            and (name is None or what == name)
            for method, who, what in self.exchanges
        )


def _cover_reply(body: dict[str, Any], values: Mapping[str, str] | None = None) -> str:
    schema = body["response_format"]["json_schema"]["schema"]
    item = schema["properties"]["observations"]["items"]["properties"]
    packet = json.loads(body["messages"][0]["content"][0]["text"].split(SEALED)[1])
    labels = {
        name: item[name]["enum"][0] for name in item if name != "candidate_reference"
    }
    if "composition" in labels and "dense" in item["composition"]["enum"]:
        labels["composition"] = "minimal"
    return json.dumps(
        {
            "schema_version": schema["properties"]["schema_version"]["const"],
            "observations": [
                {
                    "candidate_reference": row["reference"],
                    **labels,
                    **(values or {}),
                }
                for row in packet["candidates"]
            ],
        }
    )


_DEFAULT_REPLIES: dict[str, Callable[[dict[str, Any]], str]] = {
    "cover_observation": _cover_reply,
    "description_rewrite": lambda body: json.dumps(
        {"description": REWRITE, "disposition": "ready"}
    ),
    "cover_taste_profile": lambda body: json.dumps(
        {
            "sections": {
                "drawn_to": ["Large, sharp art."],
                "avoid": ["Small copies."],
                "trade_offs": [],
                "keep_or_switch": ["Switch to the sharpest art."],
            }
        }
    ),
    "cover_taste_verdict": lambda body: json.dumps(_verdict(body)),
}


@pytest.fixture
def sealed(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    """Two cover cases, two description cases, one calibration pick and two
    held-out picks, answered and sealed (the pack tests' ``pack`` fixture)."""
    built: Path = request.getfixturevalue("pack")
    _answer_everything(built, tmp_path)
    qp.seal(built)
    return built


@pytest.fixture
def key_file(tmp_path: Path) -> Path:
    path = tmp_path / "openrouter-key"
    path.write_text(KEY + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def _code(text: str) -> str:
    match = re.search(r"Confirmation code: ([0-9a-f]{16})", text)
    assert match is not None
    return match.group(1)


def _verdicts(result: Mapping[str, Any]) -> dict[str, str]:
    return {task: value["verdict"] for task, value in result["tasks"].items()}
