"""Engine-neutral reviewer access contracts owned above provider adapters."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol, cast

from mechanical_librarian.application.contained_reviewer_contract import canonical_json
from mechanical_librarian.application.cover_taste_contract import TASTE_OUTPUT_TOKENS
from mechanical_librarian.application.cover_taste_judge_contract import (
    TASTE_JUDGE_OUTPUT_TOKENS,
)
from mechanical_librarian.application.reviewer_model_families import (
    EarlierModel,
    ModelFamilyEntry,
    model_entry,
)
from mechanical_librarian.domain.reviewer_access import (
    LabEngine,
    OpenRouterTaskSelection,
    ReviewerEngine,
    ReviewerTask,
)

# The closed provider failures an owner may see, and what each asks them to change.
OpenRouterPublicFailure = Literal[
    "invalid_key",
    "quota_exhausted",
    "rate_limited",
    "model_unavailable",
    "model_text_only",
    "malformed_response",
    "unreachable",
    "response_too_large",
    "timed_out",
    "data_policy_refused",
    "image_limit_exceeded",
    # A spending limit the owner set on the account (#2279).
    "spend_limit_reached",
    # A refusal the adapter does not recognise; `transport` is a redirect,
    # a server error or a protocol fault (#2279).
    "request_refused",
]
# The refusals that pause a service for every task until it answers again
# (#2279, ADR-0109).
CREDIT_REFUSALS: frozenset[OpenRouterPublicFailure] = frozenset(
    {"quota_exhausted", "spend_limit_reached"}
)
ReviewerStatus = Literal[
    "usable",
    "unconfigured",
    "configured",
    OpenRouterPublicFailure,
]
ReviewerStatusReason = Literal[
    "not_selected",
    OpenRouterPublicFailure,
]
OpenRouterFailure = Literal[
    OpenRouterPublicFailure,
    "transport",
    "profile_mismatch",
    "malformed_request",
]


class OpenRouterReviewerError(RuntimeError):
    """One value-free provider failure identity."""

    def __init__(self, code: OpenRouterFailure) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class OpenRouterAccountStatus:
    tier: Literal["free", "paid"]
    model: str
    input_modalities: tuple[str, ...]
    output_modalities: tuple[str, ...]
    structured_outputs: Literal[True]
    observed_at: int | None = None
    prompt_price: str | None = None
    completion_price: str | None = None
    request_price: str | None = None
    image_price: str | None = None


def openrouter_profile(model: str) -> bytes:
    selection = OpenRouterTaskSelection(engine="openrouter", model=model)
    return canonical_json(
        {
            "engine": "openrouter",
            "model": selection.model,
            "schema_version": "openrouter-reviewer-profile-v1",
        }
    ).encode("utf-8")


def openrouter_cover_profile(model: str) -> bytes:
    """Bind cover advice to its exact model and shipped request posture."""
    selection = OpenRouterTaskSelection(engine="openrouter", model=model)
    return canonical_json(
        {
            "engine": "openrouter",
            "model": selection.model,
            "schema_version": "openrouter-cover-reviewer-profile-v1",
            "max_tokens": 8192,
            "provider": {"require_parameters": True, "data_collection": "deny"},
            "reasoning": "minimal-exclude-when-supported",
        }
    ).encode("utf-8")


def openrouter_taste_profile(model: str) -> bytes:
    """Bind a taste profile build to its exact model and request posture (#1372 S11)."""
    selection = OpenRouterTaskSelection(engine="openrouter", model=model)
    return canonical_json(
        {
            "engine": "openrouter",
            "model": selection.model,
            "schema_version": "openrouter-taste-builder-profile-v1",
            "max_tokens": 4096,
            "provider": {"require_parameters": True, "data_collection": "deny"},
            "reasoning": "minimal-exclude-when-supported",
        }
    ).encode("utf-8")


def openrouter_taste_judge_profile(model: str) -> bytes:
    """Bind a taste judgement to its exact model and request posture (#1372 PR 4)."""
    selection = OpenRouterTaskSelection(engine="openrouter", model=model)
    return canonical_json(
        {
            "engine": "openrouter",
            "model": selection.model,
            "schema_version": "openrouter-taste-judge-profile-v1",
            "max_tokens": 512,
            "provider": {"require_parameters": True, "data_collection": "deny"},
            "reasoning": "minimal-exclude-when-supported",
        }
    ).encode("utf-8")


# Each task's output-token ceiling, the same on every engine (ADR-0109 s4).
LAB_OUTPUT_TOKENS: dict[ReviewerTask, int] = {
    "cover_observation": 8192,
    "description_rewrite": 8192,
    "cover_taste_build": TASTE_OUTPUT_TOKENS,
    "cover_taste_judge": TASTE_JUDGE_OUTPUT_TOKENS,
}


def lab_profile(engine: LabEngine, model: str, task: ReviewerTask) -> bytes:
    """Bind one task on a lab to the exact model that runs it and its
    request posture: the output ceiling and the family's effort and thinking
    pins (ADR-0109 s2, s4)."""
    entry = model_entry(engine, model)
    if entry is None or task not in LAB_OUTPUT_TOKENS:
        raise ValueError("invalid lab reviewer model")
    return _lab_profile(engine, entry, task)


def _lab_profile(
    engine: LabEngine, pins: ModelFamilyEntry | EarlierModel, task: ReviewerTask
) -> bytes:
    return canonical_json(
        {
            "effort": pins.effort,
            "engine": engine,
            "max_tokens": LAB_OUTPUT_TOKENS[task],
            "model": pins.model,
            "schema_version": "lab-reviewer-profile-v1",
            "task": task,
            "thinking": pins.thinking,
        }
    ).encode("utf-8")


def earlier_reviewers(
    task: ReviewerTask, engine: str, model: str
) -> tuple[tuple[str, bytes], ...]:
    """The model and profile each earlier release asked `task` with for the
    family that now runs `model`, newest first.

    The owner chose the family, so an answer any of them gave is still that
    choice's answer and is not paid for again (ADR-0112). An OpenRouter model
    is the owner's own choice and has none.
    """
    if engine not in {"anthropic", "openai"}:
        return ()
    lab = cast("LabEngine", engine)
    entry = model_entry(lab, model)
    return (
        ()
        if entry is None
        else tuple(
            (earlier.model, _lab_profile(lab, earlier, task))
            for earlier in entry.earlier
        )
    )


def description_reviewer_identity(
    engine: str, model: str | None
) -> tuple[str, str] | None:
    """The model and profile digest that description advice from `engine` and
    `model` must carry to be current; none for an engine that no longer runs."""
    if model is None:
        return None
    if engine == "openrouter":
        profile = openrouter_profile(model)
    elif engine in {"anthropic", "openai"}:
        profile = lab_profile(cast("LabEngine", engine), model, "description_rewrite")
    else:
        return None
    return model, hashlib.sha256(profile).hexdigest()


class QuestionCharge(Protocol):
    """One paid question's charge (ADR-0120), in whole nanodollars. `open`
    commits the question's daily count, a paused service's check and its
    worst case (None without a usable price) just before it is sent, or
    raises and nothing is sent. Then exactly one of `settle`, with the
    reported cost or None when the service confirmed none, or `release`,
    when nothing was charged; neither raises, and each acts once."""

    def open(self, worst_case: int | None) -> None: ...

    def settle(self, cost: int | None) -> None: ...

    def release(self) -> None: ...


class ReviewerRunner(Protocol):
    """One dispatched question; `sent` runs once it has gone to the engine,
    never for a lookup before it or a question that could not be sent."""

    def __call__(
        self,
        profile: bytes,
        instruction: bytes,
        packet: bytes,
        schema: bytes,
        images: tuple[tuple[str, str, bytes], ...],
        /,
        *,
        sent: Callable[[], object] | None = None,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class ReviewerDispatch:
    access_revision: int
    engine: ReviewerEngine
    model: str
    profile: bytes
    runner: ReviewerRunner
    close: Callable[[], None] = lambda: None
    # Counts the question for the upgrade notice when it is sent (#2189);
    # a caller passes it as the runner's `sent` only for a first question.
    count: Callable[[], None] = lambda: None

    def __post_init__(self) -> None:
        if type(self.access_revision) is not int or self.access_revision < 1:
            raise ValueError("invalid reviewer access revision")
        if self.engine == "openrouter":
            OpenRouterTaskSelection(engine="openrouter", model=self.model)
        elif self.engine not in {"anthropic", "openai"} or (
            model_entry(self.engine, self.model) is None
        ):
            raise ValueError("invalid reviewer engine")
        if type(self.profile) is not bytes or not self.profile:
            raise ValueError("invalid reviewer profile")


__all__ = [
    "CREDIT_REFUSALS",
    "OpenRouterAccountStatus",
    "OpenRouterFailure",
    "OpenRouterPublicFailure",
    "OpenRouterReviewerError",
    "LAB_OUTPUT_TOKENS",
    "QuestionCharge",
    "ReviewerDispatch",
    "ReviewerRunner",
    "ReviewerStatus",
    "ReviewerStatusReason",
    "description_reviewer_identity",
    "earlier_reviewers",
    "lab_profile",
    "openrouter_profile",
    "openrouter_cover_profile",
    "openrouter_taste_judge_profile",
    "openrouter_taste_profile",
]
