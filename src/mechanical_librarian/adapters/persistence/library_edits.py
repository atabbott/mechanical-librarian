"""Values changed in Audiobookshelf after the product set them (ADR-0085,
Amendment 7; ADR-0108).

When preparation reads a field that no answer of the owner's holds, and the
library's value is no longer what the product last left there (the value its
latest verified write sent, or the value a later no-change row kept), the
change can only have come from the owner or a tool the owner ran. The
projection records it here, in the ledger, before Automatic decides: one
append-only row per change noticed, with an ordinal from the owner-answer
counter. While the field's latest such row is above every Resume asked of the
field and the record holds no answer for it, Automatic decides nothing for
the field (`library_edit_hold_sql`) and the field is asked with the owner's
value as the current one. The owner's next answer replaces it in the record
as any answer does; Resume over that answer hands the field back.

A change is noticed once per value: a field already held, or whose latest
row already names the same write or keep and the same library value, records
nothing. Covers are left out: Automatic never replaces a populated cover.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3

from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.owner_field_answers import next_ordinal
from mechanical_librarian.adapters.persistence.review_sql import (
    library_edit_held_sql,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.field_effect import (
    SUPPORTED_DESTINATIONS,
    FieldEffectError,
    FieldEffectOperation,
    field_value_version,
)
from mechanical_librarian.domain.field_value_comparison import canonical_text
from mechanical_librarian.domain.metadata_report import TargetDestination
from mechanical_librarian.domain.review_case import ReviewCase

_HEX64 = "length({0})=64 AND {0} NOT GLOB '*[^0-9a-f]*'"
# Every field Automatic writes but the cover.
NOTICED_DESTINATIONS = tuple(
    sorted(
        destination for destination in SUPPORTED_DESTINATIONS if destination != "cover"
    )
)

OWNER_LIBRARY_EDITS_SQL = (
    "CREATE TABLE owner_library_edits ("
    "edit_id TEXT PRIMARY KEY NOT NULL CHECK(edit_id GLOB 'library_edit_[0-9a-f]*' "
    "AND length(edit_id)=77), "
    "connection_name TEXT NOT NULL, library_name TEXT NOT NULL, item_id TEXT NOT NULL, "
    "destination TEXT NOT NULL CHECK(length(destination) BETWEEN 1 AND 64 "
    "AND destination<>'cover'), "
    "ordinal INTEGER NOT NULL UNIQUE CHECK(typeof(ordinal)='integer' AND ordinal>0), "
    # What the product last left in the field: its latest verified write, or
    # a later no-change row, by its plan or decision id.
    "basis_kind TEXT NOT NULL CHECK(basis_kind IN ('write','no_change')), "
    "basis_id TEXT NOT NULL CHECK(length(basis_id) BETWEEN 1 AND 128), "
    f"basis_version TEXT NOT NULL CHECK({_HEX64.format('basis_version')}), "
    # What the library held instead when it was noticed.
    f"observed_version TEXT NOT NULL CHECK({_HEX64.format('observed_version')}), "
    "observed_value_document TEXT NOT NULL CHECK(typeof(observed_value_document)='text' "
    "AND json_valid(observed_value_document) "
    "AND length(CAST(observed_value_document AS BLOB)) BETWEEN 4 AND 32768), "
    "review_case_id TEXT NOT NULL CHECK(review_case_id GLOB 'review_case_[0-9a-f]*' "
    "AND length(review_case_id)=76), "
    "recorded_at INTEGER NOT NULL CHECK(typeof(recorded_at)='integer' AND recorded_at>=0), "
    "CHECK(basis_version<>observed_version)) WITHOUT ROWID"
)
OWNER_LIBRARY_EDITS_KEY_INDEX_SQL = (
    "CREATE INDEX owner_library_edits_key "
    "ON owner_library_edits(connection_name,library_name,item_id,destination,ordinal)"
)
OWNER_LIBRARY_EDIT_TRIGGERS = {
    f"owner_library_edits_no_{operation}": (
        f"CREATE TRIGGER owner_library_edits_no_{operation} BEFORE "
        f"{operation.upper()} ON owner_library_edits BEGIN SELECT "
        "RAISE(ABORT, 'owner library edits are append-only'); END"
    )
    for operation in ("update", "delete")
}


def _key_held(connection: sqlite3.Connection, key: tuple[str, str, str, str]) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM owner_library_edits edit WHERE edit.connection_name=? "
            "AND edit.library_name=? AND edit.item_id=? AND edit.destination=? AND "
            + library_edit_held_sql("edit"),
            key,
        ).fetchone()
        is not None
    )


def _latest_write(
    connection: sqlite3.Connection, key: tuple[str, str, str, str]
) -> tuple[str, object, int] | None:
    """The field's latest verified write of any origin, by when its verified
    event landed (the event log's rowid, never a clock in whole seconds), with
    a title plan's subtitle companion counting for the subtitle: its plan id,
    the value it sent, and when it was verified."""
    connection_name, library, item, destination = key
    row = connection.execute(
        "SELECT effect.plan_id,effect.document,landed.occurred_at FROM field_effects effect "
        "JOIN field_effect_events landed ON landed.plan_id=effect.plan_id "
        "AND landed.kind='verified' WHERE effect.connection_name=? "
        "AND effect.library_name=? AND effect.work_id=? AND effect.state='verified' "
        "AND (effect.destination=? OR (?='subtitle' AND effect.destination='title' "
        "AND json_extract(effect.document,'$.plan.subtitle_companion') IS NOT NULL)) "
        "ORDER BY landed.rowid DESC LIMIT 1",
        (connection_name, library, item, destination, destination),
    ).fetchone()
    if row is None:
        return None
    plan = FieldEffectOperation.from_json(row[1]).plan
    if plan.destination == destination:
        return row[0], plan.desired_value, int(row[2])
    companion = plan.subtitle_plan()
    if companion is None:
        return None
    return row[0], companion.desired_value, int(row[2])


def _basis(
    connection: sqlite3.Connection, key: tuple[str, str, str, str]
) -> tuple[str, str, str] | None:
    """What the product last left in the field, as (kind, id, version): its
    latest verified write, or a no-change row recorded after it."""
    write = _latest_write(connection, key)
    keep = connection.execute(
        "SELECT decision_id,target_version,occurred_at FROM field_effect_no_changes "
        "WHERE connection_name=? AND library_name=? AND work_id=? AND destination=? "
        "ORDER BY occurred_at DESC,decision_id DESC LIMIT 1",
        key,
    ).fetchone()
    if keep is not None and (write is None or int(keep[2]) > write[2]):
        return "no_change", str(keep[0]), str(keep[1])
    if write is None:
        return None
    return "write", write[0], field_value_version(key[3], write[1])


def notice_library_edits(
    connection: sqlite3.Connection, case: ReviewCase, recorded_at: int
) -> tuple[str, ...]:
    """Record each field of the case's book whose library value changed since
    the product last left it, inside the projection's transaction and before
    Automatic decides; returns the fields recorded."""
    target = case.target
    names = (target.get("connection"), target.get("library"), target.get("item"))
    if not all(type(name) is str for name in names):
        raise MetadataReportError("shadow outcome source is invalid")
    connection_name, library, item = (str(name) for name in names)
    listed = target.get("fields")
    fields = {
        str(field.get("destination")): field
        for field in (listed if isinstance(listed, list) else ())
        if isinstance(field, dict)
    }
    recorded: list[str] = []
    for destination in NOTICED_DESTINATIONS:
        field = fields.get(destination)
        if field is None or field.get("state") not in {
            "value",
            "missing",
            "null",
            "empty",
        }:
            continue
        key = (connection_name, library, item, destination)
        if connection.execute(
            "SELECT 1 FROM owner_field_answers WHERE connection_name=? "
            "AND library_name=? AND item_id=? AND destination=?",
            key,
        ).fetchone() is not None or _key_held(connection, key):
            continue
        basis = _basis(connection, key)
        if basis is None:
            continue
        value = field.get("value") if field.get("state") == "value" else None
        try:
            observed = field_value_version(destination, value)
        except FieldEffectError:
            continue
        if observed == basis[2] or _description_landed(
            connection, destination, basis, value
        ):
            continue
        latest = connection.execute(
            "SELECT basis_id,observed_version FROM owner_library_edits "
            "WHERE connection_name=? AND library_name=? AND item_id=? "
            "AND destination=? ORDER BY ordinal DESC LIMIT 1",
            key,
        ).fetchone()
        if latest is not None and (latest[0], latest[1]) == (basis[1], observed):
            continue
        ordinal = next_ordinal(connection)
        row = {
            "connection_name": connection_name,
            "library_name": library,
            "item_id": item,
            "destination": destination,
            "ordinal": ordinal,
            "basis_kind": basis[0],
            "basis_id": basis[1],
            "basis_version": basis[2],
            "observed_version": observed,
            "observed_value_document": _canonical_json(value),
            "review_case_id": case.review_case_id,
            "recorded_at": recorded_at,
        }
        connection.execute(
            "INSERT INTO owner_library_edits(edit_id,connection_name,library_name,"
            "item_id,destination,ordinal,basis_kind,basis_id,basis_version,"
            "observed_version,observed_value_document,review_case_id,recorded_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (library_edit_id(row), *row.values()),
        )
        recorded.append(destination)
    return tuple(recorded)


def _description_landed(
    connection: sqlite3.Connection,
    destination: str,
    basis: tuple[str, str, str],
    value: object,
) -> bool:
    """Whether a description reads as what the basis write sent, compared
    without spacing, case or a leading header line, as the question check
    compares descriptions."""
    if destination != "description" or basis[0] != "write" or type(value) is not str:
        return False
    row = connection.execute(
        "SELECT document FROM field_effects WHERE plan_id=?", (basis[1],)
    ).fetchone()
    if row is None:
        return False
    sent = FieldEffectOperation.from_json(row[0]).plan.desired_value
    if type(sent) is not str:
        return False
    description = TargetDestination.DESCRIPTION
    return canonical_text(description, value) == canonical_text(description, sent)


def library_edit_id(row: dict[str, object]) -> str:
    """A change's id: the digest of its columns."""
    return (
        "library_edit_"
        + hashlib.sha256(
            json.dumps(row, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
    )


__all__ = [
    "NOTICED_DESTINATIONS",
    "OWNER_LIBRARY_EDITS_KEY_INDEX_SQL",
    "OWNER_LIBRARY_EDITS_SQL",
    "OWNER_LIBRARY_EDIT_TRIGGERS",
    "library_edit_id",
    "notice_library_edits",
]
