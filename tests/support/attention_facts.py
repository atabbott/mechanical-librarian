"""The attention facts a store keeps, and the same facts derived again."""

from __future__ import annotations

import sqlite3

from mechanical_librarian.adapters.persistence.review_sql import (
    _ATTENTION_FACT_SOURCE_SQL,
)

_FACTS_SQL = (
    "SELECT connection_name,library_name,item_id,report_id,destination,"
    "cover_consideration_id,cover_policy_reference,cover_refresh_admits "
    "FROM review_attention_facts"
)


def _facts(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return sorted(connection.execute(_FACTS_SQL).fetchall(), key=repr)


def _derived(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return sorted(connection.execute(_ATTENTION_FACT_SOURCE_SQL).fetchall(), key=repr)
