"""The owner's decisions on a field, as the ledger records them."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import cast

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.level_reconciliation import (
    HUMAN_DECISION_INSERT_SQL,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import next_ordinal
from mechanical_librarian.domain.owner_field_answer import owner_field_event_id

_CASE = "review_case_" + "a" * 64


_OTHER_CASE = "review_case_" + "b" * 64


_KEY = ("primary", "books", "work")


_GENRES = '{"kind":"list","value":["Fantasy"]}'


def _id(tag: str) -> str:
    return "human_decision_" + hashlib.sha256(tag.encode()).hexdigest()


def _bare() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    schema._create_schema(connection)
    return connection


def _decision(
    connection: sqlite3.Connection,
    tag: str,
    *,
    destination: str = "genres",
    outcome: str = "accept",
    selected: str = _GENRES,
    case: str = _CASE,
    episode: int = 0,
    cause: str | None = None,
    key: tuple[str, str, str] = _KEY,
    carried_from: str | None = None,
    halves: tuple[str, str] | None = None,
) -> str:
    """A ledger decision row as the store writes its columns; the document
    carries only what the record reads."""
    decision_id = _id(tag)
    document: dict[str, object] = {"cause": cause, "episode": episode}
    if carried_from is not None:
        document["carried_from"] = carried_from
        halves = halves or ("1" * 64, "2" * 64)
    connection.execute(
        HUMAN_DECISION_INSERT_SQL,
        (
            next_ordinal(connection),
            decision_id,
            case,
            "review_proposal_" + "d" * 64,
            "e" * 64,
            destination,
            "owner",
            outcome,
            selected,
            hashlib.sha256(("idempotency" + tag).encode()).hexdigest(),
            "f" * 64,
            7,
            json.dumps(document),
            *key,
            case,
            case,
            "null",
            None,
            carried_from,
            *(halves or (None, None)),
        ),
    )
    return decision_id


def _event(
    connection: sqlite3.Connection,
    kind: str,
    *,
    request: str | None = None,
    over: int = 2,
    destination: str = "genres",
    key: tuple[str, str, str] = _KEY,
    event_id: str | None = None,
    answer: str | None = None,
) -> str:
    previous = connection.execute(
        "SELECT event_id FROM owner_field_events WHERE connection_name=? AND "
        "library_name=? AND item_id=? AND destination=? ORDER BY rowid DESC LIMIT 1",
        (*key, destination),
    ).fetchone()
    values = {
        "connection_name": key[0],
        "library_name": key[1],
        "item_id": key[2],
        "destination": destination,
        "kind": kind,
        "request_id": request,
        "over_ordinal": over,
        "scan_id": "scan-1" if kind == "resume_requested" else None,
        "answer_id": answer,
        "occurred_at": 9,
    }
    event_id = event_id or owner_field_event_id(
        connection_name=key[0],
        library_name=key[1],
        item_id=key[2],
        destination=destination,
        kind=kind,
        request_id=request,
        over_ordinal=over,
        scan_id=cast("str | None", values["scan_id"]),
        answer_id=answer,
        occurred_at=9,
        previous_event_id=None if previous is None else previous[0],
    )
    connection.execute(
        "INSERT INTO owner_field_events(event_id,connection_name,library_name,"
        "item_id,destination,kind,request_id,over_ordinal,scan_id,answer_id,"
        "occurred_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (event_id, *values.values()),
    )
    return event_id
