"""An answer saved while its field's write is being planned (#2663, #2664).

The write worker reads a pending decision, checks its field against
Audiobookshelf, and then records its plan. An answer for the same field that
commits in between closes the plans it finds, and the one being formed does not
exist yet. Recording that plan must then refuse the replaced decision: an
automatic decision the owner has answered over, or an owner's earlier answer
the record no longer names. Otherwise the plan stops at its claim and Activity
counts a write to retry that never ends, or the owner's earlier answer is
written over the one they chose last.

The harness is the prepared library of `tests/support/prepared_library.py`,
with the owner's answer committed from inside the capability check, the
worker's step between reading the decision and recording its plan.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mechanical_librarian.adapters.field_effect_fakes import FakeTargetService
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import (
    CapabilityObservation,
    TargetEffectResult,
)
from mechanical_librarian.domain.field_effect import FieldEffectPlan
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.prepared_library import Library, accept, applier, planned
from tests.support.prepared_library import library as library
from tests.support.waiting_writes import owner_decision_id
from tests.unit.test_field_effects import audiobook_pair as audiobook_pair
from tests.unit.test_field_effects import effects as effects


def _answer_while_checking(
    scheduler: ContinuousGuardedApplication,
    destination: str,
    answer: Callable[[], HumanDecision],
) -> list[HumanDecision]:
    """Commit `answer` the first time the worker checks `destination`."""
    capability = scheduler._capabilities[("primary", "ebooks")]
    observe = capability.observe
    answered: list[HumanDecision] = []

    def racing(plan: FieldEffectPlan) -> CapabilityObservation:
        if not answered and plan.destination == destination:
            answered.append(answer())
        return observe(plan)

    capability.observe = racing  # type: ignore[method-assign]  # reason: the check between reading a decision and recording its plan is the window under test.
    return answered


def _sent(target: FakeTargetService) -> list[str]:
    sent: list[str] = []
    apply = target.apply

    def counted(plan: FieldEffectPlan) -> TargetEffectResult:
        sent.append(plan.plan_id)
        return apply(plan)

    target.apply = counted  # type: ignore[method-assign]  # reason: counting sends proves what was written.
    return sent


def _settle(
    library: Library, scheduler: ContinuousGuardedApplication, target: FakeTargetService
) -> None:
    for _ in range(4):
        library.now[0] += 1
        scheduler.schedule()
        for operation in planned(library).values():
            if operation.state == "planned":
                target.seed(operation.plan)
        scheduler.wake()
        scheduler._run_until_idle()


def _plans(library: Library) -> list[tuple[str, str, object]]:
    return [
        (str(decision_id), str(state), failure)
        for decision_id, state, failure in library.root._connection.execute(
            "SELECT decision_id,state,json_extract(document,'$.failure') "
            "FROM field_effects ORDER BY rowid"
        )
    ]


def _retrying(scheduler: ContinuousGuardedApplication) -> object:
    waiting = scheduler._consent_state()["waiting"]
    assert isinstance(waiting, dict)
    return waiting["retrying"]


def test_an_owner_answer_during_planning_replaces_the_automatic_write(
    library: Library, tmp_path: Path
) -> None:
    automatic = library.automatic()
    library.root.grant_field_effect_consents("primary", ("ebooks",), ("authors",), 12)
    scheduler, _, target = applier(library, tmp_path)
    sent = _sent(target)

    def choose() -> HumanDecision:
        decision = accept(library.case(), "authors", "owner-choice-in-the-race", 13)
        library.root.record_human_decision(decision)
        return decision

    answered = _answer_while_checking(scheduler, "authors", choose)
    library.now[0] = 13
    scheduler.schedule()
    _settle(library, scheduler, target)

    (owner,) = answered
    # The replaced automatic decision planned nothing and holds no authority;
    # the owner's answer was written once.
    assert _plans(library) == [(owner.decision_id, "verified", None)]
    assert library.root._connection.execute(
        "SELECT count(*) FROM field_effect_authorities WHERE decision_id=?",
        (automatic.decision_id,),
    ).fetchone() == (0,)
    assert len(sent) == 1
    assert _retrying(scheduler) == 0
    # Skipping it is no failure of the worker.
    assert scheduler._failed_decision is None


def test_an_owner_answer_replaced_during_planning_is_never_written(
    library: Library, tmp_path: Path
) -> None:
    first = owner_decision_id(library)
    (destination,) = library.root._connection.execute(
        "SELECT destination FROM human_decisions WHERE decision_id=?", (first,)
    ).fetchone()
    scheduler, _, target = applier(library, tmp_path)
    sent = _sent(target)

    def keep_current() -> HumanDecision:
        case = library.case()
        proposal = next(
            value for value in case.proposals if value["destination"] == destination
        )
        decision = HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination=str(destination),
            actor="owner",
            outcome="keep_current",
            selected_value=None,
            idempotency_key="keep-current-in-the-race",
            occurred_at=13,
        )
        library.root.record_human_decision(decision)
        return decision

    answered = _answer_while_checking(scheduler, str(destination), keep_current)
    library.now[0] = 13
    scheduler.schedule()
    _settle(library, scheduler, target)

    assert len(answered) == 1
    # The earlier accept is never planned or sent: the owner chose to keep
    # the current value, which needs no write.
    assert _plans(library) == []
    assert sent == []
    assert _retrying(scheduler) == 0
    assert scheduler._failed_decision is None


def _subtitle_answer(pair: Any, outcome: str, key: str) -> HumanDecision:
    case = ReviewCase.create_from_data(
        json.loads(pair.repo.get_review_case(pair.case_id))["case"]
    )
    proposal = next(
        value for value in case.proposals if value["destination"] == "subtitle"
    )
    return HumanDecision.create(
        case,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination="subtitle",
        actor="owner",
        outcome=outcome,
        selected_value=None,
        idempotency_key=key,
        occurred_at=pair.env.clock(),
    )


def test_a_title_whose_subtitle_answer_was_withdrawn_still_plans_its_pair(
    audiobook_pair: Any,
) -> None:
    """Only the decision a plan is made from is checked (#2663 review).

    The withdrawn subtitle answer's rows still keep Automatic off the
    subtitle, so the companion alone would read as replaced; the title is
    still pending, and its pair plans and is written as before.
    """
    pair = audiobook_pair
    pair.repo.record_human_decision(
        _subtitle_answer(pair, "keep_current", "owner-command-00000001")
    )
    pair.env.clock.value += 1
    pair.repo.record_human_decision(
        _subtitle_answer(pair, "withdraw", "owner-command-00000002")
    )
    lane = ContinuousGuardedApplication(
        pair.repo,
        {("primary", "audio"): pair.service},
        {("primary", "audio"): pair.env.capabilities},
        pair.authority,
        (("primary", "audio"),),
        pair.env.clock,
        lambda *_: None,
    )

    assert lane.schedule() == 1
    assert lane._failed_decision is None
    (plan_id,) = pair.repo._connection.execute(
        "SELECT plan_id FROM field_effects WHERE destination='title'"
    ).fetchone()
    assert pair.service.apply(plan_id).state == "verified"
