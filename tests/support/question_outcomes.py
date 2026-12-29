"""What the question check recorded for a field, a report with another
publisher for it to read, and an upgrade between two readings."""

from __future__ import annotations

from typing import Any

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.application.regenerate_derived import regenerate_derived
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.interfaces.cli import regenerate as cli
from tests.support.ledger_partition import rewrite
from tests.support.owner_values import OwnerStore, rewritten


def _outcomes(store: OwnerStore) -> list[tuple[str, str, int, str | None]]:
    """Every check outcome: answer, case, episode, outcome, carried row."""
    return [
        tuple(row)
        for row in store.repository._connection.execute(
            "SELECT review_case_id,outcome,episode,carried_decision_id "
            "FROM carry_outcomes ORDER BY checked_at,episode"
        )
    ]


def _record(store: OwnerStore, destination: str = "title") -> tuple[object, ...]:
    row = store.repository._connection.execute(
        "SELECT answer_id,review_case_id,episode,previous_answer_id,carry_eligible "
        "FROM owner_field_answers WHERE destination=?",
        (destination,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def _publisher_changed(report: MetadataReport) -> MetadataReport:
    """The same work read again with only an unrelated field changed, so the
    later case asks the title question it asked before."""
    return rewritten(report, publisher="Changed Elsewhere")


def _not_configured() -> Any:
    raise FileNotFoundError


def regenerate_store(store: OwnerStore) -> OwnerStore:
    """Stop an `OwnerStore`, run `regenerate-derived` over its file as an
    upgrade leaves it, and open it again under the same policy."""
    resolved, ticks = store.resolved, store.ticks
    store.close()
    path = store.root / "owner.sqlite"
    assert (
        rewrite(
            path, f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION + 1}"
        )
        == 1
    )
    lines: list[str] = []
    outcome = regenerate_derived(
        SQLiteRegenerationStore(path, lambda: 1_700_000_000 + ticks),
        retire_pending=False,
        configuration=_not_configured,
    )
    assert cli.render(outcome, lines.append) == 0, lines
    reopened = OwnerStore(store.root, None)
    reopened.resolved, reopened.ticks = resolved, ticks
    return reopened
