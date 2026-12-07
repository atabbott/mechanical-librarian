from __future__ import annotations

import pytest
from pydantic import ValidationError

from mechanical_librarian.domain.reviewer_access import (
    REVIEWER_ACCESS_SCHEMA,
    AnthropicTaskSelection,
    DescriptionModelMetadata,
    OpenAITaskSelection,
    OpenRouterTaskSelection,
    ReviewerAccessDocument,
)


def test_document_admits_only_two_tasks_and_two_fixed_engines() -> None:
    assert ReviewerAccessDocument.model_validate(
        {
            "schema_version": REVIEWER_ACCESS_SCHEMA,
            "revision": 1,
            "cover_observation": {"engine": "openrouter", "model": "example/vision"},
        }
    ).cover_observation == OpenRouterTaskSelection(
        engine="openrouter", model="example/vision"
    )
    with pytest.raises(ValidationError):
        ReviewerAccessDocument.model_validate(
            {
                "schema_version": REVIEWER_ACCESS_SCHEMA,
                "revision": 1,
                "description_advice": {
                    "engine": "openrouter",
                    "model": "example/vision",
                },
            }
        )
    with pytest.raises(ValidationError):
        ReviewerAccessDocument.model_validate(
            {
                "schema_version": REVIEWER_ACCESS_SCHEMA,
                "revision": 1,
                "cover_observation": {"engine": "other"},
            }
        )


@pytest.mark.parametrize(
    "model",
    (
        " example/vision",
        "example/vision ",
        "example /vision",
        "example/vision model",
        "example/vision\nmodel",
        "example",
        "/vision",
        "example/",
        "example//vision",
        "example/vision:",
        "example/vision:free:extra",
    ),
    ids=lambda value: value.encode("utf-8").hex(),
)
def test_openrouter_selection_rejects_hostile_or_ambiguous_model_ids(
    model: str,
) -> None:
    with pytest.raises(ValidationError):
        OpenRouterTaskSelection(engine="openrouter", model=model)


@pytest.mark.parametrize(
    "model",
    (
        "dots-studio/dots-3-note-preview:free",
        "mistralai/ministral-3b-2512",
        "google/gemma-3-12b-it",
        "mistralai/mistral-small-3.2-24b-instruct",
    ),
)
def test_openrouter_selection_admits_provider_local_model_ids(model: str) -> None:
    assert OpenRouterTaskSelection(engine="openrouter", model=model).model == model


def test_predecessor_reviewer_document_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ReviewerAccessDocument.model_validate_json(
            '{"cover_observation":null,"revision":1,"schema_version":"reviewer-access-v1"}'
        )


def test_frozen_v2_producer_document_is_rejected():
    with pytest.raises(ValidationError):
        ReviewerAccessDocument.model_validate_json(
            '{"cover_observation":null,"description_metadata":null,"description_rewrite":null,"revision":1,"schema_version":"reviewer-access-v2"}'
        )


@pytest.mark.parametrize("model", [None, "example/other"])
def test_cover_prices_reject_absent_or_different_model(model):
    with pytest.raises(ValidationError):
        ReviewerAccessDocument.model_validate(
            {
                "schema_version": REVIEWER_ACCESS_SCHEMA,
                "revision": 1,
                "cover_observation": None
                if model is None
                else {"engine": "openrouter", "model": model},
                "cover_metadata": {
                    "model": "example/vision",
                    "observed_at": 1,
                    "prompt_price": "0",
                    "completion_price": None,
                    "image_price": None,
                    "request_price": None,
                },
            }
        )


_DESCRIPTION_METADATA = {
    "model": "example/text",
    "observed_at": 1,
    "prompt_price": "0.000001",
    "completion_price": "0.000002",
    "request_price": "0",
}
_ABSENT = object()


@pytest.mark.parametrize(
    ("changes", "admitted"),
    [
        ({"request_price": None}, True),
        ({"request_price": "0"}, True),
        ({"request_price": _ABSENT}, False),
        ({"request_price": "-1"}, False),
        ({"request_price": "NaN"}, False),
        ({"request_price": "abc"}, False),
        ({"request_price": "1000001"}, False),
        ({"request_price": ""}, False),
        ({"request_price": 0}, False),
        ({"prompt_price": None}, False),
        ({"completion_price": None}, False),
    ],
    ids=[
        "null_fee",
        "predecessor_fee",
        "absent_key",
        "negative",
        "not_a_number",
        "malformed",
        "over_bound",
        "empty",
        "non_string",
        "missing_prompt",
        "missing_completion",
    ],
)
def test_description_request_price_is_optional_but_bounded(changes, admitted) -> None:
    document = {
        key: value
        for key, value in {**_DESCRIPTION_METADATA, **changes}.items()
        if value is not _ABSENT
    }

    if admitted:
        metadata = DescriptionModelMetadata.model_validate(document)
        assert metadata.request_price == changes["request_price"]
        return
    with pytest.raises(ValidationError):
        DescriptionModelMetadata.model_validate(document)


_TASTE_PRICES = {
    "model": "example/vision",
    "observed_at": 1,
    "prompt_price": "0.000003",
    "completion_price": None,
    "image_price": "0.0048",
    "request_price": None,
}


def test_taste_build_takes_either_engine_with_prices_only_for_openrouter() -> None:
    """The taste profile builder is its own task on either engine (#1372 C1)."""
    document = ReviewerAccessDocument.model_validate(
        {
            "schema_version": REVIEWER_ACCESS_SCHEMA,
            "revision": 1,
            "cover_taste_build": {"engine": "openrouter", "model": "example/vision"},
            "taste_metadata": _TASTE_PRICES,
        }
    )
    assert document.cover_taste_build == OpenRouterTaskSelection(
        engine="openrouter", model="example/vision"
    )
    lab = ReviewerAccessDocument.model_validate(
        {
            "schema_version": REVIEWER_ACCESS_SCHEMA,
            "revision": 1,
            "cover_taste_build": {"engine": "openai", "family": "gpt_sol"},
        }
    )
    assert lab.cover_taste_build == OpenAITaskSelection(
        engine="openai", family="gpt_sol"
    )
    assert lab.taste_metadata is None
    # The judge is a separate task on any engine (#1372 PR 4, A1).
    judge = ReviewerAccessDocument.model_validate(
        {
            "schema_version": REVIEWER_ACCESS_SCHEMA,
            "revision": 1,
            "cover_taste_build": {"engine": "anthropic", "family": "claude_opus"},
            "cover_taste_judge": {"engine": "openrouter", "model": "example/vision"},
            "judge_metadata": _TASTE_PRICES,
        }
    )
    assert judge.cover_taste_judge == OpenRouterTaskSelection(
        engine="openrouter", model="example/vision"
    )
    for refused in (
        {
            "cover_taste_build": {"engine": "openai", "family": "gpt_sol"},
            "taste_metadata": _TASTE_PRICES,
        },
        {"cover_taste_build": {"engine": "codex"}},
        {"cover_taste_build": {"engine": "openai", "model": "gpt-6.2-sol"}},
        {
            "cover_taste_build": {
                "engine": "openrouter",
                "model": "example/vision",
                "x": 1,
            }
        },
        {"taste_metadata": _TASTE_PRICES},
        {
            "cover_taste_build": {"engine": "openrouter", "model": "example/other"},
            "taste_metadata": _TASTE_PRICES,
        },
        # The judge's prices are its own: never the builder's model's.
        {
            "cover_taste_build": {"engine": "openrouter", "model": "example/vision"},
            "cover_taste_judge": {"engine": "anthropic", "family": "claude_haiku"},
            "judge_metadata": _TASTE_PRICES,
        },
        {
            "cover_taste_judge": {"engine": "openrouter", "model": "example/other"},
            "judge_metadata": _TASTE_PRICES,
        },
        {"cover_taste_judge": {"engine": "codex"}},
        {"cover_taste_suggest": {"engine": "openai", "family": "gpt_luna"}},
    ):
        with pytest.raises(ValidationError):
            ReviewerAccessDocument.model_validate(
                {"schema_version": REVIEWER_ACCESS_SCHEMA, "revision": 1, **refused}
            )


def test_frozen_v3_document_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ReviewerAccessDocument.model_validate_json(
            '{"cover_metadata":null,"cover_observation":null,"description_metadata":null,'
            '"description_rewrite":null,"revision":1,"schema_version":"reviewer-access-v3"}'
        )


def test_each_lab_names_only_its_own_families() -> None:
    """A lab task names a family of the table, never a model (ADR-0109 s2)."""
    for engine, families, selection in (
        (
            "anthropic",
            ("claude_haiku", "claude_sonnet", "claude_opus"),
            AnthropicTaskSelection,
        ),
        ("openai", ("gpt_luna", "gpt_terra", "gpt_sol"), OpenAITaskSelection),
    ):
        for family in families:
            document = ReviewerAccessDocument.model_validate(
                {
                    "schema_version": REVIEWER_ACCESS_SCHEMA,
                    "revision": 1,
                    "description_rewrite": {"engine": engine, "family": family},
                }
            )
            assert document.description_rewrite == selection.model_validate(
                {"engine": engine, "family": family}
            )
    for refused in (
        {"engine": "anthropic", "family": "gpt_luna"},
        {"engine": "openai", "family": "claude_haiku"},
        {"engine": "anthropic", "family": "claude_haiku", "model": "claude-haiku-5-5"},
        {"engine": "openai", "model": "gpt-6-luna"},
        {"engine": "anthropic"},
        {"engine": "codex"},
    ):
        with pytest.raises(ValidationError):
            ReviewerAccessDocument.model_validate(
                {
                    "schema_version": REVIEWER_ACCESS_SCHEMA,
                    "revision": 1,
                    "description_rewrite": refused,
                }
            )


def test_a_v6_document_is_rejected() -> None:
    with pytest.raises(ValidationError):
        ReviewerAccessDocument.model_validate(
            {"schema_version": "reviewer-access-v6", "revision": 1}
        )
