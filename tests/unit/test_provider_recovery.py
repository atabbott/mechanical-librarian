from __future__ import annotations

import ast
import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import patch

import pytest

import mechanical_librarian.adapters.persistence.provider_recovery as recovery_persistence
import mechanical_librarian.application.provider_recovery_activation as recovery_activation
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.provider_recovery import (
    ProviderRecoveryJob,
    ProviderRecoveryStoreError,
    SQLiteProviderRecoveryStore,
)
from mechanical_librarian.application.configuration import ApplicationConfiguration
from mechanical_librarian.application.metadata_report import CredentialError
from mechanical_librarian.application.provider_recovery_activation import (
    ProviderRecoveryActivation,
    ProviderRecoveryRepository,
)
from mechanical_librarian.application.provider_recovery_runner import (
    RecoveryRun,
    ScopedProviderRecoveryRunner,
)
from mechanical_librarian.application.provider_retry_successor import (
    ProviderRetrySuccessorError,
)
from mechanical_librarian.application.review_application import (
    provider_throttling_view,
)
from mechanical_librarian.application.review_pipeline import ReviewPipelineError
from mechanical_librarian.bootstrap.composition import (
    _provider_recovery_jobs,
    _provider_throttling_reader,
    _record_provider_recovery_observations,
)
from mechanical_librarian.domain.failure_diagnostics import (
    FailureCategory,
    FailureComponent,
    FailureDiagnostic,
    FailureStage,
)
from mechanical_librarian.domain.metadata_report import (
    ProviderRequestAccounting,
    ProviderStatus,
)
from mechanical_librarian.domain.provider_recovery import (
    MAX_TIMESTAMP,
    ProviderRecovery,
    ProviderRecoveryError,
    RecoveryAttemptEvidence,
)
from tests.support.provider_recovery_rail import _job
from tests.support.review_cases import _report

_COMMON_JOB_PREFIX = (
    "google",
    "google_books",
    "books",
    1,
    "member",
    "primary",
    "books",
    "item",
    "file",
    "report",
)


def _due_store(
    path: Path, *scopes: str, attempt: int = 1
) -> SQLiteProviderRecoveryStore:
    """Build exact due health for recovery-dispatch tests.

    ``attempt=5`` is a source that failed its last checks in a row.
    """
    store = SQLiteProviderRecoveryStore.open(path)
    for scope in scopes or ("books",):
        store.record(
            ProviderRecovery("google", "google_books", scope, 1, "waiting", attempt, 1),
            occurred_at=0,
        )
    return store


@pytest.mark.parametrize(
    "package",
    (
        (None, "report", None, None, "report_only"),
        ("proposal", "report", "case", 1, "admitted"),
        ("proposal", "report", "case", 1, "superseded"),
        ("proposal", "report", None, 1, "no_case"),
        ("proposal", "report", None, 1, "retired"),
    ),
    ids=("report_only", "admitted", "superseded", "no_case", "retired"),
)
def test_job_preserves_each_canonical_current_review_package_shape(package) -> None:
    common = _COMMON_JOB_PREFIX
    assert package == (
        ProviderRecoveryJob(
            *common,
            *cast(tuple[str | None, str, str | None, int | None, str], package),
            '["work"]',
        ).package_proposal_id,
        ProviderRecoveryJob(
            *common,
            *cast(tuple[str | None, str, str | None, int | None, str], package),
            '["work"]',
        ).package_report_id,
        ProviderRecoveryJob(
            *common,
            *cast(tuple[str | None, str, str | None, int | None, str], package),
            '["work"]',
        ).package_case_id,
        ProviderRecoveryJob(
            *common,
            *cast(tuple[str | None, str, str | None, int | None, str], package),
            '["work"]',
        ).package_checkpoint,
        ProviderRecoveryJob(
            *common,
            *cast(tuple[str | None, str, str | None, int | None, str], package),
            '["work"]',
        ).package_outcome,
    )


def test_job_rejects_a_case_id_the_report_only_outcome_forbids() -> None:
    # Split from the loop above, which became `parametrize`: this assertion sat
    # after the loop and is not one of its variants.
    common = _COMMON_JOB_PREFIX
    with pytest.raises(ProviderRecoveryError):
        ProviderRecoveryJob(
            *common, None, "report", "case", 1, "report_only", '["work"]'
        )


class _DispatchReason(str):
    pass


class _DispatchRank(int):
    pass


@pytest.mark.parametrize(
    ("field", "value"),
    (
        ("dispatch_reason", ["blanket_scan"]),
        ("dispatch_reason", _DispatchReason("blanket_scan")),
        ("dispatch_rank", True),
        ("dispatch_rank", _DispatchRank(3)),
    ),
    ids=("reason-list", "reason-subclass", "rank-bool", "rank-subclass"),
)
def test_job_rejects_noncanonical_dispatch_types_with_domain_error(
    field: str, value: object
) -> None:
    with pytest.raises(ProviderRecoveryError, match="job is invalid"):
        replace(_job("member"), **{field: value})


def test_a_writable_open_refuses_a_recovery_database_another_user_owns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        SQLiteProviderRecoveryStore.open(path).close()
        path.chmod(0o666)
        owner = os.geteuid()
        monkeypatch.setattr(
            "mechanical_librarian.adapters.persistence.provider_recovery.os.geteuid",
            lambda: owner + 1,
        )
        with pytest.raises(ProviderRecoveryStoreError):
            SQLiteProviderRecoveryStore.open(path)
        assert 0o666 == stat.S_IMODE(path.stat().st_mode)


def test_the_recovery_database_is_owner_only_whatever_the_umask() -> None:
    previous = os.umask(0o022)
    try:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery.sqlite"
            store = SQLiteProviderRecoveryStore.open(path)
            try:
                assert 1 == store.enqueue_jobs((_job("member"),), enqueued_at=3)
            finally:
                store.close()
            assert 0o600 == stat.S_IMODE(path.stat().st_mode)
            # A umask that takes owner bits off still leaves a usable 0600 file.
            os.umask(0o400)
            tight = Path(directory) / "tight.sqlite"
            store = SQLiteProviderRecoveryStore.open(tight)
            try:
                assert 1 == store.enqueue_jobs((_job("member"),), enqueued_at=3)
            finally:
                store.close()
            assert 0o600 == stat.S_IMODE(tight.stat().st_mode)
            os.umask(0o022)
            # A database an earlier build left readable is made owner-only on
            # open; a read-only open changes nothing.
            path.chmod(0o644)
            SQLiteProviderRecoveryStore.open(path, read_only=True).close()
            assert 0o644 == stat.S_IMODE(path.stat().st_mode)
            SQLiteProviderRecoveryStore.open(path).close()
            assert 0o600 == stat.S_IMODE(path.stat().st_mode)
            store = SQLiteProviderRecoveryStore.open(path)
            try:
                assert 0 == store.enqueue_jobs((_job("member"),), enqueued_at=4)
            finally:
                store.close()
    finally:
        os.umask(previous)


def test_enqueue_enrolls_an_unseen_member_and_health_before_its_job() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        assert 1 == store.enqueue_jobs((_job("unseen"),), enqueued_at=3)
        assert [("google", "google_books", "books")] == store._connection.execute(
            "SELECT connection,adapter,scope FROM provider_recovery_members"
        ).fetchall()
        assert [("google", "google_books", "books", 1, "waiting", 1, 7_203)] == (
            store._connection.execute(
                "SELECT connection,adapter,scope,generation,state,attempt,next_eligible_at "
                "FROM provider_recovery_health"
            ).fetchall()
        )
        assert [("unseen", "queued")] == store._connection.execute(
            "SELECT member_id,state FROM provider_recovery_jobs"
        ).fetchall()
        assert [("waiting", 1, 7_203, 3)] == store._connection.execute(
            "SELECT state,attempt,next_eligible_at,occurred_at "
            "FROM provider_recovery_events"
        ).fetchall()


def test_replayed_registration_preserves_ordinal_but_current_refresh_renews_it() -> (
    None
):
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        original = _job("member")
        assert 1 == store.enqueue_jobs((original,), enqueued_at=3)
        assert 0 == store.enqueue_jobs((original,), enqueued_at=4)
        assert [("member", 1)] == store._connection.execute(
            "SELECT member_id,enrollment_ordinal FROM provider_recovery_jobs"
        ).fetchall()
        store._connection.execute(
            "UPDATE provider_recovery_jobs SET state='failed',attempt=5 WHERE member_id='member'"
        )
        refreshed = replace(
            original,
            source_report_id="report-refreshed",
            package_report_id="report-refreshed",
        )
        assert 1 == store.enqueue_jobs((refreshed,), enqueued_at=5)
        assert [("member", "queued", 0, 2)] == store._connection.execute(
            "SELECT member_id,state,attempt,enrollment_ordinal FROM provider_recovery_jobs"
        ).fetchall()


def test_frozen_fanout_cohort_defers_later_arrivals_without_starving_them() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        store.enqueue_jobs((_job("canary"), _job("sibling")), enqueued_at=0)
        dispatched: list[str] = []

        def retry(_, job: ProviderRecoveryJob, __) -> None:
            dispatched.append(job.member_id)
            if job.member_id == "sibling":
                store.enqueue_jobs((_job("later"),), enqueued_at=1)

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("transient", None),
        )
        assert "waiting" == runner.run_one(now=1, token="first").state
        assert ["canary", "sibling"] == dispatched
        assert [("later", "queued")] == store._connection.execute(
            "SELECT member_id,state FROM provider_recovery_jobs WHERE member_id='later'"
        ).fetchall()
        assert "recovered" == runner.run_one(now=1, token="second").state
        assert ["canary", "sibling", "later"] == dispatched


def test_constrained_replay_dispatches_decided_field_reasons_before_blanket_scan() -> (
    None
):
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        jobs = (
            replace(_job("a-blanket"), dispatch_reason="blanket_scan", dispatch_rank=3),
            replace(
                _job("b-disagreement"),
                dispatch_reason="settleable_disagreement",
                dispatch_rank=2,
            ),
            replace(
                _job("c-zero"),
                dispatch_reason="zero_provider_evidence",
                dispatch_rank=1,
            ),
            replace(
                _job("d-corroboration"),
                dispatch_reason="missing_corroboration",
                dispatch_rank=0,
            ),
        )
        store.enqueue_jobs(jobs, enqueued_at=0)
        dispatched: list[tuple[str, str]] = []
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, job, __: dispatched.append(
                (job.member_id, job.dispatch_reason)
            ),
            classify_failure=lambda _: ("transient", None),
        )
        assert "recovered" == runner.run_one(now=1, token="owner").state
        assert [
            ("d-corroboration", "missing_corroboration"),
            ("c-zero", "zero_provider_evidence"),
            ("b-disagreement", "settleable_disagreement"),
            ("a-blanket", "blanket_scan"),
        ] == dispatched
        assert [
            ("d-corroboration", "missing_corroboration"),
            ("c-zero", "zero_provider_evidence"),
        ] == dispatched[:2]
        budget = 2
        decided = {"missing_corroboration", "zero_provider_evidence"}
        ranked_yield = sum(reason in decided for _, reason in dispatched[:budget])
        blanket_yield = sum(
            job.dispatch_reason in decided
            for job in sorted(jobs, key=lambda job: job.member_id)[:budget]
        )
        assert 2 == ranked_yield
        assert 0 == blanket_yield
        assert ranked_yield > blanket_yield
        store.close()


def test_same_provider_budget_orders_across_library_scopes() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-a", "library-z"
        )
        store.record(
            ProviderRecovery.failed(
                connection="alpha",
                adapter="hardcover",
                scope="library-0",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        independent = replace(
            _job("independent-blanket"),
            connection="alpha",
            adapter="hardcover",
            scope="library-0",
            library="library-0",
        )
        blanket = replace(
            _job("a-blanket"),
            scope="library-a",
            library="library-a",
            dispatch_reason="blanket_scan",
            dispatch_rank=3,
        )
        corroboration = replace(
            _job("z-corroboration"),
            scope="library-z",
            library="library-z",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        store.enqueue_jobs((independent, blanket, corroboration), enqueued_at=0)
        dispatched: list[tuple[str, str, str]] = []
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda recovery, job, _: dispatched.append(
                (recovery.connection, job.scope, job.member_id)
            ),
            classify_failure=lambda _: ("transient", None),
        )
        assert "recovered" == runner.run_one(now=1, token="first").state
        assert [("alpha", "library-0", "independent-blanket")] == dispatched
        assert "recovered" == runner.run_one(now=1, token="second").state
        assert [
            ("alpha", "library-0", "independent-blanket"),
            ("google", "library-z", "z-corroboration"),
            ("google", "library-a", "a-blanket"),
        ] == dispatched
        assert "idle" == runner.run_one(now=1, token="third").state
        store.close()


def test_same_provider_equal_member_rank_uses_stable_scope_tie() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-z", "library-a"
        )
        jobs = []
        for scope in ("library-z", "library-a"):
            jobs.append(replace(_job("same-member"), scope=scope, library=scope))
        store.enqueue_jobs(
            tuple(sorted(jobs, key=lambda job: job.scope)), enqueued_at=0
        )
        claimed = store.claim_one(generation=1, now=1, token="owner")
        assert claimed is not None
        assert "library-a" == claimed.scope
        first = store.claim_job(recovery=claimed, token="owner", now=1)
        assert first is not None
        assert "library-a" == first.scope
        store.authorize_fanout(job=first, token="owner", recovery=claimed, now=1)
        second = store.claim_job(recovery=claimed, token="owner", now=1)
        assert second is not None
        assert "library-z" == second.scope
        store.close()


def test_later_high_rank_scope_waits_behind_frozen_blanket_member() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite",
            "library-a",
            "library-z",
            "library-new",
        )
        first = replace(
            _job("first"),
            scope="library-z",
            library="library-z",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        blanket = replace(
            _job("blanket"),
            scope="library-a",
            library="library-a",
            dispatch_reason="blanket_scan",
            dispatch_rank=3,
        )
        later = replace(
            _job("later"),
            scope="library-new",
            library="library-new",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        store.enqueue_jobs((blanket, first), enqueued_at=0)
        dispatched: list[str] = []

        def retry(_, job: ProviderRecoveryJob, __) -> None:
            dispatched.append(job.member_id)
            if job.member_id == "first":
                assert 1 == store.enqueue_jobs((later,), enqueued_at=1)

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("transient", None),
        )
        assert "recovered" == runner.run_one(now=1, token="first-cohort").state
        assert ["first", "blanket"] == dispatched
        assert "recovered" == runner.run_one(now=1, token="later-cohort").state
        assert ["first", "blanket", "later"] == dispatched
        store.close()


def test_provider_cohort_has_one_owner_and_reclaims_after_crash() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        first_store = _due_store(path, "library-a", "library-z")
        first_store.enqueue_jobs(
            (
                replace(_job("a"), scope="library-a", library="library-a"),
                replace(_job("z"), scope="library-z", library="library-z"),
            ),
            enqueued_at=0,
        )
        claimed = first_store.claim_one(
            generation=1, now=1, token="first", lease_seconds=1
        )
        assert claimed is not None
        running = first_store.claim_job(
            recovery=claimed, token="first", now=1, lease_seconds=1
        )
        assert running is not None
        assert (
            1
            == first_store._connection.execute(
                "SELECT COUNT(*) FROM provider_recovery_health "
                "WHERE state IN ('checking','fanout')"
            ).fetchone()[0]
        )

        competing = SQLiteProviderRecoveryStore.open(path)
        assert competing.claim_one(generation=1, now=1, token="competing") is None
        first_epoch = running.cohort_epoch
        first_store.close()

        reclaimed = competing.claim_one(generation=1, now=2, token="reclaimed")
        assert reclaimed is not None
        resumed = competing.claim_job(recovery=reclaimed, token="reclaimed", now=2)
        assert resumed is not None
        assert first_epoch == resumed.cohort_epoch
        assert running.member_id == resumed.member_id
        competing.close()


def test_expired_drained_fanout_closes_before_later_cohort_dispatch() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(Path(directory) / "recovery.sqlite")
        store.enqueue_jobs((_job("canary"),), enqueued_at=0)
        claimed = store.claim_one(generation=1, now=1, token="first")
        assert claimed is not None
        canary = store.claim_job(recovery=claimed, token="first", now=1)
        assert canary is not None
        store.authorize_fanout(job=canary, token="first", recovery=claimed, now=1)
        store.enqueue_jobs((_job("later"),), enqueued_at=2)
        store._connection.execute(
            "UPDATE provider_recovery_health SET claim_expires_at=2"
        )
        dispatched: list[str] = []
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, job, __: dispatched.append(job.member_id),
            classify_failure=lambda _: ("transient", None),
        )
        assert "waiting" == runner.run_one(now=2, token="second").state
        assert [] == dispatched
        assert "recovered" == runner.run_one(now=2, token="third").state
        assert ["later"] == dispatched
        store.close()


def test_generation_reconciliation_clears_live_provider_cohort() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(Path(directory) / "recovery.sqlite")
        store.enqueue_jobs((_job("canary"), _job("sibling")), enqueued_at=0)
        claimed = store.claim_one(generation=1, now=1, token="first")
        assert claimed is not None
        canary = store.claim_job(recovery=claimed, token="first", now=1)
        assert canary is not None
        store.authorize_fanout(job=canary, token="first", recovery=claimed, now=1)
        assert 1 == store.reconcile_generation(generation=2, now=2)
        assert [(2, "waiting", None)] == store._connection.execute(
            "SELECT generation,state,cohort_cutoff FROM provider_recovery_health"
        ).fetchall()
        dispatched: list[str] = []
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=2,
            retry=lambda _, job, __: dispatched.append(job.member_id),
            classify_failure=lambda _: ("transient", None),
        )
        assert "recovered" == runner.run_one(now=2, token="second").state
        assert ["sibling"] == dispatched
        store.close()


def test_reopen_rejects_cohort_cutoff_beyond_provider_enrollment() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        store = _due_store(path)
        store.enqueue_jobs((_job("canary"),), enqueued_at=0)
        claimed = store.claim_one(generation=1, now=1, token="owner")
        assert claimed is not None
        canary = store.claim_job(recovery=claimed, token="owner", now=1)
        assert canary is not None
        store.authorize_fanout(job=canary, token="owner", recovery=claimed, now=1)
        store.close()
        connection = sqlite3.connect(path)
        connection.execute("UPDATE provider_recovery_health SET cohort_cutoff=2")
        connection.commit()
        connection.close()
        with pytest.raises(ProviderRecoveryStoreError, match="incompatible"):
            SQLiteProviderRecoveryStore.open(path)


@pytest.mark.parametrize(
    "initial_success", (True, False), ids=("recovered", "exhausted")
)
def test_changed_terminal_enrollment_reopens_but_identical_replay_does_not(
    initial_success: bool,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(Path(directory) / "recovery.sqlite")
        original = _job("member")
        store.enqueue_jobs((original,), enqueued_at=0)
        calls: list[str] = []

        def retry(_, job: ProviderRecoveryJob, __) -> None:
            calls.append(job.source_report_id)
            if not initial_success and len(calls) == 1:
                raise RuntimeError("terminal")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("terminal", None),
        )
        expected = "recovered" if initial_success else "exhausted"
        assert expected == runner.run_one(now=1, token="first").state
        assert 0 == store.enqueue_jobs((original,), enqueued_at=2)
        assert expected == store.snapshot()[0].state
        changed = replace(
            original,
            source_report_id="report-current",
            package_report_id="report-current",
        )
        assert 1 == store.enqueue_jobs((changed,), enqueued_at=2)
        assert "waiting" == store.snapshot()[0].state
        assert "recovered" == runner.run_one(now=2, token="second").state
        assert ["report-member", "report-current"] == calls
        store.close()


def test_nonretryable_canary_leaves_current_and_delayed_cohorts_queued() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(Path(directory) / "recovery.sqlite")
        store.enqueue_jobs((_job("canary"), _job("current")), enqueued_at=0)

        def fail_after_delayed_enrollment(*_args: object) -> None:
            store.enqueue_jobs((_job("delayed"),), enqueued_at=1)
            raise RuntimeError("terminal")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=fail_after_delayed_enrollment,
            classify_failure=lambda _: ("terminal", None),
        )
        assert "waiting" == runner.run_one(now=1, token="first").state
        assert [
            ("canary", "failed"),
            ("current", "queued"),
            ("delayed", "queued"),
        ] == store._connection.execute(
            "SELECT member_id,state FROM provider_recovery_jobs ORDER BY member_id"
        ).fetchall()
        store.close()


def test_nonretryable_canary_releases_other_provider_scopes_without_egress() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-a", "library-z"
        )
        canary = replace(
            _job("canary"),
            scope="library-z",
            library="library-z",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        sibling = replace(_job("sibling"), scope="library-a", library="library-a")
        store.enqueue_jobs((sibling, canary), enqueued_at=0)
        calls: list[str] = []

        def retry(_, job: ProviderRecoveryJob, __) -> None:
            calls.append(job.member_id)
            if job.member_id == "canary":
                raise RuntimeError("terminal")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("terminal", None),
        )
        assert "exhausted" == runner.run_one(now=1, token="canary-owner").state
        assert ["canary"] == calls
        assert [
            ("library-a", "waiting", "sibling", "queued", None),
            ("library-z", "exhausted", "canary", "failed", 1),
        ] == store._connection.execute(
            "SELECT h.scope,h.state,j.member_id,j.state,j.cohort_epoch "
            "FROM provider_recovery_health h JOIN provider_recovery_jobs j "
            "USING(connection,adapter,scope) ORDER BY h.scope"
        ).fetchall()
        assert "recovered" == runner.run_one(now=1, token="sibling-owner").state
        assert ["canary", "sibling"] == calls
        store.close()


def test_cover_fetching_is_exact_and_treats_retry_wait_as_quiescent() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.enqueue_jobs((_job("target"),), enqueued_at=3)

        # A queued job in retry/backoff is quiescent, and adjacent report
        # identities cannot borrow its provider state.
        assert not store.cover_fetching(
            target_connection="primary",
            library="books",
            item="target",
            source_report_id="report-target",
        )
        assert not store.cover_fetching(
            target_connection="primary",
            library="books",
            item="target",
            source_report_id="report-other",
        )

        claimed = store.claim_one(generation=1, now=7_203, token="owner")
        assert claimed is not None
        assert store.cover_fetching(
            target_connection="primary",
            library="books",
            item="target",
            source_report_id="report-target",
        )
        store.close()


@pytest.mark.parametrize("enqueued_at", (True, -1, MAX_TIMESTAMP - 86_399))
def test_enqueue_rejects_noncanonical_or_overflowing_admission_timestamps(
    enqueued_at: object,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        with pytest.raises(ProviderRecoveryStoreError, match="jobs are invalid"):
            store.enqueue_jobs((_job("invalid-time"),), enqueued_at=enqueued_at)
        store.close()


@pytest.mark.parametrize(
    ("retry_after", "due"),
    (
        (None, 7_210),
        ({}, 7_210),
        ({("open_library", "rate_limited"): 3_600}, 7_210),
        ({("google_books", "transient"): 3_600}, 7_210),
        ({("google_books", "rate_limited"): 3_600}, 3_610),
        ({("google_books", "rate_limited"): 86_400}, 86_410),
    ),
)
def test_enqueue_enrols_a_new_scope_at_the_wait_its_source_asked(
    retry_after: dict[tuple[str, str], int] | None, due: int
) -> None:
    """Only the enrolled scope's own adapter replaces the fallback (#2432)."""
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        job = _job("held")
        assert 1 == store.enqueue_jobs(
            (job,),
            enqueued_at=10,
            outcomes={job: "rate_limited"},
            retry_after=retry_after,
        )
        assert [("waiting", 1, due)] == store._connection.execute(
            "SELECT state,attempt,next_eligible_at FROM provider_recovery_health"
        ).fetchall()
        assert [
            ("waiting", 1, due, 10, None),
            ("waiting", 1, due, 10, "rate_limited"),
        ] == store._connection.execute(
            "SELECT state,attempt,next_eligible_at,occurred_at,outcome "
            "FROM provider_recovery_events ORDER BY sequence"
        ).fetchall()
        store.close()


@pytest.mark.parametrize(
    "retry_after",
    (
        {("google_books", "rate_limited"): 0},
        {("google_books", "transient"): 86_401},
        {("google_books", "rate_limited"): True},
        {("google_books", "rate_limited"): 3_600.0},
        {("google_books", "burst_throttled"): 3_600},
        {("google_books", "rate_limited", "x"): 3_600},
        {(1, "rate_limited"): 3_600},
        {"google_books": 3_600},
        [(("google_books", "rate_limited"), 3_600)],
    ),
)
def test_enqueue_refuses_a_wait_outside_one_second_to_a_day(
    retry_after: object,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        with pytest.raises(ProviderRecoveryStoreError, match="jobs are invalid"):
            store.enqueue_jobs(
                (_job("invalid-wait"),),
                enqueued_at=10,
                retry_after=cast(Any, retry_after),
            )
        assert (
            []
            == store._connection.execute(
                "SELECT * FROM provider_recovery_health"
            ).fetchall()
        )
        store.close()


def test_enqueue_holds_each_job_only_at_its_own_outcomes_source_wait() -> None:
    """A 429's hold never schedules a transient job, nor a 503's a rate
    limit, and an unnamed job keeps the fallback (#2432)."""
    limited = _job("limited")
    transient = replace(_job("transient"), scope="covers")
    unnamed = replace(_job("unnamed"), scope="series")
    unavailable = replace(_job("unavailable"), scope="authors")
    only_limited = replace(_job("only-limited"), adapter="inventaire")
    only_transient = replace(_job("only-transient"), adapter="hardcover")
    jobs = tuple(
        sorted(
            (limited, transient, unnamed, unavailable, only_limited, only_transient),
            key=lambda job: (job.connection, job.adapter, job.scope),
        )
    )
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        assert 6 == store.enqueue_jobs(
            jobs,
            enqueued_at=10,
            outcomes={
                limited: "rate_limited",
                transient: "transient",
                unavailable: "transient",
                only_limited: "transient",
                only_transient: "rate_limited",
            },
            retry_after={
                ("google_books", "rate_limited"): 3_600,
                ("google_books", "transient"): 86_400,
                ("inventaire", "rate_limited"): 3_600,
                ("hardcover", "transient"): 86_400,
            },
        )
        assert [
            ("google_books", "authors", 86_410),
            ("google_books", "books", 3_610),
            ("google_books", "covers", 86_410),
            ("google_books", "series", 7_210),
            ("hardcover", "books", 7_210),
            ("inventaire", "books", 7_210),
        ] == store._connection.execute(
            "SELECT adapter,scope,next_eligible_at FROM provider_recovery_health "
            "ORDER BY adapter,scope"
        ).fetchall()
        store.close()


def test_enqueue_wait_never_moves_a_current_observation() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=7,
                retry_after=19,
            ),
            occurred_at=7,
        )
        assert 1 == store.enqueue_jobs(
            (_job("current"),),
            enqueued_at=10,
            retry_after={("google_books", "rate_limited"): 3_600},
        )
        assert [("waiting", 1, 26)] == store._connection.execute(
            "SELECT state,attempt,next_eligible_at FROM provider_recovery_health"
        ).fetchall()
        store.close()


def test_enqueue_is_idempotent_and_preserves_observed_current_health() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        observed = ProviderRecovery.failed(
            connection="google",
            adapter="google_books",
            scope="books",
            generation=1,
            failure="transient",
            now=7,
            retry_after=19,
        )
        store.record(observed, occurred_at=7)
        assert 1 == store.enqueue_jobs((_job("current"),), enqueued_at=0)
        assert 0 == store.enqueue_jobs((_job("current"),), enqueued_at=0)
        assert [("waiting", 1, 26)] == store._connection.execute(
            "SELECT state,attempt,next_eligible_at FROM provider_recovery_health"
        ).fetchall()
        assert [("waiting", 1, 26, 7)] == store._connection.execute(
            "SELECT state,attempt,next_eligible_at,occurred_at "
            "FROM provider_recovery_events"
        ).fetchall()
        store.close()


def test_concurrent_enqueue_enrolls_one_scope_before_either_job_is_visible() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        SQLiteProviderRecoveryStore.open(path).close()
        first = SQLiteProviderRecoveryStore.open(path)
        second = SQLiteProviderRecoveryStore.open(path)
        barrier = threading.Barrier(2)
        failures: list[BaseException] = []

        def enqueue(store: SQLiteProviderRecoveryStore, member: str) -> None:
            try:
                barrier.wait()
                store.enqueue_jobs((_job(member),), enqueued_at=0)
            except BaseException as error:
                failures.append(error)

        workers = (
            threading.Thread(target=enqueue, args=(first, "first")),
            threading.Thread(target=enqueue, args=(second, "second")),
        )
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

        assert [] == failures
        assert [("google", "google_books", "books")] == first._connection.execute(
            "SELECT connection,adapter,scope FROM provider_recovery_members"
        ).fetchall()
        assert [("waiting", 1, 7_200)] == first._connection.execute(
            "SELECT state,attempt,next_eligible_at FROM provider_recovery_health"
        ).fetchall()
        assert [("first",), ("second",)] == first._connection.execute(
            "SELECT member_id FROM provider_recovery_jobs ORDER BY member_id"
        ).fetchall()
        first.close()
        second.close()


def test_drain_retains_a_failing_row_and_delivers_a_younger_row() -> None:
    class Repository:
        def __init__(self) -> None:
            self.pages = 0
            self.rows = [
                (
                    f"bad-{index:03d}",
                    "primary",
                    "books",
                    "one",
                    None,
                    "report-1",
                    None,
                    None,
                    "report_only",
                    100 + index,
                )
                for index in range(100)
            ] + [
                (
                    "good",
                    "primary",
                    "books",
                    "two",
                    None,
                    "report-2",
                    None,
                    None,
                    "report_only",
                    200,
                ),
            ]

        def pending_provider_recovery_outbox(self, *, limit: int, after=None):
            assert limit == 100
            self.pages += 1
            return tuple(
                sorted(
                    (
                        row
                        for row in self.rows
                        if after is None or (row[9], row[0]) > after
                    ),
                    key=lambda row: (row[9], row[0]),
                )[:limit]
            )

        def close(self) -> None:
            return None

    repository = Repository()
    activation = ProviderRecoveryActivation(
        configuration=cast(object, SimpleNamespace()),
        repository_factory=lambda: cast(ProviderRecoveryRepository, repository),
        observers=cast(object, lambda *_args: None),
        provider_resolver=cast(object, lambda *_args: None),
        pipeline=lambda: None,
        enqueue=lambda _jobs, _enqueued_at, _outcomes, _holds: 0,
        clock=lambda: 2,
    )

    def deliver(
        _repository: object,
        row: tuple[
            str, str, str, str, str | None, str, str | None, int | None, str, int
        ],
    ) -> None:
        if row[0].startswith("bad"):
            raise ReviewPipelineError("recovery")
        repository.rows.remove(row)

    with patch.object(activation, "_deliver", side_effect=deliver):
        result = activation.drain_outbox(cast(ProviderRecoveryRepository, repository))

    assert ("persistence",) == result
    assert [f"bad-{index:03d}" for index in range(100)] == [
        row[0] for row in repository.rows
    ]
    assert repository.pages >= 2


def test_activation_replay_after_ack_failure_keeps_recovery_state_idempotent() -> None:
    class CommitFailingConnection:
        def __init__(self, connection: sqlite3.Connection) -> None:
            self._connection = connection

        @property
        def in_transaction(self) -> bool:
            return self._connection.in_transaction

        def execute(self, statement: str, parameters: tuple[object, ...] = ()):
            return self._connection.execute(statement, parameters)

        def commit(self) -> None:
            raise sqlite3.OperationalError("injected acknowledgement failure")

        def rollback(self) -> None:
            self._connection.rollback()

    class Repository:
        def __init__(self, delegate, package) -> None:
            self._delegate = delegate
            self._package = package

        def __getattr__(self, name: str):
            return getattr(self._delegate, name)

        def current_review_package(self, *_args):
            return self._package

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "application.sqlite3"
        repository = open_repository(path)
        report = _report()
        repository.publish(report, lambda: True)
        package = (None, report.report_id, None, None, "report_only")
        repository._recovery_outbox.enqueue(
            report.target.connection,
            report.target.library,
            report.target.item,
            package,
            7,
        )
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        activation = ProviderRecoveryActivation(
            configuration=cast(object, SimpleNamespace()),
            repository_factory=lambda: cast(ProviderRecoveryRepository, repository),
            observers=cast(object, lambda *_args: None),
            provider_resolver=cast(object, lambda *_args: None),
            pipeline=lambda: None,
            enqueue=lambda jobs, enqueued_at, outcomes, holds: store.enqueue_jobs(
                jobs, enqueued_at=enqueued_at, outcomes=outcomes, retry_after=holds
            ),
            clock=lambda: 7,
        )
        wrapped = Repository(repository, package)
        pending = repository.pending_provider_recovery_outbox()
        assert 1 == len(pending)
        with (
            patch.object(
                recovery_activation,
                "provider_recovery_jobs",
                return_value=(_job("outbox"),),
            ),
            patch.object(
                repository._recovery_outbox,
                "_connection",
                cast(
                    sqlite3.Connection, CommitFailingConnection(repository._connection)
                ),
            ),
        ):
            assert ("persistence",) == activation.drain_outbox(
                cast(ProviderRecoveryRepository, wrapped)
            )
        before = (
            tuple(store._connection.execute("SELECT * FROM provider_recovery_health")),
            tuple(store._connection.execute("SELECT * FROM provider_recovery_jobs")),
        )
        dispatches: list[str] = []
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, job, __: dispatches.append(job.member_id),
            classify_failure=lambda _: ("transient", None),
        )
        assert "idle" == runner.run_one(now=7, token="before-replay").state
        assert pending == repository.pending_provider_recovery_outbox()
        with patch.object(
            recovery_activation,
            "provider_recovery_jobs",
            return_value=(_job("outbox"),),
        ):
            assert () == activation.drain_outbox(
                cast(ProviderRecoveryRepository, wrapped)
            )
        after = (
            tuple(store._connection.execute("SELECT * FROM provider_recovery_health")),
            tuple(store._connection.execute("SELECT * FROM provider_recovery_jobs")),
        )
        assert before == after
        assert () == repository.pending_provider_recovery_outbox()
        assert "idle" == runner.run_one(now=7, token="after-replay").state
        assert [] == dispatches
        repository.close()
        store.close()


def test_activation_runner_claims_one_canary_then_fans_out_current_members_once() -> (
    None
):
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        calls: list[str] = []
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, member, __: calls.append(member.source_report_id),
            classify_failure=lambda _: ("transient", None),
        )
        runner.enqueue(
            (_job("canary"), _job("sibling-a"), _job("sibling-b")), enqueued_at=0
        )
        result = runner.run_one(now=1, token="owner")
        assert ("recovered", 2) == (result.state, result.fanout)
        assert "idle" == runner.run_one(now=1, token="other").state
        # The second invocation is idle: the first scope was atomically closed.
        assert ["report-canary", "report-sibling-a", "report-sibling-b"] == calls
        assert "recovered" == store.snapshot()[0].state
        store.close()


def test_due_health_without_an_exact_member_fails_closed() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )

        def _must_not_run(*_args: object) -> None:
            raise AssertionError("provider must not run")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=_must_not_run,
            classify_failure=lambda _: ("transient", None),
        )

        assert "exhausted" == runner.run_one(now=1, token="owner").state
        assert "exhausted" == store.snapshot()[0].state
        assert "recovered" not in [
            row[0]
            for row in store._connection.execute(
                "SELECT state FROM provider_recovery_events WHERE job_attempt IS NULL"
            )
        ]
        store.close()


def test_interrupted_fanout_does_not_repeat_the_completed_canary() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        calls: list[str] = []

        def retry(_, member, __):
            calls.append(member.member_id)
            if member.member_id == "sibling-a":
                raise KeyboardInterrupt()

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("transient", None),
        )
        runner.enqueue(
            (_job("canary"), _job("sibling-a"), _job("sibling-b")), enqueued_at=0
        )
        with pytest.raises(KeyboardInterrupt):
            runner.run_one(now=1, token="owner")
        # The canary job is durably complete while the provider owner lease
        # remains in fanout state. A new claimant waits for that lease to
        # expire, then continues without recontacting the canary.
        resumed: list[str] = []
        next_runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, member, __: resumed.append(member.member_id),
            classify_failure=lambda _: ("transient", None),
        )
        assert "idle" == next_runner.run_one(now=62, token="next").state
        assert "recovered" == next_runner.run_one(now=302, token="next-later").state
        assert ["sibling-a", "sibling-b"] == resumed
        assert ["canary", "sibling-a"] == calls
        store.close()


def test_activation_runner_failure_has_zero_fanout_and_schedules_backoff() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        calls: list[str] = []

        def retry(_, member, __):
            calls.append(member.source_report_id)
            raise RuntimeError("unavailable")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("transient", None),
        )
        runner.enqueue((_job("canary"), _job("sibling")), enqueued_at=0)
        assert "waiting" == runner.run_one(now=1, token="owner").state
        assert ["report-canary"] == calls
        current = store.snapshot()[0]
        assert ("waiting", 2, 14_401) == (
            current.state,
            current.attempt,
            current.next_eligible_at,
        )
        store.close()


def test_burst_throttle_defers_canary_without_spending_health_or_job_attempt() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="burst_throttled",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )

        def retry(*_args):
            raise RuntimeError("burst throttled")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("burst_throttled", 100),
        )
        runner.enqueue((_job("canary"), _job("sibling")), enqueued_at=0)
        assert "waiting" == runner.run_one(now=1, token="owner").state
        current = store.snapshot()[0]
        assert ("waiting", 0, 101) == (
            current.state,
            current.attempt,
            current.next_eligible_at,
        )
        jobs = store._connection.execute(
            "SELECT state,attempt FROM provider_recovery_jobs ORDER BY member_id"
        ).fetchall()
        assert [("queued", 0), ("queued", 0)] == jobs
        store.close()


def test_target_hold_canary_restores_exact_health_job_and_event_snapshot() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        store.enqueue_jobs((_job("canary"),), enqueued_at=0)
        before = (
            tuple(store._connection.execute("SELECT * FROM provider_recovery_health")),
            tuple(store._connection.execute("SELECT * FROM provider_recovery_jobs")),
            tuple(store._connection.execute("SELECT * FROM provider_recovery_events")),
        )
        samples = 0

        def blocked_targets() -> frozenset[str]:
            nonlocal samples
            samples += 1
            return frozenset() if samples == 1 else frozenset(("primary",))

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda *_: (_ for _ in ()).throw(RuntimeError("target held")),
            classify_failure=lambda _: ("target_held", None),
            blocked_targets=blocked_targets,
        )
        run = runner.run_one(now=1, token="owner")
        # A hold that settled nothing reports so, and stays silent (#1494).
        assert ("target_held", 0, False) == (run.state, run.fanout, run.settled)
        after = (
            tuple(store._connection.execute("SELECT * FROM provider_recovery_health")),
            tuple(store._connection.execute("SELECT * FROM provider_recovery_jobs")),
            tuple(store._connection.execute("SELECT * FROM provider_recovery_events")),
        )
        assert before == after
        assert 1 == samples
        assert (
            store._connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='provider_recovery_events_no_delete'"
            ).fetchone()
            is not None
        )
        store.close()


def test_target_hold_fanout_restores_exact_health_job_and_event_snapshot() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        store.enqueue_jobs((_job("canary"), _job("sibling")), enqueued_at=0)
        claimed = store.claim_one(generation=1, now=1, token="owner")
        assert claimed is not None
        canary = store.claim_job(recovery=claimed, token="owner", now=1)
        assert canary is not None
        store.authorize_fanout(job=canary, token="owner", recovery=claimed, now=1)
        store._connection.execute(
            "UPDATE provider_recovery_health SET claim_token='expired',claim_expires_at=1"
        )
        before = (
            tuple(store._connection.execute("SELECT * FROM provider_recovery_health")),
            tuple(store._connection.execute("SELECT * FROM provider_recovery_jobs")),
            tuple(store._connection.execute("SELECT * FROM provider_recovery_events")),
        )
        samples = 0

        def blocked_targets() -> frozenset[str]:
            nonlocal samples
            samples += 1
            return frozenset() if samples == 1 else frozenset(("primary",))

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda *_: (_ for _ in ()).throw(RuntimeError("target held")),
            classify_failure=lambda _: ("target_held", None),
            blocked_targets=blocked_targets,
        )
        run = runner.run_one(now=2, token="owner")
        assert ("target_held", 0, False) == (run.state, run.fanout, run.settled)
        after = (
            tuple(store._connection.execute("SELECT * FROM provider_recovery_health")),
            tuple(store._connection.execute("SELECT * FROM provider_recovery_jobs")),
            tuple(store._connection.execute("SELECT * FROM provider_recovery_events")),
        )
        assert before == after
        assert 1 == samples
        store.close()


def _held_after(failures: tuple[str, ...], *, fanout: bool) -> RecoveryRun:
    """Run one recovery whose members fail as `failures` name, in order, the
    last being a target hold; with `fanout`, the canary succeeds first."""
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        names = ("canary",) * fanout + tuple(
            f"member-{i}" for i in range(len(failures))
        )
        store.enqueue_jobs(tuple(_job(name) for name in names), enqueued_at=0)
        outcomes = iter(failures)
        calls = 0

        def retry(*_: object) -> None:
            nonlocal calls
            calls += 1
            if fanout and calls == 1:
                return None
            raise RuntimeError("synthetic failure")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: (next(outcomes), None),
        )
        try:
            return runner.run_one(now=1, token="owner")
        finally:
            store.close()


@pytest.mark.parametrize(
    ("failures", "fanout"),
    (
        pytest.param(("stale", "target_held"), False, id="canary-stale-then-held"),
        pytest.param(("stale", "target_held"), True, id="fanout-stale-then-held"),
        pytest.param(("terminal", "target_held"), True, id="fanout-failed-then-held"),
        pytest.param(("target_held",), True, id="canary-completed-then-held"),
    ),
)
def test_a_hold_after_settled_members_reports_them(
    failures: tuple[str, ...], fanout: bool
) -> None:
    """Members settled before a target hold change the waiting count, so the
    run says it settled them though no fanout member succeeded (#1494)."""
    run = _held_after(failures, fanout=fanout)
    assert ("target_held", 0, True) == (run.state, run.fanout, run.settled)


def test_non_target_outcomes_append_checking_before_the_terminal_event() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        store.enqueue_jobs((_job("canary"),), enqueued_at=0)
        success = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda *_: None,
            classify_failure=lambda _: ("transient", None),
        )
        assert "recovered" == success.run_one(now=1, token="success").state
        states = [
            row[0]
            for row in store._connection.execute(
                "SELECT state FROM provider_recovery_events WHERE job_attempt IS NULL ORDER BY sequence"
            )
        ]
        assert ["waiting", "checking", "fanout", "recovered"] == states
        store.close()

    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        store.enqueue_jobs((_job("canary"),), enqueued_at=0)
        failure = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda *_: (_ for _ in ()).throw(RuntimeError("transient")),
            classify_failure=lambda _: ("transient", None),
        )
        assert "waiting" == failure.run_one(now=1, token="failure").state
        states = [
            row[0]
            for row in store._connection.execute(
                "SELECT state FROM provider_recovery_events WHERE job_attempt IS NULL ORDER BY sequence"
            )
        ]
        assert ["waiting", "checking", "waiting"] == states
        store.close()


def test_blocked_target_emits_nothing_then_recovers_on_a_later_tick() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        store.enqueue_jobs((_job("canary"),), enqueued_at=0)
        blocked = frozenset(("primary",))
        calls: list[str] = []
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, job, __: calls.append(job.member_id),
            classify_failure=lambda _: ("transient", None),
            blocked_targets=lambda: blocked,
        )
        before = (
            tuple(store._connection.execute("SELECT * FROM provider_recovery_health")),
            tuple(store._connection.execute("SELECT * FROM provider_recovery_jobs")),
            tuple(store._connection.execute("SELECT * FROM provider_recovery_events")),
        )
        assert "idle" == runner.run_one(now=1, token="blocked").state
        after = (
            tuple(store._connection.execute("SELECT * FROM provider_recovery_health")),
            tuple(store._connection.execute("SELECT * FROM provider_recovery_jobs")),
            tuple(store._connection.execute("SELECT * FROM provider_recovery_events")),
        )
        assert before == after
        assert [] == calls
        blocked = frozenset()
        assert "recovered" == runner.run_one(now=2, token="recovered").state
        assert ["canary"] == calls
        store.close()


def test_empty_scope_ignores_an_unrelated_held_unstamped_job() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="library-a",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="library-b",
                generation=1,
                failure="transient",
                now=0,
                retry_after=100,
            ),
            occurred_at=0,
        )
        held = replace(
            _job("held"),
            scope="library-b",
            library="library-b",
            target_connection="held-target",
        )
        store.enqueue_jobs((held,), enqueued_at=0)
        blocked = frozenset(("held-target",))
        calls: list[str] = []
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, member, __: calls.append(member.member_id),
            classify_failure=lambda _: ("transient", None),
            blocked_targets=lambda: blocked,
        )
        assert "exhausted" == runner.run_one(now=1, token="empty-owner").state
        assert "idle" == runner.run_one(now=2, token="finite").state
        assert [
            ("library-a", "exhausted", None),
            ("library-b", "waiting", 100),
        ] == store._connection.execute(
            "SELECT scope,state,next_eligible_at FROM provider_recovery_health ORDER BY scope"
        ).fetchall()
        assert [("held", "queued", None)] == store._connection.execute(
            "SELECT member_id,state,cohort_epoch FROM provider_recovery_jobs"
        ).fetchall()
        assert [] == calls
        assert "idle" == runner.run_one(now=100, token="still-held").state
        blocked = frozenset()
        assert "recovered" == runner.run_one(now=100, token="future").state
        assert ["held"] == calls
        store.close()


def test_blocked_active_member_releases_mixed_scope_then_retries_spent_member() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        blocked = _job("blocked")
        exhausted = replace(_job("open"), target_connection="secondary", attempt=5)
        store.enqueue_jobs((blocked, exhausted), enqueued_at=0)
        held = frozenset(("primary",))
        calls: list[str] = []
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, job, __: calls.append(job.member_id),
            classify_failure=lambda _: ("transient", None),
            blocked_targets=lambda: held,
        )
        assert "idle" == runner.run_one(now=1, token="mixed").state
        assert ("waiting", 1, 1) == (
            store.snapshot()[0].state,
            store.snapshot()[0].attempt,
            store.snapshot()[0].next_eligible_at,
        )
        assert [
            ("blocked", "queued", 0),
            ("open", "failed", 5),
        ] == store._connection.execute(
            "SELECT member_id,state,attempt FROM provider_recovery_jobs ORDER BY member_id"
        ).fetchall()
        assert ["waiting"] == [
            row[0]
            for row in store._connection.execute(
                "SELECT state FROM provider_recovery_events WHERE job_attempt IS NULL ORDER BY sequence"
            )
        ]
        held = frozenset()
        # The source answered, so the spent member gets one try at once (#2206).
        assert "waiting" == runner.run_one(now=2, token="released").state
        assert ["blocked"] == calls
        assert ["waiting", "checking", "fanout", "waiting"] == [
            row[0]
            for row in store._connection.execute(
                "SELECT state FROM provider_recovery_events WHERE job_attempt IS NULL ORDER BY sequence"
            )
        ]
        assert [
            ("blocked", "complete", 1),
            ("open", "queued", 4),
        ] == store._connection.execute(
            "SELECT member_id,state,attempt FROM provider_recovery_jobs ORDER BY member_id"
        ).fetchall()
        assert ("waiting", 0, 2) == (
            store.snapshot()[0].state,
            store.snapshot()[0].attempt,
            store.snapshot()[0].next_eligible_at,
        )
        assert "recovered" == runner.run_one(now=2, token="one-more").state
        assert ["blocked", "open"] == calls
        store.close()


def test_attempt_five_job_is_never_persisted_as_attempt_six() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        store.enqueue_jobs((replace(_job("canary"), attempt=5),), enqueued_at=0)

        def _must_not_dispatch(*_: object) -> None:
            raise AssertionError("exhausted member must not dispatch")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=_must_not_dispatch,
            classify_failure=lambda _: ("transient", None),
        )
        assert "exhausted" == runner.run_one(now=1, token="owner").state
        assert [("failed", 5)] == store._connection.execute(
            "SELECT state,attempt FROM provider_recovery_jobs"
        ).fetchall()
        assert "exhausted" == store.snapshot()[0].state
        assert "idle" == runner.run_one(now=302, token="later").state
        assert ["waiting", "checking", "exhausted"] == [
            row[0]
            for row in store._connection.execute(
                "SELECT state FROM provider_recovery_events WHERE job_attempt IS NULL ORDER BY sequence"
            )
        ]
        store.close()


def test_mixed_cohort_terminalizes_max_attempt_member_before_freeze() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        store = _due_store(path, "library-a", "library-b")
        eligible = replace(
            _job("eligible"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        exhausted = replace(
            _job("exhausted"),
            scope="library-b",
            library="library-b",
            attempt=5,
        )
        store.enqueue_jobs((eligible, exhausted), enqueued_at=0)
        calls: list[str] = []
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, member, __: calls.append(member.member_id),
            classify_failure=lambda _: ("transient", None),
        )
        assert "recovered" == runner.run_one(now=1, token="eligible-owner").state
        assert ["eligible"] == calls
        assert [
            ("eligible", "complete", 1, 1),
            ("exhausted", "failed", 5, None),
        ] == store._connection.execute(
            "SELECT member_id,state,attempt,cohort_epoch FROM provider_recovery_jobs "
            "ORDER BY member_id"
        ).fetchall()
        store.close()

        store = SQLiteProviderRecoveryStore.open(path)
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, member, __: calls.append(member.member_id),
            classify_failure=lambda _: ("transient", None),
        )
        assert "exhausted" == runner.run_one(now=2, token="empty-exhausted").state
        assert "idle" == runner.run_one(now=303, token="finite").state
        assert ["eligible"] == calls
        assert [
            ("library-a", "recovered"),
            ("library-b", "exhausted"),
        ] == store._connection.execute(
            "SELECT scope,state FROM provider_recovery_health ORDER BY scope"
        ).fetchall()
        store.close()


def test_expired_attempt_five_checking_canary_terminates_after_restart() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        store = _due_store(path)
        store.enqueue_jobs((replace(_job("crashed"), attempt=4),), enqueued_at=0)
        claimed = store.claim_one(
            generation=1, now=1, token="crashed-owner", lease_seconds=1
        )
        assert claimed is not None
        running = store.claim_job(
            recovery=claimed,
            token="crashed-owner",
            now=1,
            lease_seconds=1,
        )
        assert running is not None
        assert [("running", 5, "crashed-owner", 2)] == store._connection.execute(
            "SELECT state,attempt,claim_token,claim_expires_at FROM provider_recovery_jobs"
        ).fetchall()
        assert store.claim_one(generation=1, now=1, token="live-lease") is None
        assert [("running", 5, "crashed-owner", 2)] == store._connection.execute(
            "SELECT state,attempt,claim_token,claim_expires_at FROM provider_recovery_jobs"
        ).fetchall()
        store.close()

        store = SQLiteProviderRecoveryStore.open(path)
        calls: list[str] = []
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, member, __: calls.append(member.member_id),
            classify_failure=lambda _: ("transient", None),
        )
        # Lost leases spent the member without a failed check, so its source
        # is not known to be failing and it is given up (#2206).
        assert "exhausted" == runner.run_one(now=2, token="reclaimed").state
        assert [] == calls
        assert [("failed", 5, None, None)] == store._connection.execute(
            "SELECT state,attempt,claim_token,claim_expires_at FROM provider_recovery_jobs"
        ).fetchall()
        assert ("exhausted", 1) == (
            store.snapshot()[0].state,
            store.snapshot()[0].attempt,
        )
        assert "idle" == runner.run_one(now=303, token="finite").state
        # A later enrolment reopens the scope at once; once its lookup has
        # answered, the spent member gets one more try.
        store.enqueue_jobs((_job("later"),), enqueued_at=304)
        assert "waiting" == runner.run_one(now=304, token="later-cohort").state
        assert ["later"] == calls
        assert "recovered" == runner.run_one(now=304, token="one-more").state
        assert ["later", "crashed"] == calls
        store.close()


def test_expired_attempt_five_fanout_member_does_not_strand_sibling() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        store = _due_store(path)
        canary = replace(
            _job("canary"),
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        crashed = replace(
            _job("crashed"),
            attempt=4,
            dispatch_reason="zero_provider_evidence",
            dispatch_rank=1,
        )
        sibling = replace(
            _job("sibling"),
            dispatch_reason="settleable_disagreement",
            dispatch_rank=2,
        )
        store.enqueue_jobs((canary, crashed, sibling), enqueued_at=0)
        claimed = store.claim_one(
            generation=1, now=1, token="crashed-owner", lease_seconds=1
        )
        assert claimed is not None
        first = store.claim_job(recovery=claimed, token="crashed-owner", now=1)
        assert first is not None
        fanout = store.authorize_fanout(
            job=first, token="crashed-owner", recovery=claimed, now=1
        )
        running = store.claim_job(
            recovery=fanout,
            token="crashed-owner",
            now=1,
            lease_seconds=1,
        )
        assert running is not None
        assert "crashed" == running.member_id
        assert store.resume_fanout(generation=1, now=1, token="live-lease") is None
        assert [("crashed", "running", 5, "crashed-owner", 2)] == (
            store._connection.execute(
                "SELECT member_id,state,attempt,claim_token,claim_expires_at "
                "FROM provider_recovery_jobs WHERE member_id='crashed'"
            ).fetchall()
        )
        store.close()

        store = SQLiteProviderRecoveryStore.open(path)
        calls: list[str] = []
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, member, __: calls.append(member.member_id),
            classify_failure=lambda _: ("transient", None),
        )
        # The member spent its fifth attempt in the cohort in which the source
        # answered, so it is given up (#2206): held below its fifth attempt.
        assert "exhausted" == runner.run_one(now=2, token="reclaimed").state
        assert ["sibling"] == calls
        assert [
            ("canary", "complete", 1),
            ("crashed", "failed", 4),
            ("sibling", "complete", 1),
        ] == store._connection.execute(
            "SELECT member_id,state,attempt FROM provider_recovery_jobs ORDER BY member_id"
        ).fetchall()
        assert ("exhausted", 1, None) == (
            store.snapshot()[0].state,
            store.snapshot()[0].attempt,
            store.snapshot()[0].next_eligible_at,
        )
        assert "idle" == runner.run_one(now=303, token="finite").state
        store.close()


def test_held_attempt_five_job_exhausts_before_blocked_selection() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        store = _due_store(path)
        exhausted = replace(
            _job("exhausted"), target_connection="held-target", attempt=5
        )
        store.enqueue_jobs((exhausted,), enqueued_at=0)
        blocked = frozenset(("held-target",))
        calls: list[str] = []
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, member, __: calls.append(member.member_id),
            classify_failure=lambda _: ("transient", None),
            blocked_targets=lambda: blocked,
        )
        assert "exhausted" == runner.run_one(now=1, token="owner").state
        assert [] == calls
        assert [("failed", 5, None)] == store._connection.execute(
            "SELECT state,attempt,cohort_epoch FROM provider_recovery_jobs"
        ).fetchall()
        store.close()

        store = SQLiteProviderRecoveryStore.open(path)
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, member, __: calls.append(member.member_id),
            classify_failure=lambda _: ("transient", None),
            blocked_targets=lambda: blocked,
        )
        assert "idle" == runner.run_one(now=302, token="stable").state
        blocked = frozenset()
        store.enqueue_jobs((_job("later"),), enqueued_at=303)
        # Once the later lookup has answered, the spent member gets one more try.
        assert "waiting" == runner.run_one(now=303, token="later-cohort").state
        assert ["later"] == calls
        assert "recovered" == runner.run_one(now=303, token="one-more").state
        assert ["later", "exhausted"] == calls
        store.close()


def test_reclaimed_blocked_running_member_survives_terminal_sibling() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        store = _due_store(path)
        blocked_member = replace(
            _job("blocked"),
            target_connection="held-target",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        terminal = replace(
            _job("terminal"),
            dispatch_reason="zero_provider_evidence",
            dispatch_rank=1,
        )
        store.enqueue_jobs((blocked_member, terminal), enqueued_at=0)
        claimed = store.claim_one(
            generation=1, now=1, token="crashed-owner", lease_seconds=1
        )
        assert claimed is not None
        running = store.claim_job(
            recovery=claimed,
            token="crashed-owner",
            now=1,
            lease_seconds=1,
        )
        assert running is not None
        assert "blocked" == running.member_id
        store.close()

        held = frozenset(("held-target",))
        store = SQLiteProviderRecoveryStore.open(path)
        calls: list[str] = []

        def retry(_, member, __):
            calls.append(member.member_id)
            if member.member_id == "terminal":
                raise RuntimeError("terminal")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("terminal", None),
            blocked_targets=lambda: held,
        )
        assert "waiting" == runner.run_one(now=2, token="reclaimed").state
        assert ["terminal"] == calls
        assert [("blocked", "queued", 1, None, None)] == store._connection.execute(
            "SELECT member_id,state,attempt,cohort_epoch,claim_expires_at "
            "FROM provider_recovery_jobs WHERE member_id='blocked'"
        ).fetchall()
        assert [("waiting", 2)] == store._connection.execute(
            "SELECT state,next_eligible_at FROM provider_recovery_health"
        ).fetchall()
        store.close()

        store = SQLiteProviderRecoveryStore.open(path)
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("terminal", None),
            blocked_targets=lambda: held,
        )
        assert "idle" == runner.run_one(now=3, token="still-held").state
        held = frozenset()
        assert "exhausted" == runner.run_one(now=3, token="released").state
        assert ["terminal", "blocked"] == calls
        assert [("blocked", "complete", 2)] == store._connection.execute(
            "SELECT member_id,state,attempt FROM provider_recovery_jobs "
            "WHERE member_id='blocked'"
        ).fetchall()
        assert "idle" == runner.run_one(now=304, token="finite").state
        store.close()


def test_later_exact_quota_scope_stays_out_of_current_provider_failure() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="library-a",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="library-b",
                generation=1,
                failure="quota_exhausted",
                now=0,
                retry_after=1000,
            ),
            occurred_at=0,
        )
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        deferred = replace(_job("deferred"), scope="library-b", library="library-b")
        store.enqueue_jobs((first, deferred), enqueued_at=0)
        calls: list[str] = []
        interrupted = False

        def retry(_, member, __):
            nonlocal interrupted
            calls.append(member.member_id)
            if not interrupted:
                interrupted = True
                assert [("deferred", None)] == store._connection.execute(
                    "SELECT member_id,cohort_epoch FROM provider_recovery_jobs "
                    "WHERE member_id='deferred'"
                ).fetchall()
                raise RuntimeError("rate limited")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("rate_limited", 19),
        )
        assert "waiting" == runner.run_one(now=1, token="owner").state
        assert [
            ("library-a", "waiting", 20),
            ("library-b", "waiting", 1000),
        ] == store._connection.execute(
            "SELECT scope,state,next_eligible_at FROM provider_recovery_health ORDER BY scope"
        ).fetchall()
        assert [("deferred", "queued", 0, None)] == store._connection.execute(
            "SELECT member_id,state,attempt,cohort_epoch FROM provider_recovery_jobs "
            "WHERE member_id='deferred'"
        ).fetchall()
        assert "recovered" == runner.run_one(now=20, token="current-scope").state
        assert ["first", "first"] == calls
        assert "idle" == runner.run_one(now=999, token="too-soon").state
        assert ["first", "first"] == calls
        assert "recovered" == runner.run_one(now=1000, token="exact-deadline").state
        assert ["first", "first", "deferred"] == calls
        store.close()


def test_restart_stale_cleanup_preserves_failed_canary_exhaustion() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        store = _due_store(path)
        canary = replace(
            _job("canary"),
            attempt=4,
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        stale = replace(
            _job("stale"),
            dispatch_reason="zero_provider_evidence",
            dispatch_rank=1,
        )
        store.enqueue_jobs((canary, stale), enqueued_at=0)
        claimed = store.claim_one(
            generation=1, now=1, token="crashed-owner", lease_seconds=1
        )
        assert claimed is not None
        running = store.claim_job(
            recovery=claimed,
            token="crashed-owner",
            now=1,
            lease_seconds=1,
        )
        assert running is not None
        assert "canary" == running.member_id
        store.close()

        store = SQLiteProviderRecoveryStore.open(path)
        calls: list[str] = []

        def retry(_, member, __):
            calls.append(member.member_id)
            raise RuntimeError("stale")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("stale", None),
        )
        # A stale chain is no provider answer; below the last backoff step
        # the spent canary stays given up (#2206).
        assert "exhausted" == runner.run_one(now=2, token="reclaimed").state
        assert ["stale"] == calls
        assert [
            ("canary", "failed", 5),
            ("stale", "stale", 1),
        ] == store._connection.execute(
            "SELECT member_id,state,attempt FROM provider_recovery_jobs ORDER BY member_id"
        ).fetchall()
        assert "exhausted" == store.snapshot()[0].state
        assert (
            "exhausted"
            == store._connection.execute(
                "SELECT state FROM provider_recovery_events WHERE job_attempt IS NULL ORDER BY sequence DESC LIMIT 1"
            ).fetchone()[0]
        )
        store.enqueue_jobs((_job("later"),), enqueued_at=3)

        def later_retry(_, member, __):
            calls.append(member.member_id)

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=later_retry,
            classify_failure=lambda _: ("transient", None),
        )
        # Once the later lookup has answered, the spent canary gets one more try.
        assert "waiting" == runner.run_one(now=3, token="later-package").state
        assert ["stale", "later"] == calls
        assert "recovered" == runner.run_one(now=3, token="one-more").state
        assert ["stale", "later", "canary"] == calls
        store.close()


def test_a_stale_check_at_the_last_backoff_step_rearms_spent_members(
    tmp_path: Path,
) -> None:
    store = _due_store(tmp_path / "recovery.sqlite", attempt=5)
    store.enqueue_jobs((replace(_job("a"), attempt=5), _job("b")), enqueued_at=0)
    calls: list[str] = []

    def retry(_, job: ProviderRecoveryJob, __) -> None:
        calls.append(job.member_id)
        raise RuntimeError("stale")

    runner = ScopedProviderRecoveryRunner(
        store=store,
        generation=1,
        retry=retry,
        classify_failure=lambda _: ("stale", None),
    )
    # b's lookup went stale, so no provider answered; the source is still
    # failing and the spent member waits a day with five new tries (#2206).
    assert "waiting" == runner.run_one(now=1, token="stale").state
    assert ["b"] == calls
    assert [("a", "queued", 0), ("b", "stale", 1)] == store._connection.execute(
        "SELECT member_id,state,attempt FROM provider_recovery_jobs ORDER BY member_id"
    ).fetchall()
    assert ("waiting", 5, 86_401) == (
        store.snapshot()[0].state,
        store.snapshot()[0].attempt,
        store.snapshot()[0].next_eligible_at,
    )
    store.close()


def test_a_lost_lease_at_the_last_backoff_step_rearms_the_spent_member(
    tmp_path: Path,
) -> None:
    path = tmp_path / "recovery.sqlite"
    store = _due_store(path, attempt=5)
    store.enqueue_jobs((replace(_job("crashed"), attempt=4),), enqueued_at=0)
    claimed = store.claim_one(generation=1, now=1, token="crashed", lease_seconds=1)
    assert claimed is not None
    running = store.claim_job(recovery=claimed, token="crashed", now=1, lease_seconds=1)
    assert running is not None
    store.close()

    store = SQLiteProviderRecoveryStore.open(path)
    calls: list[str] = []
    runner = ScopedProviderRecoveryRunner(
        store=store,
        generation=1,
        retry=lambda _, job, __: calls.append(job.member_id),
        classify_failure=lambda _: ("transient", None),
    )
    # The reclaimed check finds no member left and the source is at its last
    # backoff step, so the spent member waits a day with five new tries.
    assert "waiting" == runner.run_one(now=2, token="reclaimed").state
    assert [] == calls
    assert [("queued", 0)] == store._connection.execute(
        "SELECT state,attempt FROM provider_recovery_jobs"
    ).fetchall()
    assert ("waiting", 5, 86_402) == (
        store.snapshot()[0].state,
        store.snapshot()[0].attempt,
        store.snapshot()[0].next_eligible_at,
    )
    store.close()


def test_a_terminal_answer_below_the_last_backoff_step_ends_the_scope(
    tmp_path: Path,
) -> None:
    store = _due_store(tmp_path / "recovery.sqlite", attempt=4)
    store.enqueue_jobs((replace(_job("a"), attempt=4),), enqueued_at=0)
    calls: list[str] = []

    def retry(_, job: ProviderRecoveryJob, __) -> None:
        calls.append(job.member_id)
        if job.member_id == "a":
            raise RuntimeError("not found")

    runner = ScopedProviderRecoveryRunner(
        store=store,
        generation=1,
        retry=retry,
        classify_failure=lambda _: ("terminal", None),
    )
    assert "exhausted" == runner.run_one(now=1, token="fifth").state
    # Given up for good: held below the fifth attempt its event records.
    assert [("failed", 4)] == store._connection.execute(
        "SELECT state,attempt FROM provider_recovery_jobs"
    ).fetchall()
    assert [("terminal_failure", 5)] == store._connection.execute(
        "SELECT outcome,job_attempt FROM provider_recovery_events "
        "WHERE job_attempt IS NOT NULL"
    ).fetchall()
    assert ("exhausted", 4) == (
        store.snapshot()[0].state,
        store.snapshot()[0].attempt,
    )
    # A later lookup the source answers gives it no further try.
    store.enqueue_jobs((_job("b"),), enqueued_at=2)
    assert "exhausted" == runner.run_one(now=2, token="later").state
    assert ["a", "b"] == calls
    assert "idle" == runner.run_one(now=3, token="after").state
    assert [("a", "failed", 4), ("b", "complete", 1)] == store._connection.execute(
        "SELECT member_id,state,attempt FROM provider_recovery_jobs ORDER BY member_id"
    ).fetchall()
    store.close()


@pytest.mark.parametrize("members", (("a",), ("a", "b", "c")), ids=("one", "three"))
def test_a_long_outage_is_checked_once_a_day_and_never_exhausted(
    tmp_path: Path, members: tuple[str, ...]
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    store.record(
        ProviderRecovery.failed(
            connection="google",
            adapter="google_books",
            scope="books",
            generation=1,
            failure="transient",
            now=0,
        ),
        occurred_at=0,
    )
    store.enqueue_jobs(tuple(_job(member) for member in members), enqueued_at=0)
    calls: list[str] = []

    def retry(_, job: ProviderRecoveryJob, __) -> None:
        calls.append(job.member_id)
        raise RuntimeError("provider down")

    runner = ScopedProviderRecoveryRunner(
        store=store,
        generation=1,
        retry=retry,
        classify_failure=lambda _: ("transient", None),
    )
    checks: list[int] = []
    while not checks or checks[-1] < 30 * 86_400:
        due = store.snapshot()[0].next_eligible_at
        assert due is not None
        assert "waiting" == runner.run_one(now=due, token=f"check-{due}").state
        # The cycle keeps running between checks without a provider call.
        assert "idle" == runner.run_one(now=due + 1, token=f"idle-{due}").state
        assert [("waiting", True)] == [
            (row["state"], cast(int, row["deferred"]) >= 1)
            for row in store.throttling_snapshot()
        ]
        checks.append(due)
    # 2, 4, 8 and 16 hours, then a check every 24 hours (#2206).
    assert [7_200, 21_600, 50_400, 108_000, 194_400] == checks[:5]
    assert {86_400} == {
        later - earlier for earlier, later in zip(checks[4:-1], checks[5:], strict=True)
    }
    # One call per check; each member spends five attempts, then the next.
    assert [members[index // 5 % len(members)] for index in range(len(checks))] == (
        calls
    )
    assert (
        []
        == store._connection.execute(
            "SELECT 1 FROM provider_recovery_events WHERE state='exhausted'"
        ).fetchall()
    )
    store.close()


def test_a_member_that_keeps_failing_while_its_source_answers_is_given_up(
    tmp_path: Path,
) -> None:
    store = _due_store(tmp_path / "recovery.sqlite")
    store.enqueue_jobs((replace(_job("a"), attempt=4), _job("b")), enqueued_at=0)
    calls: list[str] = []

    def retry(_, job: ProviderRecoveryJob, __) -> None:
        calls.append(job.member_id)
        if job.member_id == "a":
            raise RuntimeError("this lookup keeps failing")

    runner = ScopedProviderRecoveryRunner(
        store=store,
        generation=1,
        retry=retry,
        classify_failure=lambda _: ("transient", None),
    )
    assert "waiting" == runner.run_one(now=1, token="spent").state
    assert 14_401 == store.snapshot()[0].next_eligible_at
    # The spent member steps aside and the next one answers, so the spent one
    # gets one more try at once and the recovery attempt restarts (#2206).
    assert "waiting" == runner.run_one(now=14_401, token="answered").state
    assert ["a", "b"] == calls
    assert [("a", "queued", 4), ("b", "complete", 1)] == store._connection.execute(
        "SELECT member_id,state,attempt FROM provider_recovery_jobs ORDER BY member_id"
    ).fetchall()
    assert ("waiting", 0, 14_401) == (
        store.snapshot()[0].state,
        store.snapshot()[0].attempt,
        store.snapshot()[0].next_eligible_at,
    )
    assert "waiting" == runner.run_one(now=14_401, token="one-more").state
    assert ["a", "b", "a"] == calls
    # It failed again while its source answers others: it is given up, and
    # the scope ends with nothing deferred, as before #2206.
    assert "exhausted" == runner.run_one(now=21_601, token="given-up").state
    assert [("a", "failed", 5), ("b", "complete", 1)] == store._connection.execute(
        "SELECT member_id,state,attempt FROM provider_recovery_jobs ORDER BY member_id"
    ).fetchall()
    assert [("exhausted", 0)] == [
        (row["state"], row["deferred"]) for row in store.throttling_snapshot()
    ]
    assert "idle" == runner.run_one(now=200_000, token="nothing").state
    assert ["a", "b", "a"] == calls
    # A new lookup reopens the scope at once.
    store.enqueue_jobs((_job("c"),), enqueued_at=200_001)
    assert "waiting" == runner.run_one(now=200_001, token="new").state
    assert ["a", "b", "a", "c"] == calls
    store.close()


def test_members_set_aside_in_an_outage_get_one_try_once_the_source_answers(
    tmp_path: Path,
) -> None:
    store = _due_store(tmp_path / "recovery.sqlite")
    store.enqueue_jobs((_job("a"), _job("b"), _job("c")), enqueued_at=0)
    calls: list[str] = []
    down = True

    def retry(_, job: ProviderRecoveryJob, __) -> None:
        calls.append(job.member_id)
        if down:
            raise RuntimeError("provider down")

    runner = ScopedProviderRecoveryRunner(
        store=store,
        generation=1,
        retry=retry,
        classify_failure=lambda _: ("transient", None),
    )
    while len(calls) < 10:
        due = store.snapshot()[0].next_eligible_at
        assert due is not None
        assert "waiting" == runner.run_one(now=due, token=f"down-{due}").state
    assert ["a"] * 5 + ["b"] * 5 == calls
    assert 5 == store.snapshot()[0].attempt
    down = False
    due = store.snapshot()[0].next_eligible_at
    assert due is not None
    # c answers; a and b, set aside by the outage, get one try at once.
    assert "waiting" == runner.run_one(now=due, token="answered").state
    assert [("a", "queued", 4), ("b", "queued", 4), ("c", "complete", 1)] == (
        store._connection.execute(
            "SELECT member_id,state,attempt FROM provider_recovery_jobs ORDER BY member_id"
        ).fetchall()
    )
    assert ("waiting", 0, due) == (
        store.snapshot()[0].state,
        store.snapshot()[0].attempt,
        store.snapshot()[0].next_eligible_at,
    )
    assert "recovered" == runner.run_one(now=due, token="one-more").state
    assert ["c", "a", "b"] == calls[10:]
    assert [("a", "complete", 5), ("b", "complete", 5), ("c", "complete", 1)] == (
        store._connection.execute(
            "SELECT member_id,state,attempt FROM provider_recovery_jobs ORDER BY member_id"
        ).fetchall()
    )
    store.close()


def test_a_terminal_answer_stays_failed_and_a_spent_one_is_requeued_once(
    tmp_path: Path,
) -> None:
    # The source failed its last checks, so a spent member is requeued.
    store = _due_store(tmp_path / "recovery.sqlite", attempt=5)
    store.enqueue_jobs((replace(_job("a"), attempt=4),), enqueued_at=0)
    calls: list[int] = []

    def retry(_, job: ProviderRecoveryJob, __) -> None:
        calls.append(job.attempt)
        raise RuntimeError("not found")

    runner = ScopedProviderRecoveryRunner(
        store=store,
        generation=1,
        retry=retry,
        classify_failure=lambda _: ("terminal", None),
    )
    # The answer came on the member's fifth attempt, so it is queued again
    # once; the attempt it records is still the fifth.
    assert "waiting" == runner.run_one(now=1, token="fifth").state
    assert [("queued", 0)] == store._connection.execute(
        "SELECT state,attempt FROM provider_recovery_jobs"
    ).fetchall()
    assert ("waiting", 86_401) == (
        store.snapshot()[0].state,
        store.snapshot()[0].next_eligible_at,
    )
    assert [("terminal_failure", 5)] == store._connection.execute(
        "SELECT outcome,job_attempt FROM provider_recovery_events "
        "WHERE job_attempt IS NOT NULL"
    ).fetchall()
    # The same answer on an earlier attempt stays failed and ends the scope.
    assert "exhausted" == runner.run_one(now=86_401, token="first").state
    assert [5, 1] == calls
    assert [("failed", 1)] == store._connection.execute(
        "SELECT state,attempt FROM provider_recovery_jobs"
    ).fetchall()
    assert "idle" == runner.run_one(now=2 * 86_401, token="later").state
    assert "exhausted" == store.snapshot()[0].state
    store.close()


def test_a_fifth_attempt_that_interrupts_an_answered_fanout_is_given_up(
    tmp_path: Path,
) -> None:
    store = _due_store(tmp_path / "recovery.sqlite", attempt=1)
    store.enqueue_jobs(
        (
            replace(
                _job("a"), dispatch_reason="missing_corroboration", dispatch_rank=0
            ),
            replace(
                _job("b"),
                attempt=4,
                dispatch_reason="zero_provider_evidence",
                dispatch_rank=1,
            ),
            replace(
                _job("c"), dispatch_reason="settleable_disagreement", dispatch_rank=2
            ),
        ),
        enqueued_at=0,
    )
    calls: list[str] = []

    def retry(_, job: ProviderRecoveryJob, __) -> None:
        calls.append(job.member_id)
        if job.member_id == "b":
            raise RuntimeError("timed out")

    runner = ScopedProviderRecoveryRunner(
        store=store,
        generation=1,
        retry=retry,
        classify_failure=lambda _: ("transient", None),
    )
    # The canary answered, then "b" failed on its fifth attempt: the fanout
    # stops as before, and "b" is given up rather than left spent.
    assert "waiting" == runner.run_one(now=1, token="answered").state
    assert ["a", "b"] == calls
    assert [("b", "failed", 4), ("c", "queued", 0)] == store._connection.execute(
        "SELECT member_id,state,attempt FROM provider_recovery_jobs "
        "WHERE member_id<>'a' ORDER BY member_id"
    ).fetchall()
    # Its event records the fifth attempt it used.
    assert [("completed", 1), ("transient", 5)] == store._connection.execute(
        "SELECT outcome,job_attempt FROM provider_recovery_events "
        "WHERE job_attempt IS NOT NULL ORDER BY sequence"
    ).fetchall()
    due = store.snapshot()[0].next_eligible_at
    assert due is not None
    # "c" answers the next check; "b" gets no further try.
    assert "exhausted" == runner.run_one(now=due, token="next").state
    assert "idle" == runner.run_one(now=due + 86_400, token="later").state
    assert ["a", "b", "c"] == calls
    store.close()


def test_a_terminal_answer_in_an_answered_fanout_stays_failed(
    tmp_path: Path,
) -> None:
    # The source failed one check; an older member is spent and set aside.
    store = _due_store(tmp_path / "recovery.sqlite", attempt=1)
    canary = replace(
        _job("canary"), dispatch_reason="missing_corroboration", dispatch_rank=0
    )
    fifth = replace(
        _job("fifth"),
        attempt=4,
        dispatch_reason="zero_provider_evidence",
        dispatch_rank=1,
    )
    store.enqueue_jobs((canary, fifth, replace(_job("old"), attempt=5)), enqueued_at=0)
    calls: list[str] = []

    def retry(_, job: ProviderRecoveryJob, __) -> None:
        calls.append(job.member_id)
        if job.member_id == "fifth":
            raise RuntimeError("not found")

    runner = ScopedProviderRecoveryRunner(
        store=store,
        generation=1,
        retry=retry,
        classify_failure=lambda _: ("terminal", None),
    )
    # The canary answered; "fifth" drew a non-retryable answer on its fifth
    # attempt in that fanout, so it stays failed, while "old", spent before
    # the source answered, gets one try at once.
    assert "waiting" == runner.run_one(now=1, token="answered").state
    assert ["canary", "fifth"] == calls
    assert [
        ("canary", "complete", 1),
        ("fifth", "failed", 4),
        ("old", "queued", 4),
    ] == store._connection.execute(
        "SELECT member_id,state,attempt FROM provider_recovery_jobs ORDER BY member_id"
    ).fetchall()
    assert ("waiting", 0, 1) == (
        store.snapshot()[0].state,
        store.snapshot()[0].attempt,
        store.snapshot()[0].next_eligible_at,
    )
    # A later check the source answers gives "fifth" no further try.
    assert "exhausted" == runner.run_one(now=2, token="one-more").state
    assert ["canary", "fifth", "old"] == calls
    assert [("fifth", "failed", 4), ("old", "complete", 5)] == (
        store._connection.execute(
            "SELECT member_id,state,attempt FROM provider_recovery_jobs "
            "WHERE member_id<>'canary' ORDER BY member_id"
        ).fetchall()
    )
    assert "idle" == runner.run_one(now=3 * 86_400, token="later").state
    assert ["canary", "fifth", "old"] == calls
    store.close()


@pytest.mark.parametrize(
    ("settled", "health_attempt", "job_attempt", "expected"),
    (
        ("exhausted", 5, 5, ("waiting", 5, 86_500, 0)),
        ("exhausted", 3, 5, ("exhausted", 3, None, None)),
        ("exhausted", 5, 2, ("exhausted", 5, None, None)),
        ("recovered", 0, 5, ("waiting", 0, 100, 4)),
        ("recovered", 0, 2, ("recovered", 0, None, None)),
    ),
    ids=("outage", "given_up", "terminal", "recovered_spent", "recovered_terminal"),
)
def test_a_settled_scope_with_spent_members_is_requeued_by_the_retry_rule(
    tmp_path: Path,
    settled: str,
    health_attempt: int,
    job_attempt: int,
    expected: tuple[str, int, int | None, int | None],
) -> None:
    store = _due_store(tmp_path / "recovery.sqlite")
    store.enqueue_jobs((replace(_job("a"), attempt=job_attempt),), enqueued_at=0)
    # The state an earlier build left (or a fanout interruption that counts
    # only its own cohort): the member failed, the scope settled.
    store._connection.execute("UPDATE provider_recovery_jobs SET state='failed'")
    store._connection.execute(
        "UPDATE provider_recovery_health SET state=?,attempt=?,next_eligible_at=NULL",
        (settled, health_attempt),
    )
    # The recovery cycle's sweep runs before anything is claimed.
    assert store.resume_fanout(generation=1, now=100, token="cycle") is None
    assert expected[:3] == (
        store.snapshot()[0].state,
        store.snapshot()[0].attempt,
        store.snapshot()[0].next_eligible_at,
    )
    assert [
        ("failed", job_attempt) if expected[3] is None else ("queued", expected[3])
    ] == store._connection.execute(
        "SELECT state,attempt FROM provider_recovery_jobs"
    ).fetchall()
    assert (
        [] if expected[3] is None else [(*expected[:3], 100, None)]
    ) == store._connection.execute(
        "SELECT state,attempt,next_eligible_at,occurred_at,outcome "
        "FROM provider_recovery_events WHERE occurred_at=100"
    ).fetchall()
    store.close()


def test_the_sweep_leaves_spent_members_to_a_live_owner_of_their_provider(
    tmp_path: Path,
) -> None:
    store = _due_store(tmp_path / "recovery.sqlite", "library-a")
    # library-b's source failed its last checks in a row.
    store.record(
        ProviderRecovery("google", "google_books", "library-b", 1, "waiting", 5, 1),
        occurred_at=0,
    )
    store.enqueue_jobs(
        (replace(_job("a"), scope="library-a", library="library-a"),),
        enqueued_at=0,
    )
    owner = store.claim_one(generation=1, now=1, token="owner")
    assert owner is not None and "library-a" == owner.scope
    store.enqueue_jobs(
        (replace(_job("b"), scope="library-b", library="library-b", attempt=5),),
        enqueued_at=1,
    )
    assert store.claim_one(generation=1, now=2, token="other") is None
    # Failed as spent, but not requeued while library-a's check is live.
    assert [("b", "failed", 5)] == store._connection.execute(
        "SELECT member_id,state,attempt FROM provider_recovery_jobs WHERE scope='library-b'"
    ).fetchall()
    assert [("library-a", "checking"), ("library-b", "waiting")] == [
        (row.scope, row.state) for row in store.snapshot()
    ]
    store.close()


@pytest.mark.parametrize(
    ("attempt", "failure", "expected", "spent"),
    (
        (
            5,
            "transient",
            ("waiting", 5, 86_402, "transient"),
            ("crashed", "queued", 0),
        ),
        (
            4,
            "transient",
            ("exhausted", 4, None, "transient"),
            ("crashed", "failed", 5),
        ),
        (
            5,
            "authentication",
            ("exhausted", 5, None, "authentication"),
            ("crashed", "failed", 5),
        ),
        (
            5,
            "quota_exhausted",
            ("waiting", 5, 90_002, "quota_exhausted"),
            ("crashed", "queued", 0),
        ),
    ),
    ids=("last_backoff_step", "below", "dormant_failure", "quota_past_a_day"),
)
def test_a_fanout_failure_rearms_a_sibling_scope_only_at_the_last_backoff_step(
    tmp_path: Path,
    attempt: int,
    failure: str,
    expected: tuple[str, int, int | None, str],
    spent: tuple[str, str, int],
) -> None:
    store = _due_store(tmp_path / "recovery.sqlite", "library-a")
    # At attempt 5 library-b's recovery is at its last backoff step.
    store.record(
        ProviderRecovery(
            "google", "google_books", "library-b", 1, "waiting", attempt, 1
        ),
        occurred_at=0,
    )
    canary = replace(
        _job("canary"),
        scope="library-a",
        library="library-a",
        dispatch_reason="missing_corroboration",
        dispatch_rank=0,
    )
    crashed = replace(
        _job("crashed"),
        scope="library-b",
        library="library-b",
        attempt=4,
        dispatch_reason="zero_provider_evidence",
        dispatch_rank=1,
    )
    sibling = replace(
        _job("sibling"),
        scope="library-a",
        library="library-a",
        dispatch_reason="settleable_disagreement",
        dispatch_rank=2,
    )
    store.enqueue_jobs((canary, sibling, crashed), enqueued_at=0)
    claimed = store.claim_one(generation=1, now=1, token="owner", lease_seconds=1)
    assert claimed is not None
    first = store.claim_job(recovery=claimed, token="owner", now=1)
    assert first is not None and "canary" == first.member_id
    fanout = store.authorize_fanout(job=first, token="owner", recovery=claimed, now=1)
    running = store.claim_job(recovery=fanout, token="owner", now=1, lease_seconds=1)
    assert running is not None and "crashed" == running.member_id
    # The crashed member's lease lapses; the resumed fanout fails it as spent.
    resumed = store.resume_fanout(generation=1, now=2, token="resumed")
    assert resumed is not None
    member = store.claim_job(recovery=resumed, token="resumed", now=2)
    assert member is not None and "sibling" == member.member_id
    store.interrupt_fanout(
        job=member,
        token="resumed",
        recovery=resumed,
        now=2,
        failure=failure,
        # A daily quota can reset more than a day away; the sibling waits too.
        retry_after=90_000 if failure == "quota_exhausted" else None,
    )
    # A later recovery cycle's sweep leaves a sibling of a dormant scope to
    # Retry now.
    assert store.resume_fanout(generation=1, now=3, token="cycle") is None
    assert (
        expected
        == store._connection.execute(
            "SELECT state,attempt,next_eligible_at,outcome FROM provider_recovery_events "
            "WHERE scope='library-b' AND job_attempt IS NULL ORDER BY sequence DESC LIMIT 1"
        ).fetchone()
    )
    assert [spent] == store._connection.execute(
        "SELECT member_id,state,attempt FROM provider_recovery_jobs WHERE scope='library-b'"
    ).fetchall()
    store.close()


def test_stale_cleanup_preserves_newer_quota_deadline() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-a", "library-b"
        )
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        failed = replace(
            _job("failed"),
            scope="library-b",
            library="library-b",
            dispatch_reason="zero_provider_evidence",
            dispatch_rank=1,
        )
        second = replace(
            _job("second"),
            scope="library-b",
            library="library-b",
            dispatch_reason="settleable_disagreement",
            dispatch_rank=2,
        )
        store.enqueue_jobs((first, failed, second), enqueued_at=0)
        recovery = store.claim_one(generation=1, now=1, token="owner")
        assert recovery is not None
        stale_first = store.claim_job(recovery=recovery, token="owner", now=1)
        assert stale_first is not None
        store.complete_stale_job(job=stale_first, token="owner", now=1)
        terminal = store.claim_job(recovery=recovery, token="owner", now=1)
        assert terminal is not None
        assert "failed" == terminal.member_id
        store.complete_job(
            recovery=recovery, job=terminal, token="owner", now=1, success=False
        )
        stale_second = store.claim_job(recovery=recovery, token="owner", now=1)
        assert stale_second is not None
        assert "second" == stale_second.member_id
        store.observe_failure(
            connection="google",
            adapter="google_books",
            scope="library-b",
            generation=1,
            failure="quota_exhausted",
            now=1,
            retry_after=100,
        )
        authoritative = store._connection.execute(
            "SELECT state,attempt,next_eligible_at FROM provider_recovery_health "
            "WHERE scope='library-b'"
        ).fetchone()
        assert ("failed", "waiting", 1, 101) == store._connection.execute(
            "SELECT j.state,h.state,h.attempt,h.next_eligible_at "
            "FROM provider_recovery_jobs j JOIN provider_recovery_health h "
            "USING(connection,adapter,scope) WHERE j.member_id='failed'"
        ).fetchone()
        store.complete_stale_job(job=stale_second, token="owner", now=1)
        assert store.claim_job(recovery=recovery, token="owner", now=1) is None
        store.complete_success(token="owner", recovery=recovery, now=1)

        assert ("waiting", 1, 101) == authoritative
        assert (
            authoritative
            == store._connection.execute(
                "SELECT state,attempt,next_eligible_at FROM provider_recovery_health "
                "WHERE scope='library-b'"
            ).fetchone()
        )
        later = replace(_job("later"), scope="library-b", library="library-b")
        store.enqueue_jobs((later,), enqueued_at=2)
        assert store.claim_one(generation=1, now=100, token="early") is None
        due = store.claim_one(generation=1, now=101, token="due")
        assert due is not None
        dispatched = store.claim_job(recovery=due, token="due", now=101)
        assert dispatched is not None
        assert "later" == dispatched.member_id
        store.close()


def test_stale_cleanup_preserves_newer_dormant_state() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-a", "library-b"
        )
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        second = replace(_job("second"), scope="library-b", library="library-b")
        store.enqueue_jobs((first, second), enqueued_at=0)
        recovery = store.claim_one(generation=1, now=1, token="owner")
        assert recovery is not None
        stale_first = store.claim_job(recovery=recovery, token="owner", now=1)
        assert stale_first is not None
        store.complete_stale_job(job=stale_first, token="owner", now=1)
        stale_second = store.claim_job(recovery=recovery, token="owner", now=1)
        assert stale_second is not None
        assert "second" == stale_second.member_id
        store.observe_failure(
            connection="google",
            adapter="google_books",
            scope="library-b",
            generation=1,
            failure="authentication",
            now=1,
        )
        authoritative = store._connection.execute(
            "SELECT state,attempt,next_eligible_at FROM provider_recovery_health "
            "WHERE scope='library-b'"
        ).fetchone()
        later = replace(_job("later"), scope="library-b", library="library-b")
        store.enqueue_jobs((later,), enqueued_at=2)
        store.complete_stale_job(job=stale_second, token="owner", now=1)
        assert store.claim_job(recovery=recovery, token="owner", now=1) is None
        store.complete_success(token="owner", recovery=recovery, now=1)

        assert ("dormant", 0, None) == authoritative
        assert (
            authoritative
            == store._connection.execute(
                "SELECT state,attempt,next_eligible_at FROM provider_recovery_health "
                "WHERE scope='library-b'"
            ).fetchone()
        )
        assert (
            store.claim_one(generation=1, now=100_000, token="same-generation") is None
        )
        store.close()


def test_credential_failure_is_dormant_not_requeued() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        store.enqueue_jobs((_job("canary"),), enqueued_at=0)
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda *_: (_ for _ in ()).throw(CredentialError("credential")),
            classify_failure=lambda error: (
                "authentication" if isinstance(error, CredentialError) else "transient",
                None,
            ),
        )
        assert "waiting" == runner.run_one(now=1, token="owner").state
        assert "dormant" == store.snapshot()[0].state
        assert store.claim_one(generation=1, now=100_000, token="later") is None
        store.close()


def test_terminal_successor_failure_exhausts_without_requeue() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        store.enqueue_jobs((_job("canary"), _job("sibling")), enqueued_at=0)
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda *_: (_ for _ in ()).throw(
                ProviderRetrySuccessorError("terminal")
            ),
            classify_failure=lambda error: (
                "terminal"
                if isinstance(error, ProviderRetrySuccessorError)
                else "transient",
                None,
            ),
        )
        assert "waiting" == runner.run_one(now=1, token="owner").state
        assert "waiting" == store.snapshot()[0].state
        assert {"failed", "queued"} == {
            row[0]
            for row in store._connection.execute(
                "SELECT state FROM provider_recovery_jobs"
            )
        }
        store.close()


def test_reenqueue_refreshes_current_package_and_invalidates_running_claim() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        original = _job("member")
        current = replace(
            original,
            file_identity="current-file",
            source_report_id="current-report",
            package_report_id="current-package",
            lane_ids='["current"]',
        )
        assert 1 == store.enqueue_jobs((original,), enqueued_at=0)
        claimed = store.claim_one(generation=1, now=1, token="owner")
        assert claimed is not None
        running = store.claim_job(recovery=claimed, token="owner", now=1)
        assert running is not None
        assert 0 == store.enqueue_jobs((original,), enqueued_at=0)
        assert ("running", 1, "owner") == store._connection.execute(
            "SELECT state,attempt,claim_token FROM provider_recovery_jobs"
        ).fetchone()
        assert 1 == store.enqueue_jobs((current,), enqueued_at=0)
        assert (
            "current-file",
            "current-report",
            "current-package",
            '["current"]',
            "queued",
            0,
        ) == store._connection.execute(
            "SELECT file_identity,source_report_id,package_report_id,lane_ids,state,attempt "
            "FROM provider_recovery_jobs"
        ).fetchone()
        store.close()
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        with pytest.raises(ProviderRecoveryStoreError):
            store.complete_job(
                recovery=claimed, job=running, token="owner", now=1, success=True
            )
        missing = store.complete_missing_jobs(token="owner", recovery=claimed, now=1)
        assert missing is not None
        assert "waiting" == missing.state
        claimed = store.claim_one(generation=1, now=1, token="refreshed-owner")
        assert claimed is not None
        refreshed = store.claim_job(recovery=claimed, token="refreshed-owner", now=1)
        assert refreshed is not None
        store.complete_job(
            recovery=claimed,
            job=refreshed,
            token="refreshed-owner",
            now=1,
            success=True,
        )
        assert 0 == store.enqueue_jobs((current,), enqueued_at=0)
        assert ("complete", 1, None) == store._connection.execute(
            "SELECT state,attempt,claim_token FROM provider_recovery_jobs"
        ).fetchone()
        store.close()


def test_rejected_scope_claim_rolls_back_before_valid_claimant() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        store.enqueue_jobs((_job("canary"),), enqueued_at=0)
        claimed = store.claim_one(generation=1, now=1, token="owner")
        assert claimed is not None
        with pytest.raises(ProviderRecoveryStoreError):
            store.claim_job(recovery=claimed, token="other", now=1)
        assert not store._connection.in_transaction
        assert store.claim_job(recovery=claimed, token="owner", now=1) is not None
        store.close()


def test_generation_reconciliation_keeps_current_duplicate_member() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        stale = _job("member")
        current = replace(
            stale,
            generation=2,
            source_report_id="current-report",
            package_report_id="current-package",
        )
        store.enqueue_jobs((stale,), enqueued_at=0)
        store.enqueue_jobs((current,), enqueued_at=0)
        assert 1 == store.reconcile_generation(generation=2, now=2)
        assert [(2, "current-report", "current-package")] == store._connection.execute(
            "SELECT generation,source_report_id,package_report_id "
            "FROM provider_recovery_jobs"
        ).fetchall()
        assert "waiting" == store.snapshot()[0].state
        store.close()


def test_shared_failure_during_fanout_stops_uncontacted_siblings_and_reopens_scope() -> (
    None
):
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        calls: list[str] = []

        def retry(_, member, __):
            calls.append(member.member_id)
            if member.member_id == "sibling-a":
                raise RuntimeError("rate limited")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("rate_limited", 19),
        )
        runner.enqueue(
            (_job("canary"), _job("sibling-a"), _job("sibling-b")), enqueued_at=0
        )
        result = runner.run_one(now=1, token="owner")
        assert ("waiting", 0) == (result.state, result.fanout)
        assert ["canary", "sibling-a"] == calls
        health = store.snapshot()[0]
        assert ("waiting", 2, 20) == (
            health.state,
            health.attempt,
            health.next_eligible_at,
        )
        states = dict(
            store._connection.execute(
                "SELECT member_id,state FROM provider_recovery_jobs"
            ).fetchall()
        )
        assert {
            "canary": "complete",
            "sibling-a": "queued",
            "sibling-b": "queued",
        } == states
        store.close()


def test_shared_failure_keeps_late_unstamped_work_in_another_scope_reachable() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-a", "library-b"
        )
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        failing = replace(_job("failing"), scope="library-b", library="library-b")
        late = replace(_job("late"), scope="library-a", library="library-a")
        assert 2 == store.enqueue_jobs((first, failing), enqueued_at=0)
        calls: list[str] = []
        interrupted = False

        def retry(_, member, __):
            nonlocal interrupted
            calls.append(member.member_id)
            if member.member_id == "first":
                # Claiming the provider cohort fixed its finite membership
                # before this independently published package arrived.
                assert 1 == store.enqueue_jobs((late,), enqueued_at=1)
            if member.member_id == "failing" and not interrupted:
                interrupted = True
                raise RuntimeError("rate limited")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("rate_limited", 19),
        )
        assert "waiting" == runner.run_one(now=1, token="owner").state
        assert ["first", "failing"] == calls
        assert [
            ("library-a", "waiting", 20, "late", "queued", None),
            ("library-b", "waiting", 20, "failing", "queued", None),
        ] == store._connection.execute(
            "SELECT h.scope,h.state,h.next_eligible_at,j.member_id,j.state,j.cohort_epoch "
            "FROM provider_recovery_health h JOIN provider_recovery_jobs j "
            "USING(connection,adapter,scope) WHERE j.state='queued' ORDER BY h.scope"
        ).fetchall()

        calls.clear()
        assert "recovered" == runner.run_one(now=20, token="next").state
        assert ["failing", "late"] == calls
        assert [
            ("library-a", "recovered"),
            ("library-b", "recovered"),
        ] == store._connection.execute(
            "SELECT scope,state FROM provider_recovery_health ORDER BY scope"
        ).fetchall()
        store.close()


def test_participating_scope_keeps_newer_authoritative_quota_deadline() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-a", "library-b"
        )
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        second = replace(_job("second"), scope="library-b", library="library-b")
        store.enqueue_jobs((first, second), enqueued_at=0)
        calls: list[str] = []
        observed_health: list[tuple[object, ...]] = []

        def retry(_, member, __):
            calls.append(member.member_id)
            if member.member_id == "second":
                observed_health.append(
                    tuple(
                        store._connection.execute(
                            "SELECT scope,state,next_eligible_at FROM provider_recovery_health ORDER BY scope"
                        ).fetchall()
                    )
                )
                store.observe_failure(
                    connection="google",
                    adapter="google_books",
                    scope="library-b",
                    generation=1,
                    failure="quota_exhausted",
                    now=1,
                    retry_after=100,
                )
                observed_health.append(
                    tuple(
                        store._connection.execute(
                            "SELECT scope,state,next_eligible_at FROM provider_recovery_health ORDER BY scope"
                        ).fetchall()
                    )
                )

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("transient", None),
        )
        assert "recovered" == runner.run_one(now=1, token="owner").state
        assert ["first", "second"] == calls
        assert [
            (
                ("library-a", "fanout", None),
                ("library-b", "waiting", 1),
            ),
            (
                ("library-a", "fanout", None),
                ("library-b", "waiting", 101),
            ),
        ] == observed_health
        assert [
            ("library-a", "recovered", None),
            ("library-b", "waiting", 101),
        ] == store._connection.execute(
            "SELECT scope,state,next_eligible_at FROM provider_recovery_health ORDER BY scope"
        ).fetchall()
        assert "idle" == runner.run_one(now=100, token="too-soon").state
        assert ["first", "second"] == calls
        store.close()


def test_canary_failure_defers_a_new_same_provider_scope() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(Path(directory) / "recovery.sqlite", "library-a")
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        late = replace(_job("late"), scope="library-c", library="library-c")
        store.enqueue_jobs((first,), enqueued_at=0)
        calls: list[str] = []
        interrupted = False
        current = [1]

        def retry(_, member, __):
            nonlocal interrupted
            calls.append(member.member_id)
            if not interrupted:
                interrupted = True
                store.enqueue_jobs((late,), enqueued_at=1)
                store.observe_failure(
                    connection="google",
                    adapter="google_books",
                    scope="library-c",
                    generation=1,
                    failure="quota_exhausted",
                    now=1,
                    retry_after=1,
                )
                current[0] = 2
                raise RuntimeError("rate limited")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("rate_limited", 19),
            clock=lambda: current[0],
        )
        assert "waiting" == runner.run_one(now=1, token="owner").state
        assert [
            ("library-a", "waiting", 21),
            ("library-c", "waiting", 21),
        ] == store._connection.execute(
            "SELECT scope,state,next_eligible_at FROM provider_recovery_health ORDER BY scope"
        ).fetchall()
        assert [("late", None)] == store._connection.execute(
            "SELECT member_id,cohort_epoch FROM provider_recovery_jobs WHERE member_id='late'"
        ).fetchall()
        current[0] = 20
        assert "idle" == runner.run_one(now=20, token="too-soon").state
        assert ["first"] == calls
        store.close()


def test_canary_failure_preserves_new_scope_exact_future_deadline() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(Path(directory) / "recovery.sqlite", "library-a")
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        store.enqueue_jobs((first,), enqueued_at=0)
        recovery = store.claim_one(generation=1, now=1, token="owner")
        assert recovery is not None

        future = replace(_job("future"), scope="library-c", library="library-c")
        due = replace(_job("due"), scope="library-d", library="library-d")
        store.enqueue_jobs((future, due), enqueued_at=1)
        store.observe_failure(
            connection="google",
            adapter="google_books",
            scope="library-c",
            generation=1,
            failure="quota_exhausted",
            now=1,
            retry_after=1000,
        )
        store.observe_failure(
            connection="google",
            adapter="google_books",
            scope="library-d",
            generation=1,
            failure="quota_exhausted",
            now=1,
            retry_after=1,
        )
        exact_future = store._connection.execute(
            "SELECT state,attempt,next_eligible_at FROM provider_recovery_health "
            "WHERE scope='library-c'"
        ).fetchone()
        canary = store.claim_job(recovery=recovery, token="owner", now=2)
        assert canary is not None
        store.complete_canary_failure(
            job=canary,
            token="owner",
            recovery=recovery,
            now=2,
            failure="rate_limited",
            retry_after=19,
        )

        assert ("waiting", 1, 1001) == exact_future
        assert (
            exact_future
            == store._connection.execute(
                "SELECT state,attempt,next_eligible_at FROM provider_recovery_health "
                "WHERE scope='library-c'"
            ).fetchone()
        )
        assert ("waiting", 2, 21) == store._connection.execute(
            "SELECT state,attempt,next_eligible_at FROM provider_recovery_health "
            "WHERE scope='library-d'"
        ).fetchone()
        assert [("future", None), ("due", None)] == store._connection.execute(
            "SELECT member_id,cohort_epoch FROM provider_recovery_jobs "
            "WHERE member_id IN ('future','due') ORDER BY member_id DESC"
        ).fetchall()
        store.close()


def test_canary_failure_preserves_a_queued_dormant_auth_scope() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(Path(directory) / "recovery.sqlite", "library-a")
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        dormant = replace(_job("dormant"), scope="library-d", library="library-d")
        store.observe_failure(
            connection="google",
            adapter="google_books",
            scope="library-d",
            generation=1,
            failure="authentication",
            now=0,
        )
        store.enqueue_jobs((first, dormant), enqueued_at=0)
        calls: list[str] = []
        interrupted = False

        def retry(_, member, __):
            nonlocal interrupted
            calls.append(member.member_id)
            if not interrupted:
                interrupted = True
                raise RuntimeError("rate limited")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("rate_limited", 19),
        )
        assert "waiting" == runner.run_one(now=1, token="owner").state
        assert [
            ("library-a", "waiting", 20),
            ("library-d", "dormant", None),
        ] == store._connection.execute(
            "SELECT scope,state,next_eligible_at FROM provider_recovery_health ORDER BY scope"
        ).fetchall()
        assert [("dormant", "queued", None)] == store._connection.execute(
            "SELECT member_id,state,cohort_epoch FROM provider_recovery_jobs "
            "WHERE member_id='dormant'"
        ).fetchall()
        assert "recovered" == runner.run_one(now=20, token="next").state
        assert ["first", "first"] == calls
        assert "idle" == runner.run_one(now=100_000, token="same-generation").state
        assert ["first", "first"] == calls
        store.close()


def test_canary_failure_preserves_a_frozen_scope_that_becomes_dormant() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-a", "library-b"
        )
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        dormant = replace(_job("dormant"), scope="library-b", library="library-b")
        store.enqueue_jobs((first, dormant), enqueued_at=0)
        calls: list[str] = []
        interrupted = False

        def retry(_, member, __):
            nonlocal interrupted
            calls.append(member.member_id)
            if not interrupted:
                interrupted = True
                frozen = store._connection.execute(
                    "SELECT h.state,j.cohort_epoch FROM provider_recovery_health h "
                    "JOIN provider_recovery_jobs j USING(connection,adapter,scope) "
                    "WHERE h.scope='library-b'"
                ).fetchone()
                assert frozen == ("waiting", 1)
                store.observe_failure(
                    connection="google",
                    adapter="google_books",
                    scope="library-b",
                    generation=1,
                    failure="authentication",
                    now=1,
                )
                raise RuntimeError("rate limited")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("rate_limited", 19),
        )
        assert "waiting" == runner.run_one(now=1, token="owner").state
        assert [
            ("library-a", "waiting", 20),
            ("library-b", "dormant", None),
        ] == store._connection.execute(
            "SELECT scope,state,next_eligible_at FROM provider_recovery_health ORDER BY scope"
        ).fetchall()
        assert [("dormant", "queued", None)] == store._connection.execute(
            "SELECT member_id,state,cohort_epoch FROM provider_recovery_jobs "
            "WHERE member_id='dormant'"
        ).fetchall()
        assert "recovered" == runner.run_one(now=20, token="next").state
        assert ["first", "first"] == calls
        assert "idle" == runner.run_one(now=100_000, token="same-generation").state
        assert ["first", "first"] == calls
        store.close()


def test_fanout_failure_defers_a_new_same_provider_scope() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-a", "library-b"
        )
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        failing = replace(_job("failing"), scope="library-b", library="library-b")
        late = replace(_job("late"), scope="library-c", library="library-c")
        store.enqueue_jobs((first, failing), enqueued_at=0)
        calls: list[str] = []
        current = [1]

        def retry(_, member, __):
            calls.append(member.member_id)
            if member.member_id == "failing":
                store.enqueue_jobs((late,), enqueued_at=1)
                store.observe_failure(
                    connection="google",
                    adapter="google_books",
                    scope="library-c",
                    generation=1,
                    failure="quota_exhausted",
                    now=1,
                    retry_after=1,
                )
                current[0] = 2
                raise RuntimeError("rate limited")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("rate_limited", 19),
            clock=lambda: current[0],
        )
        assert "waiting" == runner.run_one(now=1, token="owner").state
        assert ["first", "failing"] == calls
        assert [
            ("library-a", "recovered", None),
            ("library-b", "waiting", 21),
            ("library-c", "waiting", 21),
        ] == store._connection.execute(
            "SELECT scope,state,next_eligible_at FROM provider_recovery_health ORDER BY scope"
        ).fetchall()
        assert [("late", None)] == store._connection.execute(
            "SELECT member_id,cohort_epoch FROM provider_recovery_jobs WHERE member_id='late'"
        ).fetchall()
        current[0] = 20
        assert "idle" == runner.run_one(now=20, token="too-soon").state
        assert ["first", "failing"] == calls
        store.close()


def test_fanout_failure_preserves_new_scope_exact_future_deadline() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-a", "library-b"
        )
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        failing = replace(_job("failing"), scope="library-b", library="library-b")
        store.enqueue_jobs((first, failing), enqueued_at=0)
        recovery = store.claim_one(generation=1, now=1, token="owner")
        assert recovery is not None
        canary = store.claim_job(recovery=recovery, token="owner", now=1)
        assert canary is not None
        fanout = store.authorize_fanout(
            job=canary,
            token="owner",
            recovery=recovery,
            now=1,
        )

        future = replace(_job("future"), scope="library-c", library="library-c")
        due = replace(_job("due"), scope="library-d", library="library-d")
        store.enqueue_jobs((future, due), enqueued_at=1)
        store.observe_failure(
            connection="google",
            adapter="google_books",
            scope="library-c",
            generation=1,
            failure="quota_exhausted",
            now=1,
            retry_after=1000,
        )
        store.observe_failure(
            connection="google",
            adapter="google_books",
            scope="library-d",
            generation=1,
            failure="quota_exhausted",
            now=1,
            retry_after=1,
        )
        exact_future = store._connection.execute(
            "SELECT state,attempt,next_eligible_at FROM provider_recovery_health "
            "WHERE scope='library-c'"
        ).fetchone()
        member = store.claim_job(recovery=fanout, token="owner", now=2)
        assert member is not None
        assert "failing" == member.member_id
        store.interrupt_fanout(
            job=member,
            token="owner",
            recovery=fanout,
            now=2,
            failure="rate_limited",
            retry_after=19,
        )

        assert ("waiting", 1, 1001) == exact_future
        assert (
            exact_future
            == store._connection.execute(
                "SELECT state,attempt,next_eligible_at FROM provider_recovery_health "
                "WHERE scope='library-c'"
            ).fetchone()
        )
        assert ("waiting", 2, 21) == store._connection.execute(
            "SELECT state,attempt,next_eligible_at FROM provider_recovery_health "
            "WHERE scope='library-d'"
        ).fetchone()
        assert [("future", None), ("due", None)] == store._connection.execute(
            "SELECT member_id,cohort_epoch FROM provider_recovery_jobs "
            "WHERE member_id IN ('future','due') ORDER BY member_id DESC"
        ).fetchall()
        store.close()


def test_fanout_failure_preserves_a_queued_dormant_auth_scope() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-a", "library-b"
        )
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        failing = replace(_job("failing"), scope="library-b", library="library-b")
        dormant = replace(_job("dormant"), scope="library-d", library="library-d")
        store.observe_failure(
            connection="google",
            adapter="google_books",
            scope="library-d",
            generation=1,
            failure="authorization",
            now=0,
        )
        store.enqueue_jobs((first, failing, dormant), enqueued_at=0)
        calls: list[str] = []
        interrupted = False

        def retry(_, member, __):
            nonlocal interrupted
            calls.append(member.member_id)
            if member.member_id == "failing" and not interrupted:
                interrupted = True
                raise RuntimeError("rate limited")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("rate_limited", 19),
        )
        assert "waiting" == runner.run_one(now=1, token="owner").state
        assert ["first", "failing"] == calls
        assert [
            ("library-a", "recovered", None),
            ("library-b", "waiting", 20),
            ("library-d", "dormant", None),
        ] == store._connection.execute(
            "SELECT scope,state,next_eligible_at FROM provider_recovery_health ORDER BY scope"
        ).fetchall()
        assert [("dormant", "queued", None)] == store._connection.execute(
            "SELECT member_id,state,cohort_epoch FROM provider_recovery_jobs "
            "WHERE member_id='dormant'"
        ).fetchall()
        assert "recovered" == runner.run_one(now=20, token="next").state
        assert ["first", "failing", "failing"] == calls
        assert "idle" == runner.run_one(now=100_000, token="same-generation").state
        assert ["first", "failing", "failing"] == calls
        store.close()


def test_fanout_failure_preserves_a_frozen_scope_that_becomes_dormant() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-a", "library-b"
        )
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        failing = replace(
            _job("failing"),
            scope="library-a",
            library="library-a",
            dispatch_reason="zero_provider_evidence",
            dispatch_rank=1,
        )
        dormant = replace(_job("dormant"), scope="library-b", library="library-b")
        store.enqueue_jobs((failing, first, dormant), enqueued_at=0)
        calls: list[str] = []
        interrupted = False

        def retry(_, member, __):
            nonlocal interrupted
            calls.append(member.member_id)
            if member.member_id == "failing" and not interrupted:
                interrupted = True
                frozen = store._connection.execute(
                    "SELECT h.state,j.cohort_epoch FROM provider_recovery_health h "
                    "JOIN provider_recovery_jobs j USING(connection,adapter,scope) "
                    "WHERE h.scope='library-b'"
                ).fetchone()
                assert frozen == ("waiting", 1)
                store.observe_failure(
                    connection="google",
                    adapter="google_books",
                    scope="library-b",
                    generation=1,
                    failure="authorization",
                    now=1,
                )
                raise RuntimeError("rate limited")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("rate_limited", 19),
        )
        assert "waiting" == runner.run_one(now=1, token="owner").state
        assert ["first", "failing"] == calls
        assert [
            ("library-a", "waiting", 20),
            ("library-b", "dormant", None),
        ] == store._connection.execute(
            "SELECT scope,state,next_eligible_at FROM provider_recovery_health ORDER BY scope"
        ).fetchall()
        assert [("dormant", "queued", None)] == store._connection.execute(
            "SELECT member_id,state,cohort_epoch FROM provider_recovery_jobs "
            "WHERE member_id='dormant'"
        ).fetchall()
        assert "recovered" == runner.run_one(now=20, token="next").state
        assert ["first", "failing", "failing"] == calls
        assert "idle" == runner.run_one(now=100_000, token="same-generation").state
        assert ["first", "failing", "failing"] == calls
        store.close()


def test_fanout_skips_member_that_becomes_dormant_after_freeze() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-a", "library-b"
        )
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        dormant = replace(_job("dormant"), scope="library-b", library="library-b")
        store.enqueue_jobs((first, dormant), enqueued_at=0)
        calls: list[str] = []

        def retry(_, member, __):
            calls.append(member.member_id)
            if member.member_id == "first":
                assert [("library-b", "waiting", 1)] == store._connection.execute(
                    "SELECT h.scope,h.state,j.cohort_epoch FROM provider_recovery_health h "
                    "JOIN provider_recovery_jobs j USING(connection,adapter,scope) "
                    "WHERE j.member_id='dormant'"
                ).fetchall()
                store.observe_failure(
                    connection="google",
                    adapter="google_books",
                    scope="library-b",
                    generation=1,
                    failure="authentication",
                    now=1,
                )

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("transient", None),
        )
        assert "recovered" == runner.run_one(now=1, token="owner").state
        assert ["first"] == calls
        assert [("library-b", "dormant", None)] == store._connection.execute(
            "SELECT scope,state,next_eligible_at FROM provider_recovery_health "
            "WHERE scope='library-b'"
        ).fetchall()
        assert [("dormant", "queued", 0, None)] == store._connection.execute(
            "SELECT member_id,state,attempt,cohort_epoch FROM provider_recovery_jobs "
            "WHERE member_id='dormant'"
        ).fetchall()
        assert "idle" == runner.run_one(now=100_000, token="same-generation").state
        assert ["first"] == calls
        store.close()


def test_fanout_defers_member_with_a_newer_scope_deadline_after_freeze() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-a", "library-b"
        )
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        deferred = replace(_job("deferred"), scope="library-b", library="library-b")
        store.enqueue_jobs((first, deferred), enqueued_at=0)
        calls: list[str] = []

        def retry(_, member, __):
            calls.append(member.member_id)
            if member.member_id == "first":
                store.observe_failure(
                    connection="google",
                    adapter="google_books",
                    scope="library-b",
                    generation=1,
                    failure="quota_exhausted",
                    now=1,
                    retry_after=100,
                )

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("transient", None),
        )
        assert "recovered" == runner.run_one(now=1, token="owner").state
        assert ["first"] == calls
        assert [("library-b", "waiting", 101)] == store._connection.execute(
            "SELECT scope,state,next_eligible_at FROM provider_recovery_health "
            "WHERE scope='library-b'"
        ).fetchall()
        assert [("deferred", "queued", 0, None)] == store._connection.execute(
            "SELECT member_id,state,attempt,cohort_epoch FROM provider_recovery_jobs "
            "WHERE member_id='deferred'"
        ).fetchall()
        assert "idle" == runner.run_one(now=100, token="too-soon").state
        assert ["first"] == calls
        assert "recovered" == runner.run_one(now=101, token="future").state
        assert ["first", "deferred"] == calls
        store.close()


def test_later_successful_cohort_keeps_an_earlier_terminal_lane_exhausted() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(Path(directory) / "recovery.sqlite")
        store.enqueue_jobs((_job("terminal"),), enqueued_at=0)
        calls: list[str] = []

        def retry(_, member, __):
            calls.append(member.member_id)
            if member.member_id == "terminal":
                raise RuntimeError("terminal")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("terminal", None),
        )
        assert "exhausted" == runner.run_one(now=1, token="first").state
        store.enqueue_jobs((_job("later"),), enqueued_at=2)
        eligible = store.snapshot()[0].next_eligible_at
        assert eligible is not None
        assert "exhausted" == runner.run_one(now=eligible, token="second").state
        assert ["terminal", "later"] == calls
        assert [("terminal", "failed"), ("later", "complete")] == (
            store._connection.execute(
                "SELECT member_id,state FROM provider_recovery_jobs ORDER BY member_id DESC"
            ).fetchall()
        )
        assert "exhausted" == store.snapshot()[0].state
        store.close()


def test_burst_throttle_during_fanout_defers_without_spending_attempts() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )

        def retry(_, member, __):
            if member.member_id == "sibling-a":
                raise RuntimeError("burst throttled")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("burst_throttled", 100),
        )
        runner.enqueue(
            (_job("canary"), _job("sibling-a"), _job("sibling-b")), enqueued_at=0
        )
        assert "waiting" == runner.run_one(now=1, token="owner").state
        health = store.snapshot()[0]
        assert ("waiting", 1, 101) == (
            health.state,
            health.attempt,
            health.next_eligible_at,
        )
        jobs = store._connection.execute(
            "SELECT member_id,state,attempt FROM provider_recovery_jobs ORDER BY member_id"
        ).fetchall()
        assert [
            ("canary", "complete", 1),
            ("sibling-a", "queued", 0),
            ("sibling-b", "queued", 0),
        ] == jobs
        store.close()


def test_nonretryable_canary_exhausts_scope_without_sibling_egress() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        calls: list[str] = []

        def retry(_, member, __):
            calls.append(member.member_id)
            raise RuntimeError("disabled")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("disabled", None),
        )
        runner.enqueue((_job("canary"), _job("sibling")), enqueued_at=0)
        assert "waiting" == runner.run_one(now=1, token="owner").state
        assert ["canary"] == calls
        assert "waiting" == store.snapshot()[0].state
        assert {"failed", "queued"} == {
            row[0]
            for row in store._connection.execute(
                "SELECT state FROM provider_recovery_jobs"
            ).fetchall()
        }
        store.close()


def test_bootstrap_preserves_unrelated_objects_and_rejects_partial_or_rolled_back_schema() -> (
    None
):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        connection = sqlite3.connect(path)
        connection.execute("CREATE TABLE unrelated(value TEXT) STRICT")
        connection.close()
        store = SQLiteProviderRecoveryStore.open(path)
        assert ("unrelated",) == store._connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='unrelated'"
        ).fetchone()
        store.close()

        partial = Path(directory) / "partial.sqlite"
        sqlite3.connect(partial).execute(
            "CREATE TABLE provider_recovery_health(value TEXT)"
        ).connection.close()
        with pytest.raises(ProviderRecoveryStoreError):
            SQLiteProviderRecoveryStore.open(partial)

        rolled_back = Path(directory) / "rolled-back.sqlite"
        with patch.object(
            recovery_persistence,
            "_CREATE",
            recovery_persistence._CREATE + ("INVALID SQL",),
        ):
            with pytest.raises(ProviderRecoveryStoreError):
                SQLiteProviderRecoveryStore.open(rolled_back)
        connection = sqlite3.connect(rolled_back)
        assert (
            []
            == connection.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'provider_recovery_%'"
            ).fetchall()
        )
        connection.close()


def test_bootstrap_rejects_pre_cutoff_recovery_schema_for_a_clean_rebuild() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "pre-cutoff.sqlite"
        connection = sqlite3.connect(path)
        connection.execute(recovery_persistence._MEMBERS)
        connection.execute(
            recovery_persistence._HEALTH.replace(
                "CHECK(cohort_cutoff IS NULL OR cohort_cutoff>=0)",
                "CHECK(cohort_cutoff IS NULL OR cohort_cutoff>0)",
            )
        )
        for statement in recovery_persistence._CREATE[2:]:
            connection.execute(statement)
        connection.commit()
        connection.close()
        with pytest.raises(ProviderRecoveryStoreError, match="incompatible"):
            SQLiteProviderRecoveryStore.open(path)


def test_shared_store_serializes_worker_observation_and_closes_after_shutdown() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        failures: list[Exception] = []

        def observe() -> None:
            try:
                store.observe_failure(
                    connection="primary",
                    adapter="hardcover",
                    scope="books",
                    generation=1,
                    failure="authentication",
                    now=0,
                )
                store.activity_snapshot()
            except Exception as error:
                failures.append(error)

        worker = threading.Thread(target=observe)
        worker.start()
        worker.join()
        assert [] == failures
        store.reconcile_generation(generation=2, now=1)
        # Retry now checks the dormant scope again even with nothing queued (#1375).
        assert store.claim_one(generation=2, now=1, token="owner") is not None
        assert "checking" == store.snapshot()[0].state
        store.close()
        with pytest.raises(ProviderRecoveryStoreError):
            store.activity_snapshot()


@pytest.mark.parametrize(
    "failure",
    ("authentication", "authorization"),
    ids=("authentication", "authorization"),
)
def test_authentication_and_authorization_jobs_wake_only_with_generation(
    failure,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.observe_failure(
            connection="google",
            adapter="google_books",
            scope="books",
            generation=1,
            failure=failure,
            now=0,
        )
        store.enqueue_jobs((_job("canary"),), enqueued_at=0)
        assert store.claim_one(generation=1, now=10_000, token="too-soon") is None
        assert 1 == store.reconcile_generation(generation=2, now=20)
        calls: list[str] = []
        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=2,
            retry=lambda _, member, __: calls.append(member.member_id),
            classify_failure=lambda _: ("transient", None),
        )
        assert "recovered" == runner.run_one(now=20).state
        assert ["canary"] == calls
        assert [(2, "complete")] == store._connection.execute(
            "SELECT generation,state FROM provider_recovery_jobs"
        ).fetchall()
        store.close()


@pytest.mark.parametrize(
    "status",
    (ProviderStatus.AUTHENTICATION, ProviderStatus.AUTHORIZATION),
    ids=("authentication", "authorization"),
)
def test_terminal_authentication_and_authorization_lanes_create_exact_jobs(
    status,
) -> None:
    configuration = SimpleNamespace(
        providers=(SimpleNamespace(name="google", adapter="google_books"),),
        provider_recovery_generation=1,
    )
    with tempfile.TemporaryDirectory() as directory:
        report = SimpleNamespace(
            report_id="report-auth",
            target=SimpleNamespace(
                connection="primary", library="books", item="item-1"
            ),
            file=SimpleNamespace(identity="file-1"),
            providers=(
                SimpleNamespace(
                    provider="google",
                    lanes=(SimpleNamespace(identity="isbn-lane", status=status),),
                ),
            ),
            audio=None,
        )
        jobs = _provider_recovery_jobs(
            report,
            package=(None, "report-auth", None, None, "report_only"),
            configuration=configuration,
            scope="books",
        )
        assert 1 == len(jobs)
        assert '["isbn-lane"]' == jobs[0].lane_ids
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.observe_failure(
            connection="google",
            adapter="google_books",
            scope="books",
            generation=1,
            failure=status.value,
            now=0,
        )
        assert 1 == store.enqueue_jobs(jobs, enqueued_at=0)
        assert [
            ("report-auth", '["isbn-lane"]', "queued")
        ] == store._connection.execute(
            "SELECT source_report_id,lane_ids,state FROM provider_recovery_jobs"
        ).fetchall()
        store.close()


def test_stale_canary_retires_only_itself_before_current_canary() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        calls: list[str] = []

        def retry(_, member, __):
            calls.append(member.member_id)
            if member.member_id == "a-stale":
                raise RuntimeError("stale")

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda error: (
                "stale" if str(error) == "stale" else "transient",
                None,
            ),
        )
        runner.enqueue((_job("a-stale"), _job("b-current")), enqueued_at=0)
        result = runner.run_one(now=1, token="owner")
        assert ("recovered", 0) == (result.state, result.fanout)
        assert ["a-stale", "b-current"] == calls
        assert [
            ("a-stale", "stale"),
            ("b-current", "complete"),
        ] == store._connection.execute(
            "SELECT member_id,state FROM provider_recovery_jobs ORDER BY member_id"
        ).fetchall()
        store.close()


def test_stage_renewal_prevents_manual_reclaim_beyond_initial_lease() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.record(
            ProviderRecovery.failed(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        store.enqueue_jobs((_job("canary"),), enqueued_at=0)
        clock = [1]
        competing: list[str] = []
        competitor = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=lambda _, member, __: competing.append(member.member_id),
            classify_failure=lambda _: ("transient", None),
            clock=lambda: clock[0],
        )

        def retry(_, member, renew):
            assert "canary" == member.member_id
            clock[0] = 250
            renew()
            clock[0] = 301
            assert "idle" == competitor.run_one(now=301).state
            clock[0] = 400
            renew()

        runner = ScopedProviderRecoveryRunner(
            store=store,
            generation=1,
            retry=retry,
            classify_failure=lambda _: ("transient", None),
            clock=lambda: clock[0],
        )
        assert "recovered" == runner.run_one(now=1, token="owner").state
        assert [] == competing
        store.close()


def test_transient_retry_and_generation_wake_are_closed() -> None:
    recovery = ProviderRecovery.failed(
        connection="primary",
        adapter="hardcover",
        scope="books",
        generation=1,
        failure="transient",
        now=10,
    )
    assert ("waiting", 1, 7210) == (
        recovery.state,
        recovery.attempt,
        recovery.next_eligible_at,
    )
    assert 14410 == recovery.retry(now=10).next_eligible_at
    sequence = ProviderRecovery("primary", "hardcover", "books", 1, "waiting", 0, 0)
    delays = []
    for _ in range(5):
        sequence = sequence.retry(now=0)
        delays.append(sequence.next_eligible_at)
    assert [7_200, 14_400, 28_800, 57_600, 86_400] == delays
    dormant = ProviderRecovery.failed(
        connection="primary",
        adapter="hardcover",
        scope="books",
        generation=1,
        failure="authentication",
        now=10,
    )
    assert "dormant" == dormant.state
    assert "waiting" == dormant.with_generation(2).state


# Split from the tail of `test_transient_retry_and_generation_wake_are_closed`,
# whose `subTest` loop over these three values is a variant set rather than a
# step of that test's accumulating retry walk.
@pytest.mark.parametrize(
    "value",
    (0, 86401, True),
    ids=("zero", "one_over_maximum", "boolean"),
)
def test_failed_rejects_a_retry_after_outside_the_permitted_range(value) -> None:
    with pytest.raises(ProviderRecoveryError):
        ProviderRecovery.failed(
            connection="primary",
            adapter="hardcover",
            scope="books",
            generation=1,
            failure="rate_limited",
            now=10,
            retry_after=value,
        )


def test_a_failed_check_waits_the_one_second_a_source_asked_for() -> None:
    checked = ProviderRecovery("primary", "hardcover", "books", 1, "waiting", 1, 10)
    assert replace(checked, attempt=2, next_eligible_at=11) == checked.after_failure(
        failure="rate_limited", now=10, retry_after=1
    )


_EXHAUSTED_AT_LAST_STEP = ProviderRecovery(
    "primary", "hardcover", "books", 1, "exhausted", 5, None
)
_RECOVERED = ProviderRecovery("primary", "hardcover", "books", 1, "recovered", 0, None)
_WAITING_AT_LAST_STEP = ProviderRecovery(
    "primary", "hardcover", "books", 1, "waiting", 5, 0
)


def test_rearm_waits_a_day_after_failed_checks() -> None:
    assert replace(
        _WAITING_AT_LAST_STEP, next_eligible_at=86_410
    ) == _EXHAUSTED_AT_LAST_STEP.rearm(now=10)
    assert _EXHAUSTED_AT_LAST_STEP.rearm(
        now=MAX_TIMESTAMP - 86_400
    ).next_eligible_at == (MAX_TIMESTAMP)


@pytest.mark.parametrize(
    ("recovery", "now"),
    (
        (_WAITING_AT_LAST_STEP, 10),
        (replace(_EXHAUSTED_AT_LAST_STEP, attempt=4), 10),
        (_RECOVERED, 10),
        (_EXHAUSTED_AT_LAST_STEP, MAX_TIMESTAMP - 86_399),
        (_EXHAUSTED_AT_LAST_STEP, -1),
    ),
    ids=("waiting", "below_last_step", "recovered", "past_maximum", "negative"),
)
def test_rearm_rejects_anything_but_an_exhausted_last_step(
    recovery: ProviderRecovery, now: int
) -> None:
    with pytest.raises(ProviderRecoveryError):
        recovery.rearm(now=now)


@pytest.mark.parametrize(
    "settled",
    (replace(_EXHAUSTED_AT_LAST_STEP, attempt=2), _RECOVERED),
    ids=("exhausted", "recovered"),
)
def test_reopen_is_due_now_with_the_attempt_restarted(
    settled: ProviderRecovery,
) -> None:
    assert replace(
        _WAITING_AT_LAST_STEP, attempt=0, next_eligible_at=10
    ) == settled.reopen(now=10)


@pytest.mark.parametrize(
    ("recovery", "now"),
    (
        (_WAITING_AT_LAST_STEP, 10),
        (_EXHAUSTED_AT_LAST_STEP, -1),
        (_EXHAUSTED_AT_LAST_STEP, MAX_TIMESTAMP + 1),
    ),
    ids=("waiting", "negative", "past_maximum"),
)
def test_reopen_rejects_an_unsettled_scope_or_a_bad_time(
    recovery: ProviderRecovery, now: int
) -> None:
    with pytest.raises(ProviderRecoveryError):
        recovery.reopen(now=now)


def test_atomic_claim_restart_and_corruption_fail_closed() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        store = SQLiteProviderRecoveryStore.open(path)
        store.record(
            ProviderRecovery.failed(
                connection="primary",
                adapter="hardcover",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        assert store.claim_one(generation=1, now=0, token="a") is None
        assert store.claim_one(generation=1, now=1, token="a") is not None
        assert store.claim_one(generation=1, now=1, token="b") is None
        with pytest.raises(ProviderRecoveryStoreError):
            store.record(
                ProviderRecovery.failed(
                    connection="primary",
                    adapter="hardcover",
                    scope="books",
                    generation=1,
                    failure="authentication",
                    now=2,
                ),
                occurred_at=2,
            )
        # An interrupted worker can only be reclaimed after its bounded
        # lease; the claim operation itself never invokes a provider.
        assert store.claim_one(generation=1, now=61, token="b") is None
        assert store.claim_one(generation=1, now=301, token="b") is not None
        store.close()
        reopened = SQLiteProviderRecoveryStore.open(path)
        assert "checking" == reopened.snapshot()[0].state
        reopened.close()
        connection = sqlite3.connect(path)
        connection.execute("DROP TRIGGER provider_recovery_events_no_delete")
        connection.close()
        with pytest.raises(ProviderRecoveryStoreError):
            SQLiteProviderRecoveryStore.open(path)


def test_mixed_lane_health_preserves_provider_connection_identity() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        report = SimpleNamespace(
            providers=(
                SimpleNamespace(
                    provider="catalogue-a",
                    status=ProviderStatus.CANDIDATES,
                    lanes=(SimpleNamespace(status=ProviderStatus.AUTHENTICATION),),
                ),
                SimpleNamespace(
                    provider="catalogue-b",
                    status=ProviderStatus.UNAVAILABLE,
                    lanes=(),
                ),
                SimpleNamespace(
                    provider="excluded",
                    status=ProviderStatus.DISABLED,
                    lanes=(),
                ),
            ),
            audio=None,
        )
        _record_provider_recovery_observations(
            store,
            report,
            adapters={
                "catalogue-a": "hardcover",
                "catalogue-b": "hardcover",
                "excluded": "open_library",
            },
            scope="books",
            generation=1,
            now=0,
        )
        assert {
            ("catalogue-a", "hardcover", "books", "dormant"),
            ("catalogue-b", "hardcover", "books", "waiting"),
        } == {
            (item.connection, item.adapter, item.scope, item.state)
            for item in store.snapshot(limit=2)
        }
        store.close()


def test_owner_completion_and_backoff_transition_are_atomic() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        first = ProviderRecovery.failed(
            connection="primary",
            adapter="hardcover",
            scope="books",
            generation=1,
            failure="transient",
            now=0,
            retry_after=2,
        )
        store.record(first, occurred_at=0)
        claimed = store.claim_one(generation=1, now=2, token="owner")
        assert claimed is not None
        with pytest.raises(TypeError):
            store.record(
                ProviderRecovery("primary", "hardcover", "books", 1, "waiting", 2, 6),
                occurred_at=2,
                owner_token="owner",
            )  # type: ignore[call-arg]  # reason: the test proves `record` rejects an unknown `owner_token` keyword at runtime with TypeError.
        with pytest.raises(ProviderRecoveryStoreError):
            store.record(
                ProviderRecovery("primary", "hardcover", "books", 1, "waiting", 2, 6),
                occurred_at=2,
            )
        waiting = ProviderRecovery("primary", "hardcover", "books", 1, "waiting", 2, 6)
        with pytest.raises(ProviderRecoveryStoreError):
            store.complete(
                token="other",
                recovery=claimed,
                now=2,
                failure="transient",
                retry_after=4,
            )
        assert waiting == store.complete(
            token="owner", recovery=claimed, now=2, failure="transient", retry_after=4
        )
        assert ("waiting", 2, 6) == (
            store.snapshot()[0].state,
            store.snapshot()[0].attempt,
            store.snapshot()[0].next_eligible_at,
        )
        # An idempotent same state does not make another event.
        store.record(waiting, occurred_at=2)
        assert (
            3
            == store._connection.execute(
                "SELECT count(*) FROM provider_recovery_events"
            ).fetchone()[0]
        )
        store.close()


def test_membership_mismatch_fails_before_use() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        store = SQLiteProviderRecoveryStore.open(path)
        store.record(
            ProviderRecovery.failed(
                connection="primary",
                adapter="hardcover",
                scope="books",
                generation=1,
                failure="authentication",
                now=0,
            ),
            occurred_at=0,
        )
        store.close()
        connection = sqlite3.connect(path)
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute("DELETE FROM provider_recovery_members")
        connection.commit()
        connection.close()
        with pytest.raises(ProviderRecoveryStoreError):
            SQLiteProviderRecoveryStore.open(path)


def test_timestamp_bound_accepts_exact_maximum_and_rejects_one_over() -> None:
    assert (
        MAX_TIMESTAMP
        == ProviderRecovery(
            "primary", "hardcover", "books", 1, "waiting", 1, MAX_TIMESTAMP
        ).next_eligible_at
    )
    with pytest.raises(ProviderRecoveryError):
        ProviderRecovery(
            "primary", "hardcover", "books", 1, "waiting", 1, MAX_TIMESTAMP + 1
        )


def test_startup_generation_reconciles_every_older_state_and_rejects_newer() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        dormant = ProviderRecovery.failed(
            connection="primary",
            adapter="hardcover",
            scope="books",
            generation=1,
            failure="authentication",
            now=0,
        )
        waiting = ProviderRecovery.failed(
            connection="other",
            adapter="hardcover",
            scope="books",
            generation=1,
            failure="transient",
            now=0,
            retry_after=1,
        )
        checking = ProviderRecovery.failed(
            connection="aaa",
            adapter="hardcover",
            scope="books",
            generation=1,
            failure="transient",
            now=0,
            retry_after=1,
        )
        store.record(dormant, occurred_at=0)
        store.record(waiting, occurred_at=0)
        store.record(checking, occurred_at=0)
        assert store.claim_one(generation=1, now=1, token="owner") is not None
        assert 3 == store.reconcile_generation(generation=2, now=9)
        rows = {item.connection: item for item in store.snapshot(limit=3)}
        # None of the three has a job, so each keeps a state a later enrolment
        # reopens (#1375): the dormant scope is checked again, the waiting one
        # keeps its schedule and the dropped lease ends exhausted, as
        # complete_missing_jobs would have recorded it.
        assert (2, "waiting", 0, 9) == (
            rows["primary"].generation,
            rows["primary"].state,
            rows["primary"].attempt,
            rows["primary"].next_eligible_at,
        )
        assert (2, "waiting", 1, 1) == (
            rows["other"].generation,
            rows["other"].state,
            rows["other"].attempt,
            rows["other"].next_eligible_at,
        )
        assert (2, "exhausted", 1, None) == (
            rows["aaa"].generation,
            rows["aaa"].state,
            rows["aaa"].attempt,
            rows["aaa"].next_eligible_at,
        )
        assert [
            ("aaa", 2, "exhausted", 1, None),
            ("other", 2, "waiting", 1, 1),
            ("primary", 2, "waiting", 0, 9),
        ] == store._connection.execute(
            "SELECT connection,generation,state,attempt,next_eligible_at FROM provider_recovery_events WHERE generation=2 ORDER BY connection"
        ).fetchall()
        before = (
            store.snapshot(limit=3),
            store._connection.execute(
                "SELECT count(*) FROM provider_recovery_events"
            ).fetchone()[0],
        )
        with pytest.raises(ProviderRecoveryStoreError):
            store.reconcile_generation(generation=1, now=10)
        assert before == (
            store.snapshot(limit=3),
            store._connection.execute(
                "SELECT count(*) FROM provider_recovery_events"
            ).fetchone()[0],
        )
        store.close()


def test_health_observation_is_idempotent_and_never_completes_a_claim() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        kwargs = {
            "connection": "primary",
            "adapter": "hardcover",
            "scope": "books",
            "generation": 1,
        }
        store.observe_failure(**kwargs, failure="transient", now=0)
        first = store.snapshot()[0]
        store.observe_failure(**kwargs, failure="rate_limited", now=10)
        assert first == store.snapshot()[0]
        assert (
            1
            == store._connection.execute(
                "SELECT count(*) FROM provider_recovery_events"
            ).fetchone()[0]
        )
        store.observe_failure(**kwargs, failure="authentication", now=10)
        dormant = store.snapshot()[0]
        store.observe_failure(**kwargs, failure="authorization", now=11)
        assert dormant == store.snapshot()[0]
        assert (
            2
            == store._connection.execute(
                "SELECT count(*) FROM provider_recovery_events"
            ).fetchone()[0]
        )

        checking = ProviderRecovery.failed(
            connection="other",
            adapter="hardcover",
            scope="books",
            generation=1,
            failure="transient",
            now=0,
            retry_after=1,
        )
        store.record(checking, occurred_at=0)
        claimed = store.claim_one(generation=1, now=1, token="owner")
        assert claimed is not None
        events = store._connection.execute(
            "SELECT count(*) FROM provider_recovery_events"
        ).fetchone()[0]
        store.observe_failure(
            connection="other",
            adapter="hardcover",
            scope="books",
            generation=1,
            failure="authentication",
            now=1,
        )
        assert (
            "checking"
            == {item.connection: item for item in store.snapshot(limit=2)}[
                "other"
            ].state
        )
        assert (
            events
            == store._connection.execute(
                "SELECT count(*) FROM provider_recovery_events"
            ).fetchone()[0]
        )
        store.close()


@pytest.mark.parametrize(
    ("first_failure", "first_delay", "second_failure", "second_delay"),
    (
        ("burst_throttled", 100, "quota_exhausted", 90_000),
        ("quota_exhausted", 90_000, "burst_throttled", 100),
    ),
    ids=("burst_then_quota", "quota_then_burst"),
)
def test_latest_authoritative_deferral_replaces_waiting_deadline(
    first_failure: str,
    first_delay: int,
    second_failure: str,
    second_delay: int,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        kwargs = {
            "connection": "primary",
            "adapter": "hardcover",
            "scope": "books",
            "generation": 1,
        }
        store.observe_failure(
            **kwargs,
            failure=first_failure,
            now=10,
            retry_after=first_delay,
        )
        store.observe_failure(
            **kwargs,
            failure=second_failure,
            now=20,
            retry_after=second_delay,
        )
        assert [("waiting", 0, 20 + second_delay)] == store._connection.execute(
            "SELECT state,attempt,next_eligible_at FROM provider_recovery_health"
        ).fetchall()
        assert [
            ("waiting", 0, 10 + first_delay, 10),
            ("waiting", 0, 20 + second_delay, 20),
        ] == store._connection.execute(
            "SELECT state,attempt,next_eligible_at,occurred_at "
            "FROM provider_recovery_events ORDER BY sequence"
        ).fetchall()
        store.close()


def _fold_carried_burst(
    store: SQLiteProviderRecoveryStore, connection: str, now: int
) -> None:
    """Fold a carried, undispatched Google Books observation (#1318).

    Its generic rate limit inherits the pacer window, which has expired, so the
    fold is a one-second ``burst_throttled`` deferral.
    """
    limited = SimpleNamespace(status=ProviderStatus.RATE_LIMITED, diagnostics=())
    report = SimpleNamespace(
        providers=(
            SimpleNamespace(
                provider=connection,
                status=ProviderStatus.RATE_LIMITED,
                authority="google_books",
                diagnostics=(
                    FailureDiagnostic(
                        FailureCategory.QUOTA_RATE_LIMIT,
                        FailureComponent.PROVIDER,
                        FailureStage.RESPONSE,
                    ),
                ),
                request_accounting=ProviderRequestAccounting(
                    logical_requests=2, undispatched_incomplete=2
                ),
                lanes=(limited, limited),
            ),
        ),
        audio=None,
    )
    _record_provider_recovery_observations(
        store,
        report,
        adapters={connection: "google_books"},
        scope="books",
        generation=1,
        now=now,
        google_burst_remaining=lambda: 0,
    )


def _health(store: SQLiteProviderRecoveryStore) -> list[tuple[object, ...]]:
    return store._connection.execute(
        "SELECT state,attempt,next_eligible_at FROM provider_recovery_health"
    ).fetchall()


def test_expired_pacer_deferral_never_pulls_forward_an_earned_backoff() -> None:
    """A carried, undispatched Google Books observation spends no attempt (#1318)."""
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        identity = {
            "connection": "google-books-main",
            "adapter": "google_books",
            "scope": "books",
            "generation": 1,
        }
        # A transient failure, then a failed recovery attempt: attempt 2 has
        # earned a four-hour backoff.
        store.observe_failure(**identity, failure="transient", now=0)
        claimed = store.claim_one(generation=1, now=7_200, token="first")
        assert claimed is not None
        store.complete(token="first", recovery=claimed, now=7_200, failure="transient")
        _fold_carried_burst(store, "google-books-main", 8_000)
        assert [("waiting", 2, 21_600)] == _health(store)
        assert store.claim_one(generation=1, now=8_001, token="early") is None
        # A deferral longer than the backoff still lengthens it.
        store.observe_failure(
            **identity, failure="quota_exhausted", now=8_000, retry_after=90_000
        )
        assert [("waiting", 2, 98_000)] == _health(store)
        store.close()


@pytest.mark.parametrize("failure", ("rate_limited", "transient"))
def test_a_repeated_retry_after_never_reschedules_a_waiting_scope(
    failure: str,
) -> None:
    """ADR-0053: repeated transient or rate-limited observations do not
    reschedule a waiting scope, whatever wait they name (#2432).

    The source's wait sets the scope's first wait; a later one, longer or
    shorter, leaves it and its attempt unchanged and writes no event.
    """
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        identity = {
            "connection": "inventaire",
            "adapter": "inventaire",
            "scope": "books",
            "generation": 1,
        }
        store.observe_failure(**identity, failure=failure, now=0, retry_after=3_600)
        assert [("waiting", 1, 3_600)] == _health(store)
        events = store._connection.execute(
            "SELECT COUNT(*) FROM provider_recovery_events"
        ).fetchone()
        for now, retry_after in ((10, 86_400), (20, 60), (30, None)):
            store.observe_failure(
                **identity, failure=failure, now=now, retry_after=retry_after
            )
        store.observe_failure(
            **identity,
            failure="transient" if failure == "rate_limited" else "rate_limited",
            now=40,
            retry_after=86_400,
        )
        assert [("waiting", 1, 3_600)] == _health(store)
        assert (
            events
            == store._connection.execute(
                "SELECT COUNT(*) FROM provider_recovery_events"
            ).fetchone()
        )
        store.close()


def test_failed_canary_backoff_survives_a_carried_burst_deferral() -> None:
    """The production path: enqueue, canary failure, then the carried fold."""
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.enqueue_jobs((_job("a"),), enqueued_at=0)
        claimed = store.claim_one(generation=1, now=7_200, token="owner")
        assert claimed is not None
        canary = store.claim_job(recovery=claimed, token="owner", now=7_200)
        assert canary is not None
        store.complete_canary_failure(
            job=canary,
            token="owner",
            recovery=claimed,
            now=7_200,
            failure="transient",
            retry_after=None,
        )
        assert [("waiting", 2, 21_600)] == _health(store)
        events = store._connection.execute(
            "SELECT count(*) FROM provider_recovery_events"
        ).fetchone()
        _fold_carried_burst(store, "google", 8_000)
        # The dropped deferral writes nothing, so the wait keeps its reason.
        assert [("waiting", 2, 21_600)] == _health(store)
        assert (
            events
            == store._connection.execute(
                "SELECT count(*) FROM provider_recovery_events"
            ).fetchone()
        )
        assert [("queued", 1)] == store._connection.execute(
            "SELECT state,attempt FROM provider_recovery_jobs"
        ).fetchall()
        assert store.claim_one(generation=1, now=8_001, token="early") is None
        assert store.claim_one(generation=1, now=21_600, token="due") is not None
        store.close()


@pytest.mark.parametrize(
    ("outcome", "deadline"),
    ((None, 1_001), ("transient", 7_200)),
    ids=("no_recorded_failure_yields", "recorded_transient_holds"),
)
def test_enqueue_placeholder_yields_to_a_deferral_only_without_a_failure(
    outcome: str | None, deadline: int
) -> None:
    """A placeholder backed by its report's transient failure holds its wait."""
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        job = _job("a")
        store.enqueue_jobs(
            (job,), enqueued_at=0, outcomes=None if outcome is None else {job: outcome}
        )
        assert [("waiting", 1, 7_200)] == _health(store)
        _fold_carried_burst(store, "google", 1_000)
        assert [("waiting", 1, deadline)] == _health(store)
        store.close()


def test_completion_rejects_exact_expiry_and_excluded_failure_without_mutation() -> (
    None
):
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        recovery = ProviderRecovery.failed(
            connection="primary",
            adapter="hardcover",
            scope="books",
            generation=1,
            failure="transient",
            now=0,
            retry_after=1,
        )
        store.record(recovery, occurred_at=0)
        claimed = store.claim_one(generation=1, now=1, token="owner", lease_seconds=1)
        assert claimed is not None
        before = (
            store.snapshot(),
            store._connection.execute(
                "SELECT count(*) FROM provider_recovery_events"
            ).fetchone()[0],
        )
        with pytest.raises(ProviderRecoveryStoreError):
            store.complete(token="owner", recovery=claimed, now=2, failure="transient")
        assert before == (
            store.snapshot(),
            store._connection.execute(
                "SELECT count(*) FROM provider_recovery_events"
            ).fetchone()[0],
        )
        with pytest.raises(ProviderRecoveryStoreError):
            store.complete(token="owner", recovery=claimed, now=1, failure="no_match")
        assert before == (
            store.snapshot(),
            store._connection.execute(
                "SELECT count(*) FROM provider_recovery_events"
            ).fetchone()[0],
        )
        store.close()


def test_completion_caps_retry_storm_and_activity_aggregates_without_truncation() -> (
    None
):
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        for number in range(33):
            recovery = ProviderRecovery.failed(
                connection=f"c{number}",
                adapter="hardcover",
                scope="books",
                generation=1,
                failure="authentication",
                now=0,
            )
            store.record(recovery, occurred_at=0)
        assert 1 == len(store.activity_snapshot())
        store.record(
            ProviderRecovery.failed(
                connection="storm",
                adapter="hardcover",
                scope="books",
                generation=1,
                failure="transient",
                now=0,
                retry_after=1,
            ),
            occurred_at=0,
        )
        current = store.claim_one(generation=1, now=1, token="owner")
        assert current is not None
        assert current is not None
        for attempt in range(5):
            current = store.complete(
                token="owner", recovery=current, now=10 + attempt, failure="transient"
            )
            if attempt < 4:
                current = store.claim_one(
                    generation=1, now=current.next_eligible_at or 0, token="owner"
                )
                assert current is not None
        assert ("waiting", 5, 10 + 4 + 86_400) == (
            current.state,
            current.attempt,
            current.next_eligible_at,
        )


def test_activity_aggregates_128_distinct_deadlines_without_truncation() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        for number in range(128):
            store.record(
                ProviderRecovery.failed(
                    connection=f"waiting-{number}",
                    adapter="hardcover",
                    scope="books",
                    generation=1,
                    failure="transient",
                    now=0,
                    retry_after=number + 1,
                ),
                occurred_at=0,
            )
        store.observe_failure(
            connection="dormant",
            adapter="hardcover",
            scope="books",
            generation=1,
            failure="authentication",
            now=0,
        )
        assert store.claim_one(generation=1, now=1, token="owner") is not None
        assert (
            {"state": "checking", "next_eligible_at": None, "affected_count": 1},
            {
                "state": "dormant",
                "next_eligible_at": None,
                "affected_count": 1,
                "failure_reasons": ["authentication"],
            },
            {"state": "waiting", "next_eligible_at": 2, "affected_count": 127},
        ) == store.activity_snapshot()
        store.close()


def test_activity_snapshot_exposes_closed_dispatch_reasons_to_its_projection() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        store.enqueue_jobs(
            (
                replace(
                    _job("reason"),
                    dispatch_reason="missing_corroboration",
                    dispatch_rank=0,
                ),
            ),
            enqueued_at=0,
        )
        assert [
            {
                "state": "waiting",
                "next_eligible_at": 7_200,
                "affected_count": 1,
                "dispatch_reasons": ["missing_corroboration"],
            }
        ] == list(store.activity_snapshot())


def test_activity_projects_non_owner_cohort_work_only_under_provider_owner() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _due_store(
            Path(directory) / "recovery.sqlite", "library-a", "library-b"
        )
        first = replace(
            _job("first"),
            scope="library-a",
            library="library-a",
            dispatch_reason="missing_corroboration",
            dispatch_rank=0,
        )
        second = replace(_job("second"), scope="library-b", library="library-b")
        store.enqueue_jobs((first, second), enqueued_at=0)
        claimed = store.claim_one(generation=1, now=1, token="owner")
        assert claimed is not None
        assert (
            {
                "state": "checking",
                "next_eligible_at": None,
                "affected_count": 1,
                "dispatch_reasons": ["missing_corroboration"],
            },
        ) == store.activity_snapshot()
        canary = store.claim_job(recovery=claimed, token="owner", now=1)
        assert canary is not None
        fanout = store.authorize_fanout(
            job=canary, token="owner", recovery=claimed, now=1
        )
        assert (
            {
                "state": "fanout",
                "next_eligible_at": None,
                "affected_count": 1,
                "dispatch_reasons": ["blanket_scan"],
            },
        ) == store.activity_snapshot()
        member = store.claim_job(recovery=fanout, token="owner", now=1)
        assert member is not None
        store.complete_job(
            recovery=fanout, job=member, token="owner", now=1, success=True
        )
        store.finish_fanout(recovery=fanout, token="owner", now=1)
        store.close()


def test_orphan_shape_valid_event_rejects_store_open() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        store = SQLiteProviderRecoveryStore.open(path)
        store.observe_failure(
            connection="known",
            adapter="hardcover",
            scope="books",
            generation=1,
            failure="authentication",
            now=0,
        )
        store.close()
        connection = sqlite3.connect(path)
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO provider_recovery_events(connection,adapter,scope,generation,state,attempt,next_eligible_at,occurred_at) VALUES(?,?,?,?,?,?,?,?)",
            ("orphan", "hardcover", "books", 1, "dormant", 0, None, 0),
        )
        connection.commit()
        connection.close()
        with pytest.raises(ProviderRecoveryStoreError):
            SQLiteProviderRecoveryStore.open(path)


class _CommitFailingConnection:
    """Delegate to a real connection while failing ``COMMIT`` on demand.

    The store's connection is the seam the transaction epilogue must cross, so
    substituting it at construction keeps the failure forced from outside the
    store rather than by replacing one of its own members.  ``commit_error`` is
    writable after construction so a test can set a claim up through the same
    proxy and only then arm the failure it wants the epilogue to meet.
    """

    def __init__(
        self, connection: sqlite3.Connection, *, commit_error: BaseException | None
    ) -> None:
        self._connection = connection
        self.commit_error = commit_error
        self.statements: list[str] = []

    @property
    def in_transaction(self) -> bool:
        return self._connection.in_transaction

    def execute(
        self, statement: str, parameters: tuple[object, ...] = ()
    ) -> sqlite3.Cursor:
        self.statements.append(statement)
        if self.commit_error is not None and statement == "COMMIT":
            raise self.commit_error
        return self._connection.execute(statement, parameters)

    def close(self) -> None:
        self._connection.close()


class _WriteFailingConnection(_CommitFailingConnection):
    """Fail one real write by ordinal, without coupling a test to SQL text."""

    def __init__(self, connection: sqlite3.Connection, *, write_number: int) -> None:
        super().__init__(connection, commit_error=None)
        self._write_number = write_number
        self._writes = 0

    def execute(
        self, statement: str, parameters: tuple[object, ...] = ()
    ) -> sqlite3.Cursor:
        if statement not in {"BEGIN IMMEDIATE", "COMMIT", "ROLLBACK"}:
            self._writes += 1
            if self._writes == self._write_number:
                raise sqlite3.OperationalError("injected write failure")
        return super().execute(statement, parameters)


@pytest.mark.parametrize("write_number", (2, 3, 4), ids=("health", "event", "job"))
def test_enqueue_rolls_back_each_enrollment_or_job_write_failure(
    write_number: int,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        SQLiteProviderRecoveryStore.open(path).close()
        connection = sqlite3.connect(
            path, isolation_level=None, check_same_thread=False
        )
        connection.execute("PRAGMA foreign_keys=ON")
        proxy = _WriteFailingConnection(connection, write_number=write_number)
        store = SQLiteProviderRecoveryStore(cast(sqlite3.Connection, proxy))

        with pytest.raises(
            ProviderRecoveryStoreError, match="persistence is unavailable"
        ):
            store.enqueue_jobs((_job("fault"),), enqueued_at=7)

        assert not proxy.in_transaction
        assert [(0, 0, 0)] == connection.execute(
            "SELECT (SELECT count(*) FROM provider_recovery_members),"
            "(SELECT count(*) FROM provider_recovery_health),"
            "(SELECT count(*) FROM provider_recovery_jobs)"
        ).fetchall()
        store.close()


def test_enqueue_enrolls_each_exact_input_pair_without_cross_scope_reuse() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = SQLiteProviderRecoveryStore.open(Path(directory) / "recovery.sqlite")
        jobs = (
            replace(_job("google-audio"), scope="audio", library="audio"),
            _job("google-books"),
            replace(
                _job("hardcover-books"),
                connection="hardcover",
                adapter="hardcover",
            ),
        )
        assert 3 == store.enqueue_jobs(jobs, enqueued_at=9)
        assert [
            ("google", "google_books", "audio"),
            ("google", "google_books", "books"),
            ("hardcover", "hardcover", "books"),
        ] == store._connection.execute(
            "SELECT connection,adapter,scope FROM provider_recovery_members "
            "ORDER BY connection,adapter,scope"
        ).fetchall()
        assert [
            ("google", "google_books", "audio", 7_209),
            ("google", "google_books", "books", 7_209),
            ("hardcover", "hardcover", "books", 7_209),
        ] == store._connection.execute(
            "SELECT connection,adapter,scope,next_eligible_at "
            "FROM provider_recovery_health ORDER BY connection,adapter,scope"
        ).fetchall()
        store.close()


def _store_over(
    directory: str, *, generation: int, commit_error: BaseException | None
) -> tuple[SQLiteProviderRecoveryStore, _CommitFailingConnection]:
    path = Path(directory) / "recovery.sqlite"
    prepared = SQLiteProviderRecoveryStore.open(path)
    prepared.record(
        ProviderRecovery.failed(
            connection="google",
            adapter="google_books",
            scope="books",
            generation=generation,
            failure="transient",
            now=0,
            retry_after=1,
        ),
        occurred_at=0,
    )
    prepared.close()
    connection = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    connection.execute("PRAGMA foreign_keys=ON")
    proxy = _CommitFailingConnection(connection, commit_error=commit_error)
    return SQLiteProviderRecoveryStore(cast(sqlite3.Connection, proxy)), proxy


# Pin the shared commit/rollback epilogue the helper's adopters reuse.
#
# Not every write path is one.  ``resume_fanout`` keeps its epilogue longhand,
# for the reason ``_rollback_on_failure`` records, and is not covered here.
def test_commit_failure_rolls_back_and_reports_persistence_unavailable() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store, proxy = _store_over(
            directory,
            generation=1,
            commit_error=sqlite3.OperationalError("disk I/O error"),
        )
        with pytest.raises(ProviderRecoveryStoreError) as raised:
            store.reconcile_generation(generation=2, now=10)
        assert "provider recovery persistence is unavailable" == str(raised.value)
        assert isinstance(raised.value.__cause__, sqlite3.OperationalError)
        assert "ROLLBACK" in proxy.statements
        assert not proxy.in_transaction
        store.close()


def test_store_failure_rolls_back_and_keeps_its_own_identity() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store, proxy = _store_over(directory, generation=2, commit_error=None)
        with pytest.raises(ProviderRecoveryStoreError) as raised:
            store.reconcile_generation(generation=1, now=10)
        assert "provider recovery generation is stale" == str(raised.value)
        assert raised.value.__cause__ is None
        assert "ROLLBACK" in proxy.statements
        assert "COMMIT" not in proxy.statements
        assert not proxy.in_transaction
        store.close()


# Prove each caught set is the one its sites wrapped before the widening.
#
# ``_rollback_on_failure`` now takes the extra types explicitly, so there are
# three distinct sets in the module and one test per set below.  Each drives
# a real write path over the commit seam and asserts both halves: that the
# named types are wrapped, and that the types the set does *not* name escape
# as they are; both are rolled back.  Without the negative half a widening
# could re-scope the six narrow sites and every assertion would still pass.
def test_narrow_set_lets_a_domain_failure_escape_unwrapped() -> None:
    """``_rollback_on_failure()`` — the six sites #662 consolidated."""
    with tempfile.TemporaryDirectory() as directory:
        store, proxy = _store_over(
            directory,
            generation=1,
            commit_error=ProviderRecoveryError("domain rejection"),
        )
        with pytest.raises(ProviderRecoveryError):
            store.reconcile_generation(generation=2, now=10)
        assert "ROLLBACK" in proxy.statements
        assert not proxy.in_transaction
        store.close()


def test_domain_set_wraps_a_domain_failure_and_rolls_back() -> None:
    """``_rollback_on_failure(ProviderRecoveryError)`` — the ten sites."""
    with tempfile.TemporaryDirectory() as directory:
        store, proxy = _store_over(
            directory,
            generation=1,
            commit_error=ProviderRecoveryError("domain rejection"),
        )
        with pytest.raises(ProviderRecoveryStoreError) as raised:
            store.observe_failure(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=10,
            )
        assert "provider recovery persistence is unavailable" == str(raised.value)
        assert isinstance(raised.value.__cause__, ProviderRecoveryError)
        # ``observe_failure``'s own outer handler wraps the same type but
        # never rolls back, so the ROLLBACK is what proves the shared
        # epilogue — not the caller — admitted this failure.
        assert "ROLLBACK" in proxy.statements
        assert not proxy.in_transaction
        store.close()


def test_domain_set_lets_an_attribute_error_escape_unwrapped() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store, proxy = _store_over(
            directory,
            generation=1,
            commit_error=AttributeError("no such member"),
        )
        with pytest.raises(AttributeError):
            store.observe_failure(
                connection="google",
                adapter="google_books",
                scope="books",
                generation=1,
                failure="transient",
                now=10,
            )
        assert "ROLLBACK" in proxy.statements
        assert not proxy.in_transaction
        store.close()


def test_attribute_set_wraps_an_attribute_error_and_rolls_back() -> None:
    """``_rollback_on_failure(ProviderRecoveryError, AttributeError)``."""
    with tempfile.TemporaryDirectory() as directory:
        store, proxy = _store_over(directory, generation=1, commit_error=None)
        claimed = store.claim_one(generation=1, now=10, token="token")
        assert claimed is not None
        proxy.commit_error = AttributeError("no such member")
        with pytest.raises(ProviderRecoveryStoreError) as raised:
            store.complete_success(token="token", recovery=claimed, now=11)
        assert "provider recovery persistence is unavailable" == str(raised.value)
        assert isinstance(raised.value.__cause__, AttributeError)
        assert "ROLLBACK" in proxy.statements
        assert not proxy.in_transaction
        store.close()


def test_every_call_site_names_the_set_it_wrapped_before() -> None:
    """Pin every ``_rollback_on_failure`` call, not merely every caller.

    The behavioural tests above cover one representative site per set; this
    covers the rest, so adopting the helper somewhere new — or adding a type
    to an existing call — cannot quietly re-scope a site under them.  Each
    value is a list of argument lists rather than one argument list: a
    function may hold more than one call, and keying by function alone
    would let a second call overwrite the first and assert nothing about
    it.
    """
    module = ast.parse(Path(recovery_persistence.__file__).read_text())

    def adopts(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_rollback_on_failure"
        )

    sites: dict[str, list[list[str]]] = {}
    for parent in ast.walk(module):
        if not isinstance(parent, ast.FunctionDef):
            continue
        for node in ast.walk(parent):
            if adopts(node):
                sites.setdefault(parent.name, []).append(
                    [ast.unparse(argument) for argument in node.args]
                )
    # Every call must be attributed to exactly one function. Walking each
    # function separately counts a call inside a nested function twice and
    # a call outside any function not at all; the module has neither today,
    # and this is what fails if either arrives.
    assert len([node for node in ast.walk(module) if adopts(node)]) == sum(
        len(calls) for calls in sites.values()
    )
    assert {
        # The six #662 consolidated. Their set stays narrow.
        "_reconcile_generation": [[]],
        "claim_job": [[]],
        "renew_job": [[]],
        "complete_job": [["ProviderRecoveryError"]],
        "complete_stale_job": [[]],
        "release_target_hold": [[]],
        # Adopted with the rollback of every failure (#2594).
        "enqueue_jobs": [[]],
        # The ten this change adopted.
        "complete_missing_jobs": [["ProviderRecoveryError"]],
        "_complete": [["ProviderRecoveryError"]],
        "_record": [["ProviderRecoveryError"]],
        "_observe_failure": [["ProviderRecoveryError"]],
        # The wake on a source's answer (#2676).
        "_observe_answer": [["ProviderRecoveryError"]],
        "_claim_one": [["ProviderRecoveryError"]],
        "complete_exhausted_scope": [["ProviderRecoveryError"]],
        "complete_canary_failure": [["ProviderRecoveryError"]],
        "authorize_fanout": [["ProviderRecoveryError"]],
        "finish_fanout": [["ProviderRecoveryError"]],
        "interrupt_fanout": [["ProviderRecoveryError"]],
        # The one that also admits a positional row unpack.
        "complete_success": [["ProviderRecoveryError", "AttributeError"]],
    } == sites


def _full_store(directory: str) -> SQLiteProviderRecoveryStore:
    """Open a store whose database cannot grow by one more page.

    ``max_page_count`` produces the same ``SQLITE_FULL`` a full disk produces,
    and SQLite ends the transaction itself on that error rather than leaving it
    open.  That is the state the two inner handlers have to survive: by the
    time they run, the transaction they mean to abandon is already gone.  Tiny
    pages and maximum-length identities make the limit bite on the first write
    rather than on however much slack the last page happens to hold.
    """
    path = Path(directory) / "recovery.sqlite"
    prepared = sqlite3.connect(path, isolation_level=None)
    prepared.execute("PRAGMA page_size=512")
    prepared.execute("VACUUM")
    prepared.close()
    store = SQLiteProviderRecoveryStore.open(path)
    for index in range(60):
        store.record(
            ProviderRecovery(
                "c" * 60 + f"{index:04d}", "a" * 64, "s" * 64, 1, "waiting", 0, 1
            ),
            occurred_at=0,
        )
    pages = store._connection.execute("PRAGMA page_count").fetchone()[0]
    store._connection.execute(f"PRAGMA max_page_count={pages}")
    return store


# Pin the two write paths that abandon their transaction inline.
#
# ``_claim_one`` and ``_record`` keep a nested handler instead of the shared
# epilogue, so they need the same guard the shared one carries.  Without it
# the ``ROLLBACK`` they issue against an already-closed transaction raises,
# and that failure -- not the one that ended the transaction -- becomes the
# ``__cause__`` the operator reads.
def test_a_full_database_reports_the_disk_failure_from_a_claim() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _full_store(directory)
        with pytest.raises(ProviderRecoveryStoreError) as raised:
            store.claim_one(generation=1, now=10, token="t" * 128)
        assert isinstance(raised.value.__cause__, sqlite3.OperationalError)
        assert "database or disk is full" == str(raised.value.__cause__)
        assert not store._connection.in_transaction
        store.close()


def test_a_full_database_reports_the_disk_failure_from_a_record() -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = _full_store(directory)
        with pytest.raises(ProviderRecoveryStoreError) as raised:
            store.record(
                ProviderRecovery("z" * 64, "a" * 64, "s" * 64, 1, "waiting", 0, 1),
                occurred_at=1,
            )
        assert isinstance(raised.value.__cause__, sqlite3.OperationalError)
        assert "database or disk is full" == str(raised.value.__cause__)
        assert not store._connection.in_transaction
        store.close()


def _schema_page_count() -> int:
    """The pages a complete recovery schema occupies at 512-byte pages.

    Measured rather than written down, so the cap below stays one page short
    of what ``_CREATE`` needs however SQLite lays those pages out.
    """
    with tempfile.TemporaryDirectory() as directory:
        connection = sqlite3.connect(
            Path(directory) / "measure.sqlite", isolation_level=None
        )
        connection.execute("PRAGMA page_size=512")
        connection.execute("VACUUM")
        connection.execute("BEGIN IMMEDIATE")
        for statement in recovery_persistence._CREATE:
            connection.execute(statement)
        connection.execute("COMMIT")
        pages = connection.execute("PRAGMA page_count").fetchone()[0]
        connection.close()
    return cast(int, pages)


def test_a_full_database_reports_the_disk_failure_from_schema_creation() -> None:
    """The third site: ``open`` creates the schema on a disk with no room.

    ``open`` owns the connection it fails on, so the cap is applied as that
    connection is handed over rather than afterwards.  One page short of the
    measured schema makes the last statement raise ``SQLITE_FULL`` after the
    transaction has dirtied enough pages that SQLite abandons it itself; the
    unguarded ``ROLLBACK`` then raised ``cannot rollback - no transaction is
    active`` and buried the disk failure as ``__context__`` (#715).
    """
    limit = _schema_page_count() - 1
    connect = sqlite3.connect

    def _capped(
        database: Path,
        *,
        isolation_level: Literal["DEFERRED", "EXCLUSIVE", "IMMEDIATE"] | None,
        check_same_thread: bool,
        uri: bool = False,
    ) -> sqlite3.Connection:
        connection = connect(
            database,
            isolation_level=isolation_level,
            check_same_thread=check_same_thread,
            uri=uri,
        )
        connection.execute("PRAGMA page_size=512")
        connection.execute(f"PRAGMA max_page_count={limit}")
        return connection

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        with patch.object(sqlite3, "connect", _capped):
            with pytest.raises(ProviderRecoveryStoreError) as raised:
                SQLiteProviderRecoveryStore.open(path)

    assert "provider recovery database is unavailable or incompatible" == str(
        raised.value
    )
    assert isinstance(raised.value.__cause__, sqlite3.OperationalError)
    assert "database or disk is full" == str(raised.value.__cause__)


def test_a_rejected_claim_argument_still_abandons_its_open_transaction() -> None:
    """The other half of the guard: an open transaction is still rolled back.

    ``claim_one`` validates ``blocked_targets`` after ``BEGIN IMMEDIATE``,
    and the ``ProviderRecoveryStoreError`` it raises is caught by neither
    outer handler.  That makes the inner one load-bearing on exactly this
    path, so guarding it must not turn it off.
    """
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        store = SQLiteProviderRecoveryStore.open(path)
        with pytest.raises(ProviderRecoveryStoreError) as raised:
            store.claim_one(
                generation=1,
                now=10,
                token="owner",
                blocked_targets=frozenset({"x" * 65}),
            )
        assert "provider recovery claim is invalid" == str(raised.value)
        assert not store._connection.in_transaction
        store.close()


def test_a_committed_claim_survives_a_failure_building_its_return_value() -> None:
    """The recorded decision: the lease is kept, and it expires on its own."""

    def _reject(*_: object) -> ProviderRecovery:
        raise ProviderRecoveryError("row is not a valid recovery")

    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "recovery.sqlite"
        store = SQLiteProviderRecoveryStore.open(path)
        store.record(
            ProviderRecovery("google", "google_books", "books", 1, "waiting", 0, 1),
            occurred_at=0,
        )
        with patch.object(recovery_persistence, "ProviderRecovery", _reject):
            with pytest.raises(ProviderRecoveryStoreError) as raised:
                store.claim_one(generation=1, now=10, token="owner")
        assert isinstance(raised.value.__cause__, ProviderRecoveryError)
        assert ("checking", "owner") == store._connection.execute(
            "SELECT state,claim_token FROM provider_recovery_health"
        ).fetchone()
        assert not store._connection.in_transaction
        assert store.claim_one(generation=1, now=1_000, token="later") is not None
        store.close()


@pytest.mark.parametrize("populated", [False, True])
def test_actual_predecessor_schema_refuses_without_mutation(
    tmp_path: Path, populated: bool
) -> None:
    capsule = json.loads(
        Path("tests/fixtures/provider-recovery-predecessor-25e2a3b6.json").read_text()
    )
    assert capsule["source_sha"] == "25e2a3b604ec1d82e7ee100c6bc946cab859b37d"
    assert (
        hashlib.sha256(
            json.dumps(
                capsule["create"], ensure_ascii=False, separators=(",", ":")
            ).encode()
        ).hexdigest()
        == "d4dcb7582865390d7f2fc2af770aaef2f7cd2f0d2760ed4d95e9baca05e4439c"
    )
    path = tmp_path / "predecessor.sqlite"
    with sqlite3.connect(path) as connection:
        for statement in capsule["create"]:
            connection.execute(statement)
        if populated:
            connection.execute(
                "INSERT INTO provider_recovery_members VALUES('google','google_books','books')"
            )
            connection.execute(
                "INSERT INTO provider_recovery_health(connection,adapter,scope,generation,state,attempt,next_eligible_at) VALUES('google','google_books','books',1,'waiting',0,100)"
            )
            connection.execute(
                "INSERT INTO provider_recovery_events(connection,adapter,scope,generation,state,attempt,next_eligible_at,occurred_at) VALUES('google','google_books','books',1,'waiting',0,100,0)"
            )
    before = path.read_bytes()
    with pytest.raises(ProviderRecoveryStoreError, match="incompatible"):
        SQLiteProviderRecoveryStore.open(path)
    assert path.read_bytes() == before


def test_attempt_diagnostic_counts_one_shared_burst_and_survives_restart(
    tmp_path: Path,
) -> None:
    from mechanical_librarian.application.provider_recovery_evidence import (
        classify_provider_recovery_failure,
    )
    from mechanical_librarian.application.provider_retry_successor import (
        ProviderRetrySharedFailure,
    )

    path = tmp_path / "recovery.sqlite"
    store = _due_store(path, "books", "other")
    store.enqueue_jobs((_job("a"), replace(_job("b"), scope="other")), enqueued_at=0)
    calls = []

    def retry(*_args: object) -> None:
        calls.append(1)
        raise ProviderRetrySharedFailure(
            "burst_throttled",
            100,
            evidence=RecoveryAttemptEvidence("burst_throttled", 2, "observed"),
        )

    runner = ScopedProviderRecoveryRunner(
        store=store,
        generation=1,
        retry=retry,
        classify_failure=classify_provider_recovery_failure,
    )
    assert runner.run_one(now=1, token="owner").state == "waiting"
    assert runner.run_one(now=100, token="early").state == "idle"
    assert calls == [1]
    assert store._connection.execute(
        "SELECT outcome,job_attempt,physical_requests,request_count_status,state FROM provider_recovery_events WHERE job_attempt IS NOT NULL"
    ).fetchall() == [("burst_throttled", 0, 2, "observed", "checking")]
    assert store._connection.execute(
        "SELECT attempt FROM provider_recovery_jobs"
    ).fetchall() == [(0,), (0,)]
    store.close()
    store = SQLiteProviderRecoveryStore.open(path)
    assert store._connection.execute(
        "SELECT count(*),SUM(physical_requests) FROM provider_recovery_events WHERE job_attempt IS NOT NULL"
    ).fetchone() == (1, 2)
    store.close()


def test_activity_failure_reason_matches_latest_ordinary_health_and_uses_index(
    tmp_path: Path,
) -> None:
    path = tmp_path / "recovery.sqlite"
    store = SQLiteProviderRecoveryStore.open(path)
    store.observe_failure(
        connection="google",
        adapter="google_books",
        scope="books",
        generation=1,
        failure="burst_throttled",
        retry_after=100,
        now=0,
    )
    statements: list[str] = []
    store._connection.set_trace_callback(statements.append)
    assert store.activity_snapshot() == (
        {
            "state": "waiting",
            "next_eligible_at": 100,
            "affected_count": 1,
            "failure_reasons": ["burst_throttled"],
        },
    )
    query = next(statement for statement in statements if "group_concat" in statement)
    store._connection.set_trace_callback(None)
    plan = store._connection.execute("EXPLAIN QUERY PLAN " + query).fetchall()
    assert any("provider_recovery_events_scope_latest" in row[3] for row in plan)
    store._connection.execute(
        "INSERT INTO provider_recovery_events(connection,adapter,scope,generation,state,attempt,next_eligible_at,occurred_at) VALUES('google','google_books','books',1,'waiting',0,100,1)"
    )
    assert "failure_reasons" not in store.activity_snapshot()[0]
    store.close()
    with sqlite3.connect(path) as connection:
        connection.execute("DROP INDEX provider_recovery_events_scope_latest")
    with pytest.raises(ProviderRecoveryStoreError, match="incompatible"):
        SQLiteProviderRecoveryStore.open(path)


@pytest.mark.parametrize(
    "settlement",
    [
        "complete_canary_failure",
        "complete_exhausted_scope",
        "authorize_fanout",
        "complete_job",
        "interrupt_fanout",
    ],
)
def test_attempt_settlement_commit_failure_and_repeated_lease_append_nothing(
    tmp_path: Path, settlement: str
) -> None:
    store, proxy = _store_over(str(tmp_path), generation=1, commit_error=None)
    store.enqueue_jobs((_job("a"), _job("b")), enqueued_at=0)
    recovery = store.claim_one(generation=1, now=1, token="owner")
    assert recovery is not None
    job = store.claim_job(recovery=recovery, token="owner", now=1)
    assert job is not None
    if settlement in {"complete_job", "interrupt_fanout"}:
        recovery = store.authorize_fanout(
            job=job, recovery=recovery, token="owner", now=1
        )
        job = store.claim_job(recovery=recovery, token="owner", now=1)
        assert job is not None
    arguments = dict(
        job=job,
        recovery=recovery,
        token="owner",
        now=1,
        evidence=RecoveryAttemptEvidence("completed", 3, "observed"),
    )
    if settlement in {"complete_canary_failure", "interrupt_fanout"}:
        arguments.update(
            failure="transient",
            retry_after=None,
            evidence=RecoveryAttemptEvidence("transient", 3, "observed"),
        )
    if settlement == "complete_job":
        arguments["success"] = True
    before = tuple(proxy._connection.iterdump())
    proxy.commit_error = sqlite3.OperationalError("injected commit failure")
    with pytest.raises(ProviderRecoveryStoreError, match="unavailable"):
        getattr(store, settlement)(**arguments)
    assert not proxy.in_transaction
    assert tuple(proxy._connection.iterdump()) == before
    proxy.commit_error = None
    getattr(store, settlement)(**arguments)
    after = tuple(proxy._connection.iterdump())
    with pytest.raises(ProviderRecoveryStoreError):
        getattr(store, settlement)(**arguments)
    assert tuple(proxy._connection.iterdump()) == after
    assert proxy._connection.execute(
        "SELECT physical_requests FROM provider_recovery_events WHERE job_attempt IS NOT NULL ORDER BY sequence DESC LIMIT 1"
    ).fetchone() == (3,)
    store.close()


@pytest.mark.parametrize(
    "outcome,count,status",
    [
        ("private", 1, "observed"),
        ("completed", True, "observed"),
        ("completed", -1, "partial"),
        ("completed", 55, "observed"),
        ("completed", 1.0, "observed"),
        ("completed", None, "observed"),
        ("completed", 0, "unknown"),
        ("completed", 1, "private"),
    ],
)
def test_attempt_evidence_rejects_noncanonical_values(
    outcome: str, count: object, status: str
) -> None:
    with pytest.raises(ProviderRecoveryError):
        RecoveryAttemptEvidence(outcome, cast(int | None, count), status)


@pytest.mark.parametrize(
    "outcome,job_attempt,count,status",
    [
        ("private", None, None, None),
        (None, 1, 1, "observed"),
        ("completed", None, None, None),
        ("completed", 6, 1, "observed"),
        ("completed", 1, 55, "partial"),
        ("completed", 1, None, "observed"),
        ("completed", 1, 0, "unknown"),
        ("completed", 1, 0, None),
    ],
)
def test_event_ddl_rejects_invalid_diagnostic_combinations(
    tmp_path: Path,
    outcome: str | None,
    job_attempt: int | None,
    count: int | None,
    status: str | None,
) -> None:
    store = _due_store(tmp_path / "recovery.sqlite")
    with pytest.raises(sqlite3.IntegrityError):
        store._connection.execute(
            "INSERT INTO provider_recovery_events(connection,adapter,scope,generation,state,attempt,next_eligible_at,occurred_at,outcome,job_attempt,physical_requests,request_count_status) VALUES('google','google_books','books',1,'checking',1,NULL,1,?,?,?,?)",
            (outcome, job_attempt, count, status),
        )
    store.close()


@pytest.mark.parametrize("failure_point", ["commit", "clock", "retry"])
def test_fanout_fallback_preserves_only_current_invocation_accounting(
    tmp_path: Path, failure_point: str
) -> None:
    from mechanical_librarian.application.provider_recovery_evidence import (
        classify_provider_recovery_failure,
    )

    store, proxy = _store_over(str(tmp_path), generation=1, commit_error=None)
    store.enqueue_jobs(tuple(_job(member) for member in ("a", "b", "c")), enqueued_at=0)
    calls: list[str] = []
    clock_failure = False

    def retry(*args: object) -> RecoveryAttemptEvidence:
        nonlocal clock_failure
        job = cast(ProviderRecoveryJob, args[1])
        calls.append(job.member_id)
        if job.member_id == "c":
            if failure_point == "retry":
                raise RuntimeError("provider failed before returning evidence")
            if failure_point == "commit":
                proxy.commit_error = sqlite3.OperationalError("disk I/O error")
            else:
                clock_failure = True
        return RecoveryAttemptEvidence(
            "completed", 3 if job.member_id == "c" else 7, "observed"
        )

    def classify(error: Exception) -> tuple[str, int | None]:
        # Disarm the one-shot COMMIT fault only after the real store rolled back.
        if failure_point == "commit":
            assert isinstance(error, ProviderRecoveryStoreError)
            assert "ROLLBACK" in proxy.statements
            assert not proxy.in_transaction
            proxy.commit_error = None
        return classify_provider_recovery_failure(error)

    def clock() -> int:
        nonlocal clock_failure
        if clock_failure:
            clock_failure = False
            raise RuntimeError("clock unavailable")
        return 1

    runner = ScopedProviderRecoveryRunner(
        store=store, generation=1, retry=retry, classify_failure=classify, clock=clock
    )
    result = runner.run_one(now=1, token="owner")
    assert (result.state, result.fanout) == ("waiting", 1)
    assert calls == ["a", "b", "c"]
    expected = (
        ("transient", None, "unknown")
        if failure_point == "retry"
        else ("terminal_failure", 3, "observed")
    )
    assert proxy.execute(
        "SELECT outcome,physical_requests,request_count_status FROM provider_recovery_events WHERE job_attempt IS NOT NULL ORDER BY sequence"
    ).fetchall() == [
        ("completed", 7, "observed"),
        ("completed", 7, "observed"),
        expected,
    ]
    assert proxy.execute(
        "SELECT state,attempt FROM provider_recovery_jobs ORDER BY member_id"
    ).fetchall() == [("complete", 1), ("complete", 1), ("queued", 1)]
    assert proxy.execute(
        "SELECT state,next_eligible_at FROM provider_recovery_health"
    ).fetchone() == ("waiting", 14_401)
    store.close()


# Provider log events (#1299): one line per committed recovery-job transition.


def _recovery_events(capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in capsys.readouterr().err.splitlines()]


def _transitions(
    events: list[dict[str, object]],
) -> list[tuple[object, object, object]]:
    return [
        (
            {
                hashlib.sha256(f"primary\0books\0{member}".encode()).hexdigest()[
                    :16
                ]: member
                for member in ("canary", "sibling")
            }[cast(str, event["item_ref"]).removeprefix("item-")],
            event["transition"],
            event["outcome_class"],
        )
        for event in events
    ]


def _event_runner(
    store: SQLiteProviderRecoveryStore,
    failing: str | None,
    classification: tuple[str, int | None],
    clock: list[float],
) -> ScopedProviderRecoveryRunner:
    def retry(_, job: ProviderRecoveryJob, __) -> RecoveryAttemptEvidence:
        clock[0] += 1.5
        if job.member_id == failing:
            raise RuntimeError("private provider failure")
        return RecoveryAttemptEvidence("completed", 2, "observed")

    return ScopedProviderRecoveryRunner(
        store=store,
        generation=1,
        retry=retry,
        classify_failure=lambda _: classification,
        monotonic=lambda: clock[0],
    )


def test_a_settled_recovery_job_names_its_committed_transitions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store = _due_store(tmp_path / "recovery.sqlite")
    store.enqueue_jobs((_job("canary"), _job("sibling")), enqueued_at=0)
    clock = [100.0]

    assert "recovered" == (
        _event_runner(store, None, ("transient", None), clock).run_one(now=1).state
    )

    events = _recovery_events(capsys)
    store.close()
    assert [
        ("canary", "started", None),
        ("canary", "settled", "completed"),
        ("sibling", "started", None),
        ("sibling", "settled", "completed"),
    ] == _transitions(events)
    assert {
        "event": "provider_recovery_job",
        "level": "info",
        "adapter": "google_books",
        "provider": "google",
        "item_ref": "item-"
        + hashlib.sha256(b"primary\0books\0canary").hexdigest()[:16],
        "phase": "recovery",
        "lane_kind": None,
        "query_family": None,
        "outcome_class": "completed",
        "http_status": None,
        "elapsed_ms": 1500,
        "deadline_ms": None,
        "deadline_kind": None,
        "transition": "settled",
        "job_attempt": 1,
        "physical_requests": 2,
        "dispatch_reason": "blanket_scan",
    } == events[1]


@pytest.mark.parametrize(
    ("failing", "classification", "expected"),
    (
        ("canary", ("transient", None), [("canary", "failed", "transient")]),
        ("canary", ("terminal", None), [("canary", "failed", "terminal_failure")]),
        (
            "canary",
            ("stale", None),
            [
                ("canary", "stale", None),
                ("sibling", "started", None),
                ("sibling", "settled", "completed"),
            ],
        ),
        ("canary", ("target_held", None), [("canary", "held", None)]),
        (
            "sibling",
            ("transient", None),
            [
                ("canary", "settled", "completed"),
                ("sibling", "started", None),
                ("sibling", "failed", "transient"),
            ],
        ),
        (
            "sibling",
            ("terminal", None),
            [
                ("canary", "settled", "completed"),
                ("sibling", "started", None),
                ("sibling", "failed", "terminal_failure"),
            ],
        ),
        (
            "sibling",
            ("stale", None),
            [
                ("canary", "settled", "completed"),
                ("sibling", "started", None),
                ("sibling", "stale", None),
            ],
        ),
        (
            "sibling",
            ("target_held", None),
            [
                ("canary", "settled", "completed"),
                ("sibling", "started", None),
                ("sibling", "held", None),
            ],
        ),
    ),
    ids=(
        "canary_failed",
        "canary_exhausted",
        "canary_stale",
        "canary_held",
        "fanout_interrupted",
        "fanout_failed",
        "fanout_stale",
        "fanout_held",
    ),
)
def test_each_failed_stale_or_held_job_names_its_transition(
    failing: str,
    classification: tuple[str, int | None],
    expected: list[tuple[str, str, str | None]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = _due_store(tmp_path / "recovery.sqlite")
    store.enqueue_jobs((_job("canary"), _job("sibling")), enqueued_at=0)

    _event_runner(store, failing, classification, [100.0]).run_one(now=1)

    events = _recovery_events(capsys)
    store.close()
    assert [("canary", "started", None), *expected] == _transitions(events)
    assert all(
        event["level"] == ("warning" if event["transition"] == "failed" else "info")
        for event in events
    )


@pytest.mark.parametrize(
    ("settlement", "failing"),
    (("complete_canary_failure", "canary"), ("authorize_fanout", None)),
)
def test_a_settlement_the_store_refused_names_no_transition(
    settlement: str,
    failing: str | None,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An event follows only a store call that returned, so it is committed."""
    store = _due_store(tmp_path / "recovery.sqlite")
    store.enqueue_jobs((_job("canary"), _job("sibling")), enqueued_at=0)

    def refuse(**_: object) -> None:
        raise ProviderRecoveryStoreError("synthetic refusal")

    runner = _event_runner(store, failing, ("transient", None), [100.0])
    with patch.object(store, settlement, refuse):
        with pytest.raises(ProviderRecoveryStoreError):
            runner.run_one(now=1)

    events = _recovery_events(capsys)
    store.close()
    assert [("canary", "started", None)] == _transitions(events)


def _scoped_job(
    connection: str, adapter: str, scope: str, member_id: str, generation: int = 1
) -> ProviderRecoveryJob:
    return replace(
        _job(member_id),
        connection=connection,
        adapter=adapter,
        scope=scope,
        generation=generation,
    )


def test_throttling_snapshot_counts_each_unrecovered_row_and_its_reason(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    store.observe_failure(
        connection="google",
        adapter="google_books",
        scope="books",
        generation=1,
        failure="burst_throttled",
        now=10,
        retry_after=60,
    )
    store.observe_failure(
        connection="hardcover",
        adapter="hardcover",
        scope="books",
        generation=1,
        failure="authentication",
        now=10,
    )
    store.observe_failure(
        connection="open-library",
        adapter="open_library",
        scope="audio",
        generation=1,
        failure="transient",
        now=10,
    )
    store.record(
        ProviderRecovery("inventaire", "inventaire", "books", 1, "recovered", 0, None),
        occurred_at=10,
    )
    store.enqueue_jobs(
        tuple(
            _scoped_job("google", "google_books", "books", f"g{n}") for n in range(3)
        ),
        enqueued_at=10,
    )
    store.enqueue_jobs(
        (
            _scoped_job("google", "google_books", "books", "other", generation=2),
            _scoped_job("hardcover", "hardcover", "books", "h0"),
            _scoped_job("hardcover", "hardcover", "books", "h1"),
        ),
        enqueued_at=10,
    )
    before = store._connection.total_changes

    snapshot = store.throttling_snapshot()

    assert store._connection.total_changes == before
    assert not store._connection.in_transaction
    assert [
        {
            "connection": "open-library",
            "adapter": "open_library",
            "scope": "audio",
            "state": "waiting",
            "next_eligible_at": 7_210,
            "reason": "transient",
            "deferred": 0,
            "waiting_since": 10,
        },
        {
            "connection": "google",
            "adapter": "google_books",
            "scope": "books",
            "state": "waiting",
            "next_eligible_at": 70,
            "reason": "burst_throttled",
            "deferred": 3,
            "waiting_since": 10,
        },
        {
            "connection": "hardcover",
            "adapter": "hardcover",
            "scope": "books",
            "state": "dormant",
            "next_eligible_at": None,
            "reason": "authentication",
            "deferred": 2,
            "waiting_since": 10,
        },
    ] == list(snapshot)
    # A completed job is no longer deferred.
    store._connection.execute(
        "UPDATE provider_recovery_jobs SET state='complete' WHERE member_id='g0'"
    )
    assert [0, 2, 2] == [row["deferred"] for row in store.throttling_snapshot()]
    store.close()


def test_throttling_reason_is_the_latest_outcome_of_the_current_episode(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    for failure, now in (("burst_throttled", 10), ("quota_exhausted", 20)):
        store.observe_failure(
            connection="google",
            adapter="google_books",
            scope="books",
            generation=1,
            failure=failure,
            now=now,
            retry_after=3_600,
        )
    ((row),) = store.throttling_snapshot()
    assert ("quota_exhausted", 3_620) == (row["reason"], row["next_eligible_at"])
    # A recorded outcome names the episode even once it no longer describes
    # the health row exactly (#1367).
    store._connection.execute(
        "INSERT INTO provider_recovery_events(connection,adapter,scope,generation,state,"
        "attempt,next_eligible_at,occurred_at,outcome) VALUES('google','google_books',"
        "'books',1,'waiting',3,99,30,'rate_limited')"
    )
    ((row),) = store.throttling_snapshot()
    assert row["reason"] == "rate_limited"
    store.close()


_DAY = 86_400


def _fail(
    store: SQLiteProviderRecoveryStore,
    failure: str,
    now: int,
    retry_after: int | None = None,
) -> None:
    store.observe_failure(
        connection="google",
        adapter="google_books",
        scope="books",
        generation=1,
        failure=failure,
        now=now,
        retry_after=retry_after,
    )


def _waiting_since(store: SQLiteProviderRecoveryStore) -> list[object]:
    return [row["waiting_since"] for row in store.throttling_snapshot()]


def _recover(store: SQLiteProviderRecoveryStore, now: int) -> None:
    store.enqueue_jobs((_job(f"r{now}"),), enqueued_at=now)
    claimed = store.claim_one(generation=1, now=now + _DAY, token="owner")
    assert claimed is not None
    canary = store.claim_job(recovery=claimed, token="owner", now=now + _DAY)
    assert canary is not None
    store.complete_job(
        recovery=claimed, job=canary, token="owner", now=now + _DAY, success=True
    )
    store.complete_success(token="owner", recovery=claimed, now=now + _DAY)
    assert () == store.throttling_snapshot()


def _retry_now_view(
    path: Path,
    failure: str | None,
    *members: str,
    failures: Mapping[str, str] | None = None,
    other: tuple[str, ...] = (),
) -> tuple[tuple[str, int, bool], dict[str, object]]:
    """Press Retry now over waiting lookups, run it out, and read the view.

    ``failures`` names the failure of single lookups; ``other`` names lookups
    of a second connection of the same source.
    """
    store = SQLiteProviderRecoveryStore.open(path)
    _fail(store, "transient", 0)
    jobs = tuple(_job(member) for member in members)
    if other:
        store.observe_failure(
            connection="other",
            adapter="google_books",
            scope="books",
            generation=1,
            failure="transient",
            now=0,
            retry_after=None,
        )
        jobs += tuple(replace(_job(member), connection="other") for member in other)
    store.enqueue_jobs(jobs, enqueued_at=0)
    # Retry now raises the generation; the waiting jobs move into it.
    assert len({job.connection for job in jobs}) == store.reconcile_generation(
        generation=2, now=10
    )
    raised: list[str] = []

    def retry(_: object, job: ProviderRecoveryJob, *__: object) -> None:
        cause = (failures or {}).get(job.member_id, failure)
        if cause is not None:
            raised.append(cause)
            raise RuntimeError("synthetic failure")

    runner = ScopedProviderRecoveryRunner(
        store=store,
        generation=2,
        retry=retry,
        classify_failure=lambda _: (raised[-1], None),
        clock=lambda: 10,
    )
    run = runner.run_one(now=10, token="owner")
    while runner.run_one(now=10, token="owner").state != "idle":
        pass
    view = provider_throttling_view(
        store.throttling_snapshot(), {}, 2, "available", store.answered_sources()
    )
    store.close()
    return (run.state, run.fanout, run.settled), view


def test_a_source_reads_as_untried_until_each_of_its_connections_is_retried(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    jobs = {
        name: replace(_job(f"m-{name}"), connection=name)
        for name in ("google", "google-two")
    }
    for name, job in jobs.items():
        store.observe_failure(
            connection=name,
            adapter="google_books",
            scope="books",
            generation=1,
            failure="transient",
            now=1_000,
        )
        store.enqueue_jobs((job,), enqueued_at=1_000, outcomes={job: "transient"})

    def entry() -> tuple[object, ...]:
        ((item),) = cast(
            "list[dict[str, object]]",
            provider_throttling_view(store.throttling_snapshot(), {}, 2, "available")[
                "entries"
            ],
        )
        return item["state"], item["reasons"], item["deferred"], item["untried"]

    assert ("waiting", ["transient"], 2, False) == entry()
    # Retry now: neither connection has an outcome in the raised generation.
    assert 2 == store.reconcile_generation(generation=2, now=2_000)
    assert ("waiting", [], 2, True) == entry()
    for tried, (state, untried) in enumerate(
        (("waiting", True), ("waiting", False)), start=1
    ):
        claimed = store.claim_one(generation=2, now=2_000, token="owner")
        assert claimed is not None
        canary = store.claim_job(recovery=claimed, token="owner", now=2_000)
        assert canary is not None
        store.complete_canary_failure(
            job=canary,
            token="owner",
            recovery=claimed,
            now=2_001,
            failure="transient",
            retry_after=None,
        )
        # One connection failed while the other still awaits its first retry:
        # the entry already reads waiting with a reason and both lookups.
        assert (state, ["transient"], 2, untried) == entry(), tried
    store.close()


def test_a_retry_whose_lookups_all_went_stale_does_not_read_as_answered(
    tmp_path: Path,
) -> None:
    """A retry whose waiting lookups all went stale closes the scope with no
    provider answer; the view must not read the same as one that was answered
    (#1494)."""
    stale_run, stale = _retry_now_view(tmp_path / "stale.sqlite", "stale", "a", "b")
    one_run, one = _retry_now_view(tmp_path / "one.sqlite", None, "a")
    two_run, two = _retry_now_view(tmp_path / "two.sqlite", None, "a", "b")
    assert [("recovered", 0, True), ("recovered", 0, True), ("recovered", 1, True)] == [
        stale_run,
        one_run,
        two_run,
    ]
    assert stale != two
    nothing = {"generation": 2, "retry": "available", "entries": []}
    source = {"library": "books", "adapter": "google_books"}
    assert {**nothing, "answered": []} == stale
    assert {**nothing, "answered": [source]} == one == two


_NOTHING_WAITING = {"generation": 2, "retry": "available", "entries": []}
_BOOKS = {"library": "books", "adapter": "google_books"}


@pytest.mark.parametrize(
    ("failures", "other", "answered"),
    [
        # One lookup answered and two went stale.
        ({"b": "stale", "c": "stale"}, (), []),
        # One lookup answered and one ended in a terminal failure.
        ({"b": "terminal_failure"}, (), []),
        # One connection answered; every lookup of the other went stale.
        ({"x": "stale", "y": "stale"}, ("x", "y"), []),
        # Every lookup of both connections answered.
        ({}, ("x", "y"), [_BOOKS]),
    ],
)
def test_a_source_reads_as_answered_only_when_every_lookup_was(
    tmp_path: Path,
    failures: dict[str, str],
    other: tuple[str, ...],
    answered: list[dict[str, str]],
) -> None:
    """Nothing waits after any of these retries, so only ``answered`` tells a
    source whose lookups all got an answer from one where some were dropped or
    failed (#1494)."""
    _, view = _retry_now_view(
        tmp_path / "mixed.sqlite", None, "a", "b", "c", failures=failures, other=other
    )
    assert {**_NOTHING_WAITING, "answered": answered} == view


def test_answered_sources_stop_at_the_cap_and_leave_the_rest_unnamed(
    tmp_path: Path,
) -> None:
    """A source past the cap is left out, so the reader cannot take the
    truncated list for proof that it was answered (#1494)."""
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    scopes = [f"library-{index:03d}" for index in range(257)]
    for scope in scopes:
        store.observe_failure(
            connection="google",
            adapter="google_books",
            scope=scope,
            generation=1,
            failure="transient",
            now=0,
            retry_after=None,
        )
    store.enqueue_jobs(
        tuple(replace(_job("a"), scope=scope) for scope in scopes), enqueued_at=0
    )
    with store._connection:
        store._connection.execute("UPDATE provider_recovery_jobs SET state='complete'")
    answered = store.answered_sources()
    store.close()
    assert [(scope, "google_books") for scope in scopes[:256]] == list(answered)


def test_the_throttling_read_takes_the_snapshot_before_the_answered_sources() -> None:
    """A lookup answered between the two reads then shows as answered and no
    longer waiting, never as still waiting and missing from ``answered``."""
    reads: list[str] = []

    class Recovery:
        def throttling_snapshot(self) -> tuple[dict[str, object], ...]:
            reads.append("snapshot")
            return ()

        def answered_sources(self) -> tuple[tuple[str, str], ...]:
            reads.append("answered")
            return (("books", "google_books"),)

    view = _provider_throttling_reader(
        cast("SQLiteProviderRecoveryStore", Recovery()),
        cast(
            "ApplicationConfiguration",
            SimpleNamespace(providers=(), libraries=(), provider_recovery_generation=2),
        ),
        {},
        "available",
    )()
    assert ["snapshot", "answered"] == reads
    assert {**_NOTHING_WAITING, "answered": [_BOOKS]} == view


def test_waiting_since_is_the_first_event_of_the_current_wait(tmp_path: Path) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _fail(store, "transient", 1_000)
    assert [1_000] == _waiting_since(store)
    # A later failure in the same episode keeps the clock.
    _fail(store, "transient", 5_000)
    assert [1_000] == _waiting_since(store)
    # A recovery closes the episode; the next failure starts the clock again.
    _recover(store, 6_000)
    _fail(store, "transient", 100_000)
    assert [100_000] == _waiting_since(store)
    store.close()


def test_waiting_since_ignores_a_daily_quota_wait(tmp_path: Path) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _fail(store, "burst_throttled", 1_000, retry_after=60)
    _fail(store, "quota_exhausted", 1_100, retry_after=3_600)
    assert [None] == _waiting_since(store)
    claimed = store.claim_one(generation=1, now=4_800, token="owner")
    assert claimed is not None
    # A claim appends no scope event: the quota wait has not been followed yet.
    assert [None] == _waiting_since(store)
    store.complete(
        token="owner",
        recovery=claimed,
        now=4_800,
        failure="burst_throttled",
        retry_after=60,
    )
    # The first attempt after the wait settles and starts the clock.
    assert [4_800] == _waiting_since(store)
    store.close()


def test_waiting_since_ignores_a_report_published_during_a_daily_quota_wait(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _fail(store, "quota_exhausted", 1_100, retry_after=86_400)
    # A publication names its outcome by copying the health unchanged: the
    # quota wait goes on, so the clock has not started.
    assert 1 == store.enqueue_jobs(
        (_job("a"),), enqueued_at=1_200, outcomes={_job("a"): "transient"}
    )
    ((row),) = store.throttling_snapshot()
    assert (87_500, None) == (row["next_eligible_at"], row["waiting_since"])
    claimed = store.claim_one(generation=1, now=87_500, token="owner")
    assert claimed is not None
    store.complete(token="owner", recovery=claimed, now=87_500, failure="transient")
    assert [87_500] == _waiting_since(store)
    store.close()


def test_waiting_since_keeps_the_wait_when_an_earlier_quota_report_is_published(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _fail(store, "quota_exhausted", 100, retry_after=1_000)
    claimed = store.claim_one(generation=1, now=1_100, token="owner")
    assert claimed is not None
    store.complete(token="owner", recovery=claimed, now=1_100, failure="transient")
    ((before),) = store.throttling_snapshot()
    assert 1_100 == before["waiting_since"]
    # The quota wait is over. A report that met the quota earlier is published
    # now and copies the health unchanged: it defers nothing, so the wait that
    # followed the quota wait keeps its start.
    assert 1 == store.enqueue_jobs(
        (_job("a"),), enqueued_at=1_200, outcomes={_job("a"): "quota_exhausted"}
    )
    ((after),) = store.throttling_snapshot()
    assert (before["next_eligible_at"], 1_100) == (
        after["next_eligible_at"],
        after["waiting_since"],
    )
    # A real quota deferral after it still stops the clock.
    _fail(store, "quota_exhausted", 1_300, retry_after=_DAY)
    ((deferred),) = store.throttling_snapshot()
    assert (1_300 + _DAY, None) == (
        deferred["next_eligible_at"],
        deferred["waiting_since"],
    )
    store.close()


def test_waiting_since_restarts_with_retry_now_and_survives_a_restart(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _fail(store, "transient", 1_000)
    assert 1 == store.reconcile_generation(generation=2, now=9_000)
    assert [9_000] == _waiting_since(store)
    assert 0 == store.reconcile_generation(generation=2, now=10_000)
    store.close()
    reopened = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    assert 0 == reopened.reconcile_generation(generation=2, now=11_000)
    assert [9_000] == _waiting_since(reopened)
    reopened.close()


def test_waiting_since_without_the_recovery_floor_would_keep_the_old_episode(
    tmp_path: Path,
) -> None:
    """Negative control: the recovery floor is what resets the clock."""
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _fail(store, "transient", 1_000)
    _recover(store, 6_000)
    _fail(store, "transient", 100_000)
    floor = "(f.state='recovered' OR f.outcome='quota_exhausted')"
    calls: list[str] = []
    connection = store._connection

    class _NoRecoveryFloor:
        def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
            calls.append(sql)
            return connection.execute(
                sql.replace(floor, "(f.outcome='quota_exhausted')"), *args
            )

    store._connection = cast("sqlite3.Connection", _NoRecoveryFloor())
    try:
        assert [1_000] == _waiting_since(store)
    finally:
        store._connection = connection
    assert floor in calls[-1]
    assert [100_000] == _waiting_since(store)
    store.close()


def test_waiting_since_rejects_a_value_outside_the_timestamp_range(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _fail(store, "transient", 1_000)
    connection = store._connection

    class _Corrupt:
        def execute(self, sql: str, *args: object) -> object:
            rows = connection.execute(sql, *args).fetchall()
            return SimpleNamespace(fetchall=lambda: [(*rows[0][:7], -1)])

    store._connection = cast("sqlite3.Connection", _Corrupt())
    try:
        with pytest.raises(ProviderRecoveryStoreError):
            store.throttling_snapshot()
    finally:
        store._connection = connection
    store.close()


_BASE_THROTTLING_READ = (
    "SELECT h.connection,h.adapter,h.scope,h.state,h.next_eligible_at,("
    "SELECT CASE WHEN state='recovered' THEN NULL ELSE outcome END "
    "FROM provider_recovery_events INDEXED BY provider_recovery_events_scope_latest "
    "WHERE connection=h.connection AND adapter=h.adapter AND scope=h.scope "
    "AND generation=h.generation AND job_attempt IS NULL "
    "AND (outcome IS NOT NULL OR state='recovered') ORDER BY sequence DESC LIMIT 1),"
    "(SELECT count(*) FROM provider_recovery_jobs j WHERE j.connection=h.connection "
    "AND j.adapter=h.adapter AND j.scope=h.scope AND j.generation=h.generation "
    "AND j.state IN ('queued','running')) "
    "FROM provider_recovery_health h "
    "WHERE h.state!='recovered' ORDER BY h.scope,h.adapter,h.connection LIMIT 4096"
)


def _episode_events(shape: str, count: int) -> list[tuple[str, int | None, str | None]]:
    events: list[tuple[str, int | None, str | None]] = []
    for n in range(count):
        if shape == "outcome_each_failure":
            events.append(
                ("checking", None, None)
                if n % 2 == 0
                else ("waiting", 9_999, "burst_throttled")
            )
        elif shape == "outcome_first_only":
            events.append(
                ("waiting", 9_999, "burst_throttled")
                if n == 0
                else ("checking", None, None)
                if n % 2
                else ("waiting", 9_999, None)
            )
        elif shape == "no_outcome":
            events.append(("waiting", 9_999, None))
        elif shape == "quota_wait":
            events.append(("waiting", 9_999, "quota_exhausted"))
        elif shape == "quota_published_late":
            events.append(
                ("waiting", 5_000, "quota_exhausted")
                if n == 0
                else ("checking", None, None)
                if n == 1
                else ("waiting", 9_999, None if n == 2 else "quota_exhausted")
            )
        else:
            events.append(
                ("recovered", None, None)
                if n % 20 == 0
                else ("checking", None, None)
                if n % 2
                else ("waiting", 9_999, "burst_throttled")
            )
    return events


def _throttled_store(
    path: Path, shape: str, scopes: int = 32, events: int = 3_000
) -> SQLiteProviderRecoveryStore:
    store = SQLiteProviderRecoveryStore.open(path)
    connection = store._connection
    connection.execute("BEGIN")
    for index in range(scopes):
        scope = f"s{index:03d}"
        connection.execute(
            "INSERT INTO provider_recovery_members VALUES('google','google_books',?)",
            (scope,),
        )
        connection.execute(
            "INSERT INTO provider_recovery_health(connection,adapter,scope,generation,"
            "state,attempt,next_eligible_at) VALUES('google','google_books',?,1,"
            "'waiting',1,99999)",
            (scope,),
        )
        connection.executemany(
            "INSERT INTO provider_recovery_events(connection,adapter,scope,generation,"
            "state,attempt,next_eligible_at,occurred_at,outcome) "
            "VALUES('google','google_books',?,1,?,?,?,?,?)",
            [
                (scope, state, 0 if state == "recovered" else 1, due, at, outcome)
                for at, (state, due, outcome) in enumerate(
                    _episode_events(shape, events)
                )
            ],
        )
    connection.execute("COMMIT")
    return store


def _throttling_statement(store: SQLiteProviderRecoveryStore) -> str:
    seen: list[str] = []
    connection = store._connection

    class _Recording:
        def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
            seen.append(sql)
            return connection.execute(sql, *args)

    store._connection = cast("sqlite3.Connection", _Recording())
    try:
        store.throttling_snapshot()
    finally:
        store._connection = connection
    return seen[-1]


def _vm_steps(connection: sqlite3.Connection, sql: str) -> int:
    steps = [0]

    def tick() -> int:
        steps[0] += 1
        return 0

    connection.set_progress_handler(tick, 1)
    try:
        connection.execute(sql).fetchall()
    finally:
        connection.set_progress_handler(None, 1)
    return steps[0]


def test_throttling_read_walks_each_episode_through_its_index_at_bounded_cost(
    tmp_path: Path,
) -> None:
    """Dry proof 2' (Amendment 2): 32 scopes of 3,000 scope events each."""
    worst = _throttled_store(tmp_path / "worst.sqlite", "outcome_first_only")
    base_worst = _vm_steps(worst._connection, _BASE_THROTTLING_READ)
    worst.close()
    for shape in (
        "outcome_each_failure",
        "outcome_first_only",
        "no_outcome",
        "recovering",
    ):
        store = _throttled_store(tmp_path / f"{shape}.sqlite", shape)
        statement = _throttling_statement(store)
        plan = [
            row[3]
            for row in store._connection.execute(
                "EXPLAIN QUERY PLAN " + statement
            ).fetchall()
        ]
        index = "USING INDEX provider_recovery_events_scope_latest"
        assert any(line.startswith("SEARCH e ") and index in line for line in plan)
        assert any(line.startswith("SEARCH f ") and index in line for line in plan)
        assert any(line.startswith("SEARCH p ") and index in line for line in plan)
        assert _vm_steps(store._connection, statement) <= 2.1 * base_worst, shape
        store.close()


def test_throttling_read_stays_bounded_through_reports_published_in_a_quota_wait(
    tmp_path: Path,
) -> None:
    """Each report that meets the quota writes two events repeating the health."""
    real = SQLiteProviderRecoveryStore.open(tmp_path / "real.sqlite")
    _fail(real, "quota_exhausted", 100, retry_after=_DAY)
    for index in range(1, 4):
        _fail(real, "quota_exhausted", 100 + index, retry_after=_DAY - index)
        assert 1 == real.enqueue_jobs(
            (_job(f"m{index}"),),
            enqueued_at=100 + index,
            outcomes={_job(f"m{index}"): "quota_exhausted"},
        )
    assert [("waiting", 0, 100 + _DAY, "quota_exhausted")] * 7 == (
        real._connection.execute(
            "SELECT state,attempt,next_eligible_at,outcome "
            "FROM provider_recovery_events ORDER BY sequence"
        ).fetchall()
    )
    assert [None] == _waiting_since(real)
    real.close()
    worst = _throttled_store(tmp_path / "worst.sqlite", "outcome_first_only")
    base_worst = _vm_steps(worst._connection, _BASE_THROTTLING_READ)
    worst.close()
    # The same run at the gate's size, and one published into a later wait.
    for shape, since in (("quota_wait", None), ("quota_published_late", 1)):
        store = _throttled_store(tmp_path / f"{shape}.sqlite", shape)
        assert [since] * 32 == _waiting_since(store)
        statement = _throttling_statement(store)
        assert _vm_steps(store._connection, statement) <= 2.1 * base_worst, shape
        store.close()


def _throttle_reasons(
    store: SQLiteProviderRecoveryStore,
) -> list[tuple[object, object]]:
    return [(row["state"], row["reason"]) for row in store.throttling_snapshot()]


def _observe_burst(store: SQLiteProviderRecoveryStore, now: int = 0) -> None:
    store.observe_failure(
        connection="google",
        adapter="google_books",
        scope="books",
        generation=1,
        failure="burst_throttled",
        now=now,
        retry_after=60,
    )


def test_throttling_reason_survives_an_enqueue_first_checking_and_retry(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    # A replayed package enrols the scope before any observation: no reason.
    store.enqueue_jobs((_job("a"), _job("b")), enqueued_at=0)
    assert [("waiting", None)] == _throttle_reasons(store)
    _observe_burst(store)
    assert [("waiting", "burst_throttled")] == _throttle_reasons(store)
    claimed = store.claim_one(generation=1, now=100, token="owner")
    assert claimed is not None
    assert [("checking", "burst_throttled")] == _throttle_reasons(store)
    # A canary that cannot run reschedules without recording an outcome.
    store.complete(
        token="owner",
        recovery=claimed,
        now=100,
        failure="burst_throttled",
        retry_after=60,
    )
    assert [("waiting", "burst_throttled")] == _throttle_reasons(store)
    store.close()


def test_throttling_reason_survives_fanout_and_its_finish(tmp_path: Path) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _observe_burst(store)
    store.enqueue_jobs((_job("a"), _job("b")), enqueued_at=0)
    claimed = store.claim_one(generation=1, now=100, token="owner")
    assert claimed is not None
    canary = store.claim_job(recovery=claimed, token="owner", now=100)
    assert canary is not None
    fanout = store.authorize_fanout(
        job=canary, token="owner", recovery=claimed, now=100
    )
    assert [("fanout", "burst_throttled")] == _throttle_reasons(store)
    # A later enrolment keeps the scope waiting after the cohort drains.
    store.enqueue_jobs((_job("c"),), enqueued_at=100)
    member = store.claim_job(recovery=fanout, token="owner", now=100)
    assert member is not None
    store.complete_job(
        recovery=fanout, job=member, token="owner", now=100, success=True
    )
    assert (
        "waiting" == store.finish_fanout(recovery=fanout, token="owner", now=100).state
    )
    assert [("waiting", "burst_throttled")] == _throttle_reasons(store)
    store.close()


def test_throttling_reason_survives_exhaustion_reopen_and_same_generation_reconcile(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _observe_burst(store)
    store.enqueue_jobs((_job("a"),), enqueued_at=0)
    claimed = store.claim_one(generation=1, now=100, token="owner")
    assert claimed is not None
    canary = store.claim_job(recovery=claimed, token="owner", now=100)
    assert canary is not None
    store.complete_exhausted_scope(job=canary, token="owner", recovery=claimed, now=100)
    assert [("exhausted", "burst_throttled")] == _throttle_reasons(store)
    # An exhausted scope reopened by a new enrolment is the same episode.
    store.enqueue_jobs((_job("z"),), enqueued_at=200)
    assert [("waiting", "burst_throttled")] == _throttle_reasons(store)
    # A boot at the same generation reconciles nothing and keeps the reason.
    assert 0 == store.reconcile_generation(generation=1, now=300)
    assert [("waiting", "burst_throttled")] == _throttle_reasons(store)
    # Retry now raises the generation, which starts a new episode.
    assert 1 == store.reconcile_generation(generation=2, now=300)
    assert [("waiting", None)] == _throttle_reasons(store)
    store.close()


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("exhausted", "exhausted"),
        ("waiting", "waiting"),
        ("checking", "exhausted"),
        ("dormant", "waiting"),
    ],
)
def test_retry_now_keeps_a_jobless_scope_open_to_a_later_throttle(
    tmp_path: Path, before: str, after: str
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    if before == "dormant":
        store.observe_failure(
            connection="google",
            adapter="google_books",
            scope="books",
            generation=1,
            failure="authentication",
            now=0,
        )
    else:
        _observe_burst(store)
    if before in {"exhausted", "checking"}:
        claimed = store.claim_one(generation=1, now=100, token="owner")
        assert claimed is not None
        if before == "exhausted":
            assert store.complete_missing_jobs(token="owner", recovery=claimed, now=100)
    assert [before] == [item.state for item in store.snapshot()]
    # Retry now with nothing outstanding keeps what a later enrolment reopens.
    assert 1 == store.reconcile_generation(generation=2, now=200)
    assert [(2, after)] == [(item.generation, item.state) for item in store.snapshot()]
    late = replace(_job("late"), generation=2)
    store.enqueue_jobs((late,), enqueued_at=300, outcomes={late: "burst_throttled"})
    assert [("waiting", "burst_throttled")] == _throttle_reasons(store)
    assert "dormant" not in [row["state"] for row in store.activity_snapshot()]
    claimed = store.claim_one(generation=2, now=300, token="next")
    assert claimed is not None
    assert [("checking", "burst_throttled")] == _throttle_reasons(store)
    store.close()


def test_throttling_reason_survives_missing_jobs_and_ends_at_recovery(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _observe_burst(store)
    claimed = store.claim_one(generation=1, now=100, token="owner")
    assert claimed is not None
    missing = store.complete_missing_jobs(token="owner", recovery=claimed, now=100)
    assert missing is not None
    assert [("exhausted", "burst_throttled")] == _throttle_reasons(store)
    store.close()
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovered.sqlite")
    _observe_burst(store)
    store.enqueue_jobs((_job("a"),), enqueued_at=0)
    claimed = store.claim_one(generation=1, now=100, token="owner")
    assert claimed is not None
    canary = store.claim_job(recovery=claimed, token="owner", now=100)
    assert canary is not None
    store.complete_job(
        recovery=claimed, job=canary, token="owner", now=100, success=True
    )
    store.complete_success(token="owner", recovery=claimed, now=100)
    assert [] == _throttle_reasons(store)
    # Reopening a recovered scope starts an episode with no outcome yet.
    store.enqueue_jobs((_job("y"),), enqueued_at=200)
    assert [("waiting", None)] == _throttle_reasons(store)
    store.close()


def _scope_events(store: SQLiteProviderRecoveryStore) -> list[tuple[object, ...]]:
    return store._connection.execute(
        "SELECT scope,generation,state,attempt,next_eligible_at,occurred_at,outcome "
        "FROM provider_recovery_events WHERE job_attempt IS NULL ORDER BY sequence"
    ).fetchall()


def test_an_enqueue_outcome_names_the_episode_once_without_moving_its_health(
    tmp_path: Path,
) -> None:
    plain = SQLiteProviderRecoveryStore.open(tmp_path / "plain.sqlite")
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    job = _job("a")
    assert 1 == plain.enqueue_jobs((job,), enqueued_at=0)
    assert 1 == store.enqueue_jobs(
        (job,), enqueued_at=0, outcomes={job: "rate_limited"}
    )
    health = "SELECT * FROM provider_recovery_health"
    assert plain._connection.execute(health).fetchall() == (
        store._connection.execute(health).fetchall()
    )
    assert [
        ("books", 1, "waiting", 1, 7_200, 0, None),
        ("books", 1, "waiting", 1, 7_200, 0, "rate_limited"),
    ] == _scope_events(store)
    assert [("waiting", "rate_limited")] == _throttle_reasons(store)
    # Activity names the same reason the throttling notice does.
    assert ["rate_limited"] == store.activity_snapshot()[0]["failure_reasons"]
    # A replayed registration of the same package appends nothing.
    assert 0 == store.enqueue_jobs(
        (job,), enqueued_at=5, outcomes={job: "rate_limited"}
    )
    assert 2 == len(_scope_events(store))
    store.close()
    plain.close()
    reopened = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    assert [("waiting", "rate_limited")] == _throttle_reasons(reopened)
    reopened.close()


def test_an_enqueue_outcome_copies_health_that_moved_on_and_skips_another_generation(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _observe_burst(store)
    claimed = store.claim_one(generation=1, now=100, token="owner")
    assert claimed is not None
    job = _job("b")
    store.enqueue_jobs((job,), enqueued_at=100, outcomes={job: "quota_exhausted"})
    # The copy is the leased row exactly; the lease itself is untouched.
    assert ("books", 1, "checking", 0, None, 100, "quota_exhausted") == (
        _scope_events(store)[-1]
    )
    assert ("checking", 0, None, "owner") == store._connection.execute(
        "SELECT state,attempt,next_eligible_at,claim_token FROM provider_recovery_health"
    ).fetchone()
    assert [("checking", "quota_exhausted")] == _throttle_reasons(store)
    store.complete(token="owner", recovery=claimed, now=100, failure="transient")
    assert 1 == store.reconcile_generation(generation=2, now=200)
    before = _scope_events(store)
    stale = _job("c")
    store.enqueue_jobs((stale,), enqueued_at=300, outcomes={stale: "rate_limited"})
    assert before == _scope_events(store)
    assert [("waiting", None)] == _throttle_reasons(store)
    store.close()


def test_an_enqueue_outcome_leaves_a_dormant_credential_scope_alone(
    tmp_path: Path,
) -> None:
    from mechanical_librarian.application.review_application import (
        provider_throttling_view,
    )

    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    store.observe_failure(
        connection="google",
        adapter="google_books",
        scope="books",
        generation=1,
        failure="authentication",
        now=0,
    )
    before = _scope_events(store)
    job = _job("a")
    assert 1 == store.enqueue_jobs((job,), enqueued_at=10, outcomes={job: "transient"})
    assert before == _scope_events(store)
    rows = store.throttling_snapshot()
    assert [("dormant", "authentication")] == _throttle_reasons(store)
    view = provider_throttling_view(rows, {"google": True}, 1, "available")
    assert [(["authentication"], "check_api_key")] == [
        (entry["reasons"], entry["remedy"])
        for entry in cast("list[dict[str, object]]", view["entries"])
    ]
    store.close()


class _OutcomeText(str):
    pass


@pytest.mark.parametrize(
    "outcomes",
    (
        lambda job: {job: "authentication"},
        lambda job: {job: "completed"},
        lambda job: {job: "429 Too Many Requests"},
        lambda job: {_job("other"): "rate_limited"},
        lambda job: [(job, "rate_limited")],
        lambda job: MappingProxyType({job: "rate_limited"}),
        lambda job: {job: ["rate_limited"]},
        lambda job: {job: _OutcomeText("rate_limited")},
    ),
    ids=(
        "credential",
        "attempt-outcome",
        "message",
        "foreign-job",
        "not-a-mapping",
        "mapping-subclass",
        "unhashable-value",
        "str-subclass",
    ),
)
def test_enqueue_outcomes_are_typed_non_terminal_failures_of_their_own_jobs(
    tmp_path: Path, outcomes
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    job = _job("a")
    with pytest.raises(ProviderRecoveryStoreError, match="jobs are invalid"):
        store.enqueue_jobs((job,), enqueued_at=0, outcomes=outcomes(job))
    assert [] == _scope_events(store)
    store.close()


@pytest.mark.parametrize(
    ("audio", "status", "expected"),
    (
        (False, ProviderStatus.RATE_LIMITED, ["rate_limited"]),
        (False, ProviderStatus.UNAVAILABLE, ["transient"]),
        (False, ProviderStatus.AUTHENTICATION, []),
        (True, ProviderStatus.RATE_LIMITED, []),
    ),
    ids=("ebook-throttle", "ebook-transient", "credential", "audiobook"),
)
def test_drain_names_only_an_ebook_non_terminal_provider_failure(
    audio: bool, status: ProviderStatus, expected: list[str]
) -> None:
    from mechanical_librarian.application.metadata_report import (
        ProviderLaneResult,
        TargetFile,
        TargetSnapshot,
        metadata_discovery_plan,
        provider_observation,
    )
    from mechanical_librarian.domain.metadata_report import (
        ClaimKind,
        LocalClaim,
        MetadataReport,
        ProviderObservation,
        ProviderQueryKind,
    )
    from tests.support.audiobook_reports import admitted_audiobook_report

    seed = _report()
    isbn = LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed="9780306406157",
        canonical="9780306406157",
        excerpt="9780306406157",
        applicability="ebook",
        checksum="valid_isbn_13",
        applicability_basis="ebook",
    )
    plan = metadata_discovery_plan(
        TargetSnapshot("ebook", "Title", (TargetFile("b" * 64, "book.epub", "epub"),)),
        (isbn,),
    )
    report = (
        # The audiobook failed outright: its observation has no lane to carry.
        admitted_audiobook_report(
            library="ebooks",
            additional_providers=(
                ProviderObservation(
                    "store", status, (), (), ProviderQueryKind.WORK, "itunes_search"
                ),
            ),
        )
        if audio
        else MetadataReport.create(
            target=seed.target,
            file=seed.file,
            local_claims=(isbn,),
            local_reasons=("opening_matter_isbn",),
            providers=(
                provider_observation(
                    "store",
                    tuple(ProviderLaneResult(lane, status) for lane in plan.lanes),
                    authority="google_books",
                ),
            ),
        )
    )
    package = (None, report.report_id, None, None, "report_only")

    class Outbox:
        rows = [("outbox", "primary", "ebooks", "item-1", *package, 5)]

        def pending_provider_recovery_outbox(self, **_kwargs):
            rows, self.rows = self.rows, []
            return rows

        def current_review_package(self, *_args):
            return package

        def get(self, _report_id: str) -> str:
            return report.to_json()

        def complete_provider_recovery_outbox(self, *_args, **_kwargs) -> None:
            return None

    recorded: list[list[str]] = []

    def enqueue(
        _jobs: object, _at: int, outcomes: dict[object, str], _holds: object
    ) -> int:
        recorded.append(list(outcomes.values()))
        return 1

    activation = ProviderRecoveryActivation(
        configuration=cast(object, SimpleNamespace()),
        repository_factory=cast(object, Outbox),
        observers=cast(object, lambda *_args: None),
        provider_resolver=cast(object, lambda *_args: None),
        pipeline=lambda: None,
        enqueue=enqueue,
        clock=lambda: 7,
    )
    with patch.object(
        recovery_activation,
        "provider_recovery_jobs",
        return_value=(replace(_job("member"), connection="store"),),
    ):
        assert () == activation.drain_outbox(cast(ProviderRecoveryRepository, Outbox()))
    assert [expected] == recorded


def test_throttling_snapshot_failure_is_a_store_error(tmp_path: Path) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    store._connection.close()
    with pytest.raises(ProviderRecoveryStoreError, match="unavailable"):
        store.throttling_snapshot()


def _scoped(member: str, scope: str = "books") -> ProviderRecoveryJob:
    return replace(_job(member), scope=scope, library=scope)


def _refuse(
    store: SQLiteProviderRecoveryStore,
    now: int,
    *,
    scope: str = "books",
    failure: str = "authentication",
    connection: str = "google",
    adapter: str = "google_books",
    generation: int = 1,
) -> None:
    store.observe_failure(
        connection=connection,
        adapter=adapter,
        scope=scope,
        generation=generation,
        failure=failure,
        now=now,
    )


def _answer(
    store: SQLiteProviderRecoveryStore, answered_at: int, now: int | None = None
) -> None:
    store.observe_answer(
        connection="google",
        adapter="google_books",
        generation=1,
        answered_at=answered_at,
        now=answered_at if now is None else now,
    )


def _scope_health(store: SQLiteProviderRecoveryStore) -> list[tuple[object, ...]]:
    return store._connection.execute(
        "SELECT scope,state,attempt,next_eligible_at FROM provider_recovery_health "
        "ORDER BY connection,adapter,scope"
    ).fetchall()


def _check(
    store: SQLiteProviderRecoveryStore, now: int, failure: str | None
) -> tuple[str, int]:
    """Run one check at ``now``; how it ended and how many lookups it sent."""
    sent: list[str] = []

    def retry(_health: object, job: ProviderRecoveryJob, _renew: object) -> None:
        sent.append(job.member_id)
        if failure is not None:
            raise RuntimeError(failure)

    run = ScopedProviderRecoveryRunner(
        store=store,
        generation=1,
        retry=retry,
        classify_failure=lambda error: (str(error), None),
    ).run_one(now=now)
    return run.state, len(sent)


@pytest.mark.parametrize("failure", ("authentication", "authorization"))
def test_an_answer_wakes_every_library_its_source_had_refused(
    tmp_path: Path, failure: str
) -> None:
    """One key serves every library of the connection (#2676)."""
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _refuse(store, 10, failure=failure)
    _refuse(store, 20, scope="comics", failure=failure)
    store.enqueue_jobs((_scoped("a"), _scoped("b", "comics")), enqueued_at=20)
    jobs = store._connection.execute("SELECT * FROM provider_recovery_jobs").fetchall()
    assert store.claim_one(generation=1, now=30, token="early") is None

    _answer(store, 21, now=30)

    assert [
        ("books", "waiting", 0, 30),
        ("comics", "waiting", 0, 30),
    ] == _scope_health(store)
    assert (
        jobs
        == store._connection.execute("SELECT * FROM provider_recovery_jobs").fetchall()
    )
    assert [
        ("books", 1, "waiting", 0, 30, 30, None),
        ("comics", 1, "waiting", 0, 30, 30, None),
    ] == _scope_events(store)[-2:]
    # The refusal stays the reason shown until a check ends it.
    assert [failure, failure] == [row["reason"] for row in store.throttling_snapshot()]
    assert ("recovered", 2) == _check(store, 30, None)
    store.close()


def test_an_answer_wakes_only_the_refused_key_that_was_answered(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _refuse(store, 0, scope="settings", failure="configuration")
    _refuse(store, 0, connection="google-2")
    _refuse(store, 0, adapter="hardcover")
    _refuse(store, 0, scope="later", generation=2)
    # Refused, woken, then stopped by a setting: the answer says nothing of it.
    _refuse(store, 0, scope="mixed")
    _answer(store, 1)
    _refuse(store, 2, scope="mixed", failure="configuration")
    before = store._connection.execute(
        "SELECT * FROM provider_recovery_health"
    ).fetchall()
    events = len(_scope_events(store))

    _answer(store, 100)

    assert (
        before
        == store._connection.execute(
            "SELECT * FROM provider_recovery_health"
        ).fetchall()
    )
    assert events == len(_scope_events(store))
    assert {"dormant"} == {row[4] for row in before}
    store.close()


@pytest.mark.parametrize(
    "answered_at",
    (
        pytest.param(9, id="before-both-refusals"),
        pytest.param(10, id="at-the-first-refusal"),
        pytest.param(15, id="between-the-refusals"),
        pytest.param(20, id="at-the-last-refusal"),
    ),
)
def test_an_answer_asked_no_later_than_the_last_refusal_wakes_nothing(
    tmp_path: Path, answered_at: int
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _refuse(store, 10)
    _refuse(store, 20, scope="comics")
    _answer(store, answered_at, now=50)
    assert {"dormant"} == {row[1] for row in _scope_health(store)}
    store.close()


def test_an_answer_asked_after_the_last_refusal_wakes_every_library(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _refuse(store, 10)
    _refuse(store, 20, scope="comics")
    _answer(store, 21, now=50)
    assert {"waiting"} == {row[1] for row in _scope_health(store)}
    store.close()


def test_a_refusal_repeated_while_dormant_outdates_an_earlier_answer(
    tmp_path: Path,
) -> None:
    """It writes no event, and two lanes prepare at once."""
    path = tmp_path / "recovery.sqlite"
    store = SQLiteProviderRecoveryStore.open(path)
    _refuse(store, 10)
    _refuse(store, 30)
    assert 1 == len(_scope_events(store))
    _answer(store, 20, now=31)
    _answer(store, 30, now=31)
    assert [("books", "dormant", 0, None)] == _scope_health(store)
    _answer(store, 31)
    assert [("books", "waiting", 0, 31)] == _scope_health(store)
    store.close()


def test_the_recorded_refusal_still_outdates_an_answer_after_a_restart(
    tmp_path: Path,
) -> None:
    path = tmp_path / "recovery.sqlite"
    store = SQLiteProviderRecoveryStore.open(path)
    _refuse(store, 10)
    _refuse(store, 20, scope="comics")
    store.close()
    store = SQLiteProviderRecoveryStore.open(path)
    _answer(store, 20, now=30)
    assert {"dormant"} == {row[1] for row in _scope_health(store)}
    _answer(store, 21, now=30)
    assert {"waiting"} == {row[1] for row in _scope_health(store)}
    store.close()


def test_a_replayed_answer_wakes_nothing_twice(tmp_path: Path) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _refuse(store, 10)
    _answer(store, 20)
    woken = (_scope_health(store), _scope_events(store))
    _answer(store, 20, now=25)
    assert woken == (_scope_health(store), _scope_events(store))
    _refuse(store, 30)
    refused = (_scope_health(store), _scope_events(store))
    _answer(store, 20, now=35)
    assert refused == (_scope_health(store), _scope_events(store))
    assert [("books", "dormant", 0, None)] == refused[0]
    store.close()


def test_a_refused_check_is_followed_by_at_most_one_check_a_day(
    tmp_path: Path,
) -> None:
    """The bound covers the connection, whichever library was checked."""
    path = tmp_path / "recovery.sqlite"
    store = SQLiteProviderRecoveryStore.open(path)
    _refuse(store, 0)
    _refuse(store, 0, scope="comics")
    store.enqueue_jobs((_scoped("a"), _scoped("b", "comics")), enqueued_at=0)
    _answer(store, 100)
    assert ("waiting", 1) == _check(store, 100, "authentication")
    assert {"dormant"} == {row[1] for row in _scope_health(store)}

    # The bound is read from the history, so a restart keeps it.
    store.close()
    store = SQLiteProviderRecoveryStore.open(path)
    _answer(store, 200)
    due = 100 + _DAY
    assert [("books", "waiting", 0, due), ("comics", "waiting", 0, due)] == (
        _scope_health(store)
    )
    # A library refused for the first time waits for the same day to pass.
    _refuse(store, 300, scope="poetry")
    # So does one that preparation refuses again before its check.
    _refuse(store, 300, scope="comics")
    _answer(store, 400)
    assert {("waiting", due)} == {(row[1], row[3]) for row in _scope_health(store)}
    # A shorter wait the source asks for does not bring the check forward.
    for scope in ("books", "poetry"):
        store.observe_failure(
            connection="google",
            adapter="google_books",
            scope=scope,
            generation=1,
            failure="burst_throttled",
            now=500,
            retry_after=100,
        )
    assert ("idle", 0) == _check(store, due - 1, None)
    assert ("recovered", 2) == _check(store, due, None)

    # The check answered, so the next refusal starts with no bound.
    _refuse(store, due + 10)
    _answer(store, due + 20)
    assert ("books", "waiting", 0, due + 20) in _scope_health(store)
    store.close()


def test_libraries_first_refused_apart_share_the_later_check_s_day(
    tmp_path: Path,
) -> None:
    """A library already waiting moves to the day after the newest check."""
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    # The first check of an ebook is what finds its library refused.
    store.enqueue_jobs((_scoped("a"),), enqueued_at=0)
    store.enqueue_jobs((_scoped("b", "comics"),), enqueued_at=100)
    assert ("waiting", 1) == _check(store, 7_200, "authentication")
    _answer(store, 7_250)
    assert ("waiting", 1) == _check(store, 7_300, "authentication")
    assert [
        ("books", "waiting", 0, 7_200 + _DAY),
        ("comics", "dormant", 0, None),
    ] == _scope_health(store)

    _answer(store, 7_400)

    due = 7_300 + _DAY
    assert [("books", "waiting", 0, due), ("comics", "waiting", 0, due)] == (
        _scope_health(store)
    )
    assert ("idle", 0) == _check(store, due - 1, None)
    assert ("recovered", 2) == _check(store, due, None)
    store.close()


def test_a_later_wait_of_a_refused_library_is_not_brought_forward(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _refuse(store, 0)
    store.enqueue_jobs((_job("a"),), enqueued_at=0)
    _answer(store, 1)
    assert ("waiting", 1) == _check(store, 1, "authentication")
    _answer(store, 2)
    # The source asks for a wait that ends after the day does.
    store.observe_failure(
        connection="google",
        adapter="google_books",
        scope="books",
        generation=1,
        failure="quota_exhausted",
        now=_DAY,
        retry_after=3_600,
    )
    later = ("books", "waiting", 0, _DAY + 3_600)
    assert [later] == _scope_health(store)
    _refuse(store, _DAY, scope="comics")
    events = len(_scope_events(store))
    _answer(store, _DAY + 1)
    assert [later, ("comics", "waiting", 0, _DAY + 1)] == _scope_health(store)
    assert events + 1 == len(_scope_events(store))
    store.close()


@pytest.mark.parametrize("scope", ("books", "comics"), ids=("same", "another"))
def test_a_refusal_after_the_check_answered_starts_the_day_for_every_library(
    tmp_path: Path, scope: str
) -> None:
    """The day runs from the refused lookup, not from the check before it."""
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    # "a" is checked first and answered; "b" is then refused.
    store.enqueue_jobs((_scoped("a"), _scoped("b", scope)), enqueued_at=0)
    owner = store.claim_one(generation=1, now=7_200, token="owner")
    assert owner is not None and "books" == owner.scope
    canary = store.claim_job(recovery=owner, token="owner", now=7_200)
    assert canary is not None
    fanout = store.authorize_fanout(
        job=canary, token="owner", recovery=owner, now=7_200
    )
    sibling = store.claim_job(recovery=fanout, token="owner", now=7_210)
    assert sibling is not None and scope == sibling.scope
    store.interrupt_fanout(
        job=sibling,
        token="owner",
        recovery=fanout,
        now=7_210,
        failure="authentication",
        retry_after=None,
    )
    recovered = {("books", "recovered", 0, None)} if scope == "comics" else set()
    assert {*recovered, (scope, "dormant", 0, None)} == set(_scope_health(store))

    _answer(store, 7_220)

    assert (scope, "waiting", 0, 7_210 + _DAY) in _scope_health(store)
    store.close()


def test_a_wait_that_ended_before_the_answer_is_due_at_once(tmp_path: Path) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _refuse(store, 0)
    store.enqueue_jobs((_job("a"),), enqueued_at=0)
    _answer(store, 1)
    assert ("waiting", 1) == _check(store, 1, "authorization")
    _answer(store, 3 * _DAY)
    assert [("books", "waiting", 0, 3 * _DAY)] == _scope_health(store)
    store.close()


def test_a_check_that_was_not_refused_starts_no_day(tmp_path: Path) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _refuse(store, 0)
    store.enqueue_jobs((_job("a"),), enqueued_at=0)
    _answer(store, 1)
    assert ("waiting", 1) == _check(store, 1, "transient")
    _refuse(store, 2, scope="comics")
    _answer(store, 3)
    assert [("books", "waiting", 1, 7_201), ("comics", "waiting", 0, 3)] == (
        _scope_health(store)
    )
    store.close()


def test_hourly_answers_send_at_most_one_refused_check_a_day(tmp_path: Path) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    for scope in ("books", "comics"):
        _refuse(store, 0, scope=scope)
    store.enqueue_jobs(
        (_scoped("a"), _scoped("b"), _scoped("c", "comics")), enqueued_at=0
    )
    checks: list[int] = []
    for now in range(3_600, 40 * _DAY, 3_600):
        _answer(store, now)
        if _check(store, now, "authentication")[1]:
            checks.append(now)
    assert all(after - before >= _DAY for before, after in pairwise(checks))
    # Each lookup is given up after its five tries, as it always was.
    assert 15 == len(checks)
    assert [("failed", 5)] * 3 == store._connection.execute(
        "SELECT state,attempt FROM provider_recovery_jobs"
    ).fetchall()
    store.close()


def test_a_woken_library_without_lookups_sends_nothing_and_takes_a_later_one(
    tmp_path: Path,
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _refuse(store, 0)
    _answer(store, 1)
    assert ("exhausted", 0) == _check(store, 1, None)
    store.enqueue_jobs((_job("later"),), enqueued_at=2)
    assert ("recovered", 1) == _check(store, 2, None)
    store.close()


def test_an_answer_leaves_a_check_in_progress_alone(tmp_path: Path) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    _refuse(store, 0)
    store.enqueue_jobs((_job("a"), _job("b")), enqueued_at=0)
    _answer(store, 1)
    claimed = store.claim_one(generation=1, now=1, token="owner")
    assert claimed is not None
    canary = store.claim_job(recovery=claimed, token="owner", now=1)
    assert canary is not None

    def unchanged(state: str) -> None:
        # A dormant sibling makes the answer read past the first question.
        _refuse(store, 1, scope="comics")
        read = "SELECT * FROM provider_recovery_health WHERE scope='books'"
        before = store._connection.execute(read).fetchall()
        assert state == before[0][4]
        _answer(store, 2)
        assert before == store._connection.execute(read).fetchall()

    unchanged("checking")
    store.authorize_fanout(job=canary, token="owner", recovery=claimed, now=1)
    unchanged("fanout")
    store.close()


@pytest.mark.parametrize("write", ("health", "event", "commit"))
def test_a_wake_that_cannot_be_written_changes_nothing(
    tmp_path: Path, write: str
) -> None:
    path = tmp_path / "recovery.sqlite"
    prepared = SQLiteProviderRecoveryStore.open(path)
    _refuse(prepared, 0)
    _refuse(prepared, 0, scope="comics")
    before = (_scope_health(prepared), _scope_events(prepared))
    prepared.close()
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA foreign_keys=ON")

    class _Failing(_CommitFailingConnection):
        def execute(
            self, statement: str, parameters: tuple[object, ...] = ()
        ) -> sqlite3.Cursor:
            if statement.startswith(
                {
                    "health": "UPDATE provider_recovery_health",
                    "event": "INSERT INTO provider_recovery_events",
                    "commit": "COMMIT",
                }[write]
            ) and (write == "commit" or "comics" in parameters):
                raise sqlite3.OperationalError("injected write failure")
            return super().execute(statement, parameters)

    proxy = _Failing(connection, commit_error=None)
    store = SQLiteProviderRecoveryStore(cast(sqlite3.Connection, proxy))
    with pytest.raises(ProviderRecoveryStoreError, match="unavailable"):
        _answer(store, 1)
    assert not connection.in_transaction
    store.close()
    reopened = SQLiteProviderRecoveryStore.open(path)
    assert before == (_scope_health(reopened), _scope_events(reopened))
    # The stage that reported the answer runs again and wakes them.
    _answer(reopened, 1, now=5)
    assert {("waiting", 5)} == {(row[1], row[3]) for row in _scope_health(reopened)}
    reopened.close()


def test_an_answer_with_nothing_stopped_opens_no_transaction(tmp_path: Path) -> None:
    path = tmp_path / "recovery.sqlite"
    SQLiteProviderRecoveryStore.open(path).close()
    proxy = _CommitFailingConnection(
        sqlite3.connect(path, isolation_level=None), commit_error=None
    )
    store = SQLiteProviderRecoveryStore(cast(sqlite3.Connection, proxy))
    _answer(store, 1)
    assert "BEGIN IMMEDIATE" not in proxy.statements
    store.close()


@pytest.mark.parametrize(
    ("answered_at", "now"), ((-1, 5), (True, 5), (5, -1), (5, MAX_TIMESTAMP + 1))
)
def test_an_answer_outside_the_timestamp_range_is_refused(
    tmp_path: Path, answered_at: int, now: int
) -> None:
    store = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    with pytest.raises(ProviderRecoveryStoreError, match="answer is invalid"):
        _answer(store, answered_at, now=now)
    store.close()


@pytest.mark.parametrize("state", ("waiting", "recovered", "exhausted"))
def test_only_a_dormant_scope_can_be_answered(state: str) -> None:
    scope = ProviderRecovery(
        "google",
        "google_books",
        "books",
        1,
        state,
        0,
        9 if state == "waiting" else None,
    )
    with pytest.raises(ProviderRecoveryError, match="answer is invalid"):
        scope.answered(now=10, refused_check=None)
