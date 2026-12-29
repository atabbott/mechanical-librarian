"""Real SQLite claims remain owned across committed handoff and failed settlement."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TypeVar, cast

import pytest

from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.operation_admission import OperationAdmission
from mechanical_librarian.application.review_pipeline import (
    PipelineAction,
    ReviewPipelineError,
    ReviewPipelineRepository,
    ReviewPreparationPipeline,
)
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from mechanical_librarian.domain.preparation_presentation import (
    PreparationRunState,
    PreparationTrigger,
)
from tests.support.review_cases import _report

_PRODUCER = "f" * 64
_T = TypeVar("_T")


@pytest.fixture
def root(
    tmp_path: Path, request: pytest.FixtureRequest
) -> Iterator[SQLiteMetadataReportRepository]:
    repository = open_repository(tmp_path / "application.sqlite3")
    report = _report()
    repository.request_review_scan("primary", "fiction", "lib-1", _PRODUCER, 1)
    discovery = repository.claim_review_pipeline_action(2)
    assert discovery is not None
    repository.complete_review_discovery(
        discovery,
        1,
        "a" * 64,
        tuple(
            CatalogueEntry(
                "primary",
                "fiction",
                "lib-1",
                f"item-{index}",
                1,
                "Synthetic work",
                ("Example Author",),
                True,
                False,
                "singular-supported",
                report.file.identity,
                "/item-1.epub",
                "epub",
                "books",
            )
            for index in range(1, getattr(request, "param", 1) + 1)
        ),
        3,
    )
    try:
        yield repository
    finally:
        repository.close()


def _pipeline(
    root: SQLiteMetadataReportRepository,
    path: Path,
    *,
    busy_milliseconds: int | None = None,
    opened: list[SQLiteMetadataReportRepository] | None = None,
    admission: OperationAdmission | None = None,
) -> ReviewPreparationPipeline:
    def extract(repository: ReviewPipelineRepository, _: PipelineAction, __: bool):
        concrete = cast("SQLiteMetadataReportRepository", repository)
        report = _report()
        concrete.publish(report, lambda: True)
        return report.report_id, False

    def factory() -> SQLiteMetadataReportRepository:
        repository = open_repository(
            path, authority=root.authority, admission=admission
        )
        if busy_milliseconds is not None:
            repository._connection.execute(f"PRAGMA busy_timeout={busy_milliseconds}")
        if opened is not None:
            opened.append(repository)
        return repository

    return ReviewPreparationPipeline(
        repository_factory=factory,
        libraries=(("primary", "fiction", "lib-1", _PRODUCER),),
        discover=lambda *_: (_ for _ in ()).throw(AssertionError()),
        extract=extract,
        providers=lambda *_: (),
        propose=lambda *_: (_ for _ in ()).throw(AssertionError()),
        admit=lambda *_: ("no_case", None),
        project=lambda *_: True,
        clock=lambda: 10,
        admission=admission,
    )


def _refuse_writes(repository: ReviewPipelineRepository) -> None:
    """Make each later write of this connection fail for good (`SQLITE_READONLY`).

    A database another connection holds is waited out instead (#2963).
    """
    concrete = cast("SQLiteMetadataReportRepository", repository)
    concrete._connection.execute("PRAGMA query_only=ON")


@pytest.mark.parametrize("boundary", ("notification", "dwell", "outbox"))
def test_committed_successor_is_settled_instead_of_completed_predecessor(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    boundary: str,
) -> None:
    path = tmp_path / "application.sqlite3"
    pipeline = _pipeline(root, path)

    def fail(*_: object) -> None:
        raise RuntimeError("private post-commit value")

    if boundary == "notification":
        pipeline.attach_updates(fail)
    elif boundary == "dwell":
        pipeline._cooperative_wait = fail
    else:
        pipeline._after_advance = fail
    assert pipeline.run_next()
    stage, state, report_id, attempt = root._connection.execute(
        "SELECT stage,state,report_id,attempt FROM review_preparation_work"
    ).fetchone()
    assert stage == "provider"
    assert state == ("queued" if boundary == "outbox" else "failed")
    assert report_id == _report().report_id
    assert attempt == 1
    assert pipeline.owned_claims == ()
    assert not pipeline.recovery_required


def test_refused_parser_settlement_retains_claim_and_stops_admission(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "application.sqlite3"
    pipeline = _pipeline(root, path)

    def refuse(repository: ReviewPipelineRepository, *_: object):
        _refuse_writes(repository)
        raise ReviewPipelineError("parser_refused", root="private input path")

    pipeline._extract = refuse
    with pytest.raises(ReviewPipelineError, match="persistence"):
        pipeline.run_next()
    assert pipeline.recovery_required
    assert len(pipeline.owned_claims) == 1
    owned = pipeline.owned_claims[0]
    assert owned.stage == "extraction" and owned.attempt == 1
    (incident,) = pipeline.recovery_incidents
    assert incident.code == "parser_refused"
    assert incident.settlement_code == "persistence"
    assert incident.scope == "runtime"
    assert "private" not in str(incident.to_data())
    assert root._connection.execute(
        "SELECT stage,state,attempt FROM review_preparation_work"
    ).fetchone() == ("extraction", "running", 1)
    pipeline.resume_claiming()
    assert not pipeline.run_next()
    assert pipeline.owned_claims == (owned,)
    (line,) = capsys.readouterr().err.splitlines()
    assert json.loads(line) == {
        "attempt": 1,
        "code": "parser_refused",
        "event": "preparation_stopped",
        "level": "warning",
        "reference": incident.diagnostic_reference,
        "settlement_code": "persistence",
        "sqlite_error_code": sqlite3.SQLITE_READONLY,
        "stage": "extraction",
    }


def test_unsettled_committed_successor_restarts_without_repeating_extraction(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
) -> None:
    path = tmp_path / "application.sqlite3"
    opened: list[SQLiteMetadataReportRepository] = []
    pipeline = _pipeline(root, path, opened=opened)
    extracted: list[bool] = []
    original = pipeline._extract

    def extract(*args):
        extracted.append(True)
        return original(*args)

    def interrupted_dwell() -> None:
        _refuse_writes(opened[-1])
        raise RuntimeError("private notification payload")

    pipeline._extract = extract
    pipeline._cooperative_wait = interrupted_dwell
    with pytest.raises(ReviewPipelineError, match="persistence"):
        pipeline.run_next()
    (owned,) = pipeline.owned_claims
    assert owned.stage == "provider" and owned.attempt == 1
    assert root._connection.execute(
        "SELECT stage,state,attempt,report_id FROM review_preparation_work"
    ).fetchone() == ("provider", "running", 1, _report().report_id)
    assert extracted == [True]
    assert pipeline.recovery_required
    restarted = _pipeline(root, path)
    restarted._extract = lambda *_: (_ for _ in ()).throw(
        AssertionError("committed extraction must not repeat")
    )
    providers: list[str] = []

    def record_provider(_, report):
        providers.append(report)
        return ()

    restarted._providers = record_provider
    restarted.recover()
    assert restarted.run_next(maximum_actions=1)
    assert providers == [_report().report_id]
    assert root._connection.execute(
        "SELECT stage,state,attempt,report_id FROM review_preparation_work"
    ).fetchone() == ("proposal", "queued", 0, _report().report_id)
    assert not restarted.recovery_required
    assert restarted.owned_claims == ()


@pytest.mark.parametrize("terminal", (False, True))
def test_publication_commit_transfers_owner_before_aggregate_readback(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal: bool,
) -> None:
    pipeline = _pipeline(root, tmp_path / "application.sqlite3")

    def extract(
        repository: ReviewPipelineRepository, action: PipelineAction, claim_next: bool
    ):
        concrete = cast("SQLiteMetadataReportRepository", repository)
        report = _report()

        def readback(_: str) -> str:
            if terminal:
                assert pipeline.owned_claims == ()
            else:
                (owned,) = pipeline.owned_claims
                assert owned.stage == "proposal"
                assert owned.report_id == report.report_id
            raise RuntimeError("private aggregate readback failure")

        monkeypatch.setattr(concrete._reports, "get", readback)
        concrete.publish(
            report,
            lambda: True,
            after_publication=lambda *_: (
                concrete.complete_review_extraction_publication(
                    action,
                    report.report_id,
                    10,
                    provider_failure_code="evidence_only" if terminal else None,
                    claim_next=claim_next,
                )
            ),
        )
        raise AssertionError("readback must fail after ownership transfers")

    pipeline._extract = extract
    assert pipeline.run_next()
    assert pipeline.owned_claims == ()
    assert not pipeline.recovery_required
    assert root._connection.execute(
        "SELECT stage,state,report_id FROM review_preparation_work"
    ).fetchone() == (
        "complete" if terminal else "proposal",
        "complete" if terminal else "failed",
        _report().report_id,
    )


@pytest.mark.parametrize("boundary", ["parser", "currentness"])
def test_stop_before_publication_commits_checkpoint_without_successor_claim(
    root: SQLiteMetadataReportRepository, tmp_path: Path, boundary: str
) -> None:
    import threading

    pipeline = _pipeline(root, tmp_path / "application.sqlite3")
    reached = threading.Event()
    proceed = threading.Event()
    failures: list[BaseException] = []
    extractions: list[str] = []

    def wait() -> None:
        reached.set()
        assert proceed.wait(5)

    def extract(repository, action, claim_next):
        extractions.append(action.action_id)
        if boundary == "parser":
            wait()
        report = _report()

        def currentness() -> bool:
            # External currentness must not hold the publication claim gate.
            assert pipeline._claim_lock.acquire(blocking=False)
            pipeline._claim_lock.release()
            if boundary == "currentness":
                wait()
            return True

        repository.publish(
            report,
            currentness,
            after_publication=lambda *_: (
                repository.complete_review_extraction_publication(
                    action, report.report_id, 10, claim_next=claim_next
                )
            ),
        )
        return report.report_id, True

    pipeline._extract = extract

    def run() -> None:
        try:
            pipeline.run_next()
        except BaseException as error:
            failures.append(error)

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert reached.wait(5)
        pipeline.stop_for_recovery("persistence")
    finally:
        proceed.set()
        worker.join(5)
    assert not worker.is_alive()
    assert failures == []
    assert len(extractions) == 1
    assert pipeline.recovery_required
    assert pipeline.owned_claims == ()
    assert root._connection.execute(
        "SELECT stage,state,attempt,report_id FROM review_preparation_work"
    ).fetchone() == ("proposal", "queued", 0, _report().report_id)
    assert not pipeline.run_next()
    restarted = _pipeline(root, tmp_path / "application.sqlite3")
    restarted.recover()
    restarted._extract = lambda *_: (_ for _ in ()).throw(
        AssertionError("repeated extraction")
    )
    assert restarted.run_next(maximum_actions=1)
    assert len(extractions) == 1


@pytest.mark.parametrize("root", [3], indirect=True)
@pytest.mark.parametrize("blocked_settlement", [False, True])
def test_two_real_lanes_stop_with_exact_failed_owner_and_drain_other_checkpoint(
    root: SQLiteMetadataReportRepository, tmp_path: Path, blocked_settlement: bool
) -> None:
    import asyncio
    import threading
    from dataclasses import replace

    from mechanical_librarian.application.live_updates import LiveUpdateChannel
    from mechanical_librarian.domain.metadata_report import MetadataReport

    path = tmp_path / "application.sqlite3"
    pipeline = _pipeline(root, path)
    updates = LiveUpdateChannel()
    broken = updates.subscribe()
    healthy = updates.subscribe(0)
    failed_wakes: list[bool] = []
    healthy_wakes: list[bool] = []
    closed_loop = asyncio.new_event_loop()
    closed_loop.close()

    def wake_closed_loop() -> None:
        failed_wakes.append(True)
        closed_loop.call_soon_threadsafe(lambda: None)

    broken.wake_with(wake_closed_loop)
    healthy.wake_with(lambda: healthy_wakes.append(True))
    pipeline.attach_updates(updates.publish)
    initial_failed_wakes = len(failed_wakes)
    both = threading.Barrier(2)
    stopped = threading.Event()
    refused: list[int] = []
    executions: list[str] = []
    failures: list[BaseException] = []

    def extract(repository, action, claim_next):
        executions.append(action.item_id)
        both.wait(timeout=5)
        if blocked_settlement and action.item_id == "item-1":
            _refuse_writes(repository)
            refused.append(threading.get_ident())
            raise ReviewPipelineError("parser_refused")
        assert action.item_id in {"item-1", "item-2"}
        if blocked_settlement:
            assert stopped.wait(5)
        original = _report()
        report = MetadataReport.create(
            target=replace(original.target, item=action.item_id),
            file=original.file,
            local_claims=original.local_claims,
            local_reasons=original.local_reasons,
            providers=(),
        )
        repository.publish(
            report,
            lambda: True,
            after_publication=(
                lambda *_: repository.complete_review_extraction_publication(
                    action, report.report_id, 10, claim_next=claim_next
                )
            )
            if blocked_settlement
            else None,
        )
        return report.report_id, blocked_settlement

    pipeline._extract = extract

    def run() -> None:
        try:
            pipeline.run_next(maximum_actions=64 if blocked_settlement else 1)
        except BaseException as error:
            failures.append(error)
        finally:
            if threading.get_ident() in refused:
                stopped.set()

    workers = [threading.Thread(target=run) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(10)
    assert not any(worker.is_alive() for worker in workers)
    assert len(failed_wakes) > initial_failed_wakes
    assert healthy_wakes and healthy.take()[-1].sequence > 0
    updates.close()
    assert broken.closed and healthy.closed
    assert sorted(executions) == ["item-1", "item-2"]
    if not blocked_settlement:
        assert failures == []
        assert not pipeline.recovery_required and not pipeline.owned_claims
        assert root._connection.execute(
            "SELECT item_id,stage,state,attempt FROM review_preparation_work ORDER BY item_id"
        ).fetchall() == [
            ("item-1", "provider", "queued", 0),
            ("item-2", "provider", "queued", 0),
            ("item-3", "extraction", "queued", 0),
        ]
        return
    assert len(failures) == 1
    assert isinstance(failures[0], ReviewPipelineError)
    assert str(failures[0]) == "persistence"
    assert pipeline.recovery_required
    (owned,) = pipeline.owned_claims
    assert (owned.item_id, owned.stage, owned.attempt) == ("item-1", "extraction", 1)
    assert root._connection.execute(
        "SELECT item_id,stage,state,attempt FROM review_preparation_work ORDER BY item_id"
    ).fetchall() == [
        ("item-1", "extraction", "running", 1),
        ("item-2", "proposal", "queued", 0),
        ("item-3", "extraction", "queued", 0),
    ]
    (incident,) = pipeline.recovery_incidents
    assert (incident.code, incident.settlement_code) == (
        "parser_refused",
        "persistence",
    )
    pipeline.resume_claiming()
    assert not pipeline.run_next()
    restarted = _pipeline(root, path)
    restarted.recover()
    assert root._connection.execute(
        "SELECT item_id,stage,state,attempt FROM review_preparation_work ORDER BY item_id"
    ).fetchall() == [
        ("item-1", "extraction", "queued", 1),
        ("item-2", "proposal", "queued", 0),
        ("item-3", "extraction", "queued", 0),
    ]
    assert executions.count("item-2") == 1


@pytest.mark.parametrize(
    "boundary",
    ["aggregate", "application", "close", "parse", "audio_recovery", "release"],
)
@pytest.mark.parametrize("terminal", [False, True])
def test_actual_report_application_and_stage_faults_use_committed_owner(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    boundary: str,
    terminal: bool,
) -> None:
    import threading

    from mechanical_librarian.adapters.persistence.metadata_reports import (
        NonClosingRepository,
    )
    from mechanical_librarian.application.catalogue import CatalogueReader
    from mechanical_librarian.application.configuration import (
        ApplicationConfiguration,
        LibraryConfiguration,
        MediaMountConfiguration,
        ReportLimits,
        TargetConnectionConfiguration,
    )
    from mechanical_librarian.application.metadata_report import (
        GenerateMetadataReport,
        InspectionResult,
        TargetFile,
        TargetSnapshot,
    )
    from mechanical_librarian.application.provider_recovery_evidence import (
        ProviderFailureObserver,
    )
    from mechanical_librarian.application.review_pipeline_stages import (
        ReviewPipelineStages,
    )
    from mechanical_librarian.domain.audio_inspection import AudioTrackDigest
    from mechanical_librarian.domain.metadata_report import MetadataReport
    from tests.support.metadata_report_doubles import (
        FakeAudioInspector,
        FakeInspector,
        FakeTarget,
        audio_result,
    )

    pipeline = _pipeline(root, tmp_path / "application.sqlite3")
    published: list[str] = []
    hit: list[str] = []
    inspectors: list[FakeInspector] = []

    def fail() -> None:
        assert pipeline._claim_lock.locked() is (boundary == "release")
        if terminal:
            assert pipeline.owned_claims == ()
        else:
            (owned,) = pipeline.owned_claims
            assert owned.stage == "proposal"
            assert owned.report_id == published[0]
        hit.append(boundary)
        raise RuntimeError("private fault value")

    def generate(action, claim_next, repository):
        audio = boundary == "audio_recovery"
        selected = TargetFile(
            action.file_identity,
            "book.m4b" if audio else "book.epub",
            "m4b" if audio else "epub",
        )
        snapshot = TargetSnapshot(
            "audiobook" if audio else "ebook", "Synthetic work", (selected,)
        )
        inspector = FakeInspector(InspectionResult("c" * 64, ()))
        inspectors.append(inspector)
        borrowed = NonClosingRepository(repository)

        def receipt(_bound, report):
            published.append(report.report_id)
            repository.complete_review_extraction_publication(
                action,
                report.report_id,
                10,
                provider_failure_code="evidence_only" if terminal else None,
                claim_next=claim_next,
            )

        if boundary == "aggregate":
            monkeypatch.setattr(repository._reports, "get", lambda _: fail())
        elif boundary == "application":
            monkeypatch.setattr(borrowed, "get", lambda _: fail())
        elif boundary == "close":
            monkeypatch.setattr(borrowed, "close", fail)
        if boundary == "release":
            from mechanical_librarian.adapters.persistence.transactions import (
                TransactionScope,
            )

            release = TransactionScope._release_admission
            fired = False

            def release_once(scope) -> None:
                nonlocal fired
                release(scope)
                if not fired and scope._savepoint.startswith("publish_"):
                    fired = True
                    fail()

            monkeypatch.setattr(TransactionScope, "_release_admission", release_once)
        service = GenerateMetadataReport(
            target=FakeTarget([snapshot] * 4),
            inspector=inspector,
            repository_factory=lambda: borrowed,
            providers=(),
            connection=TargetConnectionConfiguration(
                "primary", "https://example.invalid", "/private/target"
            ),
            library=LibraryConfiguration(
                "fiction",
                "primary",
                "lib-1",
                "audiobook" if audio else "ebook",
                "books",
                (),
            ),
            mount=MediaMountConfiguration("books", "/media", "/library", True),
            limits=ReportLimits(),
            audio_inspector=FakeAudioInspector(
                audio_result(
                    tracks=(
                        AudioTrackDigest(
                            1, action.file_identity, "d" * 64, "m4b", "book.m4b"
                        ),
                    )
                )
            )
            if audio
            else None,
            publication_receipt=receipt,
        )
        serialized = service.run(action.item_id, 0, action.file_identity)
        if boundary == "parse":
            monkeypatch.setattr(MetadataReport, "from_json", lambda _: fail())
        return serialized

    def unused(*_args, **_kwargs):
        raise AssertionError("unrelated stage")

    stages = ReviewPipelineStages(
        configuration=ApplicationConfiguration((), (), (), ()),
        catalogue=unused,
        catalogue_reader=cast(CatalogueReader, None),
        probe_connection=unused,
        connections=frozenset(),
        repository_factory=unused,
        recover_artifacts=lambda: None,
        generate_report=generate,
        create_proposal_set=unused,
        admit_review_case=unused,
        cover_considerations=unused,
        recovery_observer=cast(ProviderFailureObserver, None),
        drain_outbox=unused,
        discovery_lock=threading.Lock(),
        clock=lambda: 10,
    )
    monkeypatch.setattr(stages, "_require_eligible_entry", lambda _: None)
    if boundary == "audio_recovery":
        monkeypatch.setattr(stages, "_record_recovery", lambda _: fail())
    pipeline._extract = stages.extract
    assert pipeline.run_next()
    assert hit == [boundary]
    assert len(published) == 1
    assert pipeline.owned_claims == ()
    assert not pipeline.recovery_required
    assert not pipeline._claim_lock.locked()
    assert root._connection.execute(
        "SELECT stage,state,report_id FROM review_preparation_work"
    ).fetchone() == (
        "complete" if terminal else "proposal",
        "complete" if terminal else "failed",
        published[0],
    )
    assert inspectors[0].inspections == (0 if boundary == "audio_recovery" else 1)


@pytest.mark.parametrize("root", [3], indirect=True)
def test_publication_gate_and_existing_output_writer_cannot_invert_locks(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    from mechanical_librarian.adapters.persistence.transactions import TransactionScope

    path = tmp_path / "application.sqlite3"
    pipeline = _pipeline(root, path)
    first = root.claim_review_pipeline_action(4)
    second = root.claim_review_pipeline_action(4)
    assert first is not None and second is not None
    report = _report()
    root.publish(report, lambda: True)
    publisher_open = threading.Event()
    writer_ready = threading.Event()
    publication_waiting = threading.Event()
    failures: list[BaseException] = []
    begin = TransactionScope.begin

    def begin_scope(scope) -> None:
        if (
            threading.current_thread().name == "publication"
            and scope._savepoint.startswith("publish_")
        ):
            assert pipeline._claim_lock.locked()
            publication_waiting.set()
        begin(scope)

    monkeypatch.setattr(TransactionScope, "begin", begin_scope)

    def writer() -> None:
        repository = open_repository(path, authority=root.authority)
        repository.bind_review_pipeline_owner(
            pipeline._own, pipeline._publication_claim_guard
        )
        pipeline._own(first)
        try:
            assert publisher_open.wait(5)
            repository.begin_review_pipeline_output()
            writer_ready.set()
            assert publication_waiting.wait(5)
            assert (
                pipeline._advance(repository, first, report.report_id, claim_next=True)
                is None
            )
        except BaseException as error:
            failures.append(error)
        finally:
            repository.bind_review_pipeline_owner(None)
            repository.close()

    def publisher() -> None:
        repository = open_repository(path, authority=root.authority)
        repository.bind_review_pipeline_owner(
            pipeline._own, pipeline._publication_claim_guard
        )
        pipeline._own(second)
        publisher_open.set()
        try:
            assert writer_ready.wait(5)
            repository.publish(
                report,
                lambda: True,
                after_publication=lambda *_: (
                    repository.complete_review_extraction_publication(
                        second, report.report_id, 10, claim_next=True
                    )
                ),
            )
        except BaseException as error:
            failures.append(error)
        finally:
            repository.bind_review_pipeline_owner(None)
            repository.close()

    # Openers acquire the root's physical lock too. Start the publication
    # connection before the output writer owns that lock on Linux.
    workers = [
        threading.Thread(target=writer, name="writer"),
        threading.Thread(target=publisher, name="publication"),
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(10)
    assert not any(worker.is_alive() for worker in workers)
    assert failures == []
    assert publication_waiting.is_set()
    assert not pipeline._claim_lock.locked()
    assert not pipeline.recovery_required


def test_publication_winning_gate_transfers_owner_before_stop_linearizes(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    pipeline = _pipeline(root, tmp_path / "application.sqlite3")
    stop_started = threading.Event()
    stopped = threading.Event()
    transferred = threading.Event()
    original_owner = pipeline._own
    observed: list[PipelineAction | None] = []
    failures: list[BaseException] = []

    def own(action) -> None:
        original_owner(action)
        if action is not None and action.stage == "proposal":
            assert not pipeline.recovery_required
            observed.append(action)
            transferred.set()

    monkeypatch.setattr(pipeline, "_own", own)

    def stop() -> None:
        stop_started.set()
        pipeline.stop_for_recovery("persistence")
        assert transferred.is_set()
        stopped.set()

    stopper = threading.Thread(target=stop)

    def extract(repository, action, claim_next):
        report = _report()

        def receipt(*_):
            assert pipeline._claim_lock.locked()
            stopper.start()
            assert stop_started.wait(5)
            assert not stopped.is_set()
            repository.complete_review_extraction_publication(
                action, report.report_id, 10, claim_next=claim_next
            )

        repository.publish(report, lambda: True, after_publication=receipt)
        assert stopped.wait(5)
        raise KeyboardInterrupt()

    pipeline._extract = extract
    try:
        pipeline.run_next()
    except BaseException as error:
        failures.append(error)
    finally:
        stopper.join(5)
    assert not stopper.is_alive()
    assert len(failures) == 1 and isinstance(failures[0], KeyboardInterrupt)
    assert pipeline.owned_claims == tuple(observed)
    assert len(observed) == 1
    assert pipeline.recovery_required
    assert not pipeline._claim_lock.locked()
    assert root._connection.execute(
        "SELECT stage,state,attempt,report_id FROM review_preparation_work"
    ).fetchone() == ("proposal", "running", 1, _report().report_id)


@pytest.mark.parametrize("dormant", [False, True])
@pytest.mark.parametrize("boundary", ["observation", "recovery"])
def test_actual_supervisor_startup_failure_latches_closed_admission(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    dormant: bool,
    boundary: str,
) -> None:
    from mechanical_librarian.application.review_pipeline import (
        ReviewPreparationSupervisor,
    )

    path = tmp_path / "application.sqlite3"
    pipeline = _pipeline(root, path)
    pipeline._observation_repository_factory = lambda: open_repository(
        path, authority=root.authority, cross_thread=True
    )
    before = root._connection.execute(
        "SELECT stage,state,attempt FROM review_preparation_work"
    ).fetchall()

    def fail(*_args):
        raise RuntimeError("private startup failure detail")

    if boundary == "observation":
        pipeline._observation_repository_factory = fail
    else:
        monkeypatch.setattr(
            SQLiteMetadataReportRepository, "recover_review_pipeline", fail
        )
    supervisor = ReviewPreparationSupervisor(pipeline)
    try:
        if dormant and boundary == "recovery":
            supervisor.start_dormant()
            supervisor.admit()
            assert pipeline._recovery_stop.wait(5)
        else:
            with pytest.raises((ReviewPipelineError, RuntimeError)):
                (supervisor.start_dormant if dormant else supervisor.start)()
        assert supervisor.recovery_required
        if dormant and boundary == "recovery":
            assert supervisor._startup_ready.wait(5)

        def no_check(*_args):
            pytest.fail(
                "failed startup must refuse before opening a repository or probing"
            )

        pipeline._repository_factory = no_check
        pipeline._check_connection = no_check
        with pytest.raises(ReviewPipelineError, match="^unavailable$"):
            supervisor.check_connection("primary")
        supervisor.resume_admission()
        assert not pipeline.run_next()
        assert pipeline.owned_claims == ()
        assert (
            root._connection.execute(
                "SELECT stage,state,attempt FROM review_preparation_work"
            ).fetchall()
            == before
        )
        assert pipeline.recovery_incidents
        for incident in pipeline.recovery_incidents:
            assert incident.stage == "discovery"
            assert incident.code == "persistence"
            assert incident.scope == "runtime"
            assert "private" not in str(incident.to_data())
    finally:
        supervisor.stop()


@pytest.mark.parametrize("sources_changed", (False, True), ids=["same", "changed"])
def test_a_settings_save_leaves_a_book_to_the_worker_still_reading_it(
    root: SQLiteMetadataReportRepository, tmp_path: Path, sources_changed: bool
) -> None:
    """The next runtime recovers only once the previous one's lanes have ended,
    so the book keeps its one attempt (#2626) and one claim (#2632)."""
    import threading

    from mechanical_librarian.application.review_pipeline import (
        ReviewPreparationSupervisor,
    )

    path = tmp_path / "application.sqlite3"
    admission = OperationAdmission()
    reading, release, recovered, advanced = (threading.Event() for _ in range(4))
    claims: list[tuple[str, PipelineAction]] = []

    def supervisor(name: str, producer: str) -> ReviewPreparationSupervisor:
        pipeline = _pipeline(root, path, admission=admission)
        pipeline._libraries = {("primary", "fiction"): ("lib-1", producer)}
        pipeline._observation_repository_factory = lambda: open_repository(
            path, authority=root.authority, cross_thread=True, admission=admission
        )
        original, recover = pipeline._extract, pipeline.recover

        def extract(repository, action: PipelineAction, claim_next: bool):
            claims.append((name, action))
            if name == "previous":
                reading.set()
                assert release.wait(5)
            else:
                advanced.set()
            return original(repository, action, claim_next)

        def providers(*_: object) -> tuple[()]:
            if name == "next":
                advanced.set()
            return ()

        def recovering() -> None:
            recover()
            if name == "next":
                recovered.set()

        pipeline._extract = extract
        pipeline._providers = providers
        pipeline._discover = lambda *_: (1, "a" * 64, (_catalogue_entry(),))
        pipeline.recover = recovering  # type: ignore[method-assign]
        return ReviewPreparationSupervisor(pipeline)

    def work() -> tuple[object, ...]:
        row = root._connection.execute(
            "SELECT stage,state,attempt FROM review_preparation_work"
        ).fetchone()
        return cast("tuple[object, ...]", row)

    previous = supervisor("previous", _PRODUCER)
    following = supervisor("next", "b" * 64 if sources_changed else _PRODUCER)
    try:
        previous.start()
        assert reading.wait(5)
        following.start_dormant()
        previous.suspend_admission()
        following.admit()
        previous.begin_drain()
        assert not recovered.wait(0.3)
        assert work() == ("extraction", "running", 1)
        # A second save closes claims while it commits. The late start leaves
        # them closed, and the save failing opens them again.
        following.suspend_admission()
        release.set()
        assert recovered.wait(5)
        assert not advanced.wait(0.3)
        following.resume_admission()
        assert advanced.wait(5)
        assert not previous.recovery_required and not following.recovery_required
        assert [name for name, _ in claims] == (
            ["previous", "next"] if sources_changed else ["previous"]
        )
    finally:
        release.set()
        previous.stop()
        following.stop()


def test_actual_supervisor_timeout_retains_exact_active_claim_before_close(
    root: SQLiteMetadataReportRepository, tmp_path: Path
) -> None:
    import threading
    import time

    from mechanical_librarian.application.review_pipeline import (
        ReviewPreparationSupervisor,
    )

    path = tmp_path / "application.sqlite3"
    pipeline = _pipeline(root, path)
    pipeline._observation_repository_factory = lambda: open_repository(
        path, authority=root.authority, cross_thread=True
    )
    started = threading.Event()
    release = threading.Event()

    def blocked(*_args):
        started.set()
        assert release.wait(5)
        raise ReviewPipelineError("parser_refused")

    pipeline._extract = blocked
    supervisor = ReviewPreparationSupervisor(pipeline, graceful_shutdown_seconds=1)
    try:
        supervisor.start()
        assert started.wait(5)
        (owner,) = pipeline.owned_claims
        with pytest.raises(ReviewPipelineError, match="shutdown_timeout"):
            supervisor.stop(deadline=time.monotonic())
        assert pipeline.owned_claims == (owner,)
        assert owner.stage == "extraction"
        assert pipeline._observation_repository is not None
        assert root._connection.execute(
            "SELECT stage,state,attempt FROM review_preparation_work"
        ).fetchone() == (owner.stage, "running", owner.attempt)
    finally:
        release.set()
        supervisor.stop()
    assert not pipeline.owned_claims
    assert pipeline._observation_repository is None
    assert root._connection.execute(
        "SELECT stage,state FROM review_preparation_work"
    ).fetchone() == ("extraction", "failed")


@pytest.mark.parametrize("root", [3], indirect=True)
@pytest.mark.parametrize("other_failure", ["ordinary", "target"])
def test_other_owned_lane_settles_after_recovery_stop(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    other_failure: str,
) -> None:
    import threading
    from dataclasses import replace

    from mechanical_librarian.application.catalogue import TargetConnectionError
    from mechanical_librarian.domain.metadata_report import MetadataReport

    path = tmp_path / "application.sqlite3"
    pipeline = _pipeline(root, path)
    both_claimed = threading.Barrier(2)
    successor_owned = threading.Event()
    stopped = threading.Event()
    refused: list[int] = []
    extractions: list[str] = []
    failures: list[BaseException] = []
    settlements: list[str | None] = []
    original_fail = SQLiteMetadataReportRepository.fail_review_pipeline_action

    def fail(bound, action, *args):
        settlements.append(action.item_id)
        return original_fail(bound, action, *args)

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "fail_review_pipeline_action", fail
    )
    original = _report()
    report = MetadataReport.create(
        target=replace(original.target, item="item-2"),
        file=original.file,
        local_claims=original.local_claims,
        local_reasons=original.local_reasons,
        providers=(),
    )

    def extract(repository, action, claim_next):
        extractions.append(action.item_id)
        both_claimed.wait(timeout=5)
        if action.item_id == "item-1":
            assert successor_owned.wait(5)
            _refuse_writes(repository)
            refused.append(threading.get_ident())
            raise ReviewPipelineError("parser_refused")
        assert action.item_id == "item-2"
        repository.publish(report, lambda: True)
        return report.report_id, False

    def dwell() -> None:
        owned = pipeline._owned()
        assert owned is not None and (owned.item_id, owned.stage) == (
            "item-2",
            "provider",
        )
        successor_owned.set()
        assert stopped.wait(5)
        assert pipeline.recovery_required
        if other_failure == "target":
            raise TargetConnectionError("unavailable")
        raise ReviewPipelineError("malformed_retained_data")

    pipeline._extract = extract
    pipeline._cooperative_wait = dwell

    def run() -> None:
        try:
            pipeline.run_next()
        except BaseException as error:
            failures.append(error)
        finally:
            if threading.get_ident() in refused:
                stopped.set()

    workers = [threading.Thread(target=run) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(10)
    assert not any(worker.is_alive() for worker in workers)
    assert len(failures) == 1 and isinstance(failures[0], ReviewPipelineError)
    assert sorted(extractions) == ["item-1", "item-2"]
    assert settlements.count("item-1") == 1
    assert settlements.count("item-2") == (1 if other_failure == "ordinary" else 0)
    (owner,) = pipeline.owned_claims
    assert (owner.item_id, owner.stage, owner.attempt) == ("item-1", "extraction", 1)
    (incident,) = pipeline.recovery_incidents
    assert (incident.code, incident.stage, incident.settlement_code) == (
        "parser_refused",
        "extraction",
        "persistence",
    )
    rows = root._connection.execute(
        "SELECT item_id,stage,state,attempt FROM review_preparation_work ORDER BY item_id"
    ).fetchall()
    assert rows == [
        ("item-1", "extraction", "running", 1),
        (
            "item-2",
            "provider",
            "failed" if other_failure == "ordinary" else "queued",
            1 if other_failure == "ordinary" else 0,
        ),
        ("item-3", "extraction", "queued", 0),
    ]
    assert root.get(report.report_id) == report.to_json()
    pipeline.resume_claiming()
    assert not pipeline.run_next()
    restarted = _pipeline(root, path)
    restarted.recover()
    assert root.get(report.report_id) == report.to_json()
    if other_failure == "target":
        condition = root.begin_target_connection_check("primary", 11)
        assert condition is not None
        assert root.finish_target_connection_check("primary", condition.epoch, None, 12)
    providers: list[str] = []

    def refuse_uncommitted(_repository, action, _claim_next):
        assert action.item_id != "item-2", "committed extraction repeated"
        raise ReviewPipelineError("parser_refused")

    def provider(_repository, report_id):
        providers.append(report_id)
        return ()

    restarted._extract = refuse_uncommitted
    restarted._providers = provider
    while restarted.run_next():
        pass
    assert providers == ([report.report_id] if other_failure == "target" else [])
    assert not restarted.owned_claims and not restarted.recovery_required


@pytest.mark.parametrize("claim", ("ordinary", "exact", "successor", "blocked"))
def test_unknown_failure_correlates_owned_recovery_claim(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    claim: str,
) -> None:
    import json

    from mechanical_librarian.application.review_pipeline import (
        preparation_failure_reference,
    )

    first = root.claim_review_pipeline_action(4)
    assert first is not None and first.recovery_attempt == 0
    root.fail_review_pipeline_action(first, "transient", True, 5)
    opened: list[SQLiteMetadataReportRepository] = []
    pipeline = _pipeline(root, tmp_path / "application.sqlite3", opened=opened)
    pipeline._clock = lambda: 20

    def fail(*_: object):
        if claim == "blocked":
            _refuse_writes(opened[-1])
        raise ValueError("PRIVATE credential /media/file metadata")

    if claim == "successor":
        pipeline._cooperative_wait = fail
    else:
        pipeline._extract = fail
    if claim == "exact":
        action = root.claim_review_pipeline_work(first.action_id, 20)
        assert action is not None and action.recovery_attempt == 1
        pipeline._execute_claimed_action(root, action, claim_next=False)
    elif claim == "blocked":
        with pytest.raises(ReviewPipelineError, match="persistence"):
            pipeline.run_next()
    else:
        assert pipeline.run_next()
    row = root._connection.execute(
        "SELECT work_id,stage,attempt,recovery_attempt,failure_code,state FROM review_preparation_work"
    ).fetchone()
    output = capsys.readouterr()
    lines = output.err.splitlines()
    assert output.out == "" and len(lines) == (2 if claim == "blocked" else 1)
    assert len(output.err.encode()) <= 4096
    payload = json.loads(lines[0])
    assert payload["level"] == "warning"
    assert payload["observation"] == "before_fail"
    assert payload["execution_stage"] == "extraction"
    assert payload["owned_stage"] == (
        "provider" if claim == "successor" else "extraction"
    )
    assert payload["recovery_attempt"] == row[3] == 1
    assert payload["reference"] == preparation_failure_reference(
        row[0], row[1], row[2], row[3], "unknown"
    )
    assert payload["reference"] != preparation_failure_reference(
        row[0], row[1], row[2], 0, "unknown"
    )
    assert payload["exceptions"] == [{"module": "builtins", "type": "ValueError"}]
    assert any(
        frame["function"] == "_execute_claimed_action" for frame in payload["frames"]
    )
    assert "PRIVATE" not in output.err and "Traceback" not in output.err
    if claim == "blocked":
        (incident,) = pipeline.recovery_incidents
        assert incident.diagnostic_reference == payload["restart_reference"]
        stop = json.loads(lines[1])
        assert stop["event"] == "preparation_stopped"
        assert stop["reference"] == payload["restart_reference"]
        assert row[-1] == "running"
        assert pipeline.owned_claims[0].recovery_attempt == 1
        assert not pipeline.run_next()
    else:
        assert row[-2:] == ("unknown", "failed")
        assert payload["reference"] in json.dumps(root.operational_snapshot())
        assert not pipeline.owned_claims and not pipeline.recovery_required
        assert not pipeline.run_next()
    root.close()
    reopened = open_repository(tmp_path / "application.sqlite3", create=False)
    try:
        assert reopened._connection.execute("PRAGMA integrity_check").fetchone() == (
            "ok",
        )
        assert reopened._connection.execute(
            "SELECT state FROM review_preparation_work"
        ).fetchone() == (row[-1],)
    finally:
        reopened.close()


@pytest.mark.parametrize("boundary", ("projection", "sink"))
def test_diagnostic_failure_does_not_replace_unknown_settlement(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    boundary: str,
) -> None:
    import mechanical_librarian.application.review_pipeline as module

    pipeline = _pipeline(root, tmp_path / "application.sqlite3")

    def fail(*_: object, **__: object):
        raise RuntimeError("PRIVATE")

    class BrokenStream:
        def write(self, _text):
            raise OSError("SINK_PRIVATE_SENTINEL")

    pipeline._extract = fail
    with monkeypatch.context() as sink_patch:
        if boundary == "projection":
            sink_patch.setattr(module, "preparation_failure_reference", fail)
        else:
            sink_patch.setattr(module.sys, "stderr", BrokenStream())
        assert pipeline.run_next()
    output = capsys.readouterr()
    assert output.out == output.err == ""
    assert root._connection.execute(
        "SELECT stage,state,failure_code,failure_root FROM review_preparation_work"
    ).fetchone() == ("extraction", "failed", "unknown", None)
    assert not pipeline.owned_claims and not pipeline.recovery_required
    assert not pipeline.run_next()


@pytest.mark.parametrize("kind", ("media", "credential", "target"))
def test_declared_failures_do_not_emit_unknown_diagnostics(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    from mechanical_librarian.application.catalogue import TargetConnectionError
    from mechanical_librarian.application.metadata_report import CredentialError

    failure = (
        ReviewPipelineError("parser_refused")
        if kind == "media"
        else CredentialError("PRIVATE", provider="hardcover-main")
        if kind == "credential"
        else TargetConnectionError("unavailable")
    )
    pipeline = _pipeline(root, tmp_path / "application.sqlite3")

    def fail(*_: object):
        raise failure

    pipeline._extract = fail
    assert pipeline.run_next()
    assert capsys.readouterr().err == ""
    assert not pipeline.owned_claims and not pipeline.recovery_required
    state, code = root._connection.execute(
        "SELECT state,failure_code FROM review_preparation_work"
    ).fetchone()
    if kind == "target":
        assert state == "queued" and code is None
        assert pipeline.connection_conditions()[0].code == "unavailable"
    else:
        assert state == "failed"
        assert code == ("parser_refused" if kind == "media" else "authentication")


def test_unknown_diagnostics_retain_distinct_inner_publication_sites(
    root: SQLiteMetadataReportRepository,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json
    from collections.abc import Callable

    from mechanical_librarian.application.metadata_report import MetadataReportError
    from mechanical_librarian.application.review_pipeline import _log_unknown_failure

    action = root.claim_review_pipeline_action(4)
    assert action is not None
    # Distinct outer wrappers reproduce a deep preparation call path, while the
    # facade, aggregate, transaction rollback and SQL failure below are real.
    namespace: dict[str, object] = {
        "__name__": "mechanical_librarian.synthetic_publication",
        "publish": lambda: root.publish(_report(), lambda: True),
    }
    wrappers = (
        "execute",
        "extract",
        "generate_report",
        "run_loaded",
        "run_service",
        "publish_report",
        "publish_bound",
    )
    for index, name in enumerate(wrappers):
        successor = wrappers[index + 1] if index + 1 < len(wrappers) else "publish"
        exec(f"def {name}():\n    return {successor}()", namespace)
    observed = []
    for table in ("metadata_reports", "current_metadata_reports"):
        root._connection.execute(
            f"CREATE TEMP TRIGGER diagnostic_abort BEFORE INSERT ON {table} "
            "BEGIN SELECT RAISE(ABORT,'SQL_PRIVATE_SENTINEL'); END"
        )
        try:
            with pytest.raises(MetadataReportError) as caught:
                cast(Callable[[], object], namespace["execute"])()
            cause = caught.value.__cause__
            assert isinstance(cause, sqlite3.IntegrityError)
            trace = cause.__traceback__
            assert trace is not None
            while trace.tb_next is not None:
                trace = trace.tb_next
            expected = {
                "module": "mechanical_librarian.adapters.persistence.reports",
                "function": "publish",
                "line": trace.tb_lineno,
            }
            _log_unknown_failure(caught.value, "extraction", action)
            output = capsys.readouterr()
            assert output.out == "" and "SQL_PRIVATE_SENTINEL" not in output.err
            payload = json.loads(output.err)
            assert expected in payload["frames"]
            assert payload["frames"][-1] == expected
            assert len(payload["frames"]) == 8 and payload["frames_truncated"]
            assert payload["sqlite_error_code"] == cause.sqlite_errorcode
            assert type(cause.sqlite_errorcode) is int
            assert len(output.err.encode()) <= 4096
            observed.append(payload)
        finally:
            root._connection.execute("DROP TRIGGER diagnostic_abort")
    assert observed[0]["exceptions"] == observed[1]["exceptions"]
    assert observed[0]["frames"][-1] != observed[1]["frames"][-1]
    assert root._connection.execute(
        "SELECT count(*) FROM metadata_reports"
    ).fetchone() == (0,)


def test_output_rollback_releases_writer_before_unknown_diagnostic(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    import mechanical_librarian.application.review_pipeline as module

    path = tmp_path / "application.sqlite3"
    pipeline = _pipeline(root, path)
    assert pipeline.run_next(maximum_actions=1)  # extraction
    assert pipeline.run_next(maximum_actions=1)  # provider
    before = root._connection.execute(
        "SELECT updated_at FROM review_preparation_work"
    ).fetchone()[0]

    def fail(repository, _report_id):
        repository._connection.execute(
            "UPDATE review_preparation_work SET updated_at=12345"
        )
        raise ValueError("PRIVATE proposal failure")

    pipeline._propose = fail
    stderr = module.sys.stderr
    writer_observations: list[tuple[int, str, str]] = []

    class CheckingStream:
        def write(self, text: str) -> int:
            writer = sqlite3.connect(path, timeout=0.01)
            try:
                writer.execute("BEGIN IMMEDIATE")
                writer_observations.append(
                    writer.execute(
                        "SELECT updated_at,stage,state FROM review_preparation_work"
                    ).fetchone()
                )
                writer.rollback()
            finally:
                writer.close()
            return stderr.write(text)

    with monkeypatch.context() as sink_patch:
        sink_patch.setattr(module.sys, "stderr", CheckingStream())
        assert pipeline.run_next()
    # The sink has really acquired a competing SQLite writer; a swallowed sink
    # failure cannot satisfy this assertion. Uncommitted output was rolled back.
    assert writer_observations == [(before, "proposal", "running")]
    output = capsys.readouterr()
    assert output.out == "" and len(output.err.splitlines()) == 1
    assert "PRIVATE" not in output.err and "Traceback" not in output.err
    diagnostic = json.loads(output.err)
    assert diagnostic["observation"] == "before_fail"
    assert diagnostic["owned_stage"] == diagnostic["execution_stage"] == "proposal"
    assert diagnostic["reference"] in json.dumps(root.operational_snapshot())
    assert root._connection.execute(
        "SELECT stage,state,failure_code FROM review_preparation_work"
    ).fetchone() == ("proposal", "failed", "unknown")
    assert not pipeline.owned_claims and not pipeline.recovery_required
    assert not pipeline.run_next()


@pytest.mark.parametrize("status", [200, 401])
def test_dormant_recovery_refuses_connection_check_before_explicit_retry(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    import threading

    import httpx

    from mechanical_librarian.adapters.library_services.audiobookshelf_catalogue import (
        AudiobookshelfCatalogueReader,
    )
    from mechanical_librarian.application.configuration import LibraryConfiguration
    from mechanical_librarian.application.review_pipeline import (
        ReviewPreparationSupervisor,
    )

    entered = threading.Event()
    release = threading.Event()
    recover = SQLiteMetadataReportRepository.recover_review_pipeline

    def held_recovery(repository, producers):
        entered.set()
        assert release.wait(5)
        return recover(repository, producers)

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "recover_review_pipeline", held_recovery
    )
    root.hold_target_connection("primary", "authentication", 1)
    root.set_review_pipeline_paused(True, 1)
    pipeline = _pipeline(root, tmp_path / "application.sqlite3")
    calls: list[tuple[str, str]] = []

    def response(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(
            status, json={"libraries": [{"id": "lib-1", "mediaType": "book"}]}
        )

    reader = AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(response), base_url="https://abs.invalid"
        ),
        mounts={},
        maximum_bytes=65536,
        timeout_seconds=1,
    )
    pipeline._check_connection = lambda connection: reader.probe_connection(
        connection,
        (LibraryConfiguration("fiction", "primary", "lib-1", "book", None, ()),),
    )
    supervisor = ReviewPreparationSupervisor(pipeline)
    try:
        supervisor.start_dormant()
        supervisor.admit()
        assert entered.wait(5)
        before = root.target_connection_conditions()
        with pytest.raises(ReviewPipelineError, match="^unavailable$"):
            supervisor.check_connection("primary")
        assert root.target_connection_conditions() == before
        assert calls == []
        assert not release.is_set()
        release.set()
        assert supervisor._startup_ready.wait(5)
        assert not supervisor.recovery_required
        assert supervisor.check_connection("primary")
        (condition,) = root.target_connection_conditions()
        assert condition.state == ("recovered" if status == 200 else "paused")
        assert condition.code == "authentication"
        assert condition.epoch == before[0].epoch + 1
        assert calls == [("GET", "/api/libraries")]
    finally:
        release.set()
        supervisor.stop()


_CONTENTION_LOG = (
    '{"code":"contention","event":"preparation_claim_contended","level":"warning"}'
)


def _preparation_rows(root: SQLiteMetadataReportRepository) -> tuple[object, ...]:
    return tuple(
        tuple(root._connection.execute(f"SELECT * FROM {table} ORDER BY 1"))
        for table in (
            "review_preparation_scans",
            "review_preparation_work",
            "review_preparation_control",
            "review_preparation_owner_control",
        )
    )


def _admission_free(admission: OperationAdmission) -> bool:
    import threading

    entered = threading.Event()

    def enter() -> None:
        with admission.enter():
            entered.set()

    thread = threading.Thread(target=enter, daemon=True)
    thread.start()
    thread.join(5)
    return entered.is_set()


@pytest.mark.parametrize(
    "fault",
    (
        "busy",
        "busy_snapshot",
        "busy_recovery",
        "locked",
        "ioerr",
        "busy_unreleased_scope",
        "busy_open_connection_transaction",
        "busy_at_begin",
    ),
)
def test_only_released_plain_busy_claim_retries_and_every_other_failure_latches(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str,
) -> None:
    import threading

    from mechanical_librarian.adapters.persistence.transactions import (
        TransactionScope,
    )
    from mechanical_librarian.application.review_pipeline import (
        ReviewPreparationSupervisor,
    )

    codes = {
        "busy_snapshot": sqlite3.SQLITE_BUSY_SNAPSHOT,
        "busy_recovery": sqlite3.SQLITE_BUSY_RECOVERY,
        "locked": sqlite3.SQLITE_LOCKED,
        "ioerr": sqlite3.SQLITE_IOERR,
    }
    contended = fault in {"busy", "busy_at_begin"}
    path = tmp_path / "application.sqlite3"
    admission = OperationAdmission()
    pipeline = _pipeline(
        root,
        path,
        busy_milliseconds=1 if fault == "busy_at_begin" else None,
        admission=admission,
    )
    # A real writer holding RESERVED makes the claim's BEGIN IMMEDIATE itself busy.
    blocker = sqlite3.connect(
        path, timeout=0, isolation_level=None, check_same_thread=False
    )
    pipeline._observation_repository_factory = lambda: open_repository(
        path, authority=root.authority, cross_thread=True
    )
    scopes: list[TransactionScope] = []

    def claim_scope(scope: TransactionScope) -> bool:
        return scope._savepoint.startswith("claim_review_pipeline_action_")

    def failure() -> sqlite3.OperationalError:
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = codes.get(fault, sqlite3.SQLITE_BUSY)
        return error

    original_begin = TransactionScope.begin
    original_commit = TransactionScope.commit

    def begin(scope: TransactionScope) -> None:
        if claim_scope(scope):
            scopes.append(scope)
        if fault == "busy_open_connection_transaction" and claim_scope(scope):
            # BEGIN's own unwind could not be proven: the scope never started,
            # but its connection is still inside a transaction.
            scope._connection.execute("BEGIN")
            raise failure()
        original_begin(scope)

    def commit(scope: TransactionScope, **kwargs: object) -> None:
        if claim_scope(scope) and fault != "busy_at_begin":
            raise failure()
        original_commit(scope, **kwargs)  # type: ignore[arg-type]

    started = TransactionScope.started

    def unreleased(scope: TransactionScope) -> bool:
        # A rollback whose release cannot be proven keeps the scope started.
        return True if claim_scope(scope) else started.fget(scope)

    before = _preparation_rows(root)
    monkeypatch.setattr(TransactionScope, "begin", begin)
    monkeypatch.setattr(TransactionScope, "commit", commit)
    if fault == "busy_unreleased_scope":
        monkeypatch.setattr(TransactionScope, "started", property(unreleased))

    if contended:
        if fault == "busy_at_begin":
            blocker.execute("BEGIN IMMEDIATE")
        assert pipeline.run_next() is False
        if fault == "busy_at_begin":
            blocker.execute("ROLLBACK")
        (scope,) = scopes
        assert not scope.started
        assert not admission.held
        assert _admission_free(admission)
        root._connection.execute("PRAGMA busy_timeout=0")
        root._connection.execute("BEGIN IMMEDIATE")
        root._connection.rollback()
    else:
        with pytest.raises(ReviewPipelineError) as raised:
            pipeline.run_next()
        assert raised.value.code == "persistence"
    assert pipeline.owned_claims == ()
    assert pipeline.recovery_incidents == ()
    assert not pipeline.recovery_required
    assert _preparation_rows(root) == before
    assert capsys.readouterr().err == (_CONTENTION_LOG + "\n" if contended else "")

    # The actual lanes: plain released busy retries on the ordinary wake and
    # never latches; every other claim failure stops for recovery as before.
    attempts = threading.Semaphore(0)
    original_claim = SQLiteMetadataReportRepository.claim_review_pipeline_action

    def counted(repository: SQLiteMetadataReportRepository, claimed_at: int):
        if fault == "busy_at_begin" and not blocker.in_transaction:
            blocker.execute("BEGIN IMMEDIATE")
        try:
            return original_claim(repository, claimed_at)
        finally:
            attempts.release()

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "claim_review_pipeline_action", counted
    )
    supervisor = ReviewPreparationSupervisor(pipeline)
    try:
        supervisor.start()
        if contended:
            for _ in range(3):
                assert attempts.acquire(timeout=5)
            assert not pipeline.recovery_required
            assert pipeline.recovery_incidents == ()
            assert pipeline.owned_claims == ()
        else:
            assert pipeline._recovery_stop.wait(5)
            assert pipeline.owned_claims == ()
            assert {
                (incident.stage, incident.code)
                for incident in supervisor.recovery_incidents
            } == {("discovery", "persistence")}
    finally:
        supervisor.stop()
        if blocker.in_transaction:
            blocker.execute("ROLLBACK")
        blocker.close()
    assert _preparation_rows(root) == before
    lines = capsys.readouterr().err.splitlines()
    if contended:
        assert lines and lines == [_CONTENTION_LOG] * len(lines)
    else:
        # Each stopped lane says once why, value-free (#2963).
        stops = [json.loads(line) for line in lines]
        assert len(stops) == len(supervisor.recovery_incidents)
        assert all(
            (stop["event"], stop["code"], stop["stage"])
            == ("preparation_stopped", "persistence", "discovery")
            for stop in stops
        )


def test_claim_blocked_by_a_long_reader_resumes_once_the_read_ends(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """#1216: a SHARED snapshot outliving the busy timeout must not stop preparation."""
    import threading
    import time

    from mechanical_librarian.application.review_pipeline import (
        ReviewPipelineClaimContention,
        ReviewPreparationSupervisor,
    )

    path = tmp_path / "application.sqlite3"
    admission = OperationAdmission()
    pipeline = _pipeline(root, path, admission=admission)
    pipeline._observation_repository_factory = lambda: open_repository(
        path, authority=root.authority, cross_thread=True
    )
    before = _preparation_rows(root)
    reader = sqlite3.connect(path, check_same_thread=False)
    reading = threading.Lock()
    read_started: list[bool] = []
    contentions = threading.Semaphore(0)
    original_claim = SQLiteMetadataReportRepository.claim_review_pipeline_action

    def claim(repository: SQLiteMetadataReportRepository, claimed_at: int):
        with reading:
            if not read_started:
                # The long Activity snapshot: SHARED held across the claim commit.
                read_started.append(True)
                reader.execute("BEGIN")
                reader.execute("SELECT * FROM review_preparation_work").fetchall()
            blocked = reader.in_transaction
        # Only a claim the long read blocks waits 1 ms instead of the production
        # busy timeout, so it contends at once. A claim made after the read
        # ends, and the work it runs, keep the production timeout: a 1 ms one
        # there fails an ordinary commit behind any brief transaction on
        # another connection, such as the other lane's claim.
        connection = repository._connection
        (timeout,) = connection.execute("PRAGMA busy_timeout").fetchone()
        if blocked:
            connection.execute("PRAGMA busy_timeout=1")
        try:
            return original_claim(repository, claimed_at)
        except ReviewPipelineClaimContention:
            contentions.release()
            raise
        finally:
            connection.execute(f"PRAGMA busy_timeout={timeout}")

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "claim_review_pipeline_action", claim
    )
    supervisor = ReviewPreparationSupervisor(pipeline)
    released = False
    try:
        supervisor.start()
        # Two contended claims span more than one ordinary wake.
        for _ in range(2):
            assert contentions.acquire(timeout=5)
        assert not pipeline.recovery_required
        assert pipeline.recovery_incidents == ()
        assert pipeline.owned_claims == ()
        assert _admission_free(admission)
        with reading:
            # Nothing advanced while the read held its snapshot.
            assert _preparation_rows(root) == before
            reader.rollback()
            released = True
        deadline = time.monotonic() + 10
        while _preparation_rows(root) == before:
            assert time.monotonic() < deadline, "preparation did not resume"
            assert not pipeline.recovery_required
            time.sleep(0.05)
        assert not pipeline.recovery_required
        assert pipeline.recovery_incidents == ()
    finally:
        if not released:
            reader.rollback()
        supervisor.stop()
        reader.close()
    (stage, state), *_ = root._connection.execute(
        "SELECT stage,state FROM review_preparation_work"
    )
    assert (stage, state) != ("extraction", "queued")
    lines = capsys.readouterr().err.splitlines()
    assert lines.count(_CONTENTION_LOG) >= 2
    # Resumed work may reach this helper's refusing proposal stub, which logs
    # exactly one known unknown-failure record; nothing else may appear.
    others = [json.loads(line) for line in lines if line != _CONTENTION_LOG]
    assert len(others) <= 1
    for record in others:
        frames = record.pop("frames")
        assert [(frame["module"], frame["function"]) for frame in frames] == [
            (
                "mechanical_librarian.application.review_pipeline",
                "_execute_claimed_action",
            )
        ]
        assert record == {
            "attempt": 1,
            "chain_truncated": False,
            "code": "unknown",
            "cycle": False,
            "event": "preparation_unknown_failure",
            "exceptions": [{"module": "builtins", "type": "AssertionError"}],
            "execution_stage": "proposal",
            "frames_truncated": False,
            "level": "warning",
            "observation": "before_fail",
            "owned_stage": "proposal",
            "recovery_attempt": 0,
            "reference": "prep-31c82ea5b1c9f5be",
            "restart_reference": "prep-d6a7008e59c62303",
            "sqlite_error_code": None,
        }


def _guard_rows(root: SQLiteMetadataReportRepository) -> tuple[object, ...]:
    return (
        *_preparation_rows(root),
        tuple(
            root._connection.execute(
                "SELECT * FROM review_preparation_connection_conditions ORDER BY 1"
            )
        ),
    )


def _catalogue_entry() -> CatalogueEntry:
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


_GUARD_FAULTS = (
    "busy",
    "busy_at_commit",
    "busy_snapshot",
    "busy_recovery",
    "locked",
    "ioerr",
    "busy_unreleased_scope",
    "busy_open_connection_transaction",
)


@pytest.mark.parametrize("fault", _GUARD_FAULTS, ids=_GUARD_FAULTS)
@pytest.mark.parametrize(
    "stage", ("proposal", "discovery"), ids=("proposal", "discovery")
)
def test_guard_busy_retries_without_unknown_and_every_other_failure_settles_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stage: str,
    fault: str,
) -> None:
    """#1547: a released plain busy guard keeps its claim; nothing else changes."""
    from mechanical_librarian.adapters.persistence.transactions import (
        TransactionScope,
    )
    from mechanical_librarian.application.review_pipeline import (
        ReviewPipelineGuardContention,
    )
    from mechanical_librarian.domain.proposal_set import evaluate_report

    codes = {
        "busy_snapshot": sqlite3.SQLITE_BUSY_SNAPSHOT,
        "busy_recovery": sqlite3.SQLITE_BUSY_RECOVERY,
        "locked": sqlite3.SQLITE_LOCKED,
        "ioerr": sqlite3.SQLITE_IOERR,
    }
    contended = fault in {"busy", "busy_at_commit"}
    path = tmp_path / "application.sqlite3"
    root = open_repository(path)
    root.request_review_scan("primary", "fiction", "lib-1", _PRODUCER, 1)
    admission = OperationAdmission()
    pipeline = _pipeline(root, path, admission=admission)
    proposal = evaluate_report(_report())
    pipeline._propose = lambda repository, _: (
        cast("SQLiteMetadataReportRepository", repository).publish_proposal(proposal),
        proposal.proposal_set_id,
    )[1]
    pipeline._discover = lambda *_: (1, "a" * 64, (_catalogue_entry(),))
    if stage == "proposal":
        discovery = root.claim_review_pipeline_action(2)
        assert discovery is not None
        root.complete_review_discovery(discovery, 1, "a" * 64, (_catalogue_entry(),), 3)
        assert pipeline.run_next(maximum_actions=1)  # extraction
        assert pipeline.run_next(maximum_actions=1)  # provider
    capsys.readouterr()

    # A real writer holding RESERVED makes the guard's BEGIN IMMEDIATE busy.
    blocker = sqlite3.connect(path, timeout=0, isolation_level=None)
    original_guard = SQLiteMetadataReportRepository.guard_target_connection
    claimed: list[tuple[PipelineAction, tuple[object, ...]]] = []
    guard_calls: list[PipelineAction] = []
    contentions: list[ReviewPipelineGuardContention] = []
    waits: list[tuple[object, ...]] = []

    def guard(
        repository: SQLiteMetadataReportRepository,
        action: PipelineAction,
        checked_at: int,
    ) -> bool:
        guard_calls.append(action)
        if not claimed:
            claimed.append((action, _guard_rows(root)))
            if fault == "busy":
                blocker.execute("BEGIN IMMEDIATE")
        connection = repository._connection
        (timeout,) = connection.execute("PRAGMA busy_timeout").fetchone()
        # Only an attempt the blocker holds waits 1 ms instead of the
        # production busy timeout.
        if blocker.in_transaction:
            connection.execute("PRAGMA busy_timeout=1")
        try:
            return original_guard(repository, action, checked_at)
        except ReviewPipelineGuardContention as error:
            contentions.append(error)
            raise
        finally:
            connection.execute(f"PRAGMA busy_timeout={timeout}")

    def cooperative_wait() -> None:
        # While blocked: nothing durable changed, the same claim is owned and
        # no admission or connection lock is held between retries.
        waits.append(
            (
                _guard_rows(root),
                pipeline.owned_claims,
                admission.held,
                _admission_free(admission),
                repository_in_transaction(),
            )
        )
        if len(waits) == 2 and blocker.in_transaction:
            blocker.execute("ROLLBACK")

    lanes: list[SQLiteMetadataReportRepository] = []
    factory = pipeline._repository_factory

    def tracked() -> SQLiteMetadataReportRepository:
        lane = cast("SQLiteMetadataReportRepository", factory())
        lanes.append(lane)
        return lane

    def repository_in_transaction() -> bool:
        return lanes[-1]._connection.in_transaction

    pipeline._repository_factory = tracked
    pipeline._cooperative_wait = cooperative_wait

    def guard_scope(scope: TransactionScope) -> bool:
        return scope._savepoint.startswith("guard_target_connection_")

    def failure() -> sqlite3.OperationalError:
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = codes.get(fault, sqlite3.SQLITE_BUSY)
        return error

    original_begin = TransactionScope.begin
    original_commit = TransactionScope.commit
    started = TransactionScope.started
    faulted: list[bool] = []

    def begin(scope: TransactionScope) -> None:
        if fault == "busy_open_connection_transaction" and guard_scope(scope):
            # BEGIN's own unwind could not be proven: the scope never started,
            # but its connection is still inside a transaction.
            scope._connection.execute("BEGIN")
            raise failure()
        original_begin(scope)

    def commit(scope: TransactionScope, **kwargs: object) -> None:
        if (
            guard_scope(scope)
            and fault not in {"busy", "busy_open_connection_transaction"}
            and not (fault == "busy_at_commit" and faulted)
        ):
            faulted.append(True)
            raise failure()
        original_commit(scope, **kwargs)  # type: ignore[arg-type]

    def unreleased(scope: TransactionScope) -> bool:
        # A rollback whose release cannot be proven keeps the scope started.
        return True if guard_scope(scope) else started.fget(scope)

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "guard_target_connection", guard
    )
    monkeypatch.setattr(TransactionScope, "begin", begin)
    monkeypatch.setattr(TransactionScope, "commit", commit)
    if fault == "busy_unreleased_scope":
        monkeypatch.setattr(TransactionScope, "started", property(unreleased))
    try:
        assert pipeline.run_next(maximum_actions=1)
    finally:
        if blocker.in_transaction:
            blocker.execute("ROLLBACK")
        blocker.close()
        monkeypatch.undo()

    ((action, before),) = claimed
    assert action.stage == stage
    assert pipeline.recovery_incidents == ()
    assert not pipeline.recovery_required
    assert pipeline.owned_claims == ()
    err = capsys.readouterr().err
    if contended:
        # Every retry re-guarded the same durable claim and attempt.
        expected = 2 if fault == "busy" else 1
        assert len(contentions) == expected
        assert all(
            isinstance(error.__cause__, sqlite3.OperationalError)
            and error.__cause__.sqlite_errorcode == sqlite3.SQLITE_BUSY
            for error in contentions
        )
        assert guard_calls == [action] * (expected + 1)
        assert len(waits) == expected
        for rows, owned, held, free, in_transaction in waits:
            assert rows == before
            assert owned == (action,)
            assert not held and free and not in_transaction
        assert err == (_CONTENTION_LOG + "\n") * expected
        if stage == "proposal":
            # The claim proceeded through its stage once the lock cleared.
            assert root._connection.execute(
                "SELECT stage,state,failure_code FROM review_preparation_work"
            ).fetchone() == ("admission", "queued", None)
        else:
            assert root._connection.execute(
                "SELECT state FROM review_preparation_scans"
            ).fetchone() != ("discovering",)
            assert root._connection.execute(
                "SELECT stage,state FROM review_preparation_work"
            ).fetchall() == [("extraction", "queued")]
    else:
        # Every other guard failure keeps today's unknown settlement with its
        # value-free diagnostic.
        assert contentions == [] and waits == []
        assert guard_calls == [action]
        line, *settled = err.splitlines()
        record = json.loads(line)
        # A discovery that settles says, value-free, why its library stopped
        # (#2013); no other stage writes a second line.
        assert [json.loads(value) for value in settled] == (
            [
                {
                    "code": "unknown",
                    "event": "preparation_discovery_failed",
                    "level": "warning",
                    "sqlite_error_code": codes.get(fault, sqlite3.SQLITE_BUSY),
                }
            ]
            if stage == "discovery"
            else []
        )
        assert record["event"] == "preparation_unknown_failure"
        assert record["code"] == "unknown"
        assert record["execution_stage"] == record["owned_stage"] == stage
        assert record["exceptions"] == [
            {
                "module": "mechanical_librarian.application.metadata_report",
                "type": "MetadataReportError",
            },
            {"module": "sqlite3", "type": "OperationalError"},
        ]
        # The event names the fault's own SQLite code and nothing else (#2024).
        assert record["sqlite_error_code"] == codes.get(fault, sqlite3.SQLITE_BUSY)
        assert "database is locked" not in err
        if fault == "busy_open_connection_transaction":
            # The injected unreleased connection transaction also enclosed the
            # lane's unknown settlement, which closing that connection discards,
            # exactly as before #1547; it is never retried as contention.
            assert _guard_rows(root) == before
        elif stage == "proposal":
            assert root._connection.execute(
                "SELECT stage,state,failure_code FROM review_preparation_work"
            ).fetchone() == ("proposal", "failed", "unknown")
        else:
            assert root._connection.execute(
                "SELECT state FROM review_preparation_scans"
            ).fetchone() == ("completed_with_failures",)
    for lane in lanes:
        lane.close()
    root.close()


def _owner_settings(revision: int, *libraries: str) -> OwnerSettingsDocument:
    return OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": revision,
            "connections": [{"name": "primary", "endpoint": "https://library.invalid"}],
            "providers": [],
            "libraries": [
                {
                    "name": name,
                    "connection": "primary",
                    "library_id": library_id,
                    "media_kind": "ebook",
                    "provider_connections": [],
                    "mount": name,
                }
                for name, library_id in (
                    ("fiction", "lib-1"),
                    ("nonfiction", "lib-2"),
                    ("other", "lib-3"),
                )
                if name in libraries
            ],
        }
    )


def _defer_addition_after_last_work(
    root: SQLiteMetadataReportRepository,
    *,
    route: str,
    earlier_run: bool,
    still_paused: bool,
) -> None:
    before = ("fiction", "other") if earlier_run else ("fiction",)
    # The configured libraries, as Settings stores them.
    root._connection.execute(
        "INSERT INTO owner_settings VALUES(1,1,?)",
        (_canonical_json(_owner_settings(1, *before).model_dump()),),
    )
    root._connection.executemany(
        "INSERT INTO owner_setting_secrets VALUES(?,?)",
        (
            ("connection.primary.key", "target-secret-1234"),
            ("owner.password.verifier", "$argon2id$synthetic"),
        ),
    )
    if earlier_run:
        # A library added before the pause shows a run that started then.
        assert root.request_library_addition("primary", "other", "lib-3", _PRODUCER, 3)
    # An earlier process claimed the work and stopped before settling it.
    assert root.claim_review_pipeline_action(4) is not None
    # Preparation was paused and a library added much later, while nothing
    # wrote a scan or work, so the addition was deferred at its own time.
    root.set_review_pipeline_paused(True, 5)
    if route == "settings":
        root.owner_settings_store().write(
            _owner_settings(2, *before, "nonfiction"), 1, (), accepted_at=50
        )
    else:
        root._connection.execute(
            "UPDATE owner_settings SET revision=2,document=? WHERE singleton=1",
            (_canonical_json(_owner_settings(2, *before, "nonfiction").model_dump()),),
        )
        assert (
            root.request_library_addition(
                "primary", "nonfiction", "lib-2", _PRODUCER, 50
            )
            is None
        )
    if not still_paused:
        root.set_review_pipeline_paused(False, 60)
    assert root.deferred_library_additions() == (("primary", "nonfiction"),)
    assert root._connection.execute(
        "SELECT MAX(updated_at) FROM (SELECT updated_at FROM review_preparation_scans "
        "UNION ALL SELECT updated_at FROM review_preparation_work)"
    ).fetchone() == (4,)


def _libraries_with_additions(
    earlier_run: bool,
) -> tuple[tuple[str, str, str, str], ...]:
    return (
        ("primary", "fiction", "lib-1", _PRODUCER),
        ("primary", "nonfiction", "lib-2", _PRODUCER),
        *((("primary", "other", "lib-3", _PRODUCER),) if earlier_run else ()),
    )


@pytest.mark.parametrize("still_paused", (True, False), ids=("paused", "resumed"))
@pytest.mark.parametrize("earlier_run", (False, True), ids=("new_run", "earlier_run"))
@pytest.mark.parametrize("route", ("settings", "request"))
def test_recovery_keeps_an_addition_deferred_after_the_last_work_valid(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    route: str,
    earlier_run: bool,
    still_paused: bool,
) -> None:
    """#2471: recovery keeps a later deferred addition and a valid presentation.

    A library added in Settings, or requested directly, while preparation was
    paused is stamped at its own time, later than any scan or work. Recovery returns the interrupted claim and
    keeps the addition waiting, and the run it shows never moves back before
    the addition: with no run before the pause it still starts at the
    addition, and with an earlier run every row stays within it, so the
    database opens again. Negative control: with recovery refreshing the
    presentation at the latest scan or work time only, a run started by the
    addition fails the run row's CHECK and recovery raises, and an earlier run
    is committed older than the addition, so reopening the database fails.
    """
    _defer_addition_after_last_work(
        root, route=route, earlier_run=earlier_run, still_paused=still_paused
    )

    root.recover_review_pipeline(_libraries_with_additions(earlier_run))
    root.close()

    # The database opens again, so what recovery committed is valid.
    reopened = open_repository(tmp_path / "application.sqlite3")
    try:
        assert {
            state
            for (state,) in reopened._connection.execute(
                "SELECT state FROM review_preparation_work"
            )
        } == {"queued"}
        assert reopened.deferred_library_additions() == (("primary", "nonfiction"),)
        started_at, run_updated_at = reopened._connection.execute(
            "SELECT started_at,updated_at FROM review_preparation_presentation "
            "WHERE row_id='run'"
        ).fetchone()
        assert started_at == (3 if earlier_run else 50)
        # Resuming showed the run at its own later time, which recovery keeps.
        assert run_updated_at == (50 if still_paused else 60)
        earliest, last = reopened._connection.execute(
            "SELECT MIN(updated_at),MAX(updated_at) "
            "FROM review_preparation_presentation"
        ).fetchone()
        assert started_at <= earliest and last == run_updated_at
    finally:
        reopened.close()


@pytest.mark.parametrize("still_paused", (True, False), ids=("paused", "resumed"))
@pytest.mark.parametrize("dormant", (False, True), ids=("start", "dormant"))
@pytest.mark.parametrize("route", ("settings", "request"))
def test_start_carries_on_with_an_addition_deferred_after_the_last_work(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
    dormant: bool,
    still_paused: bool,
) -> None:
    """#2471: start recovers past a later deferred addition without latching.

    The app restarts after a library was added while preparation was paused,
    later than any scan or work. Plain start and dormant start then `admit`
    both recover the interrupted claim without stopping preparation for
    recovery: still paused, the addition keeps waiting; resumed, it is taken
    in before the first claim. Negative control: with recovery refreshing the
    presentation at the latest scan or work time only, plain start raises
    "persistence", and dormant start latches recovery while still paused, so
    this test fails for those cases.
    """
    import threading

    from mechanical_librarian.application.review_pipeline import (
        ReviewPreparationSupervisor,
    )

    path = tmp_path / "application.sqlite3"
    _defer_addition_after_last_work(
        root, route=route, earlier_run=False, still_paused=still_paused
    )
    pipeline = _pipeline(root, path)
    pipeline._clock = lambda: 100
    # The added library is configured now.
    pipeline._libraries[("primary", "nonfiction")] = ("lib-2", _PRODUCER)
    pipeline._observation_repository_factory = lambda: open_repository(
        path, authority=root.authority, cross_thread=True
    )
    claimed = threading.Event()
    additions_at_claim: list[tuple[tuple[str, str], ...]] = []

    def claim(
        repository: SQLiteMetadataReportRepository, _claimed_at: int
    ) -> PipelineAction | None:
        if not claimed.is_set():
            additions_at_claim.append(repository.deferred_library_additions())
            claimed.set()
        return None

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "claim_review_pipeline_action", claim
    )
    supervisor = ReviewPreparationSupervisor(pipeline)
    try:
        if dormant:
            supervisor.start_dormant()
            supervisor.admit()
            assert supervisor._startup_ready.wait(5)
        else:
            supervisor.start()
        assert not supervisor.recovery_required
        assert pipeline.recovery_incidents == ()
        assert {
            state
            for (state,) in root._connection.execute(
                "SELECT state FROM review_preparation_work"
            )
        } == {"queued"}
        if still_paused:
            assert root.deferred_library_additions() == (("primary", "nonfiction"),)
        else:
            assert claimed.wait(5)
            assert additions_at_claim == [()]
            assert root._connection.execute(
                "SELECT state FROM review_preparation_scans "
                "WHERE library_name='nonfiction'"
            ).fetchone() == ("queued",)
        assert not supervisor.recovery_required
    finally:
        supervisor.stop()


def _remove_paused_addition(
    path: Path,
    *,
    on_screen: bool,
    failed_book: bool,
    additions: tuple[str, ...],
    removed_at: int = 60,
) -> None:
    """Add libraries in Settings while paused, then remove the first of them."""
    repository = open_repository(path)
    try:
        repository._connection.execute(
            "INSERT INTO owner_settings VALUES(1,1,?)",
            (_canonical_json(_owner_settings(1, "fiction").model_dump()),),
        )
        repository._connection.executemany(
            "INSERT INTO owner_setting_secrets VALUES(?,?)",
            (
                ("connection.primary.key", "target-secret-1234"),
                ("owner.password.verifier", "$argon2id$synthetic"),
            ),
        )
        # A manual scan shows a run; a plain poll shows none.
        repository.request_review_scan(
            "primary",
            "fiction",
            "lib-1",
            _PRODUCER,
            1,
            trigger=PreparationTrigger.MANUAL_SCAN if on_screen else None,
        )
        discovery = repository.claim_review_pipeline_action(2)
        assert discovery is not None
        repository.complete_review_discovery(
            discovery,
            1,
            "a" * 64,
            (
                CatalogueEntry(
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
                ),
            ),
            3,
        )
        extraction = repository.claim_review_pipeline_action(4)
        assert extraction is not None
        repository.set_review_pipeline_paused(True, 5)
        store = repository.owner_settings_store()
        store.write(_owner_settings(2, "fiction", *additions), 1, (), accepted_at=50)
        assert repository.deferred_library_additions() == tuple(
            ("primary", name) for name in sorted(additions)
        )
        if failed_book:
            # The claimed book fails for good, and the next claim closes the
            # fiction scan while the additions still wait.
            repository.fail_review_pipeline_action(extraction, "failed", False, 55)
            assert repository.claim_review_pipeline_action(56) is None
            assert repository._connection.execute(
                "SELECT state FROM review_preparation_scans"
            ).fetchone() == ("completed",)
        store.write(
            _owner_settings(3, "fiction", *additions[1:]),
            2,
            (),
            accepted_at=removed_at,
        )
    finally:
        repository.close()


@pytest.mark.parametrize("failed_book", (False, True), ids=("working", "failed_book"))
@pytest.mark.parametrize(
    "additions",
    (("nonfiction",), ("nonfiction", "other")),
    ids=("only_addition", "one_of_two"),
)
@pytest.mark.parametrize("on_screen", (False, True), ids=("no_run", "run_on_screen"))
def test_removing_a_paused_addition_in_settings_leaves_a_store_that_opens(
    tmp_path: Path,
    on_screen: bool,
    additions: tuple[str, ...],
    failed_book: bool,
) -> None:
    """#2502: Settings removes a library added in the same pause, and it opens.

    The owner pauses preparation, adds one library or two in Settings, and
    removes the first again while still paused, after the run's last scanned
    library finished or while it still works. The removal shows the run
    without that library: with no other addition and no run before the
    pause, nothing is shown; another addition keeps the run waiting; and a
    run whose every library finished shows that it finished, with the book
    that failed. The database opens again after the removal. Negative
    control: with the removal leaving the run's state as it was, a run on
    screen whose library finished during the pause stays waiting with only
    finished libraries, and reopening the database fails.
    """
    path = tmp_path / "application.sqlite3"
    _remove_paused_addition(
        path, on_screen=on_screen, failed_book=failed_book, additions=additions
    )

    reopened = open_repository(path, create=False)
    try:
        assert reopened.review_pipeline_paused()
        assert reopened.deferred_library_additions() == tuple(
            ("primary", name) for name in additions[1:]
        )
        current = reopened.preparation_presentation(60)
        if not on_screen and len(additions) == 1:
            assert current is None
            assert reopened._connection.execute(
                "SELECT COUNT(*) FROM review_preparation_presentation"
            ).fetchone() == (0,)
            return
        assert current is not None
        if on_screen and failed_book and len(additions) == 1:
            assert current.state is PreparationRunState.COMPLETED_WITH_FAILURES
            assert current.completed_at == current.updated_at == 60
            assert current.passage.failed == 1
        else:
            assert current.state is PreparationRunState.BLOCKED
            assert current.completed_at is None
        assert [item.trigger for item in current.triggers] == [
            *((PreparationTrigger.MANUAL_SCAN,) if on_screen else ()),
            PreparationTrigger.LIBRARY_ADDED,
        ]
    finally:
        reopened.close()


def test_removing_a_paused_addition_with_the_clock_behind_leaves_a_store_that_opens(
    tmp_path: Path,
) -> None:
    """#2502: a removal stamped before the run's latest time keeps that time.

    The run's library finished at 56 while the addition waited; the owner
    then removes the addition from a clock that reads 52. The run shows that
    it finished at its own latest time, never before a row it shows, and the
    database opens again. Negative control: with the removal refreshing the
    run at the clock's time, the run's latest time falls before its finished
    library's and reopening the database fails.
    """
    path = tmp_path / "application.sqlite3"
    _remove_paused_addition(
        path,
        on_screen=True,
        failed_book=True,
        additions=("nonfiction",),
        removed_at=52,
    )

    reopened = open_repository(path, create=False)
    try:
        current = reopened.preparation_presentation(60)
        assert current is not None
        assert current.state is PreparationRunState.COMPLETED_WITH_FAILURES
        assert current.completed_at == current.updated_at == 56
    finally:
        reopened.close()


_SCAN_REQUEST_CONTENTION_LOG = (
    '{"code":"contention","event":"preparation_scan_request_contended",'
    '"level":"warning"}'
)


@pytest.mark.parametrize("holder", ("writer", "reader"))
def test_scheduled_scan_request_blocked_by_another_connection_retries_on_a_later_pass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    holder: str,
) -> None:
    """#2463: a scheduled scan request that meets a held lock waits a pass.

    From the scheduler's first scan request a second connection holds the
    database. As a writer (BEGIN IMMEDIATE, RESERVED) it makes the request's
    own BEGIN IMMEDIATE plainly busy with nothing begun. As a reader (an open
    read transaction, SHARED, as a long Activity read holds), the request
    begins and writes its rows, and its commit is busy, so the rows are rolled
    back. Either is contention, not a persistence failure: start
    and later scheduling passes leave the stored scans exactly as they were and
    keep preparation running, and once the lock is released a later pass
    requests the scan. Negative control: without the scheduler's catch of
    ReviewPipelineScanRequestContention in `_schedule_due`, `start()` raises
    and latches `recovery_required`, so this test fails at `start()`.
    """
    import threading
    import time

    from mechanical_librarian.application.review_pipeline import (
        ReviewPreparationSupervisor,
        pipeline_scan_id,
    )

    path = tmp_path / "application.sqlite3"
    root = open_repository(path)
    admission = OperationAdmission()
    pipeline = _pipeline(root, path, admission=admission)
    pipeline._discover = lambda *_: (1, "a" * 64, ())
    pipeline._observation_repository_factory = lambda: open_repository(
        path, authority=root.authority, cross_thread=True
    )
    blocker = sqlite3.connect(
        path, timeout=0, isolation_level=None, check_same_thread=False
    )
    blocking = threading.Lock()
    attempts = threading.Semaphore(0)
    blocked_attempts: list[bool] = []
    original_request = SQLiteMetadataReportRepository.request_review_scan
    original_claim = SQLiteMetadataReportRepository.claim_review_pipeline_action

    def short_timeout_while_blocked(
        repository: SQLiteMetadataReportRepository, call: Callable[[], _T]
    ) -> tuple[bool, _T]:
        with blocking:
            blocked = blocker.in_transaction
        connection = repository._connection
        (timeout,) = connection.execute("PRAGMA busy_timeout").fetchone()
        # Only an attempt the blocker holds waits 1 ms instead of the production
        # busy timeout, so it contends at once.
        if blocked:
            connection.execute("PRAGMA busy_timeout=1")
        try:
            return blocked, call()
        finally:
            connection.execute(f"PRAGMA busy_timeout={timeout}")

    def request(
        repository: SQLiteMetadataReportRepository,
        *args: object,
        **kwargs: object,
    ) -> object:
        with blocking:
            if not blocked_attempts:
                # Another connection takes the database just as the first
                # scan is scheduled.
                if holder == "writer":
                    blocker.execute("BEGIN IMMEDIATE")
                else:
                    blocker.execute("BEGIN")
                    blocker.execute(
                        "SELECT count(*) FROM review_preparation_scans"
                    ).fetchone()
            blocked_attempts.append(blocker.in_transaction)
        try:
            return short_timeout_while_blocked(
                repository,
                lambda: original_request(repository, *args, **kwargs),  # type: ignore[arg-type]
            )[1]
        finally:
            attempts.release()

    def claim(
        repository: SQLiteMetadataReportRepository, claimed_at: int
    ) -> PipelineAction | None:
        return short_timeout_while_blocked(
            repository, lambda: original_claim(repository, claimed_at)
        )[1]

    monkeypatch.setattr(SQLiteMetadataReportRepository, "request_review_scan", request)
    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "claim_review_pipeline_action", claim
    )
    before = _preparation_rows(root)
    assert before[0] == ()  # no scan yet, so the library is due at once
    supervisor = ReviewPreparationSupervisor(
        pipeline, polling_interval_seconds=60, clock=lambda: int(time.time())
    )
    released = False
    try:
        supervisor.start()
        # The start pass and at least one `_run` pass both met the lock.
        for _ in range(2):
            assert attempts.acquire(timeout=10)
        assert blocked_attempts[:2] == [True, True]
        assert not pipeline.recovery_required
        assert pipeline.recovery_incidents == ()
        with blocking:
            # The failed attempts left the stored scans exactly as they were.
            assert _preparation_rows(root) == before
            blocker.execute("ROLLBACK")
            released = True
        scan_id = pipeline_scan_id("primary", "fiction")
        deadline = time.monotonic() + 10
        while not root._connection.execute(
            "SELECT 1 FROM review_preparation_scans WHERE scan_id=?", (scan_id,)
        ).fetchone():
            assert time.monotonic() < deadline, "the scan was never requested"
            assert not pipeline.recovery_required
            time.sleep(0.05)
        assert not pipeline.recovery_required
        assert pipeline.recovery_incidents == ()
    finally:
        if not released:
            with blocking:
                blocker.execute("ROLLBACK")
        supervisor.stop()
        blocker.close()
        root.close()
    assert False in blocked_attempts
    lines = capsys.readouterr().err.splitlines()
    assert lines.count(_SCAN_REQUEST_CONTENTION_LOG) >= 2
    assert set(lines) <= {_SCAN_REQUEST_CONTENTION_LOG, _CONTENTION_LOG}


_SCAN_REQUEST_FAULTS = (
    "busy",
    "busy_snapshot",
    "locked",
    "ioerr",
    "busy_unreleased_scope",
    "busy_open_connection_transaction",
)


@pytest.mark.parametrize("fault", _SCAN_REQUEST_FAULTS, ids=_SCAN_REQUEST_FAULTS)
def test_only_released_plain_busy_scan_request_skips_and_every_other_failure_latches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fault: str,
) -> None:
    """#2463: only a released plain SQLITE_BUSY scheduled request is contention.

    Every other failure of the scheduler's scan request, or one whose rollback
    cannot be proven released, still stops preparation for recovery at start.
    Negative control: with the busy case also latching, the ``busy`` case fails.
    """
    from mechanical_librarian.adapters.persistence.transactions import (
        TransactionScope,
    )
    from mechanical_librarian.application.review_pipeline import (
        ReviewPreparationSupervisor,
    )

    codes = {
        "busy_snapshot": sqlite3.SQLITE_BUSY_SNAPSHOT,
        "locked": sqlite3.SQLITE_LOCKED,
        "ioerr": sqlite3.SQLITE_IOERR,
    }
    contended = fault == "busy"
    path = tmp_path / "application.sqlite3"
    root = open_repository(path)
    pipeline = _pipeline(root, path)
    pipeline._observation_repository_factory = lambda: open_repository(
        path, authority=root.authority, cross_thread=True
    )

    def request_scope(scope: TransactionScope) -> bool:
        return scope._savepoint.startswith("request_review_scan_")

    def failure() -> sqlite3.OperationalError:
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = codes.get(fault, sqlite3.SQLITE_BUSY)
        return error

    original_begin = TransactionScope.begin
    started = TransactionScope.started

    def begin(scope: TransactionScope) -> None:
        if request_scope(scope):
            if fault == "busy_open_connection_transaction":
                # The scope never started, but its connection is still inside
                # a transaction, so the release cannot be proven.
                scope._connection.execute("BEGIN")
                raise failure()
            if fault != "busy_unreleased_scope":
                raise failure()
        original_begin(scope)

    def unreleased(scope: TransactionScope) -> bool:
        return True if request_scope(scope) else started.fget(scope)

    original_request = SQLiteMetadataReportRepository.request_review_scan

    def request(
        repository: SQLiteMetadataReportRepository, *args: object, **kwargs: object
    ) -> object:
        if fault == "busy_unreleased_scope":
            # The request itself fails busy after its scope began, and the
            # rollback cannot be shown to have released it.
            def raise_busy(*_: object, **__: object) -> None:
                raise failure()

            monkeypatch.setattr(
                type(repository._review_scans),
                "_request_review_scan_unpaused",
                raise_busy,
            )
        return original_request(repository, *args, **kwargs)  # type: ignore[arg-type]

    before = _preparation_rows(root)
    monkeypatch.setattr(TransactionScope, "begin", begin)
    monkeypatch.setattr(SQLiteMetadataReportRepository, "request_review_scan", request)
    if fault == "busy_unreleased_scope":
        monkeypatch.setattr(TransactionScope, "started", property(unreleased))
    supervisor = ReviewPreparationSupervisor(pipeline, polling_interval_seconds=60)
    try:
        if contended:
            supervisor.start()
        else:
            with pytest.raises(ReviewPipelineError):
                supervisor.start()
        assert pipeline.recovery_required is not contended
    finally:
        supervisor.stop()
        monkeypatch.undo()
        assert _preparation_rows(root) == before
        root.close()
    err = capsys.readouterr().err
    assert (_SCAN_REQUEST_CONTENTION_LOG in err) is contended


_START_CONTENTION_LOG = (
    '{"code":"contention","event":"preparation_start_contended","level":"warning"}'
)


@pytest.mark.parametrize("dormant", (False, True), ids=("start", "dormant"))
@pytest.mark.parametrize("step", ("recover", "drain"))
@pytest.mark.parametrize("holder", ("writer", "reader"))
def test_start_step_blocked_by_another_connection_is_tried_again_before_any_claim(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    holder: str,
    step: str,
    dormant: bool,
) -> None:
    """#2466: a start step that meets a held lock is tried again, not latched.

    A claim was left running by an earlier process and a library addition was
    deferred, so start has both an interruption to recover and an addition to
    take in. From the step's first attempt a second connection holds the
    database: as a writer (BEGIN IMMEDIATE) the step's own BEGIN IMMEDIATE is
    plainly busy; as a reader (an open read transaction) the step writes its
    rows and its commit is busy, so they are rolled back. Plain start and
    dormant start (whose addition step runs in `admit`) both leave the stored
    state exactly as it was, keep the start pending without a claim, and once
    the lock is released recover and take in the addition before the first
    claim. Negative control: without the catch of
    ReviewPipelineStartContention in `start`, `admit` and the pending start in
    `_run`, plain start and `admit` raise and dormant recovery latches
    `recovery_required`, so this test fails.
    """
    import threading
    import time

    from mechanical_librarian.application.review_pipeline import (
        ReviewPreparationSupervisor,
    )

    path = tmp_path / "application.sqlite3"
    # An earlier process claimed the work and stopped before settling it.
    assert root.claim_review_pipeline_action(4) is not None
    # A second library was added while preparation was paused, and its addition
    # is still to be taken in. Each is at the work's own last time; an
    # addition stamped later is covered by the #2471 tests.
    root.set_review_pipeline_paused(True, 4)
    assert (
        root.request_library_addition("primary", "nonfiction", "lib-2", _PRODUCER, 4)
        is None
    )
    root.set_review_pipeline_paused(False, 4)
    assert root.deferred_library_additions() == (("primary", "nonfiction"),)
    assert {
        state
        for (state,) in root._connection.execute(
            "SELECT state FROM review_preparation_work"
        )
    } == {"running"}
    pipeline = _pipeline(root, path)
    # The added library is configured now.
    pipeline._libraries[("primary", "nonfiction")] = ("lib-2", _PRODUCER)
    pipeline._observation_repository_factory = lambda: open_repository(
        path, authority=root.authority, cross_thread=True
    )
    blocker = sqlite3.connect(
        path, timeout=0, isolation_level=None, check_same_thread=False
    )
    observer = sqlite3.connect(path, isolation_level=None, check_same_thread=False)

    def stored() -> tuple[object, ...]:
        # The stored preparation and its deferred additions, read from any lane.
        return tuple(
            tuple(observer.execute(f"SELECT * FROM {table} ORDER BY 1"))
            for table in (
                "review_preparation_scans",
                "review_preparation_work",
                "review_preparation_control",
                "review_preparation_owner_control",
                "review_preparation_presentation",
            )
        )

    blocking = threading.Lock()
    attempts = threading.Semaphore(0)
    events: list[tuple[str, bool, bool]] = []
    originals: dict[str, Callable[..., object]] = {
        "recover": SQLiteMetadataReportRepository.recover_review_pipeline,
        "drain": SQLiteMetadataReportRepository.drain_library_additions,
    }

    def guarded(name: str) -> Callable[..., object]:
        original = originals[name]

        def call(repository: SQLiteMetadataReportRepository, *args: object) -> object:
            with blocking:
                if name == step and not any(event[0] == step for event in events):
                    # Another connection takes the database just as the step
                    # first runs, after any step before it has succeeded.
                    before.append(stored())
                    if holder == "writer":
                        blocker.execute("BEGIN IMMEDIATE")
                    else:
                        blocker.execute("BEGIN")
                        blocker.execute(
                            "SELECT count(*) FROM review_preparation_scans"
                        ).fetchone()
                blocked = blocker.in_transaction
            connection = repository._connection
            (timeout,) = connection.execute("PRAGMA busy_timeout").fetchone()
            # Only an attempt the blocker holds waits 1 ms instead of the
            # production busy timeout, so it contends at once.
            if blocked:
                connection.execute("PRAGMA busy_timeout=1")
            try:
                result = original(repository, *args)
            except BaseException:
                events.append((name, blocked, False))
                raise
            else:
                events.append((name, blocked, True))
                return result
            finally:
                connection.execute(f"PRAGMA busy_timeout={timeout}")
                if blocked:
                    attempts.release()

        return call

    def claim(
        _repository: SQLiteMetadataReportRepository, _claimed_at: int
    ) -> PipelineAction | None:
        events.append(("claim", False, True))
        return None

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "recover_review_pipeline", guarded("recover")
    )
    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "drain_library_additions", guarded("drain")
    )
    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "claim_review_pipeline_action", claim
    )
    before: list[object] = []
    supervisor = ReviewPreparationSupervisor(pipeline)
    released = False
    try:
        if dormant:
            supervisor.start_dormant()
            supervisor.admit()
        else:
            supervisor.start()
        # The first attempt and at least one later one both met the lock.
        for _ in range(2):
            assert attempts.acquire(timeout=10)
        assert not pipeline.recovery_required
        assert pipeline.recovery_incidents == ()
        with blocking:
            # Every attempt the blocker held failed, the first being the step.
            blocked = [event for event in events if event[1]]
            assert blocked[0] == (step, True, False)
            assert not any(ok for _, _, ok in blocked)
            # Nothing was claimed and the failed attempts changed nothing.
            assert not any(name == "claim" for name, _, _ in events)
            assert before == [stored()]
            blocker.execute("ROLLBACK")
            released = True
        deadline = time.monotonic() + 10
        while not any(name == "claim" for name, _, _ in events):
            assert time.monotonic() < deadline, "preparation never claimed"
            assert not pipeline.recovery_required
            time.sleep(0.05)
        assert not pipeline.recovery_required
        assert pipeline.recovery_incidents == ()
        first_claim = next(
            index for index, (name, _, _) in enumerate(events) if name == "claim"
        )
        succeeded = {name for name, _, ok in events[:first_claim] if ok}
        assert succeeded == {"recover", "drain"}
        # Recovery returned the interrupted claim and the addition was taken in.
        assert {
            state
            for (state,) in root._connection.execute(
                "SELECT state FROM review_preparation_work"
            )
        } == {"queued"}
        assert root.deferred_library_additions() == ()
    finally:
        if not released:
            with blocking:
                if blocker.in_transaction:
                    blocker.execute("ROLLBACK")
        supervisor.stop()
        blocker.close()
        observer.close()
    assert any(blocked and not ok for _, blocked, ok in events)
    lines = capsys.readouterr().err.splitlines()
    assert lines.count(_START_CONTENTION_LOG) >= 2
    assert set(lines) <= {_START_CONTENTION_LOG}


_START_STEP_FAULTS = (
    "busy",
    "busy_snapshot",
    "locked",
    "ioerr",
    "busy_unreleased_scope",
    "busy_open_connection_transaction",
)


@pytest.mark.parametrize("fault", _START_STEP_FAULTS, ids=_START_STEP_FAULTS)
@pytest.mark.parametrize("step", ("recover", "question_check", "drain"))
def test_only_released_plain_busy_start_step_waits_and_every_other_failure_latches(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    step: str,
    fault: str,
) -> None:
    """#2466: only a released plain SQLITE_BUSY start step is contention.

    The start steps are recovery's reset, the question checks recovery retries
    one case at a time, and taking in deferred library additions. A released
    plain busy in any of them keeps the start pending with nothing claimed and
    nothing changed; every other failure, or one whose rollback cannot be
    proven released, still stops preparation for recovery at start.
    Negative control: with the busy case also latching, the ``busy`` cases
    fail.
    """
    import time

    from mechanical_librarian.adapters.persistence import question_check_runner
    from mechanical_librarian.adapters.persistence.transactions import (
        TransactionScope,
    )
    from mechanical_librarian.application.review_pipeline import (
        ReviewPreparationSupervisor,
    )

    codes = {
        "busy_snapshot": sqlite3.SQLITE_BUSY_SNAPSHOT,
        "locked": sqlite3.SQLITE_LOCKED,
        "ioerr": sqlite3.SQLITE_IOERR,
    }
    savepoints = {
        "recover": "recover_review_pipeline_",
        "question_check": "retry_question_check_",
        "drain": "drain_library_additions_",
    }
    contended = fault == "busy"
    path = tmp_path / "application.sqlite3"
    pipeline = _pipeline(root, path)
    pipeline._observation_repository_factory = lambda: open_repository(
        path, authority=root.authority, cross_thread=True
    )
    if step == "question_check":
        # One case still owes its question check.
        monkeypatch.setattr(
            question_check_runner, "retry_cases", lambda *_, **__: ("case-1",)
        )
        import mechanical_librarian.adapters.persistence.metadata_reports as reports

        monkeypatch.setattr(reports, "retry_cases", lambda *_, **__: ("case-1",))

    def step_scope(scope: TransactionScope) -> bool:
        return scope._savepoint.startswith(savepoints[step])

    def failure() -> sqlite3.OperationalError:
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = codes.get(fault, sqlite3.SQLITE_BUSY)
        return error

    original_begin = TransactionScope.begin
    original_started = TransactionScope.started
    attempts: list[str] = []

    def begin(scope: TransactionScope) -> None:
        if step_scope(scope):
            attempts.append(step)
            if fault == "busy_open_connection_transaction":
                # The scope never started, but its connection is still inside
                # a transaction, so the release cannot be proven.
                scope._connection.execute("BEGIN")
                raise failure()
            if fault != "busy_unreleased_scope":
                raise failure()
        original_begin(scope)

    original_commit = TransactionScope.commit

    def commit(scope: TransactionScope, **kwargs: object) -> None:
        if step_scope(scope) and fault == "busy_unreleased_scope":
            # The commit fails busy and the rollback cannot be shown to have
            # released the scope.
            raise failure()
        original_commit(scope, **kwargs)  # type: ignore[arg-type]

    def unreleased(scope: TransactionScope) -> bool:
        if step_scope(scope) and fault == "busy_unreleased_scope":
            return True
        return original_started.fget(scope)

    claims: list[int] = []
    original_claim = SQLiteMetadataReportRepository.claim_review_pipeline_action

    def claim(
        repository: SQLiteMetadataReportRepository, claimed_at: int
    ) -> PipelineAction | None:
        claims.append(claimed_at)
        return original_claim(repository, claimed_at)

    if step == "question_check":

        def current(*_: object) -> None:
            if fault == "busy_unreleased_scope":
                # The check fails busy after its scope began, and the
                # rollback cannot be shown to have released it.
                raise failure()

        monkeypatch.setattr(
            SQLiteMetadataReportRepository, "_require_shadow_case_current", current
        )
    before = _preparation_rows(root)
    monkeypatch.setattr(TransactionScope, "begin", begin)
    monkeypatch.setattr(TransactionScope, "commit", commit)
    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "claim_review_pipeline_action", claim
    )
    if fault == "busy_unreleased_scope":
        monkeypatch.setattr(TransactionScope, "started", property(unreleased))
    supervisor = ReviewPreparationSupervisor(pipeline)
    try:
        if contended:
            supervisor.start()
            deadline = time.monotonic() + 10
            while attempts.count(step) < 2:
                assert time.monotonic() < deadline, "the start step was not retried"
                time.sleep(0.05)
            assert claims == []
        else:
            with pytest.raises(ReviewPipelineError):
                supervisor.start()
        assert pipeline.recovery_required is not contended
    finally:
        supervisor.stop()
        monkeypatch.undo()
        assert _preparation_rows(root) == before
    err = capsys.readouterr().err
    assert (_START_CONTENTION_LOG in err) is contended


def test_each_recovery_resets_work_an_earlier_process_left_running(
    root: SQLiteMetadataReportRepository, tmp_path: Path
) -> None:
    """#2466: the reset a contended start skips on its retry is skipped only
    within that start. A later recovery by the same pipeline, as a supervisor
    started again after a stop runs, resets work left running since.

    Negative control: with `_recovery_reset` left set once `recover()`
    completes, the second recovery leaves the work running and this fails."""
    path = tmp_path / "application.sqlite3"
    assert root.claim_review_pipeline_action(4) is not None
    pipeline = _pipeline(root, path)
    work = "SELECT state FROM review_preparation_work"

    pipeline.recover()
    assert {state for (state,) in root._connection.execute(work)} == {"queued"}

    # An earlier run of the same pipeline claimed the work and stopped
    # without settling it.
    assert root.claim_review_pipeline_action(5) is not None
    assert {state for (state,) in root._connection.execute(work)} == {"running"}
    pipeline.recover()
    assert {state for (state,) in root._connection.execute(work)} == {"queued"}


@pytest.mark.parametrize("restart", ("start", "dormant"))
def test_restart_after_a_stopped_pending_start_resets_work_left_running_since(
    root: SQLiteMetadataReportRepository,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    restart: str,
) -> None:
    """#2466: the reset a pending start skips on its retry belongs to that
    start alone. A start whose question check met plain busy after its reset
    committed is stopped while still pending; another process then claims the
    work and dies. The same supervisor started again, plainly or dormant and
    then admitted, recovers that work to queued before any claim.

    Negative control: without clearing `_recovery_reset` when a new start
    begins, the restart skips the reset, the first claim sees the work still
    running, and this fails for both restart paths."""
    import time

    import mechanical_librarian.adapters.persistence.metadata_reports as reports
    from mechanical_librarian.adapters.persistence import question_check_runner
    from mechanical_librarian.adapters.persistence.transactions import (
        TransactionScope,
    )
    from mechanical_librarian.application.review_pipeline import (
        ReviewPreparationSupervisor,
    )

    path = tmp_path / "application.sqlite3"
    work = "SELECT state FROM review_preparation_work"
    # An earlier process claimed the work and stopped before settling it.
    assert root.claim_review_pipeline_action(4) is not None
    pipeline = _pipeline(root, path)
    pipeline._observation_repository_factory = lambda: open_repository(
        path, authority=root.authority, cross_thread=True
    )
    contend = True
    attempts: list[str] = []

    def owed(*_: object, **__: object) -> tuple[str, ...]:
        # One case owes its question check while the first start contends.
        return ("case-1",) if contend else ()

    monkeypatch.setattr(question_check_runner, "retry_cases", owed)
    monkeypatch.setattr(reports, "retry_cases", owed)
    original_begin = TransactionScope.begin

    def begin(scope: TransactionScope) -> None:
        if contend and scope._savepoint.startswith("retry_question_check_"):
            # Another connection holds the database: plain, released busy.
            attempts.append("question_check")
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        original_begin(scope)

    original_claim = SQLiteMetadataReportRepository.claim_review_pipeline_action
    claims: list[set[object]] = []

    def claim(
        repository: SQLiteMetadataReportRepository, _claimed_at: int
    ) -> PipelineAction | None:
        # What the work's state is when the supervisor first claims.
        claims.append({state for (state,) in repository._connection.execute(work)})
        return None

    monkeypatch.setattr(TransactionScope, "begin", begin)
    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "claim_review_pipeline_action", claim
    )
    supervisor = ReviewPreparationSupervisor(pipeline)
    try:
        supervisor.start()
        deadline = time.monotonic() + 10
        while not attempts:
            assert time.monotonic() < deadline, "the question check never ran"
            time.sleep(0.05)
        # The reset committed and the start is pending on its question check.
        assert {state for (state,) in root._connection.execute(work)} == {"queued"}
        assert claims == []
        supervisor.stop()
        assert not pipeline.recovery_required
        # Another process claims the work and dies before settling it.
        contend = False
        assert original_claim(root, 5) is not None
        assert {state for (state,) in root._connection.execute(work)} == {"running"}
        if restart == "dormant":
            supervisor.start_dormant()
            supervisor.admit()
        else:
            supervisor.start()
        deadline = time.monotonic() + 10
        while not claims:
            assert time.monotonic() < deadline, "preparation never claimed"
            assert not pipeline.recovery_required
            time.sleep(0.05)
        assert claims[0] == {"queued"}
        assert not pipeline.recovery_required
    finally:
        supervisor.stop()


def _contended_recovery(
    path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[
    SQLiteMetadataReportRepository,
    ReviewPreparationPipeline,
    list[str],
    Callable[[str], None],
]:
    """A configured library due at once, whose start recovery meets a held lock.

    While the returned holder is ``"writer"``, a second connection takes the
    database (BEGIN IMMEDIATE) for each recovery attempt and releases it once
    the attempt has failed, so the owner's own writes between attempts go
    through; it waits for an owner's write in progress before it takes the
    database. ``events`` records each recovery attempt and each scan request
    the scheduler makes, in order.
    """
    import threading

    root = open_repository(path)
    pipeline = _pipeline(root, path)
    pipeline._discover = lambda *_: (1, "a" * 64, ())
    pipeline._observation_repository_factory = lambda: open_repository(
        path, authority=root.authority, cross_thread=True
    )
    blocker = sqlite3.connect(
        path, timeout=10, isolation_level=None, check_same_thread=False
    )
    lock = threading.Lock()
    events: list[str] = []
    holding = ["writer"]
    original_recover = SQLiteMetadataReportRepository.recover_review_pipeline
    original_request = pipeline.request

    def recover(repository: SQLiteMetadataReportRepository, *args: object) -> None:
        with lock:
            blocked = holding[0] == "writer"
            if blocked:
                blocker.execute("BEGIN IMMEDIATE")
        connection = repository._connection
        (timeout,) = connection.execute("PRAGMA busy_timeout").fetchone()
        if blocked:
            connection.execute("PRAGMA busy_timeout=1")
        try:
            original_recover(repository, *args)  # type: ignore[arg-type]
        except BaseException:
            events.append("recover_contended")
            raise
        else:
            events.append("recover")
        finally:
            connection.execute(f"PRAGMA busy_timeout={timeout}")
            if blocked:
                with lock:
                    blocker.execute("ROLLBACK")

    def request(*args: object, **kwargs: object) -> object:
        events.append("request")
        return original_request(*args, **kwargs)  # type: ignore[arg-type]

    def hold(state: str) -> None:
        with lock:
            holding[0] = state
            if state == "closed":
                blocker.close()

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "recover_review_pipeline", recover
    )
    monkeypatch.setattr(pipeline, "request", request)
    return root, pipeline, events, hold


def test_resume_during_a_pending_start_schedules_only_once_the_start_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2466: the owner's Resume during a pending start schedules no scan.

    A configured library has no scan yet, so it is due at once, and the
    start's recovery meets a held lock on every attempt, so the start stays
    pending and a lane tries it again about every second. The owner presses
    Resume (`set_paused(False)`) in that window, and the lane tries recovery
    at least twice more: no scan is requested. Once the lock is released,
    recovery succeeds and the lane's own schedule requests the scan, after
    recovery. Negative control: without the pending-start gate in
    `_schedule_due`, `set_paused(False)` requests the scan before recovery
    has succeeded, so the first assertion on ``events`` fails.
    """
    import time

    from mechanical_librarian.application.review_pipeline import (
        ReviewPreparationSupervisor,
    )

    path = tmp_path / "application.sqlite3"
    root, pipeline, events, hold = _contended_recovery(path, monkeypatch)
    supervisor = ReviewPreparationSupervisor(
        pipeline, polling_interval_seconds=60, clock=lambda: int(time.time())
    )
    try:
        supervisor.start()
        assert events == ["recover_contended"]
        supervisor.set_paused(False)
        deadline = time.monotonic() + 10
        while events.count("recover_contended") < 3:
            assert time.monotonic() < deadline, "the lane never tried again"
            time.sleep(0.05)
        assert "request" not in events
        assert not pipeline.recovery_required
        hold("released")
        deadline = time.monotonic() + 10
        while "request" not in events:
            assert time.monotonic() < deadline, "the scan was never requested"
            assert not pipeline.recovery_required
            time.sleep(0.05)
        first_request = events.index("request")
        assert "recover" in events[:first_request]
        assert set(events[: events.index("recover")]) == {"recover_contended"}
        assert not pipeline.recovery_required
    finally:
        hold("released")
        supervisor.stop()
        hold("closed")
        root.close()


def test_stop_during_a_retried_start_step_schedules_no_scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#2466: a stop that lands while a retried start step runs schedules nothing.

    A configured library is due at once and the start's recovery meets a held
    lock, so the start stays pending. The lane's retry is held until the owner
    has begun to stop, and then succeeds: the lane ends without requesting a
    scan. Negative control: without the stop check after a retried step
    succeeds in `_run`, the lane schedules the due library, so ``events``
    records a request and this fails.
    """
    import threading
    import time

    from mechanical_librarian.application.review_pipeline import (
        ReviewPreparationSupervisor,
    )

    path = tmp_path / "application.sqlite3"
    root, pipeline, events, hold = _contended_recovery(path, monkeypatch)
    supervisor = ReviewPreparationSupervisor(
        pipeline, polling_interval_seconds=60, clock=lambda: int(time.time())
    )
    retrying = threading.Event()
    contended_recover = SQLiteMetadataReportRepository.recover_review_pipeline

    def recover_after_stop(
        repository: SQLiteMetadataReportRepository, *args: object
    ) -> None:
        if events:
            # The retry runs only once the owner has begun to stop.
            hold("released")
            retrying.set()
            deadline = time.monotonic() + 10
            while not supervisor._stop.is_set():
                assert time.monotonic() < deadline, "the stop never began"
                time.sleep(0.01)
        contended_recover(repository, *args)  # type: ignore[arg-type]

    monkeypatch.setattr(
        SQLiteMetadataReportRepository, "recover_review_pipeline", recover_after_stop
    )
    stopper = threading.Thread(target=supervisor.stop)
    try:
        supervisor.start()
        assert events == ["recover_contended"]
        assert retrying.wait(10)
        stopper.start()
        stopper.join(10)
        assert not stopper.is_alive()
        assert events == ["recover_contended", "recover"]
        assert not pipeline.recovery_required
    finally:
        hold("released")
        if not stopper.is_alive():
            supervisor.stop()
        hold("closed")
        root.close()
