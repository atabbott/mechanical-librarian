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
nothing. A cover's change is not recorded here: `cover_changed_in_library`
reads it from the cover writes, and Automatic then only suggests.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import NamedTuple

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
    series_landed,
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
    "AND length(CAST(observed_value_document AS BLOB)) BETWEEN 2 AND 1048576), "
    "review_case_id TEXT NOT NULL CHECK(review_case_id GLOB 'review_case_[0-9a-f]*' "
    "AND length(review_case_id)=76), "
    "recorded_at INTEGER NOT NULL CHECK(typeof(recorded_at)='integer' AND recorded_at>=0), "
    "CHECK(basis_version<>observed_version)) WITHOUT ROWID"
)
OWNER_LIBRARY_EDITS_KEY_INDEX_SQL = (
    "CREATE INDEX owner_library_edits_key "
    "ON owner_library_edits(connection_name,library_name,item_id,destination,ordinal)"
)
# The basis lookup reads a field's latest no-change row once per field per
# projection: this index answers it without a scan or a sort (#2367).
FIELD_EFFECT_NO_CHANGES_KEY_INDEX_SQL = (
    "CREATE INDEX field_effect_no_changes_key ON field_effect_no_changes"
    "(connection_name,library_name,work_id,destination,occurred_at DESC,"
    "decision_id DESC)"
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


# A field's latest verified write, by when its verified event landed (the
# event log's rowid), and its latest no-change row. Each reads by index, once
# per field per projection; tests/unit/test_library_edit_plans.py pins it.
LATEST_WRITE_SQL = (
    "SELECT effect.plan_id,effect.document,landed.occurred_at,landed.rowid "
    "FROM field_effects effect "
    "JOIN field_effect_events landed ON landed.plan_id=effect.plan_id "
    "AND landed.kind='verified' WHERE effect.connection_name=? "
    "AND effect.library_name=? AND effect.work_id=? AND effect.state='verified' "
    "AND (effect.destination=? OR (?='subtitle' AND effect.destination='title' "
    "AND json_extract(effect.document,'$.plan.subtitle_companion') IS NOT NULL)) "
    "ORDER BY landed.rowid DESC LIMIT 1"
)
LATEST_KEEP_SQL = (
    "SELECT decision_id,target_version,report_id,occurred_at "
    "FROM field_effect_no_changes WHERE connection_name=? AND library_name=? "
    "AND work_id=? AND destination=? "
    "ORDER BY occurred_at DESC,decision_id DESC LIMIT 1"
)


class _Basis(NamedTuple):
    """What the product last left in a field: a verified write (by its plan
    id) or a later no-change row (by its decision id), the version of the
    value it left, the report it was decided on (None once regeneration has
    dropped that write's case), when, and for a write its verified event's
    place in the event log."""

    kind: str
    basis_id: str
    version: str
    report_id: str | None
    at: int
    event: int | None = None


def _latest_write(
    connection: sqlite3.Connection, key: tuple[str, str, str, str]
) -> _Basis | None:
    """The field's latest verified write of any origin, by when its verified
    event landed (the event log's rowid, never a clock in whole seconds), with
    a title plan's subtitle companion counting for the subtitle."""
    connection_name, library, item, destination = key
    row = connection.execute(
        LATEST_WRITE_SQL, (connection_name, library, item, destination, destination)
    ).fetchone()
    if row is None:
        return None
    plan = FieldEffectOperation.from_json(row[1]).plan
    member = plan if plan.destination == destination else plan.subtitle_plan()
    if member is None:
        return None
    decided = connection.execute(
        "SELECT report_id FROM review_cases WHERE review_case_id=?",
        (plan.authority.review_case_id,),
    ).fetchone()
    return _Basis(
        "write",
        str(row[0]),
        field_value_version(destination, member.desired_value),
        None if decided is None else str(decided[0]),
        int(row[2]),
        int(row[3]),
    )


def _basis(
    connection: sqlite3.Connection, key: tuple[str, str, str, str]
) -> _Basis | None:
    """What the product last left in the field: its latest verified write, or
    a no-change row recorded after it."""
    write = _latest_write(connection, key)
    keep = connection.execute(LATEST_KEEP_SQL, key).fetchone()
    if keep is not None and (write is None or int(keep[3]) > write.at):
        return _Basis(
            "no_change", str(keep[0]), str(keep[1]), str(keep[2]), int(keep[3])
        )
    return write


# Since the basis, Resume was asked of the field (one not superseded): the
# library's value is then no evidence of the owner's hand, so nothing is
# noticed until the product writes or keeps the field again. Bound by the
# item key, the destination and the basis's time. The two logs share no
# sequence, only a clock in whole seconds, so a Resume asked in the same
# second as the basis does not count as after it: a tie leaves the change
# noticed and asked, never written over (#2394 review).
RESUMED_SINCE_BASIS_SQL = (
    "SELECT 1 FROM owner_field_events resumed WHERE resumed.connection_name=? "
    "AND resumed.library_name=? AND resumed.item_id=? AND resumed.destination=? "
    "AND resumed.kind='resume_requested' AND resumed.occurred_at>? "
    "AND NOT EXISTS (SELECT 1 FROM owner_field_events superseded "
    "WHERE superseded.request_id=resumed.event_id "
    "AND superseded.kind='resume_superseded') LIMIT 1"
)
# The field's writes not verified, of any state, with the place and time of
# each one's latest event. A value one of them, newer than the basis, would
# leave is the product's own and no sign of a hand: it may have landed without
# a read-back, or be landing now (second review of #2394). Its state does not
# decide it, as a write that was sent and then ended stale or abandoned may
# still have landed, and a retry that a read showed had not landed proves
# nothing about another value.
UNVERIFIED_WRITES_SQL = (
    "SELECT effect.document,"
    "(SELECT MAX(event.rowid) FROM field_effect_events event "
    "WHERE event.plan_id=effect.plan_id),"
    "(SELECT MAX(event.occurred_at) FROM field_effect_events event "
    "WHERE event.plan_id=effect.plan_id) "
    "FROM field_effects effect WHERE effect.connection_name=? "
    "AND effect.library_name=? AND effect.work_id=? AND effect.state<>'verified' "
    "AND (effect.destination=? OR (?='subtitle' AND effect.destination='title' "
    "AND json_extract(effect.document,'$.plan.subtitle_companion') IS NOT NULL))"
)


def _sends(sent: object, observed: str, destination: str, value: object) -> bool:
    """Whether a library value is what a write of `sent` leaves: the same
    version, for a series list the same series in Audiobookshelf's own order
    and capitals, or for a description the same text without spacing, case or
    a leading header line, as the question check compares descriptions."""
    try:
        if field_value_version(destination, sent) == observed:
            return True
    except FieldEffectError:
        return False
    if destination == "series":
        return series_landed(sent, value)
    if destination != "description" or type(value) is not str or type(sent) is not str:
        return False
    description = TargetDestination.DESCRIPTION
    return canonical_text(description, value) == canonical_text(description, sent)


def _unverified_write_sends(
    connection: sqlite3.Connection,
    key: tuple[str, str, str, str],
    basis: _Basis,
    observed: str,
    value: object,
) -> bool:
    """Whether a write of the field newer than the basis, not verified, would
    leave the library's value. Newer is by the event log for a write basis,
    and by time for a keep, where a tie counts as newer: either way the value
    is the product's."""
    connection_name, library, item, destination = key
    for document, event, at in connection.execute(
        UNVERIFIED_WRITES_SQL,
        (connection_name, library, item, destination, destination),
    ):
        if event is None or (
            int(event) <= basis.event if basis.event is not None else int(at) < basis.at
        ):
            continue
        plan = FieldEffectOperation.from_json(document).plan
        member = plan if plan.destination == destination else plan.subtitle_plan()
        if member is not None and _sends(
            member.desired_value, observed, destination, value
        ):
            return True
    return False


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
        if (
            basis is None
            # The case reads the report the product decided on: a projection
            # before the work was read again. A later read is a new report even
            # where its values are the old ones, as when the owner undoes a
            # write by hand.
            or case.report_id == basis.report_id
            or connection.execute(RESUMED_SINCE_BASIS_SQL, (*key, basis.at)).fetchone()
            is not None
        ):
            continue
        value = field.get("value") if field.get("state") == "value" else None
        try:
            observed = field_value_version(destination, value)
        except FieldEffectError:
            continue
        if (
            observed == basis.version
            or _basis_landed(connection, destination, basis, observed, value)
            or _unverified_write_sends(connection, key, basis, observed, value)
        ):
            continue
        latest = connection.execute(
            "SELECT basis_id,observed_version FROM owner_library_edits "
            "WHERE connection_name=? AND library_name=? AND item_id=? "
            "AND destination=? ORDER BY ordinal DESC LIMIT 1",
            key,
        ).fetchone()
        if latest is not None and (latest[0], latest[1]) == (basis.basis_id, observed):
            continue
        ordinal = next_ordinal(connection)
        row = {
            "connection_name": connection_name,
            "library_name": library,
            "item_id": item,
            "destination": destination,
            "ordinal": ordinal,
            "basis_kind": basis.kind,
            "basis_id": basis.basis_id,
            "basis_version": basis.version,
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


def cover_changed_in_library(
    connection: sqlite3.Connection,
    key: tuple[str, str, str],
    report_id: str,
    current: str | None,
) -> bool:
    """Whether the book's cover, read as ``current`` by ``report_id``, is
    another than the one the product last left there, by the rules above: an
    earlier reading, a later Resume or an unconfirmed write of that same cover
    is no sign of a hand. A missing cover is none either, and is filled."""
    if current is None:
        return False
    field = (*key, "cover")
    basis = _basis(connection, field)
    observed = field_value_version("cover", current)
    return (
        basis is not None
        and report_id != basis.report_id
        and observed != basis.version
        and connection.execute(RESUMED_SINCE_BASIS_SQL, (*field, basis.at)).fetchone()
        is None
        and not _unverified_write_sends(connection, field, basis, observed, current)
    )


def _basis_landed(
    connection: sqlite3.Connection,
    destination: str,
    basis: _Basis,
    observed: str,
    value: object,
) -> bool:
    """Whether a description or series list reads as what the basis write
    sent, in the form Audiobookshelf keeps it (`_sends`)."""
    if destination not in {"description", "series"} or basis.kind != "write":
        return False
    row = connection.execute(
        "SELECT document FROM field_effects WHERE plan_id=?", (basis.basis_id,)
    ).fetchone()
    return row is not None and _sends(
        FieldEffectOperation.from_json(row[0]).plan.desired_value,
        observed,
        destination,
        value,
    )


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
    "cover_changed_in_library",
    "library_edit_id",
    "notice_library_edits",
]
