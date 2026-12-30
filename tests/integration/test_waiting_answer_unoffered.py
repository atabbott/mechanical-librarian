"""An owner's answer still to be written, on a field whose next review offers
no choice (#3013).

Each proof answers a title through the real store and publishes the book
again, as a later reading or after an upgrade rebuilt the derived tables,
with every source agreeing with the title the library holds. The answer is
carried and written once, or its field asks again: never dropped while the
page says the owner decided it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence import question_check_runner
from mechanical_librarian.application.review_web import (
    BrowseReviewLibrary,
    InspectCurrentReviewCase,
)
from mechanical_librarian.domain.human_decision import HumanDecision, decision_actions
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.question_check import QuestionStep
from tests.support.automatic_title import activate_policy, title_profile
from tests.support.owner_field_record import assert_record_recomputes
from tests.support.owner_values import OwnerStore, rewritten
from tests.support.question_outcomes import regenerate_store
from tests.support.title_group_books import (
    ASKED,
    asking_store,
    checked_answers,
    title_group_book,
)

_HELD = "Current title"
_TYPED = "Typed By Owner"
_CHOSEN = "Plain Work"
_ACROSS = pytest.mark.parametrize("across", ("reading", "upgrade"))
_KINDS = pytest.mark.parametrize("kind", ("typed", "typed_beside_choices", "accepted"))


def _agreed(held: str = _HELD, publisher: str = "Elsewhere") -> MetadataReport:
    """The book once both sources state the title the library holds, so the
    title offers nothing to choose."""
    return rewritten(
        title_group_book(titles=(held, held), series=None, held=held),
        publisher=publisher,
    )


def _answer(store: OwnerStore, kind: str) -> HumanDecision:
    """Publish the book as `kind` needs it and answer its title."""
    store.publish(_agreed(publisher="First") if kind == "typed" else title_group_book())
    if kind == "accepted":
        return store.decide("accept", {"kind": "text", "value": _CHOSEN})
    return store.decide("owner_entered", {"kind": "text", "value": _TYPED})


def _again(store: OwnerStore, report: MetadataReport, across: str) -> OwnerStore:
    if across == "upgrade":
        store = regenerate_store(store)
    store.publish(report)
    return store


def _note(store: OwnerStore, decision: HumanDecision) -> str | None:
    """Activity's note on the row of the owner's own answer."""
    ((event,),) = store.repository._connection.execute(
        "SELECT event_id FROM human_decision_events WHERE decision_id=?",
        (decision.decision_id,),
    ).fetchall()
    notes = store.repository._field_effect_activity._activity_page_notes_once(
        [event], []
    )
    return notes.get(event)


def _title(store: OwnerStore) -> dict[str, object]:
    page = InspectCurrentReviewCase(store.repository).run(store.case.review_case_id)
    return next(field for field in page["fields"] if field["destination"] == "title")


def _in_attention(store: OwnerStore) -> bool:
    listed = BrowseReviewLibrary(store.repository).attention(
        search=None, limit=50, cursor=None
    )["items"]
    return "title" in {item["destination"] for item in listed}


def _waiting(store: OwnerStore) -> list[HumanDecision]:
    """The title answers the scheduler would plan a write of."""
    return [
        HumanDecision.from_json(document)
        for document in store.repository.pending_field_effect_decision_documents(9)
        if json.loads(document)["destination"] == "title"
    ]


def _offers_nothing(store: OwnerStore) -> bool:
    return not any(
        decision_actions(value)
        for value in store.case.proposals
        if value["destination"] == "title"
    )


@_ACROSS
@_KINDS
def test_a_waiting_answer_is_carried_and_written_once(
    tmp_path: Path, kind: str, across: str
) -> None:
    store = asking_store(tmp_path)
    decision = _answer(store, kind)
    for publisher in ("Second", "Third"):
        store = _again(store, _agreed(publisher=publisher), across)
        assert _offers_nothing(store)
        assert checked_answers(store) == {"title": "carried"}
        assert _title(store)["classification"] == "human_recorded"
        assert not _in_attention(store)
        assert _note(store, decision) is None
        assert_record_recomputes(store.repository._connection)

    # History names the day of the choice it kept, and says no choices were
    # offered to be the same.
    (waiting,) = _waiting(store)
    (kept,) = (
        item
        for item in store.repository.get_review_case_history(
            store.case.review_case_id, 50
        )
        if item.get("decision_id") == waiting.decision_id
    )
    assert (kept["kept_from"], kept["kept_unoffered"]) == (decision.occurred_at, True)
    assert waiting.selected_value == decision.selected_value
    store.write(waiting)
    assert _waiting(store) == []
    assert len(store.patches) == 1

    # Written, it settles the title over whatever is read next.
    value = str(decision.selected_value["value"])
    store = _again(store, _agreed(value, "Fourth"), across)
    assert checked_answers(store) == {"title": "question_changed"}
    assert _title(store)["classification"] == "human_recorded"
    assert not _in_attention(store)
    assert _waiting(store) == []
    store.close()


@_KINDS
def test_an_answer_an_earlier_upgrade_dropped_is_picked_up_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A build before #3013 left the answer unwritten and its field settled.
    The record still holds it, so the next upgrade's check carries it."""
    store = asking_store(tmp_path)
    decision = _answer(store, kind)
    with monkeypatch.context() as before:
        before.setattr(
            question_check_runner,
            "check_question",
            lambda *_args: QuestionStep("question_changed"),
        )
        store = _again(store, _agreed(), "upgrade")
    assert checked_answers(store) == {"title": "question_changed"}
    assert _waiting(store) == []

    store = _again(store, _agreed(publisher="Later"), "upgrade")
    assert checked_answers(store) == {"title": "carried"}
    assert [value.selected_value for value in _waiting(store)] == [
        decision.selected_value
    ]
    store.close()


@_ACROSS
@_KINDS
def test_a_waiting_answer_asks_again_over_another_library_title(
    tmp_path: Path, kind: str, across: str
) -> None:
    """The library no longer holds the title the owner saw, so their answer is
    not written over it, and the title asks although it offers no choice."""
    store = asking_store(tmp_path)
    decision = _answer(store, kind)
    store = _again(store, _agreed("Moved Name"), across)

    assert _offers_nothing(store)
    assert checked_answers(store) == {"title": "target_changed"}
    title = _title(store)
    assert title["classification"] == "needs_attention"
    assert title["asked_again"]["reason"] == "target_changed"
    assert title["decision_actions"] == []
    assert title["owner_control"] is not None
    assert _in_attention(store)
    assert _note(store, decision) == "asked_again_value"
    assert _waiting(store) == []
    assert_record_recomputes(store.repository._connection)

    # It keeps asking until it is answered, and a typed value answers it.
    store = _again(store, _agreed("Moved Name", "Later"), across)
    assert _in_attention(store)
    assert _title(store)["classification"] == "needs_attention"
    store.decide("owner_entered", {"kind": "text", "value": "Typed Again"})
    assert not _in_attention(store)
    assert _title(store)["classification"] == "human_recorded"
    assert [value.selected_value["value"] for value in _waiting(store)] == [
        "Typed Again"
    ]
    store.close()


@_ACROSS
def test_a_lost_answer_is_settled_by_keeping_the_library_title(
    tmp_path: Path, across: str
) -> None:
    store = asking_store(tmp_path)
    _answer(store, "accepted")
    store = _again(store, _agreed("Moved Name"), across)
    assert _in_attention(store)
    store.decide("pin")
    assert not _in_attention(store)
    store = _again(store, _agreed("Moved Name", "Later"), across)
    assert not _in_attention(store)
    store.close()


@_ACROSS
@_KINDS
def test_a_waiting_answer_the_library_already_holds_is_not_asked(
    tmp_path: Path, kind: str, across: str
) -> None:
    """It has nothing to write, so it is settled and never counted as a
    prepared change, until the library holds another title."""
    store = asking_store(tmp_path)
    decision = _answer(store, kind)
    value = str(decision.selected_value["value"])
    for publisher in ("Second", "Third"):
        store = _again(store, _agreed(value, publisher), across)
        assert checked_answers(store) == {"title": "question_changed"}
        assert _title(store)["classification"] == "human_recorded"
        assert not _in_attention(store)
        assert _waiting(store) == []
        assert store.repository.pending_field_effect_decision_counts() == ()
        assert_record_recomputes(store.repository._connection)

    store = _again(store, _agreed("Moved Name", "Fourth"), across)
    assert checked_answers(store) == {"title": "target_changed"}
    assert _in_attention(store)
    assert _waiting(store) == []

    # Back at the title the owner saw, the answer waits to be written again.
    store = _again(store, _agreed(publisher="Fifth"), across)
    assert checked_answers(store) == {"title": "carried"}
    assert not _in_attention(store)
    assert [item.selected_value for item in _waiting(store)] == [
        decision.selected_value
    ]
    store.close()


@_ACROSS
@_KINDS
def test_a_waiting_answer_whose_write_stopped_asks_again(
    tmp_path: Path, kind: str, across: str
) -> None:
    """The library held another title when the write was sent, so the write
    stopped for the owner. It asks although the seen title is back."""
    store = asking_store(tmp_path)
    decision = _answer(store, kind)
    # Unseeded, the fake library does not hold the title the plan replaces.
    stopped = store.service.apply(store.plan(decision, seed=False).plan.plan_id)
    assert (stopped.state, stopped.failure) == ("stale", "target_changed")
    store = _again(store, _agreed(), across)

    assert _offers_nothing(store)
    assert checked_answers(store) == {"title": "asked_again"}
    assert _title(store)["classification"] == "needs_attention"
    assert _in_attention(store)
    assert _note(store, decision) == "asked_again"
    assert _waiting(store) == []
    assert store.patches == []
    assert_record_recomputes(store.repository._connection)
    store.close()


@_ACROSS
@pytest.mark.parametrize("changed", (True, False), ids=("new_choices", "same_choices"))
def test_choices_that_come_back_are_compared_with_the_ones_answered(
    tmp_path: Path, changed: bool, across: str
) -> None:
    """A review that offers nothing carries the answer with its own question,
    so the next one that offers a choice compares that."""
    store = asking_store(tmp_path)
    _answer(store, "accepted")
    store = _again(store, _agreed(), across)
    assert checked_answers(store) == {"title": "carried"}
    store = _again(
        store,
        rewritten(
            title_group_book(
                titles=("Plain Work", "Third Work" if changed else "Other Work"),
            ),
            publisher="Later",
        ),
        across,
    )
    assert checked_answers(store) == {
        "title": "question_changed" if changed else "carried"
    }
    assert _in_attention(store) is changed
    assert bool(_waiting(store)) is not changed
    store.close()


@_ACROSS
def test_a_kept_title_stays_settled_where_nothing_is_offered(
    tmp_path: Path, across: str
) -> None:
    """A keep has nothing to write, so a review without a choice settles it."""
    store = asking_store(tmp_path)
    store.publish(title_group_book())
    store.decide("keep_current")
    for held in (_HELD, "Moved Name"):
        store = _again(store, _agreed(held), across)
        assert _title(store)["classification"] != "needs_attention"
        assert not _in_attention(store)
    store.close()


@_ACROSS
def test_a_lost_answer_on_ignore_neither_asks_nor_reads_as_decided(
    tmp_path: Path, across: str
) -> None:
    """A field on Ignore never asks, but its page no longer names a decision
    that will not be written."""
    store = asking_store(tmp_path)
    decision = _answer(store, "accepted")
    activate_policy(store, title_profile("Ignored", "ignore"), ASKED, "ebooks")
    store = _again(store, _agreed("Moved Name"), across)

    assert checked_answers(store) == {"title": "target_changed"}
    assert not _in_attention(store)
    title = _title(store)
    assert title["classification"] not in {"needs_attention", "human_recorded"}
    assert _note(store, decision) is None
    assert _waiting(store) == []
    store.close()
