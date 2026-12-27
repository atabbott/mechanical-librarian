"""Read an Activity ledger as the web transport does, and the decisions it lists."""

from __future__ import annotations

import json
from typing import Any, cast

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence.activity_facts import ActivityFactStore
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.interfaces.web.app import _ActivityResponse
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.field_effects import _EffectEnvironment, metadata_report
from tests.support.proposal_evidence import _target_work_candidate, _target_work_report


def _ledger(
    environment: _EffectEnvironment, *, search: str | None = None
) -> list[dict[str, object]]:
    """Read the ledger exactly as the web transport reads it.

    The collaborators here are the ones ``bootstrap.composition`` supplies for
    the activity-only application, so the projection under assertion is the one
    the running product serves rather than a convenient stand-in.
    """

    def application(repository):
        return ContinuousGuardedApplication(
            repository,
            {},
            {},
            PersistedFieldEffectAuthority(repository),
            (("primary", "books"),),
            lambda: 2_000,
            lambda *_: None,
            activity_only=True,
        )

    reader = open_repository(
        environment.database_path,
        create=False,
        authority=environment.repository.authority,
    )
    try:
        reader.configure_activity_page_reader(
            ActivityFactStore(
                environment.database_path.with_name("activity-facts.sqlite")
            )
        )
        reader.initialize_activity_facts()
        actual = application(reader).activity(search=search)
        assert actual == application(environment.repository).activity(search=search)
        events = actual["events"]
        assert isinstance(events, list)
        return events
    finally:
        reader.close()


def _facts(event: dict[str, object]) -> dict[str, str]:
    evidence = event["evidence"]
    assert isinstance(evidence, list)
    return {str(item["label"]): str(item["value"]) for item in evidence}


def _automatic_no_change_decisions(
    environment: _EffectEnvironment, *, qualified: bool
) -> tuple[AutomaticDecision, ...]:
    report, category, option, destination = _automatic_no_change_inputs("exact_title")
    decisions = _automatic_decisions(
        environment, report, category, option, qualified=qualified
    )
    assert not decisions or any(
        value.destination == destination and value.outcome == "keep_current"
        for value in decisions
    )
    return decisions


def _automatic_candidate_decision(
    environment: _EffectEnvironment,
    *,
    authority: str = "hardcover",
) -> AutomaticDecision:
    report = _target_work_report(
        (
            (
                "catalogue",
                authority,
                (_target_work_candidate("catalogue", "edition-1", "work-1"),),
                True,
            ),
        )
    )
    decisions = _automatic_decisions(
        environment,
        report,
        "description_fill",
        "safe_plain_text",
        qualified=True,
    )
    return next(
        value
        for value in decisions
        if value.destination == "description" and value.outcome == "candidate"
    )


def _qualified_no_change_decision(environment: _EffectEnvironment) -> AutomaticDecision:
    decisions = _automatic_no_change_decisions(environment, qualified=True)
    return next(value for value in decisions if value.destination == "title")


def _admitted_case(environment: _EffectEnvironment) -> tuple[ReviewCase, dict]:
    """Admit one real review case and return it with an undecided proposal."""
    report = metadata_report("Old title", "1", "2", item_id="book-1")
    environment.repository.publish(report, lambda: True)
    proposal_set = evaluate_report(report)
    environment.repository.publish_proposal(proposal_set)
    case_id = json.loads(environment.repository.admit_review_case(proposal_set))[
        "review_case_id"
    ]
    case = ReviewCase.create_from_data(
        json.loads(environment.repository.get_review_case(case_id))["case"]
    )
    proposal = next(
        value
        for value in case.proposals
        if value["result"]["outcome"] == "unresolved_choice"
    )
    return case, proposal


def _application(repository: object) -> ContinuousGuardedApplication:
    store = cast(Any, repository)
    return ContinuousGuardedApplication(
        store,
        {},
        {},
        PersistedFieldEffectAuthority(store),
        (("primary", "books"),),
        lambda: 2_000,
        lambda *_: None,
        activity_only=True,
    )


def _activity(
    environment: _EffectEnvironment, *, search: str | None = None
) -> dict[str, object]:
    """Read Activity as the web transport does, from a fresh page reader too."""
    reader = open_repository(
        environment.database_path,
        create=False,
        authority=environment.repository.authority,
    )
    try:
        reader.configure_activity_page_reader()
        actual = _application(reader).activity(search=search)
        assert actual == _application(environment.repository).activity(search=search)
        # The response model admits exactly the notes the read produces.
        _ActivityResponse.model_validate(actual)
        return actual
    finally:
        reader.close()


def _events(
    environment: _EffectEnvironment, *, search: str | None = None
) -> list[dict[str, object]]:
    events = _activity(environment, search=search)["events"]
    assert isinstance(events, list)
    return events
