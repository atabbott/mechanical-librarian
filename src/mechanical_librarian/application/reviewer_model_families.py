"""The pinned reviewer model family table (ADR-0109 s2).

Each release ships `reviewer-model-families-v1`: for every family of the two
labs, its exact current model ID, its standard prices per million tokens (input
stored for reuse included), the day they were last checked, and its
image-token rule, plus the effort and thinking pins its adapter sends. A
family resolves to its model ID at dispatch; nothing else names a lab model.
The table is read lazily, bounded and closed: exactly the six families, each
under its own lab.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from importlib.resources import files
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

from mechanical_librarian.domain.reviewer_access import (
    LabEngine,
    ModelFamily,
    ReviewerTaskSelection,
)

ReviewerModelFamiliesSchemaVersion = Literal["reviewer-model-families-v1"]
REVIEWER_MODEL_FAMILIES_SCHEMA: Final[ReviewerModelFamiliesSchemaVersion] = (
    "reviewer-model-families-v1"
)
_MAX_TABLE_BYTES = 65_536
# Each family in table order, with the lab it belongs to.
FAMILY_ENGINES: Final[dict[ModelFamily, LabEngine]] = {
    "claude_haiku": "anthropic",
    "claude_sonnet": "anthropic",
    "claude_opus": "anthropic",
    "gpt_luna": "openai",
    "gpt_terra": "openai",
    "gpt_sol": "openai",
}
# A lab model ID as both labs spell them, e.g. claude-sonnet-5-5 or gpt-6.1-terra.
LabModelId = Annotated[
    StrictStr, Field(min_length=3, max_length=64, pattern=r"^[a-z0-9][a-z0-9.-]*$")
]
Price = Annotated[StrictStr, Field(min_length=1, max_length=16)]


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def _price(value: str) -> str:
    try:
        price = Decimal(value)
    except InvalidOperation as error:
        raise ValueError("invalid family price") from error
    if not price.is_finite() or not 0 <= price <= 1_000:
        raise ValueError("invalid family price")
    return value


class FamilyPrices(_Closed):
    """US dollars per million tokens."""

    input: Price
    cached_input: Price
    output: Price

    _prices = field_validator("input", "cached_input", "output")(_price)


class LongPromptPrices(FamilyPrices):
    """The tier a lab bills above a prompt size; `None` when the lab's
    threshold is not verified, so no cost is worked out from it."""

    above_prompt_tokens: Annotated[StrictInt, Field(ge=1, le=10_000_000)] | None


class TablePrices(FamilyPrices):
    """The table's prices: Settings shows `FamilyPrices`, and the cost of a
    question also needs input a lab stores for reuse (ADR-0120)."""

    stored_input: Price

    _stored = field_validator("stored_input")(_price)


class LongTablePrices(LongPromptPrices):
    stored_input: Price

    _stored = field_validator("stored_input")(_price)


class TileImageTokens(_Closed):
    """Tokens per image: one per `tile_px` square, after scaling the long
    edge to at most `max_long_edge_px`, at most `max_tokens`."""

    kind: Literal["tiles"]
    tile_px: Annotated[StrictInt, Field(ge=1, le=1_024)]
    max_long_edge_px: Annotated[StrictInt, Field(ge=1, le=100_000)]
    max_tokens: Annotated[StrictInt, Field(ge=1, le=1_000_000)]


class UnknownImageTokens(_Closed):
    """The lab's image-token rule for this model is not verified."""

    kind: Literal["unknown"]


def _checked(value: str) -> str:
    try:
        date.fromisoformat(value)
    except ValueError as error:
        raise ValueError("invalid price check date") from error
    return value


class EarlierModel(_Closed):
    """What an earlier release ran a family on: its model ID and the pins its
    questions carried. Answers it gave are still found (ADR-0112)."""

    model: LabModelId
    effort: Literal["none", "low"]
    thinking: Literal["disabled", "between_tools", "omitted"] | None


class ModelFamilyEntry(_Closed):
    family: ModelFamily
    engine: LabEngine
    model: LabModelId
    prices: TablePrices
    # The UTC day its prices were last checked against the lab's page
    # (ADR-0120 decision 7), as YYYY-MM-DD.
    prices_checked: Annotated[StrictStr, Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")]
    long_prompt: LongTablePrices | None
    image_tokens: TileImageTokens | UnknownImageTokens = Field(discriminator="kind")
    # The lowest effort the model accepts (ADR-0109 s4).
    effort: Literal["none", "low"]
    # Anthropic only: how thinking is kept to the least the model allows.
    thinking: Literal["disabled", "between_tools", "omitted"] | None
    # Newest first. A release that changes `model`, `effort` or `thinking`
    # adds what it replaces here, so no kept answer is paid for again.
    earlier: tuple[EarlierModel, ...] = ()

    _prices_checked = field_validator("prices_checked")(_checked)

    @model_validator(mode="after")
    def lab_pins(self) -> ModelFamilyEntry:
        if self.engine != FAMILY_ENGINES[self.family] or (
            (self.thinking is None) != (self.engine == "openai")
        ):
            raise ValueError("family does not match its lab")
        if self.engine == "anthropic" and self.effort != "low":
            raise ValueError("family does not match its lab")
        return self


class ReviewerModelFamilies(_Closed):
    schema_version: ReviewerModelFamiliesSchemaVersion
    families: tuple[ModelFamilyEntry, ...]

    @model_validator(mode="after")
    def exactly_the_six(self) -> ReviewerModelFamilies:
        if tuple(entry.family for entry in self.families) != tuple(FAMILY_ENGINES):
            raise ValueError("family table is not the six families")
        if len({entry.model for entry in self.families}) != len(self.families):
            raise ValueError("family table repeats a model")
        return self


@lru_cache(maxsize=1)
def model_families() -> ReviewerModelFamilies:
    """The packaged table, read once and only when first needed."""
    payload = (
        files("mechanical_librarian")
        .joinpath(f"resources/{REVIEWER_MODEL_FAMILIES_SCHEMA}.json")
        .read_bytes()
    )
    if len(payload) > _MAX_TABLE_BYTES:
        raise ValueError("reviewer model family table is oversized")
    return ReviewerModelFamilies.model_validate_json(payload)


def family_entry(family: ModelFamily) -> ModelFamilyEntry:
    return next(entry for entry in model_families().families if entry.family == family)


def selection_model(selection: ReviewerTaskSelection) -> str:
    """The model a saved choice runs: its own OpenRouter model, or the one
    this release pins for its lab family."""
    if selection.engine == "openrouter":
        return selection.model
    return family_entry(selection.family).model


def model_entry(engine: LabEngine, model: str) -> ModelFamilyEntry | None:
    """The family whose current model on `engine` is exactly `model`."""
    return next(
        (
            entry
            for entry in model_families().families
            if entry.engine == engine and entry.model == model
        ),
        None,
    )


__all__ = [
    "FAMILY_ENGINES",
    "REVIEWER_MODEL_FAMILIES_SCHEMA",
    "EarlierModel",
    "ModelFamilyEntry",
    "ReviewerModelFamilies",
    "family_entry",
    "model_entry",
    "model_families",
    "selection_model",
]
