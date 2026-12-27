"""Activity notes: what current state adds to a row without changing it (#1711).

A row's result is history: "Accepted" stays true after the work returns to
earlier content, and "Planned" stays true after the owner leaves Automatic.
What the owner needs to know now is a note beside that result: the field is
asking again, or the write is held. Notes are read per returned page from
current state, so the cached page and the search text never hold them.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, cast

import pytest

from mechanical_librarian.application.operations import aggregate_incidents, needs_owner
from mechanical_librarian.domain.automatic_decision import (
    F19A_QUALIFICATION_MANIFEST_SHA256,
    AutomaticDecision,
)
from mechanical_librarian.domain.field_effect import FIELD_EFFECT_RETRY_ROUNDS
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.interfaces.web.app import _ActivityResponse
from tests.support.activity_ledger_reads import _activity, _application, _events
from tests.support.audiobook_pair import _pair_lane, audiobook_pair  # noqa: F401
from tests.support.field_effects import (  # noqa: F401
    CAPABILITY,
    DEPENDENCY,
    _authorize,
    _EffectEnvironment,
    effects,
    envelope,
    metadata_report,
)
from tests.support.owner_field_record import resume
from tests.support.owner_links import WORK_LINK, set_link
from tests.support.prepared_library import accept


def _admit(
    environment: _EffectEnvironment,
    title: str,
    content: str,
    *,
    item_id: str = "book-1",
) -> ReviewCase:
    report = metadata_report(title, content, content, item_id=item_id)
    environment.repository.publish(report, lambda: True)
    proposal_set = evaluate_report(report)
    environment.repository.publish_proposal(proposal_set)
    case_id = json.loads(environment.repository.admit_review_case(proposal_set))[
        "review_case_id"
    ]
    return ReviewCase.create_from_data(
        json.loads(environment.repository.get_review_case(case_id))["case"]
    )


def _title_proposal(case: ReviewCase) -> dict:
    return next(
        value
        for value in case.proposals
        if value["result"]["outcome"] == "unresolved_choice"
    )


def _decide(environment: _EffectEnvironment, case: ReviewCase, key: str) -> str:
    proposal = _title_proposal(case)
    decision = HumanDecision.create(
        case,
        proposal_id=proposal["proposal_id"],
        target_fingerprint=case.target_fingerprint,
        destination=proposal["destination"],
        actor="owner",
        outcome="accept",
        selected_value=proposal["result"]["alternatives"][0]["value"],
        idempotency_key=key,
        occurred_at=1_000,
    )
    environment.repository.record_human_decision(decision)
    return decision.decision_id


def _withdraw(environment: _EffectEnvironment, case: ReviewCase, key: str) -> str:
    proposal = _title_proposal(case)
    decision = HumanDecision.create(
        case,
        proposal_id=proposal["proposal_id"],
        target_fingerprint=case.target_fingerprint,
        destination=proposal["destination"],
        actor="owner",
        outcome="withdraw",
        selected_value=None,
        idempotency_key=key,
        occurred_at=1_600,
    )
    environment.repository.record_human_decision(decision)
    return decision.decision_id


def _owner_notes(environment: _EffectEnvironment) -> dict[str, str | None]:
    return {
        str(event["event_id"]): cast("str | None", event["note"])
        for event in _events(environment)
        if str(event["event_id"]).startswith("human_decision_event_")
    }


def _set_posture(environment: _EffectEnvironment, posture: str) -> None:
    connection = sqlite3.connect(environment.database_path)
    try:
        with connection:
            connection.execute(
                "UPDATE metadata_policy_state SET posture=? WHERE singleton=1",
                (posture,),
            )
    finally:
        connection.close()


def test_a_choice_under_a_new_episode_reads_as_asked_again(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    first = _admit(effects, "Old title", "1")
    _decide(effects, first, "notes-owner-0001")
    (current,) = _owner_notes(effects).items()
    # A choice on the current case still counts.
    assert current[1] is None

    second = _admit(effects, "Other title", "2")
    assert second.review_case_id != first.review_case_id
    # On a superseded case the choice is history, not a field asking again.
    assert set(_owner_notes(effects).values()) == {None}

    # The work returns to the first content: the same case, a new episode.
    # Until the question check reaches the answer, nothing asks again.
    returned = _admit(effects, "Old title", "1")
    assert returned.review_case_id == first.review_case_id
    assert _owner_notes(effects) == {current[0]: None}

    # The episode asks the same question, so the check carries the answer:
    # the field is not asked again, and the carried row has no row of its
    # own (#2039 V24, V26).
    assert effects.repository.retry_question_checks(None, 1_500) == 1
    assert effects.repository._connection.execute(
        "SELECT outcome FROM carry_outcomes"
    ).fetchall() == [("carried",)]
    assert _owner_notes(effects) == {current[0]: None}

    # Withdrawing the carried answer restores the first choice, no longer
    # carried, so the field asks again: its row says why, and search never
    # reads the note (#2039 3.3).
    _withdraw(effects, returned, "notes-owner-withdraw")
    notes = _owner_notes(effects)
    assert notes[current[0]] == "asked_again_withdrawn"
    assert set(notes.values()) == {"asked_again_withdrawn", None}
    for words in ("asked again", "asked_again", "asked_again_withdrawn"):
        assert _events(effects, search=words) == []

    # A choice made in the new episode counts, and no row has a note.
    _decide(effects, returned, "notes-owner-0002")
    notes = _owner_notes(effects)
    assert set(notes.values()) == {None}
    assert len(notes) == 3


def _automatic_plan(effects: _EffectEnvironment) -> str:  # noqa: F811
    case = _admit(effects, "Old title", "1")
    proposal = _title_proposal(case)
    automatic = AutomaticDecision.create(
        review_case_id=case.review_case_id,
        report_id=case.report_id,
        proposal_set_id=case.proposal_set_id,
        proposal_id=proposal["proposal_id"],
        target_fingerprint=case.target_fingerprint,
        destination=proposal["destination"],
        outcome="candidate",
        candidate_id="alternative_" + "f" * 64,
        resolved_policy_id="resolved_policy_" + "0" * 64,
        policy_generation=1,
        rule_id="shadow_rule_" + "1" * 64,
        policy_category="title_layout",
        policy_option="preserve",
        qualification_manifest_sha256=F19A_QUALIFICATION_MANIFEST_SHA256,
        source_outcome_id="shadow_outcome_" + "3" * 64,
        bundle_id="automatic_bundle_" + "4" * 64,
        occurred_at=1,
    )
    effects.authority.automatic_values[automatic.decision_id] = envelope(
        "title", "Automatic pick"
    )
    _authorize(effects, automatic, work_id="book-1")
    planned = effects.service.plan(
        automatic,
        connection="primary",
        library="books",
        work_id="book-1",
        destination=proposal["destination"],
        pre_value="Old title",
        desired_value=envelope("title", "Automatic pick"),
        target_fingerprint=case.target_fingerprint,
        target_version="version-1",
        dependency_digests=(DEPENDENCY,),
        capability_digest=CAPABILITY,
    )
    assert planned is not None
    effects.target.seed(planned.plan)
    return planned.plan.plan_id


def _automatic_rows(effects: _EffectEnvironment) -> list[dict[str, object]]:  # noqa: F811
    return [event for event in _events(effects) if event["category"] == "automatic"]


def test_a_planned_automatic_write_reads_as_held_while_automatic_is_off(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    _automatic_plan(effects)
    (planned,) = _automatic_rows(effects)
    assert planned["state"] == "planned"
    assert planned["note"] is None

    before = _activity(effects)
    for posture in ("preview", "review"):
        _set_posture(effects, posture)
        after = _activity(effects)
        (held,) = _automatic_rows(effects)
        assert held["note"] == "held_back"
        # The note is the only thing a posture switch changes on the page.
        assert [
            {key: value for key, value in event.items() if key != "note"}
            for event in after["events"]
        ] == [
            {key: value for key, value in event.items() if key != "note"}
            for event in before["events"]
        ]
        # The counts already left the held write out of what is waiting; the
        # row now says why instead of reading "Planned" alone.
        assert after["counts"] == {}

    _set_posture(effects, "automatic")
    (planned,) = _automatic_rows(effects)
    assert planned["note"] is None


def test_a_verified_automatic_write_is_not_held(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    plan_id = _automatic_plan(effects)
    effects.service.apply(plan_id)
    _set_posture(effects, "preview")
    rows = _automatic_rows(effects)
    assert [row["state"] for row in rows] == ["verified"]
    assert {row["note"] for row in rows} == {None}


def test_search_never_reads_a_note(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    _automatic_plan(effects)
    _set_posture(effects, "preview")
    assert _automatic_rows(effects)[0]["note"] == "held_back"
    for words in (
        "held",
        "held_back",
        "asked again",
        "asked_again",
        "Automatic is off",
    ):
        assert _events(effects, search=words) == []


def test_only_the_returned_case_s_choice_is_asked_again(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    other = _admit(effects, "Other book", "9", item_id="book-2")
    _decide(effects, other, "notes-other-0001")
    first = _admit(effects, "Old title", "1")
    _decide(effects, first, "notes-owner-0001")
    _admit(effects, "Other title", "2")
    returned = _admit(effects, "Old title", "1")
    assert returned.review_case_id == first.review_case_id
    assert effects.repository.retry_question_checks(None, 1_500) == 1
    # Withdrawing the carried answer asks the returned case's field again.
    _withdraw(effects, returned, "notes-owner-withdraw")
    notes = sorted(_owner_notes(effects).values(), key=lambda value: value or "")
    # The other work's choice still counts; only the returned case asks
    # again, and the withdrawal itself has no note.
    assert notes == [None, None, "asked_again_withdrawn"]


def _stop_pair(pair: Any, failure: str = "retry_exhausted", rounds: int = 1) -> None:
    plan_id = pair.plan().plan.plan_id
    clock = pair.env.clock
    pair.repo.transition_field_effect(plan_id, "planned", "stale", clock(), failure)
    for _ in range(rounds - 1):
        clock.value += 2 * 86_400
        assert pair.repo.revive_due_field_effect_retries(clock()) == 1
        pair.repo.transition_field_effect(
            plan_id, "retryable", "stale", clock(), failure
        )
    clock.value += 10


def _answer_pair(pair: Any, destination: str, outcome: str) -> None:
    """The owner accepts or keeps one field of the pair on the work's page."""
    case = ReviewCase.create_from_data(
        json.loads(pair.repo.get_review_case(pair.case_id))["case"]
    )
    key = f"owner-pair-{destination}"
    if outcome == "accept":
        decision = accept(case, destination, key, pair.env.clock())
    else:
        proposal = next(
            value for value in case.proposals if value["destination"] == destination
        )
        decision = HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination=destination,
            actor="owner",
            outcome=outcome,
            selected_value=None,
            idempotency_key=key,
            occurred_at=pair.env.clock(),
        )
    pair.repo.record_human_decision(decision)
    pair.env.clock.value += 10


def _pair_row(pair: Any) -> tuple[object, object, object]:
    """The state, failure and note of the pair's own row, as the page shows it."""
    page = _application(pair.repo).activity()
    # The response model admits exactly the notes the read produces.
    _ActivityResponse.model_validate(page)
    ((state, failure, note),) = [
        (event["state"], event["failure"], event["note"])
        for event in cast("list[dict[str, object]]", page["events"])
        if event["field_label"] == "Title and subtitle"
    ]
    return state, failure, note


def _run_pair(pair: Any) -> None:
    lane = _pair_lane(pair)
    lane.wake()
    for _ in range(20):
        if not lane.run_cycle():
            return
    pytest.fail("the writer did not come to rest")


@pytest.mark.parametrize("outcome", ("accept", "keep_current"))
@pytest.mark.parametrize(
    ("rounds", "before"),
    ((1, "retry_waiting"), (FIELD_EFFECT_RETRY_ROUNDS, "retry_stopped")),
)
def test_a_title_left_when_its_pair_stopped_says_so_until_it_is_chosen(
    audiobook_pair: Any,  # noqa: F811
    rounds: int,
    before: str,
    outcome: str,
) -> None:
    """The owner answers only the subtitle of a stopped pair, so nothing
    writes the title: its row says so until the title is chosen (#2270)."""
    pair = audiobook_pair
    _stop_pair(pair, rounds=rounds)
    assert _pair_row(pair) == ("stale", "retry_exhausted", before)

    _answer_pair(pair, "subtitle", outcome)
    _run_pair(pair)
    pair.env.clock.value += 9 * 86_400
    assert pair.repo.revive_due_field_effect_retries(pair.env.clock()) == 0
    assert _pair_row(pair) == ("stale", "retry_exhausted", "title_stopped")
    # Only the row says it: the counts and the owner's health answer do not.
    summary = pair.repo.field_effect_activity_summary()
    assert (summary["retry_waiting"], summary["owner_action_required"]) == (0, 0)
    signals = pair.repo.owner_stop_snapshot()["signals"]
    assert not needs_owner(aggregate_incidents(signals))

    _answer_pair(pair, "title", "accept")
    assert _pair_row(pair) == ("stale", "retry_exhausted", None)
    _run_pair(pair)
    assert pair.patches()[-1] == {"metadata": {"title": "Synthetic Journey"}}


def test_a_title_left_when_its_pair_stopped_is_tried_again_after_resume(
    audiobook_pair: Any,  # noqa: F811
) -> None:
    pair = audiobook_pair
    _stop_pair(pair, rounds=FIELD_EFFECT_RETRY_ROUNDS)
    _answer_pair(pair, "subtitle", "keep_current")
    assert _pair_row(pair)[2] == "title_stopped"
    assert resume(pair.repo, pair.case_id, "subtitle", pair.env.clock())
    assert _pair_row(pair)[2] == "retry_stopped"


def test_a_pair_planned_when_its_subtitle_was_chosen_says_the_title_was_left(
    audiobook_pair: Any,  # noqa: F811
) -> None:
    """The pair had not stopped yet: it is planned again without a current
    subtitle, and its claim refuses it (#2270)."""
    pair = audiobook_pair
    pair.plan()
    _answer_pair(pair, "subtitle", "accept")
    assert _pair_row(pair) == ("superseded", "authority_superseded", None)
    _run_pair(pair)
    assert _pair_row(pair) == ("stale", "authority", "title_stopped")
    assert pair.patches() == [{"metadata": {"subtitle": "A Tale of Courage"}}]


@pytest.mark.parametrize(
    ("failure", "answered"),
    (
        # The mirror: the title was chosen and the subtitle was left.
        ("retry_exhausted", "title"),
        # Both automatic rows already say the owner's choice holds them.
        ("consent", "subtitle"),
        # The title may already have been written.
        ("third_value", "subtitle"),
    ),
)
def test_a_stopped_pair_that_left_no_unwritten_title_says_nothing(
    audiobook_pair: Any,  # noqa: F811
    failure: str,
    answered: str,
) -> None:
    pair = audiobook_pair
    _stop_pair(pair, failure)
    _answer_pair(pair, answered, "keep_current")
    assert _pair_row(pair) == ("stale", failure, None)


def test_a_title_left_when_its_pair_stopped_waits_for_a_changed_book_link_first(
    audiobook_pair: Any,  # noqa: F811
) -> None:
    pair = audiobook_pair
    _stop_pair(pair)
    _answer_pair(pair, "subtitle", "keep_current")
    set_link(pair.repo._connection, pair.report, WORK_LINK)
    assert _pair_row(pair)[2] == "waiting_for_link"
    set_link(pair.repo._connection, pair.report, None)
    assert _pair_row(pair)[2] == "title_stopped"
