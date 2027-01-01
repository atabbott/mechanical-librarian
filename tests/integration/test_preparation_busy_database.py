"""Preparation outlasts a database another connection holds (#2963).

Each test runs the actual lanes against a real store that a second connection
holds past the busy timeout, at one step at a time.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.reviewer_access import (
    ReviewerAccessStore,
    ReviewerAccessStoreError,
)
from mechanical_librarian.adapters.persistence.transactions import TransactionScope
from mechanical_librarian.application.catalogue import (
    CatalogueEntry,
    TargetConnectionError,
)
from mechanical_librarian.application.metadata_report import (
    DatabaseBusyError,
    MetadataReportError,
)
from mechanical_librarian.application.review_pipeline import (
    ReviewPipelineContention,
    ReviewPipelineError,
    ReviewPreparationPipeline,
    ReviewPreparationSupervisor,
)
from tests.support.review_cases import _report

_PRODUCER = "f" * 64
_TIMEOUT_MILLISECONDS = 20
_HOLDERS = ("reader", "writer")
_CLAIMED_STEPS = (
    "questions_checked",
    "scan_read",
    "scan_started",
    "scan_failed",
    "scan_saved",
    "book_failed",
    "connection_lost",
)


def _entry() -> CatalogueEntry:
    return CatalogueEntry(
        "primary",
        "fiction",
        "lib-1",
        "item-1",
        1,
        "Synthetic work",
        ("Example Author",),
        True,
        False,
        "singular-supported",
        _report().file.identity,
        "/item-1.epub",
        "epub",
        "books",
    )


class _Store:
    """One store, a second connection that can hold it, and what stderr said."""

    def __init__(self, path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.path = path
        self.root = open_repository(path)
        self._holder = sqlite3.connect(
            path, timeout=5, isolation_level=None, check_same_thread=False
        )
        self._capsys = capsys
        self._lines: list[str] = []

    def hold(self, holder: str) -> None:
        # A writer keeps every other connection out. A reader lets them read
        # and begin, and makes their commit busy, as a long read does.
        if self._holder.in_transaction:
            return
        self._holder.execute("BEGIN EXCLUSIVE" if holder == "writer" else "BEGIN")
        self._holder.execute("SELECT * FROM review_preparation_work").fetchall()

    def release(self) -> None:
        if self._holder.in_transaction:
            self._holder.execute("ROLLBACK")

    def close(self) -> None:
        self.release()
        self._holder.close()
        self.root.close()

    def open(self, *, cross_thread: bool = False) -> SQLiteMetadataReportRepository:
        # A real open, whose own reads keep the production busy timeout; only
        # the connection it returns gives up sooner.
        repository = open_repository(
            self.path, authority=self.root.authority, cross_thread=cross_thread
        )
        repository._connection.execute(f"PRAGMA busy_timeout={_TIMEOUT_MILLISECONDS}")
        return repository

    def rows(self, query: str) -> list[tuple[object, ...]]:
        return [tuple(row) for row in self.root._connection.execute(query)]

    def events(self, event: str) -> list[dict[str, object]]:
        self._lines += self._capsys.readouterr().err.splitlines()
        parsed = [json.loads(line) for line in self._lines if line.startswith("{")]
        return [line for line in parsed if line["event"] == event]


@pytest.fixture
def store(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Iterator[_Store]:
    value = _Store(tmp_path / "application.sqlite3", capsys)
    try:
        yield value
    finally:
        value.close()


def _until(condition: Callable[[], object], message: str) -> None:
    deadline = time.monotonic() + 20
    while not condition():
        assert time.monotonic() < deadline, message
        time.sleep(0.02)


def _request_scan(supervisor: ReviewPreparationSupervisor) -> None:
    """Ask as an owner would, again while a lane's own write is in the way."""
    deadline = time.monotonic() + 20
    while True:
        try:
            supervisor.request("primary", "fiction")
            return
        except ReviewPipelineContention:
            assert time.monotonic() < deadline, "the scan was never accepted"
            time.sleep(0.02)


def _refuse(*_: object) -> object:
    raise ReviewPipelineError("parser_refused")


def _pipeline(store: _Store) -> ReviewPreparationPipeline:
    return ReviewPreparationPipeline(
        repository_factory=store.open,
        observation_repository_factory=lambda: store.open(cross_thread=True),
        libraries=(("primary", "fiction", "lib-1", _PRODUCER),),
        discover=lambda *_: (1, "a" * 64, (_entry(),)),
        extract=_refuse,  # type: ignore[arg-type]
        providers=lambda *_: (),
        propose=_refuse,  # type: ignore[arg-type]
        admit=lambda *_: ("no_case", None),
        project=lambda *_: True,
        clock=lambda: int(time.time()),
    )


@pytest.mark.parametrize("holder", _HOLDERS, ids=_HOLDERS)
@pytest.mark.parametrize(
    "step",
    _CLAIMED_STEPS,
    ids=_CLAIMED_STEPS,
)
def test_a_claimed_step_waits_out_a_held_database(
    store: _Store, step: str, holder: str
) -> None:
    """The step's outcome is recorded once the lock clears, exactly once."""
    pipeline = _pipeline(store)
    ran: list[str] = []

    def discover(*_: object) -> tuple[int, str, tuple[CatalogueEntry, ...]]:
        ran.append("discover")
        if step in {"scan_failed", "scan_saved"}:
            store.hold(holder)
        if step == "scan_failed":
            raise ReviewPipelineError("library_unavailable")
        return 1, "a" * 64, (_entry(),)

    def extract(*_: object) -> tuple[str, bool]:
        ran.append("extract")
        if step in {"book_failed", "connection_lost"}:
            store.hold(holder)
        if step == "connection_lost":
            raise TargetConnectionError("unavailable")
        raise ReviewPipelineError("parser_refused")

    def check(_connection: str) -> None:
        if step == "scan_started":
            store.hold(holder)

    retry_questions = pipeline._retry_question_checks

    def questions(*arguments: object) -> None:
        # Recovery asks for every library, a scan start for its own.
        starting = arguments[-1] is not None and "questions" not in ran
        if starting:
            ran.append("questions")
            if step == "questions_checked":
                store.hold(holder)
        retry_questions(*arguments)  # type: ignore[arg-type]
        if starting and step == "scan_read":
            store.hold(holder)

    pipeline._retry_question_checks = questions  # type: ignore[assignment,method-assign]
    pipeline._check_connection = check
    pipeline._discover = discover
    pipeline._extract = extract
    supervisor = ReviewPreparationSupervisor(pipeline)
    supervisor.start()
    try:
        _request_scan(supervisor)
        _until(
            lambda: len(store.events("preparation_claim_contended")) >= 3,
            "the step never met the held database",
        )
        assert len(pipeline.owned_claims) == 1
        assert not pipeline.recovery_required
        store.release()
        if step == "scan_failed":
            _until(
                lambda: (
                    store.rows(
                        "SELECT state,discovery_failure FROM review_preparation_scans"
                    )
                    == [("completed_with_failures", "library_unavailable")]
                ),
                "the scan's failure was never recorded",
            )
        elif step == "connection_lost":
            _until(
                lambda: (
                    store.rows(
                        "SELECT code,state FROM "
                        "review_preparation_connection_conditions"
                    )
                    == [("unavailable", "paused")]
                ),
                "the lost connection was never recorded",
            )
            assert store.rows("SELECT state,attempt FROM review_preparation_work") == [
                ("queued", 0)
            ]
        else:
            _until(
                lambda: (
                    store.rows("SELECT state,failure_code FROM review_preparation_work")
                    == [("failed", "parser_refused")]
                ),
                "the book's outcome was never recorded",
            )
        _until(lambda: not pipeline.owned_claims, "the claim was never released")
        assert ran.count("discover") == 1
        assert ran.count("extract") == (0 if step == "scan_failed" else 1)
        assert not pipeline.recovery_required
        assert pipeline.recovery_incidents == ()
        assert all(thread.is_alive() for thread in supervisor._threads)
    finally:
        store.release()
        supervisor.stop()
    assert store.events("preparation_stopped") == []


@pytest.mark.parametrize("polling", (False, True), ids=("open", "scan_status"))
def test_the_lanes_wait_out_a_database_held_between_jobs(
    store: _Store, monkeypatch: pytest.MonkeyPatch, polling: bool
) -> None:
    """With nothing claimed, a busy open or status read is tried again."""
    pipeline = _pipeline(store)
    supervisor = ReviewPreparationSupervisor(
        pipeline, polling_interval_seconds=60 if polling else None
    )
    event = (
        "preparation_scan_request_contended"
        if polling
        else "preparation_claim_contended"
    )
    # The first connection an open makes keeps SQLite's five seconds; give the
    # whole open the short wait, so the test holds the database for less.
    connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3,
        "connect",
        lambda *args, **kwargs: connect(*args, **{"timeout": 0.02} | kwargs),
    )
    original = SQLiteMetadataReportRepository.claim_review_pipeline_action
    idle = threading.Semaphore(0)

    def claim(repository: SQLiteMetadataReportRepository, at: int) -> object:
        action = original(repository, at)
        if action is None:
            idle.release()
        return action

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "claim_review_pipeline_action", claim
    )
    supervisor.start()
    try:
        for _ in range(2):
            assert idle.acquire(timeout=20)
        # The first scan may have ended by now, and its next status read would
        # wait for the polling interval: have it read again at once.
        with supervisor._schedule_lock:
            store.hold("writer")
            supervisor._next_schedule_at = None
        _until(
            lambda: len(store.events(event)) >= 3,
            "the lanes never met the held database",
        )
        assert not pipeline.recovery_required
        assert all(thread.is_alive() for thread in supervisor._threads)
        store.release()
        _request_scan(supervisor)
        _until(
            lambda: (
                store.rows("SELECT state,failure_code FROM review_preparation_work")
                == [("failed", "parser_refused")]
            ),
            "preparation did not carry on",
        )
        assert not pipeline.recovery_required
        assert pipeline.recovery_incidents == ()
    finally:
        store.release()
        supervisor.stop()
    assert store.events("preparation_stopped") == []


def test_a_start_that_cannot_open_the_database_is_tried_again(store: _Store) -> None:
    """Recovery opens its own connection; a busy open keeps the start pending."""
    pipeline = _pipeline(store)
    opened: list[bool] = []

    def factory() -> SQLiteMetadataReportRepository:
        opened.append(True)
        if len(opened) <= 2:
            raise DatabaseBusyError()
        return store.open()

    pipeline._repository_factory = factory
    supervisor = ReviewPreparationSupervisor(pipeline)
    supervisor.start()
    try:
        _request_scan(supervisor)
        _until(
            lambda: (
                store.rows("SELECT state,failure_code FROM review_preparation_work")
                == [("failed", "parser_refused")]
            ),
            "preparation did not carry on",
        )
        assert not pipeline.recovery_required
    finally:
        supervisor.stop()
    assert len(store.events("preparation_start_contended")) == 2
    assert store.events("preparation_stopped") == []


@pytest.mark.parametrize("dormant", (False, True), ids=("start", "dormant"))
def test_a_start_that_cannot_open_its_reader_is_tried_again(
    store: _Store, dormant: bool
) -> None:
    """The connection the pages read through is opened by the pending start."""
    pipeline = _pipeline(store)
    opened: list[bool] = []

    def factory() -> SQLiteMetadataReportRepository:
        opened.append(True)
        if len(opened) <= 2:
            raise DatabaseBusyError()
        return store.open(cross_thread=True)

    pipeline._observation_repository_factory = factory
    supervisor = ReviewPreparationSupervisor(pipeline)
    if dormant:
        supervisor.start_dormant()
        supervisor.admit()
    else:
        supervisor.start()
    try:
        _until(lambda: len(opened) == 3, "the reader was never opened")
        _request_scan(supervisor)
        _until(
            lambda: (
                store.rows("SELECT state,failure_code FROM review_preparation_work")
                == [("failed", "parser_refused")]
            ),
            "preparation did not carry on",
        )
        assert not pipeline.recovery_required
    finally:
        supervisor.stop()
    assert len(opened) == 3
    assert len(store.events("preparation_start_contended")) == 2
    assert store.events("preparation_stopped") == []


_FAULTS = {
    "busy_snapshot": sqlite3.SQLITE_BUSY_SNAPSHOT,
    "locked": sqlite3.SQLITE_LOCKED,
    "ioerr": sqlite3.SQLITE_IOERR,
    "busy_unreleased": sqlite3.SQLITE_BUSY,
}


def _error(code: int) -> sqlite3.OperationalError:
    error = sqlite3.OperationalError("private database text")
    error.sqlite_errorcode = code
    return error


@pytest.mark.parametrize("fault", tuple(_FAULTS), ids=tuple(_FAULTS))
@pytest.mark.parametrize(
    "step",
    ("scan_failed", "book_failed", "connection_lost"),
    ids=("scan_failed", "book_failed", "connection_lost"),
)
def test_any_other_failure_to_record_an_outcome_stops_once_and_says_so(
    store: _Store, monkeypatch: pytest.MonkeyPatch, step: str, fault: str
) -> None:
    """Only a plain busy result proven released is waited out (ADR-0078)."""
    pipeline = _pipeline(store)
    if step == "scan_failed":

        def refuse(*_: object) -> tuple[int, str, tuple[CatalogueEntry, ...]]:
            raise ReviewPipelineError("library_unavailable")

        pipeline._discover = refuse
    elif step == "connection_lost":

        def lose(*_: object) -> tuple[str, bool]:
            raise TargetConnectionError("unavailable")

        pipeline._extract = lose
    prefix = (
        "defer_for_target_connection_"
        if step == "connection_lost"
        else "fail_review_pipeline_action_"
    )
    commit = TransactionScope.commit
    started = TransactionScope.started

    def settles(scope: TransactionScope) -> bool:
        return scope._savepoint.startswith(prefix)

    def failing(scope: TransactionScope, **kwargs: object) -> None:
        if settles(scope):
            raise _error(_FAULTS[fault])
        commit(scope, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(TransactionScope, "commit", failing)
    if fault == "busy_unreleased":
        monkeypatch.setattr(
            TransactionScope,
            "started",
            property(lambda scope: settles(scope) or started.fget(scope)),
        )
    supervisor = ReviewPreparationSupervisor(pipeline)
    supervisor.start()
    try:
        _request_scan(supervisor)
        _until(lambda: pipeline.recovery_required, "preparation did not stop")
        _until(
            lambda: not any(thread.is_alive() for thread in supervisor._threads),
            "the lanes did not end",
        )
    finally:
        supervisor.stop()
    (incident,) = pipeline.recovery_incidents
    assert store.events("preparation_stopped") == [
        {
            "attempt": 1,
            "code": {
                "scan_failed": "unknown",
                "book_failed": "parser_refused",
                "connection_lost": "unknown",
            }[step],
            "event": "preparation_stopped",
            "level": "warning",
            "reference": incident.diagnostic_reference,
            "settlement_code": "persistence",
            "sqlite_error_code": _FAULTS[fault],
            "stage": "discovery" if step == "scan_failed" else "extraction",
        }
    ]
    assert len(pipeline.owned_claims) == 1


@pytest.mark.parametrize("step", ("open", "scan_status"), ids=("open", "scan_status"))
def test_any_other_failure_between_jobs_stops_and_says_so(
    store: _Store, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    pipeline = _pipeline(store)
    supervisor = ReviewPreparationSupervisor(
        pipeline, polling_interval_seconds=60 if step == "scan_status" else None
    )
    broken = threading.Event()
    begin = TransactionScope.begin

    def failing(scope: TransactionScope) -> None:
        if broken.is_set() and scope._savepoint.startswith("review_pipeline_status_"):
            raise _error(sqlite3.SQLITE_IOERR)
        begin(scope)

    def factory() -> SQLiteMetadataReportRepository:
        if broken.is_set() and step == "open":
            raise MetadataReportError("database is unavailable or incompatible") from (
                _error(sqlite3.SQLITE_IOERR)
            )
        return store.open()

    monkeypatch.setattr(TransactionScope, "begin", failing)
    pipeline._repository_factory = factory
    supervisor.start()
    try:
        broken.set()
        _until(lambda: pipeline.recovery_required, "preparation did not stop")
        _until(
            lambda: not any(thread.is_alive() for thread in supervisor._threads),
            "the lanes did not end",
        )
    finally:
        supervisor.stop()
    stops = store.events("preparation_stopped")
    # One line for each lane that stopped, each with its own incident.
    assert len(stops) == len(pipeline.recovery_incidents) >= 1
    assert {
        (
            stop["code"],
            stop["stage"],
            stop["settlement_code"],
            stop["sqlite_error_code"],
        )
        for stop in stops
    } == {("persistence", "discovery", None, sqlite3.SQLITE_IOERR)}


@pytest.mark.parametrize("step", ("recover_review_pipeline", "drain_library_additions"))
def test_a_start_that_fails_for_good_says_which_database_error(
    store: _Store, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    pipeline = _pipeline(store)
    commit = TransactionScope.commit

    def failing(scope: TransactionScope, **kwargs: object) -> None:
        if scope._savepoint.startswith(step):
            raise _error(sqlite3.SQLITE_IOERR)
        commit(scope, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(TransactionScope, "commit", failing)
    supervisor = ReviewPreparationSupervisor(pipeline)
    with pytest.raises(ReviewPipelineError, match="persistence"):
        supervisor.start()
    assert pipeline.recovery_required
    (stop,) = store.events("preparation_stopped")
    assert (stop["code"], stop["stage"], stop["sqlite_error_code"]) == (
        "persistence",
        "discovery",
        sqlite3.SQLITE_IOERR,
    )


@pytest.mark.parametrize("holder", ("exclusive", "none"), ids=("held", "free"))
def test_only_a_busy_open_of_a_live_store_is_worth_trying_again(
    store: _Store, monkeypatch: pytest.MonkeyPatch, holder: str
) -> None:
    """A busy read inside an open arrives wrapped in another store's error."""
    connect = sqlite3.connect
    monkeypatch.setattr(
        sqlite3,
        "connect",
        lambda *args, **kwargs: connect(*args, **{"timeout": 0.02} | kwargs),
    )
    if holder == "exclusive":
        store.hold("writer")
        with pytest.raises(DatabaseBusyError):
            open_repository(store.path, authority=store.root.authority)
    else:

        def broken(_: ReviewerAccessStore) -> object:
            raise ReviewerAccessStoreError("unavailable") from _error(
                sqlite3.SQLITE_IOERR
            )

        monkeypatch.setattr(ReviewerAccessStore, "snapshot", broken)
        with pytest.raises(MetadataReportError) as raised:
            open_repository(store.path, authority=store.root.authority)
        assert not isinstance(raised.value, DatabaseBusyError)


def test_a_busy_first_open_of_a_store_is_still_refused(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a live store's own connections are worth trying again."""
    store.root.close()
    connect = sqlite3.connect
    with monkeypatch.context() as patched:
        patched.setattr(
            sqlite3,
            "connect",
            lambda *args, **kwargs: connect(*args, **{"timeout": 0.02} | kwargs),
        )
        store.hold("writer")
        with pytest.raises(MetadataReportError) as raised:
            open_repository(store.path)
        assert not isinstance(raised.value, DatabaseBusyError)
        store.release()
    store.root = open_repository(store.path)
