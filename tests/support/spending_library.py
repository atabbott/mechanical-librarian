"""A prepared library grown to many works by copying its rows, for proving
that the monthly limit's background wake costs the same at any size
(ADR-0120 S8, #2278).

Each copy renames the identities it keys by, keeping their shape, so every
CHECK holds; the append-only triggers are lifted while it copies. The
copies are not a library a scan could produce, only rows of its shape.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

# The rows a work spreads over that the wake and the group read.
_TABLES = (
    "review_preparation_work",
    "current_metadata_report_lineages",
    "current_metadata_reports",
    "current_review_case_lineages",
    "current_review_packages",
    "current_cover_considerations",
    "cover_considerations",
    "current_description_advice",
    "description_advice_attempts",
    "proposal_sets",
)
_KEYED = {
    "item_id",
    "review_case_id",
    "consideration_id",
    "work_id",
    "attempt_id",
    "report_id",
    "proposal_set_id",
}


def grow(database: Path, copies: int) -> None:
    """Add ``copies`` copies of every work's rows to ``database``."""
    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA foreign_keys=OFF")
        triggers = connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='trigger'"
        ).fetchall()
        for name, _sql in triggers:
            connection.execute(f'DROP TRIGGER "{name}"')
        for table in _TABLES:
            columns = [
                row[1] for row in connection.execute(f"PRAGMA table_info({table})")
            ]
            rows = connection.execute(f"SELECT * FROM {table}").fetchall()
            for copy in range(1, copies + 1):
                connection.executemany(
                    f"INSERT INTO {table} VALUES({','.join('?' * len(columns))})",
                    (
                        tuple(
                            _renamed(column, value, copy)
                            for column, value in zip(columns, row, strict=True)
                        )
                        for row in rows
                    ),
                )
        for _name, sql in triggers:
            connection.execute(sql)
        connection.commit()
    finally:
        connection.close()


def _renamed(column: str, value: object, copy: int) -> object:
    if column == "package_position" and type(value) is int:
        return value + copy * 1_000
    if type(value) is not str or not (column in _KEYED or column.endswith("_id")):
        return value
    if column == "library_id":
        return value
    if len(value) >= 24:
        return value[:-8] + f"{copy:08x}"
    return f"{value}-{copy}"
