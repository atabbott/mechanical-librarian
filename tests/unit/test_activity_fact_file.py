"""The private Activity fact file under every failure ADR-0117 names.

Each case damages, replaces or starves the file, then proves three things:
Activity's pages equal the canonical projection, the reader's start-up does
not stop, and building the file again calls no provider or reviewer (no
socket opens and no process starts). A file found unusable when it opens is
discarded and made again; damage found while serving is built again in the
background once per process; a failed write, or a second damage, leaves the
store disabled until restart, and Activity answers from the canonical path.
"""

from __future__ import annotations

import ast
import gc
import hashlib
import inspect
import math
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import textwrap
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

import pytest

from mechanical_librarian.adapters.persistence import (
    activity_fact_file,
    activity_facts,
)
from mechanical_librarian.adapters.persistence.activity_facts import ActivityFactStore
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.bootstrap.composition import (
    open_field_effect_activity_readers,
)
from tests.support.store_runtime import quiet_store_runtime
from tests.unit.test_activity_background_projection import (
    _configuration,
    _poll,
    _settled,
)
from tests.unit.test_activity_fact_restart import (
    _assert_served_exactly,
    _generation,
    _previous,
)
from tests.unit.test_activity_fact_witness import (  # noqa: F401
    QUERIES,
    _facts_path,
    _full_witness,
    _Ledger,
    _pages,
    _record_decision,
    ledger,
)


@pytest.fixture(autouse=True)
def no_provider_or_reviewer(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Record, and refuse, any socket connection or child process."""
    calls: list[str] = []

    def refused(name: str) -> Callable[..., object]:
        def call(*_: object, **__: object) -> object:
            calls.append(name)
            raise OSError(f"{name} is refused in this test")

        return call

    monkeypatch.setattr(socket.socket, "connect", refused("connect"))
    monkeypatch.setattr(socket.socket, "connect_ex", refused("connect_ex"))
    monkeypatch.setattr(socket, "create_connection", refused("create_connection"))
    monkeypatch.setattr(subprocess, "Popen", refused("Popen"))
    yield calls
    assert calls == []


def _raw(facts: Path) -> sqlite3.Connection:
    return sqlite3.connect(facts, isolation_level=None)


def _borrower(reader: SQLiteMetadataReportRepository) -> int:
    return reader._field_effect_activity._activity_fact_borrower


def _restarted(
    ledger: _Ledger,  # noqa: F811
    facts: Path,
) -> None:
    """A new generation on ``facts`` starts, and serves exactly."""
    reader, store = _generation(ledger.root, ledger.path, facts)
    try:
        reader.initialize_activity_facts()
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
        information = os.lstat(facts)
        assert os.path.isfile(facts) and not os.path.islink(facts)
        assert information.st_mode & 0o777 == 0o600
        with _raw(facts) as check:
            assert check.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    finally:
        reader.close()
        store.close()


def _canonical_only(
    ledger: _Ledger,  # noqa: F811
    reader: SQLiteMetadataReportRepository,
    store: ActivityFactStore,
) -> None:
    """The store is disabled and the reader answers canonically."""
    assert store.status(_borrower(reader)) is None
    assert _pages(reader) == _pages(ledger.canonical)
    assert reader._field_effect_activity._activity_facts is None


def test_a_missing_file_is_made_owner_only(ledger: _Ledger) -> None:  # noqa: F811
    facts = _facts_path(ledger.path)
    assert not facts.exists()
    _restarted(ledger, facts)


def test_a_truncated_file_is_discarded_and_made_again(
    ledger: _Ledger,  # noqa: F811
) -> None:
    facts = _facts_path(ledger.path)
    _previous(ledger.root, ledger.path, facts)
    size = facts.stat().st_size
    with open(facts, "r+b") as handle:
        handle.truncate(size // 3)
    _restarted(ledger, facts)


@pytest.mark.parametrize(
    "change",
    [
        # An older format of the file.
        "UPDATE header SET format=format-1",
        # A header from another build.
        "UPDATE header SET build=zeroblob(32)",
        # A header bound to another application database.
        "UPDATE header SET derived_epoch=derived_epoch+1",
        # Another schema.
        "CREATE TABLE extra(value INTEGER) STRICT",
    ],
    ids=["older-format", "other-build", "other-database", "other-schema"],
)
def test_a_foreign_header_or_schema_is_discarded_and_made_again(
    ledger: _Ledger,  # noqa: F811
    change: str,
) -> None:
    facts = _facts_path(ledger.path)
    _previous(ledger.root, ledger.path, facts)
    with _raw(facts) as raw:
        raw.execute(change)
    _restarted(ledger, facts)


def test_a_stale_journal_is_rolled_back_before_the_file_serves(
    ledger: _Ledger,  # noqa: F811
) -> None:
    facts = _facts_path(ledger.path)
    _previous(ledger.root, ledger.path, facts)
    journal = facts.with_name(facts.name + "-journal")
    child = os.fork()
    if child == 0:  # pragma: no cover - the crashed writer
        try:
            raw = _raw(facts)
            raw.execute("BEGIN IMMEDIATE")
            raw.execute("UPDATE fact_documents SET document=x'00'")
            raw.execute("UPDATE header SET version=version+1")
            os._exit(17)
        finally:
            os._exit(1)
    _, status = os.waitpid(child, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 17
    assert journal.exists()
    _restarted(ledger, facts)
    assert not journal.exists()


def test_a_wal_mode_header_is_discarded_and_made_again(
    ledger: _Ledger,  # noqa: F811
) -> None:
    facts = _facts_path(ledger.path)
    _previous(ledger.root, ledger.path, facts)
    with _raw(facts) as raw:
        assert raw.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    with open(facts, "rb") as handle:
        assert handle.read(20)[18:20] == b"\x02\x02"
    _restarted(ledger, facts)


def test_a_file_readable_by_others_is_discarded_and_made_again(
    ledger: _Ledger,  # noqa: F811
) -> None:
    facts = _facts_path(ledger.path)
    _previous(ledger.root, ledger.path, facts)
    facts.chmod(0o644)
    _restarted(ledger, facts)


def test_a_symlink_is_removed_and_its_target_left_alone(
    ledger: _Ledger,  # noqa: F811
) -> None:
    facts = _facts_path(ledger.path)
    target = _facts_path(ledger.path)
    _previous(ledger.root, ledger.path, target)
    before = target.read_bytes()
    facts.symlink_to(target)
    _restarted(ledger, facts)
    assert target.read_bytes() == before


def test_a_directory_is_never_removed_and_the_store_stays_disabled(
    ledger: _Ledger,  # noqa: F811
) -> None:
    facts = _facts_path(ledger.path)
    facts.mkdir()
    (facts / "kept").write_text("kept")
    reader, store = _generation(ledger.root, ledger.path, facts)
    try:
        reader.initialize_activity_facts()
        _canonical_only(ledger, reader, store)
        assert (facts / "kept").read_text() == "kept"
    finally:
        reader.close()
        store.close()


def _newest(facts: Path) -> tuple[bytes, bytes]:
    with _raw(facts) as raw:
        row = raw.execute(
            "SELECT kind,identity FROM facts_order "
            "ORDER BY occurred_at DESC,event_id DESC,kind,identity LIMIT 1"
        ).fetchone()
    return cast("tuple[bytes, bytes]", tuple(row))


def _tamper_document(facts: Path) -> None:
    """Change the newest stored event without its digest."""
    with _raw(facts) as raw:
        raw.execute(
            "UPDATE fact_documents SET document=CAST(document||x'20' AS BLOB) "
            "WHERE kind=? AND identity=?",
            _newest(facts),
        )


def test_damage_found_while_serving_is_built_again_in_the_background_once(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0117 decision 5: a digest mismatch found by a read discards the
    file; Activity serves canonically while the projector builds it again.
    A second damage in the same process leaves the store disabled."""
    _poll(monkeypatch)
    facts = _facts_path(ledger.path)
    store = ActivityFactStore(facts)
    history, _, _, close = open_field_effect_activity_readers(
        _configuration(), ledger.path, ledger.root.authority, None, store
    )
    reader = cast("SQLiteMetadataReportRepository", history._repository)
    try:
        assert _settled(reader)
        first = store.status(_borrower(reader))
        assert first is not None and first.serving
        _tamper_document(facts)
        assert _pages(reader) == _pages(ledger.canonical)
        assert store._rebuilt and not store._disabled
        assert _settled(reader)
        rebuilt = store.status(_borrower(reader))
        assert rebuilt is not None and rebuilt.serving
        assert rebuilt.version is not None and first.version is not None
        assert rebuilt.version[0] is not first.version[0]
        contents = store.contents()
        assert contents is not None
        assert contents.witnesses == _full_witness(ledger.path).witnesses
        assert _pages(reader) == _pages(ledger.canonical)
        _tamper_document(facts)
        assert _pages(reader) == _pages(ledger.canonical)
        assert store._disabled and store.status(_borrower(reader)) is None
        assert not facts.exists()
        assert _pages(reader) == _pages(ledger.canonical)
    finally:
        close()
        store.close()


def test_a_malformed_read_while_serving_is_built_again(
    ledger: _Ledger,  # noqa: F811
) -> None:
    """Pages overwritten in place make SQLite report a malformed file; a read
    that finds it is damage like a digest mismatch."""
    facts = ledger.store._path
    with _raw(facts) as raw:
        (size,) = raw.execute("PRAGMA page_size").fetchone()
        (count,) = raw.execute("PRAGMA page_count").fetchone()
    with open(facts, "r+b") as handle:
        for page in range(1, count):
            handle.seek(page * size)
            handle.write(b"\xa5" * size)
        # Move the change counter so the open connection drops its cache.
        handle.seek(24)
        counter = int.from_bytes(handle.read(4), "big")
        handle.seek(24)
        handle.write(((counter + 1) % 2**32).to_bytes(4, "big"))
    ledger.read()
    assert ledger.store._rebuilt and not ledger.store._disabled
    assert _pages(ledger.reader) == _pages(ledger.canonical)
    ledger.reader.initialize_activity_facts()
    head = ledger.store.status(_borrower(ledger.reader))
    assert head is not None and head.serving
    ledger.assert_exact()


def test_an_order_row_missing_its_document_is_damage(
    ledger: _Ledger,  # noqa: F811
) -> None:
    """A page shorter than one page takes its rows as the total, so a fact
    whose document is gone is read, and refused, rather than silently left
    out of the page and its count."""
    facts = ledger.store._path
    newest = _newest(facts)
    with _raw(facts) as raw:
        (text,) = raw.execute(
            "SELECT search FROM facts_order WHERE kind=? AND identity=?", newest
        ).fetchone()
        raw.execute("DELETE FROM fact_documents WHERE kind=? AND identity=?", newest)
    # A search the fact matches, read first: its page is short.
    query = ((text.decode()[:8], "all", 90, 1, 25),)
    assert _pages(ledger.reader, query) == _pages(ledger.canonical, query)
    assert ledger.store._rebuilt and not ledger.store._disabled
    assert _pages(ledger.reader) == _pages(ledger.canonical)
    ledger.reader.initialize_activity_facts()
    head = ledger.store.status(_borrower(ledger.reader))
    assert head is not None and head.serving
    ledger.assert_exact()


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE facts_order SET search=CAST('zzz-tampered' AS BLOB) "
        "WHERE kind=? AND identity=?",
        "UPDATE facts_order SET occurred_at=occurred_at+86400 "
        "WHERE kind=? AND identity=?",
        "DELETE FROM facts_order WHERE kind=? AND identity=?",
    ],
    ids=["search-text", "order-row", "order-row-removed"],
)
def test_a_changed_or_removed_part_of_a_fact_is_found_within_one_lap(
    ledger: _Ledger,  # noqa: F811
    change: str,
) -> None:
    """ADR-0117 decision 3: the sweep renders 16 candidates again at a time,
    so a fact changed in the file outside the product is found within one lap,
    and so is one whose order row is gone, which no page or count can show
    (#2514)."""
    store = ledger.store
    facts = store._path
    tampered = _newest(facts)
    with _raw(facts) as raw:
        raw.execute(change, tampered)
    contents = store.contents()
    assert contents is not None
    candidate = (tampered[0].decode(), tampered[1].decode())
    assert contents.facts.get(candidate) != _full_rendered(ledger, candidate)
    queries = (*QUERIES, ("zzz-tampered", "all", 90, 1, 25))
    with _raw(facts) as raw:
        (candidates,) = raw.execute(
            "SELECT count(*) FROM (SELECT DISTINCT kind,identity "
            "FROM witness_candidates)"
        ).fetchone()
    lap = math.ceil(candidates / activity_facts._RERENDER_FACTS) + 1
    for _ in range(lap):
        ledger.read()
    after = store.contents()
    assert after is not None
    assert after.facts[candidate] == _full_rendered(ledger, candidate)
    assert not store._rebuilt and not store._disabled
    assert _pages(ledger.reader, queries) == _pages(ledger.canonical, queries)


def test_a_second_order_row_for_one_event_is_refused_by_the_file(
    ledger: _Ledger,  # noqa: F811
) -> None:
    """ADR-0117 decision 3: one event has one order row, so a copy written
    outside the product cannot be served twice or hide from the sweep."""
    facts = ledger.store._path
    kind, identity = _newest(facts)
    with _raw(facts) as raw, pytest.raises(sqlite3.IntegrityError):
        raw.execute(
            "INSERT INTO facts_order SELECT occurred_at-1,event_id,kind,identity,"
            "event_type,search FROM facts_order WHERE kind=? AND identity=?",
            (kind, identity),
        )
    ledger.read()
    assert not ledger.store._rebuilt and not ledger.store._disabled
    ledger.assert_exact()


def test_another_reader_holding_the_file_leaves_it_for_the_next_read(
    ledger: _Ledger,  # noqa: F811
) -> None:
    """A backup or a shell reading the file past its busy timeout makes that
    publication wait for a later read: the file is neither disabled nor
    deleted, and the next read publishes and serves from it."""
    store = ledger.store
    facts = store._path
    before = store._version
    other = _raw(facts)
    try:
        other.execute("BEGIN")
        other.execute("SELECT count(*) FROM fact_documents").fetchone()
        _record_decision(ledger.root, 1)
        ledger.read()
        assert store._version == before
    finally:
        other.execute("COMMIT")
        other.close()
    assert facts.exists()
    assert not store._disabled and not store._rebuilt and ledger.serving()
    assert _pages(ledger.reader) == _pages(ledger.canonical)
    assert store._version > before
    head = store.status(_borrower(ledger.reader))
    assert head is not None and head.serving
    ledger.assert_exact()


def test_a_new_python_or_sqlite_names_another_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Search text is case-folded by Python and events are rendered with
    SQLite's JSON functions, so either runtime changing discards the file."""
    build = activity_fact_file.build_digest
    build.cache_clear()
    try:
        current = build()
        monkeypatch.setattr(sys, "version", sys.version + " (another)")
        build.cache_clear()
        python = build()
        monkeypatch.undo()
        monkeypatch.setattr(sqlite3, "sqlite_version", "0.0.0")
        build.cache_clear()
        assert len({current, python, build()}) == 3
    finally:
        monkeypatch.undo()
        build.cache_clear()
    assert build() == current


def _full_rendered(
    ledger: _Ledger,  # noqa: F811
    candidate: activity_facts.Candidate,
) -> activity_facts.ActivityFact:
    """The candidate's fact as a cold build of the same bytes renders it."""
    rendered = ledger.canonical._field_effect_activity._project_activity_facts(
        {candidate}
    )
    return rendered[candidate]


def test_a_document_over_the_read_bound_is_refused_unread(
    ledger: _Ledger,  # noqa: F811
) -> None:
    """A rendered event over 12 MiB never leaves SQLite: the read selects
    NULL in its place, so it is damage like a digest mismatch."""
    store = ledger.store
    facts = store._path
    newest = _newest(facts)
    document = b"{" + b" " * activity_facts._DOCUMENT_LIMIT + b"}"
    with _raw(facts) as raw:
        raw.execute(
            "UPDATE fact_documents SET document=?,digest=? WHERE kind=? AND identity=?",
            (document, hashlib.sha256(document).digest(), *newest),
        )
        (selected,) = raw.execute(
            "SELECT "
            + activity_facts._FACT_COLUMNS.split(",")[0]
            + activity_facts._FACT_JOIN
            + " WHERE o.kind=? AND o.identity=?",
            newest,
        ).fetchone()
    assert selected is None
    head = store.status(_borrower(ledger.reader))
    assert head is not None and head.version is not None
    assert (
        store.page(
            head.version,
            search=None,
            event_type="all",
            occurred_after=0,
            page=1,
            page_size=25,
        )
        is None
    )
    assert store._rebuilt and not store._disabled
    assert _pages(ledger.reader) == _pages(ledger.canonical)


def _decisions(ledger: _Ledger) -> int:  # noqa: F811
    (count,) = ledger.root._connection.execute(
        "SELECT count(*) FROM human_decisions"
    ).fetchone()
    return int(count)


def test_a_full_disk_while_the_owner_decides_disables_the_store(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0117 decision 6: SQLITE_FULL on the file stops neither the owner's
    decision nor Activity, which answers canonically from then on."""
    store = ledger.store
    db = store._db
    assert db is not None
    # No free page is left for the facts the decisions below render.
    db.execute("VACUUM")
    (pages,) = db.execute("PRAGMA page_count").fetchone()
    assert db.execute(f"PRAGMA max_page_count={pages}").fetchone() == (pages,)
    failures: list[BaseException | None] = []
    fail = store._fail

    def observed(*, damaged: bool = False) -> None:
        failures.append(sys.exc_info()[1])
        fail(damaged=damaged)

    monkeypatch.setattr(store, "_fail", observed)
    before = _decisions(ledger)
    for index in range(4):
        _record_decision(ledger.root, 500 + index)
    assert _decisions(ledger) == before + 4
    ledger.read()
    (error,) = failures
    assert isinstance(error, sqlite3.OperationalError)
    assert error.sqlite_errorcode & 0xFF == sqlite3.SQLITE_FULL
    _canonical_only(ledger, ledger.reader, store)
    assert not store._path.exists()
    assert _decisions(ledger) == before + 4


def test_an_io_error_on_write_disables_the_store(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing(*_: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(activity_facts, "_insert_facts", failing)
    before = _decisions(ledger)
    _record_decision(ledger.root, 501)
    ledger.read()
    assert _decisions(ledger) == before + 1
    _canonical_only(ledger, ledger.reader, ledger.store)
    assert not ledger.store._path.exists()


def test_marks_that_move_alone_keep_the_published_version(
    ledger: _Ledger,  # noqa: F811
) -> None:
    """A changed refresh whose only change is the marks writes them without
    a publication, so every borrower's stamp at that version stays current."""
    store = ledger.store
    facts = store._path
    before = store.status(_borrower(ledger.reader))
    assert before is not None and before.serving
    published = store.contents()
    assert published is not None
    with _raw(facts) as raw:
        (table,) = raw.execute("SELECT source FROM marks LIMIT 1").fetchone()
        raw.execute("DELETE FROM marks WHERE source=?", (table,))
    # A commit that leaves every witnessed byte as it was still moves the
    # revision.
    connection = ledger.root._connection
    revision = ledger.reader._field_effect_activity._activity_projection_revision()
    connection.execute("BEGIN IMMEDIATE")
    for step in ("+1", "-1"):
        connection.execute(
            f"UPDATE metadata_policy_transitions SET updated_at=updated_at{step}"
        )
    connection.execute("COMMIT")
    assert (
        ledger.reader._field_effect_activity._activity_projection_revision() != revision
    )
    ledger.read()
    after = store.status(_borrower(ledger.reader))
    assert after is not None and after.serving
    assert after.version == before.version
    contents = store.contents()
    assert contents is not None
    assert table in contents.marks
    full = _full_witness(ledger.path)
    assert contents.marks == full.marks
    # The commit stamped a transition twice, so the change marks moved too,
    # with nothing read again and nothing published (#2108).
    assert contents.change_marks == full.change_marks != published.change_marks
    assert contents.witnesses == published.witnesses
    stamp = ledger.reader._field_effect_activity._activity_fact_stamp
    assert stamp is not None and stamp[2] == before.version
    assert (
        stamp[0] == ledger.reader._field_effect_activity._activity_projection_revision()
    )
    assert _pages(ledger.reader) == _pages(ledger.canonical)


def _open_descriptors(path: Path) -> list[str]:
    found = []
    for name in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{name}")
        except OSError:
            continue
        if target.startswith(str(path)):
            found.append(target)
    return found


def test_a_generation_that_owns_its_store_closes_it_after_its_readers(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _poll(monkeypatch)
    facts = _facts_path(ledger.path)
    store = ActivityFactStore(facts)
    history, _, _, close = open_field_effect_activity_readers(
        _configuration(),
        ledger.path,
        ledger.root.authority,
        None,
        store,
        own_facts=True,
    )
    reader = cast("SQLiteMetadataReportRepository", history._repository)
    assert _settled(reader)
    assert store._db is not None and _open_descriptors(facts)
    gc.collect()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        close()
        gc.collect()
    assert [item for item in caught if item.category is ResourceWarning] == []
    assert store._db is None and store._disabled
    assert _open_descriptors(facts) == []
    store.close()


def test_the_activation_closes_its_store_after_its_generations(
    tmp_path: Path,
) -> None:
    with quiet_store_runtime(tmp_path, 1) as runtime:
        runtime.start()
        activation = runtime.activation
        assert activation is not None
        store = activation.activity_facts
        facts = store._path
        borrower = open_repository(
            runtime.database, create=False, authority=runtime.control.authority
        )
        borrower.configure_activity_page_reader(store)
        borrower.initialize_activity_facts()
        borrower.close()
        assert store._db is not None and _open_descriptors(facts)
        runtime.stop()
        # The generation closed its readers; the store outlives it.
        assert store._db is not None
        gc.collect()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            activation.close()
            activation.close()
            gc.collect()
        assert [item for item in caught if item.category is ResourceWarning] == []
        assert store._db is None and store._disabled
        assert _open_descriptors(facts) == []
        assert store.status(1) is None


def _locked_bodies(tree: ast.AST) -> Iterator[ast.With]:
    for node in ast.walk(tree):
        if isinstance(node, ast.With):
            for item in node.items:
                expression = item.context_expr
                if isinstance(expression, ast.Call):
                    expression = expression.func
                if ast.unparse(expression) in {"self._lock", "self._held"}:
                    yield node


def test_the_store_lock_is_never_held_while_another_lock_is_taken() -> None:
    """Statically: under the store lock no lock is acquired, no projection
    runs, and no method that takes a lock itself is called."""
    source = textwrap.dedent(inspect.getsource(ActivityFactStore))
    tree = ast.parse(source)
    (cls,) = tree.body
    assert isinstance(cls, ast.ClassDef)
    locking = {
        method.name
        for method in cls.body
        if isinstance(method, ast.FunctionDef)
        and any(isinstance(node, ast.With) for node in ast.walk(method))
    } | {"refresh"}
    bodies = list(_locked_bodies(cls))
    assert bodies
    for node in bodies:
        for statement in node.body:
            for inner in ast.walk(statement):
                if isinstance(inner, ast.With):
                    raise AssertionError(ast.unparse(inner.items[0].context_expr))
                if not isinstance(inner, ast.Call):
                    continue
                called = ast.unparse(inner.func)
                assert not called.endswith(".acquire"), called
                assert called != "project", called
                if called.startswith("self."):
                    assert called.removeprefix("self.") not in locking, called


# A new file is filled without a journal and without syncs until its first
# start-up check ends (#2856). It cannot be rolled back: a crash or a failure
# half way costs the file, never a wrong answer.
_JOURNALED = ("delete", 2)
_UNJOURNALED = ("off", 0)


@pytest.fixture
def filling(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[tuple[SQLiteMetadataReportRepository, ActivityFactStore]]:
    """A generation that has taken two short steps into a new file."""
    monkeypatch.setattr(activity_facts, "_CHECK_ROWS", 16)
    monkeypatch.setattr(activity_facts, "_FILL_SYNC_SHARES", 3)
    # Few enough that the check has pending candidates to group.
    monkeypatch.setattr(activity_facts, "_PROJECT_CANDIDATES", 4)
    reader, store = _generation(ledger.root, ledger.path, _facts_path(ledger.path))
    try:
        for _ in range(2):
            reader._field_effect_activity._activity_fact_step()
        assert store._check is not None and store._version == 2
        yield reader, store
    finally:
        reader.close()
        store.close()


def _state(store: ActivityFactStore) -> tuple[tuple[object, object], int]:
    """How the store writes its file, and whether the file says complete."""
    db = store._db
    assert db is not None
    (journal,) = db.execute("PRAGMA journal_mode").fetchone()
    (synchronous,) = db.execute("PRAGMA synchronous").fetchone()
    (complete,) = db.execute("SELECT complete FROM header").fetchone()
    return (journal, synchronous), complete


def _raising(error: Exception) -> Callable[..., None]:
    def write(*_: object) -> None:
        raise error

    return write


def test_a_new_file_is_journaled_once_its_check_ends(
    ledger: _Ledger,  # noqa: F811
    filling: tuple[SQLiteMetadataReportRepository, ActivityFactStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The file reaches the disk before it says it is complete, with neither
    the reader's snapshot nor the store lock held."""
    reader, store = filling
    assert _state(store) == (_UNJOURNALED, 0)
    synced: list[tuple[bool, bool, int]] = []
    sync = activity_facts.sync

    def observed(path: Path) -> None:
        connection = reader._field_effect_activity._connection
        held = store._lock.locked()
        synced.append((connection.in_transaction, held, _state(store)[1]))
        sync(path)

    ended: list[tuple[tuple[object, object], int]] = []
    end_filling = activity_facts.end_filling

    def ending(db: sqlite3.Connection) -> None:
        end_filling(db)
        ended.append(_state(store))

    monkeypatch.setattr(activity_facts, "sync", observed)
    monkeypatch.setattr(activity_facts, "end_filling", ending)
    phases = set()
    borrower = reader._field_effect_activity._activity_fact_borrower
    while (head := store.status(borrower)) is not None and not head.checked:
        assert store._check is not None
        phases.add(store._check.phase)
        journaled, complete = _state(store)
        assert journaled == (_JOURNALED if complete else _UNJOURNALED)
        reader._field_effect_activity._activity_fact_step()
    assert phases == {"rows", "group", "complete", "final"}
    # One sync for every three shares published, and the last before the mark.
    assert len(synced) > 2 and set(synced) == {(False, False, 0)}
    assert ended == [(_JOURNALED, 0)]
    assert _state(store) == (_JOURNALED, 1) and not store._filling
    reader.initialize_activity_facts()
    _assert_served_exactly(ledger.root, ledger.path, reader, store)


def test_a_file_left_part_filled_is_discarded_when_it_opens(
    ledger: _Ledger,  # noqa: F811
    filling: tuple[SQLiteMetadataReportRepository, ActivityFactStore],
) -> None:
    left = _facts_path(ledger.path)
    shutil.copy(filling[1]._path, left)
    inode = left.stat().st_ino
    keep = left.with_name(left.name + ".kept")
    keep.hardlink_to(left)
    reader, store = _generation(ledger.root, ledger.path, left)
    try:
        reader._field_effect_activity._activity_fact_step()
        assert left.stat().st_ino != inode and store._version == 1
        reader.initialize_activity_facts()
        _assert_served_exactly(ledger.root, ledger.path, reader, store)
    finally:
        reader.close()
        store.close()


def test_a_complete_file_keeps_its_journal_through_the_next_check(
    ledger: _Ledger,  # noqa: F811
) -> None:
    facts = _facts_path(ledger.path)
    _previous(ledger.root, ledger.path, facts)
    reader, store = _generation(ledger.root, ledger.path, facts)
    try:
        reader._field_effect_activity._activity_fact_step()
        assert store._check is not None
        assert _state(store) == (_JOURNALED, 1)
    finally:
        reader.close()
        store.close()


def test_a_failed_write_to_a_part_filled_file_disables_the_store(
    filling: tuple[SQLiteMetadataReportRepository, ActivityFactStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader, store = filling
    error = sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(activity_facts, "_write_witnesses", _raising(error))
    reader._field_effect_activity._activity_fact_step()
    assert store._disabled and not store._path.exists()


def test_a_failed_sync_of_a_part_filled_file_disables_the_store(
    filling: tuple[SQLiteMetadataReportRepository, ActivityFactStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reader, store = filling
    monkeypatch.setattr(activity_facts, "sync", _raising(OSError("fsync")))
    reader._field_effect_activity._activity_fact_step()
    assert store._disabled and not store._path.exists()


def test_running_out_of_memory_discards_a_part_filled_file(
    filling: tuple[SQLiteMetadataReportRepository, ActivityFactStore],
) -> None:
    """SQLite has then ended the transaction, but cannot undo what it wrote."""
    _, store = filling

    def write(db: sqlite3.Connection) -> None:
        db.execute("DELETE FROM witnesses")
        db.execute("COMMIT")
        raise MemoryError

    with pytest.raises(MemoryError):
        store._publish(store._version, write)
    assert store._rebuilt and not store._disabled and not store._path.exists()


def test_an_error_half_way_into_a_part_filled_file_makes_it_again(
    ledger: _Ledger,  # noqa: F811
    filling: tuple[SQLiteMetadataReportRepository, ActivityFactStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An error that is not the file's own would only roll a journaled file
    back; here the part already written cannot be taken out again."""
    reader, store = filling
    with monkeypatch.context() as patch:
        patch.setattr(activity_facts, "_write_witnesses", _raising(RuntimeError("x")))
        with pytest.raises(RuntimeError):
            reader._field_effect_activity._activity_fact_step()
    assert store._rebuilt and not store._disabled and not store._path.exists()
    reader.initialize_activity_facts()
    _assert_served_exactly(ledger.root, ledger.path, reader, store)


def test_another_reader_of_a_part_filled_file_is_waited_for(
    ledger: _Ledger,  # noqa: F811
    filling: tuple[SQLiteMetadataReportRepository, ActivityFactStore],
) -> None:
    """Its lock is met before the first change, so nothing is left half
    written, and the step is taken again once the reader is gone."""
    reader, store = filling
    assert store._db is not None
    store._db.execute("PRAGMA busy_timeout=0")
    other = sqlite3.connect(store._path, isolation_level=None)
    try:
        other.execute("BEGIN")
        before = other.execute("SELECT * FROM witnesses").fetchall()
        reader._field_effect_activity._activity_fact_step()
        assert other.execute("SELECT * FROM witnesses").fetchall() == before
        assert store._version == 2
    finally:
        other.close()
    assert not store._disabled and not store._rebuilt
    reader.initialize_activity_facts()
    assert not store._rebuilt
    _assert_served_exactly(ledger.root, ledger.path, reader, store)
