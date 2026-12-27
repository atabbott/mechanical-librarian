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
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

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
from mechanical_librarian.application.review_web import InspectCurrentReviewCase
from mechanical_librarian.domain import automatic_decision
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from tests.support.prepared_library import Library, accept, prepared, regenerate
from tests.support.prepared_library import library as library
from tests.support.waiting_writes import FieldLane, decision_plans, owner_decision_id

if TYPE_CHECKING:
    from mechanical_librarian.application.continuous_field_effects import (
        ContinuousFieldEffectRepository,
    )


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


def test_the_permission_plan_leaves_out_what_an_earlier_version_decided(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    decision = library.automatic()
    _owner_accept_without_consent(library)
    reader = _reader(library)

    def plan_groups() -> tuple[int, dict[tuple[str, str], int]]:
        plan = cast(dict[str, object], reader.activity_permission_readiness()["plan"])
        return int(cast(int, plan["total"])), {
            (str(group["kind"]), str(group["destination"])): int(
                cast(int, group["count"])
            )
            for group in cast(list[dict[str, object]], plan["groups"])
        }

    total, groups = plan_groups()
    assert total == 2 and groups[("automatic", "authors")] == 1

    _make_stale(monkeypatch, decision)

    # The plan beside each field says what permission would write: the owner's
    # value, and no automatic group for the decision that never writes.
    total, groups = plan_groups()
    assert total == 1
    assert ("automatic", "authors") not in groups
    assert sum(groups.values()) == 1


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


def test_an_upgrade_that_changes_a_record_replaces_the_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The work's pages read every decision as authority. A release that
    changes a qualification record takes a new derived version
    (tests/architecture/test_derived_version.py), so its start regenerates
    the decision under the new record and both pages open (#2706)."""
    with prepared(tmp_path, automatic=True, library_model="publication") as library:
        _make_stale(monkeypatch, library.automatic())

        regenerate(library, 100, entry="start")

        assert library.automatic().qualification_manifest_sha256 == "f" * 64
        pages = InspectCurrentReviewCase(library.root)
        assert pages.run(library.case_id())
        assert "automatic_decision_recorded" in {
            item["kind"]
            for item in cast(
                list[dict[str, object]], pages.history(library.case_id())["items"]
            )
        }


def test_the_count_and_the_lane_agree_on_what_an_earlier_version_decided(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision recorded under a manifest that is no longer current is
    counted as decided by an earlier version, as the lane steps over it."""
    decision = library.automatic()
    qualification = json.dumps(
        [
            decision.policy_category,
            decision.policy_option,
            decision.qualification_manifest_sha256,
        ]
    )
    assert _earlier_qualification(qualification) is False
    assert (
        ContinuousGuardedApplication._pending_decision(decision.to_json()) == decision
    )

    _make_stale(monkeypatch, decision)

    assert _earlier_qualification(qualification) is True
    assert ContinuousGuardedApplication._pending_decision(decision.to_json()) == (
        decision.occurred_at,
        decision.decision_id,
    )


def _resealed(document: dict[str, object]) -> str:
    return json.dumps(document, separators=(",", ":"), sort_keys=True)


@pytest.mark.parametrize(
    "damage",
    [
        ("qualification_manifest_sha256", "e" * 64),
        ("qualification_manifest_sha256", None),
        ("qualification_manifest_sha256", 7),
        ("qualification_manifest_sha256", ["f" * 64]),
        ("occurred_at", 10**15),
        ("occurred_at", -1),
        ("decision_id", "automatic_decision_" + "0" * 64),
        ("decision_id", "x"),
    ],
    ids=(
        "manifest-not-sealed",
        "manifest-null",
        "manifest-number",
        "manifest-list",
        "far-future-timestamp",
        "negative-timestamp",
        "other-decision-id",
        "malformed-decision-id",
    ),
)
def test_the_lane_steps_over_only_an_intact_earlier_decision(
    library: Library, monkeypatch: pytest.MonkeyPatch, damage: tuple[str, object]
) -> None:
    """Only manifest currency is relaxed. A stale document damaged in any
    other way raises, so its key never moves the schedule cursor: a far-future
    timestamp would otherwise skip every valid decision after it."""
    decision = library.automatic()
    _make_stale(monkeypatch, decision)
    data = json.loads(decision.to_json())
    key, value = damage
    data[key] = value

    with pytest.raises(automatic_decision.AutomaticDecisionError):
        ContinuousGuardedApplication._pending_decision(_resealed(data))


class _TwoConnections(ContinuousGuardedApplication):
    def _capability_readiness(
        self, libraries: tuple[str, ...], *, force: bool
    ) -> list[dict[str, object]]:
        return [
            {
                "connection": connection,
                "library": library,
                "destinations": [{"destination": "authors"}],
            }
            for connection, library in self._libraries
        ]


def test_same_named_libraries_on_two_connections_are_counted_apart() -> None:
    """A stale decision in primary/books neither counts against nor leaves
    unselectable the library of the same name on another connection."""
    reader = object.__new__(_TwoConnections)
    rows = tuple(
        {
            "connection": connection,
            "library": "books",
            "origin": "automatic",
            "destination": "authors",
            "count": 1,
            "stale_manifest": stale,
        }
        for connection, stale in (("primary", 1), ("secondary", 0))
    )
    reader._repository = cast(
        "ContinuousFieldEffectRepository",
        SimpleNamespace(pending_field_effect_decision_counts=lambda: rows),
    )
    reader._libraries = (("primary", "books"), ("secondary", "books"))

    permission, applicable = reader._permission_projection(
        {"consented_destinations": [], "lapsed_consents": []}
    )

    assert applicable == {
        ("primary", "books", "authors"): 0,
        ("secondary", "books", "authors"): 1,
    }
    assert [
        (value["connection"], cast(dict[str, int], value["prepared"])["stale_manifest"])
        for value in cast(list[dict[str, object]], permission["configured_libraries"])
    ] == [("primary", 1), ("secondary", 0)]
    assert [
        (
            capability["connection"],
            cast(list[dict[str, object]], capability["destinations"])[0]["prepared"],
        )
        for capability in cast(list[dict[str, object]], permission["capabilities"])
    ] == [("primary", 0), ("secondary", 1)]
