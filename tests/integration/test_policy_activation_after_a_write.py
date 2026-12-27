"""A policy activation re-reads a work whose stored report predates a write.

Activation retires every current case and restarts its work from the stored
report. When the product has since verified a write to that work, the stored
report no longer says what Audiobookshelf holds, and production refuses to
propose from it (`require_report_current`). Such a work is read again from the
library instead, after a discovery of its library, so its new case starts from
the written value and the activation counts it as checked (ADR-0034).

The harness is `_prepared` with its library model on: discovery, extraction,
proposal and admission behave as production's do against what the library
holds, and the write goes through the real guarded application.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.field_effect_fakes import FakeTargetService
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import (
    GuardedApplicationError,
    GuardedFieldApplication,
    TargetEffectResult,
    TargetServiceUnavailable,
)
from mechanical_librarian.domain.field_effect import FieldEffectPlan
from mechanical_librarian.domain.human_decision import HumanDecision, HumanDecisionError
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import TargetDestination
from mechanical_librarian.domain.review_case import ReviewCase
from tests.integration.test_leaving_automatic_posture import _read
from tests.support.prepared_library import PRODUCER as _PRODUCER
from tests.support.prepared_library import Held as _Held
from tests.support.prepared_library import Library as _Library
from tests.support.prepared_library import accept as _accept
from tests.support.prepared_library import applier as _applier
from tests.support.prepared_library import changed_policy as _changed_policy
from tests.support.prepared_library import planned as _planned
from tests.support.prepared_library import prepared as _prepared

_SITES = ("publication", "advance")


@pytest.fixture(params=_SITES, ids=_SITES)
def library(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[_Library]:
    """One work decided under Automatic, against a modelled library."""
    with _prepared(tmp_path, automatic=True, library_model=request.param) as value:
        yield value


def _held(library: _Library) -> _Held:
    assert library.held is not None
    return library.held


def _written(
    library: _Library, tmp_path: Path
) -> tuple[
    ContinuousGuardedApplication,
    GuardedFieldApplication,
    FakeTargetService,
    FieldEffectPlan,
]:
    """Write Automatic's authors decision and verify it, as the library now holds it."""
    automatic = library.automatic()
    library.root.grant_field_effect_consents("primary", ("ebooks",), ("authors",), 12)
    scheduler, service, target = _applier(library, tmp_path)
    library.now[0] = 13
    scheduler.schedule()
    plan = _planned(library)[automatic.decision_id].plan
    target.seed(plan)
    assert service.apply(plan.plan_id).state == "verified"
    assert plan.desired_value == ["Ada Example"]
    _held(library).write(TargetDestination.AUTHORS, ("Ada Example",))
    return scheduler, service, target, plan


def _answer(case: ReviewCase, outcome: str, key: str, at: int) -> HumanDecision:
    """Pin or unpin the authors field on `case`."""
    proposal = next(
        value for value in case.proposals if value["destination"] == "authors"
    )
    return HumanDecision.create(
        case,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination="authors",
        actor="owner",
        outcome=outcome,
        selected_value=None,
        idempotency_key=key,
        occurred_at=at,
    )


def _ask_me(library: _Library, at: int) -> None:
    """Activate a changed policy that asks about contributor names."""
    root = library.root
    options = dict(DEFAULT_OPTIONS)
    destinations = {
        name: "unsupported" if name == "explicit" else "ask"
        for name in OPTION_CATALOGUE
    }
    options["contributor_names"] = "canonical"
    profile = MetadataPolicyProfile.create("Ask for names", options, destinations)
    resolved = resolve_policy(profile, "ebooks")
    root.create_metadata_policy_draft(profile.canonical_json)
    (active, generation) = root._connection.execute(
        "SELECT active_policy_id,generation FROM metadata_policy_state"
    ).fetchone()
    root.activate_metadata_policy(
        profile.policy_id,
        active,
        (("ebooks", resolved.resolved_id, resolved.canonical_json),),
        at,
        expected_active_generation=generation,
    )


def _transition(library: _Library) -> tuple[Any, ...]:
    return tuple(
        library.root._connection.execute(
            "SELECT t.state,COALESCE(SUM(i.state='complete'),0),"
            "COALESCE(SUM(i.state='failed'),0) FROM metadata_policy_transitions t "
            "JOIN metadata_policy_transition_items i ON i.transition_id=t.transition_id "
            "GROUP BY t.transition_id ORDER BY t.generation DESC LIMIT 1"
        ).fetchone()
    )


def _items(library: _Library) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in library.root._connection.execute(
            "SELECT i.state,i.failure_code,i.report_id FROM metadata_policy_transition_items i "
            "JOIN metadata_policy_transitions t ON t.transition_id=i.transition_id "
            "WHERE t.generation=(SELECT MAX(generation) FROM metadata_policy_transitions)"
        )
    ]


def _current_report(library: _Library) -> str:
    (report_id,) = library.root._connection.execute(
        "SELECT report_id FROM current_metadata_reports WHERE item_id='item-1'"
    ).fetchone()
    assert type(report_id) is str
    return report_id


def _settle(library: _Library, at: int) -> None:
    library.now[0] = at
    library.drain()


def _field_effect_states(library: _Library) -> list[str]:
    return [
        str(state)
        for (state,) in library.root._connection.execute(
            "SELECT state FROM field_effects WHERE work_id='item-1' ORDER BY rowid"
        )
    ]


def _read_again(library: _Library, before: str, proposed: int) -> str:
    """The work was read again, and its new case starts from the written value."""
    held = _held(library)
    report_id = _current_report(library)
    assert report_id != library.report.report_id
    # Nothing was proposed from the report that predates the write.
    assert held.proposed[proposed:] == [report_id]
    assert library.case_id() != before
    case = library.case()
    assert case.report_id == report_id
    assert [
        value["value"]
        for value in case.target["fields"]
        if value["destination"] == "authors"
    ] == [["Ada Example"]]
    assert _transition(library) == ("completed", 1, 0)
    assert _items(library) == [("complete", None, report_id)]
    return report_id


def test_a_changed_policy_reads_a_written_work_again(
    library: _Library, tmp_path: Path
) -> None:
    held = _held(library)
    scheduler, service, target, plan = _written(library, tmp_path)
    before = library.case_id()
    proposed = len(held.proposed)

    _ask_me(library, 30)
    assert library.root._connection.execute(
        "SELECT state FROM review_preparation_scans"
    ).fetchall() == [("queued",)]
    _settle(library, 31)

    # One discovery of the library, then one extraction of the work.
    assert library.external == ["discovery", "extraction"]
    _read_again(library, before, proposed)
    authors = _read(library, scheduler)["fields"]["authors"]
    assert authors["owner_control"]["current"] == ["Ada Example"]

    # The owner can pin the field on the new case, and answering it with the
    # value it offers plans nothing that goes stale: the library still holds
    # what was written.
    case = library.case()
    library.root.record_human_decision(_answer(case, "pin", "pin-after-the-read", 40))
    assert library.root._connection.execute(
        "SELECT count(*) FROM owner_field_answers WHERE destination='authors' "
        "AND pin_fingerprint IS NOT NULL AND review_case_id=?",
        (case.review_case_id,),
    ).fetchone() == (1,)
    library.root.record_human_decision(
        _answer(case, "unpin", "unpin-after-the-read", 41)
    )
    try:
        library.root.record_human_decision(
            _accept(case, "authors", "accept-after-the-read", 42)
        )
    except HumanDecisionError as refused:
        # The library already holds the offered value, so the field offers
        # no answer to record; either way nothing may plan a stale write.
        assert str(refused) == "unsupported"
    library.now[0] = 43
    scheduler.schedule()
    for operation in _planned(library).values():
        if operation.state == "planned":
            target.seed(operation.plan)
            service.apply(operation.plan.plan_id)
    assert "stale" not in _field_effect_states(library)
    assert target.read(plan).value == ["Ada Example"]

    # The next scan lists the written authors it has already seen, so it
    # carries the work forward without extracting it again.
    library.root.request_review_scan("primary", "ebooks", "lib-1", _PRODUCER, 50)
    _settle(library, 51)
    assert library.external == ["discovery", "extraction", "discovery"]


def test_leaving_automatic_reads_a_written_work_again(
    library: _Library, tmp_path: Path
) -> None:
    held = _held(library)
    _written(library, tmp_path)
    before = library.case_id()
    proposed = len(held.proposed)

    library.leave_automatic()

    assert library.root.shadow_posture() == "preview"
    assert library.external == ["discovery", "extraction"]
    _read_again(library, before, proposed)


def test_a_changed_policy_restarts_an_unwritten_work_from_its_report(
    library: _Library,
) -> None:
    held = _held(library)
    proposed = len(held.proposed)

    _ask_me(library, 30)
    # The scan was never queued for a discovery.
    assert library.root._connection.execute(
        "SELECT state FROM review_preparation_scans"
    ).fetchall() == [("processing",)]
    _settle(library, 31)

    assert library.external == []
    assert held.proposed[proposed:] == [library.report.report_id]
    assert _transition(library) == ("completed", 1, 0)
    assert _items(library) == [("complete", None, library.report.report_id)]


def test_reading_a_written_work_again_is_not_a_scheduled_search(
    library: _Library, tmp_path: Path
) -> None:
    _written(library, tmp_path)
    library.root._connection.execute(
        "UPDATE review_preparation_work SET research_not_before=25"
    )
    library.root._connection.commit()

    _ask_me(library, 30)

    assert library.root._connection.execute(
        "SELECT stage,research_not_before FROM review_preparation_work"
    ).fetchall() == [("extraction", None)]
    _settle(library, 31)
    (extraction,) = _held(library).extractions
    assert extraction.research is False


def test_retry_reads_a_written_work_again_after_its_extraction_failed(
    library: _Library, tmp_path: Path
) -> None:
    held = _held(library)
    _written(library, tmp_path)
    held.failures.append("unknown")

    _ask_me(library, 30)
    _settle(library, 31)

    assert _transition(library) == ("completed_with_failures", 0, 1)
    assert _items(library) == [("failed", "failed", library.report.report_id)]
    transition = library.root.metadata_policy_transition()
    assert transition is not None
    library.root.retry_metadata_policy_transition(transition.transition_id, 40)
    assert library.root._connection.execute(
        "SELECT stage,state FROM review_preparation_work"
    ).fetchall() == [("extraction", "queued")]
    _settle(library, 41)

    assert library.external == ["discovery", "extraction", "extraction"]
    assert _transition(library) == ("completed", 1, 0)
    assert _items(library) == [("complete", None, _current_report(library))]


def test_retry_reads_again_a_work_written_after_the_activation(
    library: _Library, tmp_path: Path
) -> None:
    """A write that lands after the activation restarted the work fails it stale.

    The write was still out when the policy changed, so the work restarted
    from its report as before, and proposal refused that report once the
    write verified. Retrying reads the work again.
    """
    held = _held(library)
    root = library.root
    automatic = library.automatic()
    root.grant_field_effect_consents("primary", ("ebooks",), ("authors",), 12)
    scheduler, _, _ = _applier(library, tmp_path)
    library.now[0] = 13
    scheduler.schedule()
    plan = _planned(library)[automatic.decision_id].plan
    root.claim_field_effect(plan.plan_id, "planned", "c" * 64, 14)
    root.transition_field_effect(plan.plan_id, "claimed", "applying", 15)

    _ask_me(library, 30)
    root.transition_field_effect(plan.plan_id, "applying", "verified", 31)
    held.write(TargetDestination.AUTHORS, ("Ada Example",))
    _settle(library, 32)

    assert library.external == []
    assert _transition(library) == ("completed_with_failures", 0, 1)
    assert _items(library) == [("failed", "stale", library.report.report_id)]
    transition = root.metadata_policy_transition()
    assert transition is not None
    root.retry_metadata_policy_transition(transition.transition_id, 40)
    assert root._connection.execute(
        "SELECT state FROM review_preparation_scans"
    ).fetchall() == [("queued",)]
    _settle(library, 41)

    assert library.external == ["discovery", "extraction"]
    assert _transition(library) == ("completed", 1, 0)
    assert _items(library) == [("complete", None, _current_report(library))]
    assert [
        value["value"]
        for value in library.case().target["fields"]
        if value["destination"] == "authors"
    ] == [["Ada Example"]]


def test_an_activation_keeps_a_requested_scan_waiting_for_its_discovery(
    library: _Library,
) -> None:
    """A scan requested and not yet started still discovers its library."""
    library.root.request_review_scan("primary", "ebooks", "lib-1", _PRODUCER, 20)
    assert library.root._connection.execute(
        "SELECT state FROM review_preparation_scans"
    ).fetchall() == [("queued",)]

    _ask_me(library, 30)

    assert library.root._connection.execute(
        "SELECT state FROM review_preparation_scans"
    ).fetchall() == [("queued",)]
    _settle(library, 31)
    assert library.external == ["discovery"]
    assert _transition(library) == ("completed", 1, 0)


def _plan_events(library: _Library, plan_id: str) -> list[str]:
    return [
        str(kind)
        for (kind,) in library.root._connection.execute(
            "SELECT kind FROM field_effect_events WHERE plan_id=? ORDER BY rowid",
            (plan_id,),
        )
    ]


class _Unconfirmed:
    """A write sent while its answer never came back (#2566).

    The request reaches Audiobookshelf, which applies it where ``landed``,
    its response is lost, and Audiobookshelf is unreachable from then on, so
    the plan waits as `stale` for its connection, with an `applying` event.
    """

    def __init__(
        self,
        library: _Library,
        tmp_path: Path,
        decision_id: str,
        *,
        landed: bool,
        next_try: bool = False,
        removed_during: str | None = None,
    ) -> None:
        self.library = library
        self.scheduler, _, self.target = _applier(library, tmp_path)
        self.scheduler._scan_progress = lambda *_: None
        self.reachable = True
        self.sent: list[str] = []
        self.capability = self.scheduler._capabilities[("primary", "ebooks")]
        library.now[0] = 13
        self.scheduler.schedule()
        operation = _planned(library)[decision_id]
        self.plan_id = operation.plan.plan_id
        self.target.seed(operation.plan)
        self.target.ambiguous_next = "desired" if landed else "pre"
        read, apply = self.target.read, self.target.apply

        def unreachable_read(plan: FieldEffectPlan) -> Any:
            if not self.reachable:
                if removed_during == "read":
                    self.scheduler.revoke("primary", "ebooks")
                raise TargetServiceUnavailable("connection", "connection_unavailable")
            return read(plan)

        def counted(plan: FieldEffectPlan) -> TargetEffectResult:
            self.sent.append(plan.plan_id)
            result = apply(plan)
            # Only the first send loses its answer and the connection.
            self.reachable = self.reachable and plan.plan_id != self.plan_id
            if removed_during == "request" and plan.plan_id == self.plan_id:
                self.scheduler.revoke("primary", "ebooks")
                raise TargetServiceUnavailable("connection", "connection_unavailable")
            return result

        self.target.read = unreachable_read  # type: ignore[method-assign]  # reason: the lost connection after the send is the seam under test.
        self.target.apply = counted  # type: ignore[method-assign]  # reason: counting sends proves the write is never sent twice.
        # A write without a permission waits for its read, so nothing is raised.
        with (
            suppress(GuardedApplicationError)
            if removed_during
            else pytest.raises(GuardedApplicationError)
        ):
            self.scheduler._run_until_idle()
        self.capability.category = "connection_unavailable"
        events = ["planned", "claimed", "applying", "reconciling", "retryable"]
        if not next_try:
            # The next try finds the connection lost.
            self.scheduler._run_until_idle()
            events.append("stale")
        if removed_during is None:
            assert _plan_events(library, self.plan_id) == events
        if landed:
            desired = operation.plan.desired_value
            _held(library).write(
                TargetDestination(operation.plan.destination),
                tuple(desired) if isinstance(desired, list) else str(desired),
            )

    def reconnect(self) -> None:
        """Audiobookshelf answers again; each pass is a later second, so the
        lost connection's record is older than the observation that clears it."""
        self.reachable = True
        self.capability.category = "allowed"
        for _ in range(4):
            self.library.now[0] += 1
            self.scheduler.wake()
            self.scheduler._run_until_idle()


def _change(library: _Library, change: str) -> None:
    if change == "unrelated":
        _changed_policy(library, 30)
        _settle(library, 31)
    elif change == "ask_me":
        _ask_me(library, 30)
        _settle(library, 31)
    else:
        library.leave_automatic()


def _kept_for_readback(
    library: _Library, write: _Unconfirmed, decision_id: str
) -> None:
    """The plan waits for its read, through passes that run while
    Audiobookshelf is still unreachable."""
    operation = _planned(library)[decision_id]
    assert (operation.state, operation.failure) == ("reconciling", "restart_readback")
    assert library.root._connection.execute(
        "SELECT kind,state FROM field_effect_actions WHERE plan_id=?",
        (write.plan_id,),
    ).fetchall() == [("targeted_read", "pending")]
    # Its case never authorizes it again, so its read alone decides it.
    assert not library.root.field_effect_authority_held(decision_id)
    for _ in range(3):
        library.now[0] += 1
        write.scheduler.wake()
        try:
            write.scheduler._run_until_idle()
        except GuardedApplicationError:
            pass
    operation = _planned(library)[decision_id]
    assert (operation.state, operation.failure) == ("reconciling", "restart_readback")
    assert write.sent == [write.plan_id]


_CHANGES = [
    ("owner", "unrelated"),
    ("automatic", "unrelated"),
    ("automatic", "ask_me"),
    ("automatic", "leave_automatic"),
]


def _owner_title(library: _Library) -> str:
    """The owner accepts a proposed title and lets it be written."""
    case = library.case()
    decision = _accept(case, "title", "accept-before-the-change", 11)
    library.root.record_human_decision(decision)
    library.root.grant_field_effect_consents("primary", ("ebooks",), ("title",), 12)
    return decision.decision_id


def _automatic_authors(library: _Library) -> str:
    library.root.grant_field_effect_consents("primary", ("ebooks",), ("authors",), 12)
    return library.automatic().decision_id


@pytest.mark.parametrize(("origin", "change"), _CHANGES)
def test_a_write_sent_before_the_change_is_read_back_not_closed(
    library: _Library, tmp_path: Path, origin: str, change: str
) -> None:
    """A write that may have landed is read back across an activation (#2566).

    Retiring its case closed such a plan unread, so nothing ever said
    whether the change landed, and the owner could be asked again about a
    value Audiobookshelf already held. It is kept as `reconciling` with a
    read-back pending, as an upgrade run keeps one (ADR-0108, #2200), and its
    read alone decides it: it is never sent again.
    """
    decision_id = (
        _owner_title(library) if origin == "owner" else _automatic_authors(library)
    )
    write = _Unconfirmed(library, tmp_path, decision_id, landed=True)

    _change(library, change)

    _kept_for_readback(library, write, decision_id)
    write.reconnect()
    _settle(library, 60)
    write.reconnect()

    assert _planned(library)[decision_id].state == "verified"
    assert _plan_events(library, write.plan_id)[-2:] == ["reconciling", "verified"]
    # Sent once, and nothing else was sent: no carried or successor
    # decision wrote the field again.
    assert write.sent == [write.plan_id]
    assert library.root._connection.execute(
        "SELECT count(*) FROM field_effect_events WHERE kind='applying'"
    ).fetchone() == (1,)


@pytest.mark.parametrize(("origin", "change"), _CHANGES)
def test_a_write_sent_before_the_change_that_did_not_land_is_not_sent_again(
    library: _Library, tmp_path: Path, origin: str, change: str
) -> None:
    """The read-back that finds the earlier value closes the plan unsent.

    It ends as a plan still writing when its case was retired ends, and
    whatever stands now writes the field: the owner's carried answer, or
    Automatic's decision under the active policy, each once, through every
    guard (#2566).
    """
    decision_id = (
        _owner_title(library) if origin == "owner" else _automatic_authors(library)
    )
    write = _Unconfirmed(library, tmp_path, decision_id, landed=False)

    _change(library, change)

    _kept_for_readback(library, write, decision_id)
    write.reconnect()
    _settle(library, 60)
    write.reconnect()

    operation = _planned(library)[decision_id]
    assert (operation.state, operation.failure) == ("stale", "not_applied")
    assert _plan_events(library, write.plan_id)[-2:] == ["reconciling", "stale"]
    # The kept plan was sent once, before the change, and never again.
    assert write.sent.count(write.plan_id) == 1
    # Anything else sent is another plan, sent once and verified: the
    # owner's answer is carried to the new case and written there.
    others = write.sent[1:]
    if origin == "owner":
        assert len(others) == 1
    assert write.sent[0] == write.plan_id
    assert len(set(others)) == len(others)
    for plan_id in others:
        assert library.root._connection.execute(
            "SELECT state FROM field_effects WHERE plan_id=?", (plan_id,)
        ).fetchone() == ("verified",)


def _offline_passes(write: _Unconfirmed) -> None:
    for _ in range(3):
        write.library.now[0] += 1
        write.scheduler.wake()
        try:
            write.scheduler._run_until_idle()
        except GuardedApplicationError:
            pass


@pytest.mark.parametrize("origin", ("owner", "automatic"))
@pytest.mark.parametrize("found", ("landed", "not_landed", "other"))
@pytest.mark.parametrize("regrant", ("never", "before_read", "after_read"))
@pytest.mark.parametrize("waits_for", ("connection", "next_try"))
def test_a_write_sent_before_its_permission_was_removed_is_read_back(
    library: _Library,
    tmp_path: Path,
    waits_for: str,
    regrant: str,
    found: str,
    origin: str,
) -> None:
    """Removing permission stops new writes at once, but a change already sent is
    read before it is closed, so Activity says whether it landed (#2812). A new
    permission writes one that did not land, under a new plan."""
    destination = "title" if origin == "owner" else "authors"
    decision_id = (
        _owner_title(library) if origin == "owner" else _automatic_authors(library)
    )
    write = _Unconfirmed(
        library,
        tmp_path,
        decision_id,
        landed=found == "landed",
        next_try=waits_for == "next_try",
    )
    if found == "other":
        write.target.drift(
            _planned(library)[decision_id].plan,
            "Another title" if origin == "owner" else ["Another Author"],
        )

    write.scheduler.revoke("primary", "ebooks")
    # The removal itself keeps the plan for its read, before any later pass.
    assert _planned(library)[decision_id].state == "reconciling"
    if regrant == "before_read":
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), (destination,), library.now[0] + 1
        )
    _offline_passes(write)

    def first() -> tuple[str, str | None]:
        row = library.root._connection.execute(
            "SELECT state,json_extract(document,'$.failure') FROM field_effects "
            "WHERE plan_id=?",
            (write.plan_id,),
        ).fetchone()
        return row[0], row[1]

    assert first() == ("reconciling", "restart_readback")
    assert write.sent == [write.plan_id]
    write.reconnect()
    if regrant == "after_read":
        assert write.sent == [write.plan_id]
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), (destination,), library.now[0] + 1
        )
        write.reconnect()

    assert (
        first()
        == {
            "landed": ("verified", None),
            "not_landed": ("stale", "consent"),
            "other": ("stale", "third_value"),
        }[found]
    )
    # The first plan is sent once. Another is sent only for a change that did
    # not land, and only under the new permission.
    again = write.sent[1:]
    assert len(again) == (found == "not_landed" and regrant != "never")
    assert write.plan_id not in again


@pytest.mark.parametrize("origin", ("owner", "automatic"))
@pytest.mark.parametrize("landed", (False, True))
@pytest.mark.parametrize("regrant", ("before_read", "after_read"))
def test_a_failed_read_after_a_removed_permission_leaves_the_choice_to_a_new_one(
    library: _Library, tmp_path: Path, regrant: str, landed: bool, origin: str
) -> None:
    """A read Audiobookshelf answers with an error proves nothing, so the plan
    ends unconfirmed, and the choice waits for the next permission (#2812)."""
    destination = "title" if origin == "owner" else "authors"
    decision_id = (
        _owner_title(library) if origin == "owner" else _automatic_authors(library)
    )
    write = _Unconfirmed(library, tmp_path, decision_id, landed=landed)

    def grant() -> None:
        library.root.grant_field_effect_consents(
            "primary", ("ebooks",), (destination,), library.now[0] + 1
        )

    write.scheduler.revoke("primary", "ebooks")
    if regrant == "before_read":
        grant()
    write.target.fail_read_next = True
    write.reconnect()
    assert library.root._connection.execute(
        "SELECT state,json_extract(document,'$.failure') FROM field_effects "
        "WHERE plan_id=?",
        (write.plan_id,),
    ).fetchone() == ("stale", "restart_readback")
    if regrant == "after_read":
        assert write.sent == [write.plan_id]
        grant()
        write.reconnect()

    again = _planned(library)[decision_id]
    assert again.plan.plan_id != write.plan_id
    # The new plan reads before it writes, so a change that landed is not sent.
    assert (again.state, len(write.sent)) == (
        ("stale", 1) if landed else ("verified", 2)
    )


@pytest.mark.parametrize("landed", (False, True))
@pytest.mark.parametrize("during", ("request", "read"))
def test_a_permission_removed_while_a_change_is_on_its_way_does_not_close_it_unread(
    library: _Library, tmp_path: Path, during: str, landed: bool
) -> None:
    """The plan is neither waiting nor finished when the permission ends (#2812)."""
    decision_id = _owner_title(library)
    write = _Unconfirmed(
        library, tmp_path, decision_id, landed=landed, removed_during=during
    )
    _offline_passes(write)
    assert write.sent == [write.plan_id]
    waiting = _planned(library)[decision_id]
    assert (waiting.plan.plan_id, waiting.state) == (write.plan_id, "reconciling")
    write.reconnect()

    operation = _planned(library)[decision_id]
    assert operation.plan.plan_id == write.plan_id
    assert (operation.state, operation.failure) == (
        ("verified", None) if landed else ("stale", "consent")
    )
    assert write.sent == [write.plan_id]


def test_a_write_never_sent_closes_with_its_permission(
    library: _Library, tmp_path: Path
) -> None:
    decision_id = _owner_title(library)
    scheduler, _, target = _applier(library, tmp_path)
    library.now[0] = 13
    scheduler.schedule()
    target.seed(_planned(library)[decision_id].plan)
    scheduler._capabilities[("primary", "ebooks")].category = "connection_unavailable"
    scheduler._run_until_idle()
    assert _planned(library)[decision_id].failure == "connection"

    scheduler.revoke("primary", "ebooks")

    operation = _planned(library)[decision_id]
    assert (operation.state, operation.failure) == ("superseded", "consent_revoked")
    assert "applying" not in _plan_events(library, operation.plan.plan_id)
