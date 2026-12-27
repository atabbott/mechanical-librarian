"""A store with decisions whose Audiobookshelf writes are still pending."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.owner_field_answers import next_ordinal
from tests.support.representative_library import _representative_database


def _digest(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


@pytest.fixture
def store(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, list[str]]]:
    """A store with human and automatic decisions pending in both statements."""
    connection = _representative_database(tmp_path / "application.sqlite3", works=40)
    # Automatic decisions are pending only in the Automatic posture (#1568).
    connection.execute(
        "UPDATE metadata_policy_state SET posture='automatic' WHERE singleton=1"
    )
    cases = connection.execute(
        "SELECT review_case_id,occurred_at,document FROM automatic_decisions "
        "ORDER BY decision_id"
    ).fetchall()
    for index, (case, occurred_at, document) in enumerate(cases):
        automatic = json.loads(document)
        automatic_id = "automatic_decision_" + _digest(f"title-{index}")
        human_id = "human_decision_" + _digest(f"human-{index}")
        automatic.update(decision_id=automatic_id, outcome="candidate")
        connection.execute(
            "INSERT INTO automatic_decisions(decision_id,review_case_id,destination,"
            "idempotency_digest,occurred_at,document,policy_generation) "
            "VALUES(?,?,'title',?,?,?,?)",
            (
                automatic_id,
                case,
                _digest(f"title-idempotency-{index}"),
                occurred_at,
                json.dumps(automatic),
                automatic["policy_generation"],
            ),
        )
        ordinal = next_ordinal(connection)
        connection.execute(
            "INSERT INTO human_decisions(ordinal,decision_id,review_case_id,proposal_id,"
            "target_fingerprint,destination,actor,outcome,selected_value_document,"
            "idempotency_digest,request_digest,occurred_at,document,"
            "connection_name,library_name,item_id,target_field_document) "
            "VALUES(?,?,?,?,?,'authors','owner','accept','null',?,?,?,?,"
            "'primary','books','work','null')",
            (
                ordinal,
                human_id,
                case,
                "review_proposal_" + _digest(f"proposal-{index}"),
                _digest(f"fingerprint-{index}"),
                _digest(f"human-idempotency-{index}"),
                _digest(f"request-{index}"),
                occurred_at,
                json.dumps({"decision_id": human_id}),
            ),
        )
        # Each is the record's answer for its field, so it plans (ADR-0108).
        connection.execute(
            "INSERT INTO owner_field_answers(connection_name,library_name,item_id,"
            "destination,source,answer_id,ordinal,outcome,value_document,"
            "recorded_at,review_case_id,episode,carry_eligible) "
            "VALUES('primary','books',?,'authors','human',?,?,'accept','null',?,?,0,1)",
            (f"work-{index}", human_id, ordinal, occurred_at, case),
        )
    connection.commit()
    pending = [
        row[0]
        for row in connection.execute(
            "SELECT decision_id FROM automatic_decisions WHERE destination='title' "
            "UNION ALL SELECT decision_id FROM human_decisions "
            "WHERE destination='authors' ORDER BY 1"
        )
    ]
    try:
        yield connection, pending
    finally:
        connection.close()


def _effect(
    connection: sqlite3.Connection,
    label: str,
    decision_id: str,
    document: str,
    state: str = "planned",
    updated_at: int = 1,
    target: tuple[str, str, str, str] = ("primary", "books", "work", "title"),
) -> None:
    connection.execute(
        "INSERT INTO field_effects(plan_id,decision_id,connection_name,library_name,"
        "work_id,destination,state,attempt,updated_at,document) "
        "VALUES(?,?,?,?,?,?,?,0,?,?)",
        (
            "effect_plan_" + _digest(label),
            decision_id,
            *target,
            state,
            updated_at,
            document,
        ),
    )


def _companion(decision_id: object) -> str:
    return json.dumps(
        {"plan": {"subtitle_companion": {"authority": {"decision_id": decision_id}}}}
    )


def _forget_lineage(connection: sqlite3.Connection, case_id: str) -> None:
    for table in ("current_review_case_lineages", "current_review_packages"):
        connection.execute(f"DELETE FROM {table} WHERE review_case_id=?", (case_id,))
