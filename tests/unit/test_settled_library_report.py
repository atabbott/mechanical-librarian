"""The settled-library report says whether a copied install is quiet (#1238).

The report's reads run against real stores, whose rows the tests write
directly where no product path is cheap to drive. The recovery job rules are
also checked against their real consumers: the app's recovery runner tries
the spent members the report says will run and never the ones it says were
given up, and the store's scheduled lookup finds the jobs the report
schedules. Failed cover answers are checked against discovery's own test.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, NamedTuple, cast

import pytest
import scripts.cold_start_report as cold_start
import scripts.settled_library_report as settled

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.field_effect_fakes import FakeCapabilityObserver
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.provider_recovery import (
    SQLiteProviderRecoveryStore,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    _FAILED_ANSWER_DUE_SQL,
    mark_preparation_work_fresh,
    preparation_work_id,
)
from mechanical_librarian.adapters.persistence.review_scans import (
    request_source_scans,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _AUTOMATIC_EFFECT_HELD_SQL,
    _STOPPED_WRITE_BLOCKED_SQL,
)
from mechanical_librarian.adapters.persistence.schema import (
    _FIELD_EFFECT_DEFERRED_SQL,
    _pin_fingerprint,
)
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    LibraryConfiguration,
    ReviewWebConfiguration,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.cover_retention import CoverRetention
from mechanical_librarian.application.field_effects import (
    CapabilityObservation,
    GuardedFieldApplication,
)
from mechanical_librarian.application.provider_recovery_runner import (
    ScopedProviderRecoveryRunner,
)
from mechanical_librarian.domain.automatic_decision import AutomaticSafetyState
from mechanical_librarian.domain.field_effect import (
    CLEANUP_RETRY_SECONDS,
    FieldEffectError,
    FieldEffectOperation,
    FieldEffectPlan,
    field_hold_seconds,
)
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    ProviderStatus,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.provider_recovery import (
    ProviderRecovery,
    ProviderRecoveryJob,
)
from mechanical_librarian.domain.review_case import KEPT_CASE_SECONDS, ReviewCase
from tests.support.automatic_title import (
    automatic_writes_first,
    queued_write,
    title_store,
)
from tests.support.cold_start_stores import STORE_SECRETS as _STORE_SECRETS
from tests.support.cold_start_stores import admit_report as _admit_report
from tests.support.cold_start_stores import cold_start_configuration as _configuration
from tests.support.cold_start_stores import compare_cover as _compare_cover
from tests.support.cold_start_stores import cover_report as _cover_report
from tests.support.cold_start_stores import for_item as _for_item
from tests.support.cold_start_stores import (
    publish_current_cover_consideration as _publish_current_cover_consideration,
)
from tests.support.cold_start_stores import refusal_arguments as _refusal_arguments
from tests.support.cold_start_stores import (
    seed_store_with_one_work as _seed_store_with_one_work,
)
from tests.support.cold_start_stores import write_bootstrap as _write_bootstrap
from tests.support.cold_start_stores import (
    write_environment as _write_environment,
)
from tests.support.kept_cases import read_back as _read_back_kept
from tests.support.kept_cases import write_owner_title as _write_kept_title
from tests.support.owner_field_record import resume
from tests.support.owner_values import CAPABILITY, OwnerStore, rewritten
from tests.support.proposal_evidence import (
    bibliographic_report as _bibliographic_report,
)
from tests.support.proposal_evidence import (
    bibliographic_source as _bibliographic_source,
)
from tests.support.review_cases import _report as _plain_report
from tests.support.selected_cover import _selected_cover

_GENERATED_AT = 10_000
_ACCESSED = "1970-01-01T00:16:40.000000Z"  # 1000 in epoch seconds


def _hex(label: str) -> str:
    return hashlib.sha256(label.encode()).hexdigest()


def _publish(
    repository: SQLiteMetadataReportRepository, report: MetadataReport
) -> None:
    repository.publish(report, lambda: True)
    proposal = evaluate_report(report)
    repository.publish_proposal(proposal)
    repository.admit_review_case(proposal)


def _store(database: Path) -> None:
    """One ebook asking for its series and one quiet copy, both current."""
    repository = open_repository(database)
    _publish(
        repository,
        _bibliographic_report(
            current_title="Mistborn Secret History",
            providers=(
                _bibliographic_source(
                    "catalogue", "edition-1", titles=(), series="Mistborn"
                ),
            ),
        ),
    )
    quiet = _plain_report("Quiet copy", "9", "1", actionable=False)
    _publish(repository, _for_item(quiet, "copy-one", "2"))
    accessed = _plain_report("Accessed copy", "8", "3")
    _publish(
        repository,
        MetadataReport.create(
            target=replace(accessed.target, item="copy-two"),
            file=accessed.file,
            local_claims=accessed.local_claims,
            local_reasons=accessed.local_reasons,
            providers=tuple(
                replace(provider, accessed_at=_ACCESSED)
                for provider in accessed.providers
            ),
        ),
    )
    repository.close()


def _scan(
    connection: sqlite3.Connection,
    state: str,
    *,
    library: str = "ebooks",
    requested: int = 100,
    updated: int = 200,
    first: bool = False,
) -> str:
    scan_id = "review_scan_" + _hex(f"{library}{first}")
    connection.execute(
        "INSERT INTO review_preparation_scans(scan_id,connection_name,library_name,"
        "library_id,producer_fingerprint,state,requested_at,updated_at,"
        "catalogue_generation,catalogue_fingerprint) "
        "VALUES(?,'primary',?,'library-a',?,?,?,?,1,?)",
        (scan_id, library, _hex("producer"), state, requested, updated, _hex("c")),
    )
    return scan_id


def _work(
    connection: sqlite3.Connection,
    scan_id: str,
    item: str,
    state: str,
    *,
    stage: str = "extraction",
    library: str = "ebooks",
    code: str | None = None,
    root: str | None = None,
    retry_at: int | None = 0,
    count: int = 0,
    research: int | None = None,
) -> None:
    complete = state == "complete"
    connection.execute(
        "INSERT INTO review_preparation_work(work_id,scan_id,ordinal,connection_name,"
        "library_name,library_id,item_id,file_identity,source_revision,"
        "source_fingerprint,producer_fingerprint,catalogue_generation,"
        "catalogue_fingerprint,stage,state,report_id,outcome,failure_code,"
        "failure_root,research_not_before,failure_count,failed_retry_at,updated_at) "
        "VALUES(?,?,0,'primary',?,'library-a',?,?,0,?,?,1,?,?,?,?,?,?,?,?,?,?,50)",
        (
            "review_work_" + _hex(item),
            scan_id,
            library,
            item,
            _hex(item + "file"),
            _hex("source"),
            _hex("producer"),
            _hex("c"),
            "complete" if complete else stage,
            state,
            "report_" + _hex(item) if complete else None,
            "evidence_only" if complete else None,
            code,
            root,
            research,
            count,
            retry_at,
        ),
    )


def _read(
    database: Path, generated_at: int = _GENERATED_AT
) -> tuple[dict[str, object], dict[str, object]]:
    connection = cold_start._open_read_only(database)
    try:
        snapshot = cold_start.cold_start_snapshot(connection)
        reads = settled.settled_snapshot(connection, generated_at)
    finally:
        connection.close()
    return snapshot, reads


def _assemble(
    database: Path,
    recovery: Path | None = None,
    configuration: ApplicationConfiguration | None = None,
    generated_at: int = _GENERATED_AT,
) -> dict[str, object]:
    configuration = configuration or _configuration()
    snapshot, reads = _read(database, generated_at)
    events = None if recovery is None else cold_start._read_recovery(recovery)
    cold = cold_start.assemble_cold_start_report(
        configuration, snapshot, None, {}, generated_at, None, events
    )
    settlement = (
        None
        if recovery is None
        else settled._read_settlement(
            recovery, configuration.provider_recovery_generation
        )
    )
    return settled.assemble_settled_library_report(
        configuration, cold, snapshot, reads, settlement, generated_at
    )


def _recovery(
    path: Path,
    jobs: tuple[tuple[object, ...], ...] = (),
    health: tuple[tuple[object, ...], ...] = (),
    events: tuple[tuple[object, ...], ...] = (),
) -> Path:
    """A recovery store with members, health rows, jobs and attempt events.

    A job is (provider, scope, generation, state, attempt) and a health row
    (provider, scope, generation, state, attempt, next eligible); a job's
    scope without one is recovered in generation 1. Every provider uses the
    hardcover adapter.
    """
    SQLiteProviderRecoveryStore.open(path).close()
    connection = sqlite3.connect(path)
    # The store holds one health row for every member scope.
    held = {(row[0], row[1]) for row in health}
    health = (
        *health,
        *{
            (provider, scope, 1, "recovered", 0, None)
            for provider, scope, *_ in jobs
            if (provider, scope) not in held
        },
    )
    with connection:
        scopes = {(row[0], row[1]) for row in health}
        for provider, scope in sorted(scopes):
            connection.execute(
                "INSERT INTO provider_recovery_members VALUES(?,'hardcover',?)",
                (provider, scope),
            )
        for row in health:
            connection.execute(
                "INSERT INTO provider_recovery_health(connection,adapter,scope,"
                "generation,state,attempt,next_eligible_at) "
                "VALUES(?,'hardcover',?,?,?,?,?)",
                row,
            )
        for index, (provider, scope, generation, state, attempt) in enumerate(jobs):
            member = f"report-{provider}-{scope}-{index}"
            connection.execute(
                "INSERT INTO provider_recovery_jobs(connection,adapter,scope,"
                "generation,member_id,target_connection,library,item,"
                "file_identity,source_report_id,package_report_id,"
                "package_outcome,lane_ids,state,attempt,dispatch_reason,"
                "dispatch_rank,enrollment_ordinal) VALUES(?,'hardcover',?,?,?,"
                "'primary','ebooks',?,'file',?,?,'report_only','[]',?,?,"
                "'blanket_scan',3,?)",
                (
                    provider,
                    scope,
                    generation,
                    member,
                    f"item-{index}",
                    member,
                    member,
                    state,
                    attempt,
                    index + 1,
                ),
            )
        for occurred in events:
            connection.execute(
                "INSERT INTO provider_recovery_events(connection,adapter,scope,"
                "generation,state,attempt,next_eligible_at,occurred_at,outcome,"
                "job_attempt,physical_requests,request_count_status) "
                "VALUES('p1','hardcover','ebooks',1,'checking',0,NULL,?,"
                "'completed',1,1,'observed')",
                occurred,
            )
    connection.close()
    return path


def _quiet_store(tmp_path: Path) -> Path:
    database = tmp_path / "application.sqlite3"
    _store(database)
    connection = sqlite3.connect(database)
    with connection:
        scan = _scan(connection, "completed", requested=100, updated=200)
        # Each finished work's scheduled search: one due, one not yet.
        _work(connection, scan, "item-due", "complete", research=_GENERATED_AT)
        _work(connection, scan, "item-later", "complete", research=20_000)
        _scan(connection, "completed", requested=40, updated=60, first=True)
    connection.close()
    return database


def test_a_quiet_store_is_quiescent_and_settled_despite_due_searches(
    tmp_path: Path,
) -> None:
    database = _quiet_store(tmp_path)
    recovery = _recovery(
        tmp_path / "provider-recovery.sqlite",
        jobs=(("p1", "ebooks", 1, "complete", 0),),
        events=((1500,), (900,)),
    )

    report = _assemble(database, recovery)

    quiescence = cast("dict[str, object]", report["quiescence"])
    assert quiescence["quiescent"] is True
    assert quiescence["quiescent_apart_from_daily_retries"] is True
    assert quiescence["settled"] is True
    assert quiescence["unavailable_reason"] is None
    assert quiescence["scheduled"] == {
        "research_marked": 2,
        "research_due": 1,
        "next_research_at": 20_000,
        # No review settings, so no poll interval to add.
        "next_library_poll_at": None,
        "kept_for_recent_write": 0,
        "next_kept_retirement_at": None,
    }
    # The earliest recorded request is the first-boot scan's; the last
    # provider activity the later of the job attempt and the report access.
    assert quiescence["timing"] == {
        "earliest_request_at": 40,
        "last_provider_activity_at": 1500,
        "quiet_for_seconds": _GENERATED_AT - 1500,
        "elapsed_to_quiescence_seconds": 1500 - 40,
        "elapsed_to_quiescence_unavailable_reason": None,
        "elapsed_upper_bound_seconds": _GENERATED_AT - 40,
    }
    assert all(
        not value
        for value in cast("dict[str, object]", quiescence["will_run"]).values()
    )
    assert report["interaction_latency"] is None
    assert report["interaction_latency_unavailable_reason"] == "live_host_measurement"

    # Without the job attempt the report's own access time is the latest.
    report = _assemble(
        database, _recovery(tmp_path / "other.sqlite"), generated_at=_GENERATED_AT
    )
    timing = cast("dict[str, dict[str, object]]", report["quiescence"])["timing"]
    assert timing["last_provider_activity_at"] == 1000

    polled = ApplicationConfiguration(
        connections=_configuration().connections,
        libraries=_configuration().libraries,
        mounts=_configuration().mounts,
        providers=_configuration().providers,
        review=ReviewWebConfiguration(
            "http://review.invalid",
            "/synthetic/hash",
            library_polling_interval_seconds=900,
        ),
    )
    report = _assemble(database, recovery, polled)
    scheduled = cast("dict[str, dict[str, object]]", report["quiescence"])["scheduled"]
    # The latest scan is the poll's basis: updated at 200, polled every 900.
    assert scheduled["next_library_poll_at"] == 1100


def test_without_a_recovery_copy_quiescence_is_unknown(tmp_path: Path) -> None:
    report = _assemble(_quiet_store(tmp_path))

    quiescence = cast("dict[str, dict[str, object]]", report["quiescence"])
    assert quiescence["quiescent"] is None
    assert quiescence["quiescent_apart_from_daily_retries"] is None
    assert quiescence["settled"] is None
    assert quiescence["unavailable_reason"] == "no_recovery_database"
    assert quiescence["will_run"]["recovery_jobs"] is None
    assert quiescence["waiting_for_owner"]["recovery_jobs"] is None
    assert quiescence["timing"]["elapsed_to_quiescence_seconds"] is None
    assert (
        quiescence["timing"]["elapsed_to_quiescence_unavailable_reason"]
        == "no_recovery_database"
    )
    assert report["settlement"] is None
    assert report["settlement_unavailable_reason"] == "no_recovery_database"


def _busy(tmp_path: Path, name: str) -> Path:
    """A quiet store with one more thing left to do, by its name."""
    database = _quiet_store(tmp_path)
    connection = sqlite3.connect(database)
    with connection:
        scan = "review_scan_" + _hex("ebooksFalse")
        if name == "scan":
            connection.execute(
                "UPDATE review_preparation_scans SET state='processing' "
                "WHERE scan_id=?",
                (scan,),
            )
        elif name in {"queued", "delayed", "running", "stale"}:
            _work(connection, scan, "item-busy", name)
        elif name == "retrying":
            _work(connection, scan, "item-busy", "failed", code="transient", count=2)
        elif name == "daily":
            _work(connection, scan, "item-busy", "failed", code="transient", count=5)
        elif name == "owner":
            _work(
                connection,
                scan,
                "item-busy",
                "failed",
                code="authentication",
                retry_at=None,
                count=1,
            )
        elif name == "outbox":
            connection.execute(
                "INSERT INTO provider_recovery_outbox(outbox_id,connection_name,"
                "library_name,item_id,report_id,outcome,created_at) "
                "VALUES(?,'primary','ebooks','item-busy','report_x','report_only',1)",
                ("recovery_outbox_" + _hex("outbox"),),
            )
        elif name == "reviewer":
            connection.execute(
                "INSERT INTO description_advice_attempts VALUES('attempt-1',?,'{}',"
                "'anthropic','model','running',NULL,1,1)",
                (_hex("request"),),
            )
        elif name == "description":
            (case_id,) = connection.execute(
                "SELECT review_case_id FROM current_review_case_lineages "
                "WHERE review_case_id IS NOT NULL LIMIT 1"
            ).fetchone()
            connection.execute(
                "INSERT INTO description_preparation_pending VALUES(?,0,1)", (case_id,)
            )
        elif name == "paused":
            connection.execute("UPDATE review_preparation_owner_control SET paused=1")
        else:
            code = name.removeprefix("condition-")
            connection.execute(
                "INSERT INTO review_preparation_connection_conditions "
                "VALUES('primary',?,'paused',1,1,1)",
                (code,),
            )
    connection.close()
    return database


@pytest.mark.parametrize(
    ("name", "key", "quiescent", "relaxed"),
    (
        ("scan", "scans_in_flight", False, False),
        ("queued", "works_in_flight", False, False),
        ("delayed", "works_in_flight", False, False),
        ("running", "works_in_flight", False, False),
        ("stale", "works_stale", False, False),
        ("retrying", "failed_retrying", False, False),
        ("daily", "failed_retrying", False, True),
        ("outbox", "outbox_undelivered", False, False),
        ("reviewer", "reviewer_requests_in_flight", False, False),
        ("description", "description_requests", False, False),
        ("condition-unavailable", "connections_unavailable", False, False),
        ("owner", "failed_works", True, True),
        ("paused", "preparation_paused", True, True),
        ("condition-tls", "connections_refused", True, True),
        ("condition-authentication", "connections_refused", True, True),
        ("condition-authorization", "connections_refused", True, True),
    ),
    ids=(
        "scan",
        "queued",
        "delayed",
        "running",
        "stale",
        "retrying",
        "daily",
        "outbox",
        "reviewer",
        "description",
        "condition-unavailable",
        "owner",
        "paused",
        "condition-tls",
        "condition-authentication",
        "condition-authorization",
    ),
)
def test_each_thing_left_to_do_or_held_for_the_owner_is_named(
    tmp_path: Path, name: str, key: str, quiescent: bool, relaxed: bool
) -> None:
    recovery = _recovery(tmp_path / "provider-recovery.sqlite")

    report = _assemble(_busy(tmp_path, name), recovery)

    flags = cast("dict[str, object]", report["quiescence"])
    assert flags["quiescent"] is quiescent
    assert flags["quiescent_apart_from_daily_retries"] is relaxed
    assert flags["settled"] is False
    quiescence = cast("dict[str, dict[str, object]]", flags)
    block = "will_run" if key in quiescence["will_run"] else "waiting_for_owner"
    assert quiescence[block][key] in {1}
    assert quiescence["will_run"]["failed_retrying_daily"] == int(name == "daily")
    assert (
        quiescence["timing"]["elapsed_to_quiescence_seconds"] is not None
    ) is quiescent
    assert quiescence["timing"]["elapsed_to_quiescence_unavailable_reason"] == (
        None if quiescent else "not_quiescent"
    )


def _rule_store(path: Path) -> Path:
    """One job for each recovery rule, under settings generation 2.

    Each provider stands alone, because a dormant scope or a checking owner
    holds every scope of its provider.
    """
    return _recovery(
        path,
        jobs=(
            ("p1", "ebooks", 2, "complete", 0),
            ("p2", "ebooks", 1, "queued", 0),
            ("p2b", "ebooks", 3, "queued", 0),
            ("p3", "ebooks", 2, "queued", 0),
            ("p3", "audio", 2, "failed", 5),
            ("p4", "ebooks", 2, "queued", 0),
            ("p4b", "ebooks", 2, "queued", 0),
            ("p5", "ebooks", 2, "stale", 0),
            ("p6", "ebooks", 2, "failed", 4),
            ("p7", "ebooks", 2, "failed", 5),
            ("p8", "ebooks", 2, "failed", 5),
            ("p9", "ebooks", 2, "failed", 5),
            ("p10", "ebooks", 2, "queued", 0),
            ("p9", "ebooks", 2, "queued", 0),
            ("p8b", "ebooks", 2, "failed", 5),
            ("p8c", "ebooks", 2, "queued", 5),
        ),
        health=(
            ("p3", "ebooks", 2, "dormant", 0, None),
            ("p3", "audio", 2, "exhausted", 5, None),
            ("p4", "ebooks", 2, "waiting", 1, 100),
            ("p4b", "ebooks", 2, "waiting", 5, 100),
            ("p5", "ebooks", 2, "waiting", 0, 100),
            ("p7", "ebooks", 2, "waiting", 5, 100),
            ("p8", "ebooks", 2, "exhausted", 3, None),
            ("p9", "ebooks", 2, "waiting", 2, 100),
            ("p10", "ebooks", 2, "exhausted", 0, None),
            ("p8b", "ebooks", 2, "waiting", 2, 100),
            ("p8c", "ebooks", 2, "waiting", 1, 100),
        ),
    )


def test_every_recovery_job_is_classed_by_the_first_rule_it_meets(
    tmp_path: Path,
) -> None:
    path = _rule_store(tmp_path / "provider-recovery.sqlite")

    settlement = settled._settlement(settled._read_settlement(path, 2))

    rules = {
        (group["provider"], group["rule"], group["daily"])
        for group in cast("list[dict[str, object]]", settlement["groups"])
    }
    assert rules == {
        ("p1", "completed", False),
        ("p2", "pending_generation", False),
        ("p2b", "inconsistent", False),
        ("p3", "dormant", False),
        ("p4", "scheduled", False),
        ("p4b", "scheduled", True),
        ("p5", "stale", False),
        ("p6", "ended_early", False),
        ("p7", "spent_requeued", True),
        ("p8", "spent_given_up", False),
        ("p8b", "spent_given_up", False),
        ("p8c", "spent_given_up", False),
        ("p9", "scheduled", False),
        ("p9", "spent_pending", False),
        ("p10", "inconsistent", False),
    }
    assert settlement["by_rule"] == {
        "completed": 1,
        "pending_generation": 1,
        "dormant": 2,
        "scheduled": 3,
        "stale": 1,
        "ended_early": 1,
        "spent_requeued": 1,
        "spent_given_up": 3,
        "spent_pending": 1,
        "inconsistent": 2,
    }
    assert settlement["jobs"] == {
        "total": 16,
        "completed": 1,
        "terminal": 5,
        "will_run": 6,
        "waiting_for_owner": 2,
        "inconsistent": 2,
        "will_run_daily": 2,
    }

    store = SQLiteProviderRecoveryStore.open(path, read_only=True)
    try:
        assert settlement["activity"] == list(store.activity_snapshot())
        assert settlement["throttling"] == list(store.throttling_snapshot())
        # The store's own scheduled lookup finds the scheduled jobs and not
        # the one a dormant scope holds.
        identities = frozenset(
            ("primary", "ebooks", f"item-{index}", f"report-{provider}-ebooks-{index}")
            for index, provider in ((3, "p3"), (5, "p4"), (6, "p4b"))
        )
        assert {item for _, _, item, _ in store.scheduled_recoveries(identities)} == {
            "item-5",
            "item-6",
        }
    finally:
        store.close()


class _Stopped(NamedTuple):
    """The claim a stopped install left behind (#1238 contract A5).

    `owner` is the claimed scope's state (`checking` while its canary runs,
    `fanout` once the canary answered) and `scope` that scope; `cohort` names
    the jobs, by index, the claim enrolled, and `running` the ones whose try
    the stop interrupted. `outcomes` are the runs of the app from the stop:
    in each, the jobs it names, by index, meet the failure beside them at
    their first try after the restart, and every other try answers.
    """

    owner: str
    running: tuple[int, ...]
    cohort: tuple[int, ...]
    scope: str = "ebooks"
    outcomes: tuple[tuple[tuple[int, str], ...], ...] = ((),)


# How a try fails: transiently, or throttled by the provider, which queues the
# member again without using up its attempt.
_TRANSIENT = "transient"
_THROTTLED = "burst_throttled"


def _stop(path: Path, stopped: _Stopped) -> None:
    """Leave the claim and tries `stopped` names, every lease spent before
    the first run, as after `docker compose down`: nothing releases a lease
    on stop."""
    connection = sqlite3.connect(path)
    with connection:
        (cutoff,) = connection.execute(
            "SELECT max(enrollment_ordinal) FROM provider_recovery_jobs"
        ).fetchone()
        connection.execute(
            "UPDATE provider_recovery_health SET state=?,next_eligible_at=NULL,"
            "claim_token='stopped',claim_expires_at=100,cohort_epoch=1,"
            "cohort_cutoff=? WHERE scope=?",
            (stopped.owner, cutoff, stopped.scope),
        )
        for index in stopped.cohort:
            connection.execute(
                "UPDATE provider_recovery_jobs SET cohort_epoch=1 "
                "WHERE enrollment_ordinal=?",
                (index + 1,),
            )
        for index in stopped.running:
            connection.execute(
                "UPDATE provider_recovery_jobs SET state='running',"
                "claim_token='stopped',claim_expires_at=100 "
                "WHERE enrollment_ordinal=?",
                (index + 1,),
            )
    connection.close()


def _tried(
    path: Path, failing: dict[str, str] | None = None
) -> tuple[list[str], tuple[object, ...]]:
    """The members the runner tries in the app's own runs, an hour, two days
    and forty days on, and the first member's state and attempt after them.

    Each run resumes a fanout whose owner's lease ran out, or claims a scope,
    then its canary or, with none, settles the scope without one, as
    `ScopedProviderRecoveryRunner.run_one` does in the app. Every try answers
    except the first of each member in `failing`, which meets the failure
    named beside it; a throttled one is asked to wait a minute.
    """
    tried: list[str] = []
    left = dict(failing or {})

    def retry(
        _recovery: ProviderRecovery,
        job: ProviderRecoveryJob,
        _renew: Callable[[], None],
    ) -> None:
        tried.append(job.member_id)
        if job.member_id in left:
            raise RuntimeError(left.pop(job.member_id))

    store = SQLiteProviderRecoveryStore.open(path)
    runner = ScopedProviderRecoveryRunner(
        store=store,
        generation=1,
        retry=retry,
        classify_failure=lambda error: (
            str(error),
            60 if str(error) == _THROTTLED else None,
        ),
    )
    try:
        for now in (200, 200 + 2 * 86_400, 200 + 40 * 86_400):
            for run in range(8):
                if runner.run_one(now=now, token=f"run-{now}-{run}").state == "idle":
                    break
        (state,) = store._connection.execute(
            "SELECT state,attempt FROM provider_recovery_jobs "
            "WHERE member_id='report-p-ebooks-0'"
        ).fetchall()
    finally:
        store.close()
    return tried, tuple(state)


def _queued(attempt: int, scope: str = "ebooks") -> tuple[object, ...]:
    return ("p", scope, 1, "queued", attempt)


def _waiting(attempt: int, scope: str = "ebooks") -> tuple[object, ...]:
    return ("p", scope, 1, "waiting", attempt, 100)


_FAILED_5 = ("p", "ebooks", 1, "failed", 5)
_STALE = ("p", "ebooks", 1, "stale", 1)
# The canary that answered before its scope's fanout.
_ANSWERED_CANARY = ("p", "ebooks", 1, "complete", 1)
_WAITING_2 = _waiting(2)
_BOTH_WAITING_2 = (_WAITING_2, _waiting(2, "audio"))


def _failing(*jobs: int) -> tuple[tuple[tuple[int, str], ...], ...]:
    """Runs in which every try answers, or the first try of one of `jobs`
    fails, transiently or throttled."""
    return (
        (),
        *(((job, failure),) for job in jobs for failure in (_TRANSIENT, _THROTTLED)),
    )


@pytest.mark.parametrize(
    ("jobs", "health", "stopped", "rules"),
    (
        ((_FAILED_5,), (_WAITING_2,), None, {("spent_given_up", False)}),
        ((_queued(5),), (_WAITING_2,), None, {("spent_given_up", False)}),
        (
            (_FAILED_5, _queued(0)),
            (_WAITING_2,),
            None,
            {("spent_pending", False), ("scheduled", False)},
        ),
        (
            (_FAILED_5,),
            (("p", "ebooks", 1, "waiting", 5, 100),),
            None,
            {("spent_requeued", True)},
        ),
        (
            (_queued(5),),
            (("p", "ebooks", 1, "waiting", 5, 100),),
            None,
            {("spent_requeued", True)},
        ),
        ((_FAILED_5,), (), None, {("spent_requeued", False)}),
        (
            (_FAILED_5,),
            (("p", "ebooks", 1, "exhausted", 3, None),),
            None,
            {("spent_given_up", False)},
        ),
        # The stop interrupted a canary's fifth try, or a fourth.
        (
            (_queued(5),),
            (_WAITING_2,),
            _Stopped("checking", running=(0,), cohort=(0,)),
            {("spent_given_up", False)},
        ),
        (
            (_FAILED_5, _queued(5)),
            (_WAITING_2,),
            _Stopped("checking", running=(1,), cohort=(1,)),
            {("spent_given_up", False)},
        ),
        (
            (_queued(3),),
            (_WAITING_2,),
            _Stopped("checking", running=(0,), cohort=(0,)),
            {("scheduled", False)},
        ),
        (
            (_FAILED_5, _queued(3)),
            (_WAITING_2,),
            _Stopped("checking", running=(1,), cohort=(1,)),
            {("spent_pending", False), ("scheduled", False)},
        ),
        (
            (_queued(5),),
            (("p", "ebooks", 1, "waiting", 5, 100),),
            _Stopped("checking", running=(0,), cohort=(0,)),
            {("spent_pending", True)},
        ),
        # The stop interrupted a fanout member's fifth try, or a fourth.
        (
            (_queued(5), _ANSWERED_CANARY),
            (_WAITING_2,),
            _Stopped("fanout", running=(0,), cohort=(0, 1)),
            {("spent_given_up", False), ("completed", False)},
        ),
        (
            (_queued(5), _ANSWERED_CANARY),
            (("p", "ebooks", 1, "waiting", 5, 100),),
            _Stopped("fanout", running=(0,), cohort=(0, 1)),
            {("spent_given_up", False), ("completed", False)},
        ),
        (
            (_queued(3), _ANSWERED_CANARY),
            (_WAITING_2,),
            _Stopped("fanout", running=(0,), cohort=(0, 1)),
            {("scheduled", False), ("completed", False)},
        ),
        (
            (_queued(5), _ANSWERED_CANARY, _queued(0)),
            (_WAITING_2,),
            _Stopped("fanout", running=(0,), cohort=(0, 1)),
            {("spent_given_up", False), ("completed", False), ("scheduled", False)},
        ),
        (
            (_queued(5), _ANSWERED_CANARY, _queued(3)),
            (_WAITING_2,),
            _Stopped("fanout", running=(0, 2), cohort=(0, 1, 2), outcomes=_failing(2)),
            {("spent_pending", False), ("completed", False), ("scheduled", False)},
        ),
        (
            (_FAILED_5, _ANSWERED_CANARY, _queued(3)),
            (_WAITING_2,),
            _Stopped("fanout", running=(2,), cohort=(1, 2)),
            {("spent_pending", False), ("completed", False), ("scheduled", False)},
        ),
        (
            (_FAILED_5, _ANSWERED_CANARY),
            (_WAITING_2,),
            _Stopped("fanout", running=(), cohort=(1,)),
            {("spent_pending", False), ("completed", False)},
        ),
        (
            (_queued(5), ("p", "audio", 1, "complete", 1)),
            (
                ("p", "ebooks", 1, "waiting", 5, 100),
                ("p", "audio", 1, "waiting", 2, 100),
            ),
            _Stopped("fanout", running=(0,), cohort=(0, 1), scope="audio"),
            {("spent_given_up", False), ("completed", False)},
        ),
        # Cohorts across scopes (contract A6). A stopped canary's fifth try
        # beside a member of another scope: given up whatever that member
        # does, unless its failure moves the scope on to its last attempt.
        (
            (_queued(5), _queued(3, "audio")),
            _BOTH_WAITING_2,
            _Stopped("checking", running=(0,), cohort=(0, 1), outcomes=_failing(1)),
            {("spent_given_up", False), ("scheduled", False)},
        ),
        (
            (_queued(5), _queued(3, "audio")),
            (_waiting(4), _waiting(2, "audio")),
            _Stopped("checking", running=(0,), cohort=(0, 1), outcomes=_failing(1)),
            {("spent_pending", False), ("scheduled", False)},
        ),
        # A member failed before the claim, in a scope the claim's cohort
        # holds a member of: the cohort's answers close the scope and queue
        # it again, whichever scope owns the claim. A scope the cohort holds
        # nothing of is left to its own claim.
        (
            (_FAILED_5, _STALE, _queued(3, "audio")),
            _BOTH_WAITING_2,
            _Stopped("checking", running=(2,), cohort=(1, 2), outcomes=_failing(2)),
            {("spent_pending", False), ("stale", False), ("scheduled", False)},
        ),
        (
            (_FAILED_5, _STALE, _queued(3)),
            (_WAITING_2,),
            _Stopped("checking", running=(2,), cohort=(1, 2), outcomes=_failing(2)),
            {("spent_pending", False), ("stale", False), ("scheduled", False)},
        ),
        (
            (_FAILED_5, _ANSWERED_CANARY, ("p", "audio", 1, "complete", 1)),
            _BOTH_WAITING_2,
            _Stopped("fanout", running=(), cohort=(1, 2), scope="audio"),
            {("spent_pending", False), ("completed", False)},
        ),
        (
            (
                _FAILED_5,
                _ANSWERED_CANARY,
                ("p", "audio", 1, "complete", 1),
                _queued(2, "audio"),
            ),
            _BOTH_WAITING_2,
            _Stopped(
                "fanout",
                running=(3,),
                cohort=(1, 2, 3),
                scope="audio",
                outcomes=_failing(3),
            ),
            {("spent_pending", False), ("completed", False), ("scheduled", False)},
        ),
        (
            (_FAILED_5, _STALE, _queued(3, "audio")),
            _BOTH_WAITING_2,
            _Stopped(
                "checking",
                running=(2,),
                cohort=(1, 2),
                scope="audio",
                outcomes=_failing(2),
            ),
            {("spent_pending", False), ("stale", False), ("scheduled", False)},
        ),
        (
            (_FAILED_5, ("p", "audio", 1, "complete", 1), _queued(3, "audio")),
            _BOTH_WAITING_2,
            _Stopped(
                "fanout",
                running=(2,),
                cohort=(1, 2),
                scope="audio",
                outcomes=_failing(2),
            ),
            {("spent_given_up", False), ("completed", False), ("scheduled", False)},
        ),
        # A fanout member stopped at its fifth try whose only member left to
        # claim is in another scope: a failure there exhausts its own scope
        # at its attempt, which queues it again only at the last attempt. A
        # member of its own scope still queued, or queued again by its own
        # throttled try, keeps the scope waiting for a later fanout.
        (
            (_queued(5), _ANSWERED_CANARY, _queued(3, "audio")),
            _BOTH_WAITING_2,
            _Stopped("fanout", running=(0, 2), cohort=(0, 1, 2), outcomes=_failing(2)),
            {("spent_given_up", False), ("completed", False), ("scheduled", False)},
        ),
        (
            (_queued(5), _ANSWERED_CANARY, _queued(3, "audio")),
            (_waiting(5), _waiting(2, "audio")),
            _Stopped("fanout", running=(0, 2), cohort=(0, 1, 2), outcomes=_failing(2)),
            {("spent_pending", True), ("completed", False), ("scheduled", False)},
        ),
        (
            (_queued(5), _ANSWERED_CANARY, _queued(3, "audio"), _queued(0)),
            _BOTH_WAITING_2,
            _Stopped("fanout", running=(0, 2), cohort=(0, 1, 2), outcomes=_failing(2)),
            {("spent_pending", False), ("completed", False), ("scheduled", False)},
        ),
        (
            (_queued(5), ("p", "audio", 1, "complete", 1), _queued(3, "audio")),
            _BOTH_WAITING_2,
            _Stopped(
                "fanout",
                running=(0, 2),
                cohort=(0, 1, 2),
                scope="audio",
                outcomes=_failing(2),
            ),
            {("spent_given_up", False), ("completed", False), ("scheduled", False)},
        ),
        (
            (_queued(5), _ANSWERED_CANARY, _queued(4)),
            (_WAITING_2,),
            _Stopped("fanout", running=(0,), cohort=(0, 1, 2), outcomes=_failing(2)),
            {("spent_pending", False), ("completed", False), ("scheduled", False)},
        ),
        (
            (_queued(5), _queued(4)),
            (_WAITING_2,),
            _Stopped("checking", running=(0,), cohort=(0, 1), outcomes=_failing(1)),
            {("spent_pending", False), ("scheduled", False)},
        ),
    ),
    ids=(
        "failed-under-waiting-scope-nothing-to-claim",
        "queued-under-waiting-scope-nothing-to-claim",
        "failed-beside-a-member-to-claim",
        "failed-under-scope-at-last-attempt",
        "queued-under-scope-at-last-attempt",
        "failed-under-recovered-scope",
        "failed-under-exhausted-scope",
        "canary-stopped-at-fifth-try",
        "failed-beside-canary-stopped-at-fifth-try",
        "canary-stopped-at-fourth-try",
        "failed-beside-canary-stopped-at-fourth-try",
        "canary-stopped-at-fifth-try-at-last-attempt",
        "fanout-member-stopped-at-fifth-try",
        "fanout-member-stopped-at-fifth-try-at-last-attempt",
        "fanout-member-stopped-at-fourth-try",
        "fanout-member-stopped-at-fifth-try-beside-a-later-member",
        "fanout-member-stopped-at-fifth-try-beside-one-that-fails",
        "failed-outside-a-stopped-fanout",
        "failed-outside-a-stopped-fanout-with-nothing-to-claim",
        "fanout-member-of-another-scope-stopped-at-fifth-try",
        "canary-stopped-at-fifth-try-beside-another-scope",
        "canary-stopped-at-fifth-try-beside-another-scope-a-try-from-the-last",
        "failed-in-a-cohort-scope-beside-a-canary-of-another-scope",
        "failed-in-a-cohort-scope-beside-a-canary-of-its-own",
        "failed-in-a-cohort-scope-of-a-fanout-owned-elsewhere",
        "failed-in-a-cohort-scope-of-a-fanout-owned-elsewhere-with-a-member-left",
        "failed-in-a-cohort-scope-of-a-canary-owned-elsewhere",
        "failed-outside-the-cohort-scopes-of-a-fanout",
        "fanout-member-stopped-at-fifth-try-beside-another-scope",
        "fanout-member-stopped-at-fifth-try-beside-another-scope-at-last-attempt",
        "fanout-member-stopped-at-fifth-try-beside-another-scope-and-a-later-member",
        "fanout-member-stopped-at-fifth-try-beside-the-owner-of-another-scope",
        "fanout-member-stopped-at-fifth-try-beside-its-scope-at-fourth-try",
        "canary-stopped-at-fifth-try-beside-its-scope-at-fourth-try",
    ),
)
def test_the_runner_tries_a_spent_member_only_when_the_report_says_it_will_run(
    tmp_path: Path,
    jobs: tuple[tuple[object, ...], ...],
    health: tuple[tuple[object, ...], ...],
    stopped: _Stopped | None,
    rules: set[tuple[str, bool]],
) -> None:
    """Each store holds only the scopes under test, the first job the member
    under test. Each outcome runs the app from the same store. A member the
    report counts as will run is tried by the runner in at least one outcome;
    one it counts as given up is never tried in any, however long the runner
    goes on, and stays failed: at its fifth attempt, or kept below it by
    `finish_fanout` (contract A6).

    Negative controls: with the waiting-scope half of `spent_given_up` taken
    out of the rules, the first two cases are reported as will run while the
    runner exhausts their scope without trying them; with `scheduled` taking
    a member queued at its fifth attempt, or the scope's active check
    counting one, the queued cases are misclassed. A5: without running
    members at their fifth attempt counted as spent, every case stopped at a
    fifth try is reported scheduled; without checking scopes in
    `spent_given_up`, the two stopped canaries below the last attempt are
    reported will run. A6: without the claim that closes the member's scope,
    or with it for a fanout only, the members failed in a cohort's scope are
    reported given up; with it for any claim, or for a scope holding no
    cohort member, members no claim closes are reported will run; without
    the cohort rule, or with it giving up whatever is left, or one attempt
    bound for both claims, or none, or a checking claim with nothing left
    giving up, the cohort cases are misclassed; and so they are without the
    cohort rule's check for another queued member of the scope, or with it
    counting only members below their fourth try or outside the cohort,
    which a throttled try keeps queued."""

    outcomes = ((),) if stopped is None else stopped.outcomes
    classes: list[set[tuple[object, object]]] = []
    runs: list[tuple[list[str], tuple[object, ...]]] = []
    for number, failing in enumerate(outcomes):
        path = _recovery(
            tmp_path / f"provider-recovery-{number}.sqlite", jobs=jobs, health=health
        )
        if stopped is not None:
            _stop(path, stopped)
        groups = cast(
            "list[dict[str, object]]",
            settled._settlement(settled._read_settlement(path, 1))["groups"],
        )
        classes.append({(group["rule"], group["daily"]) for group in groups})
        runs.append(
            _tried(
                path,
                {
                    f"report-{jobs[index][0]}-{jobs[index][1]}-{index}": failure
                    for index, failure in failing
                },
            )
        )
        after = settled._settlement(settled._read_settlement(path, 1))
        assert cast("dict[str, int]", after["jobs"])["will_run"] == 0

    assert classes == [rules] * len(outcomes)
    will_run = all(rule != "spent_given_up" for rule, _ in rules)
    tried = ["report-p-ebooks-0" in members for members, _ in runs]
    assert any(tried) is will_run
    assert [spent[0] for _, spent in runs] == [
        "complete" if member_tried else "failed" for member_tried in tried
    ]


def test_daily_recovery_retries_leave_only_the_relaxed_flag_true(
    tmp_path: Path,
) -> None:
    database = _quiet_store(tmp_path)
    daily = _recovery(
        tmp_path / "daily.sqlite",
        jobs=(("p7", "ebooks", 1, "failed", 5),),
        health=(("p7", "ebooks", 1, "waiting", 5, 100),),
    )
    weekly = _recovery(
        tmp_path / "pending.sqlite",
        jobs=(("p9", "ebooks", 1, "failed", 5), ("p9", "ebooks", 1, "queued", 0)),
        health=(("p9", "ebooks", 1, "waiting", 2, 100),),
    )
    held = _recovery(
        tmp_path / "held.sqlite",
        jobs=(("p3", "ebooks", 1, "queued", 0),),
        health=(("p3", "ebooks", 1, "dormant", 0, None),),
    )

    flags = {
        name: tuple(
            cast("dict[str, object]", _assemble(database, path)["quiescence"])[key]
            for key in ("quiescent", "quiescent_apart_from_daily_retries", "settled")
        )
        for name, path in (("daily", daily), ("pending", weekly), ("held", held))
    }

    assert flags == {
        "daily": (False, True, False),
        "pending": (False, False, False),
        "held": (True, True, False),
    }


def _prepare_works(database: Path, state: str = "complete") -> None:
    """Give each current package the work that prepared it, finished or, when
    `failed`, stopped for the owner on its next reading."""
    connection = sqlite3.connect(database)
    with connection:
        scan = _scan(connection, "completed")
        for item, report_id, proposal_set_id, review_case_id in connection.execute(
            "SELECT item_id,report_id,proposal_set_id,review_case_id "
            "FROM current_review_packages"
        ).fetchall():
            if state == "failed":
                _work(
                    connection,
                    scan,
                    item,
                    state,
                    code="authentication",
                    retry_at=None,
                    count=1,
                )
            else:
                _work(connection, scan, item, state, research=_GENERATED_AT * 10)
                connection.execute(
                    "UPDATE review_preparation_work SET outcome='case',report_id=?,"
                    "proposal_set_id=?,review_case_id=? WHERE item_id=?",
                    (report_id, proposal_set_id, review_case_id, item),
                )
            # The row discovery reads is the work's own, by its derived id,
            # over the file its current report read.
            connection.execute(
                "UPDATE review_preparation_work SET work_id=?,file_identity="
                "(SELECT file_identity FROM current_metadata_reports "
                "WHERE item_id=?) WHERE item_id=?",
                (preparation_work_id("primary", "ebooks", item), item, item),
            )
    connection.close()


def _fail_cover_answers(
    database: Path, failures: int, *, review_case_id: str | None = None
) -> None:
    """Supersede a current cover comparison by `failures` comparisons in a
    row whose reviewer answer failed, an hour apart from 1000.

    Without `review_case_id` the store's one current comparison is copied;
    with it the case gets a first comparison of its own.
    """
    connection = sqlite3.connect(database)
    connection.create_function(
        "ml_pin_fingerprint", 2, _pin_fingerprint, deterministic=True
    )
    with connection:
        if review_case_id is not None:
            first = "cover_consideration_" + _hex("first")
            connection.execute(
                "INSERT INTO cover_considerations(consideration_id,review_case_id,"
                "report_id,replay_digest,document_digest,supersedes_id,occurred_at,"
                "currentness_document,document) SELECT ?,review_case_id,report_id,"
                "?,?,NULL,900,'{\"manual_ready\":0}',"
                "json_object('report_document_digest',?) "
                "FROM review_cases WHERE review_case_id=?",
                (
                    first,
                    _hex("replay"),
                    _hex("document"),
                    _hex("report"),
                    review_case_id,
                ),
            )
            connection.execute(
                "INSERT INTO current_cover_considerations VALUES(?,?)",
                (review_case_id, first),
            )
        (current,) = connection.execute(
            "SELECT consideration_id FROM current_cover_considerations"
        ).fetchone()
        for index in range(failures):
            later = "cover_consideration_" + _hex(f"failed-{index}")
            connection.execute(
                "INSERT INTO cover_considerations(consideration_id,review_case_id,"
                "report_id,replay_digest,document_digest,supersedes_id,occurred_at,"
                "currentness_document,document) SELECT ?,review_case_id,report_id,"
                "replay_digest,document_digest,consideration_id,?,"
                "currentness_document,json_set(document,'$.reviewer_failure',"
                "json(?),'$.reviewer_engine','openrouter','$.reviewer_model',"
                "'synthetic/reviewer','$.reviewer_access_revision',1) "
                "FROM cover_considerations WHERE consideration_id=?",
                (
                    later,
                    1000 + index * 3600,
                    json.dumps({"attempts": [], "code": "unavailable"}),
                    current,
                ),
            )
            connection.execute(
                "UPDATE current_cover_considerations SET consideration_id=? "
                "WHERE consideration_id=?",
                (later, current),
            )
            current = later
    connection.close()


def _asked_again_by_its_pace(database: Path) -> bool:
    """Whether discovery's own test asks the current failed answer again at
    some time under a ready reviewer at the answer's revision. That is the
    live access revision, which is 1 with no reviewer access saved: one that
    moved is due by its own save, not by the pace (#2292)."""
    connection = sqlite3.connect(database)
    try:
        (due,) = connection.execute(
            "SELECT " + _FAILED_ANSWER_DUE_SQL + " FROM current_cover_considerations "
            "pointer JOIN cover_considerations consideration "
            "ON consideration.consideration_id=pointer.consideration_id",
            {
                "ready": 1,
                "cover_engine": "openrouter",
                "now": 1_000_000_000,
                "check": None,
            },
        ).fetchone()
    finally:
        connection.close()
    return bool(due)


@pytest.mark.parametrize(
    ("failures", "retrying", "waiting"),
    ((1, 1, 0), (5, 1, 0), (6, 0, 1)),
    ids=("one-failure", "five-failures-in-a-row", "six-failures-in-a-row"),
)
def test_a_failed_cover_answer_is_retrying_until_its_sixth_failure(
    tmp_path: Path, failures: int, retrying: int, waiting: int
) -> None:
    """A failed cover answer within its pace is asked again by itself, so the
    install is not quiet; after the sixth failure in a row only a reviewer
    save or Scan now asks it, so the install is quiet and not settled. The
    report agrees with discovery's own test of the same rows.

    Negative controls: binding `:now` to the report's generation time
    instead of the end of time, an answer within its pace but not yet due is
    counted as waiting for the owner; leaving out the pace, the sixth failure
    is counted as retrying."""
    database = tmp_path / "application.sqlite3"
    repository = open_repository(database)
    _publish_current_cover_consideration(
        repository,
        root=tmp_path,
        connection="primary",
        library="ebooks",
        item="covered",
        identity="4",
    )
    repository.close()
    _fail_cover_answers(database, failures)
    _prepare_works(database)

    report = _assemble(
        database, _recovery(tmp_path / "provider-recovery.sqlite"), generated_at=1500
    )

    quiescence = cast("dict[str, dict[str, object]]", report["quiescence"])
    assert quiescence["will_run"]["cover_answers_retrying"] == retrying
    assert quiescence["waiting_for_owner"]["cover_answers_waiting"] == waiting
    assert _asked_again_by_its_pace(database) is bool(retrying)
    flags = cast("dict[str, object]", report["quiescence"])
    assert (flags["quiescent"], flags["quiescent_apart_from_daily_retries"]) == (
        (not retrying,) * 2
    )
    assert flags["settled"] is False


@pytest.mark.parametrize("failures", (1, 6), ids=("retrying", "waiting"))
def test_a_failed_cover_answer_of_a_work_that_failed_is_not_counted(
    tmp_path: Path, failures: int
) -> None:
    """Discovery reads a cover comparison only for a finished work. A work
    whose next reading failed and waits for the owner keeps its case and the
    failed answer, but nothing asks the answer again by itself, so only the
    failed work is counted and the install is quiet.

    Negative control: the same work finished counts its answer."""
    database = tmp_path / "application.sqlite3"
    repository = open_repository(database)
    _publish_current_cover_consideration(
        repository,
        root=tmp_path,
        connection="primary",
        library="ebooks",
        item="covered",
        identity="4",
    )
    repository.close()
    _fail_cover_answers(database, failures)
    recovery = _recovery(tmp_path / "provider-recovery.sqlite")

    def answers() -> tuple[object, object, object, object]:
        quiescence = cast(
            "dict[str, dict[str, object]]", _assemble(database, recovery)["quiescence"]
        )
        return (
            quiescence["will_run"]["cover_answers_retrying"],
            quiescence["waiting_for_owner"]["cover_answers_waiting"],
            quiescence["waiting_for_owner"]["failed_works"],
            quiescence["quiescent"],
        )

    _prepare_works(database, "failed")
    assert answers() == (0, 0, 1, True)
    connection = sqlite3.connect(database)
    with connection:
        connection.execute("DELETE FROM review_preparation_work")
        connection.execute("DELETE FROM review_preparation_scans")
    connection.close()
    _prepare_works(database)
    assert answers() == ((1, 0, 0, False) if failures == 1 else (0, 1, 0, True))


def test_a_case_kept_for_a_recent_write_is_scheduled_to_retire(
    tmp_path: Path,
) -> None:
    """A case kept for a recent write retires at the first discovery once the
    write is 30 days old, which can move the headline with no request: it is
    scheduled, apart from quiet. A kept case asks no advice, so its failed
    cover answer is neither retrying nor waiting.

    Negative control: without the actionable check the kept case's failed
    answer is counted as retrying and the install is not quiet."""
    store = OwnerStore(tmp_path, _plain_report())
    try:
        written_at = _write_kept_title(store)
        assert store.admit(
            _read_back_kept(), now=written_at + KEPT_CASE_SECONDS - 1
        ) == ("superseded")
        kept = store.case.review_case_id
    finally:
        store.close()
    database = tmp_path / "owner.sqlite"
    _fail_cover_answers(database, 1, review_case_id=kept)
    _prepare_works(database)

    report = _assemble(database, _recovery(tmp_path / "provider-recovery.sqlite"))

    quiescence = cast("dict[str, dict[str, object]]", report["quiescence"])
    assert quiescence["scheduled"]["kept_for_recent_write"] == 1
    assert (
        quiescence["scheduled"]["next_kept_retirement_at"]
        == written_at + KEPT_CASE_SECONDS
    )
    assert quiescence["will_run"]["cover_answers_retrying"] == 0
    assert quiescence["waiting_for_owner"]["cover_answers_waiting"] == 0
    assert cast("dict[str, object]", report["quiescence"])["quiescent"] is True


class _CoverReferences(NamedTuple):
    """The cover rules discovery reads from the composed cover service."""

    policy: str
    replay: str


def _choose_cover(
    repository: SQLiteMetadataReportRepository, root: Path
) -> tuple[MetadataReport, str]:
    """The owner chooses a cover on the work's case through the real command.
    Returns the work's report and its case."""
    first = _cover_report(
        root, connection="primary", library="ebooks", item="covered", identity="4"
    )
    chosen_case = _admit_report(repository, first)
    comparer = _compare_cover(repository, root, chosen_case, first)
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(chosen_case))["case"]
    )
    document = json.loads(
        cast("str", repository.current_cover_consideration_document(chosen_case))
    )
    chosen = next(
        candidate
        for candidate in document["candidates"]
        if candidate["selectable"] and not candidate["incumbent"]
    )
    # The live authority the comparison was made under and the owner's
    # cover check, as the app binds them when it composes the service.
    repository.bind_current_cover_authority(
        document["policy_reference"], document["replay_reference"]
    )
    repository.bind_owner_cover_validation(comparer.require_owner_cover)
    proposal = next(row for row in case.proposals if row["destination"] == "cover")
    repository.record_human_decision(
        HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination="cover",
            actor="owner",
            outcome="accept",
            selected_value={"kind": "cover", "value": chosen["artifact_id"]},
            idempotency_key="synthetic-owner-cover-0001",
            occurred_at=10,
        ),
        cover_consideration_id=document["consideration_id"],
        cover_confirmation={
            "expected_selection_id": None,
            "confirm_unverified_match": True,
        },
    )
    return first, chosen_case


def _cover_chosen_then_read_again(
    tmp_path: Path, *, fetching: bool
) -> tuple[Path, _CoverReferences]:
    """The owner chooses a cover on the work's case through the real command;
    the work is read again into a new case, whose covers are compared while
    a source is still answering when `fetching`. Returns the database and
    the live cover rules."""
    database = tmp_path / "application.sqlite3"
    repository = open_repository(database)
    try:
        first, chosen_case = _choose_cover(repository, tmp_path)
        # The file was rewritten since: a new reading, a new case.
        later = _rewritten(first)
        later_case = _admit_report(repository, later, first)
        assert later_case != chosen_case
        service = _compare_cover(
            repository, tmp_path, later_case, later, fetching=fetching
        )
        compared = cast(
            "str", repository.current_cover_consideration_document(later_case)
        )
        assert json.loads(compared)["provider_fetching"] is fetching
        references = _CoverReferences(
            json.loads(compared)["policy_reference"], service.replay_reference
        )
    finally:
        repository.close()
    return database, references


def _discovered(database: Path, references: _CoverReferences) -> tuple[str, str]:
    """The stage and state discovery itself leaves the unchanged work in, the
    app started again with no source answering."""
    repository = open_repository(database)
    try:
        repository.bind_cover_consideration_currentness(lambda *_identity: False)
        (file_identity,) = repository._connection.execute(
            "SELECT file_identity FROM review_preparation_work"
        ).fetchone()
        entry = CatalogueEntry(
            "primary",
            "ebooks",
            "library-a",
            "covered",
            0,
            "Covered",
            (),
            True,
            False,
            "singular-supported",
            file_identity,
            "/synthetic.epub",
            "epub",
            "/media",
            source_fingerprint=_hex("source"),
        )
        repository.request_review_scan(
            "primary", "ebooks", "library-a", _hex("producer"), 300
        )
        discovery = repository.claim_review_pipeline_action(301)
        assert discovery is not None
        assert discovery.stage == "discovery"
        repository.complete_review_discovery(
            discovery,
            2,
            _hex("c"),
            (entry,),
            302,
            cover_policy_reference=references.policy,
            cover_replay_reference=references.replay,
        )
        return cast(
            "tuple[str, str]",
            repository._connection.execute(
                "SELECT stage,state FROM review_preparation_work"
            ).fetchone(),
        )
    finally:
        repository.close()


@pytest.mark.parametrize(
    ("fetching", "work", "counted", "discovered"),
    (
        (
            True,
            "complete",
            ("will_run", "cover_checks_waiting_on_a_source"),
            ("projection", "queued"),
        ),
        (False, "complete", None, ("complete", "complete")),
        (
            True,
            "failed",
            ("waiting_for_owner", "failed_works"),
            ("extraction", "failed"),
        ),
    ),
    ids=("answering", "answered", "answering-then-failed"),
)
def test_a_chosen_cover_whose_check_waited_on_a_source_will_be_compared_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fetching: bool,
    work: str,
    counted: tuple[str, str] | None,
    discovered: tuple[str, str],
) -> None:
    """A chosen cover whose case was compared while a source was still
    answering owes the check its answer; once no source answers, the next
    discovery projects the work again and compares its cover once more
    (#2268), so it will run. A comparison made with no source answering ran
    the check, and discovery leaves the work complete. A work whose next
    reading failed and waits for the owner is left as it is, so its cover
    check is not counted to run (#2665). The report agrees with what
    discovery itself does with the same work.

    Negative control: without the class (the report before #2268), nothing
    is counted to run while discovery would run the work again."""
    database, references = _cover_chosen_then_read_again(tmp_path, fetching=fetching)
    _prepare_works(database, work)
    recovery = _recovery(tmp_path / "provider-recovery.sqlite")

    def busy() -> dict[tuple[str, str], object]:
        quiescence = cast(
            "dict[str, dict[str, object]]", _assemble(database, recovery)["quiescence"]
        )
        return {
            (block, key): value
            for block in ("will_run", "waiting_for_owner")
            for key, value in quiescence[block].items()
            if value
        }

    # Until the check carries the choice to the new case it stands on the
    # replaced one, where the scheduler retires it (#2665).
    replaced = {("will_run", "cover_decisions_to_retire"): 1} if fetching else {}
    assert busy() == {**replaced, **({} if counted is None else {counted: 1})}
    with monkeypatch.context() as patched:
        patched.setattr(settled, "_cover_check_rows", lambda _connection: [])
        assert busy() == {
            **replaced,
            **({counted: 1} if work == "failed" and counted else {}),
        }
    assert _discovered(database, references) == discovered


def test_a_cover_choice_whose_case_has_ended_is_retired_by_the_scheduler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A chosen cover whose work was read again with nothing left to ask no
    longer has a current case. The scheduler retires it on its next walk,
    without consent and also while writes are paused, so it will run (#2665);
    then nothing is left of it.

    A choice on a current case stays unresolved, though the retirement's own
    read finds it too: whether it binds stands on the live cover rules and
    the picture's file, which the copies do not hold.

    Negative control: without the retirement's read the ended case's choice
    counts as unresolved as well."""
    database = tmp_path / "application.sqlite3"
    recovery = _recovery(tmp_path / "provider-recovery.sqlite")
    to_retire = {"will_run.cover_decisions_to_retire": 1}
    unresolved = {"undetermined.writes_unresolved": 1}

    def writes() -> dict[str, object]:
        quiescence = cast(
            "dict[str, dict[str, object]]", _assemble(database, recovery)["quiescence"]
        )
        found = {
            f"{block}.{key}": value
            for block in ("will_run", "waiting_for_owner", "undetermined")
            for key, value in quiescence[block].items()
            if value and key != "writes_paused"
        }
        flags = cast("dict[str, object]", quiescence)
        assert flags["quiescent"] is not bool(found)
        return found

    repository = open_repository(database)
    try:
        first, chosen_case = _choose_cover(repository, tmp_path)
        (pending,) = repository.pending_field_effect_decision_documents(100)
        choice = ContinuousGuardedApplication._decision(pending)
        assert choice.review_case_id == chosen_case
        assert repository._connection.execute(
            settled._STALE_COVER_DECISION_SQL, (choice.decision_id,)
        ).fetchone()
        assert writes() == unresolved

        quiet = _for_item(
            _plain_report("Quiet copy", "9", "1", actionable=False), "covered", "4"
        )
        assert not _admit_report(repository, quiet, first)
        assert repository.pending_field_effect_decision_documents(100) == (pending,)
        assert writes() == to_retire
        with monkeypatch.context() as patched:
            patched.setattr(
                settled, "_STALE_COVER_DECISION_SQL", "SELECT 1 WHERE ? IS 0"
            )
            assert writes() == unresolved

        repository.set_field_effect_paused(True, 400)
        assert writes() == to_retire
        # It retires the choice before it needs the library's own writer.
        key = ("primary", "ebooks")
        scheduler = ContinuousGuardedApplication(
            repository,
            {key: cast("GuardedFieldApplication", None)},
            {key: FakeCapabilityObserver(CAPABILITY)},
            PersistedFieldEffectAuthority(repository),
            (key,),
            lambda: 401,
            lambda *_: None,
        )
        assert scheduler.schedule() == 0
        assert repository.pending_field_effect_decision_documents(100) == ()
        assert writes() == {}
    finally:
        repository.close()


def test_a_chosen_cover_without_consent_waits_for_permission(tmp_path: Path) -> None:
    """Whether the owner's chosen cover binds stands on the live cover rules
    and the picture's file, which the copies do not hold. Without consent to
    write covers the scheduler writes it in neither case, so it waits for the
    owner's permission and the install can be quiet (#2913). With consent it
    stays unresolved.

    Positive control: with the live cover check bound, the choice binds."""
    tmp_path.chmod(0o700)
    selected = _selected_cover(tmp_path)
    database = tmp_path / "application.sqlite3"
    repository = selected.repository
    try:
        repository.record_human_decision(
            selected.decision,
            cover_consideration_id=str(selected.consideration["consideration_id"]),
            cover_confirmation={
                "expected_selection_id": None,
                "confirm_unverified_match": False,
            },
        )
        snapshot = PersistedFieldEffectAuthority(repository).resolve(selected.decision)
        key = (snapshot.connection, snapshot.library)
    finally:
        repository.close()
    configuration = replace(
        _configuration(),
        connections=(
            TargetConnectionConfiguration(
                key[0], "https://synthetic.invalid", "/synthetic/primary.secret"
            ),
        ),
        libraries=(
            LibraryConfiguration(
                key[1], key[0], "library-a", "ebook", "books", ("hardcover-main",)
            ),
        ),
    )
    recovery = _recovery(tmp_path / "provider-recovery.sqlite")

    report = _assemble(database, recovery, configuration)

    assert _write_queue(report) == {"waiting_for_owner.writes_awaiting_permission": 1}
    assert cast("dict[str, object]", report["quiescence"])["quiescent"] is True
    repository = open_repository(database)
    try:
        repository.grant_field_effect_consents(key[0], (key[1],), ("cover",), 200)
    finally:
        repository.close()
    report = _assemble(database, recovery, configuration)
    assert _write_queue(report) == {"undetermined.writes_unresolved": 1}


@pytest.mark.parametrize(
    "state", ("complete", "failed"), ids=("finished", "failed-for-the-owner")
)
def test_a_work_a_cover_write_marked_will_be_prepared_again(
    tmp_path: Path, state: str
) -> None:
    """A verified cover write marks its work, and an admitted book link its
    own, for the next discovery to prepare afresh; neither asks for a scan.
    The next one, the library poll's or a restart's, reads the work again,
    also one whose failure waits for the owner, so the install is not quiet
    (#2665).

    Negative control: unmarked, discovery leaves the same work as it is, and
    the install is quiet."""
    database = tmp_path / "application.sqlite3"
    repository = open_repository(database)
    report = _cover_report(
        tmp_path, connection="primary", library="ebooks", item="covered", identity="4"
    )
    _admit_report(repository, report)
    repository.close()
    _prepare_works(database, state)
    recovery = _recovery(tmp_path / "provider-recovery.sqlite")
    references = _CoverReferences("policy", "replay")

    def marked() -> tuple[object, object]:
        quiescence = cast(
            "dict[str, dict[str, object]]", _assemble(database, recovery)["quiescence"]
        )
        return (
            quiescence["will_run"]["works_marked_to_prepare_again"],
            quiescence["quiescent"],
        )

    assert marked() == (0, True)
    unread = ("complete" if state == "complete" else "extraction", state)
    assert _discovered(database, references) == unread
    connection = sqlite3.connect(database)
    with connection:
        connection.execute("UPDATE review_preparation_scans SET state='completed'")
        mark_preparation_work_fresh(connection, "primary", "ebooks", "covered")
    connection.close()

    assert marked() == (1, False)
    assert _discovered(database, references) == ("extraction", "queued")


def test_a_library_given_a_source_will_be_scanned_again(tmp_path: Path) -> None:
    """A save that gives a library a source marks its closed scan, and the next
    start or Resume scans it, so the install is not quiet until then (#1495)."""
    database = tmp_path / "application.sqlite3"
    repository = open_repository(database)
    report = _cover_report(
        tmp_path, connection="primary", library="ebooks", item="covered", identity="4"
    )
    _admit_report(repository, report)
    repository.close()
    _prepare_works(database, "complete")
    recovery = _recovery(tmp_path / "provider-recovery.sqlite")

    def given() -> tuple[object, object]:
        quiescence = cast(
            "dict[str, dict[str, object]]", _assemble(database, recovery)["quiescence"]
        )
        return (
            quiescence["will_run"]["libraries_given_a_source"],
            quiescence["quiescent"],
        )

    assert given() == (0, True)
    connection = sqlite3.connect(database)
    with connection:
        request_source_scans(connection, (("primary", "ebooks"),), 300)
    connection.close()
    assert given() == (1, False)


# A7 (GitHub review 6499855447): the field-effect scheduler's own work.


class _Stop(BaseException):
    """A stop in the middle of a send, as stopping the app leaves one."""


class _CountingObserver(FakeCapabilityObserver):
    """The library's capability answers, counting each time it is asked."""

    def __init__(self) -> None:
        super().__init__(CAPABILITY)
        self.asked = 0

    def observe(self, plan: FieldEffectPlan) -> CapabilityObservation:
        self.asked += 1
        return super().observe(plan)


def _write_scheduler(
    store: OwnerStore, observer: FakeCapabilityObserver | None = None
) -> ContinuousGuardedApplication:
    """The app's field-effect scheduler over the store, as a restart builds it."""
    key = ("primary", "ebooks")
    return ContinuousGuardedApplication(
        store.repository,
        {key: store.service},
        {key: FakeCapabilityObserver(CAPABILITY) if observer is None else observer},
        PersistedFieldEffectAuthority(store.repository),
        (key,),
        store.clock,
        lambda *_: None,
    )


def _permit(store: OwnerStore) -> None:
    """The owner's consent to write titles, persisted and seen by the service."""
    store.repository.grant_field_effect_consents(
        "primary", ("ebooks",), ("title",), store.clock()
    )
    store.consent.allow(connection="primary", library="ebooks", destination="title")


def _planned(store: OwnerStore) -> str:
    """Plan the pending title as the scheduler does and seed the library."""
    _permit(store)
    assert _write_scheduler(store).schedule() == 1
    selected = store.repository.next_field_effect_plan_id(None)
    assert selected is not None
    store.target.seed(store.repository.get_field_effect(selected[0]).plan)
    return selected[0]


def _circuit_open(store: OwnerStore, plan_id: str) -> FieldEffectOperation:
    """Three refused sends, then the circuit stops the write."""
    for _ in range(3):
        store.target.fail_next = True
        assert store.service.apply(plan_id).state == "retryable"
    stopped = store.service.apply(plan_id)
    assert (stopped.state, stopped.failure) == ("stale", "circuit_open")
    return stopped


def _write_queue(report: dict[str, object]) -> dict[str, object]:
    """Every write count the report holds that is not zero, by block."""
    quiescence = cast("dict[str, dict[str, object]]", report["quiescence"])
    return {
        f"{block}.{key}": value
        for block in ("will_run", "waiting_for_owner", "undetermined")
        for key, value in quiescence[block].items()
        if "write" in key and value
    }


def test_a_pending_automatic_write_is_not_settled(tmp_path: Path) -> None:
    """The review's case: a title Automatic decided and the scheduler would
    plan next. Without the owner's consent, as on a report-only install, the
    scheduler plans nothing, so the install is quiet but waits for the owner;
    with consent the write runs. Each answer is the scheduler's own.

    Negative control: before A7 every count was zero and `settled` true."""
    store, report, _ = title_store(tmp_path)
    try:
        store.publish(report)
        assert queued_write(store) is not None
        database = tmp_path / "owner.sqlite"
        recovery = _recovery(tmp_path / "provider-recovery.sqlite")

        unpermitted = _assemble(database, recovery)

        flags = cast("dict[str, object]", unpermitted["quiescence"])
        assert (flags["quiescent"], flags["settled"]) == (True, False)
        assert _write_queue(unpermitted) == {
            "waiting_for_owner.writes_awaiting_permission": 1
        }
        assert _write_scheduler(store).schedule() == 0
        assert store.repository.next_field_effect_plan_id(None) is None

        _permit(store)
        permitted = _assemble(database, recovery)

        flags = cast("dict[str, object]", permitted["quiescence"])
        assert (flags["quiescent"], flags["settled"]) == (False, False)
        assert _write_queue(permitted) == {"will_run.writes_pending": 1}
        scheduler = _write_scheduler(store)
        assert scheduler.schedule() == 1
        selected = store.repository.next_field_effect_plan_id(None)
        assert selected is not None
        store.target.seed(store.repository.get_field_effect(selected[0]).plan)
        assert scheduler.run_cycle() is True
        assert store.patches == [selected[0]]
        assert store.repository.get_field_effect(selected[0]).state == "verified"

        written = _assemble(database, recovery)

        flags = cast("dict[str, object]", written["quiescence"])
        assert (flags["quiescent"], flags["settled"]) == (True, True)
        assert _write_queue(written) == {}
    finally:
        store.close()


def test_a_title_changed_in_audiobookshelf_adds_no_write(tmp_path: Path) -> None:
    """A value the owner typed in Audiobookshelf over Automatic's write holds
    the field (ADR-0085, Amendment 7): Automatic decides nothing for it, so
    the scheduler plans nothing and the report counts no write, quiet and
    settled. Each answer is the scheduler's own.

    Negative control: the owner's answer, then Resume, hands the field back,
    and the same reading of the report counts the write Automatic queues."""
    store, report, _ = title_store(tmp_path)
    try:
        database = tmp_path / "owner.sqlite"
        recovery = _recovery(tmp_path / "provider-recovery.sqlite")
        automatic_writes_first(store, report)
        edited = rewritten(report, title="Typed In Audiobookshelf")
        store.publish(edited)
        held = store.repository._connection.execute(
            "SELECT destination FROM owner_library_edits"
        ).fetchall()
        assert held == [("title",)]
        assert queued_write(store) is None
        assert _write_scheduler(store).schedule() == 0

        quiet = _assemble(database, recovery)

        flags = cast("dict[str, object]", quiet["quiescence"])
        assert (flags["quiescent"], flags["settled"]) == (True, True)
        assert _write_queue(quiet) == {}

        store.decide("keep_current")
        store.publish(rewritten(edited, publisher="Changed Elsewhere"))
        assert resume(
            store.repository, store.case.review_case_id, "title", store.clock()
        )
        assert queued_write(store) is not None

        handed_back = _assemble(database, recovery)

        flags = cast("dict[str, object]", handed_back["quiescence"])
        assert (flags["quiescent"], flags["settled"]) == (False, False)
        assert _write_queue(handed_back) == {"will_run.writes_pending": 1}
        assert _write_scheduler(store).schedule() == 1
    finally:
        store.close()


_AUTOMATIC_STATES = frozenset(
    {
        "automatic-off",
        "automatic-off-paused",
        "ready-safety-paused",
        "ready-safety-suspended",
        "reading-replaced",
    }
)


def _rewritten(first: MetadataReport) -> MetadataReport:
    """The work's next reading after its file was rewritten, as a recent
    write leaves it: the same report over new content."""
    return MetadataReport.create(
        target=first.target,
        file=replace(first.file, content_digest="d" * 64),
        local_claims=first.local_claims,
        local_reasons=first.local_reasons,
        providers=first.providers,
        cover_sources=first.cover_sources,
    )


def _automatic_write_state(
    store: OwnerStore, name: str, plan_id: str
) -> Callable[[], None]:
    """Leave the ready automatic write `plan_id` waiting as `name` names:
    outside Automatic, held by its safety, or decided on a replaced reading;
    return the scheduler's own check of what it does with it next."""
    repository = store.repository

    def selected() -> str | None:
        chosen = repository.next_field_effect_plan_id(None)
        return None if chosen is None else chosen[0]

    if name in {"automatic-off", "automatic-off-paused"}:
        if name == "automatic-off-paused":
            repository.set_field_effect_paused(True, store.clock())
        # The owner leaves Automatic, as Enter Preview does.
        assert repository.enter_shadow_preview(store.clock(), ("ebooks",)) == (
            "preview"
        )

        def check() -> None:
            scheduler = _write_scheduler(store)
            for _ in range(3):
                scheduler.run_cycle()
                store.ticks += 10**5
            assert selected() is None
            assert store.patches == []
            if name == "automatic-off-paused":
                repository.set_field_effect_paused(False, store.clock())
                assert selected() is None
            # Only the posture holds it. Turn on Automatic needs a finished
            # reconciliation this store has no preparation to run, so the row
            # is set as `activate_qualified_automatic` sets it.
            repository._connection.execute(
                "UPDATE metadata_policy_state SET posture='automatic' WHERE singleton=1"
            )
            repository._connection.commit()
            assert selected() == plan_id

    elif name in {"ready-safety-paused", "ready-safety-suspended"}:
        # The owner's Pause, or a suspension Automatic records on a failed
        # admission, after the plan was made: the deferral passes the ready
        # plan by, and neither lifts by itself (#2338).
        if name == "ready-safety-paused":
            repository.pause_automatic_safety(True, store.clock())
        else:
            repository.set_automatic_safety_state(
                AutomaticSafetyState(False, "automatic_authority_failed", ()),
                store.clock(),
            )

        def check() -> None:
            scheduler = _write_scheduler(store)
            for _ in range(3):
                store.ticks += 10**6
                scheduler.run_cycle()
            assert selected() is None
            assert store.patches == []
            assert repository.lift_field_effect_holds(store.ticks + 10**6) == 0
            assert selected() is None
            if name == "ready-safety-paused":
                repository.pause_automatic_safety(False, store.clock())
            else:
                repository.recover_automatic_safety(store.clock(), None)
            assert selected() == plan_id

    else:
        assert name == "reading-replaced", name
        # The work is read again and preparation has not admitted the new
        # report yet: Automatic's plan waits, as its evidence was replaced
        # (#2325).
        (document,) = repository._connection.execute(
            "SELECT document FROM metadata_reports WHERE report_id="
            "(SELECT report_id FROM current_metadata_reports)"
        ).fetchone()
        first = MetadataReport.from_json(document)
        later = _rewritten(first)
        repository.publish(later, lambda: True, first.report_id)

        def check() -> None:
            assert selected() is None
            assert repository.field_effect_deferred(plan_id)
            # Admission ends the wait; the ordinary guards then end the plan.
            store.admit(later)
            assert not repository.field_effect_deferred(plan_id)

    return check


def _write_state(store: OwnerStore, name: str) -> Callable[[], None]:
    """Leave one write in the named state; return the scheduler's own check
    of what it does with it next."""
    repository = store.repository
    plan_id = _planned(store)

    def selected() -> str | None:
        chosen = repository.next_field_effect_plan_id(None)
        return None if chosen is None else chosen[0]

    def check() -> None:
        assert selected() == plan_id

    if name == "paused":
        repository.set_field_effect_paused(True, store.clock())

        def check() -> None:
            assert selected() is None
            assert _write_scheduler(store).run_cycle() is False
            assert store.patches == []

    elif name in _AUTOMATIC_STATES:
        check = _automatic_write_state(store, name, plan_id)

    elif name == "deferred":
        repository.suspend_field_effect_capability(
            scope="destination",
            connection="primary",
            destination="title",
            reason="unexpected_effect_behavior",
            changed_at=store.clock(),
        )

        def check() -> None:
            assert selected() is None
            assert repository.lift_field_effect_holds(store.ticks + 10**6) == 1
            assert selected() == plan_id

    elif name == "interrupted":

        def stop(_plan: object) -> None:
            raise _Stop

        store.target.before_apply = stop
        with pytest.raises(_Stop):
            store.service.apply(plan_id)

        def check() -> None:
            assert repository.get_field_effect(plan_id).state == "applying"
            # Restart recovery takes it, and the next claim sends it again.
            assert repository.pending_field_effect_plan_ids(100) == (plan_id,)
            assert store.service.apply(plan_id).state == "retryable"
            assert selected() == plan_id

    elif name in {
        "retrying",
        "held",
        "held-by-refusal",
        "held-by-refusal-paused",
        "safety-paused",
        "safety-suspended",
    }:
        stopped = _circuit_open(store, plan_id)
        due = stopped.updated_at + field_hold_seconds(1) + 1

        def check() -> None:
            assert repository.revive_due_field_effect_retries(due) == 1

        if name.startswith("safety"):
            # The owner's Pause, or a suspension Automatic records on a failed
            # admission; neither lifts by itself.
            if name == "safety-paused":
                repository.pause_automatic_safety(True, store.clock())
            else:
                repository.set_automatic_safety_state(
                    AutomaticSafetyState(False, "automatic_authority_failed", ()),
                    store.clock(),
                )

            def check() -> None:
                scheduler = _write_scheduler(store)
                for _ in range(3):
                    store.ticks += 10**6
                    scheduler.run_cycle()
                assert repository.get_field_effect(plan_id).state == "stale"
                assert repository.revive_due_field_effect_retries(due + 10**7) == 0
                if name == "safety-paused":
                    repository.pause_automatic_safety(False, store.clock())
                else:
                    repository.recover_automatic_safety(store.clock(), None)
                assert repository.revive_due_field_effect_retries(due + 10**7) == 1

        if name == "held":
            repository.suspend_field_effect_capability(
                scope="connection",
                connection="primary",
                destination="title",
                reason="connection_unavailable",
                changed_at=store.clock(),
            )

            def check() -> None:
                assert repository.revive_due_field_effect_retries(due + 10**7) == 0
                # Any answer from the connection clears the lost connection.
                repository.clear_field_effect_capability_suspension(
                    scope="connection",
                    connection="primary",
                    destination="",
                    reason="connection_unavailable",
                    observed_at=store.clock(),
                )
                assert repository.revive_due_field_effect_retries(due + 10**7) == 1

        if name.startswith("held-by-refusal"):
            if name == "held-by-refusal-paused":
                repository.set_field_effect_paused(True, store.clock())
            repository.suspend_field_effect_capability(
                scope="destination",
                connection="primary",
                destination="title",
                reason="insufficient_permission",
                changed_at=store.clock(),
            )

            def check() -> None:
                assert repository.revive_due_field_effect_retries(due + 10**7) == 0
                # The scheduler's own refused-field walk takes it (#2454), also
                # while writes are paused, and an allowing answer lifts the
                # refusal; the write then goes unless writes are paused.
                work_id = repository.get_field_effect(plan_id).plan.work_id
                assert repository.next_refused_field_effect_writes(
                    (("primary", "ebooks"),), {}
                ) == (("primary", "ebooks", work_id, "title", plan_id),)
                observer = _CountingObserver()
                observer.category = "allowed"
                _write_scheduler(store, observer)._run_until_idle()
                assert observer.asked == 1
                assert (
                    repository.field_effect_capability_suspension("primary", "title")
                    is None
                )
                assert repository.revive_due_field_effect_retries(due + 10**7) == (
                    0 if name == "held-by-refusal-paused" else 1
                )

    elif name == "stopped":
        store.target.seed(
            replace(repository.get_field_effect(plan_id).plan, target_version="changed")
        )
        stopped = store.service.apply(plan_id)
        assert (stopped.state, stopped.failure) == ("stale", "target_changed")

        def check() -> None:
            assert repository.revive_due_field_effect_retries(10**9) == 0
            assert selected() is None
            assert _write_scheduler(store).schedule() == 0
            summary = repository.field_effect_activity_summary()
            assert summary["owner_action_required"] == 1

    elif name == "waiting_for_target":
        store.target.fail_read_after_apply_for = {plan_id}
        assert store.service.apply(plan_id).state == "reconciling"
        assert repository.claim_next_field_effect_action(store.clock(), plan_id)
        repository.suspend_field_effect_capability(
            scope="connection",
            connection="primary",
            destination="title",
            reason="connection_unavailable",
            changed_at=store.clock(),
        )

        def check() -> None:
            # Each pass probes the connection; nothing else takes it.
            assert repository.field_effect_readbacks_waiting() == {
                ("primary", "ebooks")
            }
            assert repository.pending_field_effect_plan_ids(100) == ()
            assert repository.pending_field_effect_action_plan_ids(100) == ()

    elif name in {"cleanup", "cleanup-exhausted"}:
        assert store.service.apply(plan_id).state == "verified"
        # A cleanup owed for the plan's recovery bytes, as a cover write
        # leaves one, at its last attempt or past it.
        repository._connection.execute(
            "INSERT INTO field_effect_cleanups VALUES(?,'pending',?,1,'{}')",
            (plan_id, 2 if name == "cleanup" else 3),
        )
        repository._connection.commit()

        def check() -> None:
            # At its last failure: one with attempts left is due, one out of
            # them waits a day (#2211).
            assert repository.pending_field_effect_cleanups(100, 1) == (
                (plan_id,) if name == "cleanup" else ()
            )

    return check


# By state, the class its negative control takes out of the report's read, with
# the class's own term, and where the write then counts.
_WITHOUT_CLASS = {
    "ready-safety-paused": (
        settled._AUTOMATIC_READY_HELD_SQL,
        "safety_held",
        "undetermined.writes_deferred",
    ),
    "ready-safety-suspended": (
        settled._AUTOMATIC_READY_HELD_SQL,
        "safety_held",
        "undetermined.writes_deferred",
    ),
    "reading-replaced": (
        _FIELD_EFFECT_DEFERRED_SQL,
        "deferred",
        "will_run.writes_ready",
    ),
}


@pytest.mark.parametrize(
    ("name", "key", "quiescent", "settled_flag"),
    (
        ("ready", "will_run.writes_ready", False, False),
        ("interrupted", "will_run.writes_interrupted", False, False),
        ("retrying", "will_run.writes_retrying", False, False),
        ("cleanup", "will_run.write_cleanups", False, False),
        ("paused", "waiting_for_owner.writes_paused", True, False),
        ("automatic-off", "waiting_for_owner.writes_automatic_off", True, False),
        ("automatic-off-paused", "waiting_for_owner.writes_paused", True, False),
        ("safety-paused", "waiting_for_owner.writes_automatic_safety", True, False),
        (
            "safety-suspended",
            "waiting_for_owner.writes_automatic_safety",
            True,
            False,
        ),
        (
            "ready-safety-paused",
            "waiting_for_owner.writes_automatic_safety",
            True,
            False,
        ),
        (
            "ready-safety-suspended",
            "waiting_for_owner.writes_automatic_safety",
            True,
            False,
        ),
        ("stopped", "waiting_for_owner.writes_stopped", True, False),
        ("deferred", "undetermined.writes_deferred", False, False),
        ("reading-replaced", "undetermined.writes_deferred", False, False),
        ("held", "undetermined.writes_held", False, False),
        ("held-by-refusal", "will_run.writes_held_by_library_refusal", False, False),
        (
            "held-by-refusal-paused",
            "will_run.writes_held_by_library_refusal",
            False,
            False,
        ),
        (
            "waiting_for_target",
            "undetermined.writes_waiting_for_target",
            False,
            False,
        ),
    ),
    ids=(
        "ready",
        "interrupted",
        "retrying",
        "cleanup",
        "paused",
        "automatic-off",
        "automatic-off-paused",
        "safety-paused",
        "safety-suspended",
        "ready-safety-paused",
        "ready-safety-suspended",
        "stopped",
        "deferred",
        "reading-replaced",
        "held",
        "held-by-refusal",
        "held-by-refusal-paused",
        "waiting-for-target",
    ),
)
def test_each_write_is_classed_by_what_the_scheduler_does_with_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    key: str | None,
    quiescent: bool,
    settled_flag: bool,
) -> None:
    """A plan, a stopped write or a cleanup is counted where the scheduler's
    own reads put it: run by itself, held for the owner, or held by what a
    copy does not show, which keeps the install from reading settled.

    Negative controls, run here (`_WITHOUT_CLASS`): without the safety class a
    ready plan Automatic's safety holds counts as deferred, and without the
    deferral one whose reading was replaced counts as ready."""
    store, report, _ = title_store(tmp_path)
    try:
        store.publish(report)
        check = _write_state(store, name)
        database = tmp_path / "owner.sqlite"

        assembled = _assemble(database, _recovery(tmp_path / "recovery.sqlite"))

        flags = cast("dict[str, object]", assembled["quiescence"])
        assert _write_queue(assembled) == ({} if key is None else {key: 1})
        assert (flags["quiescent"], flags["settled"]) == (quiescent, settled_flag)
        assert flags["undetermined_reason"] == (
            "write_readiness_needs_live_state"
            if key is not None and key.startswith("undetermined")
            else None
        )
        assert flags["quiescent_apart_from_daily_retries"] is quiescent
        if name in _WITHOUT_CLASS:
            term, kind, counted = _WITHOUT_CLASS[name]
            removed = f" WHEN {term} THEN '{kind}'"
            assert settled._WRITE_PLANS_SQL.count(removed) == 1
            with monkeypatch.context() as patched:
                patched.setattr(
                    settled,
                    "_WRITE_PLANS_SQL",
                    settled._WRITE_PLANS_SQL.replace(removed, ""),
                )
                without = _assemble(database, _recovery(tmp_path / "without.sqlite"))
            assert _write_queue(without) == {counted: 1}
        check()
    finally:
        store.close()


class _RemovedFiles:
    """The retained-cover folder as removals reach it: each removed digest."""

    def __init__(self) -> None:
        self.removed: list[str] = []

    def keep(self, digest: str, content: bytes) -> None:
        raise AssertionError("nothing is kept here")

    def remove(self, digest: str) -> None:
        self.removed.append(digest)


def _owe_removal(store: OwnerStore, attempt: int, failed_at: int) -> str:
    """A verified write whose retained original's removal is pending at
    `attempt`, its last failure at `failed_at`; returns the digest."""
    repository = store.repository
    plan_id = _planned(store)
    assert store.service.apply(plan_id).state == "verified"
    digest = hashlib.sha256(b"original").hexdigest()
    repository._connection.execute(
        "INSERT INTO retained_cover_bindings SELECT plan_id,decision_id,"
        "connection_name,library_name,work_id,?,8,? FROM field_effects "
        "WHERE plan_id=?",
        (digest, failed_at, plan_id),
    )
    repository._connection.execute(
        "INSERT INTO retained_cover_removals VALUES(?,'released','pending',?,?)",
        (plan_id, attempt, failed_at),
    )
    repository._connection.commit()
    return digest


def _flags(report: dict[str, object]) -> tuple[object, object, object]:
    flags = cast("dict[str, object]", report["quiescence"])
    return (
        flags["quiescent"],
        flags["quiescent_apart_from_daily_retries"],
        flags["settled"],
    )


@pytest.mark.parametrize("day_passed", (False, True), ids=("before", "after"))
def test_a_retained_cover_removal_out_of_attempts_is_a_daily_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, day_passed: bool
) -> None:
    """A removal that failed its three attempts is tried again a day after its
    last failure, by the scheduler's own cleanup pass, so it is counted as a
    daily retry whether or not that day has come: the install is quiet only
    apart from daily retries, and not settled. The old `attempt<3` filter
    reported the same store quiet and settled (#1418)."""
    store, report, _ = title_store(tmp_path)
    try:
        store.publish(report)
        failed_at = 10**6
        digest = _owe_removal(store, 3, failed_at)
        now = failed_at + CLEANUP_RETRY_SECONDS - (0 if day_passed else 1)
        database = tmp_path / "owner.sqlite"
        recovery = _recovery(tmp_path / "recovery.sqlite")

        assembled = _assemble(database, recovery)

        assert _write_queue(assembled) == {"will_run.write_cleanups_daily": 1}
        assert _flags(assembled) == (False, True, False)
        with monkeypatch.context() as old:
            # The filter this report had before: it drops the removal.
            old.setattr(
                settled,
                "_WRITE_CLEANUPS_SQL",
                settled._WRITE_CLEANUPS_SQL.replace(
                    "WHERE state='pending') cleanup",
                    "WHERE state='pending' AND attempt<3) cleanup",
                ),
            )
            quiet = _assemble(database, recovery)
            assert _write_queue(quiet) == {}
            assert _flags(quiet) == (True, True, True)

        # The scheduler's cleanup pass takes it once its day has passed.
        files = _RemovedFiles()
        retention = CoverRetention(
            files, store.repository, lambda plan_id: None, lambda: now
        )
        assert retention.run_removals() == (1 if day_passed else 0)
        assert files.removed == ([digest] if day_passed else [])
        after = _assemble(database, recovery)
        assert _write_queue(after) == (
            {} if day_passed else {"will_run.write_cleanups_daily": 1}
        )
        assert _flags(after) == (
            (True, True, True) if day_passed else (False, True, False)
        )
    finally:
        store.close()


def test_a_retained_cover_removal_with_attempts_left_is_no_daily_retry(
    tmp_path: Path,
) -> None:
    """Below its third attempt a removal is taken at the next pass: it is a
    write cleanup, and the install is not quiet even apart from daily
    retries."""
    store, report, _ = title_store(tmp_path)
    try:
        store.publish(report)
        digest = _owe_removal(store, 2, 10**6)
        assembled = _assemble(
            tmp_path / "owner.sqlite", _recovery(tmp_path / "recovery.sqlite")
        )

        assert _write_queue(assembled) == {"will_run.write_cleanups": 1}
        assert _flags(assembled) == (False, False, False)
        files = _RemovedFiles()
        retention = CoverRetention(
            files, store.repository, lambda plan_id: None, lambda: 10**6
        )
        assert retention.run_removals() == 1
        assert files.removed == [digest]
    finally:
        store.close()


def test_a_recovery_file_cleanup_out_of_attempts_is_a_daily_retry(
    tmp_path: Path,
) -> None:
    """A cleanup of a write's recovery bytes that failed its three attempts
    is tried again a day after its last failure, as a retained cover's
    removal is, so it is a daily retry: the install is quiet only apart from
    daily retries, and not settled. The old `attempt<3` filter reported the
    same store quiet and settled (#2211)."""
    store, report, _ = title_store(tmp_path)
    try:
        store.publish(report)
        check = _write_state(store, "cleanup-exhausted")
        assembled = _assemble(
            tmp_path / "owner.sqlite", _recovery(tmp_path / "recovery.sqlite")
        )

        assert _write_queue(assembled) == {"will_run.write_cleanups_daily": 1}
        assert _flags(assembled) == (False, True, False)
        check()
        # Due once its day has passed.
        assert (
            len(
                store.repository.pending_field_effect_cleanups(
                    100, 1 + CLEANUP_RETRY_SECONDS
                )
            )
            == 1
        )
    finally:
        store.close()


def test_a_decision_no_reader_can_parse_is_unresolved_and_stops_the_walk(
    tmp_path: Path,
) -> None:
    """The scheduler's parser refuses the document, and its walk never gets
    past it; the report counts it as unresolved, for no library, and the
    install is neither quiet nor settled."""
    document = json.dumps({"schema_version": "unknown-decision"})

    class _Unreadable:
        def __init__(self) -> None:
            self.pages = 0

        def pending_field_effect_decision_documents(
            self, limit: int, after: tuple[int, str] | None = None
        ) -> tuple[str, ...]:
            self.pages += 1
            return (document,) * limit

    with pytest.raises(FieldEffectError):
        ContinuousGuardedApplication._decision(document)
    unreadable = _Unreadable()
    rows = settled._write_decision_rows(
        cast("SQLiteMetadataReportRepository", unreadable)
    )
    assert rows == [(None, None, "unresolved", 1)]
    assert unreadable.pages == 1

    database = _quiet_store(tmp_path)
    recovery = _recovery(tmp_path / "provider-recovery.sqlite")
    snapshot, reads = _read(database)
    reads["write_decisions"] = rows
    configuration = _configuration()
    cold = cold_start.assemble_cold_start_report(
        configuration, snapshot, None, {}, _GENERATED_AT, None, None
    )
    assembled = settled.assemble_settled_library_report(
        configuration,
        cold,
        snapshot,
        reads,
        settled._read_settlement(recovery, 1),
        _GENERATED_AT,
    )
    flags = cast("dict[str, object]", assembled["quiescence"])
    assert _write_queue(assembled) == {"undetermined.writes_unresolved": 1}
    assert (flags["quiescent"], flags["settled"]) == (False, False)


def test_the_owner_holds_are_the_product_s_own_terms() -> None:
    """The posture and safety terms the report names are spelled exactly as
    the scheduler's deferral and a stopped write's hold spell them."""
    # A ready automatic plan is deferred outside Automatic or while its
    # safety holds it (#2338), which the report splits into its two owner
    # holds; a stopped write is held by the same safety term.
    assert settled._AUTOMATIC_DEFERRED_TERM_SQL in _FIELD_EFFECT_DEFERRED_SQL
    # The deferral reads the origin once, so its automatic branch spells the
    # same holds without it (#2709).
    assert (
        "WHEN 'automatic_policy' THEN ((NOT "
        + settled._AUTOMATIC_POSTURE_SQL
        + " OR "
        + _AUTOMATIC_EFFECT_HELD_SQL
        + ")"
    ) in _FIELD_EFFECT_DEFERRED_SQL
    assert "OR " + _AUTOMATIC_EFFECT_HELD_SQL + ")" in _STOPPED_WRITE_BLOCKED_SQL
    # A refusal holds a stopped write on its field, or on the subtitle it
    # carries, as the stopped write's hold pairs them.
    pairing = (
        "suspension.destination=effect.destination "
        "OR (suspension.destination='subtitle' "
        "AND json_extract(effect.document,'$.plan.subtitle_companion') IS NOT NULL)"
    )
    assert pairing in settled._LIBRARY_REFUSED_SQL
    assert pairing in _STOPPED_WRITE_BLOCKED_SQL


def test_a_stopped_write_the_library_refused_is_asked_about_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stopped write held by the library's refusal of its field, with no
    pending decision on that field, is asked about again by the scheduler
    itself (#2454): its idle walk asks the library about the refused field
    through the stopped write, an allowing answer lifts the refusal, and the
    write goes once its wait has passed. So it is machine work, and the
    install is not quiet.

    Negative control: the class of review 6 counts it as an owner wait,
    which reads the install as quiet."""
    store, report, _ = title_store(tmp_path)
    try:
        store.publish(report)
        repository = store.repository
        plan_id = _planned(store)
        _circuit_open(store, plan_id)
        repository.suspend_field_effect_capability(
            scope="destination",
            connection="primary",
            destination="title",
            reason="insufficient_permission",
            changed_at=store.clock(),
        )
        store.ticks += field_hold_seconds(1) + 10
        assert repository.pending_field_effect_decision_counts() == ()
        database = tmp_path / "owner.sqlite"
        recovery = _recovery(tmp_path / "recovery.sqlite")

        assembled = _assemble(database, recovery)

        flags = cast("dict[str, object]", assembled["quiescence"])
        assert _write_queue(assembled) == {"will_run.writes_held_by_library_refusal": 1}
        assert (flags["quiescent"], flags["settled"]) == (False, False)

        # Negative control: the class of review 6, as an owner wait.
        def owner_wait(
            configured: Callable[[str], list[tuple[object, ...]]],
            settled_reads: dict[str, object],
        ) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
            will_run, waiting, undetermined = write_queue(configured, settled_reads)
            waiting["writes_held_by_library_refusal"] = will_run.pop(
                "writes_held_by_library_refusal"
            )
            return will_run, waiting, undetermined

        write_queue = settled._write_queue
        with monkeypatch.context() as patched:
            patched.setattr(settled, "_write_queue", owner_wait)
            before = _assemble(database, recovery)
        flags = cast("dict[str, object]", before["quiescence"])
        assert _write_queue(before) == {
            "waiting_for_owner.writes_held_by_library_refusal": 1
        }
        assert flags["quiescent"] is True

        # The running scheduler asks the library by itself; once it allows
        # the field the refusal is lifted and the write goes.
        sent = len(store.patches)
        observer = _CountingObserver()
        observer.category = "allowed"
        store.service._capabilities = observer
        scheduler = _write_scheduler(store, observer)
        for _ in range(30):
            scheduler._run_until_idle()
            store.ticks += 10**4
        assert observer.asked >= 1
        assert repository.field_effect_capability_suspension("primary", "title") is None
        assert _plan_failures(database) == [("verified", None)]
        assert store.patches[sent:] == [plan_id]
        assert _write_queue(_assemble(database, recovery)) == {}
    finally:
        store.close()


def _plan_failures(database: Path) -> list[tuple[str, str | None]]:
    """Each write plan's state and failure, read from the owner's database."""
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    try:
        return [
            (cast("str", state), cast("str | None", failure))
            for state, failure in connection.execute(
                "SELECT state,json_extract(document,'$.failure') "
                "FROM field_effects ORDER BY plan_id"
            ).fetchall()
        ]
    finally:
        connection.close()


def test_a_refused_write_on_a_lost_connection_is_asked_about_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write that stopped after its third re-plan for a lost connection,
    whose field the library has also refused, with no pending decision on
    that field: once its wait has passed it is its connection's probe, and
    the probe asks the library about its field. So it is held, not an owner
    wait: the running scheduler asks the library, an answer that allows the
    field clears the refusal with the lost connection, and the write goes.
    The refused-field walk leaves it to that probe while the connection is
    lost (#2454).

    Negative control: without the lost connection's term it reads as a
    write the refused-field walk asks about, which that walk does not."""
    store, report, _ = title_store(tmp_path)
    try:
        store.publish(report)
        repository = store.repository
        _planned(store)
        database = tmp_path / "owner.sqlite"
        scheduler = _write_scheduler(store)
        for _ in range(12):
            store.target.unavailable_scope_next = "connection"
            store.target.unavailable_reason_next = "connection_unavailable"
            scheduler.run_cycle()
            store.ticks += 700
            if _plan_failures(database) == [("stale", "connection_exhausted")]:
                break
        store.target.unavailable_scope_next = None
        assert _plan_failures(database) == [("stale", "connection_exhausted")]
        assert (
            repository.field_effect_capability_suspension("primary", "")
            == "connection_unavailable"
        )
        repository.suspend_field_effect_capability(
            scope="destination",
            connection="primary",
            destination="title",
            reason="insufficient_permission",
            changed_at=store.clock(),
        )
        store.ticks += field_hold_seconds(1) + 10
        assert repository.pending_field_effect_decision_counts() == ()
        recovery = _recovery(tmp_path / "recovery.sqlite")

        assembled = _assemble(database, recovery)

        flags = cast("dict[str, object]", assembled["quiescence"])
        assert _write_queue(assembled) == {"undetermined.writes_held": 1}
        assert flags["quiescent"] is False
        assert flags["undetermined_reason"] == "write_readiness_needs_live_state"
        assert (
            repository.next_refused_field_effect_writes((("primary", "ebooks"),), {})
            == ()
        )

        # Negative control: without the lost connection's term the refusal
        # reads as the refused-field walk's work.
        lost = " AND NOT " + settled._CONNECTION_LOST_SQL
        assert lost in settled._WRITE_PLANS_SQL
        with monkeypatch.context() as patched:
            patched.setattr(
                settled,
                "_WRITE_PLANS_SQL",
                settled._WRITE_PLANS_SQL.replace(lost, ""),
            )
            before = _assemble(database, recovery)
        flags = cast("dict[str, object]", before["quiescence"])
        assert _write_queue(before) == {"will_run.writes_held_by_library_refusal": 1}
        assert flags["undetermined_reason"] is None

        # The library now allows the field and the connection answers: the
        # running scheduler asks, and the write goes.
        observer = _CountingObserver()
        observer.category = "allowed"
        store.service._capabilities = observer
        scheduler = _write_scheduler(store, observer)
        for _ in range(10):
            scheduler._run_until_idle()
            store.ticks += 10**4
        assert observer.asked == 3
        assert repository.field_effect_capability_suspension("primary", "title") is None
        assert repository.field_effect_capability_suspension("primary", "") is None
        assert _plan_failures(database) == [("verified", None)]
        assert len(store.patches) == 1
    finally:
        store.close()


def test_a_decision_whose_field_the_library_refused_is_asked_about_again(
    tmp_path: Path,
) -> None:
    """With consent, a decision whose field the library refused is not an
    owner wait: the scheduler records the refusal, and since that moves the
    database its unsolicited walk asks the library again within ten minutes,
    for as long as it refuses, and plans the write once it allows it. So the
    install is not quiet.

    Negative control: counted as `writes_pending` before review 5."""
    store, report, _ = title_store(tmp_path)
    try:
        store.publish(report)
        _permit(store)
        observer = _CountingObserver()
        observer.category = "insufficient_permission"
        scheduler = _write_scheduler(store, observer)
        # The app's loop: cycles until one finds nothing to take.
        while scheduler.run_cycle():
            pass
        assert observer.asked == 1
        repository = store.repository
        assert (
            repository.field_effect_capability_suspension("primary", "title")
            == "insufficient_permission"
        )

        assembled = _assemble(
            tmp_path / "owner.sqlite", _recovery(tmp_path / "recovery.sqlite")
        )

        flags = cast("dict[str, object]", assembled["quiescence"])
        assert _write_queue(assembled) == {"will_run.writes_refused_by_library": 1}
        assert (flags["quiescent"], flags["settled"]) == (False, False)
        # The running scheduler asks again by itself, once its unsolicited
        # walk finds the database moved on.
        for _ in range(20):
            scheduler.run_cycle()
            store.ticks += 300
        assert observer.asked >= 5
        assert repository.next_field_effect_plan_id(None) is None
        # Once the library allows the field, the write is planned.
        observer.category = "allowed"
        assert _write_scheduler(store, observer).schedule() == 1
        assert repository.field_effect_capability_suspension("primary", "title") is None
        assert repository.next_field_effect_plan_id(None) is not None
    finally:
        store.close()


@pytest.mark.parametrize("read", ("binding", "consent"), ids=("binding", "consent"))
def test_a_storage_fault_in_the_decision_walk_is_raised_as_the_scheduler_raises_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """A storage fault binding a decision or reading its consent says nothing
    about the decision: the scheduler raises it, and so does the report
    rather than count the decision unresolved.

    Negative control: counted as `writes_unresolved` before review 5."""
    store, report, _ = title_store(tmp_path)
    try:
        store.publish(report)
        _permit(store)

        def fault(*_: object, **__: object) -> object:
            raise FieldEffectError("persistence")

        if read == "binding":
            monkeypatch.setattr(PersistedFieldEffectAuthority, "resolve", fault)
        else:
            monkeypatch.setattr(
                SQLiteMetadataReportRepository, "current_field_effect_consent", fault
            )
        with pytest.raises(FieldEffectError) as scheduled:
            _write_scheduler(store).schedule()
        assert scheduled.value.code == "persistence"
        with pytest.raises(FieldEffectError) as reported:
            settled._write_decision_rows(store.repository)
        assert reported.value.code == "persistence"
    finally:
        store.close()


def test_activity_before_the_earliest_recorded_request_leaves_no_lower_bound(
    tmp_path: Path,
) -> None:
    """The review's sequence (A8): the last access at 1000, then Scan now
    reusing a scan row requested at 1500 with no new provider request. The
    lower bound would be negative, so it is unknown; the upper bound stands.

    Negative control: before A8 `elapsed_to_quiescence_seconds` was -500."""
    database = tmp_path / "application.sqlite3"
    _store(database)
    connection = sqlite3.connect(database)
    with connection:
        _scan(connection, "completed", requested=1500, updated=1600)
    connection.close()

    report = _assemble(database, _recovery(tmp_path / "provider-recovery.sqlite"))

    quiescence = cast("dict[str, dict[str, object]]", report["quiescence"])
    assert cast("dict[str, object]", report["quiescence"])["settled"] is True
    assert quiescence["timing"] == {
        "earliest_request_at": 1500,
        "last_provider_activity_at": 1000,
        "quiet_for_seconds": _GENERATED_AT - 1000,
        "elapsed_to_quiescence_seconds": None,
        "elapsed_to_quiescence_unavailable_reason": "activity_before_earliest_request",
        "elapsed_upper_bound_seconds": _GENERATED_AT - 1500,
    }

    # With no scan recorded there is no first request to count from.
    unscanned = tmp_path / "unscanned.sqlite3"
    _store(unscanned)
    report = _assemble(unscanned, _recovery(tmp_path / "unscanned-recovery.sqlite"))
    timing = cast("dict[str, dict[str, object]]", report["quiescence"])["timing"]
    assert (
        timing["elapsed_to_quiescence_seconds"],
        timing["elapsed_to_quiescence_unavailable_reason"],
        timing["elapsed_upper_bound_seconds"],
    ) == (None, "no_request_or_activity", None)


def test_an_unreadable_recovery_copy_is_refused(tmp_path: Path) -> None:
    other = tmp_path / "other.sqlite"
    other.write_bytes(b"")
    with pytest.raises(SystemExit, match="^--recovery-database is unreadable$"):
        settled._read_settlement(other, 1)


def test_media_reconcile_with_the_cold_start_stored_basis(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    _store(database)

    report = _assemble(database)

    cold = cast("dict[str, object]", report["cold_start"])
    (cold_library,) = cast("list[dict[str, object]]", cold["libraries"])
    (library,) = cast("list[dict[str, object]]", report["libraries"])
    media = cast("dict[str, dict[str, object]]", library["media"])
    ebook = media["ebook"]
    stored_basis = cast("dict[str, object]", cold_library["attention_stored_basis"])
    per_case = cast("dict[str, dict[str, dict[str, object]]]", stored_basis["per_case"])
    stored = cast("dict[str, object]", ebook["attention_stored"])
    assert {key: stored[key] for key in ("cases", "fields", "fields_per_case")} == (
        per_case["ebook"]["with_covers"]
    )
    # Both cases ask: the series of one and the competing title of the other.
    assert stored["works"] == stored_basis["works"] == 2
    assert stored["rate"] == round(2 / 3, 4)
    assert ebook["items"] == {
        "report_only": 0,
        "evidence_only": 0,
        "admitted": 2,
        "superseded": 0,
        "no_case": 1,
        "retired": 0,
    }
    assert ebook["works"] == cast("dict[str, int]", cold["totals"])["works"] == 3
    assert (ebook["eligible"], ebook["cases"]) == (3, 2)
    assert ebook["attention_live"] == {**stored}
    assert media["audiobook"]["works"] == 0
    headline = cast("dict[str, object]", report["headline"])
    assert headline["basis"] == "stored_cover_authority_with_covers"
    assert (headline["works"], headline["questions"], headline["books_asking"]) == (
        3,
        stored["fields"],
        stored["cases"],
    )
    assert headline["questions_per_100_books"] == round(
        100 * cast("int", stored["fields"]) / 3, 2
    )
    assert (
        cast("dict[str, dict[str, object]]", headline["by_medium"])["audiobook"][
            "questions_per_100_books"
        ]
        is None
    )
    assert cast("dict[str, object]", headline["live"])["unavailable_reason"] is None


def test_live_attention_is_unavailable_beside_a_current_cover(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    repository = open_repository(database)
    _publish_current_cover_consideration(
        repository,
        root=tmp_path,
        connection="primary",
        library="ebooks",
        item="covered",
        identity="4",
    )
    repository.close()

    report = _assemble(database)

    (library,) = cast("list[dict[str, object]]", report["libraries"])
    media = cast("dict[str, dict[str, object]]", library["media"])
    assert media["ebook"]["attention_live"] is None
    assert library["attention_live_unavailable_reason"] == (
        "current_cover_authority_unavailable"
    )
    (cold_library,) = cast(
        "list[dict[str, object]]",
        cast("dict[str, object]", report["cold_start"])["libraries"],
    )
    # The stored basis still answers, as cold-start's does.
    assert (
        cast("dict[str, object]", media["ebook"]["attention_stored"])["works"]
        == (cast("dict[str, object]", cold_library["attention_stored_basis"])["works"])
    )
    live = cast(
        "dict[str, object]", cast("dict[str, object]", report["headline"])["live"]
    )
    assert live == {
        "works": None,
        "questions": None,
        "questions_per_100_books": None,
        "books_asking": None,
        "books_asking_per_100_books": None,
        "unavailable_reason": "current_cover_authority_unavailable",
    }


def _library(works: int, fields: int, cases: int) -> dict[str, object]:
    block = {
        "works": works,
        "attention_stored": {"fields": fields, "cases": cases},
        "attention_live": None,
    }
    empty = {**block, "works": 0, "attention_stored": {"fields": 0, "cases": 0}}
    return {"media": {"audiobook": block, "ebook": empty}}


def test_the_headline_rounds_per_100_books_and_is_null_without_books() -> None:
    headline = settled._headline([_library(3, 1, 1), _library(4, 2, 1)], True)

    assert headline["works"] == 7
    assert headline["questions"] == 3
    assert headline["questions_per_100_books"] == 42.86
    assert headline["books_asking_per_100_books"] == 28.57
    by_medium = cast("dict[str, dict[str, object]]", headline["by_medium"])
    assert by_medium["ebook"]["works"] == 0
    assert by_medium["ebook"]["questions_per_100_books"] is None
    assert settled._headline([], False)["questions_per_100_books"] is None


def test_every_provider_status_lands_in_one_lane_outcome() -> None:
    statuses = {status.value: 1 for status in ProviderStatus}
    rows = settled._lane_outcomes(
        [
            {"provider": "zeta", "lanes": {**statuses, "future_status": 2}},
            {"provider": "alpha", "lanes": {}},
        ]
    )

    assert rows == [
        {"provider": "alpha", **{outcome: 0 for outcome in settled._LANE_OUTCOMES}},
        {
            "provider": "zeta",
            "answered": 1,
            "no_match": 1,
            "throttled": 1,
            "source_failure": 4,
            "refused": 4,
            "not_asked": 3,
            "unknown": 2,
        },
    ]
    assert set(settled._LANE_CLASS) == set(statuses)


def test_extraction_failures_count_by_medium_code_and_owner_hold(
    tmp_path: Path,
) -> None:
    database = tmp_path / "application.sqlite3"
    open_repository(database).close()
    connection = sqlite3.connect(database)
    with connection:
        scan = _scan(connection, "completed")
        _work(connection, scan, "a", "failed", code="unreadable_media", root="track_2")
        _work(connection, scan, "b", "failed", code="unreadable_media")
        _work(connection, scan, "c", "failed", code="configuration", retry_at=None)
        _work(connection, scan, "d", "failed", stage="provider", code="provider")
        other = _scan(connection, "completed", library="elsewhere")
        _work(connection, other, "e", "failed", library="elsewhere", code="unknown")
    connection.close()
    configuration = replace(
        _configuration(),
        libraries=(replace(_configuration().libraries[0], media_kind="book"),),
    )

    report = _assemble(database, configuration=configuration)

    (library,) = cast("list[dict[str, object]]", report["libraries"])
    # No report names the medium and the library says only "book".
    assert library["extraction_failures"] == {
        "total": 3,
        "retrying": 2,
        "waiting_for_owner": 1,
        "with_track_root": 1,
        "by_medium": {
            "audiobook": {},
            "ebook": {},
            "unknown": {"configuration": 1, "unreadable_media": 2},
        },
    }
    assert library["failures_by_stage"] == {"extraction": 3, "provider": 1}
    quiescence = cast("dict[str, dict[str, object]]", report["quiescence"])
    # The unconfigured library's failure is not counted.
    assert quiescence["will_run"]["failed_retrying"] == 3
    assert quiescence["waiting_for_owner"]["failed_works"] == 1

    ebooks = _assemble(database)
    (library,) = cast("list[dict[str, object]]", ebooks["libraries"])
    failures = cast("dict[str, dict[str, object]]", library["extraction_failures"])
    assert failures["by_medium"]["ebook"] == {"configuration": 1, "unreadable_media": 2}


def test_an_item_discovery_cannot_read_waits_for_the_owner(tmp_path: Path) -> None:
    """Discovery fails an item with no file, an unreadable or oversized one and
    an audiobook of too many files until the owner changes the item: no pass
    tries one again, so each waits for the owner and the install can be quiet
    while they are listed (#2913). The rows are discovery's own."""
    database = tmp_path / "application.sqlite3"
    repository = open_repository(database)
    try:

        def refused(
            item: str, unread: str | None = None, excluded: str | None = None
        ) -> CatalogueEntry:
            return CatalogueEntry(
                "primary",
                "ebooks",
                "library-a",
                item,
                1,
                "Unread",
                (),
                False,
                False,
                "needs-attention",
                unread=unread,
                excluded=excluded,
            )

        repository.request_review_scan(
            "primary", "ebooks", "library-a", _hex("producer"), 300
        )
        discovery = repository.claim_review_pipeline_action(301)
        assert discovery is not None
        repository.complete_review_discovery(
            discovery,
            1,
            _hex("c"),
            (
                refused("no-file", unread="no_media"),
                refused("unreadable", unread="unreadable"),
                refused("oversized", unread="oversized"),
                refused("wide", excluded="too_many_audio_files"),
            ),
            302,
        )
        # Nothing is left for the pipeline to claim, however late.
        assert repository.claim_review_pipeline_action(_GENERATED_AT) is None
    finally:
        repository.close()
    recovery = _recovery(
        tmp_path / "provider-recovery.sqlite",
        jobs=(("p1", "ebooks", 1, "complete", 0),),
    )

    report = _assemble(database, recovery)

    quiescence = cast("dict[str, Any]", report["quiescence"])
    assert quiescence["will_run"]["failed_retrying"] == 0
    assert quiescence["waiting_for_owner"]["failed_works"] == 4
    assert quiescence["quiescent"] is True
    (library,) = cast("list[dict[str, object]]", report["libraries"])
    failures = cast("dict[str, object]", library["extraction_failures"])
    assert (failures["retrying"], failures["waiting_for_owner"]) == (0, 4)


def _decision_store(database: Path) -> dict[str, object]:
    """One title candidate decided, plus a copy recorded a generation earlier."""
    from tests.support.evidence_led_titles import isbn_title_report, publish_title_case

    repository = open_repository(database)
    titled = MetadataReport.from_json(
        isbn_title_report(
            titles=("Example Title", "Example Title"),
            provider_languages=("English", "en"),
            local_language="UND",
        ).to_json()
    )
    publish_title_case(repository, titled)
    # The store's own connection carries the functions its triggers call.
    connection = repository._connection
    with connection:
        row = connection.execute(
            "SELECT decision_id,review_case_id,destination,idempotency_digest,"
            "occurred_at,document,policy_generation FROM automatic_decisions"
        ).fetchone()
        document = json.loads(row[5])
        document["policy_generation"] = row[6] - 1
        connection.execute(
            "INSERT INTO automatic_decisions VALUES(?,?,?,?,?,?,?)",
            (
                "automatic_decision_" + _hex("earlier"),
                row[1],
                row[2],
                _hex("earlier-digest"),
                row[4],
                json.dumps(document),
                row[6] - 1,
            ),
        )
    repository.close()
    return cast("dict[str, object]", json.loads(row[5]))


def test_automatic_decisions_count_the_latest_generation_by_effect(
    tmp_path: Path,
) -> None:
    database = tmp_path / "application.sqlite3"
    _decision_store(database)
    configuration = replace(
        _configuration(),
        libraries=(
            LibraryConfiguration(
                "audiobooks", "primary", "library-b", "audiobook", None, ()
            ),
            *_configuration().libraries,
        ),
    )

    report = _assemble(database, configuration=configuration)

    libraries = {
        library["library"]: library
        for library in cast("list[dict[str, object]]", report["libraries"])
    }
    decisions = cast("dict[str, object]", libraries["ebooks"]["automatic_decisions"])
    # The fixture's report holds a title, which the candidate replaces.
    assert cast("dict[str, object]", decisions["by_destination"]) == {
        "title": {
            "keep": 0,
            "ignore": 0,
            "fill": 0,
            "replace": 1,
            "same_as_current": 0,
            "unclassified": 0,
        }
    }
    assert decisions["excluded_earlier_generations"] == 1
    # Cold-start counts the one field once too, and the copy an earlier policy
    # recorded beside it (#2342).
    cold = cast("dict[str, object]", report["cold_start"])
    cold_libraries = {
        library["library"]: library
        for library in cast("list[dict[str, object]]", cold["libraries"])
    }
    assert cold_libraries["ebooks"]["automatic_decisions"] == [
        {"destination": "title", "outcome": "candidate", "count": 1}
    ]
    assert cold_libraries["ebooks"]["automatic_decisions_earlier_generations"] == 1
    corroboration = cold_libraries["ebooks"]["automatic_decision_corroboration"]
    assert sum(cast("dict[str, int]", corroboration).values()) == 1
    assert cold_libraries["audiobooks"]["automatic_decisions_earlier_generations"] == 0
    assert libraries["audiobooks"]["automatic_decisions"] == {
        "by_destination": {},
        "excluded_earlier_generations": 0,
    }


def test_a_decision_is_named_by_what_it_does_to_the_field() -> None:
    report = _plain_report("Runner work", "5", "6", actionable=False)
    document = report.to_json()
    empty = MetadataReport.create(
        target=replace(
            report.target,
            fields=tuple(
                TargetField(field.destination, TargetFieldState.MISSING, None)
                if field.destination is TargetDestination.TITLE
                else field
                for field in report.target.fields
            ),
        ),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
    ).to_json()
    proposal = json.dumps(
        {
            "results": [
                {
                    "alternatives": [
                        {"alternative_id": "same", "assessment": "preserves_target"},
                        {"alternative_id": "other", "assessment": "replaces_target"},
                    ]
                }
            ]
        }
    )
    kind = settled._decision_kind

    assert kind("title", "keep_current", None, None, None) == "keep"
    assert kind("title", "ignore", None, None, None) == "ignore"
    assert kind("title", "candidate", "other", document, proposal) == "replace"
    assert kind("title", "candidate", "same", document, proposal) == "same_as_current"
    assert kind("not_a_field", "candidate", "other", document, proposal) == (
        "unclassified"
    )
    assert kind("title", "candidate", "other", empty, proposal) == "fill"
    assert kind("title", "candidate", "same", empty, None) == "fill"


@pytest.mark.parametrize("option", ("fill_empty", "add", "replace"))
def test_an_automatic_genres_decision_on_the_held_value_is_same_as_current(
    tmp_path: Path, option: str
) -> None:
    """Automatic's genres candidate is one of its case's alternatives, read
    through the genre list, so a candidate that is the genre a work already
    holds in other letter case is named the same as current, not a replace
    (#1347 S14). The old source-named reading wrote a candidate outside the
    alternatives, which this read as a replace."""
    from tests.support.genre_reports import genre_report, publish_genre_case

    report = genre_report(
        current=("fantasy",),
        state=TargetFieldState.VALUE,
        genres=("Fantasy Fiction",),
    )
    repository = open_repository(tmp_path / "reports.sqlite")
    try:
        case_id, proposal = publish_genre_case(
            repository, report, options={"genres": option}
        )
        decisions = [
            json.loads(document)
            for document in repository.get_review_case_decisions(case_id)
            if json.loads(document)["destination"] == "genres"
        ]
    finally:
        repository.close()
    kinds = {
        settled._decision_kind(
            "genres",
            decision["outcome"],
            decision.get("candidate_id"),
            report.to_json(),
            proposal.to_json(),
        )
        for decision in decisions
    }
    # Fill only and Tidy and add keep the held spelling; Replace writes the
    # list's own, which reads as the same genre.
    assert kinds == ({"same_as_current"} if option == "replace" else {"keep"})


def _shadow_copy(
    connection: sqlite3.Connection,
    label: str,
    extras: tuple[tuple[str, str], ...],
    *,
    evaluated_at: int,
    report_id: str | None = None,
) -> list[dict[str, object]]:
    """A copy of the case's first outcome set with abstentions added.

    Each extra is (policy destination, reason) on a field of its own.
    """
    row = connection.execute(
        "SELECT review_case_id,report_id,proposal_set_id,resolved_policy_id,"
        "source_decision_set_id,document FROM shadow_decision_outcomes "
        "ORDER BY rowid LIMIT 1"
    ).fetchone()
    document = json.loads(row[5])
    for index, (policy_destination, reason) in enumerate(extras):
        extra = dict(document["outcomes"][0])
        extra.update(
            disposition="abstention",
            destination=f"{label}_{index}",
            policy_destination=policy_destination,
            reason_code=reason,
        )
        document["outcomes"].append(extra)
    connection.execute(
        "INSERT INTO shadow_decision_outcomes VALUES(?,?,?,?,?,?,?,?)",
        (
            "shadow_outcome_set_" + _hex(label),
            row[0],
            report_id or row[1],
            row[2],
            row[3],
            row[4],
            evaluated_at,
            json.dumps(document),
        ),
    )
    return cast("list[dict[str, object]]", document["outcomes"])


def test_abstentions_count_only_each_case_s_current_shadow_set(
    tmp_path: Path,
) -> None:
    database = tmp_path / "application.sqlite3"
    _decision_store(database)
    connection = sqlite3.connect(database)
    connection.create_function(
        "ml_pin_fingerprint", 2, _pin_fingerprint, deterministic=True
    )
    with connection:
        # The newest set for the case's own report and proposal set is
        # current; an older one and a newer one for another report are not.
        outcomes = _shadow_copy(
            connection,
            "current",
            (
                ("automatic", "insufficient_support"),
                ("automatic", "insufficient_support"),
                ("automatic", "no_eligible_action"),
                ("ask", "insufficient_support"),
            ),
            evaluated_at=10**8,
        )
        _shadow_copy(connection, "older", (("automatic", "old"),), evaluated_at=0)
        _shadow_copy(
            connection,
            "other_report",
            (("automatic", "other"),),
            evaluated_at=10**9,
            report_id="report_other",
        )
    connection.close()
    automatic = sorted(
        (value["destination"], value["reason_code"])
        for value in outcomes
        if value["disposition"] == "abstention"
        and value["policy_destination"] == "automatic"
    )
    others = sum(
        1
        for value in outcomes
        if value["disposition"] == "abstention"
        and value["policy_destination"] != "automatic"
    )

    report = _assemble(database)

    (library,) = cast("list[dict[str, object]]", report["libraries"])
    abstentions = cast("dict[str, dict[str, object]]", library["abstentions"])
    medium = "ebook"
    counted = cast("list[dict[str, object]]", abstentions[medium]["automatic"])
    assert sorted((row["destination"], row["reason_code"]) for row in counted) == (
        sorted(set(automatic))
    )
    assert sum(cast("int", row["count"]) for row in counted) == len(automatic)
    assert abstentions[medium]["other_total"] == others
    assert abstentions["audiobook"] == {"automatic": [], "other_total": 0}
    assert len(automatic) >= 3 and others >= 1


def test_audiobook_discovery_repeats_the_cold_start_figures() -> None:
    library: dict[str, dict[str, object]] = {
        "audiobook_outcomes": {
            "reports": 4,
            "evidence_only": {"total": 3},
            "not_recording_admitted": {"no_retained_recording_candidate": 2},
        },
        "dispatches": {"mean_per_item": 2.5, "never_dispatched": {"items": 1}},
        "attention_stored_basis": {
            "per_case": {"audiobook": {"with_covers": {"fields": 7}}}
        },
    }

    assert settled._audiobook_discovery(cast("dict[str, object]", library)) == {
        "reports": 4,
        "without_retained_recording_candidate": 2,
        "evidence_only": 3,
        "evidence_only_share": 0.75,
        "dispatches_per_item": 2.5,
        "items_with_provider_never_dispatched": 1,
        "attention_fields_on_cases": 7,
    }
    empty = {
        **library,
        "audiobook_outcomes": {**library["audiobook_outcomes"], "reports": 0},
    }
    assert (
        settled._audiobook_discovery(cast("dict[str, object]", empty))[
            "evidence_only_share"
        ]
        is None
    )


@pytest.mark.parametrize("source", ["--bootstrap", "--environment"])
def test_main_embeds_the_cold_start_report_and_redacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    database = tmp_path / "application.sqlite3"
    _seed_store_with_one_work(database)
    bootstrap = (
        _write_bootstrap(tmp_path / "review-bootstrap.json")
        if source == "--bootstrap"
        else _write_environment(tmp_path / "environment.txt")
    )
    recovery = _rule_store(tmp_path / "provider-recovery.sqlite")
    copies = {path: path.read_bytes() for path in (database, bootstrap, recovery)}
    arguments = [
        source,
        str(bootstrap),
        "--database",
        str(database),
        "--catalogue",
        str(tmp_path / "catalogue.sqlite3"),
        "--recovery-database",
        str(recovery),
    ]
    monkeypatch.setattr(cold_start.time, "time", lambda: 12_345.6)
    cold_output = io.StringIO()
    assert cold_start.main(arguments, stdout=cold_output) == 0
    output = io.StringIO()

    assert settled.main(arguments, stdout=output) == 0

    report = json.loads(output.getvalue())
    assert report["schema_version"] == settled.SETTLED_LIBRARY_REPORT_SCHEMA
    assert report["generated_at"] == 12_345
    assert report["cold_start"] == json.loads(cold_output.getvalue())
    assert report["cold_start"]["schema_version"] == cold_start.COLD_START_REPORT_SCHEMA
    assert (
        output.getvalue()
        == json.dumps(report, ensure_ascii=False, sort_keys=True, indent=1) + "\n"
    )
    assert {path: path.read_bytes() for path in copies} == copies
    assert report["settlement"]["jobs"]["total"] == 16
    text = output.getvalue()
    for leaked in (
        "Runner work",
        "item-1",
        "report-p",
        "review_case_",
        "alternative_",
        "member",
        _ACCESSED,
        *_STORE_SECRETS,
    ):
        assert leaked not in text, leaked
    assert re.search(r"report_[0-9a-f]{64}", text) is None
    again = io.StringIO()
    settled.main(arguments, stdout=again)
    assert again.getvalue() == text


def test_the_document_is_deterministic_and_holds_no_identity_of_the_store(
    tmp_path: Path,
) -> None:
    database = _busy(tmp_path, "owner")
    recovery = _rule_store(tmp_path / "provider-recovery.sqlite")
    report = _assemble(database, recovery)
    text = json.dumps(report, ensure_ascii=False)

    for leaked in (
        "Mistborn",
        "Quiet copy",
        "Accessed copy",
        "copy-one",
        "copy-two",
        "item-",
        "edition-1",
        "report-p",
        "review_work_",
        "review_case_",
        _ACCESSED,
    ):
        assert leaked not in text, leaked
    assert report == _assemble(database, recovery)


@pytest.mark.parametrize(
    "case",
    ("C1", "C3", "C8", "C11", "C12", "C14"),
    ids=(
        "config-and-bootstrap",
        "no-database-file",
        "no-saved-settings",
        "no-environment-file",
        "refused-environment-setting",
        "environment-and-bootstrap",
    ),
)
def test_main_refuses_what_the_cold_start_report_refuses(
    tmp_path: Path, case: str
) -> None:
    arguments = _refusal_arguments(case, tmp_path)
    with pytest.raises(SystemExit) as expected:
        cold_start.main(arguments, stdout=io.StringIO())
    output = io.StringIO()

    with pytest.raises(SystemExit) as raised:
        settled.main(arguments, stdout=output)

    assert raised.value.code == expected.value.code
    assert output.getvalue() == ""


def test_the_parser_is_the_cold_start_parser() -> None:
    def options(parser: argparse.ArgumentParser) -> list[tuple[str, ...]]:
        return sorted(tuple(action.option_strings) for action in parser._actions)

    assert options(cold_start.build_parser()) == options(
        cold_start.build_parser(settled.__doc__)
    )
    assert cold_start.build_parser().description == cold_start.__doc__
