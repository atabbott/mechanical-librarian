"""The question check's steps 0 to 5 over plain values (ADR-0108)."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest

from mechanical_librarian.domain.decision_question import (
    DecisionQuestion,
    target_part,
    value_target_part,
)
from mechanical_librarian.domain.question_check import (
    CARRY_OUTCOMES,
    CheckedAnswer,
    QuestionStep,
    carry_refusal_outcome,
    check_question,
)

_OFFER = "a" * 64
_SEEN = target_part("title", {"state": "value", "value": "Current Title"})
_ASKED = DecisionQuestion(_OFFER, _SEEN)
_ANSWER = CheckedAnswer(
    destination="title",
    source="human",
    outcome="accept",
    pinned=False,
    carry_eligible=True,
    resume="none",
    plan="none",
    written=None,
    corrective=False,
    offer_digest=_OFFER,
    seen_target_digest=_SEEN,
)


def _check(
    question: DecisionQuestion | None = _ASKED, actionable: bool = True, **changes
) -> QuestionStep:
    return check_question(dataclasses.replace(_ANSWER, **changes), question, actionable)


@pytest.mark.parametrize(
    "changes",
    [{"destination": "cover"}, {"pinned": True}, {"outcome": "pin"}],
    ids=["cover", "pinned", "pin_only"],
)
def test_covers_and_pins_are_skipped_with_no_outcome(changes: dict) -> None:
    assert _check(**changes) == QuestionStep(None)
    # Ahead of every other step.
    assert _check(resume="failed", carry_eligible=False, **changes) == QuestionStep(
        None
    )


def test_step_0_an_open_resume_is_pending() -> None:
    assert _check(resume="open") == QuestionStep("resume_pending")
    assert _check(resume="open", carry_eligible=False) == QuestionStep("resume_pending")


def test_step_0_a_failed_resume_is_closed_and_asked_again() -> None:
    assert _check(resume="failed") == QuestionStep("asked_again", close_resume=True)
    assert _check(resume="failed", plan="in_flight") == QuestionStep(
        "asked_again", close_resume=True
    )


def test_step_1_an_answer_not_carry_eligible_is_asked_again() -> None:
    assert _check(carry_eligible=False) == QuestionStep("asked_again")
    assert _check(carry_eligible=False, plan="in_flight") == QuestionStep("asked_again")


def test_step_2_a_write_in_flight_defers() -> None:
    assert _check(plan="in_flight") == QuestionStep("deferred")
    assert _check(plan="in_flight", question=None) == QuestionStep("deferred")


def test_step_3_a_different_offer_is_a_changed_question() -> None:
    assert _check(DecisionQuestion("b" * 64, _SEEN)) == QuestionStep("question_changed")


@pytest.mark.parametrize("written", (None, ("Plain Work",)), ids=("waiting", "done"))
def test_step_5_a_field_the_case_does_not_have_is_a_changed_question(
    written: tuple[str, ...] | None,
) -> None:
    assert _check(None, written=written) == QuestionStep("question_changed")
    assert _check(None, False, written=written) == QuestionStep("question_changed")


def test_an_answer_without_halves_never_matches() -> None:
    assert _check(offer_digest=None, seen_target_digest=None) == QuestionStep(
        "question_changed"
    )


def test_step_3_a_plan_stopped_for_the_owner_never_matches() -> None:
    assert _check(plan="stopped") == QuestionStep("asked_again")
    # A changed offer still reads as a changed question first.
    assert _check(DecisionQuestion("b" * 64, _SEEN), plan="stopped") == QuestionStep(
        "question_changed"
    )


def test_step_3_an_unwritten_answer_expects_the_target_it_saw() -> None:
    moved = DecisionQuestion(
        _OFFER, target_part("title", {"state": "value", "value": "Moved"})
    )

    assert _check(moved) == QuestionStep("target_changed")
    assert _check() == QuestionStep("carried", written=False)


def test_step_3_a_written_answer_expects_its_own_value() -> None:
    written = DecisionQuestion(_OFFER, value_target_part("title", ("Plain Work",)))

    assert _check(written, written=("Plain Work",)) == QuestionStep(
        "carried", written=True
    )
    assert _check(written) == QuestionStep("target_changed")
    assert _check(_ASKED, written=("Plain Work",)) == QuestionStep("target_changed")


def test_step_3_a_written_clear_expects_the_empty_field() -> None:
    empty = DecisionQuestion(_OFFER, target_part("title", {"state": "null"}))

    assert _check(empty, written=(None,), outcome="owner_entered") == QuestionStep(
        "carried", written=True
    )


def test_step_5_an_unwritten_corrective_keep_is_asked_again() -> None:
    assert _check(outcome="keep_current", corrective=True) == QuestionStep(
        "asked_again"
    )
    assert _check(
        DecisionQuestion(_OFFER, value_target_part("title", ("Restored",))),
        outcome="keep_current",
        corrective=True,
        written=("Restored",),
    ) == QuestionStep("carried", written=True)
    assert _check(outcome="keep_current") == QuestionStep("carried")


def test_step_5_an_authored_description_without_its_question_is_asked_again() -> None:
    """One chosen before ledger format 3 has no halves: asked again, after
    steps 0 to 2, whatever the new case asks (#2153)."""
    earlier = DecisionQuestion("e" * 64, "f" * 64)
    for question, changes in (
        (_AUTHORED_ASKED, {}),
        (earlier, {}),
        (None, {"actionable": False}),
    ):
        assert _authored(
            question, offer_digest=None, seen_target_digest=None, **changes
        ) == QuestionStep("asked_again")
    assert _authored(
        resume="open", offer_digest=None, seen_target_digest=None
    ) == QuestionStep("resume_pending")
    assert _authored(
        plan="in_flight", offer_digest=None, seen_target_digest=None
    ) == QuestionStep("deferred")


# An owner's chosen description: its offer half is the advice request digest
# and its target half the description it saw (#2153).
_ADVICE = "d" * 64
_DESCRIPTION_SEEN = target_part(
    "description", {"state": "value", "value": "A qualified description."}
)
_AUTHORED_ASKED = DecisionQuestion(_ADVICE, _DESCRIPTION_SEEN)


def _authored(
    question: DecisionQuestion | None = _AUTHORED_ASKED,
    *,
    actionable: bool = True,
    **changes: object,
) -> QuestionStep:
    return _check(
        question,
        actionable,
        **{
            "destination": "description",
            "source": "authored_description",
            "outcome": "authored",
            "offer_digest": _ADVICE,
            "seen_target_digest": _DESCRIPTION_SEEN,
            **changes,
        },
    )


def test_an_authored_description_asked_the_same_question_is_carried() -> None:
    assert _authored() == QuestionStep("carried", written=False)


@pytest.mark.parametrize(
    "question, actionable, outcome",
    [
        (DecisionQuestion("e" * 64, _DESCRIPTION_SEEN), True, "question_changed"),
        (None, True, "question_changed"),
        (_AUTHORED_ASKED, False, "question_changed"),
        (
            DecisionQuestion(
                _ADVICE,
                target_part("description", {"state": "value", "value": "Edited."}),
            ),
            True,
            "target_changed",
        ),
    ],
    ids=["other_request", "no_request", "not_choosable", "description_changed"],
)
def test_an_authored_description_asked_otherwise_is_not_carried(
    question: DecisionQuestion | None, actionable: bool, outcome: str
) -> None:
    """Other sources, cleanup choices or instructions give another request;
    a report with nothing to advise, or recording admission refused, gives
    none; a field with no choice is not actionable; and the description in
    Audiobookshelf may have changed."""
    assert _authored(question, actionable=actionable) == QuestionStep(outcome)  # type: ignore[arg-type]  # reason: a literal of the outcome vocabulary.


def test_a_written_authored_description_expects_its_own_text() -> None:
    written = DecisionQuestion(
        _ADVICE, value_target_part("description", ("Chosen text.",))
    )
    assert _authored(written, written=("Chosen text.",)) == QuestionStep(
        "carried", written=True
    )
    assert _authored(written) == QuestionStep("target_changed")
    assert _authored(plan="stopped") == QuestionStep("asked_again")


@pytest.mark.parametrize(
    "code, outcome",
    [
        ("stale", None),
        ("already_decided", None),
        ("link_changed", None),
        ("offer_changed", None),
        ("unavailable", None),
        ("invalid", "invalid"),
        ("unsupported", "invalid"),
        ("owner_value_unchanged", "invalid"),
    ],
    ids=[
        "stale",
        "already_decided",
        "link_changed",
        "offer_changed",
        "unavailable",
        "invalid",
        "unsupported",
        "owner_value_unchanged",
    ],
)
def test_step_5_a_refused_carry(code: str, outcome: str | None) -> None:
    assert carry_refusal_outcome(code) == outcome


def test_every_outcome_is_reached() -> None:
    reached = {
        _check(resume="open").outcome,
        _check(plan="in_flight").outcome,
        _check(carry_eligible=False).outcome,
        _check(None).outcome,
        _check(DecisionQuestion(_OFFER, "c" * 64)).outcome,
        _check().outcome,
        carry_refusal_outcome("invalid"),
    }
    assert reached == set(CARRY_OUTCOMES)


_SETTLED = DecisionQuestion("b" * 64, _SEEN)


def _unoffered(question: DecisionQuestion = _SETTLED, **changes) -> QuestionStep:
    """The check where the new case offers no choice on the field."""
    return _check(question, False, **changes)


@pytest.mark.parametrize("outcome", ("accept", "owner_entered"))
def test_a_waiting_choice_is_carried_where_nothing_is_offered(outcome: str) -> None:
    """With no choice to compare, as on Ignore (#2721) or where every source
    agrees (#3013), only the library value must be the one the owner saw. One
    already holding their choice leaves nothing to write."""
    chosen = value_target_part("title", ("Plain Work",))
    answer: dict[str, Any] = {"outcome": outcome, "chosen_target_digest": chosen}
    assert _unoffered(**answer) == QuestionStep("carried")
    # The same offer again, still without a choice.
    assert _check(_ASKED, False, **answer) == QuestionStep("carried")
    # Written by the owner in the library meanwhile.
    assert _unoffered(DecisionQuestion("b" * 64, chosen), **answer) == QuestionStep(
        "question_changed"
    )
    assert _unoffered(DecisionQuestion("b" * 64, "c" * 64), **answer) == QuestionStep(
        "target_changed"
    )
    # A choice offered in another question is compared, as before.
    assert _check(_SETTLED, **answer) == QuestionStep("question_changed")


def test_a_choice_that_cannot_be_written_asks_again_where_nothing_is_offered() -> None:
    """Every outcome but `question_changed` says the write was lost (#3013)."""
    assert _unoffered(plan="stopped") == QuestionStep("asked_again")
    assert _unoffered(offer_digest=None) == QuestionStep("asked_again")
    assert _unoffered(carry_eligible=False) == QuestionStep("asked_again")
    # Going back on an earlier write cannot be carried without its question.
    assert _unoffered(outcome="keep_current", corrective=True) == QuestionStep(
        "asked_again"
    )
    # Steps 0 and 2 come first.
    assert _unoffered(resume="open") == QuestionStep("resume_pending")
    assert _unoffered(plan="in_flight") == QuestionStep("deferred")


@pytest.mark.parametrize(
    "changes",
    (
        {"written": ("Plain Work",)},
        {"outcome": "keep_current"},
        {"outcome": "reject_candidate"},
        {"handed_back": True},
        {"handed_back": True, "carry_eligible": False},
        {"written": ("Plain Work",), "carry_eligible": False},
    ),
    ids=("written", "keep", "reject", "handed_back", "withdrawn", "written_retired"),
)
def test_an_answer_with_nothing_to_write_settles_a_field_that_offers_nothing(
    changes: dict,
) -> None:
    assert _unoffered(**changes) == QuestionStep("question_changed")


def test_a_failed_resume_hands_the_field_back_where_nothing_is_offered() -> None:
    assert _unoffered(resume="failed") == QuestionStep(
        "question_changed", close_resume=True
    )
