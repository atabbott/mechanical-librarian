"""The cover check's steps for the record's unwritten cover answer (#2154).

Only the same picture, by its transport digest, over the cover the owner
chose it over stands; every other answer is asked again, or left for later while a Resume is open or its own write is
under way (ADR-0108, upgrade-on-start amendment, decision 7; #2240).
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from mechanical_librarian.domain.question_check import (
    PROVISIONAL_CARRY_OUTCOMES,
    CheckedCover,
    QuestionStep,
    check_cover_question,
    offered_cover,
)

_DIGEST = "a" * 64
_CURRENT = "c" * 64
_ANSWER = CheckedCover(
    resume="none",
    carry_eligible=True,
    plan="none",
    transport_sha256=_DIGEST,
    confirmed_unverified=False,
    chosen_over=(_CURRENT,),
    cover_file_same=True,
)
_INCUMBENT: dict[str, Any] = {
    "candidate_kind": "candidate",
    "transport_sha256": "d" * 64,
    "original_sha256": _CURRENT,
    "incumbent": True,
}


def _candidate(**changes: Any) -> dict[str, Any]:
    candidate: dict[str, Any] = {
        "candidate_kind": "candidate",
        "transport_sha256": _DIGEST,
        "incumbent": False,
        "identity": {"outcome": "verified_work_match"},
        "match_state": "matched",
    }
    candidate.update(changes)
    return candidate


def test_the_same_picture_offered_again_is_carried() -> None:
    assert check_cover_question(_ANSWER, [_INCUMBENT, _candidate()]) == (
        QuestionStep("carried")
    )


@pytest.mark.parametrize(
    ("answer", "candidates", "outcome"),
    [
        (
            _ANSWER,
            [{**_INCUMBENT, "original_sha256": "e" * 64}, _candidate()],
            "target_changed",
        ),
        (_ANSWER, [_candidate()], "target_changed"),
        (dataclasses.replace(_ANSWER, chosen_over=(None,)), [_candidate()], "carried"),
        (
            dataclasses.replace(_ANSWER, chosen_over=(None,)),
            [_INCUMBENT, _candidate()],
            "target_changed",
        ),
        (
            dataclasses.replace(_ANSWER, cover_file_same=False),
            [_INCUMBENT, _candidate()],
            "carried",
        ),
        (dataclasses.replace(_ANSWER, chosen_over=None), [_candidate()], "carried"),
        (
            dataclasses.replace(_ANSWER, chosen_over=None, cover_file_same=False),
            [_INCUMBENT, _candidate()],
            "target_changed",
        ),
        (
            dataclasses.replace(_ANSWER, chosen_over=(None,), cover_file_same=False),
            [_candidate()],
            "target_changed",
        ),
    ],
    ids=[
        "another_current_cover",
        "the_current_cover_no_longer_reads",
        "still_no_current_cover",
        "a_current_cover_where_there_was_none",
        "same_picture_in_another_file",
        "comparison_gone_same_file",
        "comparison_gone_another_file",
        "an_unread_cover_in_another_file",
    ],
)
def test_the_choice_stands_only_over_the_cover_it_was_chosen_over(
    answer: CheckedCover, candidates: list[dict[str, Any]], outcome: str
) -> None:
    step = check_cover_question(answer, candidates)
    assert step == QuestionStep(outcome)  # type: ignore[arg-type]  # reason: a parametrized outcome literal.


@pytest.mark.parametrize(
    ("answer", "candidates", "outcome"),
    [
        (_ANSWER, [_candidate(transport_sha256="b" * 64)], "question_changed"),
        (_ANSWER, [], "question_changed"),
        (_ANSWER, [_candidate(candidate_kind="retained")], "question_changed"),
        (_ANSWER, [_candidate(incumbent=True)], "target_changed"),
        (
            _ANSWER,
            [_candidate(identity={"outcome": "conflict"})],
            "question_changed",
        ),
        (
            _ANSWER,
            [
                _candidate(
                    identity={"outcome": "plausible_match"},
                    match_state="match_not_confirmed",
                )
            ],
            "question_changed",
        ),
        (
            dataclasses.replace(_ANSWER, transport_sha256=None),
            [_candidate()],
            "asked_again",
        ),
        (
            dataclasses.replace(_ANSWER, carry_eligible=False),
            [_candidate()],
            "asked_again",
        ),
        (dataclasses.replace(_ANSWER, plan="stopped"), [_candidate()], "asked_again"),
    ],
    ids=[
        "a_different_digest",
        "nothing_offered",
        "only_a_retained_original",
        "the_incumbent",
        "a_contradicted_identity",
        "unconfirmed_without_confirmation",
        "a_null_digest",
        "ineligible",
        "a_stopped_plan",
    ],
)
def test_anything_but_the_same_eligible_picture_is_asked_again(
    answer: CheckedCover, candidates: list[dict[str, Any]], outcome: str
) -> None:
    step = check_cover_question(answer, candidates)
    assert step == QuestionStep(outcome)  # type: ignore[arg-type]  # reason: a parametrized outcome literal.
    assert step.outcome not in PROVISIONAL_CARRY_OUTCOMES


def test_an_unconfirmed_match_the_owner_confirmed_is_carried() -> None:
    candidate = _candidate(
        identity={"outcome": "plausible_match"}, match_state="match_not_confirmed"
    )
    answer = dataclasses.replace(_ANSWER, confirmed_unverified=True)
    assert check_cover_question(answer, [_INCUMBENT, candidate]) == (
        QuestionStep("carried")
    )


@pytest.mark.parametrize(
    ("changes", "step"),
    [
        ({"resume": "open"}, QuestionStep("resume_pending")),
        ({"plan": "in_flight"}, QuestionStep("deferred")),
        ({"resume": "failed"}, QuestionStep("asked_again", close_resume=True)),
    ],
    ids=["open_resume", "plan_in_flight", "failed_resume"],
)
def test_resume_and_plan_steps_come_first(
    changes: dict[str, Any], step: QuestionStep
) -> None:
    answer = dataclasses.replace(_ANSWER, **changes)
    assert check_cover_question(answer, [_candidate()]) == step


def test_the_first_offered_candidate_with_the_digest_is_the_match() -> None:
    retained = _candidate(candidate_kind="retained", label="retained")
    first = _candidate(label="first")
    second = _candidate(label="second")
    assert offered_cover([retained, first, second], _DIGEST) is first
    assert offered_cover([retained], _DIGEST) is None
