"""Startup's persisted-state table and its one refusal family (ADR-0108).

Startup reads `ledger_meta` first. An absent file is created; an exact one
opens; another build's derived partition, or an earlier ledger format this
build's migrations reach, asks for `regenerate-derived`; a later ledger
format says a newer build upgraded the database (#2152); any other ledger
format, or no ledger record, asks for a clean rebuild; a difference only in
plain indexes on derived tables asks for `regenerate-derived` too (#2149);
an altered or missing ledger object says the records do not match this
build (#2379); and any other extra or altered object in either partition
refuses as it did before. Startup never migrates and never creates or drops an index.
"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.metadata_reports import (
    open_repository,
    open_shadow_preview_repository,
)
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.application.configuration import ApplicationConfiguration
from mechanical_librarian.application.metadata_report import (
    DerivedIndexUpdateRequired,
    DerivedRegenerationRequired,
    LedgerAltered,
    LedgerFromNewerBuild,
    LedgerMigrationRequired,
    LedgerRebuildRequired,
    MetadataReportError,
    PersistedStateRefusal,
)
from mechanical_librarian.application.regenerate_derived import upgrade_on_start
from tests.support.ledger_chain import chain, identity
from tests.support.ledger_partition import (
    _derived_setup,
    _without_triggers,
    opens,
    rewrite,
)

_TODAY = "database is unavailable or incompatible"
# This build's ledger format: a fresh store is written at it.
_FORMAT = schema.LEDGER_FORMAT_VERSION
_REGENERATION = (
    "This database was prepared by another build. Stop the container, run "
    "docker compose run --rm mechanical-librarian regenerate-derived, then "
    "start it again. Upgrades has the steps."
)
_REBUILD = (
    "This database is from a build this one cannot read, so it needs a clean "
    "rebuild. Upgrades has the steps."
)
_NEWER = (
    "This database was upgraded by a newer build. Start that build again, or "
    "put back the restore point. Upgrades has the steps."
)
_LEDGER_ALTERED = (
    "The database's records do not match this build, so nothing was changed. "
    "Start the build that made it, or restore your backup of /data."
)
_REGENERATION_ROW = (
    "INSERT INTO derived_regenerations(regeneration_id,derived_epoch_before,"
    "derived_epoch_after,derived_version_before,derived_version_after,"
    "derived_schema_digest_before,derived_schema_digest_after,"
    "ledger_format_version_before,ledger_format_version_after,build_version,"
    "started_at,finished_at,backup_sha256,decision_ordinal_hwm,retire_pending,"
    "counts_document) VALUES(1,0,1,1,1,?,?,1,1,'0.0.0',10,20,?,0,0,'{}')"
)


@pytest.fixture
def store(tmp_path: Path) -> Path:
    """An exact store of this build, closed."""
    path = tmp_path / "application.sqlite3"
    open_repository(path).close()
    return path


def _state(path: Path) -> tuple[str, int]:
    return hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns


def _refusal(path: Path) -> MetadataReportError:
    before = _state(path)
    with pytest.raises(MetadataReportError) as raised:
        open_repository(path, create=False)
    # Startup refuses before any write.
    assert _state(path) == before
    return raised.value


def test_an_absent_file_is_created_with_the_ledger_record(tmp_path: Path) -> None:
    path = tmp_path / "application.sqlite3"
    repository = open_repository(path)
    try:
        connection = repository._connection
        assert connection.execute(
            "SELECT singleton,ledger_format_version,derived_epoch,derived_version,"
            "derived_schema_digest FROM ledger_meta"
        ).fetchall() == [schema.setup_ledger_meta_row()]
        assert schema.setup_ledger_meta_row()[1:4] == (
            _FORMAT,
            0,
            schema.DERIVED_VERSION,
        )
        assert connection.execute(
            "SELECT count(*) FROM derived_regenerations"
        ).fetchone() == (0,)
    finally:
        repository.close()


def test_an_exact_file_opens(store: Path) -> None:
    assert opens(store)


@pytest.mark.parametrize(
    "assignment",
    [
        f"derived_version={schema.DERIVED_VERSION + 1}",
        "derived_schema_digest='" + "0" * 64 + "'",
    ],
    ids=["derived_version", "derived_digest"],
)
def test_another_builds_derived_partition_asks_for_a_regeneration(
    store: Path, assignment: str
) -> None:
    assert rewrite(store, f"UPDATE ledger_meta SET {assignment}") == 1
    refusal = _refusal(store)
    assert type(refusal) is DerivedRegenerationRequired
    assert str(refusal) == _REGENERATION


@pytest.mark.parametrize(
    "change",
    [
        "DROP TABLE ledger_meta",
        "DELETE FROM ledger_meta",
    ],
    ids=["no_table", "no_row"],
)
def test_no_ledger_record_needs_a_clean_rebuild(store: Path, change: str) -> None:
    rewrite(store, change)
    refusal = _refusal(store)
    assert type(refusal) is LedgerRebuildRequired
    assert str(refusal) == _REBUILD


@pytest.mark.parametrize(
    "value",
    # Integer affinity stores '3' and 3.0 as the integer 3, so these are
    # values that stay what they are.
    ["'next'", f"{_FORMAT}.5", "x'03'"],
    ids=["text", "real", "blob"],
)
def test_a_format_that_is_not_an_integer_needs_a_clean_rebuild(
    store: Path, value: str
) -> None:
    """Only an integer format can be a later one; a later value stored as
    anything else is not (#2152)."""

    def change(connection: sqlite3.Connection) -> None:
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute(f"UPDATE ledger_meta SET ledger_format_version={value}")

    _without_triggers(store, change)
    refusal = _refusal(store)
    assert type(refusal) is LedgerRebuildRequired
    assert str(refusal) == _REBUILD


@pytest.mark.parametrize(
    "change",
    [
        f"UPDATE ledger_meta SET ledger_format_version={_FORMAT + 1}",
        f"UPDATE ledger_meta SET ledger_format_version={_FORMAT + 7}",
        # A later format comes first even when the derived partition is
        # another build's too.
        f"UPDATE ledger_meta SET ledger_format_version={_FORMAT + 1},"
        f"derived_version={schema.DERIVED_VERSION + 1}",
        # ... and before any ledger object is compared.
        f"UPDATE ledger_meta SET ledger_format_version={_FORMAT + 1}; "
        "ALTER TABLE owner_links ADD COLUMN planted TEXT",
    ],
    ids=["next_format", "far_format", "and_derived", "and_altered_ledger_object"],
)
def test_a_later_format_says_a_newer_build_upgraded_it(
    store: Path, change: str
) -> None:
    """A newer build upgraded this database: the owner goes back to it or
    puts back its restore point, never a clean rebuild (#2152)."""
    _without_triggers(store, lambda connection: connection.executescript(change))
    refusal = _refusal(store)
    assert type(refusal) is LedgerFromNewerBuild
    assert isinstance(refusal, PersistedStateRefusal)
    assert not isinstance(refusal, LedgerRebuildRequired)
    assert str(refusal) == _NEWER


@pytest.mark.parametrize(
    "change",
    [
        "CREATE TABLE planted(value TEXT)",
        "CREATE UNIQUE INDEX planted ON review_cases(report_id,review_case_id)",
        "CREATE INDEX planted ON human_decisions(destination)",
        # A plain index beside a unique one is not only a plain difference.
        "CREATE INDEX planted ON review_cases(report_id,review_case_id); "
        "CREATE UNIQUE INDEX planted_unique ON review_cases(review_case_id,report_id)",
        # Another build's trigger on a ledger table is derived (ADR-0108).
        "CREATE TRIGGER planted AFTER INSERT ON owner_links BEGIN SELECT 1; END",
    ],
    ids=[
        "derived_table",
        "derived_index",
        "ledger_index",
        "plain_beside_unique",
        "trigger_on_ledger_table",
    ],
)
def test_an_extra_or_altered_object_refuses_as_today(store: Path, change: str) -> None:
    connection = sqlite3.connect(store)
    try:
        connection.executescript(change)
    finally:
        connection.close()
    refusal = _refusal(store)
    assert not isinstance(refusal, PersistedStateRefusal)
    assert str(refusal) == _TODAY


@pytest.mark.parametrize("mask", [0x01, 0x80], ids=["readable", "not_utf8"])
def test_damaged_schema_text_refuses_whatever_bytes_it_leaves(
    store: Path, mask: int
) -> None:
    """One damaged bit in the schema's own text. Damage is not another
    build's database: the start stops at its upgrade step with the altered
    records line, changing nothing, and so does the open, never with the
    clean-rebuild line, whether or not SQLite's complaint quoting it is
    UTF-8 (#2379; the owner's choice, 2026-12-25)."""
    connection = sqlite3.connect(store)
    try:
        (statement,) = connection.execute(
            "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY rowid DESC"
        ).fetchone()
    finally:
        connection.close()
    content = bytearray(store.read_bytes())
    content[content.index(statement.encode()) + len("CREATE ") + 1] ^= mask
    store.write_bytes(bytes(content))
    before = _state(store)

    with pytest.raises(LedgerAltered):
        upgrade_on_start(
            SQLiteRegenerationStore(store, lambda: 1_800_000_000),
            configuration=_no_configuration_file,
            grace_seconds=0,
        )
    assert _state(store) == before
    assert type(_refusal(store)) is LedgerAltered


@pytest.mark.parametrize(
    "change",
    [
        "ALTER TABLE owner_links ADD COLUMN planted TEXT",
        "DROP TABLE owner_links",
        "DROP TRIGGER owner_links_validate_insert",
        # An altered ledger object refuses before the derived record is read.
        "ALTER TABLE owner_links ADD COLUMN planted TEXT; "
        f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION + 1}",
    ],
    ids=[
        "ledger_table",
        "dropped_table",
        "dropped_trigger",
        "ledger_table_and_derived",
    ],
)
def test_an_altered_ledger_object_refuses_with_the_owner_line(
    store: Path, change: str
) -> None:
    """The container prints it as one line (#2379), in regenerate-derived's
    words for the same case."""
    connection = sqlite3.connect(store)
    try:
        connection.executescript(change)
    finally:
        connection.close()
    refusal = _refusal(store)
    assert type(refusal) is LedgerAltered
    assert str(refusal) == _LEDGER_ALTERED


@pytest.mark.parametrize(
    "change",
    [
        "CREATE INDEX planted ON review_cases(report_id,review_case_id)",
        "DROP INDEX review_cases_report",
        "DROP INDEX review_preparation_work_aged_claim; "
        "CREATE INDEX review_preparation_work_aged_claim "
        "ON review_preparation_work(state,library_name,updated_at,ordinal)",
    ],
    ids=["added", "dropped", "altered"],
)
def test_only_plain_index_differences_ask_for_regenerate_derived(
    store: Path, change: str
) -> None:
    """Startup refuses before any write and names the command; it never puts
    the indexes right itself (#2149)."""
    connection = sqlite3.connect(store)
    try:
        connection.executescript(change)
    finally:
        connection.close()
    refusal = _refusal(store)
    assert type(refusal) is DerivedIndexUpdateRequired
    assert str(refusal) == _REGENERATION


@pytest.mark.parametrize(
    ("change", "family"),
    [
        (
            f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION + 1}",
            DerivedRegenerationRequired,
        ),
        ("DROP INDEX review_cases_report", DerivedIndexUpdateRequired),
        (
            f"UPDATE ledger_meta SET ledger_format_version={_FORMAT + 1}",
            LedgerFromNewerBuild,
        ),
        ("DELETE FROM ledger_meta", LedgerRebuildRequired),
    ],
    ids=["derived", "plain_index", "newer_ledger", "no_ledger_record"],
)
def test_the_shadow_preview_open_raises_the_same_family(
    store: Path, change: str, family: type[PersistedStateRefusal]
) -> None:
    rewrite(store, change)
    before = _state(store)
    with pytest.raises(family):
        open_shadow_preview_repository(store)
    assert _state(store) == before


@pytest.mark.parametrize(
    "change",
    [
        "",
        # An earlier format is decided on its version alone, before any
        # object or the derived record is compared.
        "ALTER TABLE owner_links ADD COLUMN planted TEXT",
        "UPDATE ledger_meta SET derived_version=2",
        "CREATE TABLE planted(value TEXT)",
    ],
    ids=["exact", "altered_ledger_object", "another_derived", "planted_derived"],
)
def test_an_earlier_ledger_the_chain_reaches_asks_for_a_regeneration(
    store: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Startup never migrates: it names the command, in the words another
    build's derived partition gets, and changes nothing."""
    connection = sqlite3.connect(store)
    try:
        connection.executescript(change)
    finally:
        connection.close()
    chain(monkeypatch, identity(_FORMAT), current=_FORMAT + 1)
    refusal = _refusal(store)
    assert type(refusal) is LedgerMigrationRequired
    assert isinstance(refusal, DerivedRegenerationRequired)
    assert str(refusal) == _REGENERATION
    before = _state(store)
    with pytest.raises(LedgerMigrationRequired):
        open_shadow_preview_repository(store)
    assert _state(store) == before


@pytest.mark.parametrize(
    ("sources", "current", "stored"),
    [
        ((2,), 3, 1),
        ((1,), 3, 1),
        ((), 2, 1),
    ],
    ids=["first_step_missing", "last_step_missing", "no_chain"],
)
def test_an_earlier_ledger_the_chain_does_not_reach_needs_a_clean_rebuild(
    store: Path,
    monkeypatch: pytest.MonkeyPatch,
    sources: tuple[int, ...],
    current: int,
    stored: int,
) -> None:
    assert rewrite(store, f"UPDATE ledger_meta SET ledger_format_version={stored}")
    chain(monkeypatch, *(identity(source) for source in sources), current=current)
    refusal = _refusal(store)
    assert type(refusal) is LedgerRebuildRequired
    assert str(refusal) == _REBUILD


def test_a_later_ledger_is_newer_whatever_the_chain_holds(
    store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A step from the stored format never makes a later ledger reachable."""
    assert rewrite(store, "UPDATE ledger_meta SET ledger_format_version=3")
    chain(monkeypatch, identity(1), identity(3), current=2)
    refusal = _refusal(store)
    assert type(refusal) is LedgerFromNewerBuild
    assert str(refusal) == _NEWER


def test_the_build_partition_is_the_fresh_schema_split_by_ownership() -> None:
    build = schema.build_partition()
    ledger = {name for _, name, _, _ in build.ledger_objects}
    derived = {name for _, name, _, _ in build.derived_objects}
    assert not ledger & derived
    assert {table for _, _, table, _ in build.ledger_objects} == (
        schema.LEDGER_TABLES | schema.LEDGER_VIEWS
    )
    # Only the attention triggers and the change-number triggers (#2108) on
    # ledger tables, which write derived state, are derived objects of a
    # ledger table.
    attention = {
        name for kind, name, _ in schema._ATTENTION_FACT_OBJECTS if kind == "trigger"
    }
    change_numbered = {
        name
        for table, triggers in schema.CHANGE_NUMBER_TRIGGERS.items()
        if table in schema.LEDGER_TABLES
        for name in triggers
    }
    on_ledger = [
        (kind, name)
        for kind, name, table, _ in build.derived_objects
        if table in schema.LEDGER_TABLES
    ]
    assert on_ledger
    assert change_numbered
    assert all(
        kind == "trigger" and name in attention | change_numbered
        for kind, name in on_ledger
    )
    assert change_numbered <= {name for _, name in on_ledger}
    assert not (attention | change_numbered) & ledger
    assert {"ledger_meta", "derived_regenerations"} <= ledger
    assert {
        table: list(rows) for table, rows in build.derived_seed_rows
    } == _derived_setup()
    assert build.derived_schema_digest == schema.setup_ledger_meta_row()[4]


def test_the_regeneration_audit_and_its_dismissal_are_append_only(
    store: Path,
) -> None:
    digest = "a" * 64
    connection = sqlite3.connect(store)
    try:
        connection.execute(_REGENERATION_ROW, (digest, digest, digest))
        connection.execute(
            "INSERT INTO regeneration_notice_dismissals(regeneration_id,dismissed_at) "
            "VALUES(1,20)"
        )
        connection.commit()
        for statement, message in (
            ("UPDATE derived_regenerations SET finished_at=30", "derived regen"),
            ("DELETE FROM derived_regenerations", "derived regen"),
            ("UPDATE regeneration_notice_dismissals SET dismissed_at=30", "dismiss"),
            ("DELETE FROM regeneration_notice_dismissals", "dismiss"),
        ):
            with pytest.raises(sqlite3.IntegrityError, match=message):
                connection.execute(statement)
        # One dismissal per regeneration.
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            connection.execute(
                "INSERT INTO regeneration_notice_dismissals(regeneration_id,"
                "dismissed_at) VALUES(1,40)"
            )
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("dismissed_at", "admitted"),
    [(20, True), (19, False)],
    ids=["after_finish", "before_finish"],
)
def test_a_dismissal_is_of_a_finished_regeneration(
    store: Path, dismissed_at: int, admitted: bool
) -> None:
    digest = "a" * 64

    def change(connection: sqlite3.Connection) -> None:
        connection.execute(_REGENERATION_ROW, (digest, digest, digest))
        connection.execute(
            "INSERT INTO regeneration_notice_dismissals(regeneration_id,dismissed_at) "
            "VALUES(1,?)",
            (dismissed_at,),
        )

    connection = sqlite3.connect(store)
    try:
        change(connection)
        connection.commit()
    finally:
        connection.close()
    assert opens(store) is admitted


@pytest.mark.parametrize(
    "column",
    [
        "derived_epoch_after=5",
        "derived_schema_digest_after='x'",
        "retire_pending=2",
        "counts_document='[]'",
        "finished_at=1",
    ],
    ids=["epoch_step", "digest", "flag", "counts", "finished_before_started"],
)
def test_the_regeneration_audit_refuses_a_malformed_row(
    store: Path, column: str
) -> None:
    digest = "a" * 64
    connection = sqlite3.connect(store)
    try:
        connection.execute(_REGENERATION_ROW, (digest, digest, digest))
        connection.execute("DROP TRIGGER derived_regenerations_no_update")
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            connection.execute(f"UPDATE derived_regenerations SET {column}")
    finally:
        connection.rollback()
        connection.close()


def test_setup_admits_only_the_fresh_ledger_record(store: Path) -> None:
    """A store left before setup's first commit holds exactly the ledger
    record a fresh schema seeds; any other record is not that store."""
    repository = open_repository(store, create=False)
    try:
        assert repository.setup_state_store().is_exact_schema_only()
    finally:
        repository.close()
    rewrite(store, "UPDATE ledger_meta SET derived_epoch=1")
    repository = open_repository(store, create=False)
    try:
        assert not repository.setup_state_store().is_exact_schema_only()
    finally:
        repository.close()


def _setup_admits(path: Path) -> bool:
    repository = open_repository(path, create=False)
    try:
        return repository.setup_state_store().is_exact_schema_only()
    finally:
        repository.close()


def test_setup_admits_a_store_a_run_regenerated(tmp_path: Path) -> None:
    """A store left before setup that a start regenerates is still that
    store: its epoch counts its own regenerations, and nothing else moved
    (#2155). An epoch without its record, or a record without its epoch,
    is not."""
    folder = tmp_path / "data"
    folder.mkdir(mode=0o700)
    path = folder / "application.sqlite3"
    open_repository(path).close()
    rewrite(
        path, f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION + 1}"
    )
    assert (
        upgrade_on_start(
            SQLiteRegenerationStore(path, lambda: 1_700_000_000),
            configuration=_no_configuration_file,
            grace_seconds=0,
        )
        is None
    )
    assert _setup_admits(path)
    connection = sqlite3.connect(path)
    try:
        assert connection.execute(
            "SELECT derived_epoch, (SELECT COUNT(*) FROM derived_regenerations) "
            "FROM ledger_meta"
        ).fetchone() == (1, 1)
    finally:
        connection.close()
    # Negative controls: the epoch moved without a record, or the record
    # stands beside the seeded epoch.
    rewrite(path, "UPDATE ledger_meta SET derived_epoch=2")
    assert not _setup_admits(path)
    rewrite(path, "UPDATE ledger_meta SET derived_epoch=0")
    assert not _setup_admits(path)
    rewrite(path, "UPDATE ledger_meta SET derived_epoch=1")
    assert _setup_admits(path)


def _no_configuration_file() -> ApplicationConfiguration:
    raise FileNotFoundError
