"""The Audiobookshelf library each library's write permission was given for.

Write permission is given for one Audiobookshelf library (ADR-0039, "Consent
across a changed library"). Settings can point a library at another one, on
the same server or another, and the books there are not the ones the owner
agreed to have written: the permission then reads as lapsed until the owner
gives it again, and a grant binds it to the library Settings names. A new
address for the same library keeps it, as the owner's answers and pins do,
since both follow the library's books.

A permission an earlier build kept has no row until the Settings the process
starts with bind it, or its next write does. One for a library those
Settings do not name is bound to no library (a NULL ID), so it reads as
lapsed whichever library Settings later name for it. A repository composed
without the configured libraries checks nothing, as before.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping

ConsentLibraryIds = Mapping[tuple[str, str], str]


def consent_library_changed(
    connection: sqlite3.Connection,
    library_ids: ConsentLibraryIds | None,
    connection_name: str,
    library: str,
) -> bool:
    """Whether Settings now names another library than the permission's."""
    if library_ids is None:
        return False
    configured = library_ids.get((connection_name, library))
    if configured is None:
        return False
    row = connection.execute(
        "SELECT library_id FROM field_effect_consent_libraries "
        "WHERE connection_name=? AND library_name=?",
        (connection_name, library),
    ).fetchone()
    return row is not None and row[0] != configured


def bind_consent_library_unknown(
    connection: sqlite3.Connection,
    connection_name: str,
    library: str,
    bound_at: int,
) -> None:
    """Bind a kept permission to no library, unless it is bound already."""
    connection.execute(
        "INSERT INTO field_effect_consent_libraries"
        "(connection_name,library_name,library_id,bound_at) VALUES(?,?,NULL,?) "
        "ON CONFLICT(connection_name,library_name) DO NOTHING",
        (connection_name, library, bound_at),
    )


def bind_consent_library(
    connection: sqlite3.Connection,
    library_ids: ConsentLibraryIds | None,
    connection_name: str,
    library: str,
    bound_at: int,
    *,
    granted: bool,
) -> None:
    """Record the library Settings names for the permission.

    A grant replaces the row; a write only fills a missing one, so a
    permission an earlier build kept is bound where it is first used.
    """
    if library_ids is None:
        return
    configured = library_ids.get((connection_name, library))
    if configured is None:
        return
    connection.execute(
        "INSERT INTO field_effect_consent_libraries"
        "(connection_name,library_name,library_id,bound_at) VALUES(?,?,?,?) "
        + (
            "ON CONFLICT(connection_name,library_name) DO UPDATE SET "
            "library_id=excluded.library_id,bound_at=excluded.bound_at"
            if granted
            else "ON CONFLICT(connection_name,library_name) DO NOTHING"
        ),
        (connection_name, library, configured, bound_at),
    )
