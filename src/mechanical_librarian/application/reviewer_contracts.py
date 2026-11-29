"""Engine-neutral reviewer access contracts owned above provider adapters."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from mechanical_librarian.application.contained_reviewer_contract import canonical_json
from mechanical_librarian.application.cover_observation import Reviewer
from mechanical_librarian.domain.reviewer_access import OpenRouterTaskSelection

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
]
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


@dataclass(frozen=True, slots=True)
class ReviewerDispatch:
    access_revision: int
    engine: Literal["openrouter"]
    model: str
    profile: bytes
    runner: Reviewer
    close: Callable[[], None] = lambda: None

    def __post_init__(self) -> None:
        if type(self.access_revision) is not int or self.access_revision < 1:
            raise ValueError("invalid reviewer access revision")
        if self.engine != "openrouter":
            raise ValueError("invalid reviewer engine")
        OpenRouterTaskSelection(engine="openrouter", model=self.model)
        if type(self.profile) is not bytes or not self.profile:
            raise ValueError("invalid reviewer profile")


__all__ = [
    "OpenRouterAccountStatus",
    "OpenRouterFailure",
    "OpenRouterPublicFailure",
    "OpenRouterReviewerError",
    "ReviewerDispatch",
    "ReviewerStatus",
    "ReviewerStatusReason",
    "openrouter_profile",
    "openrouter_cover_profile",
    "openrouter_taste_judge_profile",
    "openrouter_taste_profile",
]
