"""Read Activity as the owner does, and again across a regeneration."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import cast

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence.activity_facts import ActivityFactStore
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.interfaces.web.app import _ActivityResponse
from tests.support.ledger_partition import opens, regenerate

# Activity's rows whose source is ledger (ADR-0108), by the identifier each
# row carries: an owner decision's event, a write plan (its row is the plan's
# group), a no-change row, an owner's authored description and an owner's cover
# choice. A choice the question check carried has no row of its own.
LEDGER_ROW_IDS = (
    "SELECT event_id FROM human_decision_events "
    "UNION ALL SELECT plan_id FROM field_effects "
    "UNION ALL SELECT event_id FROM field_effect_no_changes "
    "UNION ALL SELECT decision_id FROM owner_authored_descriptions "
    "UNION ALL SELECT selection.selection_id FROM owner_cover_selections selection "
    "JOIN human_decisions decision ON decision.decision_id=selection.decision_id "
    "WHERE decision.carried_from IS NULL"
)


def activity_paths(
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


def regenerated_reading(path: Path) -> tuple[dict[str, str], set[str]]:
    """Read the store's ledger rows on Activity, regenerate its derived
    partition and read them again: each is listed with the same work, library
    and work id, found by its title, and an owner's row keeps its author label
    and value facts byte for byte. Returns the owner rows' author labels and
    the automatic rows."""
    connection = sqlite3.connect(path)
    try:
        ledger = {row_id for (row_id,) in connection.execute(LEDGER_ROW_IDS)}
    finally:
        connection.close()
    before = {
        row_id: event
        for row_id, event in activity_paths(path).items()
        if row_id in ledger
    }
    assert set(before) == ledger
    regenerate(path)
    assert opens(path)
    after = activity_paths(path)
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
        assert row_id in activity_paths(path, search=title), row_id
    return {row_id: str(before[row_id]["author_label"]) for row_id in owner}, set(
        before
    ) - set(owner)


def _read(
    reader: SQLiteMetadataReportRepository,
    search: str | None = None,
    page: int = 1,
    page_size: int = 25,
    event_type: str = "all",
) -> dict[str, object]:
    """One page as the composed application reads it: inside one snapshot."""
    return reader.field_effect_activity_snapshot(
        lambda: reader.field_effect_activity_page(
            search=search,
            event_type=event_type,
            occurred_after=0,
            page=page,
            page_size=page_size,
        )
    )
