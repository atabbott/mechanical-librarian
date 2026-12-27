"""What a pinned field shows, and whether it still asks."""

from __future__ import annotations

from typing import cast

from mechanical_librarian.adapters.persistence.review_sql import (
    _ATTENTION_FACT_SOURCE_SQL,
)
from mechanical_librarian.application.review_web import BrowseReviewLibrary
from tests.support.automatic_title import case_field as _field
from tests.support.owner_values import OwnerStore


def _asked(store: OwnerStore, destination: str = "title") -> bool:
    """Whether the work asks about the field, live and in the persisted facts,
    which must agree."""
    connection = store.repository._connection
    target = store.case.target
    key = (target["connection"], target["library"], target["item"], destination)
    live = connection.execute(
        "SELECT count(*) FROM (" + _ATTENTION_FACT_SOURCE_SQL + ") derived "
        "WHERE connection_name=? AND library_name=? AND item_id=? AND destination=?",
        key,
    ).fetchone()[0]
    persisted = connection.execute(
        "SELECT count(*) FROM review_attention_facts WHERE connection_name=? "
        "AND library_name=? AND item_id=? AND destination=?",
        key,
    ).fetchone()[0]
    assert live == persisted, (destination, live, persisted)
    return bool(live)


def _in_attention(store: OwnerStore, destination: str = "title") -> bool:
    """Whether `library.attention()` lists the field of the store's case."""
    page = BrowseReviewLibrary(store.repository).attention(
        search=None, limit=50, cursor=None
    )
    return any(
        item["review_case_id"] == store.case.review_case_id
        and item["destination"] == destination
        for item in cast("list[dict[str, object]]", page["items"])
    )


def _read(store: OwnerStore, destination: str = "title") -> tuple[object, ...]:
    """The field as the case page shows it, and whether Attention lists it,
    live, persisted and in `library.attention()`."""
    field = _field(store, destination)
    asked = _asked(store, destination)
    assert _in_attention(store, destination) is asked
    return (
        field["inventory_role"],
        field["classification"],
        field["classification_cause"],
        field["needs_attention"],
        field["manual_hold"],
        asked,
    )


_ASKED_AGAIN = ("primary", "needs_attention", "review_needed", True, False, True)
