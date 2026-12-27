"""Each kept-answer key is stable across a re-read and moves with each input.

A key holds only what the reviewer is asked and who answers it: never a
case, report, attempt or epoch id, a reviewer settings revision or a random
value (#2150, ADR-0112).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace

import pytest

from mechanical_librarian.application import cover_taste_judge_contract
from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewRequest,
    canonical_json,
)
from mechanical_librarian.application.cover_observation import (
    CURRENT_CONTRACT,
    REVISED_CONTRACT,
    cover_observation_answer_key,
)
from mechanical_librarian.application.cover_taste_judge_contract import (
    admit_taste_judge_request,
    taste_judge_answer_key,
)
from mechanical_librarian.application.description_advice import (
    description_rewrite_answer_key,
)
from mechanical_librarian.domain.cover_taste import TasteProfile
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_INSTRUCTION,
    DESCRIPTION_OUTPUT_SCHEMA,
    DescriptionAdviceInput,
    DescriptionPreferences,
    description_document,
)
from tests.support.cover_taste import (
    canonical,
    judge_images,
    judge_profile,
    stored_preview,
)

_REVIEWER = ("openrouter", "synthetic/model-a", b'{"profile":1}')


def _description_request(
    descriptions: tuple[str, ...] = ("A first text.", "A second text."),
    preferences: DescriptionPreferences | None = None,
    instruction: str = DESCRIPTION_INSTRUCTION,
    schema: str = DESCRIPTION_OUTPUT_SCHEMA,
) -> ContainedReviewRequest:
    projected = DescriptionAdviceInput(
        descriptions=descriptions, preferences=preferences or DescriptionPreferences()
    )
    return ContainedReviewRequest(
        instruction, description_document(projected.model_dump()), schema
    )


def test_a_description_key_is_the_same_question_however_it_was_reached() -> None:
    # The request is rebuilt from the sorted source texts and cleanup choices
    # alone, so a new case, report or attempt asks the same question; the
    # settings revision is not an input at all.
    assert description_rewrite_answer_key(
        _description_request(), *_REVIEWER
    ) == description_rewrite_answer_key(_description_request(), *_REVIEWER)


@pytest.mark.parametrize(
    "change",
    (
        "description_text",
        "description_added",
        "remove_marketing",
        "remove_sales_boasts",
        "remove_praise",
        "instruction",
        "schema",
        "engine",
        "model",
        "profile",
    ),
)
def test_a_description_key_moves_with_each_input(change: str) -> None:
    request = _description_request()
    engine, model, profile = _REVIEWER
    if change == "description_text":
        request = _description_request(("A first text!", "A second text."))
    elif change == "description_added":
        request = _description_request(("A first text.", "A second text.", "Third."))
    elif change.startswith("remove_"):
        request = _description_request(
            preferences=DescriptionPreferences.model_validate({change: False})
        )
    elif change == "instruction":
        request = _description_request(instruction=DESCRIPTION_INSTRUCTION + " ")
    elif change == "schema":
        request = _description_request(
            schema=canonical_json(
                {**json.loads(DESCRIPTION_OUTPUT_SCHEMA), "title": "x"}
            )
        )
    elif change == "engine":
        engine = "anthropic"
    elif change == "model":
        model = "synthetic/model-b"
    else:
        profile = b'{"profile":2}'
    assert description_rewrite_answer_key(
        request, engine, model, profile
    ) != description_rewrite_answer_key(_description_request(), *_REVIEWER)


_PICTURES = ("a" * 64, "b" * 64)


def test_a_cover_key_ignores_picture_order() -> None:
    assert cover_observation_answer_key(
        reversed(_PICTURES), *_REVIEWER
    ) == cover_observation_answer_key(_PICTURES, *_REVIEWER)


def test_one_pictures_key_is_the_key_a_one_picture_answer_was_kept_under() -> None:
    # Computed with the build before #2277, whose key was over the pictures
    # sent: an answer kept then for a comparison of one picture is that
    # picture's own answer now.
    assert (
        cover_observation_answer_key(("a" * 64,), *_REVIEWER)
        == "cc8d88f49d1744dbd2add1bde0ef624aab04c951ef9cf04d40c663978ed5e6b6"
    )


@pytest.mark.parametrize(
    "change",
    (
        "picture",
        "picture_added",
        "instruction",
        "taxonomy",
        "output_schema_version",
        "report_schema_version",
        "engine",
        "model",
        "profile",
    ),
)
def test_a_cover_key_moves_with_each_input(change: str) -> None:
    pictures: tuple[str, ...] = _PICTURES
    engine, model, profile = _REVIEWER
    contract = CURRENT_CONTRACT
    if change == "picture":
        pictures = (_PICTURES[0], "c" * 64)
    elif change == "picture_added":
        pictures = (*_PICTURES, "c" * 64)
    elif change == "instruction":
        contract = replace(
            CURRENT_CONTRACT, instruction=CURRENT_CONTRACT.instruction + " "
        )
    elif change == "taxonomy":
        contract = replace(CURRENT_CONTRACT, taxonomy=REVISED_CONTRACT.taxonomy)
    elif change == "output_schema_version":
        contract = replace(
            CURRENT_CONTRACT,
            output_schema_version=REVISED_CONTRACT.output_schema_version,
        )
    elif change == "report_schema_version":
        contract = replace(
            CURRENT_CONTRACT,
            report_schema_version=REVISED_CONTRACT.report_schema_version,
        )
    elif change == "engine":
        engine = "anthropic"
    elif change == "model":
        model = "synthetic/model-b"
    else:
        profile = b'{"profile":2}'
    assert cover_observation_answer_key(
        pictures, engine, model, profile, contract
    ) != cover_observation_answer_key(_PICTURES, *_REVIEWER)


def _taste_key(
    *,
    medium: str = "ebook",
    version: int = 1,
    profile: TasteProfile | None = None,
    images: tuple[object, ...] | None = None,
    nonce: bytes = b"n" * 32,
    reviewer: tuple[str, str, bytes] = _REVIEWER,
) -> str:
    request = admit_taste_judge_request(
        medium,  # type: ignore[arg-type]  # reason: the medium is one of the two literals in each call
        version,
        profile or judge_profile(),
        images or judge_images(),  # type: ignore[arg-type]  # reason: each tuple holds TasteJudgeImage values
        nonce=nonce,
    )
    return taste_judge_answer_key(request, *reviewer)


def test_a_taste_key_ignores_the_nonce_version_and_references() -> None:
    renamed = tuple(
        replace(image, reference=f"cover_candidate_{index + 20:02d}")
        for index, image in enumerate(judge_images())
    )
    assert (
        _taste_key()
        == _taste_key(nonce=b"m" * 32)
        == _taste_key(version=4)
        == _taste_key(images=renamed)
    )


def _other_rules() -> TasteProfile:
    rules = [
        {
            "number": rule.number,
            "provenance": "model",
            "section": rule.section,
            "text": rule.text,
        }
        for rule in judge_profile().rules
    ]
    rules[0]["text"] = "Warm colour."
    return TasteProfile.from_rules(rules)


def _swapped_picture() -> tuple[object, ...]:
    current, *others = judge_images()
    preview = canonical(stored_preview(9))
    swapped = replace(
        others[-1],
        transport_sha256=hashlib.sha256(preview.payload).hexdigest(),
        png=preview.payload,
        width=preview.width,
        height=preview.height,
    )
    return (current, *others[:-1], swapped)


@pytest.mark.parametrize(
    "change",
    (
        "rules",
        "medium",
        "picture",
        "current_marker",
        "width",
        "height",
        "instruction",
        "schema",
        "packet_schema",
        "engine",
        "model",
        "profile",
    ),
)
def test_a_taste_key_moves_with_each_input(
    change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    baseline = _taste_key()
    images = judge_images()
    if change == "rules":
        key = _taste_key(profile=_other_rules())
    elif change == "medium":
        key = _taste_key(medium="audiobook")
    elif change == "picture":
        key = _taste_key(images=_swapped_picture())
    elif change == "current_marker":
        key = _taste_key(images=(replace(images[0], current=False), *images[1:]))
    elif change in {"width", "height"}:
        key = _taste_key(
            images=(
                images[0],
                replace(images[1], **{change: getattr(images[1], change) + 1}),
                *images[2:],
            )
        )
    elif change in {"instruction", "schema", "packet_schema"}:
        name = {
            "instruction": "TASTE_JUDGE_INSTRUCTION_SHA256",
            "schema": "TASTE_JUDGE_SCHEMA_SHA256",
            "packet_schema": "COVER_TASTE_JUDGE_PACKET_SCHEMA",
        }[change]
        monkeypatch.setattr(
            cover_taste_judge_contract,
            name,
            getattr(cover_taste_judge_contract, name) + "x",
        )
        key = _taste_key()
    elif change == "engine":
        key = _taste_key(reviewer=("anthropic", *_REVIEWER[1:]))
    elif change == "model":
        key = _taste_key(reviewer=(_REVIEWER[0], "synthetic/model-b", _REVIEWER[2]))
    else:
        key = _taste_key(reviewer=(*_REVIEWER[:2], b'{"profile":2}'))
    assert key != baseline
