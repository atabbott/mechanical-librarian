"""What a reviewer question costs, in whole billionths of a US dollar (ADR-0120).

Pure arithmetic over the family table and a catalogue entry's prices: no
transport and no store. Amounts are worked out in `Decimal` and rounded up to
whole nanodollars once, at the end; no float is ever multiplied.
"""

from __future__ import annotations

import io
import json
import math
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Final

from PIL import Image

from mechanical_librarian.application.reviewer_model_families import (
    LongTablePrices,
    ModelFamilyEntry,
    TablePrices,
    TileImageTokens,
    UnknownImageTokens,
    model_families,
)

_NANODOLLARS: Final = Decimal(1_000_000_000)
_MILLION: Final = Decimal(1_000_000)
# Prompt tokens a worst case allows beside one for each byte of text and
# schema: a lab's own framing of the request.
PROMPT_ALLOWANCE: Final = 2_048
# Every token of a request a lab processes in one region costs a tenth more.
_REGIONAL: Final = Decimal("1.1")
# Tokens an image may take where the table's rule is not verified: OpenAI's
# most for the closest documented models.
UNKNOWN_IMAGE_TOKENS: Final = 3_000
# Tokens an image of an OpenRouter model outside the table may take, above
# the 8,500 that is the most found documented.
OTHER_IMAGE_TOKENS: Final = 10_000
# A reported cost above this many worst cases is no report.
REPORT_CEILING: Final = 10
# No question costs more, in nanodollars ($1,000): above it a worst case is no
# usable price and a reported cost no report, so a month's total stays whole.
# 31 days x 50,000 questions (a daily limit's most) x 10**12 = 1.55e18 < 2**63.
MAX_QUESTION_COST: Final = 10**12
# The most a catalogue lists for one token, request or image, in dollars.
_MAX_CATALOGUE_PRICE: Final = Decimal(1_000_000)


def nanodollars(dollars: Decimal) -> int:
    """`dollars` as whole nanodollars, rounded up."""
    return int((dollars * _NANODOLLARS).to_integral_value(rounding=ROUND_CEILING))


def prompt_bytes(text: str, schema: object) -> int:
    """The bytes a worst case counts one token each: the text, and the schema
    as compact JSON."""
    rendered = json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    return len(text.encode("utf-8")) + len(rendered.encode("utf-8"))


def _image_size(payload: bytes) -> tuple[int, int] | None:
    """An image's pixel size from its header; the picture is never decoded."""
    try:
        with Image.open(io.BytesIO(payload)) as image:
            width, height = image.size
    except Exception:  # noqa: BLE001 - an unreadable size takes the rule's most
        return None
    return (width, height) if width > 0 and height > 0 else None


def image_tokens(rule: TileImageTokens | UnknownImageTokens, payload: bytes) -> int:
    """The most tokens one image may take under the table's rule."""
    if isinstance(rule, UnknownImageTokens):
        return UNKNOWN_IMAGE_TOKENS
    size = _image_size(payload)
    if size is None:
        return rule.max_tokens
    width, height = size
    longest = max(width, height)
    if longest > rule.max_long_edge_px:
        width = -(-width * rule.max_long_edge_px // longest)
        height = -(-height * rule.max_long_edge_px // longest)
    tiles = math.ceil(width / rule.tile_px) * math.ceil(height / rule.tile_px)
    return min(tiles, rule.max_tokens)


@dataclass(frozen=True, slots=True)
class LabUsage:
    """The tokens a lab's reply reports: ordinary input, input read from its
    cache, input stored in it, and output; and whether it says the request
    was processed in one region."""

    input: int
    cached: int
    stored: int
    output: int
    regional: bool


def lab_cost(entry: ModelFamilyEntry, usage: LabUsage) -> int | None:
    """The reported tokens at the table's prices; None when the long-prompt
    tier may apply and its threshold is not verified."""
    prices: TablePrices | LongTablePrices = entry.prices
    tier = entry.long_prompt
    prompt = usage.input + usage.cached + usage.stored
    if tier is not None and (
        tier.above_prompt_tokens is None or prompt > tier.above_prompt_tokens
    ):
        if tier.above_prompt_tokens is None:
            return None
        prices = tier
    cost = (
        usage.input * Decimal(prices.input)
        + usage.cached * Decimal(prices.cached_input)
        + usage.stored * Decimal(prices.stored_input)
        + usage.output * Decimal(prices.output)
    ) / _MILLION
    return nanodollars(cost * _REGIONAL if usage.regional else cost)


def lab_worst_case(
    entry: ModelFamilyEntry, prompt: int, images: int, output: int
) -> int:
    """The most a lab question may cost: `prompt` bytes and `images` tokens
    at the dearest input price, with the allowance, and `output` tokens, all
    in one region."""
    tokens = prompt + PROMPT_ALLOWANCE + images
    prices: TablePrices | LongTablePrices = entry.prices
    tier = entry.long_prompt
    if tier is not None and (
        tier.above_prompt_tokens is None or tokens > tier.above_prompt_tokens
    ):
        prices = tier
    dearest = max(
        Decimal(prices.input),
        Decimal(prices.cached_input),
        Decimal(prices.stored_input),
    )
    cost = (tokens * dearest + output * Decimal(prices.output)) / _MILLION
    return nanodollars(cost * _REGIONAL)


@dataclass(frozen=True, slots=True)
class CataloguePrices:
    """Twice the dearest price an OpenRouter catalogue entry lists for each
    kind of charge, every band included, in dollars: a prompt token, an
    output token, a request and an image."""

    prompt: Decimal
    completion: Decimal
    request: Decimal | None
    image: Decimal | None


def catalogue_price(value: object) -> Decimal | None:
    """One listed price, in dollars; None when it is not a decimal string of
    at most 40 characters from 0 to $1,000,000."""
    if type(value) is not str or not 1 <= len(value) <= 40:
        return None
    try:
        price = Decimal(value)
    except InvalidOperation:
        return None
    return price if price.is_finite() and 0 <= price <= _MAX_CATALOGUE_PRICE else None


def _price_kind(key: str) -> str | None:
    if key == "prompt" or key.startswith("input_cache"):
        return "prompt"
    if key in {"completion", "internal_reasoning"}:
        return "completion"
    return key if key in {"request", "image"} else None


def catalogue_prices(pricing: object) -> CataloguePrices | None:
    """The doubled dearest prices of an entry's `pricing`, its `overrides`
    bands included; None when the prompt or output price is missing, or any
    price or band it lists is malformed."""
    if type(pricing) is not dict:
        return None
    bands: list[object] = [pricing]
    if "overrides" in pricing:
        overrides = pricing["overrides"]
        if type(overrides) is not list:
            return None
        bands.extend(overrides)
    found: dict[str, list[Decimal]] = {}
    for band in bands:
        if type(band) is not dict:
            return None
        for key, value in band.items():
            kind = _price_kind(key)
            if kind is None:
                continue
            price = catalogue_price(value)
            if price is None:
                return None
            found.setdefault(kind, []).append(price)
    if "prompt" not in pricing or "completion" not in pricing:
        return None

    def doubled(kind: str) -> Decimal | None:
        return 2 * max(found[kind]) if kind in found else None

    prompt, completion = doubled("prompt"), doubled("completion")
    assert prompt is not None and completion is not None
    return CataloguePrices(prompt, completion, doubled("request"), doubled("image"))


def openrouter_worst_case(
    prices: CataloguePrices, prompt: int, image_tokens: int, images: int, output: int
) -> int | None:
    """The most an OpenRouter question may cost at the doubled prices:
    `prompt` bytes, `images` images taking `image_tokens` together, and
    `output` tokens; None, no usable price, above `MAX_QUESTION_COST`."""
    cost = (prompt + PROMPT_ALLOWANCE + image_tokens) * prices.prompt
    cost += output * prices.completion
    if prices.request is not None:
        cost += prices.request
    if prices.image is not None:
        cost += images * prices.image
    worst_case = nanodollars(cost)
    return worst_case if worst_case <= MAX_QUESTION_COST else None


def max_price(prices: CataloguePrices) -> dict[str, object]:
    """OpenRouter's price ceiling at the same doubled prices: per million
    tokens for the prompt and output, per request and image as listed."""
    ceiling: dict[str, object] = {
        "prompt": float(prices.prompt * _MILLION),
        "completion": float(prices.completion * _MILLION),
    }
    if prices.request is not None:
        ceiling["request"] = float(prices.request)
    if prices.image is not None:
        ceiling["image"] = float(prices.image)
    return ceiling


def openrouter_image_tokens(model: str, payload: bytes) -> int:
    """The most tokens one image may take on an OpenRouter model: the rule of
    the table family it is, else 10,000."""
    vendor, _, name = model.partition("/")
    name = name.split(":", 1)[0].replace(".", "-")
    for entry in model_families().families:
        if entry.engine == vendor and entry.model.replace(".", "-") == name:
            return image_tokens(entry.image_tokens, payload)
    return OTHER_IMAGE_TOKENS


__all__ = [
    "MAX_QUESTION_COST",
    "PROMPT_ALLOWANCE",
    "REPORT_CEILING",
    "CataloguePrices",
    "LabUsage",
    "catalogue_price",
    "catalogue_prices",
    "image_tokens",
    "lab_cost",
    "lab_worst_case",
    "max_price",
    "nanodollars",
    "openrouter_image_tokens",
    "openrouter_worst_case",
    "prompt_bytes",
]
