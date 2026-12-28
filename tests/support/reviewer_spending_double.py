"""A reviewer authority whose views are whole documents a test names, for
the browser states of the monthly limit (ADR-0120, #2278): the composed
server's unconfigured double, answering the saved OpenRouter wire view, the
labs at the same revision and the spending view given."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from mechanical_librarian.application.reviewer_access import (
    ReviewerAccessView,
    ReviewerLabAccessView,
    ReviewerSpendingView,
)

_WIRE = Path(__file__).resolve().parents[2] / "frontend" / "tests" / "wire"
_DOLLAR = 1_000_000_000


def _wire(name: str) -> dict[str, Any]:
    body: dict[str, Any] = json.loads((_WIRE / name).read_text(encoding="utf-8"))[
        "body"
    ]
    return body


def spending(**changes: Any) -> dict[str, Any]:
    """A spending view with a $30 limit and $11.60 left, changed as named."""
    view = _wire("get-reviewer-spending.200.json")
    view.update(
        limit=30, used=18_400_000_000, left=11_600_000_000, revision=3, **changes
    )
    return view


def estimate(
    task: str, model: str, dollars: float, works: int = 1722
) -> dict[str, Any]:
    """One model's estimate row for every work."""
    return {
        "task": task,
        "engine": "openrouter",
        "model": model,
        "works": works,
        "questions": works,
        "per_question": round(dollars * _DOLLAR / works),
        "estimate": round(dollars * _DOLLAR),
    }


def reviewer_double(
    view: Mapping[str, Any], *, access: Mapping[str, Any] | None = None
) -> Callable[[Mock], Mock]:
    """The server's double answering ``view`` as its spending view."""

    def configure(double: Mock) -> Mock:
        read = ReviewerAccessView.model_validate_json(
            json.dumps(access or _wire("put-reviewer-access-openrouter.200.json"))
        )
        double.read.return_value = read
        labs = double.read_labs.return_value.model_dump(mode="json")
        double.read_labs.return_value = ReviewerLabAccessView.model_validate_json(
            json.dumps({**labs, "revision": read.revision})
        )
        double.spending.return_value = ReviewerSpendingView.model_validate_json(
            json.dumps(view)
        )
        return double

    return configure
