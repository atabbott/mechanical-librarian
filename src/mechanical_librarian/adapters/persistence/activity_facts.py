"""Activity facts kept in their own private file, admitted by exact witnesses.

ADR-0082 admits a fact only while every source row it was rendered from
matches the application database read in the reader's own snapshot; ADR-0117
keeps that state in a private SQLite file instead of in memory. The store
holds no fact or witness in memory: each refresh loads what it compares, one
table's stored digests at a time, and publishes by compare-and-swap on the
file header's version counter, so a refresh that raced another publishes
nothing. Damage found while reading the file discards it, and it is built
again in the background, once per process; a second damage, or any failed
write, discards it and disables the store until restart. Meanwhile Activity
answers from the canonical path.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import re
import sqlite3
import time
from collections import defaultdict, deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Lock
from typing import Any, cast

from mechanical_librarian.adapters.persistence.activity_fact_file import (
    begin_filling,
    discard,
    end_filling,
    ledger_binding,
    open_fact_file,
    sync,
)
from mechanical_librarian.adapters.persistence.schema import (
    CHANGE_NUMBER_TRIGGERS,
    CHANGE_NUMBERED,
    CHANGE_NUMBERS_NO_DELETE_SQL,
    CHANGE_NUMBERS_SQL,
)
from mechanical_librarian.domain.activity_records import ReadableActivityEvent
from mechanical_librarian.domain.readable_activity import ISBN_REFUSAL_REASONS

_TABLES = (
    "metadata_reports",
    "review_cases",
    "proposal_sets",
    "shadow_decision_outcomes",
    "automatic_decisions",
    "human_decisions",
    "human_decision_events",
    "cover_considerations",
    "cover_consideration_events",
    "owner_cover_selections",
    "automatic_cover_selections",
    "field_effect_events",
    "field_effect_no_changes",
    "metadata_policy_drafts",
    "description_advice_candidates",
    "owner_authored_descriptions",
    "automatic_description_decisions",
    "field_effects",
    "description_advice_attempts",
    "metadata_policy_transitions",
    "metadata_policy_resolutions",
    "current_cover_considerations",
    "owner_links",
    "identifier_imports",
    "identifier_import_events",
    "genre_answer_applications",
    "genre_answer_application_works",
)
Key = tuple[str, bytes]
Candidate = tuple[str, str]
# The in-process incarnation of the open file and its header's version.
Version = tuple[object, int]
# A changed revision re-verifies this many previously admitted append-only rows
# (ADR-0082, #1200); a new generation's start-up check reads every row.
_REVERIFY_ROWS = 256
# Each sweep advance, or read that owes one, also stands for this many
# candidates rendered again (ADR-0117).
_RERENDER_FACTS = 16
# The start-up check reads at most this many source rows in one read
# transaction, and regroups as many pending candidates in one step.
_CHECK_ROWS = 2048
# (_TABLES index, last re-verified rowid, or primary key in a WITHOUT ROWID
# table, and the table's mark when the cursor entered it); None is the table's
# start, so rowid zero and negative rowids are swept as well, and rows admitted
# after entry wait for the next lap.
Cursor = tuple[int, int | str | None, int | None]
_START: Cursor = (0, None, None)
# The only trigger shape that proves a table refuses every UPDATE or DELETE.
_REFUSAL = re.compile(
    r"CREATE TRIGGER \w+ BEFORE (UPDATE|DELETE) ON (\w+) "
    r"BEGIN SELECT RAISE\(ABORT, ?'[^']*'\); END"
)
_ROWID_NAMES = frozenset({"rowid", "oid", "_rowid_"})
# At this rowid SQLite allocates new rowids at random below it, so a REPLACE
# can keep both mark and count; such a table is never admitted incrementally.
_MAX_ROWID = 2**63 - 1
# One Activity read transaction projects at most this many affected candidates;
# the rest stay pending and later bounded transactions project them (#1225).
_PROJECT_CANDIDATES = 512
_CASE_CHUNK = 500
# Currentness and ISBN policy lookups affect the candidates of the rows that
# read them, not ordinary retained decision lineage.
_CURRENTNESS = frozenset(
    {
        "current_cover_considerations",
        "resolution_identity",
        "isbn_resolution",
        "isbn_fallback",
    }
)
# The largest rendered event a read brings out of the file.
_DOCUMENT_LIMIT = 12_582_912
# What a damaged or foreign file can raise from a read of its values.
_FILE_ERRORS = (sqlite3.Error, OSError, ValueError, TypeError, AttributeError)
# How many shares of a new file's first check are written between two syncs.
_FILL_SYNC_SHARES = 16
_NO_GROUP = b"\x00"


def _encoded(values: object) -> bytes:
    """Encode SQLite or JSON values injectively, keeping each exact type.

    The literal form tells 1, 1.0, '1' and b'1' apart, round-trips every float
    exactly, -0.0 included, and costs a fraction of a JSON encoding on every
    witnessed row of a changed revision (#1225).
    """
    return repr(values).encode()


def _key(table: str, *values: object) -> Key:
    return table, _encoded(values)


# The longest stored key the start-up check decodes; a longer one costs the
# table its mark rather than an unbounded parse.
_KEY_LIMIT = 4096


def _decoded(key: object, arity: int) -> tuple[object, ...] | None:
    """The primary key values that ``_encoded`` wrote as ``key``.

    None for a key that no source row could have written exactly: one that
    does not parse back to ``arity`` SQLite values (NULL, which no lookup can
    find, an integer outside 64 bits and text that is not UTF-8 included) or
    that would not encode to the same bytes again.
    """
    if type(key) is not bytes or len(key) > _KEY_LIMIT:
        return None
    try:
        values = ast.literal_eval(key.decode())
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return None
    if (
        type(values) is not tuple
        or len(values) != arity
        or any(type(value) not in (int, float, str, bytes) for value in values)
        or _encoded(values) != key
    ):
        return None
    for value in values:
        if type(value) is int and not -(2**63) <= value < 2**63:
            return None
        if type(value) is str:
            try:
                value.encode()
            except UnicodeEncodeError:
                return None
    return values


def _blob(text: str) -> bytes:
    return text.encode("utf-8", "surrogatepass")


def _text(value: object) -> str:
    return cast(bytes, value).decode("utf-8", "surrogatepass")


@dataclass(frozen=True, slots=True)
class _Witness:
    # SHA-256 of the row's witness value (`_value`).
    value: bytes
    dependencies: frozenset[Key]
    aliases: frozenset[Key]
    candidates: frozenset[Candidate]


@dataclass(frozen=True, slots=True)
class ActivityFact:
    event: ReadableActivityEvent
    search: str
    occurred_at: int
    event_type: str
    event_id: str


@dataclass(frozen=True, slots=True)
class ActivityFactStatus:
    """What a borrower may do with the file now.

    ``checked``: this borrower's generation has finished its start-up check.
    ``current``: the file holds what this borrower's own snapshot admitted.
    A borrower serves only a checked, current status with nothing pending.
    """

    version: Version | None
    pending: int
    checked: bool
    current: bool

    @property
    def serving(self) -> bool:
        return self.checked and self.current and not self.pending


@dataclass(frozen=True, slots=True)
class _Contents:
    """The whole file, read for comparison by tests and diagnostics only."""

    witnesses: dict[str, dict[Key, _Witness]]
    facts: dict[Candidate, ActivityFact]
    ordered: tuple[ActivityFact, ...]
    marks: dict[str, tuple[int, int]]
    change_marks: dict[str, tuple[int, int]]
    pending: frozenset[Candidate]
    version: Version


@dataclass(frozen=True, slots=True)
class _Shape:
    names: tuple[str, ...]
    primary: tuple[int, ...]
    documents: tuple[int, ...]
    selections: str


def _shape(connection: sqlite3.Connection, table: str) -> _Shape:
    columns = connection.execute(f"PRAGMA table_info({table})").fetchall()
    names = tuple(column[1] for column in columns)
    primary = tuple(
        i
        for _, i in sorted(
            (column[5], i) for i, column in enumerate(columns) if column[5]
        )
    )
    documents = tuple(i for i, name in enumerate(names) if name.endswith("document"))
    selections = [
        f"CAST({name} AS BLOB)" if i in documents else name
        for i, name in enumerate(names)
    ]
    selections += [f"typeof({names[i]})" for i in documents]
    return _Shape(names, primary, documents, ",".join(selections))


def _append_only(
    connection: sqlite3.Connection, shapes: dict[str, _Shape]
) -> frozenset[str]:
    """Derive the trigger-enforced append-only rowid tables from the live schema.

    Only an exact unconditional refusal of both UPDATE and DELETE qualifies; a
    table without both, a WITHOUT ROWID table, or one whose column shadows its
    rowid is re-witnessed in full on every changed revision.
    """
    refusals = _refusals(connection)
    rowid_tables = _rowid_tables(connection)
    return frozenset(
        table
        for table in _TABLES
        if refusals[table] == {"UPDATE", "DELETE"}
        and table in rowid_tables
        and not _ROWID_NAMES & {name.lower() for name in shapes[table].names}
    )


def _refusals(connection: sqlite3.Connection) -> dict[str, set[str]]:
    """The routes, UPDATE or DELETE, each table's triggers refuse outright."""
    refusals: dict[str, set[str]] = defaultdict(set)
    for table, sql in connection.execute(
        "SELECT tbl_name,sql FROM sqlite_schema WHERE type='trigger'"
    ):
        match = _REFUSAL.fullmatch(sql) if type(sql) is str else None
        if match is not None and match[2] == table:
            refusals[table].add(match[1])
    return refusals


def _marked(
    connection: sqlite3.Connection, shapes: dict[str, _Shape]
) -> frozenset[str]:
    """The tables whose change numbers the live schema keeps exactly (#2108).

    The derived `change_numbers` table, its delete refusal as the only trigger
    on it, and each table's own stamp triggers must be exactly this build's.
    A stamped rowid table must not shadow its rowid; a WITHOUT ROWID one is
    stamped on insert alone, so it must refuse every UPDATE and DELETE and be
    keyed by the stamped column alone. Any other table is read whole.
    """
    objects: dict[tuple[str, str], tuple[str, str | None]] = {
        (kind, name): (table, sql)
        for kind, name, table, sql in connection.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_schema "
            "WHERE type IN ('table','trigger')"
        )
    }
    on_numbers = {
        name
        for (kind, name), (table, _) in objects.items()
        if kind == "trigger" and table == "change_numbers"
    }
    if (
        objects.get(("table", "change_numbers"))
        != ("change_numbers", CHANGE_NUMBERS_SQL)
        or objects.get(("trigger", "change_numbers_no_delete"))
        != ("change_numbers", CHANGE_NUMBERS_NO_DELETE_SQL)
        or on_numbers != {"change_numbers_no_delete"}
    ):
        return frozenset()
    refusals = _refusals(connection)
    rowid_tables = _rowid_tables(connection)
    marked: set[str] = set()
    for table, triggers in CHANGE_NUMBER_TRIGGERS.items():
        shape = shapes[table]
        row = CHANGE_NUMBERED[table][0]
        if any(
            objects.get(("trigger", name)) != (table, sql)
            for name, sql in triggers.items()
        ):
            continue
        if row == "rowid":
            stamped = table in rowid_tables and not _ROWID_NAMES & {
                name.lower() for name in shape.names
            }
        else:
            stamped = refusals[table] == {"UPDATE", "DELETE"} and tuple(
                shape.names[i] for i in shape.primary
            ) == (row,)
        if stamped:
            marked.add(table)
    return frozenset(marked)


def _rowid_tables(connection: sqlite3.Connection) -> frozenset[str]:
    return frozenset(
        name
        for name, without_rowid in connection.execute(
            # pragma_table_list needs SQLite 3.37 or later.
            "SELECT name,wr FROM pragma_table_list WHERE schema='main' AND type='table'"
        )
        if without_rowid == 0
    )


def _high(connection: sqlite3.Connection) -> int:
    """The highest change number in the snapshot (#2108)."""
    (high,) = connection.execute(
        "SELECT coalesce(max(change_number),0) FROM change_numbers"
    ).fetchone()
    return cast(int, high)


def _value(row: Sequence[object], documents: tuple[int, ...]) -> bytes:
    values = list(row)
    for i in documents:
        if values[i] is not None:
            values[i] = hashlib.sha256(cast(bytes, values[i])).hexdigest()
    return _encoded(values)


def _digest(row: Sequence[object], documents: tuple[int, ...]) -> bytes:
    return hashlib.sha256(_value(row, documents)).digest()


def _reverify(
    connection: sqlite3.Connection,
    stored: Callable[[str, list[bytes]], dict[bytes, bytes]],
    marks: dict[str, tuple[int, int]],
    cursor: Cursor,
    shapes: dict[str, _Shape],
    append_only: frozenset[str],
    change_marks: dict[str, tuple[int, int]],
    marked: frozenset[str],
) -> tuple[frozenset[str], Cursor]:
    """Re-verify the next bounded slice of rows admitted before this refresh.

    The cursor walks every admitted append-only row in (table, rowid) order,
    and every row of a table read from its change numbers in (table, rowid)
    or, WITHOUT ROWID, primary key order, so an in-place change that preserves
    rowid and count, or that no trigger stamped, is found within
    ceil(rows / slice) refreshes for a row present when the cursor entered its
    table, and within about two laps for a row appended while the cursor was
    inside it (#1218, #2108). A row stamped since its table's last read is the
    witness read's to compare, not the sweep's. A disagreeing table is
    re-witnessed in full. ``stored`` returns the file's digests for the given
    keys of one table.
    """
    index, after, ceiling = cursor
    eligible = (append_only & marks.keys()) | (marked & change_marks.keys())
    suspect: set[str] = set()
    budget = _REVERIFY_ROWS
    # At most one lap plus a return to the starting table.
    for _ in range(len(_TABLES) + 1):
        if not eligible or budget == 0:
            break
        table = _TABLES[index]
        if table in eligible:
            shape = shapes[table]
            order = "rowid"
            stamp = "NULL"
            # Stamps above this were made since the file was written.
            since = 0
            mark: int | None
            if table in append_only:
                mark = marks[table][0]
            else:
                order = CHANGE_NUMBERED[table][0]
                since = change_marks[table][0]
                # The unary plus drops the rowid's integer affinity, which
                # would keep the lookup off the (source,row) index.
                stamp = (
                    "(SELECT change_number FROM change_numbers "
                    f"WHERE source='{table}' AND row=+t.{order})"
                )
                mark = (
                    connection.execute(f"SELECT max(rowid) FROM {table}").fetchone()[0]
                    if order == "rowid"
                    else None
                )
            if after is not None and ceiling is not None:
                # Appends cannot hold the cursor in one table: rows admitted
                # after it entered are re-verified in the next lap.
                mark = ceiling if mark is None else min(mark, ceiling)
            bounds = [f"{order}>?"] if after is not None else []
            bounds += [f"{order}<=?"] if mark is not None else []
            rows = connection.execute(
                f"SELECT {order},{shape.selections},{stamp} FROM {table} t"
                + (f" WHERE {' AND '.join(bounds)}" if bounds else "")
                + f" ORDER BY {order} LIMIT ?",
                (
                    *(() if after is None else (after,)),
                    *(() if mark is None else (mark,)),
                    budget,
                ),
            ).fetchall()
            keyed = [
                (head, _key(table, *(row[i] for i in shape.primary))[1], row, number)
                for head, *row, number in rows
            ]
            digests = stored(table, [key for _, key, _, _ in keyed]) if keyed else {}
            read = 0
            for head, key, row, number in keyed:
                read += 1
                after = head
                if (number is None or number <= since) and digests.get(key) != _digest(
                    row, shape.documents
                ):
                    suspect.add(table)
                    break
            budget -= read
            if budget == 0 and table not in suspect:
                return frozenset(suspect), (index, after, mark)
        index, after, ceiling = (index + 1) % len(_TABLES), None, None
    return frozenset(suspect), (index, after, ceiling)


def _bindings(
    table: str, row: dict[str, Any], connection: sqlite3.Connection
) -> tuple[frozenset[Key], frozenset[Key], frozenset[Candidate]]:
    dependencies: set[Key] = set()
    aliases: set[Key] = set()
    candidates: set[Candidate] = set()

    def dependency(name: str, *values: object) -> None:
        if all(value is not None for value in values):
            dependencies.add(_key(name, *values))

    def candidate(kind: str, identity: str) -> None:
        candidates.add((kind, identity))

    if table in {
        "review_cases",
        "proposal_sets",
        "shadow_decision_outcomes",
        "cover_considerations",
        "field_effect_no_changes",
    }:
        dependency("metadata_reports", row.get("report_id"))
    if table in {"review_cases", "shadow_decision_outcomes"}:
        dependency("proposal_sets", row.get("proposal_set_id"))
    if table in {
        "shadow_decision_outcomes",
        "automatic_decisions",
        "human_decisions",
        "human_decision_events",
        "cover_considerations",
        "cover_consideration_events",
        "field_effect_no_changes",
        "owner_authored_descriptions",
        "automatic_description_decisions",
    }:
        dependency("review_cases", row.get("review_case_id"))
    if table == "shadow_decision_outcomes":
        document = json.loads(row["document"])
        # Only ISBN-refusal membership reads policy authority. Keep every
        # outcome candidate below so a source change can enter that membership.
        if any(
            type(member) is dict
            and member.get("destination") == "isbn"
            and member.get("reason_code") in ISBN_REFUSAL_REASONS
            for member in document["outcomes"]
        ):
            case = connection.execute(
                "SELECT CAST(document AS BLOB) FROM review_cases WHERE review_case_id=?",
                (row["review_case_id"],),
            ).fetchone()
            if case is not None:
                dependency(
                    "isbn_resolution",
                    document["policy_generation"],
                    json.loads(case[0])["target"]["library"],
                )
            if document["policy_generation"] == 1:
                dependency("isbn_fallback", document["policy_profile_id"])
        aliases.add(
            _key(
                "outcome_identity",
                *(
                    row[name]
                    for name in (
                        "review_case_id",
                        "report_id",
                        "proposal_set_id",
                        "resolved_policy_id",
                    )
                ),
            )
        )
        candidate("isbn_refusal", row["outcome_set_id"] + ":isbn")
    elif table == "human_decisions":
        aliases.add(_key("human_identity", row["decision_id"]))
    elif table == "human_decision_events":
        dependency("human_identity", row["decision_id"])
        # An owner decision's row reads its own write: what an accept replaced
        # (#1286) and whether a keep's write-back has landed (#1523).
        dependency("decision_effects", row["decision_id"])
        # A keep not yet planned reads the write it goes back on, the one
        # frozen in its decision when it was recorded (#1523). Only a keep's
        # row reads it, though every decision names one (#1973).
        followed = connection.execute(
            "SELECT json_extract(document,'$.follows') FROM human_decisions "
            "WHERE decision_id=? AND outcome='keep_current'",
            (row["decision_id"],),
        ).fetchone()
        if followed is not None and type(followed[0]) is str:
            dependency("decision_effects", followed[0])
        candidate("human_decision", row["event_id"])
    elif table == "automatic_decisions":
        document = json.loads(row["document"])
        dependency("metadata_reports", document["report_id"])
        dependency("proposal_sets", document["proposal_set_id"])
        dependency(
            "outcome_identity",
            *(
                document[name]
                for name in (
                    "review_case_id",
                    "report_id",
                    "proposal_set_id",
                    "resolved_policy_id",
                )
            ),
        )
        candidate("automatic_decision", row["decision_id"])
    elif table == "cover_consideration_events":
        dependency("cover_considerations", row["consideration_id"])
        dependency("cover_identity", row["decision_id"])
        candidate("cover_safeguard", row["event_id"])
    elif table in {"owner_cover_selections", "automatic_cover_selections"}:
        dependency("cover_considerations", row["consideration_id"])
        aliases.add(_key("cover_identity", row["decision_id"]))
        if table == "owner_cover_selections":
            dependency("human_identity", row["decision_id"])
            candidate("cover_safeguard", row["selection_id"])
        else:
            document = json.loads(json.loads(row["document"])["decision_document"])
            for name, document_key in (
                ("review_cases", "review_case_id"),
                ("metadata_reports", "report_id"),
                ("proposal_sets", "proposal_set_id"),
                ("current_cover_considerations", "review_case_id"),
            ):
                dependency(name, document[document_key])
            dependency(
                "resolution_identity",
                document["resolved_policy_id"],
                document["policy_generation"],
                row["library_name"],
            )
            candidate("automatic_decision", row["decision_id"])
    elif table == "field_effect_events":
        dependency("field_effects", row["plan_id"])
        candidate("field_effect", row["plan_id"])
    elif table == "field_effects":
        aliases.add(_key("decision_effects", row["decision_id"]))
        for name in (
            "human_identity",
            "automatic_decisions",
            "cover_identity",
            "owner_authored_descriptions",
            "automatic_description_decisions",
        ):
            dependency(name, row["decision_id"])
        candidate("field_effect", row["plan_id"])
    elif table == "field_effect_no_changes":
        # An owner's no-change row reads the value its accept chose.
        dependency("human_identity", row["decision_id"])
        candidate("field_effect_no_change", row["event_id"])
    elif table == "description_advice_attempts":
        document = json.loads(row["binding_document"])
        dependency("review_cases", document["review_case_id"])
        dependency("candidate_attempt", row["attempt_id"])
        candidate("description_preparation", row["attempt_id"])
    elif table == "description_advice_candidates":
        aliases.add(_key("candidate_attempt", row["attempt_id"]))
    elif table in {"owner_authored_descriptions", "automatic_description_decisions"}:
        dependency("description_advice_candidates", row["candidate_id"])
        candidate("description_decision", row["decision_id"])
    elif table == "metadata_policy_transitions":
        dependency("metadata_policy_drafts", row["from_policy_id"])
        dependency("metadata_policy_drafts", row["to_policy_id"])
        candidate("policy_transition", row["transition_id"])
    elif table == "owner_links" and row["import_id"] is None:
        # A link row names its work by the item's latest report, so a new
        # report for the item projects it again (#1477, U5). A row an
        # identifiers file import wrote is that import's, not its own (#1478).
        dependency(
            "item_report", row["connection_name"], row["library_name"], row["item_id"]
        )
        candidate("owner_link", row["link_row_id"])
    elif table == "identifier_import_events":
        dependency("identifier_imports", row["import_id"])
        candidate("identifier_import", row["event_id"])
    elif table == "genre_answer_applications":
        candidate("genre_answer_application", row["application_id"])
    elif table == "genre_answer_application_works":
        # A press counts the works it has reached so far, so each work row
        # projects its press again (#1347).
        dependency("genre_answer_applications", row["application_id"])
        candidate("genre_answer_application", row["application_id"])
    elif table == "metadata_reports":
        aliases.add(
            _key(
                "item_report",
                row["connection_name"],
                row["library_name"],
                row["item_id"],
            )
        )
    elif table == "metadata_policy_drafts":
        aliases.add(_key("isbn_fallback", row["policy_id"]))
    elif table == "metadata_policy_resolutions":
        aliases.add(_key("isbn_resolution", row["generation"], row["library_name"]))
        aliases.add(
            _key(
                "resolution_identity",
                row["resolved_policy_id"],
                row["generation"],
                row["library_name"],
            )
        )
    return frozenset(dependencies), frozenset(aliases), frozenset(candidates)


def _witness(
    connection: sqlite3.Connection,
    table: str,
    shape: _Shape,
    row: Sequence[object],
    old: _Witness | None,
    rebind: bool,
) -> _Witness:
    value = _digest(row, shape.documents)
    if old is not None and old.value == value and not rebind:
        return old
    # Only changed documents needed for a dependency binding are decoded, and
    # never retained after this row.
    decoded = dict(zip(shape.names, row, strict=False))
    dependencies, aliases, candidates = _bindings(table, decoded, connection)
    if any(type(identity) is not str for _, identity in candidates):
        # A row whose identity is not text cannot name a fact; the reader
        # serves the canonical path, which refuses it where it is read.
        raise TypeError("activity candidate identity is not text")
    return _Witness(value, dependencies, aliases, candidates)


def _rebind_outcomes(
    connection: sqlite3.Connection,
    shape: _Shape,
    mark: int,
    cases: list[object],
    stored: Callable[[Key], _Witness | None],
) -> dict[Key, _Witness] | None:
    """Rebuild retained outcome bindings whose review case was just appended.

    A full witness rebinds every outcome whose case witness changed; an
    appended case is such a change. Returns the changed witnesses, or None
    when a retained row carries an unwitnessed key.
    """
    changed: dict[Key, _Witness] = {}
    for start in range(0, len(cases), _CASE_CHUNK):
        chunk = cases[start : start + _CASE_CHUNK]
        found = connection.execute(
            f"SELECT {shape.selections} FROM shadow_decision_outcomes "
            f"WHERE rowid<=? AND review_case_id IN ({','.join('?' * len(chunk))})",
            (mark, *chunk),
        ).fetchall()
        for row in found:
            key = _key("shadow_decision_outcomes", *(row[i] for i in shape.primary))
            old = stored(key)
            if old is None:
                return None
            new = _witness(
                connection, "shadow_decision_outcomes", shape, row, old, True
            )
            if new != old:
                changed[key] = new
    return changed


Changes = dict[Key, "_Witness | None"]
# The append-only marks, then the change marks (#2108).
Marks = tuple[dict[str, tuple[int, int]], dict[str, tuple[int, int]]]


def _candidate_blobs(candidate: Candidate) -> tuple[bytes, bytes]:
    return _blob(candidate[0]), _blob(candidate[1])


def _stored_candidates(db: sqlite3.Connection, key: Key) -> set[Candidate]:
    return {
        (_text(kind), _text(identity))
        for kind, identity in db.execute(
            "SELECT kind,identity FROM witness_candidates WHERE source=? AND key=?", key
        )
    }


def _stored_witness(db: sqlite3.Connection, key: Key) -> _Witness | None:
    row = db.execute(
        "SELECT digest FROM witnesses WHERE source=? AND key=?", key
    ).fetchone()
    if row is None:
        return None
    return _Witness(
        cast(bytes, row[0]),
        frozenset(
            (name, value)
            for name, value in db.execute(
                "SELECT dependency,dependency_key FROM edges WHERE source=? AND key=?",
                key,
            )
        ),
        frozenset(
            (name, value)
            for name, value in db.execute(
                "SELECT alias,alias_key FROM aliases WHERE source=? AND key=?", key
            )
        ),
        frozenset(_stored_candidates(db, key)),
    )


def _affected(db: sqlite3.Connection, changes: Changes) -> set[Candidate]:
    """Every candidate a changed witness can reach, in the old or new graph.

    The file holds the bindings of every unchanged witness and the previous
    bindings of every changed one; ``changes`` holds the new ones. Their union
    is the graph a full in-memory witness would traverse (#1218).
    """
    reverse: dict[Key, set[Key]] = defaultdict(set)
    currentness: dict[Key, set[Candidate]] = defaultdict(set)
    for key, node in changes.items():
        if node is None:
            continue
        for dependency in node.dependencies:
            if dependency[0] in _CURRENTNESS:
                currentness[dependency].update(node.candidates)
            else:
                reverse[dependency].add(key)
    affected: set[Candidate] = set()
    queue = deque(changes)
    reached = set(changes)

    def reach(key: Key) -> None:
        if key not in reached:
            reached.add(key)
            queue.append(key)

    while queue:
        key = queue.popleft()
        affected.update(_stored_candidates(db, key))
        node = changes.get(key)
        if node is not None:
            affected.update(node.candidates)
            for alias in node.aliases:
                reach(alias)
        for name, value in db.execute(
            "SELECT alias,alias_key FROM aliases WHERE source=? AND key=?", key
        ).fetchall():
            reach((name, value))
        dependents = db.execute(
            "SELECT source,key FROM edges WHERE dependency=? AND dependency_key=?",
            key,
        ).fetchall()
        if key[0] in _CURRENTNESS:
            affected.update(currentness.get(key, ()))
            for source, value in dependents:
                affected.update(_stored_candidates(db, (source, value)))
        else:
            for dependent in reverse.get(key, ()):
                reach(dependent)
            for source, value in dependents:
                reach((source, value))
    return affected


class _Graph:
    """The file's witness graph with ``changes`` laid over it."""

    def __init__(self, db: sqlite3.Connection, changes: Changes) -> None:
        self._db = db
        self._changes = changes
        self._carriers: dict[Candidate, list[Key]] = defaultdict(list)
        self._providers: dict[Key, Key] = {}
        for key, node in changes.items():
            if node is not None:
                for candidate in node.candidates:
                    self._carriers[candidate].append(key)
                for alias in node.aliases:
                    self._providers[alias] = key

    def _dependencies(self, key: Key) -> frozenset[Key]:
        if key in self._changes:
            node = self._changes[key]
            return frozenset() if node is None else node.dependencies
        return frozenset(
            (name, value)
            for name, value in self._db.execute(
                "SELECT dependency,dependency_key FROM edges WHERE source=? AND key=?",
                key,
            )
        )

    def _exists(self, key: Key) -> bool:
        if key in self._changes:
            return self._changes[key] is not None
        return (
            self._db.execute(
                "SELECT 1 FROM witnesses WHERE source=? AND key=?", key
            ).fetchone()
            is not None
        )

    def _provider(self, alias: Key) -> Key | None:
        if alias in self._providers:
            return self._providers[alias]
        for source, value in self._db.execute(
            "SELECT source,key FROM aliases WHERE alias=? AND alias_key=?", alias
        ):
            if (source, value) not in self._changes:
                return source, value
        return None

    def grouping(self, candidate: Candidate) -> bytes:
        """The review case whose candidates are projected beside this one.

        A bounded share then parses each report, case and proposal set once
        rather than once per candidate (#1225). The order decides only which
        candidates a refresh projects first, never what any fact contains.
        """
        carriers = [
            (source, value)
            for source, value in self._db.execute(
                "SELECT source,key FROM witness_candidates WHERE kind=? AND identity=?",
                _candidate_blobs(candidate),
            )
            if (source, value) not in self._changes
        ] + self._carriers.get(candidate, [])
        if not carriers:
            return _NO_GROUP
        frontier = [
            min(
                carriers,
                key=lambda key: (
                    _TABLES.index(key[0]) if key[0] in _TABLES else len(_TABLES),
                    key[1],
                ),
            )
        ]
        # A source row names its case directly, or through its effect plan and
        # decision: at most two dependency hops.
        for _ in range(3):
            following: list[Key] = []
            for current in frontier:
                dependencies = self._dependencies(current)
                found = min(
                    (key for key in dependencies if key[0] == "review_cases"),
                    default=None,
                )
                if found is not None:
                    return _blob(found[0]) + b"\x00" + found[1]
                for key in sorted(dependencies):
                    if self._exists(key):
                        following.append(key)
                    else:
                        provider = self._provider(key)
                        if provider is not None:
                            following.append(provider)
            frontier = following
        return _NO_GROUP


def _write_witnesses(db: sqlite3.Connection, changes: Changes) -> None:
    for key, node in changes.items():
        for table in ("witnesses", "edges", "aliases", "witness_candidates"):
            db.execute(f"DELETE FROM {table} WHERE source=? AND key=?", key)
        if node is None:
            continue
        db.execute("INSERT INTO witnesses VALUES(?,?,?)", (*key, node.value))
        db.executemany(
            "INSERT INTO edges VALUES(?,?,?,?)",
            [(*dependency, *key) for dependency in node.dependencies],
        )
        db.executemany(
            "INSERT INTO aliases VALUES(?,?,?,?)",
            [(*key, *alias) for alias in node.aliases],
        )
        db.executemany(
            "INSERT INTO witness_candidates VALUES(?,?,?,?)",
            [(*key, *_candidate_blobs(candidate)) for candidate in node.candidates],
        )


def _delete_facts(db: sqlite3.Connection, candidates: set[Candidate]) -> None:
    for candidate in candidates:
        blobs = _candidate_blobs(candidate)
        for table in ("facts_order", "fact_documents"):
            db.execute(f"DELETE FROM {table} WHERE kind=? AND identity=?", blobs)


def _insert_facts(db: sqlite3.Connection, facts: dict[Candidate, ActivityFact]) -> None:
    for candidate, fact in facts.items():
        kind, identity = _candidate_blobs(candidate)
        document = fact.event.document
        db.execute(
            "INSERT INTO facts_order VALUES(?,?,?,?,?,?)",
            (
                fact.occurred_at,
                _blob(fact.event_id),
                kind,
                identity,
                fact.event_type,
                _blob(fact.search),
            ),
        )
        db.execute(
            "INSERT INTO fact_documents VALUES(?,?,?,?)",
            (kind, identity, document, hashlib.sha256(document).digest()),
        )


def _write_marks(
    db: sqlite3.Connection,
    marks: dict[str, tuple[int, int]],
    change_marks: dict[str, tuple[int, int]],
) -> None:
    for table, values in (("marks", marks), ("change_marks", change_marks)):
        db.execute(f"DELETE FROM {table}")
        db.executemany(
            f"INSERT INTO {table} VALUES(?,?,?)",
            [(source, *mark) for source, mark in values.items()],
        )


def _read_marks(db: sqlite3.Connection, table: str) -> dict[str, tuple[int, int]]:
    return {
        source: (high, count)
        for source, high, count in db.execute(f"SELECT * FROM {table}")
    }


def _stored_fact(row: Sequence[object]) -> ActivityFact:
    """A fact read back from the file; its document is checked against its
    SHA-256 here, and a damaged one raises like any file error."""
    document, digest, search, occurred_at, event_id, event_type = row
    if (
        type(document) is not bytes
        or type(search) is not bytes
        or hashlib.sha256(document).digest() != digest
        or type(occurred_at) is not int
        or type(event_type) is not str
    ):
        raise sqlite3.DatabaseError("activity fact is damaged")
    return ActivityFact(
        ReadableActivityEvent(document),
        _text(search),
        occurred_at,
        event_type,
        _text(event_id),
    )


_FACT_COLUMNS = (
    f"CASE WHEN length(d.document)<={_DOCUMENT_LIMIT} THEN d.document END,"
    "d.digest,o.search,o.occurred_at,o.event_id,o.event_type"
)
# A LEFT JOIN, so an order row missing its document is still read, and refused.
_DOCUMENT_JOIN = (
    " LEFT JOIN fact_documents d ON d.kind=o.kind AND d.identity=o.identity"
)
_FACT_JOIN = " FROM facts_order o" + _DOCUMENT_JOIN
# The same for the rows of one page, ``p``, chosen by key first.
_PAGE_JOIN = (
    " LEFT JOIN facts_order o ON (o.occurred_at,o.event_id,o.kind,o.identity)="
    "(p.occurred_at,p.event_id,p.kind,p.identity)" + _DOCUMENT_JOIN
)
_ORDER = " ORDER BY o.occurred_at DESC,o.event_id DESC,o.kind,o.identity"


class _Unavailable(Exception):
    """The file failed or is disabled: Activity serves the canonical path."""


class _Busy(_Unavailable):
    """Another process holds the file's lock: this read serves the canonical
    path, and the file stays as it is for the next one."""


def _busy(error: BaseException) -> bool:
    """Whether ``error`` is SQLite's busy or locked result, which another
    connection's lock causes and which says nothing about the file."""
    code = getattr(error, "sqlite_errorcode", None)
    return type(code) is int and code & 0xFF in (
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    )


class _Lost(Exception):
    """Another borrower published first: this read serves the canonical path."""


@dataclass(slots=True)
class _Check:
    """A generation's start-up check (ADR-0117, decision 4).

    ``rows`` compares every source row with its stored digest in reads of at
    most ``_CHECK_ROWS`` rows, rewriting only differing witnesses and making
    what they reach pending; ``group`` orders the pending candidates;
    ``complete`` makes a file this process created safe against a crash
    (#2856); ``final`` is one ordinary changed refresh in a single snapshot,
    with the marks this check saw as its prior marks.
    """

    generation: int
    phase: str = "rows"
    index: int = 0
    # The last row read: its rowid, or a WITHOUT ROWID table's primary key.
    after: tuple[object, ...] | None = None
    # The table's stored digests its rows matched, and the witnesses earlier
    # shares of this check wrote for its rows that had none.
    matched: int = 0
    inserted: int = 0
    # Set once an append-only table's rows are read while its file holds a
    # witness none of them matched, as after a restore: its stored witnesses
    # are then swept, after the key last swept, and those whose row the
    # snapshot does not hold removed. ``exact`` is cleared by a stored key
    # that cannot be looked up, which leaves the table without a mark.
    sweeping: bool = False
    swept: bytes | None = None
    exact: bool = True
    seen: int = 0
    last: int = 0
    marks: dict[str, tuple[int, int]] = field(default_factory=dict)
    # A table read from its change numbers: the highest number in the
    # snapshot of its first share, and the change marks of the tables whose
    # witnesses came out exact (#2108).
    high: int = 0
    change_marks: dict[str, tuple[int, int]] = field(default_factory=dict)
    cases: set[Key] = field(default_factory=set)
    append_only: frozenset[str] = frozenset()
    marked: frozenset[str] = frozenset()
    rowid_tables: frozenset[str] = frozenset()
    grouped: tuple[bytes, bytes] | None = None


Project = Callable[[set[Candidate]], dict[Candidate, ActivityFact]]

# How the borrower ends its application read before this store writes its own
# file, set for one refresh. The file's commit makes its own fsyncs, and under
# a rollback journal an open read holds off every writer of the application
# database until it ends (#2518).
_RELEASE: ContextVar[Callable[[], None] | None] = ContextVar(
    "activity_fact_release", default=None
)


def _release_read() -> None:
    """End the borrower's read, once: nothing reads its snapshot after this."""
    release = _RELEASE.get()
    if release is not None:
        _RELEASE.set(None)
        release()


class ActivityFactStore:
    """One root-lifetime store over the private file at ``path``.

    Readers borrow it: each borrower is a reader generation, and a generation
    serves from the file only once a start-up check it covers has finished.
    The file opens lazily, at the first refresh. The store lock is held only
    around SQL on the file, never while another lock is taken. Its owner
    closes it once every borrower has closed.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = Lock()
        # Held by the one borrower stepping the start-up check.
        self._checking = Lock()
        self._db: sqlite3.Connection | None = None
        self._disabled = False
        # Whether this process has already built the file again after damage.
        self._rebuilt = False
        self._incarnation = object()
        self._version = 0
        # Whether the file is one this process created and its first start-up
        # check still fills, without a journal (#2856).
        self._filling = False
        self._unsynced = 0
        # The pending count, and the state of the file it was counted at.
        self._pending_count = 0
        self._pending_at: tuple[object, int, int] | None = None
        self._borrowed = 0
        self._checked = 0
        self._check: _Check | None = None
        # The rolling re-verification cursor and the stored-fact re-render
        # cursor stay in memory: every new generation checks every row again.
        self._cursor = _START
        self._facts_after: tuple[bytes, bytes] | None = None
        # The candidates that reads which left the sweep to a projector still
        # owe it (#3069).
        self._owed = 0

    @property
    def owed(self) -> int:
        """How many candidates reads have left the projector to sweep."""
        return self._owed

    def borrow(self) -> int:
        """Register a new reader generation; it serves once its check is done."""
        with self._lock:
            self._borrowed += 1
            return self._borrowed

    def close(self) -> None:
        """Close the file for good. Idempotent and never raises; SQL in
        progress under the store lock finishes first, and a later call on the
        store serves the canonical path."""
        with self._lock:
            db, self._db = self._db, None
            self._disabled = True
            self._check = None
        if db is not None:
            try:
                db.close()
            except _FILE_ERRORS:
                pass

    @contextmanager
    def _held(self, *, writing: bool = False) -> Iterator[sqlite3.Connection]:
        """The open file, under the store lock. A file error discards the
        file: damage found by a read is built again once, a failed write
        disables the store (ADR-0117, decisions 5 and 6). A lock another
        process holds past the busy timeout, such as a backup reading the
        file, only rolls back: that read or write is tried again later."""
        with self._lock:
            db = self._db
            if db is None or self._disabled:
                raise _Unavailable
            try:
                yield db
            except _FILE_ERRORS as error:
                if _busy(error):
                    raise _Busy from error
                self._fail(damaged=not writing)
                raise _Unavailable from error
            except MemoryError:
                # SQLite ends the transaction itself, so `finally` sees none.
                if self._filling and writing:
                    self._fail(damaged=True)
                raise
            finally:
                if self._db is db and db.in_transaction:
                    if self._filling and writing:
                        # Without a journal the part written stays written.
                        self._fail(damaged=True)
                    else:
                        try:
                            db.execute("ROLLBACK")
                        except _FILE_ERRORS:
                            self._fail()

    def _fail(self, *, damaged: bool = False) -> None:
        """Roll back, close and discard the file, under the store lock.

        The first ``damaged`` file of the process is built again in the
        background: every generation runs its start-up check again over a new
        file. A second, or any other failure, disables the store until restart.
        """
        db, self._db = self._db, None
        rebuild = damaged and not self._rebuilt and not self._disabled
        self._rebuilt |= rebuild
        self._disabled = not rebuild
        self._check = None
        if rebuild:
            self._checked = 0
        if db is not None:
            try:
                if db.in_transaction:
                    db.execute("ROLLBACK")
            except _FILE_ERRORS:
                pass
            try:
                db.close()
            except _FILE_ERRORS:
                pass
        if not discard(self._path):
            self._disabled = True

    def _gone(self) -> ActivityFactStatus | None:
        """None once disabled; while the file is built again, unchecked."""
        with self._lock:
            if self._disabled:
                return None
        return ActivityFactStatus(None, 0, False, False)

    def _publish[T](self, version: int, write: Callable[[sqlite3.Connection], T]) -> T:
        """Run ``write`` in one file transaction published by compare-and-swap.

        Raises ``_Lost`` when another borrower published since ``version``;
        a counter that moved outside this store is a foreign write. The
        borrower's read, if it gave a way to end it, ends first.
        """
        _release_read()
        with self._held(writing=True) as db:
            if self._version != version:
                raise _Lost
            # Without a journal nothing may stop a transaction half way, so
            # another process's read is waited for before the first change.
            db.execute("BEGIN EXCLUSIVE" if self._filling else "BEGIN IMMEDIATE")
            if (
                db.execute(
                    "UPDATE header SET version=version+1 WHERE version=?", (version,)
                ).rowcount
                != 1
            ):
                raise sqlite3.DatabaseError("activity fact file changed elsewhere")
            result = write(db)
            db.execute("COMMIT")
            self._version = version + 1
        if self._filling:
            self._unsynced += 1
            if self._unsynced == _FILL_SYNC_SHARES:
                self._sync()
        return result

    def _sync(self) -> None:
        """Send a file being filled to the disk, holding no lock on it.

        Taken every few shares, so no step has much of the file to wait for
        (#2856). A failure is a failed write.
        """
        self._unsynced = 0
        try:
            sync(self._path)
        except OSError as error:
            with self._lock:
                self._fail()
            raise _Unavailable from error

    def _opened(self, connection: sqlite3.Connection) -> bool:
        with self._lock:
            if self._disabled or self._db is not None:
                return not self._disabled
        binding = ledger_binding(connection)
        with self._lock:
            if self._disabled or self._db is not None:
                return not self._disabled
            db = None if binding is None else open_fact_file(self._path, binding)
            if db is None:
                self._disabled = True
                return False
            try:
                version, complete = db.execute(
                    "SELECT version,complete FROM header"
                ).fetchone()
                if type(version) is not int:
                    raise sqlite3.DatabaseError("activity fact header is damaged")
                if not complete:
                    begin_filling(db)
            except _FILE_ERRORS:
                self._db = db
                self._fail(damaged=True)
                return False
            self._db, self._version, self._incarnation = db, version, object()
            self._filling, self._unsynced = not complete, 0
            return True

    def _is_checked(self, borrower: int) -> bool:
        return self._check is None and self._checked >= borrower

    def _pending(self, db: sqlite3.Connection) -> int:
        """How many candidates are pending, outside any file transaction.

        Counted once for each publication: during a build there are as many
        as events, and a step asks several times. SQLite's own counter moves
        when another connection writes the file.
        """
        (data_version,) = db.execute("PRAGMA data_version").fetchone()
        at = (self._incarnation, self._version, data_version)
        if self._pending_at != at:
            (self._pending_count,) = db.execute(
                "SELECT count(*) FROM pending"
            ).fetchone()
            self._pending_at = at
        return self._pending_count

    def _status(
        self, borrower: int, current: bool, version: int | None = None
    ) -> ActivityFactStatus:
        with self._held() as db:
            if version is not None and version != self._version:
                raise _Lost
            pending = self._pending(db)
            return ActivityFactStatus(
                (self._incarnation, self._version),
                pending,
                self._is_checked(borrower),
                current,
            )

    def status(self, borrower: int) -> ActivityFactStatus | None:
        """The file's version and pending count; None once disabled."""
        with self._lock:
            if self._disabled:
                return None
            if self._db is None:
                return ActivityFactStatus(None, 0, False, False)
        try:
            return self._status(borrower, self._is_checked(borrower))
        except _Unavailable:
            return self._gone()

    def _stored_for(self, table: str, keys: list[bytes]) -> dict[bytes, bytes]:
        found: dict[bytes, bytes] = {}
        with self._held() as db:
            for start in range(0, len(keys), _CASE_CHUNK):
                chunk = keys[start : start + _CASE_CHUNK]
                found.update(
                    db.execute(
                        "SELECT key,digest FROM witnesses WHERE source=? AND key IN "
                        f"({','.join('?' * len(chunk))})",
                        (table, *chunk),
                    ).fetchall()
                )
        return found

    def _digests(self, table: str) -> dict[bytes, bytes]:
        with self._held() as db:
            return dict(
                db.execute(
                    "SELECT key,digest FROM witnesses WHERE source=?", (table,)
                ).fetchall()
            )

    def _witnessed(self, key: Key) -> _Witness | None:
        with self._held() as db:
            return _stored_witness(db, key)

    def refresh(
        self,
        connection: sqlite3.Connection,
        project: Project,
        borrower: int,
        *,
        unchanged: Version | None = None,
        step: bool = False,
        release: Callable[[], None] | None = None,
        sweep: float | None = math.inf,
    ) -> ActivityFactStatus | None:
        """Admit this borrower's open read snapshot; None once disabled.

        A borrower whose generation is not yet checked serves the canonical
        path; given ``step`` it takes the next bounded step of the start-up
        check instead. A checked borrower witnesses as ADR-0082 describes: an
        ``unchanged`` revision, passed as the version it is serving, advances
        the sweep by one slice; any other read admits append-only tables from
        their marks, reads the rows of a table that changes in place stamped
        since its change mark (#2108), and reads any other table whole. At most
        ``_PROJECT_CANDIDATES`` affected candidates are projected; the rest
        are published pending, with their facts removed, and a state with any
        pending serves nothing (#1225).

        ``sweep`` is how many seconds an unchanged read may spend rendering
        its slice's candidates again, at least one of them. Given None, it
        reads and renders nothing: it owes the slice to the projector (#3069).

        ``release``, when given, ends the borrower's read; it is called at
        most once, just before this refresh first writes the file, and the
        snapshot is not read after it (#2518).
        """
        token = _RELEASE.set(release)
        try:
            return self._refresh_with(
                connection, project, borrower, unchanged, step, sweep
            )
        finally:
            _RELEASE.reset(token)

    def _refresh_with(
        self,
        connection: sqlite3.Connection,
        project: Project,
        borrower: int,
        unchanged: Version | None,
        step: bool,
        sweep: float | None,
    ) -> ActivityFactStatus | None:
        try:
            if not self._opened(connection):
                return self._gone()
            with self._lock:
                checked = self._is_checked(borrower)
                version = self._version
            if not checked:
                if not step or not self._checking.acquire(blocking=False):
                    return self._status(borrower, False)
                try:
                    return self._check_step(connection, project, borrower)
                finally:
                    self._checking.release()
            if sweep is None and unchanged == (self._incarnation, version):
                status = self._status(borrower, True, version)
                if not status.pending:
                    with self._lock:
                        self._owed += _RERENDER_FACTS
                    return status
            return self._refresh(
                connection,
                project,
                borrower,
                version,
                unchanged,
                sweep=math.inf if sweep is None else sweep,
            )
        except _Unavailable:
            return self._gone()
        except _Lost:
            try:
                return self._status(borrower, False)
            except (_Unavailable, _Lost):
                return self._gone()

    def _check_step(
        self, connection: sqlite3.Connection, project: Project, borrower: int
    ) -> ActivityFactStatus:
        with self._lock:
            check = self._check
            if check is None:
                check = self._check = _Check(self._borrowed)
                self._cursor, self._facts_after = _START, None
                fresh = True
            else:
                fresh = False
            version = self._version
            # What this step changes in memory, restored when another
            # process's lock rolls its share back.
            saved = replace(
                check,
                marks=dict(check.marks),
                change_marks=dict(check.change_marks),
                cases=set(check.cases),
            )
        try:
            if fresh:
                shapes = {table: _shape(connection, table) for table in _TABLES}
                check.append_only = _append_only(connection, shapes)
                check.marked = _marked(connection, shapes) - check.append_only
                check.rowid_tables = _rowid_tables(connection)
            if check.phase == "rows":
                self._check_rows(connection, check, version)
            elif check.phase == "group":
                self._regroup(check, version)
            elif check.phase == "complete":
                self._complete(check, version)
            else:
                return self._refresh(
                    connection, project, borrower, version, None, check
                )
        except _Busy:
            # Nothing of the share was published: the next step takes it again.
            with self._lock:
                if self._check is check:
                    self._check = None if fresh else saved
            raise
        except BaseException:
            # A step that did not finish leaves its share unrecorded, so the
            # next step starts the check again; what was published stands.
            with self._lock:
                if self._check is check:
                    self._check = None
            raise
        return self._status(borrower, False)

    def _check_rows(
        self, connection: sqlite3.Connection, check: _Check, version: int
    ) -> None:
        """Compare the next bounded share of source rows with their digests.

        A share reads at most ``_CHECK_ROWS`` source rows, in rowid order or,
        in a WITHOUT ROWID table, primary key order, and only those rows'
        stored digests. When an append-only table's file holds a witness no
        source row matched, as after a restore, its stored witnesses are then
        swept in shares of as many keys, each looked up in the snapshot, and
        the ones without a row removed, so the table keeps its mark. The final
        step witnesses every table that may change whole in any case, and
        removes such a witness there.
        """
        changes: Changes = {}
        budget = _CHECK_ROWS
        # Witnesses this share writes for the unfinished table's new keys,
        # counted towards ``check.inserted`` once they are published.
        fresh = 0
        while budget and check.index < len(_TABLES):
            table = _TABLES[check.index]
            shape = _shape(connection, table)
            if check.sweeping:
                budget -= self._sweep_witnesses(
                    connection, check, table, shape, budget, changes
                )
                if check.sweeping:
                    break
                if check.exact:
                    check.marks[table] = (check.last, check.seen)
                self._next_table(check)
                fresh = 0
                continue
            if check.after is None and table in check.marked:
                # Rows stamped after this are read again by the final step.
                check.high = _high(connection)
            rowid = table in check.rowid_tables
            order = (
                "rowid" if rowid else ",".join(shape.names[i] for i in shape.primary)
            )
            head = "rowid" if rowid else "0"
            statement = f"SELECT {head},{shape.selections} FROM {table}"
            if check.after is None:
                rows = connection.execute(
                    statement + f" ORDER BY {order} LIMIT ?", (budget,)
                ).fetchall()
            else:
                rows = connection.execute(
                    statement
                    + f" WHERE ({order})>({','.join('?' * len(check.after))}) "
                    + f"ORDER BY {order} LIMIT ?",
                    (*check.after, budget),
                ).fetchall()
            keyed = [
                (_key(table, *(row[1 + i] for i in shape.primary)), row[1:])
                for row in rows
            ]
            stored = self._stored_for(table, [key[1] for key, _ in keyed])
            check.matched += len(stored)
            case = (
                shape.names.index("review_case_id")
                if (table == "shadow_decision_outcomes")
                else None
            )
            for key, row in keyed:
                old = stored.get(key[1])
                rebind = (
                    case is not None and _key("review_cases", row[case]) in check.cases
                )
                if old == _digest(row, shape.documents) and not rebind:
                    continue
                new = _witness(connection, table, shape, row, None, False)
                if old == new.value and self._witnessed(key) == new:
                    continue
                changes[key] = new
                fresh += old is None
                if table == "review_cases":
                    check.cases.add(key)
            check.seen += len(rows)
            if rows:
                last = rows[-1]
                check.after = (
                    (last[0],) if rowid else tuple(last[1 + i] for i in shape.primary)
                )
                if rowid:
                    check.last = last[0]
            if len(rows) == budget:
                break
            budget -= len(rows)
            with self._held() as db:
                (count,) = db.execute(
                    "SELECT count(*) FROM witnesses WHERE source=?", (table,)
                ).fetchone()
            # A removed case is found, and its outcomes bound again, there too.
            if count == check.matched + check.inserted:
                if table in check.append_only:
                    check.marks[table] = (check.last, check.seen)
                elif table in check.marked:
                    # The file's witnesses once this share's are written.
                    check.change_marks[table] = (check.high, count + fresh)
            elif table in check.append_only and shape.primary:
                check.sweeping, check.swept, check.exact = True, None, True
                continue
            self._next_table(check)
            fresh = 0
        if changes:

            def write(db: sqlite3.Connection) -> None:
                affected = _affected(db, changes)
                _delete_facts(db, affected)
                db.executemany(
                    "INSERT OR IGNORE INTO pending VALUES(?,?,?)",
                    [(*_candidate_blobs(item), _NO_GROUP) for item in affected],
                )
                _write_witnesses(db, changes)

            self._publish(version, write)
            check.inserted += fresh
        if check.index == len(_TABLES):
            with self._held() as db:
                pending = self._pending(db)
            check.phase = "group" if pending > _PROJECT_CANDIDATES else "complete"

    @staticmethod
    def _next_table(check: _Check) -> None:
        check.after, check.seen, check.last = None, 0, 0
        check.matched, check.inserted = 0, 0
        check.sweeping, check.swept, check.exact = False, None, True
        check.index += 1

    def _sweep_witnesses(
        self,
        connection: sqlite3.Connection,
        check: _Check,
        table: str,
        shape: _Shape,
        budget: int,
        changes: Changes,
    ) -> int:
        """Sweep the next ``budget`` stored witnesses of ``table`` in key order.

        Each key is looked up in the snapshot by its primary key; a witness
        whose row is not there, or is above the table's mark because it was
        written since its rows were read, is removed with the share, making
        what it reached pending. The final step then admits such a row from
        the mark. Returns how many keys were read; the sweep ends at a
        share that reads fewer.
        """
        with self._held() as db:
            keys = (
                db.execute(
                    "SELECT key FROM witnesses WHERE source=? ORDER BY key LIMIT ?",
                    (table, budget),
                )
                if check.swept is None
                else db.execute(
                    "SELECT key FROM witnesses WHERE source=? AND key>? "
                    "ORDER BY key LIMIT ?",
                    (table, check.swept, budget),
                )
            ).fetchall()
            if any(type(key) is not bytes for (key,) in keys):
                raise sqlite3.DatabaseError("activity fact witness is damaged")
        names = ",".join(shape.names[i] for i in shape.primary)
        values: dict[bytes, tuple[object, ...]] = {}
        for (key,) in keys:
            value = _decoded(key, len(shape.primary))
            if value is None:
                check.exact = False
            else:
                values[key] = value
        found: set[bytes] = set()
        listed = list(values.values())
        placeholder = "(" + ",".join("?" * len(shape.primary)) + ")"
        for start in range(0, len(listed), _CASE_CHUNK):
            chunk = listed[start : start + _CASE_CHUNK]
            found.update(
                _key(table, *row[1:])[1]
                for row in connection.execute(
                    f"SELECT rowid,{names} FROM {table} WHERE ({names}) IN "
                    f"(VALUES {','.join([placeholder] * len(chunk))})",
                    [item for value in chunk for item in value],
                )
                if row[0] <= check.last
            )
        for key in values.keys() - found:
            changes[(table, key)] = None
            if table == "review_cases":
                check.cases.add((table, key))
        if keys:
            check.swept = keys[-1][0]
        if len(keys) < budget:
            check.sweeping = False
        return len(keys)

    def _regroup(self, check: _Check, version: int) -> None:
        """Order the next bounded share of pending candidates by review case."""

        def write(db: sqlite3.Connection) -> list[tuple[bytes, bytes]]:
            rows = (
                db.execute(
                    "SELECT kind,identity FROM pending ORDER BY kind,identity LIMIT ?",
                    (_CHECK_ROWS,),
                )
                if check.grouped is None
                else db.execute(
                    "SELECT kind,identity FROM pending WHERE (kind,identity)>(?,?) "
                    "ORDER BY kind,identity LIMIT ?",
                    (*check.grouped, _CHECK_ROWS),
                )
            ).fetchall()
            graph = _Graph(db, {})
            db.executemany(
                "UPDATE pending SET grouping=? WHERE kind=? AND identity=?",
                [
                    (graph.grouping((_text(kind), _text(identity))), kind, identity)
                    for kind, identity in rows
                ],
            )
            return rows

        rows = self._publish(version, write)
        if len(rows) < _CHECK_ROWS:
            check.phase = "complete"
        else:
            check.grouped = rows[-1]

    def _complete(self, check: _Check, version: int) -> None:
        """Mark a filled file complete, journaled and synced from here on.

        The file is sent to the disk first, with neither the borrower's read
        nor the store lock held, so the transaction has little left to sync.
        """
        if self._filling:
            _release_read()
            self._sync()

            def write(db: sqlite3.Connection) -> None:
                db.execute("UPDATE header SET complete=1")

            with self._held(writing=True) as db:
                end_filling(db)
            self._publish(version, write)
            with self._lock:
                self._filling = False
        check.phase = "final"

    def _refresh(
        self,
        connection: sqlite3.Connection,
        project: Project,
        borrower: int,
        version: int,
        unchanged: Version | None,
        check: _Check | None = None,
        sweep: float = math.inf,
    ) -> ActivityFactStatus:
        # Every witness below is read from this borrower's own SQLite snapshot.
        # No object parser or shared connection revision can stand in for it.
        shapes = {table: _shape(connection, table) for table in _TABLES}
        append_only = _append_only(connection, shapes)
        marked = _marked(connection, shapes) - append_only
        with self._held() as db:
            if self._version != version:
                raise _Lost
            if check is not None:
                prior = (dict(check.marks), dict(check.change_marks))
            else:
                prior = (_read_marks(db, "marks"), _read_marks(db, "change_marks"))
            pending = self._pending(db)
        if unchanged is not None and unchanged != (self._incarnation, version):
            # Another borrower published first; its facts may be newer than
            # this borrower's snapshot, so this read only skips.
            raise _Lost
        swept: Cursor | None = None
        cursor = _START
        suspect: frozenset[str] = frozenset()
        if check is None:
            with self._lock:
                swept = cursor = self._cursor
            suspect, cursor = _reverify(
                connection,
                self._stored_for,
                prior[0],
                cursor,
                shapes,
                append_only,
                prior[1],
                marked,
            )
            if unchanged is not None and not suspect:
                if not pending:
                    return self._advance(
                        connection, project, borrower, version, swept, cursor, sweep
                    )
                # The revision is unchanged, so the stored witnesses are still
                # this snapshot's; only the pending candidates remain.
                return self._project(
                    connection,
                    project,
                    borrower,
                    version,
                    {},
                    None,
                    (swept, cursor),
                    None,
                )
        changes, marks = self._witness_tables(
            connection, shapes, append_only, marked, prior, suspect
        )
        if check is None and not changes and not pending:
            if marks != prior:
                self._store_marks(version, marks)
            with self._lock:
                if self._version == version and self._cursor == swept:
                    self._cursor = cursor
            return self._status(borrower, True, version)
        return self._project(
            connection,
            project,
            borrower,
            version,
            changes,
            marks,
            (swept, cursor),
            check,
        )

    def _store_marks(self, version: int, marks: Marks) -> None:
        """Record marks that moved while no fact changed, keeping the version,
        so what every borrower stamped at it stays current."""
        _release_read()
        with self._held(writing=True) as db:
            if self._version != version:
                raise _Lost
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT version FROM header").fetchone() != (version,):
                raise sqlite3.DatabaseError("activity fact file changed elsewhere")
            _write_marks(db, *marks)
            db.execute("COMMIT")

    def _witness_tables(
        self,
        connection: sqlite3.Connection,
        shapes: dict[str, _Shape],
        append_only: frozenset[str],
        marked: frozenset[str],
        prior: Marks,
        suspect: frozenset[str],
    ) -> tuple[Changes, Marks]:
        """Witness every table: from its mark or change mark when it may be,
        else whole."""
        changes: Changes = {}
        marks: dict[str, tuple[int, int]] = {}
        change_marks: dict[str, tuple[int, int]] = {}
        high = _high(connection) if marked else 0
        appended_cases: list[object] = []
        cases_rewitnessed = False
        for table in _TABLES:
            shape = shapes[table]
            statement = f"SELECT {shape.selections} FROM {table}"
            prior_mark = prior[0].get(table)
            mark = None
            if table in marked:
                (count,) = connection.execute(
                    f"SELECT count(*) FROM {table}"
                ).fetchone()
                change_marks[table] = (high, count)
                prior_change = prior[1].get(table)
                if (
                    prior_change is not None
                    and prior_change[0] <= high
                    and table not in suspect
                ):
                    stamped = self._stamped(
                        connection, table, shape, prior_change, count
                    )
                    if stamped is not None:
                        changes.update(stamped)
                        continue
            if table in append_only:
                found = connection.execute(
                    f"SELECT max(rowid),count(*) FROM {table}"
                ).fetchone()
                mark = (0 if found[0] is None else found[0], found[1])
                marks[table] = mark
            if (
                mark is not None
                and prior_mark is not None
                and prior_mark[0] <= mark[0] < _MAX_ROWID
                and table not in suspect
                and not (table == "shadow_decision_outcomes" and cases_rewitnessed)
            ):
                # Admit only rows above the mark, and only when none carries a
                # previously witnessed key and the count accounts for every
                # row. Deletion, replacement or renumbering re-witnesses all.
                rows = connection.execute(
                    statement + " WHERE rowid>?", (prior_mark[0],)
                ).fetchall()
                keyed = [
                    (_key(table, *(row[i] for i in shape.primary)), row) for row in rows
                ]
                if mark[1] == prior_mark[1] + len(keyed) and not (
                    keyed and self._stored_for(table, [key[1] for key, _ in keyed])
                ):
                    appended = {
                        key: _witness(connection, table, shape, row, None, False)
                        for key, row in keyed
                    }
                    rebound: dict[Key, _Witness] | None = {}
                    if table == "shadow_decision_outcomes" and appended_cases:
                        rebound = _rebind_outcomes(
                            connection,
                            shape,
                            prior_mark[0],
                            appended_cases,
                            self._witnessed,
                        )
                    if rebound is not None:
                        changes.update(appended)
                        changes.update(rebound)
                        if table == "review_cases":
                            index = shape.names.index("review_case_id")
                            appended_cases += [row[index] for _, row in keyed]
                        continue
            stored = self._digests(table)
            case = (
                shape.names.index("review_case_id")
                if (table == "shadow_decision_outcomes")
                else None
            )
            for row in connection.execute(statement):
                key = _key(table, *(row[i] for i in shape.primary))
                old = stored.pop(key[1], None)
                # The ISBN policy lookup uses the case target's library. A
                # replaced/missing case must rebuild that binding even when
                # the outcome document itself is unchanged.
                rebind = case is not None and _key("review_cases", row[case]) in changes
                if old == _digest(row, shape.documents) and not rebind:
                    continue
                new = _witness(connection, table, shape, row, None, False)
                if old == new.value and self._witnessed(key) == new:
                    continue
                changes[key] = new
                cases_rewitnessed |= table == "review_cases"
            for key_bytes in stored:
                changes[(table, key_bytes)] = None
                cases_rewitnessed |= table == "review_cases"
            del stored
        return changes, (marks, change_marks)

    def _stamped(
        self,
        connection: sqlite3.Connection,
        table: str,
        shape: _Shape,
        prior: tuple[int, int],
        count: int,
    ) -> Changes | None:
        """Witness the rows of ``table`` stamped after its change mark.

        Every other row is as the file witnessed it. None, so the table is
        read whole, when ``count`` is not the marked count plus the new keys
        among them: a row was deleted, replaced away or given another key.
        """
        rows = connection.execute(
            f"SELECT {shape.selections} FROM {table} "
            f"WHERE {CHANGE_NUMBERED[table][0]} IN (SELECT row FROM change_numbers "
            # The unary plus keeps the read on the change number's range.
            "WHERE change_number>? AND +source=?)",
            (prior[0], table),
        ).fetchall()
        keyed = [(_key(table, *(row[i] for i in shape.primary)), row) for row in rows]
        stored = self._stored_for(table, [key[1] for key, _ in keyed]) if keyed else {}
        if count != prior[1] + sum(key[1] not in stored for key, _ in keyed):
            return None
        changes: Changes = {}
        for key, row in keyed:
            old = stored.get(key[1])
            if old == _digest(row, shape.documents):
                continue
            new = _witness(connection, table, shape, row, None, False)
            if old == new.value and self._witnessed(key) == new:
                continue
            changes[key] = new
        return changes

    def _advance(
        self,
        connection: sqlite3.Connection,
        project: Project,
        borrower: int,
        version: int,
        swept: Cursor,
        cursor: Cursor,
        seconds: float,
    ) -> ActivityFactStatus:
        """Move the clean sweep on, and render its next candidates again.

        They are rendered one at a time until ``seconds`` have passed, so a
        projector's step holds its read, and the reader, for about that long
        and one candidate; its next step goes on from the last one (#3069).

        A stored fact whose document, search text or order key differs from
        what this snapshot renders is replaced, so a fact changed in the file
        outside the product is found within one lap (ADR-0117, decision 3).
        The lap walks every candidate a witness names as well as every order
        row, so a fact whose order row is gone is stored again too: the pages
        and counts read from the order rows alone cannot show it missing.
        """
        with self._held() as db:
            if self._version != version:
                raise _Lost
            after = self._facts_after
            where = "" if after is None else " WHERE (kind,identity)>(?,?)"
            rows: set[tuple[object, object]] = set()
            for table in ("facts_order", "witness_candidates"):
                rows.update(
                    db.execute(
                        f"SELECT DISTINCT kind,identity FROM {table}{where} "
                        "ORDER BY kind,identity LIMIT ?",
                        (*(after or ()), _RERENDER_FACTS),
                    )
                )
            keys = sorted(
                (_blob(_text(kind)), _blob(_text(identity))) for kind, identity in rows
            )[:_RERENDER_FACTS]
            stored: dict[Candidate, ActivityFact | None] = {}
            for key in keys:
                row = db.execute(
                    "SELECT "
                    + _FACT_COLUMNS
                    + _FACT_JOIN
                    + " WHERE o.kind=? AND o.identity=?",
                    key,
                ).fetchone()
                stored[_text(key[0]), _text(key[1])] = (
                    None if row is None else _stored_fact(row)
                )
        rendered: dict[Candidate, ActivityFact] = {}
        differing: set[Candidate] = set()
        done = 0
        deadline = time.monotonic() + seconds
        for candidate, fact in stored.items():
            rendered.update(project({candidate}))
            if rendered.get(candidate) != fact:
                differing.add(candidate)
            done += 1
            if time.monotonic() >= deadline:
                break
        # A slice that ends the lap, short or empty, is a whole slice.
        ended = done == len(keys) < _RERENDER_FACTS
        if differing:

            def write(db: sqlite3.Connection) -> None:
                _delete_facts(db, differing)
                _insert_facts(
                    db, {key: rendered[key] for key in differing if key in rendered}
                )

            self._publish(version, write)
            version += 1
        with self._lock:
            if self._version == version:
                if self._cursor == swept:
                    self._cursor = cursor
                self._facts_after = keys[done - 1] if done and not ended else None
                self._owed = max(0, self._owed - (_RERENDER_FACTS if ended else done))
        return self._status(borrower, True, version)

    def _project(
        self,
        connection: sqlite3.Connection,
        project: Project,
        borrower: int,
        version: int,
        changes: Changes,
        marks: Marks | None,
        cursors: tuple[Cursor | None, Cursor],
        check: _Check | None,
    ) -> ActivityFactStatus:
        """Publish ``changes``, projecting at most ``_PROJECT_CANDIDATES``."""
        with self._held() as db:
            if self._version != version:
                raise _Lost
            affected = _affected(db, changes) if changes else set()
            graph = _Graph(db, changes)
            pending = self._pending(db)
            queued = {
                (_text(kind), _text(identity)): cast(bytes, grouping)
                for kind, identity, grouping in db.execute(
                    "SELECT kind,identity,grouping FROM pending "
                    "ORDER BY grouping,kind,identity LIMIT ?",
                    (_PROJECT_CANDIDATES,),
                )
            }
            already = sum(
                db.execute(
                    "SELECT 1 FROM pending WHERE kind=? AND identity=?",
                    _candidate_blobs(candidate),
                ).fetchone()
                is not None
                for candidate in affected
            )
            groups: dict[Candidate, bytes] = {}
            if len(affected) + pending - already > _PROJECT_CANDIDATES:
                groups = {
                    candidate: graph.grouping(candidate) for candidate in affected
                }
            order = sorted(
                {**queued, **groups}.items()
                if groups
                else {**queued, **dict.fromkeys(affected, _NO_GROUP)}.items(),
                key=lambda item: (item[1], _candidate_blobs(item[0])),
            )
            selected = {candidate for candidate, _ in order[:_PROJECT_CANDIDATES]}
        rendered = project(set(selected)) if selected else {}

        def write(db: sqlite3.Connection) -> None:
            _write_witnesses(db, changes)
            if marks is not None:
                _write_marks(db, *marks)
            _delete_facts(db, affected | selected)
            db.executemany(
                "INSERT INTO pending VALUES(?,?,?) ON CONFLICT(kind,identity) "
                "DO UPDATE SET grouping=excluded.grouping",
                [
                    (*_candidate_blobs(candidate), groups.get(candidate, _NO_GROUP))
                    for candidate in affected - selected
                ],
            )
            db.executemany(
                "DELETE FROM pending WHERE kind=? AND identity=?",
                [_candidate_blobs(candidate) for candidate in selected],
            )
            _insert_facts(db, rendered)

        self._publish(version, write)
        swept, cursor = cursors
        with self._lock:
            if check is not None:
                if self._check is check:
                    self._check = None
                    self._checked = max(self._checked, check.generation)
                self._cursor, self._facts_after = _START, None
                self._owed = 0
            elif self._version == version + 1 and (
                swept is None or self._cursor == swept
            ):
                self._cursor = cursor
        return self._status(borrower, True, version + 1)

    def page(
        self,
        version: Version,
        *,
        search: str | None,
        event_type: str,
        occurred_after: int,
        page: int,
        page_size: int,
    ) -> tuple[list[ReadableActivityEvent], int, int, int] | None:
        """Read one page at ``version``: events, total, page and page count.

        None when another publication has replaced ``version`` or the file
        failed; each event is checked against its SHA-256 before it is served.
        """
        source = " FROM facts_order o"
        where = " WHERE o.occurred_at>=?"
        parameters: list[object] = [occurred_after]
        if event_type != "all":
            where += " AND o.event_type=?"
            parameters.append(event_type)
        if search is None:
            source += " INDEXED BY facts_order_unsearched"
        else:
            # A UTF-8 byte substring is a code point substring, lone
            # surrogates included, so this is Python's ``in`` on the text.
            where += " AND instr(o.search,?)>0"
            parameters.append(_blob(search))
        try:
            with self._held() as db:
                if (self._incarnation, self._version) != version:
                    return None
                # The page and its count are of one snapshot, whatever another
                # process writes; `_held` ends the read.
                db.execute("BEGIN")

                def read(page: int) -> list[tuple[object, ...]]:
                    # The page's rows are chosen first, so a document is read
                    # only for a row that is served, and the whole of that row
                    # is checked.
                    return db.execute(
                        "SELECT " + _FACT_COLUMNS + ",p.kind,p.identity FROM ("
                        "SELECT o.occurred_at,o.event_id,o.kind,o.identity"
                        + source
                        + where
                        + _ORDER
                        + " LIMIT ? OFFSET ?) p"
                        + _PAGE_JOIN
                        + _ORDER.replace("o.", "p."),
                        (*parameters, page_size, (page - 1) * page_size),
                    ).fetchall()

                def count(beyond: str = "", *last: object) -> int:
                    (found,) = db.execute(
                        "SELECT count(*)" + source + where + beyond,
                        (*parameters, *last),
                    ).fetchone()
                    return cast(int, found)

                # A search's count goes on from the last row of a full page, so
                # the two together read each row once. A count that searches
                # for nothing reads only the index and is taken whole, as is
                # one for a page past the last, which is then read again.
                rows = read(page)
                if search is not None and len(rows) == page_size:
                    occurred_at, event_id, _, kind, identity = rows[-1][3:]
                    total = page * page_size + count(
                        " AND (o.occurred_at,o.event_id)<=(?,?) AND NOT ("
                        "o.occurred_at=? AND o.event_id=? "
                        "AND (o.kind,o.identity)<=(?,?))",
                        *(occurred_at, event_id) * 2,
                        kind,
                        identity,
                    )
                elif len(rows) < page_size and (rows or page == 1):
                    total = (page - 1) * page_size + len(rows)
                else:
                    total = count()
                page_count = max(1, (total + page_size - 1) // page_size)
                if page > page_count:
                    page = page_count
                    rows = read(page) if total else []
                if len(rows) != max(0, min(page_size, total - (page - 1) * page_size)):
                    raise sqlite3.DatabaseError("activity fact is missing")
                events = [_stored_fact(row[:6]).event for row in rows]
        except _Unavailable:
            return None
        return events, total, page, page_count

    def contents(self) -> _Contents | None:
        """Read the whole file for comparison; None when it is not open."""
        try:
            with self._held() as db:
                witnesses: dict[str, dict[Key, _Witness]] = {
                    table: {} for table in _TABLES
                }
                for source, key in db.execute(
                    "SELECT source,key FROM witnesses"
                ).fetchall():
                    witness = _stored_witness(db, (source, key))
                    assert witness is not None
                    witnesses.setdefault(source, {})[(source, key)] = witness
                ordered = tuple(
                    (
                        (_text(row[0]), _text(row[1])),
                        _stored_fact(row[2:]),
                    )
                    for row in db.execute(
                        "SELECT o.kind,o.identity,"
                        + _FACT_COLUMNS
                        + _FACT_JOIN
                        + _ORDER
                    ).fetchall()
                )
                return _Contents(
                    witnesses,
                    dict(ordered),
                    tuple(fact for _, fact in ordered),
                    _read_marks(db, "marks"),
                    _read_marks(db, "change_marks"),
                    frozenset(
                        (_text(kind), _text(identity))
                        for kind, identity in db.execute(
                            "SELECT kind,identity FROM pending"
                        )
                    ),
                    (self._incarnation, self._version),
                )
        except _Unavailable:
            return None
