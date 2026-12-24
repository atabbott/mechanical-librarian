"""Closed task projection, bounds and output refusal without model transport."""

import json

import pytest
from pydantic import ValidationError

from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewerError,
    ContainedReviewRequest,
)
from mechanical_librarian.domain.description_advice import (
    DESCRIPTION_INSTRUCTION,
    DESCRIPTION_OUTPUT_SCHEMA,
    DescriptionAdviceInput,
    DescriptionAdviceOutput,
    DescriptionAdviceSettings,
    DescriptionPreferences,
    automatic_description_floor_met,
    description_document,
)
from mechanical_librarian.domain.metadata_report import TargetDestination
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.unit.test_level_proposal_sets import SYNOPSIS, _refused, _report, _synopsis


def test_populated_target_projects_only_provider_descriptions() -> None:
    report, *_ = _automatic_no_change_inputs("description_preserved")
    value = DescriptionAdviceInput.from_report(report, DescriptionPreferences())
    document = description_document(value.model_dump())
    assert set(json.loads(document)) == {"descriptions", "preferences"}
    assert value.descriptions
    assert report.target.item not in document
    assert report.report_id not in document
    assert report.file.identity not in document
    assert report.file.content_digest not in document
    assert "sources" not in json.loads(document)
    request = ContainedReviewRequest(
        DESCRIPTION_INSTRUCTION, document, DESCRIPTION_OUTPUT_SCHEMA
    )
    changed = value.model_copy(
        update={"descriptions": ("A changed provider description.",)}
    )
    assert (
        request.digest
        != ContainedReviewRequest(
            DESCRIPTION_INSTRUCTION,
            description_document(changed.model_dump()),
            DESCRIPTION_OUTPUT_SCHEMA,
        ).digest
    )


def test_cleanup_defaults_do_not_enable_automatic_application() -> None:
    settings = DescriptionAdviceSettings()
    assert settings.cleanup().model_dump() == {
        "remove_marketing": True,
        "remove_sales_boasts": True,
        "remove_praise": True,
    }
    assert settings.automatic_application is False


@pytest.mark.parametrize(
    "descriptions",
    [
        ("same", "same"),
        ("z", "a"),
        (),
        ("x" * 16_385,),
        tuple(str(n) for n in range(257)),
    ],
)
def test_noncanonical_or_oversized_alternatives_refused(
    descriptions: tuple[str, ...],
) -> None:
    with pytest.raises(ValidationError):
        DescriptionAdviceInput(
            descriptions=descriptions, preferences=DescriptionPreferences()
        )


def test_composition_overflow_is_refused_without_truncation() -> None:
    value = DescriptionAdviceInput(
        descriptions=tuple(sorted(f"{n:03d}" + "x" * 16_380 for n in range(256))),
        preferences=DescriptionPreferences(),
    )
    with pytest.raises(ContainedReviewerError):
        ContainedReviewRequest(
            DESCRIPTION_INSTRUCTION,
            description_document(value.model_dump()),
            DESCRIPTION_OUTPUT_SCHEMA,
        )


@pytest.mark.parametrize(
    "output",
    [
        {"description": "valid", "disposition": "ready", "confidence": 1},
        {"description": "valid", "disposition": "approved"},
        {"description": " ", "disposition": "ready"},
        {"description": "x" * 16_385, "disposition": "ready"},
    ],
)
def test_output_is_exactly_bounded_description_and_disposition(
    output: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        DescriptionAdviceOutput.model_validate(output)


@pytest.mark.parametrize(
    ("text", "met"),
    [
        ("A synthetic reader explores an old library.", True),
        ("n/a", False),
        ('"A triumph." \u2014 Critic', False),
        ("A story that ends...", False),
        ("A story that ends\u2026", False),
        ("<p>A story.</p>", False),
        ("A story\x00 with a control character.", False),
        ("", False),
        ("\u200b", False),
        ("\u2060", False),
        ("\ufeff", False),
        ("\u00ad", False),
        ("\u3164", False),
        ("\u2800", False),
        ("&#8203;", False),
        ("&nbsp;", False),
        ("\u200bA\u200b", True),
        ("&amp;", True),
        ("A story. &#" + "1" * 5000 + ";", False),
    ],
    ids=[
        "plain",
        "placeholder",
        "praise",
        "cutoff",
        "ellipsis_cutoff",
        "markup",
        "invalid_canonical",
        "empty",
        "zero_width_space",
        "word_joiner",
        "byte_order_mark",
        "soft_hyphen",
        "hangul_filler",
        "braille_blank",
        "zero_width_space_reference",
        "no_break_space_reference",
        "one_visible_character",
        "one_visible_reference",
        "unreadable_reference",
    ],
)
def test_automatic_description_floor(text: str, met: bool) -> None:
    assert automatic_description_floor_met(text) is met


def test_description_advice_never_reads_a_level_admitted_synopsis() -> None:
    """S7, test 23: description advice reads live evidence only. A refused
    answer's synopsis the wider levels offer in review never reaches the
    reviewer's input, whatever the configured level."""
    report = _report(_refused(_synopsis()))
    # Its only description is the refused one, so there is nothing to advise on.
    with pytest.raises(ValidationError, match="at least 1 item"):
        DescriptionAdviceInput.from_report(report, DescriptionPreferences())
    for level in WorkIdentityLevel:
        offered = {
            alternative.value.value
            for result in evaluate_report(report, work_identity_level=level).results
            if result.destination is TargetDestination.DESCRIPTION
            for alternative in result.alternatives
        }
        assert (SYNOPSIS in offered) is (level is not WorkIdentityLevel.IDENTIFIER)
