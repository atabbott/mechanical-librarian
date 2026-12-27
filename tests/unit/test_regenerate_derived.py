"""`regenerate-derived`, the offline command (ADR-0108, "The offline command").

Each test runs the real command over a store the product's own writers made.
A store at this build has nothing to regenerate, so "another build" is made
the way an upgrade leaves it: the ledger names another derived version, or
the derived partition is the frozen earlier one in
`tests/fixtures/derived/pre-cutover-mutated.sql`. A store whose plain
indexes alone differ is made by dropping or adding one (#2149).
"""

from __future__ import annotations

import dataclasses
import errno
import hashlib
import io
import json
import os
import random
import socket
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence import (
    ledger_migrations,
    regeneration,
    schema,
)
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.ledger_migrations import (
    LedgerMigration,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.owner_field_answers import (
    ANSWER_OWNERS_SQL,
    EARLIER_ANSWER_OWNERS_SQL,
    answer_written_sql,
    every_answer_written_sql,
)
from mechanical_librarian.adapters.persistence.regeneration import (
    SQLiteRegenerationStore,
)
from mechanical_librarian.application.metadata_policy import PolicyContentionError
from mechanical_librarian.application.metadata_report import (
    DerivedIndexUpdateRequired,
    DerivedRegenerationRequired,
    LedgerAltered,
    LedgerFromNewerBuild,
    LedgerRebuildRequired,
    MetadataReportError,
)
from mechanical_librarian.application.regenerate_derived import (
    BlockingItem,
    Cause,
    Inspection,
    LibraryReport,
    Outcome,
    Reason,
    ResetPending,
    Waiting,
    WorkField,
    regenerate_derived,
    upgrade_on_start,
)
from mechanical_librarian.application.review_pipeline import (
    ReviewPreparationSupervisor,
)
from mechanical_librarian.bootstrap import container
from mechanical_librarian.domain.human_decision import COVER_SELECTION_AUTHORITY_SCHEMA
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from mechanical_librarian.interfaces.cli import regenerate as cli
from tests.support.field_effects import effects  # noqa: F401  # reason: the companion pair's fixture asks for it.
from tests.support.genre_reports import genre_report
from tests.support.ledger_chain import chain, identity
from tests.support.ledger_partition import (
    _derived_setup,
    copied_store,
    opens,
    rewrite,
    strip_derived_rows,
)
from tests.support.owner_field_record import assert_record_recomputes, request_resume
from tests.support.owner_values import OwnerStore
from tests.support.prepared_library import accept, prepared, regenerate
from tests.support.set_aside import SET_ASIDE_ORDER, set_aside_of_each_kind
from tests.unit.test_field_effects import audiobook_pair  # noqa: F401  # reason: a fixture, used by name.
from tests.unit.test_ledger_fixture import _copy

GENRES = {"kind": "list", "value": ["Fantasy"]}
FIXTURE = Path(__file__).parents[1] / "fixtures" / "derived" / "pre-cutover-mutated.sql"
# This build's ledger format: a fresh store is written at it.
_FORMAT = schema.LEDGER_FORMAT_VERSION
# Ledger rows the regeneration itself writes; every other ledger row stays.
_WRITTEN_BY_THE_RUN = {
    "ledger_meta",
    "derived_regenerations",
    "field_effect_authorities",
}


def _store_mode() -> Any:
    raise FileNotFoundError


def _run(
    path: Path,
    *,
    retire_pending: bool = False,
    configuration: Callable[[], Any] = _store_mode,
) -> tuple[int, list[str], Outcome]:
    outcome = regenerate_derived(
        SQLiteRegenerationStore(path, lambda: 1_700_000_000),
        retire_pending=retire_pending,
        configuration=configuration,
    )
    out = io.StringIO()
    status = cli.render(outcome, out.write)
    return status, out.getvalue().splitlines(), outcome


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fresh(root: Path) -> Path:
    root.mkdir(mode=0o700)
    path = root / "application.sqlite3"
    open_repository(path).close()
    return path


def _another_build(path: Path) -> None:
    """The ledger names a derived partition this build did not make."""
    assert (
        rewrite(
            path, f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION + 1}"
        )
        == 1
    )


def _ledger(
    path: Path, *, but: frozenset[str] | set[str] = frozenset()
) -> dict[str, list[object]]:
    connection = sqlite3.connect(path)
    try:
        return {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            for table in sorted(schema.LEDGER_TABLES - but)
        }
    finally:
        connection.close()


def _derived(path: Path) -> dict[str, list[tuple[object, ...]]]:
    connection = sqlite3.connect(path)
    try:
        return {
            table: connection.execute(f"SELECT * FROM {table}").fetchall()
            for table in _derived_setup()
        }
    finally:
        connection.close()


def _refuses_unchanged(path: Path, **arguments: Any) -> tuple[int, list[str], Outcome]:
    """Run the command and require it changed nothing on the volume."""
    before = (_sha(path), sorted(os.listdir(path.parent)))
    result = _run(path, **arguments)
    assert result[0] == 1, result
    assert (_sha(path), sorted(os.listdir(path.parent))) == before
    return result


@pytest.fixture
def owner(tmp_path: Path) -> Iterator[OwnerStore]:
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    store = OwnerStore(root, genre_report())
    try:
        yield store
    finally:
        store.close()


def _closed(store: OwnerStore) -> Path:
    store.close()
    path = store.root / "owner.sqlite"
    _another_build(path)
    return path


# --- The three argument vectors ---------------------------------------------


@pytest.mark.parametrize(
    ("vector", "parsed"),
    [
        ([], None),
        (["regenerate-derived"], False),
        (["regenerate-derived", "--retire-pending"], True),
    ],
    ids=["server", "command", "command_with_flag"],
)
def test_the_three_argument_vectors(vector: list[str], parsed: bool | None) -> None:
    assert cli.parse_container_arguments(vector) is parsed


@pytest.mark.parametrize(
    "vector",
    [
        ["--retire-pending"],
        ["x"],
        ["regenerate-derived", "x"],
        ["regenerate-derived", "--retire-pending", "x"],
    ],
    ids=["flag_alone", "other_word", "other_flag", "extra_word"],
)
def test_any_other_vector_exits_2_before_anything_opens(
    vector: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing = tmp_path / "no-volume"
    monkeypatch.setattr(container, "DATA", missing)
    monkeypatch.setattr(container, "DATABASE", missing / "application.sqlite3")
    monkeypatch.setattr(container, "_serve", lambda: pytest.fail("the server started"))
    with pytest.raises(SystemExit) as exited:
        container.main(vector)
    assert exited.value.code == 2
    assert capsys.readouterr().err == cli.USAGE + "\n"
    assert not missing.exists()


def test_the_container_runs_the_command_on_its_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    monkeypatch.setattr(container, "DATA", path.parent)
    monkeypatch.setattr(container, "DATABASE", path)
    monkeypatch.setattr(container, "CONFIG", path.parent / "config.json")
    with pytest.raises(SystemExit) as exited:
        container.main(["regenerate-derived"])
    assert exited.value.code == 0
    assert capsys.readouterr().out == cli.REGENERATED + "\n"
    assert opens(path)
    with pytest.raises(SystemExit) as again:
        container.main(["regenerate-derived"])
    assert again.value.code == 0
    assert capsys.readouterr().out == cli.NOTHING_TO_DO + "\n"


# --- Admission ------------------------------------------------------------------


def test_nothing_to_do_on_a_database_of_this_build(tmp_path: Path) -> None:
    path = _fresh(tmp_path / "data")
    before = _sha(path)
    status, lines, _ = _run(path)
    assert (status, lines) == (0, [cli.NOTHING_TO_DO])
    assert _sha(path) == before
    assert os.listdir(path.parent) == ["application.sqlite3"]


def test_nothing_to_do_needs_no_free_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database of this build is not copied, so a full volume still says
    there is nothing to regenerate rather than asking for space."""
    path = _fresh(tmp_path / "data")
    before = _sha(path)
    monkeypatch.setattr(
        regeneration.os,
        "fstatvfs",
        lambda _descriptor: SimpleNamespace(f_bavail=0, f_frsize=1),
    )
    entered = _scratch_entries(monkeypatch)
    status, lines, _ = _run(path)
    assert (status, lines) == (0, [cli.NOTHING_TO_DO])
    assert entered == []
    assert _sha(path) == before


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE browse_fact_identity SET unicode_version='15.1.0-other'",
        "UPDATE browse_fact_identity SET value_flag_rules='value-flag-rules-v0'",
    ],
    ids=["another_unicode_version", "another_rule_list"],
)
def test_browse_facts_folded_under_another_python_are_regenerated(
    owner: OwnerStore, statement: str
) -> None:
    """Browse facts and value flags are derived (ADR-0108): when they were
    folded under another Unicode version or rule list, startup names the
    regeneration and the command regenerates instead of saying the database
    already matches. The schema and the ledger's derived version are this
    build's, so only the seed row differs."""
    owner.decide("accept", GENRES, destination="genres")
    owner.close()
    path = owner.root / "owner.sqlite"
    assert rewrite(path, statement) == 1
    with pytest.raises(DerivedRegenerationRequired):
        open_repository(path, create=False)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert opens(path)
    connection = sqlite3.connect(path)
    try:
        assert connection.execute(
            "SELECT singleton,unicode_version,value_flag_rules FROM browse_fact_identity"
        ).fetchall() == [schema._SETUP_BROWSE_FACT_IDENTITY_ROW]
    finally:
        connection.close()
    assert _run(path)[:2] == (0, [cli.NOTHING_TO_DO])


def test_a_browse_fact_identity_that_is_not_one_row_refuses_as_today(
    tmp_path: Path,
) -> None:
    """The control: an identity table without its one row is an altered
    derived object, which the full comparison refuses as before; only a row
    naming another Unicode version or rule list is another build's."""
    path = _fresh(tmp_path / "data")
    rewrite(path, "DELETE FROM browse_fact_identity")
    with pytest.raises(MetadataReportError) as startup:
        open_repository(path, create=False)
    assert not isinstance(startup.value, DerivedRegenerationRequired)
    assert str(startup.value) == "database is unavailable or incompatible"


def test_no_database(tmp_path: Path) -> None:
    (tmp_path / "data").mkdir(mode=0o700)
    status, lines, _ = _run(tmp_path / "data" / "application.sqlite3")
    assert (status, lines) == (1, [cli.REFUSALS[regeneration.Refusal.NO_DATABASE]])
    assert os.listdir(tmp_path / "data") == []


def test_a_running_server_refuses_with_its_own_message(tmp_path: Path) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    # A running server holds the binding's lock for as long as it runs.
    live = regeneration._LinuxDatabaseBinding.create(path, os.open(path, os.O_RDWR))
    try:
        _, lines, _ = _refuses_unchanged(path)
    finally:
        live.close()
    assert lines == [cli.REFUSALS[regeneration.Refusal.IN_USE]]


@pytest.mark.parametrize(
    ("statement", "refusal"),
    [
        ("DROP TABLE ledger_meta", LedgerRebuildRequired),
        # A newer build upgraded it: never a clean rebuild (#2152).
        (
            f"UPDATE ledger_meta SET ledger_format_version={_FORMAT + 1}",
            LedgerFromNewerBuild,
        ),
    ],
    ids=["no_ledger_record", "newer_ledger_format"],
)
def test_another_ledger_refuses_with_startups_line(
    tmp_path: Path, statement: str, refusal: type[Exception]
) -> None:
    path = _fresh(tmp_path / "data")
    rewrite(path, statement)
    _, lines, _ = _refuses_unchanged(path)
    assert lines == [str(refusal())]


@pytest.mark.parametrize(
    ("sources", "current"),
    [((_FORMAT + 1,), _FORMAT + 2), ((_FORMAT,), _FORMAT + 2)],
    ids=["first_step_missing", "last_step_missing"],
)
def test_an_earlier_ledger_the_chain_does_not_reach_needs_a_clean_rebuild(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sources: tuple[int, ...],
    current: int,
) -> None:
    path = _fresh(tmp_path / "data")
    chain(monkeypatch, *(identity(source) for source in sources), current=current)
    _, lines, _ = _refuses_unchanged(path)
    assert lines == [str(LedgerRebuildRequired())]


def test_an_altered_ledger_object_refuses_with_its_own_line(tmp_path: Path) -> None:
    """Refused before anything else, as startup refuses it (S1 precedence),
    in the command's own words (copy R10), which a start prints too for the
    same case (#2379)."""
    path = _fresh(tmp_path / "data")
    rewrite(path, "ALTER TABLE owner_links ADD COLUMN planted TEXT")
    with pytest.raises(LedgerAltered) as startup:
        open_repository(path, create=False)
    _, lines, outcome = _refuses_unchanged(path)
    assert outcome.refusal is regeneration.Refusal.LEDGER_ALTERED
    assert lines == [cli.REFUSALS[regeneration.Refusal.LEDGER_ALTERED]]
    assert lines == [str(startup.value)]


def test_a_ledger_row_its_check_refuses_is_not_admitted(tmp_path: Path) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute("UPDATE field_effect_control SET paused=7")
        connection.commit()
    finally:
        connection.close()
    _, lines, outcome = _refuses_unchanged(path)
    # Any failure the command names no other way prints R9, never its own text.
    assert (outcome.kind, outcome.message) == ("failed", None)
    assert lines == [cli.FAILED]


def test_a_ledger_row_whose_parent_is_missing_is_not_admitted(tmp_path: Path) -> None:
    """Admission checks every ledger table's foreign keys before it can say
    that a database of this build has nothing to regenerate (ADR-0108,
    "Admission")."""
    path = _fresh(tmp_path / "data")
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO regeneration_set_aside(regeneration_id,position,kind) "
            "VALUES(1,1,'policy_settled')"
        )
        connection.commit()
    finally:
        connection.close()
    _, lines, outcome = _refuses_unchanged(path)
    assert (outcome.kind, lines) == ("failed", [cli.FAILED])


def test_a_database_that_fails_the_integrity_check_refuses(tmp_path: Path) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    connection = sqlite3.connect(path)
    try:
        (page,) = connection.execute(
            "SELECT rootpage FROM sqlite_master WHERE name='field_effects_target'"
        ).fetchone()
        (size,) = connection.execute("PRAGMA page_size").fetchone()
    finally:
        connection.close()
    with path.open("r+b") as database:
        database.seek((page - 1) * size)
        database.write(b"\x0d" + b"\xff" * 20)
    _, lines, _ = _refuses_unchanged(path)
    assert lines == [cli.REFUSALS[regeneration.Refusal.INTEGRITY]]


def test_a_free_space_shortfall_refuses_before_any_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    size = path.stat().st_size
    monkeypatch.setattr(
        regeneration.os,
        "fstatvfs",
        lambda _descriptor: SimpleNamespace(f_bavail=4 * size - 1, f_frsize=1),
    )
    _, lines, outcome = _refuses_unchanged(path)
    assert (outcome.free, outcome.needed) == (4 * size - 1, 4 * size)
    assert lines == [
        cli.NO_SPACE.format(free=cli._size(4 * size - 1), needed=cli._size(4 * size))
    ]


def test_the_free_space_refusal_names_an_earlier_restore_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    assert _run(path)[0] == 0
    _another_build(path)
    monkeypatch.setattr(
        regeneration.os, "fstatvfs", lambda _d: SimpleNamespace(f_bavail=0, f_frsize=1)
    )
    _, lines, _ = _refuses_unchanged(path)
    assert lines[0].endswith(" " + cli.NO_SPACE_HELD)


# Steps admission's dry run calls first, on its private copy, before the
# transaction calls them again (ADR-0108 step 1).
_DRY_RUN_TOO = frozenset({"_recreate_derived", "migrate_ledger"})


def _fails_in_the_transaction(
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    error: BaseException,
    *,
    after_the_step: bool = True,
) -> None:
    """The transaction's call of ``phase`` raises ``error``, after doing its
    work unless ``after_the_step`` is false; the dry run's call, if any,
    runs as it is."""
    real = getattr(regeneration, phase)
    calls: list[None] = []

    def failing(*arguments: Any) -> Any:
        calls.append(None)
        if phase in _DRY_RUN_TOO and len(calls) == 1:
            return real(*arguments)
        if after_the_step:
            real(*arguments)
        raise error

    monkeypatch.setattr(regeneration, phase, failing)


def _held_after_a_stopped_run(path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A run that took its restore point and then stopped inside the
    transaction, leaving the database as it was and `epoch-0` held: the
    state recovery leaves after a run killed there."""
    _fails_in_the_transaction(
        monkeypatch, "_recreate_derived", sqlite3.OperationalError("disk I/O error")
    )
    assert _run(path)[2].refusal is regeneration.Refusal.ROLLED_BACK
    monkeypatch.undo()
    held = path.parent / "regeneration-backup" / "epoch-0.sqlite3"
    assert sorted(os.listdir(held.parent)) == _pair(held)
    return held


def _pair(copy: Path) -> list[str]:
    """A copy's name and its list's, as the folder lists them (#2187)."""
    return sorted([copy.name, copy.with_suffix(".files").name])


def _fits_only_with(
    path: Path, held: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[int, int]:
    """The free-space measure reports a volume that holds the reserve only
    when the held copy's bytes count as free."""
    needed = 4 * path.stat().st_size
    free = needed - held.stat().st_size
    monkeypatch.setattr(
        regeneration.os,
        "fstatvfs",
        lambda _descriptor: SimpleNamespace(f_bavail=free, f_frsize=1),
    )
    return free, needed


def test_a_held_copy_the_rerun_replaces_counts_as_free_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a stopped run, its own restore point of the same epoch and
    ledger counts as free; it is removed just before the new copy is taken,
    and the new copy and the database keep the ledger as it stood."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    ledger = _ledger(path)
    held = _held_after_a_stopped_run(path, monkeypatch)
    assert _ledger(held) == ledger
    _fits_only_with(path, held, monkeypatch)
    events: list[object] = []
    real_unlink, real_verify = os.unlink, regeneration._verify_copy

    def unlink(name: Any, *arguments: Any, **keywords: Any) -> None:
        if name == held.name:
            # The new copy's scratch file exists and is still empty.
            scratch = path.parent.glob(".metadata-report-recovery-*/database.sqlite")
            events.append(("unlink", [copy.stat().st_size for copy in scratch]))
        elif name == held.with_suffix(".files").name and (held.parent / name).exists():
            events.append("unlink_list")
        real_unlink(name, *arguments, **keywords)

    def verify(source: sqlite3.Connection, copy: Path) -> None:
        events.append("copy_taken")
        real_verify(source, copy)

    monkeypatch.setattr(regeneration.os, "unlink", unlink)
    monkeypatch.setattr(regeneration, "_verify_copy", verify)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    # The held copy's list goes before the held copy.
    assert events == ["unlink_list", ("unlink", [0]), "copy_taken"]
    assert sorted(os.listdir(held.parent)) == _pair(held)
    assert _ledger(held) == ledger
    assert _ledger(path, but=_WRITTEN_BY_THE_RUN) == {
        table: rows
        for table, rows in ledger.items()
        if table not in _WRITTEN_BY_THE_RUN
    }
    assert opens(path)


def test_a_volume_with_room_never_reads_the_held_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    _held_after_a_stopped_run(path, monkeypatch)
    monkeypatch.setattr(
        regeneration, "_replaced_copy", _fails_with(AssertionError("read"))
    )
    assert _run(path)[0] == 0


@pytest.mark.parametrize("exact", [False, True], ids=["plenty", "exactly_enough"])
def test_without_the_credit_at_the_gate_the_copy_is_replaced_after_the_new_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exact: bool
) -> None:
    """Admission needed the held copy's bytes, but the volume had room by the
    time the run checked again: the held copy is replaced by the rename, as
    without a credit, and never removed before the new copy exists."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    held = _held_after_a_stopped_run(path, monkeypatch)
    free, needed = _fits_only_with(path, held, monkeypatch)
    room = needed if exact else 1 << 40
    measures = iter([free])
    monkeypatch.setattr(
        regeneration.os,
        "fstatvfs",
        lambda _descriptor: SimpleNamespace(f_bavail=next(measures, room), f_frsize=1),
    )
    real_unlink = os.unlink
    removed: list[Any] = []

    def unlink(name: Any, *arguments: Any, **keywords: Any) -> None:
        removed.append(name)
        real_unlink(name, *arguments, **keywords)

    monkeypatch.setattr(regeneration.os, "unlink", unlink)
    assert _run(path)[0] == 0
    assert held.name not in removed
    assert sorted(os.listdir(held.parent)) == _pair(held)


def _another_epoch(held: Path, _monkeypatch: pytest.MonkeyPatch) -> Path:
    held.with_suffix(".files").rename(held.with_name("epoch-7.files"))
    return held.rename(held.with_name("epoch-7.sqlite3"))


def _ledger_differs(held: Path, _monkeypatch: pytest.MonkeyPatch) -> Path:
    assert rewrite(held, "UPDATE field_effect_control SET paused=1") == 1
    return held


def _no_ledger_table(held: Path, _monkeypatch: pytest.MonkeyPatch) -> Path:
    connection = sqlite3.connect(held)
    try:
        connection.execute("DROP TABLE owner_answer_ordinal")
        connection.commit()
    finally:
        connection.close()
    return held


def _not_sqlite(held: Path, _monkeypatch: pytest.MonkeyPatch) -> Path:
    held.write_bytes(b"\xff" * held.stat().st_size)
    return held


def _swap(held: Path) -> None:
    """The same bytes and times under the same name, in another file."""
    other = held.with_name("swapped")
    other.write_bytes(held.read_bytes())
    information = held.stat()
    os.utime(other, ns=(information.st_atime_ns, information.st_mtime_ns))
    other.chmod(0o600)
    os.replace(other, held)


def _swapped_before_the_gate(held: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    real = regeneration.SQLiteRegenerationSession.inspect

    def inspect(self: Any, configured: Any) -> Any:
        _swap(held)
        return real(self, configured)

    monkeypatch.setattr(regeneration.SQLiteRegenerationSession, "inspect", inspect)
    return held


def _swapped_before_the_copy(held: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    real = regeneration.SQLiteRegenerationSession.back_up

    def back_up(self: Any, *, keep_earlier: bool = False) -> None:
        _swap(held)
        real(self, keep_earlier=keep_earlier)

    monkeypatch.setattr(regeneration.SQLiteRegenerationSession, "back_up", back_up)
    return held


def _linked(held: Path, _monkeypatch: pytest.MonkeyPatch) -> Path:
    """The copy itself, reached through a link under its name."""
    elsewhere = held.parents[2] / "elsewhere.sqlite3"
    held.rename(elsewhere)
    held.symlink_to(elsewhere)
    return held


def _folder_linked(held: Path, _monkeypatch: pytest.MonkeyPatch) -> Path:
    """The restore point folder itself, reached through a link."""
    elsewhere = held.parents[2] / "elsewhere"
    held.parent.rename(elsewhere)
    held.parent.symlink_to(elsewhere)
    return held


@pytest.mark.parametrize(
    "spoil",
    [
        _another_epoch,
        _ledger_differs,
        _no_ledger_table,
        _not_sqlite,
        _swapped_before_the_gate,
        _swapped_before_the_copy,
        _linked,
        _folder_linked,
    ],
    ids=[
        "another_epoch",
        "ledger_differs",
        "no_ledger_table",
        "not_sqlite",
        "swapped_before_the_gate",
        "swapped_before_the_copy",
        "linked",
        "folder_linked",
    ],
)
def test_a_held_copy_that_does_not_qualify_refuses_for_space_and_is_kept(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spoil: Callable[[Path, pytest.MonkeyPatch], Path],
) -> None:
    """Only a held copy of the database's epoch and ledger, unchanged since
    admission checked it, counts as free; otherwise the free-space refusal
    stands as it reads today and the copy stays."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    kept = spoil(_held_after_a_stopped_run(path, monkeypatch), monkeypatch)
    free, needed = _fits_only_with(path, kept, monkeypatch)
    before = _sha(kept)
    _, lines, outcome = _refuses_unchanged(path)
    assert (outcome.kind, outcome.free, outcome.needed) == ("no_space", free, needed)
    assert outcome.backup_held
    assert lines == [_no_space_line(outcome)]
    assert sorted(os.listdir(kept.parent)) == _pair(kept)
    assert _sha(kept) == before


def test_a_folder_under_the_held_copys_name_refuses_for_space(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a regular file is a held copy: a folder under its name counts for
    nothing, so the free-space refusal stands."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    held = _held_after_a_stopped_run(path, monkeypatch)
    held.unlink()
    held.mkdir(mode=0o700)
    free, needed = _fits_only_with(path, held, monkeypatch)
    _, lines, outcome = _refuses_unchanged(path)
    assert (outcome.kind, outcome.free, outcome.needed) == ("no_space", free, needed)
    assert lines == [_no_space_line(outcome)]


def _scratch_entries(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record each scratch copy the run starts; the copy is still made."""
    real = regeneration._scratch
    entered: list[str] = []

    @contextmanager
    def scratch(binding: Any) -> Iterator[tuple[int, Path]]:
        entered.append("scratch")
        with real(binding) as value:
            yield value

    monkeypatch.setattr(regeneration, "_scratch", scratch)
    return entered


def _scratch_meets_a_full_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    """Admission's scratch copy cannot grow: SQLite's own SQLITE_FULL, met on
    the copy's first write, as on a volume with no room left. The scratch
    file is the one connection the run opens on an empty file."""
    real = regeneration._prepare

    def prepare(connection: sqlite3.Connection) -> None:
        real(connection)
        if connection.execute("PRAGMA page_count").fetchone() == (0,):
            connection.execute("PRAGMA max_page_count=1")

    monkeypatch.setattr(regeneration, "_prepare", prepare)


def _no_space_line(outcome: Outcome) -> str:
    line = cli.NO_SPACE.format(
        free=cli._size(outcome.free), needed=cli._size(outcome.needed)
    )
    return line + (" " + cli.NO_SPACE_HELD if outcome.backup_held else "")


def _no_scratch_left(path: Path) -> bool:
    return not [n for n in os.listdir(path.parent) if n.startswith(".metadata")]


def test_a_volume_without_room_for_one_copy_refuses_before_admission_copies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The volume has less free than the database's own size, so admission's
    scratch copy could not be written: the free-space refusal comes first,
    and the copy is never started (review round 1, finding 1)."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    size = path.stat().st_size
    monkeypatch.setattr(
        regeneration.os,
        "fstatvfs",
        lambda _descriptor: SimpleNamespace(f_bavail=size - 1, f_frsize=1),
    )
    _scratch_meets_a_full_volume(monkeypatch)
    entered = _scratch_entries(monkeypatch)
    status, lines, outcome = _refuses_unchanged(path)
    assert (status, outcome.kind) == (1, "no_space")
    assert (outcome.free, outcome.needed) == (size - 1, 4 * size)
    assert lines == [_no_space_line(outcome)]
    assert entered == []
    assert _no_scratch_left(path)


def _fails_with(error: BaseException) -> Callable[..., Any]:
    def failing(*_arguments: Any, **_keywords: Any) -> Any:
        raise error

    return failing


def _sqlite_full() -> sqlite3.OperationalError:
    error = sqlite3.OperationalError("database or disk is full")
    error.sqlite_errorcode = sqlite3.SQLITE_FULL
    return error


def _enospc() -> OSError:
    return OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))


def _full_at_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        regeneration, "recover_private_bindings", _fails_with(_enospc())
    )


def _full_at_admission_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    _scratch_meets_a_full_volume(monkeypatch)


def _full_at_backup_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    real = os.mkdir

    def mkdir(name: Any, *arguments: Any, **keywords: Any) -> None:
        if name == regeneration.BACKUP_DIRECTORY:
            raise _enospc()
        real(name, *arguments, **keywords)

    monkeypatch.setattr(regeneration.os, "mkdir", mkdir)


def _full_at_backup_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(regeneration.os, "fsync", _fails_with(_enospc()))


def _full_in_the_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    _fails_in_the_transaction(
        monkeypatch, "_recreate_derived", _sqlite_full(), after_the_step=False
    )


@pytest.mark.parametrize(
    "full",
    [
        _full_at_recovery,
        _full_at_admission_copy,
        _full_at_backup_folder,
        _full_at_backup_sync,
        _full_in_the_transaction,
    ],
    ids=[
        "recovery",
        "admission_copy",
        "backup_folder",
        "backup_sync",
        "transaction",
    ],
)
def test_a_volume_that_fills_during_the_run_refuses_with_the_free_space_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    full: Callable[[pytest.MonkeyPatch], None],
) -> None:
    """A write that meets a full volume after the free-space check passed
    (another writer filled it) is the free-space refusal, measured then;
    the database is unchanged and no scratch copy is left."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    before = _sha(path)
    full(monkeypatch)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (1, "no_space")
    assert lines == [_no_space_line(outcome)]
    assert _sha(path) == before
    assert _no_scratch_left(path)
    backups = path.parent / "regeneration-backup"
    # Only the transaction runs after a retained copy; it keeps it (step 5).
    held = sorted(os.listdir(backups)) if backups.exists() else []
    assert held == (
        ["epoch-0.files", "epoch-0.sqlite3"] if full is _full_in_the_transaction else []
    )
    assert outcome.backup_held is bool(held)
    monkeypatch.undo()
    assert _run(path)[0] == 0


def _check_violation(path: Path, _monkeypatch: pytest.MonkeyPatch) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute("UPDATE field_effect_control SET paused=7")
        connection.commit()
    finally:
        connection.close()


def _authority_changed(_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        regeneration._LinuxDatabaseBinding,
        "require_current",
        _fails_with(MetadataReportError("database authority changed")),
    )


def _recovery_fails(_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        regeneration,
        "recover_private_bindings",
        _fails_with(sqlite3.OperationalError("disk I/O error")),
    )


def _inspection_fails(_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        regeneration.SQLiteRegenerationSession,
        "_inspect",
        _fails_with(sqlite3.OperationalError("disk I/O error")),
    )


def _backup_fails(_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        regeneration.os, "fsync", _fails_with(OSError(errno.EIO, "I/O error"))
    )


def _no_verified_backup(_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        regeneration.SQLiteRegenerationSession, "back_up", lambda _self: None
    )


@pytest.mark.parametrize(
    "failure",
    [
        _check_violation,
        _authority_changed,
        _recovery_fails,
        _inspection_fails,
        _backup_fails,
        _no_verified_backup,
    ],
    ids=[
        "ledger_check",
        "authority_changed",
        "recovery",
        "inspection",
        "backup",
        "no_verified_backup",
    ],
)
def test_a_failure_the_command_does_not_name_prints_only_its_one_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: Callable[[Path, pytest.MonkeyPatch], None],
) -> None:
    """Through the container: R9 on stdout, nothing on stderr, no traceback
    and no internal text, exit 1, the database unchanged (review round 1,
    findings 4 and 5)."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    failure(path, monkeypatch)
    before = _sha(path)
    monkeypatch.setattr(container, "DATA", path.parent)
    monkeypatch.setattr(container, "DATABASE", path)
    monkeypatch.setattr(container, "CONFIG", path.parent / "config.json")
    with pytest.raises(SystemExit) as exited:
        container.main(["regenerate-derived"])
    assert exited.value.code == 1
    printed = capsys.readouterr()
    assert printed.out == cli.FAILED + "\n"
    # Nothing on stderr but the value-free lines a regeneration logs as
    # admission checks the database (#2574) and as it starts (#2155), once
    # it reached the backup.
    assert printed.err in {"", _CHECKING_LINE, _CHECKING_LINE + _STARTED_LINE}
    assert _sha(path) == before
    assert _no_scratch_left(path)


# --- The regeneration ------------------------------------------------------------


def test_the_regeneration_recreates_derived_state_and_keeps_the_ledger(
    owner: OwnerStore,
) -> None:
    decision = owner.decide("accept", GENRES, destination="genres")
    owner.write(decision)
    path = _closed(owner)
    ledger = _ledger(path, but=_WRITTEN_BY_THE_RUN)
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT count(*) FROM review_cases").fetchone() == (
            1,
        )
        (current,) = connection.execute(
            "SELECT count(*) FROM field_effect_authorities WHERE current=1"
        ).fetchone()
        before_meta = connection.execute(
            "SELECT derived_epoch,derived_version,derived_schema_digest FROM ledger_meta"
        ).fetchone()
    connection.close()
    status, lines, _ = _run(path)
    assert status == 0
    # A report was printed (one answer already written), so the result says
    # the answers are kept as listed (copy OK2).
    assert lines[-1] == cli.REGENERATED_AS_LISTED
    assert opens(path)
    assert _ledger(path, but=_WRITTEN_BY_THE_RUN) == ledger
    assert _derived(path) == _derived_setup()
    connection = sqlite3.connect(path)
    try:
        assert connection.execute(
            "SELECT count(*) FROM field_effect_authorities WHERE current=1"
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT ledger_format_version,derived_epoch,derived_version,"
            "derived_schema_digest FROM ledger_meta"
        ).fetchone() == (
            _FORMAT,
            1,
            schema.DERIVED_VERSION,
            schema.build_partition().derived_schema_digest,
        )
        (row,) = connection.execute(
            "SELECT derived_epoch_before,derived_epoch_after,derived_version_before,"
            "derived_version_after,derived_schema_digest_before,"
            "derived_schema_digest_after,ledger_format_version_before,"
            "ledger_format_version_after,started_at,finished_at,backup_sha256,"
            "decision_ordinal_hwm,retire_pending,counts_document "
            "FROM derived_regenerations"
        ).fetchall()
        (hwm,) = connection.execute(
            "SELECT ordinal FROM owner_answer_ordinal"
        ).fetchone()
    finally:
        connection.close()
    backup = path.parent / "regeneration-backup" / "epoch-0.sqlite3"
    assert row[:8] == (
        0,
        1,
        schema.DERIVED_VERSION + 1,
        schema.DERIVED_VERSION,
        before_meta[2],
        schema.build_partition().derived_schema_digest,
        _FORMAT,
        _FORMAT,
    )
    assert row[8:13] == (1_700_000_000, 1_700_000_000, _sha(backup), hwm, 0)
    counts = json.loads(row[13])
    assert counts["authorities_revoked"] == current >= 1
    assert counts["answers_written"] == 1
    assert counts["derived_objects_recreated"] == len(
        schema.build_partition().derived_objects
    )
    assert sorted(counts) == sorted(regeneration._COUNT_KEYS)


# --- The index update (#2149) --------------------------------------------------

_PLAIN_ONLY = "DROP INDEX review_cases_report"


def _change(path: Path, script: str) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(script)
    finally:
        connection.close()


def _regenerations(path: Path) -> int:
    connection = sqlite3.connect(path)
    try:
        (count,) = connection.execute(
            "SELECT count(*) FROM derived_regenerations"
        ).fetchone()
    finally:
        connection.close()
    return int(count)


def _objects(path: Path) -> list[tuple[str, str, str | None]]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
        ).fetchall()
    finally:
        connection.close()


def test_a_plain_index_difference_is_updated_in_place(
    owner: OwnerStore, capsys: pytest.CaptureFixture[str]
) -> None:
    """The run puts a missing plain index back, and one planted by hand goes;
    every ledger and derived row and the epoch stay, and no regeneration is
    recorded (#2149)."""
    owner.plan(owner.decide("accept", GENRES, destination="genres"))
    owner.close()
    path = owner.root / "owner.sqlite"
    expected = _objects(path)
    _change(path, _PLAIN_ONLY)
    ledger, derived = _ledger(path), _derived(path)
    capsys.readouterr()
    status, lines, _ = _run(path)
    assert (status, lines) == (0, [cli.INDEXES_UPDATED])
    assert [json.loads(line) for line in capsys.readouterr().err.splitlines()] == [
        _CHECKING,
        {"event": "derived_index_update", "outcome": "updated", "tables": 1},
    ]
    assert _objects(path) == expected
    assert (_ledger(path), _derived(path)) == (ledger, derived)
    assert _regenerations(path) == 0
    assert opens(path)
    assert _run(path)[1] == [cli.NOTHING_TO_DO]
    _change(path, "CREATE INDEX planted ON review_cases(report_id,review_case_id)")
    # Each update deleted its own copy, so none is replaced (#2187).
    assert _run(path)[:2] == (0, [cli.INDEXES_UPDATED])
    assert _objects(path) == expected
    assert opens(path)


@pytest.mark.parametrize(
    "change",
    [
        "CREATE TABLE planted(value TEXT)",
        "CREATE TRIGGER planted AFTER INSERT ON review_cases BEGIN SELECT 1; END",
        "CREATE VIEW planted AS SELECT 1",
        "CREATE UNIQUE INDEX planted ON review_cases(report_id,review_case_id)",
        "CREATE INDEX planted ON human_decisions(destination)",
        "CREATE INDEX planted ON review_cases(report_id,review_case_id); "
        "CREATE UNIQUE INDEX planted_unique ON review_cases(review_case_id,report_id)",
        f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION + 1}",
        "UPDATE ledger_meta SET derived_schema_digest='" + "0" * 64 + "'",
    ],
    ids=[
        "derived_table",
        "trigger",
        "view",
        "unique_index",
        "ledger_table_index",
        "planted_unique_beside_plain",
        "another_derived_version",
        "another_derived_schema",
    ],
)
def test_only_a_plain_index_difference_is_updated_in_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Beside any other difference the update never runs, and the run is the
    regeneration it is today."""
    path = _fresh(tmp_path / "data")
    _change(path, f"{_PLAIN_ONLY}; {change}")
    monkeypatch.setattr(
        regeneration,
        "_update_plain_indexes",
        _fails_with(AssertionError("the index update ran")),
    )
    status, lines, outcome = _run(path)
    assert (status, outcome.kind, lines[-1]) == (0, "regenerated", cli.REGENERATED)
    assert _regenerations(path) == 1
    assert opens(path)


def test_a_pending_migration_beside_a_plain_index_difference_still_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier ledger whose only visible difference is a plain index is
    migrated and regenerated, not updated in place."""
    path = _fresh(tmp_path / "data")
    _change(path, _PLAIN_ONLY)
    chain(monkeypatch, identity(_FORMAT), current=_FORMAT + 1)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind, lines[-1]) == (0, "regenerated", cli.REGENERATED)
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute(
            "SELECT ledger_format_version FROM ledger_meta"
        ).fetchone() == (_FORMAT + 1,)
    assert _regenerations(path) == 1
    assert opens(path)


@pytest.mark.parametrize("sent", [False, True], ids=["planned", "sent"])
def test_a_full_temporary_area_rolls_back_and_continues_as_a_regeneration(
    owner: OwnerStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sent: bool,
) -> None:
    """A full temporary area or volume while the indexes are built rolls the
    update back; the run goes on as a regeneration under every rule of one,
    with the one backup it took (#2149), a write that may have been sent
    included (#2200)."""
    operation = owner.plan(owner.decide("accept", GENRES, destination="genres"))
    if sent:
        _stage(owner, operation.plan.plan_id, "applying")
    owner.close()
    path = owner.root / "owner.sqlite"
    _change(path, _PLAIN_ONLY)
    before = (_sha(path), _objects(path))
    backups: list[bool] = []
    real = regeneration.SQLiteRegenerationSession.back_up

    def back_up(
        session: regeneration.SQLiteRegenerationSession, *, keep_earlier: bool = False
    ) -> None:
        backups.append(keep_earlier)
        real(session, keep_earlier=keep_earlier)

    monkeypatch.setattr(regeneration.SQLiteRegenerationSession, "back_up", back_up)
    _fails_in_the_transaction(monkeypatch, "_update_plain_indexes", _sqlite_full())
    capsys.readouterr()
    status, _, outcome = _run(path, retire_pending=True)
    assert [json.loads(line) for line in capsys.readouterr().err.splitlines()] == [
        _CHECKING,
        {"event": "derived_index_update", "outcome": "full"},
        *_REGENERATION_EVENTS,
    ]
    assert backups == [True]
    assert sorted(os.listdir(path.parent / "regeneration-backup")) == [
        "epoch-0.files",
        "epoch-0.sqlite3",
    ]
    assert (status, outcome.kind) == (0, "regenerated")
    assert (_sha(path), _objects(path)) != before
    assert _regenerations(path) == 1
    assert opens(path)


@pytest.mark.parametrize(
    ("state", "full", "retire_pending", "kind", "kept"),
    [
        ("planned", False, False, "indexes_updated", ["epoch-0"]),
        ("planned", True, True, "regenerated", ["epoch-1"]),
        ("applying", True, True, "regenerated", ["epoch-1"]),
        ("resume", True, False, "report", ["epoch-0", "epoch-1"]),
    ],
    ids=["updated", "regenerates", "sent", "report"],
)
def test_an_earlier_restore_point_is_kept_until_something_is_saved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    full: bool,
    retire_pending: bool,
    kind: str,
    kept: list[str],
) -> None:
    """The index update keeps the restore point of the regeneration before
    it, and once saved deletes its own copy (#2187); its fallback
    regeneration replaces it once saved, and a fallback that stops at the
    report keeps both copies (#2149). An open Resume request stops it at the
    report, as neither a write never sent (#2162) nor one that may have been
    sent (#2200) does."""
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    directory = root / "regeneration-backup"
    if state == "resume":
        path = _resume_after_a_regeneration(root)
        earlier = (directory / "epoch-0.sqlite3").read_bytes()
    else:
        OwnerStore(root, None).close()
        path = root / "owner.sqlite"
        _another_build(path)
        assert _run(path)[2].kind == "regenerated"
        earlier = (directory / "epoch-0.sqlite3").read_bytes()
        store = OwnerStore(root, genre_report())
        try:
            operation = store.plan(store.decide("accept", GENRES, destination="genres"))
            _stage(store, operation.plan.plan_id, state)
        finally:
            store.close()
    _change(path, _PLAIN_ONLY)
    if full:
        _fails_in_the_transaction(monkeypatch, "_update_plain_indexes", _sqlite_full())
    status, _, outcome = _run(path, retire_pending=retire_pending)
    assert (status, outcome.kind) == (int(kind == "report"), kind)
    assert sorted(os.listdir(directory)) == [
        f"{copy}.{kind}" for copy in kept for kind in ("files", "sqlite3")
    ]
    if "epoch-0" in kept:
        assert (directory / "epoch-0.sqlite3").read_bytes() == earlier


def _resume_after_a_regeneration(root: Path) -> Path:
    """A store regenerated once, then read again, where the owner asks
    Resume over their answer and the request is still open."""
    with prepared(root, automatic=True, library_model="publication") as library:
        library.root.record_human_decision(
            accept(library.case(), "authors", "owner-answers-authors", 11)
        )
        regenerate(library, 20)
        assert request_resume(library.root, library.case_id(), "authors", 30)
        library.close()
    return root / "application.sqlite3"


def test_the_index_update_sorts_in_temporary_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No index is sorted without bound in memory (#2149)."""
    path = _fresh(tmp_path / "data")
    _change(path, _PLAIN_ONLY)
    seen: list[tuple[int]] = []
    real = regeneration._update_plain_indexes

    def recording(connection: sqlite3.Connection, *arguments: Any) -> int:
        seen.append(connection.execute("PRAGMA temp_store").fetchone())
        return real(connection, *arguments)

    monkeypatch.setattr(regeneration, "_update_plain_indexes", recording)
    assert _run(path)[:2] == (0, [cli.INDEXES_UPDATED])
    assert seen == [(1,)]


def test_the_index_update_takes_the_verified_restore_point_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retained copy is taken and verified before the update, and holds
    the database as it stood (#2149)."""
    path = _fresh(tmp_path / "data")
    _change(path, _PLAIN_ONLY)
    ledger = _ledger(path)
    backup = path.parent / "regeneration-backup" / "epoch-0.sqlite3"
    order: list[str] = []
    for name, step in (
        ("_verify_copy", "verified"),
        ("_update_plain_indexes", "update"),
    ):
        real = getattr(regeneration, name)

        def recorded(*arguments: Any, _real: Any = real, _step: str = step) -> Any:
            order.append(_step)
            if _step == "update":
                # The copy as the update starts, before it is saved.
                assert backup.stat().st_mode & 0o777 == 0o600
                assert _ledger(backup) == ledger
                with pytest.raises(DerivedIndexUpdateRequired):
                    open_repository(backup, create=False)
            return _real(*arguments)

        monkeypatch.setattr(regeneration, name, recorded)
    assert _run(path)[:2] == (0, [cli.INDEXES_UPDATED])
    assert order == ["verified", "update"]
    # Once saved, the update deleted its own copy and its list (#2187).
    assert os.listdir(backup.parent) == []


def test_the_restore_point_is_private_verified_and_restorable(tmp_path: Path) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    ledger = _ledger(path)
    assert _run(path)[0] == 0
    directory = path.parent / "regeneration-backup"
    backup = directory / "epoch-0.sqlite3"
    assert sorted(os.listdir(directory)) == _pair(backup)
    assert directory.stat().st_mode & 0o777 == 0o700
    assert backup.stat().st_mode & 0o777 == 0o600
    assert (directory / "epoch-0.files").stat().st_mode & 0o777 == 0o600
    # It is the database as it stood, ledger and derived partition alike.
    assert _ledger(backup) == ledger
    with pytest.raises(DerivedRegenerationRequired):
        open_repository(backup, create=False)
    # The previous release, whose derived version this is, opens it in full.
    restored = tmp_path / "restored"
    restored.mkdir(mode=0o700)
    (restored / "application.sqlite3").write_bytes(backup.read_bytes())
    rewrite(
        restored / "application.sqlite3",
        f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION}",
    )
    assert opens(restored / "application.sqlite3")
    # A later run replaces it with the next epoch's copy.
    _another_build(path)
    assert _run(path)[0] == 0
    assert sorted(os.listdir(directory)) == ["epoch-1.files", "epoch-1.sqlite3"]
    # Recovery and the next open ignore the directory.
    open_repository(path, create=False, recover_stale_bindings=True).close()


def test_a_regenerations_copy_replaces_an_earlier_one_before_the_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new copy replaces any earlier one as it is taken (ADR-0108, step
    5): a run that then stops in its transaction holds the database as it
    stands, not the one of an earlier epoch beside it. The run that goes
    ahead says that a restore point was replaced; the first had none."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    assert cli.REPLACED not in _run(path)[1]
    _another_build(path)
    with monkeypatch.context() as patched:
        _fails_in_the_transaction(
            patched, "_revoke_authorities", sqlite3.OperationalError("disk I/O error")
        )
        assert _run(path)[2].refusal is regeneration.Refusal.ROLLED_BACK
    backup = path.parent / "regeneration-backup" / "epoch-1.sqlite3"
    assert sorted(os.listdir(backup.parent)) == _pair(backup)
    assert cli.REPLACED in _run(path)[1]


@pytest.mark.parametrize(
    "entry",
    ["wide_directory", "regular_file", "foreign_entry"],
    ids=["wide_directory", "regular_file", "foreign_entry"],
)
def test_an_unsafe_restore_point_folder_refuses(tmp_path: Path, entry: str) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    target = path.parent / "regeneration-backup"
    if entry == "regular_file":
        target.write_bytes(b"")
    else:
        target.mkdir(mode=0o700)
        if entry == "wide_directory":
            target.chmod(0o755)
        else:
            (target / "notes.txt").write_bytes(b"")
    before = _sha(path)
    status, lines, _ = _run(path)
    assert (status, lines) == (1, [cli.REFUSALS[regeneration.Refusal.BACKUP_UNSAFE]])
    assert _sha(path) == before
    assert not [name for name in os.listdir(path.parent) if name.startswith(".")]


def test_a_copy_that_does_not_match_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    digest = regeneration._table_digest
    calls = iter(range(10_000))
    monkeypatch.setattr(
        regeneration,
        "_table_digest",
        lambda connection, name, sql: digest(connection, name, sql) + str(next(calls)),
    )
    before = _sha(path)
    status, lines, _ = _run(path)
    assert (status, lines) == (1, [cli.REFUSALS[regeneration.Refusal.BACKUP_MISMATCH]])
    assert _sha(path) == before
    assert os.listdir(path.parent / "regeneration-backup") == []


@pytest.mark.parametrize(
    "phase",
    [
        "_drop_derived",
        "migrate_ledger",
        "_revoke_authorities",
        "_recreate_derived",
        "_validate_schema",
    ],
    ids=["drop", "migrate_ledger", "ledger_writes", "recreate", "checks"],
)
def test_a_failure_in_the_transaction_rolls_it_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    _fails_in_the_transaction(
        monkeypatch, phase, sqlite3.OperationalError("disk I/O error")
    )
    before = _sha(path)
    status, lines, _ = _run(path)
    assert (status, lines) == (1, [cli.REFUSALS[regeneration.Refusal.ROLLED_BACK]])
    assert _sha(path) == before
    monkeypatch.undo()
    assert _run(path)[0] == 0
    assert opens(path)


def test_an_interrupted_copy_is_cleaned_by_recovery(tmp_path: Path) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    scratch = path.parent / (".metadata-report-recovery-" + "a" * 32)
    scratch.mkdir(mode=0o700)
    (scratch / "database.sqlite").write_bytes(b"partial")
    (scratch / "database.sqlite").chmod(0o600)
    assert _run(path)[0] == 0
    assert sorted(os.listdir(path.parent)) == [
        "application.sqlite3",
        "regeneration-backup",
    ]


# --- Planted objects and an earlier build's derived partition ------------------------


def test_an_earlier_builds_derived_partition_is_replaced(owner: OwnerStore) -> None:
    owner.write(owner.decide("accept", GENRES, destination="genres"))
    owner.close()
    path = owner.root / "owner.sqlite"
    ledger = _ledger(path, but=_WRITTEN_BY_THE_RUN)
    connection = sqlite3.connect(path)
    try:
        connection.executescript(FIXTURE.read_text(encoding="utf-8"))
        # Names SQLite does not reserve, though `LIKE 'sqlite_%'` matches
        # them: only the exact `sqlite_` prefix is SQLite's own.
        connection.executescript(
            "CREATE TABLE sqlitex(a); CREATE INDEX sqlitey ON human_decisions(ordinal);"
        )
        objects = connection.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master "
            "WHERE name NOT GLOB 'sqlite_*' ORDER BY rowid"
        ).fetchall()
    finally:
        connection.close()
    _, derived = schema._partition(objects)
    assert (
        schema._derived_digest(derived)
        != schema.build_partition().derived_schema_digest
    )
    names = {name for _, name, _, _ in objects}
    assert {
        "library_visit_previous",
        "review_cases_previous_order",
        "human_decisions_previous_attention",
        "sqlitex",
        "sqlitey",
    } <= names
    with pytest.raises(DerivedRegenerationRequired):
        open_repository(path, create=False)
    status, _, _ = _run(path)
    assert status == 0
    assert opens(path)
    assert _ledger(path, but=_WRITTEN_BY_THE_RUN) == ledger
    assert _derived(path) == _derived_setup()
    connection = sqlite3.connect(path)
    try:
        assert (
            sorted(
                connection.execute(
                    "SELECT type,name,sql FROM sqlite_master ORDER BY type,name"
                ).fetchall()
            )
            == schema._expected_schema_objects()
        )
        (counts,) = connection.execute(
            "SELECT counts_document FROM derived_regenerations"
        ).fetchone()
    finally:
        connection.close()
    # Everything outside the build's ledger list is dropped, the planted
    # trigger on a ledger table included (S12).
    ledger_list = {(k, n, q) for k, n, _, q in schema.build_partition().ledger_objects}
    planted = [o for o in objects if (o[0], o[1], o[3]) not in ledger_list]
    assert {
        ("trigger", "human_decisions_previous_attention"),
        ("table", "sqlitex"),
        ("index", "sqlitey"),
    } <= {(k, n) for k, n, _, _ in planted}
    assert json.loads(counts)["derived_objects_dropped"] == len(planted)


def test_drop_order_is_children_first_and_refuses_a_cycle() -> None:
    connection = sqlite3.connect(":memory:")
    connection.executescript(
        "CREATE TABLE parent(id INTEGER PRIMARY KEY);"
        "CREATE TABLE child(id INTEGER PRIMARY KEY, parent REFERENCES parent(id));"
        "CREATE TABLE grandchild(id INTEGER PRIMARY KEY, child REFERENCES child(id),"
        " self REFERENCES grandchild(id));"
        "CREATE TABLE a(id INTEGER PRIMARY KEY, b REFERENCES b(id));"
        "CREATE TABLE b(id INTEGER PRIMARY KEY, a REFERENCES a(id));"
    )
    assert regeneration._children_first(
        connection, {"parent", "child", "grandchild"}
    ) == ["grandchild", "child", "parent"]
    with pytest.raises(MetadataReportError):
        regeneration._children_first(connection, {"a", "b"})


# --- The gate ----------------------------------------------------------------------

# A regeneration logs when it starts and when it is saved (#2155).
_REGENERATION_EVENTS = [
    {"event": "derived_regeneration", "outcome": "started"},
    {"event": "derived_regeneration", "outcome": "regenerated"},
]
_STARTED_LINE = '{"event":"derived_regeneration","outcome":"started"}\n'
# Admission logs `checking` before its dry run, once it finds a run is
# needed (#2574).
_CHECKING = {"event": "derived_regeneration", "outcome": "checking"}
_CHECKING_LINE = '{"event":"derived_regeneration","outcome":"checking"}\n'


def _stage(owner: OwnerStore, plan_id: str, state: str) -> None:
    """Move a planned write to `state` through the real writer, as the
    applier leaves it when the server stops."""
    if state == "planned":
        return
    if state == "connection":
        owner.repository.transition_field_effect(
            plan_id, "planned", "stale", owner.clock(), "connection"
        )
        return
    owner.repository.claim_field_effect(plan_id, "planned", "c" * 64, owner.clock())
    if state in {"applying", "reconciling"}:
        owner.repository.transition_field_effect(
            plan_id, "claimed", state, owner.clock()
        )
    elif state == "retryable":
        owner.repository.transition_field_effect(
            plan_id, "claimed", "retryable", owner.clock(), "not_sent"
        )


def _counts(path: Path) -> dict[str, int]:
    connection = sqlite3.connect(path)
    try:
        (document,) = connection.execute(
            "SELECT counts_document FROM derived_regenerations"
        ).fetchone()
    finally:
        connection.close()
    counts: dict[str, int] = json.loads(document)
    return counts


# The audit's counts of the closures every run makes, the flag's closures and
# the retirements an earlier build's flag made, which is always 0 now.
_CLOSURE_COUNTS = (
    "answers_retired",
    "plans_released",
    "plans_retired",
    "policy_transitions_settled",
    "resume_requests_closed",
)


@pytest.mark.parametrize(
    "flag", [False, True], ids=["without_the_flag", "with_the_flag"]
)
@pytest.mark.parametrize(
    "state",
    ["planned", "claimed", "retryable", "connection"],
    ids=["planned", "claimed", "retryable-not-sent", "connection-stale"],
)
def test_a_waiting_write_is_closed_and_its_answer_kept(
    owner: OwnerStore, state: str, flag: bool
) -> None:
    """A write never sent stops no run, flag or not (ADR-0108 step 4,
    #2162): it closes superseded through the revocation (a claimed one first
    goes back to retryable, not sent), and the answer it would have written
    stays the record's, still carried, with no event, so list 1 counts it as
    every unwritten answer."""
    decision = owner.decide("accept", GENRES, destination="genres")
    operation = owner.plan(decision)
    _stage(owner, operation.plan.plan_id, state)
    target = owner.case.target
    path = _closed(owner)
    before = _ledger(path)
    status, lines, _ = _run(path, retire_pending=flag)
    assert (status, lines) == (
        0,
        [
            f"{target['connection']}/{target['library']}",
            "  " + cli.UNWRITTEN.format(n=1),
            cli.UPPER_LIMITS,
            cli.REGENERATED_AS_LISTED,
        ],
    )
    assert opens(path)
    connection = sqlite3.connect(path)
    try:
        assert connection.execute(
            "SELECT state,json_extract(document,'$.failure') FROM field_effects"
        ).fetchall() == [("superseded", "authority_superseded")]
        kinds = [
            kind
            for (kind,) in connection.execute(
                "SELECT kind FROM field_effect_events ORDER BY sequence"
            )
        ]
        assert kinds[-1] == "superseded"
        if state == "claimed":
            assert kinds[-3:] == ["claimed", "retryable", "superseded"]
        assert connection.execute(
            "SELECT answer_id,carry_eligible FROM owner_field_answers"
        ).fetchall() == [(decision.decision_id, 1)]
        assert connection.execute(
            "SELECT count(*) FROM owner_field_events"
        ).fetchone() == (0,)
        assert_record_recomputes(connection)
    finally:
        connection.close()
    # Every other ledger row is as it was: the decision and its plan's start.
    after = _ledger(path)
    assert after["human_decisions"] == before["human_decisions"]
    counts = _counts(path)
    assert {key: counts[key] for key in _CLOSURE_COUNTS} == {
        "answers_retired": 0,
        "plans_released": int(state == "claimed"),
        "plans_retired": 1,
        "policy_transitions_settled": 0,
        "resume_requests_closed": 0,
    }


def test_without_the_flag_nothing_is_retired(owner: OwnerStore) -> None:
    """A run with nothing waiting writes no retirement: the record keeps its
    answer carry-eligible and the audit counts none."""
    decision = owner.decide("accept", GENRES, destination="genres")
    path = _closed(owner)
    assert _run(path)[0] == 0
    connection = sqlite3.connect(path)
    try:
        assert connection.execute(
            "SELECT answer_id,carry_eligible FROM owner_field_answers"
        ).fetchall() == [(decision.decision_id, 1)]
        assert connection.execute(
            "SELECT count(*) FROM owner_field_events"
        ).fetchone() == (0,)
    finally:
        connection.close()
    assert not any(_counts(path)[key] for key in _CLOSURE_COUNTS)


_RETRIED_AFTER_SENDING = (
    "retryable-after-applying",
    "connection-after-applying",
    "claimed-after-applying",
)


def _sent_write(owner: OwnerStore, state: str) -> str:
    """A write that was sent once, left `state` when the server stopped:
    sent and unconfirmed, being read back, or retried after its send while
    its connection was down or claimed again."""
    operation = owner.plan(owner.decide("accept", GENRES, destination="genres"))
    plan_id = operation.plan.plan_id
    if state in _RETRIED_AFTER_SENDING:
        owner.target.fail_next = True
        assert owner.service.apply(plan_id).state == "retryable"
        if state == "connection-after-applying":
            owner.repository.transition_field_effect(
                plan_id, "retryable", "stale", owner.clock(), "connection"
            )
        elif state == "claimed-after-applying":
            owner.repository.claim_field_effect(
                plan_id, "retryable", "d" * 64, owner.clock()
            )
    else:
        _stage(owner, plan_id, "applying")
        if state == "reconciling":
            owner.repository.schedule_field_effect_reconciliation(
                plan_id, "applying", owner.clock()
            )
    return plan_id


def _plan_rows(path: Path, plan_id: str) -> tuple[Any, ...]:
    connection = sqlite3.connect(path)
    try:
        return (
            connection.execute(
                "SELECT state,json_extract(document,'$.failure'),"
                "json_extract(document,'$.attempt'),"
                "json_extract(document,'$.claim_token') FROM field_effects "
                "WHERE plan_id=?",
                (plan_id,),
            ).fetchone(),
            connection.execute(
                "SELECT kind,state FROM field_effect_actions WHERE plan_id=?",
                (plan_id,),
            ).fetchall(),
            [
                (kind, failure)
                for kind, failure in connection.execute(
                    "SELECT json_extract(document,'$.state'),"
                    "json_extract(document,'$.failure') FROM field_effect_events "
                    "WHERE plan_id=? ORDER BY sequence",
                    (plan_id,),
                )
            ],
            connection.execute(
                "SELECT count(*) FROM field_effect_authorities WHERE current=1"
            ).fetchone()[0],
        )
    finally:
        connection.close()


@pytest.mark.parametrize(
    "flag", [False, True], ids=["without_the_flag", "with_the_flag"]
)
@pytest.mark.parametrize(
    "state",
    ["applying", "reconciling", *_RETRIED_AFTER_SENDING],
    ids=["applying", "reconciling", *_RETRIED_AFTER_SENDING],
)
def test_a_write_that_may_have_reached_audiobookshelf_is_kept_for_its_read_back(
    owner: OwnerStore, state: str, flag: bool
) -> None:
    """A write that was sent once stops no run, flag or not (#2200). A
    retry, claim or connection wait after its send moves to `reconciling`
    (`restart_readback`) with its targeted read pending, keeping its attempt,
    claim token and history; one already applying or being read back is left
    as it is. The revocation then withdraws its authority like every other
    and closes none of them, so none is sent again or closed unread: the
    server reads each back. The report counts it on its own line, and the
    audit counts it."""
    plan_id = _sent_write(owner, state)
    target = owner.case.target
    before = owner.repository.get_field_effect(plan_id)
    path = _closed(owner)
    history = _plan_rows(path, plan_id)[2]
    status, lines, outcome = _run(path, retire_pending=flag)
    assert (status, outcome.kind) == (0, "regenerated")
    assert lines == [
        f"{target['connection']}/{target['library']}",
        "  " + cli.UNWRITTEN.format(n=1),
        "  " + cli.READBACK.format(n=1),
        cli.UPPER_LIMITS,
        cli.REGENERATED_AS_LISTED,
    ]
    assert outcome.reports[0].readback == 1
    assert opens(path)
    row, actions, events, current = _plan_rows(path, plan_id)
    kept = state in _RETRIED_AFTER_SENDING
    expected_state = "applying" if state == "applying" else "reconciling"
    assert row == (
        expected_state,
        "restart_readback" if kept else before.failure,
        before.attempt,
        before.claim_token,
    )
    assert actions == ([] if state == "applying" else [("targeted_read", "pending")])
    assert events == [
        *history,
        *([("reconciling", "restart_readback")] if kept else []),
    ]
    assert current == 0
    counts = _counts(path)
    assert (counts["writes_kept_for_readback"], counts["plans_retired"]) == (1, 0)


def test_a_sent_write_is_kept_beside_unsent_and_stopped_ones(
    owner: OwnerStore,
) -> None:
    """A write that may have reached Audiobookshelf goes ahead with the run
    beside a write never sent, which closes, and one stopped for the owner,
    which stays as it is (#2162, #2200)."""
    stopped = owner.plan(
        owner.decide(
            "accept", {"kind": "list", "value": ["Espionage"]}, destination="tags"
        ),
        seed=False,
    )
    stopped_failure = owner.service.apply(stopped.plan.plan_id).failure
    unsent = owner.plan(
        owner.decide(
            "accept", {"kind": "list", "value": ["Example, Ada"]}, destination="authors"
        )
    )
    sent = _sent_write(owner, "retryable-after-applying")
    path = _closed(owner)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated")
    assert "  " + cli.READBACK.format(n=1) in lines
    assert "  " + cli.STOPPED.format(n=1) in lines
    assert lines.index("  " + cli.READBACK.format(n=1)) > lines.index(
        "  " + cli.STOPPED.format(n=1)
    )
    assert _plan_rows(path, sent)[0][:2] == ("reconciling", "restart_readback")
    assert _plan_rows(path, unsent.plan.plan_id)[0][:2] == (
        "superseded",
        "authority_superseded",
    )
    assert _plan_rows(path, stopped.plan.plan_id)[0][:2] == ("stale", stopped_failure)
    counts = _counts(path)
    assert (counts["writes_kept_for_readback"], counts["plans_retired"]) == (1, 1)


def test_a_waiting_item_names_what_it_can_see_offline(tmp_path: Path) -> None:
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    path = _resume_after_a_regeneration(root)
    _another_build(path)
    rewrite(path, "UPDATE field_effect_control SET paused=1")
    rewrite(path, "UPDATE review_preparation_owner_control SET paused=1")
    configured = SimpleNamespace(libraries=())
    _, lines, outcome = _refuses_unchanged(path, configuration=lambda: configured)
    (item,) = outcome.items
    assert item.reason is Reason.RESUME
    assert item.causes == (
        Cause.WRITES_PAUSED,
        Cause.PREPARATION_PAUSED,
        Cause.LIBRARY_NOT_CONFIGURED,
    )
    # The causes follow the reason; a library no longer configured can never
    # finish, so the line ends by asking for it back.
    assert lines[1] == (
        "Resume automatic handling is waiting for its scan. Writes are paused. "
        "Preparation is paused. This library is no longer in the settings. Add "
        "the library back in Settings on the previous build."
    )
    # In store mode, the store's own settings name the library.
    _, lines, stored = _refuses_unchanged(path)
    assert stored.items[0].causes == (Cause.WRITES_PAUSED, Cause.PREPARATION_PAUSED)
    assert lines[1].endswith("Preparation is paused. " + cli.READ_ACTIVITY)


def test_a_waiting_item_names_a_suspended_field_and_connection(
    tmp_path: Path,
) -> None:
    """Each suspension the item meets is named, the field's and then the
    connection's (ADR-0108, step 2); another field's is not."""
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    path = _resume_after_a_regeneration(root)
    with closing(open_repository(path, create=False)) as repository:
        for scope, destination in (
            ("destination", "authors"),
            ("destination", "genres"),
            ("connection", "authors"),
        ):
            repository.suspend_field_effect_capability(
                scope=scope,
                connection="primary",
                destination=destination,
                reason="insufficient_permission",
                changed_at=31,
            )
    _another_build(path)
    _, lines, outcome = _refuses_unchanged(path)
    assert [item.causes for item in outcome.items] == [
        (Cause.FIELD_SUSPENDED, Cause.CONNECTION_SUSPENDED)
    ]
    assert lines[1] == (
        "Resume automatic handling is waiting for its scan. Writes to this field "
        "are suspended. This connection is suspended. " + cli.READ_ACTIVITY
    )


@pytest.mark.parametrize(
    ("library", "causes", "action"),
    [
        ("ebooks", (), cli.READ_ACTIVITY),
        ("another", (Cause.LIBRARY_NOT_CONFIGURED,), cli.ADD_LIBRARY_BACK),
    ],
    ids=["still_configured", "no_longer_configured"],
)
def test_the_stored_settings_say_whether_a_waiting_items_library_is_configured(
    tmp_path: Path, library: str, causes: tuple[Cause, ...], action: str
) -> None:
    """In store mode the libraries are the stored settings' own: an item in
    one they no longer name can only finish once it is added back."""
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    path = _resume_after_a_regeneration(root)
    settings = OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": 1,
            "connections": [
                {"name": "primary", "endpoint": "https://library.example.invalid"}
            ],
            "libraries": [
                {
                    "name": library,
                    "connection": "primary",
                    "library_id": "library-1",
                    "media_kind": "ebook",
                }
            ],
        }
    )
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "INSERT INTO owner_settings(singleton,revision,document) VALUES(1,1,?)",
            (_canonical_json(settings.model_dump()),),
        )
        connection.executemany(
            "INSERT INTO owner_setting_secrets(field_id,value) VALUES(?,?)",
            (
                ("connection.primary.key", "synthetic-target-key"),
                ("owner.password.verifier", "$argon2id$synthetic"),
            ),
        )
    _another_build(path)
    _, lines, outcome = _refuses_unchanged(path)
    assert [item.causes for item in outcome.items] == [causes]
    assert lines[1].endswith(action)


def test_open_resume_and_processing_policy_predicates() -> None:
    """The gate's Resume and policy reads, on rows put straight in: a failed
    request is not open, a closed one is not, and only the active
    generation's transition counts."""
    connection = sqlite3.connect(":memory:")
    schema._register_casefold(connection)
    schema._create_schema(connection)
    for (name,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger'"
    ).fetchall():
        connection.execute(f'DROP TRIGGER "{name}"')
    connection.execute("PRAGMA foreign_keys=OFF")

    def event(event_id: str, item: str, kind: str, request: str | None) -> None:
        connection.execute(
            "INSERT INTO owner_field_events(event_id,connection_name,library_name,"
            "item_id,destination,kind,request_id,over_ordinal,scan_id,occurred_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            (event_id, "home", "Books", item, "genres", kind, request, 1, "scan", 1),
        )

    ids = {name: "owner_field_event_" + name * 64 for name in "abcdef"}
    event(ids["a"], "open", "resume_requested", None)
    event(ids["b"], "failed", "resume_requested", None)
    event(ids["c"], "failed", "resume_failed", ids["b"])
    event(ids["d"], "closed", "resume_requested", None)
    event(ids["e"], "closed", "resume_superseded", ids["d"])
    assert connection.execute(regeneration._OPEN_RESUME_SQL).fetchall() == [
        ("home", "Books", "open", "genres")
    ]
    assert connection.execute(regeneration._POLICY_PROCESSING_SQL).fetchone() == (0,)
    connection.execute("UPDATE metadata_policy_transitions SET state='processing'")
    assert connection.execute(regeneration._POLICY_PROCESSING_SQL).fetchone() == (1,)
    connection.execute("UPDATE metadata_policy_state SET generation=2")
    assert connection.execute(regeneration._POLICY_PROCESSING_SQL).fetchone() == (0,)


def test_the_waiting_items_render_grouped_with_their_action_last() -> None:
    """One line per reason and causes, its action last, then the works it
    names (copy v2): repeated items do not repeat the sentence, and a policy
    check names no work."""
    waiting = regeneration.BlockingItem(
        Reason.RESUME, (), "home", "Books", "item-1", "title"
    )
    lines: list[str] = []
    cli.render(
        Outcome(
            "report",
            items=(
                waiting,
                regeneration.BlockingItem(
                    Reason.RESUME,
                    (Cause.LIBRARY_NOT_CONFIGURED,),
                    "home",
                    "Old",
                    "item-1",
                    "description",
                ),
                dataclasses.replace(waiting, item_id="item-2", destination="series"),
                regeneration.BlockingItem(Reason.POLICY, (Cause.PREPARATION_PAUSED,)),
            ),
        ),
        lines.append,
    )
    assert [line.rstrip("\n") for line in lines] == [
        cli.STILL_WAITING,
        "Resume automatic handling is waiting for its scan. Start the previous "
        "build and read Activity.",
        "  home/Books, work item-1, Title",
        "  home/Books, work item-2, Series",
        "Resume automatic handling is waiting for its scan. This library is no "
        "longer in the settings. Add the library back in Settings on the "
        "previous build.",
        "  home/Old, work item-1, Description",
        "A policy change is still checking works. Preparation is paused. Start "
        "the previous build and read Activity.",
        cli.GO_AHEAD,
    ]


# --- The report and the decision rule ------------------------------------------------


class _Session:
    """A session that admits a database of another build and records what
    the run wrote. `plain_only` makes its only difference plain indexes,
    whose update reports `updated` tables, or None for a full volume;
    `space` is the bytes free and needed the run reads after admission."""

    def __init__(
        self,
        inspection: Inspection,
        *,
        plain_only: bool = False,
        updated: int | None = 1,
        space: tuple[int, int] = (1, 0),
    ) -> None:
        self.inspection = inspection
        self.written: list[str] = []
        self.plain_only = plain_only
        self.updated = updated
        self.space = space

    def up_to_date(self) -> bool:
        return False

    def indexes_only(self) -> bool:
        return self.plain_only

    def update_indexes(self) -> int | None:
        self.written.append("update")
        return self.updated

    def free_space(self) -> tuple[int, int]:
        return self.space

    def store_libraries(self) -> None:
        return None

    def inspect(self, _configured: object) -> Inspection:
        return self.inspection

    def back_up(self, *, keep_earlier: bool = False) -> None:
        self.written.append("backup keep_earlier" if keep_earlier else "backup")

    def regenerate(self, *, retire_pending: bool, inspection: Inspection) -> None:
        assert inspection is self.inspection
        self.written.append(f"regenerate retire_pending={retire_pending}")

    def rebuilt_at_start(self) -> bool:
        return False

    def close(self) -> None:
        pass


class _Store:
    def __init__(self, session: _Session) -> None:
        self.session = session

    def admit(
        self, *, refused: bool = False, checking: Callable[[], None] = lambda: None
    ) -> _Session:
        assert refused is False
        self.checking = checking
        return self.session


_RESUME = BlockingItem(Reason.RESUME, (), "home", "Books", "item-2", "genres")
_AUTHORED = LibraryReport(
    "home", "Books", authored=(regeneration.WorkField("item-3", "description"),)
)
_ONLY_LIST_1 = LibraryReport(
    "home", "Books", unwritten=(regeneration.WorkField("item-4", "series"),)
)
_STOPPED_AND_LIST_1 = dataclasses.replace(
    _ONLY_LIST_1, stopped=(regeneration.WorkField("item-5", "genres"),)
)
_READBACK = dataclasses.replace(_ONLY_LIST_1, readback=2)
_LIST_4 = LibraryReport(
    "home",
    "Books",
    covers=(regeneration.WorkField("item-6", "cover"),),
    covers_asked=(regeneration.WorkField("item-7", "cover"),),
)


@pytest.mark.parametrize(
    ("retirable", "report", "flag", "kind", "items"),
    [
        ((_RESUME,), _READBACK, False, "report", (_RESUME,)),
        ((), _READBACK, True, "regenerated", ()),
        ((), _READBACK, False, "regenerated", ()),
        ((_RESUME,), _ONLY_LIST_1, False, "report", (_RESUME,)),
        ((), _AUTHORED, False, "regenerated", ()),
        ((_RESUME,), _AUTHORED, True, "regenerated", ()),
        ((), _ONLY_LIST_1, False, "regenerated", ()),
        ((), _STOPPED_AND_LIST_1, False, "regenerated", ()),
        ((), _LIST_4, False, "regenerated", ()),
    ],
    ids=[
        "sent_write_beside_an_open_resume_stops_for_the_report",
        "sent_write_goes_ahead_with_the_flag",
        "sent_write_goes_ahead_without_the_flag",
        "open_resume_stops_for_the_report",
        "list_3_goes_ahead",
        "flag_confirms_the_report",
        "nothing_to_confirm_goes_ahead",
        "unsent_and_stopped_only_go_ahead",
        "list_4_goes_ahead",
    ],
)
def test_the_decision_rule(
    retirable: tuple[BlockingItem, ...],
    report: LibraryReport,
    flag: bool,
    kind: str,
    items: tuple[BlockingItem, ...],
) -> None:
    """ADR-0108 step 4: without the flag, an open Resume request or policy
    check, and list 4, stop the run with the report, so the flag only
    confirms what was printed, while unwritten answers, chosen descriptions
    (#2153), writes stopped for the owner (#2162) and writes that may have
    reached Audiobookshelf (#2200) do not; nothing is written unless the run
    goes ahead."""
    session = _Session(Inspection(retirable, (report,), False))
    outcome = regenerate_derived(
        _Store(session), retire_pending=flag, configuration=_store_mode
    )
    assert (outcome.kind, outcome.items) == (kind, items)
    if kind == "regenerated":
        assert session.written == ["backup", f"regenerate retire_pending={flag}"]
    else:
        assert session.written == []
    if kind == "report":
        assert outcome.reports == (report,)


@pytest.mark.parametrize(
    ("retirable", "space", "expected", "line"),
    [
        (
            (),
            (5_000_000, 9_000_000),
            Outcome("no_space", free=5_000_000, needed=9_000_000, backup_held=True),
            cli.NO_SPACE.format(free=cli._size(5_000_000), needed=cli._size(9_000_000))
            + " "
            + cli.NO_SPACE_HELD,
        ),
        (
            (_RESUME,),
            (1, 0),
            Outcome(
                "report", items=(_RESUME,), reports=(_ONLY_LIST_1,), backup_held=True
            ),
            cli.REPLACES,
        ),
        (
            (),
            (1, 0),
            Outcome("regenerated", reports=(_ONLY_LIST_1,), backup_held=True),
            cli.REPLACED,
        ),
    ],
    ids=["short_after_admission", "report", "regenerated"],
)
def test_each_outcome_names_the_restore_point_the_run_replaces(
    retirable: tuple[BlockingItem, ...],
    space: tuple[int, int],
    expected: Outcome,
    line: str,
) -> None:
    """A volume short once admitted, the report and a run that went ahead
    each carry what the run read, the restore point already held included,
    and say it; a short volume writes nothing."""
    session = _Session(Inspection(retirable, (_ONLY_LIST_1,), True), space=space)
    outcome = regenerate_derived(
        _Store(session), retire_pending=False, configuration=_store_mode
    )
    assert outcome == expected
    lines: list[str] = []
    cli.render(outcome, lines.append)
    assert line + "\n" in lines
    if expected.kind != "regenerated":
        assert session.written == []


@pytest.mark.parametrize(
    ("retirable", "report", "updated", "kind", "written"),
    [
        ((), _ONLY_LIST_1, 2, "indexes_updated", ["backup keep_earlier", "update"]),
        (
            (_RESUME,),
            _AUTHORED,
            2,
            "indexes_updated",
            ["backup keep_earlier", "update"],
        ),
        (
            (),
            _READBACK,
            None,
            "regenerated",
            ["backup keep_earlier", "update", "regenerate retire_pending=False"],
        ),
        (
            (_RESUME,),
            _ONLY_LIST_1,
            None,
            "report",
            ["backup keep_earlier", "update"],
        ),
    ],
    ids=[
        "updated_in_place",
        "no_report",
        "full_continues_as_a_regeneration",
        "full_then_the_report",
    ],
)
def test_the_decision_rule_for_an_index_update(
    capsys: pytest.CaptureFixture[str],
    retirable: tuple[BlockingItem, ...],
    report: LibraryReport,
    updated: int | None,
    kind: str,
    written: list[str],
) -> None:
    """When only plain indexes differ the run takes the backup, keeping any
    earlier copy, and updates them, with no report, as it retires
    nothing. A full volume rolls the update back and the run goes on as a
    regeneration under every rule of one, without a second backup (#2149)."""
    session = _Session(
        Inspection(retirable, (report,), False),
        plain_only=True,
        updated=updated,
    )
    outcome = regenerate_derived(
        _Store(session), retire_pending=False, configuration=_store_mode
    )
    assert outcome.kind == kind
    assert session.written == written
    event = (
        {"event": "derived_index_update", "outcome": "full"}
        if updated is None
        else {"event": "derived_index_update", "outcome": "updated", "tables": 2}
    )
    assert [json.loads(line) for line in capsys.readouterr().err.splitlines()] == [
        event,
        *(_REGENERATION_EVENTS if kind == "regenerated" else []),
    ]


@pytest.mark.parametrize("held", [False, True], ids=["none_held", "held"])
def test_an_index_update_replaces_no_restore_point(held: bool) -> None:
    """It deletes its own copy and keeps any earlier one (#2187)."""
    lines: list[str] = []
    status = cli.render(Outcome("indexes_updated", backup_held=held), lines.append)
    assert status == 0
    assert lines == [cli.INDEXES_UPDATED + "\n"]


def test_an_unwritten_answer_is_reported_and_the_run_goes_ahead(
    owner: OwnerStore,
) -> None:
    owner.decide("accept", GENRES, destination="genres")
    target = owner.case.target
    path = _closed(owner)
    status, lines, _ = _run(path)
    assert status == 0
    # A count of 0 is left out, and list 1 is a count (copy v2 section 7).
    assert lines == [
        f"{target['connection']}/{target['library']}",
        "  " + cli.UNWRITTEN.format(n=1),
        cli.UPPER_LIMITS,
        cli.REGENERATED_AS_LISTED,
    ]


def test_the_report_counts_every_written_answer_and_names_each_unwritten_one(
    owner: OwnerStore,
) -> None:
    """Each library's list 2 counts all of its written answers, and list 1
    holds the item key and destination of each one not yet written."""
    for destination, value in (
        ("genres", GENRES),
        ("title", {"kind": "text", "value": "A chosen title"}),
    ):
        owner.write(owner.decide("owner_entered", value, destination=destination))
    owner.decide(
        "owner_entered",
        {"kind": "list", "value": ["A Chosen Author"]},
        destination="authors",
    )
    target = owner.case.target
    status, lines, outcome = _run(_closed(owner))
    assert (status, outcome.kind) == (0, "regenerated"), lines
    (report,) = outcome.reports
    assert (report.connection, report.library, report.written, report.unwritten) == (
        target["connection"],
        target["library"],
        2,
        (WorkField(str(target["item"]), "authors"),),
    )


def test_the_audit_row_adds_up_every_librarys_lists(tmp_path: Path) -> None:
    """The audit row holds the count of every list (ADR-0108, step 6): over
    all the libraries the report names, not one of them."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    fields = tuple(WorkField(f"item-{n}", "genres") for n in range(3))
    reports = (
        LibraryReport(
            "home",
            "Audiobooks",
            unwritten=fields[:1],
            written=2,
            authored=fields[:1],
            covers=fields[:2],
            stopped=fields[:2],
            readback=1,
        ),
        LibraryReport(
            "home",
            "Books",
            unwritten=fields,
            written=5,
            authored=fields[:2],
            covers=fields[:1],
            stopped=fields,
            readback=3,
        ),
    )
    session = SQLiteRegenerationStore(path, lambda: 1_700_000_000).admit()
    try:
        session.back_up()
        session.regenerate(
            retire_pending=False, inspection=Inspection((), reports, False)
        )
    finally:
        session.close()
    counts = _counts(path)
    assert {
        name: counts[name]
        for name in (
            "answers_unwritten",
            "answers_written",
            "authored_unwritten",
            "covers_unwritten",
            "stopped_for_owner",
            "writes_kept_for_readback",
        )
    } == {
        "answers_unwritten": 4,
        "answers_written": 7,
        "authored_unwritten": 3,
        "covers_unwritten": 3,
        "stopped_for_owner": 5,
        "writes_kept_for_readback": 4,
    }


def test_a_stopped_write_is_reported_and_the_run_goes_ahead(
    owner: OwnerStore,
) -> None:
    """A write stopped for the owner no longer stops a run (#2162): the
    report lists it, the run goes ahead without the flag and revokes only
    its authority, so it leaves Activity's count; the plan stays as it was,
    and the answer stays the record's, still carried, with no event. The
    answer is not counted as kept: the next read asks it again."""
    decision = owner.decide("accept", GENRES, destination="genres")
    operation = owner.plan(decision, seed=False)
    stopped = owner.service.apply(operation.plan.plan_id)
    assert (stopped.state, stopped.failure) == ("stale", "target_changed")
    target = owner.case.target
    path = _closed(owner)
    status, lines, _ = _run(path)
    assert (status, lines) == (
        0,
        [
            f"{target['connection']}/{target['library']}",
            "  " + cli.STOPPED.format(n=1),
            f"    work {target['item']}, Genres",
            cli.UPPER_LIMITS,
            cli.REGENERATED_AS_LISTED,
        ],
    )
    assert opens(path)
    connection = sqlite3.connect(path)
    try:
        assert connection.execute(
            "SELECT state,json_extract(document,'$.failure') FROM field_effects"
        ).fetchall() == [("stale", "target_changed")]
        assert connection.execute(
            "SELECT current FROM field_effect_authorities WHERE decision_id=?",
            (decision.decision_id,),
        ).fetchall() == [(0,)]
        assert connection.execute(
            "SELECT answer_id,carry_eligible FROM owner_field_answers"
        ).fetchall() == [(decision.decision_id, 1)]
        assert connection.execute(
            "SELECT count(*) FROM owner_field_events"
        ).fetchone() == (0,)
        assert_record_recomputes(connection)
    finally:
        connection.close()


def test_the_output_names_no_title_author_path_or_value(
    owner: OwnerStore, capsys: pytest.CaptureFixture[str]
) -> None:
    owner.decide("accept", GENRES, destination="genres")
    path = _closed(owner)
    connection = sqlite3.connect(path)
    try:
        sentinels = {
            value
            for (value,) in connection.execute(
                "SELECT display_title FROM human_decisions"
            )
        } | {"Fantasy", str(path), str(path.parent)}
    finally:
        connection.close()
    _, lines, _ = _run(path)
    printed = "\n".join(lines) + capsys.readouterr().err
    assert sentinels and not [value for value in sentinels if value in printed]


def test_the_run_contacts_no_network(
    owner: OwnerStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner.write(owner.decide("accept", GENRES, destination="genres"))
    path = _closed(owner)

    def refused(*_arguments: object) -> None:
        raise AssertionError("regenerate-derived opened a network connection")

    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket.socket, "connect_ex", refused)
    monkeypatch.setattr(socket, "create_connection", refused)
    assert _run(path)[0] == 0


def test_the_report_renders_covers_and_authored_descriptions() -> None:
    lines: list[str] = []
    report = regeneration.LibraryReport(
        "home",
        "Books",
        authored=(regeneration.WorkField("item-2", "description"),),
        authored_earlier=(
            regeneration.WorkField("item-6", "description"),
            regeneration.WorkField("item-7", "description"),
        ),
        covers=(
            regeneration.WorkField("item-3", "cover"),
            regeneration.WorkField("item-5", "cover"),
        ),
        covers_asked=(regeneration.WorkField("item-4", "cover"),),
    )
    assert not report.empty
    cli.render(Outcome("report", reports=(report,), backup_held=True), lines.append)
    # No waiting item, so no gate heading. A cover choice not yet written is
    # kept if its picture is offered again (C1); a put-back or larger-copy
    # choice is listed apart, as asked again (C4).
    assert [line.rstrip("\n") for line in lines] == [
        "home/Books",
        "  " + cli.AUTHORED.format(n=1),
        "    work item-2, Description",
        "  " + cli.AUTHORED_EARLIER.format(n=2),
        "    work item-6, Description",
        "    work item-7, Description",
        "  " + cli.COVERS.format(n=2),
        "    work item-3, Cover",
        "    work item-5, Cover",
        "  " + cli.COVERS_ASKED.format(n=1),
        "    work item-4, Cover",
        cli.UPPER_LIMITS,
        cli.REPLACES,
        cli.GO_AHEAD,
    ]


def test_a_run_that_went_ahead_prints_the_report_done() -> None:
    """After the run the report says what was done: the earlier restore
    point was replaced, and the result says the answers are kept as listed
    (copy F2-done, OK2). List 1 counts every unwritten answer."""
    report = regeneration.LibraryReport(
        "home",
        "Books",
        unwritten=(
            regeneration.WorkField("item-1", "title"),
            regeneration.WorkField("item-2", "series"),
        ),
    )
    lines: list[str] = []
    status = cli.render(
        Outcome("regenerated", reports=(report,), backup_held=True), lines.append
    )
    assert (status, [line.rstrip("\n") for line in lines]) == (
        0,
        [
            "home/Books",
            "  " + cli.UNWRITTEN.format(n=2),
            cli.UPPER_LIMITS,
            cli.REPLACED,
            cli.REGENERATED_AS_LISTED,
        ],
    )


def test_a_run_with_no_report_says_every_answer_is_kept() -> None:
    """OK1 only when no report was printed: a library with nothing to list
    prints nothing, and the replaced restore point is still said."""
    lines: list[str] = []
    cli.render(
        Outcome(
            "regenerated",
            reports=(regeneration.LibraryReport("home", "Books"),),
            backup_held=True,
        ),
        lines.append,
    )
    assert lines == [cli.REPLACED + "\n", cli.REGENERATED + "\n"]


# --- After a regeneration ------------------------------------------------------------


def test_retry_refuses_and_the_store_reopens_after_a_regeneration(
    tmp_path: Path,
) -> None:
    from tests.unit.test_metadata_policy_activation import _partly_failed_activation

    repository, _, _, _, _, failed, _ = _partly_failed_activation(
        tmp_path / "partly.sqlite", "provider"
    )
    repository.close()
    path = tmp_path / "partly.sqlite"
    _another_build(path)
    status, lines, outcome = _run(path, retire_pending=True)
    assert status == 0, lines
    reopened = open_repository(path, create=False)
    try:
        with pytest.raises(PolicyContentionError) as refused:
            reopened.retry_metadata_policy_transition(failed.transition_id, 30)
        assert refused.value.condition == "stale"
    finally:
        reopened.close()
    assert opens(path)


def test_a_policy_change_still_checking_settles_with_the_flag(tmp_path: Path) -> None:
    """A policy activation's transition still processing, made by the real
    activation, refuses without the flag; with it the transition settles from
    its header, every unfinished work counted failed, and the store opens."""
    from mechanical_librarian.domain.metadata_policy import (
        MetadataPolicyProfile,
        resolve_policy,
    )
    from tests.unit.test_metadata_policy_activation import (
        _current_case_with_completed_work,
        _draft,
    )

    path = tmp_path / "policy.sqlite"
    repository, report, _, _ = _current_case_with_completed_work(path)
    try:
        draft = _draft()
        repository.create_metadata_policy_draft(draft.canonical_json)
        resolved = resolve_policy(draft, report.target.library)
        transition = repository.activate_metadata_policy(
            draft.policy_id,
            MetadataPolicyProfile.builtin().policy_id,
            ((report.target.library, resolved.resolved_id, resolved.canonical_json),),
            30,
            expected_active_generation=1,
        )
        assert transition is not None
        assert (transition.state, transition.completed, transition.total) == (
            "processing",
            0,
            1,
        )
    finally:
        repository.close()
    _another_build(path)
    _, lines, outcome = _refuses_unchanged(path)
    assert [item.reason for item in outcome.items] == [Reason.POLICY]
    assert lines == [
        cli.STILL_WAITING,
        f"{cli.REASONS[Reason.POLICY]} {cli.READ_ACTIVITY}",
        cli.GO_AHEAD,
    ]
    status, lines, _ = _run(path, retire_pending=True)
    assert (status, lines) == (0, [cli.REGENERATED])
    reopened = open_repository(path, create=False)
    try:
        settled = reopened.metadata_policy_transition()
        assert settled is not None
        assert (
            settled.transition_id,
            settled.state,
            settled.completed,
            settled.failed,
            settled.total,
        ) == (transition.transition_id, "completed_with_failures", 0, 1, 1)
    finally:
        reopened.close()
    assert _counts(path)["policy_transitions_settled"] == 1


def test_the_sweep_keeps_every_file_while_the_restore_point_is_kept(
    owner: OwnerStore,
) -> None:
    """After a regeneration the artifact sweep keeps every file its copy's
    list names while `regeneration-backup` holds the copy, removes an
    unreferenced file written since, and removes the listed one once the
    owner deletes the folder (#2187)."""
    import shutil

    from mechanical_librarian.adapters.persistence.cover_artifacts import (
        CoverArtifactStore,
    )

    owner.decide("accept", GENRES, destination="genres")
    path = _closed(owner)
    artifacts = path.parent / "artifacts"
    artifacts.mkdir(mode=0o700, exist_ok=True)
    stray = artifacts / ("e" * 64)
    stray.write_bytes(b"left by an earlier epoch")
    stray.chmod(0o600)
    assert _run(path)[0] == 0
    backup = path.parent / "regeneration-backup"
    assert sorted(os.listdir(backup)) == ["epoch-0.files", "epoch-0.sqlite3"]
    store = CoverArtifactStore(artifacts)
    late = artifacts / ("d" * 64)
    late.write_bytes(b"written after the copy was taken")
    late.chmod(0o600)

    def sweep() -> None:
        repository = open_repository(path, create=False)
        try:
            store.recover_unreferenced(repository.artifact_is_referenced)
        finally:
            repository.close()

    sweep()
    assert stray.exists()
    assert not late.exists()
    shutil.rmtree(backup)
    sweep()
    assert not stray.exists()


def test_the_next_start_asks_every_configured_library_to_scan(tmp_path: Path) -> None:
    path = _fresh(tmp_path / "data")
    libraries = (("home", "Books", "library-books"), ("home", "Talks", "library-talks"))
    repository = open_repository(path, create=False)
    try:
        for connection, library, library_id in libraries:
            repository.request_review_scan(connection, library, library_id, "a" * 64, 5)
    finally:
        repository.close()
    _another_build(path)

    def requested() -> list[tuple[str, str]]:
        calls: list[tuple[str, str]] = []
        repository = open_repository(path, create=False)
        try:
            pipeline = SimpleNamespace(
                recovery_required=False,
                libraries=libraries,
                status=lambda: repository.review_pipeline_status(
                    tuple(sorted((name, shelf) for name, shelf, _ in libraries))
                ),
                request=lambda connection, library, **_: calls.append(
                    (connection, library)
                ),
            )
            ReviewPreparationSupervisor(
                pipeline,  # type: ignore[arg-type]  # reason: only the members scheduling reads are present.
                polling_interval_seconds=60,
                clock=lambda: 10,
            )._schedule_due()
        finally:
            repository.close()
        return calls

    rewrite(path, f"UPDATE ledger_meta SET derived_version={schema.DERIVED_VERSION}")
    assert requested() == []  # each library's scan is still queued
    _another_build(path)
    assert _run(path)[0] == 0
    assert requested() == [("home", "Books"), ("home", "Talks")]


# --- The ledger-only admission's one relaxation (contract Amendment 2) ---------------


@pytest.mark.parametrize("kind", ["planned", "verified"], ids=["live", "terminal"])
def test_only_a_live_companion_plan_needs_the_offline_admission(
    audiobook_pair: Any,  # noqa: F811
    tmp_path: Path,
    kind: str,
) -> None:
    """A live title plan with its subtitle companion needs its two automatic
    decisions, which are derived: with them gone, ordinary open refuses it and
    the offline admission admits it, and the command closes the plan with
    its companion and goes ahead (#2162). A terminal plan needs no
    relaxation (negative control)."""
    operation = audiobook_pair.plan()
    if kind == "verified":
        assert audiobook_pair.service.apply(operation.plan.plan_id).state == "verified"
    path = copied_store(audiobook_pair.repo, tmp_path / "copy")
    stripped = tmp_path / "stripped"
    stripped.mkdir(mode=0o700)
    (stripped / "application.sqlite3").write_bytes(path.read_bytes())
    strip_derived_rows(stripped / "application.sqlite3")
    assert opens(stripped / "application.sqlite3") is (kind == "verified")
    connection = sqlite3.connect(stripped / "application.sqlite3")
    try:
        schema._register_casefold(connection)
        connection.create_function("ml_cover_consideration_current", 2, lambda *_: 0)
        schema._validate_schema_contents(connection, offline=True)
        if kind == "planned":
            with pytest.raises(MetadataReportError):
                schema._validate_schema_contents(connection)
    finally:
        connection.close()
    path.chmod(0o600)  # as the server's own file is
    _another_build(path)
    status, lines, outcome = _run(path)
    if kind == "planned":
        assert (status, outcome.kind) == (0, "regenerated"), lines
        assert opens(path)
    else:
        assert (status, lines[-1]) == (0, cli.REGENERATED)


# --- Owner cover pointers ------------------------------------------------------------


def test_an_unwritten_cover_choice_no_longer_needs_the_flag_and_its_pointer_stays(
    tmp_path: Path,
) -> None:
    """Since #2154 the run keeps every owner cover pointer: an unwritten
    choice is listed (C1) and the run goes ahead without the flag, its
    question checked at the first complete comparison afterwards."""
    from tests.support.cover_taste import record_owner_cover_decisions

    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    path = root / "application.sqlite3"
    repository = open_repository(path)
    try:
        record_owner_cover_decisions(root, repository, 2)
    finally:
        repository.close()
    _another_build(path)

    def pointers() -> list[tuple[object, ...]]:
        with closing(sqlite3.connect(path)) as connection:
            return connection.execute(
                "SELECT * FROM owner_cover_pointers ORDER BY item_id"
            ).fetchall()

    before = pointers()
    assert [row[2] for row in before] == ["item-0", "item-1"]
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    start = lines.index("  " + cli.COVERS.format(n=2))
    assert lines[start : start + 3] == [
        "  " + cli.COVERS.format(n=2),
        *(f"    work {row[2]}, Cover" for row in before),
    ]
    assert opens(path)
    assert pointers() == before
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute(
            "SELECT count(*) FROM owner_cover_selections"
        ).fetchone() == (2,)
        (counts,) = connection.execute(
            "SELECT counts_document FROM derived_regenerations"
        ).fetchone()
    assert json.loads(counts)["cover_pointers_deleted"] == 0
    assert json.loads(counts)["cover_pointers_repointed"] == 0
    assert json.loads(counts)["covers_unwritten"] == 2


def test_the_ledger_references_the_owners_covers() -> None:
    """On rows put straight in, the sweep's ledger references: a pointer's
    selection, a cover answer the record holds and each work's latest written
    selection are kept by original and preview, and a waiting cover plan by
    its desired original; an earlier written selection a later one replaced,
    an unwritten one nothing names and a closed plan's value are not."""
    from mechanical_librarian.adapters.persistence import reports

    connection = sqlite3.connect(":memory:")
    schema._register_casefold(connection)
    schema._create_schema(connection)
    for (name,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger'"
    ).fetchall():
        connection.execute(f'DROP TRIGGER "{name}"')
    connection.execute("PRAGMA foreign_keys=OFF")
    ordinal = iter(range(1, 100))

    def choice(item: str, tag: str, *, written: bool = False) -> str:
        decision = "human_decision_" + tag * 64
        selection = "cover_selection_" + tag * 64
        connection.execute(
            "INSERT INTO human_decisions(ordinal,decision_id,review_case_id,proposal_id,"
            "target_fingerprint,destination,actor,outcome,selected_value_document,"
            "idempotency_digest,request_digest,occurred_at,document,connection_name,"
            "library_name,item_id,target_field_document) VALUES(?,?,?,?,?,'cover',"
            "'owner','accept','null',?,?,1,'{}','home','Books',?,'null')",
            (
                next(ordinal),
                decision,
                "review_case_" + "0" * 64,
                "review_proposal_" + "0" * 64,
                "0" * 64,
                tag * 64,
                "0" * 64,
                item,
            ),
        )
        connection.execute(
            "INSERT INTO owner_cover_selections(selection_id,connection_name,"
            "library_name,item_id,decision_id,consideration_id,occurred_at,document,"
            "cover_took_over) VALUES(?,'home','Books',?,?,?,1,?,0)",
            (
                selection,
                item,
                decision,
                "cover_consideration_" + "0" * 64,
                json.dumps(
                    {
                        "schema_version": COVER_SELECTION_AUTHORITY_SCHEMA,
                        "candidate_artifact_id": "cover_" + tag * 64,
                        "original_sha256": tag * 64,
                        "preview_sha256": tag * 63 + "f",
                    }
                ),
            ),
        )
        if written:
            connection.execute(
                "INSERT INTO field_effect_no_changes(decision_id,review_case_id,"
                "report_id,connection_name,library_name,work_id,destination,"
                "target_fingerprint,target_version,origin,occurred_at,event_id) "
                "VALUES(?,?,?,'home','Books',?,'cover','0','0','human',1,?)",
                (decision, "review_case_" + "0" * 64, "report_" + "0" * 64, item, tag),
            )
        return selection

    connection.execute(
        "INSERT INTO owner_cover_pointers VALUES('home','Books','pointed',?)",
        (choice("pointed", "1"),),
    )
    connection.execute(
        "INSERT INTO owner_field_answers(connection_name,library_name,item_id,"
        "destination,source,answer_id,ordinal,outcome,value_document,recorded_at,"
        "review_case_id,episode,carry_eligible,cover_selection_id) VALUES('home',"
        "'Books','answered','cover','human',?,50,'accept','null',1,?,0,1,?)",
        (
            "human_decision_" + "2" * 64,
            "review_case_" + "0" * 64,
            choice("answered", "2"),
        ),
    )
    choice("written", "3", written=True)
    choice("written", "4", written=True)
    choice("unnamed", "5")
    for state, tag in (("planned", "6"), ("superseded", "7")):
        connection.execute(
            "INSERT INTO field_effects(plan_id,decision_id,connection_name,"
            "library_name,work_id,destination,state,attempt,updated_at,document) "
            "VALUES(?,?,'home','Books','planned','cover',?,0,1,?)",
            (
                "effect_plan_" + tag * 64,
                "automatic_decision_" + tag * 64,
                state,
                json.dumps({"plan": {"desired_value": "cover_" + tag * 64}}),
            ),
        )

    def referenced(digest: str) -> bool:
        return (
            connection.execute(
                reports._LEDGER_COVER_REFERENCE_SQL,
                {"artifact": "cover_" + digest, "digest": digest},
            ).fetchone()
            is not None
        )

    for tag in "124":
        assert referenced(tag * 64) and referenced(tag * 63 + "f"), tag
    assert referenced("6" * 64)
    for tag in "357":
        assert not referenced(tag * 64) and not referenced(tag * 63 + "f"), tag


@pytest.mark.parametrize("earlier", [False, True], ids=["chosen", "chosen_earlier"])
def test_an_unwritten_authored_description_no_longer_needs_the_flag(
    tmp_path: Path, earlier: bool
) -> None:
    """An unwritten chosen description is listed and kept, and the run goes
    ahead without the flag (#2153). One chosen before ledger format 3, with
    no question, as the earlier producer left it, is listed apart: it is
    asked again."""
    from tests.support.description_advice import _prepared

    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    repository, store, binding, candidate, _ = _prepared(root)
    try:
        store.admit(candidate.candidate_id, binding, "human", "a" * 64, 11)
        (item,) = repository._connection.execute(
            "SELECT item_id FROM owner_field_answers WHERE source='authored_description'"
        ).fetchone()
    finally:
        repository.close()
    path = root / "reports.sqlite"
    path.chmod(0o600)
    if earlier:
        assert rewrite(path, "DELETE FROM owner_authored_description_questions") == 1
        assert (
            rewrite(
                path,
                "UPDATE owner_field_answers SET offer_digest=NULL,"
                "seen_target_digest=NULL WHERE source='authored_description'",
            )
            == 1
        )
    _another_build(path)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert lines[1:3] == [
        "  " + (cli.AUTHORED_EARLIER if earlier else cli.AUTHORED).format(n=1),
        f"    work {item}, Description",
    ]
    assert opens(path)


def test_an_answer_is_written_by_its_companion_write_or_its_own_rows() -> None:
    """The shared written condition, on rows put straight in: a subtitle a
    title plan wrote as its companion, and an authored description with no
    `human_decisions` row, read as written; an answer with neither does not."""
    connection = sqlite3.connect(":memory:")
    schema._register_casefold(connection)
    schema._create_schema(connection)
    connection.execute("PRAGMA foreign_keys=OFF")
    subtitle, authored, unwritten = (
        "human_decision_" + tag * 64 for tag in ("a", "b", "c")
    )
    connection.execute(
        "INSERT INTO field_effects(plan_id,decision_id,connection_name,library_name,"
        "work_id,destination,state,attempt,updated_at,document) "
        "VALUES(?,?,'home','Books','item-1','title','verified',1,1,?)",
        (
            "effect_plan_" + "0" * 64,
            "human_decision_" + "d" * 64,
            json.dumps(
                {
                    "plan": {
                        "subtitle_companion": {"authority": {"decision_id": subtitle}}
                    }
                }
            ),
        ),
    )
    connection.execute(
        "INSERT INTO field_effect_no_changes(decision_id,review_case_id,report_id,"
        "connection_name,library_name,work_id,destination,target_fingerprint,"
        "target_version,origin,occurred_at,event_id) VALUES(?,?,?,'home','Books',"
        "'item-2','description','0','0','human',1,'event')",
        (authored, "review_case_" + "0" * 64, "report_" + "0" * 64),
    )
    for ordinal, decision in enumerate((subtitle, unwritten), start=1):
        connection.execute(
            "INSERT INTO human_decisions(ordinal,decision_id,review_case_id,proposal_id,"
            "target_fingerprint,destination,actor,outcome,selected_value_document,"
            "idempotency_digest,request_digest,occurred_at,document,connection_name,"
            "library_name,item_id,target_field_document) VALUES(?,?,?,?,?,'subtitle',"
            "'owner','accept','null',?,?,1,'{}','home','Books','item-1','null')",
            (
                ordinal,
                decision,
                "review_case_" + "0" * 64,
                "review_proposal_" + "0" * 64,
                "0" * 64,
                str(ordinal) * 64,
                "0" * 64,
            ),
        )
    connection.execute(
        "INSERT INTO owner_authored_descriptions(decision_id,review_case_id,"
        "candidate_id,idempotency_digest,document,connection_name,library_name,"
        "item_id,candidate_document,ordinal,episode) VALUES(?,?,?,?,'{}','home',"
        "'Books','item-2','{}',3,0)",
        (
            authored,
            "review_case_" + "0" * 64,
            "description_candidate_" + "0" * 64,
            "9" * 64,
        ),
    )
    written = [
        connection.execute(
            f"SELECT {answer_written_sql(':a')}", {"a": answer}
        ).fetchone()[0]
        for answer in (subtitle, authored, unwritten)
    ]
    assert written == [1, 1, 0]


@pytest.mark.parametrize("stored", [3, _FORMAT], ids=["format_3", "this_format"])
def test_a_carried_description_is_written_by_the_write_of_the_one_it_carries(
    stored: int,
) -> None:
    """From ledger format 3 on, a description's question row names the one it
    was carried from (#2153), so the report reads it as written once any of
    its chain is. On rows put straight in."""
    connection = sqlite3.connect(":memory:")
    schema._register_casefold(connection)
    schema._create_schema(connection)
    for (name,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger'"
    ).fetchall():
        connection.execute(f'DROP TRIGGER "{name}"')
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("UPDATE ledger_meta SET ledger_format_version=?", (stored,))
    chosen, carried = ("human_decision_" + tag * 64 for tag in ("a", "b"))
    case, report = "review_case_" + "0" * 64, "report_" + "0" * 64
    for ordinal, (decision, carried_from) in enumerate(
        ((chosen, None), (carried, chosen)), start=1
    ):
        connection.execute(
            "INSERT INTO owner_authored_descriptions(decision_id,review_case_id,"
            "candidate_id,idempotency_digest,document,connection_name,library_name,"
            "item_id,candidate_document,ordinal,episode) VALUES(?,?,?,?,'{}','home',"
            "'Books','item-1','{}',?,0)",
            (
                decision,
                case,
                "description_candidate_" + "0" * 64,
                str(ordinal) * 64,
                ordinal,
            ),
        )
        connection.execute(
            "INSERT INTO owner_authored_description_questions(decision_id,"
            "offer_digest,seen_target_digest,carried_from) VALUES(?,?,?,?)",
            (decision, "0" * 64, "0" * 64, carried_from),
        )
    connection.execute(
        "INSERT INTO field_effect_no_changes(decision_id,review_case_id,report_id,"
        "connection_name,library_name,work_id,destination,target_fingerprint,"
        "target_version,origin,occurred_at,event_id) VALUES(?,?,?,'home','Books',"
        "'item-1','description','0','0','human',1,'event')",
        (chosen, case, report),
    )
    connection.execute(
        "INSERT INTO owner_field_answers(connection_name,library_name,item_id,"
        "destination,source,answer_id,ordinal,outcome,value_document,recorded_at,"
        "review_case_id,episode,carry_eligible,offer_digest,seen_target_digest) "
        "VALUES('home','Books','item-1','description','authored_description',?,2,"
        "'authored','null',1,?,0,1,?,?)",
        (carried, case, "0" * 64, "0" * 64),
    )
    ((*_key, written, _kept, _halves),) = connection.execute(
        regeneration._record_sql(regeneration._ledger_owners(connection))
    ).fetchall()
    assert written == 1


def _bare_ledger() -> sqlite3.Connection:
    """This build's tables with nothing that refuses a row put straight in."""
    connection = sqlite3.connect(":memory:")
    schema._register_casefold(connection)
    schema._create_schema(connection)
    for (name,) in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger'"
    ).fetchall():
        connection.execute(f'DROP TRIGGER "{name}"')
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("PRAGMA ignore_check_constraints=ON")
    return connection


def _put(connection: sqlite3.Connection, table: str, **values: object) -> None:
    """One row; a required column no value names takes a number no other has."""
    (used,) = connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
    for _, name, kind, required, default, _ in connection.execute(
        f"PRAGMA table_info({table})"
    ).fetchall():
        if required and default is None and name not in values:
            values[name] = used + 1 if kind == "INTEGER" else str(used + 1)
    connection.execute(
        f"INSERT INTO {table}({','.join(values)}) "
        f"VALUES({','.join('?' * len(values))})",
        tuple(values.values()),
    )


@pytest.mark.parametrize(
    "owners",
    [ANSWER_OWNERS_SQL, EARLIER_ANSWER_OWNERS_SQL],
    ids=["this_format", "before_format_3"],
)
def test_both_forms_of_the_written_condition_agree(owners: str) -> None:
    """Asked of every answer or of one, the condition is the same (#2853):
    over generated ledgers of owner decisions and authored descriptions,
    carried or not, from a root that is there, missing, itself carried or of
    the other kind, with plans, companions and no-change rows for any."""
    seen: set[tuple[str, bool]] = set()
    with closing(_bare_ledger()) as connection:
        for seed in range(150):
            connection.execute("BEGIN")
            chance = random.Random(seed)
            carried = chance.choice((0.0, 0.5, 0.9))
            decisions = [f"decision-{n}" for n in range(chance.randint(1, 8))]
            authored = [f"authored-{n}" for n in range(chance.randint(0, 4))]
            ids = [*decisions, *authored, "missing"]
            root: dict[str, str | None] = {}
            written: set[str] = set()
            for decision in decisions:
                root[decision] = (
                    chance.choice(ids) if chance.random() < carried else None
                )
                _put(
                    connection,
                    "human_decisions",
                    decision_id=decision,
                    carried_from=root[decision],
                )
            for decision in authored:
                _put(connection, "owner_authored_descriptions", decision_id=decision)
                root[decision] = None
                if chance.random() < 0.7:
                    source = chance.choice(ids) if chance.random() < carried else None
                    _put(
                        connection,
                        "owner_authored_description_questions",
                        decision_id=decision,
                        carried_from=source,
                    )
                    if owners == ANSWER_OWNERS_SQL:
                        root[decision] = source
            for number in range(chance.randint(0, 5)):
                state = chance.choice(("verified", "verified", "stale", "planned"))
                planned, companion = chance.choice(ids), chance.choice((None, *ids))
                _put(
                    connection,
                    "field_effects",
                    plan_id=f"plan-{number}",
                    decision_id=planned,
                    state=state,
                    document=json.dumps(
                        {
                            "plan": {
                                "subtitle_companion": companion
                                and {"authority": {"decision_id": companion}}
                            }
                        }
                    ),
                )
                if state == "verified":
                    written |= {planned, companion or planned}
            for decision in chance.sample(ids, chance.randint(0, 2)):
                _put(connection, "field_effect_no_changes", decision_id=decision)
                written.add(decision)
            rows = connection.execute(
                "SELECT asked.decision_id,"
                + answer_written_sql("asked.decision_id", owners)
                + ","
                + every_answer_written_sql("asked.decision_id", owners)
                + f" FROM (SELECT decision_id FROM {owners} "
                "UNION ALL SELECT 'missing') asked"
            ).fetchall()
            connection.rollback()
            assert len(rows) == len(ids)
            for decision, one, every in rows:
                chain = root.get(decision) or decision
                expected = decision in root and any(
                    row in written and chain in (row, root[row]) for row in root
                )
                assert (one, every) == (expected, expected), (seed, decision)
                source = root.get(decision)
                seen.add(
                    (
                        "missing"
                        if decision not in root
                        else "own"
                        if source is None
                        else "carried",
                        bool(expected),
                    )
                )
    assert seen == {
        ("missing", False),
        ("own", False),
        ("own", True),
        ("carried", False),
        ("carried", True),
    }


def _reads_per_answer(connection: sqlite3.Connection, sql: str) -> list[str]:
    """The plan's whole reads of the owner's answers, but for those of a list
    SQLite makes once and keeps."""
    steps = {0: (0, "")}
    found = []
    for step, parent, _, detail in connection.execute(
        "EXPLAIN QUERY PLAN " + sql
    ).fetchall():
        steps[step] = (parent, detail)
        above = []
        while parent:
            parent, name = steps[parent]
            above.append(name)
        # The `answer` rows are what the statement reads once, from the top.
        if (
            detail.startswith("SCAN ")
            and detail != "SCAN answer"
            and not any(name.startswith("LIST SUBQUERY") for name in above)
        ):
            found.append(detail)
    return found


def test_the_report_does_not_read_every_decision_for_each_answer() -> None:
    """No index finds the rows carried from a root, so the one-answer form
    reads every owner decision for each answer; the report's statement lists
    the written ones once (#2853)."""
    with closing(_bare_ledger()) as connection:
        one_at_a_time = _reads_per_answer(
            connection,
            "SELECT "
            + answer_written_sql("answer.answer_id")
            + " FROM owner_field_answers answer",
        )
        assert "SCAN human_decisions" in one_at_a_time
        assert (
            _reads_per_answer(connection, regeneration._record_sql(ANSWER_OWNERS_SQL))
            == []
        )


@pytest.mark.parametrize(
    "owners",
    [ANSWER_OWNERS_SQL, EARLIER_ANSWER_OWNERS_SQL],
    ids=["this_format", "before_format_3"],
)
def test_the_reports_work_grows_with_the_answers_not_their_square(owners: str) -> None:
    """Four times the answers, half of them carried and written through their
    root, take about four times SQLite's work, not sixteen (#2853)."""
    work = []
    for answers in (100, 400):
        with closing(_bare_ledger()) as connection:
            for number in range(answers):
                _put(
                    connection,
                    "human_decisions",
                    decision_id=f"decision-{number}",
                    carried_from=f"decision-{number - 1}" if number % 2 else None,
                )
                _put(
                    connection,
                    "owner_field_answers",
                    item_id=f"item-{number}",
                    answer_id=f"decision-{number}",
                    outcome="accept",
                )
                if number % 4 == 1:
                    _put(
                        connection,
                        "field_effect_no_changes",
                        decision_id=f"decision-{number}",
                    )
            ticks = [0]

            def tick(ticks: list[int] = ticks) -> int:
                ticks[0] += 1
                return 0

            connection.set_progress_handler(tick, 100)
            rows = connection.execute(regeneration._record_sql(owners)).fetchall()
            assert sum(row[5] for row in rows) == answers // 2
            work.append(ticks[0])
    assert work[1] < 6 * work[0], work


def _cache_size(connection: sqlite3.Connection) -> int:
    return int(connection.execute("PRAGMA cache_size").fetchone()[0])


def test_only_the_commands_connection_holds_the_larger_page_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run reads whole tables again and again, so its own connection keeps
    64 MiB of pages; nothing of that reaches the copy it tries the change on,
    the restore point it compares, the server's connections, open beside it in
    the same process or opened after it, nor the file (#2853)."""
    path = _fresh(tmp_path / "data")
    server = _fresh(tmp_path / "server")
    _another_build(path)
    with closing(sqlite3.connect(":memory:")) as plain:
        default = _cache_size(plain)
    assert default != -64 * 1024
    root = open_repository(server, create=False)
    session = SQLiteRegenerationStore(path, lambda: 1_700_000_000).admit()
    try:
        assert _cache_size(session._connection) == -64 * 1024
        dependent = open_repository(server, create=False, authority=root.authority)
        try:
            assert _cache_size(root._connection) == default
            assert _cache_size(dependent._connection) == default
        finally:
            dependent.close()
    finally:
        session.close()
        root.close()
    digest = regeneration._table_digest
    compared: set[int] = set()

    def table_digest(connection: sqlite3.Connection, *table: Any) -> str:
        compared.add(_cache_size(connection))
        return digest(connection, *table)

    monkeypatch.setattr(regeneration, "_table_digest", table_digest)
    validate = regeneration._validate_schema_contents
    tried: list[int] = []

    def validated(connection: sqlite3.Connection, *more: Any, **named: Any) -> None:
        tried.append(_cache_size(connection))
        validate(connection, *more, **named)

    monkeypatch.setattr(regeneration, "_validate_schema_contents", validated)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert compared == {-64 * 1024, default}
    # The one whole check of the run is of the copy the change is tried on.
    assert tried == [default]
    root = open_repository(path, create=False)
    try:
        dependent = open_repository(path, create=False, authority=root.authority)
        try:
            assert _cache_size(root._connection) == default
            assert _cache_size(dependent._connection) == default
        finally:
            dependent.close()
    finally:
        root.close()
    for file in (path, path.parent / "regeneration-backup" / "epoch-0.sqlite3"):
        with closing(sqlite3.connect(f"file:{file}?mode=ro", uri=True)) as reader:
            assert _cache_size(reader) == default


# --- The list beside each copy (#2187) ---------------------------------------


def test_a_run_admits_a_folder_of_copies_and_their_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lists are the command's own files: a folder of earlier copies, their
    lists and an orphan list is admitted, and the earlier ones go once the
    run is saved, each list before the copies."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    directory = path.parent / "regeneration-backup"
    directory.mkdir(mode=0o700)
    for name in ("epoch-5.sqlite3", "epoch-5.files", "epoch-3.files"):
        (directory / name).write_bytes(b"earlier")
        (directory / name).chmod(0o600)
    real_unlink = os.unlink
    removed: list[str] = []

    def unlink(name: Any, *arguments: Any, **keywords: Any) -> None:
        removed.append(str(name))
        real_unlink(name, *arguments, **keywords)

    monkeypatch.setattr(regeneration.os, "unlink", unlink)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert sorted(os.listdir(directory)) == ["epoch-0.files", "epoch-0.sqlite3"]
    earlier = [name for name in removed if name.startswith(("epoch-3", "epoch-5"))]
    assert sorted(earlier[:2]) == ["epoch-3.files", "epoch-5.files"]
    assert earlier[2:] == ["epoch-5.sqlite3"]


def test_the_list_names_the_cover_files_present_when_the_copy_was_taken(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every cover file present, and of the retained originals present only
    those the copy can still put back: one it has released would only be
    removed again on a restore, and naming it would hold it through every
    later copy (#1418)."""
    path = _fresh(tmp_path / "data")
    in_use: list[object] = []

    def retained_in_use(connection: sqlite3.Connection) -> frozenset[str]:
        in_use.append(connection)
        return frozenset({"d" * 64, "0" * 64})

    monkeypatch.setattr(regeneration, "retained_covers_in_use", retained_in_use)
    _another_build(path)
    artifacts = path.parent / "artifacts"
    artifacts.mkdir(mode=0o700, exist_ok=True)
    retained = path.parent / "private" / "retained-covers"
    retained.mkdir(mode=0o700, parents=True, exist_ok=True)
    for folder, name in (
        (artifacts, "b" * 64),
        (artifacts, "a" * 64),
        (artifacts, "A" * 64),
        (artifacts, "a" * 63),
        (artifacts, "c" * 64 + ".partial"),
        (retained, "d" * 64 + ".retained"),
        # Present but released: the database no longer needs it.
        (retained, "c" * 64 + ".retained"),
        (retained, "e" * 64),
        (retained, "f" * 63 + ".retained"),
    ):
        (folder / name).write_bytes(b"cover")
    # Neither a folder nor a link is a cover file.
    (artifacts / ("9" * 64)).mkdir()
    (artifacts / ("8" * 64)).symlink_to(artifacts / ("a" * 64))
    assert _run(path)[0] == 0
    # Asked of the database the copy was taken from, once.
    assert len(in_use) == 1
    listed = path.parent / "regeneration-backup" / "epoch-0.files"
    assert listed.stat().st_mode & 0o777 == 0o600
    assert json.loads(listed.read_bytes()) == {
        "artifacts": ["a" * 64, "b" * 64],
        "format": "restore-point-files-v1",
        # In use but absent from the folder is not listed either.
        "retained": ["d" * 64],
        # The store's clock when the copy was taken.
        "taken_at": 1_700_000_000,
    }
    # Canonical: sorted keys and no spaces.
    assert (
        listed.read_bytes()
        == json.dumps(
            json.loads(listed.read_bytes()), sort_keys=True, separators=(",", ":")
        ).encode()
    )


def test_a_database_that_cannot_say_what_it_uses_leaves_a_copy_that_keeps_every_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any doubt about which originals are in use writes no list, so the
    copy keeps every file (#1418)."""
    path = _fresh(tmp_path / "data")
    _another_build(path)

    def unreadable(connection: sqlite3.Connection) -> frozenset[str]:
        raise OSError("retained covers unreadable")

    monkeypatch.setattr(regeneration, "retained_covers_in_use", unreadable)
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert os.listdir(path.parent / "regeneration-backup") == ["epoch-0.sqlite3"]


def test_absent_cover_folders_are_empty_lists(tmp_path: Path) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    for name in ("artifacts", "private"):
        if (path.parent / name).exists():
            import shutil

            shutil.rmtree(path.parent / name)
    assert _run(path)[0] == 0
    listed = path.parent / "regeneration-backup" / "epoch-0.files"
    document = json.loads(listed.read_bytes())
    assert (document["artifacts"], document["retained"]) == ([], [])


def test_a_listing_failure_leaves_a_copy_that_keeps_every_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _fresh(tmp_path / "data")
    _another_build(path)
    monkeypatch.setattr(
        regeneration,
        "restore_point_list",
        _fails_with(OSError(errno.EACCES, "unreadable")),
    )
    status, lines, outcome = _run(path)
    assert (status, outcome.kind) == (0, "regenerated"), lines
    assert os.listdir(path.parent / "regeneration-backup") == ["epoch-0.sqlite3"]
    assert _no_scratch_left(path)
    assert opens(path)


def test_a_replaced_copys_list_never_stands_beside_a_new_copy_without_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the new copy's list cannot be written, the replaced copy's is
    gone too: it names too few files, and a copy without a list keeps every
    file (#2187)."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    held = _held_after_a_stopped_run(path, monkeypatch)
    monkeypatch.setattr(
        regeneration,
        "restore_point_list",
        _fails_with(OSError(errno.EACCES, "unreadable")),
    )
    assert _run(path)[0] == 0
    assert os.listdir(held.parent) == [held.name]


def test_a_list_written_in_parts_is_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The system may take only part of a write; the rest follows, once."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    (path.parent / "artifacts").mkdir(mode=0o700, exist_ok=True)
    (path.parent / "artifacts" / ("a" * 64)).write_bytes(b"cover")
    real_write = os.write
    sizes: list[int] = []

    def write(descriptor: int, data: bytes) -> int:
        assert len(sizes) < 2, "the list was written again"
        part = data if sizes else data[: len(data) // 2]
        sizes.append(real_write(descriptor, part))
        return sizes[-1]

    monkeypatch.setattr(regeneration.os, "write", write)
    assert _run(path)[0] == 0
    monkeypatch.undo()
    listed = path.parent / "regeneration-backup" / "epoch-0.files"
    assert json.loads(listed.read_bytes())["artifacts"] == ["a" * 64]


def test_the_replaced_copys_list_goes_before_the_new_copy_is_renamed_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale list would name too few files for the new copy."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    held = _held_after_a_stopped_run(path, monkeypatch)
    order: list[str] = []
    real_unlink, real_rename = os.unlink, os.rename

    def unlink(name: Any, *arguments: Any, **keywords: Any) -> None:
        order.append(f"unlink {name}")
        real_unlink(name, *arguments, **keywords)

    def rename(source: Any, target: Any, *arguments: Any, **keywords: Any) -> None:
        order.append(f"rename {target}")
        real_rename(source, target, *arguments, **keywords)

    monkeypatch.setattr(regeneration.os, "unlink", unlink)
    monkeypatch.setattr(regeneration.os, "rename", rename)
    assert _run(path)[0] == 0
    order = [step for step in order if " epoch-" in step]
    assert order == [
        "unlink epoch-0.files",
        "rename epoch-0.sqlite3",
        "rename epoch-0.files",
    ]
    assert sorted(os.listdir(held.parent)) == _pair(held)


def test_a_failed_removal_after_the_update_keeps_its_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The update is saved, so a removal that fails is not its failure."""
    path = _fresh(tmp_path / "data")
    _change(path, _PLAIN_ONLY)
    real_unlink = os.unlink

    def unlink(name: Any, *arguments: Any, **keywords: Any) -> None:
        if name == "epoch-0.sqlite3":
            raise OSError(errno.EIO, "lost")
        real_unlink(name, *arguments, **keywords)

    monkeypatch.setattr(regeneration.os, "unlink", unlink)
    assert _run(path)[:2] == (0, [cli.INDEXES_UPDATED])
    assert os.listdir(path.parent / "regeneration-backup") == ["epoch-0.sqlite3"]
    assert _run(path)[1] == [cli.NOTHING_TO_DO]


def _copy_cannot_be_removed(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_unlink = os.unlink

    def unlink(name: Any, *arguments: Any, **keywords: Any) -> None:
        if name == "epoch-0.sqlite3":
            raise OSError(errno.EIO, "lost")
        real_unlink(name, *arguments, **keywords)

    monkeypatch.setattr(regeneration.os, "unlink", unlink)


def _folder_turns_unsafe(directory: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another file is put in the folder while the transaction runs."""
    real = regeneration._validate_schema

    def validate(connection: sqlite3.Connection) -> None:
        real(connection)
        (directory / "notes.txt").write_bytes(b"")

    monkeypatch.setattr(regeneration, "_validate_schema", validate)


@pytest.mark.parametrize(
    ("full", "failure", "line"),
    [
        (True, _copy_cannot_be_removed, cli.REGENERATED),
        (True, _folder_turns_unsafe, cli.REGENERATED),
        (False, _folder_turns_unsafe, cli.INDEXES_UPDATED),
    ],
    ids=["regeneration_unlink", "regeneration_unsafe", "index_update_unsafe"],
)
def test_a_failed_removal_after_a_saved_run_is_not_its_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    full: bool,
    failure: Callable[[Path, pytest.MonkeyPatch], None],
    line: str,
) -> None:
    """What a saved run leaves to remove, the earlier copies after a
    regeneration that began as an index update and its own copy after an
    index update, may fail to go: the run still says what it saved, and the
    copy stays."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    assert _run(path)[0] == 0
    directory = path.parent / "regeneration-backup"
    _change(path, _PLAIN_ONLY)
    if full:
        _fails_in_the_transaction(monkeypatch, "_update_plain_indexes", _sqlite_full())
    failure(directory, monkeypatch)
    status, lines, _ = _run(path)
    assert (status, lines[-1]) == (0, line)
    assert {"epoch-0.sqlite3", "epoch-1.sqlite3"} <= set(os.listdir(directory))
    assert opens(path)
    assert _run(path)[1] == [cli.NOTHING_TO_DO]


def test_a_run_lists_what_it_set_aside_in_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The run lists under its own audit row each Resume request it closed,
    the policy check it settled, then each description and cover choice the
    next reading asks again, in that order; the list is append-only
    (#2155)."""
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    path = set_aside_of_each_kind(root, monkeypatch)
    with closing(sqlite3.connect(path)) as connection:
        (latest,) = connection.execute(
            "SELECT MAX(regeneration_id) FROM derived_regenerations"
        ).fetchone()
        rows = connection.execute(
            "SELECT position,kind,destination FROM regeneration_set_aside "
            "WHERE regeneration_id=? ORDER BY position",
            (latest,),
        ).fetchall()
        assert [(kind, destination) for _, kind, destination in rows] == list(
            SET_ASIDE_ORDER
        )
        assert [position for position, _, _ in rows] == [1, 2, 3, 4]
        for statement in (
            "UPDATE regeneration_set_aside SET position=position+10",
            "DELETE FROM regeneration_set_aside",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                connection.execute(statement)
    assert opens(path)


# --- A release that fails after the run (#2180) ----------------------------------


def _alias_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    """The release cannot remove the command's binding alias, as a volume
    that refuses the unlink leaves it."""
    unlink = os.unlink

    def kept_alias(name: str | Path, *, dir_fd: int | None = None) -> None:
        if str(name).startswith(".metadata-report-binding-"):
            raise PermissionError("synthetic: the alias cannot be removed")
        unlink(name, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", kept_alias)


def _contained(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(container, "DATA", path.parent)
    monkeypatch.setattr(container, "DATABASE", path)
    monkeypatch.setattr(container, "CONFIG", path.parent / "config.json")


def _command() -> int | str | None:
    with pytest.raises(SystemExit) as exited:
        container.main(["regenerate-derived"])
    return exited.value.code


def _aliases(path: Path) -> list[str]:
    return [name for name in os.listdir(path.parent) if name.startswith(".metadata")]


@pytest.mark.parametrize(
    ("change", "line"),
    [(_PLAIN_ONLY, cli.INDEXES_UPDATED), (None, cli.REGENERATED)],
    ids=["index_update", "regeneration"],
)
def test_a_saved_run_whose_release_fails_says_so_and_exits_0(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str | None,
    line: str,
) -> None:
    """The run saved its change before the release failed: its own line, the
    one that says the database was not closed, no traceback and exit 0. The
    server's open recovers the alias left, and the next run has nothing to
    do."""
    path = _fresh(tmp_path / "data")
    if change is None:
        _another_build(path)
    else:
        _change(path, change)
    _contained(path, monkeypatch)
    with monkeypatch.context() as patched:
        _alias_kept(patched)
        assert _command() == 0
    printed = capsys.readouterr()
    assert printed.out == line + "\n" + cli.NOT_CLOSED + "\n"
    assert "Traceback" not in printed.err
    assert len(_aliases(path)) == 1
    server = open_repository(path, create=False, recover_stale_bindings=True)
    server.close()
    assert sorted(os.listdir(path.parent)) == [
        "application.sqlite3",
        "regeneration-backup",
    ]
    assert opens(path)
    assert _command() == 0
    assert capsys.readouterr().out == cli.NOTHING_TO_DO + "\n"


@pytest.mark.parametrize(
    "failure",
    [None, _inspection_fails, _backup_fails],
    ids=["nothing_to_do", "inspection", "backup"],
)
def test_a_run_that_saved_nothing_and_whose_release_fails_prints_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: Callable[[Path, pytest.MonkeyPatch], None] | None,
) -> None:
    """Nothing was saved, so the could-not-continue line stays true: it is
    printed alone with exit 1, the database unchanged; the next run recovers
    the alias left."""
    path = _fresh(tmp_path / "data")
    if failure is not None:
        _another_build(path)
    before = _sha(path)
    _contained(path, monkeypatch)
    with monkeypatch.context() as patched:
        if failure is not None:
            failure(path, patched)
        _alias_kept(patched)
        assert _command() == 1
    printed = capsys.readouterr()
    assert printed.out == cli.FAILED + "\n"
    assert "Traceback" not in printed.err
    assert _sha(path) == before
    assert len(_aliases(path)) == 1
    assert _command() == 0
    assert _aliases(path) == []


def test_a_report_whose_release_fails_prints_failed_and_shows_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A run stopped at its report saved nothing, so a failed release prints
    the could-not-continue line alone, never the report with the new line;
    the next run recovers the alias and shows the report again."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    path = _resume_after_a_regeneration(root)
    _another_build(path)
    before = _sha(path)
    _contained(path, monkeypatch)
    with monkeypatch.context() as patched:
        _alias_kept(patched)
        assert _command() == 1
    assert capsys.readouterr().out == cli.FAILED + "\n"
    assert _sha(path) == before
    assert len(_aliases(path)) == 1
    assert _command() == 1
    assert capsys.readouterr().out.endswith(cli.GO_AHEAD + "\n")
    assert _aliases(path) == []


# --- A commit whose last step fails (crash finding C) ---------------------------

# How the session's `COMMIT` fails: before it saves anything, with the
# transaction still open for the run's own ROLLBACK (SQLite itself would
# already have rolled it back); once it has written the database, unable to
# delete the journal, which a later read then finds hot and rolls back, as
# SQLite does when that delete fails; or after the change is saved and the
# journal is gone. With the journal left, the read after it can fail too,
# so the rollback it starts may not finish (second review of #2416).
_BEFORE, _JOURNAL_LEFT, _SAVED = "before", "journal_left", "saved"
_REREAD_FAILS = "reread_fails"
# The commit, if the run reaches it, saves nothing, and the run's own
# ROLLBACK fails too, leaving its journal for the next run.
_ROLLBACK_FAILS = "rollback_fails"


class _CommitFails:
    """The session's connection, whose first `COMMIT` raises SQLite's I/O
    error as `failure` says."""

    def __init__(
        self, connection: sqlite3.Connection, journal: Path, failure: str
    ) -> None:
        self._connection = connection
        self._journal = journal
        self._failure = failure
        self.failed = False
        self.reread = False
        self._unrolled: Path | None = None

    def execute(self, statement: str, *parameters: Any) -> sqlite3.Cursor:
        if statement == "COMMIT" and not self.failed:
            self.failed = True
            if self._failure in {_JOURNAL_LEFT, _REREAD_FAILS}:
                # A second name keeps the journal through the commit's delete.
                kept = self._journal.with_name(self._journal.name + "-kept")
                os.link(self._journal, kept)
                self._connection.execute(statement)
                os.rename(kept, self._journal)
            elif self._failure == _SAVED:
                self._connection.execute(statement)
            raise sqlite3.OperationalError("disk I/O error")
        if self._failure == _REREAD_FAILS and self.failed and not self.reread:
            # The read that would roll the hot journal back fails before it
            # writes a page; a real one can fail part way through.
            self.reread = True
            raise sqlite3.OperationalError("disk I/O error")
        if self._failure == _ROLLBACK_FAILS and statement == "ROLLBACK":
            self._unrolled = self._journal.with_name(self._journal.name + "-kept")
            os.link(self._journal, self._unrolled)
            raise sqlite3.OperationalError("disk I/O error")
        return self._connection.execute(statement, *parameters)

    def close(self) -> None:
        self._connection.close()
        if self._unrolled is not None:
            os.rename(self._unrolled, self._journal)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)


def _commit_fails(monkeypatch: pytest.MonkeyPatch, failure: str) -> list[_CommitFails]:
    """Each admitted session's first `COMMIT` fails as `failure` says."""
    admit = SQLiteRegenerationStore.admit
    wrapped: list[_CommitFails] = []

    def failing(store: SQLiteRegenerationStore, **keywords: Any) -> Any:
        session = admit(store, **keywords)
        alias = session._binding.alias_path
        journal = store._database.parent / f"{alias.name}-journal"
        wrapped.append(_CommitFails(session._connection, journal, failure))
        session._connection = wrapped[-1]  # type: ignore[assignment]
        return session

    monkeypatch.setattr(SQLiteRegenerationStore, "admit", failing)
    return wrapped


def _needs(path: Path, change: str | None) -> None:
    if change is None:
        _another_build(path)
    else:
        _change(path, change)


_RUNS = pytest.mark.parametrize(
    ("change", "line"),
    [(_PLAIN_ONLY, cli.INDEXES_UPDATED), (None, cli.REGENERATED)],
    ids=["index_update", "regeneration"],
)


@_RUNS
@pytest.mark.parametrize(
    "failure", [_BEFORE, _JOURNAL_LEFT], ids=[_BEFORE, _JOURNAL_LEFT]
)
def test_a_commit_whose_change_is_not_kept_says_the_database_is_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str | None,
    line: str,
    failure: str,
) -> None:
    """A commit that could not delete its journal has written the database,
    and the run said it was unchanged while the file kept the change (crash
    finding C). The run now reads the database again, which rolls the
    journal back, so what it says is true; the next run does the work."""
    path = _fresh(tmp_path / "data")
    _needs(path, change)
    before = _sha(path)
    _contained(path, monkeypatch)
    with monkeypatch.context() as patched:
        wrapped = _commit_fails(patched, failure)
        assert _command() == 1
    (connection,) = wrapped
    assert connection.failed
    printed = capsys.readouterr()
    assert printed.out == cli.REFUSALS[regeneration.Refusal.ROLLED_BACK] + "\n"
    assert "Traceback" not in printed.err
    assert _sha(path) == before
    assert not list(path.parent.glob(".metadata-report-*"))
    assert _command() == 0
    assert line + "\n" in capsys.readouterr().out


@_RUNS
def test_a_commit_that_fails_after_its_change_is_saved_says_it_was_saved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    change: str | None,
    line: str,
) -> None:
    """The change is saved, so "the database is unchanged" would be false:
    the run's own line, the one that says it could not finish closing, and
    exit 0, as `upgrades.md` says of a saved run; the next run has nothing
    to do."""
    path = _fresh(tmp_path / "data")
    _needs(path, change)
    before = _sha(path)
    _contained(path, monkeypatch)
    with monkeypatch.context() as patched:
        wrapped = _commit_fails(patched, _SAVED)
        assert _command() == 0
    (connection,) = wrapped
    assert connection.failed
    printed = capsys.readouterr()
    assert printed.out == line + "\n" + cli.NOT_CLOSED + "\n"
    assert "Traceback" not in printed.err
    # The events are the run's own too, after the check's line (#2574), with
    # the tables it updated.
    assert [json.loads(event) for event in printed.err.splitlines()] == [
        _CHECKING,
        *(
            _REGENERATION_EVENTS
            if change is None
            else [{"event": "derived_index_update", "outcome": "updated", "tables": 1}]
        ),
    ]
    assert _sha(path) != before
    assert opens(path)
    assert _command() == 0
    assert capsys.readouterr().out == cli.NOTHING_TO_DO + "\n"


@pytest.mark.parametrize(
    ("failure", "waits"),
    [(_JOURNAL_LEFT, True), (_SAVED, False)],
    ids=[_JOURNAL_LEFT, _SAVED],
)
def test_a_start_whose_commit_fails_waits_only_if_nothing_was_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str, waits: bool
) -> None:
    """The waiting page says nothing was changed, so the start shows it only
    when that is true; with the change saved it goes on to serve. Either
    way the next run finds the database current or brings it there."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    before = _sha(path)
    with monkeypatch.context() as patched:
        wrapped = _commit_fails(patched, failure)
        waiting = upgrade_on_start(
            SQLiteRegenerationStore(path, lambda: 1_700_000_000),
            configuration=_store_mode,
            grace_seconds=0,
        )
    (connection,) = wrapped
    assert connection.failed
    assert (waiting, _sha(path) == before) == (
        (Waiting.STOPPED, True) if waits else (None, False)
    )
    assert _run(path, retire_pending=True)[2].kind == (
        "regenerated" if waits else "nothing_to_do"
    )
    assert opens(path)


def test_a_rollback_that_could_not_finish_is_finished_by_the_next_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The commit leaves its journal and the read that would roll it back
    fails too. Deleting that journal at close left the file with the change,
    or half rolled back, while the run said it was unchanged (second review
    of #2416). The journal is kept with its alias, an ordinary open refuses
    the folder, and the next run rolls it back before anything else, so the
    database is the one the run said it kept; then it does the work."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    before = _sha(path)
    _contained(path, monkeypatch)
    with monkeypatch.context() as patched:
        wrapped = _commit_fails(patched, _REREAD_FAILS)
        assert _command() == 1
    (connection,) = wrapped
    assert connection.failed and connection.reread
    printed = capsys.readouterr()
    assert printed.out == cli.REFUSALS[regeneration.Refusal.ROLLED_BACK] + "\n"
    assert "Traceback" not in printed.err
    kept = sorted(path.parent.glob(".metadata-report-binding-*"))
    assert [name.name.endswith("-journal") for name in kept] == [False, True]
    assert not opens(path)
    SQLiteRegenerationStore(path, lambda: 1_700_000_001).admit().close()
    assert _sha(path) == before
    assert not list(path.parent.glob(".metadata-report-*"))
    assert _command() == 0
    assert cli.REGENERATED + "\n" in capsys.readouterr().out
    assert opens(path)


@pytest.mark.parametrize("finished", [True, False], ids=["at_commit", "in_the_work"])
def test_a_run_whose_rollback_fails_saved_nothing_and_leaves_its_journal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    finished: bool,
) -> None:
    """The commit, or a step before it, fails and so does the rollback after
    it. Nothing was saved, so the run never says it was, and the journal
    stays with its alias: deleting it could leave the database half rolled
    back. The next run rolls it back before anything else."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    before = _sha(path)
    _contained(path, monkeypatch)
    with monkeypatch.context() as patched:
        wrapped = _commit_fails(patched, _ROLLBACK_FAILS)
        if not finished:
            _fails_in_the_transaction(
                patched, "_recreate_derived", sqlite3.OperationalError("disk I/O error")
            )
        assert _command() == 1
    (connection,) = wrapped
    assert connection.failed is finished
    assert capsys.readouterr().out == cli.FAILED + "\n"
    kept = sorted(path.parent.glob(".metadata-report-binding-*"))
    assert [name.name.endswith("-journal") for name in kept] == [False, True]
    SQLiteRegenerationStore(path, lambda: 1_700_000_001).admit().close()
    assert _sha(path) == before
    assert _aliases(path) == []
    assert _command() == 0
    assert opens(path)


def test_a_start_whose_rollback_could_not_finish_waits_and_the_next_start_serves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The waiting page says nothing was changed, which holds once the next
    run rolls the kept journal back; the next start then brings the
    database to this build."""
    path = _fresh(tmp_path / "data")
    _another_build(path)
    before = _sha(path)
    with monkeypatch.context() as patched:
        wrapped = _commit_fails(patched, _REREAD_FAILS)
        waiting = upgrade_on_start(
            SQLiteRegenerationStore(path, lambda: 1_700_000_000),
            configuration=_store_mode,
            grace_seconds=0,
        )
    (connection,) = wrapped
    assert connection.failed and connection.reread
    assert waiting is Waiting.STOPPED
    SQLiteRegenerationStore(path, lambda: 1_700_000_001).admit().close()
    assert _sha(path) == before
    assert (
        upgrade_on_start(
            SQLiteRegenerationStore(path, lambda: 1_700_000_001),
            configuration=_store_mode,
            grace_seconds=0,
        )
        is None
    )
    assert opens(path)


# --- A pending reset (#2156) ----------------------------------------------------


_RESET_WORDS = ("the test shelf and its labels", "notes you made on test items")


def test_the_reset_outcome_names_what_it_resets_and_where_to_finish() -> None:
    out = io.StringIO()
    outcome = Outcome("reset", reset=ResetPending(_RESET_WORDS, "d" * 64))
    assert cli.render(outcome, out.write) == 1
    assert out.getvalue().splitlines() == [
        "Nothing was changed. This upgrade resets what it cannot keep:",
        "  the test shelf and its labels",
        "  notes you made on test items",
        "Your settings, write permissions, API keys and owner password are kept.",
        "Start the container, then finish the upgrade on its page with the owner "
        "password. To keep everything as it is, start the previous build.",
    ]


@pytest.mark.parametrize("retire_pending", [False, True], ids=["plain", "flag"])
def test_a_pending_reset_stops_the_command_with_nothing_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retire_pending: bool
) -> None:
    """The command never resets, with or without the flag: it names what
    the upgrade resets and exits 1, with no restore point and the database
    unchanged; the waiting page is where the owner confirms it."""
    path = _copy(tmp_path / "data")
    current = schema.LEDGER_FORMAT_VERSION
    chain(
        monkeypatch,
        *ledger_migrations.LEDGER_MIGRATIONS,
        LedgerMigration(
            current,
            lambda _connection: None,
            resets=("cover_taste_profile_versions", "cover_taste_builds"),
            reset_words=_RESET_WORDS,
        ),
        current=current + 1,
    )
    status, lines, outcome = _refuses_unchanged(path, retire_pending=retire_pending)
    assert (status, outcome.kind) == (1, "reset")
    assert lines == [
        cli.RESETS,
        *(f"  {word}" for word in _RESET_WORDS),
        cli.RESET_KEEPS,
        cli.RESET_FINISH,
    ]
    assert not (path.parent / "regeneration-backup").exists()
