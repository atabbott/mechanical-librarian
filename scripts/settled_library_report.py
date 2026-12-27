"""Aggregate-only settled-library report over copies of persisted state (#1238).

A workbench instrument, deliberately not part of the installed product: run it
from a checkout against COPIES of the stores an always-on install left once it
went quiet. It takes the cold-start report's arguments, writes nothing, and
prints one ``settled-library-report-v1`` JSON document to stdout. The
cold-start report it builds from the same reads is embedded unchanged under
``cold_start``, with the same ``generated_at``.

Beside it the report says whether the install is quiet and settled. Quiet
means nothing can still run by itself, even after another try answers or
fails: no scan, work, retry, delivery, reviewer request, cover answer, write
to the library or provider recovery job is due, apart from a finished work's
scheduled search, a kept case's retirement and the library poll. A write
that waits on what the copies do not hold, such as the library's next
answer, keeps both flags false. A failed work or a recovery job whose source
failed its last checks is tried again every day for ever, and so is a
cleanup a write owes (a retained cover's removal or a recovery file's
cleanup) that failed its three attempts, so
``quiescent_apart_from_daily_retries`` leaves those out. Settled also needs
every recovery job finished or given up and nothing waiting for the owner.
Without ``--recovery-database`` neither can be known and both are null.

It also counts, per library and medium, the books, the questions the owner is
asked, the automatic decisions by what they did, the automatic abstentions by
reason, the extraction failures, and how each provider lane ended.

The report holds configured connection, library and provider names, closed
codes, counts and epoch seconds only: never a title, author, path, file name,
item, report, case or member identifier, failure detail or provider access
time.

Usage:
    uv run python scripts/settled_library_report.py \
        (--config /copy/config.json | --environment /copy/environment.txt \
         | --bootstrap /copy/review-bootstrap.json) \
        --database /copy/application.sqlite3 \
        --catalogue /copy/catalogue.sqlite3 \
        [--mount-root books=/host/path/to/mount ...] \
        [--stage-timings /copy/stage-timings.json] \
        [--recovery-database /copy/provider-recovery.sqlite]
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TextIO, cast

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence.cover_considerations import (
    _STALE_COVER_DECISION_SQL,
)
from mechanical_librarian.adapters.persistence.cover_question_check import (
    cover_answer_owed,
)
from mechanical_librarian.adapters.persistence.field_effect_activity import (
    _OWNER_ACTION_COUNT_SQL,
)
from mechanical_librarian.adapters.persistence.field_effects import (
    readback_waiting_sql,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.adapters.persistence.provider_recovery import (
    ProviderRecoveryStoreError,
    SQLiteProviderRecoveryStore,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    _ANSWERING_ENDED_SQL,
    _FAILED_ANSWER_PACE_SQL,
    _FAILED_ANSWER_SQL,
    _UNREAD_WORK,
    _proposal_actionable,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _AUTOMATIC_EFFECT_HELD_SQL,
    _CURRENT_COVER_ATTENTION_AUTHORITY_SQL,
    _CURRENT_LIBRARY_FROM_SQL,
    _LATEST_VERIFIED_WRITE_SQL,
    _RETRIED_STALE_SQL,
    _RETRY_ROOM_SQL,
    _RETRY_ROUNDS_SQL,
    _REVIEW_ATTENTION_SQL,
    _STOPPED_WRITE_CURRENT_SQL,
    _STORED_COVER_ATTENTION_AUTHORITY_SQL,
)
from mechanical_librarian.adapters.persistence.schema import (
    _AUTOMATIC_POSTURE_SQL,
    _FIELD_EFFECT_DEFERRED_SQL,
    _FIELD_EFFECT_READY_STATES_SQL,
    _STOPPED_WRITE_WAITING_SQL,
)
from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    ReviewWebConfiguration,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.field_effects import GuardedApplicationError
from mechanical_librarian.bootstrap.composition import _bind_description_authority
from mechanical_librarian.domain.field_effect import (
    FIELD_EFFECT_RETRY_ROUNDS,
    FieldEffectError,
)
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    ProviderStatus,
    TargetDestination,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import canonical_target_fields
from mechanical_librarian.domain.provider_recovery import MAX_RECOVERY_ATTEMPT
from mechanical_librarian.domain.review_case import KEPT_CASE_SECONDS

# Direct execution puts scripts/ on sys.path; the test import resolves the
# report as the scripts namespace package.
try:
    from scripts import cold_start_report as cold_start
except ImportError:  # pragma: no cover - direct `python scripts/...` execution
    import cold_start_report as cold_start  # type: ignore[no-redef,import-not-found]  # reason: same module under both execution styles; only resolvable when scripts/ is sys.path[0]

SETTLED_LIBRARY_REPORT_SCHEMA = "settled-library-report-v1"

_MEDIA = ("audiobook", "ebook")
_PACKAGE_OUTCOMES = (
    "report_only",
    "evidence_only",
    "admitted",
    "superseded",
    "no_case",
    "retired",
)
_ELIGIBLE_OUTCOMES = ("admitted", "superseded", "no_case", "retired")
_DECISION_KINDS = (
    "keep",
    "ignore",
    "fill",
    "replace",
    "same_as_current",
    "unclassified",
)
_LANE_OUTCOMES = (
    "answered",
    "no_match",
    "throttled",
    "source_failure",
    "refused",
    "not_asked",
    "unknown",
)
_LANE_CLASS = {
    ProviderStatus.CANDIDATES.value: "answered",
    ProviderStatus.NO_MATCH.value: "no_match",
    ProviderStatus.RATE_LIMITED.value: "throttled",
    **{
        status.value: "source_failure"
        for status in (
            ProviderStatus.AUTHENTICATION,
            ProviderStatus.AUTHORIZATION,
            ProviderStatus.UNAVAILABLE,
            ProviderStatus.INCOMPLETE,
        )
    },
    **{
        status.value: "refused"
        for status in (
            ProviderStatus.MALFORMED,
            ProviderStatus.OVERSIZED,
            ProviderStatus.CANDIDATE_LIMIT_EXCEEDED,
            ProviderStatus.QUERY_LIMIT_EXCEEDED,
        )
    },
    **{
        status.value: "not_asked"
        for status in (
            ProviderStatus.DISABLED,
            ProviderStatus.INSUFFICIENT_INPUT,
            ProviderStatus.NOT_NEEDED,
        )
    },
}
# Recovery job rules, first match wins (#1238 contract S4), with the class
# each counts toward.
_RULE_CLASS = {
    "completed": "completed",
    "pending_generation": "will_run",
    "dormant": "waiting_for_owner",
    "scheduled": "will_run",
    "stale": "terminal",
    "ended_early": "terminal",
    "spent_requeued": "will_run",
    "spent_given_up": "terminal",
    "spent_pending": "will_run",
    "inconsistent": "inconsistent",
}
_REFUSED_CONDITIONS = ("tls", "authentication", "authorization")
_NO_RECOVERY = "no_recovery_database"
# Whether some writes run turns on state no copy holds: the library's
# answers, an in-memory wait or the owner's next step.
_LIVE_STATE = "write_readiness_needs_live_state"

# A package's medium, outcome and attention on the stored and live cover
# authority, as cold-start counts its works.
_MEDIA_SQL = (
    "SELECT ml.connection_name,ml.library_name,"
    + cold_start._MEDIUM_SQL
    + ",ml.outcome,count(*),"
    "SUM(CASE WHEN c.review_case_id IS NOT NULL AND "
    + _REVIEW_ATTENTION_SQL.replace(
        _CURRENT_COVER_ATTENTION_AUTHORITY_SQL, _STORED_COVER_ATTENTION_AUTHORITY_SQL
    )
    + " THEN 1 ELSE 0 END),"
    "SUM(CASE WHEN c.review_case_id IS NOT NULL AND "
    + _REVIEW_ATTENTION_SQL
    + " THEN 1 ELSE 0 END) "
    + _CURRENT_LIBRARY_FROM_SQL
    + " GROUP BY 1,2,3,4"
)
_SCANS_SQL = (
    "SELECT connection_name,library_name,state,count(*),MIN(requested_at) "
    "FROM review_preparation_scans GROUP BY 1,2,3"
)
# A library whose scan had closed when a save gave it a source. The next start,
# the supervisor or Resume scans it for the new source (#1495).
_GIVEN_A_SOURCE_SQL = (
    "SELECT connection_name,library_name,1 "
    "FROM review_preparation_scans WHERE source_added=1 GROUP BY 1,2"
)
_WORK_STATES_SQL = (
    "SELECT connection_name,library_name,state,count(*) "
    "FROM review_preparation_work GROUP BY 1,2,3"
)
# A failed work discovery recorded for an item it could not read: no file,
# unreadable, oversized or an audiobook of too many files. It stays failed
# until the owner changes the item, and no pass claims it, whatever its
# `failed_retry_at` (`_record_unread_items`, #2913).
_UNREAD_FAILURE_SQL = (
    "("
    + " OR ".join(
        f"(work.failure_code='{code}' AND work.failure_root "
        + ("IS NULL)" if root is None else f"='{root}')")
        for state, code, root in _UNREAD_WORK.values()
        if state == "failed"
    )
    + ")"
)
# A failed work's medium is its report's, when it has one; the library's
# configured medium otherwise. One waits for the owner when only the owner
# can have it tried again: a refused key or setting (no retry time) or an
# item discovery could not read.
_FAILED_WORKS_SQL = (
    "SELECT work.connection_name,work.library_name,work.stage,"
    "CASE WHEN mr.report_id IS NULL THEN NULL ELSE "
    + cold_start._MEDIUM_SQL
    + "END,work.failure_code,(work.failed_retry_at IS NULL OR "
    + _UNREAD_FAILURE_SQL
    + "),"
    "work.failure_count>=5,work.failure_root GLOB 'track_*',count(*) "
    "FROM review_preparation_work work "
    "LEFT JOIN metadata_reports mr ON mr.report_id=work.report_id "
    "WHERE work.state='failed' GROUP BY 1,2,3,4,5,6,7,8"
)
# Works prepared to an end, finished or failed, that a verified cover write or
# an admitted book link marked (`mark_preparation_work_fresh`): the next
# discovery prepares each afresh whatever its failure waits for, and nothing
# else says so. A work in any other state is counted by its state.
_MARKED_WORKS_SQL = (
    "SELECT connection_name,library_name,count(*) FROM review_preparation_work "
    "WHERE refresh_requested=1 AND state IN ('complete','failed') GROUP BY 1,2"
)
_RESEARCH_SQL = (
    "SELECT connection_name,library_name,count(*),"
    "SUM(research_not_before<=?),MIN(CASE WHEN research_not_before>? "
    "THEN research_not_before END) FROM review_preparation_work "
    "WHERE state='complete' AND research_not_before IS NOT NULL GROUP BY 1,2"
)
_OUTBOX_SQL = (
    "SELECT connection_name,library_name,count(*) FROM provider_recovery_outbox "
    "WHERE delivered_at IS NULL GROUP BY 1,2"
)
# Pending description work maps to its library as the runtime's own read does.
_DESCRIPTION_REQUESTS_SQL = (
    "SELECT c.connection_name,c.library_name,count(*) "
    "FROM description_preparation_pending p JOIN current_review_case_lineages c "
    "ON c.review_case_id=p.review_case_id GROUP BY 1,2"
)
_REVIEWER_REQUESTS_SQL = (
    "SELECT count(*) FROM description_advice_attempts "
    "WHERE state IN ('requested','running')"
)
_CONDITIONS_SQL = (
    "SELECT connection_name,code,state FROM review_preparation_connection_conditions "
    "WHERE state IN ('paused','checking')"
)
_PAUSED_SQL = "SELECT paused FROM review_preparation_owner_control WHERE singleton=1"
# The work of package `ml`, prepared to its end: the only state in which
# discovery reads the work's cover comparison (`_reconcile_discovered_work`).
# A work in any other state is counted by that state.
_FINISHED_WORK_JOIN_SQL = (
    "JOIN review_preparation_work work "
    "ON work.connection_name=ml.connection_name "
    "AND work.library_name=ml.library_name AND work.item_id=ml.item_id "
    "AND work.state='complete' "
)
# Each finished work's current cover comparison whose reviewer answer failed
# and that the owner has not decided (#2289), with its proposal set and
# whether the answer's pace asks it again at all. Bound to `_END_OF_TIME` as
# `:now`, the pace's hours always pass, leaving its limit: five failed attempts
# in a row under one reviewer, a copied failure counting none (#2292).
_COVER_ANSWERS_SQL = (
    "SELECT ml.connection_name,ml.library_name,ml.proposal_set_id,"
    + _FAILED_ANSWER_PACE_SQL
    + " FROM current_review_packages ml "
    + _FINISHED_WORK_JOIN_SQL
    + "JOIN current_cover_considerations pointer "
    "ON pointer.review_case_id=ml.review_case_id "
    "JOIN cover_considerations consideration "
    "ON consideration.consideration_id=pointer.consideration_id "
    "WHERE " + _FAILED_ANSWER_SQL
)
_END_OF_TIME = 2**63 - 1
# Each finished work whose current cover comparison was made while a source
# was still answering, now that none is (`_ANSWERING_ENDED_SQL`, #2268). A
# copy comes from a stopped install, where no source answers, so the live
# test reads every comparison inactive, as the read-only connection binds it.
_COVER_CHECKS_SQL = (
    "SELECT ml.connection_name,ml.library_name,ml.review_case_id,"
    "ml.proposal_set_id FROM current_review_packages ml "
    + _FINISHED_WORK_JOIN_SQL
    + "JOIN current_cover_considerations pointer "
    "ON pointer.review_case_id=ml.review_case_id "
    "JOIN cover_considerations consideration "
    "ON consideration.consideration_id=pointer.consideration_id "
    "WHERE " + _ANSWERING_ENDED_SQL
)
# Each current case kept for a recent write (#1523), by its work.
_KEPT_SQL = (
    "SELECT pointer.connection_name,pointer.library_name,pointer.item_id "
    "FROM current_review_case_lineages pointer "
    "JOIN review_case_transitions transition "
    "ON transition.transition_id=pointer.transition_id "
    "WHERE pointer.outcome IN ('admitted','superseded') "
    "AND transition.reason='recent_write'"
)
_LAST_ACCESS_SQL = (
    "SELECT ml.connection_name,ml.library_name,"
    "MAX(json_extract(provider.value,'$.accessed_at')) "
    "FROM current_review_packages ml "
    "JOIN metadata_reports mr ON mr.report_id=ml.report_id,"
    "json_each(mr.document,'$.providers') provider GROUP BY 1,2"
)
# Every decision on a current case, marked latest when no later policy
# generation decided the same field; a latest candidate carries its case's
# report and proposal set so its effect can be named.
_DECISIONS_SQL = (
    "SELECT ml.connection_name,ml.library_name,decision.destination,"
    "json_extract(decision.document,'$.outcome'),"
    "json_extract(decision.document,'$.candidate_id'),"
    + cold_start.LATEST_AUTOMATIC_DECISION_SQL
    + " AS latest,"
    "CASE WHEN json_extract(decision.document,'$.outcome')='candidate' "
    "THEN mr.document END,"
    "CASE WHEN json_extract(decision.document,'$.outcome')='candidate' "
    "THEN ps.document END "
    "FROM automatic_decisions decision "
    "JOIN current_review_packages ml ON ml.review_case_id=decision.review_case_id "
    "JOIN review_cases rc ON rc.review_case_id=ml.review_case_id "
    "JOIN metadata_reports mr ON mr.report_id=rc.report_id "
    "JOIN proposal_sets ps ON ps.proposal_set_id=rc.proposal_set_id"
)
# Each current case's latest shadow outcome set for its own report and
# proposal set, and that set's abstentions.
_ABSTENTIONS_SQL = (
    "SELECT ml.connection_name,ml.library_name,"
    + cold_start._MEDIUM_SQL
    + ",json_extract(outcome.value,'$.destination'),"
    "json_extract(outcome.value,'$.reason_code'),"
    "json_extract(outcome.value,'$.policy_destination')='automatic',count(*) "
    "FROM current_review_packages ml "
    "JOIN review_cases rc ON rc.review_case_id=ml.review_case_id "
    "JOIN metadata_reports mr ON mr.report_id=rc.report_id "
    "JOIN shadow_decision_outcomes shadow ON shadow.outcome_set_id=("
    "SELECT latest.outcome_set_id FROM shadow_decision_outcomes latest "
    "WHERE latest.review_case_id=rc.review_case_id "
    "AND latest.report_id=rc.report_id "
    "AND latest.proposal_set_id=rc.proposal_set_id "
    "ORDER BY latest.evaluated_at DESC,latest.outcome_set_id DESC LIMIT 1),"
    "json_each(shadow.document,'$.outcomes') outcome "
    "WHERE json_extract(outcome.value,'$.disposition')='abstention' "
    "GROUP BY 1,2,3,4,5,6"
)
# A spent member: failed at its fifth attempt, or queued or running at it,
# which the next claim fails before anything else
# (`_terminalize_exhausted_jobs`). A copy comes from a stopped install, so a
# running member is a try the stop interrupted, its lease spent by the time
# the app starts again.
_SPENT_SQL = "(j.attempt>=5 AND j.state IN ('failed','queued','running'))"
# Whether another member of the job's scope is queued or running below its
# fifth attempt: one that keeps a claim of the scope from finding nothing.
_SCOPE_ACTIVE_SQL = (
    "EXISTS (SELECT 1 FROM provider_recovery_jobs active "
    "WHERE active.connection=j.connection AND active.adapter=j.adapter "
    "AND active.scope=j.scope AND active.generation=j.generation "
    "AND active.attempt<5 AND active.state IN ('queued','running'))"
)


def _in_cohort(job: str) -> str:
    """Whether `job` is in the cohort of `owner`, the claimed scope."""
    return (
        f"{job}.cohort_epoch=owner.cohort_epoch "
        f"AND {job}.enrollment_ordinal<=owner.cohort_cutoff"
    )


# The claim that holds the job's provider: its checking or fanout scope. A
# provider has at most one (`claim_one`).
_OWNER_SQL = (
    "SELECT 1 FROM provider_recovery_health owner "
    "WHERE owner.connection=j.connection AND owner.adapter=j.adapter "
    "AND owner.generation=j.generation AND owner.state IN ('checking','fanout')"
)
# Whether the owner's cohort still has a member to try: queued, or running
# a try the stop interrupted, below its fifth attempt.
_COHORT_LEFT_SQL = (
    "EXISTS (SELECT 1 FROM provider_recovery_jobs member "
    "WHERE member.connection=owner.connection AND member.adapter=owner.adapter "
    "AND member.generation=owner.generation AND "
    + _in_cohort("member")
    + " AND member.attempt<5 AND member.state IN ('queued','running'))"
)
# Whether the job is in its claim's cohort and the runner never tries it
# again, whatever the cohort's tries do. Once they all answer,
# `finish_fanout` gives it up. A failed try leaves its scope waiting, and the
# job to a later fanout, while another member of the scope is still queued; a
# throttled member queues itself again (`interrupt_fanout`,
# `complete_canary_failure`). Otherwise the scope is exhausted at its
# attempt, a failed canary first moving it one attempt on, and only the last
# attempt queues the job again.
# With nothing left to try, a fanout gives it up at once; a checking scope
# leaves it to its own scope.
_COHORT_SPENT_SQL = (
    "EXISTS ("
    + _OWNER_SQL
    + " AND "
    + _in_cohort("j")
    + " AND CASE WHEN "
    + _COHORT_LEFT_SQL
    + " THEN (h.attempt<:last-1 OR (owner.state='fanout' AND h.attempt<:last)) "
    "AND NOT " + _SCOPE_ACTIVE_SQL + " ELSE owner.state='fanout' END)"
)
# Whether the claim closes the job's scope with its cohort: the scope holds a
# member of the cohort, and the claim is a fanout or a checking scope with a
# member to try. Its answers then queue the scope's spent members outside
# the cohort again (`finish_fanout`).
_CLAIM_CLOSES_SCOPE_SQL = (
    "EXISTS ("
    + _OWNER_SQL
    + " AND (owner.state='fanout' OR "
    + _COHORT_LEFT_SQL
    + ") AND EXISTS (SELECT 1 FROM provider_recovery_jobs member "
    "WHERE member.connection=j.connection AND member.adapter=j.adapter "
    "AND member.scope=j.scope AND member.generation=j.generation AND "
    + _in_cohort("member")
    + "))"
)
# The recovery job rules (#1238 contract S4, A1 and A5), first match wins.
# `h` is the job's own scope health in the job's generation; `:last` the last
# recovery attempt.
_RECOVERY_RULES_SQL = (
    "SELECT j.connection,j.adapter,j.target_connection,j.library,CASE "
    "WHEN j.state='complete' THEN 'completed' "
    "WHEN j.generation<:generation THEN 'pending_generation' "
    # A store holding a newer generation than the settings is refused.
    "WHEN j.generation>:generation THEN 'inconsistent' "
    "WHEN h.state='dormant' OR (" + _SPENT_SQL + " AND EXISTS ("
    "SELECT 1 FROM provider_recovery_health dormant "
    "WHERE dormant.connection=j.connection AND dormant.adapter=j.adapter "
    "AND dormant.generation=j.generation AND dormant.state='dormant')) "
    "THEN 'dormant' "
    "WHEN j.state IN ('queued','running') AND NOT " + _SPENT_SQL + " "
    "AND h.state IN ('waiting','checking','fanout') THEN 'scheduled' "
    "WHEN j.state='stale' THEN 'stale' "
    "WHEN j.state='failed' AND j.attempt<5 THEN 'ended_early' "
    # The scope `_terminalize_exhausted_jobs` queues spent members again for.
    "WHEN " + _SPENT_SQL + " AND (h.state='recovered' OR "
    "(h.state IN ('waiting','exhausted') AND h.attempt=:last)) "
    "AND NOT " + _SCOPE_ACTIVE_SQL + " AND NOT EXISTS ("
    "SELECT 1 FROM provider_recovery_health owner "
    "WHERE owner.connection=j.connection AND owner.adapter=j.adapter "
    "AND owner.generation=j.generation "
    "AND owner.state IN ('checking','fanout','dormant')) THEN 'spent_requeued' "
    # Given up: the runner never tries it again, whatever the tries it waits
    # on do (contract A6). Outside a claim that closes its scope, an
    # exhausted scope below the last attempt is never claimed again; a
    # waiting one, or a checking one whose claim the stop interrupted, with
    # nothing to claim is exhausted at its next claim at the same attempt
    # (`complete_missing_jobs`), so none of them queues it again.
    "WHEN " + _SPENT_SQL + " AND (" + _COHORT_SPENT_SQL + " OR (h.attempt<:last "
    "AND NOT " + _CLAIM_CLOSES_SCOPE_SQL + " "
    "AND (h.state='exhausted' OR (h.state IN ('waiting','checking') AND NOT "
    + _SCOPE_ACTIVE_SQL
    + ")))) THEN 'spent_given_up' "
    "WHEN " + _SPENT_SQL + " THEN 'spent_pending' "
    "ELSE 'inconsistent' END,"
    "COALESCE(h.attempt=:last,0),count(*) "
    "FROM provider_recovery_jobs j LEFT JOIN provider_recovery_health h "
    "ON h.connection=j.connection AND h.adapter=j.adapter AND h.scope=j.scope "
    "AND h.generation=j.generation GROUP BY 1,2,3,4,5,6 ORDER BY 1,2,3,4,5,6"
)
_DAILY_RULES = frozenset({"scheduled", "spent_requeued", "spent_pending"})
# An automatic write waits outside the Automatic posture, which only the
# owner's Turn on Automatic restores (`activate_qualified_automatic`), or
# while Automatic is paused or suspended for its decision's lane, which only
# the owner's Resume automatic decisions or Recover lifts
# (`AutomaticSafetyControls`); a suspension never clears by itself.
# `_FIELD_EFFECT_DEFERRED_SQL` defers a ready plan for either (#2338), and
# `_STOPPED_WRITE_BLOCKED_SQL` holds a stopped write for the second, each
# under its own guard of a malformed document.
_AUTOMATIC_ORIGIN_SQL = (
    "json_extract(effect.document,'$.plan.authority.origin')='automatic_policy'"
)
_AUTOMATIC_DEFERRED_TERM_SQL = (
    "("
    + _AUTOMATIC_ORIGIN_SQL
    + " AND (NOT "
    + _AUTOMATIC_POSTURE_SQL
    + " OR "
    + _AUTOMATIC_EFFECT_HELD_SQL
    + "))"
)


def _guarded(term: str) -> str:
    """`term` over a well-formed effect document; a malformed one is false."""
    return (
        "(CASE WHEN json_valid(effect.document) THEN COALESCE("
        + term
        + ",0) ELSE 0 END)"
    )


_AUTOMATIC_OFF_SQL = _guarded(
    "(" + _AUTOMATIC_ORIGIN_SQL + " AND NOT " + _AUTOMATIC_POSTURE_SQL + ")"
)
_AUTOMATIC_READY_HELD_SQL = _guarded(
    "(" + _AUTOMATIC_ORIGIN_SQL + " AND " + _AUTOMATIC_EFFECT_HELD_SQL + ")"
)
# The library's refusals the scheduler records as suspensions of a field.
_REFUSALS = frozenset({"insufficient_permission", "field_unavailable"})
# A stopped write held by the library's refusal of its field, or of the
# subtitle it carries, as `_STOPPED_WRITE_BLOCKED_SQL` pairs them, while its
# connection has no suspension: the population the scheduler asks about by
# itself (`next_refused_field_effect_writes`, #2454). On each idle walk, at
# most every ten minutes and whether or not writes are paused, it asks the
# library about each such field through one of its stopped writes, and
# `allowed` lifts the refusal (`_ask_refused_fields`), so the write is
# machine work. While its connection has any suspension the scheduler does
# not ask about the field: a lost connection's probe
# (`_observe_waiting_connections`) asks about the probed item's field and
# clears both suspensions on `allowed`, so the write may go again, and it
# stays `held`, as it does under any other connection hold.
_CONNECTION_LOST_SQL = (
    "EXISTS (SELECT 1 FROM field_effect_suspensions lost "
    "WHERE lost.scope='connection' AND lost.connection_name=effect.connection_name)"
)
_LIBRARY_REFUSED_SQL = (
    "EXISTS (SELECT 1 FROM field_effect_suspensions suspension "
    "WHERE suspension.connection_name=effect.connection_name "
    "AND suspension.scope='destination' AND suspension.reason IN ("
    + ",".join(f"'{reason}'" for reason in sorted(_REFUSALS))
    + ") AND (suspension.destination=effect.destination "
    "OR (suspension.destination='subtitle' "
    "AND json_extract(effect.document,'$.plan.subtitle_companion') IS NOT NULL))) AND NOT "
    + _CONNECTION_LOST_SQL
)
# Each write plan the field-effect scheduler still holds, by what it does
# next, through the scheduler's own predicates. A read-back waiting for its
# lost connection is probed each pass (`_observe_waiting_connections`); an
# interrupted plan or a pending action is taken by restart recovery
# (`pending_field_effect_plan_ids`, `pending_field_effect_action_plan_ids`);
# a ready plan not deferred is the next claim (`next_field_effect_plan_id`);
# a stopped write with rounds and room left is revived once its wait has
# passed unless something holds it (`revive_due_field_effect_retries`,
# Activity's retry count). What only the owner lifts is named first: a
# ready automatic plan the deferral passes by for Automatic's posture or
# safety (#2338) is `automatic_off` or `safety_held`, not `deferred`.
_WRITE_PLANS_SQL = (
    "SELECT effect.connection_name,effect.library_name,CASE WHEN "
    + readback_waiting_sql("effect")
    + " THEN 'waiting_for_target' "
    "WHEN effect.state IN ('claimed','applying','reconciling') OR EXISTS ("
    "SELECT 1 FROM field_effect_actions action WHERE action.plan_id=effect.plan_id "
    "AND action.state IN ('pending','claimed')) THEN 'interrupted' "
    "WHEN effect.state IN "
    + _FIELD_EFFECT_READY_STATES_SQL
    + " THEN CASE WHEN "
    + _AUTOMATIC_OFF_SQL
    + " THEN 'automatic_off' WHEN "
    + _AUTOMATIC_READY_HELD_SQL
    + " THEN 'safety_held' WHEN "
    + _FIELD_EFFECT_DEFERRED_SQL
    + " THEN 'deferred' ELSE 'ready' END WHEN "
    + _RETRIED_STALE_SQL
    + " AND "
    + _STOPPED_WRITE_CURRENT_SQL
    + " AND "
    + _RETRY_ROUNDS_SQL
    + "<? AND "
    + _RETRY_ROOM_SQL
    + " THEN CASE WHEN "
    + _AUTOMATIC_EFFECT_HELD_SQL
    + " THEN 'safety_held' WHEN "
    + _LIBRARY_REFUSED_SQL
    + " THEN 'library_refused' WHEN "
    + _STOPPED_WRITE_WAITING_SQL
    + " THEN 'held' ELSE 'retrying' END END,count(*) "
    "FROM field_effects effect GROUP BY 1,2,3"
)
# The writes that stopped for the owner, as Activity counts them, by library.
_WRITES_STOPPED_SQL = (
    _OWNER_ACTION_COUNT_SQL.replace(
        "SELECT count(*) FROM",
        "SELECT effect.connection_name,effect.library_name,count(*) FROM",
        1,
    )
    + " GROUP BY 1,2"
)
# Cleanups a write owes, by whether they are daily retries
# (`pending_field_effect_cleanups`, `pending_retained_cover_removals`). A
# recovery-bytes cleanup or a retained-cover removal out of its three
# attempts is due again `CLEANUP_RETRY_SECONDS` after its last failure, for
# as long as it keeps failing, so it is daily whether or not its day has
# passed (#1418, #2211).
# One a kept restore point withholds is counted as well: the server deletes
# the restore point by itself 30 days after its newest copy, and the copies
# need not hold its lists.
_WRITE_CLEANUPS_SQL = (
    "SELECT effect.connection_name,effect.library_name,cleanup.daily,count(*) FROM ("
    "SELECT plan_id,attempt>=3 AS daily FROM field_effect_cleanups "
    "WHERE state='pending' "
    "UNION ALL SELECT plan_id,attempt>=3 FROM retained_cover_removals "
    "WHERE state='pending') cleanup "
    "JOIN field_effects effect ON effect.plan_id=cleanup.plan_id GROUP BY 1,2,3"
)
_WRITES_PAUSED_SQL = "SELECT paused FROM field_effect_control WHERE singleton=1"
_PAGE = 100


def _decision_kind(
    destination: str,
    outcome: object,
    candidate_id: object,
    report_document: object,
    proposal_document: object,
) -> str:
    """Name what one latest automatic decision does to its field.

    A candidate fills a field its case's report holds no value in and replaces
    one it does, unless the proposal assessed the candidate as the value the
    field already holds.
    """
    if outcome == "keep_current":
        return "keep"
    if outcome == "ignore":
        return "ignore"
    try:
        target = TargetDestination(destination)
    except ValueError:
        return "unclassified"
    if outcome != "candidate" or type(report_document) is not str:
        return "unclassified"
    if type(proposal_document) is str:
        for result in cast(
            "list[dict[str, object]]", json.loads(proposal_document)["results"]
        ):
            for alternative in cast(
                "list[dict[str, object]]", result.get("alternatives", [])
            ):
                if (
                    alternative.get("alternative_id") == candidate_id
                    and alternative.get("assessment") == "preserves_target"
                ):
                    return "same_as_current"
    report = MetadataReport.from_json(report_document)
    field = canonical_target_fields(report.target.fields)[target]
    return "replace" if field.state is TargetFieldState.VALUE else "fill"


def _decision_rows(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    """(connection, library, destination, kind, count) per decision kind.

    A decision an earlier policy generation recorded on the same field is
    counted as `earlier`.
    """
    counts: Counter[tuple[object, object, str, str]] = Counter()
    for row in connection.execute(_DECISIONS_SQL).fetchall():
        destination = cast("str", row[2])
        kind = (
            _decision_kind(destination, row[3], row[4], row[6], row[7])
            if row[5]
            else "earlier"
        )
        counts[(row[0], row[1], destination, kind)] += 1
    return [(*key, count) for key, count in sorted(counts.items(), key=str)]


def _cover_answer_rows(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    """(connection, library, paced, count) of failed cover answers.

    A paced answer is asked again by itself; one past its limit only by a
    reviewer save or Scan now. A kept case asks no advice, so neither asks
    its answer again and it is not counted.
    """
    counts: Counter[tuple[object, object, bool]] = Counter()
    for name, library, proposal_set_id, paced in connection.execute(
        _COVER_ANSWERS_SQL, {"now": _END_OF_TIME}
    ).fetchall():
        if _proposal_actionable(connection, proposal_set_id):
            counts[(name, library, bool(paced))] += 1
    return [(*key, count) for key, count in sorted(counts.items(), key=str)]


def _cover_check_rows(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    """(connection, library, count) of the chosen covers whose check waited on
    a comparison made while a source answered (#2268).

    Discovery projects such a work again (`_cover_check_waits`), which
    compares its cover once more and runs the check, when the case may owe
    the check a chosen cover (`cover_answer_owed`) and its proposal set has
    anything actionable. Discovery does so only with the live replay
    reference, which a composed cover service binds; it is not in a copy, so
    every such case is counted (conservative).
    """
    counts: Counter[tuple[object, object]] = Counter()
    for name, library, review_case_id, proposal_set_id in connection.execute(
        _COVER_CHECKS_SQL
    ).fetchall():
        if cover_answer_owed(connection, review_case_id) and _proposal_actionable(
            connection, proposal_set_id
        ):
            counts[(name, library)] += 1
    return [(*key, count) for key, count in sorted(counts.items(), key=str)]


def _kept_rows(connection: sqlite3.Connection) -> list[tuple[object, ...]]:
    """(connection, library, count, first retirement) of kept cases.

    A case kept for a recent write goes back to admission, which retires it,
    at the first discovery once its work's latest verified write is 30 days
    old (#1523).
    """
    retirements: dict[tuple[object, object], list[int]] = {}
    for name, library, item in connection.execute(_KEPT_SQL).fetchall():
        (written,) = connection.execute(
            _LATEST_VERIFIED_WRITE_SQL, (name, library, item)
        ).fetchone()
        retirements.setdefault((name, library), []).append(
            (written or 0) + KEPT_CASE_SECONDS
        )
    return [
        (*key, len(times), min(times))
        for key, times in sorted(retirements.items(), key=str)
    ]


class _CoverCheckNotHeld(RuntimeError):
    """The owner's cover check, which reads the live cover rules and the
    picture's file: the copies hold neither."""


def _cover_check_not_held(_document: str, _artifact_id: str | None) -> None:
    raise _CoverCheckNotHeld


# The library a decision's case belongs to, as authority reads it.
_CASE_LIBRARY_SQL = (
    "SELECT connection_name,library_name FROM current_review_case_lineages "
    "WHERE review_case_id=?"
)


def _unpermitted(
    repository: SQLiteMetadataReportRepository,
    connection: str,
    library: str,
    destination: str,
) -> bool:
    """Whether the library's field lacks the owner's consent, as the
    scheduler reads it. A storage fault is raised."""
    try:
        repository.current_field_effect_consent(connection, library, destination)
    except FieldEffectError as error:
        if error.code == "persistence":
            raise
        return error.code == "consent"
    return False


def _write_decision_rows(
    repository: SQLiteMetadataReportRepository,
) -> list[tuple[object, ...]]:
    """(connection, library, class, count) of the decisions the field-effect
    scheduler would plan, read as it reads them.

    It pages `pending_field_effect_decision_documents`, binds each decision
    to its case (`PersistedFieldEffectAuthority`) and plans it only where its
    library is served and its library and field hold a current consent
    (`ContinuousGuardedApplication._schedule_decision`). A decision without
    one waits for the owner's permission. One whose field the library refused
    is `refused`: unless a plan its lost connection released carries it, the
    scheduler asks the library again on each walk, and every refusal it
    records moves the database on, so an unsolicited walk, which starts once
    ten minutes have passed since the last one ended, asks again about every
    ten minutes. A cover decision whose case is no longer current is
    `retiring`: the scheduler's next walk retires it, consented or not
    (`retire_stale_cover_decision`). One on a current case binds but for the
    owner's cover check, which stands on the live cover rules and the
    picture's file, which the copies do not hold: without its library's
    consent to write covers it is `unpermitted`, since it writes nothing
    whether the check holds or not (#2913), though the live rules may retire
    it instead; with it, it stays `unresolved`,
    as does any other the report cannot bind. Both are counted for no
    library. One it
    cannot read stops the walk there, as it stops the scheduler's. A storage
    fault is raised, as the scheduler raises it.
    """
    authority = PersistedFieldEffectAuthority(repository)
    counts: Counter[tuple[object, object, str]] = Counter()
    cursor: tuple[int, str] | None = None
    while True:
        documents = repository.pending_field_effect_decision_documents(_PAGE, cursor)
        for document in documents:
            try:
                decision = ContinuousGuardedApplication._decision(document)
            except (FieldEffectError, ValueError):
                counts[(None, None, "unresolved")] += 1
                return [(*key, count) for key, count in sorted(counts.items(), key=str)]
            cursor = (decision.occurred_at, decision.decision_id)
            if type(decision) is HumanDecision and decision.application != "apply":
                continue
            try:
                snapshot = authority.resolve(decision)
            except (FieldEffectError, GuardedApplicationError, ValueError) as error:
                if getattr(error, "code", None) == "persistence":
                    raise
                lineage = (
                    repository._connection.execute(
                        _CASE_LIBRARY_SQL, (decision.review_case_id,)
                    ).fetchone()
                    if isinstance(error.__cause__, _CoverCheckNotHeld)
                    else None
                )
                if lineage is not None and _unpermitted(
                    repository, lineage[0], lineage[1], decision.destination
                ):
                    counts[(lineage[0], lineage[1], "unpermitted")] += 1
                    continue
                retiring = (
                    decision.destination == "cover"
                    and not repository._review_case_accepts_authority(
                        decision.review_case_id
                    )
                    and repository._connection.execute(
                        _STALE_COVER_DECISION_SQL, (decision.decision_id,)
                    ).fetchone()
                    is not None
                )
                counts[(None, None, "retiring" if retiring else "unresolved")] += 1
                continue
            key = (snapshot.connection, snapshot.library)
            try:
                repository.current_field_effect_consent(*key, snapshot.destination)
            except FieldEffectError as error:
                if error.code == "persistence":
                    raise
                counts[
                    (*key, "unpermitted" if error.code == "consent" else "unresolved")
                ] += 1
                continue
            refused = (
                repository.field_effect_capability_suspension(
                    snapshot.connection, snapshot.destination
                )
                in _REFUSALS
                and repository.field_effect_connection_replan(decision.decision_id)
                is None
            )
            counts[(*key, "refused" if refused else "pending")] += 1
        if len(documents) < _PAGE:
            return [(*key, count) for key, count in sorted(counts.items(), key=str)]


def settled_snapshot(
    connection: sqlite3.Connection,
    generated_at: int,
    review: ReviewWebConfiguration | None = None,
) -> dict[str, object]:
    """Read every aggregate the cold-start report lacks in one read transaction.

    `review` binds the description settings the app binds, which the
    scheduler's pending read consults.
    """
    rows = cold_start._rows
    # Bound outside the transaction, as the app binds it once at start.
    repository = SQLiteMetadataReportRepository(connection)
    _bind_description_authority(repository, review)
    repository._cover_considerations.require_owner_cover = _cover_check_not_held
    connection.execute("BEGIN")
    try:
        return {
            "media": rows(connection, _MEDIA_SQL, (None, None)),
            "scans": rows(connection, _SCANS_SQL),
            "work_states": rows(connection, _WORK_STATES_SQL),
            "failed_works": rows(connection, _FAILED_WORKS_SQL),
            "marked_works": rows(connection, _MARKED_WORKS_SQL),
            "given_a_source": rows(connection, _GIVEN_A_SOURCE_SQL),
            "research": rows(connection, _RESEARCH_SQL, (generated_at, generated_at)),
            "outbox": rows(connection, _OUTBOX_SQL),
            "description_requests": rows(connection, _DESCRIPTION_REQUESTS_SQL),
            "reviewer_requests": rows(connection, _REVIEWER_REQUESTS_SQL),
            "conditions": rows(connection, _CONDITIONS_SQL),
            "paused": rows(connection, _PAUSED_SQL),
            "last_access": rows(connection, _LAST_ACCESS_SQL),
            "decisions": _decision_rows(connection),
            "abstentions": rows(connection, _ABSTENTIONS_SQL),
            "cover_answers": _cover_answer_rows(connection),
            "cover_checks": _cover_check_rows(connection),
            "kept": _kept_rows(connection),
            "write_plans": rows(
                connection, _WRITE_PLANS_SQL, (FIELD_EFFECT_RETRY_ROUNDS,)
            ),
            "writes_stopped": rows(connection, _WRITES_STOPPED_SQL),
            "write_cleanups": rows(connection, _WRITE_CLEANUPS_SQL),
            "writes_paused": rows(connection, _WRITES_PAUSED_SQL),
            "write_decisions": _write_decision_rows(repository),
        }
    finally:
        connection.execute("COMMIT")


def _read_settlement(path: Path, generation: int) -> dict[str, object]:
    """Classify every recovery job and read the store's own activity reads."""
    try:
        store = SQLiteProviderRecoveryStore.open(path, read_only=True)
    except ProviderRecoveryStoreError as error:
        raise SystemExit("--recovery-database is unreadable") from error
    try:
        activity = store.activity_snapshot()
        throttling = store.throttling_snapshot()
    except ProviderRecoveryStoreError as error:
        raise SystemExit("--recovery-database is unreadable") from error
    finally:
        store.close()
    connection = cold_start._open_read_only(path)
    try:
        connection.execute("BEGIN")
        try:
            rules = [
                tuple(row)
                for row in connection.execute(
                    _RECOVERY_RULES_SQL,
                    {"generation": generation, "last": MAX_RECOVERY_ATTEMPT},
                ).fetchall()
            ]
        finally:
            connection.execute("COMMIT")
    except sqlite3.Error as error:
        raise SystemExit("--recovery-database is unreadable") from error
    finally:
        connection.close()
    return {
        "generation": generation,
        "rules": rules,
        "activity": list(activity),
        "throttling": list(throttling),
    }


def _settlement(settlement: dict[str, object]) -> dict[str, object]:
    """Count recovery jobs by rule and class, with the store's own reads."""
    rules = cast("list[tuple[object, ...]]", settlement["rules"])
    by_rule: Counter[str] = Counter()
    daily = 0
    for *_, rule, is_daily, count in rules:
        by_rule[cast("str", rule)] += cast("int", count)
        daily += cast("int", count) if is_daily and rule in _DAILY_RULES else 0
    jobs = Counter[str]()
    for rule, count in by_rule.items():
        jobs[_RULE_CLASS[rule]] += count
    return {
        "generation": settlement["generation"],
        "jobs": {
            "total": by_rule.total(),
            **{
                name: jobs[name]
                for name in (
                    "completed",
                    "terminal",
                    "will_run",
                    "waiting_for_owner",
                    "inconsistent",
                )
            },
            "will_run_daily": daily,
        },
        "by_rule": {rule: by_rule[rule] for rule in _RULE_CLASS},
        "groups": [
            {
                "provider": provider,
                "adapter": adapter,
                "connection": target,
                "library": library,
                "rule": rule,
                "daily": bool(is_daily) and rule in _DAILY_RULES,
                "count": count,
            }
            for provider, adapter, target, library, rule, is_daily, count in rules
        ],
        "activity": settlement["activity"],
        "throttling": settlement["throttling"],
    }


def _accessed_epoch(value: object) -> int | None:
    """A persisted provider access time (fixed-format UTC) as epoch seconds."""
    if type(value) is not str or not value.endswith("Z"):
        return None
    try:
        return int(datetime.fromisoformat(value[:-1] + "+00:00").timestamp())
    except ValueError:
        return None


def _write_queue(
    configured: Callable[[str], list[tuple[object, ...]]],
    settled: dict[str, object],
) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
    """The field-effect scheduler's work: what it does by itself, what waits
    for the owner, and what waits on state a copy does not hold.

    A decision with consent is planned even while writes are paused, and one
    whose field the library refused is asked about again by itself; a ready,
    deferred or held write waits for Resume while they are. A stopped write
    held by the library's refusal of its field is asked about again by
    itself too (#2454): on each idle walk, at most every ten minutes and
    also while writes are paused, the scheduler asks the library about each
    refused field through one of its stopped writes, and an allowing answer
    lifts the refusal, so it is `writes_held_by_library_refusal` beside
    `writes_refused_by_library`. While its connection is lost it is held
    instead: the connection's probe asks about the probed item's field, so
    the write may go again if it, or another write of its field, is the
    probe; once the connection answers again the scheduler asks about its
    field by itself. An automatic write outside Automatic waits for Turn on
    Automatic, and a ready or stopped one Automatic's safety holds for
    Resume automatic decisions or Recover: only the owner gives either. A
    deferred write waits for its work's
    next reading, its work's new reading to be admitted (#2325), its check,
    its field's hold or another write of its field; a held one for its lost
    connection
    to answer again or for its work's next reading; a read-back for its lost
    connection to answer, which the scheduler asks each pass. Which comes
    first is not in the copies.
    """
    plans: Counter[str] = Counter()
    for _, _, kind, count in configured("write_plans"):
        plans[cast("str", kind)] += cast("int", count)
    decisions: Counter[str] = Counter()
    for _, _, kind, count in configured("write_decisions"):
        decisions[cast("str", kind)] += cast("int", count)
    paused = cast("list[tuple[object, ...]]", settled["writes_paused"])
    # What paused writes hold back: nothing is claimed or revived. A refused
    # field is still asked about (`_ask_refused_fields` does not read the
    # pause), so a write its refusal holds stays machine work.
    on_pause = (
        (
            "ready",
            "deferred",
            "held",
            "automatic_off",
            "safety_held",
        )
        if paused and paused[0][0]
        else ()
    )
    unbound = {
        cast("str", row[2]): cast("int", row[3])
        for row in cast("list[tuple[object, ...]]", settled["write_decisions"])
        if row[0] is None
    }
    return (
        {
            "cover_decisions_to_retire": unbound.get("retiring", 0),
            "writes_pending": decisions["pending"],
            "writes_refused_by_library": decisions["refused"],
            "writes_held_by_library_refusal": plans["library_refused"],
            "writes_ready": 0 if on_pause else plans["ready"],
            "writes_interrupted": plans["interrupted"],
            "writes_retrying": plans["retrying"],
            "write_cleanups": sum(
                cast("int", row[3])
                for row in configured("write_cleanups")
                if not row[2]
            ),
            "write_cleanups_daily": sum(
                cast("int", row[3]) for row in configured("write_cleanups") if row[2]
            ),
        },
        {
            "writes_awaiting_permission": decisions["unpermitted"],
            "writes_paused": sum(plans[kind] for kind in on_pause),
            "writes_automatic_off": 0 if on_pause else plans["automatic_off"],
            "writes_automatic_safety": 0 if on_pause else plans["safety_held"],
            "writes_stopped": sum(
                cast("int", row[2]) for row in configured("writes_stopped")
            ),
        },
        {
            "writes_deferred": 0 if on_pause else plans["deferred"],
            "writes_held": 0 if on_pause else plans["held"],
            "writes_waiting_for_target": plans["waiting_for_target"],
            "writes_unresolved": decisions["unresolved"] + unbound.get("unresolved", 0),
        },
    )


def _quiescence(
    configuration: ApplicationConfiguration,
    recovery_events: dict[str, object] | None,
    latest_scans: list[tuple[object, ...]],
    settled: dict[str, object],
    settlement: dict[str, object] | None,
    generated_at: int,
) -> dict[str, object]:
    """Say whether anything would run again by itself, and since when not."""
    libraries = {(value.connection, value.name) for value in configuration.libraries}
    connections = {value.connection for value in configuration.libraries}

    def configured(name: str) -> list[tuple[object, ...]]:
        return [
            row
            for row in cast("list[tuple[object, ...]]", settled[name])
            if (row[0], row[1]) in libraries
        ]

    def total(name: str, column: int, *, where: object = None) -> int:
        return sum(
            cast("int", row[column] or 0)
            for row in configured(name)
            if where is None or row[2] in cast("tuple[str, ...]", where)
        )

    failed = configured("failed_works")
    conditions = [
        row
        for row in cast("list[tuple[object, ...]]", settled["conditions"])
        if row[0] in connections
    ]
    paused = cast("list[tuple[object, ...]]", settled["paused"])
    jobs = None if settlement is None else cast("dict[str, int]", settlement["jobs"])
    writes, held_writes, undetermined = _write_queue(configured, settled)
    will_run = {
        "scans_in_flight": total(
            "scans", 3, where=("queued", "discovering", "processing")
        ),
        "works_in_flight": total(
            "work_states", 3, where=("queued", "delayed", "running")
        ),
        "works_stale": total("work_states", 3, where=("stale",)),
        "works_marked_to_prepare_again": total("marked_works", 2),
        "libraries_given_a_source": total("given_a_source", 2),
        "failed_retrying": sum(cast("int", row[8]) for row in failed if not row[5]),
        "failed_retrying_daily": sum(
            cast("int", row[8]) for row in failed if not row[5] and row[6]
        ),
        "outbox_undelivered": total("outbox", 2),
        "description_requests": total("description_requests", 2),
        "cover_answers_retrying": sum(
            cast("int", row[3]) for row in configured("cover_answers") if row[2]
        ),
        "cover_checks_waiting_on_a_source": total("cover_checks", 2),
        "reviewer_requests_in_flight": cast(
            "int", cast("list[tuple[object, ...]]", settled["reviewer_requests"])[0][0]
        ),
        "connections_unavailable": sum(
            1 for row in conditions if row[1] not in _REFUSED_CONDITIONS
        ),
        **writes,
        "recovery_jobs": None if jobs is None else jobs["will_run"],
        "recovery_jobs_daily": None if jobs is None else jobs["will_run_daily"],
    }
    waiting = {
        "failed_works": sum(cast("int", row[8]) for row in failed if row[5]),
        "cover_answers_waiting": sum(
            cast("int", row[3]) for row in configured("cover_answers") if not row[2]
        ),
        "connections_refused": sum(
            1 for row in conditions if row[1] in _REFUSED_CONDITIONS
        ),
        "preparation_paused": bool(paused and paused[0][0]),
        **held_writes,
        "recovery_jobs": None if jobs is None else jobs["waiting_for_owner"],
    }
    research = configured("research")
    due = [cast("int", row[4]) for row in research if row[4] is not None]
    review = configuration.review
    # The poll's next scan, known only while every library's latest scan
    # completed: one that ended with failures waits on an in-memory backoff.
    scans = [row for row in latest_scans if (row[1], row[2]) in libraries]
    poll = (
        None
        if review is None
        or {(row[1], row[2]) for row in scans} != libraries
        or any(row[3] != "completed" for row in scans)
        else min(
            cast("int", row[6]) + review.library_polling_interval_seconds
            for row in scans
        )
    )
    scheduled = {
        "research_marked": total("research", 2),
        "research_due": total("research", 3),
        "next_research_at": min(due, default=None),
        "next_library_poll_at": poll,
        "kept_for_recent_write": total("kept", 2),
        "next_kept_retirement_at": min(
            (cast("int", row[3]) for row in configured("kept")), default=None
        ),
    }
    requested = [
        cast("int", row[4]) for row in configured("scans") if row[4] is not None
    ]
    earliest = min(requested, default=None)
    activity = [
        value
        for value in (
            None
            if recovery_events is None
            else cast("int | None", recovery_events["last_job_attempt_at"]),
            *(_accessed_epoch(row[2]) for row in configured("last_access")),
        )
        if value is not None
    ]
    last = max(activity, default=None)
    if jobs is None:
        quiescent = relaxed = settled_flag = None
    else:
        counted = {
            key: cast("int", value)
            for key, value in will_run.items()
            if key not in {"failed_retrying_daily", "recovery_jobs_daily"}
        }
        unknown = any(undetermined.values())
        quiescent = not any(counted.values()) and not unknown
        # The daily failed works and recovery jobs are part of their totals;
        # the daily cleanups are a count of their own.
        relaxed = (
            not unknown
            and counted["failed_retrying"] == will_run["failed_retrying_daily"]
            and counted["recovery_jobs"] == will_run["recovery_jobs_daily"]
            and not any(
                value
                for key, value in counted.items()
                if key
                not in {"failed_retrying", "recovery_jobs", "write_cleanups_daily"}
            )
        )
        settled_flag = (
            quiescent and not any(waiting.values()) and jobs["inconsistent"] == 0
        )
    return {
        "quiescent": quiescent,
        "quiescent_apart_from_daily_retries": relaxed,
        "settled": settled_flag,
        "unavailable_reason": _NO_RECOVERY if jobs is None else None,
        "will_run": will_run,
        "waiting_for_owner": waiting,
        "undetermined": undetermined,
        "undetermined_reason": (_LIVE_STATE if any(undetermined.values()) else None),
        "scheduled": scheduled,
        "timing": _timing(quiescent, earliest, last, generated_at),
    }


def _timing(
    quiescent: bool | None, earliest: int | None, last: int | None, generated_at: int
) -> dict[str, object]:
    """The bounds on the time from the first request to quiescence.

    Scan now can reuse a library's scan row and overwrite its request time
    (`review_scans.py`), so the last provider activity can precede the
    earliest request still recorded; the lower bound is then unknown.
    """
    if quiescent is None:
        reason: str | None = _NO_RECOVERY
    elif not quiescent:
        reason = "not_quiescent"
    elif earliest is None or last is None:
        reason = "no_request_or_activity"
    elif last < earliest:
        reason = "activity_before_earliest_request"
    else:
        reason = None
    return {
        "earliest_request_at": earliest,
        "last_provider_activity_at": last,
        "quiet_for_seconds": None if last is None else generated_at - last,
        "elapsed_to_quiescence_seconds": (
            None if reason is not None else cast("int", last) - cast("int", earliest)
        ),
        "elapsed_to_quiescence_unavailable_reason": reason,
        "elapsed_upper_bound_seconds": (
            None if earliest is None else generated_at - earliest
        ),
    }


def _per_100(count: int, works: int) -> float | None:
    return round(100 * count / works, 2) if works else None


def _medium_attention(
    rows: list[tuple[object, ...]], medium: str, works: int, attention: int
) -> dict[str, object]:
    """One medium's attention: works asking, fields per case and composition."""
    chosen = [row for row in rows if row[7] == medium]
    per_case = cold_start._attention_per_case(chosen)
    with_covers = cast(
        "dict[str, dict[str, object]]",
        next(iter(per_case.values()), cold_start._NO_CASES)[medium],
    )["with_covers"]
    return {
        "works": attention,
        "rate": round(attention / works, 4) if works else None,
        **with_covers,
        "composition": next(
            iter(cold_start._attention_counts(chosen).values()),
            cold_start._NO_ATTENTION,
        ),
    }


def _media(
    key: tuple[object, object],
    snapshot: dict[str, object],
    settled: dict[str, object],
    live_available: bool,
) -> dict[str, object]:
    """Per medium: items by package outcome, works, cases and attention."""
    items: dict[str, Counter[str]] = {medium: Counter() for medium in _MEDIA}
    stored: Counter[str] = Counter()
    live: Counter[str] = Counter()
    for row in cast("list[tuple[object, ...]]", settled["media"]):
        if (row[0], row[1]) != key:
            continue
        medium = cast("str", row[2])
        items[medium][cast("str", row[3])] += cast("int", row[4])
        stored[medium] += cast("int", row[5] or 0)
        live[medium] += cast("int", row[6] or 0)
    stored_rows = [
        row
        for row in cast("list[tuple[object, ...]]", snapshot["stored_attention_fields"])
        if (row[0], row[1]) == key
    ]
    live_rows = [
        row
        for row in cast("list[tuple[object, ...]]", snapshot["attention_fields"])
        if (row[0], row[1]) == key
    ]
    media: dict[str, object] = {}
    for medium, counts in items.items():
        works = counts.total() - counts["report_only"]
        media[medium] = {
            "items": {outcome: counts[outcome] for outcome in _PACKAGE_OUTCOMES},
            "works": works,
            "eligible": sum(counts[outcome] for outcome in _ELIGIBLE_OUTCOMES),
            "cases": counts["admitted"] + counts["superseded"],
            "attention_stored": _medium_attention(
                stored_rows, medium, works, stored[medium]
            ),
            "attention_live": (
                _medium_attention(live_rows, medium, works, live[medium])
                if live_available
                else None
            ),
        }
    return media


def _headline(
    libraries: list[dict[str, object]], live_unavailable: bool
) -> dict[str, object]:
    """Questions and asking books per 100 books, stored basis with covers."""

    def figures(basis: str, media: tuple[str, ...]) -> dict[str, object]:
        works = questions = asking = 0
        for library in libraries:
            for medium in media:
                block = cast(
                    "dict[str, dict[str, object]]",
                    cast("dict[str, object]", library["media"])[medium],
                )
                works += cast("int", block["works"])
                attention = block[basis]
                if attention is not None:
                    questions += cast("int", attention["fields"])
                    asking += cast("int", attention["cases"])
        return {
            "works": works,
            "questions": questions,
            "questions_per_100_books": _per_100(questions, works),
            "books_asking": asking,
            "books_asking_per_100_books": _per_100(asking, works),
        }

    live = (
        {
            "works": None,
            "questions": None,
            "questions_per_100_books": None,
            "books_asking": None,
            "books_asking_per_100_books": None,
            "unavailable_reason": "current_cover_authority_unavailable",
        }
        if live_unavailable
        else {**figures("attention_live", _MEDIA), "unavailable_reason": None}
    )
    return {
        "basis": "stored_cover_authority_with_covers",
        **figures("attention_stored", _MEDIA),
        "by_medium": {
            medium: figures("attention_stored", (medium,)) for medium in _MEDIA
        },
        "live": live,
    }


def _lane_outcomes(providers: list[dict[str, object]]) -> list[dict[str, object]]:
    """Each provider's lane end states in closed outcome classes."""
    rows = []
    for provider in sorted(providers, key=lambda value: str(value["provider"])):
        counts: Counter[str] = Counter()
        for status, count in cast("dict[str, int]", provider["lanes"]).items():
            counts[_LANE_CLASS.get(status, "unknown")] += count
        rows.append(
            {
                "provider": provider["provider"],
                **{outcome: counts[outcome] for outcome in _LANE_OUTCOMES},
            }
        )
    return rows


def _failures(
    rows: list[tuple[object, ...]], media_kind: str
) -> tuple[dict[str, object], dict[str, int]]:
    """One library's extraction failures by medium and code, and every failure
    by stage."""
    configured_medium = media_kind if media_kind in _MEDIA else "unknown"
    codes: dict[str, Counter[str]] = {
        medium: Counter() for medium in (*_MEDIA, "unknown")
    }
    stages: Counter[str] = Counter()
    retrying = waiting = track_root = 0
    for _, _, stage, medium, code, held, _, rooted, count in rows:
        number = cast("int", count)
        stages[cast("str", stage)] += number
        if stage != "extraction":
            continue
        codes[cast("str", medium or configured_medium)][
            cast("str", code or "unknown")
        ] += number
        if held:
            waiting += number
        else:
            retrying += number
        track_root += number if rooted else 0
    return (
        {
            "total": retrying + waiting,
            "retrying": retrying,
            "waiting_for_owner": waiting,
            "with_track_root": track_root,
            "by_medium": {
                medium: dict(sorted(counts.items())) for medium, counts in codes.items()
            },
        },
        dict(sorted(stages.items())),
    )


def _decisions(rows: list[tuple[object, ...]]) -> dict[str, object]:
    """One library's latest automatic decisions by field and what they do."""
    by_destination: dict[str, Counter[str]] = {}
    earlier = 0
    for _, _, destination, kind, count in rows:
        if kind == "earlier":
            earlier += cast("int", count)
            continue
        by_destination.setdefault(cast("str", destination), Counter())[
            cast("str", kind)
        ] += cast("int", count)
    return {
        "by_destination": {
            destination: {kind: counts[kind] for kind in _DECISION_KINDS}
            for destination, counts in sorted(by_destination.items())
        },
        "excluded_earlier_generations": earlier,
    }


def _abstentions(rows: list[tuple[object, ...]]) -> dict[str, object]:
    """One library's automatic abstentions by field and reason, per medium."""
    automatic: dict[str, Counter[tuple[str, str]]] = {
        medium: Counter() for medium in _MEDIA
    }
    other: Counter[str] = Counter()
    for _, _, medium, destination, reason, is_automatic, count in rows:
        if is_automatic:
            automatic[cast("str", medium)][
                (cast("str", destination), cast("str", reason))
            ] += cast("int", count)
        else:
            other[cast("str", medium)] += cast("int", count)
    return {
        medium: {
            "automatic": [
                {"destination": destination, "reason_code": reason, "count": count}
                for (destination, reason), count in sorted(automatic[medium].items())
            ],
            "other_total": other[medium],
        }
        for medium in _MEDIA
    }


def _audiobook_discovery(library: dict[str, object]) -> dict[str, object]:
    """The audiobook discovery figures cold-start already counts, side by side."""
    outcomes = cast("dict[str, object]", library["audiobook_outcomes"])
    dispatches = cast("dict[str, object]", library["dispatches"])
    stored = cast("dict[str, object]", library["attention_stored_basis"])
    per_case = cast("dict[str, dict[str, dict[str, int]]]", stored["per_case"])
    reports = cast("int", outcomes["reports"])
    evidence_only = cast("dict[str, int]", outcomes["evidence_only"])["total"]
    return {
        "reports": reports,
        "without_retained_recording_candidate": cast(
            "dict[str, int]", outcomes["not_recording_admitted"]
        )["no_retained_recording_candidate"],
        "evidence_only": evidence_only,
        "evidence_only_share": round(evidence_only / reports, 4) if reports else None,
        "dispatches_per_item": dispatches["mean_per_item"],
        "items_with_provider_never_dispatched": cast(
            "dict[str, int]", dispatches["never_dispatched"]
        )["items"],
        "attention_fields_on_cases": per_case["audiobook"]["with_covers"]["fields"],
    }


def assemble_settled_library_report(
    configuration: ApplicationConfiguration,
    cold: dict[str, object],
    snapshot: dict[str, object],
    settled: dict[str, object],
    settlement: dict[str, object] | None,
    generated_at: int,
) -> dict[str, object]:
    """Build the settled-library report from the cold-start document and reads.

    Pure assembly: every input is injected, so the document is deterministic
    for identical inputs.
    """
    by_library = {
        (library["connection"], library["library"]): library
        for library in cast("list[dict[str, object]]", cold["libraries"])
    }

    def rows(name: str, key: tuple[object, object]) -> list[tuple[object, ...]]:
        return [
            row
            for row in cast("list[tuple[object, ...]]", settled[name])
            if (row[0], row[1]) == key
        ]

    libraries: list[dict[str, object]] = []
    for library in configuration.libraries:
        key = (library.connection, library.name)
        cold_library = by_library[key]
        live_available = cold_library["attention_unavailable_reason"] is None
        failures, stages = _failures(rows("failed_works", key), library.media_kind)
        libraries.append(
            {
                "connection": library.connection,
                "library": library.name,
                "media": _media(key, snapshot, settled, live_available),
                "attention_live_unavailable_reason": cold_library[
                    "attention_unavailable_reason"
                ],
                "lane_outcomes": _lane_outcomes(
                    cast("list[dict[str, object]]", cold_library["providers"])
                ),
                "extraction_failures": failures,
                "failures_by_stage": stages,
                "automatic_decisions": _decisions(rows("decisions", key)),
                "abstentions": _abstentions(rows("abstentions", key)),
                "audiobook_discovery": _audiobook_discovery(cold_library),
            }
        )
    settlement_block = None if settlement is None else _settlement(settlement)
    live_unavailable = any(
        library["attention_live_unavailable_reason"] is not None
        for library in libraries
    )
    return {
        "schema_version": SETTLED_LIBRARY_REPORT_SCHEMA,
        "generated_at": generated_at,
        "cold_start": cold,
        "headline": _headline(libraries, live_unavailable),
        "quiescence": _quiescence(
            configuration,
            cast("dict[str, object] | None", cold["recovery_events"]),
            cast("list[tuple[object, ...]]", snapshot["scans"]),
            settled,
            settlement_block,
            generated_at,
        ),
        "settlement": settlement_block,
        "settlement_unavailable_reason": None
        if settlement is not None
        else _NO_RECOVERY,
        "libraries": libraries,
        "interaction_latency": None,
        "interaction_latency_unavailable_reason": "live_host_measurement",
    }


def main(argv: list[str] | None = None, stdout: TextIO | None = None) -> int:
    arguments = cold_start.build_parser(__doc__).parse_args(argv)
    output = sys.stdout if stdout is None else stdout
    inputs = cold_start.read_inputs(arguments)
    generated_at = int(time.time())
    connection = cold_start._open_read_only(arguments.database)
    try:
        settled = settled_snapshot(
            connection, generated_at, inputs.configuration.review
        )
    finally:
        connection.close()
    settlement = (
        None
        if arguments.recovery_database is None
        else _read_settlement(
            arguments.recovery_database,
            inputs.configuration.provider_recovery_generation,
        )
    )
    cold = cold_start.assemble_cold_start_report(
        inputs.configuration,
        inputs.snapshot,
        inputs.catalogue_counts,
        inputs.mount_files,
        generated_at,
        inputs.stage_timings,
        inputs.recovery,
    )
    report = assemble_settled_library_report(
        inputs.configuration,
        cold,
        inputs.snapshot,
        settled,
        settlement,
        generated_at,
    )
    output.write(
        json.dumps(report, ensure_ascii=False, sort_keys=True, indent=1) + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
