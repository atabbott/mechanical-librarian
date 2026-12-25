"""Aggregate-only replay of #2252's offer rules over a retained store.

A workbench instrument, deliberately not part of the installed product: a
maintainer runs it by hand from a checkout of the build #2252 landed in
(derived version ``REPLAYED_DERIVED_VERSION``; any other build refuses),
offline, against a COPY of an ``application.sqlite3`` that main left just
before it (``PREDECESSOR_DERIVED_VERSION``, with no ``offer_rule`` in the
field facts). It never
writes to the file it is given: it reads it through a read-only connection
into a temporary copy, works on that copy and deletes it. It prints one
``offer-rule-replay-v1`` JSON document to stdout.

Attention before is the store's persisted attention facts as main left them.
The replay first proves they are main's own derivation: it refreshes every
current package through the attention trigger the store holds, and refuses
unless nothing changes. That trigger is main's: before anything is read, every
object #2252 changes must hold main's SQL by its pinned digest, and no other
object may differ from this build's. It then gives the copy
this build's derived state with the product's own code: every object whose
SQL differs from this build's is replaced by this build's (only the field
facts table may be a changed table, and no object may be added or removed),
each case's field facts are derived again by
``schema.refresh_offered_field_facts``, and every current package's attention
is refreshed through this build's trigger, as ``_create_attention_facts``
does. The copy must then pass this build's own open-time schema and content
validation (``schema._validate_schema_against``), so Attention after is
exactly what this build derives from the same rows. No predicate is
re-derived here: which rule a field has is the stored ``offer_rule``, and
what keeps a rule's field asking is read through the ``review_sql``
fragments the attention facts compose.

The counts are on the stored basis, as ``cold_start_report``'s
``attention_stored_basis``: a cover field whose case has a current cover
consideration is decided per request under the live cover authority, so it
is counted as its stored fact says and its count is reported apart. No rule
reads a cover. A field is one work's destination and a work one current
package, whichever of its report rows a fact names.

The output is aggregate-only by construction: every string in it is a key
written in this file, an offer rule code, a medium, a destination or a
keeping reason, and every other value a count or the store's ledger format
and derived versions; anything else raises before a byte is written. No
title, identifier, path, connection, library or provider name is emitted.

Usage:
    uv run python scripts/offer_rule_replay.py \
        --database /copy/application.sqlite3 [--scratch DIRECTORY]

``--scratch`` names where the temporary copy is made (the system's temporary
directory by default); the copy is as large as the store.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Final, TextIO
from urllib.parse import quote

from mechanical_librarian.adapters.persistence import regeneration, review_sql, schema
from mechanical_librarian.domain.metadata_report import TargetDestination
from mechanical_librarian.domain.offer_without_asking import OFFER_RULES
from mechanical_librarian.domain.proposal_set import MEDIA_KINDS

REPLAY_SCHEMA: Final = "offer-rule-replay-v1"
# The one upgrade this replays: #2252 took the derived partition from the
# first version to the second. Only a build at the second runs it; a later
# build is refused, because its derived state also holds what later changes
# added and its counts would not be #2252's.
PREDECESSOR_DERIVED_VERSION: Final = 21
REPLAYED_DERIVED_VERSION: Final = 22
# The one table #2252 changes; every other changed object is a trigger.
_CHANGED_TABLE: Final = "review_case_field_facts"
# Main's SQL, by sha256, for each object #2252 changes, at the predecessor
# derived version. A store whose objects differ from this build's anywhere
# else, or whose changed objects are not main's, is refused before its
# Attention is read. Recompute when PREDECESSOR_DERIVED_VERSION moves.
PREDECESSOR_OBJECTS: Final[Mapping[tuple[str, str], str]] = {
    ("table", "review_case_field_facts"): (
        "17577f4982f74785e48da894f67f60c588c89fe004638aeacb41352a4de475eb"
    ),
    ("trigger", "review_attention_refresh_apply"): (
        "ccdab89642e1dd857bd0a325c1a3039430ba452edc07fa1e02bc7da4b7a14b99"
    ),
    ("trigger", "review_case_field_facts_refresh_attention_update"): (
        "465276b009f9014fe82e29d7f66bf68266a65543249df043fb887aec204fdd03"
    ),
    ("trigger", "review_cases_project_field_facts"): (
        "7840badff46dc3591f684f3bd3fd87858dc833e447c5fd3a791726e8108ad378"
    ),
    ("trigger", "shadow_outcome_field_facts_refresh_attention_update"): (
        "b25ce39e142f0094967bd50417acccbcc6b0b0e8cbd9b3e00fae51d7172c97d2"
    ),
}
# What keeps a rule's field in Attention, as the attention reason reads it.
KEPT_BY: Final = (
    "policy_ask",
    "safety_pause",
    "abstention_voids_rule",
    "record",
    "combination_review",
    "other",
)
# Every key this file writes; with the closed vocabularies, the only strings
# the document may hold.
_KEYS: Final = frozenset(
    {
        "schema",
        "store",
        "ledger_format_version",
        "derived_version_before",
        "derived_version_after",
        "attention",
        "before",
        "after",
        "fields",
        "works",
        "cover_fields_on_live_authority",
        "leaving",
        "works_whose_last_asking_field_left",
        "by_rule",
        "by_medium",
        "without_rule",
        "by_destination",
        "newly_asking",
        "rule_fields",
        "rule_fields_still_asking",
        "kept_by",
        "unknown",
    }
)
_VOCABULARY: Final = (
    _KEYS
    | {REPLAY_SCHEMA}
    | set(OFFER_RULES)
    | set(MEDIA_KINDS)
    | {destination.value for destination in TargetDestination}
    | set(KEPT_BY)
)
_MEDIUM_SQL: Final = (
    "json_extract(json_extract(rc.document,'$.proposal_document'),'$.media_kind')"
)
_ATTENTION_COLUMNS: Final = (
    "connection_name,library_name,item_id,report_id,destination,"
    "cover_consideration_id,cover_policy_reference,cover_refresh_admits"
)
_REFRESH_EVERY_PACKAGE: Final = (
    "INSERT INTO review_attention_refresh(connection_name,library_name,item_id,"
    "destination) SELECT connection_name,library_name,item_id,NULL "
    "FROM current_review_packages"
)

Field = tuple[str, str, str, str]
Work = tuple[str, str, str]


class Refusal(Exception):
    """The replay stops with a closed message and writes nothing."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def copy_store(source: Path, destination: Path) -> None:
    """Copy the store through a read-only connection, so the file given is
    never written."""
    absolute = quote(os.fsencode(source.absolute()), safe="/")
    try:
        reader = sqlite3.connect(f"file:{absolute}?mode=ro", uri=True)
    except sqlite3.Error:
        raise Refusal("database unreadable") from None
    try:
        writer = sqlite3.connect(destination)
        try:
            reader.backup(writer)
        finally:
            writer.close()
    except sqlite3.Error:
        raise Refusal("database unreadable") from None
    finally:
        reader.close()


def admit(connection: sqlite3.Connection) -> int:
    """The store's ledger format, once it is a store main left before #2252."""
    names = {name for (name,) in connection.execute("SELECT name FROM sqlite_master")}
    if "ledger_meta" not in names:
        raise Refusal("no ledger record: the store predates ledger_meta")
    rows = connection.execute(
        "SELECT ledger_format_version,derived_version FROM ledger_meta"
    ).fetchall()
    if len(rows) != 1:
        raise Refusal("no ledger record: ledger_meta is not one row")
    ledger_format, derived = rows[0]
    # The stored values are never echoed: a refusal names only what it expected.
    if type(ledger_format) is not int or ledger_format != schema.LEDGER_FORMAT_VERSION:
        raise Refusal(f"ledger format is not {schema.LEDGER_FORMAT_VERSION}")
    if type(derived) is not int or derived != PREDECESSOR_DERIVED_VERSION:
        raise Refusal(f"derived version is not {PREDECESSOR_DERIVED_VERSION}")
    columns = {
        row[1] for row in connection.execute(f"PRAGMA table_info({_CHANGED_TABLE})")
    }
    if "offer_rule" in columns:
        raise Refusal("the field facts already state an offer rule")
    return int(ledger_format)


def attention_rows(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    return sorted(
        connection.execute(f"SELECT {_ATTENTION_COLUMNS} FROM review_attention_facts"),
        key=repr,
    )


def require_main_objects(connection: sqlite3.Connection) -> None:
    """Every object this build changes holds main's SQL, and no other differs."""
    stored = {
        (kind, name): sql
        for kind, name, sql in connection.execute(
            "SELECT type,name,sql FROM sqlite_master"
        )
    }
    expected = {
        (kind, name): sql for kind, name, sql in schema._expected_schema_objects()
    }
    differing = {
        key
        for key in stored.keys() | expected.keys()
        if stored.get(key) != expected.get(key)
    }
    if differing != set(PREDECESSOR_OBJECTS) or any(
        type(stored[key]) is not str
        or hashlib.sha256(stored[key].encode()).hexdigest() != digest
        for key, digest in PREDECESSOR_OBJECTS.items()
    ):
        raise Refusal("the store's objects are not main's before #2252")


def require_own_derivation(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    """The stored attention facts, once refreshing every package through the
    store's trigger, which ``require_main_objects`` showed is main's SQL,
    changes none of them."""
    stored = attention_rows(connection)
    connection.execute(_REFRESH_EVERY_PACKAGE)
    if attention_rows(connection) != stored:
        raise Refusal("the stored attention facts are not the store's own derivation")
    return stored


def apply_this_build(connection: sqlite3.Connection) -> None:
    """Give the copy this build's derived state with the product's own code."""
    stored = set(
        connection.execute("SELECT type,name,sql FROM sqlite_master").fetchall()
    )
    expected = set(schema._expected_schema_objects())
    stale = {(kind, name) for kind, name, _ in stored - expected}
    fresh = {(kind, name) for kind, name, _ in expected - stored}
    if stale != fresh:
        raise Refusal("the store's objects differ from this build's by more than SQL")
    tables = {name for kind, name in stale if kind == "table"}
    if tables - {_CHANGED_TABLE} or {
        kind for kind, _ in stale if kind not in {"table", "trigger"}
    }:
        raise Refusal("the store's objects differ from this build's beyond #2252")
    for kind, name in sorted(stale):
        if kind == "trigger":
            connection.execute(f'DROP TRIGGER "{name}"')
    if tables:
        connection.execute(f"DROP TABLE {_CHANGED_TABLE}")
    present = set(
        connection.execute("SELECT type,name,sql FROM sqlite_master").fetchall()
    )
    build = schema.build_partition()
    # This build's objects in creation order; an autoindex has no SQL.
    missing = [
        (kind, sql)
        for kind, name, _, sql in (*build.ledger_objects, *build.derived_objects)
        if sql is not None and (kind, name, sql) not in present
    ]
    for kind, sql in missing:
        if kind == "table":
            connection.execute(sql)
    for (case,) in connection.execute(
        "SELECT review_case_id FROM review_cases ORDER BY review_case_id"
    ).fetchall():
        schema.refresh_offered_field_facts(connection, case)
    for created in ("index", "view", "trigger"):
        for kind, sql in missing:
            if kind == created:
                connection.execute(sql)
    connection.execute(_REFRESH_EVERY_PACKAGE)
    try:
        schema._validate_schema_against(connection, schema._expected_schema_objects())
    except Exception:
        raise Refusal("the replayed copy fails this build's validation") from None


def _fields(rows: Iterable[tuple[object, ...]]) -> set[Field]:
    return {(str(row[0]), str(row[1]), str(row[2]), str(row[4])) for row in rows}


def _live_covers(rows: Iterable[tuple[object, ...]]) -> int:
    return len(_fields(row for row in rows if row[5] is not None))


def _works(fields: Iterable[Field]) -> set[Work]:
    return {field[:3] for field in fields}


def field_rules(
    connection: sqlite3.Connection,
) -> dict[Field, tuple[str | None, str]]:
    """Each current package's field: its stored offer rule and its medium."""
    return {
        (str(row[0]), str(row[1]), str(row[2]), str(row[3])): (row[4], str(row[5]))
        for row in connection.execute(
            "SELECT c.connection_name,c.library_name,c.item_id,result.destination,"
            "result.offer_rule," + _MEDIUM_SQL + " FROM current_review_packages c "
            "JOIN review_cases rc ON rc.review_case_id=c.review_case_id "
            "JOIN review_case_field_facts result "
            "ON result.review_case_id=rc.review_case_id"
        )
    }


def _attention_from_sql() -> str:
    """The FROM of the attention facts' source, taken from the product's own
    statement so the keeping reasons read the rows it reads."""
    source = review_sql._ATTENTION_FACT_SOURCE_SQL
    start = source.index(" FROM current_review_packages c ")
    end = source.index(
        "JOIN review_case_field_facts result "
        "ON result.review_case_id=rc.review_case_id WHERE "
    )
    return source[start:end] + (
        "JOIN review_case_field_facts result ON result.review_case_id=rc.review_case_id"
    )


def _keeping_sql() -> str:
    reasons = {
        "policy_ask": review_sql._POLICY_ASK_ATTENTION_SQL,
        "safety_pause": review_sql._AUTOMATIC_SAFETY_ATTENTION_SQL,
        "abstention_voids_rule": review_sql._OFFER_RULE_VOIDED_SQL,
        "record": "("
        + review_sql._PIN_CHANGED_SQL
        + " OR "
        + review_sql._record_asks_sql()
        + " OR "
        + review_sql._WITHDRAWN_ASKS_SQL
        + ")",
        "combination_review": review_sql._REVIEW_MANUAL_BIBLIOGRAPHIC_SQL,
    }
    columns = ",".join(
        "MAX(CASE WHEN " + review_sql._browse_scalar_sql(sql) + " THEN 1 ELSE 0 END)"
        for sql in reasons.values()
    )
    return (
        "SELECT result.offer_rule," + columns + _attention_from_sql() + " "
        "WHERE result.offer_rule IS NOT NULL AND EXISTS (SELECT 1 "
        "FROM review_attention_facts f WHERE f.connection_name=c.connection_name "
        "AND f.library_name=c.library_name AND f.item_id=c.item_id "
        "AND f.destination=result.destination) "
        "GROUP BY c.connection_name,c.library_name,c.item_id,result.destination"
    )


def still_asking(connection: sqlite3.Connection) -> dict[str, object]:
    """Rule fields still in Attention, by what keeps them (non-exclusive)."""
    by_rule: dict[str, Counter[str]] = defaultdict(Counter)
    fields: Counter[str] = Counter()
    total: Counter[str] = Counter()
    for row in connection.execute(_keeping_sql()):
        rule = str(row[0])
        fields[rule] += 1
        kept = [name for name, flag in zip(KEPT_BY[:-1], row[1:], strict=True) if flag]
        for name in kept or ["other"]:
            by_rule[rule][name] += 1
            total[name] += 1
    return {
        "fields": sum(fields.values()),
        "kept_by": _ordered(total, KEPT_BY),
        "by_rule": {
            rule: {"fields": fields[rule], "kept_by": _ordered(by_rule[rule], KEPT_BY)}
            for rule in sorted(fields)
        },
    }


def _ordered(counts: Mapping[str, int], names: Iterable[str]) -> dict[str, int]:
    return {name: counts[name] for name in names if counts.get(name)}


def leaving(
    before: set[Field],
    after: set[Field],
    rules: Mapping[Field, tuple[str | None, str]],
) -> dict[str, object]:
    """Fields and works leaving Attention, by rule and medium."""
    left = before - after
    fields: dict[str, Counter[str]] = defaultdict(Counter)
    works: dict[str, dict[str, set[Work]]] = defaultdict(lambda: defaultdict(set))
    without: Counter[str] = Counter()
    for field in left:
        rule, medium = rules.get(field, (None, "unknown"))
        if rule is None:
            without[field[3]] += 1
            continue
        fields[rule][medium] += 1
        works[rule][medium].add(field[:3])
    by_rule = {
        rule: {
            "fields": sum(fields[rule].values()),
            "works": len(set().union(*works[rule].values())),
            "by_medium": {
                medium: {
                    "fields": fields[rule][medium],
                    "works": len(works[rule][medium]),
                }
                for medium in sorted(fields[rule])
            },
        }
        for rule in sorted(fields)
    }
    return {
        "fields": len(left),
        "works": len(_works(left)),
        "works_whose_last_asking_field_left": len(_works(before) - _works(after)),
        "by_rule": by_rule,
        "without_rule": {
            "fields": sum(without.values()),
            "by_destination": dict(sorted(without.items())),
        },
    }


def rule_fields(rules: Mapping[Field, tuple[str | None, str]]) -> dict[str, object]:
    """Every current field a rule names, asking or not, by rule and medium."""
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for rule, medium in rules.values():
        if rule is not None:
            counts[rule][medium] += 1
    return {
        rule: {
            "fields": sum(counts[rule].values()),
            "by_medium": dict(sorted(counts[rule].items())),
        }
        for rule in sorted(counts)
    }


def replay(connection: sqlite3.Connection) -> dict[str, object]:
    """Replay #2252 on a copy, in one transaction rolled back at the end."""
    regeneration._prepare(connection)
    ledger_format = admit(connection)
    require_main_objects(connection)
    connection.execute("BEGIN")
    try:
        before_rows = require_own_derivation(connection)
        apply_this_build(connection)
        after_rows = attention_rows(connection)
        before, after = _fields(before_rows), _fields(after_rows)
        rules = field_rules(connection)
        newly = after - before
        document: dict[str, object] = {
            "schema": REPLAY_SCHEMA,
            "store": {
                "ledger_format_version": ledger_format,
                "derived_version_before": PREDECESSOR_DERIVED_VERSION,
                "derived_version_after": REPLAYED_DERIVED_VERSION,
            },
            "attention": {
                "before": {"fields": len(before), "works": len(_works(before))},
                "after": {"fields": len(after), "works": len(_works(after))},
                "cover_fields_on_live_authority": {
                    "before": _live_covers(before_rows),
                    "after": _live_covers(after_rows),
                },
            },
            "leaving": leaving(before, after, rules),
            "newly_asking": {
                "fields": len(newly),
                "works": len(_works(newly)),
                "by_destination": dict(sorted(Counter(f[3] for f in newly).items())),
            },
            "rule_fields": rule_fields(rules),
            "rule_fields_still_asking": still_asking(connection),
        }
    finally:
        connection.rollback()
    require_aggregate(document)
    return document


def require_aggregate(value: object) -> None:
    """Raise unless every string is in the closed vocabulary and every other
    leaf a count."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key not in _VOCABULARY:
                raise Refusal("output holds a string outside the vocabulary")
            require_aggregate(item)
    elif isinstance(value, str):
        if value not in _VOCABULARY:
            raise Refusal("output holds a string outside the vocabulary")
    elif type(value) is not int or value < 0:
        raise Refusal("output holds a value that is not a count")


def run(database: Path, scratch: Path | None) -> dict[str, object]:
    if schema.DERIVED_VERSION != REPLAYED_DERIVED_VERSION:
        raise Refusal(
            f"this build is not derived version {REPLAYED_DERIVED_VERSION}; "
            "run the replay from the build #2252 landed in"
        )
    if not database.is_file():
        raise Refusal("database unreadable")
    with tempfile.TemporaryDirectory(dir=scratch) as directory:
        copy = Path(directory) / "replay.sqlite3"
        copy_store(database, copy)
        connection = sqlite3.connect(copy, isolation_level=None)
        try:
            return replay(connection)
        finally:
            connection.close()


def main(
    argv: list[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--scratch", type=Path)
    arguments = parser.parse_args(argv)
    output = sys.stdout if stdout is None else stdout
    errors = sys.stderr if stderr is None else stderr
    try:
        document = run(arguments.database, arguments.scratch)
    except Refusal as refusal:
        errors.write(f"offer-rule-replay: {refusal.message}\n")
        return 2
    except Exception:  # A surprising store: no traceback, no value.
        errors.write("offer-rule-replay: replay failed\n")
        return 2
    output.write(json.dumps(document, indent=1, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
