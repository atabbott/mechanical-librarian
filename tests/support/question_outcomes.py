"""What the question check recorded for a field, and a report with another
publisher for it to read."""

from __future__ import annotations

from mechanical_librarian.domain.metadata_report import MetadataReport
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
