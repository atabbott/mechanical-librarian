"""Count what the fake library receives, and queue automatic tag writes."""

from __future__ import annotations

import json

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.field_effect_fakes import FakeCapabilityObserver
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import GuardedFieldApplication
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.field_effect import FieldEffectOperation
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.field_effects import _EffectEnvironment
from tests.support.field_effects import effects as effects


def _sent(effects: _EffectEnvironment) -> list[str]:
    """Count every request the fake library receives, sent or refused."""
    sent: list[str] = []
    apply = effects.target.apply

    def counted(plan):
        sent.append(plan.plan_id)
        return apply(plan)

    effects.target.apply = counted  # type: ignore[method-assign]  # reason: the fake's write is the seam counted here, so a re-plan is proven to have issued no second request.
    return sent


def _kinds(effects: _EffectEnvironment, plan_id: str) -> list[tuple[str, object]]:
    return [
        (event["kind"], event["failure"])
        for event in map(
            json.loads, effects.repository.field_effect_event_documents(plan_id)
        )
    ]


def _probes(capabilities: FakeCapabilityObserver) -> list[str]:
    """Count every capability observation, the connection probe's included."""
    observed: list[str] = []
    observe = capabilities.observe

    def counted(plan):
        observed.append(plan.destination)
        return observe(plan)

    capabilities.observe = counted  # type: ignore[method-assign]  # reason: the observer is the probe traffic counted here.
    return observed


def _automatic_tags_lane(
    effects: _EffectEnvironment,
) -> tuple[
    AutomaticDecision,
    GuardedFieldApplication,
    FieldEffectOperation,
    ContinuousGuardedApplication,
]:
    report, category, option, _ = _automatic_no_change_inputs("genres_fill_empty")
    (decision,) = (
        value
        for value in _automatic_decisions(
            effects,
            report,
            category,
            option,
            qualified=True,
            also=(("tags", "fill_empty"),),
        )
        if value.outcome == "candidate"
    )
    authority = PersistedFieldEffectAuthority(effects.repository)
    effects.repository.grant_field_effect_consents("primary", ("ebooks",), ("tags",), 5)
    snapshot = authority.resolve(decision)
    key = (snapshot.connection, snapshot.library, snapshot.work_id, "tags")
    effects.target._values[key] = snapshot.pre_value
    effects.target._versions[key] = snapshot.target_version
    service = effects.persisted_service(effects.repository, effects.target, authority)
    lane = ContinuousGuardedApplication(
        effects.repository,
        {("primary", "ebooks"): service},
        {("primary", "ebooks"): effects.capabilities},
        authority,
        (("primary", "ebooks"),),
        effects.clock,
        lambda *_: None,
    )
    assert lane.schedule() == 1
    ((document,),) = effects.repository._connection.execute(
        "SELECT document FROM field_effects"
    ).fetchall()
    return decision, service, FieldEffectOperation.from_json(document), lane
