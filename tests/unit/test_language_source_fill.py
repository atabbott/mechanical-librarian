"""An empty or undetermined language is filled when two independent sources
agree and nothing disagrees (#2251)."""

import json
from contextlib import closing

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.field_outcomes import library_languages_valid
from mechanical_librarian.domain.metadata_report import TargetFieldState
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
from tests.support.language_reports import (
    publish_language_case,
    recording_language_report,
    sourced_language_report,
)

_TWO_AGREE = (("hardcover", "en"), ("open_library", "eng"))
_NO_LANGUAGE = (
    ("und", None),
    ("UND", None),
    ("Und", None),
    (None, TargetFieldState.MISSING),
    (None, TargetFieldState.EMPTY),
    (None, TargetFieldState.NULL),
)
_NOT_ENOUGH = "Not enough sources agree to choose a value for you."


def _decided(report):
    """The language proposal, its candidates and the automatic decision."""
    proposal = evaluate_report(report)
    result = next(
        value for value in proposal.results if value.destination.value == "language"
    )
    packet = ShadowReviewPacket.create(
        ReviewCase.create(proposal, report), proposal, report
    )
    language = next(
        value for value in packet.proposals if value["destination"] == "language"
    )
    decision = next(
        value
        for value in decide_shadow_packet(packet).decisions
        if value.proposal_id == language["proposal_id"]
    )
    return result, language["candidates"], decision


def _field(tmp_path, report):
    """The language field as the owner's review page reads it."""
    with closing(open_repository(tmp_path / "language.sqlite")) as repository:
        case_id, _ = publish_language_case(repository, report)
        field = next(
            value
            for value in InspectCurrentReviewCase(repository).run(case_id)["fields"]
            if value["destination"] == "language"
        )
        decisions = [
            json.loads(value)
            for value in repository.get_review_case_decisions(case_id)
            if json.loads(value)["destination"] == "language"
        ]
        document = repository.read_current_review_case(
            case_id, None
        ).final_outcome_document
    assert document is not None
    outcome = next(
        value
        for value in ShadowOutcomeSet.from_json(document).outcomes
        if value.destination == "language"
    )
    return field, decisions, outcome


@pytest.mark.parametrize("current, state", _NO_LANGUAGE)
def test_two_agreeing_sources_fill_a_language_that_names_none(
    tmp_path, current, state
) -> None:
    report = sourced_language_report(_TWO_AGREE, current, state=state)
    result, candidates, decision = _decided(report)

    assert [value.value.value for value in result.alternatives] == ["English"]
    assert candidates[0]["assessment"] == "fills_empty"
    assert candidates[0]["decision_summary"]["support"] == {
        "independent_provider_correlations": 2,
        "local_evidence": 0,
        "target_only_preservation": 0,
    }
    assert (decision.recommendation, decision.reason_code) == (
        "recommend_candidate",
        "unique_supported_candidate",
    )
    field, decisions, outcome = _field(tmp_path, report)
    assert field["automatic_decision"]["selected_value"] == {
        "kind": "text",
        "value": "English",
    }
    assert field["automatic_withheld_reason"] is None
    assert outcome.disposition == "candidate"
    assert len(decisions) == 1


def test_a_file_that_says_und_does_not_stop_the_fill(tmp_path) -> None:
    report = sourced_language_report(_TWO_AGREE, "UND", local=("und", "UND"))
    _, candidates, decision = _decided(report)

    assert len(candidates) == 1
    assert decision.recommendation == "recommend_candidate"
    field, _, _ = _field(tmp_path, report)
    assert field["automatic_decision"]["selected_value"]["value"] == "English"


@pytest.mark.parametrize("current, state", _NO_LANGUAGE)
@pytest.mark.parametrize(
    "sources",
    (
        (("hardcover", "en"),),
        # Two answers repeating one upstream record are one source.
        (("hardcover", "en"), ("hardcover", "eng")),
    ),
)
def test_one_source_alone_does_not_fill(tmp_path, sources, current, state) -> None:
    report = sourced_language_report(sources, current, state=state)
    result, candidates, decision = _decided(report)

    assert [value.value.value for value in result.alternatives] == ["English"]
    assert (
        candidates[0]["decision_summary"]["support"][
            "independent_provider_correlations"
        ]
        == 1
    )
    assert (decision.recommendation, decision.reason_code) == (
        "manual",
        "insufficient_support",
    )
    field, decisions, outcome = _field(tmp_path, report)
    assert field["automatic_decision"] is None
    assert field["automatic_withheld_reason"] == _NOT_ENOUGH
    assert outcome.disposition == "abstention"
    assert decisions == []


@pytest.mark.parametrize("current", ("und", "UND", None))
@pytest.mark.parametrize(
    "sources, local",
    (
        # Two say English and a third says Dutch.
        ((("hardcover", "en"), ("open_library", "eng"), ("google_books", "nl")), ()),
        # Two say English and the file itself says Dutch.
        (_TWO_AGREE, ("nl",)),
        # An unknown code is no language, but it is not agreement either.
        ((("hardcover", "en"), ("open_library", "eng"), ("google_books", "qqq")), ()),
    ),
)
def test_a_disagreeing_source_still_asks(tmp_path, sources, local, current) -> None:
    report = sourced_language_report(sources, current, local=local)
    result, candidates, decision = _decided(report)

    assert result.reasons == ("field_policy_conflict",)
    assert len(candidates) == 2
    assert decision.recommendation == "manual"
    field, decisions, outcome = _field(tmp_path, report)
    assert field["notices"] == ["field_policy_conflict"]
    assert field["automatic_decision"] is None
    assert outcome.disposition not in {"candidate", "keep_current"}
    assert decisions == []


@pytest.mark.parametrize("current", ("nl", "NL", "dut", "Dutch"))
def test_a_dutch_tag_against_english_sources_still_asks(tmp_path, current) -> None:
    report = sourced_language_report(_TWO_AGREE, current)
    result, candidates, decision = _decided(report)

    assert result.reasons == ("field_policy_conflict",)
    assert [value["value"]["value"] for value in candidates] == ["English"]
    assert candidates[0]["assessment"] == "replaces_target"
    assert decision.recommendation == "manual"
    field, decisions, _ = _field(tmp_path, report)
    assert field["notices"] == ["field_policy_conflict"]
    assert field["automatic_decision"] is None
    assert decisions == []


@pytest.mark.parametrize("current", ("en-GB", "EN-GB"))
def test_an_audiobook_regional_tag_still_asks(tmp_path, current) -> None:
    report = recording_language_report("english", current)
    field, decisions, outcome = _field(tmp_path, report)

    assert field["notices"] == ["language_display_name"]
    assert (outcome.disposition, outcome.policy_option) == (
        "manual",
        "display_name:audiobook_language_replace",
    )
    assert field["automatic_decision"] is None
    assert decisions == []


@pytest.mark.parametrize("current", (None, "und", "UND"))
def test_an_audiobook_recording_still_fills_a_language_that_names_none(
    tmp_path, current
) -> None:
    """Unchanged: the admitted recording's own language fills it."""
    report = recording_language_report("english", current)
    field, decisions, _ = _field(tmp_path, report)

    assert field["automatic_decision"]["selected_value"]["value"] == "English"
    assert len(decisions) == 1


@pytest.mark.parametrize("value", ("und", "UND", "Und", "en-us", "EN"))
def test_a_library_language_list_keeps_its_accepted_form(value) -> None:
    assert library_languages_valid(("en", "nl", "zh-Hans", "en-GB")) is False
    assert library_languages_valid(("en", "nl", "zh-Hans")) is True
    assert library_languages_valid((value,)) is False
