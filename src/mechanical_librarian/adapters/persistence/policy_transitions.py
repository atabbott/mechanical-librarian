"""How a metadata policy change settles.

The change's header counts its items. Policy activation, review preparation and
the start of preparation each move items, so what they share is kept here,
where none of them imports another.
"""

from __future__ import annotations

import sqlite3


def refresh_policy_transition(
    connection: sqlite3.Connection, transition_id: str, updated_at: int
) -> None:
    """Settle a transition's header from its items, never back in time."""
    counts = connection.execute(
        "SELECT COUNT(*),COALESCE(SUM(state='complete'),0),COALESCE(SUM(state='failed'),0) FROM metadata_policy_transition_items WHERE transition_id=?",
        (transition_id,),
    ).fetchone()
    state = (
        "processing"
        if counts[1] + counts[2] < counts[0]
        else ("completed_with_failures" if counts[2] else "completed")
    )
    connection.execute(
        "UPDATE metadata_policy_transitions SET state=?,completed=?,failed=?,"
        "updated_at=MAX(updated_at,?) WHERE transition_id=?",
        (state, counts[1], counts[2], updated_at, transition_id),
    )


def release_removed_libraries_from_transition(
    connection: sqlite3.Connection,
    configured: set[tuple[str, str]],
    released_at: int,
) -> None:
    """Take the books of libraries no longer configured out of a policy change.

    Nothing prepares them, so a waiting one would keep the change processing,
    and every later one refused, and a retry of a failed one would do the same
    (#2942). Each is superseded, as a book that moved on to a newer report is.
    A change that had finished keeps the time it finished.
    """
    rows = connection.execute(
        "SELECT item.transition_id,item.connection_name,item.library_name,"
        "SUM(item.state='pending') "
        "FROM metadata_policy_state active "
        "JOIN metadata_policy_transitions transition "
        "ON transition.generation=active.generation "
        "JOIN metadata_policy_transition_items item "
        "ON item.transition_id=transition.transition_id "
        "WHERE item.state IN ('pending','failed') GROUP BY 1,2,3"
    ).fetchall()
    for transition_id, connection_name, library_name, pending in rows:
        if (connection_name, library_name) in configured:
            continue
        connection.execute(
            "UPDATE metadata_policy_transition_items SET state='complete',"
            "failure_code='stale',updated_at=MAX(updated_at,?) "
            "WHERE transition_id=? AND connection_name=? AND library_name=? "
            "AND state IN ('pending','failed')",
            (
                released_at if pending else 0,
                transition_id,
                connection_name,
                library_name,
            ),
        )
        refresh_policy_transition(
            connection, transition_id, released_at if pending else 0
        )
