"""What a reviewer question costs (ADR-0120 decisions 6 to 9): worked by hand
from the family table and a catalogue entry, in whole nanodollars."""

from __future__ import annotations

import io
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from PIL import Image

from mechanical_librarian.application.reviewer_model_families import (
    family_entry,
    model_families,
)
from mechanical_librarian.application.reviewer_spending import (
    MAX_QUESTION_COST,
    PROMPT_ALLOWANCE,
    CataloguePrices,
    LabUsage,
    catalogue_prices,
    image_tokens,
    lab_cost,
    lab_worst_case,
    max_price,
    nanodollars,
    openrouter_image_tokens,
    openrouter_worst_case,
    prompt_bytes,
)


def _png(width: int, height: int) -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (width, height)).save(output, "PNG")
    return output.getvalue()


def test_amounts_round_up_to_whole_nanodollars() -> None:
    assert nanodollars(Decimal("0.0000000001")) == 1
    assert nanodollars(Decimal("0.000000001")) == 1
    assert nanodollars(Decimal("1")) == 1_000_000_000
    assert nanodollars(Decimal(0)) == 0


def test_the_table_prices_stored_input_at_a_quarter_more() -> None:
    stored = {
        entry.family: (
            entry.prices.stored_input,
            None if entry.long_prompt is None else entry.long_prompt.stored_input,
        )
        for entry in model_families().families
    }
    assert stored == {
        "claude_haiku": ("0.125", "0.625"),
        "claude_sonnet": ("2.50", None),
        "claude_opus": ("5", None),
        "gpt_luna": ("0.125", "0.25"),
        "gpt_terra": ("1.25", "2.50"),
        "gpt_sol": ("2.50", "5"),
    }
    for entry in model_families().families:
        for prices in (entry.prices, entry.long_prompt):
            if prices is not None:
                assert Decimal(prices.stored_input) == Decimal(prices.input) * Decimal(
                    "1.25"
                )


def test_a_lab_reply_costs_its_tokens_at_the_table_prices() -> None:
    sonnet = family_entry("claude_sonnet")
    usage = LabUsage(input=1_000, cached=200, stored=100, output=500, regional=False)
    # 1,000 x $2 + 200 x $0.10 + 100 x $2.50 + 500 x $10, per million.
    assert lab_cost(sonnet, usage) == 7_270_000
    regional = LabUsage(1_000, 200, 100, 500, regional=True)
    assert lab_cost(sonnet, regional) == 7_997_000


def test_the_long_tier_applies_only_above_its_threshold() -> None:
    haiku = family_entry("claude_haiku")
    # Exactly 100,000 prompt tokens is the standard tier.
    assert lab_cost(haiku, LabUsage(100_000, 0, 0, 10, False)) == 10_005_000
    # 100,001: every token at the long prices.
    assert lab_cost(haiku, LabUsage(100_000, 1, 0, 10, False)) == 50_025_050


def test_an_unverified_threshold_reports_no_cost_when_it_may_apply() -> None:
    luna = family_entry("gpt_luna")
    assert luna.long_prompt is not None
    unverified = luna.model_copy(
        update={
            "long_prompt": luna.long_prompt.model_copy(
                update={"above_prompt_tokens": None}
            )
        }
    )
    assert lab_cost(unverified, LabUsage(10, 0, 0, 10, False)) is None
    # Its worst case takes the long prices.
    assert lab_worst_case(unverified, 0, 0, 0) == nanodollars(
        Decimal(2_048) * Decimal("0.25") / 1_000_000 * Decimal("1.1")
    )


def test_a_lab_worst_case_takes_the_dearest_prices_in_one_region() -> None:
    sonnet = family_entry("claude_sonnet")
    # (1,000 + 2,048) x $2.50 stored + 8,192 x $10, x 1.1.
    assert lab_worst_case(sonnet, 1_000, 0, 8_192) == 98_494_000
    haiku = family_entry("claude_haiku")
    # 100,001 tokens pass the threshold: $0.625 stored, $2.50 out, x 1.1.
    assert lab_worst_case(haiku, 100_001 - 2_048, 0, 100) == 69_025_688


def test_the_byte_rule_counts_text_and_compact_schema() -> None:
    assert prompt_bytes("ab", {"a": [1, 2]}) == 2 + len('{"a":[1,2]}')
    assert prompt_bytes("é", {"t": "é"}) == 2 + len('{"t":"é"}'.encode())


def test_image_tokens_follow_the_table_rule() -> None:
    tiles = family_entry("claude_sonnet").image_tokens
    assert image_tokens(tiles, _png(280, 420)) == 10 * 15
    # The long edge is scaled to 2,576 first.
    assert image_tokens(tiles, _png(5_152, 2_576)) == 92 * 46
    # Capped at the rule's most, and so is a size that cannot be read.
    assert image_tokens(tiles, _png(3_000, 3_000)) == 4_784
    assert image_tokens(tiles, b"not an image") == 4_784
    assert image_tokens(family_entry("gpt_luna").image_tokens, b"") == 3_000


def test_openrouter_images_take_the_family_rule_or_ten_thousand() -> None:
    png = _png(280, 420)
    assert openrouter_image_tokens("anthropic/claude-sonnet-5.5", png) == 150
    assert openrouter_image_tokens("openai/gpt-6.1-terra:beta", png) == 3_000
    assert openrouter_image_tokens("openai/gpt-6-luna", png) == 3_000
    assert openrouter_image_tokens("google/gemini-x", png) == 10_000
    assert openrouter_image_tokens("anthropic/claude-sonnet-4.5", png) == 10_000


_PRICING = {
    "prompt": "0.000002",
    "completion": "0.00001",
    "input_cache_write": "0.0000025",
    "input_cache_read": "0.0000002",
    "internal_reasoning": "0.00001",
    "request": "0.001",
    "image": "0.0048",
    "web_search": "not read",
    "overrides": [
        {
            "min_prompt_tokens": 200_000,
            "utc_days": [0, 6],
            "prompt": "0.000004",
            "completion": "0.000015",
        }
    ],
}


def test_openrouter_prices_double_the_dearest_of_every_band() -> None:
    prices = catalogue_prices(_PRICING)
    assert prices == CataloguePrices(
        prompt=Decimal("0.000008"),
        completion=Decimal("0.000030"),
        request=Decimal("0.002"),
        image=Decimal("0.0096"),
    )
    assert prices is not None
    # (1,000 + 2,048 + 2 x 3,000) x $0.000008 + 512 x $0.00003
    # + $0.002 + 2 x $0.0096.
    assert openrouter_worst_case(prices, 1_000, 6_000, 2, 512) == 108_944_000
    assert max_price(prices) == {
        "prompt": 8.0,
        "completion": 30.0,
        "request": 0.002,
        "image": 0.0096,
    }
    plain = catalogue_prices({"prompt": "0.000001", "completion": "0.000002"})
    assert plain is not None and max_price(plain) == {"prompt": 2.0, "completion": 4.0}
    # The allowance alone: 2,048 x $0.000002.
    assert openrouter_worst_case(plain, 0, 0, 0, 0) == 4_096_000


def test_a_worst_case_above_the_most_a_question_costs_is_no_usable_price() -> None:
    """At the bound a worst case stands; a nanodollar past it is none, so a
    hostile catalogue entry can open nothing a month's total cannot hold."""
    # 4,000 prompt tokens, the allowance among them, at $0.25: $1,000.
    exact = CataloguePrices(Decimal("0.25"), Decimal(0), None, None)
    assert openrouter_worst_case(exact, 4_000 - PROMPT_ALLOWANCE, 0, 0, 0) == (
        MAX_QUESTION_COST
    )
    over = CataloguePrices(Decimal("0.25"), Decimal(0), Decimal("0.000000001"), None)
    assert openrouter_worst_case(over, 4_000 - PROMPT_ALLOWANCE, 0, 0, 0) is None
    dearest = catalogue_prices({"prompt": "1000000", "completion": "1000000"})
    assert dearest is not None
    assert openrouter_worst_case(dearest, 0, 0, 0, 0) is None


@pytest.mark.parametrize(
    "pricing",
    [
        None,
        [],
        {"completion": "0.00001"},
        {"prompt": "0.000002"},
        {"prompt": 0.000002, "completion": "0.00001"},
        {"prompt": "-1", "completion": "0.00001"},
        {"prompt": "NaN", "completion": "0.00001"},
        {"prompt": "Infinity", "completion": "0.00001"},
        {"prompt": "1000001", "completion": "0.00001"},
        {"prompt": "abc", "completion": "0.00001"},
        {"prompt": "", "completion": "0.00001"},
        {"prompt": "0.1", "completion": "0.1", "image": None},
        {"prompt": "0.1", "completion": "0.1", "input_cache_read": True},
        {"prompt": "0.1", "completion": "0.1", "overrides": {}},
        {"prompt": "0.1", "completion": "0.1", "overrides": ["band"]},
        {"prompt": "0.1", "completion": "0.1", "overrides": [{"prompt": 1}]},
    ],
)
def test_a_malformed_price_or_band_is_no_usable_price(pricing: object) -> None:
    assert catalogue_prices(pricing) is None


_LAB_FAMILIES = [entry.family for entry in model_families().families]


@given(
    family=st.sampled_from(_LAB_FAMILIES),
    prompt=st.integers(0, 400_000),
    images=st.integers(0, 100_000),
    output=st.integers(0, 8_192),
    split=st.tuples(
        st.floats(0, 1, allow_nan=False),
        st.floats(0, 1, allow_nan=False),
        st.floats(0, 1, allow_nan=False),
    ),
    used=st.integers(0, 8_192),
    regional=st.booleans(),
)
def test_a_lab_worst_case_bounds_every_reply_within_the_byte_rule(
    family, prompt, images, output, split, used, regional
) -> None:
    entry = family_entry(family)
    tokens = prompt + 2_048 + images
    # Any split of at most the bound's prompt tokens, and any output up to
    # the ceiling.
    cached = int(tokens * split[0])
    stored = int((tokens - cached) * split[1])
    ordinary = int((tokens - cached - stored) * split[2])
    usage = LabUsage(ordinary, cached, stored, min(used, output), regional)
    cost = lab_cost(entry, usage)
    assert cost is None or cost <= lab_worst_case(entry, prompt, images, output)
