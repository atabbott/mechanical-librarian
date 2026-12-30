"""The review-scan and target-connection half of review preparation.

Owns `review_preparation_scans`, the pause in the owner's singleton
`review_preparation_owner_control`, and `review_preparation_connection_conditions`: which
scan is current, whether preparation is running at all, and whether one target
connection may be reached, must be re-qualified, is deferred, or is held.

It also writes `review_preparation_work`, and that is deliberate rather than a
leak. A scan reset, a target-connection deferral and a recovery all discard the
work rows the previous posture produced, in the same transaction that records
the new posture -- separating them would put one atomic posture change across
two modules.

The pipeline-action lifecycle that consumes those work rows lives in
`review_preparation.py`. Measured at the split, the two halves make no calls to
each other in either direction: this module decides what preparation may run,
and the other module runs it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import cast

from mechanical_librarian.adapters.persistence.owner_field_answers import (
    RESUME_REPROJECTION_SQL,
)
from mechanical_librarian.adapters.persistence.policy_transitions import (
    release_removed_libraries_from_transition,
)
from mechanical_librarian.adapters.persistence.preparation_presentation import (
    accept_preparation_trigger,
    defer_preparation_library_addition,
    mark_preparation_recovery,
    refresh_preparation_presentation,
    refresh_preparation_run_state,
    refresh_preparation_work,
    waiting_preparation_additions,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    FAILURE_BACKOFF,
    make_failed_cover_answers_due,
    make_failed_preparation_work_due,
    recover_stranded_preparation_work,
    request_confirmed_decisions,
    request_matching_check,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _NOT_MATCHED_PACKAGE_SQL,
)
from mechanical_librarian.adapters.persistence.transactions import (
    ConnectionScoped,
    local_operation,
    plain_busy_cause,
    released_plain_busy,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.review_pipeline import (
    PipelineAction,
    PipelineProgress,
    ReviewPipelineError,
    ReviewPipelineGuardContention,
    ReviewPipelineReadContention,
    ReviewPipelineScanRequestContention,
    ReviewPipelineSettlementContention,
    ReviewPipelineStartContention,
    TargetConnectionCondition,
    is_first_boot_scan_id,
    pipeline_scan_id,
)
from mechanical_librarian.domain.preparation_presentation import PreparationTrigger
from mechanical_librarian.domain.validation import (
    non_negative_integer,
    prefixed_hex_identity,
)

# The buckets #641 names, with #1407's Not matched beside recorded, expressed
# once over the persisted columns that decide them. Order is the order an owner reads them in: the work has not
# started, it is moving through the stages, it is ready or recorded, or it
# could not finish.
#
# Every completed work is `checked`, and only a work that could not finish is
# blocked, so the terminal states partition on `state` alone (#966).
_BLOCKED_SQL = "w.state IN ('failed','stale')"
# What "done, and nothing is being asked of you" is, over one column: a
# completed work with no case, whether because its proposals found nothing to
# ask about or because no work identity was admitted for it at all.
_CASELESS_SQL = "w.state='complete' AND w.outcome IN ('no_case','evidence_only')"
# Of those, a work whose current package no provider matched is Not matched,
# by the predicate Library's lens and count read (#1407).
_UNMATCHED_PACKAGE_SQL = (
    "EXISTS (SELECT 1 FROM current_review_packages ml "
    "JOIN metadata_report_browse_facts facts ON facts.report_id=ml.report_id "
    "WHERE ml.connection_name=w.connection_name AND ml.library_name=w.library_name "
    "AND ml.item_id=w.item_id AND " + _NOT_MATCHED_PACKAGE_SQL + ")"
)
_RECORDED_SQL = _CASELESS_SQL + " AND NOT " + _UNMATCHED_PACKAGE_SQL
_NOT_MATCHED_SQL = _CASELESS_SQL + " AND " + _UNMATCHED_PACKAGE_SQL
# A work Resume's request sent back to projection still counts as the ready
# work it was until projection ends it again (C2b-12): the scan under way
# never counts fewer works checked.
_READY_SQL = (
    "((w.state='complete' AND w.outcome='case') OR " + RESUME_REPROJECTION_SQL + ")"
)
_CHECKED_SQL = (
    "(w.state IN ('complete','failed','stale') OR " + RESUME_REPROJECTION_SQL + ")"
)


# A terminal state is tested before a stage, because `stage` on a failed row is
# where it stopped rather than where it is. `extraction` is the one stage split
# by state: a work queued for extraction has not started, and one running it is
# being read, and those are different sentences to an owner watching.
_STAGE_BUCKETS = (
    ("queued", "w.state IN ('queued','delayed') AND w.stage='extraction'"),
    ("extracting", "w.state='running' AND w.stage='extraction'"),
    ("providers", "w.state IN ('queued','delayed','running') AND w.stage='provider'"),
    ("proposals", "w.state IN ('queued','delayed','running') AND w.stage='proposal'"),
    ("admission", "w.state IN ('queued','delayed','running') AND w.stage='admission'"),
    (
        "projection",
        "w.state IN ('queued','delayed','running') AND w.stage='projection' "
        "AND NOT " + RESUME_REPROJECTION_SQL,
    ),
    ("ready", _READY_SQL),
    # A recorded work belongs here rather than nowhere: the buckets partition
    # the scan, so `total == sum(stages)` needs a name for "done, evidence
    # recorded" that is neither an open case nor a blockage.
    ("recorded", _RECORDED_SQL),
    ("not_matched", _NOT_MATCHED_SQL),
    ("failed", _BLOCKED_SQL),
)
_STAGE_COUNT_SQL = ",".join(
    f"COALESCE(SUM(CASE WHEN {predicate} THEN 1 ELSE 0 END),0)"
    for _name, predicate in _STAGE_BUCKETS
)


_EMPTY_STAGES = tuple((name, 0) for name, _predicate in _STAGE_BUCKETS)
_preparation_fingerprint = prefixed_hex_identity("")


def _stages(row: tuple[object, ...], offset: int) -> tuple[tuple[str, int], ...]:
    return tuple(
        (name, int(cast(int, row[offset + index])))
        for index, (name, _predicate) in enumerate(_STAGE_BUCKETS)
    )


def request_cover_preparation(connection: sqlite3.Connection, now: int) -> None:
    """Ask for a scan of each library with a prepared cover, in the caller's transaction.

    A Current covers change moves the cover policy, but no work's catalogue
    facts change, so nothing else prepares its cover again. The scan's
    discovery queues each work whose cover comparison was prepared under
    another cover policy (#1363). A queued scan or a running one already asked
    to scan again is not asked twice, and paused preparation is not asked,
    as for description advice; the next scan does the same. A library whose
    first scan has ended is asked even while the first preparation runs,
    because nothing else would scan it before the poll, or at all after a
    scan that ended with failures.
    """
    if connection.execute(
        "SELECT paused FROM review_preparation_owner_control WHERE singleton=1"
    ).fetchone() == (1,):
        return
    rows = connection.execute(
        "SELECT s.connection_name,s.library_name,s.library_id,s.producer_fingerprint "
        "FROM review_preparation_scans s WHERE s.scan_id=(SELECT latest.scan_id "
        "FROM review_preparation_scans latest "
        "WHERE latest.connection_name=s.connection_name "
        "AND latest.library_name=s.library_name "
        "ORDER BY latest.requested_at DESC,latest.scan_id DESC LIMIT 1) "
        "AND EXISTS (SELECT 1 FROM current_review_case_lineages lineage "
        "JOIN current_cover_considerations cover "
        "ON cover.review_case_id=lineage.review_case_id "
        "WHERE lineage.connection_name=s.connection_name "
        "AND lineage.library_name=s.library_name) "
        "ORDER BY s.connection_name,s.library_name"
    ).fetchall()
    repository = SQLiteReviewScanRepository(connection)
    for target, library, library_id, producer in rows:
        repository.request_review_scan(
            target, library, library_id, producer, now, waiting_work=True
        )


def request_source_scans(
    connection: sqlite3.Connection, libraries: tuple[tuple[str, str], ...], now: int
) -> None:
    """Ask for a scan of each library a save gave a source, in the save's transaction.

    An open scan takes the request under the producer it has, and recovery
    then restarts it under the library's new one. A closed scan is only marked:
    the new producer is not known here, so the next start, or Resume while
    preparation is paused, requests the scan (`_request_marked_scans`). A
    library with no scan needs no request: its waiting addition or the first
    poll scans it (#1495). Nor does one added back during a pause, whose last
    scan can be open: its waiting addition scans it at Resume, under the
    producer it has then (#2938).
    """
    repository = SQLiteReviewScanRepository(connection)
    waiting = waiting_preparation_additions(connection)
    for target, library in libraries:
        if (target, library) in waiting:
            continue
        row = connection.execute(
            "SELECT scan_id,state,library_id,producer_fingerprint "
            "FROM review_preparation_scans "
            "WHERE connection_name=? AND library_name=? "
            "ORDER BY requested_at DESC,scan_id DESC LIMIT 1",
            (target, library),
        ).fetchone()
        if row is None:
            continue
        scan_id, state, library_id, producer = row
        if state in {"queued", "discovering", "processing"}:
            repository._request_review_scan_unpaused(
                target,
                library,
                library_id,
                producer,
                now,
                first_boot=False,
                trigger=PreparationTrigger.SOURCE_ADDED,
            )
        else:
            connection.execute(
                "UPDATE review_preparation_scans SET source_added=1 WHERE scan_id=?",
                (scan_id,),
            )


def _coded_failure(message: str, failure: Exception) -> MetadataReportError:
    """A refusal that keeps the failure's SQLite code and nothing else of it.

    A start that fails can print its whole exception chain, so the failure
    itself stays off it; the code is what the stop's log line reads (#2963).
    """
    refused = MetadataReportError(message)
    code = getattr(failure, "sqlite_errorcode", None)
    if type(code) is int:
        refused.sqlite_errorcode = code  # type: ignore[attr-defined]
    return refused


class SQLiteReviewScanRepository(ConnectionScoped):
    """Admit, pause, recover and gate the scans review preparation may run."""

    @local_operation
    def request_review_scan(
        self,
        connection: str,
        library: str,
        library_id: str,
        producer_fingerprint: str,
        requested_at: int,
        *,
        first_boot: bool = False,
        trigger: PreparationTrigger | None = None,
        waiting_work: bool = False,
    ) -> PipelineProgress:
        progress = self._request_review_scan(
            connection,
            library,
            library_id,
            producer_fingerprint,
            requested_at,
            first_boot=first_boot,
            trigger=trigger,
            defer_when_paused=False,
            waiting_work=waiting_work,
        )
        if progress is None:
            raise MetadataReportError("review preparation state is invalid")
        return progress

    @local_operation
    def request_library_addition(
        self,
        connection: str,
        library: str,
        library_id: str,
        producer_fingerprint: str,
        requested_at: int,
    ) -> PipelineProgress | None:
        return self._request_review_scan(
            connection,
            library,
            library_id,
            producer_fingerprint,
            requested_at,
            first_boot=False,
            trigger=PreparationTrigger.LIBRARY_ADDED,
            defer_when_paused=True,
        )

    @local_operation
    def deferred_library_additions(self) -> tuple[tuple[str, str], ...]:
        try:
            return tuple(
                self._connection.execute(
                    "SELECT connection_name,library_name "
                    "FROM review_preparation_presentation "
                    "WHERE row_kind='deferred_enrollment' ORDER BY ordinal"
                )
            )
        except sqlite3.Error as error:
            raise MetadataReportError(
                "review preparation persistence failed"
            ) from error

    def _request_review_scan(
        self,
        connection: str,
        library: str,
        library_id: str,
        producer_fingerprint: str,
        requested_at: int,
        *,
        first_boot: bool,
        trigger: PreparationTrigger | None,
        defer_when_paused: bool,
        waiting_work: bool = False,
    ) -> PipelineProgress | None:
        if (
            any(
                type(value) is not str or not 1 <= len(value) <= 128
                for value in (connection, library, library_id)
            )
            or not _preparation_fingerprint(producer_fingerprint)
            or not non_negative_integer(requested_at)
            or (trigger is not None and type(trigger) is not PreparationTrigger)
        ):
            raise MetadataReportError("review preparation request is invalid")
        transaction = self._transaction("request_review_scan")
        try:
            transaction.begin()
            control = self._connection.execute(
                "SELECT paused FROM review_preparation_owner_control WHERE singleton=1"
            ).fetchone()
            if control is None:
                raise MetadataReportError("review preparation control is unavailable")
            if bool(control[0]):
                if defer_when_paused:
                    defer_preparation_library_addition(
                        self._connection,
                        connection,
                        library,
                        requested_at,
                        cast(
                            int,
                            (
                                self._connection.execute(
                                    "SELECT revision FROM owner_settings WHERE singleton=1"
                                ).fetchone()
                                or (1,)
                            )[0],
                        ),
                    )
                    transaction.commit()
                    return None
                raise ReviewPipelineError("paused")
            progress = self._request_review_scan_unpaused(
                connection,
                library,
                library_id,
                producer_fingerprint,
                requested_at,
                first_boot=first_boot,
                trigger=trigger,
                waiting_work=waiting_work,
            )
            transaction.commit()
            return progress
        except BaseException as error:
            transaction.rollback()
            if not isinstance(error, Exception):
                interruption = error
            elif isinstance(error, (MetadataReportError, ReviewPipelineError)):
                raise
            elif isinstance(error, sqlite3.Error):
                # Only plain SQLITE_BUSY after a proven release of the scope and
                # its connection leaves the scans exactly as they were (#2463),
                # so the scheduler may ask again on its next pass. Every other
                # failure, or an unprovable release, keeps the recovery latch.
                try:
                    released = (
                        not transaction.started and not self._connection.in_transaction
                    )
                except sqlite3.Error:
                    released = False
                if (
                    released
                    and getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY
                ):
                    raise ReviewPipelineScanRequestContention() from error
                raise MetadataReportError(
                    "review preparation persistence failed"
                ) from error
            else:
                raise
        raise interruption from None

    def _request_review_scan_unpaused(
        self,
        connection: str,
        library: str,
        library_id: str,
        producer_fingerprint: str,
        requested_at: int,
        *,
        first_boot: bool,
        trigger: PreparationTrigger | None,
        promoting_deferred: bool = False,
        presentation_accepted_at: int | None = None,
        waiting_work: bool = False,
    ) -> PipelineProgress:
        # The scan as the owner's request finds it, read before a failed
        # cover answer is made due: that requeue opens a closed scan to
        # project its work, and a Scan now of a library at rest is a fresh
        # scan, not a request for a scan already running past its
        # rediscoveries (#2062).
        row = self._connection.execute(
            "SELECT scan_id,state,producer_fingerprint,rescan_requested FROM review_preparation_scans "
            "WHERE connection_name=? AND library_name=? "
            "ORDER BY requested_at DESC,scan_id DESC LIMIT 1",
            (connection, library),
        ).fetchone()
        if trigger is PreparationTrigger.MANUAL_SCAN:
            make_failed_preparation_work_due(self._connection, connection, library)
            make_failed_cover_answers_due(
                self._connection, connection, library, requested_at
            )
        if (
            row is not None
            and row[1] in {"completed", "completed_with_failures"}
            and is_first_boot_scan_id(row[0], connection, library)
            and not promoting_deferred
            and trigger is None
        ):
            latest = self._connection.execute(
                "SELECT scan_id,connection_name,library_name,state "
                "FROM review_preparation_scans s WHERE s.scan_id=("
                "SELECT selected.scan_id FROM review_preparation_scans selected "
                "WHERE selected.connection_name=s.connection_name "
                "AND selected.library_name=s.library_name "
                "ORDER BY selected.requested_at DESC,selected.scan_id DESC LIMIT 1)"
            ).fetchall()
            first_preparation_incomplete = all(
                is_first_boot_scan_id(scan_id, row_connection, row_library)
                for scan_id, row_connection, row_library, _state in latest
            ) and any(
                state not in {"completed", "completed_with_failures"}
                for _scan_id, _connection, _library, state in latest
            )
            # The poll waits for the first preparation to finish before it
            # rescans a library. Work waiting for this library's scan
            # (description advice, or covers to compare under a new Current
            # covers setting) has no poll to wait for.
            if first_preparation_incomplete and not waiting_work:
                progress = self.review_pipeline_progress(connection, library)
                if progress is None:
                    raise MetadataReportError("review preparation state is invalid")
                return progress
            # The library's ordinary scan, if it has one, takes the request:
            # it can sort below the first-preparation scan when both were
            # requested in the same second (#2509).
            row = self._connection.execute(
                "SELECT scan_id,state,producer_fingerprint,rescan_requested "
                "FROM review_preparation_scans WHERE scan_id=?",
                (pipeline_scan_id(connection, library),),
            ).fetchone()
            first_boot = False
        if (
            row is not None
            and row[2] != producer_fingerprint
            and self._open_scan_idle(row[0], row[1])
        ):
            # Work put back in the queue, as by a policy save, opened again a
            # scan that closed before the producer changed. It starts again
            # under the new producer. One with something in flight cannot: it
            # is asked to scan again as it is, and the first request after it
            # closes gives it the new producer (#2939).
            self._restart_scan(row[0], library_id, producer_fingerprint)
            row = (row[0], "queued", producer_fingerprint, 0)
        if row is not None:
            if row[1] in {"queued", "discovering", "processing"}:
                if row[1] == "queued":
                    self._connection.execute(
                        "UPDATE review_preparation_scans SET requested_at=?,"
                        "updated_at=MAX(?,updated_at) WHERE scan_id=?",
                        (requested_at, requested_at, row[0]),
                    )
                else:
                    self._connection.execute(
                        "UPDATE review_preparation_scans SET rescan_requested=1,"
                        "updated_at=MAX(?,updated_at) WHERE scan_id=?",
                        (requested_at, row[0]),
                    )
            else:
                # A closed scan queued again moves past its close, as any
                # reopen does: a request with no trigger, such as a Current
                # covers change, leaves its finished cycle as history even
                # within the second the scan closed.
                self._connection.execute(
                    "UPDATE review_preparation_scans SET state='queued',discovery_failure=NULL,"
                    "library_id=?,producer_fingerprint=?,requested_at=?,"
                    "updated_at=MAX(?,updated_at+(updated_at<9223372036854775807)),"
                    "catalogue_generation=NULL,catalogue_fingerprint=NULL,total=0,"
                    "qualification_epoch=NULL,refresh_count=0,"
                    "rescan_requested=0 WHERE scan_id=?",
                    (
                        library_id,
                        producer_fingerprint,
                        requested_at,
                        requested_at,
                        row[0],
                    ),
                )
            self._refresh_target_connection_affected(connection)
            if first_boot and trigger is None:
                trigger = PreparationTrigger.INITIAL_SETUP
            if trigger is not None:
                accept_preparation_trigger(
                    self._connection,
                    trigger,
                    cast(str, row[0]),
                    connection,
                    library,
                    requested_at
                    if presentation_accepted_at is None
                    else presentation_accepted_at,
                    cast(str, row[1]),
                    bool(row[3]),
                )
            progress = self.review_pipeline_progress(connection, library)
            if progress is None:
                raise MetadataReportError("review preparation state is invalid")
            return progress
        scan_id = pipeline_scan_id(connection, library, first_boot=first_boot)
        self._connection.execute(
            "INSERT INTO review_preparation_scans("
            "scan_id,connection_name,library_name,library_id,producer_fingerprint,"
            "state,requested_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                scan_id,
                connection,
                library,
                library_id,
                producer_fingerprint,
                "queued",
                requested_at,
                requested_at,
            ),
        )
        self._refresh_target_connection_affected(connection)
        if first_boot and trigger is None:
            trigger = PreparationTrigger.INITIAL_SETUP
        if trigger is not None:
            accept_preparation_trigger(
                self._connection,
                trigger,
                scan_id,
                connection,
                library,
                requested_at
                if presentation_accepted_at is None
                else presentation_accepted_at,
                None,
                False,
            )
        return PipelineProgress(
            scan_id,
            connection,
            library,
            "queued",
            0,
            0,
            0,
            0,
            0,
            0,
            False,
            requested_at,
            _EMPTY_STAGES,
        )

    @local_operation
    def review_pipeline_progress(
        self, connection: str, library: str
    ) -> PipelineProgress | None:
        try:
            row = self._connection.execute(
                "SELECT scan_id,state,total,rescan_requested,updated_at,discovery_failure "
                "FROM review_preparation_scans "
                "WHERE connection_name=? AND library_name=? "
                "ORDER BY requested_at DESC LIMIT 1",
                (connection, library),
            ).fetchone()
            if row is None:
                return None
            counts = self._connection.execute(
                "SELECT "
                f"COALESCE(SUM(CASE WHEN {_CHECKED_SQL} THEN 1 ELSE 0 END),0),"
                f"COALESCE(SUM(CASE WHEN {_READY_SQL} THEN 1 ELSE 0 END),0),"
                f"COALESCE(SUM(CASE WHEN {_BLOCKED_SQL} THEN 1 ELSE 0 END),0),"
                f"COALESCE(SUM(CASE WHEN {_RECORDED_SQL} THEN 1 ELSE 0 END),0),"
                f"COALESCE(SUM(CASE WHEN {_NOT_MATCHED_SQL} THEN 1 ELSE 0 END),0),"
                f"{_STAGE_COUNT_SQL} "
                "FROM review_preparation_work w WHERE w.scan_id=?",
                (row[0],),
            ).fetchone()
            return PipelineProgress(
                row[0],
                connection,
                library,
                row[1],
                counts[0],
                row[2],
                counts[1],
                counts[2],
                counts[3],
                counts[4],
                bool(row[3]),
                row[4],
                _stages(counts, 5),
                discovery_failure=row[5],
            )
        except sqlite3.Error as error:
            raise MetadataReportError(
                "review preparation persistence failed"
            ) from error

    @local_operation
    def review_pipeline_status(
        self, libraries: tuple[tuple[str, str], ...]
    ) -> tuple[tuple[PipelineProgress | None, ...], bool]:
        if (
            type(libraries) is not tuple
            or len(libraries) > 128
            or len(libraries) != len(set(libraries))
            or any(
                type(connection) is not str
                or type(library) is not str
                or not 1 <= len(connection) <= 64
                or not 1 <= len(library) <= 64
                for connection, library in libraries
            )
        ):
            raise MetadataReportError("review preparation scope is invalid")
        transaction = self._transaction("review_pipeline_status", deferred=True)
        try:
            transaction.begin()
            control = self._connection.execute(
                "SELECT paused FROM review_preparation_owner_control WHERE singleton=1"
            ).fetchone()
            if control is None:
                raise MetadataReportError("review preparation control is unavailable")
            scope = (
                " OR ".join(
                    "(s.connection_name=? AND s.library_name=?)" for _ in libraries
                )
                or "0"
            )
            rows = self._connection.execute(
                "SELECT s.scan_id,s.connection_name,s.library_name,s.state,s.total,"
                "s.rescan_requested,s.updated_at,s.discovery_failure,"
                f"COALESCE(SUM(CASE WHEN {_CHECKED_SQL} THEN 1 ELSE 0 END),0),"
                f"COALESCE(SUM(CASE WHEN {_READY_SQL} THEN 1 ELSE 0 END),0),"
                f"COALESCE(SUM(CASE WHEN {_BLOCKED_SQL} THEN 1 ELSE 0 END),0),"
                f"COALESCE(SUM(CASE WHEN {_RECORDED_SQL} THEN 1 ELSE 0 END),0),"
                f"COALESCE(SUM(CASE WHEN {_NOT_MATCHED_SQL} THEN 1 ELSE 0 END),0),"
                f"{_STAGE_COUNT_SQL},"
                # The failed works that wait for the owner, by the rule
                # status reads them with (#2198, ADR-0114).
                "COALESCE(SUM(CASE WHEN w.state='failed' AND w.failure_code IS NOT NULL "
                "AND w.failed_retry_at IS NULL THEN 1 ELSE 0 END),0),"
                "EXISTS(SELECT 1 FROM review_preparation_scans marked "
                "WHERE marked.connection_name=s.connection_name "
                "AND marked.library_name=s.library_name AND marked.source_added=1) "
                "FROM review_preparation_scans s "
                "LEFT JOIN review_preparation_work w ON w.scan_id=s.scan_id "
                f"WHERE ({scope}) AND s.scan_id=(SELECT selected.scan_id "
                "FROM review_preparation_scans selected "
                "WHERE selected.connection_name=s.connection_name "
                "AND selected.library_name=s.library_name "
                "ORDER BY selected.requested_at DESC,selected.scan_id DESC LIMIT 1) "
                "GROUP BY s.scan_id,s.connection_name,s.library_name,s.state,s.total,"
                "s.rescan_requested,s.updated_at,s.discovery_failure",
                tuple(value for library in libraries for value in library),
            ).fetchall()
            # The visible run and the scans it enrolled, in the same read, so
            # the run's figures are a sum of exactly these rows (#1366).
            run = self._connection.execute(
                "SELECT run_id FROM review_preparation_presentation WHERE row_id='run'"
            ).fetchone()
            enrolled = {
                scan_id
                for (scan_id,) in self._connection.execute(
                    "SELECT scan_id FROM review_preparation_presentation "
                    "WHERE run_id=? AND row_kind='enrollment'",
                    (None if run is None else run[0],),
                )
            }
            transaction.commit()
            progress = {
                (row[1], row[2]): PipelineProgress(
                    row[0],
                    row[1],
                    row[2],
                    row[3],
                    row[8],
                    row[4],
                    row[9],
                    row[10],
                    row[11],
                    row[12],
                    bool(row[5]),
                    row[6],
                    _stages(row, 13),
                    None if run is None else run[0],
                    row[0] in enrolled,
                    row[7],
                    row[13 + len(_STAGE_BUCKETS)],
                    bool(row[14 + len(_STAGE_BUCKETS)]),
                )
                for row in rows
            }
            return tuple(progress.get(library) for library in libraries), bool(
                control[0]
            )
        except (sqlite3.Error, MetadataReportError) as error:
            transaction.rollback()
            if isinstance(error, MetadataReportError):
                raise
            if released_plain_busy(error, transaction):
                raise ReviewPipelineReadContention() from error
            raise MetadataReportError(
                "review preparation persistence failed"
            ) from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def review_pipeline_paused(self) -> bool:
        try:
            row = self._connection.execute(
                "SELECT paused FROM review_preparation_owner_control WHERE singleton=1"
            ).fetchone()
            if row is None:
                raise MetadataReportError("review preparation control is unavailable")
            return bool(row[0])
        except sqlite3.Error as error:
            raise MetadataReportError(
                "review preparation persistence failed"
            ) from error

    @local_operation
    def set_review_pipeline_paused(self, paused: bool, updated_at: int) -> None:
        if type(paused) is not bool or type(updated_at) is not int or updated_at < 0:
            raise MetadataReportError("review preparation control is invalid")
        transaction = self._transaction("set_review_pipeline_paused")
        failure: BaseException | None = None
        try:
            transaction.begin()
            self._connection.execute(
                "UPDATE review_preparation_owner_control SET paused=? WHERE singleton=1",
                (paused,),
            )
            self._connection.execute(
                "UPDATE review_preparation_control SET updated_at=? WHERE singleton=1",
                (updated_at,),
            )
            refresh_preparation_run_state(self._connection, updated_at)
            transaction.commit()
        except BaseException as error:
            transaction.rollback()
            failure = error
        if isinstance(failure, Exception):
            raise MetadataReportError("review preparation persistence failed") from None
        if failure is not None:
            raise failure from None

    @local_operation
    def resume_review_pipeline(
        self,
        libraries: tuple[tuple[str, str, str, str], ...],
        updated_at: int,
    ) -> None:
        configured = self._validated_library_scope(libraries, updated_at)
        transaction = self._transaction("resume_review_pipeline")
        failure: BaseException | None
        try:
            transaction.begin()
            self._drain_library_additions(configured, updated_at, clear_pause=True)
            transaction.commit()
        except BaseException as error:
            transaction.rollback()
            failure = error
        else:
            failure = None
        if isinstance(failure, Exception):
            raise MetadataReportError("review preparation persistence failed") from None
        if failure is not None:
            raise failure from None

    @local_operation
    def drain_library_additions(
        self,
        libraries: tuple[tuple[str, str, str, str], ...],
        updated_at: int,
    ) -> None:
        configured = self._validated_library_scope(libraries, updated_at)
        transaction = self._transaction("drain_library_additions")
        failure: BaseException | None
        try:
            transaction.begin()
            self._drain_library_additions(configured, updated_at, clear_pause=False)
            transaction.commit()
        except BaseException as error:
            transaction.rollback()
            failure = error
        else:
            failure = None
        if isinstance(failure, sqlite3.Error) and released_plain_busy(
            failure, transaction
        ):
            # Nothing was taken in, so the start tries again (#2466).
            raise ReviewPipelineStartContention() from failure
        if isinstance(failure, Exception):
            raise _coded_failure(
                "review preparation persistence failed", failure
            ) from None
        if failure is not None:
            raise failure from None

    @staticmethod
    def _validated_library_scope(
        libraries: tuple[tuple[str, str, str, str], ...], updated_at: int
    ) -> dict[tuple[str, str], tuple[str, str]]:
        if (
            type(libraries) is not tuple
            or len(libraries) > 128
            or not non_negative_integer(updated_at)
            or any(
                type(item) is not tuple
                or len(item) != 4
                or any(
                    type(value) is not str or not 1 <= len(value) <= 128
                    for value in item[:3]
                )
                or len(item[3]) != 64
                or not _preparation_fingerprint(item[3])
                for item in libraries
            )
        ):
            raise MetadataReportError("review preparation scope is invalid")
        if len({item[:2] for item in libraries}) != len(libraries):
            raise MetadataReportError("review preparation scope is invalid")
        return {(item[0], item[1]): item[2:] for item in libraries}

    def _drain_library_additions(
        self,
        configured: dict[tuple[str, str], tuple[str, str]],
        updated_at: int,
        *,
        clear_pause: bool,
    ) -> None:
        paused = self._connection.execute(
            "SELECT paused FROM review_preparation_owner_control WHERE singleton=1"
        ).fetchone()
        if paused is None:
            raise MetadataReportError("review preparation control is unavailable")
        if not clear_pause and bool(paused[0]):
            refresh_preparation_run_state(self._connection, updated_at)
            return
        deferred = self._connection.execute(
            "SELECT row_id,connection_name,library_name,ordinal,accepted_at "
            "FROM review_preparation_presentation "
            "WHERE row_kind='deferred_enrollment' ORDER BY ordinal,row_id"
        ).fetchall()
        for row_id, connection, library, _ordinal, _accepted_at in deferred:
            if (connection, library) not in configured:
                self._connection.execute(
                    "DELETE FROM review_preparation_presentation WHERE row_id=?",
                    (row_id,),
                )
        authorities = self._connection.execute(
            "SELECT row_id,row_kind,scan_id,cycle_id FROM review_preparation_presentation "
            "WHERE row_kind IN ('enrollment','deferred_enrollment') "
            "ORDER BY ordinal,row_id"
        ).fetchall()
        if (
            not authorities
            and self._connection.execute(
                "SELECT COUNT(*) FROM review_preparation_presentation WHERE row_kind='work'"
            ).fetchone()[0]
            == 0
        ):
            if (
                self._connection.execute(
                    "SELECT 1 FROM review_preparation_presentation LIMIT 1"
                ).fetchone()
                is not None
            ):
                self._connection.execute("DELETE FROM review_preparation_presentation")
        else:
            self._renumber_enrollments()
        if clear_pause:
            self._connection.execute(
                "UPDATE review_preparation_owner_control SET paused=0 WHERE singleton=1"
            )
            self._connection.execute(
                "UPDATE review_preparation_control SET updated_at=? WHERE singleton=1",
                (updated_at,),
            )
        surviving = self._connection.execute(
            "SELECT connection_name,library_name,accepted_at FROM review_preparation_presentation "
            "WHERE row_kind='deferred_enrollment' ORDER BY ordinal,row_id"
        ).fetchall()
        for connection, library, accepted_at in surviving:
            library_id, fingerprint = configured[(connection, library)]
            self._request_review_scan_unpaused(
                connection,
                library,
                library_id,
                fingerprint,
                updated_at,
                first_boot=False,
                trigger=PreparationTrigger.LIBRARY_ADDED,
                promoting_deferred=True,
                presentation_accepted_at=accepted_at,
            )
        if surviving:
            # A library added back joins its earlier enrollment, which leaves
            # a gap where its waiting addition stood (#2569).
            self._renumber_enrollments()
        self._request_marked_scans(configured, updated_at)
        level = self._connection.execute(
            "SELECT work_identity_level FROM review_preparation_owner_control "
            "WHERE singleton=1"
        ).fetchone()[0]
        if surviving and level is not None:
            # The Book matching check a save made skipped these libraries
            # while they waited (#2569).
            request_matching_check(
                self._connection, level, updated_at=updated_at, libraries=configured
            )
        request_confirmed_decisions(
            self._connection,
            [(connection, library) for connection, library, _ in surviving],
            updated_at,
        )
        if clear_pause and bool(paused[0]):
            self._request_pending_description_scans(configured, updated_at)
            self._request_scans_waiting_for_resume(configured, updated_at)
        refresh_preparation_run_state(self._connection, updated_at)

    def _renumber_enrollments(self) -> None:
        """Number the enrollments and waiting additions from zero, in order."""
        authorities = self._connection.execute(
            "SELECT row_id,row_kind,scan_id,cycle_id FROM review_preparation_presentation "
            "WHERE row_kind IN ('enrollment','deferred_enrollment') "
            "ORDER BY ordinal,row_id"
        ).fetchall()
        for ordinal, (row_id, row_kind, scan_id, cycle_id) in enumerate(authorities):
            self._connection.execute(
                "UPDATE review_preparation_presentation SET ordinal=? WHERE row_id=? AND ordinal<>?",
                (ordinal, row_id, ordinal),
            )
            if row_kind == "enrollment" and cycle_id is not None:
                self._connection.execute(
                    "UPDATE review_preparation_presentation SET enrollment_ordinal=? "
                    "WHERE row_kind='work' AND scan_id=? AND cycle_id=? AND enrollment_ordinal<>?",
                    (ordinal, scan_id, cycle_id, ordinal),
                )

    def _request_marked_scans(
        self,
        configured: dict[tuple[str, str], tuple[str, str]],
        updated_at: int,
    ) -> None:
        """Request the scans a save that added a source marked (#1495).

        A marked scan opened again since, as a policy change does even during
        a pause, still has the producer from before the save. The request
        starts it again under the new one unless something is in flight, as
        the lanes run through a Resume. Such a library stays marked, and the
        supervisor asks again once the scan has closed.
        """
        marked = self._connection.execute(
            "SELECT s.connection_name,s.library_name,s.scan_id,s.state,"
            "s.producer_fingerprint FROM review_preparation_scans s "
            "WHERE EXISTS(SELECT 1 FROM review_preparation_scans marked "
            "WHERE marked.connection_name=s.connection_name "
            "AND marked.library_name=s.library_name AND marked.source_added=1) "
            "AND s.scan_id=(SELECT latest.scan_id "
            "FROM review_preparation_scans latest "
            "WHERE latest.connection_name=s.connection_name "
            "AND latest.library_name=s.library_name "
            "ORDER BY latest.requested_at DESC,latest.scan_id DESC LIMIT 1) "
            "ORDER BY s.connection_name,s.library_name"
        ).fetchall()
        for connection, library, scan_id, state, producer in marked:
            if (connection, library) not in configured:
                continue
            library_id, fingerprint = configured[(connection, library)]
            if (
                state in {"queued", "discovering", "processing"}
                and producer != fingerprint
                and not self._open_scan_idle(scan_id, state)
            ):
                continue
            self._request_review_scan_unpaused(
                connection,
                library,
                library_id,
                fingerprint,
                updated_at,
                first_boot=False,
                trigger=PreparationTrigger.SOURCE_ADDED,
            )
            self._connection.execute(
                "UPDATE review_preparation_scans SET source_added=0 "
                "WHERE connection_name=? AND library_name=?",
                (connection, library),
            )

    def _request_pending_description_scans(
        self,
        configured: dict[tuple[str, str], tuple[str, str]],
        updated_at: int,
    ) -> None:
        """Start description work recorded during a pause in the resume commit."""
        from mechanical_librarian.adapters.persistence.description_advice import (
            pending_description_libraries,
        )

        for connection, library in pending_description_libraries(self._connection):
            if (connection, library) not in configured:
                continue
            library_id, fingerprint = configured[(connection, library)]
            self._request_review_scan_unpaused(
                connection,
                library,
                library_id,
                fingerprint,
                updated_at,
                first_boot=False,
                trigger=None,
                waiting_work=True,
            )

    def _request_scans_waiting_for_resume(
        self,
        configured: dict[tuple[str, str], tuple[str, str]],
        updated_at: int,
    ) -> None:
        """Read in the resume commit the book links changed during a pause (#2259).

        A link, change or withdrawal (by search or an identifiers file) marks
        its work to be prepared afresh, but the `book_linked` scan it asks for
        is refused while preparation is paused. Each library holding a linked
        work still marked is asked for that scan now; a scan already running
        is asked to look again.
        """
        for connection, library in self._connection.execute(
            "SELECT DISTINCT w.connection_name,w.library_name "
            "FROM review_preparation_work w WHERE w.refresh_requested=1 "
            "AND EXISTS(SELECT 1 FROM owner_links link "
            "WHERE link.connection_name=w.connection_name "
            "AND link.library_name=w.library_name AND link.item_id=w.item_id) "
            "ORDER BY 1,2"
        ).fetchall():
            if (connection, library) not in configured:
                continue
            library_id, fingerprint = configured[(connection, library)]
            self._request_review_scan_unpaused(
                connection,
                library,
                library_id,
                fingerprint,
                updated_at,
                first_boot=False,
                trigger=PreparationTrigger.BOOK_LINKED,
            )

    def _open_scan_idle(self, scan_id: str, state: str) -> bool:
        """Whether an open scan can start again: none of its actions is running.

        An action whose scan was reset under it cannot settle.
        """
        return state in {"queued", "processing"} and (
            self._connection.execute(
                "SELECT 1 FROM review_preparation_work "
                "WHERE scan_id=? AND state='running' LIMIT 1",
                (scan_id,),
            ).fetchone()
            is None
        )

    def _restart_scan(
        self, scan_id: str, library_id: str, producer_fingerprint: str
    ) -> None:
        """Queue an open scan, and each of its works, afresh under a new producer."""
        mark_preparation_recovery(self._connection, scan_id)
        self._connection.execute(
            "UPDATE review_preparation_scans SET state='queued',"
            "library_id=?,producer_fingerprint=?,catalogue_generation=NULL,"
            "catalogue_fingerprint=NULL,qualification_epoch=NULL,total=0,refresh_count=0,"
            "rescan_requested=0 "
            "WHERE scan_id=?",
            (library_id, producer_fingerprint, scan_id),
        )
        self._connection.execute(
            "UPDATE review_preparation_work SET stage='extraction',"
            "state='queued',attempt=0,recovery_attempt=0,library_id=?,producer_fingerprint=?,"
            "report_id=NULL,recovery_source_report_id=NULL,"
            "proposal_set_id=NULL,review_case_id=NULL,failure_code=NULL,"
            # A fresh start, not a scheduled search (ADR-0102).
            "failure_root=NULL,outcome=NULL,research_not_before=NULL,"
            # A new producer starts each book's backoff again (#2198).
            "failure_count=0,failed_retry_at=0 "
            "WHERE scan_id=?",
            (library_id, producer_fingerprint, scan_id),
        )

    @local_operation
    def recover_review_pipeline(
        self, producers: tuple[tuple[str, str, str, str], ...]
    ) -> None:
        transaction = self._transaction("recover_review_pipeline")
        try:
            transaction.begin()
            self._connection.execute(
                "UPDATE review_preparation_scans SET state='queued' WHERE state='discovering'"
            )
            # The code goes first, so the backoff counts from the claim's
            # own time and never reads a refusal from before it (#2198).
            self._connection.execute(
                "UPDATE review_preparation_work SET failure_code='failed',"
                "failure_root=NULL WHERE state='running' AND attempt>=3"
            )
            self._connection.execute(
                "UPDATE review_preparation_work SET state='failed',"
                + FAILURE_BACKOFF
                + " WHERE state='running' AND attempt>=3"
            )
            self._connection.execute(
                "UPDATE review_preparation_work SET state='queued' "
                "WHERE state='running' AND attempt<3"
            )
            # A process cannot complete a check it abandoned. Preserve the
            # condition and return it to the owner-actionable state.
            self._connection.execute(
                "UPDATE review_preparation_connection_conditions "
                "SET state='paused' WHERE state='checking'"
            )
            configured_connections = tuple(
                sorted({connection for connection, *_ in producers})
            )
            if configured_connections:
                placeholders = ",".join("?" for _ in configured_connections)
                self._connection.execute(
                    "DELETE FROM review_preparation_connection_conditions "
                    f"WHERE connection_name NOT IN ({placeholders})",
                    configured_connections,
                )
            latest = self._connection.execute(
                "SELECT MAX(updated_at) FROM ("
                "SELECT COALESCE(MAX(updated_at),0) AS updated_at FROM review_preparation_scans "
                "UNION ALL SELECT COALESCE(MAX(updated_at),0) FROM review_preparation_work)"
            ).fetchone()[0]
            # Queued work a closed scan left behind joins its library's
            # latest scan before a library is retired or rebound (#2023).
            recover_stranded_preparation_work(self._connection, latest)
            configured_scopes = {
                (connection, library) for connection, library, *_ in producers
            }
            active_scans = self._connection.execute(
                "SELECT scan_id,connection_name,library_name FROM review_preparation_scans "
                "WHERE state IN ('queued','discovering','processing')"
            ).fetchall()
            for scan_id, connection, library in active_scans:
                if (connection, library) in configured_scopes:
                    continue
                self._connection.execute(
                    "UPDATE review_preparation_work SET state='stale',failure_code='stale',"
                    "failure_root=NULL WHERE scan_id=? AND state IN ('queued','delayed','running')",
                    (scan_id,),
                )
                self._connection.execute(
                    "UPDATE review_preparation_scans SET state='completed_with_failures' "
                    "WHERE scan_id=? AND state IN ('queued','discovering','processing')",
                    (scan_id,),
                )
            release_removed_libraries_from_transition(
                self._connection, configured_scopes, latest
            )
            # A refused key or setting waits for the owner's Scan now or
            # Retry, which a library no longer configured does not offer: its
            # failed works read as due, so nothing waits on the owner and a
            # library added back tries them at once (#2208).
            waiting = self._connection.execute(
                "SELECT DISTINCT connection_name,library_name "
                "FROM review_preparation_work "
                "WHERE state='failed' AND failed_retry_at IS NULL"
            ).fetchall()
            for connection, library in waiting:
                if (connection, library) not in configured_scopes:
                    make_failed_preparation_work_due(
                        self._connection, connection, library
                    )
            for connection, library, library_id, producer_fingerprint in producers:
                row = self._connection.execute(
                    "SELECT scan_id,state,library_id,producer_fingerprint "
                    "FROM review_preparation_scans "
                    "WHERE connection_name=? AND library_name=? "
                    "ORDER BY requested_at DESC,scan_id DESC LIMIT 1",
                    (connection, library),
                ).fetchone()
                if (
                    row is not None
                    and row[1] in {"queued", "discovering", "processing"}
                    and (row[2], row[3]) != (library_id, producer_fingerprint)
                ):
                    self._restart_scan(
                        cast(str, row[0]), library_id, producer_fingerprint
                    )
            # What preparation shows never moves back in time: a library added
            # while paused is stamped at its own time, which can be later than
            # any scan or work (#2471).
            presented = self._connection.execute(
                "SELECT COALESCE(MAX(updated_at),0) FROM review_preparation_presentation"
            ).fetchone()[0]
            refresh_preparation_presentation(self._connection, max(latest, presented))
            transaction.commit()
        except BaseException as error:
            transaction.rollback()
            if isinstance(error, sqlite3.Error):
                sqlite_failure: sqlite3.Error | None = error
            else:
                raise
        else:
            sqlite_failure = None
        if sqlite_failure is not None:
            if released_plain_busy(sqlite_failure, transaction):
                # Nothing was reset, so the start tries again (#2466).
                raise ReviewPipelineStartContention() from sqlite_failure
            raise _coded_failure(
                "review preparation recovery failed", sqlite_failure
            ) from None

    @local_operation
    def target_connection_conditions(self) -> tuple[TargetConnectionCondition, ...]:
        try:
            rows = self._connection.execute(
                "SELECT connection_name,code,state,epoch,affected,updated_at "
                "FROM review_preparation_connection_conditions "
                "ORDER BY connection_name"
            ).fetchall()
            return tuple(TargetConnectionCondition(*row) for row in rows)
        except (sqlite3.Error, TypeError, ValueError) as error:
            raise MetadataReportError(
                "target connection condition is unavailable"
            ) from error

    @local_operation
    def guard_target_connection(
        self,
        action: PipelineAction,
        checked_at: int,
        *,
        claim_released: Callable[[], None] | None = None,
    ) -> bool:
        """Return a claimed action to queue when its connection is held."""
        transaction = self._transaction("guard_target_connection")
        try:
            transaction.begin()
            condition = self._connection.execute(
                "SELECT state FROM review_preparation_connection_conditions "
                "WHERE connection_name=?",
                (action.connection,),
            ).fetchone()
            if condition is None or condition[0] not in {"paused", "checking"}:
                transaction.commit()
                return True
            if action.stage == "discovery":
                updated = self._connection.execute(
                    "UPDATE review_preparation_scans SET state='queued',"
                    "updated_at=MAX(?,updated_at) WHERE scan_id=? AND state='discovering'",
                    (checked_at, action.scan_id),
                ).rowcount
            else:
                updated = self._connection.execute(
                    "UPDATE review_preparation_work SET state='queued',attempt=0,updated_at=? "
                    "WHERE work_id=? AND stage=? AND state='running' AND attempt=?",
                    (checked_at, action.action_id, action.stage, action.attempt),
                ).rowcount
            if updated != 1:
                raise MetadataReportError("review preparation state changed")
            if action.stage != "discovery":
                refresh_preparation_work(self._connection, action.action_id, checked_at)
            # The held connection changes the run's state even for a scan or a
            # book the run does not show (#2568).
            refresh_preparation_run_state(self._connection, checked_at)
            transaction.commit(after_commit=claim_released)
            return False
        except BaseException as error:
            transaction.rollback()
            if not isinstance(error, Exception):
                interruption = error
            elif isinstance(error, MetadataReportError):
                raise
            elif isinstance(error, sqlite3.Error):
                # Only plain SQLITE_BUSY after a proven release of the scope and
                # its connection leaves the claim exactly as it was (#1547), so
                # the lane may retry this guard. Every other failure, or an
                # unprovable release, keeps the ordinary item settlement.
                # This holds while the after_commit callback runs no SQL: a
                # callback error after a committed requeue would also clear
                # ``started``.
                try:
                    released = (
                        not transaction.started and not self._connection.in_transaction
                    )
                except sqlite3.Error:
                    released = False
                if (
                    released
                    and getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY
                ):
                    raise ReviewPipelineGuardContention() from error
                raise MetadataReportError(
                    "target connection condition is unavailable"
                ) from error
            else:
                raise
        raise interruption from None

    @local_operation
    def discovery_requires_qualification(self, action: PipelineAction) -> bool:
        if action.stage != "discovery":
            raise MetadataReportError("review preparation state changed")
        try:
            row = self._connection.execute(
                "SELECT qualification_epoch FROM review_preparation_scans "
                "WHERE scan_id=? AND state='discovering'",
                (action.scan_id,),
            ).fetchone()
            if row is None:
                raise MetadataReportError("review preparation state changed")
            return row[0] is None
        except sqlite3.Error as error:
            if plain_busy_cause(error) and not self._connection.in_transaction:
                raise ReviewPipelineReadContention() from error
            raise MetadataReportError(
                "target connection condition is unavailable"
            ) from error

    @local_operation
    def qualify_review_discovery(
        self,
        action: PipelineAction,
        qualified_at: int,
        *,
        claim_released: Callable[[], None] | None = None,
    ) -> bool:
        """Persist successful preflight authority before target enumeration."""
        if action.stage != "discovery":
            raise MetadataReportError("review preparation state changed")
        transaction = self._transaction("qualify_review_discovery")
        try:
            transaction.begin()
            condition = self._connection.execute(
                "SELECT state,epoch FROM review_preparation_connection_conditions "
                "WHERE connection_name=?",
                (action.connection,),
            ).fetchone()
            if condition is not None and condition[0] in {"paused", "checking"}:
                updated = self._connection.execute(
                    "UPDATE review_preparation_scans SET state='queued',"
                    "updated_at=MAX(?,updated_at) WHERE scan_id=? AND state='discovering'",
                    (qualified_at, action.scan_id),
                ).rowcount
                if updated != 1:
                    raise MetadataReportError("review preparation state changed")
                refresh_preparation_run_state(self._connection, qualified_at)
                transaction.commit(after_commit=claim_released)
                return False
            epoch = 0 if condition is None else condition[1]
            updated = self._connection.execute(
                "UPDATE review_preparation_scans SET qualification_epoch=?,"
                "updated_at=MAX(?,updated_at) "
                "WHERE scan_id=? AND state='discovering' AND qualification_epoch IS NULL",
                (epoch, qualified_at, action.scan_id),
            ).rowcount
            if updated != 1:
                raise MetadataReportError("review preparation state changed")
            transaction.commit()
            return True
        except BaseException as error:
            transaction.rollback()
            if not isinstance(error, Exception):
                interruption = error
            elif isinstance(error, MetadataReportError):
                raise
            elif isinstance(error, sqlite3.Error):
                if released_plain_busy(error, transaction):
                    raise ReviewPipelineSettlementContention() from error
                raise MetadataReportError(
                    "target connection condition is unavailable"
                ) from error
            else:
                raise
        raise interruption from None

    @local_operation
    def defer_for_target_connection(
        self,
        action: PipelineAction,
        code: str,
        updated_at: int,
        *,
        claim_released: Callable[[], None] | None = None,
    ) -> None:
        if code not in {"tls", "authentication", "authorization", "unavailable"}:
            raise MetadataReportError("target connection condition is invalid")
        transaction = self._transaction("defer_for_target_connection")
        try:
            transaction.begin()
            current = self._connection.execute(
                "SELECT epoch,state FROM review_preparation_connection_conditions "
                "WHERE connection_name=?",
                (action.connection,),
            ).fetchone()
            epoch = 1 if current is None else current[0] + (current[1] != "paused")
            self._connection.execute(
                "INSERT INTO review_preparation_connection_conditions("
                "connection_name,code,state,epoch,affected,updated_at) VALUES(?,?,'paused',?,?,?) "
                "ON CONFLICT(connection_name) DO UPDATE SET code=excluded.code,state='paused',"
                "epoch=excluded.epoch,affected=excluded.affected,updated_at=excluded.updated_at",
                (action.connection, code, epoch, 0, updated_at),
            )
            if action.stage == "discovery":
                updated = self._connection.execute(
                    "UPDATE review_preparation_scans SET state='queued',qualification_epoch=NULL,"
                    "updated_at=MAX(?,updated_at) "
                    "WHERE scan_id=? AND state='discovering'",
                    (updated_at, action.scan_id),
                ).rowcount
            else:
                updated = self._connection.execute(
                    "UPDATE review_preparation_work SET state='queued',attempt=0,updated_at=? "
                    "WHERE work_id=? AND stage=? AND state='running' AND attempt=?",
                    (updated_at, action.action_id, action.stage, action.attempt),
                ).rowcount
            if updated != 1:
                raise MetadataReportError("review preparation state changed")
            if action.stage != "discovery":
                refresh_preparation_work(self._connection, action.action_id, updated_at)
            # The held connection changes the run's state even for a scan or a
            # book the run does not show (#2568).
            refresh_preparation_run_state(self._connection, updated_at)
            affected = self._target_connection_affected(action.connection)
            self._connection.execute(
                "UPDATE review_preparation_connection_conditions SET affected=? "
                "WHERE connection_name=?",
                (affected, action.connection),
            )
            transaction.commit(after_commit=claim_released)
            return
        except BaseException as error:
            transaction.rollback()
            if not isinstance(error, Exception):
                interruption = error
            elif isinstance(error, MetadataReportError):
                raise
            elif isinstance(error, sqlite3.Error):
                if released_plain_busy(error, transaction):
                    raise ReviewPipelineSettlementContention() from error
                raise MetadataReportError(
                    "target connection condition is unavailable"
                ) from error
            else:
                raise
        raise interruption from None

    @local_operation
    def hold_target_connection(
        self, connection: str, code: str, updated_at: int
    ) -> None:
        """Persist a connection-wide hold without changing a retry checkpoint."""
        if code not in {"tls", "authentication", "authorization", "unavailable"}:
            raise MetadataReportError("target connection condition is invalid")
        transaction = self._transaction("hold_target_connection")
        try:
            transaction.begin()
            current = self._connection.execute(
                "SELECT epoch,state FROM review_preparation_connection_conditions "
                "WHERE connection_name=?",
                (connection,),
            ).fetchone()
            epoch = 1 if current is None else current[0] + (current[1] != "paused")
            self._connection.execute(
                "INSERT INTO review_preparation_connection_conditions("
                "connection_name,code,state,epoch,affected,updated_at) VALUES(?,?,'paused',?,?,?) "
                "ON CONFLICT(connection_name) DO UPDATE SET code=excluded.code,state='paused',"
                "epoch=excluded.epoch,affected=excluded.affected,updated_at=excluded.updated_at",
                (
                    connection,
                    code,
                    epoch,
                    self._target_connection_affected(connection),
                    updated_at,
                ),
            )
            refresh_preparation_run_state(self._connection, updated_at)
            transaction.commit()
            return
        except BaseException as error:
            transaction.rollback()
            if not isinstance(error, Exception):
                interruption = error
            elif isinstance(error, sqlite3.Error):
                raise MetadataReportError(
                    "target connection condition is unavailable"
                ) from error
            else:
                raise
        raise interruption from None

    def _target_connection_affected(self, connection: str) -> int:
        # The projection is a sum of two COUNT(*) sub-selects, always one int.
        return cast(
            int,
            self._connection.execute(
                "SELECT (SELECT count(*) FROM review_preparation_scans scan "
                "WHERE scan.connection_name=? AND scan.state IN ('queued','discovering','processing') "
                "AND NOT EXISTS(SELECT 1 FROM review_preparation_work work "
                "WHERE work.scan_id=scan.scan_id AND work.state IN ('queued','delayed','running')))+"
                "(SELECT count(*) FROM review_preparation_work "
                "WHERE connection_name=? AND state IN ('queued','delayed','running'))",
                (connection, connection),
            ).fetchone()[0],
        )

    def _refresh_target_connection_affected(self, connection: str) -> None:
        """Keep an existing hold truthful as newly admitted work arrives."""
        self._connection.execute(
            "UPDATE review_preparation_connection_conditions SET affected=? "
            "WHERE connection_name=? AND state IN ('paused','checking')",
            (self._target_connection_affected(connection), connection),
        )

    @local_operation
    def begin_target_connection_check(
        self,
        connection: str,
        checked_at: int,
        *,
        expected_epoch: int | None = None,
        expected_updated_at: int | None = None,
    ) -> TargetConnectionCondition | None:
        """Claim a paused condition for one check.

        ``expected_epoch`` binds an automatic check to the `unavailable`
        condition it chose (#2186): one that changed since, even to a refusal
        an owner check found or a fresh failure that moved
        ``expected_updated_at``, is left alone, and none begins once the owner
        has paused preparation, which this transaction serializes with.
        """
        transaction = self._transaction("begin_target_connection_check")
        try:
            transaction.begin()
            row = self._connection.execute(
                "SELECT code,state,epoch,affected,updated_at FROM review_preparation_connection_conditions "
                "WHERE connection_name=?",
                (connection,),
            ).fetchone()
            if (
                row is None
                or row[1] != "paused"
                or (
                    expected_epoch is not None
                    and (
                        row[2] != expected_epoch
                        or row[0] != "unavailable"
                        or (
                            expected_updated_at is not None
                            and row[4] != expected_updated_at
                        )
                        or bool(
                            self._connection.execute(
                                "SELECT paused FROM review_preparation_owner_control "
                                "WHERE singleton=1"
                            ).fetchone()[0]
                        )
                    )
                )
            ):
                transaction.commit()
                return None
            epoch = row[2] + 1
            if (
                self._connection.execute(
                    "UPDATE review_preparation_connection_conditions SET state='checking',epoch=?,updated_at=? "
                    "WHERE connection_name=? AND state='paused' AND epoch=?",
                    (epoch, checked_at, connection, row[2]),
                ).rowcount
                != 1
            ):
                raise MetadataReportError("target connection check changed")
            transaction.commit()
            return TargetConnectionCondition(
                connection, row[0], "checking", epoch, row[3], checked_at
            )
        except BaseException as error:
            transaction.rollback()
            if not isinstance(error, Exception):
                interruption = error
            elif isinstance(error, MetadataReportError):
                raise
            elif isinstance(error, sqlite3.Error):
                raise MetadataReportError(
                    "target connection condition is unavailable"
                ) from error
            else:
                raise
        raise interruption from None

    @local_operation
    def finish_target_connection_check(
        self, connection: str, epoch: int, code: str | None, checked_at: int
    ) -> bool:
        if code is not None and code not in {
            "tls",
            "authentication",
            "authorization",
            "unavailable",
        }:
            raise MetadataReportError("target connection condition is invalid")
        transaction = self._transaction("finish_target_connection_check")
        try:
            transaction.begin()
            affected = self._target_connection_affected(connection)
            updated = self._connection.execute(
                "UPDATE review_preparation_connection_conditions SET state=?,code=COALESCE(?,code),"
                "affected=?,updated_at=? WHERE connection_name=? AND state='checking' AND epoch=?",
                (
                    "recovered" if code is None else "paused",
                    code,
                    affected,
                    checked_at,
                    connection,
                    epoch,
                ),
            ).rowcount
            if updated == 1 and code is None:
                self._connection.execute(
                    "UPDATE review_preparation_scans SET qualification_epoch=?,"
                    "updated_at=MAX(?,updated_at) "
                    "WHERE connection_name=? AND state='queued' "
                    "AND qualification_epoch IS NULL",
                    (epoch, checked_at, connection),
                )
            if updated == 1:
                refresh_preparation_run_state(self._connection, checked_at)
            transaction.commit()
            return updated == 1
        except BaseException as error:
            transaction.rollback()
            if not isinstance(error, Exception):
                interruption = error
            elif isinstance(error, sqlite3.Error):
                raise MetadataReportError(
                    "target connection condition is unavailable"
                ) from error
            else:
                raise
        raise interruption from None
