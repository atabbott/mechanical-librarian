"""A small real ledger with its Activity facts, and ways to change or damage it."""

from __future__ import annotations

import json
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
from mechanical_librarian.adapters.persistence import activity_facts
from mechanical_librarian.adapters.persistence.activity_facts import (
    _TABLES,
    ActivityFactStore,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.schema import _register_casefold
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_policy import human_review_destinations
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.activity_seed import SEED_NOW, _report, seed_activity

# A small slice makes the lap long enough to observe on a seeded ledger.
SLICE = 4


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


def _blob_write(ledger: _Ledger, rowid: int) -> None:
    raw = _raw(ledger.path)
    try:
        with raw.blobopen("field_effect_events", "document", rowid) as blob:
            blob.seek(0)
            blob.write(b"[")
    finally:
        raw.close()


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


def _generation(
    root: SQLiteMetadataReportRepository, path: Path, facts: Path
) -> tuple[SQLiteMetadataReportRepository, ActivityFactStore]:
    """A new reader generation over ``path`` holding the fact file ``facts``."""
    store = ActivityFactStore(facts)
    reader = open_repository(path, create=False, authority=root.authority)
    reader.configure_activity_page_reader(store)
    return reader, store


def _previous(
    root: SQLiteMetadataReportRepository, path: Path, facts: Path
) -> activity_facts._Contents:
    """Leave ``facts`` as a checked generation that then stopped left it."""
    reader, store = _generation(root, path, facts)
    try:
        reader.initialize_activity_facts()
        head = store.status(reader._field_effect_activity._activity_fact_borrower)
        assert head is not None and head.serving
        contents = store.contents()
        assert contents is not None
        return contents
    finally:
        reader.close()
        store.close()


def _assert_served_exactly(
    root: SQLiteMetadataReportRepository,
    path: Path,
    reader: SQLiteMetadataReportRepository,
    store: ActivityFactStore,
) -> None:
    """The file is checked, holds what a full witness and a cold build hold,
    and the reader's pages are the canonical projection's."""
    head = store.status(reader._field_effect_activity._activity_fact_borrower)
    assert head is not None and head.serving
    current = store.contents()
    assert current is not None and not current.pending
    full = _full_witness(path)
    assert current.witnesses == full.witnesses
    assert current.marks == full.marks
    cold_path = _facts_path(path)
    cold, cold_store = _generation(root, path, cold_path)
    canonical = open_repository(path, create=False, authority=root.authority)
    try:
        cold.initialize_activity_facts()
        rebuilt = cold_store.contents()
        assert rebuilt is not None
        assert current.facts == rebuilt.facts
        assert current.ordered == rebuilt.ordered
        assert _pages(reader) == _pages(canonical)
    finally:
        canonical.close()
        cold.close()
        cold_store.close()
        cold_path.unlink(missing_ok=True)
