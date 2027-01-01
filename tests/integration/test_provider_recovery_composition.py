from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    _provider_recovery_outbox_id,
    open_repository,
)
from mechanical_librarian.adapters.persistence.provider_recovery import (
    SQLiteProviderRecoveryStore,
)
from mechanical_librarian.adapters.providers.google_books_metadata import (
    GoogleBooksMetadataProvider,
)
from mechanical_librarian.adapters.providers.inventaire_metadata import (
    InventaireMetadataProvider,
    InventairePacer,
)
from mechanical_librarian.adapters.providers.retry_safety import ProviderRequestPacer
from mechanical_librarian.application import provider_retry_successor
from mechanical_librarian.application.catalogue import (
    CatalogueEntry,
    CatalogueReader,
    LibraryRead,
)
from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    LibraryConfiguration,
    MediaMountConfiguration,
    ProviderConnectionConfiguration,
    ReviewWebConfiguration,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.failure_diagnostics import (
    provider_result_diagnostics,
)
from mechanical_librarian.application.metadata_report import (
    InspectionResult,
    MetadataReportError,
    ProviderLaneResult,
    ProviderResult,
    TargetFile,
    TargetSnapshot,
    audiobook_discovery_plan,
    metadata_discovery_plan,
    provider_observation,
)
from mechanical_librarian.application.operations import provider_recovery_incidents
from mechanical_librarian.application.provider_evidence import (
    ProviderAttemptRecord,
    ProviderOperationalEvidence,
)
from mechanical_librarian.application.provider_recovery_policy import (
    provider_recovery_decision,
)
from mechanical_librarian.application.provider_recovery_runner import RecoveryRun
from mechanical_librarian.application.review_pipeline import (
    PipelineAction,
    ReviewPipelineError,
    ReviewPreparationSupervisor,
)
from mechanical_librarian.application.review_pipeline_stages import ReviewPipelineStages
from mechanical_librarian.application.reviewer_access import (
    ReviewerAccessApplicationError,
    ReviewerAccessOperations,
)
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain.failure_diagnostics import (
    FailureCategory,
    FailureComponent,
    FailureDiagnostic,
    FailureStage,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderObservation,
    ProviderRequestAccounting,
    ProviderStatus,
    TargetFacts,
    audio_set_content_digest,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.provider_recovery import ProviderRecoveryJob
from tests.support.audiobook_providers import target_title_claim
from tests.support.audiobook_reports import (
    audio_local_claims,
    audio_target_fields,
    recorded_dispatch,
)
from tests.support.metadata_report_doubles import single_track_audio_facts
from tests.support.proposal_evidence import _claim, _provider
from tests.support.store_runtime import quiet_store_runtime
from tests.unit.review_app_fixture import create_transport_test_app


class _ReviewerAccess:
    def dispatch_cover_observation(self):
        raise ReviewerAccessApplicationError("not_configured")

    def current_cover_observation_identity(self):
        return None

    def current_description_rewrite_identity(self):
        return None

    def current_taste_build_model(self):
        return None

    def current_taste_judge_model(self):
        return None

    def no_suggestions_due(self) -> None:
        return None

    def revision_is_current(self, _revision: int) -> bool:
        return True

    def cover_observation_ready(self) -> tuple[int, str] | None:
        return None

    def paused_services(self, _libraries: object) -> tuple[dict[str, object], ...]:
        return ()

    def daily_limits(self) -> tuple[dict[str, object], ...]:
        return ()


def _reviewer_access(
    _database: Path, _configuration: ApplicationConfiguration
) -> ReviewerAccessOperations:
    return cast("ReviewerAccessOperations", _ReviewerAccess())


class _TargetReader:
    snapshots: dict[str, TargetSnapshot] = {}

    def __init__(self, **_kwargs) -> None:
        pass

    def read(self, item: str) -> TargetSnapshot:
        return self.snapshots[item]


class _Inspector:
    def __init__(self, _artifacts) -> None:
        pass

    def unchanged(self, *_args, **_keywords) -> bool:
        return True


class _GoogleProvider:
    def __init__(
        self,
        name: str,
        status: ProviderStatus,
        calls: list[ProviderStatus],
    ) -> None:
        self.name = name
        self.status = status
        self.calls = calls
        self.attempt_records = (
            (ProviderAttemptRecord(name, 1, "http_429", 37.0, 0.1, "exhausted"),)
            if status is ProviderStatus.RATE_LIMITED
            else ()
        )

    def observe(self, plan, *, deadline=None):
        del deadline
        self.calls.append(self.status)
        call_number = len(self.calls)
        lanes = tuple(
            ProviderLaneResult(
                lane,
                self.status,
                (
                    (
                        ProviderCandidate(
                            f"gb-{call_number}", f"gb-work-{call_number}", ()
                        ),
                    )
                    if self.status is ProviderStatus.CANDIDATES
                    else ()
                ),
            )
            for lane in plan.lanes
        )
        return ProviderResult(
            provider_observation(self.name, lanes, authority="google_books"),
            evidence=ProviderOperationalEvidence(attempt_records=self.attempt_records),
        )


def _recovery_configuration() -> ApplicationConfiguration:
    return ApplicationConfiguration(
        (
            TargetConnectionConfiguration(
                "primary", "https://example.invalid", "/run/target-token"
            ),
        ),
        (
            LibraryConfiguration(
                "ebooks", "primary", "library-1", "ebook", "books", ("google",)
            ),
        ),
        (MediaMountConfiguration("books", "/container", "/service", True),),
        (ProviderConnectionConfiguration("google", True, False, None, "google_books"),),
        provider_recovery_generation=1,
        review=ReviewWebConfiguration(
            "https://review.example.invalid",
            "/run/owner-password",
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
        ),
    )


def test_retained_outbox_failure_does_not_skip_an_eligible_recovery_run() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        database = root / "reports.sqlite"
        recovery = SQLiteProviderRecoveryStore.open(root / "recovery.sqlite")
        open_repository(database).close()
        recovery.enqueue_jobs(
            (
                ProviderRecoveryJob(
                    "google",
                    "google_books",
                    "books",
                    1,
                    "member-1",
                    "primary",
                    "ebooks",
                    "eligible-item",
                    "f" * 64,
                    "report-" + "2" * 64,
                    None,
                    "report-" + "2" * 64,
                    None,
                    None,
                    "report_only",
                    "[]",
                ),
            ),
            enqueued_at=0,
        )
        configuration = _recovery_configuration()
        composition.CoverArtifactStore(root / "artifacts", create=True)
        with (
            patch.object(composition.time, "time", return_value=7_200),
            patch.object(
                composition.ProviderRecoveryActivation,
                "drain_outbox",
                return_value=("persistence",),
            ),
            patch.object(
                composition.ScopedProviderRecoveryRunner,
                "run_one",
                autospec=True,
                return_value=RecoveryRun("idle"),
            ) as run_one,
        ):
            supervisor = composition.create_review_pipeline(
                configuration,
                database,
                root / "catalogue.sqlite",
                root / "artifacts",
                _reviewer_access(database, configuration),
                provider_recovery=recovery,
            )
            with pytest.raises(ReviewPipelineError, match="persistence"):
                supervisor.recover_provider_once()
            assert 1 == run_one.call_count
            assert {"now": 7_200} == run_one.call_args.kwargs
            assert "waiting" == recovery.snapshot()[0].state
            supervisor.stop()


def test_recovery_drain_reports_an_adapter_failure_as_a_closed_pipeline_code() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        database = root / "reports.sqlite"
        recovery = SQLiteProviderRecoveryStore.open(root / "recovery.sqlite")
        open_repository(database).close()
        configuration = _recovery_configuration()
        composition.CoverArtifactStore(root / "artifacts", create=True)
        supervisor = composition.create_review_pipeline(
            configuration,
            database,
            root / "catalogue.sqlite",
            root / "artifacts",
            _reviewer_access(database, configuration),
            provider_recovery=recovery,
        )
        # Each wake's drain opens its own repository, so the owner's explicit
        # recovery must report the pipeline's closed code rather than the
        # adapter exception the lane would otherwise have to know.
        with patch.object(
            composition.ProviderRecoveryActivation,
            "drain_outbox",
            side_effect=MetadataReportError("database is unavailable or incompatible"),
        ):
            with pytest.raises(ReviewPipelineError, match="persistence"):
                supervisor.recover_provider_once()
        supervisor.stop()


def test_stopping_the_supervisor_closes_the_taste_lane_repository() -> None:
    """#1372: each generation's taste lane opens one repository on its first
    wake; stopping that generation's supervisor closes it."""
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        database = root / "reports.sqlite"
        recovery = SQLiteProviderRecoveryStore.open(root / "recovery.sqlite")
        open_repository(database).close()
        configuration = _recovery_configuration()
        composition.CoverArtifactStore(root / "artifacts", create=True)
        opened: list[SQLiteMetadataReportRepository] = []
        real_open = composition.open_repository

        def recording(
            *args: object, **kwargs: object
        ) -> SQLiteMetadataReportRepository:
            repository = real_open(*args, **kwargs)  # type: ignore[arg-type]  # reason: forwards the composition's own call
            opened.append(repository)
            return repository

        with patch.object(composition, "open_repository", side_effect=recording):
            supervisor = composition.create_review_pipeline(
                configuration,
                database,
                root / "catalogue.sqlite",
                root / "artifacts",
                _reviewer_access(database, configuration),
                provider_recovery=recovery,
            )
            before = len(opened)
            wake = supervisor._background_wake
            assert wake is not None
            wake(7_200, lambda: None, False)
            wake(7_201, lambda: None, False)
            taste = opened[before:]
            assert len(taste) == 1
            taste[0]._connection.execute("SELECT 1")
            supervisor.stop()
        with pytest.raises(sqlite3.ProgrammingError):
            taste[0]._connection.execute("SELECT 1")


def test_a_pipeline_opens_the_response_store_and_closes_it_on_stop() -> None:
    """#1064: held answers live beside the recovery store, for this generation."""
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        database = root / "reports.sqlite"
        private = root / "private"
        private.mkdir(mode=0o700)
        recovery = SQLiteProviderRecoveryStore.open(
            private / "provider-recovery.sqlite"
        )
        open_repository(database).close()
        configuration = _recovery_configuration()
        composition.CoverArtifactStore(root / "artifacts", create=True)
        opened: list[object] = []
        real_open = composition.open_provider_response_store

        def recording(path: Path) -> object:
            store = real_open(path)
            opened.append(store)
            return store

        answers: list[object] = []
        real_answers = composition.open_reviewer_answer_store

        def recording_answers(path: Path) -> object:
            store = real_answers(path)
            answers.append(store)
            return store

        covers: list[object] = []
        real_covers = composition.open_cover_download_store

        def recording_covers(path: Path) -> object:
            store = real_covers(path)
            covers.append(store)
            return store

        stages: list[dict[str, Any]] = []

        def recording_stages(**kwargs: Any) -> ReviewPipelineStages:
            stages.append(kwargs)
            return ReviewPipelineStages(**kwargs)

        with (
            patch.object(
                composition, "open_provider_response_store", side_effect=recording
            ),
            patch.object(
                composition,
                "open_reviewer_answer_store",
                side_effect=recording_answers,
            ),
            patch.object(
                composition, "open_cover_download_store", side_effect=recording_covers
            ),
            patch.object(
                composition, "ReviewPipelineStages", side_effect=recording_stages
            ),
        ):
            supervisor = composition.create_review_pipeline(
                configuration,
                database,
                root / "catalogue.sqlite",
                root / "artifacts",
                _reviewer_access(database, configuration),
                private_root=private,
                provider_recovery=recovery,
            )
        (store,) = opened
        # #2150: the reviewer's kept answers open beside them, created when
        # absent, and close with them.
        (kept,) = answers
        # #2151: and so do the kept cover downloads.
        (downloads,) = covers
        assert (private / "provider-responses.sqlite").is_file()
        assert (private / "reviewer-answers.sqlite").is_file()
        assert (private / "cover-downloads.sqlite").is_file()
        for value in (store, kept, downloads):
            value._connection.execute("SELECT 1")
        # Preparation reads covers through the store it opened, not just
        # beside it: a report run is handed this generation's store (#2151).
        (stage,) = stages
        reports: list[dict[str, object]] = []

        def report_run(*_: object, **kwargs: object) -> str:
            reports.append(kwargs)
            return "report"

        action = SimpleNamespace(
            connection="primary", library="ebooks", item_id="item-1", file_identity=None
        )
        with patch.object(
            composition, "run_metadata_report_loaded", side_effect=report_run
        ):
            assert stage["generate_report"](action, False, object()) == "report"
        (report,) = reports
        assert report["cover_downloads"] is downloads
        assert report["provider_responses"] is store
        supervisor.stop()
        for value in (store, kept, downloads):
            with pytest.raises(sqlite3.ProgrammingError):
                value._connection.execute("SELECT 1")
        with pytest.raises(sqlite3.ProgrammingError):
            recovery._connection.execute("SELECT 1")


@pytest.mark.parametrize(
    "failure",
    ("response_store", "repositories", "stale_generation"),
    ids=("response_store", "repositories", "stale_generation"),
)
def test_a_pipeline_that_fails_to_compose_closes_both_private_stores(
    failure: str,
) -> None:
    """A failed composition releases the stores it was handed and opened.

    The supervisor's stop closes both on the success path; before this, a
    failure on the way there left both connections to the garbage collector.
    """
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        database = root / "reports.sqlite"
        private = root / "private"
        private.mkdir(mode=0o700)
        recovery = SQLiteProviderRecoveryStore.open(
            private / "provider-recovery.sqlite"
        )
        if failure == "stale_generation":
            recovery.observe_failure(
                connection="google",
                adapter="google_books",
                scope="ebooks",
                generation=2,
                failure="authentication",
                now=1,
            )
        open_repository(database).close()
        configuration = _recovery_configuration()
        composition.CoverArtifactStore(root / "artifacts", create=True)
        opened: list[object] = []
        real_open = composition.open_provider_response_store

        def recording(path: Path) -> object:
            if failure == "response_store":
                raise RuntimeError("response store refused")
            store = real_open(path)
            opened.append(store)
            return store

        answers: list[object] = []
        real_answers = composition.open_reviewer_answer_store

        def recording_answers(path: Path) -> object:
            store = real_answers(path)
            answers.append(store)
            return store

        covers: list[object] = []
        real_covers = composition.open_cover_download_store

        def recording_covers(path: Path) -> object:
            store = real_covers(path)
            covers.append(store)
            return store

        repositories = (
            patch.object(
                composition,
                "_pipeline_repositories",
                side_effect=RuntimeError("repositories refused"),
            )
            if failure == "repositories"
            else nullcontext()
        )
        expected = {
            "response_store": "response store refused",
            "repositories": "repositories refused",
            "stale_generation": "generation is stale",
        }[failure]
        with (
            patch.object(
                composition, "open_provider_response_store", side_effect=recording
            ),
            patch.object(
                composition,
                "open_reviewer_answer_store",
                side_effect=recording_answers,
            ),
            patch.object(
                composition, "open_cover_download_store", side_effect=recording_covers
            ),
            repositories,
            pytest.raises(Exception, match=expected),
        ):
            composition.create_review_pipeline(
                configuration,
                database,
                root / "catalogue.sqlite",
                root / "artifacts",
                _reviewer_access(database, configuration),
                private_root=private,
                provider_recovery=recovery,
            )
        assert (
            len(opened)
            == len(answers)
            == len(covers)
            == (0 if failure == "response_store" else 1)
        )
        for store in (recovery, *opened, *answers, *covers):
            with pytest.raises(sqlite3.ProgrammingError):
                store._connection.execute("SELECT 1")


@pytest.mark.parametrize(
    "failure",
    (
        "_compose_reviewer_access",
        "_provider_pacers",
        "compose_continuous_guarded_application",
        "compose_review_application",
        "create_review_app",
    ),
    ids=(
        "reviewer_access",
        "pacers",
        "guarded_application",
        "review_application",
        "review_app",
    ),
)
def test_a_store_generation_that_fails_to_compose_releases_its_pipeline(
    failure: str,
) -> None:
    """A failed store generation leaves no recovery store or supervisor behind.

    The first two fail before the pipeline is built, the rest after it.
    """
    opened: list[SQLiteProviderRecoveryStore] = []
    built: list[ReviewPreparationSupervisor] = []
    real_open = SQLiteProviderRecoveryStore.open
    real_pipeline = composition.create_review_pipeline

    def recording_open(path: Path, **kwargs: object) -> SQLiteProviderRecoveryStore:
        store = real_open(path, **kwargs)  # type: ignore[arg-type]
        opened.append(store)
        return store

    def recording_pipeline(*args: object, **kwargs: object) -> object:
        supervisor = real_pipeline(*args, **kwargs)  # type: ignore[arg-type]
        built.append(supervisor)
        return supervisor

    covers: list[Any] = []
    real_covers = composition.open_cover_download_store

    def recording_covers(path: Path) -> object:
        store = real_covers(path)
        covers.append(store)
        return store

    with (
        tempfile.TemporaryDirectory() as temporary,
        quiet_store_runtime(Path(temporary), 1) as runtime,
        patch.object(SQLiteProviderRecoveryStore, "open", side_effect=recording_open),
        patch.object(
            composition, "open_cover_download_store", side_effect=recording_covers
        ),
        patch.object(
            composition, "create_review_pipeline", side_effect=recording_pipeline
        ),
        patch.object(
            composition, failure, side_effect=RuntimeError("composition refused")
        ),
        pytest.raises(RuntimeError, match="composition refused"),
    ):
        composition.compose_store_runtime_generation(
            runtime.bootstrap,
            runtime.database,
            runtime.root / "catalogue.sqlite",
            runtime.root / "artifacts",
            repository_authority=runtime.control.authority,
            operation_admission=runtime.admission,
        )
    assert len(built) == (
        0 if failure in {"_compose_reviewer_access", "_provider_pacers"} else 1
    )
    for supervisor in built:
        assert supervisor._on_stop is None and supervisor._background_close is None
    # #2151: the generation's own cover-download store and its pipeline's.
    assert len(covers) == (
        0 if failure in {"_compose_reviewer_access", "_provider_pacers"} else 2
    )
    for store in (*opened, *covers):
        with pytest.raises(sqlite3.ProgrammingError):
            store._connection.execute("SELECT 1")


def test_a_store_generation_closes_both_cover_download_stores() -> None:
    """Find this book's store and the pipeline's are open while the
    generation serves and closed with it (#2151)."""
    covers: list[Any] = []
    real_covers = composition.open_cover_download_store

    def recording_covers(path: Path) -> object:
        store = real_covers(path)
        covers.append(store)
        return store

    searches: list[dict[str, Any]] = []
    real_search = composition.OwnerSearchService

    def recording_search(**kwargs: Any) -> object:
        searches.append(kwargs)
        return real_search(**kwargs)

    with (
        tempfile.TemporaryDirectory() as temporary,
        quiet_store_runtime(Path(temporary), 1) as runtime,
        patch.object(
            composition, "open_cover_download_store", side_effect=recording_covers
        ),
        patch.object(composition, "OwnerSearchService", side_effect=recording_search),
    ):
        runtime.start()
        assert len(covers) == 2
        for store in covers:
            store._connection.execute("SELECT 1")
        # Find this book's previews read through one of this generation's
        # stores, not just beside it.
        assert searches
        for search in searches:
            downloads = search["fetch_preview"].keywords["downloads"]
            assert any(downloads is store for store in covers)
        runtime.stop()
        for store in covers:
            with pytest.raises(sqlite3.ProgrammingError):
                store._connection.execute("SELECT 1")


def test_a_refused_cover_download_file_is_left_alone_and_preparation_composes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A file that is not the store is refused unchanged with one line, and
    preparation composes without it (#2151). That a missing store downloads
    every cover is proven by the reuse tests' run without the store."""
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        database = root / "reports.sqlite"
        private = root / "private"
        private.mkdir(mode=0o700)
        refused = private / "cover-downloads.sqlite"
        refused.write_bytes(b"not a database")
        refused.chmod(0o600)
        recovery = SQLiteProviderRecoveryStore.open(
            private / "provider-recovery.sqlite"
        )
        open_repository(database).close()
        configuration = _recovery_configuration()
        composition.CoverArtifactStore(root / "artifacts", create=True)
        capsys.readouterr()
        supervisor = composition.create_review_pipeline(
            configuration,
            database,
            root / "catalogue.sqlite",
            root / "artifacts",
            _reviewer_access(database, configuration),
            private_root=private,
            provider_recovery=recovery,
        )
        supervisor.stop()
        assert refused.read_bytes() == b"not a database"
        lines = [
            json.loads(line)
            for line in capsys.readouterr().err.splitlines()
            if "cover_download_store" in line
        ]
        assert lines == [
            {
                "event": "cover_download_store",
                "level": "warning",
                "store_fault": "unavailable",
            }
        ]


def test_generation_rollback_rejects_before_cutover_delivery() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        database = root / "reports.sqlite"
        recovery_path = root / "recovery.sqlite"
        recovery = SQLiteProviderRecoveryStore.open(recovery_path)
        recovery.observe_failure(
            connection="google",
            adapter="google_books",
            scope="ebooks",
            generation=2,
            failure="authentication",
            now=1,
        )
        repository = open_repository(database)
        proposal_id = "proposal_set_" + "1" * 64
        report_id = "metadata_report_" + "2" * 64
        case_id = "review_case_" + "3" * 64
        outbox_id = _provider_recovery_outbox_id(
            "primary",
            "ebooks",
            "item-1",
            proposal_id,
            report_id,
            case_id,
            1,
            "admitted",
        )
        repository._connection.execute("PRAGMA foreign_keys=OFF")
        repository._connection.execute(
            "INSERT INTO provider_recovery_outbox(outbox_id,connection_name,library_name,item_id,proposal_set_id,report_id,review_case_id,checkpoint,outcome,created_at,delivered_at) VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
            (
                outbox_id,
                "primary",
                "ebooks",
                "item-1",
                proposal_id,
                report_id,
                case_id,
                1,
                "admitted",
                1,
            ),
        )
        repository._connection.execute("PRAGMA foreign_keys=ON")
        repository._connection.commit()
        repository.close()
        metadata_before = database.read_bytes()
        recovery_before = recovery_path.read_bytes()
        configuration = ApplicationConfiguration(
            (
                TargetConnectionConfiguration(
                    "primary", "https://example.invalid", "/run/target-token"
                ),
            ),
            (
                LibraryConfiguration(
                    "ebooks", "primary", "library-1", "ebook", "books", ("google",)
                ),
            ),
            (MediaMountConfiguration("books", "/container", "/service", True),),
            (
                ProviderConnectionConfiguration(
                    "google", True, False, None, "google_books"
                ),
            ),
            provider_recovery_generation=1,
            review=ReviewWebConfiguration(
                "https://review.example.invalid",
                "/run/owner-password",
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
            ),
        )
        composition.CoverArtifactStore(root / "artifacts", create=True)
        with pytest.raises(Exception, match="generation is stale"):
            composition.create_review_pipeline(
                configuration,
                database,
                root / "catalogue.sqlite",
                root / "artifacts",
                _reviewer_access(database, configuration),
                provider_recovery=recovery,
            )
        assert metadata_before == database.read_bytes()
        assert recovery_before == recovery_path.read_bytes()
        check = sqlite3.connect(database)
        assert (
            1
            == check.execute(
                "SELECT count(*) FROM provider_recovery_outbox WHERE delivered_at IS NULL"
            ).fetchone()[0]
        )
        check.close()
        recovery.close()


@pytest.mark.parametrize(
    "failed_lane_status",
    (ProviderStatus.AUTHENTICATION, ProviderStatus.AUTHORIZATION),
    ids=("authentication", "authorization"),
)
@pytest.mark.parametrize(
    "answers",
    (
        (ProviderStatus.CANDIDATES,),
        (ProviderStatus.UNAVAILABLE, ProviderStatus.CANDIDATES),
    ),
    ids=("answered", "unavailable-then-answered"),
)
def test_restart_delivers_generation_cutover_once_after_dormant_health(
    failed_lane_status: ProviderStatus, answers: tuple[ProviderStatus, ...]
) -> None:
    """A woken lookup is asked again until its source answers (#2881)."""
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        database = root / "reports.sqlite"
        recovery = SQLiteProviderRecoveryStore.open(root / "recovery.sqlite")
        composition.CoverArtifactStore(root / "artifacts", create=True)
        repository = open_repository(database)
        repository.enter_shadow_preview(1, ())
        scan_id = "review_scan_" + "1" * 64
        repository._connection.execute(
            "INSERT INTO review_preparation_scans(scan_id,connection_name,library_name,library_id,producer_fingerprint,state,requested_at,updated_at,catalogue_generation,catalogue_fingerprint,total) VALUES(?,?,?,?,?,'completed',1,1,1,?,1)",
            (scan_id, "primary", "ebooks", "library-1", "2" * 64, "3" * 64),
        )
        item, file_identity = "item-1", f"{10:064x}"
        snapshot = TargetSnapshot(
            "ebook", "Current title", (TargetFile(file_identity, "book.epub", "epub"),)
        )
        _TargetReader.snapshots = {item: snapshot}
        isbn = LocalClaim.create(
            kind=ClaimKind.ISBN,
            observed="9780306406157",
            canonical="9780306406157",
            excerpt="9780306406157",
            applicability="ebook",
            checksum="valid_isbn_13",
            applicability_basis="ebook",
        )
        plan = metadata_discovery_plan(snapshot, (isbn,))
        source = MetadataReport.create(
            target=TargetFacts("primary", "ebooks", item, snapshot.fields),
            file=FileFacts(0, file_identity, f"{20:064x}"),
            local_claims=(isbn,),
            local_reasons=("opening_matter_isbn",),
            providers=(
                provider_observation(
                    "google",
                    tuple(
                        ProviderLaneResult(lane, failed_lane_status)
                        for lane in plan.lanes
                    ),
                    authority="google_books",
                ),
                _provider(
                    "hardcover",
                    "hc",
                    (
                        _claim(
                            "hardcover",
                            "hc",
                            ClaimKind.TITLE,
                            "Recovered title",
                            scope=ClaimScope.WORK,
                        ),
                    ),
                    authority="hardcover",
                ),
                _provider(
                    "open-library",
                    "ol",
                    (
                        _claim(
                            "open-library",
                            "ol",
                            ClaimKind.TITLE,
                            "Recovered title",
                            scope=ClaimScope.WORK,
                        ),
                    ),
                    authority="open_library",
                ),
            ),
        )
        repository.publish(source, lambda: True)
        proposal = evaluate_report(source)
        repository.publish_proposal(proposal)
        admission = json.loads(repository.admit_review_case(proposal))
        assert "admitted" == admission["status"]
        repository.persist_shadow_outcome(admission["review_case_id"], 2)
        predecessor = repository.current_review_package("primary", "ebooks", item)
        assert predecessor is not None
        assert predecessor is not None
        work_id = "review_work_" + f"{4:064x}"
        repository._connection.execute(
            "INSERT INTO review_preparation_work(work_id,scan_id,ordinal,connection_name,library_name,library_id,item_id,file_identity,source_revision,source_fingerprint,producer_fingerprint,catalogue_generation,catalogue_fingerprint,stage,state,attempt,recovery_attempt,retry_not_before,report_id,proposal_set_id,review_case_id,failure_code,failure_root,outcome,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'complete','complete',0,0,0,?,?,?,NULL,NULL,'case',2)",
            (
                work_id,
                scan_id,
                0,
                "primary",
                "ebooks",
                "library-1",
                item,
                file_identity,
                1,
                "4" * 64,
                "2" * 64,
                1,
                "3" * 64,
                source.report_id,
                predecessor[0],
                predecessor[2],
            ),
        )
        # This models a process death after the ordinary F22 cutover has
        # committed its package/outbox transaction but before delivery.
        outbox_id = _provider_recovery_outbox_id(
            "primary",
            "ebooks",
            item,
            *predecessor,
        )
        repository._connection.execute(
            "INSERT INTO provider_recovery_outbox(outbox_id,connection_name,library_name,item_id,proposal_set_id,report_id,review_case_id,checkpoint,outcome,created_at,delivered_at) VALUES(?,?,?,?,?,?,?,?,?,?,NULL)",
            (outbox_id, "primary", "ebooks", item, *predecessor, 3),
        )
        repository._connection.commit()
        repository.close()

        generation_one = ApplicationConfiguration(
            (
                TargetConnectionConfiguration(
                    "primary", "https://example.invalid", "/run/target-token"
                ),
            ),
            (
                LibraryConfiguration(
                    "ebooks",
                    "primary",
                    "library-1",
                    "ebook",
                    "books",
                    ("google", "hardcover", "open-library"),
                ),
            ),
            (MediaMountConfiguration("books", "/container", "/service", True),),
            (
                ProviderConnectionConfiguration(
                    "google", True, False, None, "google_books"
                ),
                ProviderConnectionConfiguration(
                    "hardcover", True, False, "/run/hardcover-token", "hardcover"
                ),
                ProviderConnectionConfiguration(
                    "open-library",
                    True,
                    False,
                    None,
                    "open_library",
                    "owner@example.invalid",
                ),
            ),
            provider_recovery_generation=1,
            review=ReviewWebConfiguration(
                "https://review.example.invalid",
                "/run/owner-password",
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
            ),
        )
        recovery.observe_failure(
            connection="google",
            adapter="google_books",
            scope="ebooks",
            generation=1,
            failure=failed_lane_status.value,
            now=0,
        )
        (dormant_health,) = recovery.snapshot()
        assert "dormant" == dormant_health.state
        assert 1 == dormant_health.generation
        assert recovery.claim_one(generation=1, now=9, token="before") is None
        generation_two = replace(generation_one, provider_recovery_generation=2)
        calls: list[ProviderStatus] = []
        clock = [10]
        with (
            patch.object(composition.time, "time", side_effect=lambda: clock[0]),
            patch.object(composition, "AudiobookshelfItemReader", _TargetReader),
            patch.object(composition, "IsolatedEpubInspector", _Inspector),
            patch.object(composition, "google_books_client", return_value=object()),
            patch.object(
                composition,
                "GoogleBooksMetadataProvider",
                side_effect=lambda name, *_args, **_kwargs: _GoogleProvider(
                    name, answers[len(calls)], calls
                ),
            ),
            patch.object(
                composition,
                "HardcoverMetadataProvider",
                side_effect=AssertionError("hardcover recovery reran"),
            ),
            patch.object(
                composition,
                "OpenLibraryMetadataProvider",
                side_effect=AssertionError("open-library recovery reran"),
            ),
        ):
            supervisor = composition.create_review_pipeline(
                generation_two,
                database,
                root / "catalogue.sqlite",
                root / "artifacts",
                _reviewer_access(database, generation_two),
                provider_recovery=recovery,
            )
            supervisor.recover_provider_once()
            if len(answers) == 2:
                (failed,) = recovery.snapshot()
                assert ("waiting", 1) == (failed.state, failed.attempt)
                assert failed.next_eligible_at is not None
                clock[0] = failed.next_eligible_at
                supervisor.recover_provider_once()
            check = open_repository(database)
            assert predecessor != check.current_review_package(
                "primary", "ebooks", item
            )
            assert (
                0
                == check._connection.execute(
                    "SELECT count(*) FROM provider_recovery_outbox WHERE delivered_at IS NULL"
                ).fetchone()[0]
            )
            assert (
                2
                == check._connection.execute(
                    "SELECT count(*) FROM provider_recovery_outbox "
                    "WHERE delivered_at IS NOT NULL"
                ).fetchone()[0]
            )
            check.close()
            assert list(answers) == calls
            assert "recovered" == recovery.snapshot()[0].state
            supervisor.stop()
        empty = SQLiteProviderRecoveryStore.open(root / "empty-recovery.sqlite")
        assert () == empty.snapshot()
        assert empty.claim_one(generation=2, now=clock[0], token="empty") is None
        assert (
            0
            == empty._connection.execute(
                "SELECT count(*) FROM provider_recovery_members"
            ).fetchone()[0]
        )
        empty.close()


@pytest.mark.parametrize(
    "adapter,burst,unavailable",
    (
        ("google_books", False, False),
        ("inventaire", False, False),
        ("google_books", True, False),
        ("inventaire", False, True),
    ),
)
def test_three_work_shared_failure_then_real_f22_cutover(
    adapter: str, burst: bool, unavailable: bool
) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        database = root / "reports.sqlite"
        recovery = SQLiteProviderRecoveryStore.open(root / "recovery.sqlite")
        composition.CoverArtifactStore(root / "artifacts", create=True)
        repository = open_repository(database)
        repository.enter_shadow_preview(1, ())
        scan_id = "review_scan_" + "1" * 64
        repository._connection.execute(
            "INSERT INTO review_preparation_scans(scan_id,connection_name,"
            "library_name,library_id,producer_fingerprint,state,requested_at,"
            "updated_at,catalogue_generation,catalogue_fingerprint,total) "
            "VALUES(?,?,?,?,?,'completed',1,1,1,?,3)",
            (scan_id, "primary", "ebooks", "library-1", "2" * 64, "3" * 64),
        )

        reports: list[MetadataReport] = []
        snapshots: dict[str, TargetSnapshot] = {}
        predecessor_packages: dict[str, tuple] = {}
        for index in range(3):
            item = f"item-{index + 1}"
            file_identity = f"{index + 10:064x}"
            snapshot = TargetSnapshot(
                "ebook",
                f"Current title {index + 1}",
                (TargetFile(file_identity, f"book-{index + 1}.epub", "epub"),),
            )
            snapshots[item] = snapshot
            isbn = LocalClaim.create(
                kind=ClaimKind.ISBN,
                observed="9780306406157",
                canonical="9780306406157",
                excerpt="9780306406157",
                applicability="ebook",
                checksum="valid_isbn_13",
                applicability_basis="ebook",
            )
            plan = metadata_discovery_plan(snapshot, (isbn,))
            google = provider_observation(
                "google",
                tuple(
                    ProviderLaneResult(lane, ProviderStatus.UNAVAILABLE)
                    for lane in plan.lanes
                ),
                authority=adapter,
            )
            title = f"Recovered title {index + 1}"
            hardcover = _provider(
                "hardcover",
                f"hc-{index}",
                (
                    _claim(
                        "hardcover",
                        f"hc-{index}",
                        ClaimKind.TITLE,
                        title,
                        scope=ClaimScope.WORK,
                    ),
                ),
                authority="hardcover",
            )
            open_library = _provider(
                "open-library",
                f"ol-{index}",
                (
                    _claim(
                        "open-library",
                        f"ol-{index}",
                        ClaimKind.TITLE,
                        title,
                        scope=ClaimScope.WORK,
                    ),
                ),
                authority="open_library",
            )
            report = MetadataReport.create(
                target=TargetFacts("primary", "ebooks", item, snapshot.fields),
                file=FileFacts(0, file_identity, f"{index + 20:064x}"),
                local_claims=(isbn,),
                local_reasons=("opening_matter_isbn",),
                providers=tuple(
                    sorted(
                        (google, hardcover, open_library),
                        key=lambda value: value.provider,
                    )
                ),
            )
            repository.publish(report, lambda: True)
            proposal = evaluate_report(report)
            repository.publish_proposal(proposal)
            admission = json.loads(repository.admit_review_case(proposal))
            assert "admitted" == admission["status"]
            repository.persist_shadow_outcome(admission["review_case_id"], 2)
            package = repository.current_review_package("primary", "ebooks", item)
            assert package is not None
            assert package is not None
            predecessor_packages[item] = package
            work_id = "review_work_" + f"{index + 4:064x}"
            repository._connection.execute(
                "INSERT INTO review_preparation_work(work_id,scan_id,ordinal,"
                "connection_name,library_name,library_id,item_id,file_identity,"
                "source_revision,source_fingerprint,producer_fingerprint,"
                "catalogue_generation,catalogue_fingerprint,stage,state,attempt,"
                "recovery_attempt,retry_not_before,report_id,proposal_set_id,"
                "review_case_id,failure_code,failure_root,outcome,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'complete','complete',0,0,0,"
                "?,?,?,NULL,NULL,'case',2)",
                (
                    work_id,
                    scan_id,
                    index,
                    "primary",
                    "ebooks",
                    "library-1",
                    item,
                    file_identity,
                    1,
                    "4" * 64,
                    "2" * 64,
                    1,
                    "3" * 64,
                    report.report_id,
                    package[0],
                    package[2],
                ),
            )
            reports.append(report)
        repository._connection.commit()
        repository.close()

        configuration = ApplicationConfiguration(
            (
                TargetConnectionConfiguration(
                    "primary", "https://example.invalid", "/run/target-token"
                ),
            ),
            (
                LibraryConfiguration(
                    "ebooks",
                    "primary",
                    "library-1",
                    "ebook",
                    "books",
                    ("google", "hardcover", "open-library"),
                ),
            ),
            (MediaMountConfiguration("books", "/container", "/service", True),),
            (
                ProviderConnectionConfiguration("google", True, False, None, adapter),
                ProviderConnectionConfiguration(
                    "hardcover", True, False, "/run/hardcover-token", "hardcover"
                ),
                ProviderConnectionConfiguration(
                    "open-library",
                    True,
                    False,
                    None,
                    "open_library",
                    "owner@example.invalid",
                ),
            ),
            provider_recovery_generation=1,
            review=ReviewWebConfiguration(
                "https://review.example.invalid",
                "/run/owner-password",
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
            ),
        )
        recovery.observe_failure(
            connection="google",
            adapter=adapter,
            scope="ebooks",
            generation=1,
            failure="transient",
            now=0,
        )
        jobs = tuple(
            sorted(
                (
                    job
                    for report in reports
                    for job in composition._provider_recovery_jobs(
                        report,
                        package=predecessor_packages[report.target.item],
                        configuration=configuration,
                        scope="ebooks",
                    )
                ),
                key=lambda job: (
                    job.connection,
                    job.adapter,
                    job.scope,
                    job.generation,
                    job.member_id,
                ),
            )
        )
        assert 3 == recovery.enqueue_jobs(jobs, enqueued_at=0)

        calls: list[ProviderStatus] = []
        outcomes = [
            ProviderStatus.RATE_LIMITED,
            ProviderStatus.CANDIDATES,
            ProviderStatus.CANDIDATES,
            ProviderStatus.CANDIDATES,
        ]
        clock = [7_200]
        _TargetReader.snapshots = snapshots

        burst_pacer = ProviderRequestPacer(
            clock=lambda: float(clock[0]), sleep=lambda _: None
        )
        physical: list[httpx.Request] = []

        def burst_response(request: httpx.Request) -> httpx.Response:
            physical.append(request)
            return (
                httpx.Response(
                    403, json={"error": {"errors": [{"reason": "rateLimitExceeded"}]}}
                )
                if clock[0] < 7_282
                else httpx.Response(200, json={"totalItems": 0})
            )

        if burst:
            clock[0] = 7_182
            initial = GoogleBooksMetadataProvider(
                "google",
                httpx.Client(transport=httpx.MockTransport(burst_response)),
                65_536,
                pacer=burst_pacer,
                clock=lambda: float(clock[0]),
            ).observe(
                metadata_discovery_plan(snapshots["item-1"], reports[0].local_claims)
            )
            assert initial.observation.status is ProviderStatus.RATE_LIMITED
            assert len(physical) == 1
            clock[0] = 7_200

        def google_provider(name, *_args, **_kwargs):
            status = outcomes.pop(0)
            if burst:
                calls.append(status)
                assert _kwargs["pacer"] is burst_pacer
                return GoogleBooksMetadataProvider(
                    name,
                    httpx.Client(transport=httpx.MockTransport(burst_response)),
                    65_536,
                    pacer=burst_pacer,
                    clock=lambda: float(clock[0]),
                )
            if adapter == "google_books":
                return _GoogleProvider(name, status, calls)
            calls.append(status)

            def respond(request: httpx.Request) -> httpx.Response:
                assert request.url.path == "/api/entities/by-uris"
                if status is ProviderStatus.RATE_LIMITED:
                    # A retry's own 503 asks a day's wait, as on a first report.
                    return (
                        httpx.Response(503, headers={"Retry-After": "86400"})
                        if unavailable
                        else httpx.Response(429, headers={"Retry-After": "37"})
                    )
                return httpx.Response(
                    200,
                    json={
                        "entities": {
                            "inv:edition-one": {
                                "uri": "inv:edition-one",
                                "claims": {
                                    "wdt:P212": ["9780306406157"],
                                    "wdt:P1476": ["Recovered title"],
                                },
                            }
                        },
                        "redirects": {"isbn:9780306406157": "inv:edition-one"},
                    },
                )

            return InventaireMetadataProvider(
                name,
                httpx.Client(transport=httpx.MockTransport(respond)),
                65_536,
                pacer=InventairePacer(0.001, sleep=lambda _: None),
                sleep=lambda _: None,
            )

        with (
            patch.object(composition.time, "time", side_effect=lambda: clock[0]),
            # The real successor deadline and synthetic SDK must share a clock
            # domain, independent of the host's monotonic uptime.
            (
                patch.object(
                    provider_retry_successor,
                    "time",
                    SimpleNamespace(monotonic=lambda: float(clock[0])),
                )
                if burst
                else nullcontext()
            ),
            patch.object(composition, "GoogleBooksPacer", return_value=burst_pacer),
            patch.object(composition, "AudiobookshelfItemReader", _TargetReader),
            patch.object(composition, "IsolatedEpubInspector", _Inspector),
            patch.object(composition, "google_books_client", return_value=object()),
            patch.object(
                composition,
                "GoogleBooksMetadataProvider"
                if adapter == "google_books"
                else "InventaireMetadataProvider",
                side_effect=google_provider,
            ),
            patch.object(
                composition,
                "HardcoverMetadataProvider",
                side_effect=AssertionError("hardcover recovery reran"),
            ),
            patch.object(
                composition,
                "OpenLibraryMetadataProvider",
                side_effect=AssertionError("open-library recovery reran"),
            ),
        ):
            supervisor = composition.create_review_pipeline(
                configuration,
                database,
                root / "catalogue.sqlite",
                root / "artifacts",
                _reviewer_access(database, configuration),
                provider_recovery=recovery,
            )
            topics: list[str] = []
            supervisor._announce = lambda topic, _subject: topics.append(topic)
            supervisor.recover_provider_once()
            # The claim and its failure refresh the preparation read (#1494).
            assert ["preparation"] == topics
            check = open_repository(database)
            assert predecessor_packages == {
                item: check.current_review_package("primary", "ebooks", item)
                for item in snapshots
            }
            assert (
                3
                == check._connection.execute(
                    "SELECT count(*) FROM metadata_reports"
                ).fetchone()[0]
            )
            check.close()
            assert [ProviderStatus.RATE_LIMITED] == calls
            assert "waiting" == recovery.snapshot()[0].state
            diagnostic = recovery._connection.execute(
                "SELECT outcome,job_attempt,physical_requests,request_count_status "
                "FROM provider_recovery_events WHERE job_attempt IS NOT NULL"
            ).fetchall()
            assert len(diagnostic) == 1
            assert diagnostic[0][0] == (
                "burst_throttled"
                if burst
                else "transient"
                if unavailable
                else "rate_limited"
            )
            assert diagnostic[0][1] == (0 if burst else 1)
            assert diagnostic[0][3] == "observed"
            if burst:
                assert diagnostic[0][2] == 0  # Existing pacer denied actual HTTP.

            if burst:
                assert len(physical) == 1
                assert recovery.snapshot()[0].next_eligible_at == 7_282
            if unavailable:
                # The 503's own day wins over the four-hour transient backoff.
                assert recovery.snapshot()[0].next_eligible_at == 7_200 + 86_400
                supervisor.stop()
                return
            clock[0] = 7_282 if burst else 7_237
            with patch.object(
                recovery, "authorize_fanout", side_effect=KeyboardInterrupt
            ):
                with pytest.raises(KeyboardInterrupt):
                    supervisor.recover_provider_once()
            crash_check = open_repository(database)
            crash_packages = {
                item: crash_check.current_review_package("primary", "ebooks", item)
                for item in snapshots
            }
            crash_check.close()
            assert 1 == sum(
                crash_packages[item] != predecessor_packages[item] for item in snapshots
            )
            assert [ProviderStatus.RATE_LIMITED, ProviderStatus.CANDIDATES] == calls
            assert "checking" == recovery.snapshot()[0].state

            # The completed exact successor is recognized after lease expiry;
            # the canary provider is not contacted again before sibling fanout.
            clock[0] = 7_582 if burst else 7_537
            supervisor.recover_provider_once()
            check = open_repository(database)
            current_packages = {
                item: check.current_review_package("primary", "ebooks", item)
                for item in snapshots
            }
            for item, package in current_packages.items():
                assert package is not None
                assert package is not None
                assert predecessor_packages[item] != package
                assert predecessor_packages[item][1] != package[1]
                assert package[4] in {"admitted", "superseded"}
            assert (
                3
                == check._connection.execute(
                    "SELECT count(*) FROM review_preparation_work "
                    "WHERE stage='complete' AND state='complete' "
                    "AND recovery_source_report_id IS NOT NULL"
                ).fetchone()[0]
            )
            check.close()
            assert 4 == len(calls)
            assert 3 == calls.count(ProviderStatus.CANDIDATES)
            assert "recovered" == recovery.snapshot()[0].state
            diagnostics = recovery._connection.execute(
                "SELECT outcome,request_count_status FROM provider_recovery_events "
                "WHERE job_attempt IS NOT NULL ORDER BY sequence"
            ).fetchall()
            assert len(diagnostics) == 4
            # The interrupted, already committed package is not fetched again;
            # its earlier request count cannot be reconstructed after restart.
            assert diagnostics[1] == ("completed", "unknown")
            assert all(status == "observed" for _, status in diagnostics[2:])
            assert all(
                outcome in {"completed", "no_match"} for outcome, _ in diagnostics[1:]
            )
            assert [] == outcomes
            supervisor.stop()


@pytest.mark.parametrize("audio", (False, True))
def test_google_remaining_burst_is_committed_without_renewal(
    tmp_path: Path, audio: bool
) -> None:

    now = [0.0]
    dispatched: list[httpx.Request] = []
    pacer = ProviderRequestPacer(
        clock=lambda: now[0], sleep=lambda _: pytest.fail("hold must not sleep")
    )
    isbn = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780306406157",
        canonical="9780306406157",
        excerpt="9780306406157",
        applicability="ebook",
        checksum="valid_isbn_13",
        applicability_basis="ebook",
    )
    snapshot = TargetSnapshot(
        "ebook", "Synthetic title", (TargetFile("f" * 64, "book.epub", "epub"),)
    )
    claims: tuple[LocalClaim, ...] = (isbn,)
    audio_facts = None
    if audio:
        snapshot = TargetSnapshot(
            "audiobook",
            "Ember Tide Protocol",
            (TargetFile("f" * 64, "book.m4b", "m4b"),),
            fields=audio_target_fields(),
        )
        claims = tuple(
            sorted(
                (*audio_local_claims(), target_title_claim()),
                key=lambda claim: claim.reference,
            )
        )
        audio_facts = single_track_audio_facts()
        plan = audiobook_discovery_plan(snapshot, claims, audio=audio_facts)
    else:
        plan = metadata_discovery_plan(snapshot, claims)

    def handler(request: httpx.Request) -> httpx.Response:
        dispatched.append(request)
        return httpx.Response(
            403, json={"error": {"errors": [{"reason": "rateLimitExceeded"}]}}
        )

    def observe():
        result = GoogleBooksMetadataProvider(
            "google",
            httpx.Client(transport=httpx.MockTransport(handler)),
            65_536,
            pacer=pacer,
            clock=lambda: now[0],
        ).observe(plan)
        return replace(
            result.observation,
            diagnostics=provider_result_diagnostics(
                result.observation, result.evidence
            ),
        )

    first = observe()
    assert len(dispatched) == 1
    assert provider_recovery_decision(
        first, now=0, google_burst_remaining=pacer.remaining_burst
    ) == ("burst_throttled", 100)
    now[0] = 18
    inherited = observe()
    assert inherited.request_accounting.initial_dispatches == 0
    assert inherited.accessed_at is None
    assert provider_recovery_decision(
        first, now=18, google_burst_remaining=pacer.remaining_burst
    ) == ("burst_throttled", 82)
    assert provider_recovery_decision(
        inherited, now=18, google_burst_remaining=pacer.remaining_burst
    ) == ("burst_throttled", 82)
    report = MetadataReport.create(
        target=TargetFacts("primary", "ebooks", "item-one", snapshot.fields),
        file=FileFacts(
            0,
            "f" * 64,
            audio_set_content_digest(
                tuple(track.digest for track in audio_facts.tracks)
            )
            if audio_facts is not None
            else "e" * 64,
            "m4b" if audio else "epub",
        ),
        local_claims=claims,
        local_reasons=("no_local_audio_claims",) if audio else ("opening_matter_isbn",),
        providers=(recorded_dispatch(inherited) if audio else inherited,),
        audio=audio_facts,
    )
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")

    def unreachable(*_args, **_kwargs):
        raise AssertionError("unrelated stage reached")

    catalogue = SimpleNamespace(
        latest_entry=lambda *_args: SimpleNamespace(
            file_identity="f" * 64, source_fingerprint="a" * 64, eligible=True
        ),
        close=lambda: None,
    )
    repository = open_repository(tmp_path / "reports.sqlite")
    repository.publish(report, lambda: True)
    stages = ReviewPipelineStages(
        configuration=_recovery_configuration(),
        catalogue=lambda _: catalogue,
        catalogue_reader=cast("CatalogueReader", catalogue),
        probe_connection=unreachable,
        connections=frozenset(),
        repository_factory=unreachable,
        recover_artifacts=lambda: None,
        generate_report=lambda *_args: report.to_json(),
        create_proposal_set=unreachable,
        admit_review_case=unreachable,
        cover_considerations=unreachable,
        recovery_observer=store,
        drain_outbox=unreachable,
        discovery_lock=Lock(),
        clock=lambda: 18,
        google_burst_remaining=pacer.remaining_burst,
    )
    if audio:
        action = PipelineAction(
            "action",
            "scan",
            "extraction",
            1,
            "primary",
            "ebooks",
            "library-1",
            "b" * 64,
            item_id="item-one",
            file_identity="f" * 64,
            source_fingerprint="a" * 64,
            source_revision=1,
            catalogue_generation=1,
            catalogue_fingerprint="c" * 64,
        )
        assert stages.extract(repository, action, False) == (report.report_id, True)
    else:
        assert ProviderStatus.RATE_LIMITED in stages.providers(
            repository, report.report_id
        )
    repository.close()
    if audio:
        # Google Books is outside the audiobook dispatch set (#1247), so a
        # retained audiobook observation of it is no health evidence: the
        # library-wide row that would hold its ebook recovery is never written.
        assert () == store.snapshot()
        store.close()
    else:
        assert store.snapshot()[0].next_eligible_at == 100
        store.close()
        reopened = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
        assert reopened.snapshot()[0].next_eligible_at == 100
        assert reopened.snapshot()[0].state == "waiting"
        reopened.close()
    assert len(dispatched) == 1
    assert pacer.remaining_burst() == 82
    now[0] = 100
    assert provider_recovery_decision(
        first, now=100, google_burst_remaining=pacer.remaining_burst
    ) == ("burst_throttled", 1)


@pytest.mark.parametrize(
    "status,authority,categories,physical,reader,expected",
    (
        (
            ProviderStatus.AUTHENTICATION,
            "google_books",
            ("burst_throttle",),
            0,
            True,
            ("authentication", None),
        ),
        (
            ProviderStatus.AUTHORIZATION,
            "google_books",
            ("burst_throttle",),
            0,
            True,
            ("authorization", None),
        ),
        (
            ProviderStatus.RATE_LIMITED,
            "google_books",
            ("daily_quota_exhausted",),
            0,
            True,
            ("quota_exhausted", 28_782),
        ),
        (
            ProviderStatus.RATE_LIMITED,
            "google_books",
            ("burst_throttle", "quota_rate_limit"),
            2,
            True,
            ("rate_limited", None),
        ),
        (
            ProviderStatus.RATE_LIMITED,
            "google_books",
            ("quota_rate_limit",),
            1,
            True,
            ("rate_limited", None),
        ),
        (
            ProviderStatus.RATE_LIMITED,
            "hardcover",
            ("quota_rate_limit",),
            0,
            True,
            ("rate_limited", None),
        ),
        (
            ProviderStatus.RATE_LIMITED,
            "google_books",
            ("quota_rate_limit",),
            0,
            False,
            ("rate_limited", None),
        ),
    ),
)
def test_trusted_google_hold_preserves_failure_precedence(
    status, authority, categories, physical, reader, expected
) -> None:

    observation = ProviderObservation(
        "google",
        status,
        authority=authority,
        diagnostics=tuple(
            sorted(
                (
                    FailureDiagnostic(
                        FailureCategory(category),
                        FailureComponent.PROVIDER,
                        FailureStage.RESPONSE,
                    )
                    for category in categories
                ),
                key=lambda value: value.category.value,
            )
        ),
        request_accounting=ProviderRequestAccounting(
            logical_requests=max(1, physical),
            initial_dispatches=physical,
            undispatched_incomplete=0 if physical else 1,
        ),
    )
    assert (
        provider_recovery_decision(
            observation, now=18, google_burst_remaining=(lambda: 82) if reader else None
        )
        == expected
    )


@pytest.mark.parametrize("scenario", ("unchanged", "changed", "staged"))
def test_composed_audio_recovery_currentness_and_staged_cutover(
    tmp_path: Path, scenario: str
) -> None:
    from mechanical_librarian.application.provider_recovery_activation import (
        ProviderRecoveryActivation,
    )
    from mechanical_librarian.domain.provider_recovery import ProviderRecovery
    from tests.support.provider_recovery_rail import _RETAINED_AUDIO

    database = tmp_path / "application.sqlite"
    recovery = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    composition.CoverArtifactStore(tmp_path / "artifacts", create=True)
    asin = LocalClaim.create(
        kind=ClaimKind.ASIN,
        observed="B0SYNE7P1K",
        canonical="B0SYNE7P1K",
        excerpt="B0SYNE7P1K",
        applicability="not_applicable",
        basis="embedded_tag",
        checksum="not_applicable",
        applicability_basis="not_applicable",
        occurrence=1,
    )
    snapshot = TargetSnapshot(
        "audiobook", None, (TargetFile("b" * 64, "book.m4b", "m4b"),)
    )
    lane = audiobook_discovery_plan(snapshot, (asin,)).lanes[0]
    names = (
        ("source-a", "source-b", "source-c", "source-d", "source-e")
        if scenario == "staged"
        else ("source-a", "source-b")
    )
    observations = tuple(
        recorded_dispatch(
            provider_observation(
                name,
                (
                    ProviderLaneResult(
                        lane,
                        ProviderStatus.NO_MATCH
                        if scenario != "staged" and name == names[-1]
                        else ProviderStatus.UNAVAILABLE,
                    ),
                ),
                authority="audnexus",
            )
        )
        for name in names
    )
    report = MetadataReport.create(
        target=TargetFacts("primary", "audio", "item", snapshot.fields),
        file=FileFacts(0, "b" * 64, "c" * 64, "m4b"),
        local_claims=(asin,),
        local_reasons=("embedded_tag_asin",),
        providers=observations,
        audio=_RETAINED_AUDIO,
    )
    repository = open_repository(database)
    repository.enter_shadow_preview(1, ())
    repository.publish(report, lambda: True)
    package = repository.current_review_package("primary", "audio", "item")
    assert package is not None
    scan = "review_scan_" + "1" * 64
    repository._connection.execute(
        "INSERT INTO review_preparation_scans("
        "scan_id,connection_name,library_name,library_id,producer_fingerprint,"
        "state,requested_at,updated_at,catalogue_generation,catalogue_fingerprint,"
        "total) VALUES(?,?,?,?,?,'completed',1,1,1,?,1)",
        (scan, "primary", "audio", "library-1", "2" * 64, "3" * 64),
    )
    repository._connection.execute(
        "INSERT INTO review_preparation_work("
        "work_id,scan_id,ordinal,connection_name,library_name,library_id,item_id,"
        "file_identity,source_revision,source_fingerprint,producer_fingerprint,"
        "catalogue_generation,catalogue_fingerprint,stage,state,attempt,"
        "recovery_attempt,retry_not_before,report_id,outcome,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'complete','complete',0,0,0,?,"
        "'evidence_only',2)",
        (
            "review_work_" + "4" * 64,
            scan,
            0,
            "primary",
            "audio",
            "library-1",
            "item",
            "b" * 64,
            1,
            "4" * 64,
            "2" * 64,
            1,
            "3" * 64,
            report.report_id,
        ),
    )
    repository._connection.commit()
    repository.close()
    configuration = ApplicationConfiguration(
        (
            TargetConnectionConfiguration(
                "primary", "https://example.invalid", "/run/target-token"
            ),
        ),
        (
            LibraryConfiguration(
                "audio", "primary", "library-1", "audiobook", "books", names
            ),
        ),
        (MediaMountConfiguration("books", "/container", "/service", True),),
        tuple(
            ProviderConnectionConfiguration(name, True, False, None, "audnexus")
            for name in names
        ),
        provider_recovery_generation=1,
        review=ReviewWebConfiguration(
            "https://review.example.invalid",
            "/run/owner-password",
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
        ),
    )
    for name in names[:-1]:
        recovery.observe_failure(
            connection=name,
            adapter="audnexus",
            scope="audio",
            generation=1,
            failure="transient",
            now=0,
        )
    jobs = tuple(
        job
        for job in composition._provider_recovery_jobs(
            report, package=package, configuration=configuration, scope="audio"
        )
        if job.connection != names[-1]
    )
    assert len(jobs) == (4 if scenario == "staged" else 1)
    assert recovery.enqueue_jobs(jobs, enqueued_at=0) == len(jobs)

    def unreachable(*_args, **_kwargs):
        raise AssertionError("completed or staged recovery replayed observation")

    activation = ProviderRecoveryActivation(
        configuration=configuration,
        repository_factory=lambda: open_repository(database),
        observers=unreachable,
        provider_resolver=unreachable,
        pipeline=lambda: None,
        enqueue=unreachable,
        clock=lambda: 7200,
    )
    staged = None
    if scenario == "staged":
        staged = MetadataReport.create(
            target=report.target,
            file=report.file,
            local_claims=report.local_claims,
            local_reasons=report.local_reasons,
            providers=(
                *observations[:-1],
                recorded_dispatch(
                    provider_observation(
                        names[-1],
                        (ProviderLaneResult(lane, ProviderStatus.NO_MATCH),),
                        authority="audnexus",
                    )
                ),
            ),
            audio=report.audio,
        )
        repository = open_repository(database)
        repository.publish(
            staged,
            lambda: True,
            expected_current=report.report_id,
            after_publication=lambda bound, value: bound.stage_provider_retry_successor(
                report.report_id, value, 3
            ),
        )
        assert repository.current_review_package("primary", "audio", "item") == package
        repository.close()
        assert all(activation._admit(job) == (True, staged.report_id) for job in jobs)

    calls = []
    inspections = []

    class Provider:
        def observe(self, plan, *, deadline=None):
            calls.append(tuple(value.identity for value in plan.lanes))
            return ProviderResult(
                provider_observation(
                    names[0],
                    tuple(
                        ProviderLaneResult(value, ProviderStatus.NO_MATCH)
                        for value in plan.lanes
                    ),
                    authority="audnexus",
                )
            )

    def unchanged(inspector, *_args, **_keywords):
        assert isinstance(inspector, composition.IsolatedAudioInspector)
        inspections.append(inspector)
        return scenario != "changed"

    def provider(name, *_args, **_kwargs):
        assert scenario == "unchanged"
        assert name == names[0]  # The successful sibling is never reconstructed.
        return Provider()

    _TargetReader.snapshots = {"item": snapshot}
    with (
        patch.object(composition.time, "time", return_value=7200),
        patch.object(composition, "AudiobookshelfItemReader", _TargetReader),
        patch.object(composition, "IsolatedEpubInspector", _Inspector),
        patch.object(composition, "audnexus_client", return_value=object()) as client,
        patch.object(
            composition, "AudnexusMetadataProvider", side_effect=provider
        ) as factory,
        patch.object(composition.IsolatedAudioInspector, "unchanged", unchanged),
    ):
        supervisor = composition.create_review_pipeline(
            configuration,
            database,
            tmp_path / "catalogue.sqlite",
            tmp_path / "artifacts",
            _reviewer_access(database, configuration),
            provider_recovery=recovery,
        )
        try:
            supervisor.recover_provider_once()
            repository = open_repository(database)
            try:
                current = repository.current_review_package("primary", "audio", "item")
                documents = repository._connection.execute(
                    "SELECT document FROM metadata_reports"
                ).fetchall()
                assert report.to_json() in [row[0] for row in documents]
                if scenario == "changed":
                    assert current == package
                    assert len(documents) == 1
                    assert len(inspections) == 1
                    assert calls == []
                    client.assert_not_called()
                    factory.assert_not_called()
                    assert (
                        repository.completed_provider_retry_successor(report.report_id)
                        is None
                    )
                    assert recovery._connection.execute(
                        "SELECT state FROM provider_recovery_jobs"
                    ).fetchall() == [("stale",)]
                else:
                    assert current is not None and current != package
                    assert len(documents) == 2
                    successor_id = repository.completed_provider_retry_successor(
                        report.report_id
                    )
                    assert successor_id == current[1]
                    assert repository._connection.execute(
                        "SELECT stage,state FROM review_preparation_work WHERE recovery_source_report_id=?",
                        (report.report_id,),
                    ).fetchall() == [("complete", "complete")]
                    if staged is not None:
                        assert successor_id == staged.report_id
                        assert calls == []
                        # F22 still validates audio for proposal and admission.
                        assert inspections
                        client.assert_not_called()
                        factory.assert_not_called()
                        assert recovery._connection.execute(
                            "SELECT state,count(*) FROM provider_recovery_jobs WHERE source_report_id=? GROUP BY state",
                            (report.report_id,),
                        ).fetchall() == [("complete", 1), ("queued", 3)]
                        assert recovery._connection.execute(
                            "SELECT count(*) FROM provider_recovery_jobs WHERE source_report_id=?",
                            (staged.report_id,),
                        ).fetchone() == (4,)
                    else:
                        assert len(inspections) == 4
                        assert calls == [(lane.identity,)]
                        factory.assert_called_once()
                        successor = MetadataReport.from_json(
                            next(
                                row[0]
                                for row in documents
                                if row[0] != report.to_json()
                            )
                        )
                        assert successor.providers[1] == observations[1]
                        assert successor.providers[0].status is ProviderStatus.NO_MATCH
            finally:
                repository.close()
            if staged is not None:
                for job in jobs:
                    assert activation._admit(job) == (False, None)
                    activation.retry_member(
                        ProviderRecovery(
                            job.connection,
                            job.adapter,
                            job.scope,
                            1,
                            "checking",
                            1,
                            None,
                        ),
                        job,
                        lambda: None,
                    )
        finally:
            supervisor.stop()


def _raised_generation(application, generation: int, via: str) -> None:
    from mechanical_librarian.domain.owner_settings import OwnerSettingsDocument

    if via == "retry":
        application.retry_provider_recovery(generation)
        return
    view = application.owner_settings()
    application.write_owner_settings(
        OwnerSettingsDocument.model_validate(
            {
                **view.document.model_dump(),
                "revision": view.document.revision + 1,
                "provider_recovery_generation": generation + 1,
            }
        ),
        view.document.revision,
        (),
    )


def test_retry_now_has_exactly_the_effect_of_raising_the_generation_field() -> None:
    from mechanical_librarian.application.review_application import (
        ReviewApplicationError,
    )

    states: dict[str, dict[str, list[list[object]]]] = {}
    for via in ("settings", "retry"):
        with (
            tempfile.TemporaryDirectory() as temporary,
            quiet_store_runtime(Path(temporary), 2) as runtime,
        ):
            runtime.seed()
            application = runtime.start()
            before = runtime.recovery_state()
            assert {2} == {row[3] for row in before["provider_recovery_health"]}
            _raised_generation(application, 2, via)
            assert 3 == runtime.generation()
            states[via] = runtime.recovery_state()
            if via == "retry":
                successor = runtime.applications[-1]
                assert successor is not application
                for stale in (2, 1):
                    with pytest.raises(
                        ReviewApplicationError, match="provider_recovery_stale"
                    ):
                        successor.retry_provider_recovery(stale)
                assert 3 == runtime.generation()
                assert states[via] == runtime.recovery_state()
    assert states["settings"] == states["retry"]
    health = states["retry"]["provider_recovery_health"]
    assert [["google", "google_books", "books", 3, "waiting", 0, 50_000]] == [
        row[:7] for row in health
    ]
    jobs = states["retry"]["provider_recovery_jobs"]
    assert 3 == len(jobs) and {(3, "queued", 0)} == {
        (row[3], row[16], row[17]) for row in jobs
    }


def test_retry_now_leaves_an_already_recovered_scope_recovered() -> None:
    """Retry now for one throttled scope never flags a recovered one (#1367 R15).

    A scope with no deferred work has nothing to correct, so a raised
    generation carries it forward as recovered rather than dormant, and
    Activity reports no scope needing owner correction.
    """
    from mechanical_librarian.domain.provider_recovery import ProviderRecovery

    with (
        tempfile.TemporaryDirectory() as temporary,
        quiet_store_runtime(Path(temporary), 1) as runtime,
    ):
        runtime.seed()
        store = SQLiteProviderRecoveryStore.open(runtime.recovery_path)
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="audio",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        store.enqueue_jobs(
            (
                ProviderRecoveryJob(
                    "google",
                    "google_books",
                    "audio",
                    1,
                    "member-audio",
                    "primary",
                    "audio",
                    "item-audio",
                    "f" * 64,
                    "report-" + "3" * 64,
                    None,
                    "report-" + "3" * 64,
                    None,
                    None,
                    "report_only",
                    "[]",
                ),
            ),
            enqueued_at=0,
        )
        runner = composition.ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda *_: None,
            classify_failure=lambda _: ("transient", None),
        )
        assert "recovered" == runner.run_one(now=2, token="audio").state
        store.close()
        application = runtime.start()
        _raised_generation(application, 1, "retry")
        assert 2 == runtime.generation()
        health = {
            row[2]: (row[3], row[4])
            for row in runtime.recovery_state()["provider_recovery_health"]
        }
        store = SQLiteProviderRecoveryStore.open(runtime.recovery_path)
        try:
            activity = store.activity_snapshot()
        finally:
            store.close()
    assert {"audio": (2, "recovered"), "books": (2, "waiting")} == health
    assert "dormant" not in [phase["state"] for phase in activity]


@pytest.mark.parametrize(
    ("errors", "expected"),
    (
        pytest.param(
            [],
            {
                "statuses": [429, 429],
                "outcomes": ["rate_limited", "rate_limited"],
                "reason": "rate_limited",
            },
            id="generic-429",
        ),
        pytest.param(
            [{"reason": "rateLimitExceeded"}],
            # The second work sends no request of its own.
            {
                "statuses": [429],
                "outcomes": ["burst_throttled", "rate_limited"],
                "reason": "rate_limited",
            },
            id="burst-then-inherited-window",
        ),
        pytest.param(
            [{"reason": "dailyLimitExceeded"}],
            # Nor does it here, and both wait for the same daily reset (#2652).
            {
                "statuses": [429],
                "outcomes": ["quota_exhausted", "quota_exhausted"],
                "reason": "quota_exhausted",
            },
            id="daily-quota-then-held-work",
        ),
    ),
)
def test_a_real_first_throttle_names_its_reason_and_remedy(
    errors: list[dict[str, str]], expected: dict[str, object]
) -> None:
    """Two fresh ebooks meet a keyless Google Books 429 in real preparation (#1367).

    An ebook's non-terminal lane failure goes straight on to its proposal, so
    the outbox drain is the only place recovery hears of it: each enrolment
    names its classified failure without moving the scope's schedule, and the
    review app's preparation API carries that reason and the key remedy. A
    burst 429 holds Google for its window, so the second work sends nothing
    and inherits that window, which is still a throttle and never transient.
    """
    items = ("item-1", "item-2")
    isbn = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780306406157",
        canonical="9780306406157",
        excerpt="9780306406157",
        applicability="ebook",
        checksum="valid_isbn_13",
        applicability_basis="ebook",
    )

    class Catalogue:
        def __init__(self, **_kwargs) -> None:
            pass

        def probe_connection(self, *_args) -> None:
            return None

        def read_library(self, *_args, **_keywords) -> LibraryRead:
            return LibraryRead(
                tuple(
                    CatalogueEntry(
                        "primary",
                        "ebooks",
                        "library-1",
                        item,
                        1,
                        f"Title {index}",
                        (),
                        True,
                        False,
                        "singular-supported",
                        f"{index + 10:064x}",
                        f"/{item}.epub",
                        "epub",
                        "books",
                    )
                    for index, item in enumerate(items)
                )
            )

    class Reader:
        def __init__(self, **_kwargs) -> None:
            pass

        def read(self, item: str) -> TargetSnapshot:
            index = items.index(item)
            return TargetSnapshot(
                "ebook",
                f"Title {index}",
                (TargetFile(f"{index + 10:064x}", f"{item}.epub", "epub"),),
            )

    class Inspector(_Inspector):
        def inspect(self, *_args) -> InspectionResult:
            return InspectionResult("c" * 64, (isbn,))

    clock = [10_000.0]
    statuses: list[int] = []

    def answer(request: httpx.Request) -> httpx.Response:
        response = httpx.Response(429, json={"error": {"code": 429, "errors": errors}})
        statuses.append(response.status_code)
        return response

    def advance(seconds: float) -> None:
        clock[0] += seconds

    # Preparation sets each lane deadline on the real monotonic clock, so the
    # adapter and its pacer read that clock, advanced by their synthetic sleeps;
    # a synthetic one would fall before or after the deadline with host uptime.
    def monotonic() -> float:
        return time.monotonic() + clock[0] - 10_000

    def google(name, _client, maximum_bytes, timeout_seconds, **kwargs):
        return GoogleBooksMetadataProvider(
            name,
            httpx.Client(transport=httpx.MockTransport(answer)),
            maximum_bytes,
            timeout_seconds,
            **kwargs,
            clock=monotonic,
            wall_clock=lambda: clock[0],
            sleep=advance,
        )

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        database = root / "reports.sqlite"
        recovery = SQLiteProviderRecoveryStore.open(root / "recovery.sqlite")
        held = open_repository(database)
        configuration = _recovery_configuration()
        composition.CoverArtifactStore(root / "artifacts", create=True)
        with (
            patch.object(composition.time, "time", side_effect=lambda: int(clock[0])),
            patch.object(composition, "AudiobookshelfCatalogueReader", Catalogue),
            patch.object(composition, "AudiobookshelfItemReader", Reader),
            patch.object(composition, "IsolatedEpubInspector", Inspector),
            patch.object(
                composition,
                "GoogleBooksPacer",
                return_value=ProviderRequestPacer(clock=monotonic, sleep=advance),
            ),
            patch.object(
                composition, "GoogleBooksMetadataProvider", side_effect=google
            ),
        ):
            supervisor = composition.create_review_pipeline(
                configuration,
                database,
                root / "catalogue.sqlite",
                root / "artifacts",
                _reviewer_access(database, configuration),
                database_authority=held.authority,
                provider_recovery=recovery,
            )
            pipeline = supervisor._pipeline
            pipeline.request("primary", "ebooks")
            for _ in range(64):
                if not pipeline.run_next(1):
                    break
        work = held._connection.execute(
            "SELECT stage,state,failure_code FROM review_preparation_work"
        ).fetchall()
        events = recovery._connection.execute(
            "SELECT state,attempt,next_eligible_at,occurred_at,outcome "
            "FROM provider_recovery_events ORDER BY sequence"
        ).fetchall()
        health = recovery._connection.execute(
            "SELECT state,attempt,next_eligible_at FROM provider_recovery_health"
        ).fetchall()
        activity = recovery.activity_snapshot()
        # The notice is driven by the preparation API of the real review app.
        password = root / "owner.hash"
        password.write_text(PasswordHasher().hash("synthetic-owner"))
        password.chmod(0o600)
        web = open_repository(database, cross_thread=True, authority=held.authority)
        app = create_transport_test_app(
            web,
            ReviewWebConfiguration(
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
                canonical_origin="https://review.test",
                owner_password_hash_file=str(password),
            ),
            clock=lambda: int(clock[0]),
            provider_throttling=composition._provider_throttling_reader(
                recovery, configuration, {}, "available"
            ),
        )
        with TestClient(app, base_url="https://review.test") as client:
            assert 200 == (
                client.post(
                    "/api/v1/session/login",
                    json={"password": "synthetic-owner"},
                    headers={"Origin": "https://review.test"},
                ).status_code
            )
            response = client.get("/api/v1/review-preparation")
        assert 200 == response.status_code, response.text
        throttling = response.json()["provider_throttling"]
        web.close()
        supervisor.stop()
        held.close()
    assert [("complete", "complete", None)] * 2 == work
    # The preparation API that drives the notice names the reason and remedy.
    assert throttling["entries"] == [
        {
            "library": "ebooks",
            "adapter": "google_books",
            "state": "waiting",
            "reasons": [expected["reason"]],
            "deferred": 2,
            "next_retry_at": 17_200,
            "remedy": "add_api_key",
            # The first enrolment at 10,000 starts the day-long wait.
            "notice_at": 96_400,
            "untried": False,
        }
    ]
    assert expected["statuses"] == statuses
    # The fallback enrolment sets the schedule; each delivery names the reason.
    first, second = cast("list[str]", expected["outcomes"])
    assert [
        ("waiting", 1, 17_200, 10_000, None),
        ("waiting", 1, 17_200, 10_000, first),
        # The pacer's spacing advances the synthetic clock by under a second.
        ("waiting", 1, 17_200, 10_000, second),
    ] == events
    assert [("waiting", 1, 17_200)] == health
    assert [expected["reason"]] == activity[0]["failure_reasons"]


@pytest.mark.parametrize(
    ("status", "seconds", "outcome", "due"),
    ((429, "3600", "rate_limited", 13_600), (503, "86400", "transient", 96_400)),
    ids=("http_429", "http_503"),
)
def test_a_first_ebook_failure_waits_as_long_as_its_source_asked(
    status: int, seconds: str, outcome: str, due: int
) -> None:
    """A fresh ebook meets an Inventaire 429 asking for an hour, or a 503
    asking for a day (#2432).

    The outbox drain is the only place recovery hears of an ebook's lane
    failure, so its enrolment reads the source's hold of that failure's kind
    from the shared pacer and schedules the scope as far out as the source
    asked instead of the two-hour fallback.
    """
    isbn = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780306406157",
        canonical="9780306406157",
        excerpt="9780306406157",
        applicability="ebook",
        checksum="valid_isbn_13",
        applicability_basis="ebook",
    )
    snapshot = TargetSnapshot(
        "ebook", "Title 0", (TargetFile(f"{10:064x}", "item-1.epub", "epub"),)
    )

    class Catalogue:
        def __init__(self, **_kwargs) -> None:
            pass

        def probe_connection(self, *_args) -> None:
            return None

        def read_library(self, *_args, **_keywords) -> LibraryRead:
            return LibraryRead(
                (
                    CatalogueEntry(
                        "primary",
                        "ebooks",
                        "library-1",
                        "item-1",
                        1,
                        "Title 0",
                        (),
                        True,
                        False,
                        "singular-supported",
                        f"{10:064x}",
                        "/item-1.epub",
                        "epub",
                        "books",
                    ),
                )
            )

    class Reader:
        def __init__(self, **_kwargs) -> None:
            pass

        def read(self, _item: str) -> TargetSnapshot:
            return snapshot

    class Inspector(_Inspector):
        def inspect(self, *_args) -> InspectionResult:
            return InspectionResult("c" * 64, (isbn,))

    statuses: list[int] = []

    def answer(_request: httpx.Request) -> httpx.Response:
        statuses.append(status)
        return httpx.Response(status, headers={"Retry-After": seconds})

    def inventaire(name, _client, maximum_bytes, timeout_seconds, **kwargs):
        return InventaireMetadataProvider(
            name,
            httpx.Client(transport=httpx.MockTransport(answer)),
            maximum_bytes,
            timeout_seconds,
            **kwargs,
            sleep=lambda _: None,
        )

    base = _recovery_configuration()
    configuration = replace(
        base,
        libraries=(
            LibraryConfiguration(
                "ebooks", "primary", "library-1", "ebook", "books", ("inventaire",)
            ),
        ),
        providers=(
            ProviderConnectionConfiguration(
                "inventaire", True, False, None, "inventaire"
            ),
        ),
    )
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        database = root / "reports.sqlite"
        recovery = SQLiteProviderRecoveryStore.open(root / "recovery.sqlite")
        held = open_repository(database)
        composition.CoverArtifactStore(root / "artifacts", create=True)
        with (
            patch.object(composition.time, "time", return_value=10_000),
            patch.object(composition, "AudiobookshelfCatalogueReader", Catalogue),
            patch.object(composition, "AudiobookshelfItemReader", Reader),
            patch.object(composition, "IsolatedEpubInspector", Inspector),
            patch.object(
                composition,
                "InventairePacer",
                return_value=InventairePacer(0.001, sleep=lambda _: None),
            ),
            patch.object(
                composition, "InventaireMetadataProvider", side_effect=inventaire
            ),
        ):
            supervisor = composition.create_review_pipeline(
                configuration,
                database,
                root / "catalogue.sqlite",
                root / "artifacts",
                _reviewer_access(database, configuration),
                database_authority=held.authority,
                provider_recovery=recovery,
            )
            pipeline = supervisor._pipeline
            pipeline.request("primary", "ebooks")
            for _ in range(64):
                if not pipeline.run_next(1):
                    break
        work = held._connection.execute(
            "SELECT stage,state,failure_code FROM review_preparation_work"
        ).fetchall()
        events = recovery._connection.execute(
            "SELECT state,attempt,next_eligible_at,occurred_at,outcome "
            "FROM provider_recovery_events ORDER BY sequence"
        ).fetchall()
        health = recovery._connection.execute(
            "SELECT adapter,state,attempt,next_eligible_at "
            "FROM provider_recovery_health"
        ).fetchall()
        supervisor.stop()
        held.close()
    assert [("complete", "complete", None)] == work
    # One send: a wait longer than a minute is never asked again at once.
    assert [status] == statuses
    assert [
        ("waiting", 1, due, 10_000, None),
        ("waiting", 1, due, 10_000, outcome),
    ] == events
    assert [("inventaire", "waiting", 1, due)] == health


class _EbookSource:
    """The real pipeline over ebooks, with a Google Books that refuses on request.

    ``books`` names every book as its library and ISBN; a book is listed when it
    is first prepared. ``refuses`` says which ISBNs answer 401; any other
    lookup finds ``results`` volumes of its book.
    """

    def __init__(
        self,
        supervisor,
        recovery: SQLiteProviderRecoveryStore,
        books: Mapping[str, tuple[str, str]],
        listed: list[str],
        clock: list[float],
        sent: list[int],
    ) -> None:
        self.recovery = recovery
        self._supervisor = supervisor
        self._books = books
        self._listed = listed
        self._clock = clock
        self._sent = sent

    def prepare(self, item: str, at: int) -> list[int]:
        """Prepare one new book; the status of each request it sent."""
        self._clock[0], before = at, len(self._sent)
        if item not in self._listed:
            self._listed.append(item)
        pipeline = self._supervisor._pipeline
        pipeline.request("primary", self._books[item][0])
        for _ in range(64):
            if not pipeline.run_next(1):
                break
        return self._sent[before:]

    def recover(self, at: int) -> list[int]:
        """Run recovery once; the status of each request it sent."""
        self._clock[0], before = at, len(self._sent)
        self._supervisor.recover_provider_once()
        return self._sent[before:]

    def health(self) -> list[tuple[object, ...]]:
        return self.recovery._connection.execute(
            "SELECT scope,generation,state,next_eligible_at "
            "FROM provider_recovery_health ORDER BY scope"
        ).fetchall()


@contextmanager
def _ebook_source(
    books: Mapping[str, tuple[str, str]],
    refuses: Callable[[str], bool],
    *,
    results: int = 0,
) -> Iterator[_EbookSource]:
    libraries = tuple(sorted({library for library, _ in books.values()}))
    identities = {item: f"{index + 10:064x}" for index, item in enumerate(books)}
    listed: list[str] = []

    class Catalogue:
        def __init__(self, **_kwargs) -> None:
            pass

        def probe_connection(self, *_args) -> None:
            return None

        def read_library(
            self, _connection: str, library: LibraryConfiguration, *_args, **_keywords
        ) -> LibraryRead:
            return LibraryRead(
                tuple(
                    CatalogueEntry(
                        "primary",
                        library.name,
                        library.library_id,
                        item,
                        1,
                        f"Title {books[item][1]}",
                        (),
                        True,
                        False,
                        "singular-supported",
                        identities[item],
                        f"/{item}.epub",
                        "epub",
                        "books",
                    )
                    for item in listed
                    if books[item][0] == library.name
                )
            )

    class Reader:
        def __init__(self, **_kwargs) -> None:
            pass

        def read(self, item: str) -> TargetSnapshot:
            return TargetSnapshot(
                "ebook",
                f"Title {books[item][1]}",
                (TargetFile(identities[item], f"{item}.epub", "epub"),),
            )

    class Inspector(_Inspector):
        def inspect(self, _mount, path: str, *_args) -> InspectionResult:
            isbn = books[path.removesuffix(".epub")][1]
            return InspectionResult(
                "c" * 64,
                (
                    LocalClaim.create(
                        kind=ClaimKind.ISBN,
                        observed=isbn,
                        canonical=isbn,
                        excerpt=isbn,
                        applicability="ebook",
                        checksum="valid_isbn_13",
                        applicability_basis="ebook",
                    ),
                ),
            )

    clock = [10_000.0]
    sent: list[int] = []

    def answer(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        asked = next((isbn for _, isbn in books.values() if isbn in url), "")
        status = 401 if asked and refuses(asked) else 200
        sent.append(status)
        volumes = [
            {
                "id": f"volume-{asked}-{index}",
                "volumeInfo": {
                    "title": f"Title {asked}",
                    "industryIdentifiers": [{"type": "ISBN_13", "identifier": asked}],
                },
            }
            for index in range(results)
        ]
        return httpx.Response(
            status,
            json={"error": {"code": status}}
            if status == 401
            else {"totalItems": results, "items": volumes},
        )

    def google(name, _client, maximum_bytes, timeout_seconds, **kwargs):
        return GoogleBooksMetadataProvider(
            name,
            httpx.Client(transport=httpx.MockTransport(answer)),
            maximum_bytes,
            timeout_seconds,
            **kwargs,
            wall_clock=lambda: clock[0],
            sleep=lambda _: None,
        )

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        private = root / "private"
        private.mkdir(mode=0o700)
        database = root / "reports.sqlite"
        recovery = SQLiteProviderRecoveryStore.open(root / "recovery.sqlite")
        held = open_repository(database)
        configuration = replace(
            _recovery_configuration(),
            libraries=tuple(
                LibraryConfiguration(
                    library,
                    "primary",
                    f"library-{index}",
                    "ebook",
                    "books",
                    ("google",),
                )
                for index, library in enumerate(libraries, start=1)
            ),
        )
        composition.CoverArtifactStore(root / "artifacts", create=True)
        with (
            patch.object(composition.time, "time", side_effect=lambda: int(clock[0])),
            patch.object(composition, "AudiobookshelfCatalogueReader", Catalogue),
            patch.object(composition, "AudiobookshelfItemReader", Reader),
            patch.object(composition, "IsolatedEpubInspector", Inspector),
            patch.object(
                composition,
                "GoogleBooksPacer",
                return_value=ProviderRequestPacer(sleep=lambda _: None),
            ),
            patch.object(
                composition, "GoogleBooksMetadataProvider", side_effect=google
            ),
        ):
            supervisor = composition.create_review_pipeline(
                configuration,
                database,
                root / "catalogue.sqlite",
                root / "artifacts",
                _reviewer_access(database, configuration),
                private_root=private,
                database_authority=held.authority,
                provider_recovery=recovery,
            )
            try:
                yield _EbookSource(supervisor, recovery, books, listed, clock, sent)
            finally:
                supervisor.stop()
                held.close()


@pytest.mark.parametrize("results", (0, 6), ids=("no-match", "too-many-results"))
def test_a_refused_source_is_retried_once_it_answers_another_book(results: int) -> None:
    """A Google Books 401 stops its lookup until Google answers a live one (#2676).

    An answer served from the held ones was asked before the refusal, so it
    wakes nothing. A live one does, with no Retry now and no generation change,
    and the owner signal's incident goes with it. Both hold for an answer with
    too many results, which is kept too (#2879).
    """
    books = {
        "held": ("ebooks", "9780306406157"),
        "refused": ("ebooks", "9781861972712"),
        # The same lookups as "held", so its answer comes from the store.
        "held-again": ("ebooks", "9780306406157"),
        "live": ("ebooks", "9780131103627"),
    }
    key_refused = [False]
    with _ebook_source(books, lambda _isbn: key_refused[0], results=results) as source:
        assert {200} == set(source.prepare("held", 10_000))
        assert [] == source.health()
        key_refused[0] = True
        assert {401} == set(source.prepare("refused", 11_000))
        # An ebook's refusal is enrolled with its package and stops the
        # source at its first check.
        assert [("ebooks", 1, "waiting", 18_200)] == source.health()
        assert [401] == source.recover(18_200)
        assert [("ebooks", 1, "dormant", None)] == source.health()
        (incident,) = provider_recovery_incidents(source.recovery.throttling_snapshot())
        assert "authentication_failure" == incident.kind

        key_refused[0] = False
        assert [] == source.prepare("held-again", 19_000)
        assert [("ebooks", 1, "dormant", None)] == source.health()

        assert {200} == set(source.prepare("live", 20_000))
        # A day after the check that was refused.
        assert [("ebooks", 1, "waiting", 104_600)] == source.health()
        assert () == provider_recovery_incidents(source.recovery.throttling_snapshot())
        assert [] == source.recover(104_599)
        assert [200] == source.recover(104_600)
        assert [("ebooks", 1, "recovered", None)] == source.health()
        assert [("refused", "complete")] == source.recovery._connection.execute(
            "SELECT item,state FROM provider_recovery_jobs"
        ).fetchall()


def _isbn_13(number: int) -> str:
    digits = f"978{number:09d}"
    total = sum(int(digit) * (3 if at % 2 else 1) for at, digit in enumerate(digits))
    return digits + str(-total % 10)


def test_libraries_refused_hours_apart_share_one_refused_check_a_day() -> None:
    """Forty days of a source that refuses some books and answers others (#2676).

    Two ebook libraries meet the refusal six hours apart. The second one's
    first check is what puts its refusal on record; every later one
    waits a day from the last.
    """
    hour, day, start = 3_600, 86_400, 10_000
    libraries = ("comics", "ebooks")
    refused = {
        f"{library}-refused-{index}": (library, _isbn_13(100 * at + index))
        for at, library in enumerate(libraries, start=1)
        for index in range(5)
    }
    answered = {
        f"answered-{index}": (libraries[index % 2], _isbn_13(1_000 + index))
        for index in range(41)
    }
    waiting = iter(answered)
    refused_isbns = {isbn for _, isbn in refused.values()}
    checks: list[int] = []
    with _ebook_source({**refused, **answered}, refused_isbns.__contains__) as source:
        for elapsed in range(0, 40 * 24, 2):
            now = start + elapsed * hour
            for library, first in zip(libraries, (0, 6), strict=True):
                if elapsed == first:
                    for item in refused:
                        if item.startswith(library):
                            assert {401} == set(source.prepare(item, now))
            if elapsed == 16 or elapsed % 24 == 4:
                # Listing the library again may prepare a refused book again too.
                assert 200 in source.prepare(next(waiting), now)
            statuses = source.recover(now)
            assert statuses in ([], [401])
            checks.extend(now for _ in statuses)
    gaps = [after - before for before, after in pairwise(checks)]
    assert [6 * hour] == [gap for gap in gaps if gap < day]
    assert 41 == len(checks)


def test_the_first_throttle_names_its_reason_and_remedy_through_its_retry() -> None:
    """The reason and the key link hold after the throttle's own retry (#1367)."""
    with (
        tempfile.TemporaryDirectory() as temporary,
        quiet_store_runtime(Path(temporary), 1) as runtime,
    ):
        runtime.seed()
        application = runtime.start()
        store = SQLiteProviderRecoveryStore.open(runtime.recovery_path)
        try:

            def entry() -> dict[str, object]:
                throttling = application.preparation().to_data()["provider_throttling"]
                ((value),) = throttling["entries"]
                return value

            first = entry()
            # The first automatic retry leases the scope, then reschedules it
            # without recording another outcome.
            claimed = store.claim_one(generation=1, now=3_700, token="retry")
            assert claimed is not None
            checking = entry()
            store.complete(
                token="retry",
                recovery=claimed,
                now=3_700,
                failure="rate_limited",
                retry_after=3_600,
            )
            rescheduled = entry()
        finally:
            store.close()
    for value, state in ((first, "waiting"), (checking, "checking")):
        assert (value["state"], value["reasons"], value["remedy"]) == (
            state,
            ["rate_limited"],
            "add_api_key",
        )
    assert rescheduled == {
        "library": "books",
        "adapter": "google_books",
        "state": "waiting",
        "reasons": ["rate_limited"],
        "deferred": 3,
        "next_retry_at": 7_300,
        "remedy": "add_api_key",
        # The retry keeps the episode, so the wait still began at the seed.
        "notice_at": 86_500,
        "untried": False,
    }


@pytest.mark.parametrize("path", ["retry_now", "settings_save"])
def test_a_failed_settings_commit_never_moves_recovery_past_a_restart(
    path: str,
) -> None:
    from mechanical_librarian.application.owner_settings import (
        OwnerSettingsOperations,
    )
    from mechanical_librarian.application.review_application import (
        ReviewApplicationError,
    )
    from mechanical_librarian.domain.owner_settings import (
        OwnerSettingsError,
        SettingsView,
    )

    with (
        tempfile.TemporaryDirectory() as temporary,
        quiet_store_runtime(Path(temporary), 1) as runtime,
    ):
        runtime.seed()
        application = runtime.start()
        before = runtime.recovery_state()

        def refuse(*_args, **_kwargs):
            raise OwnerSettingsError("owner settings are unavailable")

        def save_raised_generation() -> object:
            view = application.owner_settings()
            assert isinstance(view, SettingsView)
            current = view.document
            raised = current.model_copy(
                update={
                    "revision": current.revision + 1,
                    "provider_recovery_generation": 2,
                }
            )
            return application.write_owner_settings(raised, current.revision, ())

        # The commit fails after the successor runtime was composed, which is
        # where the base reconciled recovery to the raised generation.
        with patch.object(OwnerSettingsOperations, "write", refuse):
            with pytest.raises(ReviewApplicationError, match="settings_unavailable"):
                if path == "retry_now":
                    application.retry_provider_recovery(1)
                else:
                    save_raised_generation()
        assert 1 == runtime.generation()
        assert before == runtime.recovery_state()
        runtime.stop()
        # The restart a stuck owner reaches for now starts.
        restarted = runtime.start()
        assert restarted.preparation().to_data()["provider_throttling"] == {
            "generation": 1,
            "retry": "available",
            "entries": [
                {
                    "library": "books",
                    "adapter": "google_books",
                    "state": "waiting",
                    "reasons": ["rate_limited"],
                    "deferred": 3,
                    "next_retry_at": 3_700,
                    "remedy": "add_api_key",
                    "notice_at": 86_500,
                    "untried": False,
                }
            ],
            "answered": [],
        }


@pytest.mark.parametrize("path", ["retry_now", "settings_save"])
def test_a_failed_cutover_after_the_commit_fails_closed_until_a_restart(
    path: str,
) -> None:
    from mechanical_librarian.application.review_application import (
        ReviewApplicationError,
    )
    from mechanical_librarian.domain.owner_settings import SettingsView

    with (
        tempfile.TemporaryDirectory() as temporary,
        quiet_store_runtime(Path(temporary), 1) as runtime,
    ):
        runtime.seed()
        application = runtime.start()
        dispatcher = runtime.dispatcher
        assert dispatcher is not None
        shutdown: list[str] = []
        dispatcher.bind_outer_server(
            lambda: shutdown.append("shutdown"), lambda _: None
        )
        before = runtime.recovery_state()

        def busy(*_args, **_kwargs):
            raise sqlite3.OperationalError("database is locked")

        # The settings commit succeeds; the recovery cutover that follows it
        # cannot take its write lock.
        with patch.object(SQLiteProviderRecoveryStore, "reconcile_generation", busy):
            with pytest.raises(
                ReviewApplicationError, match="settings_unavailable"
            ) as refused:
                if path == "retry_now":
                    application.retry_provider_recovery(1)
                else:
                    view = application.owner_settings()
                    assert isinstance(view, SettingsView)
                    current = view.document
                    application.write_owner_settings(
                        current.model_copy(
                            update={
                                "revision": current.revision + 1,
                                "provider_recovery_generation": 2,
                            }
                        ),
                        current.revision,
                        (),
                    )
        assert isinstance(refused.value.__cause__, sqlite3.OperationalError)
        assert 2 == runtime.generation()
        assert before == runtime.recovery_state()
        # No generation keeps running the superseded settings: the service
        # answers unavailable and asks its listener owner to stop.
        assert shutdown == ["shutdown"]
        sent: list[dict[str, object]] = []

        async def receive() -> dict[str, object]:
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message: dict[str, object]) -> None:
            sent.append(message)

        asyncio.run(dispatcher({"type": "http"}, receive, send))
        assert sent[0]["status"] == 503
        # The restart completes the cutover at the committed generation.
        runtime.dispatcher = None
        restarted = runtime.start()
        health = runtime.recovery_state()["provider_recovery_health"]
        assert [["google", "google_books", "books", 2, "waiting"]] == [
            row[:5] for row in health
        ]
        jobs = runtime.recovery_state()["provider_recovery_jobs"]
        assert {2} == {row[3] for row in jobs} and 3 == len(jobs)
        assert (
            restarted.preparation().to_data()["provider_throttling"]["generation"] == 2
        )


def test_paused_preparation_still_runs_scheduled_provider_recovery() -> None:
    """Pause stops new scans; the recovery lane keeps its own schedule (#1282)."""
    import threading

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        database = root / "reports.sqlite"
        recovery = SQLiteProviderRecoveryStore.open(root / "recovery.sqlite")
        # The supervisor opens its repositories under this held authority, as
        # production does; without it Linux refuses the parent-directory lock.
        held = open_repository(database)
        configuration = _recovery_configuration()
        composition.CoverArtifactStore(root / "artifacts", create=True)
        woke = threading.Event()
        observed: list[bool] = []

        def run_one(_runner, *, now: int) -> RecoveryRun:
            observed.append(supervisor.paused())
            woke.set()
            return RecoveryRun("idle")

        with patch.object(
            composition.ScopedProviderRecoveryRunner, "run_one", autospec=True
        ) as patched:
            patched.side_effect = run_one
            supervisor = composition.create_review_pipeline(
                configuration,
                database,
                root / "catalogue.sqlite",
                root / "artifacts",
                _reviewer_access(database, configuration),
                database_authority=held.authority,
                provider_recovery=recovery,
            )
            supervisor.set_paused(True)
            supervisor.start()
            try:
                assert woke.wait(5)
            finally:
                supervisor.stop()
                held.close()
        assert observed and all(observed)


def test_a_store_generation_counts_provider_stops_from_the_recovery_rows() -> None:
    """Status counts each provider instance's recovery row the generation's
    own store reads, before Activity groups and cuts them, and only in a
    configured library (#2208)."""
    rows = (
        {
            "connection": "hardcover-main",
            "adapter": "hardcover",
            "scope": "books",
            "state": "waiting",
            "next_eligible_at": 60_000,
            "reason": "unavailable",
            "deferred": 1,
            "waiting_since": 40_000,
        },
        {
            "connection": "hardcover-spare",
            "adapter": "hardcover",
            "scope": "books",
            "state": "dormant",
            "next_eligible_at": None,
            "reason": "authorization",
            "deferred": 2,
            "waiting_since": 40_000,
        },
        # A library the store still has rows for, no longer configured.
        {
            "connection": "hardcover-main",
            "adapter": "hardcover",
            "scope": "removed",
            "state": "dormant",
            "next_eligible_at": None,
            "reason": "authentication",
            "deferred": 3,
            "waiting_since": 40_000,
        },
    )
    with (
        tempfile.TemporaryDirectory() as temporary,
        quiet_store_runtime(Path(temporary), 1) as runtime,
        patch.object(
            SQLiteProviderRecoveryStore, "throttling_snapshot", return_value=rows
        ),
    ):
        application = runtime.start()
        status = application.operations_status()
    assert [
        (item["kind"], item["cause"], item["connection"], item["library"])
        for item in cast("list[dict[str, object]]", status["incidents"])
        if item["cause"] == "provider_recovery"
    ] == [("authentication_failure", "provider_recovery", "hardcover", "books")]
    assert cast("dict[str, object]", status["summary"])["needs_owner"] is True
