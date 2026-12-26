"""A restarted reader generation and the private fact file it finds (ADR-0117).

Each oracle compares what the file holds after the start-up check with a full
witness of the same application bytes, and the restarted reader's pages with
the canonical projection.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import (
    activity_facts,
    field_effect_activity,
)
from mechanical_librarian.adapters.persistence.activity_facts import (
    ActivityFactStore,
    Candidate,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.audiobook_reports import synthetic_audiobook_isbn_reason_report
from tests.support.field_effects import (  # noqa: F401
    _EffectEnvironment,
    effects,
)
from tests.unit.test_activity_fact_witness import (  # noqa: F401
    QUERIES,
    _drop_trigger,
    _facts_path,
    _full_witness,
    _Ledger,
    _pages,
    _raw,
    _record_decision,
    _restore_trigger,
    ledger,
)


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


def _recording(
    monkeypatch: pytest.MonkeyPatch, reader: SQLiteMetadataReportRepository
) -> list[set[Candidate] | None]:
    """Every candidate set ``reader`` renders from now on."""
    projection = reader._field_effect_activity
    project = projection._project_activity_facts
    calls: list[set[Candidate] | None] = []

    def recorded(candidates: set[Candidate] | None) -> object:
        calls.append(None if candidates is None else set(candidates))
        return project(candidates)

    monkeypatch.setattr(projection, "_project_activity_facts", recorded)
    return calls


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


def test_a_restart_with_a_current_file_renders_no_unchanged_event(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A3: the start-up check reuses every stored fact it finds current."""
    facts = _facts_path(ledger.path)
    stored = _previous(ledger.root, ledger.path, facts)
    assert stored.facts
    reader, store = _generation(ledger.root, ledger.path, facts)
    calls = _recording(monkeypatch, reader)
    try:
        reader.initialize_activity_facts()
        assert [call for call in calls if call != set()] == []
        after = store.contents()
        assert after is not None
        assert after.facts == stored.facts
        assert after.ordered == stored.ordered
        assert after.witnesses == stored.witnesses
        assert after.marks == stored.marks
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
        # Page reads render again only the sweep's next few stored facts.
        for call in calls:
            assert call is not None
            assert len(call) <= activity_facts._RERENDER_FACTS
            assert call <= stored.facts.keys()
    finally:
        reader.close()
        store.close()


def _check_between(
    root: SQLiteMetadataReportRepository,
    path: Path,
    facts: Path,
    mutations: list[Callable[[], None]],
) -> activity_facts._Contents:
    """Restart on ``facts``, committing one mutation after each check chunk,
    then finish the check and prove the file and pages exact."""
    reader, store = _generation(root, path, facts)
    try:
        activity = reader._field_effect_activity
        while mutations:
            activity._activity_fact_step()
            check = store._check
            # Still walking the stored rows: the commit lands between chunks.
            assert check is not None and check.phase == "rows"
            mutations.pop(0)()
        reader.initialize_activity_facts()
        _assert_served_exactly(root, path, reader, store)
        current = store.contents()
        assert current is not None
        return current
    finally:
        reader.close()
        store.close()


def test_the_start_up_check_is_exact_with_commits_between_its_chunks(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2: an owner decision appended, and a mutable row changed, while the
    check walks the file in two-row chunks are not lost."""
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 2)
    facts = _facts_path(ledger.path)
    before = _previous(ledger.root, ledger.path, facts)
    after = _check_between(
        ledger.root,
        ledger.path,
        facts,
        [lambda: _record_decision(ledger.root, 901), ledger.commit],
    )
    assert len(after.facts) > len(before.facts)


def test_the_start_up_check_rebinds_an_outcome_below_its_mark(
    effects: _EffectEnvironment,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P2: a review case removed and appended again above its mark while the
    check walks the file rebinds its shadow outcome, still below its own."""
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 2)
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
    case = root._connection.execute(
        "SELECT * FROM review_cases WHERE review_case_id=?", (case_id,)
    ).fetchone()
    field_facts = root._connection.execute(
        "SELECT * FROM review_case_field_facts WHERE review_case_id=?", (case_id,)
    ).fetchall()
    facts = _facts_path(path)
    _previous(root, path, facts)

    def remove_case() -> None:
        sql = _drop_trigger(path, "review_cases_no_delete")
        raw = _raw(path)
        try:
            raw.execute(
                "DELETE FROM review_case_field_facts WHERE review_case_id=?",
                (case_id,),
            )
            raw.execute("DELETE FROM review_cases WHERE review_case_id=?", (case_id,))
        finally:
            raw.close()
        _restore_trigger(path, "review_cases_no_delete", "review_cases", sql)

    def append_case() -> None:
        raw = _raw(path)
        try:
            raw.execute("BEGIN")
            raw.execute(
                "INSERT INTO review_cases VALUES (" + ",".join("?" * len(case)) + ")",
                case,
            )
            # The insert trigger derives them again; keep the recorded rows.
            raw.execute(
                "DELETE FROM review_case_field_facts WHERE review_case_id=?",
                (case_id,),
            )
            for row in field_facts:
                raw.execute(
                    "INSERT INTO review_case_field_facts VALUES ("
                    + ",".join("?" * len(row))
                    + ")",
                    row,
                )
            raw.execute("COMMIT")
        finally:
            raw.close()

    current = _check_between(root, path, facts, [remove_case, append_case])
    bound = current.witnesses["shadow_decision_outcomes"][key]
    assert lookup in bound.dependencies


def _header_version(facts: Path) -> int:
    connection = sqlite3.connect(f"file:{facts}?mode=ro", uri=True)
    try:
        (version,) = connection.execute("SELECT version FROM header").fetchone()
        return int(version)
    finally:
        connection.close()


def test_a_crash_between_an_application_commit_and_the_file_publish(
    ledger: _Ledger,  # noqa: F811
) -> None:
    """P1: the next generation finds the file behind the application and
    catches up exactly; the interrupted publication leaves nothing behind."""
    facts = _facts_path(ledger.path)
    _previous(ledger.root, ledger.path, facts)
    published = _header_version(facts)
    _record_decision(ledger.root, 77)
    child = os.fork()
    if child == 0:  # pragma: no cover - the crashed process
        try:

            def crash(*_: object) -> None:
                os._exit(17)

            activity_facts._insert_facts = crash  # type: ignore[assignment]
            reader, _ = _generation(ledger.root, ledger.path, facts)
            reader.initialize_activity_facts()
        finally:
            os._exit(1)
    _, status = os.waitpid(child, 0)
    # The process died inside the file's write transaction.
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 17
    assert facts.with_name(facts.name + "-journal").exists()
    reader, store = _generation(ledger.root, ledger.path, facts)
    try:
        reader.initialize_activity_facts()
        assert not facts.with_name(facts.name + "-journal").exists()
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
        current = store.contents()
        assert current is not None
        assert current.version[1] > published
    finally:
        reader.close()
        store.close()


def test_the_start_up_check_removes_a_witness_whose_row_is_gone(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row removed while no generation ran, as by a restore, leaves a
    witness that no source row matches. The check sweeps the table's stored
    witnesses in shares of its budget, removes that one and keeps the
    table's mark, so the final step reads no append-only table whole
    (ADR-0117, decision 4)."""
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 2)
    table = "human_decision_events"
    facts = _facts_path(ledger.path)
    _previous(ledger.root, ledger.path, facts)
    sql = _drop_trigger(ledger.path, f"{table}_no_delete")
    raw = _raw(ledger.path)
    try:
        raw.execute(f"DELETE FROM {table} WHERE rowid=(SELECT min(rowid) FROM {table})")
    finally:
        raw.close()
    _restore_trigger(ledger.path, f"{table}_no_delete", table, sql)
    reader, store = _generation(ledger.root, ledger.path, facts)
    shares: list[int] = []
    stored_for = store._stored_for

    def recorded(source: str, keys: list[bytes]) -> dict[bytes, bytes]:
        if store._check is not None and store._check.phase == "rows":
            shares.append(len(keys))
        return stored_for(source, keys)

    swept: list[int] = []
    sweep = store._sweep_witnesses

    def counted(*arguments: Any) -> int:
        read = sweep(*arguments)
        swept.append(read)
        return read

    whole: list[str] = []
    digests = store._digests

    def read_whole(source: str) -> dict[bytes, bytes]:
        whole.append(source)
        return digests(source)

    monkeypatch.setattr(store, "_stored_for", recorded)
    monkeypatch.setattr(store, "_sweep_witnesses", counted)
    monkeypatch.setattr(store, "_digests", read_whole)
    try:
        activity = reader._field_effect_activity
        activity._activity_fact_step()
        while (check := store._check) is not None and check.phase == "rows":
            activity._activity_fact_step()
        assert check is not None
        assert table in check.marks
        assert "field_effect_events" in check.marks
        assert shares and max(shares) <= 2
        assert swept and max(swept) <= 2
        reader.initialize_activity_facts()
        # Each table that may change in place is read from its change
        # numbers, so the final step reads none whole (#2108).
        assert check.marked
        assert not set(whole) & (check.append_only | check.marked)
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
    finally:
        reader.close()
        store.close()


def test_a_restored_older_database_keeps_every_append_only_mark(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backup restored beside a newer file has the same ledger state, so
    the file is kept (ADR-0117, decisions 5 and 9). Its witnesses for rows
    the backup lacks are swept away in bounded shares, every append-only
    table keeps its mark, and the final step reads none of them whole."""
    facts = _facts_path(ledger.path)
    newer = _restored(ledger, facts)
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 2)
    reader, store = _generation(ledger.root, ledger.path, facts)
    whole = _whole_reads(monkeypatch, store)
    try:
        activity = reader._field_effect_activity
        activity._activity_fact_step()
        while (check := store._check) is not None and check.phase == "rows":
            activity._activity_fact_step()
        assert check is not None
        assert set(check.marks) == check.append_only
        reader.initialize_activity_facts()
        # Each table that may change in place is read from its change
        # numbers, so the final step reads none whole (#2108).
        assert check.marked
        assert not set(whole) & (check.append_only | check.marked)
        current = store.contents()
        assert current is not None
        assert set(newer.facts) - set(current.facts)
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
    finally:
        reader.close()
        store.close()


def _restored(ledger: _Ledger, facts: Path) -> activity_facts._Contents:  # noqa: F811
    """Leave ``facts`` three decisions ahead of an older copy put back over
    the database, as a backup restore does; return the newer file."""
    _previous(ledger.root, ledger.path, facts)
    older = sqlite3.connect(":memory:")
    try:
        ledger.root._connection.backup(older)
        for index in range(1, 4):
            _record_decision(ledger.root, index)
        newer = _previous(ledger.root, ledger.path, facts)
        older.backup(ledger.root._connection)
    finally:
        older.close()
    return newer


def _whole_reads(
    monkeypatch: pytest.MonkeyPatch, store: ActivityFactStore
) -> list[str]:
    """Every table ``store`` witnesses whole from now on."""
    whole: list[str] = []
    digests = store._digests

    def read_whole(source: str) -> dict[bytes, bytes]:
        whole.append(source)
        return digests(source)

    monkeypatch.setattr(store, "_digests", read_whole)
    return whole


def test_rows_added_while_a_restored_table_is_swept_keep_its_mark(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row written after its table's rows were read can reuse the key of a
    stale witness from the newer file. The sweep removes that witness too,
    so the final step admits the row from the mark and still reads no
    append-only table whole."""
    facts = _facts_path(ledger.path)
    _restored(ledger, facts)
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 2)
    reader, store = _generation(ledger.root, ledger.path, facts)
    whole = _whole_reads(monkeypatch, store)
    try:
        activity = reader._field_effect_activity
        activity._activity_fact_step()
        while (check := store._check) is not None and not (
            check.sweeping and activity_facts._TABLES[check.index] == "human_decisions"
        ):
            activity._activity_fact_step()
        for index in range(4, 7):
            _record_decision(ledger.root, index)
        while (check := store._check) is not None and check.phase == "rows":
            activity._activity_fact_step()
        assert check is not None
        assert set(check.marks) == check.append_only
        reader.initialize_activity_facts()
        # Each table that may change in place is read from its change
        # numbers, so the final step reads none whole (#2108).
        assert check.marked
        assert not set(whole) & (check.append_only | check.marked)
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
    finally:
        reader.close()
        store.close()


@pytest.mark.parametrize("key", [b"(99999999999999999999,)", b"('\\ud800',)"])
def test_a_stored_key_no_row_could_have_costs_only_its_tables_mark(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    key: bytes,
) -> None:
    """A witness key written outside the product that no SQLite row could
    carry is not looked up: its table keeps no mark, the final step reads it
    whole and removes the key, and the file serves."""
    facts = _facts_path(ledger.path)
    _previous(ledger.root, ledger.path, facts)
    raw = sqlite3.connect(facts, isolation_level=None)
    try:
        raw.execute(
            "INSERT INTO witnesses VALUES('human_decisions',?,zeroblob(32))", (key,)
        )
    finally:
        raw.close()
    reader, store = _generation(ledger.root, ledger.path, facts)
    try:
        activity = reader._field_effect_activity
        activity._activity_fact_step()
        while (check := store._check) is not None and check.phase == "rows":
            activity._activity_fact_step()
        assert check is not None
        assert "human_decisions" not in check.marks
        reader.initialize_activity_facts()
        assert not store._disabled and not store._rebuilt
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
    finally:
        reader.close()
        store.close()


def test_a_lock_held_during_the_check_keeps_its_progress(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A share rolled back by another process's lock is taken again by the
    next step; the check does not start over."""
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 8)
    facts = _facts_path(ledger.path)
    reader, store = _generation(ledger.root, ledger.path, facts)
    try:
        activity = reader._field_effect_activity
        for _ in range(3):
            activity._activity_fact_step()
        check = store._check
        assert check is not None and check.phase == "rows"
        before = (check.index, check.after, check.matched, check.inserted)
        other = sqlite3.connect(facts, isolation_level=None)
        try:
            other.execute("BEGIN")
            other.execute("SELECT count(*) FROM witnesses").fetchone()
            activity._activity_fact_step()
        finally:
            other.execute("COMMIT")
            other.close()
        held = store._check
        assert held is not None and held is not check
        assert (held.index, held.after, held.matched, held.inserted) == before
        assert not store._disabled and facts.exists()
        reader.initialize_activity_facts()
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
    finally:
        reader.close()
        store.close()


def test_requests_in_a_row_finish_a_first_build_without_the_projector(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requests that keep the reader busy leave the projector no turn, so each
    one takes its own bounded step of the build before it serves the canonical
    page, and the facts serve once the build is done (ADR-0117)."""
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 4)
    monkeypatch.setattr(activity_facts, "_PROJECT_CANDIDATES", 4)
    monkeypatch.setattr(field_effect_activity, "_ACTIVITY_REQUEST_STEP_SECONDS", 0.0)
    reader, store = _generation(ledger.root, ledger.path, _facts_path(ledger.path))
    canonical = _pages(ledger.canonical)
    activity = reader._field_effect_activity
    try:
        requests = 0
        while not activity._activity_fact_ready:
            assert requests < 500
            assert _pages(reader, QUERIES[:1]) == _pages(ledger.canonical, QUERIES[:1])
            requests += 1
        assert requests > 1
        served = activity._activity_fact_page
        monkeypatch.setattr(
            activity,
            "_activity_fact_page",
            lambda **query: served(**query) or pytest.fail("served canonically"),
        )
        assert _pages(reader) == canonical
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
    finally:
        reader.close()
        store.close()


def test_the_start_up_check_pages_a_table_without_rowid_by_its_key(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A WITHOUT ROWID table is read in shares of the budget, in primary key
    order, like any other: here the owner's decision events are read as one."""
    table = "human_decision_events"
    rowid_tables = activity_facts._rowid_tables
    monkeypatch.setattr(
        activity_facts,
        "_rowid_tables",
        lambda connection: rowid_tables(connection) - {table},
    )
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 2)
    raw = _raw(ledger.path)
    try:
        (rows,) = raw.execute(f"SELECT count(*) FROM {table}").fetchone()
    finally:
        raw.close()
    assert rows > 2
    facts = _facts_path(ledger.path)
    _previous(ledger.root, ledger.path, facts)
    reader, store = _generation(ledger.root, ledger.path, facts)
    read: list[int] = []
    stored_for = store._stored_for

    def recorded(source: str, keys: list[bytes]) -> dict[bytes, bytes]:
        if source == table and store._check is not None:
            read.append(len(keys))
        return stored_for(source, keys)

    monkeypatch.setattr(store, "_stored_for", recorded)
    try:
        reader.initialize_activity_facts()
        assert read and max(read) <= 2 and sum(read) == rows
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
    finally:
        reader.close()
        store.close()


def test_a_first_build_keeps_the_marks_of_tables_it_witnessed_in_shares(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Witnesses an earlier share wrote are its own, not stale ones: a new
    file's append-only tables keep their marks, so the final step reads only
    rows above them, not each table whole."""
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 2)
    reader, store = _generation(ledger.root, ledger.path, _facts_path(ledger.path))
    try:
        activity = reader._field_effect_activity
        activity._activity_fact_step()
        while (check := store._check) is not None and check.phase == "rows":
            activity._activity_fact_step()
        assert check is not None
        raw = _raw(ledger.path)
        try:
            larger = {
                table
                for table in check.append_only
                if raw.execute(f"SELECT count(*) FROM {table}").fetchone()[0] > 2
            }
        finally:
            raw.close()
        assert "field_effect_events" in larger
        assert larger <= set(check.marks)
        whole: list[str] = []
        digests = store._digests

        def recorded(table: str) -> dict[bytes, bytes]:
            whole.append(table)
            return digests(table)

        monkeypatch.setattr(store, "_digests", recorded)
        reader.initialize_activity_facts()
        assert set(whole).isdisjoint(check.append_only)
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
    finally:
        reader.close()
        store.close()
