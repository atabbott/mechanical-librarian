"""One full database check answers for the writes after it (ADR-0039, #2654).

A passed check answers for a write while the database file shows this process's
own commits alone, for at most 15 minutes. Every doubt costs one more full
check. "Another program" here is a connection this process does not follow, a
second process, or bytes put into the file.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

import pytest

from mechanical_librarian.adapters.field_effect_runtime import DurableBackupReadiness
from mechanical_librarian.adapters.persistence import binding as binding_module
from mechanical_librarian.adapters.persistence.binding import _LinuxDatabaseBinding
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application import field_effects as field_effects_module
from mechanical_librarian.domain.field_effect import FieldEffectOperation
from tests.support.field_effects import _current_case, _EffectEnvironment, _plan
from tests.support.field_effects import effects as effects
from tests.support.prepared_library import prepared

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="only Linux binds the database file"
)

FIELDS = ("title", "subtitle", "publisher")


class Writes:
    """The guarded application over a real store and its real readiness."""

    def __init__(
        self, effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self.effects = effects
        self.repository = effects.repository
        self.path = effects.database_path
        self.now = 1_000.0
        self.checks = 0
        self.asked = 0
        self.sent: list[str] = []
        monkeypatch.setattr(binding_module, "_elapsed", lambda: self.now)
        activity = effects.repository._field_effect_activity
        check = activity._fresh_database_quick_check

        def counted() -> tuple[object, ...] | None:
            self.checks += 1
            return check()

        monkeypatch.setattr(activity, "_fresh_database_quick_check", counted)
        readiness = DurableBackupReadiness(effects.repository)
        ready = readiness.ready

        def asked(plan) -> bool:
            self.asked += 1
            return ready(plan)

        monkeypatch.setattr(readiness, "ready", asked)
        monkeypatch.setattr(effects.service, "_backup", readiness)
        send = effects.target.apply

        def recorded(plan):
            self.sent.append(plan.destination)
            return send(plan)

        monkeypatch.setattr(effects.target, "apply", recorded)
        self._plans = [
            _plan(effects, field, suffix=str(index))
            for index, field in enumerate(FIELDS)
        ]

    @property
    def binding(self) -> _LinuxDatabaseBinding:
        binding = self.repository._binding
        assert binding is not None
        return binding

    def write(self) -> FieldEffectOperation:
        """Apply the next planned change."""
        return self.effects.service.apply(self._plans.pop(0).plan.plan_id)

    def ready(self) -> bool:
        return self.repository.field_effect_write_backup_ready()

    def pause(self, paused: bool = True) -> None:
        """One of the server's own saves."""
        self.repository.set_field_effect_paused(paused, self.effects.clock())


@pytest.fixture
def writes(
    effects: _EffectEnvironment, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Writes]:
    yield Writes(effects, monkeypatch)


# What is written where on the page. SQLite cannot open the first, so its check
# raises; the second is a page it reads and names in the check's answer.
PAGE_TYPE = (0, b"\xf2" + bytes(200))
CELL_COUNT = (3, b"\x00\x05")


def damage(
    path: Path, *, what: tuple[int, bytes] = PAGE_TYPE, keep_time: bool = False
) -> None:
    """Break the first page of the reports table, as another program would."""
    with closing(sqlite3.connect(path)) as connection:
        page = connection.execute(
            "SELECT rootpage FROM sqlite_master WHERE name='metadata_reports'"
        ).fetchone()[0]
        size = connection.execute("PRAGMA page_size").fetchone()[0]
    before = os.stat(path)
    with path.open("r+b") as database:
        database.seek((page - 1) * size + what[0])
        database.write(what[1])
    if keep_time:
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    with closing(sqlite3.connect(path)) as connection:
        try:
            answer = connection.execute("PRAGMA quick_check").fetchone()
        except sqlite3.DatabaseError:
            answer = None
    assert (answer is None) == (what == PAGE_TYPE)
    assert answer != ("ok",)


def foreign_commit(path: Path) -> None:
    """A commit from a connection that is not this process's own to follow."""
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("UPDATE field_effects SET updated_at=updated_at+1")
        connection.commit()


def assert_stopped(writes: Writes) -> None:
    sent = len(writes.sent)
    result = writes.write()
    assert (result.state, result.failure) == ("stale", "backup")
    assert len(writes.sent) == sent


def test_one_check_answers_for_the_writes_after_it(writes: Writes) -> None:
    assert [writes.write().state for _ in FIELDS] == ["verified"] * 3
    assert writes.sent == list(FIELDS)
    assert writes.checks == 1


@pytest.mark.parametrize(
    ("field", "old", "new"),
    [
        ("title", "old", "new"),
        ("subtitle", "old", "new"),
        ("description", "old", "new"),
        ("cover", None, "cover_" + "b" * 64),
    ],
)
def test_both_runs_of_the_guards_ask_and_one_check_answers(
    writes: Writes, field: str, old: str | None, new: str
) -> None:
    """The first write pays for one full check and the next for none. A cover
    whose original is kept is counted in `test_cover_retention.py`."""
    for checks, suffix in ((1, "8"), (1, "9")):
        operation = _plan(writes.effects, field, old, new, suffix=suffix)
        result = writes.effects.service.apply(operation.plan.plan_id)
        assert result.state == "verified"
        assert writes.checks == checks
    assert writes.asked == 4
    assert writes.sent == [field, field]


def _lost_answer(_plan: object) -> None:
    raise RuntimeError("synthetic lost answer")


def test_a_retry_and_a_revived_write_reuse_the_check(writes: Writes) -> None:
    effects, service = writes.effects, writes.effects.service
    operation = _plan(effects, suffix="9")
    plan_id = operation.plan.plan_id
    _current_case(effects, operation)
    effects.target.fail_next = True
    assert service.apply(plan_id).state == "retryable"
    assert (writes.asked, writes.checks) == (2, 1)
    # The retry is stopped by a check that fails, and tried again later.
    writes.now += 900
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(
            writes.repository._field_effect_activity,
            "_fresh_database_quick_check",
            lambda: ("damaged",),
        )
        stopped = service.apply(plan_id)
    assert (stopped.state, stopped.failure) == ("stale", "backup")
    assert (writes.asked, writes.checks) == (3, 1)
    effects.clock.value = stopped.updated_at + 3_601
    assert writes.repository.revive_due_field_effect_retries(effects.clock.value) == 1
    assert service.apply(plan_id).state == "verified"
    assert writes.asked == 5
    assert writes.checks == 2


def test_a_retry_costs_no_check_while_the_first_one_holds(writes: Writes) -> None:
    writes.effects.target.fail_next = True
    plan_id = writes._plans.pop(0).plan.plan_id
    assert writes.effects.service.apply(plan_id).state == "retryable"
    assert writes.effects.service.apply(plan_id).state == "verified"
    assert (writes.asked, writes.checks) == (4, 1)


def test_a_landed_retry_on_a_damaged_database_is_stopped_not_completed(
    writes: Writes,
) -> None:
    """The first run of the guards would otherwise record it as written."""
    plan_id = writes._plans.pop(0).plan.plan_id
    writes.effects.target.after_apply = _lost_answer
    assert writes.effects.service.apply(plan_id).state == "retryable"
    writes.effects.target.after_apply = None
    damage(writes.path)
    result = writes.effects.service.apply(plan_id)
    assert (result.state, result.failure) == ("stale", "backup")
    assert len(writes.sent) == 1


def test_damage_is_named_before_any_later_refusal(writes: Writes) -> None:
    writes.write()
    damage(writes.path)
    writes.effects.dependencies.current_value = False
    assert_stopped(writes)


@pytest.mark.parametrize(
    ("later", "checks"), [(899.9, 1), (900.0, 2), (-0.1, 2), (float("nan"), 3)]
)
def test_a_check_answers_for_less_than_fifteen_minutes(
    writes: Writes, later: float, checks: int
) -> None:
    """A clock that gives no number keeps nothing, so both runs of the guards
    then check."""
    writes.write()
    writes.now += later
    assert writes.write().state == "verified"
    assert writes.checks == checks


def test_the_age_of_a_check_counts_from_its_start(
    writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check that read for 30 seconds is 30 seconds old when it ends."""
    binding = writes.binding
    finish = binding.finish_full_check

    def slow(started, *, passed):
        writes.now += 30
        finish(started, passed=passed)

    monkeypatch.setattr(binding, "finish_full_check", slow)
    assert writes.ready()
    writes.now += 869.5
    assert binding.full_check_holds()
    writes.now += 0.5
    assert not binding.full_check_holds()


def test_own_saves_do_not_make_a_check_last_longer(writes: Writes) -> None:
    writes.write()
    for _ in range(9):
        writes.now += 100
        writes.pause()
    writes.pause(False)
    writes.write()
    assert writes.checks == 2


def test_the_age_of_a_check_ignores_the_wall_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[int] = []

    def clock(identity: int) -> float:
        asked.append(identity)
        return 7.0

    monkeypatch.setattr(time, "clock_gettime", clock)
    assert binding_module._elapsed() == 7.0
    assert asked == [time.CLOCK_BOOTTIME]


def test_a_system_without_the_boot_clock_times_a_check_by_its_monotonic_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The retry scan's bound is asked on such systems too (#2854)."""
    monkeypatch.delattr(time, "CLOCK_BOOTTIME")
    monkeypatch.delattr(time, "clock_gettime")
    monkeypatch.setattr(time, "monotonic", lambda: 11.0)
    assert binding_module._elapsed() == 11.0


@pytest.mark.parametrize("what", [PAGE_TYPE, CELL_COUNT], ids=["page", "cells"])
def test_damage_by_another_program_stops_the_very_next_write(
    writes: Writes, what: tuple[int, bytes]
) -> None:
    writes.write()
    damage(writes.path, what=what)
    assert_stopped(writes)
    assert writes.checks == 2


def test_an_own_save_does_not_hide_damage_made_before_it(writes: Writes) -> None:
    writes.write()
    damage(writes.path)
    writes.pause(False)
    assert_stopped(writes)


def test_damage_after_the_first_guards_stops_that_write(
    writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first run's answer does not reach the claim on a changed file."""
    monkeypatch.setattr(
        writes.effects.service, "_preclaim_hook", lambda _: damage(writes.path)
    )
    assert_stopped(writes)
    assert (writes.asked, writes.checks) == (2, 2)


def test_a_commit_between_the_two_runs_of_the_guards_costs_a_second_check(
    writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        writes.effects.service, "_preclaim_hook", lambda _: foreign_commit(writes.path)
    )
    assert writes.write().state == "verified"
    assert (writes.asked, writes.checks) == (2, 2)


def test_an_own_save_between_the_two_runs_of_the_guards_costs_none(
    writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        writes.effects.service, "_preclaim_hook", lambda _: writes.pause(False)
    )
    assert writes.write().state == "verified"
    assert (writes.asked, writes.checks) == (2, 1)


def test_damage_that_leaves_no_trace_is_found_when_the_check_is_due(
    writes: Writes,
) -> None:
    """What the owner accepted: nothing on the file shows this damage."""
    writes.write()
    damage(writes.path, keep_time=True)
    assert writes.write().state == "verified"
    writes.now += 900
    assert_stopped(writes)


def test_a_damaged_database_is_checked_again_for_each_write(writes: Writes) -> None:
    damage(writes.path)
    assert_stopped(writes)
    assert_stopped(writes)
    assert writes.checks == 2


def test_a_commit_by_another_process_costs_one_check(writes: Writes) -> None:
    writes.write()
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sqlite3,sys;c=sqlite3.connect(sys.argv[1]);"
            "c.execute('UPDATE field_effects SET updated_at=updated_at');c.commit()",
            str(writes.path),
        ],
        check=True,
    )
    assert writes.write().state == "verified"
    assert writes.checks == 2
    writes.write()
    assert writes.checks == 2


def test_a_foreign_commit_that_puts_the_time_back_is_seen(writes: Writes) -> None:
    """The change counter alone shows it."""
    assert writes.ready()
    before = os.stat(writes.path)
    foreign_commit(writes.path)
    os.utime(writes.path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = os.stat(writes.path)
    assert (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns)
    assert not writes.binding.full_check_holds()


def test_a_file_of_another_size_is_seen(writes: Writes) -> None:
    """The size alone shows it: the counter and the time stamp are the same."""
    assert writes.ready()
    before = writes.binding.committed_state()
    assert before is not None
    information = os.stat(writes.path)
    os.truncate(writes.path, information.st_size + 4_096)
    os.utime(writes.path, ns=(information.st_atime_ns, information.st_mtime_ns))
    after = writes.binding.committed_state()
    assert after == (*before[:3], before[3] + 4_096, before[4])
    assert not writes.binding.full_check_holds()


def _raw_commit(repository: SQLiteMetadataReportRepository) -> None:
    connection = repository._connection
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("UPDATE field_effects SET updated_at=updated_at")
    connection.execute("COMMIT")


def _vacuum(repository: SQLiteMetadataReportRepository) -> None:
    repository._connection.execute("VACUUM")


def _retired_cover(repository: SQLiteMetadataReportRepository) -> None:
    assert repository.retire_stale_cover_decision("cover_decision", 20)


def _interrupted_advice(repository: SQLiteMetadataReportRepository) -> None:
    repository.description_advice_store().interrupt_recovered(20)


@pytest.mark.parametrize(
    "save", [_raw_commit, _vacuum, _retired_cover, _interrupted_advice]
)
def test_a_save_outside_commit_costs_one_check(
    writes: Writes, save: Callable[[SQLiteMetadataReportRepository], None]
) -> None:
    connection = writes.repository._connection
    if save is _interrupted_advice:
        connection.execute(
            "INSERT INTO description_advice_attempts VALUES"
            "('attempt',?,'{}','openai','model','running',NULL,1,1)",
            ("0" * 64,),
        )
    if save is _retired_cover:
        # The rows a chosen cover leaves, without the comparison they name.
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO cover_consideration_events VALUES"
            "(?,'consideration','case','selected','cover_decision',1,'{}')",
            ("cover_consideration_event_" + "0" * 64,),
        )
        connection.execute(
            "INSERT INTO current_cover_considerations"
            "(review_case_id,consideration_id) VALUES('case','consideration')"
        )
    writes.write()
    save(writes.repository)
    assert writes.write().state == "verified"
    assert writes.checks == 2


def test_a_dependent_connection_shares_the_check_and_its_saves(
    writes: Writes,
) -> None:
    writes.write()
    dependent = open_repository(
        writes.path,
        create=False,
        authority=writes.repository.authority,
        cross_thread=True,
    )
    try:
        dependent.set_field_effect_paused(True, writes.effects.clock())
        dependent.set_field_effect_paused(False, writes.effects.clock())
        assert dependent._binding is not None
        assert dependent._binding.full_check_holds()
    finally:
        dependent.close()
    assert not dependent._binding.full_check_holds()
    writes.write()
    assert writes.checks == 1


@pytest.mark.parametrize("foreign", [False, True])
@pytest.mark.parametrize(
    "own",
    [
        "UPDATE field_effects SET updated_at=updated_at+1",
        "UPDATE field_effect_control SET paused=paused",
        "SELECT 1",
    ],
)
def test_a_foreign_commit_just_after_an_own_one_is_not_taken_for_it(
    writes: Writes, monkeypatch: pytest.MonkeyPatch, own: str, foreign: bool
) -> None:
    """Whatever the own transaction changed, `after` holds both commits."""
    assert writes.ready()
    binding, sample = writes.binding, writes.binding.committed_state
    connection = writes.repository._connection
    connection.execute("BEGIN IMMEDIATE")
    connection.execute(own)
    samples = 0

    def sampled():
        nonlocal samples
        samples += 1
        if samples == 2 and foreign:
            foreign_commit(writes.path)
        return sample()

    with monkeypatch.context() as patched:
        patched.setattr(binding, "committed_state", sampled)
        connection.commit()
    assert samples == 2
    assert binding.full_check_holds() is not foreign


@pytest.mark.parametrize("reading", ["_data_version", "committed_state"])
def test_a_foreign_commit_between_the_two_readings_before_a_commit_is_seen(
    writes: Writes, monkeypatch: pytest.MonkeyPatch, reading: str
) -> None:
    """A commit without a write lock does not keep other programs out."""
    assert writes.ready()
    connection = writes.repository._connection
    owner = connection if reading == "_data_version" else writes.binding
    read = getattr(owner, reading)
    asked = 0

    def late():
        nonlocal asked
        asked += 1
        if asked == 1:
            foreign_commit(writes.path)
        return read()

    with monkeypatch.context() as patched:
        patched.setattr(owner, reading, late)
        connection.commit()
    assert asked
    assert not writes.binding.full_check_holds()


def test_a_transaction_too_large_for_the_page_cache_costs_at_most_one_check(
    writes: Writes,
) -> None:
    assert writes.ready()
    connection = writes.repository._connection
    connection.execute("PRAGMA cache_size=10")
    connection.execute("BEGIN IMMEDIATE")
    connection.execute("CREATE TABLE spill(value)")
    connection.executemany("INSERT INTO spill VALUES(?)", [(bytes(3_000),)] * 200)
    connection.commit()
    assert writes.ready()
    assert writes.checks == 2


def test_a_failed_commit_raises_and_leaves_the_check_standing(writes: Writes) -> None:
    assert writes.ready()
    connection = writes.repository._connection
    connection.execute("PRAGMA busy_timeout=1")
    with closing(sqlite3.connect(writes.path, isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM metadata_reports").fetchone()
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("UPDATE field_effects SET updated_at=updated_at+1")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            connection.commit()
        connection.rollback()
    assert writes.ready()
    assert writes.checks == 1


def test_a_check_is_not_an_answer_inside_a_transaction(writes: Writes) -> None:
    assert writes.ready()
    connection = writes.repository._connection
    connection.execute("BEGIN IMMEDIATE")
    try:
        assert writes.binding.full_check_holds()
        assert writes.ready() is False
    finally:
        connection.rollback()


@pytest.mark.parametrize("change", ["save", "foreign", "damage"])
def test_a_change_while_the_check_runs_is_not_kept(
    writes: Writes, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The change lands after the check started and before it finished."""
    binding = writes.binding
    finish = binding.finish_full_check

    def later(started, *, passed):
        if change == "save":
            writes.pause(False)
        elif change == "foreign":
            foreign_commit(writes.path)
        else:
            damage(writes.path)
        finish(started, passed=passed)

    with monkeypatch.context() as patched:
        patched.setattr(binding, "finish_full_check", later)
        assert writes.ready()
    assert not binding.full_check_holds()
    assert writes.ready() is (change != "damage")
    assert writes.checks == 2


def test_only_the_check_that_started_last_is_kept(writes: Writes) -> None:
    binding = writes.binding
    older, newer = binding.start_full_check(), binding.start_full_check()
    binding.finish_full_check(older, passed=True)
    assert not binding.full_check_holds()
    binding.finish_full_check(newer, passed=True)
    assert binding.full_check_holds()


def test_a_failed_check_drops_what_another_kept_or_may_still_keep(
    writes: Writes,
) -> None:
    binding = writes.binding
    older, newer = binding.start_full_check(), binding.start_full_check()
    binding.finish_full_check(newer, passed=True)
    binding.finish_full_check(older, passed=False)
    assert not binding.full_check_holds()
    older, newer = binding.start_full_check(), binding.start_full_check()
    binding.finish_full_check(older, passed=False)
    binding.finish_full_check(newer, passed=True)
    assert not binding.full_check_holds()


def test_a_check_that_raises_drops_what_an_overlapping_one_kept(
    writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other check starts and passes while the one that raises runs."""
    binding = writes.binding

    def refused(*_: object, **__: object) -> sqlite3.Connection:
        binding.finish_full_check(binding.start_full_check(), passed=True)
        assert binding.full_check_holds()
        raise sqlite3.DatabaseError("synthetic")

    with monkeypatch.context() as patched:
        patched.setattr(sqlite3, "connect", refused)
        assert writes.ready() is False
    assert writes.checks == 1
    assert not binding.full_check_holds()


def test_a_check_that_raises_is_not_kept_and_refuses_the_write(
    writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert writes.ready()
    writes.now += 900

    def refused(*_: object, **__: object) -> sqlite3.Connection:
        raise sqlite3.OperationalError("synthetic")

    with monkeypatch.context() as patched:
        patched.setattr(sqlite3, "connect", refused)
        assert writes.ready() is False
    writes.now -= 900
    assert not writes.binding.full_check_holds()


def _raises(*_: object) -> None:
    raise RuntimeError("synthetic")


def _unread(*_: object) -> None:
    return None


@pytest.mark.parametrize("fault", [_raises, _unread])
@pytest.mark.parametrize("reading", ["committed_state", "_elapsed"])
def test_a_reading_that_fails_costs_a_check_and_refuses_nothing(
    writes: Writes,
    monkeypatch: pytest.MonkeyPatch,
    reading: str,
    fault: Callable[..., None],
) -> None:
    """The file's state and the clock, unreadable for a write that finds a
    check kept and for one that runs a check."""
    assert writes.ready()
    owner = writes.binding if reading == "committed_state" else binding_module
    with monkeypatch.context() as patched:
        patched.setattr(owner, reading, fault)
        assert writes.ready()
        assert writes.ready()
        assert writes.checks == 3
    assert not writes.binding.full_check_holds()
    assert writes.ready()
    assert writes.checks == 4


@pytest.mark.parametrize("failing", [1, 2])
@pytest.mark.parametrize("reading", ["_data_version", "committed_state"])
@pytest.mark.parametrize("error", [sqlite3.OperationalError, RuntimeError])
def test_a_commit_whose_record_fails_still_commits_and_costs_a_check(
    writes: Writes,
    monkeypatch: pytest.MonkeyPatch,
    reading: str,
    failing: int,
    error: type[Exception],
) -> None:
    """The reading before the commit fails, then the one after it."""
    assert writes.ready()
    connection = writes.repository._connection
    owner = connection if reading == "_data_version" else writes.binding
    read = getattr(owner, reading)
    asked = 0

    def failed():
        nonlocal asked
        asked += 1
        if asked == failing:
            raise error("synthetic")
        return read()

    with monkeypatch.context() as patched:
        patched.setattr(owner, reading, failed)
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("UPDATE field_effects SET updated_at=7")
        connection.commit()
    assert asked == failing
    with closing(sqlite3.connect(writes.path)) as reader:
        assert reader.execute(
            "SELECT DISTINCT updated_at FROM field_effects"
        ).fetchall() == [(7,)]
    assert not writes.binding.full_check_holds()
    assert writes.ready()
    assert writes.checks == 2


def test_a_commit_whose_record_waits_for_a_lock_still_succeeds(
    writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another program locks the file straight after the commit, for longer than
    the record waits."""
    assert writes.ready()
    connection = writes.repository._connection
    connection.execute("PRAGMA busy_timeout=50")
    binding, move_on = writes.binding, writes.binding.record_own_commit
    raised: list[str] = []
    with closing(sqlite3.connect(writes.path, isolation_level=None)) as other:

        def locked(before, alone) -> None:
            other.execute("BEGIN EXCLUSIVE")
            try:
                move_on(before, alone)
            except sqlite3.OperationalError as error:
                raised.append(str(error))
                raise

        connection.execute("BEGIN IMMEDIATE")
        connection.execute("UPDATE field_effects SET updated_at=7")
        with monkeypatch.context() as patched:
            patched.setattr(binding, "record_own_commit", locked)
            connection.commit()
        assert raised == ["database is locked"]
        assert not connection.in_transaction
        assert other.execute(
            "SELECT DISTINCT updated_at FROM field_effects"
        ).fetchall() == [(7,)]
        other.execute("COMMIT")
    assert not binding.full_check_holds()


@pytest.mark.parametrize(
    "statement", ["UPDATE field_effects SET updated_at=7 WHERE 0", None]
)
def test_a_save_that_writes_nothing_takes_no_other_bytes_as_its_own(
    writes: Writes, monkeypatch: pytest.MonkeyPatch, statement: str | None
) -> None:
    """Another program damages the file while a commit that changes no row, or
    a commit with no transaction, runs. Neither moves the change counter."""
    assert writes.ready()
    connection, binding = writes.repository._connection, writes.binding
    counter = binding.committed_state()[0]
    if statement is not None:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(statement)
    read_before = type(connection)._before_commit

    def then_damaged(self):
        followed = read_before(self)
        damage(writes.path)
        return followed

    with monkeypatch.context() as patched:
        patched.setattr(type(connection), "_before_commit", then_damaged)
        connection.commit()
    assert binding.committed_state()[0] == counter
    assert not binding.full_check_holds()
    assert_stopped(writes)


@pytest.mark.parametrize("name", ["alias", "database"])
def test_a_renamed_file_is_checked_as_before(writes: Writes, name: str) -> None:
    assert writes.ready()
    path = writes.path if name == "database" else writes.binding.alias_path
    away = path.with_name("away")
    os.rename(path, away)
    try:
        assert not writes.binding.full_check_holds()
        # The check opens the alias, so only its absence refuses the write.
        assert writes.ready() is (name == "database")
        assert writes.checks == 2
    finally:
        os.rename(away, path)


def test_a_store_opened_again_is_checked_in_full(writes: Writes) -> None:
    assert writes.ready()
    closed = writes.binding
    writes.repository.close()
    assert not closed.full_check_holds()
    writes.effects.repository = open_repository(writes.path, cross_thread=True)
    binding = writes.effects.repository._binding
    assert binding is not None
    assert not binding.full_check_holds()
    assert writes.effects.repository.field_effect_write_backup_ready()
    assert binding.full_check_holds()


def test_without_a_binding_every_write_is_checked_in_full(
    writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No binding exists off Linux."""
    assert writes.ready()
    monkeypatch.setattr(writes.repository._field_effect_activity, "_binding", None)
    assert writes.ready() and writes.ready()
    assert writes.checks == 3


@pytest.mark.parametrize("late", [False, True])
def test_a_damaged_cover_write_sends_nothing_and_keeps_no_copy(
    writes: Writes, monkeypatch: pytest.MonkeyPatch, late: bool
) -> None:
    """A database damaged before the write stops it before its current cover is
    read. One damaged after that is stopped by the last guards, which remove
    the copy."""
    writes.write()
    operation = _plan(writes.effects, "cover", None, "cover_" + "b" * 64, suffix="9")
    recovery = writes.effects.recovery
    captured: list[object] = []
    capture = recovery.capture

    def recorded(plan) -> None:
        captured.append(plan)
        capture(plan)

    monkeypatch.setattr(recovery, "capture", recorded)
    if late:
        monkeypatch.setattr(
            writes.effects.service, "_preclaim_hook", lambda _: damage(writes.path)
        )
    else:
        damage(writes.path)
    result = writes.effects.service.apply(operation.plan.plan_id)
    assert (result.state, result.failure) == ("stale", "backup")
    assert len(captured) == int(late)
    assert writes.sent == ["title"]
    root = writes.path.parent / "recovery"
    assert [path for path in root.rglob("*") if path.is_file()] == []


def test_damage_is_named_when_the_original_cover_cannot_be_kept(
    writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """That run of the guards names the true cause, and never claims."""

    class Retention:
        def retain(self, plan: object) -> None:
            damage(writes.path)
            raise OSError("synthetic")

    service = writes.effects.service
    monkeypatch.setattr(service, "_cover_retention", Retention())
    monkeypatch.setattr(field_effects_module, "retention_required", lambda _: True)
    operation = _plan(writes.effects, "cover", None, "cover_" + "b" * 64, suffix="9")
    result = service.apply(operation.plan.plan_id)
    assert (result.state, result.failure) == ("stale", "backup")
    assert writes.sent == []


def test_the_owner_s_confirmation_still_checks_in_full(writes: Writes) -> None:
    """Confirmation and the permission disclosure ask for a fresh check."""
    assert writes.ready()
    assert writes.repository.field_effect_backup_ready(fresh=True)
    writes.repository.field_effect_permission_readiness_snapshot(
        lambda ready: {"ready": ready}
    )
    assert writes.checks == 3
    assert writes.ready()
    assert writes.checks == 3


def test_preparing_a_book_leaves_the_check_standing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preparation saves for each book; if one of its saves were not
    followed, the writes beside it would each pay for a full check."""
    kept: list[SQLiteMetadataReportRepository] = []
    enter = SQLiteMetadataReportRepository.enter_shadow_preview

    def checked(self, *args, **values):
        entered = enter(self, *args, **values)
        assert self.field_effect_write_backup_ready()
        kept.append(self)
        return entered

    monkeypatch.setattr(SQLiteMetadataReportRepository, "enter_shadow_preview", checked)
    with prepared(tmp_path, automatic=True) as library:
        assert kept == [library.root]
        assert library.decisions()
        assert library.root._binding is not None
        assert library.root._binding.full_check_holds()
