"""The pinned family table (ADR-0109 s2): exactly the six families, each
under its lab, with prices, an image-token rule and the adapter's pins."""

from __future__ import annotations

import json
from decimal import Decimal
from importlib.resources import files
from typing import Any

import pytest
from pydantic import ValidationError

from mechanical_librarian.application import reviewer_model_families as module
from mechanical_librarian.application.reviewer_contracts import (
    LAB_OUTPUT_TOKENS,
    earlier_reviewers,
    lab_profile,
)
from mechanical_librarian.application.reviewer_model_families import (
    FAMILY_ENGINES,
    REVIEWER_MODEL_FAMILIES_SCHEMA,
    ReviewerModelFamilies,
    family_entry,
    model_entry,
    model_families,
)


def _table() -> dict[str, Any]:
    return json.loads(
        files("mechanical_librarian")
        .joinpath(f"resources/{REVIEWER_MODEL_FAMILIES_SCHEMA}.json")
        .read_bytes()
    )


def test_the_table_pins_each_family_to_one_model_and_posture() -> None:
    table = model_families()
    assert table.schema_version == REVIEWER_MODEL_FAMILIES_SCHEMA
    assert [
        (entry.family, entry.engine, entry.model, entry.effort, entry.thinking)
        for entry in table.families
    ] == [
        ("claude_haiku", "anthropic", "claude-haiku-5-5", "low", "disabled"),
        ("claude_sonnet", "anthropic", "claude-sonnet-5-5", "low", "between_tools"),
        ("claude_opus", "anthropic", "claude-opus-5-5", "low", "omitted"),
        ("gpt_luna", "openai", "gpt-6-luna", "none", None),
        ("gpt_terra", "openai", "gpt-6.1-terra", "none", None),
        ("gpt_sol", "openai", "gpt-6.2-sol", "low", None),
    ]
    for entry in table.families:
        prices = entry.prices
        assert Decimal(prices.cached_input) <= Decimal(prices.input)
        assert Decimal(prices.input) < Decimal(prices.output)
        # Anthropic's image rule is known; OpenAI's is not verified.
        assert entry.image_tokens.kind == (
            "tiles" if entry.engine == "anthropic" else "unknown"
        )
    # Each long-prompt threshold is the one the lab's pricing page states.
    assert [
        None if entry.long_prompt is None else entry.long_prompt.above_prompt_tokens
        for entry in table.families
    ] == [100_000, None, None, 272_000, 272_000, 272_000]


def test_every_family_carries_the_one_day_its_prices_were_checked() -> None:
    """Settings says one date for Claude and GPT, so every entry carries the
    same day (ADR-0120 decision 7)."""
    assert {entry.prices_checked for entry in model_families().families} == {
        "2026-12-27"
    }


def test_lookups_resolve_only_the_tables_own_pairs() -> None:
    for family, engine in FAMILY_ENGINES.items():
        entry = family_entry(family)
        assert entry.engine == engine
        assert model_entry(engine, entry.model) == entry
    assert model_entry("anthropic", "gpt-6-luna") is None
    assert model_entry("openai", "claude-opus-5-5") is None
    assert model_entry("openai", "gpt-6-luna-latest") is None


def test_the_table_is_read_once_lazily_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    model_families.cache_clear()
    try:
        assert model_families() is model_families()
        monkeypatch.setattr(module, "_MAX_TABLE_BYTES", 16)
        model_families.cache_clear()
        with pytest.raises(ValueError, match="oversized"):
            model_families()
    finally:
        monkeypatch.undo()
        model_families.cache_clear()
    assert len(model_families().families) == 6


def test_an_earlier_model_is_found_with_the_profile_it_was_asked_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving a family to a newer model lists the old one, whose profile is
    byte for byte what its kept answers' keys were made from (#2973)."""
    old = {
        task: lab_profile("anthropic", "claude-sonnet-5-5", task)
        for task in LAB_OUTPUT_TOKENS
    }
    for task in LAB_OUTPUT_TOKENS:
        assert earlier_reviewers(task, "anthropic", "claude-sonnet-5-5") == ()
    table = _table()
    entry = table["families"][1]
    entry["earlier"] = [
        {name: entry[name] for name in ("model", "effort", "thinking")},
        {"model": "claude-sonnet-5", "effort": "low", "thinking": "disabled"},
    ]
    entry.update(model="claude-sonnet-6", thinking="omitted")
    moved = ReviewerModelFamilies.model_validate_json(json.dumps(table))
    monkeypatch.setattr(module, "model_families", lambda: moved)
    for task, profile in old.items():
        newest, oldest = earlier_reviewers(task, "anthropic", "claude-sonnet-6")
        assert newest == ("claude-sonnet-5-5", profile)
        assert oldest[0] == "claude-sonnet-5" and oldest[1] != profile
        # Another family, the replaced model itself and an OpenRouter model,
        # which is the owner's own choice, list nothing.
        assert earlier_reviewers(task, "anthropic", "claude-opus-5-5") == ()
        assert earlier_reviewers(task, "anthropic", "claude-sonnet-5-5") == ()
        assert earlier_reviewers(task, "openrouter", "claude-sonnet-6") == ()


def _with(change: Any) -> dict[str, Any]:
    table = _table()
    change(table)
    return table


@pytest.mark.parametrize(
    "change",
    (
        lambda t: t["families"].pop(),
        lambda t: t["families"].reverse(),
        lambda t: t["families"][0].update(engine="openai"),
        lambda t: t["families"][3].update(thinking="disabled"),
        lambda t: t["families"][0].update(thinking=None),
        lambda t: t["families"][0].update(effort="none"),
        lambda t: t["families"][1].update(model=t["families"][0]["model"]),
        lambda t: t["families"][0].update(model="Claude Haiku"),
        lambda t: t["families"][0]["prices"].update(input="-1"),
        lambda t: t["families"][0]["prices"].update(input="NaN"),
        lambda t: t["families"][0]["prices"].update(input=1),
        lambda t: t["families"][0]["image_tokens"].update(kind="pixels"),
        lambda t: t["families"][0].update(prices_checked="2026-13-01"),
        lambda t: t["families"][0].update(prices_checked="27 December 2026"),
        lambda t: t["families"][0].pop("prices_checked"),
        lambda t: t["families"][0].update(base_url="https://example.test"),
        lambda t: t["families"][0].update(earlier=[{"model": "claude-haiku-5"}]),
        lambda t: t.update(schema_version="reviewer-model-families-v0"),
    ),
)
def test_any_other_table_is_refused(change: Any) -> None:
    with pytest.raises(ValidationError):
        ReviewerModelFamilies.model_validate_json(json.dumps(_with(change)))
