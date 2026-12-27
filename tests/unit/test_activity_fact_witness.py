"""Exactness of the incremental Activity witness and its rolling re-verification.

ADR-0082 as amended by #1200 admits trigger-enforced append-only tables from
their high-water mark and re-verifies a bounded slice of retained rows on every
changed revision. Each oracle here compares the incremental store with a full
witness of the same bytes, and the borrower's pages with the canonical
projection, across every mutation route the amendment names.
"""

from __future__ import annotations

import ast
import json
import math
import os
import re
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence import activity_facts, schema
from mechanical_librarian.adapters.persistence.activity_facts import (
    _TABLES,
    ActivityFactStore,
    _append_only,
    _shape,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.schema import _register_casefold
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.activity_seed import SEED_NOW, _report, seed_activity
from tests.support.audiobook_reports import synthetic_audiobook_isbn_reason_report
from tests.support.field_effects import (  # noqa: F401
    _EffectEnvironment,
    effects,
)

# A small slice makes the lap long enough to observe on a seeded ledger.
SLICE = 4
MUTABLE = (
    "field_effect_no_changes",
    "field_effects",
    "description_advice_attempts",
    "metadata_policy_transitions",
    "metadata_policy_resolutions",
    "current_cover_considerations",
)
QUERIES = (
    (None, "all", 90, 1, 25),
    ("title", "all", 90, 1, 25),
    ("no readable match", "all", 30, 1, 100),
    (None, "review", 7, 100, 25),
    (None, "policy", 30, 1, 50),
    (None, "metadata", 90, 1, 100),
    (None, "safety", 90, 1, 25),
    (None, "unknown", 90, 1, 25),
    (None, "all", 90, 2, 25),
    (None, "all", 3, 1, 25),
)


def _outcome(call: Callable[[], object]) -> object:
    try:
        return call()
    except Exception as error:  # noqa: BLE001 - a refusal is a compared result.
        return ("refused", type(error), str(error))


def _pages(
    repository: SQLiteMetadataReportRepository,
    queries: tuple[tuple[str | None, str, int, int, int], ...] = QUERIES,
) -> list[object]:
    application = ContinuousGuardedApplication(
        repository,
        {},
        {},
        PersistedFieldEffectAuthority(repository),
        (("primary", "books"),),
        lambda: SEED_NOW + 2 * 86_400,
        lambda *_: None,
        activity_only=True,
    )

    def read(query: tuple[str | None, str, int, int, int]) -> object:
        search, event_type, range_days, page, page_size = query
        return _outcome(
            lambda: application.activity(
                search=search,
                event_type=event_type,
                range_days=range_days,
                page=page,
                page_size=page_size,
            )
        )

    return [read(query) for query in queries]


def _facts_path(path: Path) -> Path:
    """A new facts file beside the application database ``path``."""
    return path.with_name(f"facts-{uuid.uuid4().hex}.sqlite")


def _full_witness(path: Path) -> activity_facts._Contents:
    """Witness every row of the current bytes, independent of any projection."""
    facts = _facts_path(path)
    store = ActivityFactStore(facts)
    try:
        return _witness_refresh(store, path)
    finally:
        store.close()
        facts.unlink(missing_ok=True)


@dataclass
class _Ledger:
    path: Path
    root: SQLiteMetadataReportRepository
    reader: SQLiteMetadataReportRepository
    canonical: SQLiteMetadataReportRepository
    store: ActivityFactStore

    def snapshot(self) -> activity_facts._Contents:
        contents = self.store.contents()
        assert contents is not None
        return contents

    def commit(self) -> None:
        """Move the revision with an ordinary commit to a mutable source."""
        self.root._connection.execute(
            "UPDATE metadata_policy_transitions SET updated_at=updated_at+1 "
            "WHERE generation=(SELECT min(generation) FROM metadata_policy_transitions)"
        )
        self.root._connection.commit()

    def read(self) -> None:
        _outcome(
            lambda: self.reader.field_effect_activity_page(
                search=None, event_type="all", occurred_after=0, page=1, page_size=25
            )
        )

    def serving(self) -> bool:
        return self.reader._field_effect_activity._activity_facts is not None

    def exact(self) -> bool:
        """The borrower no longer serves anything a full witness would not."""
        return not self.serving() or (
            self.snapshot().witnesses == _full_witness(self.path).witnesses
        )

    def assert_exact(self) -> None:
        assert _pages(self.reader) == _pages(self.canonical)
        if self.serving():
            current, full = self.snapshot(), _full_witness(self.path)
            assert current.witnesses == full.witnesses
            assert current.marks == full.marks
            assert current.change_marks == full.change_marks
            assert set(current.witnesses) == set(_TABLES)
            facts = _facts_path(self.path)
            fresh = ActivityFactStore(facts)
            borrower = open_repository(
                self.path, create=False, authority=self.root.authority
            )
            try:
                borrower.configure_activity_page_reader(fresh)
                borrower.initialize_activity_facts()
                assert _pages(borrower) == _pages(self.canonical)
                rebuilt = fresh.contents()
                assert rebuilt is not None
                assert current.facts == rebuilt.facts
                assert current.ordered == rebuilt.ordered
            finally:
                borrower.close()
                fresh.close()
                facts.unlink(missing_ok=True)

    def new_store(self) -> ActivityFactStore:
        return ActivityFactStore(_facts_path(self.path))

    def admitted_rows(self) -> int:
        """The rows one lap of the sweep re-verifies."""
        snapshot = self.snapshot()
        return sum(
            count
            for marks in (snapshot.marks, snapshot.change_marks)
            for _, count in marks.values()
        )

    def advance_into(self, table: str) -> int:
        """Refresh until the cursor has just re-verified a row of ``table``."""
        for _ in range(4 * self.admitted_rows()):
            index, after, _ = self.store._cursor
            if _TABLES[index] == table and after is not None:
                assert type(after) is int
                return after
            self.commit()
            self.read()
        raise AssertionError("the re-verification cursor never reached the table")

    def detect(self, bound: int, *, idle: bool = False) -> int:
        """Read until exact; return how many reads detection took.

        ``idle`` reads without any write, so every read sees an unchanged
        revision and only the sweep inside the read can find the change.
        """
        for refreshes in range(1, bound + 1):  # noqa: B007 - read after the loop.
            if not idle:
                self.commit()
            self.read()
            if self.exact():
                return refreshes
        raise AssertionError(f"not detected within {bound} refreshes")


@pytest.fixture
def ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Ledger]:
    monkeypatch.setattr(activity_facts, "_REVERIFY_ROWS", SLICE)
    seeded = seed_activity(tmp_path)
    root = seeded.repository
    path = tmp_path / "activity.sqlite"
    reader = open_repository(path, create=False, authority=root.authority)
    canonical = open_repository(path, create=False, authority=root.authority)
    store = ActivityFactStore(tmp_path / "activity-facts.sqlite")
    reader.configure_activity_page_reader(store)
    value = _Ledger(path, root, reader, canonical, store)
    try:
        reader.initialize_activity_facts()
        value.read()
        value.assert_exact()
        yield value
    finally:
        reader.close()
        canonical.close()
        root.close()


def _raw(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, isolation_level=None)
    # A writer of an Attention input reads the record's pins (ADR-0108).
    _register_casefold(connection)
    return connection


def _drop_trigger(path: Path, name: str) -> str:
    """Remove a trigger through writable_schema, leaving schema_version alone."""
    connection = _raw(path)
    try:
        before = connection.execute("PRAGMA schema_version").fetchone()
        sql = connection.execute(
            "SELECT sql FROM sqlite_schema WHERE type='trigger' AND name=?", (name,)
        ).fetchone()[0]
        connection.execute("PRAGMA writable_schema=ON")
        connection.execute("DELETE FROM sqlite_schema WHERE name=?", (name,))
        connection.execute("PRAGMA writable_schema=OFF")
        assert connection.execute("PRAGMA schema_version").fetchone() == before
        return cast(str, sql)
    finally:
        connection.close()


def _restore_trigger(path: Path, name: str, table: str, sql: str) -> None:
    connection = _raw(path)
    try:
        before = connection.execute("PRAGMA schema_version").fetchone()
        connection.execute("PRAGMA writable_schema=ON")
        connection.execute(
            "INSERT INTO sqlite_schema VALUES('trigger',?,?,0,?)", (name, table, sql)
        )
        connection.execute("PRAGMA writable_schema=OFF")
        assert connection.execute("PRAGMA schema_version").fetchone() == before
    finally:
        connection.close()


def _event_row(ledger: _Ledger, rowid: int) -> list[object]:
    return list(
        ledger.root._connection.execute(
            "SELECT event_id,plan_id,sequence,kind,occurred_at,document "
            "FROM field_effect_events WHERE rowid=?",
            (rowid,),
        ).fetchone()
    )


def _changed_document(document: object) -> str:
    value = json.loads(cast(str, document))
    value["oracle"] = True
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _record_decision(
    root: SQLiteMetadataReportRepository, index: int, occurred_at: int | None = None
) -> None:
    """Admit a new report, case and owner choice through supported seams."""
    report = _report(f"Oracle title {index}", f"oracle-book-{index}", "3", "4")
    root.publish(report, lambda: True)
    policy = root.current_resolved_metadata_policy(report.target.library)
    assert policy is not None
    proposal_set = evaluate_report(
        report, policy.resolved_id, human_review_destinations(policy)
    )
    root.publish_proposal(proposal_set)
    case = ReviewCase.create_from_data(
        json.loads(
            root.get_review_case(
                json.loads(root.admit_review_case(proposal_set))["review_case_id"]
            )
        )["case"]
    )
    proposal = next(
        value
        for value in case.proposals
        if value["result"]["outcome"] == "unresolved_choice"
    )
    root.record_human_decision(
        HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination=str(proposal["destination"]),
            actor="owner",
            outcome="keep_current",
            selected_value=None,
            idempotency_key=f"oracle-owner-choice-{index:04d}",
            occurred_at=SEED_NOW + index * 90 if occurred_at is None else occurred_at,
        )
    )


def test_classification_is_derived_from_the_live_refusal_triggers(
    ledger: _Ledger,
) -> None:
    connection = ledger.root._connection
    shapes = {table: _shape(connection, table) for table in _TABLES}
    derived = _append_only(connection, shapes)
    assert derived == set(_TABLES) - set(MUTABLE)
    assert set(ledger.snapshot().marks) == derived
    sql = _drop_trigger(ledger.path, "field_effect_events_no_delete")
    assert _append_only(connection, shapes) == derived - {"field_effect_events"}
    _restore_trigger(
        ledger.path, "field_effect_events_no_delete", "field_effect_events", sql
    )


def test_supported_inserts_are_admitted_incrementally_and_exactly(
    ledger: _Ledger,
) -> None:
    before = ledger.snapshot()
    for index in range(3):
        _record_decision(ledger.root, index)
        ledger.read()
        ledger.assert_exact()
    after = ledger.snapshot()
    assert after.marks["human_decision_events"] == (
        before.marks["human_decision_events"][0] + 3,
        before.marks["human_decision_events"][1] + 3,
    )
    # Retained rows keep their admitted witnesses.
    for key, witness in before.witnesses["field_effect_events"].items():
        assert after.witnesses["field_effect_events"][key] == witness


def test_insert_or_replace_silent_delete_is_detected_at_the_next_refresh(
    ledger: _Ledger,
) -> None:
    row = _event_row(ledger, 1)
    row[5] = _changed_document(row[5])
    ledger.root._connection.execute(
        "INSERT OR REPLACE INTO field_effect_events VALUES (?,?,?,?,?,?)", row
    )
    ledger.root._connection.commit()
    ledger.read()
    assert ledger.exact()
    ledger.assert_exact()


@pytest.mark.parametrize("table", ("field_effect_events", "human_decision_events"))
def test_deletion_is_detected_by_the_count_at_the_next_refresh(
    ledger: _Ledger, table: str
) -> None:
    sql = _drop_trigger(ledger.path, f"{table}_no_delete")
    raw = _raw(ledger.path)
    try:
        raw.execute(f"DELETE FROM {table} WHERE rowid=(SELECT min(rowid) FROM {table})")
    finally:
        raw.close()
    _restore_trigger(ledger.path, f"{table}_no_delete", table, sql)
    ledger.commit()
    ledger.read()
    assert ledger.exact()
    ledger.assert_exact()


def test_mutable_tables_are_rewitnessed_in_full(ledger: _Ledger) -> None:
    raw = _raw(ledger.path)
    try:
        raw.execute(
            "DELETE FROM metadata_policy_transitions WHERE generation="
            "(SELECT max(generation) FROM metadata_policy_transitions)"
        )
    finally:
        raw.close()
    ledger.read()
    assert ledger.exact()
    ledger.assert_exact()


def _replace_in_place(ledger: _Ledger, rowid: int) -> None:
    row = _event_row(ledger, rowid)
    row[5] = _changed_document(row[5])
    ledger.root._connection.execute(
        "REPLACE INTO field_effect_events"
        "(rowid,event_id,plan_id,sequence,kind,occurred_at,document) "
        "VALUES (?,?,?,?,?,?,?)",
        (rowid, *row),
    )
    ledger.root._connection.commit()


def _corrupt_bytes(ledger: _Ledger, rowid: int) -> None:
    document = cast(str, _event_row(ledger, rowid)[5]).encode()
    raw = ledger.path.read_bytes()
    # A free page can retain an earlier copy; overwrite every copy.
    offsets = [offset for offset in range(len(raw)) if raw.startswith(document, offset)]
    assert offsets
    descriptor = os.open(ledger.path, os.O_WRONLY)
    try:
        for offset in offsets:
            os.pwrite(descriptor, b"0" + b" " * (len(document) - 1), offset)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _bypass_trigger(ledger: _Ledger, rowid: int) -> None:
    name = "field_effect_events_no_update"
    sql = _drop_trigger(ledger.path, name)
    raw = _raw(ledger.path)
    try:
        document = raw.execute(
            "SELECT document FROM field_effect_events WHERE rowid=?", (rowid,)
        ).fetchone()[0]
        raw.execute(
            "UPDATE field_effect_events SET document=? WHERE rowid=?",
            (_changed_document(document), rowid),
        )
    finally:
        raw.close()
    _restore_trigger(ledger.path, name, "field_effect_events", sql)


def _blob_write(ledger: _Ledger, rowid: int) -> None:
    raw = _raw(ledger.path)
    try:
        with raw.blobopen("field_effect_events", "document", rowid) as blob:
            blob.seek(0)
            blob.write(b"[")
    finally:
        raw.close()


def _replace_at(target: int, *, new_key: bool) -> Callable[[_Ledger, int], None]:
    """REPLACE the row at ``rowid`` into an unused rowid at or below the mark.

    A primary-key conflict moves the same key with a changed document; a
    UNIQUE(plan_id, sequence) conflict moves a new key. Either silently deletes
    the original row, so the mark and count both stay where they were.
    """

    def mutate(ledger: _Ledger, rowid: int) -> None:
        row = _event_row(ledger, rowid)
        row[5] = _changed_document(row[5])
        if new_key:
            row[0] = f"effect_event_{target + 1000:064x}"
        ledger.root._connection.execute(
            "INSERT OR REPLACE INTO field_effect_events"
            "(rowid,event_id,plan_id,sequence,kind,occurred_at,document) "
            "VALUES (?,?,?,?,?,?,?)",
            (target, *row),
        )
        ledger.root._connection.commit()

    return mutate


@pytest.mark.parametrize(
    "mutation",
    (
        _replace_in_place,
        _corrupt_bytes,
        _bypass_trigger,
        _blob_write,
        _replace_at(0, new_key=False),
        _replace_at(-1, new_key=False),
        _replace_at(0, new_key=True),
        _replace_at(-7, new_key=True),
    ),
    ids=(
        "replace_rowid",
        "raw_bytes",
        "writable_schema_bypass",
        "blob_io",
        "replace_key_into_rowid_zero",
        "replace_key_into_negative_rowid",
        "replace_new_key_into_rowid_zero",
        "replace_new_key_into_negative_rowid",
    ),
)
@pytest.mark.parametrize("idle", (False, True), ids=("changed", "idle"))
def test_in_place_change_is_detected_by_the_rolling_sweep_within_its_bound(
    ledger: _Ledger, mutation: Callable[[_Ledger, int], None], idle: bool
) -> None:
    rowid = ledger.advance_into("field_effect_events")
    bound = math.ceil(ledger.admitted_rows() / SLICE)
    marks = ledger.snapshot().marks
    mutation(ledger, rowid)
    # The worst case: the cursor has just passed the changed row, so neither
    # the mark nor the count can see it and a whole lap is needed. Raw bytes
    # move no SQL revision, so without a commit they meet the identity refusal.
    if not idle or mutation is _corrupt_bytes:
        ledger.commit()
    ledger.read()
    assert ledger.snapshot().marks == marks
    assert ledger.serving() and not ledger.exact()
    # The idle case writes nothing more: the change is an invalid document, so
    # detection falls back to the canonical projection.
    detected = 1 + ledger.detect(bound - 1, idle=idle)
    assert 1 < detected <= bound
    ledger.assert_exact()


def test_clean_unchanged_reads_advance_only_the_cursor(
    ledger: _Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A clean idle slice keeps the published version and facts; it renders
    only the next few stored facts again, and they agree (ADR-0117)."""
    ledger.commit()
    ledger.read()
    published = ledger.snapshot()
    projection = ledger.reader._field_effect_activity
    stamp = projection._activity_fact_stamp
    projected: list[set[object]] = []
    project = projection._project_activity_facts

    def recorded(candidates: set[activity_facts.Candidate]) -> object:
        projected.append(set(candidates))
        return project(candidates)

    monkeypatch.setattr(projection, "_project_activity_facts", recorded)
    for _ in range(math.ceil(ledger.admitted_rows() / SLICE) + 1):
        before = ledger.store._cursor
        ledger.read()
        assert ledger.store._cursor != before
        assert ledger.snapshot().version == published.version
        assert projection._activity_fact_stamp == stamp
    assert projected
    for candidates in projected:
        assert len(candidates) <= activity_facts._RERENDER_FACTS
        assert candidates <= published.facts.keys()
    assert ledger.snapshot().facts == published.facts
    ledger.assert_exact()


def test_racing_unchanged_reads_advance_the_cursor_once(
    ledger: _Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A borrower that loses the cursor race skips; it publishes nothing."""
    second = open_repository(ledger.path, create=False, authority=ledger.root.authority)
    try:
        second.configure_activity_page_reader(ledger.store)
        second.initialize_activity_facts()
        ledger.commit()
        ledger.read()
        _pages(second)
        published = ledger.snapshot()
        stamps = [
            borrower._field_effect_activity._activity_fact_stamp
            for borrower in (ledger.reader, second)
        ]
        reverify = activity_facts._reverify
        won: list[activity_facts.Cursor] = []

        def racing(*args: object) -> object:
            if not won:
                won.append(ledger.store._cursor)
                # The second borrower sweeps this slice and the next one first,
                # so a blind write of the stale result would move the cursor back.
                for _ in range(2):
                    second.field_effect_activity_page(
                        search=None,
                        event_type="all",
                        occurred_after=0,
                        page=1,
                        page_size=25,
                    )
                won.append(ledger.store._cursor)
            return reverify(*args)  # type: ignore[arg-type]

        monkeypatch.setattr(activity_facts, "_reverify", racing)
        ledger.read()
        assert won[0] != won[1] == ledger.store._cursor
        assert ledger.snapshot().version == published.version
        assert stamps == [
            borrower._field_effect_activity._activity_fact_stamp
            for borrower in (ledger.reader, second)
        ]
    finally:
        second.close()


def test_changed_refresh_keeps_a_cursor_advanced_while_it_ran(
    ledger: _Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unchanged reads that sweep during a changed refresh are not undone."""
    store = ledger.new_store()
    published = _witness_refresh(store, ledger.path)
    ledger.commit()
    reverify = activity_facts._reverify
    advanced: list[activity_facts.Cursor] = []

    def racing(*args: object) -> object:
        if not advanced:
            advanced.append(store._cursor)
            for _ in range(2):
                unchanged = _refresh_once(
                    store, ledger.path, unchanged=published.version
                )
                assert unchanged.version == published.version
            advanced.append(store._cursor)
        return reverify(*args)  # type: ignore[arg-type]

    monkeypatch.setattr(activity_facts, "_reverify", racing)
    current = _witness_refresh(store, ledger.path)
    assert current.version != published.version
    assert advanced[0] != advanced[1] == store._cursor


def test_appends_cannot_hold_the_sweep_in_one_table(ledger: _Ledger) -> None:
    """Rows admitted after the cursor entered a table wait for the next lap."""
    table = "field_effect_events"
    store = ledger.new_store()
    snapshot = _witness_refresh(store, ledger.path)
    for _ in range(4 * ledger.admitted_rows()):
        if _TABLES[store._cursor[0]] == table and store._cursor[1] is not None:
            break
        snapshot = _witness_refresh(store, ledger.path)
    rows = snapshot.marks[table][1]
    source = _event_row(ledger, 1)
    for lap in range(math.ceil(rows / SLICE) + 1):
        # Each refresh admits a whole slice of new rows into the same table.
        for offset in range(SLICE):
            sequence = 1000 + lap * SLICE + offset
            ledger.root._connection.execute(
                "INSERT INTO field_effect_events"
                "(event_id,plan_id,sequence,kind,occurred_at,document) "
                "VALUES (?,?,?,?,?,?)",
                (f"effect_event_{sequence:064x}", source[1], sequence, *source[3:]),
            )
        ledger.root._connection.commit()
        _witness_refresh(store, ledger.path)
        if _TABLES[store._cursor[0]] != table:
            return
    raise AssertionError("appends held the re-verification sweep in one table")


def test_a_row_appended_inside_its_table_is_reverified_within_two_laps(
    ledger: _Ledger,
) -> None:
    """The entry ceiling defers a row appended behind the cursor a lap (#1218)."""
    table = "field_effect_events"
    store = ledger.new_store()
    _witness_refresh(store, ledger.path)
    for _ in range(4 * ledger.admitted_rows()):
        if _TABLES[store._cursor[0]] == table and store._cursor[1] is not None:
            break
        _witness_refresh(store, ledger.path)
    else:
        raise AssertionError("the re-verification cursor never reached the table")
    source = _event_row(ledger, 1)
    ledger.root._connection.execute(
        "INSERT INTO field_effect_events"
        "(event_id,plan_id,sequence,kind,occurred_at,document) "
        "VALUES (?,?,?,?,?,?)",
        (f"effect_event_{999:064x}", source[1], 999, *source[3:]),
    )
    ledger.root._connection.commit()
    rowid = ledger.root._connection.execute(
        f"SELECT max(rowid) FROM {table}"
    ).fetchone()[0]
    snapshot = _witness_refresh(store, ledger.path)
    assert snapshot.witnesses == _full_witness(ledger.path).witnesses
    lap = math.ceil(sum(count for _, count in snapshot.marks.values()) / SLICE)
    _replace_in_place(ledger, rowid)
    for _ in range(2 * lap):
        if (
            _witness_refresh(store, ledger.path).witnesses
            == _full_witness(ledger.path).witnesses
        ):
            return
    raise AssertionError("an appended row waited longer than two laps")


def test_sweep_covers_rowid_zero_from_its_first_refresh(ledger: _Ledger) -> None:
    """The cursor starts at a table's start, not at rowid zero."""
    # The fixture's own reads have advanced its sweep, so construct afresh.
    borrower = open_repository(
        ledger.path, create=False, authority=ledger.root.authority
    )
    try:
        fresh = _Ledger(
            ledger.path, ledger.root, borrower, ledger.canonical, ledger.new_store()
        )
        borrower.configure_activity_page_reader(fresh.store)
        borrower.initialize_activity_facts()
        table = _TABLES[0]
        connection = ledger.root._connection
        names = [row[1] for row in connection.execute(f"PRAGMA table_info({table})")]
        row = list(
            connection.execute(
                f"SELECT {','.join(names)} FROM {table} ORDER BY rowid LIMIT 1"
            ).fetchone()
        )
        row[names.index("content_digest")] = "f" * 64
        connection.execute(
            f"INSERT OR REPLACE INTO {table}(rowid,{','.join(names)}) "
            f"VALUES (0,{','.join('?' * len(names))})",
            row,
        )
        connection.commit()
        assert _full_witness(ledger.path).marks[table] == fresh.snapshot().marks[table]
        assert fresh.serving() and not fresh.exact()
        # Construction leaves the cursor at the first table's start, so the
        # first refresh re-verifies rowid zero before any other row.
        assert fresh.detect(1) == 1
        fresh.assert_exact()
    finally:
        borrower.close()


def test_trigger_removal_without_restoration_rewitnesses_the_table(
    ledger: _Ledger,
) -> None:
    rowid = ledger.advance_into("field_effect_events")
    _drop_trigger(ledger.path, "field_effect_events_no_update")
    raw = _raw(ledger.path)
    try:
        document = raw.execute(
            "SELECT document FROM field_effect_events WHERE rowid=?", (rowid,)
        ).fetchone()[0]
        raw.execute(
            "UPDATE field_effect_events SET document=? WHERE rowid=?",
            (_changed_document(document), rowid),
        )
    finally:
        raw.close()
    ledger.commit()
    ledger.read()
    assert "field_effect_events" not in ledger.snapshot().marks or not ledger.serving()
    assert ledger.exact()
    ledger.assert_exact()


def test_schema_drift_serves_the_canonical_projection(ledger: _Ledger) -> None:
    ledger.root._connection.execute(
        "CREATE INDEX activity_oracle_drift ON field_effect_events(kind)"
    )
    ledger.root._connection.commit()
    ledger.read()
    assert not ledger.serving()
    ledger.assert_exact()


@pytest.mark.parametrize("changed", (True, False), ids=("changed", "identical"))
def test_new_borrower_generation_witnesses_every_row_itself(
    ledger: _Ledger, changed: bool
) -> None:
    """A table recreated with identical DDL and rowids cannot hide a change."""
    raw = _raw(ledger.path)
    try:
        ddl = raw.execute(
            "SELECT sql FROM sqlite_schema WHERE tbl_name='field_effect_events' "
            "AND sql IS NOT NULL ORDER BY type='table' DESC"
        ).fetchall()
        rows = raw.execute("SELECT rowid,* FROM field_effect_events").fetchall()
        raw.execute("BEGIN")
        raw.execute("DROP TABLE field_effect_events")
        for (sql,) in ddl:
            raw.execute(sql)
        for index, row in enumerate(rows):
            values = list(row)
            if changed and index == 0:
                values[6] = _changed_document(values[6])
            raw.execute(
                "INSERT INTO field_effect_events"
                "(rowid,event_id,plan_id,sequence,kind,occurred_at,document) "
                "VALUES (?,?,?,?,?,?,?)",
                values,
            )
        raw.execute("COMMIT")
    finally:
        raw.close()
    ledger.read()
    assert not ledger.serving()
    published = ledger.snapshot()
    borrower = open_repository(
        ledger.path, create=False, authority=ledger.root.authority
    )
    try:
        borrower.configure_activity_page_reader(ledger.store)
        borrower.initialize_activity_facts()
        # The full witness finds the changed event and reprojects it; that
        # event no longer validates, so the borrower serves the canonical
        # path. Admission from the marks would have served the old fact.
        assert _pages(borrower) == _pages(ledger.canonical)
        serving = borrower._field_effect_activity._activity_facts is not None
        assert serving is not changed
        if serving:
            # Every witness agrees with the stored one: nothing is reprojected
            # and every stored fact is kept.
            assert ledger.snapshot().facts == published.facts
            assert ledger.snapshot().witnesses == published.witnesses
            assert published.witnesses == _full_witness(ledger.path).witnesses
    finally:
        borrower.close()


def _bypassing_triggers(
    path: Path, change: Callable[[sqlite3.Connection], None]
) -> None:
    """Run ``change`` with every trigger removed, then restore them unchanged."""
    raw = _raw(path)
    try:
        triggers = raw.execute(
            "SELECT name,tbl_name FROM sqlite_schema WHERE type='trigger'"
        ).fetchall()
    finally:
        raw.close()
    removed = [(name, table, _drop_trigger(path, name)) for name, table in triggers]
    raw = _raw(path)
    try:
        change(raw)
    finally:
        raw.close()
    for name, table, sql in removed:
        _restore_trigger(path, name, table, sql)


# Rowid zero and negative rowids are reachable only by an explicit rowid.
LOW_ROWIDS = (("human_decision_events", 0), ("human_decisions", -5))


def _move_newest(path: Path, moves: tuple[tuple[str, int], ...]) -> None:
    def move(raw: sqlite3.Connection) -> None:
        for table, rowid in moves:
            raw.execute(
                f"UPDATE {table} SET rowid=? "
                f"WHERE rowid=(SELECT max(rowid) FROM {table})",
                (rowid,),
            )

    _bypassing_triggers(path, move)


def _alternative(
    tmp_path: Path, occurred_at: int, moves: tuple[tuple[str, int], ...] = ()
) -> Path:
    """The same seeded ledger with its newest owner choice made at another time."""
    root = tmp_path / "alternative"
    root.mkdir(mode=0o700)
    seeded = seed_activity(root)
    _record_decision(seeded.repository, 0, occurred_at)
    seeded.repository.close()
    path = root / "activity.sqlite"
    _move_newest(path, moves)
    return path


def _transplant(target: Path, source: Path) -> None:
    """Give every differing table the source's rows, rowids and schema version kept.

    The rows are valid product facts, so only an in-place witness check can
    tell them from the rows they replace: mark, count and keys all agree.
    """

    def copy(raw: sqlite3.Connection) -> None:
        raw.execute("ATTACH ? AS alternative", (str(source),))
        raw.execute("BEGIN")
        for table, without_rowid in raw.execute(
            "SELECT name,wr FROM pragma_table_list "
            "WHERE schema='main' AND type='table' AND name NOT GLOB 'sqlite_*'"
        ).fetchall():
            names = [row[1] for row in raw.execute(f"PRAGMA table_info({table})")]
            columns = ",".join(names if without_rowid else ["rowid", *names])
            rows = [
                raw.execute(
                    f"SELECT {columns} FROM {schema}.{table} ORDER BY {columns}"
                ).fetchall()
                for schema in ("main", "alternative")
            ]
            if rows[0] != rows[1]:
                raw.execute(f"DELETE FROM main.{table}")
                raw.execute(
                    f"INSERT INTO main.{table}({columns}) "
                    f"SELECT {columns} FROM alternative.{table}"
                )
        raw.execute("COMMIT")
        raw.execute("DETACH alternative")

    _bypassing_triggers(target, copy)


def _occurred(pages: list[object]) -> set[int]:
    return {
        event["occurred_at"]
        for page in pages
        if isinstance(page, dict)
        for event in page["events"]
    }


@pytest.mark.parametrize("idle", (False, True), ids=("changed", "idle"))
@pytest.mark.parametrize("moves", ((), LOW_ROWIDS), ids=("retained", "low_rowids"))
def test_valid_in_place_change_keeps_serving_and_the_sweep_admits_it(
    ledger: _Ledger, tmp_path: Path, moves: tuple[tuple[str, int], ...], idle: bool
) -> None:
    """Detection must reproject a valid change, not merely fall back."""
    _record_decision(ledger.root, 0, SEED_NOW + 100)
    _move_newest(ledger.path, moves)
    ledger.commit()
    ledger.read()
    ledger.assert_exact()
    marks = ledger.snapshot().marks
    _transplant(ledger.path, _alternative(tmp_path, SEED_NOW + 777, moves))
    if not idle:
        ledger.commit()
    ledger.read()
    assert ledger.serving() and ledger.snapshot().marks == marks
    assert not ledger.exact()
    ledger.detect(math.ceil(ledger.admitted_rows() / SLICE), idle=idle)
    assert ledger.serving()
    ledger.assert_exact()
    occurred = _occurred(_pages(ledger.reader))
    assert SEED_NOW + 777 in occurred and SEED_NOW + 100 not in occurred


def test_new_generation_admits_a_valid_change_behind_schema_drift(
    ledger: _Ledger, tmp_path: Path
) -> None:
    _record_decision(ledger.root, 0, SEED_NOW + 100)
    ledger.read()
    ledger.assert_exact()
    _transplant(ledger.path, _alternative(tmp_path, SEED_NOW + 777))
    ledger.root._connection.execute(
        "CREATE INDEX activity_oracle_drift ON field_effect_events(kind)"
    )
    ledger.root._connection.commit()
    ledger.read()
    assert not ledger.serving()
    borrower = open_repository(
        ledger.path, create=False, authority=ledger.root.authority
    )
    try:
        borrower.configure_activity_page_reader(ledger.store)
        borrower.initialize_activity_facts()
        # The full witness against the previous snapshot reprojects the
        # changed rows and serves them; admission from the marks would not.
        assert borrower._field_effect_activity._activity_facts is not None
        assert ledger.snapshot().witnesses == _full_witness(ledger.path).witnesses
        pages = _pages(borrower)
        assert pages == _pages(ledger.canonical)
        occurred = _occurred(pages)
        assert SEED_NOW + 777 in occurred and SEED_NOW + 100 not in occurred
    finally:
        borrower.close()


def test_trigger_changes_move_only_the_marks_and_keep_the_facts(
    ledger: _Ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    table = "field_effect_events"
    published = ledger.snapshot()
    projection = ledger.reader._field_effect_activity
    projected: list[object] = []
    project = projection._project_activity_facts

    def recorded(candidates: set[activity_facts.Candidate]) -> object:
        projected.append(candidates)
        return project(candidates)

    monkeypatch.setattr(projection, "_project_activity_facts", recorded)
    # Each writable_schema commit moves the revision without changing a row.
    sql = _drop_trigger(ledger.path, f"{table}_no_delete")
    ledger.read()
    dropped = ledger.snapshot()
    assert table not in dropped.marks
    _restore_trigger(ledger.path, f"{table}_no_delete", table, sql)
    ledger.read()
    restored = ledger.snapshot()
    assert restored.marks == _full_witness(ledger.path).marks == published.marks
    # Only the marks moved: no fact is rendered again or replaced.
    for snapshot in (dropped, restored):
        assert snapshot.facts == published.facts
    assert not projected
    ledger.assert_exact()


def test_unchanged_revision_with_changed_file_identity_refuses(
    ledger: _Ledger,
) -> None:
    ledger.commit()
    ledger.read()
    status = os.stat(ledger.path)
    os.utime(ledger.path, ns=(status.st_atime_ns, status.st_mtime_ns + 1_000_000))
    with pytest.raises(FieldEffectError, match="^persistence$"):
        ledger.reader.field_effect_activity_page(
            search=None, event_type="all", occurred_after=0, page=1, page_size=25
        )


def _gap_insert(ledger: _Ledger, rowid: int, source: int, index: int) -> None:
    """Insert a new event into a rowid gap below the mark."""
    row = _event_row(ledger, source)
    raw = _raw(ledger.path)
    try:
        raw.execute(
            "INSERT INTO field_effect_events"
            "(rowid,event_id,plan_id,sequence,kind,occurred_at,document) "
            "VALUES (?,?,?,?,?,?,?)",
            (rowid, f"effect_event_{index:064x}", row[1], 900 + index, *row[3:]),
        )
    finally:
        raw.close()


def test_replacement_key_above_the_mark_is_detected_when_the_count_agrees(
    ledger: _Ledger,
) -> None:
    store = ledger.new_store()
    marks = _witness_refresh(store, ledger.path).marks["field_effect_events"]
    # The replaced row moves above the mark and leaves a gap; filling it keeps
    # count(*) equal to the recorded count plus the rows above the mark, so
    # only the previously witnessed key above the mark proves the change.
    row = _event_row(ledger, 2)
    row[5] = _changed_document(row[5])
    ledger.root._connection.execute(
        "INSERT OR REPLACE INTO field_effect_events VALUES (?,?,?,?,?,?)", row
    )
    ledger.root._connection.commit()
    _gap_insert(ledger, 2, 1, 1)
    current = _witness_refresh(store, ledger.path)
    assert current.marks["field_effect_events"] == (marks[0] + 1, marks[1] + 1)
    assert current.witnesses == _full_witness(ledger.path).witnesses
    ledger.commit()
    ledger.read()
    assert ledger.exact()
    ledger.assert_exact()


def test_table_at_the_largest_rowid_is_rewitnessed_in_full(ledger: _Ledger) -> None:
    """SQLite allocates at random below the largest rowid, so REPLACE keeps both."""
    _move_newest(ledger.path, (("field_effect_events", 2**63 - 1),))
    store = ledger.new_store()
    marks = _witness_refresh(store, ledger.path).marks["field_effect_events"]
    row = _event_row(ledger, 2)
    row[5] = _changed_document(row[5])
    ledger.root._connection.execute(
        "INSERT OR REPLACE INTO field_effect_events"
        "(event_id,plan_id,sequence,kind,occurred_at,document) VALUES (?,?,?,?,?,?)",
        row,
    )
    ledger.root._connection.commit()
    current = _witness_refresh(store, ledger.path)
    assert current.marks["field_effect_events"] == marks
    assert current.witnesses == _full_witness(ledger.path).witnesses


def _delete_event(ledger: _Ledger, where: str) -> None:
    sql = _drop_trigger(ledger.path, "field_effect_events_no_delete")
    raw = _raw(ledger.path)
    try:
        raw.execute(f"DELETE FROM field_effect_events WHERE {where}")
    finally:
        raw.close()
    _restore_trigger(
        ledger.path, "field_effect_events_no_delete", "field_effect_events", sql
    )


def _refresh_once(
    store: ActivityFactStore,
    path: Path,
    *,
    unchanged: activity_facts.Version | None = None,
    project: activity_facts.Project = lambda _: {},
) -> activity_facts.ActivityFactStatus:
    """One step of ``store`` in its own read of the current bytes.

    The store's only borrower is its first; an unchecked one takes the next
    step of its start-up check.
    """
    borrower = store._borrowed or store.borrow()
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        connection.execute("BEGIN")
        status = store.refresh(
            connection, project, borrower, unchanged=unchanged, step=True
        )
        assert status is not None
        return status
    finally:
        connection.close()


def _witness_refresh(store: ActivityFactStore, path: Path) -> activity_facts._Contents:
    """Refresh the witness alone; canonical validity of the rows is irrelevant.

    A store whose start-up check has not finished takes every step of it.
    """
    while not _refresh_once(store, path).checked:
        pass
    contents = store.contents()
    assert contents is not None
    return contents


def test_decreased_mark_is_detected_when_the_count_agrees(ledger: _Ledger) -> None:
    store = ledger.new_store()
    _witness_refresh(store, ledger.path)
    _delete_event(ledger, "rowid=5")
    marks = _witness_refresh(store, ledger.path).marks["field_effect_events"]
    assert marks[1] == marks[0] - 1
    # Deleting the newest row and filling the gap keeps count(*) and leaves
    # no row above the mark; only the decreased mark proves the change.
    _delete_event(ledger, "rowid=(SELECT max(rowid) FROM field_effect_events)")
    _gap_insert(ledger, 5, 1, 2)
    current = _witness_refresh(store, ledger.path)
    assert current.marks["field_effect_events"] == (marks[0] - 1, marks[1])
    assert current.witnesses == _full_witness(ledger.path).witnesses


def test_vacuum_renumbering_is_detected_at_the_next_refresh(ledger: _Ledger) -> None:
    row = _event_row(ledger, 1)
    ledger.root._connection.execute(
        "INSERT OR REPLACE INTO field_effect_events VALUES (?,?,?,?,?,?)", row
    )
    ledger.root._connection.commit()
    ledger.read()
    assert ledger.exact()
    before = ledger.snapshot().marks["field_effect_events"]
    raw = _raw(ledger.path)
    try:
        raw.execute("VACUUM")
        after = raw.execute(
            "SELECT max(rowid),count(*) FROM field_effect_events"
        ).fetchone()
    finally:
        raw.close()
    # Rowids may or may not be renumbered; either way the witness is exact.
    assert after[1] == before[1]
    ledger.commit()
    ledger.read()
    assert ledger.exact()
    ledger.assert_exact()


def test_outcome_bindings_follow_their_review_case_exactly(
    effects: _EffectEnvironment,  # noqa: F811
) -> None:
    root = effects.repository
    path = effects.database_path
    report = synthetic_audiobook_isbn_reason_report("conflict")
    policy = resolve_policy(MetadataPolicyProfile.builtin(), report.target.library)
    root.enter_shadow_preview(1, ())
    root.publish(report, lambda: True)
    proposal = evaluate_report(
        report, policy.resolved_id, human_review_destinations(policy)
    )
    root.publish_proposal(proposal)
    case_id = json.loads(root.admit_review_case(proposal))["review_case_id"]
    outcome = json.loads(root.persist_shadow_outcome(case_id, 12))
    key = activity_facts._key("shadow_decision_outcomes", outcome["outcome_set_id"])
    lookup = activity_facts._key(
        "isbn_resolution", outcome["policy_generation"], report.target.library
    )
    store = ActivityFactStore(_facts_path(path))

    def bound() -> bool:
        current = _witness_refresh(store, path)
        assert current.witnesses == _full_witness(path).witnesses
        return lookup in current.witnesses["shadow_decision_outcomes"][key].dependencies

    assert bound()
    case = root._connection.execute(
        "SELECT * FROM review_cases WHERE review_case_id=?", (case_id,)
    ).fetchone()
    facts = root._connection.execute(
        "SELECT * FROM review_case_field_facts WHERE review_case_id=?", (case_id,)
    ).fetchall()
    # A missing case is a re-witnessed review_cases table; its outcomes are
    # rebound in full and lose the case's ISBN policy lookup.
    sql = _drop_trigger(path, "review_cases_no_delete")
    raw = _raw(path)
    try:
        raw.execute(
            "DELETE FROM review_case_field_facts WHERE review_case_id=?", (case_id,)
        )
        raw.execute("DELETE FROM review_cases WHERE review_case_id=?", (case_id,))
    finally:
        raw.close()
    _restore_trigger(path, "review_cases_no_delete", "review_cases", sql)
    assert not bound()
    # The case reappears above the mark; the retained outcome below its own
    # mark is rebound incrementally, exactly as a full witness would.
    raw = _raw(path)
    try:
        raw.execute("BEGIN")
        raw.execute(
            "INSERT INTO review_cases VALUES (" + ",".join("?" * len(case)) + ")",
            case,
        )
        raw.execute(
            "DELETE FROM review_case_field_facts WHERE review_case_id=?", (case_id,)
        )
        for row in facts:
            raw.execute(
                "INSERT INTO review_case_field_facts VALUES ("
                + ",".join("?" * len(row))
                + ")",
                row,
            )
        raw.execute("COMMIT")
    finally:
        raw.close()
    assert bound()


APPEND_ONLY = frozenset(_TABLES) - frozenset(MUTABLE)
SOURCE = Path(__file__).resolve().parents[2] / "src" / "mechanical_librarian"
_REPLACE = re.compile(r"\b(?:OR\s+REPLACE|REPLACE)\s+INTO\s+(\S+)", re.IGNORECASE)
_UPDATE_REPLACE = re.compile(r"\bUPDATE\s+OR\s+REPLACE\s+(\S+)", re.IGNORECASE)
_BYPASS = re.compile(r"writable_schema|blobopen", re.IGNORECASE)


def _literals(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """Yield string literals, with each f-string field shown as ``{}``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and type(node.value) is str:
            yield node.lineno, node.value
        elif isinstance(node, ast.JoinedStr):
            yield (
                node.lineno,
                "".join(
                    part.value
                    if isinstance(part, ast.Constant) and type(part.value) is str
                    else "{}"
                    for part in node.values
                ),
            )


def _bypass_findings(root: Path, append_only: frozenset[str]) -> list[str]:
    findings = []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        for match in _BYPASS.finditer(text):
            findings.append(f"{path.name}: {match[0]}")
        for line, literal in _literals(ast.parse(text)):
            for pattern in (_REPLACE, _UPDATE_REPLACE):
                for match in pattern.finditer(literal):
                    # A schema qualifier names the same table: judge its last part.
                    target = match[1].split("(")[0].split(".")[-1].strip('"`[]').lower()
                    # An interpolated target cannot be proven mutable.
                    if target in append_only or "{" in target:
                        findings.append(f"{path.name}:{line}: {match[0]}")
    return findings


def test_product_source_never_takes_an_in_place_route_on_append_only_tables() -> None:
    """REPLACE, BLOB I/O and writable_schema bypass the refusal triggers."""
    assert SOURCE.is_dir()
    assert _bypass_findings(SOURCE, APPEND_ONLY) == []


def test_bypass_scan_recognizes_each_route(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        "A = 'INSERT OR REPLACE INTO review_cases VALUES (?)'\n"
        "B = 'REPLACE INTO field_effect_events(rowid) VALUES (?)'\n"
        "C = f'insert or replace into {table} values (?)'\n"
        "D = 'UPDATE OR REPLACE human_decisions SET x=1'\n"
        "E = connection.blobopen('metadata_reports', 'document', 1)\n"
        "F = 'PRAGMA writable_schema=ON'\n"
        "G = 'INSERT OR REPLACE INTO field_effects VALUES (?)'\n"
        "H = 'title'.replace('a', 'b')\n"
        "I = 'INSERT OR REPLACE INTO main.review_cases VALUES (?)'\n"
        'J = \'REPLACE INTO "main"."field_effect_events" VALUES (?)\'\n',
        encoding="utf-8",
    )
    findings = _bypass_findings(tmp_path, APPEND_ONLY)
    assert len(findings) == 8
    assert not any("field_effects " in finding for finding in findings)


def test_every_incrementally_witnessed_table_carries_both_refusal_triggers(
    tmp_path: Path,
) -> None:
    os.chmod(tmp_path, 0o700)
    repository = open_repository(tmp_path / "schema.sqlite", create=True)
    try:
        connection = repository._connection
        shapes = {table: _shape(connection, table) for table in _TABLES}
        assert _append_only(connection, shapes) == APPEND_ONLY
        for table in APPEND_ONLY:
            triggers = {
                sql
                for (sql,) in connection.execute(
                    "SELECT sql FROM sqlite_schema WHERE type='trigger' AND tbl_name=?",
                    (table,),
                )
            }
            for operation in ("UPDATE", "DELETE"):
                assert any(
                    activity_facts._REFUSAL.fullmatch(sql)
                    and f" BEFORE {operation} ON {table} " in sql
                    for sql in triggers
                ), (table, operation)
            ddl = connection.execute(
                "SELECT sql FROM sqlite_schema WHERE type='table' AND name=?", (table,)
            ).fetchone()[0]
            # A declared ON CONFLICT REPLACE would make a plain INSERT delete.
            # String literals are values, not clauses: `owner_links` names its
            # 'replace' action in a CHECK.
            assert "REPLACE" not in re.sub(r"'[^']*'", "''", ddl).upper()
            assert "WITHOUT ROWID" not in ddl.upper()
    finally:
        repository.close()


_TRIGGERS = (
    "CREATE TRIGGER t_no_update BEFORE UPDATE ON t "
    "BEGIN SELECT RAISE(ABORT, 'x'); END;"
    "CREATE TRIGGER t_no_delete BEFORE DELETE ON t "
    "BEGIN SELECT RAISE(ABORT,'x'); END;"
)


@pytest.mark.parametrize(
    "ddl,admitted",
    (
        ("", True),
        ("DROP TRIGGER t_no_delete", False),
        ("DROP TRIGGER t_no_update", False),
        (
            "DROP TRIGGER t_no_update;CREATE TRIGGER t_no_update BEFORE UPDATE ON t "
            "WHEN NEW.document<>OLD.document BEGIN SELECT RAISE(ABORT, 'x'); END",
            False,
        ),
        (
            "DROP TRIGGER t_no_update;CREATE TRIGGER t_no_update BEFORE UPDATE OF "
            "document ON t BEGIN SELECT RAISE(ABORT, 'x'); END",
            False,
        ),
        (
            "DROP TRIGGER t_no_delete;CREATE TRIGGER t_no_delete BEFORE DELETE ON t "
            "BEGIN SELECT RAISE(IGNORE); END",
            False,
        ),
        (
            "DROP TRIGGER t_no_delete;CREATE TRIGGER t_no_delete AFTER DELETE ON t "
            "BEGIN SELECT RAISE(ABORT, 'x'); END",
            False,
        ),
        (
            "DROP TRIGGER t_no_delete;CREATE TRIGGER t_no_delete BEFORE DELETE ON t "
            "BEGIN SELECT RAISE(ABORT, 'x'); SELECT 1; END",
            False,
        ),
        (
            "DROP TABLE t;CREATE TABLE t(k TEXT PRIMARY KEY) WITHOUT ROWID;"
            + _TRIGGERS,
            False,
        ),
        (
            "DROP TABLE t;CREATE TABLE t(k TEXT PRIMARY KEY, oid TEXT);" + _TRIGGERS,
            False,
        ),
    ),
)
def test_only_unconditional_refusal_of_both_routes_classifies_a_table(
    monkeypatch: pytest.MonkeyPatch, ddl: str, admitted: bool
) -> None:
    monkeypatch.setattr(activity_facts, "_TABLES", ("t",))
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(
            "CREATE TABLE t(k TEXT PRIMARY KEY, document TEXT);" + _TRIGGERS + ddl
        )
        shapes = {"t": _shape(connection, "t")}
        assert _append_only(connection, shapes) == ({"t"} if admitted else set())
    finally:
        connection.close()


def test_a_keep_row_depends_on_the_write_frozen_with_it() -> None:
    """A keep's row reads its own writes and the write its decision names as
    the one it goes back on (#1523); a write's own move reaches only its own
    row and the rows of the keeps that name it. Every decision names the
    write it follows, but only a keep's row reads it (#1973)."""
    key = activity_facts._key
    connection = sqlite3.connect(":memory:")
    connection.execute(
        "CREATE TABLE human_decisions(decision_id TEXT, outcome TEXT, document TEXT)"
    )
    for decision, outcome, follows in (
        ("keep-1", "keep_current", "accept-1"),
        ("plain-1", "keep_current", None),
        ("accept-2", "accept", "accept-1"),
    ):
        connection.execute(
            "INSERT INTO human_decisions VALUES(?,?,?)",
            (decision, outcome, json.dumps({"follows": follows})),
        )
    for decision, expected in (
        ("keep-1", {"keep-1", "accept-1"}),
        ("plain-1", {"plain-1"}),
        ("accept-2", {"accept-2"}),
    ):
        dependencies, _, candidates = activity_facts._bindings(
            "human_decision_events",
            {
                "event_id": f"event-{decision}",
                "decision_id": decision,
                "review_case_id": "case-1",
                "destination": "genres",
            },
            connection,
        )
        assert {
            dependency
            for dependency in dependencies
            if dependency[0] == "decision_effects"
        } == {key("decision_effects", value) for value in expected}
        assert candidates == {("human_decision", f"event-{decision}")}
    _, aliases, candidates = activity_facts._bindings(
        "field_effects", {"plan_id": "plan-1", "decision_id": "accept-1"}, connection
    )
    assert aliases == {key("decision_effects", "accept-1")}
    assert candidates == {("field_effect", "plan-1")}


def test_an_imports_rows_project_its_own_entry_and_never_their_links() -> None:
    """#1478: an import's event is its Activity row and depends on its import;
    the link rows it wrote, and those Withdraw this import wrote, are not
    rows of their own, while a link Find this book wrote still is."""
    key = activity_facts._key
    connection = sqlite3.connect(":memory:")
    dependencies, _, candidates = activity_facts._bindings(
        "identifier_import_events",
        {"event_id": "identifier_import_event_1", "import_id": "import-1"},
        connection,
    )
    assert dependencies == {key("identifier_imports", "import-1")}
    assert candidates == {("identifier_import", "identifier_import_event_1")}
    link = {
        "link_row_id": "owner_link_1",
        "connection_name": "abs",
        "library_name": "books",
        "item_id": "item-1",
    }
    imported = activity_facts._bindings(
        "owner_links", {**link, "import_id": "import-1"}, connection
    )
    assert imported == (frozenset(), frozenset(), frozenset())
    _, _, searched = activity_facts._bindings(
        "owner_links", {**link, "import_id": None}, connection
    )
    assert searched == {("owner_link", "owner_link_1")}
    assert {"identifier_imports", "identifier_import_events"} <= set(_TABLES)


# --- Change numbers (#2108) ---------------------------------------------------
# Each table that changes in place is read from its change numbers: the rows
# stamped since its last read, with a count check. Every oracle below compares
# that read with a store that reads every such table whole, as before #2108,
# and with a full witness of the same bytes.

_CASES = (
    "review_case_423cd9c1e7c0668ca37337a6f5a5ec84784577dfadd6d821bac5b33599a7de6d",
    "review_case_dd7328232ad4964cc9473cfecc9b0464b889b395eb44d758ead41d28e4bb27b3",
)


def _hex(prefix: str, index: int) -> str:
    return f"{prefix}{index:064x}"


def _seed_row(table: str, index: int, case: str, report: str) -> tuple[object, ...]:
    """A row for a table the seeded ledger leaves empty."""
    if table == "field_effect_no_changes":
        return (
            f"automatic_decision_oracle_{index}",
            case,
            report,
            "primary",
            "books",
            f"oracle-work-{index}",
            "genres",
            "f" * 64,
            "1",
            "automatic_policy",
            SEED_NOW + index,
            f"field_effect_no_change_oracle_{index}",
            None,
            None,
            '["kept"]',
        )
    if table == "description_advice_attempts":
        return (
            f"description_attempt_oracle_{index}",
            "a" * 64,
            json.dumps({"review_case_id": case}),
            "anthropic",
            "oracle-model",
            "requested",
            None,
            SEED_NOW,
            SEED_NOW,
        )
    assert table == "current_cover_considerations"
    return (_hex("review_case_", index + 100), f"cover_consideration_oracle_{index}")


def _stamped_ledger(ledger: _Ledger, table: str) -> sqlite3.Connection:
    """Give ``table`` at least two rows; return a raw writer, which the
    triggers stamp like any other."""
    raw = _raw(ledger.path)
    if not raw.execute(f"SELECT count(*) FROM {table}").fetchone()[0]:
        case, report = raw.execute(
            "SELECT review_case_id,report_id FROM review_cases ORDER BY rowid"
        ).fetchone()
        for index in range(3):
            row = _seed_row(table, index, case, report)
            raw.execute(f"INSERT INTO {table} VALUES({','.join('?' * len(row))})", row)
    return raw


# table -> (key column, a column a change may set and its new value, a row
# that INSERT OR REPLACE deletes besides its own key or None).
_CHANGES: dict[str, tuple[str, str, str]] = {
    "field_effects": ("plan_id", "updated_at", "updated_at+1"),
    "description_advice_attempts": ("attempt_id", "updated_at", "updated_at+1"),
    "metadata_policy_transitions": ("transition_id", "updated_at", "updated_at+1"),
    "metadata_policy_resolutions": (
        "library_name",
        "document",
        "json_set(document,'$.oracle',1)",
    ),
    "current_cover_considerations": (
        "review_case_id",
        "consideration_id",
        "consideration_id||'-changed'",
    ),
}
_NEW_KEYS = {
    "field_effects": _hex("effect_plan_", 9001),
    "description_advice_attempts": "description_attempt_oracle_new",
    "metadata_policy_transitions": _hex("policy_transition_", 9001),
    "metadata_policy_resolutions": "oracle-library",
    "current_cover_considerations": _hex("review_case_", 9001),
}
# A second UNIQUE constraint, so INSERT OR REPLACE deletes another row.
_REPLACES_ANOTHER = {
    "metadata_policy_transitions": "generation",
    "current_cover_considerations": "consideration_id",
}


def _change(raw: sqlite3.Connection, table: str, kind: str) -> None:
    """Make one kind of change to the newest row of ``table``."""
    key, column, value = _CHANGES[table]
    newest = f"rowid=(SELECT max(rowid) FROM {table})"
    names = [row[1] for row in raw.execute(f"PRAGMA table_info({table})")]
    row = list(raw.execute(f"SELECT * FROM {table} WHERE {newest}").fetchone())
    changed = raw.execute(f"SELECT {value} FROM {table} WHERE {newest}").fetchone()[0]
    placeholders = ",".join("?" * len(row))
    if kind == "insert":
        row[names.index(key)] = _NEW_KEYS[table]
        if table == "metadata_policy_transitions":
            row[names.index("generation")] += 1
        if table == "current_cover_considerations":
            row[names.index(column)] = changed
        raw.execute(f"INSERT INTO {table} VALUES({placeholders})", row)
    elif kind == "update":
        raw.execute(f"UPDATE {table} SET {column}={value} WHERE {newest}")
    elif kind == "no_op_update":
        raw.execute(f"UPDATE {table} SET {column}={column} WHERE {newest}")
    elif kind == "upsert":
        conflict = ",".join(
            name
            for _, name in sorted(
                (column[5], column[1])
                for column in raw.execute(f"PRAGMA table_info({table})")
                if column[5]
            )
        )
        row[names.index(column)] = changed
        raw.execute(
            f"INSERT INTO {table} VALUES({placeholders}) ON CONFLICT({conflict}) "
            f"DO UPDATE SET {column}=excluded.{column}",
            row,
        )
    elif kind == "key_change":
        raw.execute(f"UPDATE {table} SET {key}=? WHERE {newest}", (_NEW_KEYS[table],))
    elif kind == "delete":
        raw.execute(f"DELETE FROM {table} WHERE {newest}")
    else:
        assert kind == "replace"
        other = _REPLACES_ANOTHER.get(table)
        if other is None:
            # The same key, deleted and written again with a changed value.
            row[names.index(column)] = changed
        else:
            # A new key whose other UNIQUE value deletes the newest row.
            row[names.index(key)] = _NEW_KEYS[table]
        raw.execute(f"INSERT OR REPLACE INTO {table} VALUES({placeholders})", row)


def _unmarked_witness(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> activity_facts._Contents:
    """A full witness that reads every table that changes in place whole."""
    with monkeypatch.context() as patched:
        patched.setattr(activity_facts, "_marked", lambda *_: frozenset())
        return _full_witness(path)


def _whole_tables(
    monkeypatch: pytest.MonkeyPatch, store: ActivityFactStore
) -> list[str]:
    whole: list[str] = []
    digests = store._digests

    def read_whole(source: str) -> dict[bytes, bytes]:
        whole.append(source)
        return digests(source)

    monkeypatch.setattr(store, "_digests", read_whole)
    return whole


def _assert_witnessed_exactly(
    current: activity_facts._Contents,
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    full = _full_witness(path)
    unmarked = _unmarked_witness(path, monkeypatch)
    assert current.witnesses == full.witnesses == unmarked.witnesses
    assert current.marks == full.marks == unmarked.marks
    assert current.change_marks == full.change_marks
    assert set(current.change_marks) == set(MUTABLE)
    assert unmarked.change_marks == {}


_KINDS = (
    "insert",
    "update",
    "no_op_update",
    "upsert",
    "key_change",
    "delete",
    "replace",
)
# A change that removes a key the file witnessed: the count check falls back.
_FALLS_BACK = (
    {("key_change", table) for table in _CHANGES}
    | {("delete", table) for table in _CHANGES}
    | {("replace", table) for table in _REPLACES_ANOTHER}
)


@pytest.mark.parametrize(
    "table,kind",
    [(table, kind) for table in _CHANGES for kind in _KINDS]
    + [("field_effect_no_changes", "insert")],
)
def test_a_marker_read_equals_a_whole_read_after_each_change(
    ledger: _Ledger, monkeypatch: pytest.MonkeyPatch, table: str, kind: str
) -> None:
    raw = _stamped_ledger(ledger, table)
    store = ledger.new_store()
    try:
        before = _witness_refresh(store, ledger.path)
        assert set(before.change_marks) == set(MUTABLE)
        whole = _whole_tables(monkeypatch, store)
        if table == "field_effect_no_changes":
            case, report = raw.execute(
                "SELECT review_case_id,report_id FROM review_cases"
            ).fetchone()
            row = _seed_row(table, 7, case, report)
            raw.execute(f"INSERT INTO {table} VALUES({','.join('?' * len(row))})", row)
        else:
            _change(raw, table, kind)
        current = _witness_refresh(store, ledger.path)
        assert current.change_marks[table][0] >= before.change_marks[table][0]
        if (kind, table) in _FALLS_BACK:
            assert whole == [table]
        else:
            assert whole == []
        _assert_witnessed_exactly(current, ledger.path, monkeypatch)
    finally:
        raw.close()
        store.close()
    ledger.read()
    assert _pages(ledger.reader) == _pages(ledger.canonical)


def _lower_high(raw: sqlite3.Connection) -> None:
    raw.execute(
        "UPDATE change_numbers SET change_number=0 "
        "WHERE change_number=(SELECT max(change_number) FROM change_numbers)"
    )


def _empty_numbers(ledger: _Ledger) -> Callable[[sqlite3.Connection], None]:
    def empty(raw: sqlite3.Connection) -> None:
        name = "change_numbers_no_delete"
        sql = _drop_trigger(ledger.path, name)
        writer = _raw(ledger.path)
        try:
            writer.execute("DELETE FROM change_numbers")
        finally:
            writer.close()
        _restore_trigger(ledger.path, name, "change_numbers", sql)

    return empty


def _dropped_stamp(ledger: _Ledger) -> Callable[[sqlite3.Connection], None]:
    def drop(raw: sqlite3.Connection) -> None:
        _drop_trigger(ledger.path, "field_effects_change_number_update")

    return drop


def _count_mismatch(raw: sqlite3.Connection) -> None:
    # One witnessed key goes and a new one comes: the count is unchanged, and
    # only the new key among the stamped rows shows the missing one.
    _change(raw, "field_effects", "delete")
    _change(raw, "field_effects", "insert")


@pytest.mark.parametrize(
    "untrusted", ("dropped_stamp", "emptied_numbers", "lowered_number", "count")
)
def test_every_untrusted_change_number_falls_back_to_the_whole_read(
    ledger: _Ledger, monkeypatch: pytest.MonkeyPatch, untrusted: str
) -> None:
    store = ledger.new_store()
    raw = _raw(ledger.path)
    try:
        _witness_refresh(store, ledger.path)
        whole = _whole_tables(monkeypatch, store)
        {
            "dropped_stamp": _dropped_stamp(ledger),
            "emptied_numbers": _empty_numbers(ledger),
            "lowered_number": _lower_high,
            "count": _count_mismatch,
        }[untrusted](raw)
        if untrusted != "lowered_number":
            # A change the dropped trigger cannot stamp, or one stamped from
            # the bottom again.
            raw.execute(
                "UPDATE field_effects SET updated_at=updated_at+1 "
                "WHERE rowid=(SELECT min(rowid) FROM field_effects)"
            )
        current = _witness_refresh(store, ledger.path)
        full = _full_witness(ledger.path)
        assert current.witnesses == full.witnesses
        assert current.marks == full.marks
        if untrusted == "dropped_stamp":
            # The table stays whole while its trigger is missing.
            assert whole == ["field_effects"]
            assert "field_effects" not in current.change_marks
            assert current.change_marks == full.change_marks
        elif untrusted == "count":
            assert whole == ["field_effects"]
            _assert_witnessed_exactly(current, ledger.path, monkeypatch)
        else:
            # A lower highest number than the marks': every table is read whole.
            assert set(whole) == set(MUTABLE)
            _assert_witnessed_exactly(current, ledger.path, monkeypatch)
    finally:
        raw.close()
        store.close()


def test_the_sweep_finds_a_change_no_trigger_stamped_within_a_lap(
    ledger: _Ledger,
) -> None:
    """A change made outside the product to a table that changes in place is
    found by the rolling sweep within one lap (ADR-0117, Negative)."""
    store = ledger.new_store()
    try:
        _witness_refresh(store, ledger.path)
        name = "field_effects_change_number_update"
        sql = _drop_trigger(ledger.path, name)
        raw = _raw(ledger.path)
        try:
            document = raw.execute(
                "SELECT document FROM field_effects ORDER BY rowid LIMIT 1"
            ).fetchone()[0]
            raw.execute(
                "UPDATE field_effects SET document=? "
                "WHERE rowid=(SELECT min(rowid) FROM field_effects)",
                (_changed_document(document),),
            )
        finally:
            raw.close()
        _restore_trigger(ledger.path, name, "field_effects", sql)
        contents = store.contents()
        assert contents is not None
        rows = sum(
            count
            for marks in (contents.marks, contents.change_marks)
            for _, count in marks.values()
        )
        bound = math.ceil(rows / SLICE) + 1
        for refreshes in range(1, bound + 1):  # noqa: B007 - read after the loop.
            ledger.commit()
            current = _witness_refresh(store, ledger.path)
            if current.witnesses == _full_witness(ledger.path).witnesses:
                break
        else:
            raise AssertionError(f"not found within {bound} refreshes")
        # The cursor starts in the first table, well before field_effects.
        assert refreshes > 1
        assert "field_effects" in current.change_marks
    finally:
        store.close()


@pytest.mark.parametrize("kind", ("update", "delete"))
def test_the_start_up_check_keeps_a_change_or_delete_between_shares(
    ledger: _Ledger, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """A row changed after its share was read carries a higher number, and a
    row deleted then fails the final step's count check (ADR-0117, decision
    4)."""
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 2)
    table = "field_effects"
    store = ledger.new_store()
    try:
        _refresh_once(store, ledger.path)
        while not (
            (check := store._check) is not None
            and _TABLES[check.index] == table
            and check.after is not None
        ):
            _refresh_once(store, ledger.path)
        assert table in check.marked
        read = f"rowid=(SELECT min(rowid) FROM {table})"
        if kind == "update":
            ledger.root._connection.execute(
                f"UPDATE {table} SET updated_at=updated_at+1 WHERE {read}"
            )
        else:
            raw = _raw(ledger.path)
            try:
                raw.execute(f"DELETE FROM {table} WHERE {read}")
            finally:
                raw.close()
        ledger.root._connection.commit()
        while store._check is not None and store._check.phase == "rows":
            _refresh_once(store, ledger.path)
        assert table in check.change_marks
        whole = _whole_tables(monkeypatch, store)
        current = _witness_refresh(store, ledger.path)
        assert whole == ([] if kind == "update" else [table])
        _assert_witnessed_exactly(current, ledger.path, monkeypatch)
    finally:
        store.close()


def test_every_table_that_changes_in_place_is_read_from_its_change_numbers(
    tmp_path: Path,
) -> None:
    os.chmod(tmp_path, 0o700)
    repository = open_repository(tmp_path / "schema.sqlite", create=True)
    try:
        connection = repository._connection
        shapes = {table: _shape(connection, table) for table in _TABLES}
        assert activity_facts._marked(connection, shapes) == set(MUTABLE)
        assert set(schema.CHANGE_NUMBER_TRIGGERS) == set(MUTABLE)
        assert connection.execute("SELECT count(*) FROM change_numbers").fetchone() == (
            0,
        )
    finally:
        repository.close()
    build = schema.build_partition()
    derived = {name for kind, name, _, _ in build.derived_objects}
    ledger = {name for kind, name, _, _ in build.ledger_objects}
    for triggers in schema.CHANGE_NUMBER_TRIGGERS.values():
        assert set(triggers) <= derived
        assert not set(triggers) & ledger
    assert {"change_numbers", "change_numbers_no_delete"} <= derived


@pytest.mark.parametrize(
    "ddl,unmarked",
    (
        ("", frozenset()),
        ("DROP TRIGGER change_numbers_no_delete", frozenset(MUTABLE)),
        (
            "CREATE TRIGGER change_numbers_oracle AFTER UPDATE ON change_numbers "
            "BEGIN SELECT 1; END",
            frozenset(MUTABLE),
        ),
        (
            "DROP TRIGGER field_effects_change_number_insert",
            frozenset({"field_effects"}),
        ),
        (
            "DROP TRIGGER field_effects_change_number_update;"
            "CREATE TRIGGER field_effects_change_number_update AFTER UPDATE OF "
            "state ON field_effects BEGIN INSERT INTO change_numbers"
            "(change_number,source,row) VALUES(0,'field_effects',NEW.rowid); END",
            frozenset({"field_effects"}),
        ),
        (
            "DROP TRIGGER field_effect_no_changes_no_update",
            frozenset({"field_effect_no_changes"}),
        ),
    ),
)
def test_only_this_builds_exact_change_numbers_mark_a_table(
    ddl: str, unmarked: frozenset[str]
) -> None:
    connection = sqlite3.connect(":memory:")
    try:
        schema._create_schema(connection)
        connection.executescript(ddl)
        shapes = {table: _shape(connection, table) for table in _TABLES}
        assert activity_facts._marked(connection, shapes) == set(MUTABLE) - unmarked
    finally:
        connection.close()
