"""One durable document, written and read back the way the product does it.

Every other Activity proof in this suite stops at a seam. The persistence tests
assert the record the query projects; the composer tests build that record in
Python and assert the words; the component tests are given the words as props.
Each passes while the join between them is wrong, and a broken lookup renders
as ``Recorded`` -- which reads as a reasonable non-change row rather than as a
fault. This module closes that gap: the documents are
written through the real guarded application, read back through the real
activity query, and joined to their real report by the real application layer,
and what is asserted is the sentence an owner would read (#636).
"""

from __future__ import annotations

import copy
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence.activity_facts import ActivityFactStore
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.schema import (
    _REPORT_BROWSE_FACTS_INSERT_SQL,
)
from mechanical_librarian.adapters.providers.audible_catalog_metadata import (
    _candidate as _audible_candidate,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import (
    AuthoritySnapshot,
    GuardedFieldApplication,
)
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain.automatic_decision import (
    F19A_QUALIFICATION_MANIFEST_SHA256,
    AutomaticDecision,
)
from mechanical_librarian.domain.cover_automatic_decision import CoverAutomaticDecision
from mechanical_librarian.domain.description_advice import AuthoredDescriptionDecision
from mechanical_librarian.domain.field_effect import (
    EffectAuthority,
    EffectConsent,
    FieldEffectOperation,
    FieldEffectPlan,
)
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.readable_activity import value_text
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
from mechanical_librarian.interfaces.web.app import _ActivityEvent, _ActivityResponse
from tests.support.audiobook_providers import payload
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    audio_local_claims,
    manual_audiobook_observation,
)
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.description_advice import _prepared
from tests.support.field_effects import (  # noqa: F401
    CAPABILITY,
    DEPENDENCY,
    _authorize,
    _current_case,
    _EffectEnvironment,
    _plan,
    _replan,
    effects,
    envelope,
    metadata_report,
)
from tests.support.genre_reports import genre_report
from tests.support.ledger_copies import assert_ledger_copies
from tests.support.ledger_partition import (
    copied_store,
    opens,
    regenerate,
    rewrite_no_change,
    run_regeneration,
)
from tests.support.owner_field_record import resume
from tests.support.owner_values import OwnerStore
from tests.support.proposal_evidence import (
    _claim,
    _fields,
    _local_description,
    _provider,
    _target_work_candidate,
    _target_work_report,
)
from tests.support.proposal_evidence import _report as _proposal_report

ORCHARD = {"kind": "text", "value": "The Silent Orchard"}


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


@pytest.mark.parametrize(
    ("authority", "label"),
    (("hardcover", "Hardcover"), ("audnexus", "Audnexus")),
)
def test_automatic_description_read_model_names_only_its_bound_source(
    effects: _EffectEnvironment,  # noqa: F811
    authority: str,
    label: str,
) -> None:
    decision = _automatic_candidate_decision(effects, authority=authority)

    detail = InspectCurrentReviewCase(effects.repository).run(decision.review_case_id)
    description = next(
        field for field in detail["fields"] if field["destination"] == "description"
    )

    assert description["automatic_selection_sources"] == [label]


def test_equivalent_local_description_keeps_exact_automatic_authority_after_reopen(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    candidate = _target_work_candidate("catalogue", "edition-1", "work-1")
    local = _local_description("A QUALIFIED DESCRIPTION.")
    report = _target_work_report(
        (("catalogue", "hardcover", (candidate,), True),),
        additional_local_claims=(local,),
    )
    proposal = evaluate_report(report)
    result = next(
        value
        for value in proposal.results
        if value.destination is TargetDestination.DESCRIPTION
    )
    alternative = result.alternatives[0]
    assert alternative.value.value == "A qualified description."

    decisions = _automatic_decisions(
        effects,
        report,
        "description_fill",
        "safe_plain_text",
        qualified=True,
    )
    decision = next(
        value
        for value in decisions
        if value.destination == "description" and value.outcome == "candidate"
    )
    assert decision.candidate_id == alternative.alternative_id

    effects.repository.close()
    effects.repository = open_repository(
        effects.database_path, create=False, cross_thread=True
    )
    ShadowOutcomeSet.from_json(
        effects.repository.persist_shadow_outcome(decision.review_case_id, 4)
    )
    persisted = tuple(
        AutomaticDecision.from_json(value)
        for value in effects.repository.get_review_case_decisions(
            decision.review_case_id
        )
        if AutomaticDecision.from_json(value).destination == "description"
    )
    assert persisted == (decision,)

    authority = PersistedFieldEffectAuthority(effects.repository).resolve(decision)
    assert authority.decision_value == {
        "kind": "text",
        "value": "A qualified description.",
    }
    detail = InspectCurrentReviewCase(effects.repository).run(decision.review_case_id)
    description = next(
        field for field in detail["fields"] if field["destination"] == "description"
    )
    assert description["automatic_decision"] == {
        "candidate_id": alternative.alternative_id,
        "decision_id": decision.decision_id,
        "destination": "description",
        "occurred_at": 4,
        "outcome": "candidate",
        "proposal_id": decision.proposal_id,
        "review_case_id": decision.review_case_id,
        "selected_value": {"kind": "text", "value": "A qualified description."},
        "target_fingerprint": decision.target_fingerprint,
    }
    assert description["automatic_selection_sources"] == ["Hardcover"]
    assert effects.repository._connection.execute(
        "SELECT count(*) FROM field_effects"
    ).fetchone() == (0,)
    activity = next(
        event for event in _ledger(effects) if event["event_id"] == decision.decision_id
    )
    assert _facts(activity)["New value"] == "A qualified description."


def test_a_qualified_automatic_decision_reaches_activity_without_raw_inserts(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    decision = _qualified_no_change_decision(effects)

    # Replaying the exact successor's shadow outcome cannot manufacture a
    # second automatic fact, and an automatic no-change is not owner work.
    ShadowOutcomeSet.from_json(
        effects.repository.persist_shadow_outcome(decision.review_case_id, 4)
    )
    assert effects.repository.count_current_attention_fields(None) == 0
    assert [
        AutomaticDecision.from_json(value)
        for value in effects.repository.get_review_case_decisions(
            decision.review_case_id
        )
        if AutomaticDecision.from_json(value).destination == decision.destination
    ] == [decision]

    automatic = next(
        event for event in _ledger(effects) if event["event_id"] == decision.decision_id
    )
    assert automatic["category"] == "automatic"
    assert automatic["state"] == "recorded"
    assert decision.outcome == "keep_current"
    assert automatic["change"] == "Kept Secret History"
    assert _facts(automatic)["New value"] == "Secret History"


def test_missing_authority_degrades_one_supported_automatic_decision(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    decision = _qualified_no_change_decision(effects)
    effects.repository._connection.execute(
        "DROP TRIGGER shadow_decision_outcomes_no_delete"
    )
    effects.repository._connection.execute(
        "DELETE FROM shadow_outcome_field_facts WHERE review_case_id=?",
        (decision.review_case_id,),
    )
    effects.repository._connection.execute(
        "DELETE FROM shadow_decision_outcomes WHERE review_case_id=?",
        (decision.review_case_id,),
    )
    effects.repository._connection.commit()

    retained = effects.repository.field_effect_activity_page(
        search=None,
        event_type="metadata",
        occurred_after=0,
        page=1,
        page_size=25,
    )
    assert retained["total"] == 1
    assert retained["events"][0]["record"] == {
        "source_kind": "degraded",
        "degraded_reason": "automatic_authority_unavailable",
    }


def test_an_unqualified_policy_records_no_automatic_decision(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    assert _automatic_no_change_decisions(effects, qualified=False) == ()
    assert not [event for event in _ledger(effects) if event["category"] == "automatic"]


def test_a_qualified_automatic_no_change_is_recorded_by_normal_scheduling(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    report = metadata_report("Paper Moons: Larkspur", "a", "b", item_id="book-1")
    effects.repository.publish(report, lambda: True)
    retry = _plan(
        effects,
        destination="subtitle",
        pre="Original subtitle",
        desired="Replacement subtitle",
        suffix="e",
    )
    effects.target.fail_next = True
    assert effects.service.apply(retry.plan.plan_id).state == "retryable"

    decision = _qualified_no_change_decision(effects)

    class UnexpectedAuthority:
        def resolve(
            self,
            _decision: HumanDecision
            | AutomaticDecision
            | CoverAutomaticDecision
            | AuthoredDescriptionDecision,
        ) -> AuthoritySnapshot:
            raise AssertionError("keep-current decision reached authority")

        def current(self, _authority: EffectAuthority) -> bool:
            raise AssertionError("keep-current decision reached authority")

    scheduler = ContinuousGuardedApplication(
        effects.repository,
        {("primary", "ebooks"): cast(GuardedFieldApplication, SimpleNamespace())},
        {("primary", "ebooks"): SimpleNamespace()},
        UnexpectedAuthority(),
        (("primary", "ebooks"),),
        lambda: 10,
        lambda *_: None,
    )
    assert scheduler.schedule() == 0
    no_change = next(
        event for event in _ledger(effects) if event["state"] == "no_change_required"
    )
    assert decision.to_json() in effects.repository.get_review_case_decisions(
        decision.review_case_id
    )
    assert no_change["change"] == "Kept Secret History"
    # An automatic no-change row stays Automatic's, where an owner's is listed
    # with the owner's choices.
    assert (no_change["event_type"], no_change["category"]) == ("metadata", "automatic")

    waiting = _ledger(effects, search="Waiting to retry")
    assert [(event["state"], event["destination"]) for event in waiting] == [
        ("retryable", "subtitle")
    ]
    no_change_rows = _ledger(effects, search="No change needed")
    assert [event["state"] for event in no_change_rows] == ["no_change_required"]
    assert _ledger(effects, search="retryable") == []
    assert _ledger(effects, search="no_change_required") == []
    # Its copy is the title Activity shows for it now (ADR-0108).
    assert (
        assert_ledger_copies(effects.repository)["activity_no_change_automatic_policy"]
        == 1
    )
    # The subtitle write Audiobookshelf may have received stops no run: the
    # run keeps it for its read-back, which the next start reads (#2200), and
    # the store it leaves opens.
    path = copied_store(effects.repository, effects.database_path.parent / "copy")
    outcome = run_regeneration(path, retire_pending=True)
    assert outcome.kind == "regenerated"
    assert [report.readback for report in outcome.reports] == [1]
    assert opens(path)
    # While Automatic's decision is there the row agrees with it in full; the
    # command's ledger-only admission cannot see that. The run drops the
    # derived decision it was checked against, so the store it leaves opens,
    # as any regeneration's does.
    path = copied_store(effects.repository, effects.database_path.parent / "changed")
    rewrite_no_change(path, "target_version", "0" * 64)
    assert not opens(path)
    assert run_regeneration(path, retire_pending=True).kind == "regenerated"
    assert opens(path)


# Activity's rows whose source is ledger (ADR-0108), by the identifier each
# row carries: an owner decision's event, a write plan (its row is the plan's
# group), a no-change row, an owner's authored description and an owner's cover
# choice. A choice the question check carried has no row of its own.
_LEDGER_ROW_IDS = (
    "SELECT event_id FROM human_decision_events "
    "UNION ALL SELECT plan_id FROM field_effects "
    "UNION ALL SELECT event_id FROM field_effect_no_changes "
    "UNION ALL SELECT decision_id FROM owner_authored_descriptions "
    "UNION ALL SELECT selection.selection_id FROM owner_cover_selections selection "
    "JOIN human_decisions decision ON decision.decision_id=selection.decision_id "
    "WHERE decision.carried_from IS NULL"
)


def _activity_paths(
    path: Path, search: str | None = None
) -> dict[str, dict[str, object]]:
    """Read Activity from the store at ``path`` on the in-memory fact store and
    on the canonical union, assert both serve the same page, and return its
    rows by the ledger identifier each carries."""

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

    canonical = open_repository(path, create=False)
    reader = open_repository(path, create=False, authority=canonical.authority)
    try:
        reader.configure_activity_page_reader(
            ActivityFactStore(path.with_name("activity-facts.sqlite"))
        )
        reader.initialize_activity_facts()
        actual = application(reader).activity(search=search, page_size=100)
        # The fact store served it, rather than falling back.
        assert reader._field_effect_activity._activity_facts is not None
        assert actual == application(canonical).activity(search=search, page_size=100)
    finally:
        reader.close()
        canonical.close()
    _ActivityResponse.model_validate(actual)
    events = cast(list[dict[str, object]], actual["events"])
    return {
        str(event.get("transition_id") or event["change_id"]): event for event in events
    }


def _regenerated_reading(path: Path) -> tuple[dict[str, str], set[str]]:
    """Read the store's ledger rows on Activity, regenerate its derived
    partition and read them again: each is listed with the same work, library
    and work id, found by its title, and an owner's row keeps its author label
    and value facts byte for byte. Returns the owner rows' author labels and
    the automatic rows."""
    connection = sqlite3.connect(path)
    try:
        ledger = {row_id for (row_id,) in connection.execute(_LEDGER_ROW_IDS)}
    finally:
        connection.close()
    before = {
        row_id: event
        for row_id, event in _activity_paths(path).items()
        if row_id in ledger
    }
    assert set(before) == ledger
    regenerate(path)
    assert opens(path)
    after = _activity_paths(path)
    assert ledger <= set(after)
    owner = {row_id for row_id, event in before.items() if event["category"] == "owner"}
    for row_id, event in before.items():
        moved = after[row_id]
        for key in ("work_label", "library", "destination", "category", "state"):
            assert moved[key] == event[key], (row_id, key)
        # Every row says the same change; Automatic's rows keep no copy of
        # their authors, a reading ADR-0108 accepts, and the owner's read as
        # they did.
        assert moved["change"] == event["change"], row_id
        if row_id in owner:
            assert moved["author_label"] == event["author_label"], row_id
            assert json.dumps(moved["evidence"]) == json.dumps(event["evidence"])
    for row_id, event in before.items():
        title = str(event["work_label"])
        assert title != "Recorded work"
        assert row_id in _activity_paths(path, search=title), row_id
    return {row_id: str(before[row_id]["author_label"]) for row_id in owner}, set(
        before
    ) - set(owner)


def test_activity_keeps_every_ledger_row_across_a_regeneration(
    effects: _EffectEnvironment,  # noqa: F811
    tmp_path: Path,
) -> None:
    """Owner accepts, a keep, a withdrawal, a write, an owner and an automatic
    no-change row and an owner's authored description all read as they did
    once the derived rows they were made against are gone (ADR-0108)."""
    # The owner's genres: an accept written, a Resume, an accept of the
    # written value (an owner no-change row), then a keep withdrawn.
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    report = genre_report()
    store = OwnerStore(root, None)
    try:
        store.automatic("genres", "replace", report.target.library)
        store.publish(report)
        genres = {"kind": "list", "value": ["Fantasy"]}
        store.write(store.decide("accept", genres, destination="genres"))
        assert resume(
            store.repository, store.case.review_case_id, "genres", store.clock()
        )
        store.decide("accept", genres, destination="genres")
        store.decide("keep_current", destination="genres")
        store.decide("withdraw", destination="genres")
        owner_path = copied_store(store.repository, tmp_path / "owner-store")
    finally:
        store.close()
    owner, automatic = _regenerated_reading(owner_path)
    assert len(owner) == 6 and not automatic
    # Each keeps the report's author label, from its copy.
    assert set(owner.values()) == {"Ada Example"}
    # An automatic no-change row of normal scheduling.
    _qualified_no_change_decision(effects)
    ContinuousGuardedApplication(
        effects.repository,
        {("primary", "ebooks"): cast(GuardedFieldApplication, SimpleNamespace())},
        {("primary", "ebooks"): SimpleNamespace()},
        PersistedFieldEffectAuthority(effects.repository),
        (("primary", "ebooks"),),
        lambda: 10,
        lambda *_: None,
    ).schedule()
    automatic_path = copied_store(effects.repository, tmp_path / "automatic-store")
    (kept,) = (
        event["change"]
        for event in _activity_paths(automatic_path).values()
        if event["state"] == "no_change_required"
    )
    assert kept == "Kept Secret History"
    owner, automatic = _regenerated_reading(automatic_path)
    assert not owner and len(automatic) == 1
    # The owner's authored description, settled with no change.
    (tmp_path / "authored").mkdir(mode=0o700)
    repository, advice, binding, candidate, _ = _prepared(
        tmp_path / "authored", same_current=True
    )
    try:
        authored = advice.admit(candidate.candidate_id, binding, "human", "a" * 64, 11)
        assert repository.record_current_field_effect_no_change(authored, 12)
        authored_path = copied_store(repository, tmp_path / "authored-store")
    finally:
        repository.close()
    owner, automatic = _regenerated_reading(authored_path)
    assert authored.decision_id in owner and len(owner) == 2


def test_one_preparation_gathers_only_its_automatic_checks(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """Keeps and scheduled no-changes share one key; a change and a write never do."""
    effects.repository.publish(
        metadata_report("Paper Moons: Larkspur", "a", "b", item_id="book-1"),
        lambda: True,
    )
    _plan(
        effects,
        destination="subtitle",
        pre="Original subtitle",
        desired="Replacement subtitle",
        suffix="e",
    )
    report, category, option, _ = _automatic_no_change_inputs("genres_fill_empty")
    decisions = _automatic_decisions(
        effects,
        report,
        category,
        option,
        qualified=True,
        also=(("description_fill", "safe_plain_text"), ("tags", "fill_empty")),
    )
    assert {(value.destination, value.outcome) for value in decisions} == {
        ("genres", "keep_current"),
        ("description", "candidate"),
        ("tags", "candidate"),
    }
    ContinuousGuardedApplication(
        effects.repository,
        {("primary", "ebooks"): cast(GuardedFieldApplication, SimpleNamespace())},
        {("primary", "ebooks"): SimpleNamespace()},
        PersistedFieldEffectAuthority(effects.repository),
        (("primary", "ebooks"),),
        lambda: 10,
        lambda *_: None,
    ).schedule()

    events = _ledger(effects)
    keys = {
        (event["state"], event["destination"]): event.get("check_group")
        for event in events
        if event["event_type"] != "policy"
    }
    assert keys == {
        ("recorded", "genres"): report.report_id,
        ("no_change_required", "genres"): report.report_id,
        ("recorded", "description"): None,
        ("recorded", "tags"): None,
        ("planned", "subtitle"): None,
    }
    assert {event.get("check_group") for event in events} == {None, report.report_id}

    lane = ContinuousGuardedApplication(
        effects.repository,
        {},
        {},
        PersistedFieldEffectAuthority(effects.repository),
        (("primary", "ebooks"),),
        lambda: 2_000,
        lambda *_: None,
        activity_only=True,
    )
    activity = lane.activity()
    ledger = cast(dict[str, object], activity["ledger"])
    assert ledger["total"] == len(cast(list[object], activity["events"])) == len(events)
    _ActivityResponse.model_validate(activity)
    gathered = next(event for event in events if event.get("check_group"))
    with pytest.raises(ValueError, match="check_group"):
        _ActivityEvent.model_validate({**gathered, "check_group": "report_x"})


def test_a_kept_ebook_isbn_joins_its_preparation_checks(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """A filled ISBN nothing proposes is a check, never a degraded row (#1368)."""
    report, category, option, _ = _automatic_no_change_inputs("unproposed_isbn")
    decisions = _automatic_decisions(
        effects,
        report,
        category,
        option,
        qualified=True,
        also=(("genres", "fill_empty"),),
    )
    assert {(value.destination, value.outcome) for value in decisions} == {
        ("isbn", "keep_current"),
        ("genres", "keep_current"),
    }
    ContinuousGuardedApplication(
        effects.repository,
        {("primary", "ebooks"): cast(GuardedFieldApplication, SimpleNamespace())},
        {("primary", "ebooks"): SimpleNamespace()},
        PersistedFieldEffectAuthority(effects.repository),
        (("primary", "ebooks"),),
        lambda: 10,
        lambda *_: None,
    ).schedule()

    events = [event for event in _ledger(effects) if event["event_type"] != "policy"]
    assert {
        (event["state"], event["destination"]): event.get("check_group")
        for event in events
    } == {
        ("recorded", "isbn"): report.report_id,
        ("no_change_required", "isbn"): report.report_id,
        ("recorded", "genres"): report.report_id,
        ("no_change_required", "genres"): report.report_id,
    }
    assert len(events) == 4
    assert all(event.get("diagnostic") is None for event in events)
    assert "Details unavailable" not in {event["change"] for event in events}
    assert {_facts(event).get("Disclosure") for event in events} == {None}
    for event in events:
        _ActivityEvent.model_validate(event)


def test_a_real_write_reaches_the_owner_as_one_exact_sentence(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """A planned write, projected from its own durable event and report."""
    report = metadata_report("Paper Moons: Larkspur", "a", "b", item_id="book-1")
    effects.repository.publish(report, lambda: True)
    _plan(
        effects,
        destination="title",
        pre="Paper Moons: Larkspur",
        desired="Paper Moons over Larkspur Station",
        suffix="a",
    )

    written = next(event for event in _ledger(effects) if event["state"] == "planned")
    assert written["category"] == "owner"
    assert written["field_label"] == "Title"
    assert written["change"] == (
        "Paper Moons: Larkspur → Paper Moons over Larkspur Station"
    )
    assert written["change_detail"] == (
        "Set Title from Paper Moons: Larkspur to Paper Moons over Larkspur Station"
    )
    assert _facts(written) == {
        "Previous value": "Paper Moons: Larkspur",
        "New value": "Paper Moons over Larkspur Station",
        "Chosen by": "You",
        "Confirmed in Audiobookshelf": "Not confirmed yet",
    }


def test_only_a_verified_write_claims_audiobookshelf_confirmed_it(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """The lifecycle is distinguished while the change identity does not move.

    Applying the plan leaves several real events behind it, one per state the
    write passed through. Every one of them carries the same change, because
    the change is a property of the plan; only the verified one says the
    library was read back and agreed.
    """
    report = metadata_report("Paper Moons: Larkspur", "a", "b", item_id="book-1")
    effects.repository.publish(report, lambda: True)
    planned = _plan(
        effects,
        destination="title",
        pre="Paper Moons: Larkspur",
        desired="Paper Moons over Larkspur Station",
        suffix="a",
    )
    effects.service.apply(planned.plan.plan_id)

    writes = [event for event in _ledger(effects) if event["event_type"] != "policy"]
    assert [str(event["state"]) for event in writes] == ["verified"]
    assert [event["change_id"] for event in writes] == [planned.plan.plan_id]
    transitions = effects.repository.field_effect_activity_transitions(
        str(writes[0]["event_id"])
    )
    states = {str(event["state"]) for event in transitions}
    assert "verified" in states and len(states) > 1
    assert [event["sequence"] for event in transitions] == list(
        range(1, len(transitions) + 1)
    )
    continued = effects.repository.field_effect_activity_transitions(
        str(writes[0]["event_id"]), after_sequence=2
    )
    assert [event["sequence"] for event in continued] == [3, 4]
    assert transitions == effects.repository.field_effect_activity_transitions(
        planned.plan.plan_id
    )
    assert {str(event["change"]) for event in writes} == {
        "Paper Moons: Larkspur → Paper Moons over Larkspur Station"
    }
    for event in writes:
        confirmation = _facts(event)["Confirmed in Audiobookshelf"]
        assert confirmation == (
            "Matches the new value"
            if event["state"] == "verified"
            else "Not confirmed yet"
        )


def test_a_list_value_reaches_the_owner_joined_rather_than_bracketed(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """A real contributor list, through the real path, reads as prose."""
    report = metadata_report("Paper Moons: Larkspur", "a", "b", item_id="book-1")
    effects.repository.publish(report, lambda: True)
    _plan(
        effects,
        destination="authors",
        pre=["Ursula K. Le Guin"],
        desired=["Ursula K. Le Guin", "雨の地図"],
        suffix="a",
    )

    listed = next(
        event for event in _ledger(effects) if event["destination"] == "authors"
    )
    assert listed["field_label"] == "Authors"
    assert listed["change"] == ("Ursula K. Le Guin → Ursula K. Le Guin, 雨の地図")
    assert _facts(listed)["New value"] == "Ursula K. Le Guin, 雨の地図"


def test_a_series_membership_keeps_its_index_through_the_real_path(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    report = metadata_report("Paper Moons: Larkspur", "a", "b", item_id="book-1")
    effects.repository.publish(report, lambda: True)
    _plan(
        effects,
        destination="series",
        pre=None,
        desired=[{"name": "Earthsea Cycle", "sequence": "1"}],
        suffix="a",
    )

    series = next(
        event for event in _ledger(effects) if event["destination"] == "series"
    )
    assert series["change"] == "Not set → Earthsea Cycle (1)"
    assert series["change_detail"] == "Set Series from Not set to Earthsea Cycle (1)"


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


def test_audible_rendered_description_owner_choice_reopens_in_activity(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    local_claims = audio_local_claims()
    document = copy.deepcopy(payload("audible_lookup"))["product"]
    del document["short_description"]
    candidate = _audible_candidate(
        "audible",
        document,
        local_claims,
        marketplace="us",
        schema_rejections=lambda _count: None,
    )
    description_claim = next(
        claim for claim in candidate.claims if claim.kind is ClaimKind.DESCRIPTION
    )
    report = admitted_audiobook_report(
        local_claims,
        additional_providers=(
            manual_audiobook_observation("audible", "audible_catalog", candidate),
        ),
    )
    effects.repository.publish(report, lambda: True)
    proposal_set = evaluate_report(report)
    effects.repository.publish_proposal(proposal_set)
    case_id = json.loads(effects.repository.admit_review_case(proposal_set))[
        "review_case_id"
    ]
    case = ReviewCase.create_from_data(
        json.loads(effects.repository.get_review_case(case_id))["case"]
    )
    proposal = next(
        value for value in case.proposals if value["destination"] == "description"
    )
    alternative = proposal["result"]["alternatives"][0]
    assert alternative["value"] == {
        "kind": "text",
        "value": description_claim.value,
    }

    before = InspectCurrentReviewCase(effects.repository).run(case_id)
    before_description = next(
        field for field in before["fields"] if field["destination"] == "description"
    )
    assert before_description["automatic_decision"] is None
    assert before_description["human_decision"] is None

    proposal_id = proposal["proposal_id"]
    assert type(proposal_id) is str
    decision = HumanDecision.create(
        case,
        proposal_id=proposal_id,
        target_fingerprint=case.target_fingerprint,
        destination="description",
        actor="owner",
        outcome="accept",
        selected_value=alternative["value"],
        idempotency_key="activity-audible-description-0001",
        occurred_at=1_000,
    )
    effects.repository.record_human_decision(decision)
    # An audiobook decision carries `apply` like any other since F47 (#968).
    assert decision.application == "apply"

    effects.repository.close()
    effects.repository = open_repository(
        effects.database_path, create=False, cross_thread=True
    )
    reopened = InspectCurrentReviewCase(effects.repository).run(case_id)
    reopened_description = next(
        field for field in reopened["fields"] if field["destination"] == "description"
    )
    assert reopened_description["automatic_decision"] is None
    assert reopened_description["human_decision"] == {
        "actor": "owner",
        "application": "apply",
        "application_reason": None,
        "decision_id": decision.decision_id,
        "destination": "description",
        "occurred_at": 1_000,
        "outcome": "accept",
        "proposal_id": decision.proposal_id,
        "review_case_id": decision.review_case_id,
        "selected_value": alternative["value"],
        "target_fingerprint": decision.target_fingerprint,
    }
    persisted = [
        HumanDecision.from_json(value)
        for value in effects.repository.get_review_case_decisions(case_id)
        if HumanDecision.from_json(value).destination == "description"
    ]
    assert persisted == [decision]
    assert effects.repository._connection.execute(
        "SELECT count(*) FROM automatic_decisions WHERE review_case_id=?",
        (case_id,),
    ).fetchone() == (0,)
    assert effects.repository._connection.execute(
        "SELECT count(*) FROM field_effects",
    ).fetchone() == (0,)
    activity = next(
        event
        for event in _ledger(effects)
        if event["category"] == "owner" and event["destination"] == "description"
    )
    assert activity["category"] == "owner"
    assert activity["state"] == "accept"
    assert _facts(activity)["New value"] == value_text(
        "description", description_claim.value
    )


def test_each_owner_outcome_reaches_the_ledger_in_its_own_words(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """Accept, keep and reject are three different sentences, not one.

    The vocabulary asserted here is the code's (``keep_current``), not the
    ticket's paraphrase.
    """
    case, proposal = _admitted_case(effects)
    selected = proposal["result"]["alternatives"][0]["value"]
    for index, outcome in enumerate(("accept", "keep_current", "reject")):
        effects.repository.record_human_decision(
            HumanDecision.create(
                case,
                proposal_id=proposal["proposal_id"],
                target_fingerprint=case.target_fingerprint,
                destination=proposal["destination"],
                actor="owner",
                outcome=outcome,
                selected_value=selected if outcome == "accept" else None,
                idempotency_key=f"activity-owner-{index:04d}",
                occurred_at=1_000 + index,
            )
        )

    rows = {
        str(event["state"]): event
        for event in _ledger(effects)
        if event["category"] == "owner"
    }
    assert rows.keys() == {"accept", "keep_current", "reject"}
    assert rows["accept"]["change"] == "Old title → Exact evaluator candidate"
    assert rows["accept"]["change_detail"] == (
        "Set Title from Old title to Exact evaluator candidate"
    )
    assert rows["keep_current"]["change"] == "Kept Old title"
    assert rows["keep_current"]["change_detail"] == "Kept Title as Old title"
    assert rows["reject"]["change"] == "Left unchanged"
    assert rows["reject"]["change_detail"] == "Left Title unchanged"


def test_verified_owner_replacement_retains_history_and_activity_predecessor(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """The second verified plan reads its predecessor, not the original target."""
    providers = (
        _provider(
            "alpha",
            "alpha-edition",
            (
                _claim(
                    "alpha",
                    "alpha-edition",
                    ClaimKind.LANGUAGE,
                    "en",
                    scope=ClaimScope.EDITION,
                ),
            ),
        ),
        _provider(
            "beta",
            "beta-edition",
            (
                _claim(
                    "beta",
                    "beta-edition",
                    ClaimKind.LANGUAGE,
                    "fr",
                    scope=ClaimScope.EDITION,
                ),
            ),
        ),
    )
    report = _proposal_report(
        fields=_fields(
            language=TargetField(TargetDestination.LANGUAGE, TargetFieldState.MISSING)
        ),
        providers=providers,
    )
    effects.repository.publish(report, lambda: True)
    proposal_set = evaluate_report(report)
    effects.repository.publish_proposal(proposal_set)
    case_id = json.loads(effects.repository.admit_review_case(proposal_set))[
        "review_case_id"
    ]
    case = ReviewCase.create_from_data(
        json.loads(effects.repository.get_review_case(case_id))["case"]
    )
    proposal = next(
        value for value in case.proposals if value["destination"] == "language"
    )
    choices = {
        value["value"]["value"]: value["value"]
        for value in proposal["result"]["alternatives"]
        if value["assessment"] != "preserves_target"
    }
    first_value, second_value = choices["English"], choices["French"]
    proposal_id = proposal["proposal_id"]
    assert type(proposal_id) is str

    def decision(
        selected_value: dict[str, object], key: str, occurred_at: int
    ) -> HumanDecision:
        return HumanDecision.create(
            case,
            proposal_id=proposal_id,
            target_fingerprint=case.target_fingerprint,
            destination="language",
            actor="owner",
            outcome="accept",
            selected_value=selected_value,
            idempotency_key=key,
            occurred_at=occurred_at,
        )

    def verify(
        source: HumanDecision,
        pre_value: object,
        desired_value: object,
        occurred_at: int,
    ) -> None:
        plan = FieldEffectPlan.create(
            connection=report.target.connection,
            library=report.target.library,
            work_id=report.target.item,
            destination=source.destination,
            pre_value=pre_value,
            desired_value=desired_value,
            target_fingerprint=source.target_fingerprint,
            target_version="language-version-" + str(occurred_at),
            dependency_digests=(source.target_fingerprint,),
            authority=EffectAuthority(
                source.decision_id,
                source.review_case_id,
                source.target_fingerprint,
                "persisted_review_case",
                "human",
                "candidate",
                None,
                None,
            ),
            consent=EffectConsent.create(
                connection=report.target.connection,
                library=report.target.library,
                destination=source.destination,
                envelope_identity=effects.repository.field_effect_consent_envelope_identity(
                    report.target.library
                ),
                granted_at=occurred_at,
            ),
            capability_digest="d" * 64,
            created_at=occurred_at,
        )
        effects.repository.record_field_effect(
            FieldEffectOperation(plan, updated_at=occurred_at)
        )
        effects.repository.claim_field_effect(
            plan.plan_id, "planned", "a" * 64, occurred_at + 1
        )
        effects.repository.transition_field_effect(
            plan.plan_id, "claimed", "applying", occurred_at + 2
        )
        effects.repository.transition_field_effect(
            plan.plan_id, "applying", "verified", occurred_at + 3
        )

    first = decision(first_value, "activity-replacement-first-0001", 1_000)
    effects.repository.record_human_decision(first)
    verify(first, None, "English", 1_010)
    second = decision(second_value, "activity-replacement-second-0001", 1_020)
    effects.repository.record_human_decision(second)
    verify(second, "English", "French", 1_030)

    decisions = [
        HumanDecision.from_json(document)
        for document in effects.repository.get_review_case_decisions(
            case.review_case_id
        )
        if HumanDecision.from_json(document).destination == "language"
    ]
    assert [value.decision_id for value in decisions] == [
        first.decision_id,
        second.decision_id,
    ]
    history = [
        event
        for event in effects.repository.get_review_case_history(case.review_case_id, 10)
        if event.get("kind") == "human_decision_recorded"
    ]
    assert [event["decision_id"] for event in history] == [
        second.decision_id,
        first.decision_id,
    ]
    replacement = next(
        event
        for event in _ledger(effects)
        if event["change_id"] != first.decision_id
        and event["destination"] == "language"
        and event["state"] == "verified"
        and _facts(event).get("New value") == "French"
    )
    assert replacement["change"] == "English → French"
    assert _facts(replacement)["Previous value"] == "English"
    assert _facts(replacement)["New value"] == "French"


def test_a_second_owner_entry_names_the_value_the_first_one_wrote(
    tmp_path,
) -> None:
    """Both rows of an owner entry name the value its write replaced (#1286).

    The case stays pinned to the report from before the first write, so the
    second entry's decision row once read that report's value while its
    Verified row read the first write's.
    """
    store = OwnerStore(tmp_path, genre_report())
    try:
        store.write(store.decide("owner_entered", ORCHARD))
        store.write(
            store.decide("owner_entered", {"kind": "text", "value": "Another Orchard"})
        )
        rows = [
            event
            for event in ContinuousGuardedApplication(
                store.repository,
                {},
                {},
                PersistedFieldEffectAuthority(store.repository),
                (("primary", "books"),),
                lambda: 9_000,
                lambda *_: None,
                activity_only=True,
            ).activity()["events"]
            if event["destination"] == "title"
            and _facts(event).get("New value") == "Another Orchard"
        ]
    finally:
        store.close()
    assert sorted(str(event["state"]) for event in rows) == [
        "owner_entered",
        "verified",
    ]
    for event in rows:
        assert event["change"] == "The Silent Orchard → Another Orchard"
        assert _facts(event)["Previous value"] == "The Silent Orchard"


def _automatic_write(
    environment: _EffectEnvironment, case: ReviewCase, proposal: dict
) -> object:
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
    environment.authority.automatic_values[automatic.decision_id] = envelope(
        "title", "Automatic pick"
    )
    _authorize(environment, automatic, work_id="book-1")
    return environment.service.plan(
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


def test_a_policy_chosen_write_names_the_policy_rather_than_the_owner(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    case, proposal = _admitted_case(effects)
    assert _automatic_write(effects, case, proposal) is not None

    written = next(
        event for event in _ledger(effects) if event["category"] == "automatic"
    )
    assert written["change"] == "Old title → Automatic pick"
    assert _facts(written)["Chosen by"] == "Automatic policy"


def test_a_write_the_library_refused_never_claims_a_before_and_after(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """A stopped write states what it had prepared and why it stopped."""
    report = metadata_report("Paper Moons: Larkspur", "a", "b", item_id="book-1")
    effects.repository.publish(report, lambda: True)
    planned = _plan(
        effects,
        destination="title",
        pre="Paper Moons: Larkspur",
        desired="Paper Moons over Larkspur Station",
        suffix="a",
    )
    effects.target.unavailable_scope_next = "destination"
    assert effects.service.apply(planned.plan.plan_id).state == "stale"

    stopped = next(
        event for event in _ledger(effects) if event["category"] == "recovery"
    )
    assert stopped["change"] == "Prepared change closed"
    assert _facts(stopped) == {
        "Prepared value": "Paper Moons over Larkspur Station",
        "What happened": "Audiobookshelf did not offer this field",
        "Chosen by": "You",
        "Confirmed in Audiobookshelf": "The selected change was not confirmed",
    }


@pytest.mark.parametrize("failure", ("readback", "target_failure"))
def test_unconfirmed_write_projects_checking_without_claiming_no_write(
    effects: _EffectEnvironment,  # noqa: F811
    failure: str,
) -> None:
    planned = _plan(
        effects,
        destination="description",
        pre="First\nparagraph.",
        desired="Replacement description.",
    )
    if failure == "readback":
        effects.target.after_apply = lambda plan: effects.target.drift(
            plan, "Unexpected description."
        )
    else:
        effects.target.fail_read_after_apply_for.add(planned.plan.plan_id)
    result = effects.service.apply(planned.plan.plan_id)
    assert (result.state, result.failure) == ("reconciling", failure)
    event = next(event for event in _ledger(effects) if event["state"] == "reconciling")
    assert event["change"] == "Change not confirmed yet"
    facts = _facts(event)
    assert facts["Confirmed in Audiobookshelf"] == "Not confirmed yet"
    assert (
        facts["What happens next"]
        == "Mechanical Librarian checks the current value again"
    )
    assert "No write was applied" not in str(event)
    assert "Why it stopped" not in facts


def test_post_write_third_value_closes_without_claiming_no_write(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    planned = _plan(
        effects,
        destination="description",
        pre="First\nparagraph.",
        desired="Replacement description.",
    )
    effects.target.after_apply = lambda plan: effects.target.drift(
        plan, "Unexpected description."
    )
    assert effects.service.apply(planned.plan.plan_id).state == "reconciling"
    result = effects.service.reconcile(planned.plan.plan_id)
    assert (result.state, result.failure) == ("stale", "third_value")
    event = next(event for event in _ledger(effects) if event["state"] == "stale")
    assert event["change"] == "Prepared change closed"
    assert (
        _facts(event)["Confirmed in Audiobookshelf"]
        == "The selected change was not confirmed"
    )
    assert "No write was applied" not in str(event)


def test_configured_reader_serialized_facts_preserve_public_activity(
    tmp_path, monkeypatch
):
    from mechanical_librarian.adapters.persistence.activity_facts import (
        ActivityFactStore,
    )
    from tests.support import activity_seed
    from tests.support.activity_seed import DAY, seed_activity

    original_report = activity_seed._report
    monkeypatch.setattr(
        activity_seed,
        "_report",
        lambda title, *args: original_report("Café Straße 100%_done " + title, *args),
    )
    seeded = seed_activity(tmp_path)
    now = [seeded.reader_now()]
    root = seeded.repository
    facts = ActivityFactStore(tmp_path / "activity-facts.sqlite")
    reader = open_repository(
        tmp_path / "activity.sqlite", create=False, authority=root.authority
    )

    def application(repository):
        return ContinuousGuardedApplication(
            repository,
            {},
            {},
            PersistedFieldEffectAuthority(repository),
            (("primary", "books"),),
            lambda: now[0],
            lambda *_: None,
            activity_only=True,
        )

    try:
        reader._field_effect_activity.configure_activity_page_reader(facts)
        reader._field_effect_activity.initialize_activity_facts()
        canonical, admitted = application(root), application(reader)
        for search, event_type, days, page, size in (
            (None, "all", 90, 1, 25),
            ("title", "all", 90, 1, 25),
            ("no readable match", "all", 30, 1, 100),
            ("%_", "all", 7, 1, 50),
            ("CAFÉ", "all", 90, 1, 25),
            ("STRASSE", "all", 90, 1, 25),
            ("100%_done", "all", 90, 1, 25),
            (None, "review", 7, 100, 25),
            (None, "policy", 30, 1, 50),
            (None, "metadata", 90, 1, 100),
            (None, "safety", 90, 1, 25),
            (None, "unknown", 90, 1, 25),
            (None, "all", 90, 2, 25),
        ):
            query = dict(
                search=search,
                event_type=event_type,
                range_days=days,
                page=page,
                page_size=size,
            )
            assert admitted.activity(**query) == canonical.activity(**query)
        for term in ("CAFÉ", "STRASSE", "100%_done"):
            assert admitted.activity(search=term, range_days=90)["ledger"]["total"] > 0
        snapshot = facts.contents()
        assert snapshot is not None and len(snapshot.facts) == 27
        assert root._field_effect_activity._activity_facts is None
        projected = []
        original_project = reader._field_effect_activity._project_activity_facts
        # Only projection that follows a change is counted here; the sweep's
        # renders of stored facts are counted where the sweep is tested.
        from mechanical_librarian.adapters.persistence import activity_facts

        monkeypatch.setattr(activity_facts, "_RERENDER_FACTS", 0)

        def project(candidates):
            projected.append(candidates)
            return original_project(candidates)

        monkeypatch.setattr(
            reader._field_effect_activity, "_project_activity_facts", project
        )
        now[0] += 91 * DAY
        expired = admitted.activity(range_days=90)
        assert expired == canonical.activity(range_days=90)
        assert expired["events"] == []
        current = facts.contents()
        assert current is not None
        assert current.version == snapshot.version and projected == []
        now[0] -= 91 * DAY
        transition = root._connection.execute(
            "SELECT transition_id FROM metadata_policy_transitions LIMIT 1"
        ).fetchone()[0]
        root._connection.execute(
            "UPDATE metadata_policy_transitions SET updated_at=updated_at+1 WHERE transition_id=?",
            (transition,),
        )
        root._connection.commit()
        assert admitted.activity(range_days=90) == canonical.activity(range_days=90)
        assert projected == [{("policy_transition", transition)}]
        projected.clear()
        from tests.support.activity_seed import _report

        unrelated = _report("Unreferenced report", "no-event", "d", "e")
        root.publish(unrelated, lambda: True)
        assert admitted.activity(range_days=90) == canonical.activity(range_days=90)
        assert projected == []
        current = facts.contents()
        assert current is not None and current.version != snapshot.version
        columns = [
            row[1]
            for row in root._connection.execute("PRAGMA table_info(metadata_reports)")
        ]
        values = list(
            root._connection.execute(
                "SELECT * FROM metadata_reports WHERE report_id=?",
                (unrelated.report_id,),
            ).fetchone()
        )
        values[columns.index("document")] = "{invalid"
        # Out-of-band corruption bypasses the browse-fact projection (#1199).
        root._connection.execute("DROP TRIGGER metadata_reports_project_browse_facts")
        root._connection.execute("PRAGMA ignore_check_constraints=ON")
        root._connection.execute(
            "INSERT OR REPLACE INTO metadata_reports VALUES ("
            + ",".join("?" for _ in values)
            + ")",
            values,
        )
        root._connection.execute(_REPORT_BROWSE_FACTS_INSERT_SQL)
        root._connection.commit()
        root._connection.execute("PRAGMA ignore_check_constraints=OFF")
        assert admitted.activity(range_days=90) == canonical.activity(range_days=90)
        assert projected == []
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader._connection.execute(
                "UPDATE metadata_policy_transitions SET updated_at=updated_at+1"
            )
        unconfigured = open_repository(
            tmp_path / "activity.sqlite", create=False, authority=root.authority
        )
        try:
            baseline = application(unconfigured)
            assert baseline.activity(range_days=90) == admitted.activity(range_days=90)
            root._connection.execute(
                "CREATE INDEX activity_fixture_drift ON metadata_reports(item_id)"
            )
            root._connection.commit()
            assert admitted.activity(range_days=90) == baseline.activity(range_days=90)
            assert reader._field_effect_activity._activity_facts is None
        finally:
            unconfigured.close()
    finally:
        reader.close()
        root.close()


def test_a_borrower_that_loses_the_publication_race_publishes_nothing(
    tmp_path, monkeypatch
):
    """Publication is a compare-and-swap on the file header's version (S10).

    Both borrowers' read snapshots are real. The second finishes first, so
    the first's publication finds the version moved: it serves the canonical
    page for that read and replaces nothing, and its next read admits the
    winner's facts.
    """
    from tests.support.activity_seed import seed_activity

    seeded = seed_activity(tmp_path)
    root = seeded.repository
    facts = ActivityFactStore(tmp_path / "activity-facts.sqlite")
    readers = [
        open_repository(
            tmp_path / "activity.sqlite", create=False, authority=root.authority
        )
        for _ in range(2)
    ]
    for reader in readers:
        reader.configure_activity_page_reader(facts)
    for reader in reversed(readers):
        reader.initialize_activity_facts()

    def application(repository):
        return ContinuousGuardedApplication(
            repository,
            {},
            {},
            PersistedFieldEffectAuthority(repository),
            (("primary", "books"),),
            seeded.reader_now,
            lambda *_: None,
            activity_only=True,
        )

    first, second = map(application, readers)
    projection = readers[0]._field_effect_activity
    project = projection._project_activity_facts
    competing = []

    def publish_competing_snapshot(candidates):
        competing.append(second.activity(range_days=90))
        return project(candidates)

    try:
        expected = application(root).activity(range_days=90)
        assert first.activity(range_days=90) == expected
        assert second.activity(range_days=90) == expected
        root._connection.execute(
            "UPDATE metadata_policy_transitions SET updated_at=updated_at+1"
        )
        root._connection.commit()
        before = facts.contents()
        assert before is not None
        monkeypatch.setattr(
            projection, "_project_activity_facts", publish_competing_snapshot
        )
        expected = application(root).activity(range_days=90)
        assert first.activity(range_days=90) == expected == competing[0]
        published = facts.contents()
        assert published is not None
        # Only the winner published; the loser's work was dropped whole.
        assert published.version == (before.version[0], before.version[1] + 1)
        assert readers[1]._field_effect_activity._activity_fact_stamp[2] == (
            published.version
        )
        assert projection._activity_fact_stamp[2] == before.version
        monkeypatch.undo()
        assert first.activity(range_days=90) == expected
        assert projection._activity_fact_stamp[2] == published.version
        current = facts.contents()
        assert current is not None
        assert current.facts == published.facts
        assert current.version == published.version
        assert len(competing) == 1
    finally:
        for reader in readers:
            reader.close()
        root.close()
        facts.close()


@pytest.mark.parametrize(
    "table",
    (
        "human_decisions",
        "human_decision_events",
        "field_effect_events",
        "field_effects",
        "metadata_policy_drafts",
    ),
)
def test_changed_activity_source_refuses_before_nonmatching_search(tmp_path, table):
    from mechanical_librarian.adapters.persistence.activity_facts import (
        ActivityFactStore,
    )
    from mechanical_librarian.domain.field_effect import FieldEffectError
    from tests.support.activity_seed import seed_activity

    seeded = seed_activity(tmp_path)
    root = seeded.repository
    reader = open_repository(
        tmp_path / "activity.sqlite", create=False, authority=root.authority
    )
    facts = ActivityFactStore(tmp_path / "activity-facts.sqlite")
    try:
        reader.configure_activity_page_reader(facts)
        reader.initialize_activity_facts()
        assert (
            reader.field_effect_activity_page(
                search="no readable match",
                event_type="all",
                occurred_after=0,
                page=1,
                page_size=25,
            )["total"]
            == 0
        )
        assert facts.contents() is not None
        columns = [
            row[1] for row in root._connection.execute(f"PRAGMA table_info({table})")
        ]
        row = list(
            root._connection.execute(f"SELECT * FROM {table} LIMIT 1").fetchone()
        )
        # The companion index parses every effect document, so SQLite refuses
        # malformed JSON there at write (#1204); a well-formed non-effect
        # changes that source instead.
        row[columns.index("document")] = (
            '{"not":"an effect"}' if table == "field_effects" else "{not-json"
        )
        schema = root._connection.execute("PRAGMA schema_version").fetchone()
        root._connection.execute("PRAGMA ignore_check_constraints=ON")
        root._connection.execute(
            f"INSERT OR REPLACE INTO {table} VALUES ("
            + ",".join("?" for _ in row)
            + ")",
            row,
        )
        root._connection.commit()
        root._connection.execute("PRAGMA ignore_check_constraints=OFF")
        assert root._connection.execute("PRAGMA schema_version").fetchone() == schema
        for source in (root, reader):
            with pytest.raises(FieldEffectError, match="^persistence$"):
                source.field_effect_activity_page(
                    search="no readable match",
                    event_type="all",
                    occurred_after=0,
                    page=1,
                    page_size=25,
                )
    finally:
        reader.close()
        root.close()


@pytest.mark.parametrize(
    "table,column",
    (
        ("metadata_reports", "report_id"),
        ("review_cases", "review_case_id"),
        ("proposal_sets", "proposal_set_id"),
        ("automatic_decisions", "decision_id"),
        ("shadow_decision_outcomes", "review_case_id"),
    ),
)
def test_automatic_activity_revalidates_its_exact_typed_dependencies(
    effects,  # noqa: F811
    table,
    column,
):
    from mechanical_librarian.adapters.persistence.activity_facts import (
        ActivityFactStore,
    )
    from mechanical_librarian.domain.field_effect import FieldEffectError

    decision = _qualified_no_change_decision(effects)
    root = effects.repository
    reader = open_repository(
        effects.database_path, create=False, authority=root.authority
    )
    facts = ActivityFactStore(effects.database_path.with_name("activity-facts.sqlite"))
    try:
        canonical = root.field_effect_activity_page(
            search=None, event_type="all", occurred_after=0, page=1, page_size=100
        )
        event = next(
            event
            for event in canonical["events"]
            if event["event_id"] == decision.decision_id
        )
        assert event["record"]["source_kind"] == "automatic_decision"
        assert event["report_id"] == decision.report_id
        reader.configure_activity_page_reader(facts)
        reader.initialize_activity_facts()
        assert (
            reader.field_effect_activity_page(
                search=None, event_type="all", occurred_after=0, page=1, page_size=100
            )["total"]
            == canonical["total"]
        )
        assert facts.contents() is not None
        columns = [
            row[1] for row in root._connection.execute(f"PRAGMA table_info({table})")
        ]
        row = list(
            root._connection.execute(
                f"SELECT * FROM {table} WHERE {column}=?", (getattr(decision, column),)
            ).fetchone()
        )
        index = columns.index("document")
        value = json.loads(row[index])
        value["unexpected"] = True
        row[index] = json.dumps(value, sort_keys=True, separators=(",", ":"))
        schema = root._connection.execute("PRAGMA schema_version").fetchone()
        root._connection.execute(
            f"INSERT OR REPLACE INTO {table} VALUES ("
            + ",".join("?" for _ in row)
            + ")",
            row,
        )
        root._connection.commit()
        assert root._connection.execute("PRAGMA schema_version").fetchone() == schema
        for source in (root, reader):
            with pytest.raises(FieldEffectError, match="^persistence$"):
                source.field_effect_activity_page(
                    search="no readable match",
                    event_type="all",
                    occurred_after=0,
                    page=1,
                    page_size=100,
                )
    finally:
        reader.close()


@pytest.mark.parametrize("family", ("field_effect_no_change", "isbn_refusal"))
def test_retained_no_change_and_isbn_candidates_revalidate_before_search(
    effects,  # noqa: F811
    family,
):
    from mechanical_librarian.adapters.persistence.activity_facts import (
        ActivityFactStore,
    )
    from mechanical_librarian.domain.field_effect import FieldEffectError
    from tests.support.audiobook_reports import (
        publish_audiobook_preview,
        synthetic_audiobook_isbn_reason_report,
    )

    root = effects.repository
    if family == "field_effect_no_change":
        decision = _qualified_no_change_decision(effects)
        scheduler = ContinuousGuardedApplication(
            root,
            {("primary", "ebooks"): cast(GuardedFieldApplication, SimpleNamespace())},
            {("primary", "ebooks"): SimpleNamespace()},
            PersistedFieldEffectAuthority(root),
            (("primary", "ebooks"),),
            lambda: 10,
            lambda *_: None,
        )
        assert scheduler.schedule() == 0
        table, column, identity = (
            "field_effect_no_changes",
            "decision_id",
            decision.decision_id,
        )
    else:
        case_id, _ = publish_audiobook_preview(
            root,
            synthetic_audiobook_isbn_reason_report("conflict"),
            ("isbn_form",),
            selected_options={"isbn_form": "preserve_exact"},
        )
        root.persist_shadow_outcome(case_id, 12)
        table, column, identity = "shadow_decision_outcomes", "review_case_id", case_id
    before = root.field_effect_activity_page(
        search=None,
        event_type="all",
        occurred_after=0,
        page=1,
        page_size=100,
    )
    assert any(event["record"]["source_kind"] == family for event in before["events"])
    reader = open_repository(
        effects.database_path, create=False, authority=root.authority
    )
    facts = ActivityFactStore(effects.database_path.with_name("activity-facts.sqlite"))
    try:
        reader.configure_activity_page_reader(facts)
        reader.initialize_activity_facts()
        assert (
            reader.field_effect_activity_page(
                search="no readable match",
                event_type="all",
                occurred_after=0,
                page=1,
                page_size=25,
            )["total"]
            == 0
        )
        snapshot = facts.contents()
        assert snapshot is not None and any(key[0] == family for key in snapshot.facts)
        columns = [
            row[1] for row in root._connection.execute(f"PRAGMA table_info({table})")
        ]
        row = list(
            root._connection.execute(
                f"SELECT * FROM {table} WHERE {column}=?", (identity,)
            ).fetchone()
        )
        if family == "field_effect_no_change":
            row[columns.index("target_fingerprint")] = "f" * 64
        else:
            index = columns.index("document")
            value = json.loads(row[index])
            value["unexpected"] = True
            row[index] = json.dumps(value, sort_keys=True, separators=(",", ":"))
        schema = root._connection.execute("PRAGMA schema_version").fetchone()
        root._connection.execute(
            f"INSERT OR REPLACE INTO {table} VALUES ("
            + ",".join("?" for _ in row)
            + ")",
            row,
        )
        root._connection.commit()
        assert root._connection.execute("PRAGMA schema_version").fetchone() == schema
        for source in (root, reader):
            with pytest.raises(FieldEffectError, match="^persistence$"):
                source.field_effect_activity_page(
                    search="no readable match",
                    event_type="all",
                    occurred_after=0,
                    page=1,
                    page_size=25,
                )
    finally:
        reader.close()


@pytest.mark.parametrize(
    "mutation",
    (
        "resolution_generation",
        "resolution_library",
        "fallback",
        "missing_resolution",
        "excluded_member",
    ),
)
def test_configured_isbn_refusal_revalidates_exact_policy_lookup(
    effects,  # noqa: F811
    monkeypatch,
    mutation,
):
    from mechanical_librarian.adapters.persistence.activity_facts import (
        ActivityFactStore,
    )
    from mechanical_librarian.application.metadata_report import MetadataReportError
    from mechanical_librarian.domain.field_effect import FieldEffectError
    from mechanical_librarian.domain.metadata_policy import (
        MetadataPolicyProfile,
        human_review_destinations,
        resolve_policy,
    )
    from tests.support.audiobook_reports import (
        publish_audiobook_preview,
        synthetic_audiobook_isbn_reason_report,
    )

    root = effects.repository
    report = synthetic_audiobook_isbn_reason_report("conflict")
    if mutation.startswith("resolution_"):
        case_id, policy = publish_audiobook_preview(
            root,
            report,
            ("isbn_form",),
            selected_options={"isbn_form": "preserve_exact"},
        )
    else:
        policy = resolve_policy(MetadataPolicyProfile.builtin(), report.target.library)
        root.enter_shadow_preview(1, ())
        root.publish(report, lambda: True)
        proposal = evaluate_report(
            report, policy.resolved_id, human_review_destinations(policy)
        )
        root.publish_proposal(proposal)
        case_id = json.loads(root.admit_review_case(proposal))["review_case_id"]
    outcome = json.loads(root.persist_shadow_outcome(case_id, 12))

    def page(source, search=None):
        return source.field_effect_activity_page(
            search=search, event_type="all", occurred_after=0, page=1, page_size=100
        )

    assert any(
        event["event_id"] == outcome["outcome_set_id"] + ":isbn"
        for event in page(root)["events"]
    )
    reader = open_repository(
        effects.database_path, create=False, authority=root.authority
    )
    store = ActivityFactStore(effects.database_path.with_name("activity-facts.sqlite"))
    reader.configure_activity_page_reader(store)
    reader.initialize_activity_facts()
    try:
        assert page(reader, "no readable match")["total"] == 0
        snapshot = store.contents()
        assert snapshot is not None
        projected = []
        original = reader._field_effect_activity._project_activity_facts
        # Only projection that follows a change is counted here.
        from mechanical_librarian.adapters.persistence import activity_facts

        monkeypatch.setattr(activity_facts, "_RERENDER_FACTS", 0)

        def project(candidates):
            projected.append(candidates)
            return original(candidates)

        monkeypatch.setattr(
            reader._field_effect_activity, "_project_activity_facts", project
        )
        if mutation == "excluded_member":
            import os

            # Supported inserts reject scalar members in the derived facts.
            # A commit followed by raw-byte corruption still must retain the
            # canonical query's exclusion, without an AttributeError.
            canonical = open_repository(
                effects.database_path, create=False, authority=root.authority
            )
            try:
                member = next(
                    value
                    for value in outcome["outcomes"]
                    if value["destination"] == "isbn"
                )
                encoded = json.dumps(
                    member, sort_keys=True, separators=(",", ":")
                ).encode()
                root._connection.execute(
                    "UPDATE metadata_policy_transitions SET updated_at=updated_at+1"
                )
                root._connection.commit()
                raw = effects.database_path.read_bytes()
                offset = raw.find(encoded)
                assert offset >= 0 and raw.find(encoded, offset + 1) == -1
                descriptor = os.open(effects.database_path, os.O_WRONLY)
                try:
                    os.pwrite(descriptor, b"0" + b" " * (len(encoded) - 1), offset)
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                assert page(reader, "no readable match") == page(
                    canonical, "no readable match"
                )
                current = store.contents()
                assert current is not None
                assert (
                    "isbn_refusal",
                    outcome["outcome_set_id"] + ":isbn",
                ) not in current.facts
            finally:
                canonical.close()
            return
        if mutation == "missing_resolution":
            # The absent lookup remains a dependency; inserting the exact
            # policy changes validation provenance without changing the page.
            root._connection.execute(
                "INSERT INTO metadata_policy_resolutions VALUES (?,?,?,?)",
                (1, report.target.library, policy.resolved_id, policy.canonical_json),
            )
            root._connection.commit()
            assert page(reader, "no readable match") == page(root, "no readable match")
            assert projected == [
                {("isbn_refusal", outcome["outcome_set_id"] + ":isbn")}
            ]
            projected.clear()
            root._connection.execute(
                "UPDATE metadata_policy_resolutions SET document='{}' WHERE generation=1"
            )
        elif mutation == "fallback":
            root._connection.execute(
                "INSERT OR REPLACE INTO metadata_policy_drafts VALUES (?,?)",
                (outcome["policy_profile_id"], "{}"),
            )
        else:
            column = (
                "generation" if mutation == "resolution_generation" else "library_name"
            )
            value = (
                outcome["policy_generation"] + 1
                if column == "generation"
                else "other-library"
            )
            root._connection.execute(
                f"UPDATE metadata_policy_resolutions SET {column}=? WHERE generation=? AND library_name=?",
                (value, outcome["policy_generation"], report.target.library),
            )
        root._connection.commit()
        error_type, message = (
            (MetadataReportError, "^shadow outcome persistence is invalid$")
            if mutation.startswith("resolution_")
            else (FieldEffectError, "^persistence$")
        )
        for source in (root, reader):
            with pytest.raises(error_type, match=message):
                page(source, "no readable match")
        assert (
            projected
            and ("isbn_refusal", outcome["outcome_set_id"] + ":isbn") in projected[0]
        )
        if mutation != "fallback":
            assert projected == [
                {("isbn_refusal", outcome["outcome_set_id"] + ":isbn")}
            ]
    finally:
        reader.close()


@pytest.mark.parametrize("warm", (False, True))
def test_configured_witness_utf8_failure_retains_query_scoped_canonical_admission(
    tmp_path,
    warm,
):
    from mechanical_librarian.adapters.persistence.activity_facts import (
        ActivityFactStore,
    )
    from tests.support.activity_seed import _report, seed_activity

    seeded = seed_activity(tmp_path)
    root = seeded.repository
    unrelated = _report("Unreferenced report", "no-event", "d", "e")
    root.publish(unrelated, lambda: True)
    reader = open_repository(
        tmp_path / "activity.sqlite", create=False, authority=root.authority
    )
    reader.configure_activity_page_reader(
        ActivityFactStore(tmp_path / "activity-facts.sqlite")
    )

    def page(source):
        return source.field_effect_activity_page(
            search="no readable match",
            event_type="all",
            occurred_after=0,
            page=1,
            page_size=25,
        )

    try:
        if warm:
            reader.initialize_activity_facts()
            assert page(reader)["total"] == 0
        columns = [
            row[1]
            for row in root._connection.execute("PRAGMA table_info(metadata_reports)")
        ]
        selections = [
            "CAST(? AS TEXT)" if column == "library_name" else column
            for column in columns
        ]
        root._connection.execute(
            "INSERT OR REPLACE INTO metadata_reports SELECT "
            + ",".join(selections)
            + " FROM metadata_reports WHERE report_id=?",
            (b"\x80", unrelated.report_id),
        )
        root._connection.commit()
        if not warm:
            reader.initialize_activity_facts()
        assert page(root)["total"] == 0
        assert page(reader) == page(root)
        assert reader._field_effect_activity._activity_facts is None
    finally:
        reader.close()
        root.close()


def test_a_write_waits_through_three_lost_connections_and_then_stops(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """The bound is counted from the ledger and stated in plain words (#1402)."""
    report = metadata_report("Paper Moons: Larkspur", "a", "b", item_id="book-1")
    effects.repository.publish(report, lambda: True)
    arguments = dict(
        destination="title",
        pre="Paper Moons: Larkspur",
        desired="Paper Moons over Larkspur Station",
        suffix="a",
    )
    planned = _plan(effects, **arguments)
    plan_id = planned.plan.plan_id
    effects.capabilities.category = "connection_unavailable"
    for prepared in range(3):
        waiting = effects.service.apply(plan_id)
        assert (waiting.state, waiting.failure) == ("stale", "connection")
        row = next(event for event in _ledger(effects) if event["state"] == "stale")
        assert row["change"] == "Prepared change waiting"
        assert "Why it stopped" not in _facts(row)
        assert _facts(row)["What happened"] == (
            "Audiobookshelf could not be reached for this work"
        )
        assert _facts(row)["What happens next"] == (
            "Mechanical Librarian prepares it again once Audiobookshelf can be "
            "reached. "
            + (
                f"Prepared again {prepared} of 3 times."
                if prepared
                else "Not prepared again yet (up to 3 times)."
            )
        )
        revived = _replan(effects, **arguments)
        assert revived is not None and revived.state == "planned"
    stopped = effects.service.apply(plan_id)
    assert (stopped.state, stopped.failure) == ("stale", "connection_exhausted")
    again = _replan(effects, **arguments)
    assert again is not None
    assert (again.state, again.failure) == ("stale", "connection_exhausted")
    row = next(event for event in _ledger(effects) if event["state"] == "stale")
    assert row["change"] == "Prepared change closed"
    assert "Why it stopped" not in _facts(row)
    assert _facts(row)["What happened"] == (
        "Audiobookshelf could not be reached for this work, and this change "
        "stopped after it was prepared again 3 times"
    )
    # Each recorded stale carries its own failure, so its history reads the
    # waiting ones as waiting and only the last as stopped (#1402).
    assert [
        transition["failure"]
        for transition in effects.repository.field_effect_activity_transitions(plan_id)
        if transition["state"] == "stale"
    ] == ["connection"] * 3 + ["connection_exhausted"]
    assert effects.target.read(planned.plan).value == "Paper Moons: Larkspur"
    # A stopped write is tried again on the hold curve while its case is
    # current (#2245). While Audiobookshelf can't be reached the write waits
    # without a round, and is not said to be waiting to retry; once it is
    # observed again the write is due and noted as waiting.
    _current_case(effects, planned)
    row = next(event for event in _ledger(effects) if event["state"] == "stale")
    assert row["note"] is None
    assert effects.repository._connection.execute(
        "SELECT scope,reason FROM field_effect_suspensions"
    ).fetchall() == [("connection", "connection_unavailable")]
    stopped_at = effects.service.status(plan_id).updated_at
    assert effects.repository.revive_due_field_effect_retries(stopped_at + 86_400) == 0
    effects.capabilities.category = "allowed"
    effects.repository.clear_field_effect_capability_suspension(
        scope="connection",
        connection="primary",
        destination="",
        reason="connection_unavailable",
        observed_at=effects.clock(),
    )
    row = next(event for event in _ledger(effects) if event["state"] == "stale")
    assert row["note"] == "retry_waiting"
    assert effects.repository.revive_due_field_effect_retries(stopped_at + 3_600) == 0
    assert effects.repository.revive_due_field_effect_retries(stopped_at + 3_601) == 1
    effects.clock.value = stopped_at + 3_601
    assert effects.service.apply(plan_id).state == "verified"
    assert effects.target.read(planned.plan).value == (
        "Paper Moons over Larkspur Station"
    )


@pytest.mark.parametrize(
    ("withdrawn", "reason"),
    (
        ("authority", "A newer choice replaced the one behind this change"),
        ("consent", "Write permission was removed"),
    ),
)
def test_a_waiting_write_whose_authority_is_withdrawn_reads_as_stopped(
    effects: _EffectEnvironment,  # noqa: F811
    withdrawn: str,
    reason: str,
) -> None:
    """Only a write that can still be prepared again reads as waiting (#1402)."""
    report = metadata_report("Paper Moons: Larkspur", "a", "b", item_id="book-1")
    effects.repository.publish(report, lambda: True)
    arguments = dict(
        destination="title",
        pre="Paper Moons: Larkspur",
        desired="Paper Moons over Larkspur Station",
        suffix="a",
    )
    planned = _plan(effects, **arguments)
    effects.capabilities.category = "connection_unavailable"
    assert effects.service.apply(planned.plan.plan_id).failure == "connection"
    if withdrawn == "authority":
        assert effects.service.supersede(planned.plan.authority.decision_id) == 1
    else:
        assert effects.service.revoke_consent(planned.plan.consent.consent_id) == 1
    effects.capabilities.category = "allowed"
    again = _replan(effects, **arguments)
    assert again is not None
    assert (again.state, again.failure) == (
        "superseded",
        "authority_superseded" if withdrawn == "authority" else "consent_revoked",
    )
    latest = next(
        event for event in _ledger(effects) if event["category"] == "recovery"
    )
    assert latest["state"] == "superseded"
    # The summary takes its result column's word, Replaced (#1765).
    assert latest["change"] == "Prepared change replaced"
    assert _facts(latest)["What happened"] == reason
    assert "Why it stopped" not in _facts(latest)
    # The waiting change never reached Audiobookshelf (#1402).
    assert _facts(latest)["Confirmed in Audiobookshelf"] == (
        "Nothing was sent to Audiobookshelf"
    )
    assert effects.target.read(planned.plan).value == "Paper Moons: Larkspur"


def test_an_automatic_description_shows_its_own_citations_copy(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    """An automatic candidate shows the copy its own outcome's citations
    agree on, in Activity and History alike (#2003)."""
    from dataclasses import replace

    from tests.support.genre_reports import OFFERED_DESCRIPTION_COPY

    candidate = _target_work_candidate("catalogue", "edition-1", "work-1")
    candidate = replace(
        candidate,
        claims=tuple(
            replace(claim, formatted=OFFERED_DESCRIPTION_COPY)
            if claim.kind is ClaimKind.DESCRIPTION
            else claim
            for claim in candidate.claims
        ),
    )
    report = _target_work_report((("catalogue", "hardcover", (candidate,), True),))
    decision = next(
        value
        for value in _automatic_decisions(
            effects, report, "description_fill", "safe_plain_text", qualified=True
        )
        if value.destination == "description" and value.outcome == "candidate"
    )
    activity = next(
        event for event in _ledger(effects) if event["event_id"] == decision.decision_id
    )
    facts = {fact["label"]: fact for fact in activity["evidence"]}
    assert facts["New value"] == {
        "label": "New value",
        "value": "A qualified description.",
        "formatted": OFFERED_DESCRIPTION_COPY,
    }
    assert "formatted" not in facts["Previous value"]
    assert "<" not in str(activity["change"])
    _ActivityEvent.model_validate(activity)
    (item,) = (
        item
        for item in InspectCurrentReviewCase(effects.repository).history(
            decision.review_case_id
        )["items"]
        if item.get("decision_id") == decision.decision_id
    )
    assert item["selected_value"] == {
        "kind": "text",
        "value": "A qualified description.",
    }
    assert item["selected_formatted"] == OFFERED_DESCRIPTION_COPY
    assert "previous_formatted" not in item
