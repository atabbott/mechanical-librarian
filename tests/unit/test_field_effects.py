from __future__ import annotations

import hashlib
import inspect
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from unittest.mock import Mock, patch

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.field_effect_fakes import (
    PrivateCoverRecoveryStore,
)
from mechanical_librarian.adapters.field_effect_runtime import (
    DurableBackupReadiness,
    PersistedEffectConsent,
)
from mechanical_librarian.adapters.persistence import field_effect_activity
from mechanical_librarian.adapters.persistence.field_effect_activity import (
    _ACTIVITY_PAGE_CACHE_MAX_BYTES,
)
from mechanical_librarian.adapters.persistence.field_effect_validation import (
    FIELD_EFFECT_CONSENT_STATE_SCHEMA,
    cover_pre_value,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    MetadataReportError,
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    ReviewWebConfiguration,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.cover_consideration import (
    SCHEMA_VERSION as COVER_CONSIDERATION_SCHEMA,
)
from mechanical_librarian.application.field_effects import (
    CapabilityObservation,
    GuardedApplicationError,
    GuardedFieldApplication,
    TargetServiceUnavailable,
)
from mechanical_librarian.application.operations import (
    NEEDS_OWNER,
    OperationalStatus,
    StageTimer,
    aggregate_incidents,
    needs_owner,
)
from mechanical_librarian.application.write_plan import inline_row, plan_reason
from mechanical_librarian.domain import audiobook_decision_qualification
from mechanical_librarian.domain.activity_records import readable_activity_event
from mechanical_librarian.domain.automatic_decision import (
    F19A_QUALIFICATION_MANIFEST_SHA256,
    AutomaticDecision,
    AutomaticSafetyState,
    audiobook_title_subtitle_bundle,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
    cover_source_id,
)
from mechanical_librarian.domain.field_effect import (
    CLEANUP_RETRY_SECONDS,
    FIELD_EFFECT_RETRY_ROUNDS,
    FIELD_HOLD_FIRST_SECONDS,
    FIELD_HOLD_LAST_STEP,
    SUPPORTED_DESTINATIONS,
    EffectAuthority,
    EffectConsent,
    FieldEffectError,
    FieldEffectNoChange,
    FieldEffectOperation,
    FieldEffectPlan,
    canonical_json,
    field_hold_seconds,
    field_value_version,
    validate_effect_value,
)
from mechanical_librarian.domain.genre_list import starter_genre_list
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_policy import (
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    MAX_DESCRIPTION_CHARACTERS,
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderObservation,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    comparison_links,
    default_target_fields,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.readable_activity import (
    failure_reason,
    policy_option_label,
    policy_setting_label,
)
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support import audiobookshelf_targets
from tests.support.audiobook_covers import (
    SYNTHETIC_MEASURED_RECORD,
    audiobook_cover_environment,
)
from tests.support.audiobook_pair import _pair_lane
from tests.support.audiobook_pair import audiobook_pair as audiobook_pair
from tests.support.audiobook_reports import (
    publish_audiobook_preview,
    synthetic_audiobook_bibliographic_report,
)
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.cover_images import synthetic_image
from tests.support.cover_producers import (
    _qualified_cover_report,
    _source,
    adapter_cover_value,
)
from tests.support.cover_selections import ALL_COVER_POINTERS
from tests.support.field_effects import (
    CAPABILITY,
    DEPENDENCY,
    _authorize,
    _current_case,
    _EffectEnvironment,
    _plan,
    _stop_rounds,
    decision,
    envelope,
    metadata_report,
)
from tests.support.field_effects import (
    effects as effects,
)
from tests.support.ledger_partition import (
    copied_store,
    opens,
    reopen_without_derived_rows,
    rewrite,
    run_regeneration,
)
from tests.support.owner_field_record import (
    complete_resume,
    hold_context,
    hold_token,
)
from tests.support.owner_links import WORK_LINK, set_link
from tests.support.prepared_library import accept, current_proposal
from tests.support.proposal_evidence import (
    _fields,
    _target_work_candidate,
    _target_work_report,
)
from tests.support.proposal_evidence import _report as _proposal_report
from tests.unit.review_app_fixture import (
    TEST_REACT_BUILD_IDENTITY,
    create_transport_test_app,
)

if TYPE_CHECKING:
    # Annotation-only: `TimingCollector` stands in for `TimingRepository`, whose
    # `append` takes exactly this record.
    from mechanical_librarian.application.operations import StageTiming


class TimingCollector:
    def __init__(self) -> None:
        self.values: list[StageTiming] = []

    def append(self, timing) -> None:
        self.values.append(timing)

    def list(self):
        return tuple(self.values)


def test_consent_is_invalidated_when_resolved_policy_semantics_change(
    effects: _EffectEnvironment,
) -> None:
    repository_type = type(effects.repository)
    with patch.object(
        repository_type, "current_resolved_policy_id", return_value="a" * 64
    ):
        first = effects.repository.grant_field_effect_consents(
            "primary", ("books",), ("title",), 1
        )[0]
        assert (
            effects.repository.current_field_effect_consent("primary", "books", "title")
            == first
        )
    with patch.object(
        repository_type, "current_resolved_policy_id", return_value="b" * 64
    ):
        with pytest.raises(FieldEffectError):
            effects.repository.current_field_effect_consent("primary", "books", "title")
        assert not effects.repository.field_effect_consent_is_current(first)
        second = effects.repository.grant_field_effect_consents(
            "primary", ("books",), ("title",), 2
        )[0]
        assert first.consent_id != second.consent_id


def test_activity_ignores_consent_orphaned_by_policy_activation(
    effects: _EffectEnvironment,
) -> None:
    effects.repository.grant_field_effect_consents(
        "primary", ("removed",), ("title",), 1
    )
    builtin = MetadataPolicyProfile.builtin()
    replacement = MetadataPolicyProfile.create(
        "Replacement", dict(builtin.options), dict(builtin.destinations)
    )
    effects.repository.create_metadata_policy_draft(replacement.canonical_json)
    remaining = resolve_policy(replacement, "remaining")
    effects.repository.activate_metadata_policy(
        replacement.policy_id,
        builtin.policy_id,
        (("remaining", remaining.resolved_id, remaining.canonical_json),),
        2,
        expected_active_generation=1,
    )

    activity = effects.repository.field_effect_activity_data(50)

    assert activity["consented_libraries"] == []
    assert activity["consented_destinations"] == []
    # An unresolved library is not carried: its grant stays the owner's own,
    # and Activity names why it no longer counts (#1370).
    assert activity["lapsed_consents"] == [
        {"connection": "primary", "library": "removed", "reason": "library_unresolved"}
    ]
    assert [(1, {"kind": "owner_grant"})] == [
        (current, json.loads(document)["basis"])
        for current, document in effects.repository._connection.execute(
            "SELECT current,document FROM field_effect_consents"
        )
    ]
    policy = effects.repository.field_effect_activity_page(
        search=None,
        event_type="policy",
        occurred_after=0,
        page=1,
        page_size=25,
    )
    # The replacement profile differs from the built-in one only by name, so
    # the transition's own two profiles diff to no changed setting. A Policy
    # row reports that rather than inventing a From/To for a rename.
    assert policy["events"][0]["record"] == {
        "source_kind": "policy_transition",
        "generation": "Policy generation 2",
        "policy_changes": [],
    }


def _consent_rows(effects: _EffectEnvironment) -> dict[str, tuple[int, object]]:
    return {
        consent_id: (current, json.loads(document))
        for consent_id, current, document in effects.repository._connection.execute(
            "SELECT consent_id,current,document FROM field_effect_consents"
        )
    }


def _activate_replacement(
    effects: _EffectEnvironment,
    libraries: tuple[str, ...],
    activated_at: int,
    *,
    name: str = "Replacement",
    generation: int = 1,
    active: MetadataPolicyProfile | None = None,
):
    builtin = MetadataPolicyProfile.builtin()
    replacement = MetadataPolicyProfile.create(
        name, dict(builtin.options), dict(builtin.destinations)
    )
    effects.repository.create_metadata_policy_draft(replacement.canonical_json)
    transition = effects.repository.activate_metadata_policy(
        replacement.policy_id,
        (active or builtin).policy_id,
        tuple(
            (library, resolved.resolved_id, resolved.canonical_json)
            for library in libraries
            for resolved in (resolve_policy(replacement, library),)
        ),
        activated_at,
        expected_active_generation=generation,
    )
    assert transition is not None
    return replacement, transition


def test_activation_carries_each_current_consent_to_the_new_policy(
    effects: _EffectEnvironment,
) -> None:
    """The owner's grant survives the policy they activate, scope unchanged (#1370)."""
    granted = effects.repository.grant_field_effect_consents(
        "primary", ("books",), ("authors", "title"), 1
    )
    _, transition = _activate_replacement(effects, ("books",), 5)

    for prior in granted:
        assert not effects.repository.field_effect_consent_is_current(prior)
    carried = tuple(
        effects.repository.current_field_effect_consent("primary", "books", name)
        for name in ("authors", "title")
    )
    assert [
        (value.connection, value.library, value.destination, value.action)
        for value in carried
    ] == [
        (item.connection, item.library, item.destination, item.action)
        for item in granted
    ]
    assert {value.envelope_identity for value in carried} == {
        effects.repository.field_effect_consent_envelope_identity("books")
    }
    rows = _consent_rows(effects)
    assert len(rows) == 4
    for prior, value in zip(granted, carried, strict=True):
        assert rows[prior.consent_id] == (
            0,
            {
                "basis": {"kind": "owner_grant"},
                "consent": prior.to_data(),
                "current": False,
                "schema_version": FIELD_EFFECT_CONSENT_STATE_SCHEMA,
                "updated_at": 5,
            },
        )
        assert rows[value.consent_id] == (
            1,
            {
                "basis": {
                    "carried_from": prior.consent_id,
                    "kind": "policy_activation",
                    "transition_id": transition.transition_id,
                },
                "consent": value.to_data(),
                "current": True,
                "schema_version": FIELD_EFFECT_CONSENT_STATE_SCHEMA,
                "updated_at": 5,
            },
        )
    activity = effects.repository.field_effect_activity_data(1, include_events=False)
    assert activity["consented_destinations"] == [
        {"connection": "primary", "library": "books", "destination": name}
        for name in ("authors", "title")
    ]
    assert activity["lapsed_consents"] == []

    # Replaying the activation carries nothing a second time.
    replacement = MetadataPolicyProfile.create(
        "Replacement",
        dict(MetadataPolicyProfile.builtin().options),
        dict(MetadataPolicyProfile.builtin().destinations),
    )
    resolved = resolve_policy(replacement, "books")
    replay = effects.repository.activate_metadata_policy(
        replacement.policy_id,
        MetadataPolicyProfile.builtin().policy_id,
        (("books", resolved.resolved_id, resolved.canonical_json),),
        6,
        expected_active_generation=1,
    )
    assert replay is not None and replay.transition_id == transition.transition_id
    assert _consent_rows(effects) == rows


def test_activity_reads_the_consent_of_a_library_added_after_a_policy_save(
    effects: _EffectEnvironment,
) -> None:
    """The active policy covers a library added since it was saved, before its
    first book stores the resolution: an earlier policy's grant lapsed by the
    policy, and one given now counts, in Activity as at a write (#2941)."""
    effects.repository.grant_field_effect_consents("primary", ("books",), ("title",), 1)
    _activate_replacement(effects, ("remaining",), 2)
    _consent_library(effects, "library-1")

    def read() -> tuple[object, object]:
        activity = effects.repository.field_effect_activity_data(
            1, include_events=False
        )
        return activity["consented_destinations"], activity["lapsed_consents"]

    assert read() == (
        [],
        [{"connection": "primary", "library": "books", "reason": "policy_changed"}],
    )
    with pytest.raises(FieldEffectError, match="consent"):
        effects.repository.current_field_effect_consent("primary", "books", "title")

    effects.repository.grant_field_effect_consents("primary", ("books",), ("title",), 3)
    effects.repository.current_field_effect_consent("primary", "books", "title")
    assert read() == (
        [{"connection": "primary", "library": "books", "destination": "title"}],
        [],
    )


def test_a_library_resolved_again_reports_its_lapse_as_a_policy_change(
    effects: _EffectEnvironment,
) -> None:
    """A grant a gap left behind is named as the policy it was given for (#1370)."""
    effects.repository.grant_field_effect_consents("primary", ("books",), ("title",), 1)
    first, _ = _activate_replacement(effects, ("remaining",), 2)
    assert effects.repository.field_effect_activity_data(1, include_events=False)[
        "lapsed_consents"
    ] == [{"connection": "primary", "library": "books", "reason": "library_unresolved"}]

    _activate_replacement(
        effects, ("books", "remaining"), 3, name="Second", generation=2, active=first
    )

    with pytest.raises(FieldEffectError, match="consent"):
        effects.repository.current_field_effect_consent("primary", "books", "title")
    assert effects.repository.field_effect_activity_data(1, include_events=False)[
        "lapsed_consents"
    ] == [{"connection": "primary", "library": "books", "reason": "policy_changed"}]
    assert [1] == [current for current, _ in _consent_rows(effects).values()]


@pytest.mark.parametrize(
    "document",
    (
        # The exact predecessor: no basis, the v1 schema (clean rebuild).
        lambda raw: {
            key: value
            for key, value in {
                **raw,
                "schema_version": "field-effect-consent-state-v1",
            }.items()
            if key != "basis"
        },
        lambda raw: {**raw, "basis": {"kind": "inferred"}},
        lambda raw: {**raw, "basis": {"kind": "policy_activation"}},
        lambda raw: {
            **raw,
            "basis": {
                "carried_from": raw["consent"]["consent_id"],
                "kind": "policy_activation",
                "transition_id": True,
            },
        },
        lambda raw: {**raw, "basis": {"kind": "owner_grant", "transition_id": None}},
        lambda raw: {**raw, "basis": {"kind": "upgrade", "derived_epoch": 1}},
        lambda raw: {
            **raw,
            "basis": {
                "derived_epoch": True,
                "held_by": raw["consent"]["consent_id"],
                "kind": "upgrade_added",
            },
        },
    ),
)
def test_a_consent_without_a_closed_basis_rejects_the_store(
    effects: _EffectEnvironment, document: Callable[[dict[str, Any]], object]
) -> None:
    effects.repository.grant_field_effect_consents("primary", ("books",), ("title",), 1)
    connection = effects.repository._connection
    ((raw_document,),) = connection.execute(
        "SELECT document FROM field_effect_consents"
    ).fetchall()
    with connection:
        connection.execute(
            "UPDATE field_effect_consents SET document=?",
            (
                json.dumps(
                    document(json.loads(raw_document)),
                    sort_keys=True,
                    separators=(",", ":"),
                ),
            ),
        )
    effects.repository.close()

    with pytest.raises(MetadataReportError):
        open_repository(effects.database_path, create=False)


def test_a_carried_consent_naming_no_recorded_activation_rejects_the_store(
    effects: _EffectEnvironment,
) -> None:
    """A well-formed basis must still name an activation the store recorded."""
    effects.repository.grant_field_effect_consents("primary", ("books",), ("title",), 1)
    _activate_replacement(effects, ("books",), 2)
    effects.repository.close()
    # The carried store reopens as written; only the unrecorded activation fails.
    reopened = open_repository(effects.database_path, create=False)
    connection = reopened._connection
    ((consent_id, raw_document),) = connection.execute(
        "SELECT consent_id,document FROM field_effect_consents WHERE current=1"
    ).fetchall()
    raw = json.loads(raw_document)
    raw["basis"]["transition_id"] = "policy_transition_" + "f" * 64
    with connection:
        connection.execute(
            "UPDATE field_effect_consents SET document=? WHERE consent_id=?",
            (json.dumps(raw, sort_keys=True, separators=(",", ":")), consent_id),
        )
    reopened.close()

    with pytest.raises(MetadataReportError):
        open_repository(effects.database_path, create=False)


def test_a_policy_row_carries_the_exact_settings_its_own_transition_moved(
    effects: _EffectEnvironment,
) -> None:
    """The From/To comes from the transition's two profiles, not from now.

    The activation below moves one setting and one option. Both
    reach the row as the owner's words for the exact settings that moved, and
    the settings that did not move are absent rather than listed as unchanged.
    """
    builtin = MetadataPolicyProfile.builtin()
    options = dict(builtin.options)
    destinations = dict(builtin.destinations)
    # Both settings moved on fields the owner reviews by hand, so the exact
    # From/To under test is not entangled with automatic qualification.
    reviewed = sorted(field for field, value in destinations.items() if value == "ask")
    moved_option, replacement_option = next(
        (field, choice)
        for field in reviewed
        for choice in sorted(OPTION_CATALOGUE[field])
        if choice != options[field]
    )
    moved_destination = next(field for field in reviewed if field != moved_option)
    options[moved_option] = replacement_option
    destinations[moved_destination] = "ignore"
    replacement = MetadataPolicyProfile.create("Replacement", options, destinations)
    effects.repository.create_metadata_policy_draft(replacement.canonical_json)
    remaining = resolve_policy(replacement, "remaining")
    effects.repository.activate_metadata_policy(
        replacement.policy_id,
        builtin.policy_id,
        (("remaining", remaining.resolved_id, remaining.canonical_json),),
        2,
        expected_active_generation=1,
    )

    page = effects.repository.field_effect_activity_page(
        search=None, event_type="policy", occurred_after=0, page=1, page_size=25
    )
    record = page["events"][0]["record"]
    assert record["source_kind"] == "policy_transition"
    changes = record["policy_changes"]
    assert {change["setting"] for change in changes} == {
        "Setting",
        "Option",
    }
    review_mode = next(change for change in changes if change["setting"] == "Setting")
    assert (review_mode["previous"], review_mode["next"]) == ("Ask me", "Ignore")
    # Each field, setting and option is named as the Policy page names it.
    assert review_mode["field"] == policy_setting_label(moved_destination)
    representation = next(change for change in changes if change["setting"] == "Option")
    assert representation["field"] == policy_setting_label(moved_option)
    assert representation["previous"] != representation["next"]
    assert representation["next"] == policy_option_label(
        replacement_option, moved_option
    )
    # Only what moved is named; the profile's other settings are not listed.
    assert len(changes) == 2


def test_activity_fetches_one_current_report_document_for_repeated_events(
    effects: _EffectEnvironment,
) -> None:
    report = metadata_report("Readable work", "a", "b", item_id="book-1")
    effects.repository.publish(report, lambda: True)
    _plan(effects, suffix="a")
    _plan(effects, suffix="b")

    activity = effects.repository.field_effect_activity_data(50)

    assert activity["report_documents"] == {
        report.report_id: report.to_json(),
    }
    assert len(activity["events"]) >= 2
    assert {event["report_id"] for event in activity["events"]} == {report.report_id}
    assert all("report_document" not in event for event in activity["events"])
    page = effects.repository.field_effect_activity_page(
        search="old",
        event_type="all",
        occurred_after=0,
        page=1,
        page_size=25,
    )
    # A field-effect event names its own decision and values, not a later
    # current report. Search must not make that later title discoverable.
    assert page["total"] == 2
    assert (
        effects.repository.field_effect_activity_page(
            search="readable work",
            event_type="all",
            occurred_after=0,
            page=1,
            page_size=25,
        )["total"]
        == 0
    )
    assert all(event["report_id"] is None for event in page["events"])
    assert all(
        event["record"]["source_kind"] == "field_effect" for event in page["events"]
    )


def _activity_fixture_operation(
    index: int, occurred_at: int
) -> tuple[FieldEffectOperation, str, str]:
    """Build one canonical planned operation for bounded Activity fixtures."""
    identity = f"{index:064x}"
    authority = EffectAuthority(
        "human_decision_" + identity,
        "review_case_" + "b" * 64,
        "d" * 64,
        "fake_service",
        "human",
        "candidate",
        None,
        None,
    )
    consent = EffectConsent.create(
        connection="primary",
        library="books",
        destination="title",
        envelope_identity="e" * 64,
        granted_at=0,
    )
    operation = FieldEffectOperation(
        FieldEffectPlan.create(
            connection="primary",
            library="books",
            work_id=f"book-{index}",
            destination="title",
            pre_value="old",
            desired_value="new",
            target_fingerprint="d" * 64,
            target_version="version-1",
            dependency_digests=(DEPENDENCY,),
            authority=authority,
            consent=consent,
            capability_digest=CAPABILITY,
            created_at=occurred_at,
        ),
        updated_at=occurred_at,
    )
    event = {
        "attempt": operation.attempt,
        "decision_id": authority.decision_id,
        "desired_value": operation.plan.desired_value,
        "destination": operation.plan.destination,
        "failure": operation.failure,
        "kind": operation.state,
        "occurred_at": operation.updated_at,
        "origin": authority.origin,
        "plan_id": operation.plan.plan_id,
        "pre_value": operation.plan.pre_value,
        "schema_version": "field-effect-event-v1",
        "sequence": 1,
        "state": operation.state,
    }
    event_id = (
        "effect_event_"
        + hashlib.sha256(
            json.dumps(event, separators=(",", ":"), sort_keys=True).encode()
        ).hexdigest()
    )
    return (
        operation,
        event_id,
        json.dumps(
            {**event, "event_id": event_id}, separators=(",", ":"), sort_keys=True
        ),
    )


def test_activity_search_projects_dependency_maps_per_cursor_batch(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Search retains no dependency map beyond its 64-row cursor batch (#787)."""
    for index in range(193):
        operation, event_id, event_document = _activity_fixture_operation(
            index, 1_000_000 + index
        )
        effects.repository._connection.execute(
            "INSERT INTO field_effects(plan_id,decision_id,connection_name,library_name,work_id,destination,state,attempt,updated_at,document) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                operation.plan.plan_id,
                operation.plan.authority.decision_id,
                operation.plan.connection,
                operation.plan.library,
                operation.plan.work_id,
                operation.plan.destination,
                operation.state,
                operation.attempt,
                operation.updated_at,
                json.dumps(operation.to_data(), separators=(",", ":"), sort_keys=True),
            ),
        )
        effects.repository._connection.execute(
            "INSERT INTO field_effect_events(event_id,plan_id,sequence,kind,occurred_at,document) VALUES(?,?,?,?,?,?)",
            (
                event_id,
                operation.plan.plan_id,
                1,
                "planned",
                operation.updated_at,
                event_document,
            ),
        )
    effects.repository._connection.commit()
    projected: list[tuple[int, bool]] = []
    projection = effects.repository._field_effect_activity
    original = projection._project_activity_rows

    def track_projection(rows: list[tuple[object, ...]], **kwargs: object) -> object:
        projected.append((len(rows), kwargs["searched"] is True))
        return original(rows, **kwargs)

    monkeypatch.setattr(projection, "_project_activity_rows", track_projection)
    page = effects.repository.field_effect_activity_page(
        search="book-",
        event_type="review",
        occurred_after=0,
        page=1_000_000,
        page_size=25,
    )
    assert len(projected) >= 4
    assert all(searched and 1 <= size <= 64 for size, searched in projected)
    assert page["total"] == 193
    assert page["page"] == page["page_count"] == 8
    assert len(page["events"]) == 18
    assert [event["occurred_at"] for event in page["events"]] == list(
        range(1_000_017, 1_000_000 - 1, -1)
    )
    final_page = effects.repository.field_effect_activity_page(
        search="book-", event_type="review", occurred_after=0, page=8, page_size=25
    )
    assert [event["event_id"] for event in page["events"]] == [
        event["event_id"] for event in final_page["events"]
    ]


def test_activity_page_bounds_filters_and_clamps_the_append_only_ledger(
    effects: _EffectEnvironment,
) -> None:
    for index in range(101):
        occurred_at = 1_000_000 + index
        operation, event_id, event_document = _activity_fixture_operation(
            index, occurred_at
        )
        effects.repository._connection.execute(
            "INSERT INTO field_effects(plan_id,decision_id,connection_name,library_name,work_id,"
            "destination,state,attempt,updated_at,document) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                operation.plan.plan_id,
                operation.plan.authority.decision_id,
                operation.plan.connection,
                operation.plan.library,
                operation.plan.work_id,
                operation.plan.destination,
                operation.state,
                operation.attempt,
                operation.updated_at,
                json.dumps(operation.to_data(), separators=(",", ":"), sort_keys=True),
            ),
        )
        effects.repository._connection.execute(
            "INSERT INTO field_effect_events(event_id,plan_id,sequence,kind,occurred_at,document) "
            "VALUES(?,?,?,?,?,?)",
            (
                event_id,
                operation.plan.plan_id,
                1,
                "planned",
                occurred_at,
                event_document,
            ),
        )
    effects.repository._connection.commit()
    first = effects.repository.field_effect_activity_page(
        search="book-",
        event_type="review",
        occurred_after=0,
        page=1,
        page_size=25,
    )
    assert first["total"] == 101
    assert len(first["events"]) == 25
    assert first["page"] == 1
    assert first["page_size"] == 25
    assert first["current_waiting"]["state"] == "planned"
    assert [event["occurred_at"] for event in first["events"]] == sorted(
        (event["occurred_at"] for event in first["events"]), reverse=True
    )
    for page_size, expected in ((50, 50), (100, 100)):
        page = effects.repository.field_effect_activity_page(
            search="book-",
            event_type="review",
            occurred_after=0,
            page=1,
            page_size=page_size,
        )
        assert len(page["events"]) == expected
    twenty_six = effects.repository.field_effect_activity_page(
        search="book-",
        event_type="review",
        occurred_after=0,
        page=2,
        page_size=25,
    )
    assert len(twenty_six["events"]) == 25
    last = effects.repository.field_effect_activity_page(
        search="book-1",
        event_type="review",
        occurred_after=0,
        page=1_000_000,
        page_size=25,
    )
    assert last["page"] == last["page_count"]
    assert len(last["events"]) <= 25
    assert all(event["event_type"] == "review" for event in last["events"])
    assert all("book-1" in event["work_id"] for event in last["events"])
    empty = effects.repository.field_effect_activity_page(
        search=None,
        event_type="all",
        occurred_after=2_000_000,
        page=1,
        page_size=25,
    )
    assert (empty["total"], empty["page"], empty["page_count"], empty["events"]) == (
        0,
        1,
        1,
        [],
    )
    assert empty["current_waiting"]["state"] == "planned"
    with pytest.raises(FieldEffectError, match="invalid_activity_query"):
        effects.repository.field_effect_activity_page(
            search="%",
            event_type="hostile",
            occurred_after=-1,
            page=0,
            page_size=26,
        )


def test_activity_page_cache_keeps_only_an_exact_current_reader_projection(
    effects: _EffectEnvironment,
) -> None:
    _plan(effects, suffix="a")
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    query = dict(search=None, event_type="all", occurred_after=0, page=1, page_size=25)
    statements: list[str] = []
    try:
        first = reader.field_effect_activity_page(**query)
        assert {
            key: value.to_json()
            for key, value in first.pop("validated_reports").items()
        } == first["report_documents"]
        reader._connection.set_trace_callback(statements.append)
        with patch.object(
            reader._field_effect_activity,
            "_activity_database_identity",
            wraps=reader._field_effect_activity._activity_database_identity,
        ) as identity:
            second = reader.field_effect_activity_page(**query)
        reader._connection.set_trace_callback(None)
        assert "validated_reports" not in second
        assert all(
            "validated_reports" not in entry[4]
            for entry in reader._field_effect_activity._activity_page_cache.values()
        )
        assert second == first
        # Notes read current state on every page and are never cached (#1711):
        # the planned owner write is a candidate for the waiting notes of
        # Book matching (#1355) and a changed book link (#2246), so their one
        # notes read follows.
        assert statements[0] == "PRAGMA data_version"
        assert len(statements) == 2
        assert statements[1].startswith("SELECT candidate.event_id,")
        assert identity.call_count == 1

        # A caller receives a copy: its owner-readable shaping cannot corrupt
        # the reader's retained immutable projection.
        second["events"].clear()
        assert reader.field_effect_activity_page(**query) == first

        _plan(effects, suffix="b")
        refreshed = reader.field_effect_activity_page(**query)
        assert cast(int, refreshed["total"]) > cast(int, first["total"])
    finally:
        reader._connection.set_trace_callback(None)
        reader.close()


def test_activity_page_cache_rejects_out_of_band_event_byte_mutation(
    effects: _EffectEnvironment,
) -> None:
    _plan(effects, suffix="f")
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    query = dict(search=None, event_type="all", occurred_after=0, page=1, page_size=25)
    projection = reader._field_effect_activity
    try:
        reader.field_effect_activity_page(**query)
        document = effects.repository._connection.execute(
            "SELECT document FROM field_effect_events ORDER BY occurred_at,event_id LIMIT 1"
        ).fetchone()[0]
        encoded = document.encode("utf-8")
        database = effects.database_path.read_bytes()
        offset = database.find(encoded)
        assert offset >= 0
        assert database.find(encoded, offset + 1) == -1
        revision = projection._activity_projection_revision()
        identity = projection._activity_database_identity()

        descriptor = os.open(effects.database_path, os.O_WRONLY)
        try:
            assert os.pwrite(descriptor, b"!", offset) == 1
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

        assert projection._activity_projection_revision() == revision
        assert projection._activity_database_identity() != identity
        with (
            patch.object(
                projection,
                "_field_effect_activity_page_uncached",
                side_effect=AssertionError(
                    "hostile bytes must not reach the warm reader"
                ),
            ),
            pytest.raises(FieldEffectError, match="^persistence$"),
        ):
            reader.field_effect_activity_page(**query)
    finally:
        reader.close()


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="Linux authority bindings use hard-link aliases",
)
def test_activity_page_cache_ignores_authority_alias_link_churn(
    effects: _EffectEnvironment,
) -> None:
    _plan(effects, suffix="a")
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    query = dict(search=None, event_type="all", occurred_after=0, page=1, page_size=25)
    projection = reader._field_effect_activity
    original_page = projection._field_effect_activity_page_uncached
    page_calls = [0]

    def counted_page(**values: object):
        page_calls[0] += 1
        return original_page(**values)

    try:
        with patch.object(
            projection, "_field_effect_activity_page_uncached", counted_page
        ):
            first = reader.field_effect_activity_page(**query)
            assert {
                key: value.to_json()
                for key, value in first.pop("validated_reports").items()
            } == first["report_documents"]
            revision = projection._activity_projection_revision()
            identity = projection._activity_database_identity()
            before = os.stat(effects.database_path, follow_symlinks=False)

            derived = open_repository(
                effects.database_path,
                create=False,
                authority=effects.repository.authority,
                cross_thread=True,
            )
            try:
                assert (
                    os.stat(effects.database_path, follow_symlinks=False).st_nlink
                    == before.st_nlink + 1
                )
            finally:
                derived.close()

            after = os.stat(effects.database_path, follow_symlinks=False)
            assert after.st_nlink == before.st_nlink
            assert after.st_ctime_ns != before.st_ctime_ns
            assert projection._activity_projection_revision() == revision
            assert projection._activity_database_identity() == identity
            assert reader.field_effect_activity_page(**query) == first
        assert page_calls == [1]
    finally:
        reader.close()


def test_activity_page_cache_refreshes_when_a_commit_races_its_file_sample(
    effects: _EffectEnvironment,
) -> None:
    _plan(effects, suffix="a")
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    query = dict(search=None, event_type="all", occurred_after=0, page=1, page_size=25)
    projection = reader._field_effect_activity
    first = reader.field_effect_activity_page(**query)
    original_identity = projection._activity_database_identity
    committed = False

    def commit_before_identity() -> tuple[int, int, int, int]:
        nonlocal committed
        if not committed:
            committed = True
            _plan(effects, suffix="b")
        return original_identity()

    try:
        with patch.object(
            projection, "_activity_database_identity", commit_before_identity
        ):
            refreshed = reader.field_effect_activity_page(**query)
    finally:
        reader.close()

    assert committed is True
    assert cast(int, refreshed["total"]) > cast(int, first["total"])


def test_activity_page_cache_reuses_a_rolling_range_until_an_event_ages_out(
    effects: _EffectEnvironment,
) -> None:
    _plan(effects, suffix="a")
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    projection = reader._field_effect_activity
    original = projection._field_effect_activity_page_uncached
    projection_calls = [0]

    def counted_projection(**values):
        projection_calls[0] += 1
        return original(**values)

    query = dict(search=None, event_type="review", page=1, page_size=25)
    with patch.object(
        projection, "_field_effect_activity_page_uncached", counted_projection
    ):
        try:
            first = reader.field_effect_activity_page(occurred_after=0, **query)
            assert {
                key: value.to_json()
                for key, value in first.pop("validated_reports").items()
            } == first["report_documents"]
            oldest = min(
                cast(int, event["occurred_at"])
                for event in cast("list[dict[str, object]]", first["events"])
            )
            assert reader.field_effect_activity_page(occurred_after=1, **query) == first
            expired = reader.field_effect_activity_page(
                occurred_after=oldest + 1, **query
            )
        finally:
            reader.close()

    assert projection_calls == [2]
    assert expired != first


def test_activity_page_cache_declines_valid_reports_over_its_byte_budget(
    effects: _EffectEnvironment,
) -> None:
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    projection = reader._field_effect_activity

    def large_report(index: int) -> MetadataReport:
        local = LocalClaim.create(
            kind=ClaimKind.TITLE,
            observed="Large",
            canonical="Large",
            excerpt="Large",
            applicability="not_applicable",
            checksum="not_applicable",
            applicability_basis="not_applicable",
            scope=ClaimScope.WORK,
        )
        candidates = []
        for candidate_index in range(5):
            candidate = f"candidate-{index}-{candidate_index}"
            bare = ProviderClaim.create(
                provider="catalogue",
                candidate=candidate,
                kind=ClaimKind.DESCRIPTION,
                value="📚" * MAX_DESCRIPTION_CHARACTERS,
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
                raw_order=0,
            )
            claim = ProviderClaim.create(
                provider="catalogue",
                candidate=candidate,
                kind=bare.kind,
                value=bare.value,
                state=bare.state,
                scope=bare.scope,
                applicability=bare.applicability,
                raw_order=bare.raw_order,
                links=comparison_links(bare, (local,)),
            )
            candidates.append(ProviderCandidate(candidate, candidate, (claim,)))
        return MetadataReport.create(
            target=TargetFacts(
                "primary",
                "books",
                f"item-{index}",
                default_target_fields("Large"),
            ),
            file=FileFacts(0, "a" * 64, f"{index:064d}"),
            local_claims=(local,),
            local_reasons=("opening_matter_title",),
            providers=(
                ProviderObservation(
                    "catalogue",
                    ProviderStatus.CANDIDATES,
                    (),
                    tuple(candidates),
                ),
            ),
        )

    reports = [large_report(index) for index in range(7)]
    documents = {report.report_id: report.to_json() for report in reports}
    assert sum(len(value) for value in documents.values()) <= (
        _ACTIVITY_PAGE_CACHE_MAX_BYTES
    )
    assert sum(len(value.encode("utf-8")) for value in documents.values()) > (
        _ACTIVITY_PAGE_CACHE_MAX_BYTES
    )
    assert all(
        MetadataReport.from_json(document) == report
        for report, document in zip(reports, documents.values(), strict=True)
    )
    result: dict[str, object] = {
        "current_waiting": None,
        "events": [],
        "page": 1,
        "page_count": 1,
        "page_size": 100,
        "report_documents": documents,
        "total": 0,
    }
    revision = (0, 0, 0, 0, 0, "")
    projection_calls = [0]
    reader.field_effect_activity_page(
        search=None,
        event_type="all",
        occurred_after=0,
        page=1,
        page_size=25,
    )

    def large_page(**_query: object):
        projection_calls[0] += 1
        return result, revision, None, projection._activity_database_identity()

    with patch.object(projection, "_field_effect_activity_page_uncached", large_page):
        try:
            query = dict(
                search=None,
                event_type="all",
                occurred_after=0,
                page=1,
                page_size=100,
            )
            # Notes are added to every returned page and never cached (#1711).
            assert reader.field_effect_activity_page(**query) == result | {"notes": {}}
            assert reader.field_effect_activity_page(**query) == result | {"notes": {}}
        finally:
            reader.close()

    assert projection_calls == [2]
    assert list(projection._activity_page_cache) == [(None, "all", 1, 25)]
    assert projection._activity_page_cache_bytes == 0

    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    projection = reader._field_effect_activity
    first_documents = dict(list(documents.items())[:4])
    second_documents = dict(list(documents.items())[4:])
    first_bytes = sum(len(value.encode("utf-8")) for value in first_documents.values())
    second_bytes = sum(
        len(value.encode("utf-8")) for value in second_documents.values()
    )
    assert first_bytes <= _ACTIVITY_PAGE_CACHE_MAX_BYTES
    assert second_bytes <= _ACTIVITY_PAGE_CACHE_MAX_BYTES
    assert first_bytes + second_bytes > _ACTIVITY_PAGE_CACHE_MAX_BYTES
    page_results = {
        25: {**result, "page_size": 25, "report_documents": first_documents},
        50: {**result, "page_size": 50, "report_documents": second_documents},
    }
    bounded_calls: list[int] = []

    def bounded_page(**query: object):
        page_size = cast(int, query["page_size"])
        bounded_calls.append(page_size)
        return (
            page_results[page_size],
            revision,
            None,
            projection._activity_database_identity(),
        )

    with (
        patch.object(projection, "_field_effect_activity_page_uncached", bounded_page),
        patch.object(
            projection, "_activity_projection_revision", return_value=revision
        ),
    ):
        try:
            for page_size in (25, 25, 50, 25):
                assert reader.field_effect_activity_page(
                    search=None,
                    event_type="all",
                    occurred_after=0,
                    page=1,
                    page_size=page_size,
                ) == page_results[page_size] | {"notes": {}}
        finally:
            reader.close()

    assert bounded_calls == [25, 50, 25]
    assert list(projection._activity_page_cache) == [(None, "all", 1, 25)]
    assert projection._activity_page_cache_bytes == first_bytes


def test_plan_entries_list_the_current_published_candidate(
    effects: _EffectEnvironment,
) -> None:
    from tests.support.activity_ledger_reads import _automatic_candidate_decision

    decision = _automatic_candidate_decision(effects)

    entries = effects.repository.pending_field_effect_plan_entries(None, 100, ())
    listed = [entry for entry in entries if entry[4] == decision.decision_id]
    assert len(listed) == 1
    assert listed[0][2:4] == ("automatic", "description")
    documents = effects.repository.field_effect_plan_documents((decision.decision_id,))
    selected = AutomaticDecision.from_json(documents[decision.decision_id])
    snapshot = PersistedFieldEffectAuthority(effects.repository).resolve(selected)
    assert snapshot.review_case_id == selected.review_case_id
    assert snapshot.destination == selected.destination
    assert effects.repository.field_effect_plan_row(selected) == {
        "work": "Real Tigers",
        "authors": "Mick Herron",
        "sources": ["Hardcover"],
    }


def _owner_accepted(effects: _EffectEnvironment) -> None:
    from tests.support.activity_ledger_reads import _admitted_case

    case, proposal = _admitted_case(effects)
    effects.repository.record_human_decision(
        HumanDecision.create(
            case,
            proposal_id=proposal["proposal_id"],
            target_fingerprint=case.target_fingerprint,
            destination=proposal["destination"],
            actor="owner",
            outcome="accept",
            selected_value=proposal["result"]["alternatives"][0]["value"],
            idempotency_key="activity-plan-reuse-0001",
            occurred_at=1_000,
        )
    )


def _automatic_prepared(effects: _EffectEnvironment) -> None:
    from tests.support.activity_ledger_reads import _automatic_candidate_decision

    _automatic_candidate_decision(effects)


@pytest.mark.parametrize(
    ("prepare", "origin"),
    ((_owner_accepted, "human"), (_automatic_prepared, "automatic")),
    ids=("owner", "automatic"),
)
def test_read_scoped_reuse_resolves_exactly_what_a_fresh_read_resolves(
    effects: _EffectEnvironment,
    prepare: Callable[[_EffectEnvironment], None],
    origin: str,
) -> None:
    """Reuse inside one plan read changes nothing a resolve returns (#1336)."""
    prepare(effects)
    entries = effects.repository.pending_field_effect_plan_entries(None, 100, ())
    assert {entry[2] for entry in entries} == {origin}
    documents = effects.repository.field_effect_plan_documents(
        tuple(entry[4] for entry in entries)
    )
    authority = PersistedFieldEffectAuthority(effects.repository)

    def resolved() -> list[tuple[object, object]]:
        values: list[tuple[object, object]] = []
        for entry in entries:
            source = ContinuousGuardedApplication._decision(documents[entry[4]])
            values.append(
                (
                    authority.resolve(source),
                    effects.repository.field_effect_plan_row(source),
                )
            )
        return values

    activity = effects.repository._field_effect_activity
    fresh = resolved()
    with activity._plan_documents():
        assert activity._plan_reuse is not None
        reused = resolved()
        again = resolved()
        # Every document parsed in the read is held, within its bound.
        assert activity._plan_reuse.case.cache_info().currsize >= 1
    assert activity._plan_reuse is None
    assert fresh == reused == again
    assert resolved() == fresh


def _plan_application(repository: Any) -> ContinuousGuardedApplication:
    return ContinuousGuardedApplication(
        repository,
        {},
        {},
        PersistedFieldEffectAuthority(repository),
        (("primary", "books"),),
        lambda: 2_000_000_000,
        lambda *_: None,
        activity_only=True,
    )


def _resolved_with_and_without_reuse(repository: Any, decisions: list[Any]) -> None:
    """A plan read's reuse changes nothing a resolve or a row returns (#1336)."""
    authority = PersistedFieldEffectAuthority(repository)

    def resolved() -> list[tuple[object, object]]:
        return [
            (authority.resolve(source), repository.field_effect_plan_row(source))
            for source in decisions
        ]

    activity = repository._field_effect_activity
    fresh = resolved()
    with activity._plan_documents():
        reused = resolved()
        again = resolved()
        assert activity._plan_reuse.report.cache_info().currsize >= 1
    assert activity._plan_reuse is None
    assert fresh == reused == again


def _owner_choice(effects: _EffectEnvironment) -> HumanDecision:
    _owner_accepted(effects)
    repository = effects.repository
    ((*_, decision_id, _),) = repository.pending_field_effect_plan_entries(
        None, 100, ()
    )
    return HumanDecision.from_json(
        repository.field_effect_plan_documents((decision_id,))[decision_id]
    )


def _report_again(effects: _EffectEnvironment) -> None:
    """The work is reported again, so its earlier case is no longer current."""
    report = metadata_report("Old title", "3", "4", item_id="book-1")
    effects.repository.publish(report, lambda: True)
    proposal_set = evaluate_report(report)
    effects.repository.publish_proposal(proposal_set)
    effects.repository.admit_review_case(proposal_set)


def test_a_value_committed_between_two_plan_snapshots_is_read_fresh(
    effects: _EffectEnvironment,
) -> None:
    """What one snapshot of a file validated is never served in the next (#1336)."""
    decision = _owner_choice(effects)
    repository = effects.repository
    activity = repository._field_effect_activity
    read: list[object] = []

    def snapshot() -> dict[str, object]:
        assert repository._connection.in_transaction
        read.append(repository.prepared_field_effect_decisions((decision.decision_id,)))
        for _ in range(2):
            try:
                read.append(repository.field_effect_plan_row(decision)["work"])
            except FieldEffectError as error:
                read.append(error.code)
        # Inside a snapshot a validated case is reused; a refusal never is.
        assert activity._plan_reuse is not None
        read.append(activity._plan_reuse.case.cache_info().hits)
        return {}

    repository.field_effect_write_plan_snapshot(snapshot, lambda: False)
    assert not repository._connection.in_transaction
    assert activity._plan_reuse is None
    _report_again(effects)
    repository.field_effect_write_plan_snapshot(snapshot, lambda: False)

    prepared = frozenset({decision.decision_id})
    assert read == [
        prepared,
        "Old title",
        "Old title",
        1,
        frozenset(),
        "authority_binding",
        "authority_binding",
        0,
    ]
    with pytest.raises(FieldEffectError, match="invalid_limit"):
        repository.prepared_field_effect_decisions(("x",) * 101)
    assert repository.prepared_field_effect_decisions(()) == frozenset()


def test_the_plan_lists_exact_configured_pairs_before_its_limit(
    effects: _EffectEnvironment,
) -> None:
    """Library `books` of connection `primary` holds a prepared change. With
    only `secondary`'s `books` configured, a library of the same name in
    another connection, the change is not listed and takes no place in the
    limit; with `primary`'s it is (#2605)."""
    decision = _owner_choice(effects)
    entries = effects.repository.pending_field_effect_plan_entries
    listed = entries(None, 100, ("books",))
    assert [entry[4] for entry in listed] == [decision.decision_id]
    for per_group, limit in ((None, 1), (1, 1), (None, 100_000)):
        assert entries(per_group, limit, ("books",), (("secondary", "books"),)) == ()
        assert entries(per_group, limit, ("books",), (("primary", "books"),)) == listed
    assert entries(None, 100, ("books",), ()) == ()


@pytest.mark.parametrize("moved", (False, True), ids=("still-prepared", "moved"))
def test_a_plan_file_holds_no_transaction_while_it_sends(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    """Each read of a file has ended before bytes are sent, and a change that
    moved after it was listed is left out and counted (#1336)."""
    from mechanical_librarian.application.write_plan import ProducedStream

    _owner_choice(effects)
    repository = effects.repository
    open_at_emit: list[bool] = []
    emit = ProducedStream._emit

    def recording(stream: ProducedStream, chunk: bytes) -> None:
        open_at_emit.append(repository._connection.in_transaction)
        if moved and len(open_at_emit) == 1:
            # Between the list read and the read of its rows.
            _report_again(effects)
        emit(stream, chunk)

    monkeypatch.setattr(ProducedStream, "_emit", recording)
    stream = _plan_application(repository).activity_write_plan_file(
        "json", lambda: False, {}
    )
    chunks = []
    try:
        while (chunk := stream.next_chunk()) is not None:
            chunks.append(chunk)
    finally:
        stream.close()

    # The head, the chunk of rows unless its one row moved, and the summary.
    assert open_at_emit == [False] * (2 if moved else 3)
    assert not repository._connection.in_transaction
    document = json.loads(b"".join(chunks))
    assert len(document["changes"]) == document["listed"]
    assert {key: document[key] for key in document if key != "changes"} == {
        "changed": int(moved),
        "listed": int(not moved),
        "made_at": 2_000_000_000,
        "total": 1,
        "truncated": False,
        "unreadable": 0,
    }


@pytest.mark.parametrize(
    ("option", "reason"),
    (
        (
            "replace_target:provider_consensus_noise",
            "Title: Use the title sources agree on",
        ),
        ("replace_target:decoration_tidy", "Title: Remove extra text"),
        (
            "replace_target:isbn_creator_supported",
            "Title: Use the title the ISBN and author support",
        ),
    ),
)
def test_an_automatic_title_rule_is_planned_under_a_plain_name(
    option: str, reason: str
) -> None:
    # The write plan names the rule in the owner's words, never by its
    # internal option name (#2250).
    decision = AutomaticDecision.create(
        review_case_id="review_case_" + "a" * 64,
        report_id="report_" + "b" * 64,
        proposal_set_id="proposal_set_" + "c" * 64,
        proposal_id="review_proposal_" + "d" * 64,
        destination="title",
        target_fingerprint="e" * 64,
        outcome="candidate",
        candidate_id="alternative_" + "f" * 64,
        resolved_policy_id="resolved_policy_" + "0" * 64,
        policy_generation=1,
        policy_category="title",
        policy_option=option,
        rule_id="shadow_rule_" + "1" * 64,
        qualification_manifest_sha256=F19A_QUALIFICATION_MANIFEST_SHA256,
        source_outcome_id="shadow_outcome_" + "3" * 64,
        occurred_at=1,
        bundle_id=None,
    )

    assert plan_reason(decision) == reason


def test_an_automatic_decision_is_planned_under_its_policy_setting(
    effects: _EffectEnvironment,
) -> None:
    from tests.support.activity_ledger_reads import _automatic_candidate_decision

    decision = _automatic_candidate_decision(effects)

    assert plan_reason(decision) == (
        f"{policy_setting_label(decision.policy_category)}: "
        f"{policy_option_label(decision.policy_option, decision.policy_category)}"
    )
    assert plan_reason(decision).startswith("Description: ")
    row = _plan_application(effects.repository)._plan_row(decision.to_json())
    assert row is not None
    assert (row.kind, row.reason, row.sources) == (
        "automatic",
        plan_reason(decision),
        ("Hardcover",),
    )


def test_a_cover_decision_names_its_cited_cover_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D4: a cover names its candidate's sources; the current one is Audiobookshelf's."""
    from mechanical_librarian.application.cover_packets import cover_source_reference
    from mechanical_librarian.domain import cover_qualification_policy

    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    with audiobook_cover_environment(
        tmp_path / "cover",
        [(200, 200), (600, 600)],
        measured_record=SYNTHETIC_MEASURED_RECORD,
    ) as state:
        (decision,) = state.decisions
        assert decision.policy_category == "cover_order"
        assert plan_reason(decision).startswith("Cover: ")
        assert state.repo.field_effect_plan_row(decision) == {
            "work": "Ember Tide Protocol",
            "authors": "Corin Halloway",
            "sources": ["Audible"],
        }
        row = _plan_application(state.repo)._plan_row(decision.to_json())
        assert row is not None
        assert (row.kind, row.destination, row.sources) == (
            "automatic",
            "cover",
            ("Audible",),
        )
        # The owner reads words for a cover, never its identity.
        assert inline_row(row)["new"] == "Selected cover"
        # A citation of the current cover is named as Audiobookshelf's record.
        incumbent = next(
            source
            for source in state.report.cover_sources
            if source.kind is CoverSourceKind.ABS
        )
        local = cover_source_reference(state.report.report_id, incumbent.source_id)
        activity = state.repo._field_effect_activity
        assert activity._plan_source_labels(state.report.report_id, (local,)) == [
            "Audiobookshelf record"
        ]
        assert activity._plan_source_labels(
            state.report.report_id, (*decision.citation_ids, local)
        ) == ["Audible", "Audiobookshelf record"]
        # A cover the owner chooses cites its source itself, and names it too.
        proposal = next(
            row for row in state.case.proposals if row["destination"] == "cover"
        )
        replacement = next(
            alternative
            for alternative in proposal["result"]["alternatives"]
            if alternative["assessment"] == "replaces_target"
        )
        chosen = HumanDecision.create(
            state.case,
            proposal_id=proposal["proposal_id"],
            target_fingerprint=state.case.target_fingerprint,
            destination="cover",
            actor="owner",
            outcome="accept",
            selected_value=replacement["value"],
            idempotency_key="owner-cover-0001",
            occurred_at=20,
        )
        assert state.repo.field_effect_plan_row(chosen)["sources"] == ["Audible"]
        assert activity._plan_source_labels(
            state.report.report_id, (incumbent.source_id,)
        ) == ["Audiobookshelf record"]
        assert activity._plan_source_labels(state.report.report_id, ()) == []
        _resolved_with_and_without_reuse(state.repo, [decision])


def _accepted_plan_sources(
    effects: _EffectEnvironment, report: MetadataReport, destination: str
) -> object:
    """The sources a plan row names for the owner's one accepted value."""
    repository = effects.repository
    repository.publish(report, lambda: True)
    proposal_set = evaluate_report(report)
    repository.publish_proposal(proposal_set)
    case_id = json.loads(repository.admit_review_case(proposal_set))["review_case_id"]
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )
    proposal = next(row for row in case.proposals if row["destination"] == destination)
    (chosen,) = (
        alternative
        for alternative in proposal["result"]["alternatives"]
        if alternative["assessment"] != "preserves_target"
    )
    decision = HumanDecision.create(
        case,
        proposal_id=proposal["proposal_id"],
        target_fingerprint=case.target_fingerprint,
        destination=destination,
        actor="owner",
        outcome="accept",
        selected_value=chosen["value"],
        idempotency_key="owner-file-source-0001",
        occurred_at=20,
    )
    return repository.field_effect_plan_row(decision)["sources"]


def test_an_accepted_file_value_names_each_place_it_was_read(
    effects: _EffectEnvironment,
) -> None:
    """A title in the package, on the opening pages and in the folder name
    names all three in the plan (#1797)."""
    claims = tuple(
        LocalClaim.create(
            kind=ClaimKind.TITLE,
            observed="New Title",
            canonical="New Title",
            excerpt="New Title",
            applicability="not_applicable",
            checksum="not_applicable",
            applicability_basis="not_applicable",
            scope=ClaimScope.WORK,
            basis=basis,
            occurrence=occurrence,
        )
        for occurrence, basis in enumerate(
            ("package_metadata", "opening_matter", "path")
        )
    )
    report = _proposal_report(title="Old Title", local_claims=claims)

    assert _accepted_plan_sources(effects, report, "title") == [
        "EPUB metadata",
        "Folder and file name",
        "Opening pages",
    ]


def test_an_accepted_cover_from_inside_the_book_names_the_epub_file(
    effects: _EffectEnvironment,
) -> None:
    """The plan names it as the cover comparison does (#1797)."""
    incumbent = _source(0, b"current", incumbent=True)
    assert incumbent.artifact is not None
    report = _proposal_report(
        fields=_fields(
            cover=TargetField(
                TargetDestination.COVER,
                TargetFieldState.VALUE,
                incumbent.artifact.artifact_id,
            )
        ),
        covers=tuple(
            sorted(
                (incumbent, _source(1, b"embedded", embedded=True)),
                key=lambda source: source.source_id,
            )
        ),
    )

    assert _accepted_plan_sources(effects, report, "cover") == ["EPUB file"]


@pytest.mark.parametrize(
    ("origin", "kind", "reason"),
    (
        ("automatic_policy", "automatic", "Description advice"),
        ("human", "human", "You chose this value"),
    ),
    ids=("automatic", "human"),
)
def test_description_advice_is_planned_naming_no_sources(
    tmp_path: Path,
    origin: str,
    kind: str,
    reason: str,
) -> None:
    """D4: description advice keeps digests only, so it names no sources."""
    from tests.support.description_advice import (
        _prepared,
    )

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    try:
        decision = store.admit(candidate.candidate_id, binding, origin, "a" * 64, 11)
        assert plan_reason(decision) == reason
        assert repository.field_effect_plan_row(decision) == {
            "work": "Real Tigers",
            "authors": "Mick Herron",
            "sources": [],
        }
        row = _plan_application(repository)._plan_row(decision.to_json())
        assert row is not None
        assert (row.kind, row.destination, row.reason, row.sources) == (
            kind,
            "description",
            reason,
            (),
        )
        _resolved_with_and_without_reuse(repository, [decision])
    finally:
        repository.close()


def test_activity_backup_readiness_rechecks_each_exact_database_revision(
    effects: _EffectEnvironment,
) -> None:
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    statements: list[str] = []
    reader._connection.set_trace_callback(statements.append)
    try:
        assert reader.field_effect_backup_ready() is True
        assert reader.field_effect_backup_ready() is True
        assert statements.count("PRAGMA quick_check") == 1

        effects.repository.set_field_effect_paused(True, effects.clock())
        assert reader.field_effect_backup_ready() is True
        assert statements.count("PRAGMA quick_check") == 2

        reader.set_field_effect_paused(False, effects.clock())
        assert reader.field_effect_backup_ready() is True
        assert statements.count("PRAGMA quick_check") == 3
    finally:
        reader._connection.set_trace_callback(None)
        reader.close()


@pytest.mark.parametrize("answer", [True, False])
def test_write_preclaim_asks_the_write_backup_readiness_once(
    effects: _EffectEnvironment, answer: bool
) -> None:
    checks: list[bool] = []

    class Repository:
        def field_effect_write_backup_ready(self) -> bool:
            checks.append(answer)
            return answer

    readiness = DurableBackupReadiness(Repository())
    assert readiness.ready(_plan(effects, suffix="0").plan) is answer
    assert checks == [answer]


def test_fresh_backup_readiness_rejects_corruption_after_a_cached_success(
    effects: _EffectEnvironment,
) -> None:
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    with effects.database_path.open("r+b") as database:
        header = database.read(1)
    try:
        assert reader.field_effect_backup_ready() is True
        with effects.database_path.open("r+b") as database:
            database.write(b"X")
        assert reader.field_effect_backup_ready() is True
        assert reader.field_effect_backup_ready(fresh=True) is False
    finally:
        with effects.database_path.open("r+b") as database:
            database.write(header)
        reader.close()


def test_activity_snapshot_holds_and_releases_one_exact_read_transaction(
    effects: _EffectEnvironment,
) -> None:
    _plan(effects, suffix="5")
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    reader.configure_activity_page_reader()
    statements: list[str] = []
    reader._connection.set_trace_callback(statements.append)

    def projection() -> dict[str, object]:
        assert reader._connection.in_transaction
        summary = reader.field_effect_activity_summary()
        page = reader.field_effect_activity_page(
            search=None,
            event_type="all",
            occurred_after=0,
            page=1,
            page_size=25,
        )
        return {"summary": summary, "page": page}

    def fail_projection() -> dict[str, object]:
        raise RuntimeError("projection failure")

    try:
        result = reader.field_effect_activity_snapshot(projection)
        assert result["summary"]
        assert result["page"]
        assert not reader._connection.in_transaction

        with pytest.raises(RuntimeError, match="projection failure"):
            reader.field_effect_activity_snapshot(fail_projection)
        assert not reader._connection.in_transaction
    finally:
        reader._connection.set_trace_callback(None)
        reader.close()

    assert statements.count("BEGIN") == 2
    assert statements.count("ROLLBACK") == 2


def test_activity_page_cache_invalidates_an_in_place_policy_transition_update(
    effects: _EffectEnvironment,
) -> None:
    builtin = MetadataPolicyProfile.builtin()
    replacement = MetadataPolicyProfile.create(
        "Replacement", dict(builtin.options), dict(builtin.destinations)
    )
    effects.repository.create_metadata_policy_draft(replacement.canonical_json)
    resolution = resolve_policy(replacement, "books")
    effects.repository.activate_metadata_policy(
        replacement.policy_id,
        builtin.policy_id,
        (("books", resolution.resolved_id, resolution.canonical_json),),
        2,
        expected_active_generation=1,
    )
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    query = dict(
        search=None, event_type="policy", occurred_after=0, page=1, page_size=25
    )
    projection_calls = [0]
    projection = reader._field_effect_activity
    original = projection._field_effect_activity_page_uncached

    def counted_projection(**values):
        projection_calls[0] += 1
        return original(**values)

    with patch.object(
        projection, "_field_effect_activity_page_uncached", counted_projection
    ):
        try:
            first = reader.field_effect_activity_page(**query)
            assert {
                key: value.to_json()
                for key, value in first.pop("validated_reports").items()
            } == first["report_documents"]
            assert reader.field_effect_activity_page(**query) == first
            effects.repository._connection.execute(
                "UPDATE metadata_policy_transitions SET updated_at=updated_at+1"
            )
            effects.repository._connection.commit()
            refreshed = reader.field_effect_activity_page(**query)
        finally:
            reader.close()

    assert projection_calls == [2]
    assert refreshed != first


def test_activity_page_cache_revalidates_an_in_place_malformed_event(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="2")
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    query = dict(search=None, event_type="all", occurred_after=0, page=1, page_size=25)
    try:
        assert reader.field_effect_activity_page(**query)["events"]
        effects.repository._connection.execute(
            "DROP TRIGGER field_effect_events_no_update"
        )
        effects.repository._connection.execute(
            "UPDATE field_effect_events SET document=? WHERE plan_id=? AND sequence=1",
            ("{not-json", operation.plan.plan_id),
        )
        effects.repository._connection.commit()
        with pytest.raises(FieldEffectError, match="^persistence$"):
            reader.field_effect_activity_page(**query)
    finally:
        reader.close()


def test_activity_page_fails_closed_for_corrupt_or_oversized_durable_rows(
    effects: _EffectEnvironment,
) -> None:
    plan = _plan(effects, suffix="c")
    effects.repository._connection.execute(
        "INSERT INTO field_effect_events(event_id,plan_id,sequence,kind,occurred_at,document) VALUES(?,?,?,?,?,?)",
        ("effect_event_" + "c" * 64, plan.plan.plan_id, 2, "verified", 2, "{not-json"),
    )
    effects.repository._connection.commit()
    with pytest.raises(FieldEffectError, match="^persistence$"):
        effects.repository.field_effect_activity_page(
            search=None,
            event_type="all",
            occurred_after=0,
            page=1,
            page_size=25,
        )


def test_activity_page_fails_closed_for_oversized_durable_row(
    effects: _EffectEnvironment,
) -> None:
    plan = _plan(effects, suffix="d")
    effects.repository._connection.execute("PRAGMA ignore_check_constraints=ON")
    effects.repository._connection.execute(
        "INSERT INTO field_effect_events(event_id,plan_id,sequence,kind,occurred_at,document) VALUES(?,?,?,?,?,?)",
        (
            "effect_event_" + "d" * 64,
            plan.plan.plan_id,
            2,
            "verified",
            2,
            "{" + '"x":"' + "x" * 2_097_153 + '"}',
        ),
    )
    effects.repository._connection.execute("PRAGMA ignore_check_constraints=OFF")
    effects.repository._connection.commit()
    with pytest.raises(FieldEffectError, match="^persistence$"):
        effects.repository.field_effect_activity_page(
            search=None,
            event_type="all",
            occurred_after=0,
            page=1,
            page_size=25,
        )


def test_activity_page_rolls_back_for_deeply_nested_selected_json(
    effects: _EffectEnvironment,
) -> None:
    plan = _plan(effects, suffix="2")
    nested = "[" * 10_000 + "0" + "]" * 10_000
    effects.repository._connection.execute(
        "INSERT INTO field_effect_events(event_id,plan_id,sequence,kind,occurred_at,document) VALUES(?,?,?,?,?,?)",
        ("effect_event_" + "2" * 64, plan.plan.plan_id, 2, "verified", 2, nested),
    )
    effects.repository._connection.commit()

    with pytest.raises(FieldEffectError, match="^persistence$"):
        effects.repository.field_effect_activity_page(
            search=None,
            event_type="all",
            occurred_after=0,
            page=1,
            page_size=25,
        )
    assert not effects.repository._connection.in_transaction


def test_activity_summary_reads_no_legacy_events_or_report_documents(
    effects: _EffectEnvironment,
) -> None:
    _plan(effects, suffix="e")
    statements: list[str] = []
    effects.repository._connection.set_trace_callback(statements.append)
    try:
        summary = effects.repository.field_effect_activity_summary()
    finally:
        effects.repository._connection.set_trace_callback(None)

    assert summary["events"] == []
    assert summary["report_documents"] == {}
    sql = "\n".join(statements).casefold()
    assert "from field_effect_events event" not in sql
    assert "from metadata_reports where report_id" not in sql


def test_activity_page_ignores_a_corrupt_later_current_report_for_field_event(
    effects: _EffectEnvironment,
) -> None:
    report = metadata_report("Readable work", "5", "6", item_id="book-1")
    effects.repository.publish(report, lambda: True)
    _plan(effects, suffix="f")
    effects.repository._connection.execute("PRAGMA ignore_check_constraints=ON")
    effects.repository._connection.execute("DROP TRIGGER metadata_reports_no_update")
    effects.repository._connection.execute(
        "UPDATE metadata_reports SET document_digest=? WHERE report_id=?",
        ("0" * 64, report.report_id),
    )
    effects.repository._connection.execute("PRAGMA ignore_check_constraints=OFF")
    effects.repository._connection.commit()

    page = effects.repository.field_effect_activity_page(
        search=None,
        event_type="all",
        occurred_after=0,
        page=1,
        page_size=25,
    )
    assert any(event["destination"] == "title" for event in page["events"])
    assert not effects.repository._connection.in_transaction


def test_activity_page_does_not_substitute_a_later_report_for_current_waiting(
    effects: _EffectEnvironment,
) -> None:
    report = metadata_report("Readable work", "7", "8", item_id="book-1")
    effects.repository.publish(report, lambda: True)
    _plan(effects, suffix="3")
    oversized = "{" + '"x":"' + "x" * 2_097_153 + '"}'
    effects.repository._connection.execute("PRAGMA ignore_check_constraints=ON")
    effects.repository._connection.execute("DROP TRIGGER metadata_reports_no_update")
    effects.repository._connection.execute(
        "UPDATE metadata_reports SET document=?,document_digest=? WHERE report_id=?",
        (oversized, hashlib.sha256(oversized.encode()).hexdigest(), report.report_id),
    )
    effects.repository._connection.execute("PRAGMA ignore_check_constraints=OFF")
    effects.repository._connection.commit()

    page = effects.repository.field_effect_activity_page(
        search=None,
        event_type="all",
        occurred_after=2_000_000,
        page=1,
        page_size=25,
    )
    assert page["current_waiting"]["work_label"] == "Recorded work"
    assert not effects.repository._connection.in_transaction


def test_activity_page_rejects_an_earlier_valid_field_event_that_disagrees_with_columns(
    effects: _EffectEnvironment,
) -> None:
    plan = _plan(effects, suffix="1")
    assert effects.service.apply(plan.plan.plan_id).state == "verified"
    row = effects.repository._connection.execute(
        "SELECT event_id,document FROM field_effect_events WHERE plan_id=? AND sequence=1",
        (plan.plan.plan_id,),
    ).fetchone()
    raw = json.loads(row[1])
    raw["destination"] = "authors"
    effects.repository._connection.execute("PRAGMA recursive_triggers=OFF")
    effects.repository._connection.execute("DROP TRIGGER field_effect_events_no_update")
    effects.repository._connection.execute(
        "UPDATE field_effect_events SET document=? WHERE event_id=?",
        (json.dumps(raw, separators=(",", ":"), sort_keys=True), row[0]),
    )
    effects.repository._connection.commit()

    with pytest.raises(FieldEffectError, match="^persistence$"):
        effects.repository.field_effect_activity_page(
            search=None,
            event_type="all",
            occurred_after=0,
            page=1,
            page_size=25,
        )


def test_activity_rejects_a_canonical_event_with_other_operation_authority(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="7")
    effects.service.apply(operation.plan.plan_id)
    rows = effects.repository._connection.execute(
        "SELECT event_id,document FROM field_effect_events WHERE plan_id=? "
        "ORDER BY sequence",
        (operation.plan.plan_id,),
    ).fetchall()
    original_event_id, original_document = rows[0]
    latest_event_id = rows[-1][0]
    corrupted = json.loads(original_document)
    corrupted["decision_id"] = "human_decision_" + "f" * 64
    corrupted.pop("event_id")
    replacement_event_id = (
        "effect_event_"
        + hashlib.sha256(
            json.dumps(corrupted, separators=(",", ":"), sort_keys=True).encode()
        ).hexdigest()
    )
    replacement_document = json.dumps(
        {**corrupted, "event_id": replacement_event_id},
        separators=(",", ":"),
        sort_keys=True,
    )
    effects.repository._connection.execute("DROP TRIGGER field_effect_events_no_update")
    effects.repository._connection.execute(
        "UPDATE field_effect_events SET event_id=?,document=? WHERE event_id=?",
        (replacement_event_id, replacement_document, original_event_id),
    )
    effects.repository._connection.commit()

    with pytest.raises(FieldEffectError, match="^invalid_event$"):
        effects.repository.field_effect_event_documents(operation.plan.plan_id)
    with pytest.raises(FieldEffectError, match="^persistence$"):
        effects.repository.field_effect_activity_page(
            search=None,
            event_type="all",
            occurred_after=0,
            page=1,
            page_size=25,
        )
    with pytest.raises(FieldEffectError, match="^persistence$"):
        effects.repository.field_effect_activity_transitions(latest_event_id)


@pytest.mark.parametrize(
    "failure", (FieldEffectError("invalid_event"), sqlite3.OperationalError("locked"))
)
def test_activity_transitions_rolls_back_canonical_reader_failures(
    effects: _EffectEnvironment,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
) -> None:
    operation = _plan(effects, suffix="8")

    def fail(_: str) -> tuple[str, ...]:
        raise failure

    monkeypatch.setattr(
        effects.repository._field_effect_activity, "_field_effect_event_documents", fail
    )
    event_id = effects.repository._connection.execute(
        "SELECT event_id FROM field_effect_events WHERE plan_id=?",
        (operation.plan.plan_id,),
    ).fetchone()[0]
    with pytest.raises(FieldEffectError, match="^persistence$"):
        effects.repository.field_effect_activity_transitions(event_id)
    assert not effects.repository._connection.in_transaction


def test_activity_transitions_nested_read_scope_keeps_its_outer_transaction(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="9")
    event_id = effects.repository._connection.execute(
        "SELECT event_id FROM field_effect_events WHERE plan_id=?",
        (operation.plan.plan_id,),
    ).fetchone()[0]
    outer = effects.repository._field_effect_activity._transaction("outer")
    outer.begin()
    try:
        assert ["planned"] == [
            event["state"]
            for event in effects.repository.field_effect_activity_transitions(event_id)
        ]
        assert effects.repository._connection.in_transaction
    finally:
        outer.rollback()


def test_activity_transitions_hold_one_snapshot_across_a_lifecycle_append(
    effects: _EffectEnvironment,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    operation = _plan(effects, suffix="a")
    event_id = effects.repository._connection.execute(
        "SELECT event_id FROM field_effect_events WHERE plan_id=?",
        (operation.plan.plan_id,),
    ).fetchone()[0]
    reader = effects.repository._field_effects
    original = reader.get_field_effect
    writer_started = threading.Event()
    writer_finished = threading.Event()
    writer_failures: list[Exception] = []

    def event_document(
        current: FieldEffectOperation, kind: str, sequence: int
    ) -> tuple[str, str]:
        event = {
            "attempt": current.attempt,
            "decision_id": current.plan.authority.decision_id,
            "desired_value": current.plan.desired_value,
            "destination": current.plan.destination,
            "failure": current.failure,
            "kind": kind,
            "occurred_at": current.updated_at,
            "origin": current.plan.authority.origin,
            "plan_id": current.plan.plan_id,
            "pre_value": current.plan.pre_value,
            "schema_version": "field-effect-event-v1",
            "sequence": sequence,
            "state": kind,
        }
        event_id = (
            "effect_event_"
            + hashlib.sha256(
                json.dumps(event, separators=(",", ":"), sort_keys=True).encode()
            ).hexdigest()
        )
        return event_id, json.dumps(
            {**event, "event_id": event_id}, separators=(",", ":"), sort_keys=True
        )

    claimed = operation.transition(
        "claimed", at=operation.updated_at + 1, claim_token="a" * 64
    )
    applying = claimed.transition("applying", at=claimed.updated_at + 1)
    verified = applying.transition("verified", at=applying.updated_at + 1)

    def append_lifecycle() -> None:
        connection = sqlite3.connect(effects.database_path, isolation_level=None)
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("BEGIN IMMEDIATE")
            writer_started.set()
            connection.execute(
                "UPDATE field_effects SET state=?,attempt=?,updated_at=?,document=? WHERE plan_id=?",
                (
                    verified.state,
                    verified.attempt,
                    verified.updated_at,
                    json.dumps(
                        verified.to_data(), separators=(",", ":"), sort_keys=True
                    ),
                    verified.plan.plan_id,
                ),
            )
            for sequence, current in enumerate((claimed, applying, verified), 2):
                next_event_id, document = event_document(
                    current, current.state, sequence
                )
                connection.execute(
                    "INSERT INTO field_effect_events(event_id,plan_id,sequence,kind,occurred_at,document) VALUES(?,?,?,?,?,?)",
                    (
                        next_event_id,
                        current.plan.plan_id,
                        sequence,
                        current.state,
                        current.updated_at,
                        document,
                    ),
                )
            connection.commit()
        except Exception as error:  # noqa: BLE001 - test worker preserves its failure
            writer_failures.append(error)
        finally:
            connection.close()
            writer_finished.set()

    writer = threading.Thread(target=append_lifecycle)

    def interleave(plan_id: str) -> FieldEffectOperation:
        persisted = original(plan_id)
        writer.start()
        assert writer_started.wait(1)
        return persisted

    monkeypatch.setattr(reader, "get_field_effect", interleave)
    transitions = effects.repository.field_effect_activity_transitions(event_id)
    monkeypatch.setattr(reader, "get_field_effect", original)
    writer.join(5)
    assert not writer.is_alive()
    assert writer_finished.is_set()
    assert writer_failures == []
    assert [(1, "planned")] == [
        (event["sequence"], event["state"]) for event in transitions
    ]
    assert ["planned", "claimed", "applying", "verified"] == [
        json.loads(document)["state"]
        for document in effects.repository.field_effect_event_documents(
            operation.plan.plan_id
        )
    ]


def test_unused_continuous_consent_survives_exact_schema_validation(
    effects: _EffectEnvironment,
) -> None:
    consent = effects.repository.grant_field_effect_consents(
        "primary", ("books",), ("title",), 1
    )[0]
    effects.repository.close()

    effects.repository = open_repository(effects.database_path, cross_thread=True)

    assert consent == effects.repository.current_field_effect_consent(
        "primary", "books", "title"
    )


def test_matrix_consent_rolls_back_on_second_library_policy_failure(
    effects: _EffectEnvironment,
) -> None:
    original = effects.repository.grant_field_effect_consents(
        "primary",
        ("books",),
        ("title", "subtitle"),
        0,
    )
    repository_type = type(effects.repository)
    with patch.object(
        repository_type,
        "current_resolved_policy_id",
        side_effect=("a" * 64, MetadataReportError("policy")),
    ):
        with pytest.raises(FieldEffectError, match="persistence"):
            effects.repository.grant_field_effect_consent_matrix(
                "primary",
                (("books", ("title",)), ("other", ("subtitle",))),
                1,
            )
    assert effects.repository._connection.execute(
        "SELECT count(*) FROM field_effect_consents WHERE current=1"
    ).fetchone() == (2,)
    assert all(
        effects.repository.field_effect_consent_is_current(consent)
        for consent in original
    )
    assert not effects.repository._connection.in_transaction


def test_matrix_consent_replaces_prior_library_destination_set(
    effects: _EffectEnvironment,
) -> None:
    original = effects.repository.grant_field_effect_consents(
        "primary",
        ("books",),
        ("title", "subtitle"),
        1,
    )

    current = effects.repository.grant_field_effect_consent_matrix(
        "primary",
        (("books", ("title",)),),
        2,
    )

    assert tuple(value.destination for value in current) == ("title",)
    assert effects.repository.field_effect_consent_is_current(current[0])
    assert not effects.repository.field_effect_consent_is_current(original[1])
    with pytest.raises(FieldEffectError, match="consent"):
        effects.repository.current_field_effect_consent("primary", "books", "subtitle")


def test_stale_success_does_not_clear_newer_capability_suspension(
    effects: _EffectEnvironment,
) -> None:
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="title",
        reason="field_unavailable",
        changed_at=10,
    )
    effects.repository.clear_field_effect_capability_suspension(
        scope="destination",
        connection="primary",
        destination="title",
        reason="field_unavailable",
        observed_at=9,
    )
    assert (
        effects.repository.field_effect_capability_suspension("primary", "title")
        == "field_unavailable"
    )
    effects.repository.clear_field_effect_capability_suspension(
        scope="destination",
        connection="primary",
        destination="title",
        reason="field_unavailable",
        observed_at=10,
    )
    assert (
        effects.repository.field_effect_capability_suspension("primary", "title")
        == "field_unavailable"
    )
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="title",
        reason="unexpected_effect_behavior",
        changed_at=11,
    )
    effects.repository.clear_field_effect_capability_suspension(
        scope="destination",
        connection="primary",
        destination="title",
        reason="field_unavailable",
        observed_at=12,
    )
    assert (
        effects.repository.field_effect_capability_suspension("primary", "title")
        == "unexpected_effect_behavior"
    )
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="title",
        reason="insufficient_permission",
        changed_at=12,
    )
    assert (
        effects.repository.field_effect_capability_suspension("primary", "title")
        == "unexpected_effect_behavior"
    )


def test_manual_hold_requires_explicit_return_and_later_human_wins(
    effects: _EffectEnvironment,
) -> None:
    from tests.support.activity_ledger_reads import _automatic_candidate_decision

    automatic = _automatic_candidate_decision(effects)
    case_id = automatic.review_case_id
    case = ReviewCase.create_from_data(
        json.loads(effects.repository.get_review_case(case_id))["case"]
    )
    proposal = next(
        value
        for value in case.proposals
        if value["proposal_id"] == automatic.proposal_id
    )
    selected = next(
        value
        for value in proposal["result"]["alternatives"]
        if value["alternative_id"] == automatic.candidate_id
    )["value"]
    human = HumanDecision.create(
        case,
        proposal_id=proposal["proposal_id"],
        target_fingerprint=case.target_fingerprint,
        destination=proposal["destination"],
        actor="owner",
        outcome="accept",
        selected_value=selected,
        idempotency_key="manual-hold-human-0001",
        occurred_at=10,
    )
    consent = effects.repository.grant_field_effect_consents(
        "primary", ("ebooks",), (proposal["destination"],), 9
    )[0]
    authority = EffectAuthority(
        automatic.decision_id,
        automatic.review_case_id,
        automatic.target_fingerprint,
        "persisted_review_case",
        "automatic_policy",
        "candidate",
        automatic.resolved_policy_id,
        automatic.qualification_manifest_sha256,
    )
    plan = FieldEffectPlan.create(
        connection="primary",
        library="ebooks",
        work_id="item-1",
        destination=proposal["destination"],
        pre_value=None,
        desired_value=selected["value"],
        target_fingerprint=case.target_fingerprint,
        target_version="version-before-manual",
        dependency_digests=(DEPENDENCY,),
        authority=authority,
        consent=consent,
        capability_digest=CAPABILITY,
        created_at=9,
    )
    automatic_operation = FieldEffectOperation(plan, updated_at=9)
    effects.repository.record_field_effect(automatic_operation)
    effects.repository.record_human_decision(human)
    human_activity = effects.repository.field_effect_activity_page(
        search=None,
        event_type="review",
        occurred_after=0,
        page=1,
        page_size=25,
    )
    assert any(event["state"] == "accept" for event in human_activity["events"])
    human_row = effects.repository._connection.execute(
        "SELECT event_id,document FROM human_decision_events WHERE decision_id=?",
        (human.decision_id,),
    ).fetchone()
    corrupt_human = json.loads(human_row[1])
    corrupt_human["outcome"] = "keep_current"
    effects.repository._connection.execute(
        "DROP TRIGGER human_decision_events_no_update"
    )
    effects.repository._connection.execute(
        "UPDATE human_decision_events SET document=? WHERE event_id=?",
        (
            json.dumps(corrupt_human, separators=(",", ":"), sort_keys=True),
            human_row[0],
        ),
    )
    effects.repository._connection.commit()
    with pytest.raises(FieldEffectError, match="^persistence$"):
        effects.repository.field_effect_activity_page(
            search=None,
            event_type="all",
            occurred_after=0,
            page=1,
            page_size=25,
        )
    effects.repository._connection.execute(
        "UPDATE human_decision_events SET document=? WHERE event_id=?",
        (human_row[1], human_row[0]),
    )
    effects.repository._connection.execute(
        "CREATE TRIGGER human_decision_events_no_update BEFORE UPDATE ON human_decision_events BEGIN SELECT RAISE(ABORT, 'human decision events are append-only'); END"
    )
    consideration_id = "cover_consideration_" + "7" * 64
    consideration_document = json.dumps(
        {
            "consideration_id": consideration_id,
            "report_id": case.report_id,
            "report_document_digest": effects.repository._connection.execute(
                "SELECT document_digest FROM metadata_reports WHERE report_id=?",
                (case.report_id,),
            ).fetchone()[0],
            "replay_digest": "8" * 64,
            "review_case_id": case.review_case_id,
            "schema_version": COVER_CONSIDERATION_SCHEMA,
            "supersedes_id": None,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    effects.repository._connection.execute(
        "INSERT INTO cover_considerations(consideration_id,review_case_id,report_id,replay_digest,document_digest,supersedes_id,occurred_at,document,currentness_document) VALUES(?,?,?,?,?,?,?,?,'null')",
        (
            consideration_id,
            case.review_case_id,
            case.report_id,
            "8" * 64,
            hashlib.sha256(consideration_document.encode()).hexdigest(),
            None,
            11,
            consideration_document,
        ),
    )
    cover_document = json.dumps(
        {
            "consideration_id": consideration_id,
            "decision_id": None,
            "kind": "automatic_prepared",
            "occurred_at": 11,
            "review_case_id": case.review_case_id,
            "schema_version": "cover-consideration-event-v1",
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    wrong_cover_event_id = "cover_consideration_event_" + "9" * 64
    effects.repository._connection.execute(
        "INSERT INTO cover_consideration_events(event_id,consideration_id,review_case_id,kind,decision_id,occurred_at,document) VALUES(?,?,?,?,?,?,?)",
        (
            wrong_cover_event_id,
            consideration_id,
            case.review_case_id,
            "automatic_prepared",
            None,
            11,
            cover_document,
        ),
    )
    effects.repository._connection.commit()
    with pytest.raises(FieldEffectError, match="^persistence$"):
        effects.repository.field_effect_activity_page(
            search=None,
            event_type="all",
            occurred_after=0,
            page=1,
            page_size=25,
        )
    effects.repository._connection.execute(
        "DROP TRIGGER cover_consideration_events_no_delete"
    )
    effects.repository._connection.execute(
        "DROP TRIGGER cover_considerations_no_delete"
    )
    effects.repository._connection.execute(
        "DELETE FROM cover_consideration_events WHERE event_id=?",
        (wrong_cover_event_id,),
    )
    effects.repository._connection.execute(
        "DELETE FROM cover_considerations WHERE consideration_id=?",
        (consideration_id,),
    )
    effects.repository._connection.execute(
        "CREATE TRIGGER cover_considerations_no_delete BEFORE DELETE ON cover_considerations BEGIN SELECT RAISE(ABORT, 'cover considerations are append-only'); END"
    )
    effects.repository._connection.execute(
        "CREATE TRIGGER cover_consideration_events_no_delete BEFORE DELETE ON cover_consideration_events BEGIN SELECT RAISE(ABORT, 'cover consideration events are append-only'); END"
    )
    effects.repository._connection.commit()
    stale_hold_token = hold_token(effects.repository, case_id, proposal["destination"])
    assert stale_hold_token is not None
    assert stale_hold_token is not None
    return_scan = effects.repository.request_review_scan(
        "primary", "ebooks", "library-ebooks", "a" * 64, 10
    )
    effects.repository._connection.execute(
        "UPDATE review_preparation_scans SET state='completed_with_failures',"
        "refresh_count=3,updated_at=11 WHERE scan_id=?",
        (return_scan.scan_id,),
    )
    effects.repository._connection.commit()
    # Resume is offered on the description only while Automatic description
    # advice is on (C2b-13).
    advice = effects.repository._description_advice
    advice.bind_settings(
        advice.current_settings().model_copy(update={"automatic_application": True})
    )
    assert effects.repository.request_owner_field_resume(
        case_id,
        proposal["destination"],
        stale_hold_token,
        return_scan.scan_id,
        11,
        11,
    )
    item_id, request_id = effects.repository._connection.execute(
        "SELECT item_id,open_resume_id FROM owner_field_answers WHERE destination=?",
        (proposal["destination"],),
    ).fetchone()
    expected_pending = (
        (
            "primary",
            "ebooks",
            item_id,
            proposal["destination"],
            request_id,
            return_scan.scan_id,
            11,
        ),
    )
    assert effects.repository.pending_owner_field_resumes(100) == expected_pending
    requeued = effects.repository.review_pipeline_progress("primary", "ebooks")
    assert requeued is not None
    assert requeued.state == "queued"
    refresh_count = effects.repository._connection.execute(
        "SELECT refresh_count FROM review_preparation_scans WHERE scan_id=?",
        (return_scan.scan_id,),
    ).fetchone()
    assert refresh_count == (0,)
    effects.repository.close()
    effects.repository = open_repository(
        effects.database_path, create=False, cross_thread=True
    )
    assert effects.repository.pending_owner_field_resumes(100) == expected_pending

    assert effects.repository.get_field_effect(plan.plan_id).state == "superseded"
    assert hold_context(effects.repository, case_id, proposal["destination"]) == (
        "primary",
        "ebooks",
    )
    assert len(effects.repository.pending_field_effect_decision_documents(10)) == 1
    assert complete_resume(effects.repository, request_id, 12)
    assert hold_context(effects.repository, case_id, proposal["destination"]) is None
    pending = effects.repository.pending_field_effect_decision_documents(10)
    assert len(pending) == 1
    assert automatic.decision_id in pending[0]

    returned = effects.repository.record_field_effect(automatic_operation)
    assert returned.state == "planned"
    assert effects.repository.get_field_effect(plan.plan_id).state == "planned"
    assert tuple(
        json.loads(value)["kind"]
        for value in effects.repository.field_effect_event_documents(plan.plan_id)
    ) == ("planned", "superseded", "planned")

    release_old_scan = threading.Event()
    old_scan_waiting = threading.Event()
    stale_release_result = []

    def complete_old_scan() -> None:
        old_scan_waiting.set()
        assert release_old_scan.wait(2)
        stale_release_result.append(complete_resume(effects.repository, request_id, 13))

    old_scan = threading.Thread(target=complete_old_scan)
    old_scan.start()
    assert old_scan_waiting.wait(1)

    later_human = HumanDecision.create(
        case,
        proposal_id=proposal["proposal_id"],
        target_fingerprint=case.target_fingerprint,
        destination=proposal["destination"],
        actor="owner",
        outcome="accept",
        selected_value=selected,
        idempotency_key="manual-hold-human-0002",
        occurred_at=13,
    )
    effects.repository.record_human_decision(later_human)
    assert effects.repository.get_field_effect(plan.plan_id).state == "superseded"
    assert hold_context(effects.repository, case_id, proposal["destination"]) == (
        "primary",
        "ebooks",
    )
    current_hold_token = hold_token(
        effects.repository, case_id, proposal["destination"]
    )
    assert current_hold_token is not None
    assert stale_hold_token != current_hold_token
    release_old_scan.set()
    old_scan.join(2)
    assert not old_scan.is_alive()
    assert stale_release_result == [False]
    effects.repository.close()
    effects.repository = open_repository(
        effects.database_path, create=False, cross_thread=True
    )
    assert (
        hold_token(effects.repository, case_id, proposal["destination"])
        == current_hold_token
    )
    assert hold_context(effects.repository, case_id, proposal["destination"]) == (
        "primary",
        "ebooks",
    )

    replacement = metadata_report(
        "Replacement title", "3", "4", item_id="item-1", library="ebooks"
    )
    effects.repository.publish(replacement, lambda: True)
    current_policy = effects.repository.current_resolved_metadata_policy("ebooks")
    assert current_policy is not None
    replacement_proposal = evaluate_report(
        replacement,
        current_policy.resolved_id,
        human_review_destinations(current_policy),
    )
    effects.repository.publish_proposal(replacement_proposal)
    effects.repository.admit_review_case(replacement_proposal)
    assert effects.repository.pending_field_effect_decision_documents(10) == ()


class _PlanWriteWatch:
    """Forward every repository call while watching the one write plan() owns."""

    def __init__(self, repository: object) -> None:
        self._repository = repository
        self.recorded: list[object] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._repository, name)

    def record_field_effect(self, operation: Any) -> Any:
        self.recorded.append(operation)
        return self._repository.record_field_effect(operation)


class _RaisingAuthority:
    """An authority resolver whose whole behaviour is one chosen failure."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def resolve(self, decision: Any) -> Any:
        raise self.error

    def current(self, authority: Any) -> bool:
        return True


class _RaisingConsent:
    """A consent resolver whose whole behaviour is one chosen failure."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def resolve(self, *, connection: str, library: str, destination: str) -> Any:
        raise self.error

    def current(self, consent: Any) -> bool:
        return True


def _faulted_repository(
    effects: _EffectEnvironment, name: str
) -> SQLiteMetadataReportRepository:
    """Open, then close, a repository in a directory of its very own.

    The private binding owns an exclusive `flock` on the database's parent
    directory (`adapters/persistence/binding.py`), so a second independent
    repository beside the fixture's own is refused on Linux. Give every extra
    handle its own owner-only directory so its root authority can be admitted
    independently.
    """
    root = Path(effects.temporary.name) / name
    root.mkdir()
    os.chmod(root, 0o700)
    repository = open_repository(root / "faulted.sqlite")
    repository.close()
    return repository


def _plan_title(effects: _EffectEnvironment, source: HumanDecision) -> object:
    return effects.service.plan(
        source,
        connection="primary",
        library="books",
        work_id="book-1",
        destination="title",
        pre_value="old",
        desired_value=envelope("title", "new"),
        target_fingerprint="d" * 64,
        target_version="version-1",
        dependency_digests=(DEPENDENCY,),
        capability_digest=CAPABILITY,
    )


def test_plan_reports_an_authority_storage_fault_and_keeps_a_real_refusal(
    effects: _EffectEnvironment,
) -> None:
    source = decision("title", envelope("title", "new"), "a")
    _authorize(effects, source)
    watch = _PlanWriteWatch(effects.repository)
    effects.service._repository = watch

    fault = FieldEffectError("persistence")
    effects.service._authority = _RaisingAuthority(fault)
    with pytest.raises(GuardedApplicationError) as storage:
        _plan_title(effects, source)

    refusal = KeyError(source.decision_id)
    effects.service._authority = _RaisingAuthority(refusal)
    with pytest.raises(GuardedApplicationError) as unresolved:
        _plan_title(effects, source)

    # The repository named the fault, so the fault's own code reaches the
    # caller; an undeclared failure is all the seam said, so it keeps the
    # refusal code it has today. Neither records a plan row, and both chain.
    assert storage.value.code == "persistence"
    assert storage.value.__cause__ is fault
    assert unresolved.value.code == "decision_value"
    assert unresolved.value.__cause__ is refusal
    assert watch.recorded == []


def test_plan_reports_a_consent_storage_fault_and_keeps_both_real_refusals(
    effects: _EffectEnvironment,
) -> None:
    source = decision("title", envelope("title", "new"), "a")
    _authorize(effects, source)
    watch = _PlanWriteWatch(effects.repository)
    effects.service._repository = watch
    resolver = effects.service._consent

    fault = FieldEffectError("persistence")
    effects.service._consent = _RaisingConsent(fault)
    with pytest.raises(GuardedApplicationError) as storage:
        _plan_title(effects, source)

    withdrawn = FieldEffectError("consent")
    effects.service._consent = _RaisingConsent(withdrawn)
    with pytest.raises(GuardedApplicationError) as unresolvable:
        _plan_title(effects, source)

    unnamed = RuntimeError("the seam did not say")
    effects.service._consent = _RaisingConsent(unnamed)
    with pytest.raises(GuardedApplicationError) as undeclared:
        _plan_title(effects, source)

    effects.service._consent = resolver
    granted = effects.consent.allowed[("primary", "books", "title", "apply_field")]
    effects.consent.revoked.add(granted.consent_id)
    with pytest.raises(GuardedApplicationError) as revoked:
        _plan_title(effects, source)

    assert storage.value.code == "persistence"
    assert storage.value.__cause__ is fault
    assert unresolvable.value.code == "consent"
    assert unresolvable.value.__cause__ is withdrawn
    # An exception nobody named cannot claim `consent`: that code is a 409
    # asserting the recorded state refuses, and this is the one case where the
    # recorded state was never read. It names the seam that could not answer.
    assert undeclared.value.code == "consent_unavailable"
    assert undeclared.value.__cause__ is unnamed
    # A resolved-but-revoked consent is the refusal this method raises itself,
    # which is why it carries no cause: only the relabelling handler chains.
    assert revoked.value.code == "consent"
    assert revoked.value.__cause__ is None
    assert watch.recorded == []


@pytest.mark.parametrize("seam", ("_authority", "_consent"))
def test_plan_reports_a_closed_resolver_database_as_a_storage_fault(
    effects: _EffectEnvironment, seam: str
) -> None:
    source = decision("title", envelope("title", "new"), "a")
    _authorize(effects, source)
    watch = _PlanWriteWatch(effects.repository)
    effects.service._repository = watch
    faulted = _faulted_repository(effects, f"closed{seam}")
    resolvers = {
        "_authority": PersistedFieldEffectAuthority,
        "_consent": PersistedEffectConsent,
    }
    setattr(effects.service, seam, resolvers[seam](faulted))

    with pytest.raises(GuardedApplicationError) as raised:
        _plan_title(effects, source)

    # End to end over both shipped adapters: a closed database is an sqlite
    # fault, the adapter calls it persistence, and plan() no longer overwrites
    # that with a refusal the owner never made.
    assert raised.value.code == "persistence"
    cause = raised.value.__cause__
    assert isinstance(cause, FieldEffectError) and cause.code == "persistence"
    assert isinstance(cause.__cause__, sqlite3.Error)
    assert watch.recorded == []


@pytest.mark.parametrize("seam", ("_authority", "_consent"))
def test_apply_maps_a_faulted_currentness_database_instead_of_escaping(
    effects: _EffectEnvironment, seam: str
) -> None:
    operation = _plan(effects, suffix="9")
    root = Path(effects.temporary.name)
    password = root / f"currentness{seam}.hash"
    password.write_text(PasswordHasher().hash("correct horse"), encoding="utf-8")
    os.chmod(password, 0o600)
    app = create_transport_test_app(
        effects.repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin="https://review.test",
            owner_password_hash_file=str(password),
            session_lifetime_seconds=600,
        ),
        clock=effects.clock,
        field_application=effects.service,
    )
    faulted = _faulted_repository(effects, f"currentness{seam}")
    resolvers = {
        "_authority": PersistedFieldEffectAuthority,
        "_consent": PersistedEffectConsent,
    }
    setattr(effects.service, seam, resolvers[seam](faulted))

    with TestClient(app, base_url="https://review.test") as client:
        login = client.post(
            "/api/v1/session/login",
            json={"password": "correct horse"},
            headers={"Origin": "https://review.test"},
        )
        assert login.status_code == 200
        response = client.post(
            f"/api/v1/field-effects/{operation.plan.plan_id}/apply",
            headers={
                "Origin": "https://review.test",
                "X-CSRF-Token": login.json()["csrf_token"],
                "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
            },
        )

    # `current()` answers a bool, so any sqlite fault behind it used to leave
    # the seam as a bare error that no boundary handler names -- a 500 where a
    # mapped refusal belongs. It now arrives as `persistence` and routes to
    # 503, and the plan is untouched either way.
    assert response.status_code == 503, response.text
    assert response.json()["error"] == {"code": "persistence"}
    assert effects.service.status(operation.plan.plan_id).state == "planned"
    assert effects.target.read(operation.plan).value == operation.plan.pre_value


def test_plan_reports_a_persisted_binding_mismatch_as_a_binding_refusal(
    effects: _EffectEnvironment,
) -> None:
    source = decision("title", envelope("title", "new"), "a")
    watch = _PlanWriteWatch(effects.repository)
    effects.service._repository = watch
    effects.service._authority = PersistedFieldEffectAuthority(effects.repository)

    with pytest.raises(GuardedApplicationError) as raised:
        _plan_title(effects, source)

    # A decision the store cannot bind is a refusal the store already named, so
    # `authority_binding` carries through rather than being retitled
    # `decision_value`. It is the same code plan() raises itself for the same
    # species of mismatch, and it is intended, not drift: an unresolved binding
    # and a mismatched one now read alike, and neither reads as an outage.
    assert raised.value.code == "authority_binding"
    cause = raised.value.__cause__
    assert isinstance(cause, FieldEffectError) and cause.code == "authority_binding"
    assert watch.recorded == []


def test_startup_recovery_attempts_every_plan_and_reports_every_failure(
    effects: _EffectEnvironment,
) -> None:
    attempted: list[str] = []
    failing = {"plan-b", "plan-c"}

    class _PendingPlans:
        def __getattr__(self, name: str) -> Any:
            return getattr(effects.repository, name)

        def pending_field_effect_plan_ids(self, limit: int) -> tuple[str, ...]:
            return ("plan-a", "plan-b", "plan-c")

    def apply(plan_id: str) -> None:
        attempted.append(plan_id)
        if plan_id in failing:
            raise GuardedApplicationError(plan_id)

    effects.service._repository = _PendingPlans()
    with patch.object(effects.service, "apply", apply):
        with pytest.raises(ExceptionGroup) as group:
            effects.service.recover_startup()
        # Two plans failed and a third sat behind them; before, only the first
        # failure was reported and the plans after it were never attempted.
        assert attempted == ["plan-a", "plan-b", "plan-c"]
        assert [getattr(error, "code", None) for error in group.value.exceptions] == [
            "plan-b",
            "plan-c",
        ]

        attempted.clear()
        failing.difference_update({"plan-c"})
        with pytest.raises(GuardedApplicationError) as single:
            effects.service.recover_startup()
        # One failure is still raised alone, the shape `recover_pending` uses.
        assert single.value.code == "plan-b"
        assert attempted == ["plan-a", "plan-b", "plan-c"]

        attempted.clear()
        failing.clear()
        assert effects.service.recover_startup() == (3, 0, 0)


def test_every_supported_shape_plans_and_no_ops_do_not_mutate(
    effects: _EffectEnvironment,
) -> None:
    values = {
        "title": "x",
        "subtitle": "x",
        "authors": ["A"],
        "series": [{"name": "S", "sequence": "2.5"}],
        "genres": ["G"],
        "publishedYear": "2026",
        "publishedDate": "2026-01-02",
        "publisher": "P",
        "description": "D",
        "isbn": "1",
        "asin": "A",
        "language": "en",
        "narrators": ["N"],
        "explicit": True,
        "tags": ["T"],
        "cover": "cover_" + "a" * 64,
    }
    assert SUPPORTED_DESTINATIONS == set(values)
    # Every supported shape reaches the ordinary guarded plan constructor.
    assert "narrators" in SUPPORTED_DESTINATIONS
    for index, (destination, desired) in enumerate(values.items()):
        suffix = format(index + 1, "x")[-1]
        selected = envelope(destination, desired)
        source = decision(destination, selected, suffix)
        _authorize(effects, source, work_id=f"book-{index}")
        result = effects.service.plan(
            source,
            connection="primary",
            library="books",
            work_id=f"book-{index}",
            destination=destination,
            pre_value=None,
            desired_value=selected,
            target_fingerprint="d" * 64,
            target_version="version-1",
            dependency_digests=(DEPENDENCY,),
            capability_digest=CAPABILITY,
        )
        assert result.plan.destination == destination  # type: ignore[union-attr]  # reason: `plan` returns `None` only when the desired value matches the current one, which is not this case; a `None` here still fails the test loudly.
    same = decision("title", envelope("title", "same"), "f")
    _authorize(effects, same, work_id="same-book")
    assert (
        effects.service.plan(
            same,
            connection="primary",
            library="books",
            work_id="same-book",
            destination="title",
            pre_value="same",
            desired_value=envelope("title", "same"),
            target_fingerprint="d" * 64,
            target_version="version-1",
            dependency_digests=(DEPENDENCY,),
            capability_digest=CAPABILITY,
        )
        is None
    )


@pytest.mark.parametrize(
    "guard", (None, "backup", "target", "readback", "consent", "authority")
)
@pytest.mark.parametrize(
    "destination",
    (
        "title",
        "isbn",
        "audiobook_title",
        "file_stated_isbn",
        "file_page_isbn",
        "malformed_isbn",
    ),
)
def test_isbn_uses_persisted_guarded_effect_authority(
    effects: _EffectEnvironment,
    guard: str | None,
    destination: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.support.audiobook_reports import publish_audiobook_preview
    from tests.support.proposal_evidence import _image_unavailable_isbn_report

    audiobook_title = destination == "audiobook_title"
    current: str | None = None
    if audiobook_title:
        from mechanical_librarian.domain.metadata_report import (
            TargetDestination,
            TargetField,
            TargetFieldState,
        )
        from tests.support.audiobook_reports import asserted_asin_report

        destination = "title"
        report = asserted_asin_report(provider_duration="58200.000")
        report = MetadataReport.create(
            target=replace(
                report.target,
                fields=tuple(
                    TargetField(
                        field.destination,
                        TargetFieldState.VALUE,
                        "Ember Tide Protocol (Unabridged)",
                    )
                    if field.destination is TargetDestination.TITLE
                    else field
                    for field in report.target.fields
                ),
            ),
            file=report.file,
            local_claims=report.local_claims,
            local_reasons=report.local_reasons,
            providers=report.providers,
            audio=report.audio,
        )
        case_id, _ = publish_audiobook_preview(
            effects.repository, report, ("title_layout",)
        )
        effects.repository.persist_shadow_outcome(case_id, 4)
    elif destination == "isbn":
        case_id, _ = publish_audiobook_preview(
            effects.repository,
            _image_unavailable_isbn_report(),
            ("isbn_form",),
            selected_options={"isbn_form": "prefer_isbn13"},
        )
        effects.repository.persist_shadow_outcome(case_id, 4)
    elif destination in {"file_stated_isbn", "file_page_isbn", "malformed_isbn"}:
        # A file-stated ISBN is written through the same guarded path and the
        # unchanged write authority (#2253). Its replacement of a current ISBN
        # that is not valid is too, once its own record exists, over the
        # stored text as the pre-value (#2429).
        from mechanical_librarian.domain import rich_metadata_qualification
        from tests.support.proposal_evidence import file_stated_isbn_report

        case = "page" if destination == "file_page_isbn" else "source"
        if destination == "malformed_isbn":
            monkeypatch.setattr(
                rich_metadata_qualification,
                "MALFORMED_ISBN_REPLACEMENT_QUALIFICATION_SHA256",
                "8" * 64,
            )
            current = "12345"
        destination = "isbn"
        case_id, _ = publish_audiobook_preview(
            effects.repository,
            file_stated_isbn_report(case, current=current),
            ("isbn_form",),
            selected_options={"isbn_form": "prefer_isbn13"},
        )
        effects.repository.persist_shadow_outcome(case_id, 4)
    else:
        from tests.support.evidence_led_titles import (
            isbn_title_report,
            publish_title_case,
        )

        publish_title_case(effects.repository, isbn_title_report())
    document = effects.repository._connection.execute(
        "SELECT document FROM automatic_decisions WHERE destination=?", (destination,)
    ).fetchone()[0]
    decision = AutomaticDecision.from_json(document)
    authority = PersistedFieldEffectAuthority(effects.repository)
    snapshot = authority.resolve(decision)
    if current is not None:
        assert current == snapshot.pre_value
    service = effects.persisted_service(effects.repository, effects.target, authority)
    with pytest.raises(GuardedApplicationError, match="consent"):
        service.plan(
            decision,
            connection=snapshot.connection,
            library=snapshot.library,
            work_id=snapshot.work_id,
            destination=destination,
            pre_value=snapshot.pre_value,
            desired_value=snapshot.decision_value,
            target_fingerprint=snapshot.target_fingerprint,
            target_version=snapshot.target_version,
            dependency_digests=snapshot.dependency_digests,
            capability_digest=CAPABILITY,
        )
    assert not effects.target._values
    effects.repository.grant_field_effect_consents(
        snapshot.connection, (snapshot.library,), (destination,), 5
    )
    service = effects.persisted_service(effects.repository, effects.target, authority)
    result = service.plan(
        decision,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination=destination,
        pre_value=snapshot.pre_value,
        desired_value=snapshot.decision_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest=CAPABILITY,
    )
    assert result is not None
    assert result.plan.authority.origin == "automatic_policy"
    effects.target.seed(result.plan)
    if guard == "backup":
        effects.backup.ready_value = False
    elif guard == "target":
        effects.target.drift(result.plan, "9780140328721")
    elif guard == "readback":
        effects.target.fail_read_after_apply_for.add(result.plan.plan_id)
    elif guard == "consent":
        effects.repository.revoke_field_effect_consent(
            result.plan.consent.consent_id, effects.clock()
        )
    elif guard == "authority":
        effects.repository.revoke_field_effect_authority(
            decision.decision_id, effects.clock()
        )
    before = dict(effects.target._values)
    applied = service.apply(result.plan.plan_id)
    if guard in {"consent", "authority"}:
        assert (applied.state, applied.failure) == (
            "superseded",
            "consent_revoked" if guard == "consent" else "authority_superseded",
        )
        assert effects.target._values == before
        return
    if guard in {"backup", "target"}:
        assert (applied.state, applied.failure) == (
            "stale",
            "target_changed" if guard == "target" else guard,
        )
        assert effects.target._values == before
        return
    if guard == "readback":
        assert (applied.state, applied.failure) == ("reconciling", "target_failure")
        assert effects.target._values != before
        return
    assert applied.state == "verified"
    assert service.apply(result.plan.plan_id).state == "verified"
    changed = {
        key for key, value in effects.target._values.items() if before.get(key) != value
    }
    assert changed == {
        (snapshot.connection, snapshot.library, snapshot.work_id, destination)
    }
    assert effects.target._values[next(iter(changed))] == (
        "Ember Tide Protocol"
        if audiobook_title
        else "9780306406157"
        if destination == "isbn"
        else "Example Title"
    )


def test_an_activated_audiobook_tranche_plans_through_the_same_guarded_path(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An F46 decision reaches the planner exactly as an ebook's does.

    ADR-0071 already extends guarded application to book-media destinations,
    and an `AutomaticDecision` carries no `application` marker, so activating a
    tranche is a widening of write authority under that existing envelope
    rather than a new path. Consent, plan and effect are unchanged (#967).
    """
    identity = audiobook_decision_qualification.F46_ASIN_IDENTITY
    category, option = identity.split(":", 1)
    record = "7" * 64
    monkeypatch.setattr(
        audiobook_decision_qualification,
        "F46_PASSING_AUTOMATIC_OPTIONS",
        frozenset({identity}),
    )
    monkeypatch.setattr(
        audiobook_decision_qualification, "F46_QUALIFICATION_MANIFEST_SHA256", record
    )
    automatic = AutomaticDecision.create(
        review_case_id="review_case_" + "a" * 64,
        report_id="report_" + "b" * 64,
        proposal_set_id="proposal_set_" + "c" * 64,
        proposal_id="review_proposal_" + "d" * 64,
        target_fingerprint="e" * 64,
        destination="asin",
        outcome="candidate",
        candidate_id="alternative_" + "f" * 64,
        resolved_policy_id="resolved_policy_" + "0" * 64,
        policy_generation=1,
        rule_id="shadow_rule_" + "1" * 64,
        policy_category=category,
        policy_option=option,
        qualification_manifest_sha256=record,
        source_outcome_id="shadow_outcome_" + "3" * 64,
        bundle_id=None,
        occurred_at=1,
    )
    effects.authority.automatic_values[automatic.decision_id] = envelope(
        "asin", "B0SYNE7P1K"
    )
    _authorize(effects, automatic, work_id="recording-1")
    result = effects.service.plan(
        automatic,
        connection="primary",
        library="books",
        work_id="recording-1",
        destination="asin",
        pre_value=None,
        desired_value=envelope("asin", "B0SYNE7P1K"),
        target_fingerprint="e" * 64,
        target_version="version-1",
        dependency_digests=(DEPENDENCY,),
        capability_digest=CAPABILITY,
    )
    assert result is not None
    assert result.plan.authority.origin == "automatic_policy"
    effects.target.seed(result.plan)
    assert effects.service.apply(result.plan.plan_id).state == "verified"


def test_effect_modules_cannot_construct_audiobookshelf_or_media_writes(
    effects: _EffectEnvironment,
) -> None:
    roots = [
        Path("src/mechanical_librarian/domain/field_effect.py"),
        Path("src/mechanical_librarian/application/field_effects.py"),
        Path("src/mechanical_librarian/adapters/field_effect_fakes.py"),
    ]
    joined = "\n".join(path.read_text(encoding="utf-8") for path in roots)
    assert "audiobookshelf" not in joined.lower()
    assert "media_write" not in joined.lower()
    keep = decision("title", None, "e")
    object.__setattr__(keep, "outcome", "keep_current")
    assert (
        effects.service.plan(
            keep,
            connection="primary",
            library="books",
            work_id="keep-book",
            destination="title",
            pre_value="old",
            desired_value="new",
            target_fingerprint="d" * 64,
            target_version="version-1",
            dependency_digests=(DEPENDENCY,),
            capability_digest=CAPABILITY,
        )
        is None
    )


def test_verified_sibling_survives_failure_and_restart(
    effects: _EffectEnvironment,
) -> None:
    first = _plan(effects, suffix="1")
    second = _plan(effects, destination="subtitle", suffix="2")
    assert effects.service.apply(first.plan.plan_id).state == "verified"
    effects.target.fail_next = True
    assert effects.service.apply(second.plan.plan_id).state == "retryable"
    effects.repository.close()
    effects.repository = open_repository(
        Path(effects.temporary.name) / "effects.sqlite", create=False, cross_thread=True
    )
    effects.service._repository = effects.repository
    assert effects.service.status(first.plan.plan_id).state == "verified"
    assert effects.service.apply(second.plan.plan_id).state == "verified"


def test_plan_retry_ignores_nonidentity_creation_time(
    effects: _EffectEnvironment,
) -> None:
    original = _plan(effects, suffix="9")
    plan = original.plan
    retried_plan = FieldEffectPlan.create(
        connection=plan.connection,
        library=plan.library,
        work_id=plan.work_id,
        destination=plan.destination,
        pre_value=plan.pre_value,
        desired_value=plan.desired_value,
        target_fingerprint=plan.target_fingerprint,
        target_version=plan.target_version,
        dependency_digests=plan.dependency_digests,
        authority=plan.authority,
        consent=plan.consent,
        capability_digest=plan.capability_digest,
        created_at=plan.created_at + 100,
    )
    assert retried_plan.plan_id == plan.plan_id
    assert retried_plan.created_at != plan.created_at
    reopened = effects.repository.record_field_effect(
        FieldEffectOperation(retried_plan, updated_at=retried_plan.created_at)
    )
    assert reopened == original
    assert effects.repository._connection.execute(
        "SELECT COUNT(*) FROM field_effect_events WHERE plan_id=?",
        (plan.plan_id,),
    ).fetchone() == (1,)


def test_record_rejects_every_noninitial_operation_without_audit_rows(
    effects: _EffectEnvironment,
) -> None:
    source = _plan(effects, suffix="8").plan
    plan = FieldEffectPlan.create(
        connection=source.connection,
        library=source.library,
        work_id="unrecorded-book",
        destination=source.destination,
        pre_value=source.pre_value,
        desired_value=source.desired_value,
        target_fingerprint=source.target_fingerprint,
        target_version=source.target_version,
        dependency_digests=source.dependency_digests,
        authority=source.authority,
        consent=source.consent,
        capability_digest=source.capability_digest,
        created_at=source.created_at + 1,
    )
    initial = FieldEffectOperation(plan, updated_at=plan.created_at)
    invalid = (
        replace(initial, state="claimed", attempt=1, claim_token="a" * 64),
        replace(initial, attempt=1),
        replace(initial, failure="target_failure"),
        replace(initial, claim_token="b" * 64),
        replace(initial, updated_at=plan.created_at + 1),
    )
    for operation in invalid:
        with pytest.raises(FieldEffectError, match="invalid_initial_operation"):
            effects.repository.record_field_effect(operation)
        assert effects.repository._connection.execute(
            "SELECT COUNT(*) FROM field_effects WHERE plan_id=?",
            (plan.plan_id,),
        ).fetchone() == (0,)
        assert effects.repository._connection.execute(
            "SELECT COUNT(*) FROM field_effect_events WHERE plan_id=?",
            (plan.plan_id,),
        ).fetchone() == (0,)


def test_fake_target_serializes_compare_and_write_for_direct_callers(
    effects: _EffectEnvironment,
) -> None:
    first = _plan(effects, suffix="7").plan
    second = FieldEffectPlan.create(
        connection=first.connection,
        library=first.library,
        work_id=first.work_id,
        destination=first.destination,
        pre_value=first.pre_value,
        desired_value="competing-value",
        target_fingerprint=first.target_fingerprint,
        target_version=first.target_version,
        dependency_digests=first.dependency_digests,
        authority=first.authority,
        consent=first.consent,
        capability_digest=first.capability_digest,
        created_at=first.created_at,
    )
    entered = threading.Event()
    release = threading.Event()
    second_done = threading.Event()
    outcomes: dict[str, object] = {}

    def hold_first(_: FieldEffectPlan) -> None:
        entered.set()
        if not release.wait(2):
            raise RuntimeError("test release timeout")

    effects.target.before_apply = hold_first
    first_thread = threading.Thread(
        target=lambda: outcomes.setdefault("first", effects.target.apply(first))
    )

    def apply_second() -> None:
        outcomes["second"] = effects.target.apply(second)
        second_done.set()

    second_thread = threading.Thread(target=apply_second)
    first_thread.start()
    assert entered.wait(1)
    second_thread.start()
    assert not second_done.wait(0.1)
    release.set()
    first_thread.join(2)
    second_thread.join(2)
    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert outcomes["first"].outcome == "accepted"
    assert outcomes["second"].outcome == "conflict"


def test_a_cover_chosen_under_another_book_matching_level_closes_as_matching_changed(
    effects: _EffectEnvironment,
) -> None:
    """A level change closes a cover effect bound to the old level (#1355)."""
    cover = _plan(effects, "cover", None, "cover_" + "4" * 64, "a")
    title = _plan(effects, destination="subtitle", suffix="b")
    effects.dependencies.current_value = False
    effects.dependencies.matching_changed_value = True
    assert effects.service.apply(cover.plan.plan_id).failure == "matching_changed"
    # Only a cover names Book matching; another moved dependency stays unnamed.
    assert effects.service.apply(title.plan.plan_id).failure == "dependency"
    unrelated = _plan(effects, "cover", None, "cover_" + "5" * 64, "c")
    effects.dependencies.matching_changed_value = False
    assert effects.service.apply(unrelated.plan.plan_id).failure == "dependency"


def test_a_reclassified_cover_effect_closes_as_matching_changed_not_authority(
    effects: _EffectEnvironment,
) -> None:
    """Reclassifying under another level retires the old consideration's
    authority too; the effect still says Book matching changed (Codex r5, 2)."""
    cover = _plan(effects, "cover", None, "cover_" + "6" * 64, "d")
    effects.authority.revoked.add(cover.plan.authority.decision_id)
    effects.dependencies.current_value = False
    effects.dependencies.matching_changed_value = True
    assert effects.service.apply(cover.plan.plan_id).failure == "matching_changed"
    other = _plan(effects, "cover", None, "cover_" + "7" * 64, "e")
    effects.authority.revoked.add(other.plan.authority.decision_id)
    effects.dependencies.matching_changed_value = False
    assert effects.service.apply(other.plan.plan_id).failure == "authority"


@pytest.mark.parametrize(
    "withdrawn",
    ("dependency", "authority", "after_claim"),
    ids=("dependency", "authority", "after_claim"),
)
@pytest.mark.parametrize("destination", ("title", "cover"), ids=("title", "cover"))
def test_a_withdrawn_choice_sends_nothing_and_says_why_at_each_guard(
    effects: _EffectEnvironment, destination: str, withdrawn: str
) -> None:
    """The last guard runs once the plan is claimed. Only a cover, asked with
    the evidence its own plan was chosen on, names Book matching (#1355)."""
    operation = (
        _plan(effects, "cover", None, "cover_" + "4" * 64)
        if destination == "cover"
        else _plan(effects)
    )
    plan = operation.plan

    def withdraw(_: FieldEffectPlan) -> None:
        effects.authority.revoked.add(plan.authority.decision_id)

    if withdrawn == "dependency":
        effects.dependencies.current_value = False
    elif withdrawn == "authority":
        withdraw(plan)
    else:
        effects.claim_hook.callback = withdraw
    sent: list[object] = []
    effects.target.before_apply = sent.append
    with patch.object(
        effects.dependencies,
        "matching_changed",
        lambda digests: digests == (DEPENDENCY,),
    ):
        result = effects.service.apply(plan.plan_id)
    unnamed = "dependency" if withdrawn == "dependency" else "authority"
    assert (result.state, result.failure) == (
        "stale",
        "matching_changed" if destination == "cover" else unnamed,
    )
    assert sent == []


def test_preclaim_failures_are_field_local_and_pause_is_atomic(
    effects: _EffectEnvironment,
) -> None:
    stale = _plan(effects, suffix="3")
    ready = _plan(effects, destination="subtitle", suffix="4")
    effects.dependencies.current_value = False
    assert effects.service.apply(stale.plan.plan_id).failure == "dependency"
    effects.dependencies.current_value = True
    effects.service.set_paused(True)
    with pytest.raises(GuardedApplicationError):
        effects.service.apply(ready.plan.plan_id)
    assert effects.service.status(ready.plan.plan_id).state == "planned"
    effects.service.set_paused(False)
    assert effects.service.apply(ready.plan.plan_id).state == "verified"


def test_capability_failures_persist_the_smallest_scope_and_close_claim_races(
    effects: _EffectEnvironment,
) -> None:
    title = _plan(effects, suffix="1")
    subtitle = _plan(effects, destination="subtitle", suffix="2")
    effects.capabilities.category = "field_unavailable"
    assert effects.service.apply(title.plan.plan_id).failure == "capability"
    assert (
        effects.repository.field_effect_capability_suspension("primary", "title")
        == "field_unavailable"
    )
    effects.capabilities.category = "allowed"
    assert effects.service.apply(subtitle.plan.plan_id).state == "verified"

    authors = _plan(
        effects, destination="authors", pre=["old"], desired=["new"], suffix="3"
    )
    effects.capabilities.category = "connection_unavailable"
    assert effects.service.apply(authors.plan.plan_id).failure == "connection"
    effects.capabilities.category = "allowed"
    genres = _plan(
        effects, destination="genres", pre=["old"], desired=["new"], suffix="4"
    )
    # A lost connection is the one suspension a fresh allowed observation
    # clears, so the next plan proceeds instead of inheriting it (#1382).
    assert effects.service.apply(genres.plan.plan_id).state == "verified"
    assert (
        effects.repository.field_effect_capability_suspension("primary", "genres")
        is None
    )


def test_atomic_claim_and_unexpected_effect_behavior_honor_durable_suspension(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="5")
    effects.claim_hook.callback = lambda _: (
        effects.repository.suspend_field_effect_capability(
            scope="destination",
            connection="primary",
            destination="title",
            reason="field_unavailable",
            changed_at=effects.clock(),
        )
    )
    with pytest.raises(GuardedApplicationError):
        effects.service.apply(operation.plan.plan_id)
    assert effects.service.status(operation.plan.plan_id).state == "planned"

    other = _plan(effects, destination="subtitle", suffix="6")
    effects.target.ambiguous_next = "pre"
    effects.target.suspension_scope_next = "destination"
    effects.service.apply(other.plan.plan_id)
    assert (
        effects.repository.field_effect_capability_suspension("primary", "subtitle")
        == "unexpected_effect_behavior"
    )


def test_an_unexpected_answer_holds_its_field_and_its_plans_wait_unsent(
    effects: _EffectEnvironment,
) -> None:
    """A held field's plans wait unclaimed until the hold lifts (#2188)."""
    held = _plan(effects, suffix="e")
    other = _plan(effects, destination="subtitle", suffix="f")
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="title",
        reason="unexpected_effect_behavior",
        changed_at=effects.clock(),
    )
    recorded_at = effects.clock.value

    def ready() -> object:
        return effects.repository.field_effect_activity_data(50)["counts"]

    # Activity never presents a held plan as about to write (#1568).
    assert ready() == {"planned": 1}
    assert effects.repository.field_effect_deferred(held.plan.plan_id)
    assert not effects.repository.field_effect_deferred(other.plan.plan_id)
    assert effects.repository.next_field_effect_plan_id(None) == (
        other.plan.plan_id,
        "books",
    )
    with pytest.raises(GuardedApplicationError, match="deferred"):
        effects.service.apply(held.plan.plan_id)
    assert effects.service.status(held.plan.plan_id).state == "planned"
    # A later answer of another kind never replaces the hold, and a lift
    # takes only a hold last renewed before its bound.
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="title",
        reason="field_unavailable",
        changed_at=effects.clock(),
    )
    first_hold = recorded_at + FIELD_HOLD_FIRST_SECONDS
    assert effects.repository.lift_field_effect_holds(first_hold) == 0
    assert (
        effects.repository.field_effect_capability_suspension("primary", "title")
        == "unexpected_effect_behavior"
    )
    assert effects.repository.lift_field_effect_holds(first_hold + 1) == 1
    assert (
        effects.repository.field_effect_capability_suspension("primary", "title")
        is None
    )
    assert not effects.repository.field_effect_deferred(held.plan.plan_id)
    assert ready() == {"planned": 2}
    assert effects.service.apply(held.plan.plan_id).state == "verified"
    with pytest.raises(FieldEffectError, match="invalid_suspension"):
        effects.repository.lift_field_effect_holds(-1)


def test_an_unexpected_answer_to_the_pre_read_leaves_the_plan_waiting(
    effects: _EffectEnvironment,
) -> None:
    """Nothing was sent, so the plan waits behind its field's hold rather
    than staling, and is sent once the hold lifts (#2188)."""
    operation = _plan(effects, suffix="a")
    effects.target.unavailable_scope_next = "destination"
    effects.target.unavailable_reason_next = "unexpected_effect_behavior"
    waiting = effects.service.apply(operation.plan.plan_id)
    assert (waiting.state, waiting.failure, waiting.attempt) == ("planned", None, 0)
    assert effects.repository.field_effect_deferred(operation.plan.plan_id)
    assert _hold_steps(effects) == [("primary", "title", 1, 0)]
    assert (
        effects.repository.lift_field_effect_holds(
            effects.clock.value + FIELD_HOLD_FIRST_SECONDS + 1
        )
        == 1
    )
    assert effects.service.apply(operation.plan.plan_id).state == "verified"
    assert _hold_steps(effects) == [("primary", "title", 1, 1)]


def _hold_steps(effects: _EffectEnvironment) -> list[tuple[str, str, int, int]]:
    return effects.repository._connection.execute(
        "SELECT connection_name,destination,step,written FROM field_effect_hold_steps "
        "ORDER BY connection_name,destination"
    ).fetchall()


def test_each_further_hold_on_a_field_lasts_twice_as_long_up_to_a_day(
    effects: _EffectEnvironment,
) -> None:
    """A field's holds go 1, 2, 4, 8, 16 hours, then a day each, and a
    verified write to the field starts the next one at an hour (#2188)."""

    def hold(destination: str = "title") -> None:
        effects.repository.suspend_field_effect_capability(
            scope="destination",
            connection="primary",
            destination=destination,
            reason="unexpected_effect_behavior",
            changed_at=effects.clock.value,
        )

    def held() -> bool:
        return (
            effects.repository.field_effect_capability_suspension("primary", "title")
            == "unexpected_effect_behavior"
        )

    for hours in (1, 2, 4, 8, 16, 24, 24, 24):
        hold()
        # An answer while the field is still held renews the hold at its own
        # step; it never takes the next one.
        effects.clock.value += 60
        hold()
        lasts = effects.clock.value + hours * 3_600
        assert effects.repository.lift_field_effect_holds(lasts) == 0
        assert held()
        assert effects.repository.lift_field_effect_holds(lasts + 1) == 1
        assert not held()
        effects.clock.value = lasts + 1
    assert _hold_steps(effects) == [("primary", "title", FIELD_HOLD_LAST_STEP, 0)]
    # Another field keeps its own steps.
    hold("subtitle")
    assert _hold_steps(effects) == [
        ("primary", "subtitle", 1, 0),
        ("primary", "title", FIELD_HOLD_LAST_STEP, 0),
    ]
    # A verified write to the field starts its next hold at the first step.
    operation = _plan(effects, suffix="9")
    assert effects.service.apply(operation.plan.plan_id).state == "verified"
    assert _hold_steps(effects) == [
        ("primary", "subtitle", 1, 0),
        ("primary", "title", FIELD_HOLD_LAST_STEP, 1),
    ]
    effects.clock.value += 1
    hold()
    assert _hold_steps(effects)[1] == ("primary", "title", 1, 0)
    lasts = effects.clock.value + FIELD_HOLD_FIRST_SECONDS
    assert effects.repository.lift_field_effect_holds(lasts) == 1  # the subtitle's
    assert held()
    assert effects.repository.lift_field_effect_holds(lasts + 1) == 1
    assert not held()
    with pytest.raises(FieldEffectError, match="invalid_suspension"):
        field_hold_seconds(FIELD_HOLD_LAST_STEP + 1)


def test_a_hold_recorded_before_steps_counts_as_the_first(
    effects: _EffectEnvironment,
) -> None:
    """A hold an earlier build left has no step: it lifts after an hour and
    the field's next hold lasts two (#2188)."""
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="title",
        reason="unexpected_effect_behavior",
        changed_at=effects.clock.value,
    )
    effects.repository._connection.execute("DELETE FROM field_effect_hold_steps")
    lasts = effects.clock.value + FIELD_HOLD_FIRST_SECONDS
    assert effects.repository.lift_field_effect_holds(lasts) == 0
    assert effects.repository.lift_field_effect_holds(lasts + 1) == 1
    assert _hold_steps(effects) == [("primary", "title", 1, 0)]
    effects.clock.value = lasts + 1
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="title",
        reason="unexpected_effect_behavior",
        changed_at=effects.clock.value,
    )
    assert _hold_steps(effects) == [("primary", "title", 2, 0)]


def test_a_write_verified_while_its_hold_runs_keeps_that_hold_and_resets_the_next(
    effects: _EffectEnvironment,
) -> None:
    """An unexpected answer to a write that landed holds the field at its
    step; the read-back that verifies it leaves that hold its length and
    starts the next one at an hour (#2188)."""

    def hold() -> None:
        effects.repository.suspend_field_effect_capability(
            scope="destination",
            connection="primary",
            destination="title",
            reason="unexpected_effect_behavior",
            changed_at=effects.clock.value,
        )

    def held() -> bool:
        return (
            effects.repository.field_effect_capability_suspension("primary", "title")
            == "unexpected_effect_behavior"
        )

    for hours in (1, 2):
        hold()
        effects.clock.value += hours * 3_600 + 1
        assert effects.repository.lift_field_effect_holds(effects.clock.value) == 1
    operation = _plan(effects, suffix="b")
    effects.target.ambiguous_next = "desired"
    effects.target.suspension_scope_next = "destination"
    assert effects.service.apply(operation.plan.plan_id).state == "verified"
    assert held()
    assert _hold_steps(effects) == [("primary", "title", 3, 1)]
    (recorded_at,) = effects.repository._connection.execute(
        "SELECT updated_at FROM field_effect_suspensions WHERE destination='title'"
    ).fetchone()
    four_hours = recorded_at + 4 * 3_600
    assert (
        effects.repository.lift_field_effect_holds(
            recorded_at + FIELD_HOLD_FIRST_SECONDS + 1
        )
        == 0
    )
    assert effects.repository.lift_field_effect_holds(four_hours) == 0
    assert held()
    assert effects.repository.lift_field_effect_holds(four_hours + 1) == 1
    assert _hold_steps(effects) == [("primary", "title", 3, 1)]
    effects.clock.value = four_hours + 1
    hold()
    assert _hold_steps(effects) == [("primary", "title", 1, 0)]
    lasts = effects.clock.value + FIELD_HOLD_FIRST_SECONDS
    assert effects.repository.lift_field_effect_holds(lasts) == 0
    assert effects.repository.lift_field_effect_holds(lasts + 1) == 1


def test_a_write_verified_while_an_earlier_builds_hold_runs_resets_the_next(
    effects: _EffectEnvironment,
) -> None:
    """A hold with no step that outlives a verified write still lifts after
    an hour, and the field's next hold lasts an hour, not two (#2188)."""
    operation = _plan(effects, suffix="c")
    effects.target.ambiguous_next = "desired"
    effects.target.suspension_scope_next = "destination"
    assert effects.service.apply(operation.plan.plan_id).state == "verified"
    # Seen as an earlier build left it: the hold runs with no step.
    effects.repository._connection.execute("DELETE FROM field_effect_hold_steps")
    # The write is verified again, with the earlier build's hold running.
    verified = effects.repository.get_field_effect(operation.plan.plan_id)
    effects.repository._field_effects._forget_field_hold_steps(verified)
    assert _hold_steps(effects) == [("primary", "title", 1, 1)]
    lasts = effects.clock.value + FIELD_HOLD_FIRST_SECONDS
    assert effects.repository.lift_field_effect_holds(lasts + 1) == 1
    effects.clock.value = lasts + 1
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="title",
        reason="unexpected_effect_behavior",
        changed_at=effects.clock.value,
    )
    assert _hold_steps(effects) == [("primary", "title", 1, 0)]


@pytest.mark.parametrize(
    ("scope", "reason", "state", "failure", "suspension"),
    (
        (
            "connection",
            "connection_unavailable",
            "stale",
            "connection",
            "connection_unavailable",
        ),
        (
            "destination",
            "unexpected_effect_behavior",
            "planned",
            None,
            "unexpected_effect_behavior",
        ),
    ),
)
def test_a_refused_recovery_cover_read_is_recorded_as_the_read_before_the_write(
    effects: _EffectEnvironment,
    scope: Literal["connection", "destination"],
    reason: Literal["connection_unavailable", "unexpected_effect_behavior"],
    state: str,
    failure: str | None,
    suspension: str,
) -> None:
    """The cover read that keeps a restore point sent nothing: an outage is
    waited out and an unexpected answer holds the field (#2188)."""
    cover = _plan(effects, "cover", None, "cover_" + "5" * 64, "e")

    def refuse(_: object) -> bytes:
        raise TargetServiceUnavailable(scope, reason)

    effects.recovery._reader = refuse
    result = effects.service.apply(cover.plan.plan_id)
    assert (result.state, result.failure, result.attempt) == (state, failure, 0)
    assert (
        effects.repository.field_effect_capability_suspension("primary", "cover")
        == suspension
    )
    assert not effects.recovery.exists(cover.plan.plan_id)


class _AffectedCases:
    """The store, naming two cases that each recorded refusal changed."""

    def __init__(self, repository: SQLiteMetadataReportRepository) -> None:
        self._repository = repository

    def __getattr__(self, name: str) -> Any:
        return getattr(self._repository, name)

    def suspend_field_effect_capability(self, **values: Any) -> tuple[str, ...]:
        self._repository.suspend_field_effect_capability(**values)
        return ("case-b", "case-a", "case-b")


@pytest.mark.parametrize(
    ("stage", "outcome"),
    (
        ("capability", ("stale", "capability")),
        ("pre_read", ("planned", None)),
        ("restore_point", ("planned", None)),
        ("send", ("retryable", "target_failure")),
        ("read_back", ("reconciling", "target_failure")),
        ("withdrawn_read_back", ("stale", "restart_readback")),
    ),
    ids=(
        "capability",
        "pre_read",
        "restore_point",
        "send",
        "read_back",
        "withdrawn_read_back",
    ),
)
def test_a_refusal_at_any_stage_names_the_cases_it_changed(
    effects: _EffectEnvironment, stage: str, outcome: tuple[str, str | None]
) -> None:
    """A field held or a permission lost changes other books' cases too: the
    caller, which refreshes their open pages, is told of each one once."""
    operation = (
        _plan(effects, "cover", None, "cover_" + "5" * 64)
        if stage == "restore_point"
        else _plan(effects)
    )
    plan_id = operation.plan.plan_id

    def refuse_read(_: object) -> None:
        effects.target.unavailable_scope_next = "destination"
        effects.target.unavailable_reason_next = "unexpected_effect_behavior"

    def refuse_original(_: object) -> bytes:
        raise TargetServiceUnavailable("destination", "unexpected_effect_behavior")

    if stage == "capability":
        effects.capabilities.category = "insufficient_permission"
    elif stage == "pre_read":
        refuse_read(None)
    elif stage == "restore_point":
        effects.recovery._reader = refuse_original
    elif stage == "send":
        effects.target.before_apply = refuse_read
    elif stage == "read_back":
        effects.target.after_apply = refuse_read
    else:
        effects.repository.claim_field_effect(
            plan_id, "planned", "1" * 64, effects.clock()
        )
        effects.repository.transition_field_effect(
            plan_id, "claimed", "applying", effects.clock()
        )
        effects.repository.revoke_field_effect_authority(
            operation.plan.authority.decision_id, effects.clock()
        )
        effects.target.unavailable_scope_next = "connection"
        effects.capabilities.category = "insufficient_permission"
    effects.service._repository = _AffectedCases(effects.repository)

    affected: set[str] = set()
    result = effects.service.apply(plan_id, affected)

    assert (result.state, result.failure) == outcome
    if stage == "withdrawn_read_back":  # no restart happened here (#2839)
        assert failure_reason(result.failure, result.state) == (
            "The change could not be confirmed, and a later check failed"
        )
    assert affected == {"case-a", "case-b"}
    assert result.affected_review_case_ids == ("case-a", "case-b")


def test_a_cover_whose_original_cannot_be_kept_is_staled_and_never_sent(
    effects: _EffectEnvironment,
) -> None:
    """A cover is replaced only once its restore point is kept: when the copy
    cannot be made, the plan is staled durably and nothing is sent."""
    cover = _plan(effects, "cover", None, "cover_" + "5" * 64, "e")

    def unreadable(_: object) -> bytes:
        raise OSError("synthetic original unreadable")

    effects.recovery._reader = unreadable
    result = effects.service.apply(cover.plan.plan_id)
    assert (result.state, result.failure, result.attempt) == (
        "stale",
        "cover_recovery",
        0,
    )
    assert effects.service.status(cover.plan.plan_id) == result
    assert effects.target.read(cover.plan).value is None
    assert not effects.recovery.exists(cover.plan.plan_id)


def test_final_target_read_persists_typed_connection_unavailability(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="8")
    effects.target.unavailable_scope_next = "connection"
    result = effects.service.apply(operation.plan.plan_id)
    assert (result.state, result.failure) == ("stale", "connection")
    assert (
        effects.repository.field_effect_capability_suspension("primary", "title")
        == "connection_unavailable"
    )


def test_connection_unavailability_alone_waits_for_a_fresh_observation(
    effects: _EffectEnvironment,
) -> None:
    def lose_connection_on_write(_: object) -> None:
        effects.target.unavailable_scope_next = "connection"

    def suspension(destination: str) -> str | None:
        return effects.repository.field_effect_capability_suspension(
            "primary", destination
        )

    lost = _plan(effects, suffix="1")
    effects.target.before_apply = lose_connection_on_write
    retryable = effects.service.apply(lost.plan.plan_id)
    assert (retryable.state, retryable.failure) == ("retryable", "target_failure")
    assert suspension("title") == "connection_unavailable"
    assert effects.service.apply(lost.plan.plan_id).state == "verified"
    assert suspension("title") is None

    held = _plan(effects, destination="publisher", suffix="2")
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="publisher",
        reason="field_unavailable",
        changed_at=effects.clock(),
    )
    with patch.object(
        effects.capabilities, "observe", side_effect=AssertionError("observed")
    ):
        result = effects.service.apply(held.plan.plan_id)
    assert (result.state, result.failure) == ("stale", "capability")

    behind = _plan(
        effects, destination="authors", pre=["old"], desired=["new"], suffix="3"
    )
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="authors",
        reason="insufficient_permission",
        changed_at=effects.clock(),
    )
    effects.repository.suspend_field_effect_capability(
        scope="connection",
        connection="primary",
        destination="authors",
        reason="connection_unavailable",
        changed_at=effects.clock(),
    )
    result = effects.service.apply(behind.plan.plan_id)
    assert (result.state, result.failure) == ("stale", "capability")
    assert suspension("authors") == "insufficient_permission"
    assert suspension("title") is None

    unobserved = _plan(effects, destination="subtitle", suffix="4")
    effects.target.before_apply = lose_connection_on_write
    assert effects.service.apply(unobserved.plan.plan_id).state == "retryable"
    effects.capabilities.category = "connection_unavailable"
    result = effects.service.apply(unobserved.plan.plan_id)
    assert (result.state, result.failure) == ("stale", "connection")
    assert suspension("subtitle") == "connection_unavailable"


def test_same_second_connection_loss_refuses_without_staling_until_observed_later(
    effects: _EffectEnvironment,
) -> None:
    def lose_connection_on_write(_: object) -> None:
        effects.target.unavailable_scope_next = "connection"

    lost = _plan(effects, suffix="1")
    waiting = _plan(effects, destination="subtitle", suffix="2")
    # The production clock has whole-second resolution, and the clear removes
    # only suspensions older than the observation that disproves them.
    frozen = effects.clock.value + 1
    with patch.object(type(effects.clock), "__call__", lambda _self: frozen):
        effects.target.before_apply = lose_connection_on_write
        retryable = effects.service.apply(lost.plan.plan_id)
        assert (retryable.state, retryable.failure) == ("retryable", "target_failure")
        for operation, state in ((lost, "retryable"), (waiting, "planned")):
            with pytest.raises(GuardedApplicationError, match="capability"):
                effects.service.apply(operation.plan.plan_id)
            assert effects.service.status(operation.plan.plan_id).state == state
        assert (
            effects.repository.field_effect_capability_suspension("primary", "title")
            == "connection_unavailable"
        )
    effects.clock.value = frozen
    assert effects.service.apply(lost.plan.plan_id).state == "verified"
    assert effects.service.apply(waiting.plan.plan_id).state == "verified"
    assert (
        effects.repository.field_effect_capability_suspension("primary", "title")
        is None
    )


@pytest.mark.parametrize("guard", ("paused", "consent", None))
def test_recovered_claim_sends_nothing_until_every_guard_passes_again(
    effects: _EffectEnvironment, guard: str | None
) -> None:
    operation = _plan(effects, suffix="1")
    plan_id = operation.plan.plan_id
    effects.repository.claim_field_effect(plan_id, "planned", "1" * 64, effects.clock())
    sent: list[object] = []
    effects.target.before_apply = sent.append
    if guard == "paused":
        effects.service.set_paused(True)
    # Recovery only hands the stranded claim back to the scheduler: it sends
    # nothing and refuses nothing, whatever the guards now say.
    assert effects.service.recover_startup() == (1, 0, 0)
    held = effects.service.status(plan_id)
    assert (held.state, held.failure) == ("retryable", "not_sent")
    assert sent == []
    if guard == "paused":
        with pytest.raises(GuardedApplicationError, match="paused"):
            effects.service.apply(plan_id)
        assert effects.service.status(plan_id).state == "retryable"
        assert sent == []
        return
    if guard == "consent":
        effects.consent.revoked.add(operation.plan.consent.consent_id)
        refused = effects.service.apply(plan_id)
        assert (refused.state, refused.failure) == ("stale", "consent")
        assert sent == []
        assert effects.target.read(operation.plan).value == operation.plan.pre_value
        return
    verified = effects.service.apply(plan_id)
    assert (verified.state, verified.attempt) == ("verified", 2)
    assert len(sent) == 1
    events = [
        json.loads(document)["kind"]
        for document in effects.repository.field_effect_event_documents(plan_id)
    ]
    assert events == [
        "planned",
        "claimed",
        "retryable",
        "claimed",
        "applying",
        "verified",
    ]


def test_verification_and_reconciliation_persist_typed_unexpected_behavior(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="9")

    def fail_verification(_: object) -> None:
        effects.target.unavailable_scope_next = "destination"
        effects.target.unavailable_reason_next = "unexpected_effect_behavior"

    effects.target.after_apply = fail_verification
    result = effects.service.apply(operation.plan.plan_id)
    assert result.state == "reconciling"
    assert (
        effects.repository.field_effect_capability_suspension("primary", "title")
        == "unexpected_effect_behavior"
    )
    effects.target.unavailable_scope_next = "destination"
    effects.target.unavailable_reason_next = "unexpected_effect_behavior"
    assert effects.service.reconcile(operation.plan.plan_id).state == "retryable"


def test_audit_documents_are_the_persisted_gap_free_event_sequence(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="7")
    verified = effects.service.apply(operation.plan.plan_id)
    documents = effects.repository.field_effect_event_documents(operation.plan.plan_id)
    events = [json.loads(document) for document in documents]
    assert [event["sequence"] for event in events] == [1, 2, 3, 4]
    assert [event["kind"] for event in events] == [
        "planned",
        "claimed",
        "applying",
        "verified",
    ]
    assert events[-1]["state"] == verified.state


def test_ambiguous_desired_pre_and_third_reconcile_without_blind_retry(
    effects: _EffectEnvironment,
) -> None:
    desired = _plan(effects, suffix="5")
    effects.target.ambiguous_next = "desired"
    assert effects.service.apply(desired.plan.plan_id).state == "verified"

    pre = _plan(effects, destination="subtitle", suffix="6")
    effects.target.ambiguous_next = "pre"
    assert effects.service.apply(pre.plan.plan_id).state == "retryable"
    assert effects.service.apply(pre.plan.plan_id).state == "verified"

    third = _plan(effects, destination="publisher", suffix="7")
    effects.target.ambiguous_next = "third"
    result = effects.service.apply(third.plan.plan_id)
    assert (result.state, result.failure) == ("stale", "third_value")
    actions = effects.repository._connection.execute(
        "SELECT kind,state FROM field_effect_actions WHERE plan_id=? ORDER BY kind",
        (third.plan.plan_id,),
    ).fetchall()
    assert actions == [
        ("forward_reevaluation", "pending"),
        ("targeted_read", "completed"),
    ]
    effects.reevaluation.fail_next = True
    with pytest.raises(RuntimeError, match="reevaluation failure"):
        effects.service.recover_pending()
    assert effects.repository._connection.execute(
        "SELECT state FROM field_effect_actions WHERE plan_id=? "
        "AND kind='forward_reevaluation'",
        (third.plan.plan_id,),
    ).fetchone() == ("claimed",)
    effects.repository.close()
    effects.repository = open_repository(
        Path(effects.temporary.name) / "effects.sqlite",
        create=False,
        cross_thread=True,
    )
    effects.service._repository = effects.repository
    assert effects.service.recover_pending() == (1, 0)
    assert effects.reevaluation.emitted == [third.plan.plan_id]
    assert effects.repository._connection.execute(
        "SELECT state FROM field_effect_actions WHERE plan_id=? "
        "AND kind='forward_reevaluation'",
        (third.plan.plan_id,),
    ).fetchone() == ("completed",)


def test_target_compare_and_set_rejects_a_race_without_overwrite(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="0")
    effects.target.before_apply = lambda plan: effects.target.drift(plan, "external")
    result = effects.service.apply(operation.plan.plan_id)
    assert (result.state, result.failure) == ("stale", "target_changed")
    assert effects.target.read(operation.plan).value == "external"


def test_planning_rejects_rebound_decision_coordinates_and_missing_consent(
    effects: _EffectEnvironment,
) -> None:
    selected = envelope("title", "new")
    source = decision("title", selected, "f")
    _authorize(effects, source)
    cases = (
        {"destination": "subtitle"},
        {"work_id": "other-work"},
        {"target_fingerprint": "e" * 64},
        {"target_version": "version-2"},
    )
    base = {
        "connection": "primary",
        "library": "books",
        "work_id": "book-1",
        "destination": "title",
        "pre_value": "old",
        "desired_value": selected,
        "target_fingerprint": "d" * 64,
        "target_version": "version-1",
        "dependency_digests": (DEPENDENCY,),
        "capability_digest": CAPABILITY,
    }
    for change in cases:
        with pytest.raises(Exception, match="authority_binding"):
            effects.service.plan(source, **(base | change))
    unconsented = decision("publisher", envelope("publisher", "new"), "0")
    effects.authority.bind(
        unconsented,
        connection="primary",
        library="books",
        work_id="book-1",
        target_version="version-1",
    )
    with pytest.raises(Exception, match="consent"):
        effects.service.plan(
            unconsented,
            connection="primary",
            library="books",
            work_id="book-1",
            destination="publisher",
            pre_value="old",
            desired_value=envelope("publisher", "new"),
            target_fingerprint="d" * 64,
            target_version="version-1",
            dependency_digests=(DEPENDENCY,),
            capability_digest=CAPABILITY,
        )


def test_repository_authority_and_consent_revocation_win_the_claim_race(
    effects: _EffectEnvironment,
) -> None:
    authority = _plan(effects, suffix="1")
    effects.claim_hook.callback = lambda plan: (
        effects.repository.revoke_field_effect_authority(
            plan.authority.decision_id, effects.clock()
        )
    )
    with pytest.raises(Exception, match="claim_conflict"):
        effects.service.apply(authority.plan.plan_id)
    assert effects.service.status(authority.plan.plan_id).state == "superseded"
    assert effects.target.read(authority.plan).value == authority.plan.pre_value

    consent = _plan(effects, destination="subtitle", suffix="2")
    effects.claim_hook.callback = lambda plan: (
        effects.repository.revoke_field_effect_consent(
            plan.consent.consent_id, effects.clock()
        )
    )
    with pytest.raises(Exception, match="claim_conflict"):
        effects.service.apply(consent.plan.plan_id)
    assert effects.service.status(consent.plan.plan_id).state == "superseded"
    assert effects.target.read(consent.plan).value == consent.plan.pre_value


def test_a_plan_prepared_before_a_consent_revoke_is_not_recorded(
    effects: _EffectEnvironment,
) -> None:
    granted = _plan(effects, suffix="1")
    consent = granted.plan.consent
    # The plan carries the consent as it was granted; the store then revokes it.
    effects.repository.revoke_field_effect_consent(consent.consent_id, effects.clock())

    with pytest.raises(FieldEffectError, match="consent_conflict"):
        _plan(effects, suffix="2")

    assert effects.repository._connection.execute(
        "SELECT plan_id FROM field_effects"
    ).fetchall() == [(granted.plan.plan_id,)]
    assert not effects.repository.field_effect_consent_is_current(consent)


def test_claim_failures_report_the_repository_code_they_actually_hit(
    effects: _EffectEnvironment,
) -> None:
    conflict = _plan(effects, suffix="1")
    effects.claim_hook.callback = lambda plan: (
        effects.repository.revoke_field_effect_authority(
            plan.authority.decision_id, effects.clock()
        )
    )
    with pytest.raises(GuardedApplicationError) as raised:
        effects.service.apply(conflict.plan.plan_id)
    assert raised.value.code == "claim_conflict"
    assert effects.service.status(conflict.plan.plan_id).state == "superseded"

    paused = _plan(effects, destination="subtitle", suffix="2")
    effects.claim_hook.callback = lambda _: effects.repository.set_field_effect_paused(
        True, effects.clock()
    )
    with pytest.raises(GuardedApplicationError) as raised:
        effects.service.apply(paused.plan.plan_id)
    assert raised.value.code == "paused"
    effects.repository.set_field_effect_paused(False, effects.clock())

    capability = _plan(effects, destination="publisher", suffix="3")
    effects.claim_hook.callback = lambda _: (
        effects.repository.suspend_field_effect_capability(
            scope="destination",
            connection="primary",
            destination="publisher",
            reason="field_unavailable",
            changed_at=effects.clock(),
        )
    )
    with pytest.raises(GuardedApplicationError) as raised:
        effects.service.apply(capability.plan.plan_id)
    assert raised.value.code == "capability"

    storage = _plan(effects, destination="description", suffix="4")
    with patch.object(
        type(effects.repository),
        "_record_field_effect_event",
        side_effect=sqlite3.OperationalError("disk failure"),
    ):
        with pytest.raises(GuardedApplicationError) as raised:
            effects.service.apply(storage.plan.plan_id)
    assert raised.value.code == "persistence"
    assert effects.service.status(storage.plan.plan_id).state == "planned"
    assert effects.target.read(storage.plan).value == storage.plan.pre_value


def test_cover_cleanup_faults_do_not_masquerade_as_claim_contention(
    effects: _EffectEnvironment,
) -> None:
    cover = _plan(effects, "cover", None, "cover_" + "1" * 64, "b")
    effects.claim_hook.callback = lambda plan: (
        effects.repository.revoke_field_effect_authority(
            plan.authority.decision_id, effects.clock()
        )
    )
    effects.recovery.fail_remove_next = True
    with pytest.raises(GuardedApplicationError) as raised:
        effects.service.apply(cover.plan.plan_id)
    assert raised.value.code == "cover_recovery"
    cause = raised.value.__cause__
    assert cause is not None
    assert isinstance(cause, OSError)
    assert getattr(cause.__context__, "code", None) == "claim_conflict"
    assert effects.service.status(cover.plan.plan_id).state == "superseded"
    assert effects.recovery.exists(cover.plan.plan_id)
    assert effects.repository.field_effect_cleanup_pending(cover.plan.plan_id)


def test_a_failed_claim_keeps_a_waiting_covers_recovery_copy(
    effects: _EffectEnvironment,
) -> None:
    """A claim lost to a connection stale keeps the restore point its re-plan
    resumes with, and schedules no cleanup for it (#1415)."""
    cover = _plan(effects, "cover", None, "cover_" + "1" * 64, "c")
    effects.claim_hook.callback = lambda plan: (
        effects.repository.transition_field_effect(
            plan.plan_id, "planned", "stale", effects.clock(), "connection"
        )
    )
    with pytest.raises(GuardedApplicationError, match="claim_conflict"):
        effects.service.apply(cover.plan.plan_id)
    waiting = effects.service.status(cover.plan.plan_id)
    assert (waiting.state, waiting.failure) == ("stale", "connection")
    assert effects.recovery.exists(cover.plan.plan_id)
    assert not effects.repository.field_effect_cleanup_pending(cover.plan.plan_id)
    assert effects.repository._connection.execute(
        "SELECT count(*) FROM field_effect_cleanups WHERE plan_id=?",
        (cover.plan.plan_id,),
    ).fetchone() == (0,)


@pytest.mark.parametrize(
    ("state", "failure"),
    (("stale", "consent"), ("superseded", "authority_superseded")),
    ids=("stale", "superseded"),
)
def test_a_failed_claim_drops_an_ended_covers_recovery_copy(
    effects: _EffectEnvironment, state: str, failure: str
) -> None:
    """A cover whose plan ended while it was being claimed is never written,
    so the private copy of the cover it would have replaced goes at once."""
    cover = _plan(effects, "cover", None, "cover_" + "1" * 64, "c")
    captured: list[bool] = []

    def end(plan: FieldEffectPlan) -> None:
        captured.append(effects.recovery.exists(plan.plan_id))
        effects.repository.transition_field_effect(
            plan.plan_id, "planned", state, effects.clock(), failure
        )

    effects.claim_hook.callback = end
    with pytest.raises(GuardedApplicationError, match="claim_conflict"):
        effects.service.apply(cover.plan.plan_id)
    assert captured == [True]
    assert effects.service.status(cover.plan.plan_id).state == state
    assert not effects.recovery.exists(cover.plan.plan_id)


def test_cover_cleanup_separates_a_vanished_row_from_a_storage_fault(
    effects: _EffectEnvironment,
) -> None:
    repository = effects.repository

    class CleanupFaultRepository:
        fault = ""
        reads = 0

        def __getattr__(self, name: str) -> Any:
            return getattr(repository, name)

        def get_field_effect(self, plan_id: str) -> FieldEffectOperation:
            self.reads += 1
            if self.fault and self.reads > 1:
                raise FieldEffectError(self.fault)
            return repository.get_field_effect(plan_id)

    def revoke(plan: FieldEffectPlan) -> None:
        repository.revoke_field_effect_authority(
            plan.authority.decision_id, effects.clock()
        )

    faulting = CleanupFaultRepository()
    effects.service._repository = faulting

    vanished = _plan(effects, "cover", None, "cover_" + "2" * 64, "c")
    faulting.fault, faulting.reads = "not_found", 0
    effects.claim_hook.callback = revoke
    with pytest.raises(GuardedApplicationError) as raised:
        effects.service.apply(vanished.plan.plan_id)
    assert raised.value.code == "claim_conflict"
    assert effects.recovery.exists(vanished.plan.plan_id)

    storage = _plan(effects, "cover", None, "cover_" + "3" * 64, "d")
    faulting.fault, faulting.reads = "persistence", 0
    effects.claim_hook.callback = revoke
    with pytest.raises(GuardedApplicationError) as raised:
        effects.service.apply(storage.plan.plan_id)
    assert raised.value.code == "cover_recovery"
    cause = raised.value.__cause__
    assert cause is not None
    assert getattr(cause, "code", None) == "persistence"
    assert getattr(cause.__context__, "code", None) == "claim_conflict"
    assert effects.recovery.exists(storage.plan.plan_id)


@pytest.mark.parametrize("added", ("narrators", "explicit"))
def test_a_consent_bound_to_another_envelope_is_never_current(
    effects: _EffectEnvironment,
    added: str,
) -> None:
    """A grant bound to another destination set is not current: planning
    refuses it and Activity names the lapse. Only an upgrade run carries one
    across a set change (#2184)."""
    prior_destinations = frozenset(SUPPORTED_DESTINATIONS - {added})
    assert added in SUPPORTED_DESTINATIONS
    with patch.object(
        field_effect_activity, "SUPPORTED_DESTINATIONS", prior_destinations
    ):
        granted = effects.repository.grant_field_effect_consents(
            "primary", ("books",), ("title", "authors"), 1_000
        )

    assert 2 == len(granted)
    # Planning: the predecessor consent is no longer the library's envelope.
    for consent in granted:
        assert not effects.repository.field_effect_consent_is_current(consent)
    with pytest.raises(FieldEffectError) as raised:
        effects.repository.current_field_effect_consent("primary", "books", "title")
    assert "consent" == raised.value.code
    # Activity: only an envelope-current consent is projected, so the owner is
    # re-offered the library rather than told it is still enabled.
    activity = effects.repository.field_effect_activity_data(1, include_events=False)
    assert [] == activity["consented_destinations"]
    assert [] == activity["consented_libraries"]
    lapsed = [{"connection": "primary", "library": "books", "reason": "policy_changed"}]
    assert lapsed == activity["lapsed_consents"]
    # Activating a policy carries only what is current, so the lapse survives
    # it with the same reason and no row is written (#1370).
    rows = _consent_rows(effects)
    _activate_replacement(effects, ("books",), 1_000)
    assert rows == _consent_rows(effects)
    assert (
        lapsed
        == effects.repository.field_effect_activity_data(1, include_events=False)[
            "lapsed_consents"
        ]
    )

    with pytest.raises(FieldEffectError, match="consent"):
        effects.repository.current_field_effect_consent("primary", "books", added)
    regranted = effects.repository.grant_field_effect_consents(
        "primary", ("books",), (added, "title"), 1_001
    )

    assert all(
        effects.repository.field_effect_consent_is_current(consent)
        for consent in regranted
    )
    assert {added, "title"} == {
        str(row["destination"])
        for row in cast(
            "list[dict[str, object]]",
            effects.repository.field_effect_activity_data(1, include_events=False)[
                "consented_destinations"
            ],
        )
    }


def test_semantic_consent_drift_wins_the_atomic_claim_race(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="e")
    repository_type = type(effects.repository)
    with patch.object(
        repository_type,
        "field_effect_consent_envelope_identity",
        return_value="f" * 64,
    ):
        with pytest.raises(Exception, match="consent"):
            effects.service.apply(operation.plan.plan_id)
    assert effects.service.status(operation.plan.plan_id).state == "planned"
    assert effects.target.read(operation.plan).value == operation.plan.pre_value


def _consent_library(effects: _EffectEnvironment, library_id: str) -> None:
    """Settings names `library_id` as the Audiobookshelf library of books."""
    effects.repository.bind_consent_library_ids(
        (LibraryConfiguration("books", "primary", library_id, "book", None, ()),)
    )


def _consent_library_rows(effects: _EffectEnvironment) -> list[tuple[object, ...]]:
    return effects.repository._connection.execute(
        "SELECT connection_name,library_name,library_id,bound_at "
        "FROM field_effect_consent_libraries"
    ).fetchall()


def test_a_permission_kept_from_an_earlier_build_is_bound_at_its_first_write(
    effects: _EffectEnvironment,
) -> None:
    """No row says which library an earlier build's permission was given
    for, so its first write binds it to the one Settings names (#2418)."""
    operation = _plan(effects, suffix="e")
    _consent_library(effects, "library-1")
    assert [] == _consent_library_rows(effects)

    effects.service.apply(operation.plan.plan_id)

    assert effects.service.status(operation.plan.plan_id).state == "verified"
    rows = _consent_library_rows(effects)
    assert [("primary", "books", "library-1")] == [row[:3] for row in rows]


def test_a_permission_kept_from_an_earlier_build_is_bound_at_startup(
    effects: _EffectEnvironment,
) -> None:
    """Startup binds a kept permission to the library it ran with, so a later
    change to another library lapses it before any write (#2418)."""
    (kept,) = effects.repository.grant_field_effect_consents(
        "primary", ("books",), ("title",), 1
    )
    effects.repository._connection.execute("DELETE FROM field_effect_consent_libraries")
    effects.repository.bind_consent_library_ids(
        (
            LibraryConfiguration("books", "primary", "library-1", "book", None, ()),
            LibraryConfiguration("other", "primary", "library-9", "book", None, ()),
        ),
        7,
    )
    # Only the library holding a permission is bound.
    assert [("primary", "books", "library-1", 7)] == _consent_library_rows(effects)
    assert effects.repository.field_effect_consent_is_current(kept)

    _consent_library(effects, "library-2")

    assert not effects.repository.field_effect_consent_is_current(kept)
    with pytest.raises(FieldEffectError, match="consent"):
        effects.repository.current_field_effect_consent("primary", "books", "title")


def test_a_kept_permission_for_a_library_startup_does_not_name_never_writes(
    effects: _EffectEnvironment,
) -> None:
    """Startup binds a kept permission for a library its Settings do not
    name to no library, so the library added later under that name, with
    whichever ID, waits for permission before its first write (#2418)."""
    operation = _plan(effects, suffix="e")
    effects.repository.bind_consent_library_ids(
        (LibraryConfiguration("other", "primary", "library-9", "book", None, ()),),
        7,
    )
    assert [("primary", "books", None, 7)] == _consent_library_rows(effects)

    _consent_library(effects, "library-2")

    with pytest.raises(Exception, match="consent"):
        effects.service.apply(operation.plan.plan_id)
    assert effects.service.status(operation.plan.plan_id).state == "planned"
    assert effects.target.read(operation.plan).value == operation.plan.pre_value
    assert [("primary", "books", None, 7)] == _consent_library_rows(effects)

    (granted,) = effects.repository.grant_field_effect_consents(
        "primary", ("books",), ("title",), 8
    )
    assert [("primary", "books", "library-2", 8)] == _consent_library_rows(effects)
    assert effects.repository.field_effect_consent_is_current(granted)


def test_a_library_pointed_elsewhere_loses_the_claim_race(
    effects: _EffectEnvironment,
) -> None:
    """A write planned before Settings named another library is never sent
    to it: the claim reads the permission against the library (#2418)."""
    operation = _plan(effects, suffix="e")
    _consent_library(effects, "library-1")
    effects.repository._connection.execute(
        "INSERT INTO field_effect_consent_libraries VALUES('primary','books',"
        "'library-0',1)"
    )

    with pytest.raises(Exception, match="consent"):
        effects.service.apply(operation.plan.plan_id)
    assert effects.service.status(operation.plan.plan_id).state == "planned"
    assert effects.target.read(operation.plan).value == operation.plan.pre_value


def test_newer_report_wins_claim_before_case_retirement(
    effects: _EffectEnvironment,
) -> None:
    report = metadata_report("Old title", "1", "2")
    effects.repository.publish(report, lambda: True)
    proposal = evaluate_report(report)
    effects.repository.publish_proposal(proposal)
    case_id = json.loads(effects.repository.admit_review_case(proposal))[
        "review_case_id"
    ]
    case = ReviewCase.create_from_data(
        json.loads(effects.repository.get_review_case(case_id))["case"]
    )
    candidate = next(
        item
        for item in case.proposals
        if item["result"]["outcome"] == "unresolved_choice"
    )
    selected = candidate["result"]["alternatives"][0]["value"]
    source = HumanDecision.create(
        case,
        proposal_id=candidate["proposal_id"],
        target_fingerprint=case.target_fingerprint,
        destination=candidate["destination"],
        actor="owner",
        outcome="accept",
        selected_value=selected,
        idempotency_key="field-effect-newer-report-race",
        occurred_at=1,
    )
    effects.repository.record_human_decision(source)
    effects.authority.bind(
        source,
        connection="primary",
        library="books",
        work_id=report.target.item,
        target_version=case.target_fingerprint,
        source="persisted_review_case",
    )
    effects.consent.allow(
        connection="primary", library="books", destination=source.destination
    )
    operation = effects.service.plan(
        source,
        connection="primary",
        library="books",
        work_id=report.target.item,
        destination=source.destination,
        pre_value="Old title",
        desired_value=selected,
        target_fingerprint=case.target_fingerprint,
        target_version=case.target_fingerprint,
        dependency_digests=(DEPENDENCY,),
        capability_digest=CAPABILITY,
    )
    assert operation is not None
    effects.target.seed(operation.plan)
    newer = metadata_report("New title", "3", "4")
    effects.claim_hook.callback = lambda _: effects.repository.publish(
        newer, lambda: True
    )
    with pytest.raises(Exception, match="authority"):
        effects.service.apply(operation.plan.plan_id)
    assert effects.service.status(operation.plan.plan_id).state == "planned"
    assert effects.target.read(operation.plan).value == "Old title"


def test_claim_releases_its_scope_when_a_stored_decision_fails_to_decode(
    effects: _EffectEnvironment,
) -> None:
    from mechanical_librarian.application.operation_admission import (
        OperationAdmission,
    )

    report = metadata_report("Old title", "1", "2")
    effects.repository.publish(report, lambda: True)
    proposal = evaluate_report(report)
    effects.repository.publish_proposal(proposal)
    case_id = json.loads(effects.repository.admit_review_case(proposal))[
        "review_case_id"
    ]
    case = ReviewCase.create_from_data(
        json.loads(effects.repository.get_review_case(case_id))["case"]
    )
    candidate = next(
        item
        for item in case.proposals
        if item["result"]["outcome"] == "unresolved_choice"
    )
    selected = candidate["result"]["alternatives"][0]["value"]
    source = HumanDecision.create(
        case,
        proposal_id=candidate["proposal_id"],
        target_fingerprint=case.target_fingerprint,
        destination=candidate["destination"],
        actor="owner",
        outcome="accept",
        selected_value=selected,
        idempotency_key="field-effect-claim-undecodable-decision",
        occurred_at=1,
    )
    effects.repository.record_human_decision(source)
    effects.authority.bind(
        source,
        connection="primary",
        library="books",
        work_id=report.target.item,
        target_version=case.target_fingerprint,
        source="persisted_review_case",
    )
    effects.consent.allow(
        connection="primary", library="books", destination=source.destination
    )
    operation = effects.service.plan(
        source,
        connection="primary",
        library="books",
        work_id=report.target.item,
        destination=source.destination,
        pre_value="Old title",
        desired_value=selected,
        target_fingerprint=case.target_fingerprint,
        target_version=case.target_fingerprint,
        dependency_digests=(DEPENDENCY,),
        capability_digest=CAPABILITY,
    )
    assert operation is not None
    # The authority check decodes the stored owner decision; a document that
    # is not JSON escapes the claim's mapped errors as it is.
    connection = effects.repository._connection
    connection.execute("DROP TRIGGER human_decisions_no_update")
    connection.execute(
        "UPDATE human_decisions SET document=? WHERE decision_id=?",
        ("{not json", source.decision_id),
    )
    connection.commit()
    admission = OperationAdmission()
    lock = threading.RLock()
    effects.repository.bind_operation_admission(admission, lock)

    with pytest.raises(json.JSONDecodeError):
        effects.repository.claim_field_effect(
            operation.plan.plan_id, "planned", "a" * 64, effects.clock()
        )

    # The scope unwound: no transaction, serialization lock or admission is
    # left held, and the effect is still planned for a later claim.
    assert not connection.in_transaction
    assert not lock._is_owned()
    assert not admission.held
    assert effects.service.status(operation.plan.plan_id).state == "planned"


def test_a_retry_claimed_again_still_recognises_its_earlier_write(
    effects: _EffectEnvironment,
) -> None:
    """A write whose answer was lost, claimed again for its retry when the
    server stopped, keeps the earlier request's unknown outcome instead of
    `not_sent`, so its retry reads the target and records a value already
    there as written, not as changed by someone else (#2162 review)."""
    operation = _plan(effects, suffix="7")
    plan_id = operation.plan.plan_id

    def lost_answer(_plan: object) -> None:
        raise RuntimeError("synthetic lost answer")

    effects.target.after_apply = lost_answer
    retried = effects.service.apply(plan_id)
    assert (retried.state, retried.failure) == ("retryable", "target_failure")
    effects.target.after_apply = None
    effects.repository.claim_field_effect(
        plan_id, "retryable", "e" * 64, effects.clock()
    )
    recovered = effects.service.apply(plan_id)
    assert (recovered.state, recovered.failure) == ("retryable", "target_failure")
    assert effects.service.apply(plan_id).state == "verified"


def test_accepted_readback_mismatch_schedules_durable_targeted_read(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="4")
    effects.target.after_apply = lambda plan: effects.target.drift(
        plan, "synthetic-third-value"
    )
    result = effects.service.apply(operation.plan.plan_id)
    assert (result.state, result.failure) == ("reconciling", "readback")
    assert effects.repository._connection.execute(
        "SELECT state FROM field_effect_actions WHERE plan_id=? "
        "AND kind='targeted_read'",
        (operation.plan.plan_id,),
    ).fetchone() == ("pending",)
    effects.repository.close()
    effects.repository = open_repository(
        Path(effects.temporary.name) / "effects.sqlite",
        create=False,
        cross_thread=True,
    )
    effects.service._repository = effects.repository
    assert effects.service.recover_pending() == (2, 0)
    assert effects.service.status(operation.plan.plan_id).state == "stale"


def test_applying_restart_schedules_targeted_read_before_recovery(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="5")
    claimed = effects.repository.claim_field_effect(
        operation.plan.plan_id, "planned", "a" * 64, effects.clock()
    )
    effects.repository.transition_field_effect(
        operation.plan.plan_id, claimed.state, "applying", effects.clock()
    )
    effects.recovery_hook.callback = lambda _: (_ for _ in ()).throw(
        RuntimeError("synthetic restart")
    )
    with pytest.raises(RuntimeError, match="synthetic restart"):
        effects.service.apply(operation.plan.plan_id)
    assert effects.repository._connection.execute(
        "SELECT state FROM field_effect_actions WHERE plan_id=? "
        "AND kind='targeted_read'",
        (operation.plan.plan_id,),
    ).fetchone() == ("pending",)
    effects.repository.close()
    effects.repository = open_repository(
        Path(effects.temporary.name) / "effects.sqlite",
        create=False,
        cross_thread=True,
    )
    effects.service._repository = effects.repository
    assert effects.service.recover_pending() == (1, 0)
    assert effects.service.status(operation.plan.plan_id).state == "retryable"


def test_persisted_targeted_read_reopens_after_restart(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="3")
    effects.target.ambiguous_next = "desired"
    effects.recovery_hook.callback = lambda _: (_ for _ in ()).throw(
        RuntimeError("synthetic restart")
    )
    with pytest.raises(RuntimeError, match="synthetic restart"):
        effects.service.apply(operation.plan.plan_id)
    assert effects.service.status(operation.plan.plan_id).state == "reconciling"
    effects.repository.close()
    effects.repository = open_repository(
        Path(effects.temporary.name) / "effects.sqlite", create=False, cross_thread=True
    )
    effects.service._repository = effects.repository
    assert effects.service.recover_pending() == (1, 0)
    assert effects.service.status(operation.plan.plan_id).state == "verified"
    assert effects.repository._connection.execute(
        "SELECT state,attempt FROM field_effect_actions WHERE plan_id=? AND kind='targeted_read'",
        (operation.plan.plan_id,),
    ).fetchone() == ("completed", 1)


def test_a_read_back_another_worker_took_first_still_settles_the_write(
    effects: _EffectEnvironment,
) -> None:
    """Recovery may take the read an unclear answer schedules before the
    write itself does: the write then reports what that read recorded."""
    operation = _plan(effects)
    effects.target.ambiguous_next = "desired"
    effects.recovery_hook.callback = lambda _: effects.service.run_pending_actions()
    result = effects.service.apply(operation.plan.plan_id)
    assert (result.state, result.failure) == ("verified", None)


def test_pending_reads_run_for_the_plan_and_the_number_asked_for(
    effects: _EffectEnvironment,
) -> None:
    first, second, third = (
        _plan(effects, destination=destination, suffix=suffix).plan.plan_id
        for destination, suffix in (("title", "1"), ("subtitle", "2"), ("isbn", "3"))
    )
    for plan_id in (first, second, third):
        effects.repository.claim_field_effect(
            plan_id, "planned", "1" * 64, effects.clock()
        )
        effects.repository.transition_field_effect(
            plan_id, "claimed", "applying", effects.clock()
        )
        effects.repository.schedule_field_effect_reconciliation(
            plan_id, "applying", effects.clock()
        )

    def waiting() -> set[str]:
        return {
            plan_id
            for plan_id in (first, second, third)
            if effects.service.status(plan_id).state == "reconciling"
        }

    assert effects.service.run_pending_actions(plan_id=third) == 1
    assert waiting() == {first, second}
    assert effects.service.run_pending_actions(limit=1) == 1
    assert len(waiting()) == 1


def test_final_preclaim_refresh_blocks_guard_drift_and_leaves_siblings_local(
    effects: _EffectEnvironment,
) -> None:
    cases = (
        ("pause", lambda plan: effects.service.set_paused(True)),
        (
            "authority",
            lambda plan: effects.authority.revoked.add(plan.authority.decision_id),
        ),
        ("capability", lambda plan: setattr(effects.capabilities, "digest", "e" * 64)),
        (
            "dependency",
            lambda plan: setattr(effects.dependencies, "current_value", False),
        ),
    )
    for index, (failure, mutate) in enumerate(cases, start=1):
        operation = _plan(effects, destination="subtitle", suffix=format(index, "x"))
        effects.preclaim.callback = mutate
        if failure == "pause":
            with pytest.raises(Exception, match="paused"):
                effects.service.apply(operation.plan.plan_id)
            result = effects.service.status(operation.plan.plan_id)
            effects.service.set_paused(False)
            assert (result.state, result.attempt) == ("planned", 0)
        else:
            result = effects.service.apply(operation.plan.plan_id)
            assert (result.state, result.failure, result.attempt) == (
                "stale",
                failure,
                0,
            )
        assert effects.target.read(operation.plan).value == operation.plan.pre_value
        effects.capabilities.digest = CAPABILITY
        effects.dependencies.current_value = True

    sibling = _plan(effects, destination="publisher", suffix="e")
    assert effects.service.apply(sibling.plan.plan_id).state == "verified"


def test_supersession_does_not_interrupt_claimed_and_cover_bytes_are_private(
    effects: _EffectEnvironment,
) -> None:
    planned = _plan(effects, suffix="8")
    assert effects.service.supersede(planned.plan.authority.decision_id) == 1
    assert effects.service.status(planned.plan.plan_id).state == "superseded"

    claimed = _plan(effects, destination="subtitle", suffix="a")
    effects.repository.claim_field_effect(
        claimed.plan.plan_id, "planned", "1" * 64, effects.clock()
    )
    assert effects.service.supersede(claimed.plan.authority.decision_id) == 0
    assert effects.service.status(claimed.plan.plan_id).state == "claimed"
    # Recovering the claim returns it to the scheduler, and the next apply's
    # atomic claim refuses the superseded authority before anything is sent
    # (#1382).
    recovered = effects.service.apply(claimed.plan.plan_id)
    assert (recovered.state, recovered.failure) == ("retryable", "not_sent")
    with pytest.raises(GuardedApplicationError, match="authority"):
        effects.service.apply(claimed.plan.plan_id)
    assert effects.service.status(claimed.plan.plan_id).state == "retryable"
    assert effects.target.read(claimed.plan).value == claimed.plan.pre_value

    cover_value = "cover_" + "9" * 64
    cover = _plan(effects, "cover", None, cover_value, "9")
    assert effects.service.apply(cover.plan.plan_id).state == "verified"
    assert not effects.recovery.exists(cover.plan.plan_id)
    rows = effects.repository._connection.execute(
        "SELECT document FROM field_effect_events WHERE plan_id=?",
        (cover.plan.plan_id,),
    ).fetchall()
    assert "old-cover" not in repr(rows)


def test_retry_exhaustion_opens_the_field_circuit_without_rolling_back_siblings(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="c")
    for attempt in range(3):
        effects.target.fail_next = True
        result = effects.service.apply(operation.plan.plan_id)
        assert (result.state, result.attempt) == ("retryable", attempt + 1)
    result = effects.service.apply(operation.plan.plan_id)
    assert (result.state, result.failure) == ("stale", "circuit_open")


def test_effect_stages_emit_advisory_timing_and_drain_rejects_only_new_claims(
    effects: _EffectEnvironment,
) -> None:
    timings = TimingCollector()
    ticks = iter(range(0, 100_000_000, 1_000_000))
    effects.service.attach_timing(
        StageTimer(timings, monotonic_ns=lambda: next(ticks), clock=lambda: 99)
    )
    verified = _plan(effects, suffix="1")
    assert effects.service.apply(verified.plan.plan_id).state == "verified"
    ambiguous = _plan(effects, destination="publisher", suffix="2")
    effects.target.ambiguous_next = "desired"
    assert effects.service.apply(ambiguous.plan.plan_id).state == "verified"
    assert [(value.stage, value.wait_class) for value in timings.values] == [
        ("apply", "target"),
        ("verification", "target"),
        ("apply", "target"),
        ("reconciliation", "recovery"),
    ]

    planned = _plan(effects, destination="subtitle", suffix="3")
    effects.service.begin_drain()
    with pytest.raises(Exception, match="draining"):
        effects.service.apply(planned.plan.plan_id)
    assert effects.service.status(planned.plan.plan_id).state == "planned"


def test_drain_closes_the_final_check_to_atomic_claim_race(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="4")
    hook_entered = threading.Event()
    release_hook = threading.Event()
    failures = []

    def block_before_final_admission(_):
        hook_entered.set()
        assert release_hook.wait(2)

    effects.claim_hook.callback = block_before_final_admission

    def apply() -> None:
        try:
            effects.service.apply(operation.plan.plan_id)
        except Exception as error:
            failures.append(error)

    worker = threading.Thread(target=apply)
    worker.start()
    assert hook_entered.wait(1)
    effects.service.begin_drain()
    release_hook.set()
    worker.join(2)
    assert not worker.is_alive()
    assert [getattr(error, "code", None) for error in failures] == ["draining"]
    assert effects.service.status(operation.plan.plan_id).state == "planned"
    assert effects.target.read(operation.plan).value == operation.plan.pre_value


def test_startup_recovers_claimed_applying_and_reconciling_checkpoints(
    effects: _EffectEnvironment,
) -> None:
    claimed = _plan(effects, suffix="1")
    effects.repository.claim_field_effect(
        claimed.plan.plan_id, "planned", "1" * 64, effects.clock()
    )
    applying = _plan(effects, destination="subtitle", suffix="2")
    effects.repository.claim_field_effect(
        applying.plan.plan_id, "planned", "2" * 64, effects.clock()
    )
    effects.repository.transition_field_effect(
        applying.plan.plan_id, "claimed", "applying", effects.clock()
    )
    reconciling = _plan(effects, destination="publisher", suffix="3")
    effects.repository.claim_field_effect(
        reconciling.plan.plan_id, "planned", "3" * 64, effects.clock()
    )
    effects.repository.transition_field_effect(
        reconciling.plan.plan_id, "claimed", "applying", effects.clock()
    )
    effects.repository.schedule_field_effect_reconciliation(
        reconciling.plan.plan_id, "applying", effects.clock()
    )

    assert effects.service.start() == (3, 0, 0)
    returned = effects.service.status(claimed.plan.plan_id)
    assert (returned.state, returned.failure) == ("retryable", "not_sent")
    assert effects.service.apply(claimed.plan.plan_id).state == "verified"
    assert effects.service.status(applying.plan.plan_id).state == "retryable"
    assert effects.service.status(reconciling.plan.plan_id).state == "retryable"


def test_startup_contains_reconciliation_read_failure_and_continues_siblings(
    effects: _EffectEnvironment,
) -> None:
    first = _plan(effects, destination="subtitle", suffix="5")
    second = _plan(effects, destination="publisher", suffix="6")
    for operation, token in ((first, "5"), (second, "6")):
        effects.repository.claim_field_effect(
            operation.plan.plan_id, "planned", token * 64, effects.clock()
        )
        effects.repository.transition_field_effect(
            operation.plan.plan_id, "claimed", "applying", effects.clock()
        )
        effects.repository.schedule_field_effect_reconciliation(
            operation.plan.plan_id, "applying", effects.clock()
        )
    effects.target.fail_read_next = True

    assert effects.service.start() == (2, 0, 0)
    failed = effects.service.status(first.plan.plan_id)
    sibling = effects.service.status(second.plan.plan_id)
    assert (failed.state, failed.failure) == ("retryable", "target_failure")
    assert (sibling.state, sibling.failure) == ("retryable", "not_applied")


def test_startup_contains_verification_read_failure_after_successful_apply(
    effects: _EffectEnvironment,
) -> None:
    first = _plan(effects, destination="subtitle", suffix="7")
    sibling = _plan(effects, destination="publisher", suffix="8")
    for operation, token in ((first, "7"), (sibling, "8")):
        effects.repository.claim_field_effect(
            operation.plan.plan_id, "planned", token * 64, effects.clock()
        )

    effects.target.fail_read_after_apply_for.add(first.plan.plan_id)

    # Restart returns both stranded claims unsent; the ordinary guarded apply
    # that follows writes them, and the failed read-back stays contained.
    assert effects.service.start() == (2, 0, 0)
    for operation in (first, sibling):
        returned = effects.service.status(operation.plan.plan_id)
        assert (returned.state, returned.failure) == ("retryable", "not_sent")
        effects.service.apply(operation.plan.plan_id)
    assert effects.service.recover_pending() == (1, 0)
    failed = effects.service.status(first.plan.plan_id)
    continued = effects.service.status(sibling.plan.plan_id)
    assert (failed.state, failed.failure) == ("retryable", "target_failure")
    assert (continued.state, continued.failure) == ("verified", None)
    recovery_signal = next(
        value
        for value in effects.repository.operational_snapshot()["signals"]
        if value["work_id"] == first.plan.work_id
        and value["field"] == first.plan.destination
    )
    assert (recovery_signal["kind"], recovery_signal["cause"]) == (
        "automatic_recovery",
        "in_progress",
    )
    effects.target.fail_reads_for.remove(first.plan.plan_id)
    assert effects.target.read(first.plan).value == first.plan.desired_value


def _owner_stop_signals(
    effects: _EffectEnvironment,
) -> list[tuple[object, ...]]:
    return sorted(
        (
            value["kind"],
            value["cause"],
            value["scope"],
            value["connection"],
            value["field"],
        )
        for value in effects.repository.owner_stop_snapshot()["signals"]
    )


def test_write_suspensions_wait_on_the_owner_only_for_a_consented_permission(
    effects: _EffectEnvironment,
) -> None:
    """#2208: a refused permission waits on the owner where they consented
    to write the field; a lost connection, a hold and an unavailable field
    clear by themselves."""
    for scope, connection, destination, reason in (
        ("destination", "primary", "title", "insufficient_permission"),
        ("destination", "primary", "publisher", "field_unavailable"),
        ("destination", "secondary", "title", "field_unavailable"),
        ("destination", "secondary", "subtitle", "insufficient_permission"),
        ("destination", "primary", "subtitle", "unexpected_effect_behavior"),
        ("connection", "primary", "title", "connection_unavailable"),
    ):
        effects.repository.suspend_field_effect_capability(
            scope=scope,
            connection=connection,
            destination=destination,
            reason=reason,
            changed_at=effects.clock(),
        )
    unconsented = _owner_stop_signals(effects)
    before = effects.repository.owner_stop_snapshot()["signals"]
    effects.repository.grant_field_effect_consents(
        "primary", ("books",), ("title", "publisher"), effects.clock()
    )
    consented = _owner_stop_signals(effects)
    status = cast(
        "list[dict[str, object]]",
        effects.repository.operational_snapshot()["signals"],
    )

    automatic = [
        ("automatic_recovery", "write_connection", "connection", "primary", None),
        ("automatic_recovery", "write_hold", "field", "primary", "subtitle"),
    ]
    assert unconsented == automatic
    assert not needs_owner(aggregate_incidents(before))
    assert consented == sorted(
        automatic
        + [
            (
                "automatic_recovery",
                "write_field_unavailable",
                "field",
                "primary",
                "publisher",
            ),
            ("field_suspended", "write_permission", "field", "primary", "title"),
        ]
    )
    assert needs_owner(aggregate_incidents(status))
    assert all(
        signal in status
        for signal in effects.repository.owner_stop_snapshot()["signals"]
    )
    # An unavailable field alone, even consented, asks nothing of the owner.
    effects.repository._connection.execute(
        "DELETE FROM field_effect_suspensions WHERE reason='insufficient_permission'"
    )
    assert not needs_owner(
        aggregate_incidents(effects.repository.owner_stop_snapshot()["signals"])
    )


def test_suspensions_that_clear_by_themselves_never_crowd_out_a_refused_permission(
    effects: _EffectEnvironment,
) -> None:
    """#2208: a refused permission is read on its own, so 64 and more
    automatic suspensions sorting before it cannot push it past the limit."""
    for index in range(70):
        effects.repository.suspend_field_effect_capability(
            scope="destination",
            connection="alpha",
            destination=f"field-{index:03}",
            reason="unexpected_effect_behavior",
            changed_at=effects.clock(),
        )
    effects.repository.suspend_field_effect_capability(
        scope="destination",
        connection="zulu",
        destination="title",
        reason="insufficient_permission",
        changed_at=effects.clock(),
    )
    effects.repository.grant_field_effect_consents(
        "zulu", ("books",), ("title",), effects.clock()
    )
    signals = cast(
        "list[dict[str, object]]",
        effects.repository.owner_stop_snapshot()["signals"],
    )
    assert ("field_suspended", "write_permission", "zulu", "title") in {
        (value["kind"], value["cause"], value["connection"], value["field"])
        for value in signals
    }
    assert sum(value["cause"] == "write_hold" for value in signals) == 64
    word = OperationalStatus(
        snapshot=lambda: {"signals": []},
        timings=Mock(),
        owner_stops=effects.repository.owner_stop_snapshot,
    )
    word.start()
    assert word.owner_word() == "needs_owner"


def _counted(signals: object) -> set[tuple[str, str]]:
    return {
        (value.kind, value.cause)
        for value in aggregate_incidents(signals)
        if (value.kind, value.cause) in NEEDS_OWNER
    }


def test_pauses_and_suspensions_name_whose_choice_they_were(
    effects: _EffectEnvironment,
) -> None:
    """#2208: Automatic's pause and the Writes pause are two causes; a
    suspension is the owner's unless recording a decision set it. Only a
    suspension recording set waits on the owner: Recover alone clears it.
    The owner word's own read sees each of them."""
    effects.repository.set_automatic_safety_state(
        AutomaticSafetyState(
            True,
            "automatic_authority_failed",
            (("cover", "automatic_admission_failed"), ("title_layout", "owner")),
        ),
        effects.clock(),
    )
    effects.repository.set_field_effect_paused(True, effects.clock())
    recorded = sorted(
        (value["kind"], value["cause"], value["category"])
        for value in effects.repository.owner_stop_snapshot()["signals"]
        if value["kind"] in {"field_suspended", "category_suspended"}
    )
    in_status = sorted(
        (value["kind"], value["cause"], value["category"])
        for value in effects.repository.operational_snapshot()["signals"]
        if value["kind"] in {"field_suspended", "category_suspended"}
    )
    recording = effects.repository.owner_stop_snapshot()["signals"]
    effects.repository.set_automatic_safety_state(
        AutomaticSafetyState(False, None, (("cover", "automatic_admission_failed"),)),
        effects.clock(),
    )
    category = effects.repository.owner_stop_snapshot()["signals"]
    effects.repository.set_automatic_safety_state(
        AutomaticSafetyState(True, "owner", (("title_layout", "owner"),)),
        effects.clock(),
    )
    owner = [
        (value["kind"], value["cause"])
        for value in effects.repository.owner_stop_snapshot()["signals"]
        if value["kind"] in {"field_suspended", "category_suspended"}
    ]
    chosen = effects.repository.owner_stop_snapshot()["signals"]

    assert (
        recorded
        == in_status
        == [
            ("category_suspended", "automatic_suspension", "cover"),
            ("category_suspended", "owner_suspension", "title_layout"),
            ("field_suspended", "automatic_pause", None),
            ("field_suspended", "automatic_suspension", None),
            ("field_suspended", "owner_pause", None),
        ]
    )
    assert sorted(owner) == [
        ("category_suspended", "owner_suspension"),
        ("field_suspended", "automatic_pause"),
        ("field_suspended", "owner_pause"),
        ("field_suspended", "owner_suspension"),
    ]
    # A suspension set because recording failed waits on the owner, global
    # or for one category; the owner's own choices never ask a monitor.
    assert _counted(recording) == {
        ("field_suspended", "automatic_suspension"),
        ("category_suspended", "automatic_suspension"),
    }
    assert _counted(category) == {("category_suspended", "automatic_suspension")}
    assert _counted(chosen) == set()


def test_every_owner_stop_status_shows_is_one_the_owner_word_reads(
    effects: _EffectEnvironment,
) -> None:
    """#2208 guard: for one store holding every kind of stop status can
    show, the owner-stop read alone yields the same counted pairs, so the
    endpoint and `summary.needs_owner` cannot follow two rules. A write that
    stopped for good, or whose formatting cannot be written, counts (#2245)."""
    exhausted = _plan(effects, destination="language", suffix="f")
    unsendable = _plan(effects, destination="subtitle", suffix="9")
    _current_case(effects, exhausted)
    _stop_rounds(effects, exhausted, "retry_exhausted", FIELD_EFFECT_RETRY_ROUNDS)
    effects.repository.transition_field_effect(
        unsendable.plan.plan_id, "planned", "stale", effects.clock(), "not_sent"
    )
    effects.repository.set_automatic_safety_state(
        AutomaticSafetyState(
            True,
            "automatic_authority_failed",
            (("cover", "automatic_admission_failed"), ("title_layout", "owner")),
        ),
        effects.clock(),
    )
    effects.repository.set_field_effect_paused(True, effects.clock())
    for scope, destination, reason in (
        ("destination", "title", "insufficient_permission"),
        ("destination", "publisher", "field_unavailable"),
        ("destination", "subtitle", "unexpected_effect_behavior"),
        ("connection", "title", "connection_unavailable"),
    ):
        effects.repository.suspend_field_effect_capability(
            scope=scope,
            connection="primary",
            destination=destination,
            reason=reason,
            changed_at=effects.clock(),
        )
    effects.repository.grant_field_effect_consents(
        "primary", ("books",), ("title", "publisher"), effects.clock()
    )
    for name, code in (("refused", "authentication"), ("away", "unavailable")):
        effects.repository._connection.execute(
            "INSERT INTO review_preparation_connection_conditions "
            "VALUES(?,?,'paused',1,1,1)",
            (name, code),
        )
    for operation, failure in (
        (_plan(effects, destination="isbn", suffix="a"), "backup"),
        (_plan(effects, destination="description", suffix="b"), "capability"),
        (_plan(effects, destination="asin", suffix="c"), "third_value"),
        (_plan(effects, destination="title", suffix="d"), "consent"),
        (_plan(effects, destination="publisher", suffix="e"), "retry_exhausted"),
    ):
        effects.repository.transition_field_effect(
            operation.plan.plan_id, "planned", "stale", effects.clock(), failure
        )

    in_status = _counted(effects.repository.operational_snapshot()["signals"])
    assert in_status == _counted(effects.repository.owner_stop_snapshot()["signals"])
    assert in_status == {
        ("authentication_failure", "target_connection"),
        ("field_suspended", "write_permission"),
        ("field_suspended", "automatic_suspension"),
        ("category_suspended", "automatic_suspension"),
        ("owner_action_required", "write_stopped"),
    }


def test_shared_backup_failures_project_above_field_scope_and_stops_retry(
    effects: _EffectEnvironment,
) -> None:
    """A stopped write reads in status only while its case is current
    (#2245): `capability` waits on its retry curve, `backup` stays a
    library failure, a write reading back is in flight, and a revoked row is
    history."""
    reading = _plan(effects, destination="language", suffix="7")
    effects.target.after_apply = lambda plan: effects.target.drift(
        plan, "synthetic-third-value"
    )
    read = effects.service.apply(reading.plan.plan_id)
    assert (read.state, read.failure) == ("reconciling", "readback")
    effects.target.after_apply = None
    failures = (
        (_plan(effects, destination="title", suffix="a"), "backup"),
        (_plan(effects, destination="subtitle", suffix="b"), "backup"),
        (_plan(effects, destination="publisher", suffix="c"), "capability"),
        (_plan(effects, destination="description", suffix="d"), "capability"),
        (_plan(effects, destination="isbn", suffix="e"), "third_value"),
        (_plan(effects, destination="asin", suffix="f"), "third_value"),
    )
    for operation, failure in failures:
        effects.repository.transition_field_effect(
            operation.plan.plan_id,
            "planned",
            "stale",
            effects.clock(),
            failure,
        )
    _current_case(effects, reading)

    signals = effects.repository.operational_snapshot()["signals"]
    assert "service_incompatibility" not in {value["kind"] for value in signals}
    by_cause: dict[tuple[str, str], set[tuple[object, ...]]] = {}
    for value in signals:
        by_cause.setdefault((value["kind"], value["cause"]), set()).add(
            (value["scope"], value["library"], value["work_id"], value["field"])
        )
    assert by_cause[("backup_failure", "backup")] == {("library", "books", None, None)}
    assert by_cause[("automatic_recovery", "write_retry")] == {
        ("field", "books", "book-1", "publisher"),
        ("field", "books", "book-1", "description"),
    }
    assert by_cause[("owner_action_required", "currentness_conflict")] == {
        ("field", "books", "book-1", "isbn"),
        ("field", "books", "book-1", "asin"),
    }
    # Fix while here: reading a write back is in flight, never a conflict.
    assert by_cause[("automatic_recovery", "reconciliation")] == {
        ("field", "books", "book-1", "language"),
    }
    incidents = aggregate_incidents(signals)
    assert sorted(
        (value.kind, value.cause, value.count)
        for value in incidents
        if value.kind in {"backup_failure", "owner_action_required"}
    ) == [
        ("backup_failure", "backup", 2),
        ("owner_action_required", "currentness_conflict", 1),
        ("owner_action_required", "currentness_conflict", 1),
    ]

    # A revoked authority makes every stopped row history: it leaves status.
    effects.repository._connection.execute(
        "UPDATE field_effect_authorities SET current=0"
    )
    stale = {
        (value["kind"], value["cause"])
        for value in effects.repository.operational_snapshot()["signals"]
    }
    assert not stale & {
        ("backup_failure", "backup"),
        ("automatic_recovery", "write_retry"),
        ("owner_action_required", "currentness_conflict"),
    }


def test_cover_recovery_survives_restart_and_rejects_permission_drift(
    effects: _EffectEnvironment,
) -> None:
    cover = _plan(effects, "cover", None, "cover_" + "7" * 64, "d")
    effects.recovery.capture(cover.plan)
    restarted = PrivateCoverRecoveryStore(
        Path(effects.temporary.name) / "recovery",
        lambda _: (_ for _ in ()).throw(RuntimeError("must not reread")),
    )
    temporary_file = next(
        (Path(effects.temporary.name) / "recovery").iterdir()
    ).with_suffix(".recovery.tmp")
    temporary_file.write_bytes(b"incomplete")
    os.chmod(temporary_file, 0o600)
    restarted.capture(cover.plan)
    assert not temporary_file.exists()
    recovery_file = next((Path(effects.temporary.name) / "recovery").iterdir())
    os.chmod(recovery_file, 0o644)
    with pytest.raises(ValueError):
        restarted.capture(cover.plan)
    assert not recovery_file.exists()

    absent_root = Path(effects.temporary.name) / "absent-recovery"
    absent = PrivateCoverRecoveryStore(absent_root, lambda _: None)
    absent.capture(cover.plan)
    assert next(absent_root.iterdir()).read_bytes() == b"ABSENT\n"


def test_cover_terminal_cleanup_obligation_survives_failure_and_restart(
    effects: _EffectEnvironment,
) -> None:
    cover = _plan(effects, "cover", None, "cover_" + "6" * 64, "4")
    effects.recovery.fail_remove_next = True
    assert effects.service.apply(cover.plan.plan_id).state == "verified"
    assert effects.recovery.exists(cover.plan.plan_id)
    assert effects.repository.field_effect_cleanup_pending(cover.plan.plan_id)
    assert effects.repository._connection.execute(
        "SELECT state,attempt FROM field_effect_cleanups WHERE plan_id=?",
        (cover.plan.plan_id,),
    ).fetchone() == ("pending", 1)
    effects.repository.close()
    effects.repository = open_repository(
        Path(effects.temporary.name) / "effects.sqlite", create=False, cross_thread=True
    )
    effects.service._repository = effects.repository
    assert effects.service.recover_pending() == (0, 1)
    assert effects.service.status(cover.plan.plan_id).state == "verified"
    assert not effects.recovery.exists(cover.plan.plan_id)
    assert not effects.repository.field_effect_cleanup_pending(cover.plan.plan_id)


def test_failing_restart_action_cannot_starve_pending_cover_cleanup(
    effects: _EffectEnvironment,
) -> None:
    third = _plan(effects, destination="publisher", suffix="3")
    effects.target.ambiguous_next = "third"
    assert effects.service.apply(third.plan.plan_id).state == "stale"

    cover = _plan(effects, "cover", None, "cover_" + "7" * 64, "7")
    effects.recovery.fail_remove_next = True
    assert effects.service.apply(cover.plan.plan_id).state == "verified"
    assert effects.repository.field_effect_cleanup_pending(cover.plan.plan_id)

    effects.reevaluation.fail_next = True
    with pytest.raises(RuntimeError, match="reevaluation failure"):
        effects.service.recover_pending()
    assert not effects.recovery.exists(cover.plan.plan_id)
    assert not effects.repository.field_effect_cleanup_pending(cover.plan.plan_id)
    assert effects.repository._connection.execute(
        "SELECT state FROM field_effect_actions WHERE plan_id=? "
        "AND kind='forward_reevaluation'",
        (third.plan.plan_id,),
    ).fetchone() == ("claimed",)

    assert effects.service.recover_pending() == (1, 0)
    assert effects.reevaluation.emitted == [third.plan.plan_id]


@pytest.mark.parametrize("lane", ("actions", "cleanups"), ids=("actions", "cleanups"))
def test_recovery_reports_the_fault_of_whichever_lane_failed(
    effects: _EffectEnvironment, lane: str
) -> None:
    fault = FieldEffectError("persistence")
    with (
        patch.object(
            type(effects.repository),
            "claim_next_field_effect_action"
            if lane == "actions"
            else "pending_field_effect_cleanups",
            side_effect=fault,
        ),
        pytest.raises(FieldEffectError) as raised,
    ):
        effects.service.recover_pending()
    assert raised.value is fault


@pytest.mark.parametrize("limit", (0, 101, True), ids=("none", "over", "not_a_count"))
def test_startup_recovery_refuses_a_limit_out_of_bounds_before_any_work(
    effects: _EffectEnvironment, limit: int
) -> None:
    operation = _plan(effects)
    effects.repository.claim_field_effect(
        operation.plan.plan_id, "planned", "1" * 64, effects.clock()
    )
    with pytest.raises(GuardedApplicationError, match="invalid_limit"):
        effects.service.recover_startup(limit=limit)
    assert effects.service.status(operation.plan.plan_id).state == "claimed"


@pytest.mark.parametrize(
    "ended", ("superseded", "abandoned"), ids=("superseded", "abandoned")
)
def test_a_write_the_owner_ended_is_never_sent(
    effects: _EffectEnvironment, ended: str
) -> None:
    """Applying an ended plan changes nothing and only finishes the removal
    of its private recovery copy."""
    cover = _plan(effects, "cover", None, "cover_" + "5" * 64)
    plan_id = cover.plan.plan_id
    effects.recovery.capture(cover.plan)
    effects.recovery.fail_remove_next = True
    if ended == "superseded":
        effects.service.supersede(cover.plan.authority.decision_id)
    else:
        effects.service.abandon(plan_id)
    held = effects.service.status(plan_id)
    assert (held.state, held.failure) == (
        ended,
        "owner_abandoned" if ended == "abandoned" else "authority_superseded",
    )
    # The removal was tried as the plan ended, and owed again once it failed.
    assert not effects.recovery.fail_remove_next
    assert effects.recovery.exists(plan_id)
    sent: list[object] = []
    effects.target.before_apply = sent.append
    assert effects.service.apply(plan_id) == held
    assert sent == []
    assert not effects.recovery.exists(plan_id)


def test_supersede_runs_cover_cleanup_and_retains_a_failed_obligation(
    effects: _EffectEnvironment,
) -> None:
    cover = _plan(effects, "cover", None, "cover_" + "5" * 64, "8")
    effects.recovery.capture(cover.plan)
    effects.recovery.fail_remove_next = True
    assert effects.service.supersede(cover.plan.authority.decision_id) == 1
    assert effects.repository.field_effect_cleanup_pending(cover.plan.plan_id)
    assert effects.recovery.exists(cover.plan.plan_id)
    assert effects.service.recover_pending() == (0, 1)
    assert not effects.recovery.exists(cover.plan.plan_id)


def _cleanup_row(effects: _EffectEnvironment, plan_id: str) -> tuple[str, int, int]:
    row = effects.repository._connection.execute(
        "SELECT state,attempt,updated_at FROM field_effect_cleanups WHERE plan_id=?",
        (plan_id,),
    ).fetchone()
    return (str(row[0]), int(row[1]), int(row[2]))


def _failed_cleanup(
    effects: _EffectEnvironment, suffix: str, failures: int = 3
) -> FieldEffectOperation:
    """A verified cover whose recovery copy's cleanup failed `failures` times."""
    cover = _plan(effects, "cover", None, "cover_" + suffix * 64, suffix)
    effects.recovery.fail_remove_next = True
    assert effects.service.apply(cover.plan.plan_id).state == "verified"
    for _ in range(failures - 1):
        effects.recovery.fail_remove_next = True
        assert effects.service.run_pending_cleanups() == 0
    assert _cleanup_row(effects, cover.plan.plan_id)[:2] == ("pending", failures)
    return cover


def _just_before(effects: _EffectEnvironment, at: int, earlier: int = 0) -> None:
    """The clock reads `at` after `earlier` readings: it adds 1 per reading."""
    effects.clock.value = at - 1 - earlier


def test_an_exhausted_cleanup_waits_a_day_after_its_last_failure(
    effects: _EffectEnvironment,
) -> None:
    """#2211: a cleanup that failed on each of its three attempts is not due
    again until a day after its last failure; then it is tried, and removes
    the recovery copy."""
    assert CLEANUP_RETRY_SECONDS == 24 * 60 * 60
    cover = _failed_cleanup(effects, "4")
    effects.recovery.fail_remove_next = False
    last = _cleanup_row(effects, cover.plan.plan_id)[2]
    # A second short of the day: nothing is tried, nothing changes.
    _just_before(effects, last + CLEANUP_RETRY_SECONDS - 1)
    assert effects.service.run_pending_cleanups() == 0
    assert _cleanup_row(effects, cover.plan.plan_id) == ("pending", 3, last)
    assert effects.recovery.exists(cover.plan.plan_id)
    # At the day it is tried again and succeeds.
    _just_before(effects, last + CLEANUP_RETRY_SECONDS)
    assert effects.service.run_pending_cleanups() == 1
    assert _cleanup_row(effects, cover.plan.plan_id)[:2] == ("completed", 3)
    assert not effects.recovery.exists(cover.plan.plan_id)
    assert not effects.repository.field_effect_cleanup_pending(cover.plan.plan_id)


def test_an_exhausted_cleanup_is_never_given_up(
    effects: _EffectEnvironment,
) -> None:
    """#2211: each failed daily try is tried again a day later, once a day,
    for as long as it fails; the cleanup stays pending at attempt 3."""
    cover = _failed_cleanup(effects, "5")
    for _ in range(3):
        last = _cleanup_row(effects, cover.plan.plan_id)[2]
        _just_before(effects, last + CLEANUP_RETRY_SECONDS)
        effects.recovery.fail_remove_next = True
        assert effects.service.run_pending_cleanups() == 0
        # It was tried: the fault was used and the failure moved its time.
        assert not effects.recovery.fail_remove_next
        state, attempt, failed_at = _cleanup_row(effects, cover.plan.plan_id)
        assert (state, attempt) == ("pending", 3)
        assert failed_at > last + CLEANUP_RETRY_SECONDS - 1
        # Not again the same day, though it would now succeed.
        assert effects.service.run_pending_cleanups() == 0
        assert _cleanup_row(effects, cover.plan.plan_id) == ("pending", 3, failed_at)
        assert effects.recovery.exists(cover.plan.plan_id)
    last = _cleanup_row(effects, cover.plan.plan_id)[2]
    _just_before(effects, last + CLEANUP_RETRY_SECONDS)
    assert effects.service.run_pending_cleanups() == 1
    assert not effects.recovery.exists(cover.plan.plan_id)


def test_a_restart_does_not_try_an_exhausted_cleanup_sooner(
    effects: _EffectEnvironment,
) -> None:
    """#2211: restart recovery reads the same due cleanups: before the day it
    tries nothing, after it the cleanup completes."""
    cover = _failed_cleanup(effects, "6")
    last = _cleanup_row(effects, cover.plan.plan_id)[2]
    effects.repository.close()
    effects.repository = open_repository(
        Path(effects.temporary.name) / "effects.sqlite", create=False, cross_thread=True
    )
    effects.service._repository = effects.repository
    # Restart recovery reads the clock once to claim an action, then for the
    # cleanups.
    _just_before(effects, last + CLEANUP_RETRY_SECONDS - 1, earlier=1)
    assert effects.service.recover_pending() == (0, 0)
    assert _cleanup_row(effects, cover.plan.plan_id) == ("pending", 3, last)
    _just_before(effects, last + CLEANUP_RETRY_SECONDS, earlier=1)
    assert effects.service.recover_pending() == (0, 1)
    assert not effects.recovery.exists(cover.plan.plan_id)


def test_status_lists_at_most_64_exhausted_cleanups(
    effects: _EffectEnvironment,
) -> None:
    """#2211: the status read of cleanups tried again daily is bounded, so a
    store with more of them lists 64 and keeps the snapshot under the
    aggregate's signal cap. The status read joins nothing, so bare rows with
    foreign keys off stand in for 65 exhausted cleanups."""
    connection = effects.repository._connection
    connection.execute("PRAGMA foreign_keys=OFF")
    try:
        with connection:
            connection.executemany(
                "INSERT INTO field_effect_cleanups VALUES(?,'pending',3,1,'{}')",
                [(f"plan-{index}",) for index in range(65)],
            )
    finally:
        connection.execute("PRAGMA foreign_keys=ON")
    signals = cast(
        "list[dict[str, object]]",
        effects.repository.operational_snapshot()["signals"],
    )
    incidents = [
        value
        for value in aggregate_incidents(signals)
        if value.cause == "cleanup_retry"
    ]
    assert [value.count for value in incidents] == [64]


def test_status_lists_exhausted_cleanups_as_automatic_recovery(
    effects: _EffectEnvironment,
) -> None:
    """#2211: signed-in status counts each cleanup tried again daily in one
    runtime `cleanup_retry` incident; it is not an owner stop, so the owner
    word stays ok. A cleanup with attempts left, or one completed, is not
    listed."""
    exhausted = [_failed_cleanup(effects, suffix) for suffix in ("1", "2")]
    _failed_cleanup(effects, "3", failures=2)
    _failed_cleanup(effects, "4", failures=1)
    completed = _plan(effects, "cover", None, "cover_" + "5" * 64, "5")
    assert effects.service.apply(completed.plan.plan_id).state == "verified"
    assert _cleanup_row(effects, completed.plan.plan_id)[0] == "completed"

    signals = cast(
        "list[dict[str, object]]",
        effects.repository.operational_snapshot()["signals"],
    )
    listed = [value for value in signals if value["cause"] == "cleanup_retry"]
    assert listed == [
        {
            "category": None,
            "cause": "cleanup_retry",
            "connection": None,
            "field": None,
            "kind": "automatic_recovery",
            "library": None,
            "scope": "runtime",
            "work_id": None,
        }
    ] * len(exhausted)
    incidents = [
        value
        for value in aggregate_incidents(signals)
        if value.cause == "cleanup_retry"
    ]
    assert [(value.kind, value.scope, value.count) for value in incidents] == [
        ("automatic_recovery", "runtime", 2)
    ]
    assert not needs_owner(aggregate_incidents(signals))
    assert "cleanup_retry" not in {
        value["cause"] for value in effects.repository.owner_stop_snapshot()["signals"]
    }
    status = OperationalStatus(
        snapshot=effects.repository.operational_snapshot,
        timings=Mock(**{"list.return_value": ()}),
        owner_stops=effects.repository.owner_stop_snapshot,
    )
    status.start()
    assert status.owner_word() == "ok"
    summary = cast("dict[str, object]", status.status()["summary"])
    assert summary["needs_owner"] is False
    assert summary["automatic_recovery"] == 1
    # Once a daily try succeeds, it is no longer listed.
    effects.recovery.fail_remove_next = False
    last = max(_cleanup_row(effects, value.plan.plan_id)[2] for value in exhausted)
    _just_before(effects, last + CLEANUP_RETRY_SECONDS)
    effects.service.run_pending_cleanups()
    assert not [
        value
        for value in effects.repository.operational_snapshot()["signals"]
        if value["cause"] == "cleanup_retry"
    ]


def test_exact_current_schema_rejects_drift(effects: _EffectEnvironment) -> None:
    effects.repository.close()
    path = Path(effects.temporary.name) / "effects.sqlite"
    connection = sqlite3.connect(path)
    connection.execute("ALTER TABLE field_effects ADD COLUMN drift TEXT")
    connection.commit()
    connection.close()
    with pytest.raises(MetadataReportError):
        open_repository(path, create=False)
    effects.repository = open_repository(Path(effects.temporary.name) / "fresh.sqlite")


def test_existing_database_rejects_extra_operation_members_without_mutation(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="5")
    raw = operation.to_data()
    raw["legacy"] = True
    _corrupt_and_reject(
        effects,
        "UPDATE field_effects SET document=? WHERE plan_id=?",
        (json.dumps(raw), operation.plan.plan_id),
    )


def test_existing_database_rejects_row_document_mismatch(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="6")
    _corrupt_and_reject(
        effects,
        "UPDATE field_effects SET work_id='other-work' WHERE plan_id=?",
        (operation.plan.plan_id,),
    )


def test_existing_database_rejects_malformed_persisted_action(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="7")
    effects.target.ambiguous_next = "desired"
    effects.service.apply(operation.plan.plan_id)
    row = effects.repository._connection.execute(
        "SELECT action_id,document FROM field_effect_actions WHERE plan_id=?",
        (operation.plan.plan_id,),
    ).fetchone()
    raw = json.loads(row[1])
    raw["unknown"] = "legacy"
    _corrupt_and_reject(
        effects,
        "UPDATE field_effect_actions SET document=? WHERE action_id=?",
        (json.dumps(raw), row[0]),
    )


def test_existing_database_rejects_boolean_action_attempt(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="9")
    effects.target.ambiguous_next = "desired"
    effects.service.apply(operation.plan.plan_id)
    row = effects.repository._connection.execute(
        "SELECT action_id,document FROM field_effect_actions WHERE plan_id=?",
        (operation.plan.plan_id,),
    ).fetchone()
    raw = json.loads(row[1])
    raw["attempt"] = True
    _corrupt_and_reject(
        effects,
        "UPDATE field_effect_actions SET document=? WHERE action_id=?",
        (json.dumps(raw), row[0]),
    )


@pytest.mark.parametrize("read", ("removed", "completed"), ids=("removed", "completed"))
def test_existing_database_rejects_a_reconciling_plan_without_its_pending_read(
    effects: _EffectEnvironment, read: str
) -> None:
    operation = _plan(effects, suffix="c")
    effects.target.after_apply = lambda plan: effects.target.drift(
        plan, "synthetic-third-value"
    )
    assert effects.service.apply(operation.plan.plan_id).state == "reconciling"
    action_id, document = effects.repository._connection.execute(
        "SELECT action_id,document FROM field_effect_actions WHERE plan_id=? "
        "AND kind='targeted_read' AND state='pending'",
        (operation.plan.plan_id,),
    ).fetchone()
    if read == "removed":
        _corrupt_and_reject(
            effects,
            "DELETE FROM field_effect_actions WHERE action_id=?",
            (action_id,),
        )
    else:
        raw = json.loads(document)
        raw["state"] = "completed"
        _corrupt_and_reject(
            effects,
            "UPDATE field_effect_actions SET state='completed',document=? "
            "WHERE action_id=?",
            (canonical_json(raw), action_id),
        )


def test_existing_database_rejects_boolean_event_sequence(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="a")
    path = Path(effects.temporary.name) / "effects.sqlite"
    effects.repository.close()
    connection = sqlite3.connect(path)
    trigger = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' "
        "AND name='field_effect_events_no_update'"
    ).fetchone()[0]
    connection.execute("DROP TRIGGER field_effect_events_no_update")
    row = connection.execute(
        "SELECT event_id,document FROM field_effect_events WHERE plan_id=?",
        (operation.plan.plan_id,),
    ).fetchone()
    raw = json.loads(row[1])
    raw["sequence"] = True
    connection.execute(
        "UPDATE field_effect_events SET document=? WHERE event_id=?",
        (json.dumps(raw), row[0]),
    )
    connection.execute(trigger)
    connection.commit()
    connection.close()
    with pytest.raises(MetadataReportError):
        open_repository(path, create=False)
    effects.repository = open_repository(Path(effects.temporary.name) / "fresh.sqlite")
    effects.service._repository = effects.repository


def _corrupt_and_reject(
    effects: _EffectEnvironment, statement: str, parameters: tuple[object, ...]
) -> None:
    path = Path(effects.temporary.name) / "effects.sqlite"
    effects.repository.close()
    connection = sqlite3.connect(path)
    connection.execute(statement, parameters)
    connection.commit()
    connection.close()
    with pytest.raises(MetadataReportError):
        open_repository(path, create=False)
    effects.repository = open_repository(Path(effects.temporary.name) / "fresh.sqlite")
    effects.service._repository = effects.repository


def test_authenticated_api_uses_the_same_service_and_blocks_anonymous_mutation(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="b")
    root = Path(effects.temporary.name)
    password = root / "owner.hash"
    password.write_text(PasswordHasher().hash("correct horse"), encoding="utf-8")
    os.chmod(password, 0o600)
    app = create_transport_test_app(
        effects.repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin="https://review.test",
            owner_password_hash_file=str(password),
            session_lifetime_seconds=600,
        ),
        clock=effects.clock,
        field_application=effects.service,
    )
    with TestClient(app, base_url="https://review.test") as client:
        route = f"/api/v1/field-effects/{operation.plan.plan_id}/apply"
        assert (
            client.post(route, headers={"Origin": "https://review.test"}).status_code
            == 401
        )
        login = client.post(
            "/api/v1/session/login",
            json={"password": "correct horse"},
            headers={"Origin": "https://review.test"},
        )
        assert login.status_code == 200
        response = client.post(
            route,
            headers={
                "Origin": "https://review.test",
                "X-CSRF-Token": login.json()["csrf_token"],
                "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "verified"
        status = client.get(f"/api/v1/field-effects/{operation.plan.plan_id}")
        assert status.json()["state"] == "verified"


def test_web_maps_permanent_refusals_to_conflict_and_outages_to_unavailable(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="f")
    root = Path(effects.temporary.name)
    password = root / "conflict-owner.hash"
    password.write_text(PasswordHasher().hash("correct horse"), encoding="utf-8")
    os.chmod(password, 0o600)
    app = create_transport_test_app(
        effects.repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin="https://review.test",
            owner_password_hash_file=str(password),
            session_lifetime_seconds=600,
        ),
        clock=effects.clock,
        field_application=effects.service,
    )
    # 409 is every code meaning the recorded state refuses this effect, which a
    # decision resolves and a retry never does; 503 is every code meaning the
    # machinery could not answer. `capability`, `authority` and `consent` are
    # permanent refusals and moved from the second to the first.
    expected = {
        "authority": 409,
        "capability": 409,
        "claim_conflict": 409,
        "consent": 409,
        "draining": 409,
        "paused": 409,
        "transition_conflict": 409,
        "cover_recovery": 503,
        "persistence": 503,
        # Both undeclared-seam fallbacks must stay out of the conflict set:
        # neither read the recorded state, so neither may assert it refused.
        "consent_unavailable": 503,
        "decision_value": 503,
        "not_found": 404,
    }
    observed: dict[str, int] = {}
    bodies: dict[str, object] = {}
    route = f"/api/v1/field-effects/{operation.plan.plan_id}/apply"
    with TestClient(app, base_url="https://review.test") as client:
        login = client.post(
            "/api/v1/session/login",
            json={"password": "correct horse"},
            headers={"Origin": "https://review.test"},
        )
        assert login.status_code == 200
        headers = {
            "Origin": "https://review.test",
            "X-CSRF-Token": login.json()["csrf_token"],
            "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
        }
        for code in expected:

            def refuse(plan_id: str, code: str = code) -> None:
                raise GuardedApplicationError(code)

            with patch.object(effects.service, "apply", refuse):
                response = client.post(route, headers=headers)
            observed[code] = response.status_code
            bodies[code] = response.json()["error"]

    assert observed == expected
    # The code itself is untouched: only the status it maps to moved.
    assert bodies == {code: {"code": code} for code in expected}


def test_web_pause_and_resume_bound_persistence_failures(
    effects: _EffectEnvironment,
) -> None:
    repository = effects.repository

    class FailingControlRepository:
        def __getattr__(self, name: str):
            return getattr(repository, name)

        def set_field_effect_paused(self, paused: bool, changed_at: int) -> None:
            raise FieldEffectError("persistence")

    failing = FailingControlRepository()
    effects.service._repository = failing
    root = Path(effects.temporary.name)
    password = root / "failing-control-owner.hash"
    password.write_text(PasswordHasher().hash("correct horse"), encoding="utf-8")
    os.chmod(password, 0o600)
    app = create_transport_test_app(
        failing,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin="https://review.test",
            owner_password_hash_file=str(password),
            session_lifetime_seconds=600,
        ),
        clock=effects.clock,
        field_application=effects.service,
    )
    with TestClient(app, base_url="https://review.test") as client:
        login = client.post(
            "/api/v1/session/login",
            json={"password": "correct horse"},
            headers={"Origin": "https://review.test"},
        )
        assert login.status_code == 200
        headers = {
            "Origin": "https://review.test",
            "X-CSRF-Token": login.json()["csrf_token"],
            "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
        }
        for action in ("pause", "resume"):
            response = client.post(f"/api/v1/field-effects/{action}", headers=headers)
            assert response.status_code == 503
            assert response.json() == {
                "error": {"code": "persistence"},
                "schema_version": "review-error-v1",
            }


def test_web_field_effect_and_review_reads_share_one_repository_lock(
    effects: _EffectEnvironment,
) -> None:
    operation = _plan(effects, suffix="c")
    entered = threading.Event()
    release = threading.Event()
    library_entered = threading.Event()
    repository = effects.repository

    class BlockingRepository:
        def __getattr__(self, name: str):
            return getattr(repository, name)

        def get_field_effect(self, plan_id: str):
            entered.set()
            if not release.wait(2):
                raise RuntimeError("test release timeout")
            return repository.get_field_effect(plan_id)

        def read_review_library(
            self,
            search,
            limit,
            offset,
            attention,
            library_labels=(),
            validated=None,
            now=0,
        ):
            library_entered.set()
            return repository.read_review_library(
                search, limit, offset, attention, library_labels, validated, now
            )

    blocking = BlockingRepository()
    effects.service._repository = blocking
    root = Path(effects.temporary.name)
    password = root / "serialized-owner.hash"
    password.write_text(PasswordHasher().hash("correct horse"), encoding="utf-8")
    os.chmod(password, 0o600)
    app = create_transport_test_app(
        blocking,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin="https://review.test",
            owner_password_hash_file=str(password),
            session_lifetime_seconds=600,
        ),
        clock=effects.clock,
        field_application=effects.service,
    )
    responses: dict[str, Any] = {}
    with TestClient(app, base_url="https://review.test") as client:
        login = client.post(
            "/api/v1/session/login",
            json={"password": "correct horse"},
            headers={"Origin": "https://review.test"},
        )
        assert login.status_code == 200

        status_thread = threading.Thread(
            target=lambda: responses.setdefault(
                "status", client.get(f"/api/v1/field-effects/{operation.plan.plan_id}")
            )
        )
        library_thread = threading.Thread(
            target=lambda: responses.setdefault(
                "library", client.get("/api/v1/library")
            )
        )
        status_thread.start()
        assert entered.wait(1)
        library_thread.start()
        assert not library_entered.wait(0.1)
        release.set()
        status_thread.join(2)
        library_thread.join(2)
        assert not status_thread.is_alive()
        assert not library_thread.is_alive()
        assert library_entered.is_set()
        assert responses["status"].status_code == 200
        assert responses["library"].status_code == 200


def test_activity_reader_uses_a_separate_connection_during_a_held_writer(
    effects: _EffectEnvironment,
) -> None:
    """The Activity reader is not a second transaction on preparation's owner."""
    _plan(effects, suffix="c")
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    writer_held = threading.Event()
    release_writer = threading.Event()
    completed = threading.Event()
    result: dict[str, object] = {}

    def hold_writer() -> None:
        effects.repository._connection.execute("BEGIN IMMEDIATE")
        writer_held.set()
        assert release_writer.wait(2)
        effects.repository._connection.rollback()

    def read_activity() -> None:
        result.update(
            reader.field_effect_activity_page(
                search=None,
                event_type="all",
                occurred_after=0,
                page=1,
                page_size=25,
            )
        )
        completed.set()

    writer = threading.Thread(target=hold_writer)
    activity = threading.Thread(target=read_activity)
    try:
        writer.start()
        assert writer_held.wait(1)
        activity.start()
        assert completed.wait(1)
        assert reader._connection is not effects.repository._connection
        assert result["events"]
        assert not reader._connection.in_transaction
    finally:
        release_writer.set()
        writer.join(2)
        activity.join(2)
        reader.close()
    assert not writer.is_alive()
    assert not activity.is_alive()


def test_activity_projection_bounds_delete_journal_pending_writer_convoy(
    effects: _EffectEnvironment,
) -> None:
    """A pending DELETE-journal writer fails Activity in under one second."""

    plan = _plan(effects, suffix="e")
    reader_a = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    reader_c = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    from mechanical_librarian.adapters.persistence.activity_facts import (
        ActivityFactStore,
    )

    reader_c.configure_activity_page_reader(
        ActivityFactStore(effects.database_path.with_name("activity-facts.sqlite"))
    )
    reader_c.initialize_activity_facts()
    writer_ready = threading.Event()
    writer_committed = threading.Event()
    writer_errors: list[BaseException] = []
    activity_result: dict[str, object] = {}

    def pending_writer() -> None:
        connection = sqlite3.connect(effects.database_path, isolation_level=None)
        try:
            connection.execute("PRAGMA busy_timeout=8000")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE field_effects SET updated_at=updated_at WHERE plan_id=?",
                (plan.plan.plan_id,),
            )
            writer_ready.set()
            connection.commit()
            writer_committed.set()
        except BaseException as error:
            writer_errors.append(error)
        finally:
            connection.close()

    writer = threading.Thread(target=pending_writer)
    try:
        assert reader_a._connection.execute("PRAGMA journal_mode").fetchone() == (
            "delete",
        )
        reader_a._connection.execute("BEGIN")
        reader_a._connection.execute("SELECT 1 FROM field_effects LIMIT 1").fetchone()
        writer.start()
        assert writer_ready.wait(1)
        # Readiness precedes COMMIT: prove the writer has reached PENDING,
        # where a new reader is refused, before timing the Activity read.
        with closing(
            sqlite3.connect(effects.database_path, timeout=0, isolation_level=None)
        ) as probe:
            deadline = time.monotonic() + 1
            while True:
                try:
                    with closing(
                        probe.execute("SELECT 1 FROM field_effects LIMIT 1")
                    ) as cursor:
                        cursor.fetchone()
                except sqlite3.OperationalError as error:
                    assert error.sqlite_errorcode == sqlite3.SQLITE_BUSY
                    break
                assert time.monotonic() < deadline
        started = time.monotonic()
        with pytest.raises(FieldEffectError, match="^persistence$") as raised:
            reader_c.field_effect_activity_page(
                search=None,
                event_type="all",
                occurred_after=0,
                page=1,
                page_size=25,
            )
        elapsed = time.monotonic() - started
        cause = raised.value.__cause__
        assert isinstance(cause, sqlite3.OperationalError)
        assert reader_c._field_effect_activity._activity_facts is not None
        activity_result.update(
            {
                "elapsed": elapsed,
                "sqlite_errorcode": cause.sqlite_errorcode,
                "sqlite_errorname": cause.sqlite_errorname,
            }
        )
    finally:
        if reader_a._connection.in_transaction:
            reader_a._connection.rollback()
        writer.join(9)
        reader_a.close()
        reader_c.close()
    assert writer_errors == []
    assert writer_committed.is_set()
    assert cast(float, activity_result["elapsed"]) < 1
    assert activity_result["sqlite_errorcode"] == sqlite3.SQLITE_BUSY
    assert activity_result["sqlite_errorname"] == "SQLITE_BUSY"


def _await_pending_writer(database_path: Path) -> None:
    """Wait until the writer's commit holds PENDING, so new reads are refused.

    ``writer_ready`` fires before ``commit()`` is called; until the commit
    takes PENDING a fresh read still succeeds, so a loaded runner could read
    on the first attempt and never exercise the busy retry.
    """

    deadline = time.monotonic() + 5
    while True:
        probe = sqlite3.connect(database_path, timeout=0, isolation_level=None)
        try:
            probe.execute("SELECT 1 FROM field_effects LIMIT 1").fetchone()
        except sqlite3.OperationalError as error:
            if "locked" in str(error):
                return
            raise
        finally:
            probe.close()
        assert time.monotonic() < deadline, "the writer never reached PENDING"
        time.sleep(0.005)


def _activity_read_after_short_delete_journal_convoy(
    effects: _EffectEnvironment,
    plan: FieldEffectOperation,
    *,
    method_name: str,
    call: Callable[[SQLiteMetadataReportRepository], object],
) -> object:
    """Read while a commit waits, and let it finish at the read's second attempt.

    The retry is what is proved here, so its window is widened past any
    runner's delay. The shipped window's bound has its own test, above.
    """

    reader_a = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    reader_c = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    reader_c.configure_activity_page_reader()
    writer_ready = threading.Event()
    writer_committed = threading.Event()
    retried = threading.Event()
    writer_errors: list[BaseException] = []
    attempts = [0]
    projection = reader_c._field_effect_activity
    assert projection._activity_page_busy_retry_seconds > 0
    projection._activity_page_busy_retry_seconds = 30.0
    original = getattr(projection, method_name)

    def counted(*arguments, **keywords):
        attempts[0] += 1
        if attempts[0] >= 2:
            retried.set()
        return original(*arguments, **keywords)

    def pending_writer() -> None:
        connection = sqlite3.connect(effects.database_path, isolation_level=None)
        try:
            connection.execute("PRAGMA busy_timeout=8000")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE field_effects SET updated_at=updated_at WHERE plan_id=?",
                (plan.plan.plan_id,),
            )
            writer_ready.set()
            connection.commit()
            writer_committed.set()
        except BaseException as error:
            writer_errors.append(error)
        finally:
            connection.close()

    def release_reader() -> None:
        # The convoy is held until the read has come back for a second attempt,
        # not for a fixed time: a loaded runner can begin the read after any
        # delay and never need the retry, or commit too late for its window.
        retried.wait(20)
        reader_a._connection.rollback()

    writer = threading.Thread(target=pending_writer)
    release = threading.Thread(target=release_reader)
    with patch.object(projection, method_name, counted):
        try:
            assert reader_a._connection.execute("PRAGMA journal_mode").fetchone() == (
                "delete",
            )
            reader_a._connection.execute("BEGIN")
            reader_a._connection.execute(
                "SELECT 1 FROM field_effects LIMIT 1"
            ).fetchone()
            writer.start()
            assert writer_ready.wait(1)
            _await_pending_writer(effects.database_path)
            release.start()
            result = call(reader_c)
        finally:
            retried.set()
            if reader_a._connection.in_transaction:
                reader_a._connection.rollback()
            release.join(2)
            writer.join(9)
            reader_a.close()
            reader_c.close()
    assert writer_errors == []
    assert writer_committed.is_set()
    assert attempts[0] >= 2
    return result


def test_activity_projection_retries_a_short_delete_journal_convoy(
    effects: _EffectEnvironment,
) -> None:
    """A bounded busy retry returns the current Activity page after writer commit."""

    result = cast(
        "dict[str, object]",
        _activity_read_after_short_delete_journal_convoy(
            effects,
            _plan(effects, suffix="f"),
            method_name="_field_effect_activity_page_once",
            call=lambda reader: reader.field_effect_activity_page(
                search=None,
                event_type="all",
                occurred_after=0,
                page=1,
                page_size=25,
            ),
        ),
    )
    assert result["events"]


def test_activity_backup_readiness_retries_a_short_delete_journal_convoy(
    effects: _EffectEnvironment,
) -> None:
    """Contention is retried before Activity reports backup readiness false."""

    assert (
        _activity_read_after_short_delete_journal_convoy(
            effects,
            _plan(effects, suffix="0"),
            method_name="_field_effect_backup_ready_once",
            call=lambda reader: reader.field_effect_backup_ready(),
        )
        is True
    )


def test_activity_transitions_retry_a_short_delete_journal_convoy(
    effects: _EffectEnvironment,
) -> None:
    """Event expansion applies the same bounded retry as the Activity page."""

    plan = _plan(effects, suffix="b")
    event_id = effects.repository._connection.execute(
        "SELECT event_id FROM field_effect_events WHERE plan_id=? AND sequence=1",
        (plan.plan.plan_id,),
    ).fetchone()[0]
    transitions = cast(
        "tuple[dict[str, object], ...]",
        _activity_read_after_short_delete_journal_convoy(
            effects,
            plan,
            method_name="_field_effect_activity_transitions_once",
            call=lambda reader: reader.field_effect_activity_transitions(event_id),
        ),
    )
    assert [event["state"] for event in transitions] == ["planned"]


@pytest.mark.parametrize("configured", [False, True])
def test_activity_projection_stamps_inside_snapshot_and_validates_a_cache_hit_once(
    effects: _EffectEnvironment,
    configured: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A miss stamps its snapshot; a hit performs only one current check.

    Configured, the start-up check builds the facts before the reads, and
    the reads render nothing: the sweep's re-render, which renders stored
    facts again by design (ADR-0117), is turned off to count that.
    """

    _plan(effects, suffix="d")
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    if configured:
        from mechanical_librarian.adapters.persistence.activity_facts import (
            ActivityFactStore,
        )

        reader.configure_activity_page_reader(
            ActivityFactStore(effects.database_path.with_name("activity-facts.sqlite"))
        )
        reader.initialize_activity_facts()
        from mechanical_librarian.adapters.persistence import activity_facts

        monkeypatch.setattr(activity_facts, "_RERENDER_FACTS", 0)
    projection = reader._field_effect_activity
    original_revision = projection._activity_projection_revision
    original_page = projection._field_effect_activity_page_uncached
    revision_transactions: list[bool] = []
    page_calls = [0]

    def observed_revision() -> tuple[int, int]:
        revision_transactions.append(projection._connection.in_transaction)
        return original_revision()

    def counted_page(
        **query: object,
    ) -> tuple[
        dict[str, object], tuple[int, int], int | None, tuple[int, int, int, int]
    ]:
        page_calls[0] += 1
        return original_page(**query)

    with (
        patch.object(projection, "_activity_projection_revision", observed_revision),
        patch.object(projection, "_field_effect_activity_page_uncached", counted_page),
    ):
        try:
            result = reader.field_effect_activity_page(
                search=None,
                event_type="all",
                occurred_after=0,
                page=1,
                page_size=25,
            )
            if configured:
                from mechanical_librarian.domain.activity_records import (
                    ReadableActivityEvent,
                )

                assert result["report_documents"] == {}
                assert all(
                    type(event) is ReadableActivityEvent for event in result["events"]
                )
            else:
                assert {
                    key: value.to_json()
                    for key, value in result.pop("validated_reports").items()
                } == result["report_documents"]
            assert (
                reader.field_effect_activity_page(
                    search=None,
                    event_type="all",
                    occurred_after=0,
                    page=1,
                    page_size=25,
                )
                == result
            )
        finally:
            reader.close()
    assert result["events"]
    assert page_calls == [0 if configured else 1]
    # Configured, each read samples the revision once, inside its snapshot.
    assert revision_transactions == ([True, True] if configured else [True, False])


def test_activity_projection_never_retries_a_nonbusy_error(
    effects: _EffectEnvironment,
) -> None:
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    reader.configure_activity_page_reader()
    assert reader._connection.execute("PRAGMA query_only").fetchone() == (1,)
    with pytest.raises(sqlite3.OperationalError) as refused:
        reader._connection.execute("DELETE FROM field_effect_events WHERE 0")
    assert refused.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
    attempts = [0]

    def unavailable_page(**_query):
        attempts[0] += 1
        try:
            raise sqlite3.OperationalError()
        except sqlite3.OperationalError as error:
            raise FieldEffectError("persistence") from error

    with patch.object(
        reader._field_effect_activity,
        "_field_effect_activity_page_once",
        unavailable_page,
    ):
        try:
            with pytest.raises(FieldEffectError, match="^persistence$"):
                reader.field_effect_activity_page(
                    search=None,
                    event_type="all",
                    occurred_after=0,
                    page=1,
                    page_size=25,
                )
        finally:
            reader.close()
    assert attempts == [1]


@pytest.mark.parametrize(
    "field,category,option,reordered",
    (
        ("title", "title_layout", "preserve", False),
        ("title", "title_layout", "title_and_subtitle", False),
        ("authors", "contributor_names", "preserve", False),
        ("authors", "contributor_names", "canonical", False),
        # A recording's authors in another order preserve the target (#1252).
        ("authors", "contributor_names", "preserve", True),
        ("authors", "contributor_names", "canonical", True),
    ),
)
def test_audiobook_title_author_preservation_is_one_durable_no_change(
    effects: _EffectEnvironment,
    field: str,
    category: str,
    option: str,
    reordered: bool,
) -> None:
    from mechanical_librarian.domain.audiobook_corroboration import (
        admitted_audiobook_identity,
    )
    from mechanical_librarian.domain.metadata_report import (
        TargetDestination,
        TargetField,
        TargetFieldState,
    )

    report = (
        synthetic_audiobook_bibliographic_report(
            source_authors=("A Writer", "B Writer"),
            target_authors=("B Writer", "A Writer"),
        )
        if reordered
        else synthetic_audiobook_bibliographic_report()
    )
    assert admitted_audiobook_identity(report)
    fields = tuple(
        TargetField(item.destination, TargetFieldState.VALUE, "Synthetic Journey")
        if item.destination is TargetDestination.TITLE
        else item
        for item in report.target.fields
    )
    report = MetadataReport.create(
        target=replace(report.target, fields=fields),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        audio=report.audio,
    )
    identity = f"{category}:{option}:audiobook_{field}_preserve"
    with patch.object(
        audiobook_decision_qualification,
        "F46_PASSING_AUTOMATIC_OPTIONS",
        audiobook_decision_qualification.F46_PASSING_AUTOMATIC_OPTIONS | {identity},
    ):
        case_id, _ = publish_audiobook_preview(
            effects.repository, report, (category,), selected_options={category: option}
        )
        effects.repository.persist_shadow_outcome(case_id, 4)
        documents = effects.repository.get_review_case_decisions(case_id)
        assert len(documents) == 1
        decision = AutomaticDecision.from_json(documents[0])
        assert decision.destination == field and decision.outcome == "keep_current"
        assert decision.policy_option == f"{option}:audiobook_{field}_preserve"
        authority = PersistedFieldEffectAuthority(effects.repository)
        lane = ContinuousGuardedApplication(
            effects.repository,
            {("primary", "audio"): effects.service},
            {("primary", "audio"): effects.capabilities},
            authority,
            (("primary", "audio"),),
            effects.clock,
            lambda *_: None,
        )
        with patch.object(
            authority,
            "resolve",
            side_effect=AssertionError("no-change reached effect guards"),
        ):
            assert lane.schedule() == lane.schedule() == 0
        assert effects.target._values == {}
        assert effects.repository.pending_field_effect_decision_documents(100) == ()
        assert effects.repository.pending_field_effect_decision_counts() == ()
        assert effects.repository._connection.execute(
            "SELECT COUNT(*) FROM field_effects"
        ).fetchone() == (0,)
        events = effects.repository._connection.execute(
            "SELECT decision_id,destination,event_id FROM field_effect_no_changes"
        ).fetchall()
        assert len(events) == 1 and events[0][:2] == (decision.decision_id, field)
        effects.repository.close()
        effects.repository = open_repository(effects.database_path)
        assert effects.repository.get_review_case_decisions(case_id) == documents
        assert (
            effects.repository._connection.execute(
                "SELECT decision_id,destination,event_id FROM field_effect_no_changes"
            ).fetchall()
            == events
        )


def test_no_change_identity_is_canonical_and_closed() -> None:
    values = dict(
        decision_id="automatic_decision_" + "a" * 64,
        review_case_id="review_case_" + "b" * 64,
        report_id="report_" + "c" * 64,
        connection="primary",
        library="ebooks",
        work_id="item-1",
        destination="title",
        target_fingerprint="d" * 64,
        target_version="e" * 64,
        occurred_at=17,
    )
    first = FieldEffectNoChange.create(**values)
    replay = FieldEffectNoChange.create(**{**values, "occurred_at": 18})
    assert first.event_id == replay.event_id
    assert first.occurred_at != replay.occurred_at
    assert first.origin == "automatic_policy"
    assert first.event_id.startswith("field_effect_no_change_")
    with pytest.raises(FieldEffectError, match="invalid_no_change"):
        FieldEffectNoChange.create(**{**values, "destination": "unknown"})


def test_service_tokens_accept_realistic_opaque_ids_but_remain_bounded() -> None:
    authority = EffectAuthority(
        "human_decision_" + "a" * 64,
        "review_case_" + "b" * 64,
        "c" * 64,
        "fake_service",
        "human",
        "candidate",
        None,
        None,
    )
    consent = EffectConsent.create(
        connection="primary",
        library="books",
        destination="title",
        envelope_identity="a" * 64,
        granted_at=1,
    )

    def create(work_id: object, target_version: object) -> FieldEffectPlan:
        return FieldEffectPlan.create(
            connection="primary",
            library="books",
            work_id=work_id,
            destination="title",
            pre_value="Old",
            desired_value="New",
            target_fingerprint="c" * 64,
            target_version=target_version,
            dependency_digests=(DEPENDENCY,),
            authority=authority,
            consent=consent,
            capability_digest=CAPABILITY,
            created_at=1,
        )

    plan = create("65f12ab90d42c7e81934beef/+opaque", "d" * 64)
    assert plan.work_id == "65f12ab90d42c7e81934beef/+opaque"
    assert plan.target_version == "d" * 64
    for work_id, target_version in (
        ("item\nheader", "v1"),
        ("item\x00suffix", "v1"),
        ("x" * 1025, "v1"),
        ("item-1", "v" * 1025),
        ("item-1", "   "),
        ("item-1", "\ud800"),
        (True, "v1"),
    ):
        with pytest.raises(FieldEffectError):
            create(work_id, target_version)


@pytest.mark.parametrize(
    ("destination", "value", "refusal"),
    (
        ("title", "A", None),
        ("description", "x" * 32_768, None),
        ("description", "\u00e9" * 16_384, None),
        ("title", "", "invalid_value"),
        ("description", "x" * 32_769, "invalid_value"),
        ("description", "\u00e9" * 16_384 + "x", "invalid_value"),
        ("audiobook_title", "A", "unsupported_destination"),
    ),
    ids=(
        "one-byte",
        "longest",
        "longest-multibyte",
        "empty",
        "one-byte-over",
        "multibyte-over",
        "unknown-destination",
    ),
)
def test_a_text_value_is_bounded_in_utf8_bytes(
    destination: str, value: str, refusal: str | None
) -> None:
    if refusal is None:
        assert validate_effect_value(destination, value) == value
        return
    with pytest.raises(FieldEffectError) as refused:
        validate_effect_value(destination, value)
    assert refused.value.code == refusal


def test_a_normalized_list_value_does_not_share_the_callers_list() -> None:
    names = ["A"]
    normalized = validate_effect_value("authors", names)
    names.append("B")
    assert normalized == ["A"]


def _consent(**changes: object) -> EffectConsent:
    values: dict[str, Any] = {
        "connection": "primary",
        "library": "books",
        "destination": "title",
        "envelope_identity": "a" * 64,
        "granted_at": 0,
    }
    return EffectConsent.create(**{**values, **changes})


@pytest.mark.parametrize(
    ("member", "invalid"),
    (
        ("connection", "Primary"),
        ("library", ""),
        ("destination", "audiobook_title"),
        ("envelope_identity", "A" * 64),
        ("granted_at", -1),
    ),
    ids=("connection", "library", "destination", "envelope", "granted-at"),
)
def test_a_consent_refuses_each_invalid_member_alone(
    member: str, invalid: object
) -> None:
    assert _consent().granted_at == 0
    with pytest.raises(FieldEffectError) as refused:
        _consent(**{member: invalid})
    assert refused.value.code == "invalid_consent"


def test_series_is_one_atomic_destination_and_state_machine_rejects_skips() -> None:
    authority = EffectAuthority(
        "human_decision_" + "a" * 64,
        "review_case_" + "b" * 64,
        "c" * 64,
        "fake_service",
        "human",
        "candidate",
        None,
        None,
    )
    consent = EffectConsent.create(
        connection="primary",
        library="books",
        destination="series",
        envelope_identity="a" * 64,
        granted_at=1,
    )
    plan = FieldEffectPlan.create(
        connection="primary",
        library="books",
        work_id="book-1",
        destination="series",
        pre_value=[{"name": "Old", "sequence": "1"}],
        desired_value=[{"name": "New", "sequence": "2"}],
        target_fingerprint="c" * 64,
        target_version="v1",
        dependency_digests=(DEPENDENCY,),
        authority=authority,
        consent=consent,
        capability_digest=CAPABILITY,
        created_at=1,
    )
    operation = FieldEffectOperation(plan, updated_at=1)
    with pytest.raises(FieldEffectError):
        operation.transition("verified", at=2)

    for member, invalid in (
        ("attempt", True),
        ("updated_at", True),
        ("failure", False),
        ("claim_token", 1),
    ):
        raw = operation.to_data()
        raw[member] = invalid
        with pytest.raises(FieldEffectError):
            FieldEffectOperation.from_json(json.dumps(raw))
    raw = operation.to_data()
    raw["plan"]["created_at"] = True
    with pytest.raises(FieldEffectError):
        FieldEffectOperation.from_json(json.dumps(raw))
    raw = operation.to_data()
    raw["plan"]["consent"]["granted_at"] = True
    with pytest.raises(FieldEffectError):
        FieldEffectOperation.from_json(json.dumps(raw))


@pytest.mark.parametrize(
    "reason", ("field_unavailable", "insufficient_permission", "connection_unavailable")
)
def test_audiobook_pair_recovers_companion_after_schedule_cursor(
    audiobook_pair, reason
):
    pair = audiobook_pair
    lane = ContinuousGuardedApplication(
        pair.repo,
        {("primary", "audio"): pair.service},
        {("primary", "audio"): pair.env.capabilities},
        pair.authority,
        (("primary", "audio"),),
        pair.env.clock,
        lambda *_: None,
    )
    # The pair shares one `occurred_at`, so `ORDER BY occurred_at, decision_id`
    # breaks the tie on a content hash that includes the F46 qualification
    # digest: every re-pin re-rolls which member is visited first. The order is
    # incidental, so this reads it rather than pinning it. The pair plan forms
    # only at the title visit, so when title is visited first a transient
    # suspends `title` and same-page recovery needs the cursor restart that
    # `wake()` performs -- which production gets from the readiness poll.
    pending = pair.repo.pending_field_effect_decision_documents(100)
    visited = [AutomaticDecision.from_json(raw).destination for raw in pending]
    assert sorted(visited) == ["subtitle", "title"]
    first = visited[0]
    pair.env.capabilities.category = reason
    assert lane.schedule(limit=1) == 0
    assert pair.repo.field_effect_capability_suspension("primary", first) == reason
    pair.env.capabilities.category = "allowed"
    if first == "title":
        lane.wake()
    assert lane.schedule(limit=1) == 1
    assert pair.repo.field_effect_capability_suspension("primary", first) is None
    assert lane.schedule() == 0
    row = pair.repo._connection.execute("SELECT plan_id FROM field_effects").fetchone()
    assert row is not None
    result = pair.service.apply(row[0])
    assert result.state == "verified"
    assert pair.service.apply(row[0]).state == "verified"
    assert len(pair.patches()) == 1
    assert pair.patches()[0]["metadata"] == {
        "title": "Synthetic Journey",
        "subtitle": "A Tale of Courage",
    }
    pair.reopen()
    assert pair.repo.get_field_effect(row[0]).to_data() == result.to_data()
    events = [json.loads(raw) for raw in pair.repo.field_effect_event_documents(row[0])]
    assert len(events) == 4
    assert events[-1]["desired_value"] == "Synthetic Journey"
    assert events[-1]["subtitle_companion"]["desired_value"] == "A Tale of Courage"
    assert pair.repo.pending_field_effect_decision_documents(100) == ()


@pytest.mark.parametrize(
    "boundary", ("unexpected_effect_behavior", "denied", "paused", "owner", "consent")
)
def test_audiobook_pair_recovery_preserves_remaining_guards(audiobook_pair, boundary):
    pair = audiobook_pair
    lane = ContinuousGuardedApplication(
        pair.repo,
        {("primary", "audio"): pair.service},
        {("primary", "audio"): pair.env.capabilities},
        pair.authority,
        (("primary", "audio"),),
        pair.env.clock,
        lambda *_: None,
    )
    # The visited member is a hash tie-break (see the schedule-cursor test), and
    # recovering from a transient on the title visit needs the cursor restart
    # production gets from its readiness poll.
    visited = [
        AutomaticDecision.from_json(raw).destination
        for raw in pair.repo.pending_field_effect_decision_documents(100)
    ]
    pair.env.capabilities.category = "field_unavailable"
    assert lane.schedule(limit=1) == 0
    pair.env.capabilities.category = "allowed"
    if visited[0] == "title":
        lane.wake()
    if boundary == "unexpected_effect_behavior":
        pair.repo.suspend_field_effect_capability(
            scope="destination",
            connection="primary",
            destination="subtitle",
            reason=boundary,
            changed_at=pair.env.clock(),
        )
    elif boundary == "denied":
        pair.env.capabilities.category = "field_unavailable"
    elif boundary == "paused":
        pair.repo.set_field_effect_paused(True, pair.env.clock())
    elif boundary == "owner":
        _paired_owner_keep(pair, "subtitle")
    else:
        consent = pair.repo.current_field_effect_consent("primary", "audio", "subtitle")
        pair.repo.revoke_field_effect_consent(consent.consent_id, pair.env.clock())
    if boundary == "owner":
        # The owner's subtitle holds the pair: nothing plans or fails (#2875).
        assert lane.schedule() == 0
        assert _pair_states(pair) == []
        assert lane._failed_decision is None
    elif boundary == "paused":
        assert lane.schedule() == 1
        row = pair.repo._connection.execute(
            "SELECT plan_id FROM field_effects"
        ).fetchone()
        assert row is not None
        with pytest.raises(GuardedApplicationError, match="paused"):
            pair.service.apply(row[0])
    else:
        assert lane.schedule() == 0
    if boundary == "unexpected_effect_behavior":
        assert (
            pair.repo.field_effect_capability_suspension("primary", "subtitle")
            == boundary
        )
    assert pair.patches() == []
    assert pair.repo._connection.execute(
        "SELECT count(*) FROM field_effects WHERE state='verified'"
    ).fetchone() == (0,)


@pytest.mark.parametrize(
    "revoked, expected",
    [
        (None, ("retryable", "not_applied")),
        ("title", ("stale", "consent")),
        ("subtitle", ("stale", "consent")),
    ],
    ids=["consented", "title_revoked", "subtitle_revoked"],
)
def test_an_unwritten_pair_is_retried_only_while_both_consents_hold(
    audiobook_pair, revoked, expected
):
    """A pair whose outcome was unknown and that the service did not take is
    sent again only while each member's consent is current."""
    pair = audiobook_pair
    operation = pair.plan()
    assert operation.plan.subtitle_companion is not None
    plan_id = operation.plan.plan_id
    pair.repo.claim_field_effect(plan_id, "planned", "1" * 64, pair.env.clock())
    pair.repo.transition_field_effect(plan_id, "claimed", "applying", pair.env.clock())
    pair.repo.schedule_field_effect_reconciliation(
        plan_id, "applying", pair.env.clock()
    )
    if revoked is not None:
        consent = pair.repo.current_field_effect_consent("primary", "audio", revoked)
        pair.repo.revoke_field_effect_consent(consent.consent_id, pair.env.clock())

    result = pair.service.reconcile(plan_id)

    assert (result.state, result.failure) == expected
    assert pair.patches() == []


def test_a_held_subtitle_defers_its_paired_title_until_the_hold_lifts(audiobook_pair):
    """A held field's pending decisions plan once the hold lifts (#2188)."""
    pair = audiobook_pair
    lane = ContinuousGuardedApplication(
        pair.repo,
        {("primary", "audio"): pair.service},
        {("primary", "audio"): pair.env.capabilities},
        pair.authority,
        (("primary", "audio"),),
        pair.env.clock,
        lambda *_: None,
    )
    pair.repo.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="subtitle",
        reason="unexpected_effect_behavior",
        changed_at=pair.env.clock(),
    )
    assert lane.schedule() == 0
    lane._lift_expired_holds()
    assert (
        pair.repo.field_effect_capability_suspension("primary", "subtitle")
        == "unexpected_effect_behavior"
    )
    pair.env.clock.value += FIELD_HOLD_FIRST_SECONDS + 1
    lane._lift_expired_holds()
    assert pair.repo.field_effect_capability_suspension("primary", "subtitle") is None
    assert lane.schedule() == 1
    row = pair.repo._connection.execute(
        "SELECT plan_id FROM field_effects WHERE destination='title'"
    ).fetchone()
    assert row is not None
    # Held again before it is claimed, the paired title waits with it.
    pair.repo.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination="subtitle",
        reason="unexpected_effect_behavior",
        changed_at=pair.env.clock(),
    )
    assert pair.repo.field_effect_deferred(row[0])
    assert pair.repo.next_field_effect_plan_id(None) is None
    assert pair.repo.field_effect_activity_data(50)["counts"] == {}
    assert pair.patches() == []


def _pair_states(pair):
    return pair.repo._connection.execute(
        "SELECT destination,state,json_extract(document,'$.failure') FROM field_effects"
    ).fetchall()


def test_a_paired_title_waits_for_a_connection_its_subtitle_lost(audiobook_pair):
    """The title answers but its subtitle does not reach the service: the pair
    waits whole, and is written once in one request when it does (#1423)."""
    pair = audiobook_pair
    lane = _pair_lane(pair)
    observe = pair.env.capabilities.observe
    observed = set()

    def subtitle_lost(plan):
        observed.add((plan.work_id, plan.destination))
        if plan.destination == "subtitle":
            return CapabilityObservation("connection_unavailable", CAPABILITY, False)
        return observe(plan)

    pair.env.capabilities.observe = subtitle_lost
    for _ in range(3):
        lane._run_until_idle()
    assert _pair_states(pair) == []
    assert observed == {("item-1", "title"), ("item-1", "subtitle")}
    pair.env.capabilities.observe = observe
    for _ in range(2):
        lane._run_until_idle()
    assert _pair_states(pair) == [("title", "verified", None)]
    assert len(pair.patches()) == 1


def test_a_pair_released_by_a_lost_connection_keeps_its_subtitles_capability(
    audiobook_pair,
):
    """A pair its connection staled is planned again as it was, so a subtitle
    refused since then stops it through that refusal's own code (#1402)."""
    pair = audiobook_pair
    lane = _pair_lane(pair)
    assert lane.schedule() == 1
    pair.env.capabilities.category = "connection_unavailable"
    lane._run_until_idle()
    assert _pair_states(pair) == [("title", "stale", "connection")]
    pair.env.capabilities.category = "allowed"
    observe = pair.env.capabilities.observe

    def subtitle_refused(plan):
        if plan.destination == "subtitle":
            return CapabilityObservation("field_unavailable", CAPABILITY, True)
        return observe(plan)

    pair.env.capabilities.observe = subtitle_refused
    lane._run_until_idle()
    assert _pair_states(pair) == [("title", "stale", "capability")]
    assert pair.patches() == []


def test_a_subtitle_awaiting_its_read_back_holds_its_paired_title(audiobook_pair):
    """Neither member is planned while an earlier write of either one waits to
    be read back (#2200)."""
    pair = audiobook_pair
    lane = _pair_lane(pair)
    pending = pair.repo.field_effect_readback_pending
    pair.repo.field_effect_readback_pending = lambda *field: (
        field == ("primary", "audio", "item-1", "subtitle")
    )
    assert lane.schedule() == 0
    assert _pair_states(pair) == []
    pair.repo.field_effect_readback_pending = pending
    lane.wake()
    assert lane.schedule() == 1


def test_a_paired_title_waits_whole_for_a_changed_book_link(audiobook_pair):
    """A paired title and subtitle wait as one while their work's book link is
    unread, and are written in one request once it returns (#2246)."""
    pair = audiobook_pair
    operation = pair.plan()
    assert operation.plan.subtitle_companion is not None
    report = MetadataReport.from_json(pair.repo.get(pair.decisions["title"].report_id))
    set_link(pair.repo._connection, report, WORK_LINK)
    with pytest.raises(GuardedApplicationError, match="deferred"):
        pair.service.apply(operation.plan.plan_id)
    assert pair.patches() == []
    set_link(pair.repo._connection, report, None)
    assert pair.service.apply(operation.plan.plan_id).state == "verified"
    assert len(pair.patches()) == 1


def _pair_answer(pair, case_id, destination, key, outcome="accept"):
    """Record an owner's answer to one field of a case, as the web does."""
    case = ReviewCase.create_from_data(
        json.loads(pair.repo.get_review_case(case_id))["case"]
    )
    at = pair.env.clock()
    if outcome == "accept":
        chosen = accept(case, destination, key, at)
    else:
        proposal = next(v for v in case.proposals if v["destination"] == destination)
        chosen = HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination=destination,
            actor="owner",
            outcome=outcome,
            selected_value=None,
            idempotency_key=key,
            occurred_at=at,
        )
    pair.repo.record_human_decision(chosen)
    return chosen


def _choice_behind_the_pair(pair):
    """Another audiobook whose title the owner chose after the pair was made."""
    report = MetadataReport.create(
        target=replace(pair.report.target, item="item-2"),
        file=pair.report.file,
        local_claims=pair.report.local_claims,
        local_reasons=pair.report.local_reasons,
        providers=pair.report.providers,
        audio=pair.report.audio,
    )
    pair.case.others["item-2"] = {
        **json.loads(json.dumps(pair.case.detail)),
        "id": "item-2",
    }
    pair.repo.publish(report, lambda: True)
    proposal = current_proposal(pair.repo, report)
    pair.repo.publish_proposal(proposal)
    case_id = json.loads(pair.repo.admit_review_case(proposal))["review_case_id"]
    return _pair_answer(pair, case_id, "title", "owner-title-of-another-book")


def _written(pair):
    """Each decision written, and the fields each request to the pair's own
    book carried."""
    states = pair.repo._connection.execute(
        "SELECT decision_id,state FROM field_effects"
    ).fetchall()
    assert {state for _, state in states} <= {"verified"}
    return {decision_id for decision_id, _ in states}, [
        set(json.loads(request.content)["metadata"])
        for request in pair.case.requests
        if request.method == "PATCH" and "/item-1/" in request.url.path
    ]


def _walks(lane, count=3):
    """Walk every pending decision `count` times, as the worker's passes do.
    The failure each walk leaves, and what it told open pages."""
    told: list[tuple[str, str | None]] = []
    lane.attach_updates(lambda topic, case: told.append((topic, case)))
    left = []
    for _ in range(count):
        told.clear()
        lane.wake()
        lane._run_until_idle()
        left.append((lane._failed_decision, lane._last_failure, list(told)))
    return left


@pytest.mark.parametrize("restarted", (False, True), ids=("running", "restarted"))
@pytest.mark.parametrize("outcome", ("accept", "keep_current"))
def test_an_answered_subtitle_passes_its_unplanned_pair_and_writes_the_rest(
    audiobook_pair, outcome, restarted, capsys
):
    """A subtitle answered before its pair was planned holds the pair, which is
    nothing to plan and no failure: the owner's subtitle is written alone and a
    choice made after both is written too (#2875)."""
    pair = audiobook_pair
    answer = _pair_answer(
        pair, pair.case_id, "subtitle", "owner-subtitle-before-a-plan", outcome
    )
    behind = _choice_behind_the_pair(pair)
    lane = _pair_lane(pair)
    if restarted:
        lane._run_until_idle()
        pair.reopen()
        lane = _pair_lane(pair)
    lane._run_until_idle()
    title = pair.decisions["title"].decision_id
    # A subtitle kept as it is writes nothing. The title waits unplanned: it is
    # never written alone (ADR-0073).
    assert _written(pair) == (
        ({behind.decision_id, answer.decision_id}, [{"subtitle"}])
        if outcome == "accept"
        else ({behind.decision_id}, [])
    )
    assert title in {
        json.loads(document)["decision_id"]
        for document in pair.repo.pending_field_effect_decision_documents(50)
    }
    # No later walk reports it: nothing is named, told to pages or logged.
    capsys.readouterr()
    assert _walks(lane) == [(None, None, [])] * 3
    logged = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert {line["event"] for line in logged} <= {"field_application_walk"}


def test_an_answered_title_passes_its_unplanned_pair_and_writes_the_rest(
    audiobook_pair,
):
    """The mirror: the owner's title is written alone, and the automatic
    subtitle it left behind is passed by (#2875)."""
    pair = audiobook_pair
    answer = _pair_answer(pair, pair.case_id, "title", "owner-title-before-a-plan")
    behind = _choice_behind_the_pair(pair)
    lane = _pair_lane(pair)
    lane._run_until_idle()
    assert _written(pair) == (
        {answer.decision_id, behind.decision_id},
        [{"title"}],
    )
    assert _walks(lane) == [(None, None, [])] * 3


def test_a_withdrawn_subtitle_answer_lets_its_pair_plan(audiobook_pair):
    """The pair is held only while the answer stands: withdrawn, both halves
    are written in one request (#2875)."""
    pair = audiobook_pair
    lane = _pair_lane(pair)
    _pair_answer(
        pair, pair.case_id, "subtitle", "owner-subtitle-kept-first", "keep_current"
    )
    lane._run_until_idle()
    assert _pair_states(pair) == []
    _pair_answer(pair, pair.case_id, "subtitle", "owner-subtitle-withdrawn", "withdraw")
    lane.case_changed(pair.case_id)
    lane._run_until_idle()
    assert _written(pair) == (
        {pair.decisions["title"].decision_id},
        [{"title", "subtitle"}],
    )


def test_a_pair_that_cannot_bind_is_named_and_holds_nothing_back(audiobook_pair):
    """A refusal of one pair while it is planned is that pair's own: it is
    named on every walk and the decisions behind it are still written (#2875)."""
    pair = audiobook_pair
    behind = _choice_behind_the_pair(pair)
    pair.service = pair.env.persisted_service(
        pair.repo,
        pair.case.target,
        _ReboundPair(
            pair.authority,
            "subtitle",
            {"paired_decision_id": "automatic_decision_" + "9" * 64},
        ),
    )
    lane = _pair_lane(pair)
    lane._run_until_idle()
    title = pair.decisions["title"].decision_id
    assert _written(pair) == ({behind.decision_id}, [])
    for failed, last, _ in _walks(lane):
        assert (failed, last) == ((title, "authority_binding"), "authority_binding")


def test_audiobook_pair_binds_the_subtitle_of_its_own_generation(audiobook_pair):
    """An earlier generation's pair is history; the current pair writes (#1573)."""
    pair = audiobook_pair
    connection = pair.repo._connection
    for destination in ("title", "subtitle"):
        current = pair.decisions[destination]
        assert current.policy_generation >= 2
        earlier = AutomaticDecision.create(
            review_case_id=current.review_case_id,
            report_id=current.report_id,
            proposal_set_id=current.proposal_set_id,
            proposal_id=current.proposal_id,
            target_fingerprint=current.target_fingerprint,
            destination=current.destination,
            outcome=current.outcome,
            candidate_id=current.candidate_id,
            resolved_policy_id=current.resolved_policy_id,
            policy_generation=current.policy_generation - 1,
            rule_id=current.rule_id,
            policy_category=current.policy_category,
            policy_option=current.policy_option,
            qualification_manifest_sha256=current.qualification_manifest_sha256,
            source_outcome_id="shadow_outcome_" + "e" * 64,
            bundle_id=current.bundle_id,
            occurred_at=current.occurred_at,
        )
        connection.execute(
            "INSERT INTO automatic_decisions(decision_id,review_case_id,destination,"
            "idempotency_digest,occurred_at,document,policy_generation) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                earlier.decision_id,
                earlier.review_case_id,
                earlier.destination,
                earlier.idempotency_digest,
                earlier.occurred_at,
                earlier.to_json(),
                earlier.policy_generation,
            ),
        )
    connection.commit()
    operation = pair.plan()
    assert pair.repo.field_effect_authority_is_current(operation.plan.authority)
    assert pair.service.apply(operation.plan.plan_id).state == "verified"


def test_a_title_binds_only_with_a_subtitle_its_case_authorizes(
    audiobook_pair, tmp_path: Path
) -> None:
    """The title's binding checks the subtitle chosen with it in full: one that
    still names the title's pair and its own outcome, but not the case's
    target, refuses the title (#2829)."""
    pair = audiobook_pair
    title, subtitle = pair.decisions["title"], pair.decisions["subtitle"]
    bound = pair.repo.field_effect_authority_source(title)
    assert bound["paired_decision_id"] == subtitle.decision_id
    damaged = AutomaticDecision.create(
        **{
            name: getattr(subtitle, name)
            for name in inspect.signature(AutomaticDecision.create).parameters
        }
        | {"target_fingerprint": "0" * 64}
    )
    assert (damaged.bundle_id, damaged.source_outcome_id) == (
        title.bundle_id,
        subtitle.source_outcome_id,
    )
    pair.repo.close()
    changed = rewrite(
        tmp_path / "state.sqlite",
        "UPDATE automatic_decisions SET decision_id=?,idempotency_digest=?,document=? "
        "WHERE decision_id=?",
        (
            damaged.decision_id,
            damaged.idempotency_digest,
            damaged.to_json(),
            subtitle.decision_id,
        ),
    )
    assert changed == 1
    pair.reopen()
    with pytest.raises(FieldEffectError, match="^authority_binding$") as refused:
        pair.repo.field_effect_authority_source(title)
    assert refused.value.code == "authority_binding"


class _ReboundPair:
    """The persisted authority, with one member's pair binding replaced."""

    def __init__(self, authority, destination: str, binding: dict[str, str]) -> None:
        self._authority = authority
        self._destination = destination
        self._binding = binding

    def resolve(self, decision):
        snapshot = self._authority.resolve(decision)
        if decision.destination != self._destination:
            return snapshot
        return replace(snapshot, **self._binding)

    def current(self, authority) -> bool:
        return self._authority.current(authority)


@pytest.mark.parametrize(
    ("destination", "bound"),
    (
        ("title", "paired_decision_id"),
        ("subtitle", "paired_decision_id"),
        ("subtitle", "paired_bundle_id"),
    ),
    ids=("title_names_another", "subtitle_names_another", "another_pair"),
)
def test_a_title_and_subtitle_not_chosen_together_are_not_planned_together(
    audiobook_pair, destination: str, bound: str
) -> None:
    """Each half names the other and the pair they share: when either names
    anything else, neither is planned."""
    prefix = (
        "automatic_decision_"
        if bound == "paired_decision_id"
        else ("automatic_bundle_")
    )
    service = audiobook_pair.env.persisted_service(
        audiobook_pair.repo,
        audiobook_pair.case.target,
        _ReboundPair(audiobook_pair.authority, destination, {bound: prefix + "9" * 64}),
    )
    with pytest.raises(GuardedApplicationError, match="authority_binding"):
        service.plan_title_subtitle(
            audiobook_pair.decisions["title"],
            audiobook_pair.decisions["subtitle"],
            title_capability_digest=CAPABILITY,
            subtitle_capability_digest=CAPABILITY,
        )
    assert audiobook_pair.repo._connection.execute(
        "SELECT count(*) FROM field_effects"
    ).fetchone() == (0,)


def test_audiobook_pair_happy_pair_scheduler_reopen_and_activity(audiobook_pair):
    lane = ContinuousGuardedApplication(
        audiobook_pair.repo,
        {("primary", "audio"): audiobook_pair.service},
        {("primary", "audio"): audiobook_pair.env.capabilities},
        audiobook_pair.authority,
        (("primary", "audio"),),
        audiobook_pair.env.clock,
        lambda *_: None,
    )
    assert len(audiobook_pair.repo.pending_field_effect_decision_documents(100)) == 2
    assert lane.schedule() == 1
    assert lane.schedule() == 0
    assert audiobook_pair.repo.pending_field_effect_decision_documents(100) == ()
    assert audiobook_pair.repo.pending_field_effect_decision_counts() == ()
    row = audiobook_pair.repo._connection.execute(
        "SELECT plan_id FROM field_effects"
    ).fetchone()
    assert row
    first = audiobook_pair.service.apply(row[0])
    assert first.state == "verified"
    assert audiobook_pair.service.apply(row[0]).state == "verified"
    assert len(audiobook_pair.patches()) == 1
    audiobook_pair.reopen()
    assert audiobook_pair.repo.get_field_effect(row[0]).state == "verified"
    events = audiobook_pair.repo.field_effect_event_documents(row[0])
    assert len(events) == 4
    for raw in events:
        assert (
            json.loads(raw)["subtitle_companion"]["desired_value"]
            == "A Tale of Courage"
        )
    activity = audiobook_pair.repo.field_effect_activity_data(50)
    assert activity
    page = audiobook_pair.repo.field_effect_activity_page(
        search=None, event_type="all", occurred_after=0, page=1, page_size=50
    )
    verified = next(event for event in page["events"] if event["state"] == "verified")
    assert verified["record"]["desired_value"] == "Synthetic Journey"
    assert (
        verified["record"]["subtitle_companion"]["desired_value"] == "A Tale of Courage"
    )

    # Actual owner-readable composer uses the two-member durable event.
    event = {
        "destination": "title",
        "origin": "automatic_policy",
        "state": "verified",
        "event_type": "field_effect",
        "record": {
            "source_kind": "field_effect",
            **{
                k: v
                for k, v in json.loads(events[-1]).items()
                if k in ("pre_value", "desired_value", "subtitle_companion")
            },
        },
    }
    readable_activity_event(event, audiobook_pair.report)
    assert event["field_label"] == "Title and subtitle"
    assert event["change"] == "Split title and subtitle"
    assert any(
        x["value"] == "Both title and subtitle confirmed" for x in event["evidence"]
    )


def _counted_evaluations(pair, monkeypatch):
    """The decision objects whose authority is evaluated in full, in order."""
    activity = pair.repo._field_effect_activity
    evaluate, evaluated = activity._authority_source, []

    def counted(decision):
        evaluated.append(decision)
        return evaluate(decision)

    monkeypatch.setattr(activity, "_authority_source", counted)
    return evaluated


def test_the_worker_evaluates_a_waiting_change_once_and_its_sibling_in_full(
    audiobook_pair, monkeypatch
):
    """The schedule's read follows the no-change test, so it takes what that
    read. The subtitle a title is paired with has no such test before it and
    is read from its document, so it is evaluated (#2829)."""
    pair = audiobook_pair
    lane = _pair_lane(pair)
    evaluated = _counted_evaluations(pair, monkeypatch)
    record = pair.repo.record_current_field_effect_no_change
    plan = lane._plan_paired_title
    tested, unread, during = [], [], {}

    def recorded(waiting, at):
        evaluated.clear()
        assert not record(waiting, at)
        tested.append(waiting)
        assert len(evaluated) == 1 and evaluated[0] is waiting
        return False

    def planned(waiting, *rest):
        # The schedule's own read came between the test and here.
        unread.append(len(evaluated) == 1)
        operation = plan(waiting, *rest)
        during[waiting.destination] = evaluated[1:]
        return operation

    monkeypatch.setattr(pair.repo, "record_current_field_effect_no_change", recorded)
    monkeypatch.setattr(lane, "_plan_paired_title", planned)
    assert lane.schedule() == 1
    assert tested and unread and all(unread)
    # The sibling is read first; planning the pair then reads both, as before.
    sibling = during["title"][0]
    assert sibling.destination == "subtitle"
    assert all(sibling is not waiting for waiting in tested)


def test_a_sibling_the_no_change_test_just_declined_takes_its_read(
    audiobook_pair, monkeypatch
):
    """The same decision with nothing committed since has the same answer,
    whichever call reads it; the pairing check then reads what it would."""
    pair = audiobook_pair
    title, subtitle = pair.decisions["title"], pair.decisions["subtitle"]
    full = pair.authority.resolve(subtitle)
    assert full.paired_decision_id == title.decision_id
    assert not pair.repo.record_current_field_effect_no_change(subtitle, 9)
    evaluated = _counted_evaluations(pair, monkeypatch)
    assert pair.authority.resolve(subtitle) == full
    assert evaluated == []
    # A title read in between takes it away from its sibling.
    assert not pair.repo.record_current_field_effect_no_change(subtitle, 9)
    evaluated.clear()
    pair.authority.resolve(title)
    assert pair.authority.resolve(subtitle) == full
    assert evaluated == [title, subtitle]


def test_the_plan_rows_and_readiness_never_take_a_kept_read(
    audiobook_pair, monkeypatch
):
    """Both read their decisions from documents, so they evaluate in full."""
    pair = audiobook_pair
    lane = _pair_lane(pair)
    documents = pair.repo.pending_field_effect_decision_documents(100)
    evaluated = _counted_evaluations(pair, monkeypatch)
    waiting = AutomaticDecision.from_json(documents[0])
    assert not pair.repo.record_current_field_effect_no_change(waiting, 9)
    evaluated.clear()
    row = lane._plan_row(waiting.to_json())
    assert row is not None and row.destination == waiting.destination
    assert evaluated == [waiting] and evaluated[0] is not waiting
    assert not pair.repo.record_current_field_effect_no_change(waiting, 9)
    evaluated.clear()
    assert lane._capability_readiness(("audio",), force=True)
    assert evaluated and all(value is not waiting for value in evaluated)


def test_audiobook_pair_live_plan_closes_with_its_companion_in_a_regeneration(
    audiobook_pair, tmp_path
):
    """A pair still to write no longer stops `regenerate-derived` (#2162):
    the run closes the title plan with its subtitle companion as
    `authority_superseded` from ledger rows only, without the decisions it
    was planned from, and the store opens. The store the copy came from
    still writes the pair, and once verified the pair stands without them
    (ADR-0108)."""
    lane = ContinuousGuardedApplication(
        audiobook_pair.repo,
        {("primary", "audio"): audiobook_pair.service},
        {("primary", "audio"): audiobook_pair.env.capabilities},
        audiobook_pair.authority,
        (("primary", "audio"),),
        audiobook_pair.env.clock,
        lambda *_: None,
    )
    assert lane.schedule() == 1
    (plan_id,) = audiobook_pair.repo._connection.execute(
        "SELECT plan_id FROM field_effects"
    ).fetchone()
    copy = copied_store(audiobook_pair.repo, tmp_path / "planned")
    outcome = run_regeneration(copy)
    assert outcome.kind == "regenerated"
    connection = sqlite3.connect(copy)
    try:
        assert connection.execute(
            "SELECT state,json_extract(document,'$.failure') FROM field_effects"
        ).fetchall() == [("superseded", "authority_superseded")]
    finally:
        connection.close()
    assert opens(copy)
    assert audiobook_pair.service.apply(plan_id).state == "verified"
    decoded = reopen_without_derived_rows(audiobook_pair.repo, tmp_path / "verified")
    assert decoded["field_effects"] == 1


@pytest.mark.parametrize(
    ("landed", "outcome"),
    [("pre", ("stale", "not_applied")), ("desired", ("verified", None))],
    ids=["holds_the_value_from_before", "holds_the_change"],
)
def test_audiobook_pair_sent_before_a_regeneration_is_read_back_with_its_companion(
    audiobook_pair, tmp_path, landed, outcome
):
    """A pair sent once and retried, its outcome unknown, is kept for its
    read-back by the run with its subtitle companion (#2200). The new
    build's read of the title and subtitle alone decides it, both of its
    decisions withdrawn, and nothing is sent again."""
    lane = ContinuousGuardedApplication(
        audiobook_pair.repo,
        {("primary", "audio"): audiobook_pair.service},
        {("primary", "audio"): audiobook_pair.env.capabilities},
        audiobook_pair.authority,
        (("primary", "audio"),),
        audiobook_pair.env.clock,
        lambda *_: None,
    )
    assert lane.schedule() == 1
    repo = audiobook_pair.repo
    (plan_id,) = repo._connection.execute(
        "SELECT plan_id FROM field_effects"
    ).fetchone()
    clock = audiobook_pair.env.clock
    repo.claim_field_effect(plan_id, "planned", "1" * 64, clock())
    repo.transition_field_effect(plan_id, "claimed", "applying", clock())
    repo.transition_field_effect(
        plan_id, "applying", "retryable", clock(), "target_failure"
    )
    copy = copied_store(repo, tmp_path / "sent")
    ran = run_regeneration(copy)
    assert ran.kind == "regenerated", ran
    # Negative control: a live pair whose authority were current still needs
    # its decisions, which the run dropped.
    current = tmp_path / "current" / "copy.sqlite3"
    current.parent.mkdir(mode=0o700)
    shutil.copyfile(copy, current)
    assert (
        rewrite(
            current,
            "UPDATE field_effect_authorities SET current=1,"
            "document=json_set(document,'$.current',json('true'))",
        )
        == 2
    )
    assert not opens(current)
    after = open_repository(copy, create=False)
    try:
        kept = after.get_field_effect(plan_id)
        assert (kept.state, kept.failure) == ("reconciling", "restart_readback")
        assert kept.plan.subtitle_companion is not None
        if landed == "desired":
            audiobook_pair.case.detail["media"]["metadata"].update(
                title="Synthetic Journey", subtitle="A Tale of Courage"
            )
        service = audiobook_pair.env.persisted_service(
            after, audiobook_pair.case.target, PersistedFieldEffectAuthority(after)
        )
        assert service.recover_startup()[0] == 1
        read = after.get_field_effect(plan_id)
        assert (read.state, read.failure) == outcome
        assert read.plan.subtitle_companion == kept.plan.subtitle_companion
        assert audiobook_pair.patches() == []
    finally:
        after.close()


@pytest.mark.parametrize("field", ("title", "subtitle"))
@pytest.mark.parametrize(
    ("landed", "outcome"),
    [
        ({}, ("stale", "consent")),
        (
            {"title": "Synthetic Journey", "subtitle": "A Tale of Courage"},
            ("verified", None),
        ),
        ({"title": "Synthetic Journey"}, ("stale", "third_value")),
    ],
    ids=["holds_the_values_from_before", "holds_the_change", "holds_half"],
)
def test_audiobook_pair_sent_before_either_permission_ended_is_read_back(
    audiobook_pair, landed, outcome, field
):
    """A pair sent once, its outcome unknown, is read back with its subtitle
    when either field's permission is removed, and is not sent again (#2812)."""
    pair = audiobook_pair
    operation = pair.plan()
    plan_id, clock = operation.plan.plan_id, pair.env.clock
    pair.repo.claim_field_effect(plan_id, "planned", "1" * 64, clock())
    pair.repo.transition_field_effect(plan_id, "claimed", "applying", clock())
    pair.repo.transition_field_effect(
        plan_id, "applying", "retryable", clock(), "target_failure"
    )
    pair.case.detail["media"]["metadata"].update(landed)
    consent = (
        operation.plan.consent
        if field == "title"
        else operation.plan.subtitle_companion.consent
    )

    assert pair.repo.revoke_field_effect_consent(consent.consent_id, clock()) == 1

    kept = pair.repo.get_field_effect(plan_id)
    assert (kept.state, kept.failure) == ("reconciling", "restart_readback")
    assert pair.service.recover_startup()[0] == 1
    read = pair.repo.get_field_effect(plan_id)
    assert (read.state, read.failure) == outcome
    assert pair.patches() == []


def test_audiobook_pair_keep_on_the_companion_subtitle_writes_it_back(
    audiobook_pair,
):
    """A keep on a subtitle the title's plan wrote as its companion goes back
    on that write: it is pending, plans a single-field subtitle write from the
    written value to the empty one the case read, and verifies (#1523)."""
    pair = audiobook_pair
    assert pair.service.apply(pair.plan().plan.plan_id).state == "verified"
    case = ReviewCase.create_from_data(
        json.loads(pair.repo.get_review_case(pair.case_id))["case"]
    )
    proposal = next(p for p in case.proposals if p["destination"] == "subtitle")
    keep = HumanDecision.from_json(
        pair.repo.record_human_decision(
            HumanDecision.create(
                case,
                proposal_id=str(proposal["proposal_id"]),
                target_fingerprint=case.target_fingerprint,
                destination="subtitle",
                actor="owner",
                outcome="keep_current",
                selected_value=None,
                idempotency_key="owner-command-00000001",
                occurred_at=pair.env.clock(),
            )
        )
    )
    assert keep.follows == pair.decisions["title"].decision_id
    page = pair.repo.field_effect_activity_page(
        search=None, event_type="all", occurred_after=0, page=1, page_size=50
    )
    (row,) = (
        event
        for event in page["events"]
        if event["origin"] == "human" and event["destination"] == "subtitle"
    )
    assert row["record"]["went_back"]["written"] == "A Tale of Courage"
    assert [
        json.loads(raw)["decision_id"]
        for raw in pair.repo.pending_field_effect_decision_documents(50)
    ] == [keep.decision_id]
    pair.repo.grant_field_effect_consents(
        "primary", ("audio",), ("subtitle",), pair.env.clock()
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
    plan_id, document = pair.repo._connection.execute(
        "SELECT plan_id,document FROM field_effects WHERE decision_id=?",
        (keep.decision_id,),
    ).fetchone()
    plan = FieldEffectOperation.from_json(document).plan
    assert (
        plan.destination,
        plan.pre_value,
        plan.desired_value,
        plan.subtitle_companion,
    ) == ("subtitle", "A Tale of Courage", None, None)
    assert pair.service.apply(plan_id).state == "verified"
    assert pair.patches()[-1] == {"metadata": {"subtitle": None}}
    (entry,) = (
        event
        for event in pair.repo.get_review_case_history(pair.case_id, 50)
        if event.get("decision_id") == keep.decision_id
    )
    assert (entry["previous_value"], entry["selected_value"]) == (
        {"kind": "text", "value": "A Tale of Courage"},
        None,
    )
    assert pair.repo.pending_field_effect_decision_documents(50) == ()


@pytest.mark.parametrize("field", ["title", "subtitle"])
def test_audiobook_pair_scalar_path_refuses_pair(audiobook_pair, field):
    d = audiobook_pair.decisions[field]
    s = audiobook_pair.authority.resolve(d)
    with pytest.raises(GuardedApplicationError, match="paired_authority_required"):
        audiobook_pair.service.plan(
            d,
            connection=s.connection,
            library=s.library,
            work_id=s.work_id,
            destination=field,
            pre_value=s.pre_value,
            desired_value=s.decision_value,
            target_fingerprint=s.target_fingerprint,
            target_version=s.target_version,
            dependency_digests=s.dependency_digests,
            capability_digest=CAPABILITY,
        )
    assert audiobook_pair.repo._connection.execute(
        "SELECT COUNT(*) FROM field_effects"
    ).fetchone() == (0,)


@pytest.mark.parametrize("field", ["title", "subtitle"])
@pytest.mark.parametrize("boundary", ["before", "claim"])
def test_audiobook_pair_either_consent_revocation_zero_patch(
    audiobook_pair, field, boundary
):
    op = audiobook_pair.plan()
    consent = (
        op.plan.consent if field == "title" else op.plan.subtitle_companion.consent
    )

    def revoke(_=None):
        audiobook_pair.repo.revoke_field_effect_consent(
            consent.consent_id, audiobook_pair.env.clock()
        )

    if boundary == "before":
        revoke()
    else:
        audiobook_pair.env.claim_hook.callback = revoke
    try:
        audiobook_pair.service.apply(op.plan.plan_id)
    except GuardedApplicationError as e:
        assert e.code in ("claim_conflict", "consent")
    assert not audiobook_pair.patches()
    assert audiobook_pair.repo.get_field_effect(op.plan.plan_id).state in (
        "superseded",
        "stale",
    )


def _paired_owner_keep(audiobook_pair, field):
    case = ReviewCase.create_from_data(
        json.loads(audiobook_pair.repo.get_review_case(audiobook_pair.case_id))["case"]
    )
    proposal = next(x for x in case.proposals if x["destination"] == field)
    decision = HumanDecision.create(
        case,
        proposal_id=proposal["proposal_id"],
        target_fingerprint=case.target_fingerprint,
        destination=field,
        actor="owner",
        outcome="keep_current",
        selected_value=None,
        idempotency_key="paired-owner-keep-" + field,
        occurred_at=audiobook_pair.env.clock(),
    )
    audiobook_pair.repo.record_human_decision(decision)


@pytest.mark.parametrize("field", ["title", "subtitle"])
@pytest.mark.parametrize("boundary", ["before", "claim"])
def test_audiobook_pair_either_owner_final_zero_patch(audiobook_pair, field, boundary):
    op = audiobook_pair.plan()
    if boundary == "before":
        _paired_owner_keep(audiobook_pair, field)
    else:
        audiobook_pair.env.claim_hook.callback = lambda _: _paired_owner_keep(
            audiobook_pair, field
        )
    try:
        audiobook_pair.service.apply(op.plan.plan_id)
    except GuardedApplicationError as e:
        assert e.code in ("claim_conflict", "authority")
    assert not audiobook_pair.patches()
    assert audiobook_pair.repo.get_field_effect(op.plan.plan_id).state in (
        "superseded",
        "stale",
    )


@pytest.mark.parametrize("field", ["title", "subtitle"])
def test_audiobook_pair_either_target_drift_zero_patch(audiobook_pair, field):
    op = audiobook_pair.plan()
    audiobook_pair.case.detail["media"]["metadata"][field] = "External edit"
    result = audiobook_pair.service.apply(op.plan.plan_id)
    assert result.state == "stale" and result.failure == "target_changed"
    assert not audiobook_pair.patches()


@pytest.mark.parametrize("field", ["title", "subtitle"])
def test_audiobook_pair_either_capability_zero_patch(audiobook_pair, field):
    op = audiobook_pair.plan()
    audiobook_pair.repo.suspend_field_effect_capability(
        scope="destination",
        connection="primary",
        destination=field,
        reason="field_unavailable",
        changed_at=audiobook_pair.env.clock(),
    )
    result = audiobook_pair.service.apply(op.plan.plan_id)
    assert result.state == "stale" and result.failure == "capability"
    assert not audiobook_pair.patches()


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("partial", "stale"),
        ("partial_timeout", "stale"),
        ("timeout", "verified"),
        ("read_failure", "verified"),
        ("crash", "verified"),
    ],
)
def test_audiobook_pair_partial_timeout_read_failure_and_restart(
    audiobook_pair, mode, expected
):
    op = audiobook_pair.plan()
    audiobook_pair.case.paired_mode = mode
    if mode == "crash":
        with pytest.raises(KeyboardInterrupt):
            audiobook_pair.service.apply(op.plan.plan_id)
        assert audiobook_pair.repo.get_field_effect(op.plan.plan_id).state == "applying"
    else:
        audiobook_pair.service.apply(op.plan.plan_id)
    audiobook_pair.reopen()
    result = audiobook_pair.service.apply(op.plan.plan_id)
    assert result.state == expected
    if expected == "stale":
        assert result.failure == "third_value"
    assert len(audiobook_pair.patches()) == 1
    assert audiobook_pair.service.apply(op.plan.plan_id).state == expected
    assert len(audiobook_pair.patches()) == 1
    values = {
        x.destination.value: x.value
        for x in audiobook_pair.reader.read("item-1").fields
    }
    assert values["title"] == "Synthetic Journey"
    assert (values["subtitle"] is None) == (expected == "stale")


@pytest.mark.parametrize(
    "key,value",
    [
        ("desired_value", "Different subtitle"),
        ("pre_value", "Injected"),
        ("target_version", "wrong-version"),
        ("capability_digest", "a" * 64),
        ("dependency_digests", ["a" * 64]),
        ("bundle_id", "automatic_bundle_" + "a" * 64),
    ],
)
def test_audiobook_pair_companion_serialized_tamper_refuses(audiobook_pair, key, value):
    op = audiobook_pair.plan()
    raw = op.plan.to_data()
    raw["subtitle_companion"][key] = value
    with pytest.raises(FieldEffectError):
        FieldEffectPlan.from_data(raw)
    assert not audiobook_pair.patches()


def test_audiobook_pair_write_offers_no_previous_subtitle(audiobook_pair):
    """A companion subtitle offers nothing; its title offers the pre-image (#1285)."""
    op = audiobook_pair.plan()
    assert audiobook_pair.service.apply(op.plan.plan_id).state == "verified"
    assert op.plan.subtitle_companion is not None
    target = audiobook_pair.report.target
    previous = dict(
        audiobook_pair.repo.previous_field_values(
            target.connection, target.library, target.item
        )
    )
    assert previous == {"title": op.plan.pre_value}


def test_audiobook_pair_competing_claim_only_one_wins(audiobook_pair):
    op = audiobook_pair.plan()
    one = audiobook_pair.repo.claim_field_effect(
        op.plan.plan_id, "planned", "a" * 64, audiobook_pair.env.clock()
    )
    assert one.state == "claimed"
    with pytest.raises(FieldEffectError, match="claim_conflict"):
        audiobook_pair.repo.claim_field_effect(
            op.plan.plan_id, "planned", "b" * 64, audiobook_pair.env.clock()
        )
    assert audiobook_pair.service.apply(op.plan.plan_id).state == "retryable"
    assert not audiobook_pair.patches()
    assert audiobook_pair.service.apply(op.plan.plan_id).state == "verified"
    assert len(audiobook_pair.patches()) == 1


@pytest.mark.parametrize(
    "state,failure,confirmed",
    [
        ("verified", "", True),
        ("planned", "", False),
        ("reconciling", "readback", False),
        ("stale", "third_value", False),
        ("retryable", "target_failure", False),
    ],
)
def test_audiobook_pair_paired_activity_words(
    audiobook_pair, state, failure, confirmed
):
    op = audiobook_pair.plan()
    record = {
        "source_kind": "field_effect",
        "pre_value": op.plan.pre_value,
        "desired_value": op.plan.desired_value,
        "subtitle_companion": op.plan.subtitle_companion.to_data(),
        "failure": failure,
    }
    event = {
        "destination": "title",
        "origin": "automatic_policy",
        "state": state,
        "event_type": "field_effect",
        "record": record,
    }
    readable_activity_event(event, audiobook_pair.report)
    assert event["field_label"] == "Title and subtitle"
    if state == "reconciling":
        assert event["change"] == "Title and subtitle change not confirmed yet"
    assert (event["change"] == "Split title and subtitle") == confirmed
    assert ("Both title and subtitle confirmed" in str(event["evidence"])) == confirmed
    assert "No write was applied" not in str(event["evidence"])


@pytest.mark.parametrize("field", ["title", "subtitle"])
@pytest.mark.parametrize("state", ["claimed", "applying"])
def test_audiobook_pair_owner_command_after_claim_refuses_equally(
    audiobook_pair, field, state
):
    from mechanical_librarian.domain.human_decision import HumanDecisionError

    op = audiobook_pair.plan()
    audiobook_pair.repo.claim_field_effect(
        op.plan.plan_id, "planned", "c" * 64, audiobook_pair.env.clock()
    )
    if state == "applying":
        audiobook_pair.repo.transition_field_effect(
            op.plan.plan_id, "claimed", "applying", audiobook_pair.env.clock()
        )
    before = audiobook_pair.repo.get_field_effect(op.plan.plan_id).to_data()
    with pytest.raises(HumanDecisionError, match="already_decided"):
        _paired_owner_keep(audiobook_pair, field)
    assert audiobook_pair.repo.get_field_effect(op.plan.plan_id).to_data() == before
    assert not audiobook_pair.patches()
    assert (
        len(audiobook_pair.repo.get_review_case_decisions(audiobook_pair.case_id)) == 2
    )


def test_audiobook_pair_joint_qualification_withdrawal_after_claim_stops_pair(
    audiobook_pair,
):
    op = audiobook_pair.plan()
    audiobook_pair.repo.claim_field_effect(
        op.plan.plan_id, "planned", "c" * 64, audiobook_pair.env.clock()
    )
    with patch.object(
        audiobook_decision_qualification, "F46_PASSING_PAIRED_OPTIONS", frozenset()
    ):
        assert audiobook_pair.service.apply(op.plan.plan_id).state == "retryable"
        result = audiobook_pair.service.apply(op.plan.plan_id)
    assert result.state == "stale" and result.failure == "authority"
    assert not audiobook_pair.patches()


@pytest.mark.parametrize("field", ["title", "subtitle"])
def test_audiobook_pair_owner_final_before_plan_refuses(audiobook_pair, field):
    _paired_owner_keep(audiobook_pair, field)
    with pytest.raises((FieldEffectError, GuardedApplicationError)):
        audiobook_pair.plan()
    assert audiobook_pair.repo._connection.execute(
        "SELECT COUNT(*) FROM field_effects"
    ).fetchone() == (0,)


@pytest.mark.parametrize(
    "member_key",
    ["desired_value", "pre_value", "target_version", "dependency_digests", "bundle_id"],
)
def test_audiobook_pair_recomputed_plan_tamper_still_refuses_persist(
    audiobook_pair, member_key
):
    op = audiobook_pair.plan()
    comp = op.plan.subtitle_companion
    changed = replace(
        comp,
        **{
            member_key: {
                "desired_value": "Wrong subtitle",
                "pre_value": "Invented original",
                "target_version": "wrong-version",
                "dependency_digests": ("a" * 64,),
                "bundle_id": "automatic_bundle_" + "a" * 64,
            }[member_key]
        },
    )
    values = {
        k: getattr(op.plan, k)
        for k in (
            "connection",
            "library",
            "work_id",
            "destination",
            "pre_value",
            "desired_value",
            "target_fingerprint",
            "target_version",
            "dependency_digests",
            "authority",
            "consent",
            "capability_digest",
            "created_at",
        )
    }
    altered = FieldEffectPlan.create(**values, subtitle_companion=changed)
    from mechanical_librarian.domain.field_effect import FieldEffectOperation

    with pytest.raises(FieldEffectError, match="authority_binding"):
        audiobook_pair.repo.record_field_effect(
            FieldEffectOperation(altered, updated_at=altered.created_at)
        )
    assert audiobook_pair.repo._connection.execute(
        "SELECT COUNT(*) FROM field_effects"
    ).fetchone() == (1,)
    assert not audiobook_pair.patches()


@pytest.mark.parametrize(
    ("genre", "written"),
    (("Fantasy", "Fantasy"), ("Hard Sci-Fi", "Hard Science Fiction")),
)
def test_an_unaccepted_recording_writes_its_one_genre_list(
    effects: _EffectEnvironment, genre: str, written: str
) -> None:
    """Every other field routed to Automatic beside it still asks (#2898).

    A genre the list reads as another is written as the list reads it (#1347).
    """
    from tests.support.genre_reports import audiobook_genre_report

    report = audiobook_genre_report(
        ("Audiobook",),
        (genre,),
        recording_runtime="40000.000",
        language="English",
    )
    case_id, _ = publish_audiobook_preview(
        effects.repository, report, ("genres", "description_fill", "title_layout")
    )
    effects.repository.persist_shadow_outcome(case_id, 4)
    (document,) = effects.repository.get_review_case_decisions(case_id)
    decision = AutomaticDecision.from_json(document)
    assert (decision.destination, decision.outcome) == ("genres", "candidate")
    authority = PersistedFieldEffectAuthority(effects.repository)
    snapshot = authority.resolve(decision)
    assert snapshot.pre_value == ["Audiobook"]
    assert snapshot.decision_value == {"kind": "list", "value": [written]}
    effects.repository.grant_field_effect_consents(
        "primary", ("audio",), ("genres",), 5
    )
    service = effects.persisted_service(effects.repository, effects.target, authority)
    operation = service.plan(
        decision,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination="genres",
        pre_value=snapshot.pre_value,
        desired_value=snapshot.decision_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest=CAPABILITY,
    )
    assert operation is not None
    effects.target.seed(operation.plan)
    assert service.apply(operation.plan.plan_id).state == "verified"


@pytest.mark.parametrize("supplied", (True, False, None))
@pytest.mark.parametrize("current", (True, False, None))
def test_audiobook_adult_product_only_sets_true_and_otherwise_finishes_without_write(
    effects: _EffectEnvironment, supplied: bool | None, current: bool | None
) -> None:
    from mechanical_librarian.domain.metadata_report import (
        TargetDestination,
        TargetField,
        TargetFieldState,
    )

    report = synthetic_audiobook_bibliographic_report(adult_product=supplied)
    fields = tuple(
        TargetField(
            field.destination,
            TargetFieldState.MISSING if current is None else TargetFieldState.VALUE,
            current,
        )
        if field.destination is TargetDestination.EXPLICIT
        else field
        for field in report.target.fields
    )
    report = MetadataReport.create(
        target=replace(report.target, fields=fields),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        audio=report.audio,
    )
    identities = frozenset(
        audiobook_decision_qualification.F46_IDENTITIES_BY_DESTINATION["explicit"]
    )
    with patch.object(
        audiobook_decision_qualification,
        "F46_PASSING_AUTOMATIC_OPTIONS",
        audiobook_decision_qualification.F46_PASSING_AUTOMATIC_OPTIONS | identities,
    ):
        case_id, _ = publish_audiobook_preview(
            effects.repository,
            report,
            ("explicit",),
            selected_options={"explicit": "adult_product"},
        )
        effects.repository.persist_shadow_outcome(case_id, 4)
        decisions = effects.repository.get_review_case_decisions(case_id)
        assert len(decisions) == 1
        decision = AutomaticDecision.from_json(decisions[0])
        changes = supplied is True and current is not True
        assert decision.destination == "explicit"
        assert decision.outcome == ("candidate" if changes else "keep_current")
        authority = PersistedFieldEffectAuthority(effects.repository)
        service = effects.persisted_service(
            effects.repository, effects.target, authority
        )
        if changes:
            snapshot = authority.resolve(decision)
            assert snapshot.pre_value is current
            assert snapshot.decision_value == {"kind": "boolean", "value": True}
            effects.repository.grant_field_effect_consents(
                "primary", ("audio",), ("explicit",), 5
            )
            operation = service.plan(
                decision,
                connection=snapshot.connection,
                library=snapshot.library,
                work_id=snapshot.work_id,
                destination="explicit",
                pre_value=current,
                desired_value=snapshot.decision_value,
                target_fingerprint=snapshot.target_fingerprint,
                target_version=snapshot.target_version,
                dependency_digests=snapshot.dependency_digests,
                capability_digest=CAPABILITY,
            )
            assert operation is not None
            effects.target.seed(operation.plan)
            assert service.apply(operation.plan.plan_id).state == "verified"
            assert service.apply(operation.plan.plan_id).state == "verified"
            assert (
                effects.target._values[("primary", "audio", "item-1", "explicit")]
                is True
            )
        else:
            lane = ContinuousGuardedApplication(
                effects.repository,
                {("primary", "audio"): service},
                {("primary", "audio"): effects.capabilities},
                authority,
                (("primary", "audio"),),
                effects.clock,
                lambda *_: None,
            )
            with patch.object(
                authority,
                "resolve",
                side_effect=AssertionError("no-change must precede guards"),
            ):
                assert lane.schedule() == lane.schedule() == 0
            assert effects.target._values == {}
            assert effects.repository.pending_field_effect_decision_documents(100) == ()
        counts = tuple(
            effects.repository._connection.execute(
                f"SELECT COUNT(*) FROM {table}"
            ).fetchone()[0]
            for table in ("field_effects", "field_effect_no_changes")
        )
        assert counts == ((1, 0) if changes else (0, 1))
        effects.repository.close()
        effects.repository = open_repository(effects.database_path)
        assert effects.repository.get_review_case_decisions(case_id) == decisions
        assert (
            tuple(
                effects.repository._connection.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0]
                for table in ("field_effects", "field_effect_no_changes")
            )
            == counts
        )


@pytest.mark.parametrize("ready", [True, False])
def test_pair_checks_one_shared_backup_before_member_guards(audiobook_pair, ready):
    op = audiobook_pair.plan()
    audiobook_pair.env.backup.ready_value = ready
    with (
        patch.object(
            audiobook_pair.service, "_preclaim", wraps=audiobook_pair.service._preclaim
        ) as preclaims,
        patch.object(
            audiobook_pair.env.backup, "ready", wraps=audiobook_pair.env.backup.ready
        ) as backup,
    ):
        result = audiobook_pair.service.apply(op.plan.plan_id)
        assert backup.call_count == preclaims.call_count == (2 if ready else 1)
        # Existing lifecycle checks once before recovery capture and once after it.
        # Each preclaim checks the shared backup once, not once per member.
        assert backup.call_args.args == (op.plan,)
    assert result.state == ("verified" if ready else "stale")
    assert len(audiobook_pair.patches()) == int(ready)
    assert audiobook_pair.service._clock is audiobook_pair.env.clock


@pytest.mark.parametrize(
    "changed",
    ["candidate", "citation", "combination", "report", "missing_companion"],
    ids=["candidate", "citation", "combination", "report", "missing_companion"],
)
def test_actual_pair_reconstruction_refuses_changed_sources(audiobook_pair, changed):
    from mechanical_librarian.adapters.persistence.field_effect_validation import (
        _automatic_decision_value,
    )
    from mechanical_librarian.domain import shadow_outcome
    from mechanical_librarian.domain.proposal_set import ProposalSet
    from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet

    case = ReviewCase.create_from_data(
        json.loads(audiobook_pair.repo.get_review_case(audiobook_pair.case_id))["case"]
    )
    proposal = ProposalSet.from_json(case.proposal_document)
    raw = audiobook_pair.repo._connection.execute(
        "SELECT document FROM shadow_decision_outcomes WHERE review_case_id=?",
        (audiobook_pair.case_id,),
    ).fetchone()[0]
    outcome = ShadowOutcomeSet.from_json(raw)
    for source in audiobook_pair.decisions.values():
        assert _automatic_decision_value(
            source, case, audiobook_pair.report, proposal, outcome, starter_genre_list()
        )
    report = audiobook_pair.report
    members = list(outcome.outcomes)
    index = next(i for i, x in enumerate(members) if x.destination == "subtitle")
    member = members[index]
    # Each altered outcome set is well formed, with its identities recomputed, so
    # it is refused by the pair's binding and not while it is built: a changed
    # candidate or citation by the member check against the proposal set (the
    # title decision is rebound to the pair the altered members imply), another
    # combination by the pair bundle, a changed report by the report binding and
    # a missing companion by the pair's membership.
    changes: dict[str, Any] = {
        "candidate": {"candidate_id": audiobook_pair.decisions["title"].candidate_id},
        "citation": {"citation_ids": ("wrong_source_citation_" + "0" * 64,)},
        "combination": {"combination_ids": ("bibliographic_combination_" + "0" * 64,)},
    }.get(changed, {})
    if changes:
        data = {**member._identity_data(), **changes}
        qualification = "qualification_candidate_" + shadow_outcome._digest(
            {
                key: list(data[key]) if isinstance(data[key], tuple) else data[key]
                for key in (
                    "action_id",
                    "candidate_id",
                    "citation_ids",
                    "combination_ids",
                    "rule_id",
                )
            }
            | {"catalogue_sha256": outcome.catalogue_sha256}
        )
        identity = {
            key: list(value) if isinstance(value, tuple) else value
            for key, value in data.items()
        } | {"qualification_candidate_id": qualification}
        members[index] = replace(
            member,
            **changes,
            qualification_candidate_id=qualification,
            outcome_id="shadow_outcome_" + shadow_outcome._digest(identity),
        )
    elif changed == "missing_companion":
        members.pop(index)
    else:
        report = MetadataReport.create(
            target=replace(
                report.target,
                fields=tuple(
                    replace(field, value="Changed source report")
                    if field.destination.value == "title"
                    else field
                    for field in report.target.fields
                ),
            ),
            file=report.file,
            local_claims=report.local_claims,
            local_reasons=report.local_reasons,
            providers=report.providers,
            audio=report.audio,
        )
    altered = replace(
        outcome,
        outcomes=tuple(members),
        outcome_set_id="shadow_outcome_set_"
        + shadow_outcome._digest(
            outcome._identity_data()
            | {"outcomes": [value.to_data() for value in members]}
        ),
    )
    decision = audiobook_pair.decisions["title"]
    if changed in {"candidate", "citation"}:
        title = next(value for value in members if value.destination == "title")
        bundle = audiobook_title_subtitle_bundle((title, members[index]))
        assert bundle is not None and bundle != decision.bundle_id
        decision = AutomaticDecision.create(
            **{
                field: getattr(decision, field)
                for field in (
                    "review_case_id",
                    "report_id",
                    "proposal_set_id",
                    "proposal_id",
                    "target_fingerprint",
                    "destination",
                    "outcome",
                    "candidate_id",
                    "resolved_policy_id",
                    "policy_generation",
                    "rule_id",
                    "policy_category",
                    "policy_option",
                    "qualification_manifest_sha256",
                    "source_outcome_id",
                    "occurred_at",
                )
            },
            bundle_id=bundle,
        )
    with pytest.raises(FieldEffectError, match="^authority_binding$"):
        _automatic_decision_value(
            decision, case, report, proposal, altered, starter_genre_list()
        )
    assert not audiobook_pair.patches()


@pytest.mark.parametrize(
    "field,mode",
    [
        ("title_layout", "ask"),
        ("title_layout", "ignore"),
        ("subtitle", "ask"),
        ("subtitle", "ignore"),
        ("title", "owner"),
        ("subtitle", "owner"),
    ],
)
def test_pair_admission_boundaries(tmp_path, field, mode):
    from mechanical_librarian.domain.metadata_policy import DEFAULT_OPTIONS

    report = synthetic_audiobook_bibliographic_report()
    options = dict(DEFAULT_OPTIONS)
    options.update(title_layout="title_and_subtitle", subtitle="corroborated_split")
    modes = {k: "unsupported" if k == "explicit" else "ask" for k in OPTION_CATALOGUE}
    modes.update(title_layout="automatic", subtitle="automatic")
    if mode != "owner":
        modes[field] = mode
    profile = MetadataPolicyProfile.create("Paired policy negative", options, modes)
    resolved = resolve_policy(profile, report.target.library)
    identities = {
        x
        for x in audiobook_decision_qualification.F46_AUDIOBOOK_IDENTITIES
        if x.startswith(
            ("title_layout:title_and_subtitle:", "subtitle:corroborated_split:")
        )
    }
    with (
        patch.object(
            audiobook_decision_qualification,
            "F46_PASSING_AUTOMATIC_OPTIONS",
            audiobook_decision_qualification.F46_PASSING_AUTOMATIC_OPTIONS | identities,
        ),
        patch.object(
            audiobook_decision_qualification,
            "F46_PASSING_PAIRED_OPTIONS",
            frozenset(
                {audiobook_decision_qualification.F46_TITLE_SUBTITLE_PAIR_IDENTITY}
            ),
        ),
    ):
        repo = open_repository(tmp_path / "state.sqlite")
        try:
            repo.enter_shadow_preview(1, ())
            repo.create_metadata_policy_draft(profile.canonical_json)
            repo.activate_metadata_policy(
                profile.policy_id,
                MetadataPolicyProfile.builtin().policy_id,
                (
                    (
                        report.target.library,
                        resolved.resolved_id,
                        resolved.canonical_json,
                    ),
                ),
                2,
                expected_active_generation=1,
            )
            repo.activate_qualified_automatic(3)
            proposal = evaluate_report(
                report, resolved.resolved_id, human_review_destinations(resolved)
            )
            repo.publish(report, lambda: True)
            repo.publish_proposal(proposal)
            case_id = json.loads(repo.admit_review_case(proposal))["review_case_id"]
            expected: tuple[str, ...] = ()
            if mode == "owner":
                case = ReviewCase.create_from_data(
                    json.loads(repo.get_review_case(case_id))["case"]
                )
                field_proposal = next(
                    x for x in case.proposals if x["destination"] == field
                )
                owner = HumanDecision.create(
                    case,
                    proposal_id=field_proposal["proposal_id"],
                    target_fingerprint=case.target_fingerprint,
                    destination=field,
                    actor="owner",
                    outcome="keep_current",
                    selected_value=None,
                    idempotency_key="paired-before-outcome-" + field,
                    occurred_at=4,
                )
                repo.record_human_decision(owner)
                expected = (owner.to_json(),)
            repo.persist_shadow_outcome(case_id, 5)
            assert repo.get_review_case_decisions(case_id) == expected
        finally:
            repo.close()


@pytest.mark.parametrize(
    "negative",
    (
        "none",
        "changed_dimensions",
        "changed_digest",
        "stale_report",
        "owner_final",
        "consent",
    ),
)
def test_guarded_audiobook_cover_replacement_boundaries(
    tmp_path, effects, negative, monkeypatch
):
    # An undersized square cover is the measured rules' replacement, admitted
    # under a synthetic qualification record (#1363).
    from mechanical_librarian.domain import cover_qualification_policy

    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    with audiobook_cover_environment(
        tmp_path / "cover",
        [(200, 200), (600, 600)],
        measured_record=SYNTHETIC_MEASURED_RECORD,
    ) as state:
        assert len(state.decisions) == 1
        target_case = audiobookshelf_targets.FieldEffectTargetCase()
        target_case.cover_bytes = state.originals[0]
        try:
            for original, decoded in zip(state.originals, state.decoded, strict=True):
                target_case.artifacts.stage(decoded.artifact, original, decoded.preview)
            state.repo.grant_field_effect_consents("primary", ("audio",), ("cover",), 5)
            authority = PersistedFieldEffectAuthority(state.repo)
            snapshot = authority.resolve(state.decisions[0])
            guarded = effects.persisted_service(
                state.repo, target_case.target, authority
            )
            operation = guarded.plan(
                state.decisions[0],
                connection=snapshot.connection,
                library=snapshot.library,
                work_id=snapshot.work_id,
                destination="cover",
                pre_value=snapshot.pre_value,
                desired_value=snapshot.decision_value,
                target_fingerprint=snapshot.target_fingerprint,
                target_version=snapshot.target_version,
                dependency_digests=snapshot.dependency_digests,
                capability_digest=CAPABILITY,
            )
            assert operation is not None
            # The report states the adapter's path digest as the target value;
            # the write binds the bytes Audiobookshelf served (#1853).
            assert operation.plan.pre_value == (
                "cover_" + hashlib.sha256(state.originals[0]).hexdigest()
            )
            assert operation.plan.pre_value != "cover_" + adapter_cover_value()
            if negative == "changed_dimensions":
                target_case.cover_bytes = synthetic_image("PNG", (300, 450))
            elif negative == "changed_digest":
                target_case.cover_bytes = state.originals[1]
            elif negative == "stale_report":
                report = state.report
                fields = tuple(
                    TargetField(
                        field.destination,
                        TargetFieldState.VALUE,
                        "Changed source generation",
                    )
                    if field.destination is TargetDestination.TITLE
                    else field
                    for field in report.target.fields
                )
                changed = MetadataReport.create(
                    target=replace(report.target, fields=fields),
                    file=report.file,
                    local_claims=report.local_claims,
                    local_reasons=report.local_reasons,
                    providers=report.providers,
                    audio=report.audio,
                    cover_sources=report.cover_sources,
                )
                state.repo.publish(
                    changed, lambda: True, expected_current=report.report_id
                )
            elif negative == "owner_final":
                proposal = next(
                    value
                    for value in state.case.proposals
                    if value["destination"] == "cover"
                )
                decision = HumanDecision.create(
                    state.case,
                    proposal_id=proposal["proposal_id"],
                    target_fingerprint=state.case.target_fingerprint,
                    destination="cover",
                    actor="owner",
                    outcome="keep_current",
                    selected_value=None,
                    idempotency_key="cover-owner-keep",
                    occurred_at=effects.clock(),
                )
                state.repo.record_human_decision(
                    decision,
                    cover_consideration_id=state.consideration["consideration_id"],
                    cover_confirmation={
                        "expected_selection_id": state.repo._connection.execute(
                            "SELECT selection_id FROM " + ALL_COVER_POINTERS
                        ).fetchone()[0],
                        "confirm_unverified_match": False,
                    },
                )
            elif negative == "consent":
                state.repo.revoke_field_effect_consent(
                    operation.plan.consent.consent_id, effects.clock()
                )
            with patch.object(
                audiobookshelf_targets, "SYNTHETIC_COVER_PNG", state.originals[1]
            ):
                try:
                    result = guarded.apply(operation.plan.plan_id)
                except GuardedApplicationError:
                    assert negative != "none"
                    result = state.repo.get_field_effect(operation.plan.plan_id)
                if negative == "none":
                    assert result.state == "verified"
                    assert guarded.apply(operation.plan.plan_id).state == "verified"
            posts = [
                request for request in target_case.requests if request.method == "POST"
            ]
            assert len(posts) == int(negative == "none")
            if negative == "none":
                assert target_case.cover_bytes == state.originals[1]
            elif negative == "stale_report":
                # A newer report is current, so the switch waits unsent for
                # the report's case to be admitted (#2325).
                assert (result.state, result.failure) == ("planned", None)
            else:
                assert result.state in ("stale", "superseded", "verified")
            if negative == "changed_dimensions":
                # Other bytes than the bound ones: refused, nothing sent.
                assert (result.state, result.failure) == ("stale", "target_changed")
        finally:
            target_case.close()
    with closing(open_repository(tmp_path / "cover" / "state.sqlite")) as reopened:
        assert (
            reopened.get_field_effect(operation.plan.plan_id).to_data()
            == result.to_data()
        )


@pytest.mark.parametrize(
    "field,category,option,identity,current,expected",
    (
        (
            "title",
            "title_layout",
            "preserve",
            "audiobook_title_replace",
            "Ember Tide Protocol (Unabridged)",
            "Ember Tide Protocol",
        ),
        (
            "tags",
            "tags",
            "fill_empty",
            "audiobook_tags_fill",
            None,
            ["First", "Shared", "Second"],
        ),
        (
            "tags",
            "tags",
            "add",
            "audiobook_tags_add",
            ("Owner tag",),
            ["Owner tag", "First", "Shared", "Second"],
        ),
        (
            "narrators",
            "contributor_names",
            "canonical",
            "audiobook_narrators_fill",
            None,
            ["Example Narrator"],
        ),
        (
            "description",
            "description_fill",
            "safe_plain_text",
            "audiobook_description_fill",
            None,
            "A voyage reveals a hidden city.",
        ),
    ),
)
@pytest.mark.parametrize(
    "mutation", ("missing_reference", "changed_reference", "changed_candidate")
)
def test_audiobook_selected_sources_survive_reopen_and_refuse_resealed_authority(
    tmp_path,
    monkeypatch,
    field,
    category,
    option,
    identity,
    current,
    expected,
    mutation,
):
    from mechanical_librarian.adapters.persistence.field_effect_validation import (
        _automatic_decision_value,
    )
    from mechanical_librarian.domain.proposal_set import ProposalSet
    from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
    from tests.support.audiobook_reports import (
        synthetic_audiobook_product_lookup_report,
    )

    products = tuple(
        {
            "runtimeLengthMin": 970,
            "asin": f"B00000000{index}",
            "title": "Synthetic Journey",
            "authors": [{"name": "Example Author"}],
            "narrators": [{"name": "Example Narrator"}],
            "summary": summary,
            "genres": [{"type": "tag", "name": tag} for tag in tags],
        }
        for index, summary, tags in (
            (1, "A voyage reveals a hidden city.", ["First", "Shared"]),
            (
                2,
                "An explorer crosses the sea and discovers an ancient city.",
                ["Shared", "Second"],
            ),
        )
    )
    if field == "title":
        from tests.support.audiobook_reports import asserted_asin_report

        report = asserted_asin_report(provider_duration="58200.000")
    else:
        report = synthetic_audiobook_product_lookup_report(
            products, recording_runtime="58200.000"
        )
    if current is not None:
        report = MetadataReport.create(
            target=replace(
                report.target,
                fields=tuple(
                    TargetField(member.destination, TargetFieldState.VALUE, current)
                    if member.destination.value == field
                    else member
                    for member in report.target.fields
                ),
            ),
            file=report.file,
            local_claims=report.local_claims,
            local_reasons=report.local_reasons,
            providers=report.providers,
            audio=report.audio,
        )
    database = tmp_path / "selected-sources.sqlite"
    with closing(open_repository(database, cross_thread=True)) as repository:
        case_id, _ = publish_audiobook_preview(
            repository, report, (category,), selected_options={category: option}
        )
        repository.persist_shadow_outcome(case_id, 4)
        decision_document = next(
            document
            for document in repository.get_review_case_decisions(case_id)
            if json.loads(document)["destination"] == field
        )
    with closing(open_repository(database, cross_thread=True)) as repository:
        decision = AutomaticDecision.from_json(decision_document)
        raw_decision = json.loads(decision_document)
        connection = repository._connection
        proposal = ProposalSet.from_json(
            connection.execute(
                "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
                (decision.proposal_set_id,),
            ).fetchone()[0]
        )
        case = ReviewCase.from_json(
            connection.execute(
                "SELECT document FROM review_cases WHERE review_case_id=?",
                (case_id,),
            ).fetchone()[0]
        )
        outcome = ShadowOutcomeSet.from_json(
            connection.execute(
                "SELECT document FROM shadow_decision_outcomes WHERE review_case_id=? "
                "ORDER BY evaluated_at DESC LIMIT 1",
                (case_id,),
            ).fetchone()[0]
        )
        assert (
            _automatic_decision_value(
                decision, case, report, proposal, outcome, starter_genre_list()
            )["value"]
            == expected
        )
        from mechanical_librarian.application.review_web import (
            BrowseReviewLibrary,
            InspectCurrentReviewCase,
            ReviewWebError,
        )

        inspector = InspectCurrentReviewCase(repository)
        detail = inspector.run(case_id)
        projected = next(
            item for item in detail["fields"] if item["destination"] == field
        )
        assert projected["automatic_decision"]["selected_value"]["value"] == expected
        assert projected["human_decision"] is None
        assert not projected["needs_attention"]
        assert projected["decision_actions"] == ["keep_current", "accept"]
        raw_proposal = next(
            item for item in case.proposals if item["destination"] == field
        )
        assert projected["proposed_values"] == [
            item["value"]
            for item in raw_proposal["result"]["alternatives"]
            if item["assessment"] != "preserves_target"
        ]
        if field == "tags":
            assert len(projected["proposed_values"]) == 2
            assert (
                projected["automatic_decision"]["selected_value"]
                not in projected["proposed_values"]
            )
            if current is not None:
                assert projected["current"]["value"] == list(current)
                assert expected[: len(current)] == list(current)
        history = inspector.history(case_id)
        event = next(
            item
            for item in history["items"]
            if item.get("decision_id") == decision.decision_id
        )
        assert event["selected_value"]["value"] == expected
        library = BrowseReviewLibrary(repository).library(
            lens="all", search=None, limit=25, cursor=None
        )
        assert any(item["review_case_id"] == case_id for item in library["items"])
        password = tmp_path / "owner.hash"
        password.write_text(PasswordHasher().hash("correct horse"), encoding="utf-8")
        os.chmod(password, 0o600)
        app = create_transport_test_app(
            repository,
            ReviewWebConfiguration(
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
                canonical_origin="https://review.test",
                owner_password_hash_file=str(password),
                session_lifetime_seconds=600,
            ),
            clock=lambda: 10,
        )
        with TestClient(app, base_url="https://review.test") as client:
            assert (
                client.post(
                    "/api/v1/session/login",
                    json={"password": "correct horse"},
                    headers={"Origin": "https://review.test"},
                ).status_code
                == 200
            )
            response = client.get(f"/api/v1/review-cases/{case_id}")
            assert response.status_code == 200
            api_field = next(
                item
                for item in response.json()["fields"]
                if item["destination"] == field
            )
            assert api_field["automatic_decision"] == projected["automatic_decision"]
            assert api_field["proposed_values"] == projected["proposed_values"]
            sample = client.get(
                "/api/v1/metadata-policy/preview-mode/outcomes?limit=20"
            )
            assert sample.status_code == 200
            # The browser reads each stored outcome set without its storage
            # version (#1847).
            browser_sample = app.state.review_application.policy.shadow_sample(20)
            browser_sample["items"] = [
                {key: value for key, value in item.items() if key != "schema_version"}
                for item in browser_sample["items"]
            ]
            assert sample.json() == browser_sample
            stored = json.loads(outcome.to_json())
            del stored["schema_version"]
            assert next(
                item
                for item in sample.json()["items"]
                if item["outcome_set_id"] == outcome.outcome_set_id
            ) == {
                **stored,
                "evaluated_at": dict(repository.list_shadow_outcomes(20))[
                    outcome.to_json()
                ],
            }
            assert sample.json()["authority"] == "none"
        original = json.loads(outcome.to_json())
        selected = next(
            member
            for member in original["outcomes"]
            if member["outcome_id"] == decision.source_outcome_id
        )
        candidates = tuple(
            candidate
            for provider in report.providers
            for candidate in (
                *provider.candidates,
                *provider.recording_lookup_candidates,
            )
        )
        kind = {
            "title": ClaimKind.TITLE,
            "tags": ClaimKind.TAG,
            "narrators": ClaimKind.CONTRIBUTOR,
            "description": ClaimKind.DESCRIPTION,
        }[field]
        expected_refs = {
            claim.reference
            for candidate in candidates
            for claim in candidate.claims
            if claim.kind is kind
            and claim.state is FieldState.VALID
            and (field != "narrators" or claim.role == "narrator")
            and (field != "description" or claim.value == expected)
        }
        if field == "title":
            expected_refs.update(
                claim.reference
                for claim in report.local_claims
                if claim.kind is ClaimKind.TITLE
            )
        assert set(selected["citation_ids"]) == expected_refs
        assert expected_refs <= set(projected["provenance"])
        evidence = inspector.evidence(case_id)
        assert evidence["missing_lineage_count"] == 0
        if field == "tags":
            observations = " ".join(item["observation"] for item in evidence["items"])
            assert all(tag in observations for tag in ("First", "Shared", "Second"))
        if field == "narrators":
            assert all(
                any(claim.reference in expected_refs for claim in candidate.claims)
                for candidate in candidates
            )
        if mutation == "missing_reference":
            selected["citation_ids"] = selected["citation_ids"][:-1]
        elif mutation == "changed_reference":
            selected["citation_ids"] = sorted(
                [
                    *selected["citation_ids"][:-1],
                    "provider_" + "f" * 64,
                ]
            )
        else:
            selected["candidate_id"] = "alternative_" + "f" * 64

        def digest(value):
            return hashlib.sha256(
                json.dumps(
                    value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                ).encode()
            ).hexdigest()

        selected["qualification_candidate_id"] = "qualification_candidate_" + digest(
            {
                **{
                    key: selected[key]
                    for key in (
                        "action_id",
                        "candidate_id",
                        "citation_ids",
                        "combination_ids",
                        "rule_id",
                    )
                },
                "catalogue_sha256": original["catalogue_sha256"],
            }
        )
        selected["outcome_id"] = "shadow_outcome_" + digest(
            {key: value for key, value in selected.items() if key != "outcome_id"}
        )
        original["outcome_set_id"] = "shadow_outcome_set_" + digest(
            {key: value for key, value in original.items() if key != "outcome_set_id"}
        )
        forged_outcome = ShadowOutcomeSet.from_json(
            json.dumps(
                original, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
        )
        arguments = {
            key: value
            for key, value in raw_decision.items()
            if key
            not in {"decision_id", "idempotency_digest", "origin", "schema_version"}
        }
        arguments.update(
            candidate_id=selected["candidate_id"],
            source_outcome_id=selected["outcome_id"],
        )
        if field == "title":
            from mechanical_librarian.domain.automatic_decision import (
                audiobook_title_candidate_bundle,
            )

            arguments["bundle_id"] = audiobook_title_candidate_bundle(
                next(
                    member
                    for member in forged_outcome.outcomes
                    if member.destination == "title"
                )
            )
        forged = AutomaticDecision.create(**arguments)
        forged = AutomaticDecision.from_json(forged.to_json())
        with pytest.raises(FieldEffectError, match="authority_binding"):
            _automatic_decision_value(
                forged, case, report, proposal, forged_outcome, starter_genre_list()
            )
        with monkeypatch.context() as forged_snapshot:
            forged_snapshot.setattr(
                repository._review_projections,
                "get_review_case_decisions",
                lambda _: (forged.to_json(),),
            )
            forged_snapshot.setattr(
                repository._review_projections,
                "_automatic_source_outcome_documents",
                lambda _: (forged_outcome.to_json(),),
            )
            with pytest.raises(ReviewWebError, match="unavailable"):
                inspector.run(case_id)
        with pytest.raises(
            sqlite3.IntegrityError, match="shadow decision outcomes are append-only"
        ):
            connection.execute(
                "UPDATE shadow_decision_outcomes SET document=? WHERE outcome_set_id=?",
                (forged_outcome.to_json(), outcome.outcome_set_id),
            )
        connection.rollback()
        assert (
            connection.execute("SELECT COUNT(*) FROM field_effects").fetchone()[0] == 0
        )
    with closing(open_repository(database)) as reopened:
        assert raw_decision in [
            json.loads(document)
            for document in reopened.get_review_case_decisions(case_id)
        ]


@pytest.mark.parametrize("option", ("canonical", "preserve"))
def test_complete_source_authors_add_keeps_every_credit_through_guarded_effect(
    effects, monkeypatch, option
):
    report = synthetic_audiobook_bibliographic_report(
        source_authors=("Example Author", "Second Author")
    )
    identity = f"contributor_names:{option}:audiobook_authors_add"
    monkeypatch.setattr(
        audiobook_decision_qualification,
        "F46_PASSING_AUTOMATIC_OPTIONS",
        audiobook_decision_qualification.F46_PASSING_AUTOMATIC_OPTIONS | {identity},
    )
    case_id, _ = publish_audiobook_preview(
        effects.repository,
        report,
        ("contributor_names",),
        selected_options={"contributor_names": option},
    )
    outcome = json.loads(effects.repository.persist_shadow_outcome(case_id, 4))
    selected = next(
        member for member in outcome["outcomes"] if member["destination"] == "authors"
    )
    assert set(selected["citation_ids"]) == {
        claim.reference
        for provider in report.providers
        for candidate in provider.candidates
        for claim in candidate.claims
        if claim.kind in {ClaimKind.CREATOR, ClaimKind.CONTRIBUTOR}
        and claim.state is FieldState.VALID
    }
    documents = effects.repository.get_review_case_decisions(case_id)
    decision = next(
        AutomaticDecision.from_json(document)
        for document in documents
        if json.loads(document)["destination"] == "authors"
    )
    assert decision.policy_option == f"{option}:audiobook_authors_add"
    authority = PersistedFieldEffectAuthority(effects.repository)
    snapshot = authority.resolve(decision)
    assert snapshot.pre_value == ["Example Author"]
    assert snapshot.decision_value == {
        "kind": "list",
        "value": ["Example Author", "Second Author"],
    }
    effects.repository.grant_field_effect_consents(
        "primary", ("audio",), ("authors",), 5
    )
    service = effects.persisted_service(effects.repository, effects.target, authority)
    operation = service.plan(
        decision,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination="authors",
        pre_value=snapshot.pre_value,
        desired_value=snapshot.decision_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest=CAPABILITY,
    )
    assert operation is not None
    effects.target.seed(operation.plan)
    result = service.apply(operation.plan.plan_id)
    assert result.state == service.apply(operation.plan.plan_id).state == "verified"
    assert effects.target._values[("primary", "audio", "item-1", "authors")] == [
        "Example Author",
        "Second Author",
    ]
    effects.repository.close()
    effects.repository = open_repository(effects.database_path)
    assert effects.repository.get_review_case_decisions(case_id) == documents
    assert (
        effects.repository.get_field_effect(operation.plan.plan_id).to_data()
        == result.to_data()
    )
    assert (
        effects.repository._connection.execute(
            "SELECT COUNT(*) FROM field_effects"
        ).fetchone()[0]
        == 1
    )


def test_prefer_isbn13_writes_an_ebooks_isbn10_as_its_isbn13(effects):
    """The rewrite reaches a guarded write and reads back after reopen (#2992)."""
    from tests.support.proposal_evidence import isbn10_report

    report = isbn10_report()
    decisions = _automatic_decisions(
        effects, report, "isbn_form", "prefer_isbn13", qualified=True
    )
    decision = next(value for value in decisions if value.destination == "isbn")
    authority = PersistedFieldEffectAuthority(effects.repository)
    snapshot = authority.resolve(decision)
    assert snapshot.decision_value == {"kind": "text", "value": "9780306406157"}
    effects.repository.grant_field_effect_consents(
        "primary", (report.target.library,), ("isbn",), 5
    )
    service = effects.persisted_service(effects.repository, effects.target, authority)
    operation = service.plan(
        decision,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination="isbn",
        pre_value=snapshot.pre_value,
        desired_value=snapshot.decision_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest=CAPABILITY,
    )
    assert operation is not None
    effects.target.seed(operation.plan)
    result = service.apply(operation.plan.plan_id)
    assert result.state == "verified"
    assert result.plan.desired_value == "9780306406157"
    effects.repository.close()
    effects.repository = open_repository(effects.database_path, create=False)
    assert PersistedFieldEffectAuthority(effects.repository).resolve(
        decision
    ).decision_value == {"kind": "text", "value": "9780306406157"}


@pytest.mark.parametrize("source", ("2025", "2025-02", "2025-02-03"))
def test_year_fills_an_empty_audiobook_date_with_the_works_year(effects, source):
    """Year writes only the year of the work's first publication (#2992)."""
    from tests.support.audiobook_reports import synthetic_audiobook_original_date_report

    report = synthetic_audiobook_original_date_report(source=source)
    decisions = _automatic_decisions(
        effects, report, "date_precision", "year", qualified=True
    )
    decision = next(
        value for value in decisions if value.destination == "publishedDate"
    )
    assert decision.policy_option == "year:audiobook_publisheddate_fill"
    authority = PersistedFieldEffectAuthority(effects.repository)
    snapshot = authority.resolve(decision)
    assert snapshot.decision_value == {"kind": "text", "value": "2025"}
    effects.repository.grant_field_effect_consents(
        "primary", ("audio",), ("publishedDate",), 5
    )
    service = effects.persisted_service(effects.repository, effects.target, authority)
    operation = service.plan(
        decision,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination="publishedDate",
        pre_value=snapshot.pre_value,
        desired_value=snapshot.decision_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest=CAPABILITY,
    )
    assert operation is not None
    effects.target.seed(operation.plan)
    result = service.apply(operation.plan.plan_id)
    assert result.state == "verified"
    assert result.plan.desired_value == "2025"


def test_year_keeps_a_populated_audiobook_date(effects):
    """A date the book already has is never replaced under Year (#2992)."""
    from tests.support.audiobook_reports import synthetic_audiobook_original_date_report

    report = synthetic_audiobook_original_date_report("2020", "2025-02-03")
    decisions = _automatic_decisions(
        effects, report, "date_precision", "year", qualified=True
    )
    assert not [value for value in decisions if value.destination == "publishedDate"]


@pytest.mark.parametrize("source", ("2025", "2025-02", "2025-02-03"))
def test_original_work_date_precision_reaches_current_guarded_effect(effects, source):
    from tests.support.audiobook_reports import synthetic_audiobook_original_date_report

    report = synthetic_audiobook_original_date_report(source=source)
    decisions = _automatic_decisions(
        effects, report, "date_precision", "full_date", qualified=True
    )
    decision = next(
        value for value in decisions if value.destination == "publishedDate"
    )
    authority = PersistedFieldEffectAuthority(effects.repository)
    snapshot = authority.resolve(decision)
    assert snapshot.decision_value == {"kind": "text", "value": source}
    effects.repository.grant_field_effect_consents(
        "primary", ("audio",), ("publishedDate",), 5
    )
    service = effects.persisted_service(effects.repository, effects.target, authority)
    operation = service.plan(
        decision,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination="publishedDate",
        pre_value=snapshot.pre_value,
        desired_value=snapshot.decision_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest=CAPABILITY,
    )
    assert operation is not None
    effects.target.seed(operation.plan)
    result = service.apply(operation.plan.plan_id)
    assert result.state == "verified"
    assert service.apply(operation.plan.plan_id).state == "verified"
    assert result.plan.desired_value == source
    effects.repository.close()
    effects.repository = open_repository(effects.database_path, create=False)
    assert (
        effects.repository.get_field_effect(operation.plan.plan_id).to_data()
        == result.to_data()
    )
    assert PersistedFieldEffectAuthority(effects.repository).resolve(
        decision
    ).decision_value == {
        "kind": "text",
        "value": source,
    }


def test_isbn_refusal_history_pagination_filter_and_reader_cache(tmp_path):
    from mechanical_librarian.domain.readable_activity import ISBN_REFUSAL_REASONS
    from mechanical_librarian.domain.shadow_outcome import ShadowOutcomeSet
    from tests.support.audiobook_reports import (
        admitted_audiobook_report,
        audio_local_claims,
        synthetic_audiobook_isbn_reason_report,
    )

    shapes = ("absent", "unavailable", "malformed", "conflict", "unassociated")
    base_reports = {
        shape: synthetic_audiobook_isbn_reason_report(shape) for shape in shapes
    }
    unavailable = base_reports["unavailable"]
    failed = tuple(
        provider
        for provider in unavailable.providers
        if provider.provider == "audnexus"
    )
    required = {ref for provider in failed for ref in provider.input_references}
    witnesses = tuple(
        claim for claim in unavailable.local_claims if claim.reference in required
    )
    base_reports["unavailable"] = admitted_audiobook_report(
        (*audio_local_claims(), *witnesses), additional_providers=failed
    )
    path = tmp_path / "isbn-history.sqlite"
    repository = open_repository(path)
    reader = None
    expected_ids = []
    try:
        for index in range(30):
            raw = base_reports[shapes[index % 5]]
            report = MetadataReport.create(
                target=replace(raw.target, item=f"item-{index}"),
                file=raw.file,
                local_claims=raw.local_claims,
                local_reasons=raw.local_reasons,
                providers=raw.providers,
                audio=raw.audio,
            )
            if index == 0:
                case_id, resolved = publish_audiobook_preview(
                    repository,
                    report,
                    ("isbn_form",),
                    selected_options={"isbn_form": "preserve_exact"},
                )
            else:
                proposal = evaluate_report(
                    report, resolved.resolved_id, human_review_destinations(resolved)
                )
                repository.publish(report, lambda: True)
                repository.publish_proposal(proposal)
                case_id = json.loads(repository.admit_review_case(proposal))[
                    "review_case_id"
                ]
            document = repository.persist_shadow_outcome(case_id, 10 + index)
            outcome = ShadowOutcomeSet.from_json(document)
            expected_ids.append(outcome.outcome_set_id + ":isbn")
            if index == 4:
                reader = open_repository(
                    path, create=False, authority=repository.authority
                )
                reader.configure_activity_page_reader()
                service = ContinuousGuardedApplication(
                    reader,
                    {},
                    {},
                    PersistedFieldEffectAuthority(reader),
                    (("primary", "audio"),),
                    lambda: 2000,
                    lambda *_: None,
                    activity_only=True,
                    activity_snapshot=reader.field_effect_activity_snapshot,
                )
                assert service.activity(event_type="metadata")["ledger"]["total"] == 5

        first = service.activity(event_type="metadata", page=1, page_size=25)
        second = service.activity(event_type="metadata", page=2, page_size=25)
        assert first["ledger"]["total"] == second["ledger"]["total"] == 30
        first_events, second_events = first["events"], second["events"]
        assert type(first_events) is list and type(second_events) is list
        assert [row["event_id"] for row in first_events + second_events] == list(
            reversed(expected_ids)
        )
        assert len(first["events"]) == 25 and len(second["events"]) == 5
        assert service.activity(event_type="unknown")["ledger"]["total"] == 0
        for label in ISBN_REFUSAL_REASONS.values():
            matched = service.activity(event_type="metadata", search=label)
            assert matched["ledger"]["total"] == len(matched["events"]) == 6
        assert repository.persist_shadow_outcome(case_id, 99) == document
        assert service.activity(event_type="metadata", page=1, page_size=25) == first
        assert repository.pending_field_effect_decision_counts() == ()
        assert (
            repository._connection.execute(
                "SELECT COUNT(*) FROM field_effects"
            ).fetchone()[0]
            == 0
        )
    finally:
        if reader is not None:
            reader.close()
        repository.close()
    with closing(open_repository(path)) as reopened:
        page = reopened.field_effect_activity_page(
            search=None, event_type="metadata", occurred_after=0, page=1, page_size=50
        )
        assert [row["event_id"] for row in page["events"]] == list(
            reversed(expected_ids)
        )


@pytest.mark.parametrize("preserve", (False, True))
def test_actual_audiobook_author_activity_names_the_policy_without_operation_identity(
    tmp_path, preserve
):
    names = ("Example Author", "Second Author")
    report = synthetic_audiobook_bibliographic_report(
        source_authors=names, target_authors=names if preserve else names[:1]
    )
    path = tmp_path / "state.sqlite"
    repository = open_repository(path)
    case_id, _ = publish_audiobook_preview(
        repository,
        report,
        ("contributor_names",),
        selected_options={"contributor_names": "canonical"},
    )
    repository.persist_shadow_outcome(case_id, 4)
    documents = repository.get_review_case_decisions(case_id)
    assert len(documents) == 1
    decision = AutomaticDecision.from_json(documents[0])
    assert decision.outcome == ("keep_current" if preserve else "candidate")
    assert decision.policy_option == (
        "canonical:audiobook_authors_preserve"
        if preserve
        else "canonical:audiobook_authors_add"
    )
    repository.close()
    repository = open_repository(path)
    try:
        lane = ContinuousGuardedApplication(
            repository,
            {},
            {},
            PersistedFieldEffectAuthority(repository),
            (("primary", "audio"),),
            lambda: 6,
            lambda *_: None,
            activity_only=True,
        )
        event = next(
            item
            for item in lane.activity()["events"]
            if item["event_id"] == decision.decision_id
        )
        assert event["change_detail"] == (
            "Kept Authors as Example Author, Second Author"
            if preserve
            else "Set Authors from Example Author to Example Author, Second Author"
        )
        facts = {item["label"]: item["value"] for item in event["evidence"]}
        assert (
            facts["Policy option"] == "Authors and narrators: Use the sources’ spelling"
        )
        assert "Policy setting" not in facts
        assert facts["New value"] == "Example Author, Second Author"
        assert repository.get_review_case_decisions(case_id) == documents
    finally:
        repository.close()


@pytest.mark.parametrize("state", ("claimed", "applying", "reconciling", "verified"))
def test_audiobook_pair_current_override_and_owner_history(
    audiobook_pair, tmp_path, state
):
    from mechanical_librarian.application.review_web import InspectCurrentReviewCase

    pair = audiobook_pair
    operation = pair.plan()
    if state == "verified":
        assert pair.service.apply(operation.plan.plan_id).state == "verified"
        _paired_owner_keep(pair, "subtitle")
    else:
        pair.repo.claim_field_effect(
            operation.plan.plan_id, "planned", "1" * 64, pair.env.clock()
        )
        if state in {"applying", "reconciling"}:
            pair.repo.transition_field_effect(
                operation.plan.plan_id, "claimed", "applying", pair.env.clock()
            )
        if state == "reconciling":
            pair.repo.schedule_field_effect_reconciliation(
                operation.plan.plan_id, "applying", pair.env.clock()
            )
    pair.reopen()
    assert pair.repo.get_field_effect(operation.plan.plan_id).state == state
    inspector = InspectCurrentReviewCase(pair.repo)
    if state == "verified":
        event = next(
            item
            for item in inspector.history(pair.case_id)["items"]
            if item.get("destination") == "subtitle" and item.get("actor") == "owner"
        )
        assert event["previous_value"] == {"kind": "text", "value": "A Tale of Courage"}
    else:
        fields = {
            item["destination"]: item for item in inspector.run(pair.case_id)["fields"]
        }
        assert (
            fields["title"]["decision_actions"]
            == fields["subtitle"]["decision_actions"]
            == ["keep_current", "accept"]
        )
        assert not fields["title"]["editable"] and not fields["subtitle"]["editable"]
    assert len(pair.patches()) == (1 if state == "verified" else 0)

    pair.repo.close()
    pair.repo = open_repository(tmp_path / "state.sqlite", cross_thread=True)
    password = tmp_path / "owner.hash"
    password.write_text(PasswordHasher().hash("correct horse"), encoding="utf-8")
    os.chmod(password, 0o600)
    app = create_transport_test_app(
        pair.repo,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin="https://review.test",
            owner_password_hash_file=str(password),
        ),
        clock=pair.env.clock,
    )
    with TestClient(app, base_url="https://review.test") as client:
        assert (
            client.post(
                "/api/v1/session/login",
                json={"password": "correct horse"},
                headers={"Origin": "https://review.test"},
            ).status_code
            == 200
        )
        if state == "verified":
            response = client.get(f"/api/v1/review-cases/{pair.case_id}/history")
            assert response.status_code == 200
            api_event = next(
                item
                for item in response.json()["items"]
                if item.get("destination") == "subtitle"
                and item.get("actor") == "owner"
            )
            assert api_event["previous_value"] == event["previous_value"]
        else:
            response = client.get(f"/api/v1/review-cases/{pair.case_id}")
            assert response.status_code == 200
            api_fields = {
                item["destination"]: item for item in response.json()["fields"]
            }
            assert (
                not api_fields["title"]["editable"]
                and not api_fields["subtitle"]["editable"]
            )


def test_admitted_effect_releases_database_owner_during_target_io(effects):
    from mechanical_librarian.application.operation_admission import (
        OperationAdmission as Admission,
    )
    from mechanical_librarian.domain.human_decision import HumanDecisionError
    from tests.support.evidence_led_titles import isbn_title_report, publish_title_case

    env = effects
    admission = Admission()
    lock = threading.RLock()
    repo = env.repository
    repo.bind_operation_admission(admission, lock)
    release = threading.Event()
    entered = threading.Event()
    errors = []
    results = []
    target_calls = []
    thread = None
    try:
        case_id, _ = publish_title_case(env.repository, isbn_title_report())
        base = isbn_title_report()
        other = MetadataReport.create(
            target=replace(base.target, item="other-work"),
            file=replace(base.file, identity="2" * 64),
            local_claims=base.local_claims,
            local_reasons=base.local_reasons,
            providers=base.providers,
            identifier_evidence=base.identifier_evidence,
        )
        policy = repo.current_resolved_metadata_policy(other.target.library)
        proposal = evaluate_report(other, policy.resolved_id, dict(policy.destinations))
        repo.publish(other, lambda: True)
        repo.publish_proposal(proposal)
        other_id = json.loads(repo.admit_review_case(proposal))["review_case_id"]
        other_case = ReviewCase.create_from_data(
            json.loads(repo.get_review_case(other_id))["case"]
        )
        raw = env.repository._connection.execute(
            "SELECT document FROM automatic_decisions WHERE destination='title'"
        ).fetchone()[0]
        source = AutomaticDecision.from_json(raw)
        authority = PersistedFieldEffectAuthority(repo)
        snapshot = authority.resolve(source)
        repo.grant_field_effect_consents(
            snapshot.connection, (snapshot.library,), ("title",), 5
        )
        service = GuardedFieldApplication(
            repo,
            env.target,
            env.backup,
            env.capabilities,
            authority,
            env.dependencies,
            PersistedEffectConsent(repo),
            env.recovery,
            env.reevaluation,
            env.clock,
        )
        operation = service.plan(
            source,
            connection=snapshot.connection,
            library=snapshot.library,
            work_id=snapshot.work_id,
            destination="title",
            pre_value=snapshot.pre_value,
            desired_value=snapshot.decision_value,
            target_fingerprint=snapshot.target_fingerprint,
            target_version=snapshot.target_version,
            dependency_digests=snapshot.dependency_digests,
            capability_digest=CAPABILITY,
        )
        assert operation
        plan = operation.plan
        env.target.seed(plan)
        next_source = decision("subtitle", envelope("subtitle", "new"), "f")
        env.authority.bind(
            next_source,
            connection="primary",
            library=snapshot.library,
            work_id="next-work",
            target_version="version-1",
        )
        env.consent.allow(
            connection="primary", library=snapshot.library, destination="subtitle"
        )
        next_operation = env.service.plan(
            next_source,
            connection="primary",
            library=snapshot.library,
            work_id="next-work",
            destination="subtitle",
            pre_value="old",
            desired_value=envelope("subtitle", "new"),
            target_fingerprint="d" * 64,
            target_version="version-1",
            dependency_digests=(DEPENDENCY,),
            capability_digest=CAPABILITY,
        )
        assert next_operation
        env.target.seed(next_operation.plan)
        env.service._repository = repo
        case = ReviewCase.create_from_data(
            json.loads(repo.get_review_case(case_id))["case"]
        )

        def command(destination, key, case=case):
            proposal = next(
                (p for p in case.proposals if p["destination"] == destination)
            )
            return HumanDecision.create(
                case,
                proposal_id=proposal["proposal_id"],
                target_fingerprint=case.target_fingerprint,
                destination=destination,
                actor="owner",
                outcome="keep_current",
                selected_value=None,
                idempotency_key=key,
                occurred_at=env.clock(),
            )

        replacement = command("title", "active-effect-title-refusal")
        repo.claim_field_effect(plan.plan_id, "planned", "c" * 64, env.clock())
        try:
            repo.record_human_decision(replacement)
            raise AssertionError("claimed replacement accepted")
        except HumanDecisionError as e:
            assert e.code == "already_decided"
        # The stranded claim goes back to retryable unsent; the worker below
        # applies it through every guard and a fresh claim (#1382).
        assert service.apply(plan.plan_id).state == "retryable"
        original_apply = env.target.apply
        original_read = env.target.read

        def held_apply(p):
            assert not admission.held
            assert not lock._is_owned()
            assert not env.repository._connection.in_transaction
            target_calls.append("apply_enter")
            entered.set()
            assert release.wait(5)
            result = original_apply(p)
            target_calls.append("apply_return")
            return result

        def observed_read(p):
            assert not admission.held
            assert not lock._is_owned()
            target_calls.append("read")
            return original_read(p)

        env.target.apply = held_apply
        env.target.read = observed_read

        def worker():
            try:
                with admission.classify("background"):
                    results.append(service.apply(plan.plan_id))
            except BaseException as e:
                errors.append(repr(e))

        thread = threading.Thread(target=worker)
        thread.start()
        assert entered.wait(5)
        assert repo.get_field_effect(plan.plan_id).state == "applying"
        try:
            repo.record_human_decision(replacement)
            raise AssertionError("applying replacement accepted")
        except HumanDecisionError as e:
            assert e.code == "already_decided"
        unrelated = command("title", "unrelated-foreground-keep", other_case)
        repo.record_human_decision(unrelated)
        assert any(
            (
                json.loads(x)["decision_id"] == unrelated.decision_id
                for x in repo.get_review_case_decisions(other_id)
            )
        )
        service.set_paused(True)
        try:
            env.service.apply(next_operation.plan.plan_id)
            raise AssertionError("paused next claim accepted")
        except GuardedApplicationError as e:
            assert e.code == "paused"
        assert repo.get_field_effect(next_operation.plan.plan_id).state == "planned"
        service.set_paused(False)
        repo.revoke_field_effect_consent(
            next_operation.plan.consent.consent_id, env.clock()
        )
        assert env.service.apply(next_operation.plan.plan_id).state == "superseded"
        assert not release.is_set()
        release.set()
        thread.join(5)
        assert not thread.is_alive()
        assert not errors, errors
        assert len(results) == 1 and results[0].state == "verified"
        assert service.apply(plan.plan_id).state == "verified"
        events = [
            json.loads(x) for x in repo.field_effect_event_documents(plan.plan_id)
        ]
        assert sum((x["state"] == "verified" for x in events)) == 1, events
        assert len(env.target._effects) == 1
        assert target_calls[target_calls.index("apply_return") + 1 :] == ["read"], (
            target_calls
        )
    finally:
        release.set()
        if thread is not None:
            thread.join(5)
            assert not thread.is_alive()


def test_paired_post_write_readback_projects_unconfirmed(audiobook_pair):
    op = audiobook_pair.plan()
    audiobook_pair.case.paired_mode = "partial"
    result = audiobook_pair.service.apply(op.plan.plan_id)
    assert (result.state, result.failure) == ("reconciling", "readback")
    page = audiobook_pair.repo.field_effect_activity_page(
        search=None, event_type="all", occurred_after=0, page=1, page_size=25
    )
    event = next(event for event in page["events"] if event["state"] == "reconciling")
    readable_activity_event(event, audiobook_pair.report)
    assert event["change"] == "Title and subtitle change not confirmed yet"
    assert "Title and subtitle not confirmed" in str(event["evidence"])
    assert "Both fields have not been confirmed" not in str(event["evidence"])
    assert "stopped" not in event["change"]


@pytest.mark.parametrize("audio", (False, True))
@pytest.mark.parametrize("option, expected", (("display_name", "English"),))
# `EN` is English in capitals: respelled automatically like a fill (#2251).
@pytest.mark.parametrize("current", (None, "UND", "EN"))
def test_observed_language_reaches_guarded_write_and_readback(
    effects, audio, option, expected, current
):
    from tests.support.language_reports import language_report

    report = language_report(("English", "en", "und"), current, audio=audio)
    decision = next(
        value
        for value in _automatic_decisions(
            effects, report, "language_rendering", option, qualified=True
        )
        if value.destination == "language"
    )
    authority = PersistedFieldEffectAuthority(effects.repository)
    snapshot = authority.resolve(decision)
    assert snapshot.pre_value == current
    assert snapshot.decision_value == {"kind": "text", "value": expected}
    effects.repository.grant_field_effect_consents(
        "primary", (report.target.library,), ("language",), 5
    )
    service = effects.persisted_service(effects.repository, effects.target, authority)
    arguments = dict(
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination="language",
        pre_value=snapshot.pre_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest=CAPABILITY,
    )
    with pytest.raises(GuardedApplicationError, match="authority_binding"):
        service.plan(
            decision, desired_value={"kind": "text", "value": "eng"}, **arguments
        )
    operation = service.plan(
        decision, desired_value=snapshot.decision_value, **arguments
    )
    assert operation is not None
    effects.target.seed(operation.plan)
    result = service.apply(operation.plan.plan_id)
    assert result.state == "verified"
    assert result.plan.desired_value == expected
    assert (
        effects.target._values[("primary", report.target.library, "item-1", "language")]
        == expected
    )
    assert service.apply(operation.plan.plan_id).state == "verified"
    effects.repository.close()
    effects.repository = open_repository(effects.database_path, create=False)
    assert (
        effects.repository.get_field_effect(operation.plan.plan_id).to_data()
        == result.to_data()
    )
    assert PersistedFieldEffectAuthority(effects.repository).resolve(
        decision
    ).decision_value == {"kind": "text", "value": expected}


@pytest.mark.parametrize("guard", [None, "backup", "target", "consent", "readback"])
def test_ebook_fill_uses_guarded_persisted_effect(effects, guard):
    from mechanical_librarian.adapters.field_effect_authority import (
        PersistedFieldEffectAuthority,
    )
    from mechanical_librarian.domain.automatic_decision import AutomaticDecision
    from tests.support.ebook_synopsis import (
        publish_synopsis_preview,
        synopsis_report,
    )

    case, _ = publish_synopsis_preview(effects.repository, synopsis_report())
    effects.repository.persist_shadow_outcome(case, 4)
    decision = next(
        AutomaticDecision.from_json(d)
        for d in effects.repository.get_review_case_decisions(case)
        if json.loads(d)["destination"] == "description"
    )
    authority = PersistedFieldEffectAuthority(effects.repository)
    snapshot = authority.resolve(decision)
    effects.repository.grant_field_effect_consents(
        snapshot.connection, (snapshot.library,), ("description",), 5
    )
    service = effects.persisted_service(effects.repository, effects.target, authority)
    result = service.plan(
        decision,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination="description",
        pre_value=snapshot.pre_value,
        desired_value=snapshot.decision_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest=CAPABILITY,
    )
    assert result is not None
    effects.target.seed(result.plan)
    if guard == "backup":
        effects.backup.ready_value = False
    elif guard == "target":
        effects.target.drift(result.plan, "Owner edited synopsis.")
    elif guard == "consent":
        effects.repository.revoke_field_effect_consent(
            result.plan.consent.consent_id, effects.clock()
        )
    elif guard == "readback":
        effects.target.fail_read_after_apply_for.add(result.plan.plan_id)
    before = dict(effects.target._values)
    applied = service.apply(result.plan.plan_id)
    if guard in {"backup", "target", "consent"}:
        assert applied.state == ("superseded" if guard == "consent" else "stale")
        assert effects.target._values == before
    elif guard == "readback":
        assert (applied.state, applied.failure) == ("reconciling", "target_failure")
    else:
        assert applied.state == "verified"
        assert service.apply(result.plan.plan_id).state == "verified"
        assert (
            effects.target.read(result.plan).value == "A voyage reveals a hidden city."
        )


@pytest.mark.parametrize("option", ("preserve", "title_and_subtitle"))
def test_scalar_incumbent_title_is_one_durable_no_change(effects, option):
    from mechanical_librarian.application.review_web import (
        BrowseReviewLibrary,
        InspectCurrentReviewCase,
    )
    from tests.support.proposal_evidence import (
        _report,
        consensus_local_title,
        consensus_provider_title,
    )

    report = _report(
        title="Example Work",
        local_claims=(consensus_local_title("Example Work"),),
        providers=(
            consensus_provider_title("hardcover", "Example Work"),
            consensus_provider_title("open_library", "Other Work"),
        ),
    )
    decisions = _automatic_decisions(
        effects, report, "title_layout", option, qualified=True
    )
    assert len(decisions) == 1
    decision = decisions[0]
    assert decision.destination == "title" and decision.outcome == "keep_current"
    case_id = decision.review_case_id
    document = effects.repository.persist_shadow_outcome(case_id, 4)
    selected = next(
        item
        for item in json.loads(document)["outcomes"]
        if item["destination"] == "title"
    )
    assert selected["disposition"] == "keep_current"
    assert selected["reason_code"] == "unique_supported_preservation"
    assert effects.repository.automatic_safety_state().permits("title_layout")
    authority = PersistedFieldEffectAuthority(effects.repository)
    lane = ContinuousGuardedApplication(
        effects.repository,
        {("primary", "ebooks"): effects.service},
        {("primary", "ebooks"): effects.capabilities},
        authority,
        (("primary", "ebooks"),),
        effects.clock,
        lambda *_: None,
    )
    with (
        patch.object(
            authority,
            "resolve",
            side_effect=AssertionError("no-change reached effect guards"),
        ),
        patch.object(
            effects.target, "read", side_effect=AssertionError("target read")
        ) as read,
        patch.object(
            effects.target, "apply", side_effect=AssertionError("target write")
        ) as apply,
    ):
        assert lane.schedule() == lane.schedule() == 0
        read.assert_not_called()
        apply.assert_not_called()
    assert effects.target._values == {} and effects.target._effects == {}
    assert effects.repository.pending_field_effect_decision_documents(100) == ()
    assert effects.repository._connection.execute(
        "SELECT COUNT(*) FROM field_effects"
    ).fetchone() == (0,)
    events = effects.repository._connection.execute(
        "SELECT decision_id,destination,event_id FROM field_effect_no_changes"
    ).fetchall()
    assert len(events) == 1 and events[0][:2] == (decision.decision_id, "title")
    effects.repository.close()
    effects.repository = open_repository(effects.database_path, create=False)
    assert effects.repository.persist_shadow_outcome(case_id, 4) == document
    assert effects.repository.get_review_case_decisions(case_id) == (
        decision.to_json(),
    )
    assert (
        effects.repository._connection.execute(
            "SELECT decision_id,destination,event_id FROM field_effect_no_changes"
        ).fetchall()
        == events
    )
    assert effects.repository.automatic_safety_state().permits("title_layout")
    detail = InspectCurrentReviewCase(effects.repository).run(case_id)
    title = next(item for item in detail["fields"] if item["destination"] == "title")
    assert title["current"]["value"] == "Example Work"
    assert title["automatic_decision"]["outcome"] == "keep_current"
    assert not title["needs_attention"]
    library = BrowseReviewLibrary(effects.repository).library(
        lens="all", search=None, limit=25, cursor=None
    )
    assert any(item["review_case_id"] == case_id for item in library["items"])
    activity = effects.repository.field_effect_activity_page(
        search=None, event_type="all", occurred_after=0, page=1, page_size=25
    )
    unchanged = [
        event for event in activity["events"] if event["state"] == "no_change_required"
    ]
    assert len(unchanged) == 1
    assert unchanged[0]["destination"] == "title"


def test_activity_validates_each_joined_report_once_for_repeated_automatic_events(
    effects: _EffectEnvironment,
) -> None:
    report = _target_work_report(
        (
            (
                "catalogue",
                "hardcover",
                (_target_work_candidate("catalogue", "edition-1", "work-1"),),
                True,
            ),
        )
    )
    decisions = _automatic_decisions(
        effects, report, "description_fill", "safe_plain_text", qualified=True
    )
    assert decisions
    with patch.object(
        MetadataReport, "from_json", wraps=MetadataReport.from_json
    ) as parse:
        page = effects.repository.field_effect_activity_page(
            search=None, event_type="all", occurred_after=0, page=1, page_size=25
        )
    documents = page["report_documents"]
    assert documents == {report.report_id: report.to_json()}
    assert parse.call_args_list == [((report.to_json(),), {})]
    assert page["validated_reports"] == {report.report_id: report}
    assert {event["record"]["source_kind"] for event in page["events"]} >= {
        "automatic_decision",
        "policy_transition",
    }


def test_activity_report_scalars_are_selected_page_bounded_and_search_still_validates_history(
    effects: _EffectEnvironment,
) -> None:
    from tests.support.audiobook_reports import admitted_audiobook_report

    _automatic_decisions(
        effects,
        admitted_audiobook_report(item="item-0"),
        "title_layout",
        "title_and_subtitle",
        qualified=True,
    )
    resolved = effects.repository.current_resolved_metadata_policy("audio")
    assert resolved is not None
    for index in range(1, 30):
        report = admitted_audiobook_report(item=f"item-{index}")
        proposal = evaluate_report(report, resolved.resolved_id)
        effects.repository.publish(report, lambda: True)
        effects.repository.publish_proposal(proposal)
        case_id = json.loads(effects.repository.admit_review_case(proposal))[
            "review_case_id"
        ]
        effects.repository.persist_shadow_outcome(case_id, 4)
    assert effects.repository._connection.execute(
        "SELECT count(*) FROM metadata_reports"
    ).fetchone() == (30,)
    assert (
        effects.repository._connection.execute(
            "SELECT count(*) FROM automatic_decisions"
        ).fetchone()[0]
        >= 30
    )
    query = dict(
        search=None, event_type="metadata", occurred_after=0, page=1, page_size=25
    )
    page = effects.repository.field_effect_activity_page(**query)
    selected = set(cast("dict[str, str]", page["report_documents"]))
    documents = dict(
        effects.repository._connection.execute(
            "SELECT report_id,document FROM metadata_reports"
        )
    )
    unrelated = next(
        document for key, document in documents.items() if key not in selected
    )
    scalar_calls: list[str] = []
    unrelated_calls: list[str] = []
    with sqlite3.connect(":memory:") as native:

        def extract(document: str, path: str):
            if document == unrelated:
                unrelated_calls.append(path)
                raise ValueError("unselected report scalar reached")
            if document in documents.values():
                scalar_calls.append(path)
            return native.execute(
                "SELECT json_extract(?,?)", (document, path)
            ).fetchone()[0]

        # Match the builtin variadic arity so SQLite 3.40 also invalidates an
        # already prepared statement instead of retaining its builtin callback.
        effects.repository._connection.create_function("json_extract", -1, extract)
        # This private cache is the optimization boundary under test: force the SQL path.
        projection = effects.repository._field_effect_activity
        projection._activity_page_cache.clear()
        projection._activity_page_cache_bytes = 0
        repeated = effects.repository.field_effect_activity_page(**query)
        assert repeated == page
        assert unrelated_calls == []
        assert 0 < len(scalar_calls) <= 4 * len(page["events"])
        with pytest.raises(FieldEffectError, match="^persistence$"):
            effects.repository.field_effect_activity_page(
                search="no matching text",
                event_type="metadata",
                occurred_after=0,
                page=1,
                page_size=25,
            )
    assert unrelated_calls


def test_activity_fresh_and_cached_public_projections_match_with_transient_reports(
    tmp_path: Path,
) -> None:
    from tests.support.activity_seed import seed_activity

    seeded = seed_activity(tmp_path)
    repository = seeded.repository
    reader = open_repository(
        tmp_path / "activity.sqlite",
        create=False,
        authority=repository.authority,
        cross_thread=True,
    )
    reader.configure_activity_page_reader()
    application = ContinuousGuardedApplication(
        reader,
        {},
        {},
        PersistedFieldEffectAuthority(reader),
        (("primary", "books"),),
        seeded.reader_now,
        lambda *_: None,
        activity_only=True,
        activity_snapshot=reader.field_effect_activity_snapshot,
    )
    try:
        first = application.activity(page_size=100)
        second = application.activity(page_size=100)
        assert first == second
        assert len(first["events"]) > 25
        assert {event["category"] for event in first["events"]} >= {
            "owner",
            "automatic",
            "policy",
        }
        assert all(
            "validated_reports" not in entry[4]
            for entry in reader._field_effect_activity._activity_page_cache.values()
        )
    finally:
        reader.close()
        repository.close()


@pytest.mark.parametrize(
    ("intervening_commit", "expected"),
    # This process's own commit leaves the check standing, by the rule a write
    # claims by; another program's does not (#2654, #2990).
    [(None, True), ("own", True), ("foreign", None)],
)
def test_permission_readiness_binds_fresh_check_to_its_snapshot(
    effects: _EffectEnvironment,
    intervening_commit: str | None,
    expected: bool | None,
) -> None:
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    reader.configure_activity_page_reader()
    observed = []

    def before_snapshot(statement):
        if statement == "BEGIN" and intervening_commit == "own":
            effects.repository.set_field_effect_paused(True, effects.clock())
        elif statement == "BEGIN" and intervening_commit == "foreign":
            with closing(sqlite3.connect(effects.database_path)) as other:
                other.execute("CREATE TABLE another_program(value)")
                other.execute("DROP TABLE another_program")
                other.commit()

    reader._connection.set_trace_callback(before_snapshot)
    try:

        def project(ready):
            assert reader._connection.in_transaction
            observed.append(ready)
            return {"backup_ready": ready}

        assert reader.field_effect_permission_readiness_snapshot(project) == {
            "backup_ready": expected,
        }
        assert observed == [expected]
        assert not reader._connection.in_transaction
        reader._connection.set_trace_callback(None)
        assert reader.field_effect_permission_readiness_snapshot(project) == {
            "backup_ready": True,
        }
        with pytest.raises(RuntimeError, match="projection"):
            reader.field_effect_permission_readiness_snapshot(
                lambda _: (_ for _ in ()).throw(RuntimeError("projection"))
            )
        assert not reader._connection.in_transaction
    finally:
        reader.close()


@pytest.mark.parametrize("failed_check", [False, True])
def test_permission_readiness_never_reuses_a_previous_success(
    effects: _EffectEnvironment,
    monkeypatch,
    failed_check: bool,
) -> None:
    reader = open_repository(
        effects.database_path,
        create=False,
        authority=effects.repository.authority,
        cross_thread=True,
    )
    try:
        assert reader.field_effect_permission_readiness_snapshot(
            lambda ready: {"ready": ready}
        ) == {"ready": True}
        closed = []

        class Verifier:
            def execute(self, statement):
                assert statement == "PRAGMA quick_check"
                if failed_check:
                    raise sqlite3.DatabaseError("synthetic unavailable check")
                return self

            def fetchone(self):
                return ("synthetic inconsistency",)

            def close(self):
                closed.append(True)

        monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: Verifier())
        assert reader.field_effect_permission_readiness_snapshot(
            lambda ready: {"ready": ready}
        ) == {"ready": None if failed_check else False}
        assert closed == [True]
        assert not reader._connection.in_transaction
    finally:
        reader.close()


def test_retained_audiobook_cover_plan_reopens_but_cannot_apply(tmp_path, effects):
    from mechanical_librarian.domain.automatic_decision import AutomaticDecisionError
    from mechanical_librarian.domain.cover_automatic_decision import (
        CoverAutomaticDecision,
    )
    from mechanical_librarian.domain.field_effect import FIELD_EFFECT_PLAN_SCHEMA
    from tests.support.metadata_report_schemas import retained_report_as_current

    fixture = json.loads(
        (
            Path(__file__).parents[1]
            / "support/retained_qualification_predecessors/cover.json"
        ).read_text()
    )
    # The retained bytes stay frozen. Plan v2 added only a description's
    # `desired_form` (#1995), outside a cover plan's identity, so an in-memory
    # copy relabelled as current keeps its plan id; nothing is written back.
    retained = dict(fixture["operation"])
    retained["plan"] = {**retained["plan"], "schema_version": FIELD_EFFECT_PLAN_SCHEMA}
    operation = FieldEffectOperation.from_json(
        json.dumps(retained, sort_keys=True, separators=(",", ":"))
    )
    assert operation.plan.plan_id == fixture["operation"]["plan"]["plan_id"]
    # A value's version is persisted and checked again after an upgrade, so
    # the retained target version is still the version of its pre-value.
    assert operation.plan.target_version == field_value_version(
        "cover", operation.plan.pre_value
    )
    path = tmp_path / "state.sqlite"
    with closing(open_repository(path)) as source:
        report = retained_report_as_current(fixture["report"])
        case_id, _ = publish_audiobook_preview(
            source,
            report,
            ("cover_order",),
            # The retained plan's replacement option is retired (#1363 Q11).
            selected_options={"cover_order": "fixed_source_order"},
        )
        assert case_id != fixture["consideration"]["review_case_id"]
        # The retained decision's earlier F46 digest no longer decodes.
        with pytest.raises(AutomaticDecisionError):
            CoverAutomaticDecision.from_json(fixture["decision"])
        source.record_field_effect(operation)
        source.close()
        repository = open_repository(path, create=False)
        try:
            repository.bind_current_cover_policy(
                fixture["consideration"]["policy_reference"]
            )
            repository.bind_current_cover_replay(
                fixture["consideration"]["replay_reference"]
            )
            assert repository.get_field_effect(operation.plan.plan_id) == operation
            assert not repository.field_effect_authority_is_current(
                operation.plan.authority
            )
            effects.target.seed(operation.plan)
            guarded = effects.persisted_service(
                repository, effects.target, PersistedFieldEffectAuthority(repository)
            )
            result = guarded.apply(operation.plan.plan_id)
            assert result.state == "stale" and result.failure == "authority"
            assert not effects.target._effects
        finally:
            repository.close()


@pytest.mark.parametrize("fresh_borrower", [False, True])
def test_activity_facts_refuse_commit_followed_by_raw_document_corruption(
    tmp_path, fresh_borrower
):
    import os

    from mechanical_librarian.adapters.persistence.activity_facts import (
        ActivityFactStore,
    )
    from tests.support.owner_responsiveness import OwnerResponsivenessFixture

    fixture = OwnerResponsivenessFixture(tmp_path, 10)
    # Its own file: the fixture's projector fills `activity-facts.sqlite`.
    facts = ActivityFactStore(tmp_path / "reader-facts.sqlite")
    reader = open_repository(
        fixture.database, create=False, authority=fixture.repository.authority
    )
    query = dict(
        search="no readable match",
        event_type="all",
        occurred_after=0,
        page=1,
        page_size=25,
    )
    try:
        reader.configure_activity_page_reader(facts)
        reader.initialize_activity_facts()
        reader.field_effect_activity_page(**query)
        assert facts.contents() is not None
        if fresh_borrower:
            reader.close()
        fixture.repository._connection.execute(
            "UPDATE metadata_policy_transitions SET updated_at=updated_at+1"
        )
        fixture.repository._connection.commit()
        document = (
            fixture.repository._connection.execute(
                "SELECT document FROM cover_consideration_events LIMIT 1"
            )
            .fetchone()[0]
            .encode()
        )
        raw = fixture.database.read_bytes()
        offset = raw.find(document)
        assert offset >= 0 and raw.find(document, offset + 1) == -1
        descriptor = os.open(fixture.database, os.O_WRONLY)
        try:
            os.pwrite(descriptor, b"!", offset)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        if fresh_borrower:
            reader = open_repository(
                fixture.database, create=False, authority=fixture.repository.authority
            )
            reader.configure_activity_page_reader(facts)
        with pytest.raises(FieldEffectError, match="persistence"):
            reader.field_effect_activity_page(**query)
    finally:
        reader.close()
        fixture.close()


def test_activity_facts_witness_document_sql_type_before_nonmatching_search(tmp_path):
    from mechanical_librarian.adapters.persistence.activity_facts import (
        ActivityFactStore,
    )
    from tests.support.owner_responsiveness import OwnerResponsivenessFixture

    fixture = OwnerResponsivenessFixture(tmp_path, 1)
    reader = open_repository(
        fixture.database, create=False, authority=fixture.repository.authority
    )
    # Its own file: the fixture's projector fills `activity-facts.sqlite`.
    facts = ActivityFactStore(tmp_path / "reader-facts.sqlite")
    query = dict(
        search="no readable match",
        event_type="all",
        occurred_after=0,
        page=1,
        page_size=25,
    )
    try:
        reader.configure_activity_page_reader(facts)
        reader.initialize_activity_facts()
        reader.field_effect_activity_page(**query)
        assert facts.contents() is not None
        connection = fixture.repository._connection
        columns = [
            row[1]
            for row in connection.execute(
                "PRAGMA table_info(cover_consideration_events)"
            )
        ]
        values = list(
            connection.execute(
                "SELECT * FROM cover_consideration_events LIMIT 1"
            ).fetchone()
        )
        document = columns.index("document")
        values[document] = values[document].encode()
        schema = connection.execute("PRAGMA schema_version").fetchone()
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute(
            "INSERT OR REPLACE INTO cover_consideration_events VALUES("
            + ",".join("?" for _ in values)
            + ")",
            values,
        )
        connection.commit()
        assert connection.execute("PRAGMA schema_version").fetchone() == schema
        with pytest.raises(FieldEffectError, match="persistence"):
            reader.field_effect_activity_page(**query)
    finally:
        reader.close()
        fixture.close()


def test_activity_witness_encoding_distinguishes_exact_sqlite_scalar_types():
    from mechanical_librarian.adapters.persistence.activity_facts import _encoded

    connection = sqlite3.connect(":memory:")
    try:
        values = [
            connection.execute("SELECT ?", (value,)).fetchone()
            for value in (None, 1, 1.0, "1", b"1", -0.0, 0.0)
        ]
        assert values[1] == values[2]  # Python equality cannot be the witness.
        assert len({_encoded(value) for value in values}) == len(values)
    finally:
        connection.close()


@pytest.mark.parametrize("audio", (False, True))
@pytest.mark.parametrize("current", ("eng", "en-GB", "english", "EN"))
def test_owner_accepted_language_respelling_writes_the_display_name(
    effects, audio, current
):
    """Under Ask, an owner-accepted respelling writes the name (#1314, #1496)."""
    from mechanical_librarian.domain.human_decision import HumanDecision
    from tests.support.language_reports import language_report, publish_language_case

    report = language_report(("English", "en"), current, audio=audio)
    case_id, _ = publish_language_case(effects.repository, report, destination="ask")
    effects.repository.persist_shadow_outcome(case_id, 4)
    assert not any(
        json.loads(value)["destination"] == "language"
        for value in effects.repository.get_review_case_decisions(case_id)
    )
    case = ReviewCase.create_from_data(
        json.loads(effects.repository.get_review_case(case_id))["case"]
    )
    proposal = next(
        value for value in case.proposals if value["destination"] == "language"
    )
    assert proposal["result"]["reasons"] == ["language_display_name"]
    (alternative,) = proposal["result"]["alternatives"]
    assert alternative["value"] == {"kind": "text", "value": "English"}
    decision = HumanDecision.create(
        case,
        proposal_id=proposal["proposal_id"],
        target_fingerprint=case.target_fingerprint,
        destination="language",
        actor="owner",
        outcome="accept",
        selected_value=alternative["value"],
        idempotency_key="language-respelling-owner",
        occurred_at=5,
    )
    effects.repository.record_human_decision(decision)
    authority = PersistedFieldEffectAuthority(effects.repository)
    snapshot = authority.resolve(decision)
    assert snapshot.pre_value == current
    assert snapshot.decision_value == {"kind": "text", "value": "English"}
    effects.repository.grant_field_effect_consents(
        "primary", (report.target.library,), ("language",), 6
    )
    service = effects.persisted_service(effects.repository, effects.target, authority)
    operation = service.plan(
        decision,
        desired_value=snapshot.decision_value,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination="language",
        pre_value=snapshot.pre_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest=CAPABILITY,
    )
    assert operation is not None
    effects.target.seed(operation.plan)
    result = service.apply(operation.plan.plan_id)
    assert result.state == "verified"
    assert (
        effects.target._values[("primary", report.target.library, "item-1", "language")]
        == "English"
    )


# A regional audiobook language is not respelled automatically: the case
# offers no automatic decision for it, so it is left out here.
@pytest.mark.parametrize(
    ("current", "audio"),
    [
        (current, audio)
        for current in ("eng", "en-GB", "english", "EN")
        for audio in (False, True)
        if (current, audio) != ("en-GB", True)
    ],
)
def test_automatic_language_respelling_writes_the_display_name(effects, audio, current):
    """Automatic respells a language as a fill is written, not settled as no
    change because the two spellings mean the same language (#1496, #2714)."""
    from tests.support.language_reports import language_report, publish_language_case

    report = language_report(("English", "en"), current, audio=audio)
    case_id, _ = publish_language_case(effects.repository, report)
    effects.repository.persist_shadow_outcome(case_id, 4)
    (decision,) = (
        AutomaticDecision.from_json(value)
        for value in effects.repository.get_review_case_decisions(case_id)
        if json.loads(value)["destination"] == "language"
    )
    authority = PersistedFieldEffectAuthority(effects.repository)
    snapshot = authority.resolve(decision)
    assert snapshot.pre_value == current
    assert snapshot.decision_value == {"kind": "text", "value": "English"}
    assert not effects.repository.record_current_field_effect_no_change(decision, 5)
    assert (
        effects.repository._connection.execute(
            "SELECT COUNT(*) FROM field_effect_no_changes"
        ).fetchone()[0]
        == 0
    )
    effects.repository.grant_field_effect_consents(
        "primary", (report.target.library,), ("language",), 6
    )
    service = effects.persisted_service(effects.repository, effects.target, authority)
    operation = service.plan(
        decision,
        desired_value=snapshot.decision_value,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination="language",
        pre_value=snapshot.pre_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest=CAPABILITY,
    )
    assert operation is not None
    effects.target.seed(operation.plan)
    assert service.apply(operation.plan.plan_id).state == "verified"
    assert (
        effects.target._values[("primary", report.target.library, "item-1", "language")]
        == "English"
    )


def test_automatic_language_already_spelled_so_is_no_change(effects):
    """A language already spelled as decided needs no write (#2714)."""
    from tests.support.language_reports import language_report, publish_language_case

    report = language_report(("English", "en"), "English", audio=False)
    case_id, _ = publish_language_case(effects.repository, report)
    effects.repository.persist_shadow_outcome(case_id, 4)
    decisions = [
        AutomaticDecision.from_json(value)
        for value in effects.repository.get_review_case_decisions(case_id)
        if json.loads(value)["destination"] == "language"
    ]
    assert all(
        effects.repository.record_current_field_effect_no_change(decision, 5)
        for decision in decisions
    )


def _current_cover_report(
    root: Path,
    target: TargetField,
    current: CoverSource | None,
) -> MetadataReport:
    """The qualified cover report with its target cover and ABS read replaced."""
    report, _ = _qualified_cover_report(root)
    return MetadataReport.create(
        target=replace(
            report.target,
            fields=tuple(
                target if field.destination is TargetDestination.COVER else field
                for field in report.target.fields
            ),
        ),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        cover_sources=tuple(
            sorted(
                (
                    *(
                        source
                        for source in report.cover_sources
                        if source.kind is not CoverSourceKind.ABS
                    ),
                    *((current,) if current is not None else ()),
                ),
                key=lambda source: source.source_id,
            )
        ),
    )


_DECLARED_COVER = TargetField(
    TargetDestination.COVER, TargetFieldState.VALUE, adapter_cover_value()
)
_REFUSED_DIGEST = "e" * 64


def _abs_read(state: CoverSourceState, **values: Any) -> CoverSource:
    return CoverSource(
        cover_source_id(CoverSourceKind.ABS, "descriptor"),
        CoverSourceKind.ABS,
        state,
        **values,
    )


def test_a_cover_write_binds_the_bytes_audiobookshelf_served(tmp_path) -> None:
    # The target value is the adapter's path digest; the binding is the bytes'
    # (#1853).
    report, _ = _qualified_cover_report(tmp_path / "retrieved")
    (current,) = (
        source for source in report.cover_sources if source.kind is CoverSourceKind.ABS
    )
    assert current.artifact is not None
    assert cover_pre_value(report) == "cover_" + current.artifact.original_digest
    assert cover_pre_value(report) != "cover_" + adapter_cover_value()
    refused = _current_cover_report(
        tmp_path / "refused",
        _DECLARED_COVER,
        _abs_read(CoverSourceState.DECODE_FAILED, original_digest=_REFUSED_DIGEST),
    )
    assert cover_pre_value(refused) == "cover_" + _REFUSED_DIGEST


@pytest.mark.parametrize(
    ("target", "current"),
    (
        (_DECLARED_COVER, _abs_read(CoverSourceState.ABSENT)),
        (
            TargetField(TargetDestination.COVER, TargetFieldState.MISSING),
            CoverSource(
                cover_source_id(CoverSourceKind.ABS, "absent"),
                CoverSourceKind.ABS,
                CoverSourceState.ABSENT,
            ),
        ),
        (TargetField(TargetDestination.COVER, TargetFieldState.NULL), None),
        (TargetField(TargetDestination.COVER, TargetFieldState.EMPTY), None),
    ),
    ids=("declared_404", "missing", "null", "empty"),
)
def test_a_cover_with_nothing_to_replace_is_written_as_empty(
    tmp_path, target: TargetField, current: CoverSource | None
) -> None:
    assert cover_pre_value(_current_cover_report(tmp_path, target, current)) is None


@pytest.mark.parametrize(
    ("target", "current"),
    (
        (
            _DECLARED_COVER,
            _abs_read(CoverSourceState.TIMEOUT, timeout_scope="attempted"),
        ),
        (_DECLARED_COVER, _abs_read(CoverSourceState.UNAVAILABLE)),
        (_DECLARED_COVER, _abs_read(CoverSourceState.SOURCE_CHANGED)),
        (_DECLARED_COVER, _abs_read(CoverSourceState.DECODE_FAILED)),
        (_DECLARED_COVER, _abs_read(CoverSourceState.OVERSIZED)),
        (_DECLARED_COVER, None),
        (
            TargetField(TargetDestination.COVER, TargetFieldState.MALFORMED),
            _abs_read(CoverSourceState.ABSENT),
        ),
    ),
    ids=(
        "timeout",
        "unavailable",
        "source_changed",
        "refused_without_digest",
        "reader_oversized",
        "no_read",
        "malformed_target",
    ),
)
def test_a_cover_read_holding_no_bytes_binds_no_write(
    tmp_path, target: TargetField, current: CoverSource | None
) -> None:
    with pytest.raises(FieldEffectError, match="^authority_binding$"):
        cover_pre_value(_current_cover_report(tmp_path, target, current))


def test_two_audiobookshelf_reads_bind_no_write(tmp_path) -> None:
    # The binding names one read; two current reads cannot say which bytes the
    # write replaces, even when each holds a digest.
    report, _ = _qualified_cover_report(tmp_path)
    second = CoverSource(
        cover_source_id(CoverSourceKind.ABS, "second"),
        CoverSourceKind.ABS,
        CoverSourceState.DECODE_FAILED,
        original_digest=_REFUSED_DIGEST,
    )
    doubled = MetadataReport.create(
        target=report.target,
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        cover_sources=tuple(
            sorted(
                (
                    *(
                        source
                        for source in report.cover_sources
                        if source.kind is not CoverSourceKind.EPUB
                    ),
                    second,
                ),
                key=lambda source: source.source_id,
            )
        ),
    )
    with pytest.raises(FieldEffectError, match="^authority_binding$"):
        cover_pre_value(doubled)


def test_a_stopped_pair_whose_subtitle_was_replaced_is_history(audiobook_pair):
    """CodeRabbit R1 4948168150: a title and subtitle pair whose subtitle
    decision is no longer current is not a current stopped write, as the
    retry reads it: Activity does not count it, and nothing offers it."""
    pair = audiobook_pair
    operation = pair.plan()
    plan_id = operation.plan.plan_id
    clock = pair.env.clock
    subtitle = operation.plan.subtitle_companion.authority.decision_id

    def stop() -> None:
        pair.repo.transition_field_effect(
            plan_id,
            "retryable"
            if pair.service.status(plan_id).state == "retryable"
            else "planned",
            "stale",
            clock(),
            "retry_exhausted",
        )

    def current(value: int) -> None:
        pair.repo._connection.execute(
            "UPDATE field_effect_authorities SET current=? WHERE decision_id=?",
            (value, subtitle),
        )

    def summary() -> tuple[object, object]:
        data = pair.repo.field_effect_activity_summary()
        return data["retry_waiting"], data["owner_action_required"]

    stop()
    assert summary() == (1, 0)
    current(0)
    assert summary() == (0, 0)
    clock.value += 2 * 86_400
    assert pair.repo.revive_due_field_effect_retries(clock()) == 0
    current(1)
    for _ in range(FIELD_EFFECT_RETRY_ROUNDS - 1):
        clock.value += 2 * 86_400
        assert pair.repo.revive_due_field_effect_retries(clock()) == 1
        stop()
    assert summary() == (0, 1)
    current(0)
    assert summary() == (0, 0)
    with pytest.raises(FieldEffectError, match="not_retryable"):
        pair.repo.retry_stopped_field_effect(plan_id, clock())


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


def test_a_write_whose_permission_was_withdrawn_is_not_said_never_given(
    effects: _EffectEnvironment,
) -> None:
    """A write is planned only under a write permission. `consent` is recorded
    when that permission is no longer current at the claim, because the owner
    removed it or it lapsed, so Activity says it ended (#2606)."""
    operation = _plan(effects, suffix="c")
    _current_case(effects, operation)
    assert operation.plan.consent is not None  # given when planned
    effects.consent.revoked.add(operation.plan.consent.consent_id)
    stopped = effects.service.apply(operation.plan.plan_id)
    assert (stopped.state, stopped.failure) == ("stale", "consent")
    reason = failure_reason(stopped.failure, stopped.state)
    assert reason != "Write permission was not given"
    assert reason == "Write permission ended before this change was written"
