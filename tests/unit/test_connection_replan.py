"""A write staled by a lost connection is planned again, within a bound (#1402).

A plan that could not proceed only because Audiobookshelf was unreachable does
not consume its decision: once the connection is observed healthy the decision
is planned again through every guard, at most three times. A write that landed
before its confirmation failed is recorded `verified` from the next pre-read,
and nothing here ever sends again a write whose outcome is unknown.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

import httpx
import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.field_effect_fakes import FakeCapabilityObserver
from mechanical_librarian.adapters.library_services.audiobookshelf_field_effect import (
    AudiobookshelfFieldEffectCapabilities,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    MetadataReportError,
    open_repository,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
    _waiting_reasons,
)
from mechanical_librarian.application.field_effects import (
    CapabilityObservation,
    GuardedApplicationError,
    GuardedFieldApplication,
)
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.field_effect import (
    EffectAuthority,
    FieldEffectError,
    FieldEffectOperation,
    FieldEffectPlan,
    canonical_json,
)
from mechanical_librarian.domain.human_decision import HumanDecisionError
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.field_effects import (
    CAPABILITY,
    DEPENDENCY,
    _authorize,
    _current_case,
    _EffectEnvironment,
    _plan,
    _replan,
    envelope,
    metadata_report,
)
from tests.support.field_effects import (
    decision as effect_decision,
)
from tests.support.field_effects import (
    effects as effects,
)
from tests.support.genre_reports import genre_report, publish_genre_case
from tests.support.ledger_partition import copied_store, opens, run_regeneration
from tests.support.owner_values import OwnerStore
from tests.unit.test_activity_end_to_end import _facts, _ledger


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


def _plans(effects: _EffectEnvironment) -> list[tuple[str, str, str | None]]:
    return sorted(
        (operation.plan.destination, operation.state, operation.failure)
        for operation in map(
            effects.repository.get_field_effect,
            (
                row[0]
                for row in effects.repository._connection.execute(
                    "SELECT plan_id FROM field_effects"
                )
            ),
        )
    )


def _probes(capabilities: FakeCapabilityObserver) -> list[str]:
    """Count every capability observation, the connection probe's included."""
    observed: list[str] = []
    observe = capabilities.observe

    def counted(plan):
        observed.append(plan.destination)
        return observe(plan)

    capabilities.observe = counted  # type: ignore[method-assign]  # reason: the observer is the probe traffic counted here.
    return observed


def test_connection_stale_is_planned_again_with_its_own_identity(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id
    sent = _sent(effects)
    effects.capabilities.category = "connection_unavailable"
    stale = effects.service.apply(plan_id)
    assert (stale.state, stale.failure) == ("stale", "connection")
    effects.capabilities.category = "allowed"
    revived = _replan(effects, suffix="1")
    assert revived is not None
    assert (revived.plan.plan_id, revived.state, revived.attempt) == (
        plan_id,
        "planned",
        0,
    )
    assert revived.plan.created_at > operation.plan.created_at
    verified = effects.service.apply(plan_id)
    assert (verified.state, verified.failure, verified.attempt) == ("verified", None, 1)
    assert sent == [plan_id]
    assert _kinds(effects, plan_id) == [
        ("planned", None),
        ("stale", "connection"),
        ("planned", None),
        ("claimed", None),
        ("applying", None),
        ("verified", None),
    ]
    # The revival is a planning fact like any other: the store reopens over it.
    effects.repository.close()
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )

    effects.repository = open_repository(effects.database_path, create=False)
    assert effects.repository.get_field_effect(plan_id).to_data() == verified.to_data()


def test_a_lost_connection_on_the_pre_read_is_a_connection_stale(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="1")
    effects.target.unavailable_scope_next = "connection"
    stale = effects.service.apply(operation.plan.plan_id)
    assert (stale.state, stale.failure) == ("stale", "connection")
    revived = _replan(effects, suffix="1")
    assert revived is not None and revived.state == "planned"
    assert effects.service.apply(operation.plan.plan_id).state == "verified"


@pytest.mark.parametrize(
    "refusal",
    ("field_unavailable", "digest", "destination_read", "authority", "cover"),
)
def test_every_other_stale_stays_terminal_and_is_never_planned_again(
    effects: _EffectEnvironment, refusal: str
) -> None:
    if refusal == "cover":
        operation = _plan(
            effects,
            destination="cover",
            pre=None,
            desired="cover_" + "a" * 64,
            suffix="1",
        )
        # A cover waits for its connection like any field (#1415); a field
        # refusal still ends it.
        effects.capabilities.category = "field_unavailable"
    else:
        operation = _plan(effects, suffix="1")
    if refusal == "field_unavailable":
        effects.capabilities.category = "field_unavailable"
    elif refusal == "digest":
        effects.capabilities.digest = "e" * 64
    elif refusal == "destination_read":
        effects.target.unavailable_scope_next = "destination"
    elif refusal == "authority":
        effects.authority.revoked.add(operation.plan.authority.decision_id)
    stale = effects.service.apply(operation.plan.plan_id)
    expected = "authority" if refusal == "authority" else "capability"
    assert (stale.state, stale.failure) == ("stale", expected)
    events = _kinds(effects, operation.plan.plan_id)
    effects.capabilities.category = "allowed"
    effects.capabilities.digest = "c" * 64
    effects.authority.revoked.clear()
    if refusal == "cover":
        again = _replan(
            effects,
            destination="cover",
            pre=None,
            desired="cover_" + "a" * 64,
            suffix="1",
        )
    else:
        again = _replan(effects, suffix="1")
    assert again is not None
    assert (again.state, again.failure) == ("stale", expected)
    assert _kinds(effects, operation.plan.plan_id) == events
    # Beside it, a lost connection alone is the stale that releases.
    sibling = _plan(effects, destination="publisher", suffix="2")
    effects.capabilities.category = "connection_unavailable"
    assert effects.service.apply(sibling.plan.plan_id).failure == "connection"
    effects.capabilities.category = "allowed"
    revived = _replan(effects, destination="publisher", suffix="2")
    assert revived is not None and revived.state == "planned"


@pytest.mark.parametrize("guard", ("permission", "digest", "consent", "paused"))
def test_a_replanned_connection_stale_still_meets_every_guard(
    effects: _EffectEnvironment, guard: str
) -> None:
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id
    sent = _sent(effects)
    effects.capabilities.category = "connection_unavailable"
    assert effects.service.apply(plan_id).failure == "connection"
    effects.capabilities.category = "allowed"
    revived = _replan(effects, suffix="1")
    assert revived is not None and revived.state == "planned"
    # The connection is back, but the field is no longer writable as planned.
    if guard == "permission":
        effects.capabilities.category = "insufficient_permission"
    elif guard == "digest":
        effects.capabilities.digest = "e" * 64
    elif guard == "consent":
        effects.consent.revoked.add(operation.plan.consent.consent_id)
    else:
        effects.service.set_paused(True)
        with pytest.raises(GuardedApplicationError, match="paused"):
            effects.service.apply(plan_id)
        assert effects.service.status(plan_id).state == "planned"
        assert sent == []
        return
    refused = effects.service.apply(plan_id)
    expected = "consent" if guard == "consent" else "capability"
    assert (refused.state, refused.failure) == ("stale", expected)
    assert sent == []
    assert effects.target.read(operation.plan).value == "old"
    effects.capabilities.category = "allowed"
    effects.capabilities.digest = "c" * 64
    effects.consent.revoked.clear()
    assert _replan(effects, suffix="1").state == "stale"  # type: ignore[union-attr]


@pytest.mark.parametrize("path", ("direct", "after_outage"))
def test_a_landed_write_whose_read_back_failed_is_verified_without_a_second_write(
    effects: _EffectEnvironment, path: str
) -> None:
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id
    sent = _sent(effects)
    effects.target.fail_read_after_apply_for.add(plan_id)
    assert effects.service.apply(plan_id).state == "reconciling"
    unknown = effects.service.reconcile(plan_id)
    assert (unknown.state, unknown.failure) == ("retryable", "target_failure")
    effects.target.fail_reads_for.clear()
    if path == "after_outage":
        # An outage meets the unresolved plan first. Planning it again restores
        # the unresolved state, so the landed write is still recognised.
        effects.capabilities.category = "connection_unavailable"
        assert effects.service.apply(plan_id).failure == "connection"
        effects.capabilities.category = "allowed"
        revived = _replan(effects, suffix="1")
        assert revived is not None
        assert (revived.state, revived.failure, revived.attempt) == (
            "retryable",
            "target_failure",
            1,
        )
        assert revived.claim_token == unknown.claim_token
    verified = effects.service.apply(plan_id)
    assert (verified.state, verified.failure, verified.attempt) == ("verified", None, 1)
    assert sent == [plan_id]
    assert _kinds(effects, plan_id)[-2:] == [
        ("retryable", "target_failure"),
        ("verified", None),
    ]


@pytest.mark.parametrize("later", ("third_value", "read_lost"))
def test_an_unknown_outcome_is_never_sent_again(
    effects: _EffectEnvironment, later: str
) -> None:
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id
    sent = _sent(effects)
    effects.target.fail_read_after_apply_for.add(plan_id)
    effects.service.apply(plan_id)
    assert effects.service.reconcile(plan_id).state == "retryable"
    effects.target.fail_reads_for.clear()
    if later == "third_value":
        effects.target.drift(operation.plan, "third")
        result = effects.service.apply(plan_id)
        assert (result.state, result.failure) == ("stale", "target_changed")
    else:
        effects.target.unavailable_scope_next = "connection"
        result = effects.service.apply(plan_id)
        assert (result.state, result.failure) == ("stale", "connection")
        revived = _replan(effects, suffix="1")
        assert revived is not None and revived.state == "retryable"
        effects.target.drift(operation.plan, "third")
        assert effects.service.apply(plan_id).failure == "target_changed"
    assert sent == [plan_id]


@pytest.mark.parametrize(
    ("holds", "decision", "outcome"),
    (
        ("the_change", "replaced", ("verified", None)),
        ("the_change_restated", "replaced", ("stale", "authority")),
        ("the_value_before", "replaced", ("stale", "authority")),
        ("unreachable", "replaced", ("stale", "authority")),
        ("the_change_restated", "current", ("stale", "target_changed")),
    ),
    ids=(
        "landed",
        "restated",
        "unwritten",
        "unreachable",
        "restated_and_current",
    ),
)
def test_an_unknown_outcome_is_verified_only_by_the_change_as_it_was_written(
    effects: _EffectEnvironment,
    holds: str,
    decision: str,
    outcome: tuple[str, str | None],
) -> None:
    """A replaced decision's write is recorded only where the library shows
    it landed: the desired value at the version that write leaves (#1402).
    Anything else, or no answer, refuses it by its own reason."""
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id
    sent = _sent(effects)
    effects.target.fail_read_after_apply_for.add(plan_id)
    effects.service.apply(plan_id)
    assert effects.service.reconcile(plan_id).failure == "target_failure"
    effects.target.fail_reads_for.clear()
    if holds == "the_change_restated":
        effects.target._versions[effects.target._key(operation.plan)] = "another"
    elif holds == "the_value_before":
        effects.target.seed(operation.plan)
    elif holds == "unreachable":
        effects.target.unavailable_scope_next = "connection"
    if decision == "replaced":
        effects.authority.revoked.add(operation.plan.authority.decision_id)
    result = effects.service.apply(plan_id)
    assert (result.state, result.failure) == outcome
    assert sent == [plan_id]


def test_a_change_made_elsewhere_after_an_unwritten_send_is_not_taken_as_written(
    effects: _EffectEnvironment,
) -> None:
    """Its read-back showed the write had not landed, so the same value
    appearing later is somebody else's change."""
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id
    effects.target.ambiguous_next = "pre"
    assert effects.service.apply(plan_id).failure == "not_applied"
    effects.target.drift(operation.plan, operation.plan.desired_value)
    result = effects.service.apply(plan_id)
    assert (result.state, result.failure) == ("stale", "target_changed")


def test_a_revived_unsent_retry_takes_the_unrevived_guarded_path(
    effects: _EffectEnvironment,
) -> None:
    def unsent_retry(suffix: str) -> FieldEffectOperation:
        operation = _plan(effects, destination="publisher", suffix=suffix)
        effects.target.fail_next = True
        retry = effects.service.apply(operation.plan.plan_id)
        assert (retry.state, retry.failure) == ("retryable", "target_failure")
        return retry

    plain = unsent_retry("1")
    assert effects.service.apply(plain.plan.plan_id).state == "verified"
    revived_retry = unsent_retry("2")
    effects.capabilities.category = "connection_unavailable"
    assert effects.service.apply(revived_retry.plan.plan_id).failure == "connection"
    effects.capabilities.category = "allowed"
    revived = _replan(effects, destination="publisher", suffix="2")
    assert revived is not None
    assert (revived.state, revived.failure, revived.attempt, revived.claim_token) == (
        "retryable",
        "target_failure",
        revived_retry.attempt,
        revived_retry.claim_token,
    )
    finished = effects.service.apply(revived_retry.plan.plan_id)
    assert (finished.state, finished.attempt) == ("verified", 2)
    plain_events = _kinds(effects, plain.plan.plan_id)
    revived_events = _kinds(effects, revived_retry.plan.plan_id)
    # The same claim, request and read-back follow the restored retry.
    assert revived_events == [
        *plain_events[:4],
        ("stale", "connection"),
        ("retryable", "target_failure"),
        *plain_events[4:],
    ]


def test_retryable_reaches_verified_only_from_an_unknown_outcome(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="1")
    unknown = FieldEffectOperation(
        operation.plan, "retryable", 1, 5, "target_failure", "1" * 64
    )
    assert unknown.transition("verified", at=6).state == "verified"
    for failure in ("not_sent", "not_applied", None):
        with pytest.raises(FieldEffectError, match="invalid_transition"):
            FieldEffectOperation(
                operation.plan, "retryable", 1, 5, failure, "1" * 64
            ).transition("verified", at=6)
    with pytest.raises(FieldEffectError, match="invalid_transition"):
        FieldEffectOperation(operation.plan, updated_at=5).transition("verified", at=6)


@pytest.fixture
def owner(tmp_path: Path) -> Iterator[OwnerStore]:
    store = OwnerStore(tmp_path, None)
    try:
        yield store
    finally:
        store.close()


@pytest.mark.parametrize("superseded", ("during_claim", "after_recovery"))
def test_a_superseded_stranded_claim_sends_nothing_in_production(
    owner: OwnerStore, superseded: str
) -> None:
    case_id, _ = publish_genre_case(owner.repository, genre_report())
    owner.load(case_id)
    automatic = next(
        decision
        for raw in owner.repository.get_review_case_decisions(case_id)
        if (decision := AutomaticDecision.from_json(raw)).destination == "genres"
    )
    operation = owner.plan(automatic)
    plan_id = operation.plan.plan_id
    owner.repository.claim_field_effect(plan_id, "planned", "1" * 64, owner.clock())
    # While the claim stands the owner cannot replace the automatic choice;
    # superseding its authority leaves the claim it cannot interrupt in place.
    with pytest.raises(HumanDecisionError, match="already_decided"):
        owner.decide(
            "accept", {"kind": "list", "value": ["Fantasy"]}, destination="genres"
        )
    if superseded == "during_claim":
        assert owner.service.supersede(automatic.decision_id) == 0
    assert owner.service.recover_startup() == (1, 0, 0)
    returned = owner.service.status(plan_id)
    assert (returned.state, returned.failure) == ("retryable", "not_sent")
    if superseded == "during_claim":
        closed = owner.service.apply(plan_id)
        assert (closed.state, closed.failure) == ("stale", "authority")
    else:
        # Once the claim is returned the owner's decision supersedes it.
        owner.decide(
            "accept", {"kind": "list", "value": ["Fantasy"]}, destination="genres"
        )
        closed = owner.service.apply(plan_id)
        assert (closed.state, closed.failure) == ("superseded", "authority_superseded")
    assert owner.patches == []


def _description_and_tags_lane(
    effects: _EffectEnvironment, *, reachable: bool = True
) -> tuple[list[AutomaticDecision], ContinuousGuardedApplication]:
    report, category, option, _ = _automatic_no_change_inputs("genres_fill_empty")
    decisions = [
        value
        for value in _automatic_decisions(
            effects,
            report,
            category,
            option,
            qualified=True,
            also=(("description_fill", "safe_plain_text"), ("tags", "fill_empty")),
        )
        if value.outcome == "candidate"
    ]
    assert sorted(value.destination for value in decisions) == ["description", "tags"]
    authority = PersistedFieldEffectAuthority(effects.repository)
    effects.repository.grant_field_effect_consents(
        "primary", ("ebooks",), ("description", "tags"), 5
    )
    for decision in decisions:
        snapshot = authority.resolve(decision)
        key = (
            snapshot.connection,
            snapshot.library,
            snapshot.work_id,
            snapshot.destination,
        )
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
    if not reachable:
        effects.capabilities.category = "connection_unavailable"
    assert lane.schedule() == (2 if reachable else 0)
    return decisions, lane


def test_an_outage_across_passes_then_recovery_verifies_each_write_once(
    effects: _EffectEnvironment,
) -> None:
    _, lane = _description_and_tags_lane(effects)
    sent = _sent(effects)
    plan_ids = [
        row[0]
        for row in effects.repository._connection.execute(
            "SELECT plan_id FROM field_effects ORDER BY plan_id"
        )
    ]
    effects.capabilities.category = "connection_unavailable"
    for _ in range(4):
        lane._run_until_idle()
    assert [
        (
            effects.repository.get_field_effect(plan_id).state,
            effects.repository.get_field_effect(plan_id).failure,
        )
        for plan_id in plan_ids
    ] == [("stale", "connection")] * 2
    assert sent == []
    # Nothing but the poll's own pass observes the recovery.
    effects.capabilities.category = "allowed"
    lane._run_until_idle()
    assert [
        effects.repository.get_field_effect(plan_id).state for plan_id in plan_ids
    ] == ["verified"] * 2
    assert sorted(sent) == plan_ids
    for plan_id in plan_ids:
        assert [kind for kind, _ in _kinds(effects, plan_id)] == [
            "planned",
            "stale",
            "planned",
            "claimed",
            "applying",
            "verified",
        ]
    lane._run_until_idle()
    assert sorted(sent) == plan_ids
    assert effects.repository.pending_field_effect_decision_documents(100) == ()


def _answered_by(
    effects: _EffectEnvironment, handle: Callable[[httpx.Request], httpx.Response]
) -> None:
    """Observe through the real adapter, which decides whether the connection
    was reached; the fake keeps the digest these plans were made against."""
    service_side = AudiobookshelfFieldEffectCapabilities(
        client_factory=lambda: httpx.Client(transport=httpx.MockTransport(handle)),
        endpoint="https://abs.example.invalid",
        library_id="library-1",
    )

    def observe(plan: FieldEffectPlan) -> CapabilityObservation:
        answered = service_side.result(plan)
        return CapabilityObservation(
            answered.category, effects.capabilities.digest, answered.connection_reached
        )

    effects.capabilities.observe = observe  # type: ignore[method-assign]  # reason: the observer is the failing service under test.


@pytest.mark.parametrize("status", (500, 503))
def test_a_server_failing_every_item_keeps_each_waiting_decision_waiting(
    effects: _EffectEnvironment, status: int
) -> None:
    """A server that answers its identity check but fails every item request
    has answered for no book, so no waiting decision spends its bound (#1402)."""
    decisions, lane = _description_and_tags_lane(effects)
    sent = _sent(effects)
    effects.capabilities.category = "connection_unavailable"
    lane._run_until_idle()
    user = {
        "isActive": True,
        "permissions": {"update": True, "upload": True, "accessAllLibraries": True},
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/me":
            return httpx.Response(
                200, headers={"content-type": "application/json"}, json=user
            )
        return httpx.Response(status)

    _answered_by(effects, handle)
    for _ in range(8):
        lane._run_until_idle()
    assert _plans(effects) == [
        ("description", "stale", "connection"),
        ("tags", "stale", "connection"),
    ]
    assert [
        effects.repository.field_effect_connection_stales(decision.decision_id)
        for decision in decisions
    ] == [1, 1]
    assert sent == []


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


def _restore_authority(effects: _EffectEnvironment, decision_id: str) -> None:
    """Stand for the owner returning the field to automatic, which makes the
    automatic authority current again."""
    connection = effects.repository._connection
    (document,) = connection.execute(
        "SELECT document FROM field_effect_authorities WHERE decision_id=?",
        (decision_id,),
    ).fetchone()
    raw = json.loads(document)
    raw["current"] = True
    connection.execute(
        "UPDATE field_effect_authorities SET current=1,document=? WHERE decision_id=?",
        (json.dumps(raw, sort_keys=True, separators=(",", ":")), decision_id),
    )
    connection.commit()


@pytest.mark.parametrize("withdrawn", ("authority", "consent"))
@pytest.mark.parametrize("history", ("sent", "unsent"))
def test_superseding_a_retry_sends_nothing_and_never_revives_a_sent_request(
    effects: _EffectEnvironment, history: str, withdrawn: str
) -> None:
    decision, service, operation, _ = _automatic_tags_lane(effects)
    plan_id = operation.plan.plan_id
    sent = _sent(effects)
    if history == "sent":
        effects.target.fail_next = True
        retry = service.apply(plan_id)
        assert (retry.state, retry.failure) == ("retryable", "target_failure")
    else:
        effects.repository.claim_field_effect(
            plan_id, "planned", "1" * 64, effects.clock()
        )
        retry = service.apply(plan_id)
        assert (retry.state, retry.failure) == ("retryable", "not_sent")
    before = list(sent)
    if withdrawn == "authority":
        assert service.supersede(decision.decision_id) == 1
    else:
        assert service.revoke_consent(operation.plan.consent.consent_id) == 1
    closed = effects.repository.get_field_effect(plan_id)
    if (history, withdrawn) == ("sent", "consent"):
        # A request that left is read before it closes, so its outcome is
        # known; the read finds the earlier value and sends nothing (#2812).
        assert (closed.state, closed.failure) == ("reconciling", "restart_readback")
        read = service.apply(plan_id)
        assert (read.state, read.failure) == ("stale", "consent")
        assert service.apply(plan_id).state == "stale"
        assert sent == before
        return
    assert (closed.state, closed.failure) == (
        "superseded",
        "authority_superseded" if withdrawn == "authority" else "consent_revoked",
    )
    row = next(event for event in _ledger(effects) if event["state"] == "superseded")
    # Only a request that left can be unconfirmed; one that never did says so.
    assert _facts(row)["Confirmed in Audiobookshelf"] == (
        "The selected change was not confirmed"
        if history == "sent"
        else "Nothing was sent to Audiobookshelf"
    )
    if withdrawn == "authority":
        _restore_authority(effects, decision.decision_id)
    again = effects.repository.record_field_effect(
        FieldEffectOperation(operation.plan, updated_at=operation.plan.created_at)
    )
    # A request that may have landed is never planned afresh; one that was
    # never sent is planned again like any other superseded plan.
    assert again.state == ("superseded" if history == "sent" else "planned")
    if history == "sent":
        assert service.apply(plan_id).state == "superseded"
    assert sent == before


def test_superseding_a_retry_is_only_a_withdrawal(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="1")
    retry = FieldEffectOperation(
        operation.plan, "retryable", 1, 5, "target_failure", "1" * 64
    )
    waiting = FieldEffectOperation(
        operation.plan, "stale", 1, 5, "connection", "1" * 64
    )
    for current, allowed in (
        (retry, ("authority_superseded", "consent_revoked")),
        (waiting, ("authority_superseded", "consent_revoked")),
    ):
        for failure in ("authority_superseded", "consent_revoked", "owner_abandoned"):
            if failure in allowed:
                assert current.transition(
                    "superseded", at=6, failure=failure
                ).state == ("superseded")
            else:
                with pytest.raises(FieldEffectError, match="invalid_transition"):
                    current.transition("superseded", at=6, failure=failure)
    for failure in ("connection_exhausted", "capability", "authority"):
        with pytest.raises(FieldEffectError, match="invalid_transition"):
            FieldEffectOperation(
                operation.plan, "stale", 1, 5, failure, "1" * 64
            ).transition("superseded", at=6, failure="authority_superseded")


_KEPT_STARTS = pytest.mark.parametrize(
    ("state", "failure"),
    [("retryable", "target_failure"), ("stale", "connection")],
    ids=["retry", "connection_wait"],
)


@_KEPT_STARTS
def test_a_retry_or_connection_wait_is_kept_for_read_back(
    effects: _EffectEnvironment, state: str, failure: str
) -> None:
    """An upgrade keeps a write that may have been sent for its read-back
    (#2200): a retry or a connection wait moves to `reconciling` as
    `restart_readback`, keeping its attempt and claim."""
    operation = _plan(effects, suffix="1")
    current = FieldEffectOperation(operation.plan, state, 2, 5, failure, "1" * 64)
    kept = current.transition("reconciling", at=6, failure="restart_readback")
    assert (kept.state, kept.failure, kept.attempt, kept.claim_token) == (
        "reconciling",
        "restart_readback",
        2,
        "1" * 64,
    )


@_KEPT_STARTS
@pytest.mark.parametrize("other", [None, "ambiguous", "target_failure", "readback"])
def test_a_retry_or_connection_wait_moves_to_reconciling_only_for_read_back(
    effects: _EffectEnvironment, state: str, failure: str, other: str | None
) -> None:
    """No failure but `restart_readback` moves a retry or a connection wait
    to `reconciling` (#2200)."""
    operation = _plan(effects, suffix="1")
    current = FieldEffectOperation(operation.plan, state, 2, 5, failure, "1" * 64)
    with pytest.raises(FieldEffectError, match="invalid_transition"):
        current.transition("reconciling", at=6, failure=other)


@pytest.mark.parametrize(
    "failure", ["connection_exhausted", "capability", "authority", "not_applied"]
)
def test_no_other_stale_write_is_kept_for_read_back(
    effects: _EffectEnvironment, failure: str
) -> None:
    """Only a connection wait among stale writes is kept (#2200)."""
    operation = _plan(effects, suffix="1")
    with pytest.raises(FieldEffectError, match="invalid_transition"):
        FieldEffectOperation(
            operation.plan, "stale", 1, 5, failure, "1" * 64
        ).transition("reconciling", at=6, failure="restart_readback")


@pytest.mark.parametrize("cleanup", ("completed", "pending"))
def test_a_revived_superseded_cover_reopens_cleanly(
    effects: _EffectEnvironment, cleanup: str
) -> None:
    consent = effects.repository.grant_field_effect_consents(
        "primary", ("books",), ("cover",), 9
    )[0]
    plan = FieldEffectPlan.create(
        connection="primary",
        library="books",
        work_id="book-1",
        destination="cover",
        pre_value="cover_" + "0" * 64,
        desired_value="cover_" + "1" * 64,
        target_fingerprint="c" * 64,
        target_version="version-1",
        dependency_digests=(DEPENDENCY,),
        authority=EffectAuthority(
            "automatic_decision_" + "a" * 64,
            "review_case_" + "b" * 64,
            "c" * 64,
            "persisted_review_case",
            "automatic_policy",
            "candidate",
            "policy-1",
            "d" * 64,
        ),
        consent=consent,
        capability_digest=CAPABILITY,
        created_at=9,
    )
    operation = FieldEffectOperation(plan, updated_at=9)
    effects.repository.record_field_effect(operation)
    effects.recovery.fail_remove_next = cleanup == "pending"
    # Revoking consent supersedes the plan and schedules its cleanup while
    # its automatic authority stays current.
    assert effects.service.revoke_consent(consent.consent_id) == 1
    assert effects.repository.field_effect_cleanup_pending(plan.plan_id) is (
        cleanup == "pending"
    )
    # Recovery bytes not yet removed keep the plan where it is; once they are
    # gone the re-plan retires the discharged cleanup with the terminal state.
    expected = "superseded" if cleanup == "pending" else "planned"
    assert effects.repository.record_field_effect(operation).state == expected
    if cleanup == "pending":
        assert effects.service.recover_pending() == (0, 1)
        assert effects.repository.record_field_effect(operation).state == "planned"
    assert effects.repository._connection.execute(
        "SELECT count(*) FROM field_effect_cleanups"
    ).fetchone() == (0,)
    effects.repository.close()
    effects.repository = open_repository(
        effects.database_path, create=False, cross_thread=True
    )
    assert effects.repository.get_field_effect(plan.plan_id).state == "planned"


@pytest.mark.parametrize(
    ("answer", "failure", "connection_stales"),
    (
        ("item_gone", "connection_exhausted", 3),
        ("insufficient_permission", "capability", 1),
        ("field_unavailable", "capability", 1),
        ("key_rejected", "connection", 1),
    ),
)
def test_a_lone_waiting_plan_ends_once_the_service_answers(
    effects: _EffectEnvironment, answer: str, failure: str, connection_stales: int
) -> None:
    """Only an observation that reached the connection ends the wait (#1402).

    A deleted item answers, so it uses its bounded preparations and stops; a
    withdrawn permission or field answers and stops through its own code. A
    rejected key, an unusable account or a lost transport does not reach the
    connection, so the plan waits with
    its bound untouched and the owner keeps the decision.
    """
    decision, _, operation, lane = _automatic_tags_lane(effects)
    plan_id = operation.plan.plan_id
    sent = _sent(effects)
    observed = _probes(effects.capabilities)
    effects.capabilities.category = "connection_unavailable"
    lane._run_until_idle()
    assert effects.repository.get_field_effect(plan_id).failure == "connection"
    if answer in {"item_gone", "key_rejected"}:
        effects.capabilities.connection_reached = answer == "item_gone"
    else:
        effects.capabilities.category = answer  # type: ignore[assignment]  # reason: the parametrized answer is one of the observer's closed categories.
    for _ in range(8):
        lane._run_until_idle()
    final = effects.repository.get_field_effect(plan_id)
    assert (final.state, final.failure) == ("stale", failure)
    assert (
        effects.repository.field_effect_connection_stales(decision.decision_id)
        == connection_stales
    )
    traffic = len(observed)
    for _ in range(3):
        lane._run_until_idle()
    # A stopped plan is never observed again; a waiting one keeps its probe.
    assert len(observed) - traffic == (3 if answer == "key_rejected" else 0)
    assert sent == []
    if answer == "key_rejected":
        row = next(event for event in _ledger(effects) if event["state"] == "stale")
        assert _facts(row)["What happens next"].endswith(
            "Not prepared again yet (up to 3 times)."
        )


@pytest.mark.parametrize(
    ("failure", "signal"),
    (
        ("connection", ("automatic_recovery", "in_progress")),
        ("connection_exhausted", ("automatic_recovery", "write_retry")),
        ("capability", ("automatic_recovery", "write_retry")),
    ),
)
def test_a_stopped_connection_stale_signals_as_a_capability_stale_did(
    effects: _EffectEnvironment, failure: str, signal: tuple[str, str]
) -> None:
    """The bound's terminal stale is tried again as a capability stale is
    (#1402, #2245)."""
    operation = _plan(effects, suffix="1")
    _current_case(effects, operation)
    effects.repository.transition_field_effect(
        operation.plan.plan_id, "planned", "stale", effects.clock(), failure
    )
    signals = cast(
        "list[dict[str, object]]", effects.repository.operational_snapshot()["signals"]
    )
    assert [(value["kind"], value["cause"]) for value in signals] == [signal]


def _recovered(
    effects: _EffectEnvironment,
    lane: ContinuousGuardedApplication,
    decisions: list[AutomaticDecision],
    sent: list[str],
) -> None:
    """One pass after the connection answers plans, writes and verifies each
    decision exactly once, with no wake and no re-plan attempt spent."""
    lane._run_until_idle()
    assert _plans(effects) == sorted(
        (decision.destination, "verified", None) for decision in decisions
    )
    assert len(set(sent)) == len(sent) == len(decisions)
    assert [
        effects.repository.field_effect_connection_stales(decision.decision_id)
        for decision in decisions
    ] == [0] * len(decisions)
    assert effects.repository.field_effect_capability_suspension("primary", "") is None


def test_a_decision_scheduled_while_unreachable_is_planned_once_it_answers(
    effects: _EffectEnvironment,
) -> None:
    """A decision that met a lost connection before it had a plan waits on its
    library and is probed through its own item, once a pass (#1423)."""
    decisions, lane = _description_and_tags_lane(effects, reachable=False)
    sent = _sent(effects)
    probes = _probes(effects.capabilities)
    for _ in range(4):
        lane._run_until_idle()
    assert _plans(effects) == []
    assert len(probes) == 4
    assert sent == []
    effects.capabilities.category = "allowed"
    _recovered(effects, lane, decisions, sent)
    for operation in map(effects.repository.get_field_effect, sent):
        assert [kind for kind, _ in _kinds(effects, operation.plan.plan_id)] == [
            "planned",
            "claimed",
            "applying",
            "verified",
        ]
    # The probe target is released with the wait.
    traffic = len(probes)
    for _ in range(3):
        lane._run_until_idle()
    assert len(probes) == traffic
    assert len(sent) == 2


@pytest.mark.parametrize(
    "answer",
    ("transport", "key_rejected", "inactive", 500, 503, 408, 429, "malformed"),
)
def test_a_decision_with_no_plan_waits_while_the_connection_is_not_reached(
    effects: _EffectEnvironment, answer: str | int
) -> None:
    """Only a reached connection ends the wait; nothing is planned or sent
    before it, and the probe stays one observation a pass (#1423)."""
    decisions, lane = _description_and_tags_lane(effects, reachable=False)
    sent = _sent(effects)
    fake = effects.capabilities.observe
    user = {
        "isActive": answer != "inactive",
        "permissions": {"update": True, "upload": True, "accessAllLibraries": True},
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if answer == "transport":
            raise httpx.ConnectError("lost", request=request)
        if request.url.path == "/api/me":
            if answer == "key_rejected":
                return httpx.Response(401)
            return httpx.Response(
                200, headers={"content-type": "application/json"}, json=user
            )
        if answer == "malformed":
            return httpx.Response(
                200, headers={"content-type": "application/json"}, content=b"{"
            )
        # An inactive account's definite refusal still answers for no book.
        return httpx.Response(404 if answer == "inactive" else cast(int, answer))

    _answered_by(effects, handle)
    probes = _probes(effects.capabilities)
    for _ in range(8):
        lane._run_until_idle()
    assert _plans(effects) == []
    assert sent == []
    assert len(probes) == 8
    assert (
        effects.repository.field_effect_capability_suspension("primary", "")
        == "connection_unavailable"
    )
    effects.capabilities.observe = fake  # type: ignore[method-assign]  # reason: the service answers again through the fake.
    effects.capabilities.category = "allowed"
    _recovered(effects, lane, decisions, sent)


@pytest.mark.parametrize("withdrawn", ("consent", "paused"))
def test_a_withdrawn_waiting_decision_drops_its_probe_target(
    effects: _EffectEnvironment, withdrawn: str
) -> None:
    """Revoking a waiting decision's consent drops its probe target, and
    pausing drops every target until the next schedule; nothing is planned
    for a decision without consent (#1423)."""
    decisions, lane = _description_and_tags_lane(effects, reachable=False)
    description, _ = sorted(decisions, key=lambda value: value.destination)
    sent = _sent(effects)
    probes = _probes(effects.capabilities)
    lane._run_until_idle()
    if withdrawn == "paused":
        lane.set_paused(True)
        for _ in range(3):
            lane._run_until_idle()
        assert len(probes) == 1
        # Resuming wakes the schedule, which finds both still waiting.
        lane.set_paused(False)
        lane._run_until_idle()
        effects.capabilities.category = "allowed"
        _recovered(effects, lane, decisions, sent)
        return
    consent = effects.repository.current_field_effect_consent(
        "primary", "ebooks", "tags"
    )
    effects.repository.revoke_field_effect_consent(consent.consent_id, effects.clock())
    # Revoking consent wakes the schedule, as `revoke` does.
    lane.wake()
    del probes[:]
    for _ in range(3):
        lane._run_until_idle()
    assert set(probes) == {"description"}
    effects.capabilities.category = "allowed"
    _recovered(effects, lane, [description], sent)


@pytest.mark.parametrize("notice", ["wake", "case_changed"])
def test_a_withdrawn_owner_decision_drops_its_probe_target(
    owner: OwnerStore, notice: str
) -> None:
    """An owner decision recorded while Audiobookshelf is unreachable is
    written once it answers; one withdrawn while it waits is not (#1423),
    whether the worker is woken or told the case changed (#2115)."""
    owner.publish(genre_report())
    context = ("primary", "ebooks")
    capability = FakeCapabilityObserver(CAPABILITY)
    capability.category = "connection_unavailable"
    owner.repository.grant_field_effect_consents(
        "primary", ("ebooks",), ("title", "genres"), owner.clock()
    )
    authority = PersistedFieldEffectAuthority(owner.repository)
    lane = ContinuousGuardedApplication(
        owner.repository,
        {context: owner.service},
        {context: capability},
        authority,
        (context,),
        owner.clock,
        lambda *_: None,
    )
    # The worker has finished its first walk before the owner decides.
    lane._run_until_idle()
    kept = owner.decide(
        "owner_entered", {"kind": "list", "value": ["Fantasy"]}, destination="genres"
    )
    owner.decide("owner_entered", {"kind": "text", "value": "The Silent Orchard"})
    owner.consent.allow(connection="primary", library="ebooks", destination="genres")
    snapshot = authority.resolve(kept)
    key = (*context, snapshot.work_id, "genres")
    owner.target._values[key] = snapshot.pre_value
    owner.target._versions[key] = snapshot.target_version
    observed = _probes(capability)

    def announce() -> None:
        if notice == "wake":
            lane.wake()
        else:
            lane.case_changed(kept.review_case_id)

    # Recording an owner decision announces its case to the schedule.
    announce()
    lane._run_until_idle()
    assert sorted(observed) == ["genres", "title"]
    owner.decide("withdraw")
    announce()
    del observed[:]
    for _ in range(3):
        lane._run_until_idle()
    assert set(observed) == {"genres"}
    assert owner.patches == []
    capability.category = "allowed"
    lane._run_until_idle()
    ((plan_id, destination, state),) = owner.repository._connection.execute(
        "SELECT plan_id,destination,state FROM field_effects"
    ).fetchall()
    assert (destination, state) == ("genres", "verified")
    assert owner.patches == [plan_id]


def test_a_decision_whose_item_was_refused_is_not_held_waiting(
    effects: _EffectEnvironment,
) -> None:
    """An item the reachable service refused, a 404 included, has answered, so
    its decision is not probed every pass for a connection that is not lost
    (#1423)."""
    effects.capabilities.connection_reached = True
    _, lane = _description_and_tags_lane(effects, reachable=False)
    probes = _probes(effects.capabilities)
    for _ in range(3):
        lane._run_until_idle()
    assert probes == []
    assert _plans(effects) == []


def test_a_failing_waiting_plan_does_not_hide_an_unplanned_recovery(
    effects: _EffectEnvironment,
) -> None:
    """The library's probe alternates between a waiting plan and a decision
    that never had one, so a plan whose item keeps failing cannot hide the
    connection the other decision reaches; each recovered write goes once."""
    decisions, lane = _description_and_tags_lane(effects, reachable=False)
    sent = _sent(effects)
    effects.capabilities.category = "allowed"
    lane.wake()
    assert lane.schedule(1) == 1
    ((failing, _, _),) = _plans(effects)
    (answering,) = (
        value.destination for value in decisions if value.destination != failing
    )
    effects.capabilities.category = "connection_unavailable"
    lane._run_until_idle()
    assert _plans(effects) == [(failing, "stale", "connection")]
    fake = effects.capabilities.observe

    def observe(plan: FieldEffectPlan) -> CapabilityObservation:
        if plan.destination == failing:
            return CapabilityObservation(
                "connection_unavailable", effects.capabilities.digest, False
            )
        return fake(plan)

    effects.capabilities.observe = observe  # type: ignore[method-assign]  # reason: the waiting plan's item keeps failing while the other answers.
    effects.capabilities.category = "allowed"
    for _ in range(4):
        lane._run_until_idle()
    assert _plans(effects) == sorted(
        [(failing, "stale", "connection"), (answering, "verified", None)]
    )
    ((plan_id, _, _),) = effects.repository._connection.execute(
        "SELECT plan_id,destination,state FROM field_effects WHERE destination=?",
        (answering,),
    ).fetchall()
    assert sent == [plan_id]
    # Once the other item answers, the connection counts as reached, so the
    # failing plan spends its bounded re-plans as #1402 defines; the decision
    # that never had a plan spends none.
    assert {
        value.destination: effects.repository.field_effect_connection_stales(
            value.decision_id
        )
        for value in decisions
    } == {failing: 3, answering: 0}


def test_a_failing_waiting_plan_does_not_hide_another_waiting_plans_recovery(
    effects: _EffectEnvironment, capsys: pytest.CaptureFixture[str]
) -> None:
    """The library's probe moves through its waiting plans, so the first one
    failing on every pass cannot keep the other from being written (#1402)."""
    _, lane = _description_and_tags_lane(effects)
    sent = _sent(effects)
    failing, answering = (
        (row[0], row[1])
        for row in effects.repository._connection.execute(
            "SELECT plan_id,destination FROM field_effects ORDER BY plan_id"
        )
    )
    effects.capabilities.category = "connection_unavailable"
    lane._run_until_idle()
    assert {failure for _, _, failure in _plans(effects)} == {"connection"}
    fake = effects.capabilities.observe

    def observe(plan: FieldEffectPlan) -> CapabilityObservation:
        if plan.destination == failing[1]:
            return CapabilityObservation(
                "connection_unavailable", effects.capabilities.digest, False
            )
        return fake(plan)

    effects.capabilities.observe = observe  # type: ignore[method-assign]  # reason: the first waiting plan's item keeps failing while the other answers.
    effects.capabilities.category = "allowed"
    capsys.readouterr()
    for _ in range(4):
        lane._run_until_idle()
    assert effects.repository.get_field_effect(answering[0]).state == "verified"
    assert sent == [answering[0]]
    causes = {
        json.loads(line)["cause"] for line in capsys.readouterr().err.splitlines()
    }
    assert causes == {"connection"}


def test_a_withdrawn_waiting_plan_leaves_the_unplanned_decision_its_probe(
    owner: OwnerStore,
) -> None:
    """Once the library's only waiting plan is withdrawn, an owner decision
    that never had a plan still holds the wait and is written once the
    connection is reached (#1423)."""
    owner.publish(genre_report())
    context = ("primary", "ebooks")
    capability = FakeCapabilityObserver(CAPABILITY)
    owner.repository.grant_field_effect_consents(
        "primary", ("ebooks",), ("title", "genres"), owner.clock()
    )
    authority = PersistedFieldEffectAuthority(owner.repository)
    lane = ContinuousGuardedApplication(
        owner.repository,
        {context: owner.service},
        {context: capability},
        authority,
        (context,),
        owner.clock,
        lambda *_: None,
    )
    for destination in ("title", "genres"):
        owner.consent.allow(
            connection="primary", library="ebooks", destination=destination
        )
    owner.decide(
        "owner_entered", {"kind": "list", "value": ["Fantasy"]}, destination="genres"
    )
    # The pre-read loses the connection: the genres plan waits on it.
    owner.target.unavailable_scope_next = "connection"
    lane.wake()
    lane._run_until_idle()
    ((genres_plan, state, failure),) = owner.repository._connection.execute(
        "SELECT plan_id,state,json_extract(document,'$.failure') FROM field_effects"
    ).fetchall()
    assert (state, failure) == ("stale", "connection")
    capability.category = "connection_unavailable"
    kept = owner.decide(
        "owner_entered", {"kind": "text", "value": "The Silent Orchard"}
    )
    snapshot = authority.resolve(kept)
    key = (*context, snapshot.work_id, "title")
    owner.target._values[key] = snapshot.pre_value
    owner.target._versions[key] = snapshot.target_version
    lane.wake()
    lane._run_until_idle()
    owner.decide("withdraw", destination="genres")
    lane.wake()
    for _ in range(3):
        lane._run_until_idle()
    assert owner.repository.get_field_effect(genres_plan).state == "superseded"
    capability.category = "allowed"
    lane._run_until_idle()
    rows = owner.repository._connection.execute(
        "SELECT plan_id,destination,state FROM field_effects ORDER BY destination"
    ).fetchall()
    ((title_plan, _, _),) = [row for row in rows if row[1] == "title"]
    assert [row[1:] for row in rows] == [
        ("genres", "superseded"),
        ("title", "verified"),
    ]
    assert owner.patches == [title_plan]


def test_a_wake_during_a_decision_observation_keeps_its_target_out(
    effects: _EffectEnvironment,
) -> None:
    """A withdrawal that wakes the schedule while a decision is being observed
    leaves no target from the abandoned schedule behind (#1423)."""
    _, lane = _description_and_tags_lane(effects, reachable=False)
    lane.wake()
    fake = effects.capabilities.observe
    revoked: list[str] = []

    def observe(plan: FieldEffectPlan) -> CapabilityObservation:
        if plan.destination == "tags" and not revoked:
            consent = effects.repository.current_field_effect_consent(
                "primary", "ebooks", "tags"
            )
            revoked.append(consent.consent_id)
            effects.repository.revoke_field_effect_consent(
                consent.consent_id, effects.clock()
            )
            lane.wake()
        return fake(plan)

    effects.capabilities.observe = observe  # type: ignore[method-assign]  # reason: the revocation lands while the observation is in flight.
    lane._run_until_idle()
    assert revoked
    probes = _probes(effects.capabilities)
    for _ in range(4):
        lane._run_until_idle()
    assert probes == ["description"] * 4


def test_a_restart_schedules_a_waiting_decision_from_the_start(
    effects: _EffectEnvironment,
) -> None:
    """The probe target is in memory: a restarted lane's first schedule reads
    every pending decision again, as it did before #1423."""
    decisions, lane = _description_and_tags_lane(effects, reachable=False)
    lane._run_until_idle()
    sent = _sent(effects)
    effects.capabilities.category = "allowed"
    restarted = ContinuousGuardedApplication(
        effects.repository,
        dict(lane._applications),
        dict(lane._capabilities),
        lane._authority,
        lane._libraries,
        effects.clock,
        lambda *_: None,
    )
    _recovered(effects, restarted, decisions, sent)


def _cover(effects: _EffectEnvironment, suffix: str = "1") -> FieldEffectOperation:
    return _plan(
        effects,
        destination="cover",
        pre=None,
        desired="cover_" + "a" * 64,
        suffix=suffix,
    )


def _cover_again(effects: _EffectEnvironment) -> FieldEffectOperation | None:
    return _replan(
        effects, destination="cover", pre=None, desired="cover_" + "a" * 64, suffix="1"
    )


def _cleanup(effects: _EffectEnvironment, plan_id: str) -> list[tuple[object, ...]]:
    return effects.repository._connection.execute(
        "SELECT state FROM field_effect_cleanups WHERE plan_id=?", (plan_id,)
    ).fetchall()


def _lose_connection_after_capture(effects: _EffectEnvironment) -> None:
    def lose(_: FieldEffectPlan) -> None:
        effects.capabilities.category = "connection_unavailable"

    effects.preclaim.callback = lose


def test_a_cover_a_lost_connection_staled_is_planned_again_and_written_once(
    effects: _EffectEnvironment,
) -> None:
    """A cover waits for its connection like any field (#1415)."""
    operation = _cover(effects)
    plan_id = operation.plan.plan_id
    sent = _sent(effects)
    _lose_connection_after_capture(effects)
    stale = effects.service.apply(plan_id)
    assert (stale.state, stale.failure) == ("stale", "connection")
    # The restore point stays, and nothing waits to delete it.
    assert effects.recovery.exists(plan_id)
    assert _cleanup(effects, plan_id) == []
    effects.capabilities.category = "allowed"
    revived = _cover_again(effects)
    assert revived is not None
    assert (
        revived.plan.plan_id,
        revived.state,
        revived.attempt,
        revived.claim_token,
    ) == (plan_id, "planned", stale.attempt, stale.claim_token)
    verified = effects.service.apply(plan_id)
    assert verified.state == "verified"
    assert sent == [plan_id]
    assert _cleanup(effects, plan_id) == [("completed",)]
    assert not effects.recovery.exists(plan_id)
    effects.repository.close()
    effects.repository = open_repository(effects.database_path, create=False)
    assert effects.repository.get_field_effect(plan_id).to_data() == verified.to_data()


def test_a_cover_waits_three_times_then_stops_and_is_cleaned_up(
    effects: _EffectEnvironment,
) -> None:
    report = metadata_report("Paper Moons", "a", "b", item_id="book-1")
    effects.repository.publish(report, lambda: True)
    operation = _cover(effects)
    plan_id = operation.plan.plan_id
    sent = _sent(effects)
    for prepared in range(3):
        _lose_connection_after_capture(effects)
        waiting = effects.service.apply(plan_id)
        assert (waiting.state, waiting.failure) == ("stale", "connection")
        assert effects.recovery.exists(plan_id)
        assert _cleanup(effects, plan_id) == []
        if prepared == 1:
            row = next(event for event in _ledger(effects) if event["state"] == "stale")
            assert row["change"] == "Prepared change waiting"
            assert _facts(row)["What happens next"].endswith(
                "Prepared again 1 of 3 times."
            )
        effects.capabilities.category = "allowed"
        revived = _cover_again(effects)
        assert revived is not None and revived.state == "planned"
    effects.recovery.fail_remove_next = True
    _lose_connection_after_capture(effects)
    stopped = effects.service.apply(plan_id)
    assert (stopped.state, stopped.failure) == ("stale", "connection_exhausted")
    assert effects.repository.field_effect_cleanup_pending(plan_id)
    row = next(event for event in _ledger(effects) if event["state"] == "stale")
    assert "Why it stopped" not in _facts(row)
    assert _facts(row)["What happened"] == (
        "Audiobookshelf could not be reached for this work, and this change "
        "stopped after it was prepared again 3 times"
    )
    assert effects.service.recover_pending() == (0, 1)
    assert not effects.recovery.exists(plan_id)
    effects.capabilities.category = "allowed"
    again = _cover_again(effects)
    assert again is not None
    assert (again.state, again.failure) == ("stale", "connection_exhausted")
    assert sent == []


@pytest.mark.parametrize("withdrawal", ("supersede", "revoke_consent"))
def test_a_withdrawn_waiting_cover_is_cleaned_up(
    effects: _EffectEnvironment, withdrawal: str
) -> None:
    """A waiting cover that is withdrawn deletes its restore point."""
    operation = _cover(effects)
    plan_id = operation.plan.plan_id
    _lose_connection_after_capture(effects)
    assert effects.service.apply(plan_id).failure == "connection"
    assert effects.recovery.exists(plan_id)
    if withdrawal == "supersede":
        assert effects.service.supersede(operation.plan.authority.decision_id) == 1
        assert effects.service.status(plan_id).state == "superseded"
    else:
        assert effects.service.revoke_consent(operation.plan.consent.consent_id) == 1
    assert _cleanup(effects, plan_id) == [("completed",)]
    assert not effects.recovery.exists(plan_id)
    effects.repository.close()
    effects.repository = open_repository(effects.database_path, create=False)


def test_a_cover_whose_write_landed_waits_and_is_verified_without_a_second_write(
    effects: _EffectEnvironment,
) -> None:
    operation = _cover(effects)
    plan_id = operation.plan.plan_id
    sent = _sent(effects)
    effects.target.fail_read_after_apply_for.add(plan_id)
    assert effects.service.apply(plan_id).state == "reconciling"
    unknown = effects.service.reconcile(plan_id)
    assert (unknown.state, unknown.failure) == ("retryable", "target_failure")
    effects.target.fail_reads_for.clear()
    effects.capabilities.category = "connection_unavailable"
    assert effects.service.apply(plan_id).failure == "connection"
    assert effects.recovery.exists(plan_id)
    assert _cleanup(effects, plan_id) == []
    effects.capabilities.category = "allowed"
    revived = _cover_again(effects)
    assert revived is not None
    assert (revived.state, revived.failure, revived.attempt) == (
        "retryable",
        "target_failure",
        unknown.attempt,
    )
    assert effects.service.apply(plan_id).state == "verified"
    assert sent == [plan_id]
    assert _cleanup(effects, plan_id) == [("completed",)]
    assert not effects.recovery.exists(plan_id)
    effects.repository.close()
    effects.repository = open_repository(effects.database_path, create=False)


def test_only_a_waiting_cover_may_lack_its_cleanup(
    effects: _EffectEnvironment,
) -> None:
    waiting = _cover(effects)
    _lose_connection_after_capture(effects)
    assert effects.service.apply(waiting.plan.plan_id).failure == "connection"
    effects.capabilities.category = "allowed"
    stopped = _cover(effects, "2")
    effects.capabilities.category = "field_unavailable"
    assert effects.service.apply(stopped.plan.plan_id).failure == "capability"
    assert _cleanup(effects, stopped.plan.plan_id) == [("completed",)]
    effects.repository.close()
    open_repository(effects.database_path, create=False).close()
    pristine = effects.database_path.read_bytes()
    for statement, parameters in (
        (
            "INSERT INTO field_effect_cleanups(plan_id,state,attempt,updated_at,"
            "document) VALUES(?,?,?,?,?)",
            (
                waiting.plan.plan_id,
                "pending",
                0,
                1,
                canonical_json(
                    {
                        "attempt": 0,
                        "plan_id": waiting.plan.plan_id,
                        "schema_version": "field-effect-cleanup-v1",
                        "state": "pending",
                        "updated_at": 1,
                    }
                ),
            ),
        ),
        (
            "DELETE FROM field_effect_cleanups WHERE plan_id=?",
            (stopped.plan.plan_id,),
        ),
    ):
        effects.database_path.write_bytes(pristine)
        connection = sqlite3.connect(effects.database_path)
        assert connection.execute(statement, parameters).rowcount == 1
        connection.commit()
        connection.close()
        with pytest.raises(MetadataReportError):
            open_repository(effects.database_path, create=False)
    effects.database_path.write_bytes(pristine)
    effects.repository = open_repository(effects.database_path, create=False)


# --- A write kept for its read-back with its decision withdrawn (#2200) -------


def _kept_write(effects: _EffectEnvironment) -> FieldEffectOperation:
    """A write sent and unconfirmed, waiting for its read-back."""
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id
    effects.repository.claim_field_effect(plan_id, "planned", "1" * 64, effects.clock())
    effects.repository.transition_field_effect(
        plan_id, "claimed", "applying", effects.clock()
    )
    return effects.repository.schedule_field_effect_reconciliation(
        plan_id, "applying", effects.clock(), "restart_readback"
    )


def _withdrawn_read_back(effects: _EffectEnvironment) -> FieldEffectOperation:
    """A write sent and unconfirmed, kept for its read-back after its decision
    was withdrawn, as an upgrade's run leaves every such write."""
    kept = _kept_write(effects)
    decision_id = kept.plan.authority.decision_id
    effects.authority.revoked.add(decision_id)
    effects.repository.revoke_field_effect_authority(decision_id, effects.clock())
    return effects.repository.get_field_effect(kept.plan.plan_id)


def _reads(effects: _EffectEnvironment) -> list[str]:
    """Count every read of the fake library."""
    reads: list[str] = []
    read = effects.target.read

    def counted(plan):
        reads.append(plan.plan_id)
        return read(plan)

    effects.target.read = counted  # type: ignore[method-assign]  # reason: the fake's read is the seam counted here, so a waiting read-back is proven not to be read again.
    return reads


def _suspensions(effects: _EffectEnvironment) -> list[tuple[str, str, str]]:
    return effects.repository._connection.execute(
        "SELECT scope,destination,reason FROM field_effect_suspensions ORDER BY 1,2"
    ).fetchall()


def _read_action(effects: _EffectEnvironment, plan_id: str) -> tuple[str, ...]:
    return effects.repository._connection.execute(
        "SELECT state FROM field_effect_actions WHERE plan_id=? "
        "AND kind='targeted_read'",
        (plan_id,),
    ).fetchone()


@pytest.mark.parametrize(
    ("landed", "outcome"),
    [
        ("desired", ("verified", None)),
        ("pre", ("stale", "not_applied")),
        ("third", ("stale", "third_value")),
    ],
    ids=["holds_the_change", "holds_the_value_from_before", "holds_a_third_value"],
)
def test_a_withdrawn_write_is_decided_by_its_read_alone(
    effects: _EffectEnvironment, landed: str, outcome: tuple[str, object]
) -> None:
    """Its read decides it, as ADR-0039 says: the change is verified, the
    value from before is not written (`not_applied`, not a retry that ran
    out), and a third value stops it for the owner. Nothing is sent."""
    kept = _withdrawn_read_back(effects)
    sent = _sent(effects)
    key = effects.target._key(kept.plan)
    if landed == "desired":
        effects.target._values[key] = kept.plan.desired_value
    elif landed == "third":
        effects.target._values[key] = "something else"
    result = effects.service.reconcile(kept.plan.plan_id)
    assert (result.state, result.failure) == outcome
    assert result.attempt == kept.attempt
    assert sent == []
    assert _read_action(effects, kept.plan.plan_id) == ("completed",)


def test_a_current_write_holding_the_value_from_before_is_retried_as_before(
    effects: _EffectEnvironment,
) -> None:
    """Normal running is unchanged where the decision still stands: the
    value from before makes the write retryable (`not_applied`)."""
    kept = _kept_write(effects)
    result = effects.service.reconcile(kept.plan.plan_id)
    assert (result.state, result.failure) == ("retryable", "not_applied")


def test_a_kept_write_whose_authority_is_held_is_not_withdrawn_by_its_posture(
    effects: _EffectEnvironment,
) -> None:
    """Withdrawn is the ledger's revocation alone (#2200): a decision that
    no longer resolves as current, as a Preview posture or a new case leaves
    one, keeps the ledger's authority, and a failed read is retried as
    before rather than closed `restart_readback`."""
    kept = _kept_write(effects)
    effects.authority.revoked.add(kept.plan.authority.decision_id)
    effects.target.fail_read_next = True
    result = effects.service.reconcile(kept.plan.plan_id)
    assert (result.state, result.failure) == ("retryable", "target_failure")


def test_a_withdrawn_read_back_waits_for_its_lost_connection(
    effects: _EffectEnvironment,
) -> None:
    """A lost connection records nothing about the outcome: the plan stays
    `reconciling` with its read claimed, the connection's loss is recorded,
    and no pass claims, recovers or reads it again until the connection is
    observed, however many times that happens. Once reached, its read
    decides it. Nothing is sent."""
    kept = _withdrawn_read_back(effects)
    plan_id = kept.plan.plan_id
    sent = _sent(effects)
    reads = _reads(effects)
    effects.capabilities.category = "connection_unavailable"
    repository = effects.repository
    for round_number in range(1, 6):
        effects.target.unavailable_scope_next = "connection"
        effects.target.unavailable_reason_next = "connection_unavailable"
        waiting = effects.service.reconcile(plan_id)
        assert (waiting.state, waiting.failure, waiting.attempt) == (
            "reconciling",
            "restart_readback",
            kept.attempt,
        )
        assert _read_action(effects, plan_id) == ("claimed",)
        assert _suspensions(effects) == [("connection", "", "connection_unavailable")]
        assert repository.pending_field_effect_plan_ids(100) == ()
        assert repository.pending_field_effect_action_plan_ids(100) == ()
        assert repository.field_effect_readbacks_waiting() == frozenset(
            {("primary", "books")}
        )
        assert repository.next_field_effect_connection_replan(
            "primary", "books", None
        ) == (plan_id, "book-1", "title")
        assert effects.service.recover_startup() == (0, 0, 0)
        assert effects.service.reconcile(plan_id).state == "reconciling"
        assert reads == [plan_id] * round_number
        # The connection's observation clears the loss.
        repository.clear_field_effect_capability_suspension(
            scope="connection",
            connection="primary",
            destination="",
            reason="connection_unavailable",
            observed_at=effects.clock() + 1,
        )
        assert repository.pending_field_effect_action_plan_ids(100) == (plan_id,)
    effects.target._values[effects.target._key(kept.plan)] = kept.plan.desired_value
    result = effects.service.reconcile(plan_id)
    assert (result.state, result.failure) == ("verified", None)
    assert sent == []


@pytest.mark.parametrize(
    ("scope", "reason", "reached", "suspensions"),
    [
        ("connection", "connection_unavailable", True, []),
        (
            "destination",
            "unexpected_effect_behavior",
            False,
            [("destination", "title", "unexpected_effect_behavior")],
        ),
        (
            "destination",
            "insufficient_permission",
            False,
            [("destination", "title", "insufficient_permission")],
        ),
        (None, None, False, []),
    ],
    ids=["book_refused", "field_held", "permission_refused", "unrecognised_failure"],
)
def test_a_withdrawn_read_back_that_is_refused_is_not_confirmed(
    effects: _EffectEnvironment,
    scope: str | None,
    reason: str | None,
    reached: bool,
    suspensions: list[tuple[str, str, str]],
) -> None:
    """A definite refusal for the book, which the capability check tells
    from a service not reached, a field refusal (held or suspended as any
    other) or any other failure closes it `stale` (`restart_readback`): not
    confirmed, assumed neither written nor not. Nothing is sent."""
    kept = _withdrawn_read_back(effects)
    sent = _sent(effects)
    if scope is None:
        effects.target.fail_read_next = True
    else:
        effects.target.unavailable_scope_next = scope  # type: ignore[assignment]  # reason: the parameter names one of the fake's two scopes.
        effects.target.unavailable_reason_next = reason  # type: ignore[assignment]  # reason: the parameter names one of the fake's reasons.
    effects.capabilities.category = "connection_unavailable"
    effects.capabilities.connection_reached = reached
    result = effects.service.reconcile(kept.plan.plan_id)
    assert (result.state, result.failure) == ("stale", "restart_readback")
    assert _read_action(effects, kept.plan.plan_id) == ("completed",)
    assert _suspensions(effects) == suspensions
    assert sent == []


@pytest.mark.parametrize(
    ("category", "closed"),
    [
        ("field_unavailable", True),
        ("insufficient_permission", True),
        ("allowed", False),
    ],
    ids=["field_refused", "permission_refused", "allowed_proves_nothing"],
)
def test_a_reached_refusal_settles_a_withdrawn_read_back(
    effects: _EffectEnvironment, category: str, closed: bool
) -> None:
    """A capability check that reaches the service and is refused, for the
    field or the account's permission, settles a withdrawn read-back whose
    read lost its connection: `stale` (`restart_readback`). The refusal
    holds the field as the claim records it, and no connection loss is
    recorded (#2200). An allowed check proves nothing about the read, so the
    write waits for its connection as before. Nothing is sent."""
    kept = _withdrawn_read_back(effects)
    plan_id = kept.plan.plan_id
    sent = _sent(effects)
    effects.target.unavailable_scope_next = "connection"
    effects.target.unavailable_reason_next = "connection_unavailable"
    effects.capabilities.category = category  # type: ignore[assignment]  # reason: the parameter names one of the observer's categories.
    effects.capabilities.connection_reached = True
    result = effects.service.reconcile(plan_id)
    if closed:
        assert (result.state, result.failure) == ("stale", "restart_readback")
        assert _read_action(effects, plan_id) == ("completed",)
        assert _suspensions(effects) == [("destination", "title", category)]
    else:
        assert (result.state, result.failure) == ("reconciling", "restart_readback")
        assert _read_action(effects, plan_id) == ("claimed",)
        assert _suspensions(effects) == [("connection", "", "connection_unavailable")]
    assert sent == []


def test_a_withdrawn_read_back_waits_while_the_check_itself_gets_no_answer(
    effects: _EffectEnvironment,
) -> None:
    """A capability check that fails proves nothing reached, so the write
    keeps its read and waits for the connection."""
    kept = _withdrawn_read_back(effects)
    effects.target.unavailable_scope_next = "connection"

    def lost(plan: FieldEffectPlan) -> CapabilityObservation:
        raise RuntimeError("synthetic check failure")

    effects.capabilities.observe = lost  # type: ignore[method-assign]  # reason: the fake observer is the seam that fails here.
    result = effects.service.reconcile(kept.plan.plan_id)
    assert (result.state, result.failure) == ("reconciling", "restart_readback")
    assert _read_action(effects, kept.plan.plan_id) == ("claimed",)
    assert _suspensions(effects) == [("connection", "", "connection_unavailable")]


def test_a_read_back_waiting_for_its_connection_is_held_not_applying(
    effects: _EffectEnvironment,
) -> None:
    """Activity counts a read-back waiting for its lost connection as held
    for recovery, through the connection's loss, and never as applying
    (#2200); until it waits, it is applying."""
    kept = _withdrawn_read_back(effects)

    def waiting() -> dict[str, int]:
        summary = effects.repository.field_effect_activity_summary()
        return _waiting_reasons(
            counts=cast("dict[str, int]", summary["counts"]),
            prepared_by_destination={},
            capabilities=[],
            suspensions=cast("list[dict[str, object]]", summary["suspensions"]),
            provider_recovery=[],
        )

    before = waiting()
    assert (before["applying"], before["held_for_recovery"]) == (1, 0)
    assert before["retrying"] == 0
    effects.target.unavailable_scope_next = "connection"
    effects.target.unavailable_reason_next = "connection_unavailable"
    effects.capabilities.category = "connection_unavailable"
    assert effects.service.reconcile(kept.plan.plan_id).state == "reconciling"
    after = waiting()
    assert (after["applying"], after["held_for_recovery"]) == (0, 1)


def _lane_read_back(
    effects: _EffectEnvironment,
) -> tuple[ContinuousGuardedApplication, FieldEffectOperation]:
    """The description lane's write sent, unconfirmed and withdrawn."""
    decisions, lane = _description_and_tags_lane(effects)
    description = next(
        value for value in decisions if value.destination == "description"
    )
    ((plan_id,),) = effects.repository._connection.execute(
        "SELECT plan_id FROM field_effects WHERE destination='description'"
    ).fetchall()
    repository = effects.repository
    repository.claim_field_effect(plan_id, "planned", "1" * 64, effects.clock())
    repository.transition_field_effect(plan_id, "claimed", "applying", effects.clock())
    kept = repository.schedule_field_effect_reconciliation(
        plan_id, "applying", effects.clock(), "restart_readback"
    )
    repository.revoke_field_effect_authority(description.decision_id, effects.clock())
    return lane, kept


@pytest.mark.parametrize("settles", [True, False], ids=["settles", "still_waits"])
def test_a_kept_read_back_that_settles_starts_the_schedule_over_if_cleanup_fails(
    effects: _EffectEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    settles: bool,
) -> None:
    """Once a kept read-back's outcome commits, the schedule starts over even
    when its cleanup then fails (#2200); one still waiting leaves it."""
    lane, kept = _lane_read_back(effects)
    plan_id = kept.plan.plan_id
    service = lane._applications[("primary", "ebooks")]

    def failed_cleanup(_operation: FieldEffectOperation) -> None:
        raise RuntimeError("cleanup")

    monkeypatch.setattr(service, "_recover_cleanup", failed_cleanup)
    if settles:
        effects.target._values[effects.target._key(kept.plan)] = kept.plan.desired_value
    else:
        effects.target.unavailable_scope_next = "connection"
        effects.target.unavailable_reason_next = "connection_unavailable"
        effects.capabilities.category = "connection_unavailable"
    generation = lane._schedule_generation
    if settles:
        with pytest.raises(RuntimeError, match="cleanup"):
            lane.reconcile(plan_id)
        assert effects.repository.get_field_effect(plan_id).state == "verified"
        assert lane._schedule_generation > generation
    else:
        assert lane.reconcile(plan_id).state == "reconciling"
        assert lane._schedule_generation == generation


@pytest.mark.parametrize("withdrawn", [True, False], ids=["kept", "current"])
def test_a_kept_read_back_in_a_library_no_longer_configured_waits_quietly(
    effects: _EffectEnvironment, withdrawn: bool
) -> None:
    """A write kept for its read-back in a library this server no longer
    serves waits, recording nothing, and neither restart recovery nor a pass
    fails on it (#2200). A write whose decision still stands is reported as
    any write there always was."""
    lane, kept = _lane_read_back(effects)
    plan_id = kept.plan.plan_id
    # The upgrade withdrew every decision, so nothing else there is planned.
    ((tags,),) = effects.repository._connection.execute(
        "SELECT decision_id FROM field_effects WHERE destination='tags'"
    ).fetchall()
    effects.repository.revoke_field_effect_authority(tags, effects.clock())
    if not withdrawn:
        _restore_authority(effects, kept.plan.authority.decision_id)
    # The server now serves only the connection's other library.
    unserved = ContinuousGuardedApplication(
        effects.repository,
        {("primary", "books"): effects.service},
        {("primary", "books"): effects.capabilities},
        lane._authority,
        (("primary", "books"),),
        effects.clock,
        lambda *_: None,
    )
    sent = _sent(effects)
    reads = _reads(effects)
    if withdrawn:
        assert unserved._recover_startup()[:2] == (0, 0)
        unserved._run_until_idle()
    else:
        with pytest.raises(ExceptionGroup) as failures:
            unserved._recover_startup()
        assert any(
            isinstance(error, GuardedApplicationError) and error.code == "configuration"
            for error in failures.value.exceptions
        )
    waiting = effects.repository.get_field_effect(plan_id)
    assert (waiting.state, waiting.failure) == ("reconciling", "restart_readback")
    assert _read_action(effects, plan_id) == ("pending",)
    assert reads == [] and sent == []


def test_unserved_read_backs_never_fill_a_page_ahead_of_served_work(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write kept for its read-back in a library this server no longer
    serves is left out before a page's limit, so a page full of them never
    hides a served read-back behind it, at startup or on a pass (#2200)."""
    unserved = _withdrawn_read_back(effects).plan.plan_id
    lane, kept = _lane_read_back(effects)
    plan_id = kept.plan.plan_id
    repository = effects.repository
    lane._applications.pop(("primary", "books"), None)
    assert ("primary", "books") not in lane._applications
    # Unfiltered, the unserved write comes first and fills a page of one.
    assert repository.pending_field_effect_plan_ids(1) == (unserved,)
    assert repository.pending_field_effect_action_plan_ids(1) == (unserved,)
    for name in (
        "pending_field_effect_plan_ids",
        "pending_field_effect_action_plan_ids",
    ):
        selector = getattr(repository, name)
        monkeypatch.setattr(
            repository,
            name,
            lambda _limit, selector=selector, **served: selector(1, **served),
        )
    effects.target._values[effects.target._key(kept.plan)] = kept.plan.desired_value
    reads = _reads(effects)
    sent = _sent(effects)
    assert lane._recover_startup()[:2] == (1, 0)
    assert reads == [plan_id]
    lane._run_until_idle()
    assert unserved not in reads
    assert repository.get_field_effect(plan_id).state == "verified"
    waiting = repository.get_field_effect(unserved)
    assert (waiting.state, waiting.failure) == ("reconciling", "restart_readback")
    assert plan_id not in sent and unserved not in sent


@pytest.mark.parametrize(
    "selector",
    ["pending_field_effect_plan_ids", "pending_field_effect_action_plan_ids"],
)
def test_the_pending_selectors_leave_unserved_read_backs_out_before_the_limit(
    effects: _EffectEnvironment, selector: str
) -> None:
    """Both restart selectors leave a withdrawn read-back in a library
    outside the served ones out before their limit (#2200); one whose
    decision stands, or with no served set given, is selected as before."""
    unserved = _withdrawn_read_back(effects).plan.plan_id
    _lane, kept = _lane_read_back(effects)
    pending = getattr(effects.repository, selector)
    served = frozenset({("primary", "ebooks")})
    assert pending(1) == (unserved,)
    assert pending(1, served=served) == (kept.plan.plan_id,)
    assert pending(100, served=frozenset()) == ()
    _restore_authority(effects, kept.plan.authority.decision_id)
    assert pending(100, served=frozenset()) == (kept.plan.plan_id,)


def test_the_lane_observes_a_waiting_read_back_and_plans_nothing_on_its_field(
    effects: _EffectEnvironment,
) -> None:
    """Over the real store and lane (#2200): while a withdrawn write waits for
    its read-back, its field's decisions are not planned and nothing is
    observed for them; a lost connection leaves the read claimed and no pass
    reads it again, while each pass observes the connection through its
    work; once the connection answers, the next pass reads it, its read
    decides it, and the schedule starts over. Nothing is sent for it."""
    decisions, lane = _description_and_tags_lane(effects)
    description = next(
        value for value in decisions if value.destination == "description"
    )
    (plan_id,) = (
        row[0]
        for row in effects.repository._connection.execute(
            "SELECT plan_id FROM field_effects WHERE destination='description'"
        )
    )
    repository = effects.repository
    repository.claim_field_effect(plan_id, "planned", "1" * 64, effects.clock())
    repository.transition_field_effect(plan_id, "claimed", "applying", effects.clock())
    kept = repository.schedule_field_effect_reconciliation(
        plan_id, "applying", effects.clock(), "restart_readback"
    )
    repository.revoke_field_effect_authority(description.decision_id, effects.clock())
    assert repository.field_effect_readback_pending(
        "primary", "ebooks", kept.plan.work_id, "description"
    )
    probes = _probes(effects.capabilities)
    assert not lane._schedule_decision(
        description, lane._schedule_generation, lane._notice_epoch, set()
    )
    assert probes == []
    sent = _sent(effects)
    reads = _reads(effects)
    effects.capabilities.category = "connection_unavailable"
    effects.target.unavailable_scope_next = "connection"
    effects.target.unavailable_reason_next = "connection_unavailable"
    # Restart recovery reads it once and is not stuck on it.
    assert lane._recover_startup()[:2] == (1, 0)
    for _ in range(3):
        lane._run_until_idle()
    assert reads.count(plan_id) == 1
    assert probes.count("description") >= 3
    waiting = repository.get_field_effect(plan_id)
    assert (waiting.state, waiting.failure) == ("reconciling", "restart_readback")
    assert _read_action(effects, plan_id) == ("claimed",)
    effects.capabilities.category = "allowed"
    effects.target._values[effects.target._key(kept.plan)] = kept.plan.desired_value
    # The pass that observes the connection clears its loss; the next one
    # reads the write, and its settling starts the schedule over.
    lane._run_until_idle()
    assert reads.count(plan_id) == 1
    generation = lane._schedule_generation
    lane._run_until_idle()
    assert reads.count(plan_id) == 2
    settled = repository.get_field_effect(plan_id)
    assert (settled.state, settled.failure) == ("verified", None)
    assert lane._schedule_generation > generation
    assert not repository.field_effect_readback_pending(
        "primary", "ebooks", kept.plan.work_id, "description"
    )
    assert plan_id not in sent


@pytest.mark.parametrize(
    ("landed", "outcome"),
    [("desired", ("verified", None)), ("pre", ("stale", "not_applied"))],
    ids=["holds_the_change", "holds_the_value_from_before"],
)
def test_a_cover_sent_before_a_regeneration_is_read_back_and_cleaned_up(
    effects: _EffectEnvironment,
    tmp_path: Path,
    landed: str,
    outcome: tuple[str, object],
) -> None:
    """A cover sent once and then waiting for its connection is kept by the
    run for its read-back with its restore point and no cleanup yet, as a
    waiting cover has none (#2200). The new build's read decides it, its
    decision withdrawn, and only then is its restore point removed. Nothing
    is sent again."""
    operation = _cover(effects)
    plan_id = operation.plan.plan_id
    effects.target.fail_read_after_apply_for.add(plan_id)
    assert effects.service.apply(plan_id).state == "reconciling"
    assert effects.service.reconcile(plan_id).state == "retryable"
    effects.target.fail_reads_for.clear()
    effects.capabilities.category = "connection_unavailable"
    assert effects.service.apply(plan_id).failure == "connection"
    effects.capabilities.category = "allowed"
    copy = copied_store(effects.repository, tmp_path / "sent")
    assert run_regeneration(copy).kind == "regenerated"
    after = open_repository(copy, create=False)
    try:
        kept = after.get_field_effect(plan_id)
        assert (kept.state, kept.failure) == ("reconciling", "restart_readback")
        assert effects.recovery.exists(plan_id)
        assert after._connection.execute(
            "SELECT count(*) FROM field_effect_cleanups WHERE plan_id=?", (plan_id,)
        ).fetchone() == (0,)
        if landed == "pre":
            effects.target._values[effects.target._key(operation.plan)] = (
                operation.plan.pre_value
            )
        sent = _sent(effects)
        service = effects.persisted_service(
            after, effects.target, PersistedFieldEffectAuthority(after)
        )
        assert service.recover_startup()[0] == 1
        read = after.get_field_effect(plan_id)
        assert (read.state, read.failure) == outcome
        assert sent == []
        assert after._connection.execute(
            "SELECT state FROM field_effect_cleanups WHERE plan_id=?", (plan_id,)
        ).fetchall() == [("completed",)]
        assert not effects.recovery.exists(plan_id)
    finally:
        after.close()
    assert opens(copy)


def test_a_sent_write_is_kept_before_its_decision_closes_an_unsent_one(
    effects: _EffectEnvironment, tmp_path: Path
) -> None:
    """The run keeps a write that may have reached Audiobookshelf before it
    closes the writes never sent (#2200): closing an unsent plan revokes its
    decision, which would close a sent retry of the same decision unread.
    Here one decision has both: the sent retry is kept for its read-back
    with its targeted read pending, and only the unsent plan closes."""
    sent = _plan(effects, suffix="1")
    effects.target.fail_next = True
    assert effects.service.apply(sent.plan.plan_id).state == "retryable"
    selected = envelope("title", "new")
    source = effect_decision("title", selected, "1")
    _authorize(effects, source, target_version="version-2")
    unsent = effects.service.plan(
        source,
        connection="primary",
        library="books",
        work_id="book-1",
        destination="title",
        pre_value="old",
        desired_value=selected,
        target_fingerprint="d" * 64,
        target_version="version-2",
        dependency_digests=(DEPENDENCY,),
        capability_digest=CAPABILITY,
    )
    assert unsent is not None and unsent.state == "planned"
    assert unsent.plan.authority.decision_id == sent.plan.authority.decision_id
    assert unsent.plan.plan_id != sent.plan.plan_id
    copy = copied_store(effects.repository, tmp_path / "both")
    assert run_regeneration(copy).kind == "regenerated"
    connection = sqlite3.connect(copy)
    try:
        rows = dict(
            (plan_id, (state, failure))
            for plan_id, state, failure in connection.execute(
                "SELECT plan_id,state,json_extract(document,'$.failure') "
                "FROM field_effects"
            )
        )
        actions = connection.execute(
            "SELECT plan_id,kind,state FROM field_effect_actions"
        ).fetchall()
    finally:
        connection.close()
    assert rows == {
        sent.plan.plan_id: ("reconciling", "restart_readback"),
        unsent.plan.plan_id: ("superseded", "authority_superseded"),
    }
    assert actions == [(sent.plan.plan_id, "targeted_read", "pending")]
    assert opens(copy)
