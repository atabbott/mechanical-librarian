"""Builds either side of a plain-index change (ADR-0108, #2149).

`another_index_set` makes this process a build whose plain indexes differ
from this one's: every reader of the schema, the build partition and the
regeneration sees the patch, as an earlier or later build would.
`update_in_place` runs the index update's own statements over a connection,
without the command's admission, backup or validation, so its result can be
compared on any SQLite. `schema_objects`, `index_lists` and `row_digests` read
what "equal to a fresh database" compares.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Sequence

import pytest

from mechanical_librarian.adapters.persistence import (
    database_creation,
    regeneration,
    schema,
)

_INDEX_NAME = re.compile(r"CREATE (?:UNIQUE )?INDEX (\w+) ON ")


def another_index_set(
    monkeypatch: pytest.MonkeyPatch,
    *,
    drop: Sequence[str] = (),
    add: Sequence[str] = (),
) -> None:
    """This build as one without the indexes named in `drop` and with the
    `CREATE INDEX` statements in `add`, created after every other object."""
    create = schema._create_schema
    expected = schema._expected_schema_objects
    added: list[tuple[str, str, str | None]] = []
    for sql in add:
        match = _INDEX_NAME.match(sql)
        assert match is not None, sql
        added.append(("index", match[1], sql))

    def created(connection: sqlite3.Connection) -> None:
        create(connection)
        # An added index may name the fold, which SQLite resolves as it
        # creates the index.
        schema._register_casefold(connection)
        for name in drop:
            connection.execute(f'DROP INDEX "{name}"')
        for sql in add:
            connection.execute(sql)

    def objects() -> list[tuple[str, str, str | None]]:
        return sorted(
            [*(entry for entry in expected() if entry[1] not in drop), *added]
        )

    for module in (schema, database_creation):
        monkeypatch.setattr(module, "_create_schema", created)
    for module in (schema, regeneration):
        monkeypatch.setattr(module, "_expected_schema_objects", objects)


def update_in_place(connection: sqlite3.Connection) -> frozenset[str]:
    """The index update's statements in one exclusive transaction; returns
    the derived tables it updated."""
    connection.commit()
    connection.execute("BEGIN EXCLUSIVE")
    try:
        tables = schema._plain_index_difference(connection)
        regeneration._update_plain_indexes(connection, schema.build_partition(), tables)
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    return tables


def schema_objects(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    """Every object, sorted: creation order is not compared."""
    return sorted(
        connection.execute("SELECT type,name,tbl_name,sql FROM sqlite_master"),
        key=repr,
    )


def index_lists(connection: sqlite3.Connection) -> dict[str, list[tuple[object, ...]]]:
    """Each table's indexes in SQLite's own order, which the planner reads."""
    return {
        table: [
            tuple(row[1:])
            for row in connection.execute(
                "SELECT * FROM pragma_index_list(?)", (table,)
            )
        ]
        for (table,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
    }


def row_digests(connection: sqlite3.Connection) -> dict[str, str]:
    """A digest of each table's rows: by rowid, with it, where the table has
    one, and otherwise sorted."""
    digests: dict[str, str] = {}
    for table, sql in connection.execute(
        "SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall():
        quoted = '"' + table.replace('"', '""') + '"'
        if str(sql).rstrip().upper().endswith("WITHOUT ROWID"):
            rows = sorted(connection.execute(f"SELECT * FROM {quoted}"), key=repr)
        else:
            rows = connection.execute(
                f"SELECT rowid,* FROM {quoted} ORDER BY rowid"
            ).fetchall()
        digests[table] = hashlib.sha256(repr(rows).encode()).hexdigest()
    return digests
