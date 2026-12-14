"""Closed owner-managed reviewer access: one engine per task (ADR-0109)."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Annotated, Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    field_validator,
    model_validator,
)

ReviewerAccessSchemaVersion = Literal["reviewer-access-v7"]
REVIEWER_ACCESS_SCHEMA: Final[ReviewerAccessSchemaVersion] = "reviewer-access-v7"

ReviewerTask = Literal[
    "cover_observation", "description_rewrite", "cover_taste_build", "cover_taste_judge"
]
ReviewerEngine = Literal["anthropic", "openai", "openrouter"]
LabEngine = Literal["anthropic", "openai"]
# A lab plus a named tier; the pinned family table resolves each to its
# current model ID (ADR-0109 s2).
AnthropicFamily = Literal["claude_haiku", "claude_sonnet", "claude_opus"]
OpenAIFamily = Literal["gpt_luna", "gpt_terra", "gpt_sol"]
ModelFamily = Literal[AnthropicFamily, OpenAIFamily]
_OPENROUTER_MODEL_ID = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}/"
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,190}"
    r"(?::[A-Za-z0-9][A-Za-z0-9._-]{0,31})?$"
)
OpenRouterModelId = Annotated[
    StrictStr,
    Field(min_length=3, max_length=256, pattern=_OPENROUTER_MODEL_ID.pattern),
]


class ReviewerAccessError(ValueError):
    """Fixed refusal for an invalid reviewer-access document."""


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class OpenRouterTaskSelection(_Closed):
    engine: Literal["openrouter"]
    model: OpenRouterModelId


class AnthropicTaskSelection(_Closed):
    engine: Literal["anthropic"]
    family: AnthropicFamily


class OpenAITaskSelection(_Closed):
    engine: Literal["openai"]
    family: OpenAIFamily


LabTaskSelection = AnthropicTaskSelection | OpenAITaskSelection
ReviewerTaskSelection = Annotated[
    AnthropicTaskSelection | OpenAITaskSelection | OpenRouterTaskSelection,
    Field(discriminator="engine"),
]


class DescriptionModelMetadata(_Closed):
    model: OpenRouterModelId
    observed_at: Annotated[StrictInt, Field(ge=0)]
    prompt_price: Annotated[StrictStr, Field(min_length=1, max_length=40)]
    completion_price: Annotated[StrictStr, Field(min_length=1, max_length=40)]
    request_price: Annotated[StrictStr, Field(min_length=1, max_length=40)] | None
    text_input: Literal[True] = True
    text_output: Literal[True] = True
    structured_outputs: Literal[True] = True

    @field_validator("prompt_price", "completion_price")
    @classmethod
    def bounded_price(cls, value: str) -> str:
        try:
            price = Decimal(value)
        except InvalidOperation as error:
            raise ValueError("invalid model price") from error
        if not price.is_finite() or not 0 <= price <= 1_000_000:
            raise ValueError("invalid model price")
        return value

    @field_validator("request_price")
    @classmethod
    def bounded_request_price(cls, value: str | None) -> str | None:
        return None if value is None else cls.bounded_price(value)


class CoverModelMetadata(_Closed):
    """Observed catalogue prices for exactly the saved cover model."""

    model: OpenRouterModelId
    observed_at: Annotated[StrictInt, Field(ge=0)]
    prompt_price: Annotated[StrictStr, Field(min_length=1, max_length=40)] | None
    completion_price: Annotated[StrictStr, Field(min_length=1, max_length=40)] | None
    image_price: Annotated[StrictStr, Field(min_length=1, max_length=40)] | None
    request_price: Annotated[StrictStr, Field(min_length=1, max_length=40)] | None

    @field_validator("prompt_price", "completion_price", "image_price", "request_price")
    @classmethod
    def bounded_price(cls, value: str | None) -> str | None:
        return None if value is None else DescriptionModelMetadata.bounded_price(value)


class ReviewerAccessDocument(_Closed):
    """The task-scoped exact-current application authority for reviewer access."""

    schema_version: ReviewerAccessSchemaVersion
    revision: Annotated[StrictInt, Field(ge=1)]
    cover_observation: ReviewerTaskSelection | None = None
    description_rewrite: ReviewerTaskSelection | None = None
    description_metadata: DescriptionModelMetadata | None = None
    cover_metadata: CoverModelMetadata | None = None
    cover_taste_build: ReviewerTaskSelection | None = None
    taste_metadata: CoverModelMetadata | None = None
    cover_taste_judge: ReviewerTaskSelection | None = None
    judge_metadata: CoverModelMetadata | None = None

    @model_validator(mode="after")
    def bound_cover_prices(self) -> ReviewerAccessDocument:
        if self.cover_metadata is not None and (
            not isinstance(self.cover_observation, OpenRouterTaskSelection)
            or self.cover_metadata.model != self.cover_observation.model
        ):
            raise ValueError("cover prices do not match selection")
        if self.taste_metadata is not None and (
            not isinstance(self.cover_taste_build, OpenRouterTaskSelection)
            or self.taste_metadata.model != self.cover_taste_build.model
        ):
            raise ValueError("taste prices do not match selection")
        if self.judge_metadata is not None and (
            not isinstance(self.cover_taste_judge, OpenRouterTaskSelection)
            or self.judge_metadata.model != self.cover_taste_judge.model
        ):
            raise ValueError("judge prices do not match selection")
        return self


__all__ = [
    "AnthropicFamily",
    "AnthropicTaskSelection",
    "LabEngine",
    "LabTaskSelection",
    "ModelFamily",
    "OpenAIFamily",
    "OpenAITaskSelection",
    "OpenRouterTaskSelection",
    "OpenRouterModelId",
    "ReviewerAccessDocument",
    "ReviewerAccessError",
    "ReviewerEngine",
    "ReviewerTask",
    "ReviewerTaskSelection",
]
