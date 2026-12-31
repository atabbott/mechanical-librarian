"""The pipeline-action lifecycle half of review preparation.

Owns `review_preparation_work` -- the one row per stage of one scan that the
pipeline claims, advances, completes and fails -- and
`review_preparation_absences`, the record of targets a discovery saw and a
later stage did not. It is the half that runs preparation; the half that
decides whether preparation may run at all owns the scans, the pause control
and the target-connection conditions and lives in `review_scans.py`. Measured
across all thirty-three preparation methods, the two halves call each other in
neither direction.

`_review_pipeline_claim` moves here with the two methods that write and take
it: it is a claim over this module's work rows and nothing else observes it.

Seven seams cross the boundary and each is injected as a lambda through the
composing repository rather than as a bound method, which is load-bearing
rather than stylistic. `test_failed_action_requeues_a_pending_manual_return`
and two siblings substitute `has_open_resume_for_scan` on the
repository and then drive `claim_review_pipeline_action` and
`fail_review_pipeline_action`. Resolving the attribute at call time keeps the
substitution reachable; capturing the bound method at construction would leave
those tests passing while testing nothing. The same holds when the field-effect
aggregate moves, as long as its delegating stub stays on the repository.

- `has_open_resume_for_scan` reads the open Resume requests that requeue a
  failed action instead of retiring it. The record of the owner's answers
  owns those events (ADR-0108).
- `_fail_open_resumes_for_scan` writes, in the transaction that settles a scan,
  `resume_failed` for each open Resume request on it when the scan ended with
  failures, or for each on a book whose own work failed (#2198). The record
  of the owner's answers owns those events (ADR-0108).
- `_require_staged_shadow_projection_current` re-checks the claimed staged case
  before package-internal projection.
- `_refresh_metadata_policy_transition` settles the policy transition an
  advancing or failing action belongs to. Policy owns that write.
- `_enqueue_provider_recovery_outbox` records the package cutover a completing
  action produces, inside this module's transaction. The outbox aggregate owns
  that table and its `enqueue` is deliberately scope-free for exactly this.
- `_supersede_displaced_waiting_effects` closes, in the transaction that
  admits or retires a work, the field effects still waiting on a case other
  than the work's current one. The field-effect aggregate owns that write
  (#1658).
- `_current_resolved_metadata_policy` reads the library's bound policy, under
  which a scheduled search's report is evaluated to tell whether its proposals
  equal the current ones, and which tells a proposal made under a replaced
  policy. Policy owns that read.
- `_restart_metadata_policy_work` is not injected: it writes
  `review_preparation_work`, so under the ownership rule it belongs here, and
  the metadata-policy aggregate has always received it as an injected callable
  from the composing repository. That injection now resolves to this module.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import TYPE_CHECKING, cast

from mechanical_librarian.adapters.persistence.binding import _LinuxDatabaseBinding
from mechanical_librarian.adapters.persistence.genre_answers import genre_hold
from mechanical_librarian.adapters.persistence.genre_lists import (
    current_genre_list,
    current_library_resolution,
    genre_list_current,
)
from mechanical_librarian.adapters.persistence.ledger_meta import derived_epoch
from mechanical_librarian.adapters.persistence.level_live_set import (
    level_fills_changed,
    live_proposal_now,
    target_level,
)
from mechanical_librarian.adapters.persistence.level_sql import (
    _TARGET_LEVEL_SQL,
    _reconciled_level_sql,
)
from mechanical_librarian.adapters.persistence.preparation_presentation import (
    follow_requeued_works,
    mark_preparation_recovery,
    record_preparation_names,
    refresh_preparation_presentation,
    refresh_preparation_run_state,
    refresh_preparation_work,
    release_moved_preparation_work,
    reopen_preparation_projection,
    waiting_preparation_additions,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _LANDED_LAST_SQL,
    _LATEST_VERIFIED_WRITE_SQL,
    _LIBRARY_LATEST_SCAN_SQL,
    _OWNER_DECIDED_COVER_SQL,
    _REDISCOVER_FAILED_LATEST_SCAN_SQL,
    _REOPEN_LATEST_SCAN_SQL,
    _REOPENED_AT_SQL,
    _REQUEUE_SCAN_FOR_DISCOVERY_SQL,
    _active_generation_automatic_sql,
)
from mechanical_librarian.adapters.persistence.transactions import (
    REPORT_SAVEPOINT,
    ConnectionScoped,
    LocalOperationLease,
    _revoke_connection,
    _unwind_outer,
    local_operation,
    released_plain_busy,
)
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.metadata_report import (
    CurrentnessError,
    MetadataReportError,
)
from mechanical_librarian.application.review_pipeline import (
    DISCOVERY_FAILURE_CODES,
    PipelineAction,
    ReviewPipelineClaimContention,
    ReviewPipelineError,
    ReviewPipelineSettlementContention,
)
from mechanical_librarian.domain.audio_inspection import MAX_AUDIO_TRACKS
from mechanical_librarian.domain.audiobook_corroboration import recording_unmatched
from mechanical_librarian.domain.automatic_decision import SAFETY_CATEGORY_LANES
from mechanical_librarian.domain.level_proposal_set import (
    level_fillable_fields,
    level_filled_options,
)
from mechanical_librarian.domain.metadata_policy import (
    ResolvedMetadataPolicy,
    human_review_destinations,
)
from mechanical_librarian.domain.metadata_report import (
    PROVIDER_RECOVERY_ELIGIBLE_STATUSES,
    CarriedRecord,
    MetadataReport,
    ProviderStatus,
)
from mechanical_librarian.domain.preparation_presentation import (
    PreparationTrigger,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalSet,
    ProposalValueError,
    admitted_source_records,
    evaluate_report,
    proposal_set_content_address,
)
from mechanical_librarian.domain.proven_record import any_failed_lookup_kind
from mechanical_librarian.domain.review_case import (
    KEPT_CASE_SECONDS,
    ReviewAdmissionStaleError,
    ReviewCase,
    ReviewCaseValueError,
    ReviewTransition,
    is_actionable,
)
from mechanical_librarian.domain.rich_metadata_preview import sourceless_genre_tidy
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

if TYPE_CHECKING:
    from mechanical_librarian.adapters.persistence.activity_documents import (
        ActivityDocuments,
    )

# Each work whose current report and current case it prepared, in a package
# at the case's current checkpoint. Every requeue of such a work to
# projection reads through it; each adds its own filter.
_CURRENT_CASE_WORK_SQL = (
    "FROM review_preparation_work w "
    "JOIN current_metadata_report_lineages m ON m.connection_name=w.connection_name "
    "AND m.library_name=w.library_name AND m.item_id=w.item_id AND m.report_id=w.report_id "
    "JOIN current_metadata_reports f ON f.connection_name=w.connection_name "
    "AND f.library_name=w.library_name AND f.item_id=w.item_id "
    "AND f.file_identity=w.file_identity AND f.report_id=w.report_id "
    "JOIN current_review_case_lineages c ON c.connection_name=w.connection_name "
    "AND c.library_name=w.library_name AND c.item_id=w.item_id "
    "AND c.report_id=w.report_id AND c.proposal_set_id=w.proposal_set_id "
    "AND c.review_case_id=w.review_case_id AND c.outcome IN ('admitted','superseded') "
    "JOIN current_review_packages p ON p.connection_name=c.connection_name "
    "AND p.library_name=c.library_name AND p.item_id=c.item_id "
    "AND p.report_id=c.report_id AND p.proposal_set_id=c.proposal_set_id "
    "AND p.review_case_id=c.review_case_id AND p.checkpoint=c.checkpoint "
)
_COMPLETE_CURRENT_CASE_WORK_SQL = (
    "SELECT DISTINCT w.work_id,w.scan_id " + _CURRENT_CASE_WORK_SQL
)
# Whether a report predates a write the product verified: the item's verified
# write that landed last was planned against a case built on that report's
# target. Such a report no longer says what the library holds, so proposal
# refuses it as stale, and a restart from it reads the work again instead
# (ADR-0034). Only the last write counts: after a later write puts a value
# back, the earlier target is what the library holds again. In-flight writes
# do not count: one landing after the restart is refused at proposal, as
# before. `field_effects.work_id` is the item id.
_PREDATES_VERIFIED_WRITE_SQL = (
    "SELECT EXISTS(SELECT 1 FROM review_cases bound WHERE bound.report_id=? "
    "AND json_extract(bound.document,'$.target_fingerprint')=("
    "SELECT json_extract(effect.document,'$.plan.target_fingerprint') "
    "FROM field_effects effect WHERE effect.connection_name=? "
    "AND effect.library_name=? AND effect.work_id=? AND effect.state='verified' "
    + _LANDED_LAST_SQL
    + "))"
)
_COMPLETE_CASE_WORK_WHERE_SQL = (
    "WHERE w.state='complete' AND w.stage='complete' AND w.outcome='case' "
)
# A current case's cover comparison waits for Book matching while its current
# consideration was classified under another level (#1355). Its work is
# re-projected, which prepares the comparison again from stored evidence.
_MATCHING_CONSIDERATION_SQL = (
    "LEFT JOIN current_cover_considerations current "
    "ON current.review_case_id=c.review_case_id "
    "LEFT JOIN cover_considerations consideration "
    "ON consideration.consideration_id=current.consideration_id "
)
_MATCHING_LEVEL_SQL = "json_extract(consideration.document,'$.work_identity_level')"


def _reopen_latest_scan(
    connection: sqlite3.Connection, work_id: str, updated_at: int
) -> None:
    """Open the latest scan of a requeued work's library to claim it (#2023)."""
    connection.execute(
        _REDISCOVER_FAILED_LATEST_SCAN_SQL, (updated_at, updated_at, work_id)
    )
    connection.execute(_REOPEN_LATEST_SCAN_SQL, (updated_at, work_id))


def _join_latest_scan(
    connection: sqlite3.Connection, work_ids: tuple[str, ...]
) -> None:
    """Put each work queued again on its library's latest scan (#2023).

    A work left on an older scan would wait under a scan nothing claims from
    once the latest replaced it, so it moves, and its presentation row follows.
    Where the latest scan is still queued, its discovery takes the work over
    as well. Runs inside the caller's transaction, before the caller reopens
    the latest scan.
    """
    moved = 0
    for work_id in work_ids:
        moved += connection.execute(
            "UPDATE review_preparation_work SET scan_id="
            + _LIBRARY_LATEST_SCAN_SQL
            + " WHERE work_id=? AND scan_id IS NOT "
            + _LIBRARY_LATEST_SCAN_SQL,
            (work_id, work_id, work_id),
        ).rowcount
    if moved:
        release_moved_preparation_work(connection)


# Each library whose latest scan could run queued or delayed work it does
# not: an older scan of the library holds such work, or the latest scan is
# closed over such work of its own. A queued or discovering latest scan is
# left to its discovery, which takes the work over, and a failed discovery
# leaves its library's work unclaimable (ADR-0031). The scan table is read
# first, so a library with nothing stranded costs one probe per scan.
_STRANDED_LIBRARY_SQL = (
    "SELECT s.scan_id,s.connection_name,s.library_name FROM review_preparation_scans s "
    "WHERE s.state IN ('processing','completed','completed_with_failures') "
    "AND s.discovery_failure IS NULL AND s.scan_id=(SELECT latest.scan_id "
    "FROM review_preparation_scans latest "
    "WHERE latest.connection_name=s.connection_name "
    "AND latest.library_name=s.library_name "
    "ORDER BY latest.requested_at DESC,latest.scan_id DESC LIMIT 1) "
    "AND (EXISTS(SELECT 1 FROM review_preparation_scans older "
    "CROSS JOIN review_preparation_work w ON w.scan_id=older.scan_id "
    "WHERE older.connection_name=s.connection_name "
    "AND older.library_name=s.library_name AND older.scan_id<>s.scan_id "
    "AND +w.state IN ('queued','delayed')) "
    "OR (s.state<>'processing' AND EXISTS(SELECT 1 FROM review_preparation_work w "
    "INDEXED BY review_preparation_work_aged_claim "
    "WHERE w.state IN ('queued','delayed') AND w.library_name=s.library_name "
    "AND w.connection_name=s.connection_name))) "
    "ORDER BY s.scan_id"
)


def recover_stranded_preparation_work(
    connection: sqlite3.Connection, updated_at: int
) -> None:
    """Give queued work a scan that can claim it again (#2023).

    Each library's queued and delayed work moves to its latest scan, which is
    reopened when closed over it, so the scan cannot close while its library
    still has queued work and Activity shows the library preparing. Running
    work is left to finish. Runs inside the claim pass's and startup
    recovery's transactions.
    """
    moved = 0
    for scan_id, connection_name, library_name in connection.execute(
        _STRANDED_LIBRARY_SQL
    ).fetchall():
        moved += connection.execute(
            "UPDATE review_preparation_work SET scan_id=? "
            "WHERE connection_name=? AND library_name=? AND scan_id<>? "
            "AND state IN ('queued','delayed')",
            (scan_id, connection_name, library_name, scan_id),
        ).rowcount
        connection.execute(
            "UPDATE review_preparation_scans SET state='processing',refresh_count=0,"
            "updated_at="
            + _REOPENED_AT_SQL
            + " WHERE scan_id=? AND state IN ('completed','completed_with_failures') "
            "AND EXISTS(SELECT 1 FROM review_preparation_work w "
            "WHERE w.scan_id=? AND w.state IN ('queued','delayed'))",
            (updated_at, scan_id, scan_id),
        )
    if moved:
        release_moved_preparation_work(connection)


def requeue_projection_work(
    connection: sqlite3.Connection,
    rows: list[tuple[str, str]],
    updated_at: int,
    trigger: PreparationTrigger | None,
) -> None:
    """Project the named current case works again, in the caller's transaction.

    With no ``trigger`` nothing new is recorded for Preparation to show: the
    work joins its library's latest scan as any requeued work does, with no
    trigger and no run reopened for it (ADR-0108, Resume's request). A work
    an open run already shows still has its row follow it back to the queue,
    keeping the stage and outcome it reached as a recovery high water, as a
    triggered requeue keeps them: the store refuses a row of an open run
    that says complete over queued work with neither. A work of a library
    added back during a pause is requeued with no trigger too: Resume is what
    enrolls that library in a run (#2938).
    """
    for work_id, _scan_id in rows:
        connection.execute(
            "UPDATE review_preparation_work SET stage='projection',state='queued',"
            "attempt=0,recovery_attempt=0,retry_not_before=0,failure_code=NULL,"
            "failure_root=NULL,outcome=NULL,updated_at=? WHERE work_id=?",
            (updated_at, work_id),
        )
    _join_latest_scan(connection, tuple(row[0] for row in rows))
    for work_id, _scan_id in rows:
        _reopen_latest_scan(connection, work_id, updated_at)
    shown = () if trigger is None else tuple(row[0] for row in rows)
    waiting = waiting_preparation_additions(connection) if shown else ()
    if waiting:
        shown = tuple(
            work_id
            for work_id in shown
            if connection.execute(
                "SELECT connection_name,library_name FROM review_preparation_work "
                "WHERE work_id=?",
                (work_id,),
            ).fetchone()
            not in waiting
        )
    if trigger is not None and shown:
        reopen_preparation_projection(connection, shown, updated_at, trigger)
        refresh_preparation_presentation(connection, updated_at)
    if len(shown) < len(rows):
        follow_requeued_works(
            connection,
            {row[0] for row in rows}.difference(shown),
            updated_at,
        )


def requeue_case_projection(
    connection: sqlite3.Connection, review_case_id: str, updated_at: int
) -> None:
    """Project the current case's complete work again, with no trigger, in the
    caller's transaction (ADR-0108: Resume's request requeues the projection
    of the work's current case, so it records Automatic's decision)."""
    rows = connection.execute(
        _COMPLETE_CURRENT_CASE_WORK_SQL
        + _COMPLETE_CASE_WORK_WHERE_SQL
        + "AND c.review_case_id=?",
        (review_case_id,),
    ).fetchall()
    requeue_projection_work(connection, rows, updated_at, None)


def request_confirmed_decisions(
    connection: sqlite3.Connection,
    libraries: Collection[tuple[str, str]],
    updated_at: int,
) -> None:
    """Project the current cases of libraries just added again in Automatic.

    Confirming Automatic leaves the books of a library Settings does not list
    alone, so one added back since still has the decisions Preview showed.
    Its books are decided when it is enrolled, as Book matching's check is
    (#2953). Nothing says when Automatic was confirmed, so every library added
    is projected again: a projection reproduces the outcome it has.
    """
    posture = connection.execute(
        "SELECT posture FROM metadata_policy_state WHERE singleton=1"
    ).fetchone()
    if posture != ("automatic",):
        return
    rows = [
        row
        for name, library in sorted(libraries)
        for row in connection.execute(
            _COMPLETE_CURRENT_CASE_WORK_SQL
            + _COMPLETE_CASE_WORK_WHERE_SQL
            + "AND w.connection_name=? AND w.library_name=?",
            (name, library),
        ).fetchall()
    ]
    requeue_projection_work(connection, rows, updated_at, None)


# A current case is unchecked while its cover comparison was made, or its
# fields reconciled, under another level than the configured one (#1355,
# amendment 5). The two parameters are that level.
_MATCHING_UNCHECKED_SQL = (
    "FROM current_review_case_lineages c "
    + _MATCHING_CONSIDERATION_SQL
    + "JOIN review_preparation_work w ON w.connection_name=c.connection_name "
    "AND w.library_name=c.library_name AND w.item_id=c.item_id "
    "JOIN current_metadata_report_lineages l ON l.connection_name=c.connection_name "
    "AND l.library_name=c.library_name AND l.item_id=c.item_id "
    "AND l.report_id=c.report_id "
    # As `_schedule_current_shadow_work`: the case's report is also current
    # for the item's file now, so re-projecting it cannot go stale.
    "JOIN current_metadata_reports f ON f.connection_name=c.connection_name "
    "AND f.library_name=c.library_name AND f.item_id=c.item_id "
    "AND f.file_identity=w.file_identity AND f.report_id=c.report_id "
    "WHERE c.review_case_id IS NOT NULL AND ((consideration.consideration_id "
    "IS NOT NULL AND "
    + _MATCHING_LEVEL_SQL
    + "<>?) OR "
    + _reconciled_level_sql("c.review_case_id")
    + "<>?) "
)


# A library added back while preparation is paused is enrolled at Resume, which
# checks its works then: checking them now would reopen its old scan before it
# is enrolled (#2569).
_NOT_WAITING_FOR_RESUME_SQL = (
    "AND NOT EXISTS(SELECT 1 FROM review_preparation_presentation AS deferred "
    "WHERE deferred.row_kind='deferred_enrollment' "
    "AND deferred.connection_name=w.connection_name "
    "AND deferred.library_name=w.library_name) "
)
# Each finished work with no case that last ended under another level than the
# configured one, whose report is still current for its item and its file, and
# what decides whether a level could fill it: its target, and whether it is an
# audiobook (#2927).
_FINISHED_AT_ANOTHER_LEVEL_SQL = (
    "SELECT w.work_id,w.report_id,w.connection_name,w.library_name,w.item_id,"
    "json_extract(mr.document,'$.target.fields'),"
    "json_type(mr.document,'$.audio')<>'null' "
    "FROM review_preparation_work w JOIN current_review_packages c "
    "ON c.connection_name=w.connection_name AND c.library_name=w.library_name "
    "AND c.item_id=w.item_id AND c.report_id=w.report_id "
    "AND c.proposal_set_id=w.proposal_set_id AND c.review_case_id IS NULL "
    "JOIN current_metadata_reports f ON f.connection_name=w.connection_name "
    "AND f.library_name=w.library_name AND f.item_id=w.item_id "
    "AND f.file_identity=w.file_identity AND f.report_id=w.report_id "
    "JOIN metadata_reports mr ON mr.report_id=w.report_id "
    "WHERE w.state='complete' AND w.outcome='no_case' "
    "AND w.no_case_level IS NOT "
    + _TARGET_LEVEL_SQL
    + " "
    + _NOT_WAITING_FOR_RESUME_SQL
)


def forget_checked_levels(
    connection: sqlite3.Connection, policies: Iterable[ResolvedMetadataPolicy]
) -> None:
    """Have finished works with no case checked at any level again, where the
    policy about to be activated fills other fields than the active one, or
    fills them otherwise (#2927).

    `no_case_level` then says nothing, and the next save, scan or start checks
    the works. A library without a policy here is not configured now, so its
    works are checked when it is added back. Runs in the caller's transaction.
    """
    unchanged = [
        policy.library
        for policy in policies
        if (active := current_library_resolution(connection, policy.library))
        is not None
        and level_filled_options(active) == level_filled_options(policy)
    ]
    connection.execute(
        "UPDATE review_preparation_work SET no_case_level=NULL "
        "WHERE no_case_level IS NOT NULL "
        "AND library_name NOT IN (SELECT value FROM json_each(?))",
        (json.dumps(unchanged),),
    )


def _propose_unfilled_again(
    connection: sqlite3.Connection,
    updated_at: int,
    *,
    libraries: Collection[tuple[str, str]] | None = None,
    work_id: str | None = None,
) -> bool:
    """Propose finished works with no case again after the level changed, when
    it could fill one of their empty fields, and return whether any was queued
    (#2927).

    Runs in the caller's transaction and evaluates no work there: the current
    target and the library's policy say what a level could fill, and the
    proposal stage reads the stored report. A work none of whose fields a
    level could fill is marked as checked, so the next save leaves it alone. A
    work whose report predates a verified write is left for its next read,
    because that report no longer says what the book holds, and at the
    ``identifier`` level nothing is filled beyond the proposal it has.
    """
    level = target_level(connection)
    if level is WorkIdentityLevel.IDENTIFIER:
        return False
    listed = None if libraries is None else frozenset(libraries)
    policies: dict[str, ResolvedMetadataPolicy | None] = {}
    queued: list[str] = []
    for work, report_id, name, library, item, fields, audiobook in connection.execute(
        _FINISHED_AT_ANOTHER_LEVEL_SQL
        + ("" if work_id is None else "AND w.work_id=? ")
        + "ORDER BY w.work_id",
        () if work_id is None else (work_id,),
    ).fetchall():
        if listed is not None and (name, library) not in listed:
            continue
        if library not in policies:
            policies[library] = current_library_resolution(connection, library)
        policy = policies[library]
        if policy is None or not level_fillable_fields(
            policy,
            {
                field["destination"]: (field["state"], field["value"])
                for field in json.loads(fields)
            },
            bool(audiobook),
        ):
            connection.execute(
                "UPDATE review_preparation_work SET no_case_level=? WHERE work_id=?",
                (level.value, work),
            )
        elif not connection.execute(
            _PREDATES_VERIFIED_WRITE_SQL, (report_id, name, library, item)
        ).fetchone()[0]:
            queued.append(work)
    for work in queued:
        connection.execute(
            "UPDATE review_preparation_work SET stage='proposal',state='queued',"
            "attempt=0,recovery_attempt=0,retry_not_before=0,proposal_set_id=NULL,"
            "failure_code=NULL,failure_root=NULL,outcome=NULL,updated_at=? "
            "WHERE work_id=?",
            (updated_at, work),
        )
    _join_latest_scan(connection, tuple(queued))
    for work in queued:
        _reopen_latest_scan(connection, work, updated_at)
    follow_requeued_works(connection, queued, updated_at)
    return bool(queued)


def request_matching_check(
    connection: sqlite3.Connection,
    work_identity_level: str,
    *,
    updated_at: int,
    review_case_id: str | None = None,
    libraries: Collection[tuple[str, str]] | None = None,
) -> None:
    """Check current cover comparisons against Book matching (#1355).

    Every current case whose comparison was made under another level, and
    whose report is still current for its item and its file, is checked
    through its item's one preparation work, from stored data only: no stage
    that reads the file, Audiobookshelf or a provider runs again. A work that
    completed the case, or whose projection gave up, is projected again
    (#1573), so no case is retired and the projection prepares the cover
    comparison again, reusing the stored observer output. A work that gave up at a stored-data
    stage (provider, proposal or admission) is retried there. Any other work
    that is neither queued nor running, such as one that names another case,
    went stale, or failed extraction, is bound to the current case and
    projected again, as `_schedule_current_shadow_work` does. A work already
    queued or running is left to finish; a reading that keeps its case asks
    for this check of that case when it ends (#2991). Every save runs this,
    so saving again retries whatever gave up.

    The level is first written where every gate reads it, so a case whose
    fields were reconciled at another level waits for this check, which
    reconciles it (#1355, amendment 5). ``review_case_id`` checks only that
    case: a refused decision asks for its own case's check again, ahead of
    nothing (amendment 4). ``libraries``, the (connection, library) pairs
    Settings lists, leaves the works of any other library alone: checking a
    removed library's works reopens its closed scan, which stays open until
    preparation recovers in the generation that save starts, and the
    library's addition, if it is added back before then, conflicts with it
    (#2657). A library added back is checked when it is enrolled: when the
    save that adds it takes effect, or at Resume while preparation is paused.

    A finished work with no case has nothing to project. One the level could
    fill an empty field of is proposed again (`_propose_unfilled_again`).
    """
    connection.execute(
        "UPDATE review_preparation_owner_control SET work_identity_level=? WHERE singleton=1",
        (work_identity_level,),
    )
    rows = connection.execute(
        "SELECT DISTINCT w.work_id,w.scan_id,w.stage,w.state,"
        "w.review_case_id=c.review_case_id AND w.proposal_set_id=c.proposal_set_id "
        "AND w.report_id=c.report_id,c.review_case_id,c.proposal_set_id,c.report_id,"
        "w.connection_name,w.library_name "
        + _MATCHING_UNCHECKED_SQL
        + "AND w.state IN ('complete','failed','stale') "
        + _NOT_WAITING_FOR_RESUME_SQL
        + ("" if review_case_id is None else "AND c.review_case_id=? ")
        + "ORDER BY w.work_id",
        (work_identity_level, work_identity_level)
        + (() if review_case_id is None else (review_case_id,)),
    ).fetchall()
    projections: list[tuple[str, str]] = []
    retried_scans: set[str] = set()
    if libraries is not None:
        listed = frozenset(libraries)
        rows = [row for row in rows if (row[8], row[9]) in listed]
    for (
        work_id,
        scan_id,
        stage,
        state,
        same_case,
        case_id,
        proposal,
        report,
        *_,
    ) in rows:
        if same_case and (
            (stage, state) == ("complete", "complete")
            or (stage == "projection" and state in {"failed", "stale"})
        ):
            projections.append((work_id, scan_id))
        elif state == "failed" and stage in _STORED_DATA_STAGES:
            _retry_failed_stage(connection, work_id, updated_at)
            retried_scans.update(
                cast(str, scan[0])
                for scan in connection.execute(
                    "SELECT scan_id FROM review_preparation_work WHERE work_id=?",
                    (work_id,),
                )
            )
        else:
            connection.execute(
                "UPDATE review_preparation_work SET stage='projection',state='queued',"
                "report_id=?,proposal_set_id=?,review_case_id=?,"
                "recovery_source_report_id=NULL,outcome=NULL,updated_at=? "
                "WHERE work_id=?",
                (report, proposal, case_id, updated_at, work_id),
            )
            projections.append((work_id, scan_id))
    # A retried work an open run shows keeps the stage and outcome its row
    # reached as a recovery high water, as a requeued projection does: the
    # store refuses a row that says failed over queued work with neither.
    for scan_id in sorted(retried_scans):
        mark_preparation_recovery(connection, scan_id)
    requeue_projection_work(
        connection, projections, updated_at, PreparationTrigger.MATCHING_CHANGED
    )
    if rows and not projections:
        refresh_preparation_presentation(connection, updated_at)
    if review_case_id is None:
        _propose_unfilled_again(connection, updated_at, libraries=libraries)


# Whether the current cover comparison `consideration` has a reviewer answer
# that failed and no decision of the owner's on it (#2289).
_FAILED_ANSWER_SQL = (
    "json_extract(consideration.document,'$.reviewer_failure') IS NOT NULL "
    "AND NOT " + _OWNER_DECIDED_COVER_SQL
)
# Whether a failed answer was refused for credit or a spending limit
# (#2279), or by the pause of a service that left its charges unconfirmed
# (ADR-0120 decision 10).
_CREDIT_FAILURE_SQL = (
    "json_extract(consideration.document,'$.reviewer_failure.code') "
    "IN ('quota_exhausted','spend_limit_reached','unconfirmed_charges')"
)
# Whether a failed answer was refused unsent at the cover comparisons' daily
# limit (#2773).
_DAILY_LIMIT_FAILURE_SQL = (
    "json_extract(consideration.document,'$.reviewer_failure.code') IS 'daily_limit'"
)
# Whether a failed answer was left out at the monthly limit or held for its
# read's end (ADR-0120): it is never due by its pace, and counts toward none.
_SPENDING_FAILURE_SQL = (
    "json_extract(consideration.document,'$.reviewer_failure.code') "
    "IN ('spending_held','spending_limit')"
)
# Whether a question was refused for not fitting the monthly limit in the UTC
# month of `:now` under the live limit revision (ADR-0120): no failed answer
# is due until a release, a new month or another limit.
_SPENDING_CAPPED_SQL = (
    "EXISTS (SELECT 1 FROM reviewer_spending_state state "
    "WHERE state.reached_month=strftime('%Y-%m',:now,'unixepoch') "
    "AND state.reached_revision=coalesce((SELECT revision "
    "FROM reviewer_spending_limit WHERE singleton=1),0))"
)
# Whether the cover comparisons' daily limit refused a question on the UTC day
# of `:now` (#2773): no failed answer is asked again that day.
_COVER_CAPPED_SQL = (
    "EXISTS (SELECT 1 FROM reviewer_task_requests "
    "WHERE task='cover_observation' AND day=:now/86400 AND reached_at IS NOT NULL)"
)
# Whether a failed answer is due by its pace: its comparison and those before
# it, each superseding the last, all failed under the same reviewer engine and
# model, come from one to five reviewer attempts, and the hours since the
# current attempt's first comparison reached 1, 2, 4, 8 or 16 for one to five
# of them. A comparison that copied a failure, as a Book matching change does,
# carries the attempt it copied, so it neither counts nor restarts the wait
# (#2292); one with no attempt id counts as its own. A sixth failed attempt in
# a row is asked again only by a reviewer save or Scan now; a new reviewer
# starts its own count. A credit refusal or the daily limit's is no failure of
# the model, so it ends the run (#2279, #2773).
_ATTEMPT_SQL = (
    "coalesce(json_extract({0}.document,'$.reviewer_attempt_id'),{0}.consideration_id)"
)
# When the current attempt's first comparison was made: one that copied its
# failure since carries the same attempt.
_ATTEMPT_AT_SQL = (
    "(WITH RECURSIVE same(consideration_id,occurred_at) AS ("
    "SELECT consideration.consideration_id,consideration.occurred_at UNION ALL "
    "SELECT earlier.consideration_id,earlier.occurred_at FROM same "
    "JOIN cover_considerations later "
    "ON later.consideration_id=same.consideration_id "
    "JOIN cover_considerations earlier "
    "ON earlier.consideration_id=later.supersedes_id "
    "WHERE "
    + _ATTEMPT_SQL.format("earlier")
    + " IS "
    + _ATTEMPT_SQL.format("consideration")
    + ") SELECT min(occurred_at) FROM same)"
)
_FAILED_ANSWER_RUN_SQL = (
    "WITH RECURSIVE failed(consideration_id,attempt,attempts,occurred_at) AS ("
    "SELECT consideration.consideration_id,"
    + _ATTEMPT_SQL.format("consideration")
    + ",1,consideration.occurred_at UNION ALL "
    "SELECT earlier.consideration_id,"
    + _ATTEMPT_SQL.format("earlier")
    + ",failed.attempts+("
    + _ATTEMPT_SQL.format("earlier")
    + " IS NOT failed.attempt),earlier.occurred_at FROM failed "
    "JOIN cover_considerations later "
    "ON later.consideration_id=failed.consideration_id "
    "JOIN cover_considerations earlier "
    "ON earlier.consideration_id=later.supersedes_id "
    "WHERE failed.attempts<6 "
    "AND json_extract(earlier.document,'$.reviewer_failure') IS NOT NULL "
    "AND NOT " + _CREDIT_FAILURE_SQL.replace("consideration.", "earlier.") + " "
    "AND NOT " + _DAILY_LIMIT_FAILURE_SQL.replace("consideration.", "earlier.") + " "
    "AND NOT " + _SPENDING_FAILURE_SQL.replace("consideration.", "earlier.") + " "
    "AND json_extract(earlier.document,'$.reviewer_engine') "
    "IS json_extract(consideration.document,'$.reviewer_engine') "
    "AND json_extract(earlier.document,'$.reviewer_model') "
    "IS json_extract(consideration.document,'$.reviewer_model')) "
)
_FAILED_ANSWER_PACE_SQL = (
    "(" + _FAILED_ANSWER_RUN_SQL + "SELECT max(attempts)<=5 "
    "AND min(CASE WHEN attempts=1 THEN occurred_at END)"
    "+(3600<<(max(attempts)-1))<=:now FROM failed)"
)
# The pause of the service the ready cover reviewer runs on, `:cover_engine`,
# at its access revision `:ready` (#2279). A failed answer is asked again of
# that service, whichever service gave it.
_ANSWER_HOLD_SQL = (
    "(SELECT hold.next_check_at FROM reviewer_service_holds hold "
    "WHERE hold.engine=:cover_engine AND hold.access_revision=:ready)"
)
# Whether `consideration` is the paused cover service's check, the answer
# `paused_service_check` names, given as `:check` (#2279).
_CHECKED_ANSWER_SQL = "consideration.consideration_id IS :check"
# Whether a current case's cover comparison `consideration` is due to be
# compared again (#2289): it was made under another replay reference than the
# live `:replay` (another cover policy, observer, contract or Book matching
# level), or, while a cover reviewer is ready at access revision `:ready`, its
# answer failed and either was given at another recorded revision, was
# refused for credit, was refused at the daily limit on an earlier UTC day,
# or is due by its pace. A failure that recorded no revision is due by its
# pace alone, so it cannot be asked again at every discovery. While the cover
# comparisons' daily limit refuses questions today (#2773), or the monthly
# limit refused one this month under its live revision (ADR-0120), no failed
# answer is due; one left out at the monthly limit or held is never due by its
# pace, only by a release or the owner's Scan now or Retry (`cover_reask`). While the ready reviewer's service is paused (#2279), no failed
# answer is due but its check (`:check`), once the pause lets one question
# through. With no live reference or no ready reviewer that half is false,
# and so it is when the live access revision, read in the same statement, is
# no longer `:ready` (#2292): the save that moved it queues its own
# comparison request.
_FAILED_ANSWER_DUE_SQL = (
    "(:ready IS NOT NULL AND :ready=coalesce("
    "(SELECT revision FROM reviewer_access WHERE singleton=1),1) AND "
    + _FAILED_ANSWER_SQL
    + " AND NOT "
    + _COVER_CAPPED_SQL
    + " AND NOT "
    + _SPENDING_CAPPED_SQL
    + " AND CASE WHEN "
    + _ANSWER_HOLD_SQL
    + " IS NOT NULL THEN ("
    + _ANSWER_HOLD_SQL
    + "<=:now AND "
    + _CHECKED_ANSWER_SQL
    + ") ELSE (json_extract(consideration.document,'$.reviewer_access_revision') "
    "!= :ready OR "
    + _CREDIT_FAILURE_SQL
    + " OR ("
    + _DAILY_LIMIT_FAILURE_SQL
    + " AND "
    + _ATTEMPT_AT_SQL
    + "<:now/86400*86400) OR (NOT "
    + _DAILY_LIMIT_FAILURE_SQL
    + " AND NOT "
    + _SPENDING_FAILURE_SQL
    + " AND "
    + _FAILED_ANSWER_PACE_SQL
    + ")) END)"
)
_COVER_DUE_SQL = (
    "((:replay IS NOT NULL AND "
    "json_extract(consideration.document,'$.replay_reference') IS NOT :replay) "
    "OR " + _FAILED_ANSWER_DUE_SQL + ")"
)
# Whether the current comparison `consideration` was made while a source was
# still answering for its report and no source is answering now, even one
# that ended by failing (#2268). The live test is the bound currentness
# function read against the comparison's own replay reference, so only a
# change in the sources answering, or a document that grants nothing, makes
# it inactive. A comparison made while sources answered is never read by the
# cover check, and a failed retry makes no new report, so without this its
# work is not compared again until the owner asks.
_ANSWERING_ENDED_SQL = (
    "(json_extract(consideration.currentness_document,'$.provider_fetching') IS 1 "
    "AND ml_cover_consideration_current(consideration.currentness_document,"
    "json_extract(consideration.currentness_document,'$.replay_reference'))=0)"
)


def _cover_check_waits(connection: sqlite3.Connection, review_case_id: str) -> bool:
    """Whether case ``review_case_id`` owes the cover check a chosen cover
    (`cover_answer_owed`) that waited on its current comparison, made while
    a source was still answering, and that source has ended
    (`_ANSWERING_ENDED_SQL`): its work is projected again, which compares
    the cover once more and runs the check (#2268). The comparison that
    follows is made with no source answering, so it waits on nothing and
    the work is compared once. Imported here: the check reads Book
    matching's level, whose module imports the schema."""
    from mechanical_librarian.adapters.persistence.cover_question_check import (
        cover_answer_owed,
    )

    return connection.execute(
        "SELECT 1 FROM current_cover_considerations pointer "
        "JOIN cover_considerations consideration "
        "ON consideration.consideration_id=pointer.consideration_id "
        "WHERE pointer.review_case_id=? AND " + _ANSWERING_ENDED_SQL,
        (review_case_id,),
    ).fetchone() is not None and cover_answer_owed(connection, review_case_id)


# The current case works with the current comparison of their case as
# `consideration`.
_CURRENT_COVER_WORK_SQL = (
    _CURRENT_CASE_WORK_SQL + "JOIN current_cover_considerations pointer "
    "ON pointer.review_case_id=c.review_case_id "
    "JOIN cover_considerations consideration "
    "ON consideration.consideration_id=pointer.consideration_id "
)
# The works `_requeue_cover_comparisons` may project again: complete, or
# whose projection failed or went stale. A work a cover write asked to be
# read afresh is left to its next discovery, which extracts the written
# cover before it projects: projected now, it would ask about the picture
# from before the write.
_COVER_COMPARISON_WORK_CONDITION_SQL = (
    "((w.state='complete' AND w.stage='complete' AND w.outcome='case') "
    "OR (w.stage='projection' AND w.state IN ('failed','stale'))) "
    "AND w.refresh_requested=0 "
)
_COVER_COMPARISON_WORK_SQL = (
    "SELECT DISTINCT w.work_id,w.scan_id,w.proposal_set_id "
    + _CURRENT_COVER_WORK_SQL
    + "WHERE "
    + _COVER_COMPARISON_WORK_CONDITION_SQL
)


def _proposal_actionable(
    connection: sqlite3.Connection, proposal_set_id: str | None
) -> bool:
    """Whether the stored ProposalSet has anything actionable.

    A current case whose ProposalSet has nothing actionable is kept, for a
    recent write or a changed pin, and asks no advice (ADR-0105), so a
    pending description or a stale cover never projects it again.
    """
    row = connection.execute(
        "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
        (proposal_set_id,),
    ).fetchone()
    return row is not None and is_actionable(ProposalSet.from_json(row[0]))


# The failed answers a paused cover service's check may ask (#2279): each
# current case's, whichever service gave it, that the owner has not decided
# and whose work discovery or a reviewer save projects again
# (`_COVER_COMPARISON_WORK_SQL`) or is projecting now, oldest first. A work
# whose projection failed is left out until discovery retries it (#2198).
_PAUSED_ANSWERS_SQL = (
    "SELECT consideration.consideration_id,w.proposal_set_id,"
    "consideration.occurred_at,"
    "json_extract(consideration.document,'$.reviewer_failure.code'),"
    "w.connection_name,w.library_name "
    + _CURRENT_COVER_WORK_SQL
    + "WHERE ("
    + _COVER_COMPARISON_WORK_CONDITION_SQL
    + "OR (w.stage='projection' AND w.state IN ('queued','running'))) "
    "AND (w.state!='failed' OR w.failed_retry_at<=:now) AND "
    + _FAILED_ANSWER_SQL
    # Held by the monthly limit, it spends no paused service's check
    # (ADR-0120 decision 17).
    + " AND json_extract(consideration.document,'$.reviewer_failure.code') "
    "NOT IN ('spending_limit','spending_held')"
    " ORDER BY consideration.occurred_at,consideration.consideration_id"
)


# When a paused service's check that failed before it was sent, comparison
# `:check`, is asked again (#2831): 1, 2, 4, 8 and 16 hours after one to five
# such failures in a row, as any failed answer is, then a day after each, as
# the pause itself waits, since only its check may end the pause. Only the
# attempts since the check fell due at `:due` count, each by its first
# comparison, so a later copy of an earlier one does not (#2835). No row for
# an answer that is no such check: one given at another access revision than
# `:ready`, refused for credit, at the daily or monthly limit or held, or
# whose attempt came before the check fell due. A check that was sent moved `:due` past its
# answer (`claim_hold`).
_UNSENT_CHECK_SQL = (
    "SELECT ("
    + _FAILED_ANSWER_RUN_SQL
    + "SELECT started+CASE WHEN unsent<=5 THEN 3600<<(unsent-1) ELSE 86400 END "
    "FROM (SELECT min(CASE WHEN attempts=1 THEN failed.occurred_at END) started,"
    "count(DISTINCT CASE WHEN "
    + _ATTEMPT_AT_SQL.replace("consideration.", "tried.")
    + ">=:due THEN attempt END) unsent "
    "FROM failed JOIN cover_considerations tried "
    "ON tried.consideration_id=failed.consideration_id)) "
    "FROM cover_considerations consideration "
    "WHERE consideration.consideration_id=:check "
    "AND json_extract(consideration.document,'$.reviewer_access_revision') IS :ready "
    "AND NOT "
    + _CREDIT_FAILURE_SQL
    + " AND NOT "
    + _DAILY_LIMIT_FAILURE_SQL
    + " AND NOT "
    + _SPENDING_FAILURE_SQL
    + " AND "
    + _ATTEMPT_AT_SQL
    + ">=:due"
)


def _reviewer_parameters(ready_reviewer: tuple[int, str] | None) -> dict[str, object]:
    """`:ready` and `:cover_engine`: the access revision of the ready cover
    reviewer and the service it runs on, or both None."""
    revision, engine = (None, None) if ready_reviewer is None else ready_reviewer
    return {"ready": revision, "cover_engine": engine}


def _library_check(
    connection: sqlite3.Connection,
    answers: list[tuple[str, str | None, int, str]],
    ready: int,
    due: int,
    held_at: int | None = None,
) -> tuple[str, int] | None:
    """The check among one library's failed ``answers``, oldest first, and
    when it is asked: the latest one that failed before it was sent since the
    check fell ``due``, by its own pace (`_UNSENT_CHECK_SQL`), or else the
    oldest, once due. A pause for unconfirmed charges, ``held_at``, asks one
    it refused while one waits, or else one attempted since it began: not one
    of the questions whose cost went unconfirmed (ADR-0120 decision 10)."""
    if held_at is not None:
        refused = [answer for answer in answers if answer[3] == "unconfirmed_charges"]
        since = [answer for answer in answers if answer[2] >= held_at]
        answers = refused or since or answers
    for consideration_id, proposal_set_id, occurred_at, _code in reversed(answers):
        if occurred_at < due:
            break
        unsent = connection.execute(
            _UNSENT_CHECK_SQL,
            {"check": consideration_id, "ready": ready, "due": due},
        ).fetchone()
        if unsent is not None and _proposal_actionable(connection, proposal_set_id):
            return consideration_id, int(unsent[0])
    for consideration_id, proposal_set_id, _occurred_at, _code in answers:
        if _proposal_actionable(connection, proposal_set_id):
            return consideration_id, due
    return None


def paused_service_next_check(
    connection: sqlite3.Connection,
    ready_reviewer: tuple[int, str] | None,
    now: int,
    libraries: Collection[tuple[str, str]] | None = None,
) -> tuple[str, int] | None:
    """The failed answer the paused cover service's check asks, and when
    (#2279): while the service the ready cover reviewer
    (`_reviewer_parameters`) runs on is paused at its revision, the oldest
    failed answer a projection will reach (`_PAUSED_ANSWERS_SQL`, of a case
    whose ProposalSet has anything actionable), so an answer of a case no
    longer current, or kept, never holds the check. A check that failed
    before it was sent took nothing from the pause, which stays due: the
    latest one is then its library's check, by its own pace, so a fault that
    lasts prepares one cover at each step of that pace, not one at every poll
    (#2831). ``libraries`` are the (connection, library) pairs it may come
    from: a discovery or projection names its own, so a library no discovery
    reaches, removed or unanswered, never holds the check of another. Each
    library's poll asks its own check, so of several the earliest is given.
    `claim_hold` still lets one question through. None with no such pause, or
    with no cover to drive its next question."""
    if ready_reviewer is None:
        return None
    ready, engine = ready_reviewer
    hold = connection.execute(
        "SELECT next_check_at,held_at FROM reviewer_service_holds "
        "WHERE engine=? AND access_revision=?",
        (engine, ready),
    ).fetchone()
    if hold is None:
        return None
    # In the order of each library's oldest answer, which `min` keeps
    # between checks due together.
    answers: dict[tuple[str, str], list[tuple[str, str | None, int, str]]] = {}
    for (
        consideration_id,
        proposal_set_id,
        occurred_at,
        code,
        *library,
    ) in connection.execute(_PAUSED_ANSWERS_SQL, {"now": now}).fetchall():
        pair = (str(library[0]), str(library[1]))
        if libraries is None or pair in libraries:
            answers.setdefault(pair, []).append(
                (str(consideration_id), proposal_set_id, int(occurred_at), str(code))
            )
    checks = (
        _library_check(connection, each, ready, int(hold[0]), hold[1])
        for each in answers.values()
    )
    return min(
        (check for check in checks if check is not None),
        key=lambda check: check[1],
        default=None,
    )


def paused_service_check(
    connection: sqlite3.Connection,
    ready_reviewer: tuple[int, str] | None,
    now: int,
    libraries: Collection[tuple[str, str]] | None = None,
) -> str | None:
    """The failed answer the paused cover service's check asks now
    (`paused_service_next_check`), or None while none is due. Read once for a
    discovery pass, a reviewer save or a projection, not once per comparison."""
    check = paused_service_next_check(connection, ready_reviewer, now, libraries)
    return None if check is None or check[1] > now else check[0]


def _requeue_cover_comparisons(
    connection: sqlite3.Connection,
    condition: str,
    parameters: dict[str, object],
    updated_at: int,
    trigger: PreparationTrigger | None,
    *,
    ask_failed: bool = False,
    limit: int = -1,
) -> int:
    """Project again each work `_COVER_COMPARISON_WORK_SQL` finds under
    ``condition`` whose ProposalSet has anything actionable (a kept case asks
    no advice), at most ``limit`` of them, in the caller's transaction;
    returns how many. With ``ask_failed`` the projection asks a failed
    answer again whatever its pace (`cover_answer_due`)."""
    rows = [
        (work_id, scan_id)
        for work_id, scan_id, proposal_set_id in connection.execute(
            _COVER_COMPARISON_WORK_SQL
            + "AND "
            + condition
            + " ORDER BY w.work_id LIMIT :limit",
            {**parameters, "limit": limit},
        ).fetchall()
        if _proposal_actionable(connection, proposal_set_id)
    ]
    requeue_projection_work(connection, rows, updated_at, trigger)
    if ask_failed:
        connection.executemany(
            "UPDATE review_preparation_work SET cover_reask=1 WHERE work_id=?",
            ((work_id,) for work_id, _scan_id in rows),
        )
    return len(rows)


def request_cover_comparison(
    connection: sqlite3.Connection,
    replay_reference: str,
    ready_reviewer: tuple[int, str] | None,
    *,
    updated_at: int,
) -> int:
    """Compare covers again after a reviewer save (#2289).

    Each current cover due under the live replay reference and the ready
    reviewer's access revision and service (`_COVER_DUE_SQL`) is projected again, which
    prepares its comparison with the reviewer now set. Activity shows the run
    as started by the reviewer change, with the covers it compares. A work
    queued or running is left to finish; discovery's own test is the
    backstop for anything this misses. Returns how many works were queued.
    """
    return _requeue_cover_comparisons(
        connection,
        _COVER_DUE_SQL,
        {
            "replay": replay_reference,
            **_reviewer_parameters(ready_reviewer),
            "now": updated_at,
            "check": paused_service_check(connection, ready_reviewer, updated_at),
        },
        updated_at,
        PreparationTrigger.REVIEWER_CHANGED,
    )


def make_failed_cover_answers_due(
    connection: sqlite3.Connection,
    connection_name: str,
    library: str,
    updated_at: int,
) -> None:
    """Ask again, on the owner's Scan now or Retry, each cover of a library
    whose reviewer answer failed and that the owner has not decided (#2289),
    whatever its pace. Runs with `make_failed_preparation_work_due`, in the
    transaction that requests the scan. A work already queued, as by
    Automatic's confirmation, or running keeps its place, and one waiting to
    be read afresh after a cover write is not projected now: each is marked,
    so the projection it reaches asks, a running one's next projection if it
    has already passed its comparison."""
    _ask_failed_again(
        connection,
        "w.connection_name=:connection AND w.library_name=:library AND "
        + _FAILED_ANSWER_SQL,
        {"connection": connection_name, "library": library},
        updated_at,
    )


# A current cover left out at the monthly limit or held for its read's end
# that the owner has not decided: a member of the group asking first weighs
# (ADR-0120 S9).
_SPENDING_MEMBER_SQL = _FAILED_ANSWER_SQL + " AND " + _SPENDING_FAILURE_SQL
# A member refused at the limit since the last release without a press,
# `:released`: it does not go out that way again (decision 15).
_SPENDING_EXCLUDED_SQL = (
    "json_extract(consideration.document,'$.reviewer_failure.code')"
    "='spending_limit' AND consideration.occurred_at>=:released"
)


# The most covers one release asks again: each projection reads its whole
# ProposalSet, so a larger group goes out a batch at a read, and the rest is
# weighed again at the read's end (ADR-0120 S9).
SPENDING_COVER_BATCH = 200


def release_spending_covers(
    connection: sqlite3.Connection, updated_at: int, released_at: int | None
) -> None:
    """Ask again the first `SPENDING_COVER_BATCH` covers of the group,
    whatever their pace, as Scan now does; but, after a release without a
    press at ``released_at``, none refused at the limit since then (ADR-0120
    S9)."""
    _ask_failed_again(
        connection,
        _SPENDING_MEMBER_SQL
        + ("" if released_at is None else " AND NOT (" + _SPENDING_EXCLUDED_SQL + ")"),
        {"released": released_at},
        updated_at,
        limit=SPENDING_COVER_BATCH,
    )


def spending_cover_members(
    connection: sqlite3.Connection, released_at: int | None
) -> tuple[int, int, int]:
    """The group's covers whose work a release reaches: how many were held,
    how many left out at the limit, and how many of those a release without
    a press leaves out (ADR-0120 S9). One read, at each idle wake."""
    held, limited, excluded = connection.execute(
        "SELECT COALESCE(SUM(code='spending_held'),0),"
        "COALESCE(SUM(code='spending_limit'),0),COALESCE(SUM(excluded),0) FROM ("
        "SELECT DISTINCT w.work_id,"
        "json_extract(consideration.document,'$.reviewer_failure.code') code,"
        "COALESCE("
        + _SPENDING_EXCLUDED_SQL
        + ",0) excluded "
        + _CURRENT_COVER_WORK_SQL
        + "WHERE "
        + _COVER_COMPARISON_WORK_CONDITION_SQL
        + "AND "
        + _SPENDING_MEMBER_SQL
        + ")",
        {"released": released_at},
    ).fetchone()
    return int(held), int(limited), int(excluded)


def _ask_failed_again(
    connection: sqlite3.Connection,
    condition: str,
    parameters: dict[str, object],
    updated_at: int,
    *,
    limit: int = -1,
) -> None:
    """Project again each work under ``condition``, at most ``limit``, asking
    its failed cover answer whatever its pace, and mark each queued, running
    or waiting to be read afresh, so the projection it reaches asks."""
    _requeue_cover_comparisons(
        connection,
        condition,
        parameters,
        updated_at,
        None,
        ask_failed=True,
        limit=limit,
    )
    connection.execute(
        "UPDATE review_preparation_work SET cover_reask=1 WHERE work_id IN "
        "(SELECT w.work_id " + _CURRENT_COVER_WORK_SQL + "WHERE "
        "(w.state IN ('queued','running') OR w.refresh_requested=1) AND "
        + condition
        + ")",
        parameters,
    )


def cover_answer_due(
    connection: sqlite3.Connection,
    work_id: str,
    review_case_id: str,
    replay_reference: str | None,
    ready_reviewer: tuple[int, str] | None,
    now: int,
) -> bool:
    """Whether projecting this work asks the case's failed cover answer again
    (#2289): the owner's Scan now or Retry asked for it, or the answer is due
    under the ready reviewer (`_FAILED_ANSWER_DUE_SQL`). Any other requeue (a
    Resume, a matching check, a failed projection's retry) keeps it. The
    owner's mark is consumed by the next comparison of the case, in the
    transaction that records it, so a request made while a projection runs
    past its comparison waits for the next; or, when an attempt got no
    answer and recorded no comparison, by that attempt in a transaction of
    its own (`meet_cover_reask`, #2292), which also meets a request made
    while that attempt ran.

    The paused cover service's check (`paused_service_check`) is read only
    when it can decide the answer: the case's answer failed and the pause
    lets a question through now. Otherwise no answer is the check."""
    parameters = {
        "work": work_id,
        "case": review_case_id,
        "replay": replay_reference,
        **_reviewer_parameters(ready_reviewer),
        "now": now,
        "check": None,
    }
    if (
        connection.execute(
            "SELECT 1 FROM current_cover_considerations pointer "
            "JOIN cover_considerations consideration "
            "ON consideration.consideration_id=pointer.consideration_id "
            "WHERE pointer.review_case_id=:case AND "
            + _FAILED_ANSWER_SQL
            + " AND "
            + _ANSWER_HOLD_SQL
            + "<=:now",
            parameters,
        ).fetchone()
        is not None
    ):
        parameters["check"] = paused_service_check(
            connection,
            ready_reviewer,
            now,
            connection.execute(
                "SELECT connection_name,library_name FROM review_preparation_work "
                "WHERE work_id=?",
                (work_id,),
            ).fetchall(),
        )
    row = connection.execute(
        "SELECT w.cover_reask=1 OR EXISTS (SELECT 1 "
        "FROM current_cover_considerations pointer "
        "JOIN cover_considerations consideration "
        "ON consideration.consideration_id=pointer.consideration_id "
        "WHERE pointer.review_case_id=:case AND "
        + _FAILED_ANSWER_DUE_SQL
        + ") FROM review_preparation_work w WHERE w.work_id=:work",
        parameters,
    ).fetchone()
    return row is not None and bool(row[0])


# The stages that read only stored data: retrying one makes no file,
# Audiobookshelf or provider request.
_STORED_DATA_STAGES = frozenset({"provider", "proposal", "admission"})


def _retry_failed_stage(
    connection: sqlite3.Connection, work_id: str, updated_at: int
) -> None:
    connection.execute(
        "UPDATE review_preparation_work SET state='queued',attempt=0,"
        "recovery_attempt=0,retry_not_before=0,failure_code=NULL,failure_root=NULL,"
        "updated_at=? WHERE work_id=?",
        (updated_at, work_id),
    )
    _join_latest_scan(connection, (work_id,))
    _reopen_latest_scan(connection, work_id, updated_at)


def matching_check_given_up(
    connection: sqlite3.Connection, work_identity_level: str, review_case_id: str
) -> bool:
    """Whether one case's check against Book matching gave up.

    The case is one ``matching_check_counts`` counts as could not be checked:
    unchecked, and its item's work neither queued, delayed nor running.
    """
    unchecked, checking = connection.execute(
        "SELECT count(*),coalesce(sum(w.state IN ('queued','delayed','running')),0) "
        + _MATCHING_UNCHECKED_SQL
        + "AND c.review_case_id=?",
        (work_identity_level, work_identity_level, review_case_id),
    ).fetchone()
    return int(unchecked) > 0 and int(checking) == 0


def matching_check_counts(
    connection: sqlite3.Connection,
    work_identity_level: str,
    libraries: Iterable[tuple[str, str]] | None = None,
) -> tuple[int, int, int]:
    """Current works, works being checked, and works whose check gave up.

    A current case is checked once its current cover consideration was made,
    and its fields reconciled, under the configured Book matching level
    (#1355). One that is not is
    being checked while its item's work is queued, delayed or running, and
    otherwise could not be checked; saving the setting again retries it. A
    case whose item has no preparation work, because it left the library and
    awaits retirement at the next scan, or whose report is no longer its
    item's current report or the current report for its item's file, because
    the next scan replaces it, is not counted as either: only that scan, not
    a save, can bring it up to date.

    With `libraries`, only those (connection, library) pairs count: a removed
    library's cases stay in the store, and no scan of it will check them
    (#2647).
    """
    configured = (
        None
        if libraries is None
        else json.dumps(
            sorted([list(pair) for pair in libraries]), separators=(",", ":")
        )
    )

    def in_configured(lineage: str) -> str:
        return (
            "AND (? IS NULL OR EXISTS (SELECT 1 FROM json_each(?) AS configured "
            f"WHERE json_extract(configured.value,'$[0]')={lineage}connection_name "
            f"AND json_extract(configured.value,'$[1]')={lineage}library_name))"
        )

    current = connection.execute(
        "SELECT count(*) FROM current_review_case_lineages "
        "WHERE review_case_id IS NOT NULL " + in_configured(""),
        (configured, configured),
    ).fetchone()[0]
    unchecked, checking = connection.execute(
        "SELECT count(*),coalesce(sum(w.state IN ('queued','delayed','running')),0) "
        + _MATCHING_UNCHECKED_SQL
        + in_configured("c."),
        (work_identity_level, work_identity_level, configured, configured),
    ).fetchone()
    return int(current), int(checking), int(unchecked) - int(checking)


# The exact vocabulary `review_preparation_work.failure_code` accepts. It
# duplicates the CHECK in `schema.py`, which cannot be generated from this set
# because `sqlite_master` stores that DDL verbatim; the two are held equal by
# `test_the_failure_code_allow_list_and_its_normalisation_stay_one_vocabulary`,
# so a code added to one and not the other fails the gate instead of silently
# collapsing to `failed` (#734).
# How long an audiobook whose report admitted no recording waits before its
# unchanged file is prepared again, so its search is asked afresh (#1451). It
# is also the least time any finished work waits before it is searched again.
RESEARCH_INTERVAL_SECONDS = 7 * 86_400
# Every finished work is searched again once in each such period, at a slot
# fixed by its work id, so about a ninetieth of a library comes due each day
# whatever its size (ADR-0102).
REFRESH_INTERVAL_SECONDS = 90 * 86_400


def next_research_slot(work_id: str, after: int) -> int:
    """The first time strictly after `after` at this work's phase (ADR-0102).

    The phase is the work id's last sixteen hex digits modulo the refresh
    period, so phases spread evenly over the period and each work's slots fall
    exactly one period apart. The result is always in `(after, after + period]`.
    """
    phase = int(work_id[-16:], 16) % REFRESH_INTERVAL_SECONDS
    return after + 1 + (phase - after - 1) % REFRESH_INTERVAL_SECONDS


def _slot_passed(work_id: str, mark: int, at: int) -> bool:
    """Whether a search fired by `mark` is its period's slot search at `at`.

    A slot search is one where a slot time has passed since the previous
    publication; any other is a weekly search (ADR-0102 decision 5). A
    publication marks at least a week ahead, so that is `mark` less a week.
    """
    return next_research_slot(work_id, mark - RESEARCH_INTERVAL_SECONDS) <= at


def _research_mark(work_id: str, completed_at: int, recording_unmatched: bool) -> int:
    """When a work prepared at `completed_at` is next searched again.

    An audiobook that admitted no recording keeps its weekly search (#1451)
    unless its slot comes first; every other work waits at least a week and
    then for its slot.
    """
    if recording_unmatched:
        return min(
            completed_at + RESEARCH_INTERVAL_SECONDS,
            next_research_slot(work_id, completed_at),
        )
    return next_research_slot(work_id, completed_at + RESEARCH_INTERVAL_SECONDS)


# What a scheduled search counts as a source that could not answer: what
# provider recovery retries, and an answer that could not be read (the
# automation policy: malformed responses are never evidence of absence).
# Provider recovery's own set stays as it is (#2357).
_SEARCH_FAILURES = PROVIDER_RECOVERY_ELIGIBLE_STATUSES | {
    ProviderStatus.MALFORMED,
    ProviderStatus.OVERSIZED,
}


def _newly_failed(report: MetadataReport, prior: MetadataReport) -> bool:
    """Whether a source that answered in `prior` could not answer in `report`.

    The two reports are compared source by source (ADR-0102 decision 5, as
    amended by #2357). A failure is a status provider recovery retries,
    because a later ask may answer differently, or an unreadable answer,
    which is never evidence that a value is absent; any other status, a
    candidate or query limit among them, is an answer. A source that asked lanes is compared lane by lane, by lane
    identity, because its own status is an aggregate in which one failing
    lane can outrank another's `no_match`; a source that asked none is
    compared by its status. A source fails anew when it answered in `prior`
    and now fails where it had not failed there: on a lane that was not a
    failing lane in `prior`, or, without lanes, as a whole. It also fails
    anew when a lane fails now and a record it matched in `prior`, or that
    `report` carried, is no longer matched, because a source with a failed
    lane is not asked for a record its search let go (ADR-0111). A source
    absent from `prior`, or one that answered nothing there, supported no
    value in it, so its failure now changes nothing.
    """
    failing = _SEARCH_FAILURES
    before = {provider.provider: provider for provider in prior.providers}
    matched_before = admitted_source_records(prior)
    matched_now = admitted_source_records(report)

    def records(values: tuple[CarriedRecord, ...], name: str) -> set[str]:
        return {value.identity for value in values if value.provider == name}

    for provider in report.providers:
        earlier = before.get(provider.provider)
        if earlier is None or (
            all(lane.status in failing for lane in earlier.lanes)
            if earlier.lanes
            else earlier.status in failing
        ):
            continue
        if not provider.lanes:
            if provider.status in failing:
                return True
            continue
        failed_lanes = {
            lane.identity for lane in earlier.lanes if lane.status in failing
        }
        now_failing = [lane for lane in provider.lanes if lane.status in failing]
        if any(lane.identity not in failed_lanes for lane in now_failing):
            return True
        # A source with a failed lane is not asked for a record its search
        # let go (ADR-0111, `record_lookup_permitted`), so a record it matched
        # in `prior`, or carried into `report`, and no longer matches beside a
        # failing lane was never checked. Matching is ADR-0111's own
        # (`admitted_source_records`), not a candidate still being listed: an
        # edition can stay listed while its book is no longer admitted.
        name = provider.provider
        if now_failing and (
            records(matched_before, name) | records(report.carried_records, name)
        ) - records(matched_now, name):
            return True
    return False


_FAILURE_CODES = frozenset(
    (
        "provider",
        "configuration",
        "authentication",
        "stale",
        "transient",
        "projection",
        "failed",
        "currentness",
        "persistence",
        "unsupported_media",
        "unreadable_media",
        "parser_refused",
        "multi_file_budget_exceeded",
        "multi_file_time_exceeded",
        "missing_required_input",
        "malformed_retained_data",
        "internal_failure",
        "item_no_media",
        "item_unreadable",
        "item_oversized",
        "unknown",
    )
)
# How discovery records an item it names but cannot prepare: a failed or stale
# work at extraction with its state, failure code and root, keyed by why the
# service could not give the item usably (#2013) or by an audiobook with more
# files than this build composes (#2430).
_UNREAD_WORK: dict[str | None, tuple[str, str, str | None]] = {
    "no_media": ("failed", "item_no_media", None),
    "unreadable": ("failed", "item_unreadable", None),
    "oversized": ("failed", "item_oversized", None),
    "changed": ("stale", "stale", None),
    "too_many_audio_files": ("failed", "multi_file_budget_exceeded", "file_count"),
}
# The one reason that retires a work's case in the discovery that finds it. The
# service itself listed several books' files under the item, so no second read
# can say otherwise, and a write on the case could reach the wrong book (#1344).
_WITHDRAWN_AT_ONCE = "several_ebook_files"
# The failure codes a track ordinal is evidence for: exactly the media
# terminals one file of a composed audiobook can end a whole item on. A root
# under any of them names the refusing file and nothing else, which is what
# makes "a file could not be read" actionable across a hundred of them.
_TRACK_ROOT_CODES = frozenset(
    (
        "unsupported_media",
        "unreadable_media",
        "parser_refused",
        "multi_file_budget_exceeded",
        "multi_file_time_exceeded",
    )
)
# The value-free track grammar the CHECK in `schema.py` admits beside it: an
# ordinal, never a name, so nothing about the media itself is persisted here.
_TRACK_ROOT = re.compile(r"track_([1-9]\d{0,2})")
# The causes a media terminal's own code is too broad to say (#1343), which the
# same CHECK admits: an audiobook of too many files, and an EPUB under DRM.
_CAUSE_ROOTS = frozenset(
    (
        ("multi_file_budget_exceeded", "file_count"),
        ("unsupported_media", "encrypted"),
    )
)


def _admits_media_root(code: str, value: object) -> bool:
    """Say whether one refusing track's ordinal, or a named cause, belongs on
    this failure.

    The ordinal is admitted only for a track the composition bound could have
    produced, so a value past `MAX_AUDIO_TRACKS` is a defect in the caller
    rather than evidence and is dropped instead of persisted.
    """
    if type(value) is not str:
        return False
    if (code, value) in _CAUSE_ROOTS:
        return True
    if code not in _TRACK_ROOT_CODES:
        return False
    matched = _TRACK_ROOT.fullmatch(value)
    return matched is not None and int(matched.group(1)) <= MAX_AUDIO_TRACKS


def preparation_work_id(connection_name: str, library: str, item_id: str) -> str:
    """The one review-preparation work id of a configured library item."""
    material = f"review-preparation-work-v1\0{connection_name}\0{library}\0{item_id}"
    return "review_work_" + hashlib.sha256(material.encode("utf-8")).hexdigest()


def _unread_item_identity(connection_name: str, library: str, item_id: str) -> str:
    """The stand-in file identity of an item discovery names but cannot prepare:
    one it could not read (#2013), or an audiobook of too many files (#2430).

    The work row needs one, and this one is domain-separated, so it matches
    no report and no file: any action on it is stale before it starts.
    """
    material = f"review-unread-item-v1\0{connection_name}\0{library}\0{item_id}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def mark_preparation_work_fresh(
    connection: sqlite3.Connection, connection_name: str, library: str, item_id: str
) -> None:
    """Make an item's next discovery prepare it afresh rather than carry it forward.

    A verified cover write can leave every catalogue fact the same, because
    Audiobookshelf writes an uploaded cover to the same path; without this the
    next scan carries forward the report from before the write (#1363, Q17).
    Runs inside the transaction that verifies the write, whatever the work's
    state: a run already under way observed the cover before the write, so the
    request outlives it and is cleared only when an extraction is claimed.
    """
    connection.execute(
        "UPDATE review_preparation_work SET refresh_requested=1 WHERE work_id=?",
        (preparation_work_id(connection_name, library, item_id),),
    )


def make_failed_preparation_work_due(
    connection: sqlite3.Connection,
    connection_name: str,
    library: str,
    item_id: str | None = None,
) -> None:
    """Make the next discovery try failed works of a library (#2198).

    The owner's Scan now and Retry run this for every work of the library,
    in the transaction that requests the scan, so a failed work waits for no
    backoff and a refused key or setting is tried again; a failed reviewer
    answer is asked again beside it (`make_failed_cover_answers_due`). A Resume runs it for
    its own book's work, which skips a refused key or setting: only Scan now,
    Retry or a changed producer tries that again (ADR-0031, #2198). A scan
    already past its last rediscovery leaves the marks for the next one.
    """
    connection.execute(
        "UPDATE review_preparation_work SET failed_retry_at=0 "
        "WHERE connection_name=? AND library_name=? AND state='failed' "
        "AND (? IS NULL OR (item_id=? AND failed_retry_at IS NOT NULL))",
        (connection_name, library, item_id, item_id),
    )


# #2198, ADR-0031: SET terms that count a work's failure and say when the
# next discovery tries it again: 1, 2, 4, 8 and 16 hours after it failed, then
# every 24 hours. They read the row's failure_code and updated_at, so they run
# after the statement that wrote both. A refused key or setting (ADR-0032)
# waits for a changed input or the owner's Scan now or Retry. SQLite reads the
# old count on the right of both terms.
FAILURE_BACKOFF = (
    "failed_retry_at=CASE WHEN failure_code IN ('authentication','configuration') "
    "THEN NULL ELSE updated_at+MIN(3600<<failure_count,86400) END,"
    "failure_count=MIN(failure_count+1,5)"
)


class SQLiteReviewPreparationRepository(ConnectionScoped):
    """Claim, advance, complete and fail the work of one review scan."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        binding: _LinuxDatabaseBinding | None = None,
        *,
        has_open_resume_for_scan: Callable[[str], bool],
        fail_open_resumes_for_scan: Callable[[str, int, frozenset[str] | None], int],
        require_staged_shadow_projection_current: Callable[[str, PipelineAction], None],
        refresh_metadata_policy_transition: Callable[[str, int], None],
        enqueue_provider_recovery_outbox: Callable[
            [str, str, str, tuple[str | None, str, str | None, int | None, str], int],
            None,
        ],
        supersede_displaced_waiting_effects: Callable[
            [str, str, str, str | None, int], int
        ],
        current_resolved_metadata_policy: Callable[
            [str], ResolvedMetadataPolicy | None
        ],
        check_published_cover: Callable[[str, int], None],
        documents: ActivityDocuments | None = None,
    ) -> None:
        super().__init__(connection, binding)
        # The composing repository's store, for the folded genre list (#1347).
        self._documents = documents
        self._has_open_resume_for_scan = has_open_resume_for_scan
        self._fail_open_resumes_for_scan = fail_open_resumes_for_scan
        self._require_staged_shadow_projection_current = (
            require_staged_shadow_projection_current
        )
        self._refresh_metadata_policy_transition = refresh_metadata_policy_transition
        self._enqueue_provider_recovery_outbox = enqueue_provider_recovery_outbox
        self._supersede_displaced_waiting_effects = supersede_displaced_waiting_effects
        self._current_resolved_metadata_policy = current_resolved_metadata_policy
        self._check_published_cover = check_published_cover
        self._review_pipeline_claim: PipelineAction | None = None
        # Set with the claim an extraction prepares, and known only once that
        # publication has committed (#2349).
        self._extraction_ending = False
        self._extraction_ended = False
        self._claim_owner: Callable[[PipelineAction | None], None] | None = None
        self._pending_claim: tuple[PipelineAction | None] | None = None
        self._publication_guard: Callable[[], AbstractContextManager[bool]] | None = (
            None
        )
        self._publication_admitted = False
        self._output_lease: LocalOperationLease | None = None

    def bind_review_pipeline_owner(
        self,
        owner: Callable[[PipelineAction | None], None] | None,
        publication_guard: Callable[[], AbstractContextManager[bool]] | None = None,
    ) -> None:
        """Bind one executing lane, never a subscriber or a durable authority."""
        self._claim_owner = owner
        self._publication_guard = publication_guard
        self._pending_claim = None

    @contextmanager
    def publication_claim_guard(self) -> Iterator[bool]:
        """Scope successor admission to the report's writer transaction only."""
        if self._publication_guard is None:
            yield False
            return
        try:
            with self._publication_guard() as admitted:
                self._publication_admitted = admitted
                yield admitted
        finally:
            self._publication_admitted = False
            self._pending_claim = None
            self._extraction_ending = False

    def commit_review_pipeline_claim(self) -> None:
        """Transfer the prepared receipt before post-commit reads or releases."""
        pending = self._pending_claim
        self._pending_claim = None
        self._extraction_ended = self._extraction_ending
        self._extraction_ending = False
        if pending is not None and self._claim_owner is not None:
            self._claim_owner(pending[0])

    def release_review_pipeline_claim(self) -> None:
        """A committed connection hold returns the exact claim to its queue."""
        self._pending_claim = None
        if self._claim_owner is not None:
            self._claim_owner(None)

    @local_operation
    def claim_review_pipeline_action(self, claimed_at: int) -> PipelineAction | None:
        transaction = self._transaction("claim_review_pipeline_action")
        try:
            transaction.begin()
            active = self._connection.execute(
                "SELECT (SELECT COUNT(*) FROM review_preparation_scans WHERE state='discovering')+"
                "(SELECT COUNT(*) FROM review_preparation_work WHERE state='running')"
            ).fetchone()[0]
            if active >= 2:
                transaction.commit()
                return None
            control = self._connection.execute(
                "SELECT claim_sequence,last_library,circuit_open_until "
                "FROM review_preparation_control WHERE singleton=1"
            ).fetchone()
            if control is None:
                raise MetadataReportError("review preparation control is unavailable")
            if control[1] is not None and (
                type(control[1]) is not str
                or re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", control[1]) is None
            ):
                raise MetadataReportError("review preparation control is invalid")
            # Promote due work before the eligible library/ordinal claim. The
            # due index bounds this transition even when a cohort begins with
            # many delayed rows. Each promoted work's Preparation row follows
            # it, not only the one claimed: an open run's row that says
            # delayed over queued work makes a store the next start refuses.
            for (promoted,) in self._connection.execute(
                "UPDATE review_preparation_work SET state='queued',updated_at=? "
                "WHERE state='delayed' AND retry_not_before<=? RETURNING work_id",
                (claimed_at, claimed_at),
            ).fetchall():
                refresh_preparation_work(self._connection, promoted, claimed_at)
            # Before any scan settles below, in this transaction (#2023).
            recover_stranded_preparation_work(self._connection, claimed_at)
            scan = self._connection.execute(
                "SELECT scan_id,connection_name,library_name,library_id,producer_fingerprint "
                "FROM review_preparation_scans WHERE state='queued' "
                "AND NOT EXISTS(SELECT 1 FROM review_preparation_connection_conditions c "
                "WHERE c.connection_name=review_preparation_scans.connection_name "
                "AND c.state IN ('paused','checking')) "
                "ORDER BY requested_at,scan_id LIMIT 1"
            ).fetchone()
            if scan is not None:
                self._connection.execute(
                    "UPDATE review_preparation_scans SET state='discovering',"
                    "updated_at=MAX(?,updated_at) "
                    "WHERE scan_id=? AND state='queued'",
                    (claimed_at, scan[0]),
                )
                refresh_preparation_run_state(self._connection, claimed_at)
                action = PipelineAction(
                    scan[0],
                    scan[0],
                    "discovery",
                    1,
                    scan[1],
                    scan[2],
                    scan[3],
                    scan[4],
                )
                self._pending_claim = (action,)
                transaction.commit(after_commit=self.commit_review_pipeline_claim)
                return action
            library = self._connection.execute(
                "SELECT library_name FROM review_preparation_work WHERE state='queued' "
                "AND NOT EXISTS(SELECT 1 FROM review_preparation_connection_conditions c "
                "WHERE c.connection_name=review_preparation_work.connection_name "
                "AND c.state IN ('paused','checking')) "
                "AND EXISTS(SELECT 1 FROM review_preparation_scans s "
                "WHERE s.scan_id=review_preparation_work.scan_id "
                "AND s.state='processing') "
                "GROUP BY library_name "
                "ORDER BY CASE WHEN library_name>? THEN 0 ELSE 1 END,library_name "
                "LIMIT 1",
                (control[1] or "",),
            ).fetchone()
            # `ordinal` is the persisted discovery order for this cohort. A
            # stage transition deliberately changes `updated_at`, so using it
            # here makes an early work fall behind work still waiting at the
            # preceding stage and turns first-ready latency into a full-stage
            # drain. Ineligible rows are excluded above; every eligible
            # successor therefore keeps its cohort position across stages.
            ordering = "ordinal"
            work = (
                None
                if library is None
                else self._connection.execute(
                    "SELECT work_id,scan_id,stage,attempt,connection_name,library_name,library_id,"
                    "producer_fingerprint,catalogue_generation,catalogue_fingerprint,"
                    "item_id,file_identity,source_revision,"
                    "report_id,proposal_set_id,review_case_id,source_fingerprint,"
                    "(SELECT checkpoint FROM current_review_case_lineages lineage "
                    "WHERE lineage.connection_name=review_preparation_work.connection_name "
                    "AND lineage.library_name=review_preparation_work.library_name "
                    "AND lineage.item_id=review_preparation_work.item_id "
                    "AND lineage.proposal_set_id=review_preparation_work.proposal_set_id "
                    "AND lineage.report_id=review_preparation_work.report_id "
                    "AND lineage.review_case_id=review_preparation_work.review_case_id) "
                    ",(SELECT generation FROM metadata_policy_state WHERE singleton=1),recovery_attempt,"
                    # Only a mark that has fired makes the claim a scheduled
                    # search, which asks live (ADR-0102).
                    "stage='extraction' AND research_not_before IS NOT NULL "
                    "AND research_not_before<=?,research_not_before,"
                    "stage='extraction' AND refresh_requested=1 "
                    "FROM review_preparation_work WHERE state='queued' AND library_name=? "
                    "AND NOT EXISTS(SELECT 1 FROM review_preparation_connection_conditions c "
                    "WHERE c.connection_name=review_preparation_work.connection_name "
                    "AND c.state IN ('paused','checking')) "
                    "AND EXISTS(SELECT 1 FROM review_preparation_scans s "
                    "WHERE s.scan_id=review_preparation_work.scan_id "
                    "AND s.state='processing') "
                    f"ORDER BY {ordering} LIMIT 1",
                    (claimed_at, library[0]),
                ).fetchone()
            )
            if work is not None:
                attempt = work[3] + 1
                updated = self._connection.execute(
                    "UPDATE review_preparation_work SET state='running',attempt=?,updated_at=?,"
                    "refresh_requested=CASE WHEN stage='extraction' THEN 0 "
                    "ELSE refresh_requested END "
                    "WHERE work_id=? AND state='queued'",
                    (attempt, claimed_at, work[0]),
                ).rowcount
                if updated != 1:
                    raise MetadataReportError("review preparation claim changed")
                self._connection.execute(
                    "UPDATE review_preparation_control SET claim_sequence=claim_sequence+1,"
                    "last_library=?,updated_at=? WHERE singleton=1",
                    (work[5], claimed_at),
                )
                refresh_preparation_work(self._connection, work[0], claimed_at)
                action = PipelineAction(
                    work[0],
                    work[1],
                    work[2],
                    attempt,
                    work[4],
                    work[5],
                    work[6],
                    work[7],
                    work[8],
                    work[9],
                    work[10],
                    work[11],
                    work[12],
                    work[13],
                    work[14],
                    work[15],
                    work[16],
                    work[17],
                    work[18],
                    recovery_attempt=work[19],
                    research=work[20] == 1,
                    research_slot=work[20] == 1
                    and _slot_passed(work[0], work[21], claimed_at),
                    refreshed=work[22] == 1,
                )
                self._pending_claim = (action,)
                transaction.commit(after_commit=self.commit_review_pipeline_claim)
                return action
            self._settle_finished_scans(claimed_at)
            refresh_preparation_run_state(self._connection, claimed_at)
            transaction.commit()
            return None
        except BaseException as error:
            transaction.rollback()
            if not isinstance(error, Exception):
                interruption = error
            elif isinstance(error, MetadataReportError):
                raise
            elif isinstance(error, sqlite3.Error):
                # Only plain SQLITE_BUSY after a proven release of the scope and
                # its connection means nothing was claimed (#1216). Every other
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
                    raise ReviewPipelineClaimContention() from error
                raise MetadataReportError("review preparation claim failed") from error
            else:
                raise
        raise interruption from None

    def _settle_finished_scans(self, claimed_at: int) -> None:
        """Settle every processing scan with nothing left in flight.

        Runs inside `claim_review_pipeline_action`'s transaction once it found
        no work to claim: each such scan is queued again, completes, or
        completes with failures. A failed work does not stop its scan: it
        stays listed as could not finish, the scan completes and its library
        keeps its schedule, and only that book's open Resume fails (#2198,
        ADR-0031). Only works still changing after the run's three
        rediscoveries end it with failures. Description requests whose case
        has since been replaced are then removed, since no reader looks them
        up again.
        """
        scans = self._connection.execute(
            "SELECT scan_id,rescan_requested,refresh_count "
            "FROM review_preparation_scans WHERE state='processing' AND NOT EXISTS("
            "SELECT 1 FROM review_preparation_work w "
            "WHERE w.scan_id=review_preparation_scans.scan_id "
            "AND w.state IN ('queued','delayed','running'))"
        ).fetchall()
        for scan_id, rescan_requested, refresh_count in scans:
            pending_manual_return = self._has_open_resume_for_scan(scan_id)
            stale = self._connection.execute(
                "SELECT COUNT(*) FROM review_preparation_work "
                "WHERE scan_id=? AND state='stale'",
                (scan_id,),
            ).fetchone()[0]
            if rescan_requested and pending_manual_return:
                if stale:
                    self._connection.execute(
                        "DELETE FROM review_preparation_absences WHERE scan_id=?",
                        (scan_id,),
                    )
                self._connection.execute(
                    "UPDATE review_preparation_scans SET state='queued',"
                    "catalogue_generation=NULL,catalogue_fingerprint=NULL,total=0,"
                    "qualification_epoch=NULL,refresh_count=0,rescan_requested=0,"
                    "updated_at=MAX(?,updated_at) "
                    "WHERE scan_id=?",
                    (claimed_at, scan_id),
                )
            elif rescan_requested and refresh_count < 3:
                # A run rediscovers its library at most three times, however
                # often a scan is asked for while it runs (#2062).
                self._connection.execute(
                    "UPDATE review_preparation_scans SET state='queued',"
                    "catalogue_generation=NULL,catalogue_fingerprint=NULL,total=0,"
                    "qualification_epoch=NULL,rescan_requested=0,"
                    "updated_at=MAX(?,updated_at) WHERE scan_id=?",
                    (claimed_at, scan_id),
                )
            else:
                state = "completed_with_failures" if stale else "completed"
                # A scan request still set here is past the run's three
                # rediscoveries, and its confirmation discovery will not run,
                # so the run's staged absences retire nothing; the next run
                # confirms them again (ADR-0031).
                if stale or rescan_requested:
                    self._connection.execute(
                        "DELETE FROM review_preparation_absences WHERE scan_id=?",
                        (scan_id,),
                    )
                else:
                    self._commit_review_absences(scan_id, claimed_at)
                self._connection.execute(
                    "UPDATE review_preparation_scans SET state=?,rescan_requested=0,"
                    "updated_at=MAX(?,updated_at) WHERE scan_id=?",
                    (state, claimed_at, scan_id),
                )
                # A completed scan fails only the Resume of a book whose own
                # work failed on it (#2198, ADR-0108).
                self._fail_open_resumes_for_scan(
                    scan_id,
                    claimed_at,
                    None
                    if stale
                    else frozenset(
                        row[0]
                        for row in self._connection.execute(
                            "SELECT item_id FROM review_preparation_work "
                            "WHERE scan_id=? AND state='failed'",
                            (scan_id,),
                        )
                    ),
                )
        if scans:
            # A request still kept for a running projection names its work.
            self._connection.execute(
                "DELETE FROM description_preparation_pending WHERE NOT EXISTS("
                "SELECT 1 FROM current_review_case_lineages c "
                "WHERE c.review_case_id=description_preparation_pending.review_case_id) "
                "AND NOT EXISTS(SELECT 1 FROM review_preparation_work w "
                "WHERE w.review_case_id=description_preparation_pending.review_case_id)"
            )

    @local_operation
    def claim_review_pipeline_work(
        self, work_id: str, claimed_at: int
    ) -> PipelineAction | None:
        """Claim one named queued successor without bypassing stage handling."""
        if type(work_id) is not str or type(claimed_at) is not int or claimed_at < 0:
            raise MetadataReportError("review preparation state is invalid")
        transaction = self._transaction("claim_review_pipeline_work")
        try:
            transaction.begin()
            self._connection.execute(
                "UPDATE review_preparation_work SET state='queued',updated_at=? "
                "WHERE work_id=? AND state='delayed' AND retry_not_before<=?",
                (claimed_at, work_id, claimed_at),
            )
            work = self._connection.execute(
                "SELECT work_id,scan_id,stage,attempt,connection_name,library_name,library_id,"
                "producer_fingerprint,catalogue_generation,catalogue_fingerprint,item_id,"
                "file_identity,source_revision,report_id,proposal_set_id,review_case_id,"
                "source_fingerprint,(SELECT checkpoint FROM current_review_case_lineages lineage "
                "WHERE lineage.connection_name=review_preparation_work.connection_name "
                "AND lineage.library_name=review_preparation_work.library_name "
                "AND lineage.item_id=review_preparation_work.item_id "
                "AND lineage.proposal_set_id=review_preparation_work.proposal_set_id "
                "AND lineage.report_id=review_preparation_work.report_id "
                "AND lineage.review_case_id=review_preparation_work.review_case_id),"
                "(SELECT generation FROM metadata_policy_state WHERE singleton=1),recovery_attempt,"
                "stage='extraction' AND research_not_before IS NOT NULL "
                "AND research_not_before<=?,research_not_before,"
                "stage='extraction' AND refresh_requested=1 "
                "FROM review_preparation_work WHERE work_id=? AND state='queued' "
                "AND EXISTS(SELECT 1 FROM review_preparation_scans s "
                "WHERE s.scan_id=review_preparation_work.scan_id AND s.state='processing')",
                (claimed_at, work_id),
            ).fetchone()
            if work is None:
                transaction.commit()
                return None
            attempt = work[3] + 1
            if (
                self._connection.execute(
                    "UPDATE review_preparation_work SET state='running',attempt=?,updated_at=?,"
                    "refresh_requested=CASE WHEN stage='extraction' THEN 0 "
                    "ELSE refresh_requested END "
                    "WHERE work_id=? AND state='queued'",
                    (attempt, claimed_at, work_id),
                ).rowcount
                != 1
            ):
                raise MetadataReportError("review preparation claim changed")
            refresh_preparation_work(self._connection, work_id, claimed_at)
            action = PipelineAction(
                work[0],
                work[1],
                work[2],
                attempt,
                work[4],
                work[5],
                work[6],
                work[7],
                work[8],
                work[9],
                work[10],
                work[11],
                work[12],
                work[13],
                work[14],
                work[15],
                work[16],
                work[17],
                work[18],
                recovery_attempt=work[19],
                research=work[20] == 1,
                research_slot=work[20] == 1
                and _slot_passed(work[0], work[21], claimed_at),
                refreshed=work[22] == 1,
            )
            self._pending_claim = (action,)
            transaction.commit(after_commit=self.commit_review_pipeline_claim)
            return action
        except BaseException as error:
            transaction.rollback()
            if not isinstance(error, Exception):
                interruption = error
            elif isinstance(error, MetadataReportError):
                raise
            elif isinstance(error, sqlite3.Error):
                raise MetadataReportError("review preparation claim failed") from error
            else:
                raise
        raise interruption from None

    @local_operation
    def stage_provider_retry_successor(
        self, source_report_id: str, report: MetadataReport, staged_at: int
    ) -> str:
        """Attach a retry report to its existing work before publication commits."""
        if (
            not self._connection.in_transaction
            or type(source_report_id) is not str
            or not source_report_id
            or type(report) is not MetadataReport
            or type(staged_at) is not int
            or staged_at < 0
        ):
            raise MetadataReportError("provider retry staging is invalid")
        row = self._connection.execute(
            "SELECT work_id FROM review_preparation_work WHERE connection_name=? "
            "AND library_name=? AND item_id=? AND file_identity=? "
            "AND report_id=? AND state IN ('complete','failed','stale')",
            (
                report.target.connection,
                report.target.library,
                report.target.item,
                report.file.identity,
                source_report_id,
            ),
        ).fetchone()
        if row is None:
            # Another lane took the work back to prepare, so this answer no
            # longer has settled work to attach to, even while the current
            # report has not changed yet (#2316).
            raise CurrentnessError("provider retry staging is stale")
        if (
            self._connection.execute(
                "UPDATE review_preparation_work SET stage='provider',state='queued',attempt=0,"
                "recovery_attempt=0,retry_not_before=0,report_id=?,proposal_set_id=NULL,"
                "review_case_id=NULL,recovery_source_report_id=?,failure_code=NULL,failure_root=NULL,"
                "outcome=NULL,research_not_before=?,updated_at=? "
                "WHERE work_id=? AND state IN ('complete','failed','stale')",
                (
                    report.report_id,
                    source_report_id,
                    # A successor is a fresh search, so its own answer sets
                    # when the item is searched again (#1451, ADR-0102).
                    _research_mark(row[0], staged_at, recording_unmatched(report)),
                    staged_at,
                    row[0],
                ),
            ).rowcount
            != 1
        ):
            raise CurrentnessError("provider retry staging changed")
        _join_latest_scan(self._connection, (row[0],))
        _reopen_latest_scan(self._connection, row[0], staged_at)
        follow_requeued_works(self._connection, (row[0],), staged_at)
        return cast(str, row[0])

    def mark_owner_link_work_fresh(self, report: MetadataReport) -> None:
        """Prepare a successor's work afresh once its owner link admits (#1477).

        Runs inside the successor's publication transaction, beside its
        staging: the next scan prepares the work rather than carry the
        successor forward, so the link's anchor reaches every other source.
        """
        if not self._connection.in_transaction or type(report) is not MetadataReport:
            raise MetadataReportError("provider retry staging is invalid")
        mark_preparation_work_fresh(
            self._connection,
            report.target.connection,
            report.target.library,
            report.target.item,
        )

    @local_operation
    def provider_retry_work_id(self, report_id: str) -> str:
        try:
            row = self._connection.execute(
                "SELECT work_id FROM review_preparation_work WHERE report_id=? "
                "AND stage IN ('provider','proposal','admission','projection','complete')",
                (report_id,),
            ).fetchone()
        except sqlite3.Error as error:
            raise MetadataReportError(
                "provider retry staging is unavailable"
            ) from error
        if row is None:
            raise MetadataReportError("provider retry staging is stale")
        return cast(str, row[0])

    @local_operation
    def provider_retry_awaits_discovery(self, work_id: str) -> bool:
        """Whether queued work waits on its scan's discovery to be claimable."""
        return self._queued_retry_waits(
            work_id,
            "JOIN review_preparation_scans s ON s.scan_id=w.scan_id "
            "AND s.state IN ('queued','discovering')",
        )

    @local_operation
    def provider_retry_awaits_target(self, work_id: str) -> bool:
        """Whether queued work waits on its paused target connection (#2336)."""
        return self._queued_retry_waits(
            work_id,
            "JOIN review_preparation_connection_conditions c "
            "ON c.connection_name=w.connection_name "
            "AND c.state IN ('paused','checking')",
        )

    def _queued_retry_waits(self, work_id: str, waits_on: str) -> bool:
        """Whether `waits_on`, one of the joins above, finds the queued work."""
        try:
            row = self._connection.execute(
                f"SELECT 1 FROM review_preparation_work w {waits_on} "
                "WHERE w.work_id=? AND w.state='queued'",
                (work_id,),
            ).fetchone()
        except sqlite3.Error as error:
            raise MetadataReportError(
                "provider retry staging is unavailable"
            ) from error
        return row is not None

    @local_operation
    def provider_retry_complete(self, report_id: str) -> bool:
        try:
            row = self._connection.execute(
                "SELECT 1 FROM review_preparation_work w WHERE w.report_id=? "
                "AND w.stage='complete' AND w.state='complete' AND EXISTS("
                "SELECT 1 FROM current_review_packages p WHERE p.connection_name=w.connection_name "
                "AND p.library_name=w.library_name AND p.item_id=w.item_id AND p.report_id=w.report_id)",
                (report_id,),
            ).fetchone()
        except sqlite3.Error as error:
            raise MetadataReportError(
                "provider retry staging is unavailable"
            ) from error
        return row is not None

    @local_operation
    def completed_provider_retry_successor(self, source_report_id: str) -> str | None:
        """Return only the exact staged successor that completed package cutover."""
        if type(source_report_id) is not str or not source_report_id:
            raise MetadataReportError("provider retry staging is invalid")
        try:
            rows = self._connection.execute(
                "SELECT w.report_id FROM review_preparation_work w "
                "JOIN current_review_packages p ON p.connection_name=w.connection_name "
                "AND p.library_name=w.library_name AND p.item_id=w.item_id "
                "AND p.report_id=w.report_id WHERE w.recovery_source_report_id=? "
                "AND w.stage='complete' AND w.state='complete' LIMIT 2",
                (source_report_id,),
            ).fetchall()
        except sqlite3.Error as error:
            raise MetadataReportError(
                "provider retry staging is unavailable"
            ) from error
        if len(rows) > 1:
            raise MetadataReportError("provider retry staging conflicts")
        return None if not rows else rows[0][0]

    @local_operation
    def complete_review_discovery(
        self,
        action: PipelineAction,
        generation: int,
        fingerprint: str,
        entries: tuple[CatalogueEntry, ...],
        completed_at: int,
        *,
        cover_policy_reference: str | None = None,
        cover_replay_reference: str | None = None,
        cover_ready_reviewer: tuple[int, str] | None = None,
    ) -> None:
        if action.stage != "discovery":
            raise MetadataReportError("review preparation state is invalid")
        selected = tuple(
            entry
            for entry in entries
            if entry.connection == action.connection
            and entry.library == action.library
            and entry.library_id == action.library_id
        )
        eligible = tuple(
            entry
            for entry in selected
            if entry.eligible and entry.file_identity is not None
        )
        unread = tuple(
            sorted(
                (
                    entry
                    for entry in selected
                    if (entry.unread or entry.excluded) in _UNREAD_WORK
                ),
                key=lambda value: value.item_id,
            )
        )
        present_items = {entry.item_id for entry in selected}
        eligible_items = {entry.item_id for entry in eligible}
        # An item the service listed but could not give is present: it is
        # neither absent nor ineligible, so its case is never retired (#2013).
        # Nor is an audiobook that has too many files to prepare (#2430).
        kept_items = eligible_items | {entry.item_id for entry in unread}
        transaction = self._transaction("complete_review_discovery")
        try:
            transaction.begin()
            self._pending_claim = (None,)
            current = self._connection.execute(
                "SELECT state FROM review_preparation_scans WHERE scan_id=?",
                (action.scan_id,),
            ).fetchone()
            if current != ("discovering",):
                raise MetadataReportError("review preparation state changed")
            for entry in selected:
                if entry.excluded != _WITHDRAWN_AT_ONCE:
                    continue
                # A case that activating an unchanged policy took away would
                # return as itself, with its answers current and their writes
                # closed below, so it is retired here too (#1568).
                lineage = self._connection.execute(
                    "SELECT * FROM (SELECT lineage.proposal_set_id,"
                    "lineage.report_id,COALESCE(lineage.review_case_id,"
                    "CASE last.actor WHEN 'policy-activation-v1' "
                    "THEN last.from_review_case_id END) AS case_id,"
                    "lineage.checkpoint FROM current_review_case_lineages lineage "
                    "JOIN review_case_transitions last USING(transition_id) "
                    "WHERE lineage.connection_name=? AND lineage.library_name=? "
                    "AND lineage.item_id=?) WHERE case_id IS NOT NULL",
                    (action.connection, action.library, entry.item_id),
                ).fetchone()
                self._retire_work(
                    action.connection,
                    action.library,
                    entry.item_id,
                    lineage,
                    "retired",
                    "ineligible",
                    completed_at,
                )
            previous_retirements = self._connection.execute(
                "SELECT item_id,proposal_set_id,report_id,review_case_id,checkpoint,kind,reason "
                "FROM review_preparation_absences WHERE scan_id=? ORDER BY item_id",
                (action.scan_id,),
            ).fetchall()
            pointers = self._connection.execute(
                "SELECT item_id,proposal_set_id,report_id,review_case_id,checkpoint "
                "FROM current_review_case_lineages "
                "WHERE connection_name=? AND library_name=? AND review_case_id IS NOT NULL",
                (action.connection, action.library),
            ).fetchall()
            self._connection.execute(
                "DELETE FROM review_preparation_absences WHERE scan_id=?",
                (action.scan_id,),
            )
            for item_id, proposal_id, report_id, case_id, checkpoint in pointers:
                if item_id in kept_items:
                    continue
                kind = "tombstoned" if item_id not in present_items else "retired"
                reason = "absent" if kind == "tombstoned" else "ineligible"
                self._connection.execute(
                    "INSERT INTO review_preparation_absences("
                    "scan_id,item_id,proposal_set_id,report_id,review_case_id,checkpoint,kind,reason"
                    ") VALUES(?,?,?,?,?,?,?,?)",
                    (
                        action.scan_id,
                        item_id,
                        proposal_id,
                        report_id,
                        case_id,
                        checkpoint,
                        kind,
                        reason,
                    ),
                )
            staged_retirements = self._connection.execute(
                "SELECT item_id,proposal_set_id,report_id,review_case_id,checkpoint,kind,reason "
                "FROM review_preparation_absences WHERE scan_id=? ORDER BY item_id",
                (action.scan_id,),
            ).fetchall()
            confirmation_required = (
                bool(staged_retirements) and not previous_retirements
            )
            if previous_retirements:
                confirmed = set(previous_retirements).intersection(staged_retirements)
                for candidate in staged_retirements:
                    if candidate not in confirmed:
                        self._connection.execute(
                            "DELETE FROM review_preparation_absences "
                            "WHERE scan_id=? AND item_id=?",
                            (action.scan_id, candidate[0]),
                        )
            check = paused_service_check(
                self._connection,
                cover_ready_reviewer,
                completed_at,
                ((action.connection, action.library),),
            )
            missed = self._last_policy_save_missed(action.library)
            for ordinal, entry in enumerate(
                sorted(eligible, key=lambda value: value.item_id)
            ):
                self._reconcile_discovered_work(
                    action,
                    generation,
                    fingerprint,
                    ordinal,
                    entry,
                    completed_at,
                    (
                        cover_policy_reference,
                        cover_replay_reference,
                        cover_ready_reviewer,
                        check,
                    ),
                    missed,
                )
            # This scan takes over every work of its library (#2023): each
            # one is now on it or goes.
            for work_id, item_id in self._connection.execute(
                "SELECT work_id,item_id FROM review_preparation_work "
                "WHERE connection_name=? AND library_name=?",
                (action.connection, action.library),
            ).fetchall():
                if item_id not in kept_items:
                    self._release_transition_items(work_id, completed_at)
                    self._connection.execute(
                        "DELETE FROM review_preparation_work WHERE work_id=?",
                        (work_id,),
                    )
            self._connection.execute(
                "UPDATE review_preparation_scans SET state='processing',"
                "catalogue_generation=?,catalogue_fingerprint=?,total=?,"
                "refresh_count=refresh_count+1,rescan_requested="
                "CASE WHEN ? THEN 1 ELSE rescan_requested END,"
                "updated_at=MAX(?,updated_at) "
                "WHERE scan_id=?",
                (
                    generation,
                    fingerprint,
                    len(eligible) + len(unread),
                    confirmation_required,
                    completed_at,
                    action.scan_id,
                ),
            )
            self._record_unread_items(
                action, generation, fingerprint, len(eligible), unread, completed_at
            )
            release_moved_preparation_work(self._connection)
            record_preparation_names(
                self._connection, action.scan_id, selected, completed_at
            )
            refresh_preparation_presentation(self._connection, completed_at)
            # A save skips the works of a library that is not configured; its
            # next scan finds what the level has changed since (#2927).
            _propose_unfilled_again(
                self._connection,
                completed_at,
                libraries=((action.connection, action.library),),
            )
            transaction.commit(after_commit=self.commit_review_pipeline_claim)
            return
        except BaseException as error:
            transaction.rollback()
            if not isinstance(error, Exception):
                interruption = error
            elif isinstance(error, MetadataReportError):
                raise
            elif isinstance(
                error, (sqlite3.Error, ReviewCaseValueError, ProposalValueError)
            ):
                if released_plain_busy(error, transaction):
                    raise ReviewPipelineSettlementContention() from error
                raise MetadataReportError(
                    "review preparation discovery failed"
                ) from error
            else:
                raise
        raise interruption from None

    def _record_unread_items(
        self,
        action: PipelineAction,
        generation: int,
        fingerprint: str,
        first_ordinal: int,
        unread: tuple[CatalogueEntry, ...],
        completed_at: int,
    ) -> None:
        """Enrol each item the service could not give (#2013), and each
        audiobook of too many files (#2430), as a work that could not finish,
        named and with its reason.

        A changed item is the existing stale outcome and asks for the bounded
        rediscovery; the others fail until the owner changes the item. Runs
        inside `complete_review_discovery`'s transaction, after its scan
        update has counted this discovery.
        """
        for ordinal, entry in enumerate(unread, first_ordinal):
            state, code, root = _UNREAD_WORK[entry.unread or entry.excluded]
            work_id = preparation_work_id(
                action.connection, action.library, entry.item_id
            )
            self._release_transition_items(work_id, completed_at)
            self._connection.execute(
                "INSERT INTO review_preparation_work("
                "work_id,scan_id,ordinal,connection_name,library_name,library_id,"
                "item_id,file_identity,source_revision,source_fingerprint,"
                "producer_fingerprint,catalogue_generation,catalogue_fingerprint,"
                "stage,state,failure_code,failure_root,updated_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'extraction',?,?,?,?) "
                "ON CONFLICT(work_id) DO UPDATE SET scan_id=excluded.scan_id,"
                "ordinal=excluded.ordinal,"
                "library_id=excluded.library_id,file_identity=excluded.file_identity,"
                "source_revision=excluded.source_revision,"
                "source_fingerprint=excluded.source_fingerprint,"
                "producer_fingerprint=excluded.producer_fingerprint,"
                "catalogue_generation=excluded.catalogue_generation,"
                "catalogue_fingerprint=excluded.catalogue_fingerprint,"
                "stage='extraction',state=excluded.state,attempt=0,"
                "recovery_attempt=0,retry_not_before=0,report_id=NULL,"
                "recovery_source_report_id=NULL,proposal_set_id=NULL,"
                "review_case_id=NULL,outcome=NULL,research_not_before=NULL,"
                "failure_code=excluded.failure_code,"
                "failure_root=excluded.failure_root,"
                "updated_at=excluded.updated_at",
                (
                    work_id,
                    action.scan_id,
                    ordinal,
                    action.connection,
                    action.library,
                    action.library_id,
                    entry.item_id,
                    _unread_item_identity(
                        action.connection, action.library, entry.item_id
                    ),
                    entry.updated_at,
                    entry.source_fingerprint,
                    action.producer_fingerprint,
                    generation,
                    fingerprint,
                    state,
                    code,
                    root,
                    completed_at,
                ),
            )
            if state == "stale":
                # Evaluated after this discovery counted itself, as a stale
                # work's own failure is; a pending confirmation is kept.
                self._connection.execute(
                    "UPDATE review_preparation_scans SET rescan_requested="
                    "CASE WHEN refresh_count<3 THEN 1 ELSE rescan_requested END "
                    "WHERE scan_id=?",
                    (action.scan_id,),
                )

    def _release_transition_items(self, work_id: str, released_at: int) -> None:
        """Let go of a work's policy-transition items before discovery deletes it.

        The items name the work they were checked by. A pending one can no
        longer complete, so it fails as one whose preparation work is
        unavailable, which lets its transition finish and offers the retry;
        a settled one keeps its outcome. Neither names the work any more, so
        the work can go (a retry finds a later work by its item).
        """
        transitions = [
            str(transition_id)
            for (transition_id,) in self._connection.execute(
                "SELECT transition_id FROM metadata_policy_transition_items "
                "WHERE work_id=? AND state='pending'",
                (work_id,),
            ).fetchall()
        ]
        self._connection.execute(
            "UPDATE metadata_policy_transition_items SET state='failed',"
            "failure_code='pipeline_unavailable',updated_at=? "
            "WHERE work_id=? AND state='pending'",
            (released_at, work_id),
        )
        self._connection.execute(
            "UPDATE metadata_policy_transition_items SET work_id=NULL WHERE work_id=?",
            (work_id,),
        )
        for transition_id in transitions:
            self._refresh_metadata_policy_transition(transition_id, released_at)

    def _last_policy_save_missed(self, library: str) -> int:
        """The last policy generation saved while a library was not configured.

        A save stores its resolution for every library configured then, so a
        library removed at the time has none for that generation. Neither has
        one added since, until its first book is proposed. Zero is none.
        """
        (missed,) = self._connection.execute(
            "SELECT COALESCE(MAX(header.generation),0) "
            "FROM metadata_policy_transitions header WHERE header.generation>1 "
            "AND NOT EXISTS (SELECT 1 FROM metadata_policy_resolutions resolution "
            "WHERE resolution.generation=header.generation "
            "AND resolution.library_name=?)",
            (library,),
        ).fetchone()
        return cast(int, missed)

    def _proposed_before(
        self, library: str, proposal_set_id: str, generation: int
    ) -> bool:
        """Whether a proposal is under a policy last active before ``generation``.

        The library followed no save that it was removed for, so nothing has
        prepared such a proposal's book under a policy since (#2942).
        """
        (last,) = self._connection.execute(
            "SELECT COALESCE(MAX(resolution.generation),0) "
            "FROM proposal_sets proposal JOIN metadata_policy_resolutions resolution "
            "ON resolution.library_name=? AND resolution.resolved_policy_id="
            "json_extract(proposal.document,'$.resolved_policy_id') "
            "WHERE proposal.proposal_set_id=?",
            (library, proposal_set_id),
        ).fetchone()
        return cast(int, last) < generation

    def _reconcile_discovered_work(
        self,
        action: PipelineAction,
        generation: int,
        fingerprint: str,
        ordinal: int,
        entry: CatalogueEntry,
        completed_at: int,
        cover_authority: tuple[
            str | None, str | None, tuple[int, str] | None, str | None
        ],
        missed_policy: int,
    ) -> None:
        """Carry one eligible item's work forward, or queue it afresh.

        A work whose file, source and producer are unchanged keeps the stage
        its report and lineage still support; anything else starts again at
        extraction. A complete case whose cover was compared under another
        cover policy (#1363), or is due to be compared again under the live
        replay reference and ready reviewer (#2289), goes back to projection,
        which compares it again. ``cover_authority`` is that policy
        reference, replay reference and ready reviewer's revision and
        service, and the paused cover service's check
        (`paused_service_check`). A work proposed before ``missed_policy``,
        the last policy saved while its library was not configured, is proposed
        again from its report.
        An unchanged failed work keeps its failure until it is due (#2198).
        Runs inside `complete_review_discovery`'s transaction.
        """
        assert entry.file_identity is not None
        work_id = preparation_work_id(action.connection, action.library, entry.item_id)
        existing = self._connection.execute(
            "SELECT file_identity,source_fingerprint,producer_fingerprint,"
            "stage,state,report_id,proposal_set_id,review_case_id,outcome,"
            "research_not_before,refresh_requested,failure_code,failure_root,"
            "failure_count,failed_retry_at "
            "FROM review_preparation_work WHERE work_id=?",
            (work_id,),
        ).fetchone()
        stage = "extraction"
        state = "queued"
        report_id = proposal_set_id = review_case_id = None
        failure_code = failure_root = outcome = None
        research_not_before = None
        failure_count, failed_retry_at = 0, 0
        # A requested refresh (#1363) starts again at extraction, as a changed
        # file would; the request stays until that extraction is claimed.
        if (
            existing is not None
            and existing[10] == 0
            and existing[:3]
            == (
                entry.file_identity,
                entry.source_fingerprint,
                action.producer_fingerprint,
            )
        ):
            stage, previous_state = existing[3], existing[4]
            report_id, proposal_set_id, review_case_id = existing[5:8]
            previous_outcome = existing[8]
            research_not_before = existing[9]
            failure_count, failed_retry_at = existing[13:15]
            report_current = True
            if report_id is not None:
                report_current = self._connection.execute(
                    "SELECT report_id FROM current_metadata_reports "
                    "WHERE connection_name=? AND library_name=? AND item_id=? "
                    "AND file_identity=?",
                    (
                        action.connection,
                        action.library,
                        entry.item_id,
                        entry.file_identity,
                    ),
                ).fetchone() == (report_id,)
            superseded = (
                missed_policy > 0
                and proposal_set_id is not None
                and self._proposed_before(
                    action.library, proposal_set_id, missed_policy
                )
            )
            if (
                not report_current
                or previous_state == "stale"
                or (
                    superseded
                    and self._predates_verified_write(
                        action.connection, action.library, entry.item_id, report_id
                    )
                )
            ):
                stage = "extraction"
                report_id = proposal_set_id = review_case_id = None
                research_not_before = None
            elif superseded:
                stage = "proposal"
                proposal_set_id = review_case_id = None
            elif previous_state == "failed" and (
                failed_retry_at is None or failed_retry_at > completed_at
            ):
                # Not due yet: the work stays as it failed, on this scan, and
                # costs no read until its backoff passes (#2198, ADR-0031).
                state = "failed"
                failure_code, failure_root = existing[11:13]
            elif (
                previous_state == "complete"
                and research_not_before is not None
                and research_not_before <= completed_at
            ):
                # A finished work is searched again once its mark has
                # passed (#1451, ADR-0102). The retained mark tells
                # publication this is a scheduled search, which keeps the
                # case and report its answers do not change.
                stage = "extraction"
                report_id = proposal_set_id = review_case_id = None
            elif previous_state == "complete" and previous_outcome == "evidence_only":
                # The file this outcome is terminal about has not moved:
                # re-inspecting it would re-hash gigabytes to reach the
                # same recorded evidence.
                stage = "complete"
                state = "complete"
                outcome = previous_outcome
            elif previous_state == "failed" and stage == "provider":
                stage = "extraction"
                report_id = proposal_set_id = review_case_id = None
                research_not_before = None
            elif previous_state == "complete":
                stage, state, outcome, review_case_id = self._settled_work_stage(
                    action,
                    entry.item_id,
                    (proposal_set_id, report_id, review_case_id),
                    cover_authority,
                    completed_at,
                )
            if state == "complete" and research_not_before is None:
                # A work finished before scheduled searches has no mark;
                # it takes its slot from this scan, without a backfill.
                research_not_before = _research_mark(work_id, completed_at, False)
        self._connection.execute(
            "INSERT INTO review_preparation_work("
            "work_id,scan_id,ordinal,connection_name,library_name,library_id,"
            "item_id,file_identity,source_revision,source_fingerprint,producer_fingerprint,"
            "catalogue_generation,catalogue_fingerprint,stage,state,attempt,recovery_attempt,retry_not_before,"
            "report_id,proposal_set_id,review_case_id,failure_code,failure_root,outcome,"
            "research_not_before,failure_count,failed_retry_at,updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(work_id) DO UPDATE SET scan_id=excluded.scan_id,"
            "ordinal=excluded.ordinal,"
            "library_id=excluded.library_id,file_identity=excluded.file_identity,"
            "source_revision=excluded.source_revision,"
            "source_fingerprint=excluded.source_fingerprint,"
            "producer_fingerprint=excluded.producer_fingerprint,"
            "catalogue_generation=excluded.catalogue_generation,"
            "catalogue_fingerprint=excluded.catalogue_fingerprint,"
            "stage=excluded.stage,state=excluded.state,attempt=0,recovery_attempt=0,retry_not_before=0,"
            "report_id=excluded.report_id,proposal_set_id=excluded.proposal_set_id,"
            "review_case_id=excluded.review_case_id,recovery_source_report_id="
            "CASE WHEN excluded.report_id IS NULL THEN NULL "
            "ELSE review_preparation_work.recovery_source_report_id END,"
            "failure_code=excluded.failure_code,"
            "failure_root=excluded.failure_root,"
            "outcome=excluded.outcome,"
            "research_not_before=excluded.research_not_before,"
            "failure_count=excluded.failure_count,"
            "failed_retry_at=excluded.failed_retry_at,"
            "updated_at=excluded.updated_at",
            (
                work_id,
                action.scan_id,
                ordinal,
                action.connection,
                action.library,
                action.library_id,
                entry.item_id,
                entry.file_identity,
                entry.updated_at,
                entry.source_fingerprint,
                action.producer_fingerprint,
                generation,
                fingerprint,
                stage,
                state,
                0,
                0,
                0,
                report_id,
                proposal_set_id,
                review_case_id,
                failure_code,
                failure_root,
                outcome,
                research_not_before,
                failure_count,
                failed_retry_at,
                completed_at,
            ),
        )

    def _settled_work_stage(
        self,
        action: PipelineAction,
        item_id: str,
        prepared: tuple[str | None, str | None, str | None],
        cover_authority: tuple[
            str | None, str | None, tuple[int, str] | None, str | None
        ],
        completed_at: int,
    ) -> tuple[str, str, str | None, str | None]:
        """Where an unchanged work prepared to the end resumes.

        It stays complete while its current case or answer stands, is projected
        again for a pending description or a cover compared under another
        policy, due again (`_COVER_DUE_SQL`), asked again by the owner
        (`cover_answer_due`) or owing a chosen cover a check that waited on
        a source now ended (`_cover_check_waits`) when its ProposalSet has
        anything actionable (a kept case asks no advice), and is otherwise
        admitted again. Returns its stage, state, outcome and case.
        """
        proposal_set_id, report_id, review_case_id = prepared
        state = "queued"
        outcome: str | None = None
        pointer = self._connection.execute(
            "SELECT pointer.proposal_set_id,pointer.report_id,"
            "pointer.review_case_id,pointer.outcome,transition.reason "
            "FROM current_review_case_lineages pointer "
            "LEFT JOIN review_case_transitions transition "
            "ON transition.transition_id=pointer.transition_id "
            "WHERE pointer.connection_name=? "
            "AND pointer.library_name=? AND pointer.item_id=?",
            (action.connection, action.library, item_id),
        ).fetchone()
        pointer_matches = (
            pointer is not None
            and pointer[:3] == (proposal_set_id, report_id, review_case_id)
            and (
                pointer[3] in {"admitted", "superseded"}
                if review_case_id is not None
                else pointer[3] in {"no_case", "retired"}
            )
        )
        pending_description = (
            self._connection.execute(
                "SELECT 1 FROM description_preparation_pending WHERE review_case_id=?",
                (review_case_id,),
            ).fetchone()
            is not None
        )
        if (
            pointer_matches
            and pending_description
            and not _proposal_actionable(self._connection, proposal_set_id)
        ):
            # A kept case asks no description advice, so nothing else would
            # consume its request and its library would stay listed as
            # waiting for description work (ADR-0105).
            self._connection.execute(
                "DELETE FROM description_preparation_pending WHERE review_case_id=?",
                (review_case_id,),
            )
            pending_description = False
        policy, replay, ready, check = cover_authority
        stale_cover = (
            review_case_id is not None
            and (policy, replay, ready) != (None, None, None)
            and self._connection.execute(
                "SELECT 1 FROM current_cover_considerations pointer "
                "JOIN cover_considerations consideration "
                "ON consideration.consideration_id=pointer.consideration_id "
                "WHERE pointer.review_case_id=:case AND ((:policy IS NOT NULL "
                "AND json_extract(consideration.document,'$.policy_reference') "
                "IS NOT :policy) OR " + _COVER_DUE_SQL + " "
                # A failed answer the owner's Scan now asked again while
                # the work ran past its comparison (#2289).
                "OR (EXISTS (SELECT 1 FROM review_preparation_work marked "
                "WHERE marked.work_id=:work AND marked.cover_reask=1) AND "
                + _FAILED_ANSWER_SQL
                + "))",
                {
                    "work": preparation_work_id(
                        action.connection, action.library, item_id
                    ),
                    "case": review_case_id,
                    "policy": policy,
                    "replay": replay,
                    **_reviewer_parameters(ready),
                    "now": completed_at,
                    "check": check,
                },
            ).fetchone()
            is not None
        )
        # A chosen cover whose check waited on a source that has since
        # ended is compared again (#2268). Only with the live replay
        # reference: discovery read it by composing the cover service over
        # this store, which binds the live test of the sources answering.
        stale_cover = stale_cover or (
            pointer_matches
            and review_case_id is not None
            and replay is not None
            and _cover_check_waits(self._connection, review_case_id)
        )
        # A case kept for a recent write goes back to admission once
        # the write is 30 days old, which retires it (#1523).
        kept_expired = (
            pointer_matches
            and pointer[4] == "recent_write"
            and (
                self._connection.execute(
                    _LATEST_VERIFIED_WRITE_SQL,
                    (action.connection, action.library, item_id),
                ).fetchone()[0]
                or 0
            )
            <= completed_at - KEPT_CASE_SECONDS
        )
        if kept_expired:
            stage = "admission"
            review_case_id = None
        elif (
            pointer_matches
            and (pending_description or stale_cover)
            and _proposal_actionable(self._connection, proposal_set_id)
        ):
            stage = "projection"
            state = "queued"
            outcome = None
        elif pointer_matches:
            stage = "complete"
            state = "complete"
            outcome = "case" if review_case_id is not None else "no_case"
        else:
            stage = "admission"
            review_case_id = None
        return stage, state, outcome, review_case_id

    def _commit_review_absences(self, scan_id: str, retired_at: int) -> None:
        scan = self._connection.execute(
            "SELECT connection_name,library_name FROM review_preparation_scans "
            "WHERE scan_id=? AND state='processing'",
            (scan_id,),
        ).fetchone()
        if scan is None:
            raise MetadataReportError("review preparation state changed")
        connection, library = scan
        candidates = self._connection.execute(
            "SELECT item_id,proposal_set_id,report_id,review_case_id,checkpoint,kind,reason "
            "FROM review_preparation_absences WHERE scan_id=? ORDER BY item_id",
            (scan_id,),
        ).fetchall()
        for (
            item_id,
            proposal_id,
            report_id,
            case_id,
            checkpoint,
            kind,
            reason,
        ) in candidates:
            current = self._connection.execute(
                "SELECT proposal_set_id,report_id,review_case_id,checkpoint "
                "FROM current_review_case_lineages WHERE connection_name=? "
                "AND library_name=? AND item_id=?",
                (connection, library, item_id),
            ).fetchone()
            if current != (proposal_id, report_id, case_id, checkpoint):
                continue
            self._retire_work(
                connection, library, item_id, current, kind, reason, retired_at
            )
        self._connection.execute(
            "DELETE FROM review_preparation_absences WHERE scan_id=?", (scan_id,)
        )

    def _retire_work(
        self,
        connection: str,
        library: str,
        item_id: str,
        lineage: tuple[str, str, str, int] | None,
        kind: str,
        reason: str,
        retired_at: int,
    ) -> None:
        """Take a work off its case, if it has one, and out of Works
        (ADR-0031)."""
        published = self._connection.execute(
            "SELECT proposal_set_id,report_id,review_case_id,checkpoint "
            "FROM current_review_packages WHERE connection_name=? "
            "AND library_name=? AND item_id=?",
            (connection, library, item_id),
        ).fetchone()
        if lineage is not None:
            self._retire_lineage(connection, library, item_id, lineage, kind, reason)
        # The work has no case now, so every write still waiting on one
        # closes with this transition (#1658).
        self._supersede_displaced_waiting_effects(
            connection, library, item_id, None, retired_at
        )
        if published is not None:
            if (
                self._connection.execute(
                    "DELETE FROM current_review_packages WHERE connection_name=? AND library_name=? AND item_id=? AND proposal_set_id IS ? AND report_id=? AND review_case_id IS ? AND checkpoint IS ?",
                    (connection, library, item_id, *published),
                ).rowcount
                != 1
            ):
                raise MetadataReportError("review preparation state changed")

    def _retire_lineage(
        self,
        connection: str,
        library: str,
        item_id: str,
        lineage: tuple[str, str, str, int],
        kind: str,
        reason: str,
    ) -> None:
        """Move a work's lineage off its case as preparation (ADR-0031).

        The lineage keeps its proposal set and report, and is updated only
        while it is still at the checkpoint it was read with, which every
        change of its case moves on.
        """
        proposal_id, report_id, case_id, checkpoint = lineage
        transition = ReviewTransition(
            connection,
            library,
            item_id,
            checkpoint + 1,
            proposal_id,
            report_id,
            kind,
            case_id,
            None,
            reason,
            "review-preparation-v1",
        )
        self._connection.execute(
            "INSERT INTO review_case_transitions("
            "transition_id,connection_name,library_name,item_id,checkpoint,actor,"
            "from_review_case_id,to_review_case_id,proposal_set_id,report_id,kind,reason"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                transition.transition_id,
                connection,
                library,
                item_id,
                checkpoint + 1,
                transition.actor,
                case_id,
                None,
                proposal_id,
                report_id,
                kind,
                reason,
            ),
        )
        if (
            self._connection.execute(
                "UPDATE current_review_case_lineages SET review_case_id=NULL,"
                "transition_id=?,checkpoint=?,outcome=? "
                "WHERE connection_name=? AND library_name=? AND item_id=? "
                "AND checkpoint=?",
                (
                    transition.transition_id,
                    checkpoint + 1,
                    kind,
                    connection,
                    library,
                    item_id,
                    checkpoint,
                ),
            ).rowcount
            != 1
        ):
            raise MetadataReportError("review preparation state changed")

    def advance_review_pipeline_action(
        self,
        action: PipelineAction,
        output_id: str | None,
        completed_at: int,
        claim_next: bool = False,
        exact_next: bool = False,
    ) -> PipelineAction | None:
        if (
            type(claim_next) is not bool
            or type(exact_next) is not bool
            or (claim_next and exact_next)
        ):
            raise MetadataReportError("review preparation state is invalid")
        stages = {
            "extraction": ("provider", "report_id"),
            "provider": ("proposal", None),
            "proposal": ("admission", "proposal_set_id"),
            "admission": ("projection", "review_case_id"),
            "projection": ("complete", None),
        }
        target = stages.get(action.stage)
        if target is None:
            raise MetadataReportError("review preparation state is invalid")
        if action.stage == "admission" and output_id is None:
            target = ("complete", None)
        lease = self._output_lease
        if lease is None:
            lease = self._operation_lease()
            lease.acquire()
        try:
            if not self._connection.in_transaction:
                self._connection.execute("BEGIN IMMEDIATE")
            if action.stage == "projection":
                if action.review_case_id is None:
                    raise MetadataReportError("review preparation state changed")
                self._require_staged_shadow_projection_current(
                    action.review_case_id, action
                )
                if self._changed_reading_report(action) is not None:
                    # A genre list change before this transaction reads the
                    # set otherwise. Failing as stale undoes what was
                    # projected, and the work is proposed again (#1347).
                    raise ReviewPipelineError("stale")
            values: list[object] = [target[0], completed_at]
            assignment = ""
            if target[1] is not None:
                assignment = f",{target[1]}=?"
                values.append(output_id)
            values.extend((action.action_id, action.stage, action.attempt))
            updated = self._connection.execute(
                "UPDATE review_preparation_work SET stage=?,attempt=0,state="
                + ("'complete'" if target[0] == "complete" else "'queued'")
                + ",outcome="
                + (
                    ("'case'" if action.stage == "projection" else "'no_case'")
                    if target[0] == "complete"
                    else "NULL"
                )
                + (
                    ",no_case_level=" + _TARGET_LEVEL_SQL
                    if target[0] == "complete" and action.stage == "admission"
                    else ""
                )
                + ",updated_at=?"
                + (",failure_count=0" if target[0] == "complete" else "")
                + assignment
                + " WHERE work_id=? AND stage=? AND state='running' AND attempt=?",
                tuple(values),
            ).rowcount
            if updated != 1:
                raise MetadataReportError("review preparation state changed")
            if action.stage == "admission":
                # Admission left the work on this case, or on none. A write
                # still waiting on any other case closes in the same
                # transaction; a work with no lineage has nothing to close.
                lineage = self._connection.execute(
                    "SELECT review_case_id FROM current_review_case_lineages "
                    "WHERE connection_name=? AND library_name=? AND item_id=?",
                    (action.connection, action.library, action.item_id),
                ).fetchone()
                self._supersede_displaced_waiting_effects(
                    action.connection,
                    action.library,
                    cast(str, action.item_id),
                    None if lineage is None else lineage[0],
                    completed_at,
                )
            if action.stage == "extraction" and output_id is not None:
                self._settle_extracted_transition_item(action, output_id, completed_at)
            if (
                target[0] == "complete"
                and action.stage in {"admission", "projection"}
                and action.proposal_set_id is not None
                and action.report_id is not None
            ):
                pointer = self._connection.execute(
                    "SELECT proposal_set_id,report_id,review_case_id,checkpoint,outcome FROM current_review_case_lineages "
                    "WHERE connection_name=? AND library_name=? AND item_id=?",
                    (action.connection, action.library, action.item_id),
                ).fetchone()
                if (
                    pointer is None
                    or pointer[0] != action.proposal_set_id
                    or pointer[1] != action.report_id
                    or pointer[4]
                    not in {"admitted", "superseded", "no_case", "retired"}
                    or (
                        action.stage == "projection"
                        and pointer[2] != action.review_case_id
                    )
                ):
                    raise MetadataReportError("review preparation state changed")
                self._connection.execute(
                    "INSERT INTO current_review_packages(connection_name,library_name,item_id,proposal_set_id,report_id,review_case_id,checkpoint,outcome) "
                    "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(connection_name,library_name,item_id) DO UPDATE SET "
                    "proposal_set_id=excluded.proposal_set_id,report_id=excluded.report_id,"
                    "review_case_id=excluded.review_case_id,checkpoint=excluded.checkpoint,outcome=excluded.outcome",
                    (action.connection, action.library, action.item_id, *pointer),
                )
                self._enqueue_provider_recovery_outbox(
                    # PipelineAction.item_id is optional on the dataclass, but
                    # the pointer lookup immediately above matched a lineage
                    # row on exactly this connection/library/item triple.
                    action.connection,
                    action.library,
                    cast(str, action.item_id),
                    pointer,
                    completed_at,
                )
                if action.stage == "projection" and pointer[2] is not None:
                    # The cover check ran at the comparison's recording,
                    # before this package was published, so a carried cover
                    # it owes a new case is recorded here (#2154).
                    self._check_published_cover(str(pointer[2]), completed_at)
            if target[0] == "complete":
                transition_row = self._connection.execute(
                    "SELECT transition_id FROM metadata_policy_transition_items WHERE work_id=? AND state='pending'",
                    (action.action_id,),
                ).fetchone()
                if transition_row is not None:
                    self._connection.execute(
                        "UPDATE metadata_policy_transition_items SET state='complete',failure_code=NULL,updated_at=? WHERE transition_id=? AND work_id=? AND state='pending'",
                        (completed_at, transition_row[0], action.action_id),
                    )
                    self._refresh_metadata_policy_transition(
                        transition_row[0], completed_at
                    )
            if action.stage == "provider":
                self._connection.execute(
                    "UPDATE review_preparation_control SET circuit_failures="
                    "CASE WHEN circuit_open_until<=? THEN 0 ELSE circuit_failures END,"
                    "circuit_open_until=CASE WHEN circuit_open_until<=? THEN 0 "
                    "ELSE circuit_open_until END,updated_at=? WHERE singleton=1",
                    (completed_at, completed_at, completed_at),
                )
            refresh_preparation_work(self._connection, action.action_id, completed_at)
            next_action = (
                self.claim_review_pipeline_action(completed_at)
                if claim_next
                else (
                    self.claim_review_pipeline_work(action.action_id, completed_at)
                    if exact_next and target[0] != "complete"
                    else None
                )
            )
            self._pending_claim = (next_action,)
            self._connection.commit()
            self.commit_review_pipeline_claim()
            return next_action
        except BaseException as error:
            if self._connection.in_transaction:
                self._connection.rollback()
            if not isinstance(error, Exception):
                interruption = error
            elif isinstance(error, MetadataReportError):
                raise
            elif isinstance(error, ReviewAdmissionStaleError):
                raise MetadataReportError("review preparation state changed") from error
            elif isinstance(error, sqlite3.Error):
                raise MetadataReportError(
                    "review preparation persistence failed"
                ) from error
            else:
                raise
        finally:
            try:
                clean = not self._connection.in_transaction
            except BaseException:
                clean = False
            if clean or _revoke_connection(self._connection):
                if lease is self._output_lease:
                    self._output_lease = None
                lease.release()
        raise interruption from None

    def begin_review_pipeline_output(self) -> None:
        lease = self._operation_lease()
        lease.acquire()
        try:
            already_open = self._connection.in_transaction
        except BaseException:
            if _revoke_connection(self._connection):
                lease.release()
            raise
        if already_open:
            lease.release()
            raise MetadataReportError("review preparation state is invalid")
        failure: BaseException | None = None
        try:
            self._connection.execute("BEGIN IMMEDIATE")
            if not self._connection.in_transaction:
                raise MetadataReportError("review preparation state is invalid")
            self._output_lease = lease
        except BaseException as error:
            cleanup_proven, _cleanup_error = _unwind_outer(self._connection)
            if cleanup_proven or _revoke_connection(self._connection):
                lease.release()
            failure = error
        if isinstance(failure, sqlite3.Error):
            raise MetadataReportError(
                "review preparation persistence failed"
            ) from failure
        if failure is not None:
            raise failure from None

    def take_review_pipeline_claim(self) -> PipelineAction | None:
        action = self._review_pipeline_claim
        self._review_pipeline_claim = None
        return action

    def take_extraction_ended(self) -> bool:
        """Whether the last published extraction left its work no further stage."""
        ended = self._extraction_ended
        self._extraction_ended = False
        return ended

    def rollback_review_pipeline_output(self) -> None:
        original = sys.exception()
        cleanup_proven, cleanup_error = _unwind_outer(self._connection)
        releasable = cleanup_proven or _revoke_connection(self._connection)
        if releasable and self._output_lease is not None:
            lease = self._output_lease
            self._output_lease = None
            lease.release()
        if original is not None:
            return
        if isinstance(cleanup_error, sqlite3.Error):
            raise MetadataReportError(
                "review preparation persistence failed"
            ) from cleanup_error
        if cleanup_error is not None:
            raise cleanup_error from None

    @local_operation
    def complete_review_extraction_publication(
        self,
        action: PipelineAction,
        report_id: str,
        completed_at: int,
        recovery_delay_seconds: int = 0,
        provider_failure_code: str | None = None,
        claim_next: bool = False,
        provider_failure_root: str | None = None,
        recording_unmatched: bool = False,
    ) -> bool:
        """Bind report publication and provider disposition atomically.

        Every prepared work is marked to be searched again at its next slot
        (ADR-0102); `recording_unmatched` is an audiobook report that admitted
        no recording, whose work is searched again weekly unless its slot comes
        first (#1451). A scheduled search that changes nothing, and any reading
        in which a source could not answer (#2713), keeps the case and drops
        the report just published: see `_keep_after_research`. Returns whether
        it did, so that `publish` does not read that report back.
        """
        if (
            not self._connection.in_transaction
            or action.stage != "extraction"
            or type(recovery_delay_seconds) is not int
            or not 0 <= recovery_delay_seconds <= 86_400
            or provider_failure_code
            not in {
                None,
                "provider",
                "configuration",
                "authentication",
                "transient",
                # Not a provider disposition at all: the report is complete and
                # published, and no work identity was admitted for it, so the
                # work ends here -- completed, with its evidence recorded --
                # rather than queueing a proposal with nothing to compare.
                "evidence_only",
            }
            or type(claim_next) is not bool
            or type(recording_unmatched) is not bool
            or (
                provider_failure_root is not None
                and (
                    provider_failure_code != "authentication"
                    or type(provider_failure_root) is not str
                    or re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", provider_failure_root)
                    is None
                )
            )
            or (
                provider_failure_code == "authentication"
                and provider_failure_root is None
            )
        ):
            raise MetadataReportError("review preparation state is invalid")
        kept = self._keep_after_research(
            action,
            report_id,
            completed_at,
            provider_failure_code == "evidence_only",
            recording_unmatched,
        )
        if kept is not None:
            updated = 1
        elif provider_failure_code == "transient":
            updated = self._connection.execute(
                "UPDATE review_preparation_work SET "
                "stage=CASE WHEN recovery_attempt<2 THEN 'extraction' ELSE 'proposal' END,"
                "state=CASE WHEN recovery_attempt<2 THEN 'delayed' ELSE 'queued' END,attempt=0,recovery_attempt=recovery_attempt+1,"
                "retry_not_before=CASE WHEN recovery_attempt<2 THEN ? "
                "ELSE 0 END,report_id=?,proposal_set_id=NULL,review_case_id=NULL,"
                "failure_code='transient',failure_root=NULL,"
                "updated_at=? WHERE work_id=? AND stage='extraction' "
                "AND state='running' AND attempt=?",
                (
                    completed_at
                    + max(
                        recovery_delay_seconds,
                        5 * (1 << min(3, action.attempt)),
                    ),
                    report_id,
                    completed_at,
                    action.action_id,
                    action.attempt,
                ),
            ).rowcount
        else:
            recorded = provider_failure_code == "evidence_only"
            terminal_failure = provider_failure_code in {
                "authentication",
                "configuration",
            }
            research_not_before = (
                None
                if terminal_failure
                else _research_mark(action.action_id, completed_at, recording_unmatched)
            )
            updated = self._connection.execute(
                "UPDATE review_preparation_work SET stage=?,state=?,attempt=0,"
                "retry_not_before=0,report_id=?,failure_code=?,failure_root=?,outcome=?,"
                "research_not_before=?,updated_at=?"
                + (",failure_count=0" if recorded else "")
                + " WHERE work_id=? "
                "AND stage='extraction' AND state='running' AND attempt=?",
                (
                    "complete"
                    if recorded
                    else "provider"
                    if terminal_failure
                    else "proposal",
                    "complete"
                    if recorded
                    else "failed"
                    if terminal_failure
                    else "queued",
                    report_id,
                    None if recorded else provider_failure_code,
                    provider_failure_root,
                    "evidence_only" if recorded else None,
                    research_not_before,
                    completed_at,
                    action.action_id,
                    action.attempt,
                ),
            ).rowcount
            if terminal_failure and updated == 1:
                self._connection.execute(
                    "UPDATE review_preparation_work SET "
                    + FAILURE_BACKOFF
                    + " WHERE work_id=?",
                    (action.action_id,),
                )
        if updated != 1:
            raise MetadataReportError("review preparation state changed")
        if provider_failure_code == "evidence_only" and not kept:
            # Publication registers this row itself only when nothing follows
            # it, and the pipeline always passes a disposition.  An ebook
            # acquires its package later, at proposal or admission; an
            # audiobook reaches neither stage, so the row it is browsed and
            # searched by has to be written here or never.
            registered = self._connection.execute(
                "INSERT INTO current_review_packages(connection_name,library_name,item_id,proposal_set_id,report_id,review_case_id,checkpoint,outcome) "
                "SELECT connection_name,library_name,item_id,NULL,report_id,NULL,NULL,'evidence_only' "
                "FROM metadata_reports WHERE report_id=? "
                "ON CONFLICT(connection_name,library_name,item_id) DO UPDATE SET "
                "proposal_set_id=NULL,report_id=excluded.report_id,review_case_id=NULL,checkpoint=NULL,outcome='evidence_only'",
                (report_id,),
            ).rowcount
            if registered != 1:
                # The row is selected from the report this call was handed, so
                # writing nothing means that report is not there: exactly the
                # unreachable-evidence failure this registration exists to
                # prevent, and it must not pass silently.
                raise MetadataReportError("review preparation state changed")
            # The work now admits no identity, so a case it still names is
            # retired as the absence retirement does, and every write still
            # waiting on a case closes with it (#1953, #1658).
            lineage = self._connection.execute(
                "SELECT proposal_set_id,report_id,review_case_id,checkpoint "
                "FROM current_review_case_lineages WHERE connection_name=? "
                "AND library_name=? AND item_id=? AND review_case_id IS NOT NULL",
                (action.connection, action.library, action.item_id),
            ).fetchone()
            if lineage is not None:
                self._retire_lineage(
                    action.connection,
                    action.library,
                    cast(str, action.item_id),
                    lineage,
                    "retired",
                    "unidentified",
                )
            self._supersede_displaced_waiting_effects(
                action.connection,
                action.library,
                cast(str, action.item_id),
                None,
                completed_at,
            )
        self._settle_extracted_transition_item(action, report_id, completed_at)
        refresh_preparation_work(self._connection, action.action_id, completed_at)
        self._extraction_ending = kept == "complete" or provider_failure_code in {
            "evidence_only",
            "authentication",
            "configuration",
        }
        self._review_pipeline_claim = (
            self.claim_review_pipeline_action(completed_at)
            if claim_next and (self._claim_owner is None or self._publication_admitted)
            else None
        )
        self._pending_claim = (self._review_pipeline_claim,)
        return kept is not None

    def _settle_extracted_transition_item(
        self, action: PipelineAction, report_id: str, completed_at: int
    ) -> None:
        """Settle the pending policy-transition item of a work extraction just published.

        An item bound to another report fails stale (#1369), unless that report
        predates a write the product verified: the work was read again for the
        activation on purpose, so the item follows it to the published report
        and counts as checked with the work (ADR-0034). An item whose work
        failed fails with it. Both extraction completions, the publication
        receipt and the pipeline's advance, settle the item here.
        """
        row = self._connection.execute(
            "SELECT item.transition_id,item.report_id,work.state,work.report_id,"
            "work.stage FROM metadata_policy_transition_items item "
            "JOIN review_preparation_work work ON work.work_id=item.work_id "
            "WHERE item.work_id=? AND item.state='pending'",
            (action.action_id,),
        ).fetchone()
        if row is None:
            return
        transition_id, item_report_id, work_state, work_report_id, stage = row
        if (
            work_report_id == item_report_id
            and work_state == "queued"
            and stage == "proposal"
        ):
            # The report just published was not kept, and the work proposes
            # the item's own again under the policy now active. A kept case
            # queued only for its Book matching check proposes nothing, so
            # its item settles as any kept reading's does (#2991).
            return
        # A reading that kept the previous report leaves the work on it, not
        # on the report just published: the item is not rebound.
        rebound = (
            report_id != item_report_id
            and work_report_id == report_id
            and self._predates_verified_write(
                action.connection,
                action.library,
                cast(str, action.item_id),
                item_report_id,
            )
        )
        if report_id != item_report_id and not rebound:
            state, failure_code = "failed", "stale"
        elif work_state in {"failed", "stale"}:
            state, failure_code = "failed", "failed"
        elif rebound and work_state == "complete":
            state, failure_code = "complete", None
        elif rebound:
            state, failure_code = "pending", None
        else:
            return
        self._connection.execute(
            "UPDATE metadata_policy_transition_items SET state=?,failure_code=?,"
            "report_id=?,updated_at=? WHERE transition_id=? AND work_id=? "
            "AND state='pending'",
            (
                state,
                failure_code,
                report_id if rebound else item_report_id,
                completed_at,
                transition_id,
                action.action_id,
            ),
        )
        if state != "pending":
            self._refresh_metadata_policy_transition(transition_id, completed_at)

    def _predates_verified_write(
        self, connection: str, library: str, item_id: str, report_id: str
    ) -> bool:
        (predates,) = self._connection.execute(
            _PREDATES_VERIFIED_WRITE_SQL, (report_id, connection, library, item_id)
        ).fetchone()
        return bool(predates)

    def _keep_after_research(
        self,
        action: PipelineAction,
        report_id: str,
        completed_at: int,
        evidence_only: bool,
        recording_unmatched: bool,
    ) -> str | None:
        """Keep what a scheduled search did not change (#1451, ADR-0102), and
        what any reading of the same file read while a source was down.

        A claim that holds a fired mark is a scheduled search; any other claim
        keeps only when a source could not answer (#2713), and every other rule
        below is the scheduled search's alone. Either is considered only while the
        item's current package and case lineage agree on a report of this file
        that the publication just replaced. Everything stays, and the new report
        is not stored, when the search proposes what the package's proposal
        set proposes, when a source that answered in the kept report could not
        answer now (compared source by source, #2357), when
        a weekly search of an audiobook again admits no recording and a case is
        open (ADR-0089), or when a search that now identifies nothing would
        take a case away. A search that read another book link than the kept
        report did keeps nothing: the owner changed the link while the search
        was queued, and a case that never read the current link would keep its
        changes waiting and its answers refused for good (#2246). Anything else
        proceeds as a fresh preparation, and returns None; otherwise returns
        the state the work is left in: `complete`, or `queued` where the
        policy, the genre list or Book matching changed while it was read.
        """
        marked = self._connection.execute(
            "SELECT research_not_before FROM review_preparation_work "
            "WHERE work_id=? AND stage='extraction' AND state='running' AND attempt=?",
            (action.action_id, action.attempt),
        ).fetchone()
        if marked is None:
            return None
        # Only a mark that has fired makes this a scheduled search. Any other
        # reading of the same file keeps only when a source could not answer.
        scheduled = marked[0] is not None and marked[0] <= completed_at
        package = self._connection.execute(
            "SELECT p.proposal_set_id,p.report_id,p.review_case_id,p.outcome,"
            "l.proposal_set_id,l.report_id,l.review_case_id,l.outcome "
            "FROM current_review_packages p JOIN metadata_reports r "
            "ON r.report_id=p.report_id LEFT JOIN current_review_case_lineages l "
            "ON l.connection_name=p.connection_name AND l.library_name=p.library_name "
            "AND l.item_id=p.item_id WHERE p.connection_name=? AND p.library_name=? "
            "AND p.item_id=? AND r.file_identity=? AND r.report_id<>?",
            (
                action.connection,
                action.library,
                action.item_id,
                action.file_identity,
                report_id,
            ),
        ).fetchone()
        if package is None:
            return None
        proposal_set_id, kept_report_id, review_case_id, outcome = package[:4]
        # An evidence-only package names no proposal set or case, so a lineage
        # row left beside it from an earlier preparation has nothing to agree
        # with; any other package must agree with its lineage.
        if outcome != "evidence_only" and (
            outcome not in {"admitted", "superseded", "no_case", "retired"}
            or package[4:] != package[:4]
        ):
            return None
        new_report = self._stored_report(report_id)
        kept_report = self._stored_report(kept_report_id)
        # The link each report read, compared as `owner_link_bound` does: the
        # digest's values and `runtime_confirmed`.
        read, kept = (
            None if report.owner_link is None else report.owner_link.lookup
            for report in (new_report, kept_report)
        )
        if read != kept:
            return None
        failed = _newly_failed(new_report, kept_report)
        if not scheduled:
            if not failed:
                return None
            slot_search = False
        else:
            slot_search = _slot_passed(action.action_id, marked[0], completed_at)
        # A weekly search of an audiobook that still admits no recording keeps
        # its case (ADR-0089), and a search of any kind that now identifies
        # nothing never takes a case away (ADR-0102).
        case_kept = (
            scheduled
            and review_case_id is not None
            and (evidence_only or (recording_unmatched and not slot_search))
        )
        if not (
            failed
            or case_kept
            or (
                scheduled
                and not evidence_only
                and proposal_set_id is not None
                and self._proposes_the_same(new_report, kept_report_id, proposal_set_id)
                # Only a book with a review has genres that wait.
                and not (
                    review_case_id is not None
                    and self._ends_a_genres_wait(
                        new_report, kept_report, proposal_set_id
                    )
                )
            )
        ):
            return None
        # Nothing needs the new report once this one stays, so its publication
        # is undone: the report, its facts and cover references, and the
        # pointers it moved (#2684). They are then on the package's report,
        # unless a reading in between stored its own and stopped before a case.
        self._connection.execute(f"ROLLBACK TO SAVEPOINT {REPORT_SAVEPOINT}")
        self._connection.execute(
            "UPDATE current_metadata_reports SET report_id=?1 WHERE connection_name=?2 "
            "AND library_name=?3 AND item_id=?4 AND file_identity=?5 AND report_id<>?1",
            (
                kept_report_id,
                action.connection,
                action.library,
                action.item_id,
                action.file_identity,
            ),
        )
        self._connection.execute(
            "UPDATE current_metadata_report_lineages SET report_id=?1 "
            "WHERE connection_name=?2 AND library_name=?3 AND item_id=?4 "
            "AND report_id<>?1",
            (kept_report_id, action.connection, action.library, action.item_id),
        )
        updated = self._connection.execute(
            "UPDATE review_preparation_work SET stage='complete',state='complete',"
            "attempt=0,retry_not_before=0,failure_count=0,report_id=?,proposal_set_id=?,"
            "review_case_id=?,failure_code=NULL,failure_root=NULL,outcome=?,"
            "research_not_before=?,updated_at=? WHERE work_id=? "
            "AND stage='extraction' AND state='running' AND attempt=?",
            (
                kept_report_id,
                proposal_set_id,
                review_case_id,
                "evidence_only"
                if outcome == "evidence_only"
                else "no_case"
                if review_case_id is None
                else "case",
                # A failed search is asked again within the week.
                completed_at + RESEARCH_INTERVAL_SECONDS
                if failed
                else _research_mark(
                    action.action_id, completed_at, recording_unmatched
                ),
                completed_at,
                action.action_id,
                action.attempt,
            ),
        ).rowcount
        if updated != 1:
            raise MetadataReportError("review preparation state changed")
        # A policy save or a genre list change left this work alone while its
        # search ran, and what stays was read before it: the kept report is
        # proposed from again (ADR-0034 amendment 4, #1347). One that predates
        # a verified write is never proposed from, only read again, and while
        # the source stays down that reading would be dropped as this one was,
        # without end: it waits for its next search instead. A search kept for
        # proposing the same was just read under both as they are now.
        proposal = self._connection.execute(
            "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
            (proposal_set_id,),
        ).fetchone()
        if (
            (failed or case_kept)
            and proposal is not None
            and self._reading_changed(action.library, kept_report_id, proposal[0])
            and not self._predates_verified_write(
                action.connection,
                action.library,
                cast(str, action.item_id),
                kept_report_id,
            )
        ):
            self._restart_metadata_policy_work(
                action.action_id, "complete", kept_report_id, completed_at
            )
            return "queued"
        # A Book matching save left this work alone while its search ran, and
        # the case stays as it was checked before it: it is checked now, as
        # the save checks a finished work (#2991).
        if review_case_id is not None and self._check_kept_case_matching(
            action.action_id, review_case_id, completed_at
        ):
            return "queued"
        # And a book with no case, when the level it was proposed under is not
        # the one saved since (#2927).
        if (
            review_case_id is None
            and outcome != "evidence_only"
            and _propose_unfilled_again(
                self._connection, completed_at, work_id=action.action_id
            )
        ):
            return "queued"
        return "complete"

    def _check_kept_case_matching(
        self, work_id: str, review_case_id: str, checked_at: int
    ) -> bool:
        """Check a kept case against the configured Book matching level, and
        return whether its work was queued to be checked (#1355, #2991)."""
        (level,) = self._connection.execute(
            "SELECT work_identity_level FROM review_preparation_owner_control "
            "WHERE singleton=1"
        ).fetchone()
        if level is None:
            return False
        request_matching_check(
            self._connection,
            level,
            updated_at=checked_at,
            review_case_id=review_case_id,
        )
        row = self._connection.execute(
            "SELECT state<>'complete' FROM review_preparation_work WHERE work_id=?",
            (work_id,),
        ).fetchone()
        return row is not None and row[0] == 1

    def _stored_report(self, report_id: str) -> MetadataReport:
        # Publication validated both rows' envelopes in this transaction: the
        # new one as it inserted it, the replaced one as it read it current.
        row = self._connection.execute(
            "SELECT document FROM metadata_reports WHERE report_id=?",
            (report_id,),
        ).fetchone()
        if row is None or type(row[0]) is not str:
            raise MetadataReportError("review preparation state changed")
        return MetadataReport.from_json(row[0])

    def _proposes_the_same(
        self, report: MetadataReport, prior_report_id: str, proposal_set_id: str
    ) -> bool:
        """Whether `report` proposes exactly what `proposal_set_id` does.

        The report is evaluated as the proposal stage would evaluate it: under
        the library's bound policy, or, with none bound, under the built-in
        policy without destinations, as `CreateProposalSet` does, and under the
        library's current genre list (#1347). The result is addressed over the
        prior report, so only its content can differ. An evaluation that cannot
        be made is a change.
        """
        try:
            policy = self._current_resolved_metadata_policy(report.target.library)
            _, genre_list = current_genre_list(
                self._connection, report.target.library, self._documents
            )
            evaluated = (
                evaluate_report(
                    report,
                    derived_epoch=derived_epoch(self._connection),
                    genre_list=genre_list.reader,
                )
                if policy is None
                else live_proposal_now(
                    self._connection, report, policy, genre_list.reader
                )
            )
        except Exception:
            # As the proposal stage does, any failure to read the policy or
            # evaluate the report is a change: the ordinary path then decides.
            return False
        data = evaluated.to_data()
        data["report"] = {
            "report_id": prior_report_id,
            "target_fingerprint": evaluated.target_fingerprint,
        }
        return proposal_set_content_address(data) == proposal_set_id

    def _ends_a_genres_wait(
        self, report: MetadataReport, prior: MetadataReport, proposal_set_id: str
    ) -> bool:
        """Whether the work's genres wait only for a lookup that failed in
        `prior`, and no lookup failed in `report`.

        Under Tidy and add, a book no source gives a genre waits for every
        failed lookup of the report it is decided from, and `proposal_set_id`,
        which both reports propose, says nothing of them. Kept, `prior` would
        hold the genres back for good (#2983, ADR-0102 amendment). Genres the
        owner pinned, answered or edited do not wait for a lookup.
        """
        if (
            any_failed_lookup_kind(prior) is None
            or any_failed_lookup_kind(report) is not None
        ):
            return False
        target = report.target
        policy = self._current_resolved_metadata_policy(target.library)
        if policy is None or dict(policy.destinations)["genres"] != "automatic":
            return False
        (document,) = self._connection.execute(
            "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
            (proposal_set_id,),
        ).fetchone()
        _, genre_list = current_genre_list(
            self._connection, target.library, self._documents
        )
        tidy = sourceless_genre_tidy(
            prior,
            ProposalSet.from_json(document),
            dict(policy.options)["genres"],
            genre_list.reader,
        )
        return (
            tidy is not None
            and genre_hold(
                self._connection, target.connection, target.library, target.item
            )
            is None
        )

    def _changed_reading_report(self, action: PipelineAction) -> str | None:
        """The report to propose from again, when what read its set changed.

        A policy save restarts the works that have a current case. One between
        its proposal and its first projection has none yet, and one being
        projected cannot be reset under its action. Its proposal is under a
        policy no longer active, so the work goes back to proposal from its
        report (ADR-0034). A genre list change that reads the set otherwise
        does the same: it kept the work while the action ran (#1347). A
        proposal action reads both in the transaction that publishes its set,
        so nothing changes under it.
        """
        if action.stage not in {"admission", "projection"}:
            return None
        row = self._connection.execute(
            "SELECT work.report_id,proposal.document "
            "FROM review_preparation_work work JOIN proposal_sets proposal "
            "ON proposal.proposal_set_id=work.proposal_set_id "
            "WHERE work.work_id=? AND work.stage=? AND work.state='running' "
            "AND work.attempt=?",
            (action.action_id, action.stage, action.attempt),
        ).fetchone()
        if row is None:
            return None
        changed = self._reading_changed(action.library, row[0], row[1])
        return str(row[0]) if changed else None

    def _reading_changed(self, library: str, report_id: str, document: str) -> bool:
        """Whether the library's policy or genre list now reads a report's
        stored proposal set otherwise."""
        proposal = ProposalSet.from_json(document)
        policy = self._current_resolved_metadata_policy(library)
        return (
            policy is not None and policy.resolved_id != proposal.resolved_policy_id
        ) or not genre_list_current(
            self._connection,
            proposal,
            self._stored_report(report_id),
            None if policy is None else human_review_destinations(policy),
            self._documents,
        )

    def _restart_under_current_policy(
        self, action: PipelineAction, restarted_at: int
    ) -> bool:
        """Restart a settling action's work when what read its set changed,
        whatever the action failed with (`_changed_reading_report`).

        When a stored document or the list cannot be read, the action settles
        with its own failure, and its next stage meets the fault itself.
        """
        try:
            report_id = self._changed_reading_report(action)
        except (MetadataReportError, ValueError):
            return False
        if report_id is None:
            return False
        self._restart_metadata_policy_work(
            action.action_id, action.stage, report_id, restarted_at
        )
        return True

    @local_operation
    def fail_review_pipeline_action(
        self,
        action: PipelineAction,
        code: str,
        retryable: bool,
        completed_at: int,
        failure_root: str | None = None,
    ) -> None:
        transaction = self._transaction("fail_review_pipeline_action")
        if action.stage == "discovery":
            try:
                transaction.begin()
                pending_manual_return = self._has_open_resume_for_scan(action.scan_id)
                # The reason is kept while the scan stands failed (#2013); a
                # scan sent back to the queue has none.
                updated = self._connection.execute(
                    "UPDATE review_preparation_scans SET state="
                    "CASE WHEN rescan_requested=1 AND ? THEN 'queued' "
                    "ELSE 'completed_with_failures' END,"
                    "discovery_failure=CASE WHEN rescan_requested=1 AND ? "
                    "THEN NULL ELSE ? END,"
                    "refresh_count=CASE WHEN rescan_requested=1 AND ? "
                    "THEN 0 ELSE refresh_count END,"
                    "rescan_requested=0,updated_at=MAX(?,updated_at) "
                    "WHERE scan_id=? AND state='discovering'",
                    (
                        pending_manual_return,
                        pending_manual_return,
                        code if code in DISCOVERY_FAILURE_CODES else "unknown",
                        pending_manual_return,
                        completed_at,
                        action.scan_id,
                    ),
                ).rowcount
                if updated != 1:
                    raise MetadataReportError("review preparation state changed")
                if self._connection.execute(
                    "SELECT 1 FROM review_preparation_scans "
                    "WHERE scan_id=? AND state='completed_with_failures'",
                    (action.scan_id,),
                ).fetchone():
                    self._fail_open_resumes_for_scan(action.scan_id, completed_at, None)
                refresh_preparation_run_state(self._connection, completed_at)
                self._pending_claim = (None,)
                transaction.commit(after_commit=self.commit_review_pipeline_claim)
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
                        "review preparation persistence failed"
                    ) from error
                else:
                    raise
            raise interruption from None
        if code not in _FAILURE_CODES:
            code = "failed"
        if failure_root is not None:
            if code == "authentication":
                if (
                    type(failure_root) is not str
                    or re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", failure_root) is None
                ):
                    code = "failed"
                    failure_root = None
            elif not _admits_media_root(code, failure_root):
                # Under every other code the root is detail rather than the
                # failure itself, so a root this vocabulary does not admit is
                # dropped and the code the pipeline chose still reaches the
                # owner. Keeping it would mean the CHECK refusing the write.
                failure_root = None
        state = (
            "queued"
            if retryable and action.attempt < 3
            else ("stale" if code in {"stale", "currentness"} else "failed")
        )
        try:
            transaction.begin()
            if self._restart_under_current_policy(action, completed_at):
                refresh_preparation_work(
                    self._connection, action.action_id, completed_at
                )
                self._pending_claim = (None,)
                transaction.commit(after_commit=self.commit_review_pipeline_claim)
                return
            if code == "transient" and retryable:
                updated = self._connection.execute(
                    "UPDATE review_preparation_work SET stage='extraction',"
                    "state=CASE WHEN recovery_attempt<2 THEN 'delayed' ELSE 'failed' END,"
                    "attempt=0,recovery_attempt=recovery_attempt+1,"
                    "retry_not_before=CASE WHEN recovery_attempt<2 THEN ? ELSE 0 END,"
                    "report_id=NULL,recovery_source_report_id=NULL,"
                    "proposal_set_id=NULL,review_case_id=NULL,"
                    "failure_code='transient',failure_root=NULL,updated_at=? WHERE work_id=? AND stage=? "
                    "AND state='running' AND attempt=?",
                    (
                        completed_at + 5 * (1 << min(3, action.attempt)),
                        completed_at,
                        action.action_id,
                        action.stage,
                        action.attempt,
                    ),
                ).rowcount
                if updated == 1:
                    state = self._connection.execute(
                        "SELECT state FROM review_preparation_work WHERE work_id=?",
                        (action.action_id,),
                    ).fetchone()[0]
            else:
                updated = self._connection.execute(
                    "UPDATE review_preparation_work SET state=?,failure_code=?,failure_root=?,updated_at=? "
                    "WHERE work_id=? AND stage=? AND state='running' AND attempt=?",
                    (
                        state,
                        code,
                        failure_root,
                        completed_at,
                        action.action_id,
                        action.stage,
                        action.attempt,
                    ),
                ).rowcount
            if updated != 1:
                raise MetadataReportError("review preparation state changed")
            if code == "stale" and (report_id := self._level_refill(action)):
                # Book matching changed what fills the work's empty fields, so
                # trying the stage again would only refuse again (#2899).
                self._restart_metadata_policy_work(
                    action.action_id, action.stage, report_id, completed_at
                )
                state = "queued"
            if state == "failed":
                self._connection.execute(
                    "UPDATE review_preparation_work SET "
                    + FAILURE_BACKOFF
                    + " WHERE work_id=?",
                    (action.action_id,),
                )
            if state == "stale":
                # Past the run's three rediscoveries a stale book asks for
                # none, but a Scan now already pending keeps its request: its
                # pending cycle is kept too, and needs it (#2480).
                self._connection.execute(
                    "UPDATE review_preparation_scans SET rescan_requested="
                    "CASE WHEN refresh_count<3 THEN 1 ELSE rescan_requested END,"
                    "updated_at=MAX(?,updated_at) "
                    "WHERE scan_id=?",
                    (completed_at, action.scan_id),
                )
            if state in {"failed", "stale"}:
                transition_row = self._connection.execute(
                    "SELECT transition_id FROM metadata_policy_transition_items WHERE work_id=? AND state='pending'",
                    (action.action_id,),
                ).fetchone()
                if transition_row is not None:
                    self._connection.execute(
                        "UPDATE metadata_policy_transition_items SET state='failed',failure_code=?,updated_at=? WHERE transition_id=? AND work_id=? AND state='pending'",
                        (
                            "stale" if state == "stale" else "failed",
                            completed_at,
                            transition_row[0],
                            action.action_id,
                        ),
                    )
                    self._refresh_metadata_policy_transition(
                        transition_row[0], completed_at
                    )
            refresh_preparation_work(self._connection, action.action_id, completed_at)
            self._pending_claim = (None,)
            transaction.commit(after_commit=self.commit_review_pipeline_claim)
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
                    "review preparation persistence failed"
                ) from error
            else:
                raise
        raise interruption from None

    @local_operation
    def review_case_ready_at(self, review_case_id: str) -> int | None:
        """Return the exact preparation-complete checkpoint for advisory timing."""
        try:
            row = self._connection.execute(
                "SELECT updated_at FROM review_preparation_work "
                "WHERE review_case_id=? AND stage='complete' AND state='complete' "
                "ORDER BY updated_at DESC,work_id LIMIT 1",
                (review_case_id,),
            ).fetchone()
            if row is None:
                return None
            if len(row) != 1 or type(row[0]) is not int or row[0] < 0:
                raise MetadataReportError("review case readiness is unavailable")
            return row[0]
        except sqlite3.Error as error:
            raise MetadataReportError("review case readiness is unavailable") from error

    def _schedule_current_shadow_work(self, case: ReviewCase, updated_at: int) -> None:
        """Reuse an existing current pipeline row; never create a scheduler."""
        lineage = (
            case.target["connection"],
            case.target["library"],
            case.target["item"],
        )
        current = self._connection.execute(
            "SELECT l.report_id,f.report_id,c.report_id,c.review_case_id "
            "FROM current_metadata_report_lineages l "
            "JOIN metadata_reports m ON m.report_id=l.report_id "
            "LEFT JOIN current_metadata_reports f ON "
            "f.connection_name=l.connection_name AND "
            "f.library_name=l.library_name AND f.item_id=l.item_id AND "
            "f.file_identity=m.file_identity "
            "LEFT JOIN current_review_case_lineages c ON "
            "c.connection_name=l.connection_name AND "
            "c.library_name=l.library_name AND c.item_id=l.item_id "
            "WHERE l.connection_name=? AND l.library_name=? AND l.item_id=?",
            lineage,
        ).fetchone()
        if (
            current is None
            or type(current[0]) is not str
            or current[0] != current[1]
            or (current[2] is not None and type(current[2]) is not str)
            or (current[3] is not None and type(current[3]) is not str)
        ):
            raise MetadataReportError("shadow outcome currentness is unavailable")
        current_report_id, _, review_report_id, review_case_id = current
        if (
            current_report_id == case.report_id
            and review_report_id == case.report_id
            and review_case_id == case.review_case_id
        ):
            return
        row = self._connection.execute(
            "SELECT work_id,report_id,review_case_id FROM review_preparation_work "
            "WHERE connection_name=? AND library_name=? AND item_id=? "
            "ORDER BY updated_at DESC,work_id DESC LIMIT 1",
            lineage,
        ).fetchone()
        if row is None:
            return
        if (
            review_case_id is not None
            and review_report_id == current_report_id
            and row[2] == review_case_id
            and row[1] == current_report_id
        ):
            self._connection.execute(
                "UPDATE review_preparation_work SET stage='projection',state='queued',"
                "attempt=0,recovery_attempt=0,failure_code=NULL,failure_root=NULL,"
                "outcome=NULL,updated_at=? WHERE work_id=?",
                (updated_at, row[0]),
            )
        else:
            self._restart_metadata_policy_work(
                row[0], "proposal", current_report_id, updated_at
            )
        _join_latest_scan(self._connection, (row[0],))
        _reopen_latest_scan(self._connection, row[0], updated_at)
        follow_requeued_works(self._connection, (row[0],), updated_at)

    def _requeue_title_projections(self, updated_at: int) -> None:
        """Reconsider completed current titles inside the safety recovery transaction."""
        rows = self._connection.execute(
            _COMPLETE_CURRENT_CASE_WORK_SQL
            + "JOIN shadow_decision_outcomes o ON o.review_case_id=w.review_case_id "
            "AND o.report_id=w.report_id AND o.proposal_set_id=w.proposal_set_id "
            "JOIN shadow_outcome_field_facts title ON title.outcome_set_id=o.outcome_set_id "
            "AND title.destination='title' AND title.automatic_destination=1 "
            "AND title.policy_category IN ('"
            + SAFETY_CATEGORY_LANES["title"]
            + "','title') "
            "AND title.disposition IN ('candidate','keep_current') "
            "JOIN metadata_policy_state policy ON policy.singleton=1 "
            "AND policy.generation=json_extract(o.document,'$.policy_generation') "
            "JOIN metadata_policy_resolutions resolution ON resolution.generation=policy.generation "
            "AND resolution.library_name=w.library_name AND resolution.resolved_policy_id=o.resolved_policy_id "
            + _COMPLETE_CASE_WORK_WHERE_SQL
            + "AND NOT EXISTS (SELECT 1 FROM human_decisions d WHERE d.review_case_id=w.review_case_id AND d.destination='title') "
            "AND NOT EXISTS (SELECT 1 FROM automatic_decisions d WHERE d.review_case_id=w.review_case_id AND d.destination='title' AND "
            + _active_generation_automatic_sql("d")
            + ")"
            # Only an owner decision on this case keeps its title out. The
            # owner-answer record is not read here, so a title answered on an
            # earlier case is projected again; every automatic path reads the
            # record, which keeps Automatic off the title until Resume
            # (ADR-0108).
        ).fetchall()
        self._requeue_projection_work(
            rows, updated_at, PreparationTrigger.TITLE_RECOVERY
        )

    def _requeue_current_case_projections(
        self, updated_at: int, libraries: Collection[str] | None
    ) -> None:
        """Project every complete current case work again, in the caller's transaction.

        Confirming Automatic decides each current work from its outcome under
        the active generation, which is the outcome Preview showed: projection
        is content-addressed, so it reproduces the same outcome set (#1573).
        A library not among ``libraries`` is left alone: reopening its closed
        scan would refuse the save that adds it back, whose enrollment asks
        for its works (#2953). None reads the names from the stored settings,
        in the caller's transaction; without any, every library counts.
        """
        rows = self._connection.execute(
            _COMPLETE_CURRENT_CASE_WORK_SQL
            + _COMPLETE_CASE_WORK_WHERE_SQL
            + (
                "AND (NOT EXISTS (SELECT 1 FROM owner_settings) OR w.library_name IN "
                "(SELECT json_extract(library.value,'$.name') FROM owner_settings,"
                "json_each(owner_settings.document,'$.libraries') library))"
                if libraries is None
                else "AND w.library_name IN (SELECT value FROM json_each(?))"
            ),
            () if libraries is None else (json.dumps(sorted(libraries)),),
        ).fetchall()
        self._requeue_projection_work(
            rows, updated_at, PreparationTrigger.AUTOMATIC_CONFIRMED
        )

    def _requeue_projection_work(
        self,
        rows: list[tuple[str, str]],
        updated_at: int,
        trigger: PreparationTrigger,
    ) -> None:
        requeue_projection_work(self._connection, rows, updated_at, trigger)

    def _level_refill(self, action: PipelineAction) -> str | None:
        """The report to propose from again, when the level refills its fields.

        When the policy in force or a stored document cannot be read, the
        stage is retried as any stale one is, and meets the fault itself.
        """
        if (
            action.stage not in {"admission", "projection"}
            or action.proposal_set_id is None
        ):
            return None
        row = self._connection.execute(
            "SELECT document,report_id FROM proposal_sets WHERE proposal_set_id=?",
            (action.proposal_set_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            report = self._stored_report(row[1])
            changed = level_fills_changed(
                self._connection,
                report,
                self._current_resolved_metadata_policy(report.target.library),
                ProposalSet.from_json(row[0]),
                self._documents,
            )
        except (MetadataReportError, ValueError):
            return None
        return report.report_id if changed else None

    def _restart_metadata_policy_work(
        self,
        work_id: str,
        work_stage: str,
        report_id: str,
        updated_at: int,
    ) -> str:
        """Restart a work from its stored report, and return the stage chosen.

        A work restarts at proposal from `report_id`, or at extraction when it
        was extracting. A report that predates a write the product verified
        is never proposed from again: the work is read again from the library,
        as a fresh start rather than a scheduled search (ADR-0034, ADR-0102).
        """
        reread = False
        if work_stage != "extraction":
            item = self._connection.execute(
                "SELECT connection_name,library_name,item_id "
                "FROM review_preparation_work WHERE work_id=?",
                (work_id,),
            ).fetchone()
            reread = item is not None and self._predates_verified_write(
                item[0], item[1], item[2], report_id
            )
        restart_stage = (
            "extraction" if work_stage == "extraction" or reread else "proposal"
        )
        self._connection.execute(
            "UPDATE review_preparation_work SET stage=?,state='queued',attempt=0,"
            "recovery_attempt=0,report_id=?,proposal_set_id=NULL,review_case_id=NULL,"
            "recovery_source_report_id=CASE WHEN ?='extraction' THEN NULL "
            "ELSE recovery_source_report_id END,"
            "research_not_before=CASE WHEN ? THEN NULL ELSE research_not_before END,"
            "failure_code=NULL,failure_root=NULL,outcome=NULL,updated_at=? WHERE work_id=?",
            (
                restart_stage,
                None if restart_stage == "extraction" else report_id,
                restart_stage,
                reread,
                updated_at,
                work_id,
            ),
        )
        _join_latest_scan(self._connection, (work_id,))
        return restart_stage

    def _restart_for_changed_reading(
        self,
        lineage: tuple[str, str, str],
        report_id: str,
        updated_at: int,
        transition_id: str | None,
        *,
        reread_moved: bool = False,
    ) -> tuple[str | None, str]:
        """Prepare one work's stored report again because what reads it
        changed: a policy activation (`transition_id`) or a genre list change.

        Returns the work and what happened to it: `missing` with no work,
        `stale` for a work that moved on to another report of the book (it
        proposes that one under what reads it now), `restarted` for one sent
        back to proposal, or extraction when its report predates a verified
        write, and `kept` for one still extracting or researching, which
        reaches the change itself, or whose action is running.

        A running action could not settle on a work reset under it, so its
        work is restarted when the action settles: as one whose policy was
        replaced, or whose genre list reads its set otherwise
        (`_restart_under_current_policy`, ADR-0034 amendment 4).

        With `reread_moved` (a genre list change) a finished work whose report
        is not `report_id` is read again from the library instead, and is
        `restarted`: Library's current report came from a reading the work
        did not record, such as a one-off report command, and no scan is
        certain to prepare it again (#1347).
        """
        connection, library, item = lineage
        work = self._connection.execute(
            "SELECT work_id,stage,state,report_id FROM review_preparation_work "
            "WHERE connection_name=? AND library_name=? AND item_id=?",
            (connection, library, item),
        ).fetchone()
        if work is None:
            return None, "missing"
        work_id, stage, state, work_report = work
        moved = work_report != report_id and not (
            stage == "extraction" and work_report is None
        )
        if moved and (not reread_moved or stage == "provider"):
            outcome = "stale"
        elif state == "running":
            outcome = "kept"
        elif (
            moved
            or stage not in {"extraction", "provider"}
            or state
            in {
                "failed",
                "stale",
            }
        ):
            outcome = "restarted"
            if (
                self._restart_metadata_policy_work(
                    work_id, "extraction" if moved else stage, report_id, updated_at
                )
                == "extraction"
                != stage
            ):
                self._connection.execute(
                    _REQUEUE_SCAN_FOR_DISCOVERY_SQL,
                    (updated_at, updated_at, work_id, work_id, transition_id),
                )
        else:
            outcome = "kept"
        # A queued or discovering scan has yet to finish discovering its
        # library: it keeps that discovery, which leaves it processing,
        # rather than skipping or interrupting it. One whose discovery
        # failed is queued for another. Only a reopen moves the time past
        # the close and, as `_REOPEN_LATEST_SCAN_SQL`, starts no
        # rediscovery on the closed run's count: every work of the cohort
        # runs this, and an open scan keeps its count and never goes back
        # in time.
        self._connection.execute(
            _REDISCOVER_FAILED_LATEST_SCAN_SQL, (updated_at, updated_at, work_id)
        )
        self._connection.execute(
            "UPDATE review_preparation_scans SET state='processing',"
            "refresh_count=CASE WHEN state IN ('completed','completed_with_failures') "
            "THEN 0 ELSE refresh_count END,"
            "updated_at=CASE WHEN state IN ('completed','completed_with_failures') "
            "THEN "
            + _REOPENED_AT_SQL
            + " ELSE MAX(?,updated_at) END WHERE scan_id="
            + _LIBRARY_LATEST_SCAN_SQL
            + " AND state NOT IN ('queued','discovering')",
            (updated_at, updated_at, work_id),
        )
        return work_id, outcome
