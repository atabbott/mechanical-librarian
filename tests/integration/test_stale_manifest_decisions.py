"""Prepared changes an earlier version decided are counted apart (#1261).

An automatic field decision carries the qualification manifest current when
it was recorded. A later version that changes that option's qualification
makes the manifest stale: the decision can no longer authorize a write, so
granting consent would not apply it. Activity counts those per library beside
Waiting for permission, and leaves them out of it. The scheduler steps over one
instead of stopping every decision behind it, and granting consent with one
pending still works.

These drive the real preparation harness of `tests/support/prepared_library.py`.
An upgrade that changes the manifest is stood in for by changing the current
manifest of the decision's option after it was recorded, which is the only
input `qualification_manifest_is_current` reads. Activity's Events still
shows the decision, read afresh after a restart: it is history, parsed
without asking whether it could still authorize a write.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence.field_effect_activity import (
    _earlier_qualification,
)
from mechanical_librarian.application.continuous_field_effects import (
    SUPPORTED_DESTINATIONS,
    ContinuousGuardedApplication,
)
from mechanical_librarian.domain import automatic_decision
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from tests.support.prepared_library import Library, accept
from tests.support.prepared_library import library as library
from tests.support.waiting_writes import FieldLane, decision_plans, owner_decision_id


def _make_stale(monkeypatch: pytest.MonkeyPatch, decision: AutomaticDecision) -> None:
    """A newer version qualifies the decision's option under another manifest."""
    current: Callable[[str, str], str] = (
        automatic_decision._current_qualification_manifest_sha256
    )

    def newer(category: str, option: str) -> str:
        if (category, option) == (decision.policy_category, decision.policy_option):
            return "f" * 64
        return current(category, option)

    monkeypatch.setattr(
        automatic_decision, "_current_qualification_manifest_sha256", newer
    )


def _reader(library: Library) -> ContinuousGuardedApplication:
    """Activity's dedicated reader, as composition builds it."""
    return ContinuousGuardedApplication(
        library.root,
        {},
        {},
        PersistedFieldEffectAuthority(library.root),
        (("primary", "ebooks"),),
        lambda: library.now[0],
        lambda *_: None,
        activity_only=True,
    )


def _activity(reader: ContinuousGuardedApplication) -> dict[str, object]:
    return reader.activity(
        search=None, event_type="all", range_days=30, page=1, page_size=25
    )


def _owner_accept_without_consent(library: Library) -> str:
    """An owner's accepted value in a field no consent covers."""
    case = library.case()
    destination = next(
        str(value)
        for _, value in library.attention()
        if value in {proposal["destination"] for proposal in case.proposals}
    )
    decision = accept(case, destination, "stale-manifest-owner", 11)
    library.root.record_human_decision(decision)
    return decision.decision_id


def _counts(library: Library) -> dict[tuple[str, str], tuple[int, int]]:
    return {
        (str(row["origin"]), str(row["destination"])): (
            int(cast(int, row["count"])),
            int(cast(int, row["stale_manifest"])),
        )
        for row in library.root.pending_field_effect_decision_counts()
    }


def test_the_prepared_counts_name_a_stale_manifest(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    decision = library.automatic()
    owner = _owner_accept_without_consent(library)
    owner_destination = next(
        str(row["destination"])
        for row in library.root.pending_field_effect_decision_counts()
        if row["origin"] == "human"
    )
    assert owner
    assert _counts(library) == {
        ("automatic", "authors"): (1, 0),
        ("human", owner_destination): (1, 0),
    }

    _make_stale(monkeypatch, decision)

    # Still prepared, so every other count is unchanged; only the automatic
    # row says its one decision cannot apply.
    assert _counts(library) == {
        ("automatic", "authors"): (1, 1),
        ("human", owner_destination): (1, 0),
    }


def test_activity_counts_them_beside_awaiting_permission(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    decision = library.automatic()
    _owner_accept_without_consent(library)
    reader = _reader(library)
    before = _activity(reader)
    assert cast(dict[str, int], before["waiting"])["awaiting_permission"] == 2
    assert before["configured_libraries"] == [
        {
            "connection": "primary",
            "library": "ebooks",
            "prepared": {"automatic": 1, "human": 1, "total": 2, "stale_manifest": 0},
        }
    ]

    _make_stale(monkeypatch, decision)

    after = _activity(reader)
    # Granting consent would apply the owner's value only.
    assert cast(dict[str, int], after["waiting"])["awaiting_permission"] == 1
    assert after["configured_libraries"] == [
        {
            "connection": "primary",
            "library": "ebooks",
            "prepared": {"automatic": 1, "human": 1, "total": 2, "stale_manifest": 1},
        }
    ]
    assert after["prepared"] == {
        "automatic": 1,
        "human": 1,
        "total": 2,
        "stale_manifest": 1,
    }
    # The narrow consent read Library uses says the same.
    consent = reader.activity_consent()
    assert cast(dict[str, int], consent["waiting"])["awaiting_permission"] == 1
    assert consent["configured_libraries"] == after["configured_libraries"]

    # Each destination counts what its permission would carry, so the offer's
    # prepared changes agree with Waiting for permission.
    def destination_prepared(activity: dict[str, object]) -> dict[str, int]:
        return {
            str(destination["destination"]): int(cast(int, destination["prepared"]))
            for capability in cast(list[dict[str, object]], activity["capabilities"])
            for destination in cast(list[dict[str, object]], capability["destinations"])
            if destination["prepared"]
        }

    before_prepared = destination_prepared(before)
    assert before_prepared["authors"] == 1
    assert sum(before_prepared.values()) == 2
    after_prepared = destination_prepared(after)
    assert "authors" not in after_prepared
    assert sum(after_prepared.values()) == 1
    assert destination_prepared(consent) == after_prepared


def test_a_stale_manifest_holds_up_nothing_behind_it(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    decision = library.automatic()
    library.root.grant_field_effect_consents("primary", ("ebooks",), ("authors",), 12)
    owner = owner_decision_id(library)
    lane = FieldLane(library, tmp_path)
    _make_stale(monkeypatch, decision)
    library.now[0] = 13

    for _ in range(3):
        lane.scheduler._run_until_idle()

    # The stale decision plans nothing; the owner's value behind it plans.
    assert decision_plans(library.root, decision.decision_id) == []
    assert len(decision_plans(library.root, owner)) == 1
    # It is counted in Activity, not reported as a failure.
    assert lane.scheduler._last_failure is None
    # A direct schedule steps over it too.
    assert lane.scheduler.schedule() == 0


def test_the_consent_check_steps_over_a_stale_manifest(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Granting consent probes each library through one of its prepared works
    first; a stale-manifest decision is passed by rather than refused."""
    decision = library.automatic()
    _owner_accept_without_consent(library)
    lane = FieldLane(library, tmp_path)
    _make_stale(monkeypatch, decision)
    library.now[0] = 13

    (readiness,) = lane.scheduler._capability_readiness(("ebooks",), force=True)

    assert readiness["state"] == "allowed"
    assert {
        str(destination["destination"])
        for destination in cast(list[dict[str, object]], readiness["destinations"])
        if destination["state"] == "allowed"
    } == set(SUPPORTED_DESTINATIONS)


def _decision_event(activity: dict[str, object], decision_id: str) -> dict[str, object]:
    (event,) = (
        event
        for event in cast(list[dict[str, object]], activity["events"])
        if event["event_id"] == decision_id
    )
    return event


def test_activity_shows_a_stale_decision_read_afresh_after_a_restart(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After an upgrade the process starts again with no Activity memo: the
    first read projects the stale decision's ledger row and shows it."""
    decision = library.automatic()
    _owner_accept_without_consent(library)
    shown = _decision_event(_activity(_reader(library)), decision.decision_id)
    _make_stale(monkeypatch, decision)
    library.close()
    library.reopen()

    after = _activity(_reader(library))

    assert _decision_event(after, decision.decision_id) == shown
    assert cast(dict[str, int], after["waiting"])["awaiting_permission"] == 1
    # History parses it; authority still refuses it.
    with pytest.raises(automatic_decision.AutomaticDecisionError):
        AutomaticDecision.from_json(decision.to_json())


def test_granting_permission_with_a_stale_decision_returns_activity(
    library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`enable` commits the grant and then answers with Activity, which must
    project the stale decision's ledger row rather than fail after the grant."""
    decision = library.automatic()
    _owner_accept_without_consent(library)
    _make_stale(monkeypatch, decision)
    library.close()
    library.reopen()
    lane = FieldLane(library, tmp_path)
    library.now[0] = 13

    activity = lane.scheduler.enable(
        (("ebooks", tuple(sorted(SUPPORTED_DESTINATIONS))),)
    )

    assert _decision_event(activity, decision.decision_id)["origin"] == (
        "automatic_policy"
    )
    assert activity["enabled_libraries"] == [
        {"connection": "primary", "library": "ebooks"}
    ]
    # The grant does not make the stale decision writable.
    for _ in range(3):
        lane.scheduler._run_until_idle()
    assert decision_plans(library.root, decision.decision_id) == []


@pytest.mark.parametrize(
    "manifest",
    ["f" * 64, None, 7, ["f" * 64]],
    ids=("other-digest", "null", "number", "list"),
)
def test_the_count_and_the_lane_agree_on_what_an_earlier_version_decided(
    library: Library, manifest: object
) -> None:
    """A manifest that is not a current digest string, null included, is
    counted as decided by an earlier version, as the lane steps over it."""
    decision = library.automatic()
    data = json.loads(decision.to_json())
    data["qualification_manifest_sha256"] = manifest
    document = json.dumps(data, separators=(",", ":"), sort_keys=True)
    qualification = json.dumps(
        [decision.policy_category, decision.policy_option, manifest]
    )

    stepped_over = ContinuousGuardedApplication._pending_decision(document)

    assert stepped_over == (decision.occurred_at, decision.decision_id)
    assert _earlier_qualification(qualification) is True
    # The current manifest is neither.
    current = json.dumps(
        [
            decision.policy_category,
            decision.policy_option,
            decision.qualification_manifest_sha256,
        ]
    )
    assert _earlier_qualification(current) is False
    assert (
        ContinuousGuardedApplication._pending_decision(decision.to_json()) == decision
    )
