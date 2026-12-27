"""Pending field-effect documents and counts reach effects by index (#1204).

A decision is pending while no live effect names it as its own authority or as
its subtitle companion's. Those statements once asked that with one OR, which
no index serves, so every pending candidate scanned every effect. The oracle
here runs the statements exactly as they were, recovered from the traced
current statements by restoring the original predicate, against the current
ones over the same store.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import (
    field_effect_activity,
    field_effects,
    metadata_policy,
)
from mechanical_librarian.adapters.persistence.field_effect_activity import (
    _ACTIVE_GENERATION_DESCRIPTION_SQL,
    _AUTOMATIC_POSTURE_SQL,
    _AUTOMATIC_UNANSWERED_SQL,
    _CARRIED_DESCRIPTION_PUBLISHED_SQL,
    _CARRIED_PUBLISHED_SQL,
    _COVER_UNANSWERED_SQL,
    _DESCRIPTION_NOT_SETTLED_SQL,
    _DESCRIPTION_UNANSWERED_SQL,
    _FIELD_EFFECT_HOLDS_DECISION_SQL,
    _PLAN_CONFIGURED_SQL,
    _RECORD_NAMES_AUTHORED_SQL,
    _RECORD_NAMES_HUMAN_SQL,
    _RECORDED_ONLY_EXCLUDED_SQL,
    _WAITING_STAMP_APPENDED,
    _WAITING_STAMP_ROWS,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import next_ordinal
from mechanical_librarian.adapters.persistence.review_sql import (
    _active_generation_automatic_sql,
    _episode_decision_sql,
)
from mechanical_librarian.adapters.persistence.schema import (
    _FIELD_EFFECT_COMPANION_DECISION_SQL,
    _FIELD_EFFECT_READY_STATES_SQL,
    _FIELD_EFFECT_WAITING_STATES_SQL,
    _FIELD_EFFECTS_COMPANION_DECISION_INDEX_SQL,
    _FIELD_EFFECTS_DECISION_INDEX_SQL,
)
from mechanical_librarian.domain.description_advice import DescriptionAdviceBinding
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.pending_case_reads import assert_case_reads_partition
from tests.unit.test_review_read_indexes import (
    _plan,
    _representative_database,
    _traced_selects,
)

_COMPANION_PATH = "'$.plan.subtitle_companion.authority.decision_id'"
# The predicate as it stood before #1204, byte for byte.
_ORIGINAL_PREDICATE = (
    "NOT EXISTS (SELECT 1 FROM field_effects effect "
    "WHERE (effect.decision_id=pending.decision_id OR json_extract(effect.document,"
    + _COMPANION_PATH
    + ")=pending.decision_id) AND "
    "effect.state NOT IN ('superseded','abandoned')) "
)
# The two indexed arms that replace it in both statements.
_CURRENT_PREDICATE = (
    "NOT EXISTS (SELECT 1 FROM field_effects WHERE decision_id=pending.decision_id "
    "AND "
    + _FIELD_EFFECT_HOLDS_DECISION_SQL
    + ") AND NOT EXISTS (SELECT 1 FROM field_effects WHERE "
    + _FIELD_EFFECT_COMPANION_DECISION_SQL
    + "=pending.decision_id AND "
    + _FIELD_EFFECT_HOLDS_DECISION_SQL
    + ") "
)
# #1402 later released a decision whose effect only a lost connection staled,
# so the original the oracle runs carries that release as the current does.
_HELD_1204 = "state NOT IN ('superseded','abandoned')"
_ORIGINAL_RELEASED = _ORIGINAL_PREDICATE.replace(
    "effect." + _HELD_1204,
    "effect." + _HELD_1204 + " AND NOT (effect.state='stale' AND "
    "json_extract(effect.document,'$.failure')='connection')",
)
_DECISION_ARM = (
    "SEARCH field_effects USING INDEX field_effects_decision (decision_id=?)"
)
_REPLANS = itertools.count()
_COMPANION_ARM = (
    "SEARCH field_effects USING INDEX field_effects_companion_decision (<expr>=?)"
)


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


def _calls(
    repository: SQLiteMetadataReportRepository,
) -> dict[str, Callable[[], object]]:
    return {
        "documents": lambda: repository.pending_field_effect_decision_documents(100),
        "cursor": lambda: repository.pending_field_effect_decision_documents(
            3, (0, "automatic_decision_8")
        ),
        "counts": lambda: repository.pending_field_effect_decision_counts(),
        "plan": lambda: repository.pending_field_effect_plan_entries(2, 60, ("books",)),
    }


def _statements(connection: sqlite3.Connection) -> dict[str, str]:
    repository = SQLiteMetadataReportRepository(connection)
    statements = {}
    for name, call in _calls(repository).items():
        (statement,) = (
            traced
            for traced in _traced_selects(connection, call)
            if "field_effects" in traced
        )
        statements[name] = _before_2822(statement) if name == "cursor" else statement
    return statements


def _before_2822(statement: str) -> str:
    """The page read after a key, from the read of its following keys (#2822).

    A read inside an open transaction is the page read itself."""
    if "pending.arm" not in statement:
        return statement
    for now, then in (
        (
            "SELECT pending.occurred_at,pending.decision_id,pending.arm,"
            "typeof(pending.document) FROM (",
            "SELECT pending.document FROM (",
        ),
        *((f",{arm} arm FROM ", " FROM ") for arm in range(5)),
        ("LIMIT 10000", "LIMIT 3"),
    ):
        assert statement.count(now) == 1, now
        statement = statement.replace(now, then)
    return statement


def _original(statement: str) -> str:
    assert statement.count(_CURRENT_PREDICATE) == 1
    return statement.replace(_CURRENT_PREDICATE, _ORIGINAL_RELEASED)


def _record(connection: sqlite3.Connection, decision_id: str) -> None:
    """Make an owner decision this module inserts the record's answer for a
    field of its own, so it plans as any owner answer the record names
    (ADR-0108). A cover answer names a selection, which this store lacks, so
    its row goes in with foreign keys off; no read here follows the name."""
    connection.commit()
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute(
        "INSERT INTO owner_field_answers(connection_name,library_name,item_id,"
        "destination,source,answer_id,ordinal,outcome,value_document,recorded_at,"
        "review_case_id,episode,carry_eligible,cover_selection_id) "
        "SELECT connection_name,library_name,decision_id,destination,'human',"
        "decision_id,ordinal,outcome,'null',occurred_at,review_case_id,0,1,"
        "CASE destination WHEN 'cover' THEN 'cover_selection_' || decision_id END "
        "FROM human_decisions WHERE decision_id=?",
        (decision_id,),
    )
    connection.commit()
    connection.execute("PRAGMA foreign_keys=ON")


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


def _landed(connection: sqlite3.Connection, label: str) -> None:
    """Append the event that took the effect `label` to verified: the write
    lands when it is appended (#1523)."""
    connection.execute(
        "INSERT INTO field_effect_events(event_id,plan_id,sequence,kind,occurred_at,"
        "document) VALUES(?,?,1,'verified',1,'{}')",
        ("effect_event_" + _digest("landed-" + label), "effect_plan_" + _digest(label)),
    )


def _companion(decision_id: object) -> str:
    return json.dumps(
        {"plan": {"subtitle_companion": {"authority": {"decision_id": decision_id}}}}
    )


# #1204's indexes. The originals run without them, so they answer, and order
# their answers, as they did before.
_INDEXES_1204 = (
    "field_effects_decision",
    "field_effects_companion_decision",
    "field_effects_ready",
    "field_effects_waiting",
    "field_effects_target",
    "owner_authored_descriptions_case",
    "automatic_description_decisions_case",
)


def _before_1204(
    connection: sqlite3.Connection, queries: list[tuple[str, tuple[object, ...]]]
) -> list[list[Any]]:
    connection.execute("SAVEPOINT before_1204")
    try:
        for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name IN "
            + str(_INDEXES_1204)
        ).fetchall():
            connection.execute(f"DROP INDEX {name}")
        return [connection.execute(sql, values).fetchall() for sql, values in queries]
    finally:
        connection.execute("ROLLBACK TO before_1204")
        connection.execute("RELEASE before_1204")


def _assert_oracle(connection: sqlite3.Connection) -> None:
    statements = _statements(connection)
    originals = _before_1204(
        connection, [(_original(statement), ()) for statement in statements.values()]
    )
    for (name, statement), original in zip(statements.items(), originals, strict=True):
        assert connection.execute(statement).fetchall() == original, name


def test_original_predicate_is_restored_byte_for_byte(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    connection, _ = store
    for statement in _statements(connection).values():
        restored = _original(statement)
        assert "OR json_extract(effect.document," + _COMPANION_PATH in restored
        assert _FIELD_EFFECT_COMPANION_DECISION_SQL not in restored


def test_current_statements_equal_the_original_across_effect_shapes(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    connection, pending = store
    repository = SQLiteMetadataReportRepository(connection)
    assert len(pending) >= 8
    before = repository.pending_field_effect_decision_counts()
    assert sum(int(str(row["count"])) for row in before) >= len(pending)
    _assert_oracle(connection)
    assert_case_reads_partition(repository)

    # Effect naming a decision as its own authority, no companion.
    _effect(connection, "own", pending[0], json.dumps({"plan": {}}))
    # A terminal effect leaves its decision pending in either arm.
    _effect(connection, "terminal", pending[1], _companion(pending[2]), "superseded")
    # Companion authority names a different, otherwise effect-free decision.
    _effect(connection, "companion", "human_decision_absent", _companion(pending[3]))
    # Both arms match one row: the companion names the effect's own decision.
    _effect(connection, "both", pending[4], _companion(pending[4]))
    # Own authority and companion authority are two different pending decisions.
    _effect(connection, "pair", pending[5], _companion(pending[6]))
    # A connection stale releases its decision in either arm (#1402).
    _effect(
        connection,
        "released",
        pending[1],
        json.dumps({"failure": "connection", **json.loads(_companion(pending[2]))}),
        "stale",
    )
    # A second live effect for a decision already excluded.
    _effect(connection, "repeat", pending[5], _companion(pending[5]), "retryable")
    # Missing paths and companion values that are not text.
    for label, document in {
        "empty": "{}",
        "no-companion": json.dumps({"plan": {"subtitle_companion": None}}),
        "no-authority": json.dumps({"plan": {"subtitle_companion": {}}}),
        "plan-text": json.dumps({"plan": "text"}),
        "array-root": "[1,2]",
        "integer": _companion(5),
        "real": _companion(1.5),
        "true": _companion(True),
        "null": _companion(None),
        "object": _companion({"decision_id": pending[7]}),
        "array": _companion([pending[7]]),
    }.items():
        _effect(connection, label, "human_decision_" + label, document)
    connection.commit()
    _assert_oracle(connection)
    assert_case_reads_partition(repository)

    after = {
        json.loads(document)["decision_id"]
        for document in repository.pending_field_effect_decision_documents(100)
        if "decision_id" in json.loads(document)
    }
    assert pending[1] in after and pending[2] in after and pending[7] in after
    assert not after & {pending[0], pending[3], pending[4], pending[5], pending[6]}
    excluded = sum(int(str(row["count"])) for row in before) - sum(
        int(str(row["count"]))
        for row in repository.pending_field_effect_decision_counts()
    )
    assert excluded == 5


def _counted(repository: SQLiteMetadataReportRepository) -> dict[tuple[str, ...], int]:
    return {
        (
            str(row["connection"]),
            str(row["library"]),
            str(row["origin"]),
            str(row["destination"]),
        ): int(str(row["count"]))
        for row in repository.pending_field_effect_decision_counts()
    }


def _assert_plan_lists_the_counted(repository: SQLiteMetadataReportRepository) -> None:
    counted = _counted(repository)
    entries = repository.pending_field_effect_plan_entries(None, 100_000, ("books",))
    assert Counter(entry[:4] for entry in entries) == counted
    documents = repository.field_effect_plan_documents(
        tuple(entry[4] for entry in entries[:100])
    )
    assert all(
        json.loads(documents[entry[4]])["decision_id"] == entry[4]
        for entry in entries[:100]
    )
    # File order: library, then work, so a work's rows are adjacent.
    works = [entry[5] for entry in entries]
    assert works == sorted(works)
    first = repository.pending_field_effect_plan_entries(1, 100_000, ("books",))
    assert Counter(entry[:4] for entry in first) == dict.fromkeys(counted, 1)
    # Each group keeps its first decisions by id.
    assert all(
        entry[4] == min(row[4] for row in entries if row[:4] == entry[:4])
        for entry in first
    )
    assert (
        repository.pending_field_effect_plan_entries(None, 3, ("books",)) == entries[:3]
    )


def test_plan_entries_list_exactly_the_counted_decisions(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    """The write plan's rows are the counts statement's decisions (#1336)."""
    connection, pending = store
    repository = SQLiteMetadataReportRepository(connection)
    assert {key[2] for key in _counted(repository)} == {"automatic", "human"}
    _assert_plan_lists_the_counted(repository)
    _effect(connection, "own", pending[0], json.dumps({"plan": {}}))
    _effect(connection, "terminal", pending[1], _companion(pending[2]), "superseded")
    _effect(connection, "companion", "human_decision_absent", _companion(pending[3]))
    _effect(
        connection,
        "released",
        pending[4],
        json.dumps({"failure": "connection", **json.loads(_companion(pending[5]))}),
        "stale",
    )
    connection.commit()
    _assert_plan_lists_the_counted(repository)

    # Negative control: without the effect filter the rows list a decision the
    # counts exclude, so the two would disagree.
    statement = (
        _statements(connection)["plan"]
        .replace("WHERE ordinal<=2 ", "WHERE ordinal<=100000 ")
        .replace("LIMIT 60", "LIMIT 100000")
    )
    assert statement.count(_CURRENT_PREDICATE) == 1
    listed = connection.execute(statement).fetchall()
    assert Counter(row[:4] for row in listed) == _counted(repository)
    # The arms' early test drops only what this filter drops, so both go (#2699).
    unfiltered = connection.execute(
        _before_2699(statement).replace(_CURRENT_PREDICATE, "1 ")
    ).fetchall()
    assert Counter(row[:4] for row in unfiltered) != _counted(repository)
    assert pending[0] in {row[4] for row in unfiltered} - {row[4] for row in listed}


@pytest.mark.parametrize(
    ("per_group", "limit"),
    [(0, 1), (101, 1), (True, 1), (None, 0), (None, 100_001), (None, False)],
    ids=["zero", "over", "bool", "no-rows", "over-limit", "bool-limit"],
)
def test_plan_entries_refuse_an_unbounded_read(
    store: tuple[sqlite3.Connection, list[str]], per_group: object, limit: object
) -> None:
    repository = SQLiteMetadataReportRepository(store[0])
    with pytest.raises(FieldEffectError, match="invalid_limit"):
        repository.pending_field_effect_plan_entries(per_group, limit, ())  # type: ignore[arg-type]
    with pytest.raises(FieldEffectError, match="invalid_limit"):
        repository.pending_field_effect_plan_entries(None, 1, ["books"])  # type: ignore[arg-type]
    with pytest.raises(FieldEffectError, match="invalid_limit"):
        repository.field_effect_plan_documents(("x",) * 101)
    assert repository.field_effect_plan_documents(()) == {}


def test_companion_cast_preserves_the_original_comparison_affinity() -> None:
    """The CAST is the conversion a TEXT decision id already applied.

    Comparing a bare json_extract, which has no affinity, with a TEXT-affinity
    decision id applies TEXT affinity to the JSON value; CAST AS TEXT performs
    exactly that conversion and is itself TEXT, so nothing else converts.
    """
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE decisions(decision_id TEXT)")
    connection.execute("CREATE TABLE field_effects(document TEXT)")
    values: list[object] = [5, 1.5, True, False, None, {"a": 1}, [1, 2], "x", "5"]
    texts = ["5", "1.5", "1", "0", '{"a":1}', "[1,2]", "x", "", "null", "true"]
    connection.executemany(
        "INSERT INTO decisions VALUES(?)", [(text,) for text in texts]
    )
    connection.executemany(
        "INSERT INTO field_effects VALUES(?)",
        [(_companion(value),) for value in values] + [("{}",)],
    )
    # Like the statements' pending relation: a compound of TEXT columns.
    pending = (
        "(SELECT decision_id FROM decisions "
        "UNION ALL SELECT decision_id FROM decisions WHERE 0) pending"
    )
    original, current = (
        connection.execute(
            f"SELECT pending.decision_id,count(field_effects.rowid) FROM {pending} "
            f"LEFT JOIN field_effects ON {left}=pending.decision_id "
            "GROUP BY 1 ORDER BY 1"
        ).fetchall()
        for left in (
            "json_extract(field_effects.document," + _COMPANION_PATH + ")",
            _FIELD_EFFECT_COMPANION_DECISION_SQL,
        )
    )
    assert current == original
    # Non-text values matched their text form; JSON null matched nothing.
    assert dict(original) == {
        "": 0,
        "0": 1,
        "1": 1,
        "1.5": 1,
        "5": 2,
        "[1,2]": 1,
        "null": 0,
        "true": 0,
        "x": 1,
        '{"a":1}': 1,
    }
    connection.close()


def _replanned(connection: sqlite3.Connection, statement: str) -> tuple[str, ...]:
    # A cached EXPLAIN of identical text was seen to report the plan from before
    # an index was dropped; a distinct text forces a fresh plan.
    return _plan(connection, f"{statement} -- {next(_REPLANS)}", ())


# Every name these statements give field_effects. A scan, or an index SQLite
# builds for one statement, walks every effect ever recorded.
_EFFECTS = r"(field_effects|effect)\b"


def _scans_effects(plan: tuple[str, ...]) -> bool:
    return any(
        re.match(f"SCAN {_EFFECTS}|SEARCH {_EFFECTS} USING AUTOMATIC", step)
        for step in plan
    )


def test_every_pending_call_shape_reaches_effects_by_index_only(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    connection, _ = store
    statements = _statements(connection)
    assert set(statements) == {"documents", "cursor", "counts", "plan"}
    for name, statement in statements.items():
        plan = _plan(connection, statement, ())
        assert not _scans_effects(plan), name
        assert _DECISION_ARM in plan and _COMPANION_ARM in plan, name
        # The original predicate is the per-candidate scan being removed.
        assert _scans_effects(_plan(connection, _original(statement), ()))


@pytest.mark.parametrize(
    "index_name",
    ["field_effects_decision", "field_effects_companion_decision"],
)
def test_dropping_any_index_restores_the_effect_scan(
    store: tuple[sqlite3.Connection, list[str]], index_name: str
) -> None:
    connection, _ = store
    statements = _statements(connection)
    connection.execute(f"DROP INDEX {index_name}")
    for statement in statements.values():
        assert _scans_effects(_replanned(connection, statement))


def test_a_companion_expression_other_than_the_indexed_one_scans(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    connection, _ = store
    bare = "json_extract(document," + _COMPANION_PATH + ")"
    for statement in _statements(connection).values():
        assert statement.count(_FIELD_EFFECT_COMPANION_DECISION_SQL) == 1
        altered = statement.replace(_FIELD_EFFECT_COMPANION_DECISION_SQL, bare)
        assert _scans_effects(_plan(connection, altered, ()))


def test_malformed_effect_json_is_refused_at_write_and_still_at_read(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    """The companion index evaluates every written document.

    A malformed effect document is now refused when written. A store that
    holds one without the index refuses the pending reads exactly as the
    original statements did.
    """
    connection, _ = store
    with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
        _effect(connection, "malformed", "human_decision_malformed", "{not json")
    connection.rollback()
    connection.execute("DROP INDEX field_effects_companion_decision")
    statements = _statements(connection)
    _effect(connection, "malformed", "human_decision_malformed", "{not json")
    connection.commit()
    repository = SQLiteMetadataReportRepository(connection)
    for name, call in _calls(repository).items():
        with pytest.raises(FieldEffectError, match="persistence"):
            call()
        with pytest.raises(sqlite3.OperationalError, match="malformed JSON"):
            connection.execute(_original(statements[name])).fetchall()


# The other lookups that asked whether a live effect claims a decision by its
# own or its companion's authority, each exactly as it stood before #1204. The
# revocation of a library consent matches consent ids, not decisions, and is
# not among them.
_JSON = "json_extract(document," + _COMPANION_PATH + ")"
_EFFECT_JSON = "json_extract(effect.document," + _COMPANION_PATH + ")"
_RECORDED_AUTHORITY = (
    "SELECT decision_id,ordinal FROM human_decisions earlier WHERE "
    "earlier.review_case_id=? AND earlier.destination=? AND earlier.ordinal<("
    "SELECT ordinal FROM human_decisions WHERE decision_id=?) UNION ALL "
    "SELECT decision_id,-1 FROM automatic_decisions earlier WHERE "
    "earlier.review_case_id=? AND earlier.destination=?"
)
_RECORDED_CASE = (
    "SELECT destination,decision_id FROM automatic_decisions WHERE review_case_id=? "
    + "".join(
        "UNION ALL SELECT 'cover',selection.decision_id FROM current_review_case_lineages "
        f"lineage JOIN {kind}_cover_pointers current ON "
        "current.connection_name=lineage.connection_name AND "
        "current.library_name=lineage.library_name AND current.item_id=lineage.item_id "
        f"JOIN {kind}_cover_selections selection ON selection.selection_id=current.selection_id "
        "WHERE lineage.review_case_id=? "
        for kind in ("owner", "automatic")
    )
    + "UNION ALL "
    "SELECT destination,decision_id FROM human_decisions WHERE review_case_id=?"
)
_ORIGINAL_LOOKUPS = {
    "revoke": "SELECT document,state FROM field_effects WHERE (decision_id=? OR "
    + _JSON
    + "=?) AND state IN ('planned','retryable')",
    "replacement": "SELECT 1 FROM field_effects WHERE (decision_id=? OR "
    + _JSON
    + "=?) AND (state IN ('claimed','applying','reconciling') OR "
    "(state='verified' AND ?)) LIMIT 1",
    "authority": "SELECT effect.document FROM field_effects effect JOIN ("
    + _RECORDED_AUTHORITY
    + ") recorded ON (recorded.decision_id=effect.decision_id OR recorded.decision_id="
    + _EFFECT_JSON
    + ") WHERE effect.state='verified' ORDER BY recorded.ordinal DESC LIMIT 1",
    "override": "SELECT recorded.destination,max(effect.state<>'verified') FROM ("
    + _RECORDED_CASE
    + ") recorded JOIN field_effects effect ON (effect.decision_id=recorded.decision_id "
    "OR "
    + _EFFECT_JSON
    + "=recorded.decision_id) WHERE effect.state IN ('claimed','applying','reconciling') "
    "OR (effect.state='verified' AND recorded.destination='cover') "
    "GROUP BY recorded.destination ORDER BY recorded.destination",
}
_RECORDED_ORDER = "ORDER BY recorded.ordinal DESC LIMIT 1"
# #1523 later read the write that landed last rather than the latest
# decision's, by the event that took it to verified. History no longer asks:
# it reads the write frozen with each decision (#1973).
_LANDED_LAST_ORDER = (
    "ORDER BY (SELECT MAX(landed.rowid) FROM field_effect_events landed "
    "WHERE landed.plan_id=effect.plan_id AND landed.kind='verified') DESC LIMIT 1"
)
_LANDED_LAST = {"authority": _LANDED_LAST_ORDER}


def _original_lookup(name: str) -> str:
    original = _ORIGINAL_LOOKUPS[name]
    if name not in _LANDED_LAST:
        return original
    assert original.count(_RECORDED_ORDER) == 1
    return original.replace(_RECORDED_ORDER, _LANDED_LAST[name])


def _authority_unbound(
    repository: SQLiteMetadataReportRepository, decision: HumanDecision
) -> None:
    with pytest.raises(FieldEffectError, match="authority_binding"):
        repository.field_effect_authority_source(decision)


def _lookups(
    connection: sqlite3.Connection,
) -> tuple[str, dict[str, tuple[str, tuple[object, ...]]]]:
    """Run every lookup through its own code path, before any effect exists.

    Returns the earlier owner decision the lookups ask about, and for each
    lookup its traced current statement and the original's parameters.
    """
    repository = SQLiteMetadataReportRepository(connection)
    earlier_id, document = connection.execute(
        "SELECT decision.decision_id,decision.document FROM human_decisions decision "
        "JOIN human_decision_events event ON event.decision_id=decision.decision_id "
        "ORDER BY decision.ordinal LIMIT 1"
    ).fetchone()
    earlier = HumanDecision.from_json(document)
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(earlier.review_case_id))["case"]
    )
    later = HumanDecision.create(
        case,
        proposal_id=earlier.proposal_id,
        target_fingerprint=earlier.target_fingerprint,
        destination=earlier.destination,
        actor="owner",
        outcome="keep_current",
        selected_value=None,
        idempotency_key="pending-field-effect-lookup-later",
        occurred_at=earlier.occurred_at + 1,
    )
    connection.execute(
        "INSERT INTO field_effect_authorities(decision_id,current,updated_at,document) "
        "VALUES(?,1,0,'{}')",
        (earlier_id,),
    )
    connection.commit()
    case_id, destination = case.review_case_id, later.destination
    repository = SQLiteMetadataReportRepository(connection)
    calls: dict[str, tuple[Callable[[], object], str]] = {
        "revoke": (
            lambda: repository.revoke_field_effect_authority(earlier_id, 1),
            "SELECT document,state FROM field_effects WHERE rowid IN",
        ),
        "replacement": (
            lambda: repository.record_human_decision(later),
            "SELECT 1 FROM field_effects WHERE rowid IN",
        ),
        "authority": (
            # With no write to go back from, the keep binds nothing (#1523);
            # its predecessor lookup has run by then.
            lambda: _authority_unbound(repository, later),
            "SELECT ordinal FROM human_decisions WHERE decision_id=",
        ),
        "override": (
            lambda: repository.read_current_review_case(case_id, 20),
            "SELECT recorded.destination,max(effect.state<>'verified')",
        ),
    }
    traced = {}
    for name, (call, marker) in calls.items():
        traced[name] = {
            statement
            for statement in _traced_selects(connection, call)
            if marker in statement and _FIELD_EFFECT_COMPANION_DECISION_SQL in statement
        }
    parameters: dict[str, tuple[object, ...]] = {
        "revoke": (earlier_id, earlier_id),
        "replacement": (earlier_id, earlier_id, False),
        "authority": (case_id, destination, later.decision_id, case_id, destination),
        "override": (case_id,) * 4,
    }
    lookups = {}
    for name, statements in traced.items():
        (statement,) = statements
        lookups[name] = (statement, parameters[name])
    return earlier_id, lookups


def _assert_lookup_oracle(
    connection: sqlite3.Connection,
    lookups: dict[str, tuple[str, tuple[object, ...]]],
) -> None:
    originals = _before_1204(
        connection,
        [(_original_lookup(name), values) for name, (_, values) in lookups.items()],
    )
    for (name, (statement, _)), original in zip(
        lookups.items(), originals, strict=True
    ):
        assert connection.execute(statement).fetchall() == original, name


def test_remaining_authority_lookups_equal_the_original(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    connection, _ = store
    earlier, lookups = _lookups(connection)
    assert set(lookups) == set(_ORIGINAL_LOOKUPS)
    _assert_lookup_oracle(connection, lookups)
    seen: dict[str, set[object]] = {name: set() for name in lookups}

    def compare() -> None:
        connection.commit()
        _assert_lookup_oracle(connection, lookups)
        for name, (statement, _) in lookups.items():
            seen[name].add(repr(connection.execute(statement).fetchall()))

    # A plan whose row predates every write below, verified only after them.
    _effect(connection, "own-revived", earlier, json.dumps({"plan": {"n": 3}}))
    compare()
    # Own authority, verified: the predecessor lookup finds it.
    _effect(
        connection, "own-verified", earlier, json.dumps({"plan": {"n": 1}}), "verified"
    )
    _landed(connection, "own-verified")
    compare()
    # A later companion claim on the same decision ties on its ordinal; the
    # write that landed later wins.
    _effect(
        connection,
        "companion-verified",
        "human_decision_x",
        _companion(earlier),
        "verified",
    )
    _landed(connection, "companion-verified")
    compare()
    # Another own write landing after both wins over them.
    _effect(
        connection,
        "own-verified-later",
        earlier,
        json.dumps({"plan": {"n": 2}}),
        "verified",
    )
    _landed(connection, "own-verified-later")
    compare()
    # Revived in its old row, it lands last and wins over the later rows.
    connection.execute(
        "UPDATE field_effects SET state='verified' WHERE plan_id=?",
        ("effect_plan_" + _digest("own-revived"),),
    )
    _landed(connection, "own-revived")
    compare()
    for name in _LANDED_LAST:
        assert connection.execute(lookups[name][0]).fetchall() == [
            (json.dumps({"plan": {"n": 3}}),)
        ], name
    # Live states each lookup filters on, by either authority, in either order.
    for state in ("planned", "claimed", "retryable", "applying", "superseded"):
        _effect(
            connection,
            f"companion-{state}",
            "human_decision_y",
            _companion(earlier),
            state,
        )
        _effect(connection, f"own-{state}", earlier, "{}", state)
        compare()
    # Both arms on one row, missing paths and non-text companion values.
    _effect(connection, "both", earlier, _companion(earlier), "planned")
    for label, document in {
        "empty": "{}",
        "no-authority": json.dumps({"plan": {"subtitle_companion": {}}}),
        "plan-text": json.dumps({"plan": "text"}),
        "integer": _companion(5),
        "real": _companion(1.5),
        "true": _companion(True),
        "null": _companion(None),
        "object": _companion({"decision_id": earlier}),
        "array": _companion([earlier]),
    }.items():
        _effect(connection, label, "human_decision_" + label, document, "claimed")
    compare()
    # Every lookup's answer changed at least once, so the oracle compared
    # something other than empty results throughout.
    assert all(len(answers) > 1 for answers in seen.values()), seen


def test_remaining_authority_lookups_reach_effects_by_index_only(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    connection, _ = store
    _, lookups = _lookups(connection)
    for name, (statement, parameters) in lookups.items():
        plan = _plan(connection, statement, ())
        assert not _scans_effects(plan), name
        assert any("INDEX field_effects_decision " in step for step in plan), name
        assert any(
            "INDEX field_effects_companion_decision " in step for step in plan
        ), name
        if name in _LANDED_LAST:
            # When each write landed is read by the events' (plan_id,sequence) key.
            assert any(
                step.startswith("SEARCH landed USING INDEX ") and "(plan_id=?)" in step
                for step in plan
            ), name
            assert not any(step.startswith("SCAN landed") for step in plan), name
        assert _scans_effects(_plan(connection, _original_lookup(name), parameters))
    for index_name, definition in (
        ("field_effects_decision", _FIELD_EFFECTS_DECISION_INDEX_SQL),
        (
            "field_effects_companion_decision",
            _FIELD_EFFECTS_COMPANION_DECISION_INDEX_SQL,
        ),
    ):
        connection.execute(f"DROP INDEX {index_name}")
        for statement, _ in lookups.values():
            assert _scans_effects(_replanned(connection, statement)), index_name
        connection.execute(definition)
    bare = "json_extract(document," + _COMPANION_PATH + ")"
    for statement, _ in lookups.values():
        altered = statement.replace(_FIELD_EFFECT_COMPANION_DECISION_SQL, bare)
        assert _scans_effects(_plan(connection, altered, ()))


# The reads #1204 gave a partial or a target index, unchanged in what they ask:
# each partial index serves only a statement whose state list is its own.
def _effect_steps(plan: tuple[str, ...]) -> list[str]:
    return [step for step in plan if re.match(f"(SCAN|SEARCH) {_EFFECTS}", step)]


def _quietly(call: Callable[[], object]) -> Callable[[], None]:
    # The synthetic documents are not valid operations; only the statement
    # each read issues before decoding one is under test here.
    def run() -> None:
        try:
            call()
        except FieldEffectError:
            pass

    return run


def test_live_and_target_reads_reach_effects_by_their_indexes(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    connection, _ = store
    repository = SQLiteMetadataReportRepository(connection)
    case_id, document = connection.execute(
        "SELECT review_case_id,document FROM review_cases ORDER BY review_case_id LIMIT 1"
    ).fetchone()
    target = ReviewCase.from_json(document).target
    work = (
        str(target["connection"]),
        str(target["library"]),
        str(target["item"]),
        "description",
    )
    changed = {
        "plan": {
            "authority": {"review_case_id": case_id},
            "pre_value": "before",
            "desired_value": "after",
        }
    }
    # Updated times run against insertion order, so an index order and a scan
    # order differ wherever a read's answer depends on order.
    for index, state in enumerate(
        ("planned", "claimed", "retryable", "applying", "reconciling", "verified") * 3
    ):
        _effect(
            connection,
            f"live-{index}",
            "human_decision_live",
            json.dumps(changed),
            state,
            updated_at=100 - index * 7 % 31,
            target=(
                work if index % 4 == 0 else ("primary", "books", f"w{index}", "title")
            ),
        )
    # Several verified changing writes qualify, so the target read's first row
    # is an answer its order decides.
    for label in ("same", "again", "later"):
        changed["plan"]["pre_value"] = "before " + label
        _effect(
            connection,
            label,
            "human_decision_s",
            json.dumps(changed),
            "verified",
            1,
            work,
        )
    connection.commit()
    binding = DescriptionAdviceBinding(
        review_case_id=case_id,
        report_id="report_" + _digest("report"),
        proposal_set_id="proposal_set_" + _digest("proposal-set"),
        target_fingerprint=_digest("fingerprint"),
        policy_generation=1,
        access_revision=1,
        preferences_digest=_digest("preferences"),
    )
    reads = {
        "claim": (
            lambda: repository.next_field_effect_plan_id(None),
            ["SCAN effect USING INDEX field_effects_ready"],
            "field_effects_ready",
        ),
        "alternating claim": (
            lambda: repository.next_field_effect_plan_id("books"),
            ["SCAN effect USING INDEX field_effects_ready"],
            "field_effects_ready",
        ),
        "waiting": (
            _quietly(repository._field_effect_activity._activity_current_waiting),
            ["SCAN effect USING INDEX field_effects_waiting"],
            "field_effects_waiting",
        ),
        "consent counts": (
            lambda: repository.field_effect_consent_summary(),
            ["SCAN effect USING INDEX field_effects_waiting"],
            "field_effects_waiting",
        ),
        "description target": (
            _quietly(lambda: repository._description_advice._target_unchanged(binding)),
            [
                "SEARCH field_effects USING INDEX field_effects_target "
                "(connection_name=? AND library_name=? AND work_id=? AND destination=?)"
            ],
            "field_effects_target",
        ),
    }
    statements = {}
    for name, (call, expected, _) in reads.items():
        (statement,) = (
            traced
            for traced in _traced_selects(connection, call)
            if "FROM field_effects" in traced
            # The consent summary's count of stopped writes is its own read.
            and "effect.state='stale'" not in traced
        )
        statements[name] = statement
        assert _effect_steps(_plan(connection, statement, ())) == expected, name
    # Each answer is the one the read gave before #1204, order included.
    originals = _before_1204(connection, [(sql, ()) for sql in statements.values()])
    for (name, statement), original in zip(statements.items(), originals, strict=True):
        assert original, name
        if name == "description target":
            assert (
                len(connection.execute(statement.replace(" LIMIT 1", "")).fetchall())
                == 3
            )
        assert connection.execute(statement).fetchall() == original, name
    for name, statement in statements.items():
        index_name = reads[name][2]
        connection.execute("SAVEPOINT dropped")
        connection.execute(f"DROP INDEX {index_name}")
        assert _scans_effects(_replanned(connection, statement)), name
        connection.execute("ROLLBACK TO dropped")
        connection.execute("RELEASE dropped")
    # A state list spelled other than the shared one loses its partial index.
    for name, states in (
        ("claim", _FIELD_EFFECT_READY_STATES_SQL),
        ("waiting", _FIELD_EFFECT_WAITING_STATES_SQL),
        ("consent counts", _FIELD_EFFECT_WAITING_STATES_SQL),
    ):
        respelled = "(" + ",".join(reversed(states[1:-1].split(","))) + ")"
        altered = statements[name].replace(states, respelled)
        assert altered != statements[name]
        assert _scans_effects(_plan(connection, altered, ())), name


# The consent revocation as it stood before #1204, which the claim's partial
# index would serve, and so reorder, without its explicit rowid order.
_ORIGINAL_CONSENT_REVOCATION = (
    "SELECT document,state FROM field_effects WHERE "
    "(json_extract(document,'$.plan.consent.consent_id')=? OR "
    "json_extract(document,'$.plan.subtitle_companion.consent.consent_id')=?) "
    "AND state IN ('planned','retryable')"
)


def test_consent_revocation_supersedes_in_its_original_order(
    store: tuple[sqlite3.Connection, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    connection, _ = store
    consent_id = "effect_consent_" + _digest("consent")
    connection.execute(
        "INSERT INTO field_effect_consents(consent_id,current,updated_at,document) "
        "VALUES(?,1,0,?)",
        (
            consent_id,
            json.dumps(
                {
                    "consent": {"connection": "primary", "library": "books"},
                    "consent_id": consent_id,
                    "current": True,
                }
            ),
        ),
    )
    own: dict[str, object] = {"plan": {"consent": {"consent_id": consent_id}}}
    companion: dict[str, object] = {
        "plan": {"subtitle_companion": {"consent": {"consent_id": consent_id}}}
    }
    other: dict[str, object] = {
        "plan": {"consent": {"consent_id": "effect_consent_other"}}
    }
    for index, (state, document) in enumerate(
        (
            ("planned", own),
            ("retryable", companion),
            ("verified", own),
            ("planned", other),
            ("retryable", own),
            ("planned", companion),
            ("claimed", companion),
            ("planned", own),
        )
    ):
        # Later rows were updated earlier, so the claim index runs backwards.
        _effect(
            connection,
            f"consent-{index}",
            "human_decision_consent",
            json.dumps({**document, "n": index}),
            state,
            updated_at=100 - index,
        )
    connection.commit()
    (original,) = _before_1204(
        connection, [(_ORIGINAL_CONSENT_REVOCATION, (consent_id, consent_id))]
    )
    assert len(original) == 5
    assert original != sorted(original, key=lambda row: -json.loads(row[0])["n"])

    class Operation:
        document: str

        @staticmethod
        def from_json(document: str) -> Operation:
            operation = Operation()
            operation.document = document
            return operation

        def transition(self, *_: object, **__: object) -> str:
            # The event is stamped with the transition's own time (#1386).
            class Transitioned(str):
                updated_at = 200

            return Transitioned(self.document)

    effects = SQLiteMetadataReportRepository(connection)._field_effects
    superseded: list[tuple[object, str]] = []
    events: list[object] = []
    monkeypatch.setattr(field_effects, "FieldEffectOperation", Operation)

    def supersede(operation: object, state: str) -> None:
        superseded.append((operation, state))
        # A closed plan waits no longer, so the next lookup leaves it out.
        connection.execute(
            "UPDATE field_effects SET state='superseded' WHERE document=?",
            (str(operation),),
        )

    monkeypatch.setattr(effects, "_update_field_effect", supersede)
    monkeypatch.setattr(
        effects,
        "_record_field_effect_event",
        lambda operation, kind, at: events.append(operation),
    )
    monkeypatch.setattr(effects, "_schedule_field_effect_cleanup", lambda *_: None)
    # None of these was sent, so none is kept for a read-back (#2812).
    monkeypatch.setattr(effects, "_keep_sent_for_readback", lambda *_, **__: False)
    revoked: list[int] = []
    statement, waiting = (
        traced
        for traced in _traced_selects(
            connection,
            lambda: revoked.append(
                effects.revoke_field_effect_consent(consent_id, 200)
            ),
        )
        if "FROM field_effects" in traced
    )
    assert revoked == [len(original)]
    assert superseded == original
    assert events == [document for document, _ in original]
    # Only live effects are walked, through the claim's partial index.
    assert _effect_steps(_plan(connection, statement, ())) == [
        "SCAN field_effects USING INDEX field_effects_ready"
    ]
    # Plans a lost connection left waiting are found within the consent's
    # library, never by walking every terminal effect (#1402).
    assert _effect_steps(_plan(connection, waiting, ())) == [
        "SEARCH field_effects USING INDEX field_effects_target "
        "(connection_name=? AND library_name=?)"
    ]


def test_description_application_history_breaks_tied_times_as_displayed(
    tmp_path: Path,
) -> None:

    from mechanical_librarian.adapters.field_effect_authority import (
        PersistedFieldEffectAuthority,
    )
    from tests.support.description_advice import _guarded_application, _prepared
    from tests.support.field_effects import CAPABILITY

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    decision = store.admit(
        candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11
    )
    authority = PersistedFieldEffectAuthority(repository)
    snapshot = authority.resolve(decision)
    application, _ = _guarded_application(repository, tmp_path, authority)
    operation = application.plan(
        decision,
        connection=snapshot.connection,
        library=snapshot.library,
        work_id=snapshot.work_id,
        destination=snapshot.destination,
        pre_value=snapshot.pre_value,
        desired_value=snapshot.decision_value,
        target_fingerprint=snapshot.target_fingerprint,
        target_version=snapshot.target_version,
        dependency_digests=snapshot.dependency_digests,
        capability_digest=CAPABILITY,
    )
    assert operation is not None
    connection = repository._connection
    plan_id = operation.plan.plan_id
    sequence, event_document = connection.execute(
        "SELECT sequence,document FROM field_effect_events WHERE plan_id=? "
        "ORDER BY sequence DESC LIMIT 1",
        (plan_id,),
    ).fetchone()
    # Seven applications share one second, across both arms of the read, and
    # are stored in ascending event-id order, so any order but the displayed
    # one keeps a different four.
    tied = 10**9
    for offset, (digit, kind) in enumerate(
        zip(
            "13579b",
            ("planned", "claimed", "applying", "reconciling", "retryable", "stale"),
            strict=True,
        ),
        start=1,
    ):
        connection.execute(
            "INSERT INTO field_effect_events(event_id,plan_id,sequence,kind,"
            "occurred_at,document) VALUES(?,?,?,?,?,?)",
            (
                "effect_event_" + digit * 64,
                plan_id,
                sequence + offset,
                kind,
                tied,
                event_document,
            ),
        )
    connection.execute(
        "INSERT INTO field_effect_no_changes(decision_id,review_case_id,report_id,"
        "connection_name,library_name,work_id,destination,target_fingerprint,"
        "target_version,origin,occurred_at,event_id) "
        "SELECT decision_id,?,?,connection_name,library_name,work_id,destination,"
        "?,'v','automatic_policy',?,? FROM field_effects WHERE plan_id=?",
        (
            binding.review_case_id,
            binding.report_id,
            binding.target_fingerprint,
            tied,
            "effect_event_" + "8" * 64,
            plan_id,
        ),
    )
    connection.commit()
    limited = repository.get_review_case_history(binding.review_case_id, 4)
    assert [(event["kind"], event["state"]) for event in limited] == [
        ("description_application", "stale"),
        ("description_application", "retryable"),
        ("description_application", "no_change_required"),
        ("description_application", "reconciling"),
    ]
    assert limited == repository.get_review_case_history(binding.review_case_id, 50)[:4]
    repository.close()


# #1209: every other history source cuts at its limit in the order displayed.
# Each fixture ties more rows than the limit on one timestamp and stores them in
# an order other than the displayed one, so a missing tie-break keeps others.
def test_human_decision_history_breaks_tied_times_by_decision_ordinal(
    tmp_path: Path,
) -> None:
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.domain.proposal_set import evaluate_report
    from tests.support.review_cases import _report

    repository = open_repository(tmp_path / "application.sqlite3")
    report = _report()
    repository.publish(report, lambda: True)
    proposal_set = evaluate_report(report)
    repository.publish_proposal(proposal_set)
    case_id = json.loads(repository.admit_review_case(proposal_set))["review_case_id"]
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )
    proposal = next(
        value
        for value in case.proposals
        if value["result"]["outcome"] == "unresolved_choice"
    )
    recorded = []
    for index in range(6):
        decision = HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination=str(proposal["destination"]),
            actor="owner",
            outcome=("keep_current", "reject")[index % 2],
            selected_value=None,
            idempotency_key=f"tied-decision-{index:04d}",
            occurred_at=10**9,
        )
        repository.record_human_decision(decision)
        recorded.append(decision.decision_id)
    events = dict(
        repository._connection.execute(
            "SELECT decision_id,event_id FROM human_decision_events"
        ).fetchall()
    )
    # Recording order is the displayed order; event-id order keeps other rows.
    assert sorted(recorded, key=events.__getitem__)[-3:] != recorded[-3:]
    limited = repository.get_review_case_history(case_id, 3)
    assert [event["decision_id"] for event in limited] == recorded[:-4:-1]
    assert limited == repository.get_review_case_history(case_id, 50)[:3]
    repository.close()


def test_description_advice_history_breaks_tied_times_by_attempt_id(
    tmp_path: Path,
) -> None:
    from tests.support.description_advice import _prepared

    repository, _, binding, _, _ = _prepared(tmp_path)
    connection = repository._connection
    # Six attempts tie on one second, stored in ascending attempt-id order.
    for digit in "123456":
        connection.execute(
            "INSERT INTO description_advice_attempts SELECT ?,request_identity,"
            "binding_document,engine,?,'requested',NULL,?,? "
            "FROM description_advice_attempts LIMIT 1",
            ("description_attempt_" + digit * 32, "model-" + digit, 10**9, 10**9),
        )
    connection.commit()
    limited = repository.get_review_case_history(binding.review_case_id, 4)
    assert [(event["kind"], event["model"]) for event in limited] == [
        ("description_advice_recorded", "model-" + digit) for digit in "6543"
    ]
    assert limited == repository.get_review_case_history(binding.review_case_id, 50)[:4]
    repository.close()


def test_description_decision_history_breaks_tied_times_by_decision_id(
    tmp_path: Path,
) -> None:

    from mechanical_librarian.domain.description_advice import (
        AuthoredDescriptionDecision,
    )
    from tests.support.description_advice import _prepared

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    admitted = store.admit(
        candidate.candidate_id, binding, "automatic_policy", "a" * 64, 11
    )
    tied = sorted(
        (
            AuthoredDescriptionDecision.create(
                **{
                    **admitted.model_dump(exclude={"decision_id"}),
                    "idempotency_digest": digit * 64,
                    "occurred_at": 10**9,
                    "origin": origin,
                }
            )
            for digit, origin in zip(
                "bcdef0", ("human", "automatic_policy") * 3, strict=True
            )
        ),
        key=lambda decision: decision.decision_id,
    )
    # Six decisions tie on one second, stored in ascending decision-id order,
    # the owner's and Automatic's in their own halves (#2038).
    for decision in tied:
        values = (
            decision.decision_id,
            binding.review_case_id,
            candidate.candidate_id,
            decision.idempotency_digest,
            decision.to_json(),
        )
        if decision.origin == "human":
            repository._connection.execute(
                "INSERT INTO owner_authored_descriptions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (
                    *values,
                    "primary",
                    "ebooks",
                    "item-1",
                    candidate.to_json(),
                    next_ordinal(repository._connection),
                    0,
                    None,
                ),
            )
        else:
            repository._connection.execute(
                "INSERT INTO automatic_description_decisions VALUES(?,?,?,?,?)",
                values,
            )
    repository._connection.commit()
    limited = repository.get_review_case_history(binding.review_case_id, 4)
    assert [
        (event["kind"], event["state"], event["decision"]["decision_id"])
        for event in limited
    ] == [
        ("description_selected", "superseded", decision.decision_id)
        for decision in tied[:-5:-1]
    ]
    assert limited == repository.get_review_case_history(binding.review_case_id, 50)[:4]
    repository.close()


# #1205: a pending decision's case must hold a current lineage. Both statements
# asked that with a correlated EXISTS for each decision, which the planner served
# by scanning every lineage (the counts owner arm only on older SQLite, such as
# the shipped image's 3.40), and did the same for the automatic arm's lineage
# and package. Each is now an uncorrelated IN list built once per statement.
# These are the texts as they stood at #1204.
_PACKAGE_JOIN = (
    "current_review_packages package ON package.connection_name=lineage.connection_name "
    "AND package.library_name=lineage.library_name AND package.item_id=lineage.item_id "
    "AND package.proposal_set_id=lineage.proposal_set_id AND package.report_id=lineage.report_id "
    "AND package.review_case_id=lineage.review_case_id AND package.checkpoint=lineage.checkpoint"
)
_HUMAN_LINEAGE = (
    "(EXISTS (SELECT 1 FROM current_review_case_lineages lineage "
    "WHERE lineage.review_case_id=human.review_case_id) OR (",
    "(human.review_case_id IN (SELECT review_case_id FROM current_review_case_lineages) OR (",
)


def _automatic_lineage(outcome: str) -> tuple[str, str]:
    extract = "json_extract(automatic.document,'$.outcome')" + outcome
    return (
        "EXISTS (SELECT 1 FROM current_review_case_lineages lineage JOIN "
        + _PACKAGE_JOIN
        + " WHERE lineage.review_case_id=automatic.review_case_id) AND "
        + extract
        + " AND NOT EXISTS (",
        extract
        + " AND +automatic.review_case_id IN (SELECT lineage.review_case_id FROM "
        "current_review_case_lineages lineage JOIN "
        + _PACKAGE_JOIN
        + ") AND NOT EXISTS (",
    )


# A pin or unpin row is never the latest owner decision (#1346).
_NOT_A_PIN_ROW = " AND current.outcome NOT IN ('pin','unpin')"
_CURRENT_OWNER_DECISION = (
    "human.ordinal=(SELECT MAX(current.ordinal) FROM human_decisions current "
    "WHERE current.review_case_id=human.review_case_id AND "
    "current.destination=human.destination" + _NOT_A_PIN_ROW + ")"
)
_LINEAGE_REWRITES = {
    "documents": (
        _HUMAN_LINEAGE,
        _automatic_lineage(" IN ('candidate','keep_current')"),
    ),
    "counts": (
        (
            "EXISTS (SELECT 1 FROM current_review_case_lineages lineage "
            "WHERE lineage.review_case_id=human.review_case_id) AND "
            + _CURRENT_OWNER_DECISION
            + " AND ",
            "CASE WHEN human.review_case_id IN (SELECT review_case_id FROM "
            "current_review_case_lineages) THEN "
            + _CURRENT_OWNER_DECISION
            + " END AND ",
        ),
        _automatic_lineage("='candidate'"),
    ),
}
# SHA-256 of each statement's text at 2dcf75cd, as this module's store traces it.
_HUMAN_PLANS = "human.outcome IN ('accept','owner_entered')"
# #1523 let a keep on a clearable field the case read empty go back to empty.
_KEEP_GOES_BACK_TO_EMPTY = (
    (
        "AND ((human.destination IN ('genres','narrators','publisher','subtitle') "
        "AND json_extract(target.value,'$.state') IN ('null','empty','missing')) OR "
        "json_extract(target.value,'$.state')='value' AND ",
        "AND json_extract(target.value,'$.state')='value' AND ",
    ),
    (
        "length(json_extract(target.value,'$.value'))>0))) AND EXISTS",
        "length(json_extract(target.value,'$.value'))>0)) AND EXISTS",
    ),
    # #1523 also read a keep's earlier write in the case's own episode only.
    (
        "WHERE prior.state='verified' AND +prior.rowid>COALESCE((SELECT "
        "effect_floor FROM review_case_episodes WHERE "
        "review_case_id=human.review_case_id),0)))",
        "WHERE prior.state='verified'))",
    ),
)


def _before_1523(statement: str) -> str:
    for after, before in _KEEP_GOES_BACK_TO_EMPTY:
        statement = statement.replace(after, before)
    return statement


# A keep is pending when it follows the write frozen with it when it was
# recorded, no longer when some earlier verified write of its case exists.
_FOLLOWS_FROZEN = (
    (
        "human.outcome='keep_current' AND json_extract(human.document,'$.follows') "
        "IS NOT NULL AND ",
        "human.outcome='keep_current' AND ",
    ),
    (
        "length(json_extract(target.value,'$.value'))>0))))",
        "length(json_extract(target.value,'$.value'))>0))) AND EXISTS (SELECT 1 FROM "
        "field_effects prior JOIN (SELECT decision_id,ordinal FROM human_decisions "
        "earlier WHERE earlier.review_case_id=human.review_case_id AND "
        "earlier.destination=human.destination AND earlier.ordinal<human.ordinal "
        "UNION ALL SELECT decision_id,-1 FROM automatic_decisions earlier WHERE "
        "earlier.review_case_id=human.review_case_id AND "
        "earlier.destination=human.destination UNION ALL SELECT decision_id,-1 FROM "
        "description_decisions earlier WHERE earlier.review_case_id=human.review_case_id "
        "AND human.destination='description') recorded ON "
        "recorded.decision_id=prior.decision_id WHERE prior.state='verified' AND "
        "+prior.rowid>COALESCE((SELECT effect_floor FROM review_case_episodes WHERE "
        "review_case_id=human.review_case_id),0)))",
    ),
)


def _before_frozen_follows(statement: str) -> str:
    for after, before in _FOLLOWS_FROZEN:
        assert statement.count(after) == 1
        statement = statement.replace(after, before)
    return statement


_HELD_DESCRIPTION = (
    " WHERE (json_extract(d.document,'$.origin')='human' OR NOT EXISTS ("
    "SELECT 1 FROM field_effect_manual_holds hold WHERE "
    "hold.review_case_id=d.review_case_id AND "
    "hold.destination='description' AND hold.active=1))"
)
_STATEMENTS_1204 = {
    "documents": "e62a8aca670e77687afeda2585f588070e80386e773408a62ef496edca4e4d16",
    "cursor": "820b901727766eaf3a516804cfe1cbd283381fd59b3f9ce36eea506539448608",
    "counts": "6efa0744ef03ff2d0723e653f68c6ee54cbf941cdd295f921f9055918a1f8f0c",
    # The write plan's rows (#1336) share the counts relation; its text came
    # later, so this pins its own restoration.
    "plan": "d723f12f367e5f44a58312fcb92d9c64633b4ced8e150f4181faa57c16be61e2",
}


# #2699 dropped the decisions already written first, started the owner arm at
# the record and read the published cases once. The counts and plan statements
# as they stood before it; the documents statements never changed.
_OPEN_2699 = (
    "COALESCE((SELECT MAX(CASE state WHEN 'stale' THEN 2 WHEN 'superseded' THEN 0 "
    "WHEN 'abandoned' THEN 0 ELSE 1 END) FROM field_effects WHERE decision_id={}),0)"
    "<>1 AND "
)
_PUBLISHED_2699 = "FROM current_review_case_lineages lineage JOIN " + _PACKAGE_JOIN
_REWRITES_2699 = (
    (
        ",published AS MATERIALIZED (SELECT lineage.review_case_id,"
        "lineage.connection_name,lineage.library_name,lineage.item_id "
        + _PUBLISHED_2699
        + ") ",
        "",
    ),
    (
        "FROM owner_field_answers answer CROSS JOIN human_decisions human "
        "ON human.decision_id=answer.answer_id WHERE answer.source='human' AND "
        + _OPEN_2699.format("answer.answer_id"),
        "FROM human_decisions human WHERE ",
    ),
    (
        "human.review_case_id IN (SELECT review_case_id FROM published) AND NOT EXISTS "
        "(SELECT 1 FROM human_decisions later WHERE "
        "later.review_case_id=human.review_case_id AND "
        "later.destination=human.destination AND later.ordinal>human.ordinal "
        "AND later.outcome NOT IN ('pin','unpin')) AND "
        + _episode_decision_sql("human"),
        "CASE WHEN human.review_case_id IN (SELECT review_case_id FROM "
        "current_review_case_lineages) THEN "
        + _CURRENT_OWNER_DECISION
        + " END AND "
        + _episode_decision_sql("human")
        + " AND "
        + _RECORD_NAMES_HUMAN_SQL,
    ),
    (
        "+automatic.review_case_id IN (SELECT review_case_id FROM published) AND "
        + _OPEN_2699.format("automatic.decision_id"),
        "+automatic.review_case_id IN (SELECT lineage.review_case_id "
        + _PUBLISHED_2699
        + ") AND ",
    ),
)
_READABLE_2699 = re.compile(
    r"FROM published lineage CROSS JOIN \(SELECT 1 WHERE \(SELECT count\(\*\) FROM "
    r"human_decisions human WHERE .*?\)>=0\) readable CROSS JOIN pending "
    r"ON pending\.review_case_id=lineage\.review_case_id "
)


def _before_2699(statement: str) -> str:
    if ",published AS MATERIALIZED (" not in statement:
        return statement
    for now, then in _REWRITES_2699:
        assert statement.count(now) == 1, now
        statement = statement.replace(now, then)
    statement, restored = _READABLE_2699.subn(
        "FROM pending JOIN current_review_case_lineages lineage "
        "ON lineage.review_case_id=pending.review_case_id JOIN " + _PACKAGE_JOIN + " ",
        statement,
    )
    assert restored == 1
    return statement.replace(
        "ORDER BY pending.decision_id,lineage.item_id)", "ORDER BY pending.decision_id)"
    )


def _before_1205(name: str, statement: str) -> str:
    statement = _before_2699(statement)
    for before, after in _LINEAGE_REWRITES[
        "counts" if name in {"counts", "plan"} else "documents"
    ]:
        assert statement.count(after) == 1, name
        statement = statement.replace(after, before)
    return statement


# #2038 split the description decisions into the owner's ledger half and
# Automatic's derived half; one table held both, told apart by origin.
_SPLIT_2038 = (
    (
        "'description','human' FROM current_description_decisions p JOIN "
        "owner_authored_descriptions d ON d.decision_id=p.decision_id UNION ALL "
        "SELECT d.decision_id,d.review_case_id,'description','automatic' FROM "
        "current_description_decisions p JOIN automatic_description_decisions d "
        "ON d.decision_id=p.decision_id WHERE NOT EXISTS (",
        "'description',CASE json_extract(d.document,'$.origin') WHEN 'human' THEN "
        "'human' ELSE 'automatic' END FROM current_description_decisions p JOIN "
        "description_decisions d ON d.decision_id=p.decision_id WHERE "
        "(json_extract(d.document,'$.origin')='human' OR (NOT EXISTS (",
    ),
    (
        "FROM current_description_decisions p JOIN owner_authored_descriptions d "
        "ON d.decision_id=p.decision_id JOIN current_review_case_lineages l "
        "ON l.review_case_id=d.review_case_id UNION ALL SELECT d.decision_id,"
        "json_extract(d.document,'$.occurred_at'),d.document FROM "
        "current_description_decisions p JOIN automatic_description_decisions d "
        "ON d.decision_id=p.decision_id JOIN current_review_case_lineages l "
        "ON l.review_case_id=d.review_case_id WHERE NOT EXISTS (",
        "FROM current_description_decisions p JOIN description_decisions d "
        "ON d.decision_id=p.decision_id JOIN current_review_case_lineages l "
        "ON l.review_case_id=d.review_case_id WHERE "
        "(json_extract(d.document,'$.origin')='human' OR (NOT EXISTS (",
    ),
)


# It split the cover selections too: Automatic's current one had been read
# from the one pointer and selection table by kind.
_COVER_SPLIT_2038 = (
    (
        "FROM automatic_cover_pointers current JOIN automatic_cover_selections "
        "selection ON",
        "FROM current_cover_selection_authorities current JOIN "
        "cover_selection_authorities selection ON",
    ),
    (
        "ON lineage.review_case_id=consideration.review_case_id WHERE ",
        "ON lineage.review_case_id=consideration.review_case_id WHERE "
        "selection.kind='automatic' AND ",
    ),
)


def _before_2038(statement: str) -> str:
    """One description decisions table again, told apart by origin, and
    one cover selection table told apart by kind."""
    (now, then), *_ = (step for step in _SPLIT_2038 if step[0] in statement)
    assert statement.count(now) == 1
    closing = _ACTIVE_GENERATION_DESCRIPTION_SQL + ")"
    assert statement.count(closing) == 1
    statement = statement.replace(now, then).replace(
        closing, _ACTIVE_GENERATION_DESCRIPTION_SQL + ")))"
    )
    for now, then in _COVER_SPLIT_2038:
        assert statement.count(now) == 1, now
        statement = statement.replace(now, then)
    return statement


# #2038 C2b read the record of the owner's answers in place of the case's
# hold: an owner's row plans while the record names it, and an automatic one
# while the record holds no answer for its book's field and no owner decision
# on its case still keeps Automatic off it.
_RECORD_2038B = (
    (
        _RECORD_NAMES_HUMAN_SQL,
        "NOT EXISTS (SELECT 1 FROM field_effect_manual_holds returned WHERE "
        "returned.review_case_id=human.review_case_id AND "
        "returned.destination=human.destination AND returned.active=0)",
    ),
    (
        _AUTOMATIC_UNANSWERED_SQL,
        "NOT EXISTS (SELECT 1 FROM human_decisions human WHERE "
        "human.review_case_id=automatic.review_case_id AND "
        "human.destination=automatic.destination AND NOT EXISTS ("
        "SELECT 1 FROM field_effect_manual_holds returned WHERE "
        "returned.review_case_id=automatic.review_case_id AND "
        "returned.destination=automatic.destination AND returned.active=0)) "
        "AND NOT EXISTS (SELECT 1 FROM field_effect_manual_holds hold WHERE "
        "hold.review_case_id=automatic.review_case_id AND "
        "hold.destination=automatic.destination AND hold.active=1)",
    ),
    ("WHERE " + _COVER_UNANSWERED_SQL + " AND ", "WHERE "),
    (" WHERE " + _RECORD_NAMES_AUTHORED_SQL + " UNION ALL", " UNION ALL"),
    (
        _DESCRIPTION_UNANSWERED_SQL,
        "NOT EXISTS (SELECT 1 FROM field_effect_manual_holds hold WHERE "
        "hold.review_case_id=d.review_case_id AND "
        "hold.destination='description' AND hold.active=1)",
    ),
)


def _before_2038b(statement: str) -> str:
    """The case's hold again, in place of the record."""
    for now, then in _RECORD_2038B:
        assert statement.count(now) == 1, now
        statement = statement.replace(now, then)
    return statement


def _before_2040(statement: str) -> str:
    """Remove the question check's owner-arm tests (#2040): a `settled` row
    plans nothing, and a carried row waits for its case's package. The counts
    statement joins the packages already, so only the plan's statements
    carry that second test."""
    assert statement.count(_RECORDED_ONLY_EXCLUDED_SQL) == 1
    assert statement.count(_CARRIED_PUBLISHED_SQL) == (
        "SELECT human.decision_id,human.occurred_at,human.document" in statement
    )
    return statement.replace(_CARRIED_PUBLISHED_SQL, "").replace(
        _RECORDED_ONLY_EXCLUDED_SQL,
        "json_extract(human.document,'$.application') IS NOT 'recorded_only' AND ",
    )


def _before_2605(name: str, statement: str) -> str:
    """Remove the plan's configured-pairs test (#2605): the plan listed every
    library's changes and left the pairs to its caller. The trace binds the
    unconfigured read's NULL in place of each placeholder."""
    configured = _PLAN_CONFIGURED_SQL.replace("?", "NULL")
    assert statement.count(configured) == (name == "plan")
    return statement.replace(configured, "")


# #1261's additions to the pending relation and the counts statement: each
# arm carries an automatic field decision's qualification, and the counts
# group by it.
_QUALIFICATION_1261 = (
    "json_array(json_extract(automatic.document,'$.policy_category'),"
    "json_extract(automatic.document,'$.policy_option'),"
    "json_extract(automatic.document,'$.qualification_manifest_sha256')) "
)
# Once in each arm of every statement over the pending relation.
_ARMS_1261 = (
    ("'human' origin,NULL qualification ", "'human' origin "),
    ("'automatic' origin," + _QUALIFICATION_1261, "'automatic' origin "),
    ("'cover','automatic',NULL ", "'cover','automatic' "),
    ("'description','human',NULL ", "'description','human' "),
    ("'description','automatic',NULL ", "'description','automatic' "),
)
# Only in the counts statement.
_COUNTS_1261 = (
    (
        "pending.destination,pending.qualification,count(*) ",
        "pending.destination,count(*) ",
    ),
    (
        "pending.destination,pending.qualification ORDER BY",
        "pending.destination ORDER BY",
    ),
)


def _before_1261(statement: str) -> str:
    """Remove #1261's qualification column from the statements that read the
    pending relation; the documents statements never carried it."""
    if "WITH pending AS (" not in statement:
        return statement
    counts = _COUNTS_1261[0][0] in statement
    for added, original in _ARMS_1261 + _COUNTS_1261:
        assert statement.count(added) == (
            1 if counts or (added, original) in _ARMS_1261 else 0
        )
        statement = statement.replace(added, original)
    return statement


def _before_2153(statement: str) -> str:
    """Remove #2153's owner-description tests: a carried description waits
    for its case's package, as a carried owner decision does, which only
    the plan's statements test (the counts statement joins the packages
    already); and one carried on a written chain is settled, in every
    statement."""
    documents = "SELECT human.decision_id,human.occurred_at,human.document" in statement
    assert statement.count(_CARRIED_DESCRIPTION_PUBLISHED_SQL) == documents
    assert statement.count(_DESCRIPTION_NOT_SETTLED_SQL) == 1
    return statement.replace(_CARRIED_DESCRIPTION_PUBLISHED_SQL, "").replace(
        _DESCRIPTION_NOT_SETTLED_SQL, ""
    )


def _before_1568(statement: str) -> str:
    """Remove the Automatic-posture test #1568 added to each automatic arm."""
    held = "hold.active=1) AND " + _AUTOMATIC_POSTURE_SQL + "))"
    assert statement.count(held) == 1
    statement = statement.replace(held, "hold.active=1))").replace(
        "OR (NOT EXISTS (", "OR NOT EXISTS (", 1
    )
    arms = " AND " + _AUTOMATIC_POSTURE_SQL + " UNION ALL"
    assert statement.count(arms) == 2
    return statement.replace(arms, " UNION ALL")


def _before_1573(statement: str) -> str:
    """Remove the active-generation tests #1573 added to the automatic arms."""
    generation = _active_generation_automatic_sql("automatic") + " AND "
    assert statement.count(generation) == 1
    assert statement.count(_ACTIVE_GENERATION_DESCRIPTION_SQL) == 1
    return statement.replace(generation, "").replace(
        _ACTIVE_GENERATION_DESCRIPTION_SQL, ""
    )


def _answer(connection: sqlite3.Connection, statement: str) -> object:
    try:
        return connection.execute(statement).fetchall()
    except sqlite3.OperationalError as error:
        return ("refused", str(error))


def _assert_lineage_oracle(
    connection: sqlite3.Connection, statements: dict[str, str]
) -> dict[str, object]:
    answers = {}
    for name, statement in statements.items():
        answers[name] = _answer(connection, statement)
        assert answers[name] == _answer(connection, _before_1205(name, statement)), name
    return answers


def _lineage_row(connection: sqlite3.Connection, case_id: str) -> tuple[Any, ...]:
    return tuple(
        connection.execute(
            "SELECT connection_name,library_name,item_id,proposal_set_id,report_id,"
            "review_case_id,transition_id,checkpoint,outcome "
            "FROM current_review_case_lineages WHERE review_case_id=?",
            (case_id,),
        ).fetchone()
    )


def _forget_lineage(connection: sqlite3.Connection, case_id: str) -> None:
    for table in ("current_review_case_lineages", "current_review_packages"):
        connection.execute(f"DELETE FROM {table} WHERE review_case_id=?", (case_id,))


def _pending_ids(connection: sqlite3.Connection, statement: str) -> list[str]:
    return [
        row[0]
        for row in connection.execute(
            statement.replace(
                "SELECT pending.document FROM", "SELECT pending.decision_id FROM", 1
            )
        )
    ]


def test_lineage_membership_restores_the_1204_text(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    connection, _ = store
    # #1285 later let an owner-entered value plan as an accept does, and held
    # an automatic description under the owner's hold as it holds the rest;
    # #1358 then left an earlier episode's decision unplanned, and #1568 left
    # an automatic one unplanned outside the Automatic posture, and #1573
    # one of an earlier policy generation; #1346 left pin and unpin rows out
    # of the owner's latest decision; a keep then read the write frozen with
    # it rather than any earlier write of its case.
    restored = {
        name: hashlib.sha256(
            _before_1523(
                _before_frozen_follows(
                    _before_1568(
                        _before_1573(
                            _before_1205(
                                name,
                                _before_2038(
                                    _before_2038b(
                                        _before_2040(
                                            _before_2153(
                                                _before_1261(
                                                    _before_2699(
                                                        _before_2605(name, statement)
                                                    )
                                                )
                                            )
                                        )
                                    )
                                ),
                            )
                        )
                    )
                )
            )
            .replace(_HUMAN_PLANS, "human.outcome='accept'", 1)
            .replace(_HELD_DESCRIPTION, "", 1)
            .replace(_FIELD_EFFECT_HOLDS_DECISION_SQL, _HELD_1204)
            .replace(_episode_decision_sql("human") + " AND ", "")
            .replace(_NOT_A_PIN_ROW, "")
            .encode()
        ).hexdigest()
        for name, statement in _statements(connection).items()
    }
    assert restored == _STATEMENTS_1204


def test_lineage_membership_equals_the_correlated_test_across_lineage_shapes(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    connection, pending = store
    repository = SQLiteMetadataReportRepository(connection)
    statements = _statements(connection)
    before = _assert_lineage_oracle(connection, statements)
    assert_case_reads_partition(repository)
    automatic = [value for value in pending if value.startswith("automatic_")]
    cases = dict(
        connection.execute(
            "SELECT decision_id,review_case_id FROM automatic_decisions "
            "UNION ALL SELECT decision_id,review_case_id FROM human_decisions"
        ).fetchall()
    )
    # Retired, no-case and tombstoned lineages carry no case at all.
    template = _lineage_row(connection, cases[automatic[0]])
    for index, outcome in enumerate(("retired", "no_case", "tombstoned")):
        row = (*template[:2], f"caseless-{index}", *template[3:5], None, *template[6:8])
        connection.execute(
            "INSERT INTO current_review_case_lineages VALUES(?,?,?,?,?,?,?,?,?)",
            (*row, outcome),
        )
    # One case current under two items, each with its own matching package:
    # still one pending row per decision.
    doubled = cases[automatic[1]]
    row = _lineage_row(connection, doubled)
    connection.execute(
        "INSERT INTO current_review_case_lineages VALUES(?,?,?,?,?,?,?,?,?)",
        (row[0], row[1], "second-item", *row[3:]),
    )
    connection.execute(
        "INSERT INTO current_review_packages(connection_name,library_name,item_id,"
        "proposal_set_id,report_id,review_case_id,checkpoint,outcome) "
        "VALUES(?,?,?,?,?,?,?,?)",
        (row[0], row[1], "second-item", row[3], row[4], row[5], row[7], row[8]),
    )
    # A case whose package no longer matches its lineage: its owner decision
    # stays pending, its automatic decision does not.
    mismatched = cases[automatic[2]]
    connection.execute(
        "UPDATE current_review_packages SET checkpoint=checkpoint+1 "
        "WHERE review_case_id=?",
        (mismatched,),
    )
    # A case with no current lineage at all.
    forgotten = cases[automatic[3]]
    _forget_lineage(connection, forgotten)
    # An owner cover decision on a lineage-less case reaches the pending set
    # only through its current selected consideration.
    cover_case, consideration = connection.execute(
        "SELECT review_case_id,consideration_id FROM current_cover_considerations "
        "ORDER BY review_case_id LIMIT 1"
    ).fetchone()
    cover_id = "human_decision_" + _digest("cover-owner")
    connection.execute(
        "INSERT INTO human_decisions(ordinal,decision_id,review_case_id,proposal_id,"
        "target_fingerprint,destination,actor,outcome,selected_value_document,"
        "idempotency_digest,request_digest,occurred_at,document,"
        "connection_name,library_name,item_id,target_field_document) "
        "VALUES(?,?,?,?,?,'cover','owner','accept','null',?,?,0,?,"
        "'primary','books','work','null')",
        (
            next_ordinal(connection),
            cover_id,
            cover_case,
            "review_proposal_" + _digest("cover-proposal"),
            _digest("cover-fingerprint"),
            _digest("cover-idempotency"),
            _digest("cover-request"),
            json.dumps({"decision_id": cover_id}),
        ),
    )
    connection.execute(
        "INSERT INTO cover_consideration_events(event_id,consideration_id,"
        "review_case_id,kind,decision_id,occurred_at,document) "
        "VALUES(?,?,?,'selected',?,0,'{}')",
        (
            "cover_consideration_event_" + _digest("selected"),
            consideration,
            cover_case,
            cover_id,
        ),
    )
    _record(connection, cover_id)
    _forget_lineage(connection, cover_case)
    connection.commit()
    after = _assert_lineage_oracle(connection, statements)
    assert after != before
    assert_case_reads_partition(repository)
    ids = _pending_ids(connection, statements["documents"])
    assert len(ids) == len(set(ids))
    assert cover_id in ids
    owner = {value: case for value, case in cases.items() if value.startswith("human_")}
    for value, case in cases.items():
        if case == doubled:
            assert value in ids
        if case == mismatched:
            assert (value in ids) == value.startswith("human_")
        if case == forgotten:
            assert value not in ids
    assert any(case == mismatched for case in owner.values())
    counts = repository.pending_field_effect_decision_counts()
    assert sum(int(str(row["count"])) for row in counts) > 0


# Each corrupted document sits on a case with a lineage and on one without; a
# refusal depends on which rows reach the JSON function, so the membership test
# must not filter a row before the corrective check or outcome extraction see it.
@pytest.mark.parametrize("lineage", [True, False], ids=["lineage", "no-lineage"])
@pytest.mark.parametrize("corrupted", ["review", "owner", "automatic"])
def test_lineage_membership_refuses_malformed_documents_as_before(
    store: tuple[sqlite3.Connection, list[str]], corrupted: str, lineage: bool
) -> None:
    connection, pending = store
    statements = _statements(connection)
    automatic_id = next(value for value in pending if value.startswith("automatic_"))
    (case_id,) = connection.execute(
        "SELECT review_case_id FROM automatic_decisions WHERE decision_id=?",
        (automatic_id,),
    ).fetchone()
    earlier_id, ordinal = connection.execute(
        "SELECT decision_id,ordinal FROM human_decisions WHERE review_case_id=? "
        "AND destination='authors'",
        (case_id,),
    ).fetchone()
    # A corrective keep_current that follows a verified effect of the case's
    # earlier owner decision reads the case's review document.
    later_id = "human_decision_" + _digest("corrective")
    connection.execute(
        "INSERT INTO human_decisions(ordinal,decision_id,review_case_id,proposal_id,"
        "target_fingerprint,destination,actor,outcome,selected_value_document,"
        "idempotency_digest,request_digest,occurred_at,document,"
        "connection_name,library_name,item_id,target_field_document) "
        "SELECT ?,?,review_case_id,proposal_id,target_fingerprint,destination,actor,"
        "'keep_current',selected_value_document,?,?,occurred_at+1,?,"
        "connection_name,library_name,item_id,target_field_document "
        "FROM human_decisions WHERE ordinal=?",
        (
            next_ordinal(connection),
            later_id,
            _digest("corrective-idempotency"),
            _digest("corrective-request"),
            json.dumps({"decision_id": later_id, "follows": earlier_id}),
            ordinal,
        ),
    )
    _effect(connection, "corrective-prior", earlier_id, "{}", "verified")
    if not lineage:
        _forget_lineage(connection, case_id)
    table, key, trigger = {
        "review": ("review_cases", "review_case_id", "review_cases_no_update"),
        "owner": ("human_decisions", "decision_id", "human_decisions_no_update"),
        "automatic": (
            "automatic_decisions",
            "decision_id",
            "automatic_decisions_no_update",
        ),
    }[corrupted]
    connection.execute(f"DROP TRIGGER {trigger}")
    # An automatic decision's document must name its generation (#1573), so
    # the corruption is written past that check, as a damaged file would be.
    connection.execute("PRAGMA ignore_check_constraints=ON")
    connection.execute(
        f"UPDATE {table} SET document='{{not json' WHERE {key}=?",
        ({"review": case_id, "owner": later_id, "automatic": automatic_id}[corrupted],),
    )
    connection.execute("PRAGMA ignore_check_constraints=OFF")
    connection.commit()
    answers = _assert_lineage_oracle(connection, statements)
    # Every statement reaches the corrupted document, lineage or not.
    refused = ("refused", "malformed JSON")
    assert [name for name, answer in answers.items() if answer == refused] == [
        "documents",
        "cursor",
        "counts",
        "plan",
    ]
    # A case read refuses the corrupted document of its own case and never
    # reaches another case's (#2115).
    repository = SQLiteMetadataReportRepository(connection)
    with pytest.raises(FieldEffectError, match="persistence"):
        repository.pending_field_effect_case_decision_documents(case_id)
    others = connection.execute(
        "SELECT DISTINCT review_case_id FROM automatic_decisions "
        "WHERE review_case_id<>?",
        (case_id,),
    ).fetchall()
    assert others
    for (other,) in others:
        repository.pending_field_effect_case_decision_documents(other)


def _plan_tree(connection: sqlite3.Connection, statement: str) -> list[tuple[str, ...]]:
    """Each plan step with the details of the steps it sits under."""
    rows = connection.execute(
        f"EXPLAIN QUERY PLAN {statement} -- {next(_REPLANS)}"
    ).fetchall()
    parents = {row[0]: row[1] for row in rows}
    details = {row[0]: row[3] for row in rows}
    paths = []
    for step, _, _, detail in rows:
        path = [detail]
        while parents.get(step, 0) in details:
            step = parents[step]
            path.append(details[step])
        paths.append(tuple(path))
    return paths


def _scans_lineage_per_decision(connection: sqlite3.Connection, statement: str) -> bool:
    return any(
        re.match(r"SCAN (lineage|current_review_case_lineages)\b", path[0])
        and any(step.startswith("CORRELATED") for step in path[1:])
        for path in _plan_tree(connection, statement)
    )


def _arm_drivers(connection: sqlite3.Connection, statement: str) -> set[str]:
    return {
        path[0]
        for path in _plan_tree(connection, statement)
        if re.match(r"(SCAN|SEARCH) (human|automatic)\b", path[0])
        and not any(step.startswith(("CORRELATED", "LIST")) for step in path[1:])
    }


def _lineage_memberships(
    connection: sqlite3.Connection, statement: str
) -> tuple[int, int]:
    """How many lineage lists a statement builds, and how many case-index probes."""
    tree = _plan_tree(connection, statement)
    return (
        sum(path[0].startswith("LIST SUBQUERY") for path in tree),
        sum(
            path[0] == "USING INDEX current_review_case_lineages_case FOR IN-OPERATOR"
            for path in tree
        ),
    )


def test_lineage_lists_are_built_once_and_arms_keep_their_scans(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    """The documents statements; the counts and plan read the published cases
    once for every arm (`test_the_prepared_counts_start_from_what_is_unwritten`)."""
    connection, _ = store
    statements = _statements(connection)
    for name in ("documents", "cursor"):
        statement = statements[name]
        assert not _scans_lineage_per_decision(connection, statement), name
        assert _arm_drivers(connection, statement) == {"SCAN human", "SCAN automatic"}
        # The owner arm's membership test probes #1211's case index once per
        # decision; the automatic arm's, a join, still builds its list once.
        assert _lineage_memberships(connection, statement) == (1, 1), name
        assert not connection.in_transaction
        connection.execute("BEGIN")
        try:
            connection.execute("DROP INDEX current_review_case_lineages_case")
            connection.execute("DROP INDEX current_review_packages_case")
            # Without that index both arms build their list once, and the
            # correlated test is the per-decision scan being removed; the index
            # serves it by search instead.
            assert _lineage_memberships(connection, statement) == (2, 0), name
            assert _scans_lineage_per_decision(
                connection, _before_1205(name, statement)
            )
        finally:
            connection.execute("ROLLBACK")
        # Without the unary plus the planner drives the automatic arm from the
        # lineage list, so the arm's rows arrive in case order, not rowid order.
        bare = statement.replace(
            "+automatic.review_case_id IN", "automatic.review_case_id IN"
        )
        assert "SCAN automatic" not in _arm_drivers(connection, bare), name


@pytest.mark.parametrize("reactivation", [False, True])
def test_a_policy_activation_reaches_waiting_effects_by_the_target_index(
    store: tuple[sqlite3.Connection, list[str]], reactivation: bool
) -> None:
    """Closing a retired case's waiting plans reads one work's effects (#1599)."""
    connection, _ = store
    statement = (
        field_effects._RETIRED_CASE_WAITING_SQL
        + (field_effects._AUTOMATIC_DECISION_SQL if reactivation else "")
        + " ORDER BY rowid"
    )
    plan = _plan(connection, statement, ("primary", "ebooks", "item", "case"))
    assert not _scans_effects(plan)
    assert (
        "SEARCH field_effects USING INDEX field_effects_target "
        "(connection_name=? AND library_name=? AND work_id=?)"
    ) in plan


@pytest.mark.parametrize("current", ["case", None], ids=["case", "none"])
def test_the_displaced_case_lookup_uses_the_target_index(
    store: tuple[sqlite3.Connection, list[str]], current: str | None
) -> None:
    """Preparation finds the cases a work's waiting plans were left on by that
    one work's effects, whether the work keeps a case or has none (#1658)."""
    connection, _ = store
    plan = _plan(
        connection,
        field_effects._DISPLACED_CASES_SQL,
        ("primary", "ebooks", "item", current),
    )
    assert not _scans_effects(plan)
    assert (
        "SEARCH field_effects USING INDEX field_effects_target "
        "(connection_name=? AND library_name=? AND work_id=?)"
    ) in plan


def test_the_unreturned_case_lookup_uses_its_indexes(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    """Finding the cases an earlier activation left retired reads the null-case
    lineages by index and probes each transition by key, never walking the
    append-only transitions (#1657)."""
    connection, _ = store
    plan = _plan(connection, metadata_policy._UNRETURNED_CASES_SQL, ())
    assert any(
        step.startswith("SEARCH awaiting USING INDEX current_review_case_lineages_case")
        for step in plan
    ), plan
    assert (
        "SEARCH retirement USING INDEX sqlite_autoindex_review_case_transitions_1 "
        "(transition_id=?)"
    ) in plan
    assert not any(step.startswith("SCAN retirement") for step in plan), plan


def test_an_earlier_generation_automatic_decision_is_not_pending(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    """Only the active generation's automatic decision is pending (#1573)."""
    connection, pending = store
    repository = SQLiteMetadataReportRepository(connection)

    def documents() -> list[str]:
        return sorted(
            json.loads(document)["decision_id"]
            for document in repository.pending_field_effect_decision_documents(100)
        )

    def origins() -> set[object]:
        return {
            row["origin"] for row in repository.pending_field_effect_decision_counts()
        }

    before = documents()
    assert set(pending) <= set(before) and len(before) < 100
    assert origins() == {"automatic", "human"}
    connection.execute("UPDATE metadata_policy_state SET generation=generation+1")
    assert documents() == [
        value for value in before if not value.startswith("automatic_")
    ]
    assert origins() == {"human"}
    connection.execute("UPDATE metadata_policy_state SET generation=generation-1")
    assert documents() == before


def _case_statement(connection: sqlite3.Connection, review_case_id: str) -> str:
    repository = SQLiteMetadataReportRepository(connection)
    (statement,) = (
        traced
        for traced in _traced_selects(
            connection,
            lambda: repository.pending_field_effect_case_decision_documents(
                review_case_id
            ),
        )
        if "field_effects" in traced
    )
    return statement


def test_the_case_read_reaches_each_arm_by_its_case_index(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    """A case read searches each arm by case, never scanning a decision table:
    it costs one case, not the library (#2115)."""
    connection, _ = store
    (case_id,) = connection.execute(
        "SELECT review_case_id FROM automatic_decisions LIMIT 1"
    ).fetchone()
    statement = _case_statement(connection, case_id)
    plan = _plan(connection, statement, ())
    # The current description pointer has no decision index, so it may be
    # scanned, as SQLite 3.40.1 does for both description arms: it holds at
    # most one narrow row per case, and each description is then found by key.
    assert not [
        step
        for step in plan
        if re.match(
            r"SCAN (human|automatic(_decisions)?|selection|consideration|current|d)\b",
            step,
        )
    ], plan
    for arm in (
        "SEARCH human USING INDEX human_decisions_case_destination (review_case_id=?)",
        "SEARCH automatic USING INTEGER PRIMARY KEY (rowid=?)",
        "SEARCH automatic_decisions USING COVERING INDEX "
        "sqlite_autoindex_automatic_decisions_3 (review_case_id=?)",
        "SEARCH lineage USING INDEX current_review_case_lineages_case "
        "(review_case_id=?)",
    ):
        assert arm in plan, arm
    assert sum(step.startswith("SEARCH d USING INDEX ") for step in plan) == 2, plan
    # The published list is still built once, beside the case's own rowids.
    assert _lineage_memberships(connection, statement) == (2, 1)


@pytest.mark.parametrize(
    "review_case_id",
    ["", "review_case_" + "A" * 64, "review_case_" + "a" * 63, None, b"review_case_"],
)
def test_the_case_read_refuses_anything_but_a_case_id(
    store: tuple[sqlite3.Connection, list[str]], review_case_id: object
) -> None:
    connection, _ = store
    repository = SQLiteMetadataReportRepository(connection)
    with pytest.raises(FieldEffectError, match="invalid_limit"):
        repository.pending_field_effect_case_decision_documents(
            review_case_id  # type: ignore[arg-type]  # reason: the refusal of a non-text case id is the contract under test.
        )


def test_the_revision_moves_with_a_committed_change(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    connection, pending = store
    repository = SQLiteMetadataReportRepository(connection)
    before = repository.field_effect_revision()
    assert repository.field_effect_revision() == before
    _effect(connection, "revision", pending[0], "{}")
    connection.commit()
    assert repository.field_effect_revision() != before


def _prepared_statements(connection: sqlite3.Connection) -> dict[str, str]:
    statements = _statements(connection)
    return {name: statements[name] for name in ("counts", "plan")}


def _listed_statement(connection: sqlite3.Connection, *decisions: str) -> str:
    repository = SQLiteMetadataReportRepository(connection)
    (statement,) = _traced_selects(
        connection, lambda: repository.prepared_field_effect_decisions(decisions)
    )
    return statement


def _assert_as_before_2699(
    connection: sqlite3.Connection, statements: dict[str, str]
) -> bool:
    """The counts and plan answer and refuse as they did; whether they refuse."""
    connection.commit()
    refused = set()
    for name, statement in statements.items():
        answer = _answer(connection, statement)
        assert answer == _answer(connection, _before_2699(statement)), name
        refused.add(answer == ("refused", "malformed JSON"))
    assert len(refused) == 1
    return refused.pop()


def _counted_total(connection: sqlite3.Connection) -> int:
    repository = SQLiteMetadataReportRepository(connection)
    return sum(_counted(repository).values())


def _damage(connection: sqlite3.Connection, table: str, key: str, value: str) -> None:
    """Leave a document no read can parse, as a damaged file would: no check,
    trigger or index sees the change."""
    connection.commit()
    connection.execute("PRAGMA ignore_check_constraints=ON")
    connection.execute("PRAGMA writable_schema=ON")
    hidden = connection.execute(
        "SELECT type,name,tbl_name,rootpage,sql FROM sqlite_master WHERE tbl_name=? "
        "AND (name=? OR name='field_effects_companion_decision')",
        (table, f"{table}_no_update"),
    ).fetchall()
    connection.executemany(
        "DELETE FROM sqlite_master WHERE name=?", [(row[1],) for row in hidden]
    )
    connection.commit()
    connection.execute("PRAGMA writable_schema=RESET")
    changed = connection.execute(
        f"UPDATE {table} SET document='{{not json' WHERE {key}=?", (value,)
    ).rowcount
    connection.commit()
    connection.execute("PRAGMA writable_schema=ON")
    connection.executemany("INSERT INTO sqlite_master VALUES(?,?,?,?,?)", hidden)
    connection.commit()
    connection.execute("PRAGMA writable_schema=RESET")
    connection.execute("PRAGMA ignore_check_constraints=OFF")
    assert changed == 1


def _owner_row(
    connection: sqlite3.Connection,
    after: str,
    outcome: str,
    document: dict[str, object],
    destination: str = "authors",
) -> str:
    """A later owner row on the case of the owner decision `after`, for its
    field unless `destination` names another."""
    decision_id = "human_decision_" + _digest(f"{outcome}-{destination}-{after}")
    ordinal = next_ordinal(connection)
    connection.execute(
        "INSERT INTO human_decisions(ordinal,decision_id,review_case_id,proposal_id,"
        "target_fingerprint,destination,actor,outcome,selected_value_document,"
        "idempotency_digest,request_digest,occurred_at,document,"
        "connection_name,library_name,item_id,target_field_document) "
        "SELECT ?,?,review_case_id,proposal_id,target_fingerprint,?,actor,"
        "?,selected_value_document,?,?,occurred_at,?,"
        "connection_name,library_name,item_id,target_field_document "
        "FROM human_decisions WHERE decision_id=?",
        (
            ordinal,
            decision_id,
            destination,
            outcome,
            _digest("idempotency-" + decision_id),
            _digest("request-" + decision_id),
            json.dumps({"decision_id": decision_id, **document}),
            after,
        ),
    )
    return decision_id


def _case_of(connection: sqlite3.Connection, decision_id: str) -> str:
    ((case_id,),) = connection.execute(
        "SELECT review_case_id FROM automatic_decisions WHERE decision_id=? "
        "UNION ALL SELECT review_case_id FROM human_decisions WHERE decision_id=?",
        (decision_id, decision_id),
    ).fetchall()
    return str(case_id)


def _unpublish(connection: sqlite3.Connection, case_id: str) -> None:
    connection.execute(
        "UPDATE current_review_packages SET checkpoint=checkpoint+1 "
        "WHERE review_case_id=?",
        (case_id,),
    )


def _written(connection: sqlite3.Connection, decision_id: str) -> None:
    _effect(connection, "written-" + decision_id, decision_id, "{}", "verified")


def _description_unpublished(connection: sqlite3.Connection, case_id: str) -> str:
    decision_id = "automatic_decision_" + _digest("description")
    connection.commit()
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute(
        "INSERT INTO automatic_description_decisions VALUES(?,?,?,?,'{}')",
        (
            decision_id,
            case_id,
            "description_candidate_" + _digest("candidate"),
            _digest("description-idempotency"),
        ),
    )
    connection.execute(
        "INSERT INTO current_description_decisions VALUES(?,?)", (case_id, decision_id)
    )
    _unpublish(connection, case_id)
    connection.commit()
    connection.execute("PRAGMA foreign_keys=ON")
    return decision_id


# Every document whose damage refused the counts and plan although no change
# they count reads it: each decision here is written, replaced or unpublished.
@pytest.mark.parametrize(
    "damaged",
    [
        "owner-written",
        "owner-replaced",
        "owner-unpublished",
        "corrective-case",
        "automatic-written",
        "automatic-unpublished",
        "automatic-not-chosen",
        "automatic-description",
    ],
)
def test_prepared_counts_refuse_every_document_they_refused(
    store: tuple[sqlite3.Connection, list[str]], damaged: str
) -> None:
    """Dropping the written decisions first hides no refusal (#2699)."""
    connection, pending = store
    statements = _prepared_statements(connection)
    automatic = next(value for value in pending if value.startswith("automatic_"))
    owner = next(value for value in pending if value.startswith("human_"))
    table, key = "human_decisions", "decision_id"
    value = owner
    if damaged == "owner-written":
        _written(connection, owner)
    elif damaged == "owner-replaced":
        connection.execute(
            "DELETE FROM owner_field_answers WHERE answer_id=?", (owner,)
        )
        _owner_row(connection, owner, "reject", {})
    elif damaged == "owner-unpublished":
        _unpublish(connection, _case_of(connection, owner))
    elif damaged == "corrective-case":
        # Not the record's answer, so only the refusal still reads its case.
        _owner_row(connection, owner, "keep_current", {"follows": owner})
        table, key, value = (
            "review_cases",
            "review_case_id",
            _case_of(connection, owner),
        )
    elif damaged == "automatic-description":
        value = _description_unpublished(connection, _case_of(connection, owner))
        table = "automatic_description_decisions"
    else:
        table, value = "automatic_decisions", automatic
        if damaged == "automatic-written":
            _written(connection, automatic)
        elif damaged == "automatic-unpublished":
            _unpublish(connection, _case_of(connection, automatic))
        else:
            ((value,),) = connection.execute(
                "SELECT decision_id FROM automatic_decisions "
                "WHERE json_extract(document,'$.outcome')<>'candidate' LIMIT 1"
            ).fetchall()
    assert not _assert_as_before_2699(connection, statements)
    _damage(connection, table, key, value)
    assert _assert_as_before_2699(connection, statements)
    repository = SQLiteMetadataReportRepository(connection)
    with pytest.raises(FieldEffectError, match="persistence"):
        repository.pending_field_effect_decision_counts()
    with pytest.raises(FieldEffectError, match="persistence"):
        repository.pending_field_effect_plan_entries(2, 60, ("books",))
    # With no published case neither read a decision, so neither refused one.
    connection.execute("UPDATE current_review_packages SET checkpoint=checkpoint+9")
    assert not _assert_as_before_2699(connection, statements)
    assert repository.pending_field_effect_decision_counts() == ()


@pytest.mark.parametrize(
    ("shape", "refuses"),
    [
        ("pending", True),
        ("before-a-landed-write", True),
        ("after-a-landed-write", False),
        ("companion-of-pending", True),
        ("companion-of-written", False),
        ("replaced", False),
        ("unpublished", False),
        ("description-unpublished", False),
    ],
)
def test_prepared_counts_read_a_stopped_write_only_where_they_did(
    store: tuple[sqlite3.Connection, list[str]], shape: str, refuses: bool
) -> None:
    """A stopped write's damaged document refuses the counts only through a
    decision that is otherwise pending on a published case, so the early test
    may neither read it nor drop its decision."""
    connection, pending = store
    statements = _prepared_statements(connection)
    owner = next(value for value in pending if value.startswith("human_"))
    named = "human_decision_absent" if shape.startswith("companion") else owner
    if shape == "description-unpublished":
        named = _description_unpublished(connection, _case_of(connection, owner))
        connection.execute("DROP TRIGGER automatic_description_decisions_no_update")
        connection.execute(
            "UPDATE automatic_description_decisions SET document=json_object("
            "'binding',json_object('policy_generation',"
            "(SELECT generation FROM metadata_policy_state)))"
        )
    if shape == "after-a-landed-write":
        _written(connection, owner)
    _effect(
        connection,
        "stopped",
        named,
        _companion(owner) if shape.startswith("companion") else "{}",
        "stale",
    )
    if shape in {"before-a-landed-write", "companion-of-written"}:
        _written(connection, owner)
    if shape == "replaced":
        connection.execute(
            "DELETE FROM owner_field_answers WHERE answer_id=?", (owner,)
        )
    if shape == "unpublished":
        _unpublish(connection, _case_of(connection, owner))
    assert not _assert_as_before_2699(connection, statements)
    _damage(connection, "field_effects", "plan_id", "effect_plan_" + _digest("stopped"))
    assert _assert_as_before_2699(connection, statements) is refuses


def test_a_listed_read_refuses_only_the_listed_decisions(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    """A plan file's check of its rows reads those decisions' documents alone,
    where the counts read every owner decision's (#2699)."""
    connection, pending = store
    repository = SQLiteMetadataReportRepository(connection)
    damaged, intact = (value for value in pending[-2:])
    assert repository.prepared_field_effect_decisions((damaged, intact)) == {
        damaged,
        intact,
    }
    plan = _plan(connection, _listed_statement(connection, damaged, intact), ())
    assert (
        "SEARCH human USING INDEX sqlite_autoindex_human_decisions_1 (decision_id=?)"
        in plan
    ), plan
    assert not {"SCAN human", "SCAN automatic"} & set(plan), plan
    _damage(connection, "human_decisions", "decision_id", damaged)
    assert repository.prepared_field_effect_decisions((intact,)) == {intact}
    with pytest.raises(FieldEffectError, match="persistence"):
        repository.prepared_field_effect_decisions((damaged,))
    with pytest.raises(FieldEffectError, match="persistence"):
        repository.pending_field_effect_decision_counts()


def test_prepared_counts_follow_every_write_state(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    """A decision waits again only once its write was superseded, abandoned, or
    stopped by a lost connection or a withdrawn permission."""
    connection, pending = store
    statements = _prepared_statements(connection)
    before = _counted_total(connection)
    held = ("planned", "claimed", "applying", "reconciling", "retryable", "verified")
    for origin in ("automatic_", "human_"):
        decisions = [value for value in pending if value.startswith(origin)]
        for index, state in enumerate(held):
            _effect(connection, origin + state, decisions[index], "{}", state)
            assert not _assert_as_before_2699(connection, statements)
            before -= 1
            assert _counted_total(connection) == before, state
        for state, failure, open_again in (
            ("superseded", None, True),
            ("abandoned", None, True),
            ("stale", "connection", True),
            ("stale", "consent", True),
            ("stale", "authority", False),
        ):
            label = f"{origin}{state}-{failure}"
            document = json.dumps({"failure": failure})
            _effect(connection, label, decisions[-1], document, state)
            assert not _assert_as_before_2699(connection, statements)
            assert _counted_total(connection) == before - (not open_again), label
        before -= 1


def test_a_later_pin_leaves_the_answer_prepared_and_a_later_answer_does_not(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    connection, pending = store
    statements = _prepared_statements(connection)
    owner = next(value for value in pending if value.startswith("human_"))
    before = _counted_total(connection)
    for outcome in ("pin", "unpin"):
        _owner_row(connection, owner, outcome, {})
        assert not _assert_as_before_2699(connection, statements)
        assert _counted_total(connection) == before, outcome
    _owner_row(connection, owner, "reject", {})
    assert not _assert_as_before_2699(connection, statements)
    assert _counted_total(connection) == before - 1


def _assert_prepared(
    connection: sqlite3.Connection, decision_id: str, total: int, prepared: bool
) -> None:
    """The counts add up to `total`, and the counts, the plan and a plan file's
    check of its rows agree on whether `decision_id` is prepared."""
    connection.commit()
    repository = SQLiteMetadataReportRepository(connection)
    assert _counted_total(connection) == total
    listed = repository.pending_field_effect_plan_entries(None, 100, ("books",))
    assert len(listed) == total
    assert (decision_id in {entry[4] for entry in listed}) is prepared
    assert repository.prepared_field_effect_decisions((decision_id,)) == (
        {decision_id} if prepared else set()
    )


def test_a_later_answer_for_another_field_leaves_the_answer_prepared(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    connection, pending = store
    statements = _prepared_statements(connection)
    owner = next(value for value in pending if value.startswith("human_"))
    before = _counted_total(connection)
    _assert_prepared(connection, owner, before, True)
    _owner_row(connection, owner, "reject", {}, destination="genres")
    _assert_prepared(connection, owner, before, True)
    assert not _assert_as_before_2699(connection, statements)


def test_an_answer_from_before_the_case_returned_is_not_prepared(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    """A work that returns to earlier content opens its case again, and an
    answer at or below the new episode's floor is history even while the record
    still names it (#1358)."""
    connection, pending = store
    statements = _prepared_statements(connection)
    owner = next(value for value in pending if value.startswith("human_"))
    ((ordinal,),) = connection.execute(
        "SELECT ordinal FROM human_decisions WHERE decision_id=?", (owner,)
    ).fetchall()
    before = _counted_total(connection)
    connection.execute(
        "INSERT INTO review_case_episodes(review_case_id,decision_floor,event_floor) "
        "VALUES(?,?,0)",
        (_case_of(connection, owner), ordinal - 1),
    )
    _assert_prepared(connection, owner, before, True)
    connection.execute("UPDATE review_case_episodes SET decision_floor=?", (ordinal,))
    _assert_prepared(connection, owner, before - 1, False)
    assert not _assert_as_before_2699(connection, statements)


def test_a_limited_plan_lists_the_first_work_of_a_case_current_for_two(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    """The two rows of one decision tie by its id; the plan keeps the earlier
    work's, as it did when it walked the works in order (#2699)."""
    connection, pending = store
    statements = _prepared_statements(connection)
    first = min(value for value in pending if value.startswith("human_"))
    case_id = _case_of(connection, first)
    # Inserted last and sorted first, so storage order alone picks the other.
    for table in ("current_review_case_lineages", "current_review_packages"):
        columns = ",".join(
            row[1]
            for row in connection.execute(f"PRAGMA table_info({table})")
            if row[1] not in {"item_id", "package_position"}
        )
        connection.execute(
            f"INSERT INTO {table}(item_id,{columns}) SELECT 'an-earlier-item',{columns} "
            f"FROM {table} WHERE review_case_id=?",
            (case_id,),
        )
    assert not _assert_as_before_2699(connection, statements)
    repository = SQLiteMetadataReportRepository(connection)
    listed = repository.pending_field_effect_plan_entries(1, 60, ("books",))
    assert [entry[5] for entry in listed if entry[4] == first] == ["an-earlier-item"]


def test_the_prepared_counts_start_from_what_is_unwritten(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    """The indexes the counts and the plan rely on (#2699), on the runner's
    SQLite and on the image's, whose planner differs."""
    connection, _ = store
    for name, statement in _prepared_statements(connection).items():
        tree = _plan_tree(connection, statement)
        steps = [path[0] for path in tree]

        def within(prefix: str, tree: list[tuple[str, ...]] = tree) -> set[str]:
            return {
                path[0]
                for path in tree
                if any(step.startswith(prefix) for step in path[1:])
                and not any(step.startswith("CORRELATED") for step in path[1:])
            }

        # One read of the published cases, which every arm and the join reuse.
        assert steps.count("MATERIALIZE published") == 1, name
        assert (
            sum(
                re.match(r"(SCAN|SEARCH) package\b", step) is not None for step in steps
            )
            == 1
        ), name
        assert not _scans_lineage_per_decision(connection, statement), name
        # The owner arm goes from the record to each decision by its id.
        relation = within("MATERIALIZE pending") | within("CO-ROUTINE pending")
        assert any(step.startswith("SCAN answer") for step in relation), (
            name,
            relation,
        )
        assert (
            "SEARCH human USING INDEX sqlite_autoindex_human_decisions_1 (decision_id=?)"
        ) in relation, (name, relation)
        assert "SCAN human" not in relation, name
        # The automatic arm still reads every decision, which is what refuses
        # a damaged one.
        assert "SCAN automatic" in relation, name
        # Both arms find a decision's writes by index, and so does the join.
        assert steps.count(_DECISION_ARM) == 3, name
        assert steps.count(_COMPANION_ARM) == 1, name
        assert any(
            step.startswith(
                "SEARCH later USING INDEX human_decisions_case_destination "
                "(review_case_id=? AND destination=? AND rowid>?"
            )
            for step in steps
        ), (name, steps)
        # The refusals' own read of every owner decision, once.
        assert "SCAN human" in within("SCALAR SUBQUERY"), name
        assert steps.count("SCAN human") == 1, name
        # The joined relation is indexed by case, never walked per case.
        assert "SEARCH pending USING AUTOMATIC COVERING INDEX (review_case_id=?)" in (
            steps
        ), (name, steps)


def test_the_waiting_stamp_appends_only_to_tables_that_refuse_a_rewrite(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    """The highest rowid names all of a table only while the table refuses
    both an update and a delete (#2653)."""
    connection, _ = store
    refused = {
        (table, event)
        for table, statement in connection.execute(
            "SELECT tbl_name,sql FROM sqlite_master WHERE type='trigger'"
        )
        for event in ("UPDATE", "DELETE")
        if re.search(
            rf"BEFORE {event} ON {table}\s+BEGIN\s+SELECT RAISE\(ABORT", statement
        )
    }
    for table in (*_WAITING_STAMP_APPENDED, "field_effect_no_changes"):
        assert {(table, "UPDATE"), (table, "DELETE")} <= refused, table
    assert not set(_WAITING_STAMP_APPENDED) & set(_WAITING_STAMP_ROWS)


@pytest.mark.parametrize(
    "table",
    [*_WAITING_STAMP_APPENDED, "field_effect_no_changes", *_WAITING_STAMP_ROWS],
)
def test_the_waiting_stamp_moves_with_each_table_it_lists(
    store: tuple[sqlite3.Connection, list[str]], table: str
) -> None:
    """A new row in any table of the stamp moves it, and so does any hashed
    column of a changeable one, whoever wrote it (#2653). The constraints are
    dropped here to write one synthetic value everywhere."""
    connection, _ = store
    repository = SQLiteMetadataReportRepository(connection)
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("PRAGMA ignore_check_constraints=ON")
    for (trigger,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=?", (table,)
    ).fetchall():
        connection.execute(f"DROP TRIGGER {trigger}")
    names = [
        name
        for (name,) in connection.execute(
            "SELECT name FROM pragma_table_info(?)", (table,)
        )
    ]
    values = {name: "7" for name in names}
    if table == "review_case_field_facts":
        values["destination"] = "description"
    for name in ("document", "canonical_json"):
        if name in values:
            values[name] = "{}"
    connection.execute(f"DELETE FROM {table}")
    connection.commit()
    before = repository.field_effect_waiting_stamp()
    assert before is not None
    assert repository.field_effect_waiting_stamp() == before
    connection.execute(
        f"INSERT INTO {table}({','.join(names)}) VALUES({','.join('?' * len(names))})",
        tuple(values.values()),
    )
    connection.commit()
    stamps = [before, repository.field_effect_waiting_stamp()]
    columns = _WAITING_STAMP_ROWS.get(table, "")
    hashed = (
        names
        if columns == "*"
        else [name for name in names if name in columns.split(",")]
    )
    # The description's facts alone are hashed, so their destination goes last.
    for column in sorted(hashed, key=lambda name: name == "destination"):
        connection.execute(f"UPDATE {table} SET {column}='8'")
        connection.commit()
        stamps.append(repository.field_effect_waiting_stamp())
    assert None not in stamps
    assert all(one != other for one, other in itertools.pairwise(stamps))


def test_the_waiting_stamp_keeps_unlike_rows_apart(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    """No two sets of rows share a stamp because their text runs together: a
    missing value is not an empty one, a number is not its text, and it counts
    where one value or row ends and the next begins (#2653)."""
    connection, _ = store
    repository = SQLiteMetadataReportRepository(connection)
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("PRAGMA ignore_check_constraints=ON")
    stamps = []
    # The item, its proposal set, its report and its case.
    for rows in (
        [("a", None, "b", "c")],
        [("a", "", "b", "c")],
        [("a", "None", "b", "c")],
        [("a", "b", "c", None)],
        [("a", None, "b", "7")],
        [("a", None, "b", b"7")],
        [("ab", "c", "d", "e")],
        [("a", "bc", "d", "e")],
        [("a', 'b", "c", "d", "e")],
        [("a", "b', 'c", "d", "e")],
        [("a,b", "c", "d", "e")],
        [("a", "b,c", "d", "e")],
        [("a", "b", "c", "d"), ("e", "f", "g", "h")],
        [("a", "b", "c", "de"), ("", "f", "g", "h")],
        [("a", "b", "c", "d")],
        [],
    ):
        connection.execute("DELETE FROM current_review_packages")
        connection.executemany(
            "INSERT INTO current_review_packages(package_position,connection_name,"
            "library_name,item_id,proposal_set_id,report_id,review_case_id,"
            "checkpoint,outcome) VALUES(?,'primary','books',?,?,?,?,1,'ready')",
            [(position, *row) for position, row in enumerate(rows, 1)],
        )
        connection.commit()
        stamps.append(repository.field_effect_waiting_stamp())
    assert None not in stamps
    assert len(set(stamps)) == len(stamps)


def test_the_waiting_stamp_claims_nothing_once_a_permission_is_given_or_unread(
    store: tuple[sqlite3.Connection, list[str]],
) -> None:
    """Past a permission an evaluation asks the library, and a store that
    could not be read said nothing: neither has a stamp, and neither leaves a
    transaction open (#2653)."""
    connection, _ = store
    repository = SQLiteMetadataReportRepository(connection)
    assert repository.field_effect_waiting_stamp() is not None
    connection.execute(
        "INSERT INTO field_effect_consents(consent_id,current,updated_at,document) "
        "VALUES(?,1,1,'{}')",
        ("effect_consent_" + _digest("waiting-stamp"),),
    )
    connection.commit()
    assert repository.field_effect_waiting_stamp() is None
    assert not connection.in_transaction
    connection.execute("UPDATE field_effect_consents SET current=0")
    connection.commit()
    assert repository.field_effect_waiting_stamp() is not None
    connection.execute("ALTER TABLE owner_links RENAME TO owner_links_unread")
    connection.commit()
    assert repository.field_effect_waiting_stamp() is None
    assert not connection.in_transaction


# The page read after a key keeps the keys that follow it (#2822). The oracle is
# the whole read, whose text `test_lineage_membership_restores_the_1204_text`
# pins, over the same store at the same moment.
def _answered(read: Callable[[], object]) -> object:
    try:
        return read()
    except FieldEffectError as error:
        return f"refused: {error}: {error.__cause__}"


def _whole(
    repository: SQLiteMetadataReportRepository,
    limit: int,
    after: tuple[int, str] | None,
) -> object:
    activity = repository._field_effect_activity
    return _answered(
        lambda: tuple(
            row[0] for row in activity._pending_field_effect_decision_rows(limit, after)
        )
    )


def _page(
    repository: SQLiteMetadataReportRepository,
    limit: int,
    after: tuple[int, str] | None,
) -> object:
    return _answered(
        lambda: repository.pending_field_effect_decision_documents(limit, after)
    )


def _keys(connection: sqlite3.Connection) -> list[tuple[int, str]]:
    """Every pending decision's place in the walk, in its order."""
    activity = SQLiteMetadataReportRepository(connection)._field_effect_activity
    return [
        (row[0], row[1])
        for row in activity._pending_field_effect_decision_rows(100, None, keys=True)
    ]


def _read_page(
    repository: SQLiteMetadataReportRepository,
    limit: int,
    after: tuple[int, str] | None,
) -> tuple[object, int]:
    """A page and how many of its statements scan anything."""
    connection = repository._connection
    pages: list[object] = []
    traced = _traced_selects(
        connection, lambda: pages.append(_page(repository, limit, after))
    )
    return pages[0], sum(
        any("SCAN" in step for step in _plan(connection, statement, ()))
        for statement in traced
    )


def _unguarded(connection: sqlite3.Connection) -> None:
    """Let a test write rows as a damaged file would hold them."""
    connection.commit()
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("PRAGMA ignore_check_constraints=ON")
    for (name,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger'"
    ).fetchall():
        connection.execute(f"DROP TRIGGER {name}")
    connection.commit()


@pytest.fixture
def walked(
    store: tuple[sqlite3.Connection, list[str]],
) -> Iterator[tuple[sqlite3.Connection, sqlite3.Connection]]:
    """The store with a decision pending in each of the five arms, and a second
    connection to it. One case with a description is current for two works, so
    its description is listed twice."""
    connection, _ = store
    _unguarded(connection)
    owner, automatic, cover = (
        row[0]
        for row in connection.execute(
            "SELECT review_case_id FROM cover_considerations WHERE review_case_id IN "
            "(SELECT review_case_id FROM current_review_packages) ORDER BY 1 LIMIT 3"
        )
    )
    for index, (case, table) in enumerate(
        (
            (owner, "owner_authored_descriptions"),
            (automatic, "automatic_description_decisions"),
        )
    ):
        kind = "human" if case == owner else "automatic"
        decision_id = f"{kind}_decision_" + _digest(f"arm-{index}")
        document = {
            "decision_id": decision_id,
            "occurred_at": 5 + index,
            "binding": {
                "policy_generation": connection.execute(
                    "SELECT generation FROM metadata_policy_state"
                ).fetchone()[0]
            },
        }
        columns = "decision_id,review_case_id,candidate_id,idempotency_digest,document"
        values = [
            decision_id,
            case,
            "candidate",
            _digest(decision_id),
            json.dumps(document),
        ]
        if case == owner:
            columns += (
                ",connection_name,library_name,item_id,candidate_document,ordinal,"
                "episode"
            )
            values += ["primary", "books", "described", "{}", "900", "0"]
            connection.execute(
                "INSERT INTO owner_field_answers(connection_name,library_name,item_id,"
                "destination,source,answer_id,ordinal,outcome,value_document,"
                "recorded_at,review_case_id,episode,carry_eligible) VALUES('primary',"
                "'books','described','description','authored_description',?,900,"
                "'accept','null',5,?,0,1)",
                (decision_id, case),
            )
        connection.execute(
            f"INSERT INTO {table}({columns}) VALUES({','.join('?' * len(values))})",
            values,
        )
        connection.execute(
            "INSERT OR REPLACE INTO current_description_decisions VALUES(?,?)",
            (case, decision_id),
        )
    lineage = _lineage_row(connection, owner)
    connection.execute(
        "INSERT INTO current_review_case_lineages VALUES(?,?,?,?,?,?,?,?,?)",
        (*lineage[:2], "second-item", *lineage[3:]),
    )
    consideration, *item = connection.execute(
        "SELECT consideration.consideration_id,lineage.connection_name,"
        "lineage.library_name,lineage.item_id FROM current_cover_considerations "
        "consideration JOIN current_review_case_lineages lineage "
        "USING(review_case_id) WHERE review_case_id=?",
        (cover,),
    ).fetchone()
    cover_id = "automatic_decision_" + _digest("arm-cover")
    present = {
        row[1]: "''"
        for row in connection.execute("PRAGMA table_info(automatic_cover_selections)")
        if row[3]
    }
    present |= {
        "selection_id": "'cover_selection_arm'",
        "decision_id": f"'{cover_id}'",
        "consideration_id": f"'{consideration}'",
        "occurred_at": "7",
        "connection_name": f"'{item[0]}'",
        "library_name": f"'{item[1]}'",
        "item_id": f"'{item[2]}'",
        "document": "json_object('decision_document',json_object("
        f"'decision_id','{cover_id}','occurred_at',7))",
    }
    connection.execute(
        f"INSERT INTO automatic_cover_selections({','.join(present)}) "
        f"VALUES({','.join(present.values())})"
    )
    connection.execute(
        "INSERT OR REPLACE INTO automatic_cover_pointers(connection_name,"
        "library_name,item_id,selection_id) VALUES(?,?,?,'cover_selection_arm')",
        item,
    )
    connection.commit()
    (database,) = (
        row[2] for row in connection.execute("PRAGMA database_list") if row[1] == "main"
    )
    other = sqlite3.connect(database)
    other.execute("PRAGMA foreign_keys=OFF")
    other.execute("PRAGMA ignore_check_constraints=ON")
    try:
        yield connection, other
    finally:
        other.close()


def test_the_key_read_is_the_page_read_but_for_its_columns(
    walked: tuple[sqlite3.Connection, sqlite3.Connection],
) -> None:
    """So every assertion this module makes on the page read's text and plan
    holds of the read that lists the keys."""
    connection, _ = walked
    cursor = _calls(SQLiteMetadataReportRepository(connection))["cursor"]
    (keys,) = (
        statement
        for statement in _traced_selects(connection, cursor)
        if "field_effects" in statement
    )
    connection.execute("BEGIN")
    (page,) = _traced_selects(connection, cursor)
    connection.rollback()
    assert keys != page
    assert _before_2822(keys) == page
    assert _plan(connection, keys, ()) == _plan(connection, page, ())
    repository = SQLiteMetadataReportRepository(connection)
    listed = repository._field_effect_activity._pending_field_effect_decision_rows(
        100, None, keys=True
    )
    assert {row[2] for row in listed} == set(range(5))
    assert {row[3] for row in listed} == {"text"}


@pytest.mark.parametrize("limit", [1, 3, 4])
def test_a_walk_reads_the_library_for_its_first_two_pages_only(
    walked: tuple[sqlite3.Connection, sqlite3.Connection], limit: int
) -> None:
    connection, _ = walked
    keys = _keys(connection)
    assert len(keys) > 12 and len(set(keys)) == len(keys) - 1
    repository = SQLiteMetadataReportRepository(connection)
    after: tuple[int, str] | None = None
    pages: list[object] = []
    reads = []
    while pages[-1:] != [()]:
        page, scans = _read_page(repository, limit, after)
        pages.append(page)
        reads.append(scans)
        assert page == _whole(repository, limit, after)
        assert isinstance(page, tuple)
        if page:
            decision_id = json.loads(page[-1])["decision_id"]
            (after,) = {key for key in keys if key[1] == decision_id}
    assert reads == [1, 1] + [0] * (len(pages) - 2)
    assert len(pages) > 4


def test_a_page_is_the_whole_reads_from_any_cursor(
    walked: tuple[sqlite3.Connection, sqlite3.Connection],
) -> None:
    """A page read again, a cursor inside a page, a walk that restarts, and a
    cursor the kept keys do not hold, before, among or after them."""
    connection, _ = walked
    keys = _keys(connection)
    repository = SQLiteMetadataReportRepository(connection)
    between = (keys[8][0], keys[8][1] + "x")
    for after, scans in (
        (None, 1),
        (keys[5], 1),
        (keys[5], 0),
        (keys[7], 0),
        (None, 1),
        (keys[8], 0),
        (keys[1], 1),
        (keys[6], 0),
        (between, 1),
        (keys[9], 0),
        ((keys[-1][0] + 1, "x"), 1),
        ((keys[-1][0] + 1, "x"), 0),
    ):
        assert _read_page(repository, 3, after) == (
            _whole(repository, 3, after),
            scans,
        ), after
    # A cursor SQLite cannot hold is refused, never read as the walk's end.
    assert _page(repository, 3, keys[-1]) == ()
    with pytest.raises(OverflowError):
        repository.pending_field_effect_decision_documents(3, (2**70, "x"))


@pytest.mark.parametrize("writer", ["own", "other"])
def test_a_commit_by_either_connection_drops_the_kept_keys(
    walked: tuple[sqlite3.Connection, sqlite3.Connection], writer: str
) -> None:
    connection, other = walked
    keys = _keys(connection)
    repository = SQLiteMetadataReportRepository(connection)
    _page(repository, 3, keys[0])
    kept = _page(repository, 3, keys[3])
    source = connection if writer == "own" else other
    _effect(source, "settled", keys[5][1], "{}")
    source.commit()
    page = _page(repository, 3, keys[3])
    assert page == _whole(repository, 3, keys[3])
    assert page != kept
    # A decision that becomes pending ahead of the walk is visited in it.
    source.execute("DELETE FROM field_effects")
    source.commit()
    assert _page(repository, 3, keys[3]) == kept


def test_no_keys_are_kept_from_a_transaction_that_is_undone(
    walked: tuple[sqlite3.Connection, sqlite3.Connection],
) -> None:
    connection, _ = walked
    keys = _keys(connection)
    repository = SQLiteMetadataReportRepository(connection)
    connection.execute("BEGIN")
    _effect(connection, "undone", keys[5][1], "{}")
    inside = _page(repository, 3, keys[3])
    assert inside == _whole(repository, 3, keys[3])
    revision = repository.field_effect_revision()
    connection.rollback()
    # A rollback moves neither number the revision holds.
    assert repository.field_effect_revision() == revision
    after = _page(repository, 3, keys[3])
    assert after == _whole(repository, 3, keys[3])
    assert after != inside


@pytest.mark.parametrize("kept", [False, True], ids=["key-read", "kept"])
def test_a_commit_while_a_page_is_read_leaves_it_to_the_whole_read(
    walked: tuple[sqlite3.Connection, sqlite3.Connection], kept: bool
) -> None:
    """The keys come from before the commit and the documents from after it: a
    page of both is one no single read gives."""
    connection, other = walked
    keys = _keys(connection)
    owned = {
        row[0] for row in connection.execute("SELECT decision_id FROM human_decisions")
    }
    human = [key for key in keys if key[1] in owned][:2]
    first = keys.index(human[0])
    repository = SQLiteMetadataReportRepository(connection)
    if kept:
        _page(repository, 3, (0, "a"))
    after = keys[first - 1] if first else (0, "a")
    committed: list[str] = []

    def commit(statement: str) -> None:
        if statement.startswith("SELECT document") and not committed:
            committed.append(statement)
            _effect(other, "during", human[0][1], "{}")
            other.execute(
                "UPDATE human_decisions SET document='{\"changed\":1}' "
                "WHERE decision_id=?",
                (human[1][1],),
            )
            other.commit()

    connection.set_trace_callback(commit)
    page = _page(repository, 100, after)
    connection.set_trace_callback(None)
    assert committed
    assert page == _whole(repository, 100, after)
    assert isinstance(page, tuple) and '{"changed":1}' in page
    # The keys read before the commit serve no later page.
    assert _page(repository, 1, after) == _whole(repository, 1, after)


@pytest.mark.parametrize(
    ("column", "value"), [("occurred_at", 1.5), ("decision_id", b"human")]
)
def test_keys_of_another_type_are_not_kept(
    walked: tuple[sqlite3.Connection, sqlite3.Connection], column: str, value: object
) -> None:
    """Python and SQLite order only the integers and texts of a sound store
    alike."""
    connection, _ = walked
    keys = _keys(connection)
    connection.execute(
        f"UPDATE human_decisions SET {column}=? WHERE decision_id=?",
        (
            value,
            next(key[1] for key in reversed(keys) if key[1].startswith("human_")),
        ),
    )
    connection.execute(
        "UPDATE owner_field_answers SET answer_id=? WHERE answer_id NOT IN "
        "(SELECT decision_id FROM human_decisions) AND source='human'",
        (value,),
    )
    connection.commit()
    repository = SQLiteMetadataReportRepository(connection)
    listed = repository._field_effect_activity._pending_field_effect_decision_rows(
        100, (0, "a"), keys=True
    )
    assert value in {part for row in listed for part in row[:2]}
    for _ in range(2):
        page = _read_page(repository, 3, (0, "a"))
        assert page == (_whole(repository, 3, (0, "a")), 2)


def test_keys_exhausted_at_their_bound_are_read_again(
    walked: tuple[sqlite3.Connection, sqlite3.Connection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, _ = walked
    keys = _keys(connection)
    monkeypatch.setattr(field_effect_activity, "_PENDING_KEYS_AHEAD", 4)
    repository = SQLiteMetadataReportRepository(connection)
    for index in range(0, len(keys), 3):
        assert _page(repository, 3, keys[index]) == _whole(repository, 3, keys[index])


@pytest.mark.parametrize(
    "lookup",
    ["SELECT document FROM human_decisions WHERE decision_id=?||'x'", "SELECT nothing"],
    ids=["no-row", "refused"],
)
def test_a_key_that_finds_no_document_leaves_the_page_to_the_whole_read(
    walked: tuple[sqlite3.Connection, sqlite3.Connection],
    monkeypatch: pytest.MonkeyPatch,
    lookup: str,
) -> None:
    connection, _ = walked
    monkeypatch.setattr(
        field_effect_activity, "_PENDING_ARM_DOCUMENT_SQL", (lookup,) * 5
    )
    repository = SQLiteMetadataReportRepository(connection)
    page = _page(repository, 3, (0, "a"))
    assert page == _whole(repository, 3, (0, "a"))
    assert isinstance(page, tuple) and len(page) == 3


def test_a_revision_that_cannot_be_read_leaves_the_page_to_the_whole_read(
    walked: tuple[sqlite3.Connection, sqlite3.Connection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection, _ = walked
    repository = SQLiteMetadataReportRepository(connection)

    def unread() -> tuple[int, int]:
        raise FieldEffectError("unread")

    monkeypatch.setattr(
        repository._field_effect_activity, "_activity_projection_revision", unread
    )
    assert _page(repository, 3, (0, "a")) == _whole(repository, 3, (0, "a"))


def test_a_damaged_description_refuses_only_the_reads_that_follow_a_key(
    walked: tuple[sqlite3.Connection, sqlite3.Connection],
) -> None:
    """With a cursor SQLite reads a description's time before it asks whether
    the record names it, so the first page answers where the second refuses:
    keys listed by the first would serve pages the whole read refuses."""
    connection, _ = walked
    keys = _keys(connection)
    connection.execute("UPDATE owner_authored_descriptions SET document='{not'")
    connection.execute(
        "DELETE FROM owner_field_answers WHERE destination='description'"
    )
    connection.commit()
    repository = SQLiteMetadataReportRepository(connection)
    first = _page(repository, 3, None)
    assert first == _whole(repository, 3, None)
    assert isinstance(first, tuple) and len(first) == 3
    for _ in range(2):
        second = _page(repository, 3, keys[2])
        assert second == _whole(repository, 3, keys[2])
        assert second == "refused: persistence: malformed JSON"


def test_kept_keys_belong_to_one_repository(
    walked: tuple[sqlite3.Connection, sqlite3.Connection], tmp_path: Path
) -> None:
    """Two stores can stand at the same revision numbers."""
    connection, _ = walked
    keys = _keys(connection)
    with sqlite3.connect(tmp_path / "copy.sqlite3") as copy:
        connection.backup(copy)
        copy.execute("DELETE FROM human_decisions WHERE decision_id=?", (keys[9][1],))
        copy.execute("DELETE FROM automatic_decisions")
    copy.close()
    reopened = []
    for path in ("application.sqlite3", "copy.sqlite3"):
        reader = sqlite3.connect(tmp_path / path)
        repository = SQLiteMetadataReportRepository(reader)
        assert repository.field_effect_revision()[1] == 0
        for after in keys[:9:2]:
            assert _page(repository, 3, after) == _whole(repository, 3, after)
        reopened.append(reader)
    for reader in reopened:
        reader.close()
