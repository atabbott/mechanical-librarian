"""Each lab's rendering of the four reply schemas (ADR-0109 s4): only the
keywords the lab refuses are dropped, and admission still checks every
reply against the full schema."""

from __future__ import annotations

import json
from functools import partial

import pytest

from mechanical_librarian.adapters.reviewers.schema_subset import (
    ANTHROPIC_SCHEMA,
    OPENAI_SCHEMA,
    SchemaSubset,
    render_schema,
)
from mechanical_librarian.application.cover_observation import _output_schema
from mechanical_librarian.application.cover_taste_contract import TASTE_OUTPUT_SCHEMA
from mechanical_librarian.application.cover_taste_judge_contract import (
    TASTE_JUDGE_OUTPUT_SCHEMA,
)
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_OUTPUT_SCHEMA,
    DescriptionAdviceOutput,
)

SCHEMAS = {
    # The cover schema is per packet: two candidates here.
    "cover_observation": _output_schema(
        ("cover_ref_" + "a" * 64, "cover_ref_" + "b" * 64)
    ),
    "description_rewrite": DESCRIPTION_OUTPUT_SCHEMA,
    "cover_taste_build": TASTE_OUTPUT_SCHEMA,
    "cover_taste_judge": TASTE_JUDGE_OUTPUT_SCHEMA,
}


def _keywords(schema: object) -> set[str]:
    """Every keyword used where a subschema stands."""
    found: set[str] = set()
    if type(schema) is dict:
        for keyword, value in schema.items():
            found.add(keyword)
            if keyword in {"items", "additionalProperties", "not", "contains"}:
                found |= _keywords(value)
            elif keyword in {"anyOf", "oneOf", "allOf", "prefixItems"}:
                for item in value:
                    found |= _keywords(item)
            elif keyword in {"properties", "$defs", "patternProperties"}:
                for item in value.values():
                    found |= _keywords(item)
    return found


def _min_items(schema: object) -> list[int]:
    found: list[int] = []
    if type(schema) is dict:
        if "minItems" in schema:
            found.append(schema["minItems"])
        for value in schema.values():
            found += _min_items(value)
    elif type(schema) is list:
        for value in schema:
            found += _min_items(value)
    return found


@pytest.mark.parametrize("task", SCHEMAS)
@pytest.mark.parametrize(
    ("subset", "refused"),
    (
        (
            ANTHROPIC_SCHEMA,
            {
                "$schema",
                "minLength",
                "maxLength",
                "maxItems",
                "minimum",
                "maximum",
                "multipleOf",
            },
        ),
        (OPENAI_SCHEMA, {"$schema", "minLength", "maxLength"}),
    ),
    ids=("anthropic", "openai"),
)
def test_each_task_schema_renders_without_the_labs_refused_keywords(
    task: str, subset: SchemaSubset, refused: set[str]
) -> None:
    schema = json.loads(SCHEMAS[task])
    rendered = render_schema(schema, subset)
    assert not _keywords(rendered) & refused
    assert _keywords(rendered) == _keywords(schema) - refused - (
        {"minItems"}
        if subset is ANTHROPIC_SCHEMA
        and all(n > 1 for n in _min_items(schema))
        and _min_items(schema)
        else set()
    )
    if subset is ANTHROPIC_SCHEMA:
        assert all(n <= 1 for n in _min_items(rendered))
    else:
        assert _min_items(rendered) == _min_items(schema)
    # The rendering is a copy: the product's schema is unchanged.
    assert json.loads(SCHEMAS[task]) == schema


def test_a_property_named_like_a_keyword_is_kept() -> None:
    schema = {
        "type": "object",
        "properties": {
            "minimum": {"type": "integer", "minimum": 1},
            "maxLength": {"type": "string", "maxLength": 3},
            "description": {"type": "string", "description": "kept"},
        },
        "required": ["minimum", "maxLength", "description"],
        "minItems": 0,
        "enum": [{"minLength": 1}],
    }
    assert render_schema(schema, ANTHROPIC_SCHEMA) == {
        "type": "object",
        "properties": {
            "minimum": {"type": "integer"},
            "maxLength": {"type": "string"},
            "description": {"type": "string", "description": "kept"},
        },
        "required": ["minimum", "maxLength", "description"],
        "minItems": 0,
        "enum": [{"minLength": 1}],
    }
    assert render_schema(
        {"type": "array", "minItems": 2, "maxItems": 4, "items": {"minLength": 1}},
        ANTHROPIC_SCHEMA,
    ) == {"type": "array", "items": {}}
    assert render_schema(
        {"type": "array", "minItems": 2, "maxItems": 4, "items": {"minLength": 1}},
        OPENAI_SCHEMA,
    ) == {"type": "array", "minItems": 2, "maxItems": 4, "items": {}}


def test_admission_still_refuses_what_a_rendered_schema_admits() -> None:
    """Negative controls: the bounds a lab's rendering drops are enforced on
    every reply, through the same admission as OpenRouter's."""
    import httpx

    from mechanical_librarian.adapters.reviewers.anthropic import AnthropicReviewer
    from mechanical_librarian.application.cover_observation import (
        OUTPUT_SCHEMA_VERSION,
        TAXONOMY,
        observe_cover_packet,
    )
    from mechanical_librarian.application.cover_taste_judge_contract import (
        TASTE_JUDGE_MAX_RULES,
        TasteJudgeOutputError,
        admit_taste_verdict,
    )
    from mechanical_librarian.application.reviewer_contracts import (
        OpenRouterReviewerError,
        lab_profile,
    )
    from tests.support.cover_packet_cases import _packet_case
    from tests.support.cover_taste import judge_request
    from tests.support.question_charges import RecordingCharge

    # A description past 16,384 characters (maxLength dropped for both labs).
    with pytest.raises(ValueError):
        DescriptionAdviceOutput.model_validate(
            {"description": "x" * 16_385, "disposition": "ready"}
        )
    DescriptionAdviceOutput.model_validate(
        {"description": "x" * 16_384, "disposition": "ready"}
    )
    # A verdict citing more rules than the judge may (maxItems dropped).
    request = judge_request(12)
    rules = list(range(1, TASTE_JUDGE_MAX_RULES + 2))
    assert len(rules) == 4
    with pytest.raises(TasteJudgeOutputError, match="not the verdict schema"):
        admit_taste_verdict(
            request,
            json.dumps(
                {
                    "candidate": None,
                    "confidence": 70,
                    "decision": "abstain",
                    "rules": rules,
                }
            ),
        )
    # A cover reply with another observation count than the packet's
    # candidates (minItems and maxItems dropped for Anthropic).
    packet, images = _packet_case(2)
    first = json.loads(packet.document)["candidates"][0]["reference"]
    short = json.dumps(
        {
            "schema_version": OUTPUT_SCHEMA_VERSION,
            "observations": [
                {
                    "candidate_reference": first,
                    **{name: values[0][0] for name, values in TAXONOMY},
                }
            ],
        }
    )
    reviewer = AnthropicReviewer(
        "synthetic-lab-key",
        "claude-haiku-5-5",
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200,
                json={
                    "model": "claude-haiku-5-5",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": short}],
                },
            )
        ),
    )
    try:
        with pytest.raises((ValueError, OpenRouterReviewerError)):
            observe_cover_packet(
                lab_profile("anthropic", "claude-haiku-5-5", "cover_observation"),
                packet.document.encode(),
                images,
                partial(reviewer.run, charge=RecordingCharge()),
            )
    finally:
        reviewer.close()
