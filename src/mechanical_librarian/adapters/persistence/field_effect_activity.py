"""The field-effect query and projection side: activity, pending work, claims.

This module owns no table. Every method here reads across the field-effect,
review-case, decision, cover-consideration, metadata-policy and report
aggregates and projects the result; the one write it performs --
``claim_field_effect`` -- is delegated back out through injected callables
rather than reaching into another aggregate's statements.

That is why it is separate from ``field_effects.py``, which owns the writes and
the tables. Splitting the aggregate on the write/read seam is what keeps
``field_effects.py`` importing nothing from here and this module importing
nothing from there: the graph stays acyclic and both stay under the size
ceiling.

Ten seams cross the boundary and every one arrives as a callable resolved
through the composing repository at call time, never as a bound method captured
at construction. Two of them are load-bearing for tests that substitute on the
composing repository:

- ``current_resolved_policy_id`` is patched on the composing repository's
  *class* by ``test_consent_is_invalidated_when_resolved_policy_semantics_change``
  and two siblings, and drives ``field_effect_consent_envelope_identity`` and
  ``field_effect_authority_is_current`` from here.
- ``field_effect_consent_envelope_identity`` is patched on the composing
  repository's class by
  ``test_semantic_consent_drift_wins_the_atomic_claim_race`` and must reach
  ``claim_field_effect``. Because this module also *defines* that method, the
  injected hook carries the distinct name ``_consent_envelope_identity`` --
  binding the injected callable under the public name would shadow the
  definition and make the composing repository's delegating stub recurse.

The two cover references are properties rather than plain attributes for the
same reason: ``bind_current_cover_policy`` rebinds them on the composing
repository long after this module is constructed.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import math
import os
import re
import sqlite3
import stat
import sys
import time
from array import array
from bisect import bisect_left, bisect_right
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager, nullcontext
from copy import deepcopy
from dataclasses import KW_ONLY, dataclass, replace
from functools import lru_cache
from itertools import islice
from pathlib import Path
from threading import Event, Lock, RLock
from typing import Any, Final, Generic, Literal, TypeAlias, TypeVar, cast

from mechanical_librarian.adapters.persistence.activity_documents import (
    ActivityDocuments,
)
from mechanical_librarian.adapters.persistence.activity_facts import (
    ActivityFact,
    ActivityFactStatus,
    ActivityFactStore,
    Candidate,
    Version,
)
from mechanical_librarian.adapters.persistence.binding import (
    DatabaseState,
    _LinuxDatabaseBinding,
)
from mechanical_librarian.adapters.persistence.consent_libraries import (
    ConsentLibraryIds,
    bind_consent_library,
    consent_library_changed,
)
from mechanical_librarian.adapters.persistence.cover_consideration_documents import (
    expand_cover_consideration,
)
from mechanical_librarian.adapters.persistence.description_advice import (
    advised_description,
)
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.field_effect_validation import (
    _automatic_decision_value,
    _consent_state,
    _cover_automatic_decision_value,
    _validate_automatic_decision_authority,
    cover_pre_value,
)
from mechanical_librarian.adapters.persistence.field_effects import (
    readback_waiting_sql,
)
from mechanical_librarian.adapters.persistence.genre_lists import proposal_genre_list
from mechanical_librarian.adapters.persistence.level_reconciliation import (
    stored_level_offer_documents,
)
from mechanical_librarian.adapters.persistence.level_sql import _LEVEL_OFFERS_TABLE
from mechanical_librarian.adapters.persistence.owner_field_answers import (
    BUNDLE_ANSWERED_SQL,
    case_record_sql,
    owner_row_counts_sql,
    settled_description_sql,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _AUTOMATIC_SAFETY_ROW_SQL,
    _COVER_STOPPED_SQL,
    _LANDED_IN_EPISODE_SQL,
    _LANDED_LAST_SQL,
    _LANDED_SQL,
    _PLAN_REPORT_JOIN_SQL,
    _RETRIED_STALE_SQL,
    _RETRY_ROOM_SQL,
    _RETRY_ROUNDS_SQL,
    _RETURNED_CHANGE_SQL,
    _STOPPED_FOR_OWNER_SQL,
    _STOPPED_WRITE_BLOCKED_SQL,
    _STOPPED_WRITE_COMPANION_CURRENT_SQL,
    _STOPPED_WRITE_CURRENT_SQL,
    _STOPPED_WRITE_OWN_CURRENT_SQL,
    _active_generation_automatic_sql,
    _authored_description_sql,
    _episode_decision_sql,
    asked_again_reason_sql,
    asked_again_sql,
    asked_again_unsettled_sql,
    lost_answer_sql,
    result_ignored_sql,
)
from mechanical_librarian.adapters.persistence.schema import (
    _AUTOMATIC_POSTURE_SQL,
    _AWAITS_PREPARATION_SQL,
    _FIELD_EFFECT_COMPANION_DECISION_SQL,
    _FIELD_EFFECT_NOT_DEFERRED_SQL,
    _FIELD_EFFECT_READY_STATES_SQL,
    _FIELD_EFFECT_WAITING_STATES_SQL,
    _LINK_UNREAD_EFFECT_SQL,
    _READING_REPLACED_EFFECT_SQL,
    _STOPPED_WRITE_WAITING_SQL,
    _UNRECONCILED_EFFECT_SQL,
    _link_unread_case_sql,
    _reading_replaced_case_sql,
    _validate_report_row,
    _validated_report_row,
)
from mechanical_librarian.adapters.persistence.transactions import (
    ConnectionScoped,
    TransactionScope,
    database_revision,
    local_operation,
)
from mechanical_librarian.application.cover_packets import cover_source_reference
from mechanical_librarian.application.genre_answers import (
    GENRE_ANSWER_OUTCOMES,
    MOST_APPLIED_WORKS,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.operation_admission import AdmissionClosedError
from mechanical_librarian.application.operations import NEEDS_OWNER, TARGET_REFUSALS
from mechanical_librarian.application.review_pipeline import (
    preparation_failure_reference,
)
from mechanical_librarian.domain.activity_records import (
    ReadableActivityEvent,
    activity_search_text,
    author_label,
    report_work_labels,
)
from mechanical_librarian.domain.automatic_decision import (
    AUTOMATIC_POSTURE,
    AutomaticDecision,
    AutomaticDecisionError,
    automatic_safety_category,
    qualification_manifest_is_current,
)
from mechanical_librarian.domain.cover_automatic_decision import (
    CoverAutomaticDecision,
    parse_automatic_history,
)
from mechanical_librarian.domain.cover_qualification_policy import (
    RECORDED_IDENTITIES,
    TASTE_REPLACEMENT_IDENTITY,
)
from mechanical_librarian.domain.description_advice import (
    AuthoredDescriptionDecision,
    DescriptionAdviceCandidate,
)
from mechanical_librarian.domain.description_formatting import alternative_formatted
from mechanical_librarian.domain.field_effect import (
    CLEARABLE_DESTINATIONS,
    EMPTY_DECISION_KIND,
    FIELD_EFFECT_EVENT_SCHEMA,
    FIELD_EFFECT_FAILURES,
    FIELD_EFFECT_RETRIED_FAILURES,
    FIELD_EFFECT_RETRY_ROUNDS,
    SUPPORTED_DESTINATIONS,
    EffectAuthority,
    EffectConsent,
    FieldEffectError,
    FieldEffectNoChange,
    FieldEffectOperation,
    FieldEffectPlan,
    decision_value_kind,
    field_value_version,
    project_decision_value,
    validate_effect_value,
)
from mechanical_librarian.domain.field_effect import (
    canonical_json as canonical_effect_json,
)
from mechanical_librarian.domain.human_decision import (
    HUMAN_DECISION_EVENT_KINDS,
    HUMAN_DECISION_EVENT_SCHEMA,
    OWNER_COVER_EVENT_KINDS,
    OWNER_ENTRY_DESTINATIONS,
    VALUE_OUTCOMES,
    DecisionScope,
    HumanDecision,
    HumanDecisionError,
    description_unrestorable,
    manual_cover_eligible,
)
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyError,
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    MAX_REPORT_BYTES,
    MetadataReport,
    ProviderStatus,
    ReportValueError,
    TargetDestination,
)
from mechanical_librarian.domain.owner_link import OWNER_LINK_PROVIDERS
from mechanical_librarian.domain.owner_settings import (
    LOCAL_COVER_LABELS,
    LOCAL_SOURCE_LABELS,
    provider_label,
    provider_source_labels,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalSet,
    ProposalValueError,
)
from mechanical_librarian.domain.readable_activity import (
    ABSENT,
    AUTOMATIC_AUTHORITY_UNAVAILABLE,
    ISBN_REFUSAL_REASONS,
    policy_destination_label,
    policy_option_label,
    policy_setting_label,
)
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.rich_metadata_preview import (
    RichMetadataPreviewError,
)
from mechanical_librarian.domain.shadow_outcome import (
    ShadowOutcomeError,
    ShadowOutcomeSet,
)
from mechanical_librarian.domain.validation import prefixed_hex_identity

FIELD_EFFECT_CONSENT_ENVELOPE_SCHEMA: Final = "field-effect-consent-envelope-v1"
_ACTIVITY_PAGE_BUSY_TIMEOUT_MILLISECONDS = 150
_ACTIVITY_PAGE_BUSY_RETRY_SECONDS = 0.75
_REVIEW_CASE_ID = prefixed_hex_identity("review_case_")
# A write plan file waits this long at each begin for a busy store before it
# fails: it holds no lock anyone needs meanwhile, and a fault would cost the
# owner the whole download (#1336).
_WRITE_PLAN_BUSY_RETRY_SECONDS = 30.0
# A read whose own refresh leaves candidates pending finishes them in bounded
# transactions and retries; the last attempt serves the canonical page (#1225).
_ACTIVITY_CATCH_UP_ATTEMPTS = 3
# Bounded steps stop once this many in a row leave no fewer candidates pending.
_ACTIVITY_CATCH_UP_STALLS = 4
# A background projector takes bounded steps this far apart while candidates
# are pending, leaving a waiting request the cache lock between them, and
# otherwise looks for a changed revision at most this often. It refreshes a
# changed revision once it has been quiet for one look, or at the latest this
# long after it first fell behind, so a run of commits costs one refresh (#1231).
_ACTIVITY_PROJECTOR_GAP_SECONDS = 0.02
_ACTIVITY_PROJECTOR_POLL_SECONDS = 1.0
_ACTIVITY_PROJECTOR_COALESCE_SECONDS = 5.0
# One of the projector's steps of the rolling sweep renders stored events again
# for about this long, at least one, so a request or a writer that arrives
# meanwhile waits for no more than that (#3069).
_ACTIVITY_PROJECTOR_SWEEP_SECONDS = 0.1
# Until a generation's facts serve, each request first takes bounded steps of
# their build for about this long, at least one, so requests that keep the
# reader busy cannot hold the projector off (ADR-0117).
_ACTIVITY_REQUEST_STEP_SECONDS = 0.25
# Oversized pages are still served, but the two-entry cache together retains no
# more serialized report text than one maximum-size report document.
_ACTIVITY_PAGE_CACHE_MAX_BYTES = MAX_REPORT_BYTES
_ActivityRead = TypeVar("_ActivityRead")
_ActivityDatabaseIdentity = tuple[int, int, int, int]
# The revision, the file identity and, inside a read transaction over a bound
# file, the committed state that transaction reads.
_ActivityStamp = tuple[tuple[int, int], _ActivityDatabaseIdentity, DatabaseState | None]

# A decision retained from before audiobook writes existed is history, not
# pending work: it must not be offered for consent, counted as prepared, or
# handed to the scheduler at all.  The scheduler skips one too, but a decision
# the owner is told about is decided here (#968).
# A carried copy of a written answer or a refusal (`settled`) is not work
# either: it settles its field and plans nothing (ADR-0108).
_RECORDED_ONLY_EXCLUDED_SQL = (
    "COALESCE(json_extract(human.document,'$.application'),'') "
    "NOT IN ('recorded_only','settled') AND "
)

# An effect holds its decision unless it was superseded, abandoned, or staled
# only by a lost connection, which the scheduler plans again within its bound
# once the connection is observed healthy (#1402), or by a write permission
# withdrawn before its claim, which a later grant plans again under its own
# consent (#2245). So does one whose read failed after its permission ended:
# alone among failed reads, its decision keeps its authority (#2812). So does
# an automatic change that ended unsent, once its work is back on its case (#2944).
_FIELD_EFFECT_HOLDS_DECISION_SQL = (
    "state NOT IN ('superseded','abandoned') AND NOT (state='stale' "
    "AND (json_extract(document,'$.failure') IN ('connection','consent') "
    "OR (json_extract(document,'$.failure')='restart_readback' "
    "AND EXISTS (SELECT 1 FROM field_effect_authorities held "
    "WHERE held.decision_id=field_effects.decision_id AND held.current=1)))) "
    "AND NOT " + _RETURNED_CHANGE_SQL
)

# What a waiting decision's evaluation reads while no write permission is given
# (#2653): the pending query, the no-change record and the authority check, up
# to the consent they end at. `assert_stamp_lists_what_evaluation_reads` keeps
# both lists complete. An append-only table refuses update and delete, so its
# highest rowid names everything in it.
_WAITING_STAMP_APPENDED = (
    "automatic_cover_selections",
    "automatic_decisions",
    "automatic_description_decisions",
    "cover_consideration_events",
    "cover_considerations",
    "cover_taste_verdicts",
    "description_advice_candidates",
    "field_effect_events",
    "human_decisions",
    "metadata_reports",
    "owner_authored_description_questions",
    "owner_authored_descriptions",
    "owner_cover_selections",
    "owner_field_events",
    "owner_links",
    "proposal_sets",
    _LEVEL_OFFERS_TABLE,
    "review_case_transitions",
    "review_cases",
    "shadow_decision_outcomes",
)
# Each changeable table and what is hashed of its rows. An effect's document is
# left out for its size: its plan never changes, and its failure, the one other
# value read, moves with an appended event. So is an authority's, never read.
_WAITING_STAMP_ROWS = {
    "automatic_cover_pointers": "*",
    "automatic_safety_state": "*",
    # A chosen description the question check asked again plans nothing
    # (#2175).
    "carry_outcomes": "answer_id,review_case_id,episode,outcome",
    "current_cover_considerations": "*",
    "current_description_decisions": "*",
    "current_metadata_report_lineages": "*",
    "current_review_case_lineages": "*",
    "current_review_packages": "*",
    "field_effect_authorities": "decision_id,current,updated_at",
    "field_effects": "plan_id,decision_id,connection_name,library_name,work_id,"
    "destination,state,attempt,updated_at",
    # The genre list revision a case's set was read under, and the changes
    # that list folds, which its check reads it through (#1347). Neither has a
    # rowid to name its rows by.
    "genre_list_changes": "*",
    "ledger_meta": "*",
    "metadata_policy_resolutions": "*",
    "metadata_policy_state": "*",
    "owner_cover_pointers": "*",
    "owner_field_answers": "*",
    "owner_settings": "*",
    "proposal_set_genre_lists": "*",
    "review_case_episodes": "*",
    "review_case_field_facts": "*",
    "reviewer_access": "*",
}
_WAITING_STAMP_SQL = (
    "SELECT "
    + ",".join(f"(SELECT max(rowid) FROM {t})" for t in _WAITING_STAMP_APPENDED)
    # Append-only too, but without a rowid.
    + ",(SELECT count(*) FROM field_effect_no_changes)"
)

# A change stopped on one of these waits for the owner: it keeps its decision,
# so nothing plans it again.  Activity counts the ones whose authority is still
# current and whose case is still the work's current case: a later decision
# revokes the authority, and a later report admits a new case (#1430). It
# counts a write that stopped trying, or whose description formatting can't be
# written, the same way (#2245).
# Stops nothing plans again as they stand, so status reads them as history
# (#2608). A consent stop released its decision, which a later grant plans
# again (#2245), as does a failed read after the consent ended (#2812).
_CLOSED_FAILURES = ("consent", "dependency", "not_applied", "restart_readback")

_OWNER_ACTION_FAILURES = (
    "target_changed",
    "third_value",
    "readback",
    "restore_unavailable",
    # A cover chosen under another Book matching level: its field asks the
    # owner again (#1355).
    "matching_changed",
)
_OWNER_ACTION_FROM_SQL = (
    " FROM field_effects effect JOIN field_effect_authorities authority "
    "ON authority.decision_id=effect.decision_id AND authority.current=1 "
    "JOIN current_review_case_lineages lineage "
    "ON lineage.connection_name=effect.connection_name "
    "AND lineage.library_name=effect.library_name AND lineage.item_id=effect.work_id "
    "AND lineage.review_case_id=json_extract(effect.document,'$.plan.authority.review_case_id') "
    "WHERE effect.state='stale' AND (json_extract(effect.document,'$.failure') IN ("
    + ",".join(f"'{failure}'" for failure in _OWNER_ACTION_FAILURES)
    + ") OR ("
    + _STOPPED_FOR_OWNER_SQL
    + " AND "
    + _STOPPED_WRITE_COMPANION_CURRENT_SQL
    + "))"
)
# Only configured libraries' stops ask the owner, as status and the owner word
# count them (#2208): a removed library's rows stay in the store, and nothing
# there can be chosen again (#2604). A NULL counts every library's.
_CONFIGURED_EFFECT_SQL = (
    "(? IS NULL OR EXISTS (SELECT 1 FROM json_each(?) AS configured "
    "WHERE json_extract(configured.value,'$[0]')=effect.connection_name "
    "AND json_extract(configured.value,'$[1]')=effect.library_name))"
)
_OWNER_ACTION_COUNT_SQL = "SELECT count(*)" + _OWNER_ACTION_FROM_SQL
_CONFIGURED_OWNER_ACTION_FROM_SQL = (
    _OWNER_ACTION_FROM_SQL + " AND " + _CONFIGURED_EFFECT_SQL
)
_CONFIGURED_OWNER_ACTION_COUNT_SQL = (
    "SELECT count(*)" + _CONFIGURED_OWNER_ACTION_FROM_SQL
)
# The changes only preparation moves: unsent ones, and stopped ones that would
# otherwise be tried again. While preparation is paused, Activity's status says
# how many wait for it, of the configured libraries' alone, because resuming
# reads no other (#2260). Each half is its own read, so the unsent ones are
# found through their index.
_AWAITING_PREPARATION_COUNT_SQL = (
    "SELECT (SELECT count(*) FROM field_effects effect WHERE effect.state IN "
    + _FIELD_EFFECT_READY_STATES_SQL
    + " AND "
    + _AWAITS_PREPARATION_SQL
    + " AND "
    + _CONFIGURED_EFFECT_SQL
    + ")+(SELECT count(*) FROM field_effects effect WHERE "
    + _RETRIED_STALE_SQL
    + " AND "
    + _RETRY_ROUNDS_SQL
    + f"<{FIELD_EFFECT_RETRY_ROUNDS} AND "
    + _RETRY_ROOM_SQL
    + " AND "
    + _STOPPED_WRITE_CURRENT_SQL
    + " AND NOT "
    + _STOPPED_WRITE_BLOCKED_SQL
    + " AND "
    + _AWAITS_PREPARATION_SQL
    + " AND "
    + _CONFIGURED_EFFECT_SQL
    + ")"
)
# The writes that stopped for the owner, as status names them: read on their
# own, so the newest effects that status lists cannot push one past its window
# (#2245). The configured filter is as `_FAILED_WORK_SQL`'s.
_STOPPED_WRITES_SQL: Final = (
    "SELECT effect.connection_name,effect.library_name,effect.work_id,"
    "effect.destination FROM field_effects effect WHERE "
    + _STOPPED_FOR_OWNER_SQL
    + " AND "
    + _STOPPED_WRITE_CURRENT_SQL
    + " AND "
    + _CONFIGURED_EFFECT_SQL
    + " ORDER BY effect.updated_at DESC,effect.plan_id LIMIT 64"
)

# The fields a case's own write can set: a cover is chosen through its
# consideration, never kept or entered.
_WRITTEN_DESTINATIONS = tuple(
    sorted(
        destination for destination in SUPPORTED_DESTINATIONS if destination != "cover"
    )
)

_CORRECTIVE_KEEP_CURRENT_SQL = (
    # A keep goes back on the write frozen with it when it was recorded
    # (#1523): one that follows none is a plain keep.
    "human.outcome='keep_current' AND json_extract(human.document,'$.follows') IS NOT NULL "
    "AND EXISTS (SELECT 1 FROM review_cases review, "
    "json_each(review.document,'$.target.fields') target WHERE review.review_case_id=human.review_case_id "
    "AND json_extract(target.value,'$.destination')=human.destination "
    # A clearable field the case read empty goes back to empty (#1523).
    "AND ((human.destination IN ("
    + ",".join(f"'{name}'" for name in sorted(CLEARABLE_DESTINATIONS))
    + ") "
    "AND json_extract(target.value,'$.state') IN ('null','empty','missing')) OR "
    "json_extract(target.value,'$.state')='value' AND ((human.destination IN "
    "('authors','genres','narrators','tags','series') AND "
    "json_type(target.value,'$.value')='array' "
    "AND json_array_length(json_extract(target.value,'$.value'))>0) OR "
    "(human.destination='cover' AND json_type(target.value,'$.value')='text' "
    "AND json_extract(target.value,'$.value') GLOB 'cover_[0-9a-f]*') OR "
    "(human.destination NOT IN "
    "('authors','genres','narrators','tags','series','cover') "
    "AND json_type(target.value,'$.value')='text' "
    "AND length(json_extract(target.value,'$.value'))>0))))"
)


def consent_envelope_identity(
    library: str,
    resolved_policy_id: str,
    *,
    destinations: frozenset[str] | tuple[str, ...],
    schema_version: str,
) -> str:
    """The envelope a library's consent binds: the action, the destination
    set, the library, its resolved policy and the envelope schema. A run
    names an earlier format's set and schema (#2184); every other caller
    names this build's."""
    document = canonical_effect_json(
        {
            "action": "apply_field",
            "destinations": sorted(destinations),
            "library": library,
            "resolved_policy_id": resolved_policy_id,
            "schema_version": schema_version,
        }
    )
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


def _written_plan(
    document: str, review_case_id: str, destination: str
) -> FieldEffectPlan:
    """The plan of a case's verified write to one field, as that field reads it.

    A subtitle a title plan wrote as its companion is read from the
    companion. A plan that names another case or field is a corrupt binding.
    """
    try:
        plan: FieldEffectPlan | None = FieldEffectOperation.from_json(document).plan
    except FieldEffectError as error:
        raise FieldEffectError("authority_binding") from error
    if destination == "subtitle" and plan is not None and plan.subtitle_companion:
        plan = plan.subtitle_plan()
    if (
        plan is None
        or plan.authority.review_case_id != review_case_id
        or plan.destination != destination
    ):
        raise FieldEffectError("authority_binding")
    return plan


# A failed book is tried again after its backoff, except a refused key or
# setting, whose failed_retry_at is NULL until Scan now or Retry (#2198).
_FAILED_WORK_SQL = (
    "SELECT work_id,stage,attempt,recovery_attempt,failure_code "
    "FROM review_preparation_work WHERE state='failed' "
    "AND failure_code IS NOT NULL "
    # A removed library's books wait for no scan until it is added back, so
    # they are left out before the limit: they cannot crowd out a configured
    # library's (#2208). The bound JSON array of [connection, library] pairs
    # is NULL when every library counts.
    "AND (? IS NULL OR EXISTS (SELECT 1 FROM json_each(?) AS configured "
    "WHERE json_extract(configured.value,'$[0]')=connection_name "
    "AND json_extract(configured.value,'$[1]')=library_name)) "
    "AND failed_retry_at "
)
_WAITING_FAILURES_SQL: Final = (
    _FAILED_WORK_SQL + "IS NULL ORDER BY updated_at DESC,work_id LIMIT 64"
)
_RETRYING_FAILURES_SQL: Final = (
    _FAILED_WORK_SQL + "IS NOT NULL ORDER BY updated_at DESC,work_id LIMIT 64"
)
# Each configured library whose latest check failed, with the reason its scan
# keeps while it stands failed (#2688). A check asked for again has none until
# it ends, and the check is claimed before any book's work.
_FAILED_LIBRARY_CHECKS_SQL: Final = (
    "SELECT scan.connection_name,scan.library_name,scan.discovery_failure "
    "FROM review_preparation_scans scan WHERE scan.discovery_failure IS NOT NULL "
    "AND scan.scan_id=(SELECT latest.scan_id FROM review_preparation_scans latest "
    "WHERE latest.connection_name=scan.connection_name "
    "AND latest.library_name=scan.library_name "
    "ORDER BY latest.requested_at DESC,latest.scan_id DESC LIMIT 1) "
    "AND (? IS NULL OR EXISTS (SELECT 1 FROM json_each(?) AS configured "
    "WHERE json_extract(configured.value,'$[0]')=scan.connection_name "
    "AND json_extract(configured.value,'$[1]')=scan.library_name)) "
    "ORDER BY scan.connection_name,scan.library_name LIMIT 128"
)
# Each write suspension's status signal (#2208): a refused permission waits
# on the owner; a lost connection is observed again every pass, an
# unexpected answer's hold lifts after its step's wait, and an unavailable
# field is checked again when the field's next decision is planned.
_SUSPENSION_SIGNALS: Final = {
    "insufficient_permission": ("field_suspended", "write_permission"),
    "field_unavailable": ("automatic_recovery", "write_field_unavailable"),
    "connection_unavailable": ("automatic_recovery", "write_connection"),
    "unexpected_effect_behavior": ("automatic_recovery", "write_hold"),
}
# A suspension on a destination the owner currently consents to write.
_CONSENTED_SUSPENSION_SQL = (
    "EXISTS(SELECT 1 FROM field_effect_consents consent WHERE consent.current=1 "
    "AND json_extract(consent.document,'$.consent.connection')="
    "suspension.connection_name AND json_extract(consent.document,"
    "'$.consent.destination')=suspension.destination)"
)
_SUSPENSIONS_SQL = (
    "SELECT scope,connection_name,destination,reason "
    "FROM field_effect_suspensions suspension WHERE "
)
_SUSPENSIONS_ORDER_SQL = " ORDER BY connection_name,scope,destination LIMIT 64"
_OWNER_SUSPENSIONS_SQL: Final = (
    _SUSPENSIONS_SQL
    + "reason='insufficient_permission' AND "
    + _CONSENTED_SUSPENSION_SQL
    + _SUSPENSIONS_ORDER_SQL
)
_AUTOMATIC_SUSPENSIONS_SQL: Final = (
    _SUSPENSIONS_SQL
    + "(reason IN ('connection_unavailable','unexpected_effect_behavior') OR "
    + "(reason='field_unavailable' AND "
    + _CONSENTED_SUSPENSION_SQL
    + "))"
    + _SUSPENSIONS_ORDER_SQL
)
# The reasons recording an automatic decision gives the suspension it sets
# (docs/product/automation-policy.md); any other reason is the owner's.
_RECORDING_SUSPENSIONS: Final = frozenset(
    {"automatic_authority_failed", "automatic_admission_failed"}
)


def _suspension_cause(reason: object) -> str:
    return (
        "automatic_suspension"
        if reason in _RECORDING_SUSPENSIONS
        else "owner_suspension"
    )


def _effect_signal(
    state: str, failure: str | None, destination: str
) -> tuple[str, str] | None:
    """A listed write's status kind and cause, or None for closed history.

    A write in flight is tested first, so a read-back still being checked is
    never taken for a stopped write. A write stopped on a retried failure is
    tried again by itself (#2245); one that stopped for the owner, a stopped
    cover among them, is read on its own and never reaches here. Any other
    stop, such as a write whose later read failed (`restart_readback`), is
    closed: nothing plans it again as it stands, so status leaves it out
    rather than call it planned work (#2608).
    """
    if state in {"claimed", "applying", "reconciling", "retryable"}:
        return "automatic_recovery", (
            "reconciliation" if state == "reconciling" else "in_progress"
        )
    if state != "stale":
        return "healthy_activity", "planned"
    if failure == "connection":
        return "automatic_recovery", "in_progress"
    if failure in _OWNER_ACTION_FAILURES:
        return "owner_action_required", "currentness_conflict"
    if failure == "backup":
        return "backup_failure", "backup"
    if failure in FIELD_EFFECT_RETRIED_FAILURES and destination != "cover":
        return "automatic_recovery", "write_retry"
    if failure in {"authority", "consent"}:
        return "field_suspended", "authority_unavailable"
    return None


def _configured_libraries(libraries: Iterable[tuple[str, str]] | None) -> str | None:
    """The configured (connection, library) pairs as one bound JSON array."""
    if libraries is None:
        return None
    pairs = [list(pair) for pair in libraries]
    if any(
        len(pair) != 2 or any(type(name) is not str for name in pair) for pair in pairs
    ):
        raise FieldEffectError("invalid_libraries")
    return json.dumps(sorted(pairs), ensure_ascii=False, separators=(",", ":"))


def _operational_signal(
    kind: str,
    cause: str,
    scope: str,
    *,
    connection: str | None = None,
    library: str | None = None,
    category: str | None = None,
    work_id: str | None = None,
    field: str | None = None,
    diagnostic_reference: str | None = None,
    stage: str | None = None,
    code: str | None = None,
    attempt: int | None = None,
) -> dict[str, object]:
    value: dict[str, object] = {
        "category": category,
        "cause": cause,
        "connection": connection,
        "field": field,
        "kind": kind,
        "library": library,
        "scope": scope,
        "work_id": work_id,
    }
    if diagnostic_reference is not None:
        value["diagnostic_reference"] = diagnostic_reference
    if stage is not None:
        value["stage"] = stage
    if code is not None:
        value["code"] = code
    if attempt is not None:
        value["attempt"] = attempt
    return value


def _policy_changes(
    profiles: dict[str, MetadataPolicyProfile],
    from_policy_id: object,
    to_policy_id: object,
) -> list[dict[str, str]]:
    """Diff the two immutable profiles one transition names, in owner terms.

    A profile carries two independent settings per field -- how it is reviewed
    (``destinations``) and how its value is represented (``options``) -- so an
    entry names both the field and which of its settings moved. Ordering is by
    field so the same transition always reads the same way.
    """
    before = profiles.get(cast(str, from_policy_id))
    after = profiles.get(cast(str, to_policy_id))
    if before is None or after is None:
        return []
    changes: list[dict[str, str]] = []
    for setting, label, previous_pairs, next_pairs in (
        (
            "Setting",
            lambda value, _field: policy_destination_label(value),
            before.destinations,
            after.destinations,
        ),
        ("Option", policy_option_label, before.options, after.options),
    ):
        previous_values, next_values = dict(previous_pairs), dict(next_pairs)
        for field in sorted(set(previous_values) | set(next_values)):
            previous_value = previous_values.get(field)
            next_value = next_values.get(field)
            if previous_value == next_value:
                continue
            changes.append(
                {
                    "field": policy_setting_label(field),
                    "setting": setting,
                    "previous": (
                        ABSENT
                        if previous_value is None
                        else label(previous_value, field)
                    ),
                    "next": (
                        ABSENT if next_value is None else label(next_value, field)
                    ),
                }
            )
    return changes


def _bounded_fetch(cursor: sqlite3.Cursor, expected_max: int) -> list[tuple[Any, ...]]:
    """Read a bounded dependency query without materialising a larger result."""
    rows = cursor.fetchmany(expected_max + 1)
    if len(rows) > expected_max:
        raise FieldEffectError("persistence")
    return rows


def _earlier_qualification(qualification: str) -> bool:
    """Whether a prepared automatic field decision was qualified by an
    earlier version: its category, option and manifest, as the pending
    relation carries them, name a manifest that is no longer current, so the
    decision can no longer authorize a write (#1261). A manifest that is not
    a string, null included, is not current, as the lane's
    ``_pending_decision`` reads it."""
    values = json.loads(qualification)
    return (
        type(values) is list
        and len(values) == 3
        and type(values[0]) is str
        and type(values[1]) is str
        and not qualification_manifest_is_current(values[0], values[1], values[2])
    )


class _ActivityFactsBehind(Exception):
    """This read's refresh left candidates pending; finish them and retry."""


def _validate_activity_query(
    search: str | None, event_type: str, occurred_after: int, page: int, page_size: int
) -> None:
    if (
        (
            search is not None
            and (type(search) is not str or not search or len(search) > 128)
        )
        or event_type
        not in {"all", "review", "policy", "metadata", "safety", "unknown"}
        or type(occurred_after) is not int
        or occurred_after < 0
        or type(page) is not int
        or not 1 <= page <= 1_000_000
        or page_size not in {25, 50, 100}
    ):
        raise FieldEffectError("invalid_activity_query")


def activity_projector_event(
    code: str,
    *,
    level: Literal["info", "warning"] = "info",
    error: str | None = None,
) -> None:
    """Write one value-free projector lifecycle event as a stderr JSON line.

    It carries a closed code and at most an exception type name, never a
    message, document or path, so it needs no further redaction (#1231). Like
    the preparation and provider events it bypasses `logging`, whose default
    handler drops INFO (#1304), and a failing sink cannot stop the caller.
    """
    event: dict[str, str | None] = {
        "code": code,
        "event": "activity_projector",
        "level": level,
    }
    if error is not None:
        event["error"] = (
            error
            if error.isascii() and error.isidentifier() and len(error) <= 128
            else None
        )
    try:
        sys.stderr.write(
            json.dumps(event, sort_keys=True, separators=(",", ":")) + "\n"
        )
    except Exception:
        pass


# An automatic description, like an automatic field decision, is pending only
# in the policy generation it was admitted under (#1573).
_ACTIVE_GENERATION_DESCRIPTION_SQL = (
    " AND json_extract(d.document,'$.binding.policy_generation')="
    "(SELECT active_state.generation FROM metadata_policy_state active_state)"
)


# A case the projection has published as its book's current case: its
# lineage and its package agree.
_PUBLISHED_JOIN_SQL = (
    "current_review_case_lineages lineage JOIN "
    "current_review_packages package ON package.connection_name=lineage.connection_name "
    "AND package.library_name=lineage.library_name AND package.item_id=lineage.item_id "
    "AND package.proposal_set_id=lineage.proposal_set_id AND package.report_id=lineage.report_id "
    "AND package.review_case_id=lineage.review_case_id AND package.checkpoint=lineage.checkpoint"
)
_PUBLISHED_CASES_SQL = "SELECT lineage.review_case_id FROM " + _PUBLISHED_JOIN_SQL
# A row the question check carried plans only once the projection has
# published its case, as an automatic decision does (ADR-0108, "The owner's
# arm after Resume"). It is tested per carried row only, so the owner arm
# still builds no list of its own.
_CARRIED_PUBLISHED_SQL = (
    "(human.carried_from IS NULL OR EXISTS (SELECT 1 FROM "
    + _PUBLISHED_JOIN_SQL
    + " WHERE package.review_case_id=human.review_case_id)) AND "
)
# An owner's chosen description the question check carried likewise
# (#2153), bound to the row as `d`.
_CARRIED_DESCRIPTION_PUBLISHED_SQL = (
    "(NOT EXISTS (SELECT 1 FROM owner_authored_description_questions question "
    "WHERE question.decision_id=d.decision_id AND question.carried_from IS NOT NULL) "
    "OR EXISTS (SELECT 1 FROM "
    + _PUBLISHED_JOIN_SQL
    + " WHERE package.review_case_id=d.review_case_id)) AND "
)
# A carried owner description of a written chain settles its field and
# plans nothing, as a carried human answer of one does (#2153).
_DESCRIPTION_NOT_SETTLED_SQL = (
    "NOT " + settled_description_sql("d.decision_id") + " AND "
)
# The planning query's record clauses (ADR-0108, "The owner's arm after
# Resume" and "Readers"): an owner's row, human or authored description,
# plans only while the record names it; an automatic decision, description
# or cover plans only while the record holds no answer for the field of its
# case's book, and a field decision only while no owner decision on its case
# still keeps Automatic off it (one Resume has not taken back).
_RECORD_NAMES_HUMAN_SQL = (
    "EXISTS (SELECT 1 FROM owner_field_answers record WHERE "
    "record.source='human' AND record.answer_id=human.decision_id)"
)
# An owner's chosen description the question check asked again on the case
# and episode it was given on plans nothing and is not pending (#2175).
_RECORD_NAMES_AUTHORED_SQL = (
    "EXISTS (SELECT 1 FROM owner_field_answers record WHERE "
    "record.source='authored_description' AND record.answer_id=d.decision_id "
    "AND NOT EXISTS (SELECT 1 FROM carry_outcomes asked "
    "WHERE asked.answer_id=record.answer_id "
    "AND asked.review_case_id=record.review_case_id "
    "AND asked.episode=record.episode AND asked.outcome IN "
    "('question_changed','target_changed','asked_again','invalid')))"
)
_AUTOMATIC_UNANSWERED_SQL = (
    "NOT EXISTS (SELECT 1 FROM human_decisions human WHERE "
    "human.review_case_id=automatic.review_case_id AND "
    "human.destination=automatic.destination AND "
    + owner_row_counts_sql("human")
    + ") AND NOT EXISTS ("
    + case_record_sql("automatic.review_case_id", "automatic.destination")
    + ")"
)
_DESCRIPTION_UNANSWERED_SQL = (
    "NOT EXISTS (" + case_record_sql("d.review_case_id", "'description'") + ")"
)
_COVER_UNANSWERED_SQL = (
    "NOT EXISTS (SELECT 1 FROM owner_field_answers record "
    "WHERE record.connection_name=lineage.connection_name "
    "AND record.library_name=lineage.library_name "
    "AND record.item_id=lineage.item_id AND record.destination='cover')"
)


# The owner decisions that plan, before the tests of what is current. Only these
# terms of the owner arm read a document: the decision's own and, for a
# corrective keep, its case's. One SQLite cannot read refuses the statement.
_OWNER_PLANS_SQL = (
    "NOT EXISTS (SELECT 1 FROM current_description_decisions authored "
    "WHERE authored.review_case_id=human.review_case_id AND human.destination='description') AND (human.outcome IN ('accept','owner_entered') OR ("
    + _CORRECTIVE_KEEP_CURRENT_SQL
    + ")) AND "
    + _RECORDED_ONLY_EXCLUDED_SQL
)


def _write_open_sql(decision: str) -> str:
    """False only where a write of `decision` holds it and none of its writes
    stopped, so that `_PREPARED_UNWRITTEN_SQL` would drop it without reading a
    write's document. Testing this early in an arm therefore drops no row and
    hides no refusal (#2699)."""
    return (
        "COALESCE((SELECT MAX(CASE state WHEN 'stale' THEN 2 "
        "WHEN 'superseded' THEN 0 WHEN 'abandoned' THEN 0 ELSE 1 END) "
        f"FROM field_effects WHERE decision_id={decision}),0)<>1 AND "
    )


def _prepared_relation_sql(owner_arm: str, published: str, open_automatic: str) -> str:
    """The `pending` relation: `owner_arm`, then every other arm, the
    automatic one over the cases `published` lists."""
    return (
        "pending AS ("
        "SELECT human.decision_id,human.review_case_id,human.destination,'human' origin,"
        "NULL qualification " + owner_arm + " UNION ALL "
        "SELECT automatic.decision_id,automatic.review_case_id,automatic.destination,'automatic' origin,"
        # What `qualification_manifest_is_current` reads, so the counts can say
        # which decisions an earlier version's qualification made (#1261).
        "json_array(json_extract(automatic.document,'$.policy_category'),"
        "json_extract(automatic.document,'$.policy_option'),"
        "json_extract(automatic.document,'$.qualification_manifest_sha256')) "
        "FROM automatic_decisions automatic WHERE NOT EXISTS (SELECT 1 FROM current_description_decisions authored WHERE authored.review_case_id=automatic.review_case_id AND automatic.destination='description') AND "
        "json_extract(automatic.document,'$.outcome')='candidate' AND "
        "+automatic.review_case_id IN ("
        + published
        + ") AND "
        + open_automatic
        + _AUTOMATIC_UNANSWERED_SQL
        + " AND "
        # Only the active generation's decision is pending (#1573).
        + _active_generation_automatic_sql("automatic")
        + " AND "
        + _AUTOMATIC_POSTURE_SQL
        + " UNION ALL "
        "SELECT selection.decision_id,consideration.review_case_id,'cover','automatic',NULL "
        "FROM automatic_cover_pointers current "
        "JOIN automatic_cover_selections selection "
        "ON selection.selection_id=current.selection_id "
        "JOIN cover_considerations consideration "
        "ON consideration.consideration_id=selection.consideration_id "
        "JOIN current_cover_considerations current_consideration "
        "ON current_consideration.consideration_id=consideration.consideration_id "
        "JOIN current_review_case_lineages lineage "
        "ON lineage.review_case_id=consideration.review_case_id "
        "WHERE "
        + _COVER_UNANSWERED_SQL
        + " AND "
        + _AUTOMATIC_POSTURE_SQL
        + " UNION ALL SELECT d.decision_id,d.review_case_id,'description','human',NULL FROM current_description_decisions p JOIN owner_authored_descriptions d ON d.decision_id=p.decision_id"
        " WHERE "
        + _DESCRIPTION_NOT_SETTLED_SQL
        + _RECORD_NAMES_AUTHORED_SQL
        + " UNION ALL SELECT d.decision_id,d.review_case_id,'description','automatic',NULL FROM current_description_decisions p JOIN automatic_description_decisions d ON d.decision_id=p.decision_id"
        " WHERE "
        + _DESCRIPTION_UNANSWERED_SQL
        + " AND "
        + _AUTOMATIC_POSTURE_SQL
        + _ACTIVE_GENERATION_DESCRIPTION_SQL
        + ") "
    )


# A prepared change is one no write holds: neither a write of its own nor one
# of the title it travels with, nor a recorded no-change.
_PREPARED_UNWRITTEN_SQL = (
    "WHERE NOT EXISTS (SELECT 1 FROM field_effects WHERE decision_id=pending.decision_id "
    "AND "
    + _FIELD_EFFECT_HOLDS_DECISION_SQL
    + ") AND NOT EXISTS (SELECT 1 FROM field_effects WHERE "
    + _FIELD_EFFECT_COMPANION_DECISION_SQL
    + "=pending.decision_id AND "
    + _FIELD_EFFECT_HOLDS_DECISION_SQL
    + ") AND NOT EXISTS (SELECT 1 FROM field_effect_no_changes no_change WHERE no_change.decision_id=pending.decision_id) "
)

# Every prepared change (#2699). In a large library nearly every decision is
# already written, so the two decision arms drop those first, and the owner's
# starts from the record, which names each answer once. The published cases
# are read once.
_PENDING_PREPARED_SQL = (
    "WITH "
    + _prepared_relation_sql(
        "FROM owner_field_answers answer CROSS JOIN human_decisions human "
        "ON human.decision_id=answer.answer_id WHERE answer.source='human' AND "
        + _write_open_sql("answer.answer_id")
        + _OWNER_PLANS_SQL
        + "human.review_case_id IN (SELECT review_case_id FROM published) "
        "AND NOT EXISTS (SELECT 1 FROM human_decisions later "
        "WHERE later.review_case_id=human.review_case_id AND "
        "later.destination=human.destination AND later.ordinal>human.ordinal "
        "AND later.outcome NOT IN ('pin','unpin')) AND "
        + _episode_decision_sql("human"),
        "SELECT review_case_id FROM published",
        _write_open_sql("automatic.decision_id"),
    )
    + ",published AS MATERIALIZED (SELECT lineage.review_case_id,"
    "lineage.connection_name,lineage.library_name,lineage.item_id FROM "
    + _PUBLISHED_JOIN_SQL
    + ") "
)
# The owner arm above reads only the documents of decisions still open, but a
# damaged document of any owner decision refuses the counts, whether or not it
# would be counted. `readable` keeps that: it counts the rows `_OWNER_PLANS_SQL`
# admits, so SQLite has to test every owner decision. The CROSS JOINs fix the
# order: with no published case nothing is read or refused, and a change's
# writes are read only once its case is known to be published.
_PENDING_PREPARED_FROM_SQL = (
    "FROM published lineage CROSS JOIN (SELECT 1 WHERE (SELECT count(*) "
    "FROM human_decisions human WHERE "
    + _OWNER_PLANS_SQL.removesuffix(" AND ")
    + ")>=0) readable CROSS JOIN pending "
    "ON pending.review_case_id=lineage.review_case_id " + _PREPARED_UNWRITTEN_SQL
)

# The same changes among decisions the caller lists. SQLite carries the list
# into every arm, so this reads and refuses the listed decisions alone; the
# statement above, which has to test every owner decision, would not.
_LISTED_PREPARED_SQL = (
    "WITH "
    + _prepared_relation_sql(
        # SQLite tests an uncorrelated term before every term holding a
        # correlated subquery, so as a term of its own the IN would turn a
        # caseless decision away before its corrective keep reads the case's
        # document, and a malformed one would not be refused (#1205).
        "FROM human_decisions human WHERE "
        + _OWNER_PLANS_SQL
        + "CASE WHEN human.review_case_id IN (SELECT review_case_id FROM current_review_case_lineages) "
        "THEN human.ordinal=(SELECT MAX(current.ordinal) FROM human_decisions current "
        "WHERE current.review_case_id=human.review_case_id AND "
        "current.destination=human.destination "
        "AND current.outcome NOT IN ('pin','unpin')) END AND "
        + _episode_decision_sql("human")
        + " AND "
        + _RECORD_NAMES_HUMAN_SQL,
        _PUBLISHED_CASES_SQL,
        "",
    )
    + "SELECT pending.decision_id FROM pending JOIN current_review_case_lineages lineage "
    "ON lineage.review_case_id=pending.review_case_id JOIN current_review_packages package "
    "ON package.connection_name=lineage.connection_name AND package.library_name=lineage.library_name "
    "AND package.item_id=lineage.item_id AND package.proposal_set_id=lineage.proposal_set_id "
    "AND package.report_id=lineage.report_id AND package.review_case_id=lineage.review_case_id "
    "AND package.checkpoint=lineage.checkpoint "
    + _PREPARED_UNWRITTEN_SQL
    + "AND pending.decision_id IN "
)

# The record's answer Activity notes against an automatic choice: one the
# owner can end with Resume. A pin offers Unpin instead, and a requested
# Resume is already on its way, unless its checks ended with failures, which
# keeps the answer and asks for Resume again (#1755, ADR-0108). Bound to the
# record row as `record`.
_RESUMABLE_RECORD_SQL = (
    "record.pin_fingerprint IS NULL AND (record.open_resume_id IS NULL "
    "OR EXISTS (SELECT 1 FROM owner_field_events failed "
    "WHERE failed.request_id=record.open_resume_id AND failed.kind='resume_failed'))"
)


def _unwritten_choice_sql(decision: str) -> str:
    """Whether choice `decision` still waits to be written: the pending query
    would plan it but for the record. No change it records, no change stopped for
    the owner, and no write of it or of the title it travels with has
    started; a planned or retryable write waits like the choice does, and a
    superseded or abandoned one plans the choice again."""
    holding = (
        _FIELD_EFFECT_HOLDS_DECISION_SQL + " AND state NOT IN ('planned','retryable')"
    )
    return (
        f"NOT EXISTS (SELECT 1 FROM field_effect_no_changes no_change "
        f"WHERE no_change.decision_id={decision}) "
        f"AND NOT EXISTS (SELECT 1 FROM field_effects WHERE decision_id={decision} "
        f"AND {holding}) AND NOT EXISTS (SELECT 1 FROM field_effects WHERE "
        f"{_FIELD_EFFECT_COMPANION_DECISION_SQL}={decision} AND {holding})"
    )


# Automatic's choices on the page that the record of the owner's answers
# keeps unwritten until Resume (ADR-0085, ADR-0108). A title and subtitle pair
# is written together, so the record's answer for either member keeps both. An automatic description is chosen in its own
# table. Leaving Automatic always starts a new generation, so an
# active-generation choice means Automatic is on. Bound by the page's
# automatic event ids as JSON, twice.
# The Activity note on the record's answer a work's current case asks again,
# by why (`asked_again_reason_sql`; contract #2039 3.3).
_ASKED_AGAIN_NOTES: Final = {
    "question_changed": "asked_again_choices",
    "target_changed": "asked_again_value",
    "withdrawn": "asked_again_withdrawn",
    "resume_failed": "asked_again_resume",
    "retired": "asked_again_retired",
    "matching_changed": "asked_again_matching",
    "other": "asked_again",
}
_HELD_AUTOMATIC_NOTE_SQL = (
    "SELECT automatic.decision_id FROM automatic_decisions automatic "
    "JOIN current_review_packages current "
    "ON current.review_case_id=automatic.review_case_id "
    "WHERE automatic.decision_id IN (SELECT value FROM json_each(?)) "
    "AND json_extract(automatic.document,'$.outcome')='candidate' AND "
    + _active_generation_automatic_sql("automatic")
    + " AND NOT (automatic.destination='description' AND EXISTS (SELECT 1 FROM "
    "current_description_decisions authored "
    "WHERE authored.review_case_id=automatic.review_case_id)) "
    "AND EXISTS (SELECT 1 FROM automatic_decisions member "
    "WHERE member.review_case_id=automatic.review_case_id "
    "AND (member.decision_id=automatic.decision_id "
    "OR (member.policy_generation=automatic.policy_generation "
    "AND json_extract(member.document,'$.bundle_id')="
    "json_extract(automatic.document,'$.bundle_id'))) AND EXISTS ("
    + case_record_sql("member.review_case_id", "member.destination")
    + " AND "
    + _RESUMABLE_RECORD_SQL
    + ")) AND "
    + _unwritten_choice_sql("automatic.decision_id")
    + " UNION ALL SELECT d.decision_id FROM current_description_decisions p "
    "JOIN automatic_description_decisions d ON d.decision_id=p.decision_id "
    "WHERE d.decision_id IN (SELECT value FROM json_each(?)) AND "
    + _AUTOMATIC_POSTURE_SQL
    + _ACTIVE_GENERATION_DESCRIPTION_SQL
    + " AND EXISTS ("
    + case_record_sql("d.review_case_id", "'description'")
    + " AND "
    + _RESUMABLE_RECORD_SQL
    + ") AND "
    + _unwritten_choice_sql("d.decision_id")
)


# The plan lists fields in the order the owner reads them everywhere else.
_PLAN_DESTINATION_ORDER = json.dumps(
    [destination.value for destination in TargetDestination]
)

# The plan lists the (connection, library) pairs configured in Settings before
# it groups or limits; a NULL keeps every library's (#2605).
_PLAN_CONFIGURED_SQL = (
    "AND (? IS NULL OR EXISTS (SELECT 1 FROM json_each(?) AS configured "
    "WHERE json_extract(configured.value,'$[0]')=lineage.connection_name "
    "AND json_extract(configured.value,'$[1]')=lineage.library_name))"
)


# Entries each plan-read cache keeps. A plan file lists a work's rows together,
# so this bounds memory at any plan size without losing reuse (#1336).
_PLAN_REUSE = 256


_IDENTIFIER_IMPORT_ID = re.compile(r"identifier_import_[0-9a-f]{64}")
_GENRE_ANSWER_ID = re.compile(r"[0-9a-f]{64}")
_FILE_LINK_IDENTITY = {
    "edition": re.compile(r"97[89][0-9]{10}"),
    "recording": re.compile(r"[0-9A-Z]{10}"),
}


def _owner_link_source_valid(raw: dict[str, Any]) -> bool:
    """A search link names its source and title; a file link names neither,
    only its canonical ISBN-13 or ASIN (#1478)."""
    title = raw.get("title")
    if raw.get("source") == "search":
        return (
            raw.get("provider") in OWNER_LINK_PROVIDERS
            and type(title) is str
            and 1 <= len(title) <= 512
        )
    pattern = _FILE_LINK_IDENTITY.get(str(raw.get("scope")))
    identity = raw.get("identity")
    return (
        raw.get("source") == "file"
        and raw.get("provider") is None
        and title is None
        and pattern is not None
        and type(identity) is str
        and pattern.fullmatch(identity) is not None
    )


_ACTIVITY_SOURCE_KINDS = frozenset(
    {
        "field_effect",
        "field_effect_no_change",
        "human_decision",
        "description_decision",
        "description_preparation",
        "automatic_decision",
        "isbn_refusal",
        "cover_safeguard",
        "policy_transition",
        "owner_link",
        "identifier_import",
        "genre_answer_application",
    }
)


@dataclass(frozen=True, slots=True)
class _ActivityDependencies:
    """The immutable records one bounded Activity batch names, read once."""

    report_documents: dict[str, str]
    reports: dict[str, MetadataReport]
    policy_profiles: dict[str, MetadataPolicyProfile]
    automatic_decisions: dict[str, AutomaticDecision | CoverAutomaticDecision]
    automatic_authority: dict[
        tuple[str, str, str, str, int],
        tuple[ReviewCase, ProposalSet, ShadowOutcomeSet],
    ]
    authored_records: dict[
        str, tuple[AuthoredDescriptionDecision, DescriptionAdviceCandidate]
    ]
    replaced: dict[str, object]
    # Each owner decision's first plan and latest state, for a keep (#1523).
    went_back: dict[str, dict[str, object]]


@dataclass(slots=True)
class _ActivityRow:
    """One union row, in its selected column order.

    ``_activity_row`` checks what every source kind shares and fills ``raw``
    and ``change_id``; ``_shared_activity_record`` settles ``connection``,
    ``event_title`` and ``failure`` once the source's own checks have passed.
    """

    event_id: Any
    connection: Any
    destination: Any
    library: Any
    occurred_at: Any
    origin: Any
    report_id: Any
    state: Any
    work_id: Any
    document: Any
    projected_type: Any
    title: Any
    detail: Any
    source_kind: Any
    source_document: Any
    source_parent_id: Any
    source_sequence: Any
    source_identity: Any
    policy_from: Any
    policy_to: Any
    source_valid: Any
    # An owner row's copy of its work's authors, read when its report is
    # gone (ADR-0108).
    authors: Any
    _: KW_ONLY
    raw: dict[str, Any]
    change_id: str = ""
    event_title: str | None = None
    failure: str | None = None


def _activity_scalar(
    value: object, maximum: int = 512, *, nullable: bool = False
) -> str | None:
    if value is None and nullable:
        return None
    if type(value) is not str or not value or len(value) > maximum:
        raise FieldEffectError("persistence")
    return value


def _activity_row(values: tuple[Any, ...], document_limit: int) -> _ActivityRow:
    """Check what every Activity source shares before its own builder runs."""
    row = _ActivityRow(*values, raw={})
    if (
        row.source_valid != 1
        or type(row.document) is not str
        or not 2 <= len(row.document.encode("utf-8")) <= document_limit
    ):
        raise FieldEffectError("persistence")
    raw = json.loads(row.document)
    if type(raw) is not dict:
        raise FieldEffectError("persistence")
    row.raw = raw
    row.event_id = _activity_scalar(row.event_id, 128)
    _activity_scalar(row.connection, nullable=True)
    row.destination = _activity_scalar(row.destination)
    row.library = _activity_scalar(row.library)
    row.origin = _activity_scalar(row.origin)
    row.state = _activity_scalar(row.state)
    row.work_id = _activity_scalar(row.work_id)
    row.projected_type = _activity_scalar(row.projected_type, 32)
    if row.projected_type not in {
        "review",
        "policy",
        "metadata",
        "safety",
        "unknown",
    }:
        raise FieldEffectError("persistence")
    row.source_kind = _activity_scalar(row.source_kind)
    if row.source_kind not in _ACTIVITY_SOURCE_KINDS:
        raise FieldEffectError("persistence")
    change_id = (
        row.source_parent_id if row.source_kind == "field_effect" else row.event_id
    )
    if type(change_id) is not str or not change_id or len(change_id) > 128:
        raise FieldEffectError("persistence")
    row.change_id = change_id
    if row.source_document is not None and (
        type(row.source_document) is not str
        or not 2 <= len(row.source_document.encode("utf-8")) <= document_limit
    ):
        raise FieldEffectError("persistence")
    return row


@contextmanager
def _persisted_source_checks() -> Iterator[None]:
    """Refuse a source document its own checks cannot parse as persistence."""
    try:
        yield
    except (
        AutomaticDecisionError,
        HumanDecisionError,
        TypeError,
        ValueError,
    ) as error:
        raise FieldEffectError("persistence") from error


def _shared_activity_record(
    row: _ActivityRow,
    authored_records: dict[
        str, tuple[AuthoredDescriptionDecision, DescriptionAdviceCandidate]
    ],
) -> dict[str, object]:
    """Finish the checks every source shares and begin its closed record."""
    row.event_title = _activity_scalar(row.title, nullable=True)
    row.authors = _activity_scalar(row.authors, 65_536, nullable=True)
    row.failure = _activity_scalar(row.raw.get("failure"), nullable=True)
    if row.report_id is not None:
        _activity_scalar(row.report_id)
    if row.source_kind == "field_effect" and row.report_id is None:
        # An older field-effect event may not have a persisted
        # decision-to-report lineage. Keep that canonical event
        # value-free rather than substituting a later current report.
        row.connection = None
    # Every fact below leaves its builder from the document that was just
    # checked against its own identity, or, for an owner decision that chose
    # a value, from that decision's own first plan (the value its write
    # replaced), so an Activity row is a function of immutable records -- a
    # later catalogue change cannot move it.
    # The owner-facing words are composed one layer out, where the
    # pinned report is already parsed; ``record`` is the closed
    # private carrier the application consumes and removes, the
    # same way ``connection`` and ``report_id`` are consumed there.
    durable: dict[str, object] = {"source_kind": row.source_kind}
    if row.source_kind == "description_preparation":
        durable.update(advised=True, engine=row.raw["engine"], model=row.raw["model"])
    if row.source_identity in authored_records:
        authored, candidate = authored_records[row.source_identity]
        durable["advised"] = True
        durable["engine"] = candidate.engine
        durable["model"] = candidate.model
        durable["target_fingerprint"] = authored.target_fingerprint
        if row.source_kind == "description_decision":
            # The description written, as its visible text and copy, never
            # the adviser's own markup (#2003). Unreadable advice can't be
            # chosen; were it ever, its text shows as text.
            advised = advised_description(candidate.output.description)
            durable["selected_value"] = {
                "kind": "text",
                "value": candidate.output.description
                if advised is None
                else advised[0],
            }
            if advised is not None and advised[1] is not None:
                durable["selected_form"] = advised[1]
    return durable


def _activity_event(
    row: _ActivityRow, failure: str | None, durable: dict[str, object]
) -> dict[str, object]:
    return {
        "change_id": row.change_id,
        **(
            {"transition_id": row.change_id}
            if row.source_kind == "field_effect"
            else {}
        ),
        "connection": row.connection,
        "destination": row.destination,
        "event_id": row.event_id,
        "event_type": row.projected_type,
        "failure": failure,
        "library": row.library,
        "occurred_at": row.occurred_at,
        "origin": row.origin,
        "report_id": row.report_id,
        "state": row.state,
        "work_id": row.work_id,
        **({"work_label": row.event_title} if row.event_title else {}),
        # The copy's author label is attached whenever the row has a copy;
        # while the row's report is there, the report's own label overrides
        # it (`project_readable_activity_event`, ADR-0108).
        **(
            {"author_label": author_label(json.loads(row.authors))}
            if row.authors is not None
            else {}
        ),
        "record": durable,
    }


def _finished_activity_event(
    row: _ActivityRow, durable: dict[str, object]
) -> dict[str, object]:
    if row.failure is not None:
        durable["failure"] = row.failure
    if type(row.occurred_at) is not int or not 0 <= row.occurred_at <= 253_402_300_799:
        raise FieldEffectError("persistence")
    return _activity_event(row, row.failure, durable)


def _activity_automatic_decisions(
    rows: list[tuple[Any, ...]], document_limit: int
) -> dict[str, AutomaticDecision | CoverAutomaticDecision]:
    """Parse each automatic decision the batch names exactly once."""
    # An automatic Activity row needs the value the policy selected,
    # not only the policy's name. Reconstruct it from the immutable
    # authority documents the decision names. Several decisions can
    # share one review aggregate, so retrieve and parse each aggregate
    # once rather than duplicating its bounded private documents for
    # every field on the page.
    automatic_decisions: dict[str, AutomaticDecision | CoverAutomaticDecision] = {}
    try:
        for row in rows:
            if row[13] != "automatic_decision":
                continue
            document = row[9]
            if (
                row[20] != 1
                or type(document) is not str
                or not 2 <= len(document.encode("utf-8")) <= document_limit
            ):
                raise FieldEffectError("persistence")
            # History: a decision a newer version's manifest no longer
            # qualifies still happened and is shown (#1261).
            automatic_decision = parse_automatic_history(document)
            if (
                automatic_decision.decision_id != row[17]
                or automatic_decision.decision_id in automatic_decisions
            ):
                raise FieldEffectError("persistence")
            automatic_decisions[automatic_decision.decision_id] = automatic_decision
    except (AutomaticDecisionError, TypeError, ValueError) as error:
        raise FieldEffectError("persistence") from error
    return automatic_decisions


_ActivityArmScope = Callable[[str, str, str], str]

# Only the selected non-search ledger page needs guarded report scalars.
# Search retains its streaming projection and validate-before-match order.
_ACTIVITY_REPORT_SCALARS = {
    "connection": "CASE WHEN typeof(report.document)='text' AND length(CAST(report.document AS BLOB)) BETWEEN 2 AND 2097152 AND json_valid(report.document) THEN json_extract(report.document, '$.target.connection') END",
    "library": "CASE WHEN typeof(report.document)='text' AND length(CAST(report.document AS BLOB)) BETWEEN 2 AND 2097152 AND json_valid(report.document) THEN json_extract(report.document, '$.target.library') END",
    "work_id": "CASE WHEN typeof(report.document)='text' AND length(CAST(report.document AS BLOB)) BETWEEN 2 AND 2097152 AND json_valid(report.document) THEN json_extract(report.document, '$.target.item') END",
    "title": "CASE WHEN typeof(report.document)='text' AND length(CAST(report.document AS BLOB)) BETWEEN 2 AND 2097152 AND json_valid(report.document) THEN json_extract(report.document, '$.target.fields[0].value') END",
}
_ACTIVITY_ISBN_TITLE = "CASE WHEN json_valid(report.document) THEN json_extract(report.document, '$.target.fields[0].value') END"
_ACTIVITY_LEDGER_COLUMNS = (
    "event_id,connection,destination,library,occurred_at,origin,report_id,state,"
    "work_id,document,event_type,title,detail,source_kind,source_document,"
    "source_parent_id,source_sequence,source_identity,policy_from,policy_to,source_valid"
    ",authors,report_target"
)
_ACTIVITY_GROUP_IDENTITY = (
    "CASE WHEN source_kind='field_effect' THEN source_parent_id ELSE event_id END"
)
# One total order everywhere: a ranked row is unique on its window
# partition, so the kind and group identity break any remaining tie
# explicitly rather than through sorter stability (#1218).
_ACTIVITY_ORDER = " ORDER BY occurred_at DESC,event_id DESC,source_kind," + (
    _ACTIVITY_GROUP_IDENTITY
)
_ACTIVITY_SELECT = (
    "SELECT event_id,connection,destination,library,occurred_at,origin,"
    "report_id,state,work_id,document,event_type,title,detail,source_kind,"
    "source_document,source_parent_id,source_sequence,source_identity,"
    "policy_from,policy_to,source_valid,authors FROM activity_events"
)
_SELECTED_ACTIVITY_PROJECTION = ", selected_activity_events AS MATERIALIZED ("
_RESTORED_ACTIVITY_PROJECTION = (
    " FROM selected_activity_events event LEFT JOIN metadata_reports report "
    "ON report.report_id=event.report_id "
    "ORDER BY event.occurred_at DESC,event.event_id DESC,event.source_kind,"
    "CASE WHEN event.source_kind='field_effect' THEN event.source_parent_id "
    "ELSE event.event_id END"
)


# Rows of one ranking partition tie on time and identifier only as
# out-of-band duplicates: candidates of one attempt, an ISBN outcome
# and its BLOB twin, or one automatic decision id in both decision
# ledgers. The lowest witnessed identifier ranks first, and a cover
# selection before an automatic decision, so the choice never depends
# on scan, storage or arm order (#1218).
_ACTIVITY_RANK_ORDER = (
    " ORDER BY CASE WHEN source_kind='field_effect' THEN source_sequence END DESC, "
    "occurred_at DESC,event_id DESC,source_tiebreak"
)


def _activity_projection(requested: str, events: str) -> str:
    """Rank the union arms into one row per (source kind, group identity)."""
    return (
        "WITH "
        + requested
        + "raw_activity_events("
        + _ACTIVITY_LEDGER_COLUMNS
        + ",source_tiebreak) AS ("
        + events
        + "), ranked_activity_events AS (SELECT raw_activity_events.*, "
        "row_number() OVER (PARTITION BY source_kind,"
        + _ACTIVITY_GROUP_IDENTITY
        + _ACTIVITY_RANK_ORDER
        + ") AS activity_rank, "
        "min(source_valid) OVER (PARTITION BY source_kind,"
        + _ACTIVITY_GROUP_IDENTITY
        + ") AS group_valid FROM raw_activity_events), "
        "activity_events("
        + _ACTIVITY_LEDGER_COLUMNS
        + ") AS (SELECT "
        + _ACTIVITY_LEDGER_COLUMNS.replace(
            "source_valid", "CASE WHEN group_valid=1 THEN source_valid ELSE 0 END"
        )
        + " FROM ranked_activity_events WHERE activity_rank=1) "
    )


def _requested_activity(
    candidates: Sequence[tuple[object, object]],
) -> tuple[str, list[object]]:
    """Name whole ranking partitions, and the parameters that bind them.

    Bound values keep every byte of an identity, which SQLite's text functions
    would cut at a NUL; so an ISBN refusal also names its outcome set here.
    """
    named = list(candidates)
    named += [
        ("isbn_outcome", identity.removesuffix(":isbn"))
        for kind, identity in candidates
        if kind == "isbn_refusal" and type(identity) is str
    ]
    return (
        "requested(kind,identity) AS MATERIALIZED (VALUES "
        + ",".join(["(?,?)"] * len(named))
        + "), ",
        [value for pair in named for value in pair],
    )


_REQUESTED_ACTIVITY_PREDICATE = (
    "(source_kind,"
    + _ACTIVITY_GROUP_IDENTITY
    + ") IN (SELECT kind,identity FROM requested)"
)


_DOCUMENT_READABLE = (
    "typeof(event.document)='text' AND length(CAST(event.document AS BLOB)) "
    "BETWEEN 2 AND 2097152 AND json_valid(event.document)"
)
# A write event's type, by its kind and its document's failure and origin.
_FIELD_EFFECT_EVENT_TYPE = (
    "CASE WHEN event.kind IN ('retryable','stale','superseded','abandoned') "
    f"OR CASE WHEN {_DOCUMENT_READABLE} THEN json_extract(event.document, '$.failure') "
    "END IS NOT NULL THEN 'safety' "
    f"WHEN CASE WHEN {_DOCUMENT_READABLE} THEN json_extract(event.document, '$.origin') "
    "END='human' THEN 'review' "
    f"WHEN CASE WHEN {_DOCUMENT_READABLE} THEN json_extract(event.document, '$.origin') "
    "END='automatic_policy' THEN 'metadata' ELSE 'unknown' END"
)
# A cover consideration event's type, by its kind.
_COVER_SAFEGUARD_EVENT_TYPE = (
    "CASE WHEN event.kind IN ('stale','superseded') THEN 'safety' "
    "WHEN event.kind='automatic_prepared' THEN 'metadata' "
    "WHEN event.kind IN ('owner_retry_prepared','selected','kept_incumbent',"
    "'no_action') THEN 'review' ELSE 'unknown' END"
)
# Not a recorded choice: Automatic's and the owner's each have their own arm.
_COVER_SAFEGUARD_UNCHOSEN = (
    "(event.kind<>'selected' OR NOT EXISTS (SELECT 1 FROM automatic_cover_selections "
    "selection WHERE selection.decision_id=event.decision_id)) "
    "AND (event.kind NOT IN ('selected','kept_incumbent','no_action') OR NOT EXISTS ("
    "SELECT 1 FROM owner_cover_selections selection "
    "WHERE selection.decision_id=event.decision_id))"
)
# A valid automatic preparation that asked no reviewer, which Activity leaves
# out (#2320); it reads the consideration's report as ``report``.
_COVER_SAFEGUARD_UNASKED = (
    "CASE WHEN event.kind='automatic_prepared' AND typeof(event.document)='text' "
    "AND length(CAST(event.document AS BLOB)) BETWEEN 2 AND 2097152 "
    "AND json_valid(event.document) AND typeof(consideration.document)='text' "
    "AND length(CAST(consideration.document AS BLOB)) BETWEEN 2 AND 12582912 "
    "AND json_valid(consideration.document) AND report.report_id=review.report_id "
    "AND report.document_digest="
    "json_extract(consideration.document,'$.report_document_digest') "
    "THEN json_extract(consideration.document, '$.reviewer_status') IS 'unavailable' "
    "AND json_extract(consideration.document, '$.reviewer_engine') IS NULL "
    "ELSE 0 END"
)


def _read_with(read: str, value: str) -> str:
    """``value``, once ``read`` has been evaluated: a read that fails fails it."""
    return f"CASE WHEN ({read}) IS NULL THEN {value} ELSE {value} END"


# The rows `_activity_keys` selects, as the arms of `_ACTIVITY_ARMS` and
# `_isbn_refusal_arm` would rank them, read as (event id, time, event type)
# and, where a partition can hold more than one row, a tiebreak. Each arm
# keeps its source table, the inner joins and conditions that decide which
# rows it has, and the expressions of these columns; a left join only adds
# columns these keys do not read. The identity of a kind ranked as a single
# row is its table's primary key or a unique column, and every inner join
# reaches a primary key or unique column, so each such row is alone in its
# partition. A write plan's partition is its plan and ranks its last event
# first: (plan, sequence) is unique, so its latest event is exactly the row
# of the plan's highest sequence. The whole union reads every row's columns,
# so a document it cannot read refuses the ledger wherever its row falls; an
# arm whose columns read such a document evaluates the same reads in its
# time, which every key reads, and in its type where a type predicate could
# be tested first, and so refuses the same rows.
# A report document is read at each path the arms read: SQLite reads a BLOB
# document as JSONB and walks only the path it is asked for.
_REPORT_READ = "+".join(
    f"(json_extract(report.document,'$.target.{path}') IS NULL)"
    for path in ("connection", "library", "item", "fields[0].value")
)
_ATTEMPT_READ = (
    _REPORT_READ + "+(json_object("
    "'attempt_id',attempt.attempt_id,'engine',attempt.engine,'model',attempt.model,"
    "'state',attempt.state,'failure',attempt.failure,'updated_at',attempt.updated_at)"
    " IS NULL)"
)
_SAFEGUARD_READ = "json_extract(consideration.document, '$.reviewer_status')"
_LINK_READ = (
    "json_object('action',link.action,'scope',COALESCE(link.scope,prior.scope),"
    "'provider',COALESCE(link.provider,prior.provider),'title',"
    "COALESCE(link.display_title,prior.display_title),'source',"
    "COALESCE(prior.source,link.source),'identity',"
    "COALESCE(link.record_identity,prior.record_identity))"
)
_IMPORT_READ = (
    "json_object('kind',event.kind,'import_id',event.import_id,'rows',held.row_count,"
    "'linked',held.will_link,'affected',event.affected)"
)
# One genre answer application and its works' outcomes, counted (#1347): the
# rows the press has reached so far, each outcome apart.
_GENRE_ANSWER_COUNTS = (
    "(SELECT json_object('listed',applied.listed,'chosen',"
    "count(CASE WHEN work.outcome='chosen' THEN 1 END),'skipped',json_object("
    + ",".join(
        f"'{outcome}',count(CASE WHEN work.outcome='{outcome}' THEN 1 END)"
        for outcome in GENRE_ANSWER_OUTCOMES
        if outcome != "chosen"
    )
    + ")) FROM genre_answer_application_works work "
    "WHERE work.application_id=applied.application_id)"
)
_GENRE_ANSWER_READ = (
    "json_object('application_id',applied.application_id,'name',applied.name,"
    "'genres',json(applied.genres),'counts',json(" + _GENRE_ANSWER_COUNTS + "))"
)
_DESCRIPTION_READ = (
    _REPORT_READ + "+(json_extract(decision.document,'$.origin') IS NULL)"
)
_ACTIVITY_SINGLE_KEYS = (
    (
        "field_effect",
        f"""
            SELECT event.plan_id AS change_id, event.occurred_at AS occurred_at,
                   event.event_id AS event_id,
                   {_FIELD_EFFECT_EVENT_TYPE} AS event_type
              FROM field_effects effect
              JOIN field_effect_events event ON event.plan_id=effect.plan_id
               AND event.sequence=(SELECT max(latest.sequence) FROM field_effect_events latest
                                    WHERE latest.plan_id=effect.plan_id)""",
    ),
    (
        "human_decision",
        """
            SELECT event.event_id, event.occurred_at, event.event_id, 'review'
              FROM human_decision_events event
              JOIN human_decisions decision ON decision.decision_id=event.decision_id
             WHERE event.kind<>'human_decision_carried'""",
    ),
    (
        "description_preparation",
        f"""
            SELECT attempt.attempt_id,
                   {_read_with(_ATTEMPT_READ, "attempt.updated_at")},
                   attempt.attempt_id, {_read_with(_ATTEMPT_READ, "'metadata'")}
              FROM description_advice_attempts attempt
              JOIN review_cases review ON review.review_case_id=json_extract(attempt.binding_document,'$.review_case_id')
              JOIN metadata_reports report ON report.report_id=review.report_id""",
    ),
    (
        "field_effect_no_change",
        """
            SELECT no_change.event_id, no_change.occurred_at, no_change.event_id,
                   CASE no_change.origin WHEN 'human' THEN 'review' ELSE 'metadata' END
              FROM field_effect_no_changes no_change""",
    ),
    (
        "cover_safeguard",
        f"""
            SELECT event.event_id,
                   {_read_with(_SAFEGUARD_READ, "event.occurred_at")},
                   event.event_id,
                   {_read_with(_SAFEGUARD_READ, _COVER_SAFEGUARD_EVENT_TYPE)}
              FROM cover_consideration_events event
              JOIN cover_considerations consideration ON consideration.consideration_id=event.consideration_id
              JOIN review_cases review ON review.review_case_id=event.review_case_id
         LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id
             WHERE {_COVER_SAFEGUARD_UNCHOSEN}
               AND NOT {_COVER_SAFEGUARD_UNASKED}""",
    ),
    # The owner's cover choices share their kind with the events above; their
    # ids have another prefix. CROSS JOIN keeps SQLite from reading every
    # decision to find them.
    (
        "cover_safeguard",
        """
            SELECT selection.selection_id, decision.occurred_at,
                   selection.selection_id, 'review'
              FROM owner_cover_selections selection
        CROSS JOIN human_decisions decision ON decision.decision_id=selection.decision_id
             WHERE decision.carried_from IS NULL""",
    ),
    (
        "policy_transition",
        """
            SELECT transition.transition_id, transition.updated_at,
                   transition.transition_id, 'policy'
              FROM metadata_policy_transitions transition""",
    ),
    (
        "owner_link",
        f"""
            SELECT link.link_row_id, {_read_with(_LINK_READ, "link.occurred_at")},
                   link.link_row_id, {_read_with(_LINK_READ, "'review'")}
              FROM owner_links link
         LEFT JOIN owner_links prior ON link.action='withdraw'
               AND prior.connection_name=link.connection_name AND prior.library_name=link.library_name
               AND prior.item_id=link.item_id AND prior.sequence=link.sequence-1
             WHERE link.import_id IS NULL""",
    ),
    (
        "identifier_import",
        f"""
            SELECT event.event_id, {_read_with(_IMPORT_READ, "event.occurred_at")},
                   event.event_id, {_read_with(_IMPORT_READ, "'review'")}
              FROM identifier_import_events event
              JOIN identifier_imports held ON held.import_id=event.import_id""",
    ),
    (
        "genre_answer_application",
        f"""
            SELECT applied.application_id,
                   {_read_with(_GENRE_ANSWER_READ, "applied.created_at")},
                   applied.application_id, {_read_with(_GENRE_ANSWER_READ, "'review'")}
              FROM genre_answer_applications applied""",
    ),
)
# Kinds whose partition can hold more than one row stay ranked, by the
# whole-union order: one automatic decision id in both decision ledgers, a
# description id in both description tables, and an ISBN outcome set's
# fields and its BLOB twin (#1218).
_ACTIVITY_RANKED_KEYS = (
    (
        # The union joins an automatic choice's report but reads none of it:
        # its report scalars are NULL in the key statement, so neither half
        # reads one here.
        "automatic_decision",
        f"""
            SELECT decision.decision_id AS event_id, decision.occurred_at AS occurred_at,
                   'metadata' AS event_type, 1 AS source_tiebreak
              FROM automatic_decisions decision
              JOIN review_cases review ON review.review_case_id=decision.review_case_id
              JOIN metadata_reports report ON report.report_id=review.report_id
            UNION ALL
            SELECT selection.decision_id,
                   {_read_with("json_extract(selection.document,'$.decision_document')", "selection.occurred_at")},
                   'metadata', 0
              FROM automatic_cover_selections selection
              JOIN cover_considerations consideration ON consideration.consideration_id=selection.consideration_id
              JOIN review_cases review ON review.review_case_id=consideration.review_case_id""",
    ),
    (
        "description_decision",
        f"""
            SELECT decision.decision_id AS event_id,
                   {_read_with(_DESCRIPTION_READ, "json_extract(decision.document,'$.occurred_at')")} AS occurred_at,
                   CASE json_extract(decision.document,'$.origin') WHEN 'human' THEN 'review' ELSE 'metadata' END AS event_type,
                   0 AS source_tiebreak
              FROM owner_authored_descriptions decision
         LEFT JOIN review_cases review ON review.review_case_id=decision.review_case_id
         LEFT JOIN metadata_reports report ON report.report_id=review.report_id
             WHERE NOT EXISTS (SELECT 1 FROM owner_authored_description_questions question
                    WHERE question.decision_id=decision.decision_id AND question.carried_from IS NOT NULL)
            UNION ALL
            SELECT decision.decision_id,
                   {_read_with(_DESCRIPTION_READ, "json_extract(decision.document,'$.occurred_at')")},
                   CASE json_extract(decision.document,'$.origin') WHEN 'human' THEN 'review' ELSE 'metadata' END, 0
              FROM automatic_description_decisions decision
              JOIN description_advice_candidates candidate ON candidate.candidate_id=decision.candidate_id
              JOIN review_cases review ON review.review_case_id=decision.review_case_id
              JOIN metadata_reports report ON report.report_id=review.report_id""",
    ),
    (
        "isbn_refusal",
        """
            SELECT outcome.outcome_set_id || ':isbn' AS event_id, outcome.evaluated_at AS occurred_at,
                   'metadata' AS event_type, outcome.outcome_set_id AS source_tiebreak
              FROM shadow_decision_outcomes outcome
              JOIN metadata_reports report ON report.report_id=outcome.report_id
              JOIN json_each(CASE WHEN json_valid(outcome.document) THEN outcome.document ELSE '{}' END, '$.outcomes') field
             WHERE json_extract(field.value, '$.destination')='isbn'
               AND json_extract(field.value, '$.reason_code') IN (
                   'source_value_absent','source_unavailable','source_value_malformed_or_incomplete',
                   'source_values_conflict','source_value_insufficient_association')""",
    ),
)


def _activity_keys(predicate: str) -> str:
    """Select the keys the whole union ranks as ``_activity_projection`` does.

    The union is never ranked whole: each kind is read on its own, from the
    few columns its keys need, and only a kind whose partition can hold
    several rows is ranked. A wide row here would spill the documents of the
    whole history into the container's small temp space (#2249); the wide
    rows are read afterwards, for the keys a page or a search batch selects.
    """
    keys = [f"SELECT '{kind}',* FROM ({arm})" for kind, arm in _ACTIVITY_SINGLE_KEYS]
    keys += [
        f"SELECT '{kind}',event_id,occurred_at,event_id,event_type FROM ("
        "SELECT *,row_number() OVER (PARTITION BY event_id ORDER BY occurred_at "
        f"DESC,event_id DESC,source_tiebreak) AS activity_rank FROM ({arm})) "
        "WHERE activity_rank=1"
        for kind, arm in _ACTIVITY_RANKED_KEYS
    ]
    return (
        "WITH activity_key_rows(source_kind,change_id,occurred_at,event_id,"
        "event_type) AS ("
        + "\n            UNION ALL ".join(keys)
        + "), activity_keys AS (SELECT source_kind,change_id,occurred_at,event_id "
        "FROM activity_key_rows WHERE " + predicate + ") "
    )


_ACTIVITY_KEY_ORDER = " ORDER BY occurred_at DESC,event_id DESC,source_kind,change_id"
# The keys in the order SQLite reads them, each with what `_ranked_key` needs
# to place it in `_ACTIVITY_KEY_ORDER` itself. Text is read as its bytes, as
# BINARY compares it, and a key whose order this cannot reproduce is marked.
_ACTIVITY_KEY_SCAN = (
    "SELECT source_kind,CAST(change_id AS BLOB),"
    "CASE WHEN typeof(occurred_at) IN ('integer','real') THEN occurred_at END,"
    "CAST(event_id AS BLOB),typeof(occurred_at) IN ('integer','real') "
    "AND typeof(event_id)='text' AND typeof(change_id)='text' "
    "AND instr(CAST(event_id AS BLOB),x'00')=0 FROM activity_keys"
)
_DESCENDING_BYTES = bytes(range(255, -1, -1))
# Keys held to place one page, and rendered matches held to place one search
# page as the old batches held its page and the last; a deeper page is placed
# by its times first.
_HELD_ACTIVITY_KEYS = 4096
_HELD_SEARCH_MATCHES = 200
_RankedKey: TypeAlias = tuple[int | float, bytes, str, bytes]


class _UnrankedKey(Exception):
    """A key `_ranked_keys` cannot place: SQLite orders the ledger instead."""


def _ranked_keys(rows: Iterable[tuple[Any, ...]]) -> Iterator[_RankedKey]:
    """Each scanned key as a tuple that ascends in `_ACTIVITY_KEY_ORDER`.

    The order is newest time, then the event id descending, then the kind and
    the change id ascending. A number ascends negated; an event id without a
    NUL byte descends as its complemented bytes ended by 0xFF, which sorts
    after any complemented byte, so a shorter id still follows a longer one
    that begins with it. Any other key raises `_UnrankedKey`.
    """
    for kind, change, occurred_at, event, ordinary in rows:
        if not ordinary or type(kind) is not str:
            raise _UnrankedKey
        yield (
            -occurred_at,
            event.translate(_DESCENDING_BYTES) + b"\xff",
            kind,
            change,
        )


def _activity_key(key: _RankedKey) -> tuple[str, str]:
    """The (kind, change id) a ranked key names, decoded as SQLite would."""
    return key[2], key[3].decode("utf-8")


_Ranked = TypeVar("_Ranked", bound=tuple[Any, ...])


class _RankedWindow(Generic[_Ranked]):
    """One page of items, chosen from items offered in any order.

    Each item is a tuple whose first element is its `_RankedKey`; keys are
    unique, so nothing after it is ever compared. The window holds the first
    ``offset + size`` items while that is at most ``limit``, or when told
    to, and always the last ``size`` items, which answer a page past the end.
    Past that bound it keeps only each key's time, so `page_times` can narrow
    a second read to the page.
    """

    def __init__(
        self, offset: int, size: int, limit: int, *, held: bool = False
    ) -> None:
        self.offset = offset
        self.size = size
        self.held = held or offset + size <= limit
        self.total = 0
        self.last: _Ranked | None = None
        self._latest: list[_Ranked] = []
        self._times = None if self.held else array("q")

    def _offered(self, items: Iterable[_Ranked]) -> Iterator[_Ranked]:
        latest, times = self._latest, self._times
        for item in items:
            self.total += 1
            if self.last is None or item > self.last:
                self.last = item
            if len(latest) < self.size:
                heapq.heappush(latest, item)
            elif item > latest[0]:
                heapq.heapreplace(latest, item)
            if times is not None:
                if type(item[0][0]) is not int:
                    raise _UnrankedKey
                times.append(-item[0][0])
            yield item

    def take(self, items: Iterable[_Ranked]) -> list[_Ranked]:
        """Offer every item; the page's items, in order, when they are held."""
        offered = self._offered(items)
        if self.held:
            return heapq.nsmallest(self.offset + self.size, offered)[self.offset :]
        for _ in offered:
            pass
        return []

    def page_count(self) -> int:
        return max(1, (self.total + self.size - 1) // self.size)

    def final_page(self) -> list[_Ranked]:
        """The last page's items, in order."""
        count = self.total % self.size or self.size
        return sorted(self._latest)[-count:] if self.total else []

    def page_times(self) -> tuple[int, int, int]:
        """The newest and oldest time the page shows, and how many keys are newer.

        Every key between the two times is on the page or shares a time with
        one that is, so a read of that range, less the newer keys, places it.
        """
        times = sorted(cast(array[int], self._times), reverse=True)
        newest = times[self.offset]
        oldest = times[min(self.offset + self.size, len(times)) - 1]
        return newest, oldest, bisect_left(times, -newest, key=lambda time: -time)


def _restored_activity_columns() -> str:
    """Re-read guarded report scalars for the selected rows only."""
    # Materialization makes guarded report scalar extraction a page-bounded
    # operation, after grouping, filtering, count and offset selection.
    restored_columns = []
    for name in _ACTIVITY_LEDGER_COLUMNS.split(",")[:-1]:
        if name in _ACTIVITY_REPORT_SCALARS:
            source_condition = (
                "event.source_kind IN ('field_effect','human_decision',"
                "'automatic_decision','field_effect_no_change','cover_safeguard')"
                if name == "title"
                else "(event.report_target=1 OR event.source_kind IN "
                "('human_decision','cover_safeguard'))"
            )
            isbn_case = (
                " WHEN event.source_kind='isbn_refusal' THEN " + _ACTIVITY_ISBN_TITLE
                if name == "title"
                else ""
            )
            # A row whose report a regeneration took keeps the title, library
            # and work id its arm read from the ledger copies; its connection
            # is the report's alone (ADR-0108).
            restored = (
                _ACTIVITY_REPORT_SCALARS[name]
                if name == "connection"
                else "COALESCE("
                + _ACTIVITY_REPORT_SCALARS[name]
                + ",event."
                + name
                + ")"
            )
            restored_columns.append(
                "CASE WHEN "
                + source_condition
                + " THEN "
                + restored
                + isbn_case
                + " ELSE event."
                + name
                + " END AS "
                + name
            )
        else:
            restored_columns.append("event." + name)
    return ",".join(restored_columns)


def _field_effect_arm(scope: _ActivityArmScope, scalar: dict[str, str]) -> str:
    """Every field-effect transition, grouped by plan."""
    return f"""
            SELECT event.event_id, effect.connection_name, effect.destination,
                   effect.library_name, event.occurred_at,
                   COALESCE(CASE WHEN typeof(event.document)='text' AND length(CAST(event.document AS BLOB)) BETWEEN 2 AND 2097152 AND json_valid(event.document) THEN json_extract(event.document, '$.origin') END, 'unknown'),
                   COALESCE(human_review.report_id,automatic_review.report_id,cover_review.report_id,description_review.report_id), event.kind, effect.work_id, event.document,
                   {_FIELD_EFFECT_EVENT_TYPE},
                   COALESCE({scalar["title"]}, effect.display_title), NULL, 'field_effect', NULL, event.plan_id, event.sequence, effect.decision_id, NULL, NULL,
                   CASE WHEN typeof(event.document)='text' AND length(CAST(event.document AS BLOB)) BETWEEN 2 AND 2097152 AND json_valid(event.document) THEN 1 ELSE 0 END, effect.display_authors, 0, 0
              FROM field_effect_events event
              JOIN field_effects effect ON effect.plan_id=event.plan_id{_PLAN_REPORT_JOIN_SQL}{scope("field_effect", "event.plan_id", "WHERE")}"""


def _human_decision_arm(scope: _ActivityArmScope, scalar: dict[str, str]) -> str:
    """Every recorded owner decision but a carried one: the question check
    carried an earlier answer, which already has its row (ADR-0108, Q1).

    Once a regeneration took its case and report, the row reads its work and
    title from the decision's copies and names no connection or report, as an
    owner link's row does (ADR-0108).
    """
    return f"""
            SELECT event.event_id, {scalar["connection"]}, event.destination,
                   COALESCE({scalar["library"]}, decision.library_name), event.occurred_at, 'human', report.report_id,
                   decision.outcome, COALESCE({scalar["work_id"]}, decision.item_id), event.document, 'review', COALESCE({scalar["title"]}, decision.display_title), NULL, 'human_decision', decision.document, event.review_case_id, NULL, event.decision_id, NULL, NULL,
                   CASE WHEN typeof(event.document)='text' AND length(CAST(event.document AS BLOB)) BETWEEN 2 AND 2097152 AND json_valid(event.document) THEN 1 ELSE 0 END, decision.display_authors, 0, 0
              FROM human_decision_events event
              JOIN human_decisions decision ON decision.decision_id=event.decision_id
         LEFT JOIN review_cases review ON review.review_case_id=event.review_case_id
         LEFT JOIN metadata_reports report ON report.report_id=review.report_id
             WHERE event.kind<>'human_decision_carried'{scope("human_decision", "event.event_id", "AND")}"""


def _automatic_decision_arm(scope: _ActivityArmScope, scalar: dict[str, str]) -> str:
    """Every recorded automatic policy decision."""
    return f"""
            SELECT decision.decision_id, {scalar["connection"]}, decision.destination,
                   {scalar["library"]}, decision.occurred_at, 'automatic_policy', review.report_id,
                   'recorded', {scalar["work_id"]}, decision.document, 'metadata', {scalar["title"]}, NULL, 'automatic_decision', NULL, decision.review_case_id, NULL, decision.decision_id, NULL, NULL,
                   CASE WHEN typeof(decision.document)='text' AND length(CAST(decision.document AS BLOB)) BETWEEN 2 AND 2097152 AND json_valid(decision.document) THEN 1 ELSE 0 END, NULL, 1, 1
              FROM automatic_decisions decision
              JOIN review_cases review ON review.review_case_id=decision.review_case_id
              JOIN metadata_reports report ON report.report_id=review.report_id{scope("automatic_decision", "decision.decision_id", "WHERE")}"""


def _description_preparation_arm(
    scope: _ActivityArmScope, scalar: dict[str, str]
) -> str:
    """Every description adviser attempt."""
    return f"""
            SELECT attempt.attempt_id, json_extract(report.document,'$.target.connection'), 'description',
                   json_extract(report.document,'$.target.library'), attempt.updated_at, 'adviser', review.report_id,
                   attempt.state, json_extract(report.document,'$.target.item'),
                   json_object('attempt_id',attempt.attempt_id,'engine',attempt.engine,'model',attempt.model,'state',attempt.state,'failure',attempt.failure,'updated_at',attempt.updated_at),
                   'metadata', json_extract(report.document,'$.target.fields[0].value'), NULL,
                   'description_preparation', candidate.document, review.review_case_id, NULL, attempt.attempt_id, NULL, NULL, 1, NULL, 0, candidate.candidate_id
              FROM description_advice_attempts attempt
              JOIN review_cases review ON review.review_case_id=json_extract(attempt.binding_document,'$.review_case_id')
              JOIN metadata_reports report ON report.report_id=review.report_id
              LEFT JOIN description_advice_candidates candidate ON candidate.attempt_id=attempt.attempt_id{scope("description_preparation", "attempt.attempt_id", "WHERE")}"""


def _description_decision_arm(scope: _ActivityArmScope, scalar: dict[str, str]) -> str:
    """Every authored description decision, the owner's and Automatic's."""
    return "\n            UNION ALL".join(
        _description_decision_half_arm(scope, table)
        for table in ("owner_authored_descriptions", "automatic_description_decisions")
    )


def _description_decision_half_arm(scope: _ActivityArmScope, table: str) -> str:
    # The owner's half is ledger: once a regeneration took its candidate,
    # case and report, it reads its work, title and candidate from its own
    # copies and names no connection or report. A row the question check
    # carried has no row of its own: the original it was carried from has
    # one (ADR-0108, Q1). Automatic's is derived and goes with them.
    owner = table == "owner_authored_descriptions"
    join = "LEFT JOIN" if owner else "JOIN"
    carried = (
        " WHERE NOT EXISTS (SELECT 1 FROM owner_authored_description_questions "
        "question WHERE question.decision_id=decision.decision_id "
        "AND question.carried_from IS NOT NULL)"
        if owner
        else ""
    )
    library, item, title, candidate, authors = (
        (
            "decision.library_name",
            "decision.item_id",
            "decision.display_title",
            "decision.candidate_document",
            "decision.display_authors",
        )
        if owner
        else ("NULL", "NULL", "NULL", "NULL", "NULL")
    )
    return f"""
            SELECT decision.decision_id, json_extract(report.document,'$.target.connection'), 'description',
                   COALESCE(json_extract(report.document,'$.target.library'), {library}), json_extract(decision.document,'$.occurred_at'), json_extract(decision.document,'$.origin'), report.report_id,
                   'recorded', COALESCE(json_extract(report.document,'$.target.item'), {item}), decision.document,
                   CASE json_extract(decision.document,'$.origin') WHEN 'human' THEN 'review' ELSE 'metadata' END,
                   COALESCE(json_extract(report.document,'$.target.fields[0].value'), {title}), NULL, 'description_decision', COALESCE(candidate.document, {candidate}), decision.review_case_id, NULL, decision.decision_id, NULL, NULL,
                   CASE WHEN length(CAST(decision.document AS BLOB)) BETWEEN 2 AND 16384 AND json_valid(decision.document) THEN 1 ELSE 0 END, {authors}, 0, 0
              FROM {table} decision
              {join} description_advice_candidates candidate ON candidate.candidate_id=decision.candidate_id
              {join} review_cases review ON review.review_case_id=decision.review_case_id
              {join} metadata_reports report ON report.report_id=review.report_id{carried}{scope("description_decision", "decision.decision_id", "AND" if owner else "WHERE")}"""


def _cover_selection_arm(scope: _ActivityArmScope, scalar: dict[str, str]) -> str:
    """Every automatic cover selection, as an automatic decision."""
    return f"""
            SELECT selection.decision_id, selection.connection_name, 'cover',
                   selection.library_name, selection.occurred_at, 'automatic_policy', review.report_id,
                   'recorded', selection.item_id, json_extract(selection.document,'$.decision_document'), 'metadata', {scalar["title"]}, NULL, 'automatic_decision', NULL, review.review_case_id, NULL, selection.decision_id, NULL, NULL,
                   CASE WHEN typeof(selection.document)='text' AND length(CAST(selection.document AS BLOB)) BETWEEN 2 AND 131072 AND json_valid(selection.document) AND json_valid(json_extract(selection.document,'$.decision_document')) THEN 1 ELSE 0 END, NULL, 0, 0
              FROM automatic_cover_selections selection
              JOIN cover_considerations consideration ON consideration.consideration_id=selection.consideration_id
              JOIN review_cases review ON review.review_case_id=consideration.review_case_id
         LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id{scope("automatic_decision", "selection.decision_id", "WHERE")}"""


def _field_effect_no_change_arm(
    scope: _ActivityArmScope, scalar: dict[str, str]
) -> str:
    """Every decision that needed no write; an owner's is the owner's own
    choice, listed with the owner's (ADR-0105). Once a regeneration took its
    report, the row reads its title from its copy and names no connection or
    report; its projector reads the stored report id (ADR-0108)."""
    return f"""
            SELECT no_change.event_id, CASE WHEN report.report_id IS NULL THEN NULL ELSE no_change.connection_name END, no_change.destination,
                   no_change.library_name, no_change.occurred_at, no_change.origin,
                   CASE WHEN report.report_id IS NULL THEN NULL ELSE no_change.report_id END, 'no_change_required', no_change.work_id, '{{}}',
                   CASE no_change.origin WHEN 'human' THEN 'review' ELSE 'metadata' END,
                   COALESCE({scalar["title"]}, no_change.display_title),
                   NULL, 'field_effect_no_change', NULL, no_change.review_case_id,
                   NULL, no_change.decision_id, NULL, NULL, 1, no_change.display_authors, 0, 0
              FROM field_effect_no_changes no_change
         LEFT JOIN metadata_reports report ON report.report_id=no_change.report_id{scope("field_effect_no_change", "no_change.event_id", "WHERE")}"""


def _cover_safeguard_arm(scope: _ActivityArmScope, scalar: dict[str, str]) -> str:
    """Every cover consideration event but a recorded choice: Automatic's and
    the owner's each have their own arm.

    An automatic preparation that asked no reviewer (no AI model connected,
    or an audiobook's covers) has no row: no advice was asked for, so a
    "Cover advice unavailable" row on every work would read as a fault
    (#2320). Activity is read-time, so no regeneration is needed. Only a row
    that passes this arm's own validity test is left out; any other stays
    and is refused as before.
    """
    return f"""
            SELECT event.event_id, {scalar["connection"]}, 'cover', {scalar["library"]},
                   event.occurred_at, CASE event.kind WHEN 'automatic_prepared' THEN 'automatic_pipeline' WHEN 'owner_retry_prepared' THEN 'owner_retry' WHEN 'selected' THEN 'human' WHEN 'kept_incumbent' THEN 'human' WHEN 'no_action' THEN 'human' ELSE 'unknown' END, review.report_id,
                   CASE WHEN event.kind IN ('automatic_prepared','owner_retry_prepared') THEN json_extract(consideration.document, '$.reviewer_status') ELSE event.kind END, {scalar["work_id"]},
                   event.document,
                   {_COVER_SAFEGUARD_EVENT_TYPE},
                   {scalar["title"]}, NULL, 'cover_safeguard', CASE WHEN json_extract(consideration.document, '$.reviewer_status') IN ('completed','unavailable','failed') THEN json_object('reviewer_status', json_extract(consideration.document, '$.reviewer_status')) ELSE '{{}}' END, event.review_case_id, NULL, event.consideration_id, NULL, NULL,
                   CASE WHEN typeof(event.document)='text' AND length(CAST(event.document AS BLOB)) BETWEEN 2 AND 2097152 AND json_valid(event.document) AND typeof(consideration.document)='text' AND length(CAST(consideration.document AS BLOB)) BETWEEN 2 AND 12582912 AND json_valid(consideration.document) AND report.report_id=review.report_id AND report.document_digest=json_extract(consideration.document,'$.report_document_digest') THEN 1 ELSE 0 END, NULL, 0, 0
              FROM cover_consideration_events event
              JOIN cover_considerations consideration ON consideration.consideration_id=event.consideration_id
              JOIN review_cases review ON review.review_case_id=event.review_case_id
         LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id
             WHERE {_COVER_SAFEGUARD_UNCHOSEN}
               AND NOT {_COVER_SAFEGUARD_UNASKED}{scope("cover_safeguard", "event.event_id", "AND")}"""


def _owner_cover_choice_arm(scope: _ActivityArmScope, scalar: dict[str, str]) -> str:
    """Every cover choice the owner made, from the ledger that keeps it, so it
    has its row whether or not a regeneration took its comparison (#2649).

    Like the answer it was recorded with, a choice the question check carried
    has no row of its own, and once its case and report are gone the row reads
    its work and title from the decision's copies and names no connection or
    report (ADR-0108).
    """
    return f"""
            SELECT selection.selection_id, {scalar["connection"]}, 'cover',
                   COALESCE({scalar["library"]}, decision.library_name), decision.occurred_at, 'human', report.report_id,
                   CASE decision.outcome WHEN 'accept' THEN 'selected' WHEN 'keep_current' THEN 'kept_incumbent' WHEN 'reject' THEN 'no_action' ELSE decision.outcome END,
                   COALESCE({scalar["work_id"]}, decision.item_id), decision.document, 'review', COALESCE({scalar["title"]}, decision.display_title), NULL, 'cover_safeguard', NULL, decision.review_case_id, NULL, decision.decision_id, NULL, NULL,
                   CASE WHEN json_valid(decision.document) THEN 1 ELSE 0 END, decision.display_authors, 0, 0
              FROM owner_cover_selections selection
              JOIN human_decisions decision ON decision.decision_id=selection.decision_id
         LEFT JOIN review_cases review ON review.review_case_id=decision.review_case_id
         LEFT JOIN metadata_reports report ON report.report_id=review.report_id
             WHERE decision.carried_from IS NULL{scope("cover_safeguard", "selection.selection_id", "AND")}"""


def _policy_transition_arm(scope: _ActivityArmScope, scalar: dict[str, str]) -> str:
    """Every library policy transition."""
    return f"""
            SELECT transition.transition_id, NULL, 'policy', 'Library policy', transition.updated_at,
                   'policy', NULL, transition.state, 'Library policy', '{{}}', 'policy',
                   'Library policy', 'Policy generation ' || transition.generation, 'policy_transition', NULL, NULL, NULL, NULL, transition.from_policy_id, transition.to_policy_id, 1, NULL, 0, 0
              FROM metadata_policy_transitions transition{scope("policy_transition", "transition.transition_id", "WHERE")}"""


def _owner_link_arm(scope: _ActivityArmScope, scalar: dict[str, str]) -> str:
    """Every book link the owner made, changed or withdrew (#1477, S31).

    The work is named by its latest report, the one a new report for the
    item replaces (`item_report` in the fact witness); with none, the row
    names no report and reads as a recorded work. A withdrawal names the
    link it withdrew. A link an identifiers file import made or withdrew is
    left to that import's own row (#1478); a link from a file that Find this
    book changed or withdrew is shown, naming its identity, since a file link
    keeps no title or source.
    """
    return f"""
            SELECT link.link_row_id,
                   CASE WHEN report.report_id IS NULL THEN NULL ELSE link.connection_name END,
                   'book_link', link.library_name, link.occurred_at, 'human', report.report_id,
                   CASE link.action WHEN 'link' THEN 'linked' WHEN 'replace' THEN 'link_changed' ELSE 'link_withdrawn' END,
                   link.item_id,
                   json_object('action',link.action,'scope',COALESCE(link.scope,prior.scope),'provider',COALESCE(link.provider,prior.provider),'title',COALESCE(link.display_title,prior.display_title),'source',COALESCE(prior.source,link.source),'identity',COALESCE(link.record_identity,prior.record_identity)),
                   'review', NULL, NULL, 'owner_link', NULL, NULL, NULL, link.link_row_id, NULL, NULL, 1, NULL, 0, 0
              FROM owner_links link
         LEFT JOIN owner_links prior ON link.action='withdraw'
               AND prior.connection_name=link.connection_name AND prior.library_name=link.library_name
               AND prior.item_id=link.item_id AND prior.sequence=link.sequence-1
         LEFT JOIN metadata_reports report ON report.rowid=(
                   SELECT MAX(latest.rowid) FROM metadata_reports latest
                    WHERE latest.connection_name=link.connection_name
                      AND latest.library_name=link.library_name
                      AND latest.item_id=link.item_id)
             WHERE link.import_id IS NULL{scope("owner_link", "link.link_row_id", "AND")}"""


def _identifier_import_arm(scope: _ActivityArmScope, scalar: dict[str, str]) -> str:
    """Every identifiers file import and its withdrawal, one row each (#1478).

    Only the import's immutable facts are carried: how many links are still
    current is read live when its details open, never cached here.
    """
    return f"""
            SELECT event.event_id, NULL, 'links', held.library_name, event.occurred_at, 'human', NULL,
                   CASE event.kind WHEN 'imported' THEN 'imported' ELSE 'withdraw' END,
                   'Identifiers file',
                   json_object('kind',event.kind,'import_id',event.import_id,'rows',held.row_count,'linked',held.will_link,'affected',event.affected),
                   'review', 'Identifiers file', NULL, 'identifier_import', NULL, NULL, NULL, event.event_id, NULL, NULL, 1, NULL, 0, 0
              FROM identifier_import_events event
              JOIN identifier_imports held ON held.import_id=event.import_id{scope("identifier_import", "event.event_id", "WHERE")}"""


def _genre_answer_application_arm(
    scope: _ActivityArmScope, scalar: dict[str, str]
) -> str:
    """Every press that applied a genre name's answer, one row each (#1347).

    It counts the works the press listed, chose and skipped; each work's
    decision and write keep their own rows.
    """
    return f"""
            SELECT applied.application_id, NULL, 'genres', applied.library_name, applied.created_at, 'human', NULL,
                   'owner_entered', 'Genre list', {_GENRE_ANSWER_READ},
                   'review', 'Genre list', NULL, 'genre_answer_application', NULL, NULL, NULL, applied.application_id, NULL, NULL, 1, NULL, 0, 0
              FROM genre_answer_applications applied{scope("genre_answer_application", "applied.application_id", "WHERE")}"""


def _isbn_refusal_arm(scoped: bool, title: str) -> str:
    """Every ISBN the policy refused, one row per outcome set."""
    # Concatenation reads a BLOB identifier as text, so a BLOB row stays
    # in the arm and the candidate predicate decides it.
    isbn_scope = (
        ""
        if not scoped
        else " AND (outcome.outcome_set_id IN (SELECT identity FROM requested "
        "WHERE kind='isbn_outcome') OR outcome.outcome_set_id>=x'')"
    )
    return f"""
            SELECT outcome.outcome_set_id || ':isbn', report.connection_name, 'isbn',
                   report.library_name, outcome.evaluated_at, 'automatic_policy', outcome.report_id,
                   'unchanged', report.item_id, outcome.document, 'metadata',
                   {title},
                   NULL, 'isbn_refusal', NULL, outcome.review_case_id, NULL,
                   outcome.outcome_set_id, NULL, NULL, 1, NULL, 0, outcome.outcome_set_id
              FROM shadow_decision_outcomes outcome
              JOIN metadata_reports report ON report.report_id=outcome.report_id
              JOIN json_each(CASE WHEN json_valid(outcome.document) THEN outcome.document ELSE '{{}}' END, '$.outcomes') field
             WHERE json_extract(field.value, '$.destination')='isbn'
               AND json_extract(field.value, '$.reason_code') IN (
                   'source_value_absent','source_unavailable','source_value_malformed_or_incomplete',
                   'source_values_conflict','source_value_insufficient_association'){isbn_scope}"""


_ACTIVITY_ARMS: tuple[Callable[[_ActivityArmScope, dict[str, str]], str], ...] = (
    _field_effect_arm,
    _human_decision_arm,
    _automatic_decision_arm,
    _description_preparation_arm,
    _description_decision_arm,
    _cover_selection_arm,
    _field_effect_no_change_arm,
    _cover_safeguard_arm,
    _owner_cover_choice_arm,
    _policy_transition_arm,
    _owner_link_arm,
    _identifier_import_arm,
    _genre_answer_application_arm,
)


def _activity_events(*, scoped: bool = False, guarded: bool = False) -> str:
    """Join every arm: one read-only union over the immutable ledgers.

    A candidate set names whole (source_kind, group identity) window
    partitions. ``scoped`` restricts each arm to the ``requested`` identities
    and keeps every row of those partitions, so ranking the smaller relation
    is exact; the candidate predicate still selects them (#1218). ``guarded``
    reads each arm's report scalars in place.
    """

    def scope(kind: str, identity: str, joiner: str) -> str:
        if not scoped:
            return ""
        return f" {joiner} {identity} IN (SELECT identity FROM requested WHERE kind='{kind}')"

    scalar = (
        _ACTIVITY_REPORT_SCALARS
        if guarded
        else dict.fromkeys(_ACTIVITY_REPORT_SCALARS, "NULL")
    )
    return (
        "\n            UNION ALL".join(
            [
                *(arm(scope, scalar) for arm in _ACTIVITY_ARMS),
                _isbn_refusal_arm(scoped, _ACTIVITY_ISBN_TITLE if guarded else "NULL"),
            ]
        )
        + "\n        "
    )


# How many keys one page read of the waiting decisions keeps ahead of itself,
# and where a key's document is read: the table of the arm that listed it
# (#2822).
_PENDING_KEYS_AHEAD: Final = 10_000
_PENDING_ARM_DOCUMENT_SQL: Final = (
    "SELECT document FROM human_decisions WHERE decision_id=?",
    "SELECT document FROM automatic_decisions WHERE decision_id=?",
    "SELECT json_extract(document,'$.decision_document') "
    "FROM automatic_cover_selections WHERE decision_id=?",
    "SELECT document FROM owner_authored_descriptions WHERE decision_id=?",
    "SELECT document FROM automatic_description_decisions WHERE decision_id=?",
)


@dataclass(frozen=True, slots=True)
class _PendingKeys:
    """The ordered keys that follow ``after`` at one database revision."""

    revision: tuple[int, int]
    after: tuple[int, str]
    # (occurred at, decision id, arm)
    keys: list[tuple[int, str, int]]

    def page(self, limit: int, after: tuple[int, str]) -> int | None:
        """Where the page that follows ``after`` starts; ``None`` when this
        list does not hold that cursor or cannot fill the page."""
        start = bisect_right(
            self.keys, (after[0], after[1], len(_PENDING_ARM_DOCUMENT_SQL))
        )
        if after != (self.keys[start - 1][:2] if start else self.after) or (
            len(self.keys) == _PENDING_KEYS_AHEAD and start + limit > len(self.keys)
        ):
            return None
        return start


@dataclass(frozen=True, slots=True)
class _PlanReuse:
    """Read-scoped, bounded reuse of what one write-plan read validates."""

    case: Callable[[str], ReviewCase]
    report: Callable[[str], MetadataReport]
    parse_report: Callable[[str], MetadataReport]
    parse_proposal: Callable[[str], ProposalSet]
    parse_outcome: Callable[[str], ShadowOutcomeSet]


class SQLiteFieldEffectActivityRepository(ConnectionScoped):
    """Project field-effect activity, pending work and operational signals."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        binding: _LinuxDatabaseBinding | None = None,
        *,
        review_case_accepts_authority: Callable[[str], bool],
        review_case_genre_list_current: Callable[[str], bool],
        get_review_case: Callable[[str], str],
        checked_review_case: Callable[[str], tuple[ReviewCase, bool]],
        validate_shadow_outcome_row: Callable[[tuple[object, ...]], tuple[str, int]],
        current_resolved_policy_id: Callable[[str], str],
        field_effect_paused: Callable[[], bool],
        field_effect_capability_suspension: Callable[[str, str], str | None],
        consent_envelope_identity: Callable[[str], str],
        update_field_effect: Callable[[FieldEffectOperation, str], None],
        record_field_effect_event: Callable[[FieldEffectOperation, str, int], None],
        field_effect_event_documents: Callable[[str], tuple[str, ...]],
        current_cover_policy_reference: Callable[[], str | None],
        current_cover_replay_reference: Callable[[], str | None],
        require_owner_cover: Callable[[str, str | None], None],
        taste_switching: Callable[[], bool] = lambda: False,
        description_authority_value: Callable[
            [AuthoredDescriptionDecision], tuple[object, str | None]
        ],
        documents: ActivityDocuments,
        consent_library_ids: Callable[[], ConsentLibraryIds | None] = lambda: None,
    ) -> None:
        super().__init__(connection, binding)
        self._consent_library_ids = consent_library_ids
        self._review_case_accepts_authority = review_case_accepts_authority
        self._review_case_genre_list_current = review_case_genre_list_current
        self.get_review_case = get_review_case
        self._checked_review_case = checked_review_case
        self._validate_shadow_outcome_row = validate_shadow_outcome_row
        self.current_resolved_policy_id = current_resolved_policy_id
        self.field_effect_paused = field_effect_paused
        self.field_effect_capability_suspension = field_effect_capability_suspension
        self._consent_envelope_identity = consent_envelope_identity
        self._update_field_effect = update_field_effect
        self._record_field_effect_event = record_field_effect_event
        self._field_effect_event_documents = field_effect_event_documents
        self._cover_policy_reference = current_cover_policy_reference
        self._cover_replay_reference = current_cover_replay_reference
        self._require_owner_cover = require_owner_cover
        self._taste_switching = taste_switching
        self._description_authority_value = description_authority_value
        # Activity's page is immutable at one SQLite data revision.  The
        # bounded reader-local cache prevents repeated foreground refreshes
        # from re-running its expensive union while preparation is between
        # commits; it is not a shared cache or an event transport.
        self._activity_page_cache: dict[
            tuple[str | None, str, int, int],
            tuple[
                tuple[int, int],
                int,
                int | None,
                int,
                dict[str, object],
                _ActivityDatabaseIdentity,
            ],
        ] = {}
        database = next(
            (
                row
                for row in connection.execute("PRAGMA database_list").fetchall()
                if len(row) == 3 and row[1] == "main"
            ),
            None,
        )
        self._activity_database_path = (
            None
            if binding is not None
            or database is None
            or type(database[2]) is not str
            or not database[2]
            else Path(database[2])
        )
        self._activity_page_cache_bytes = 0
        self._activity_page_cache_lock = RLock()
        self._backup_ready_cache: tuple[tuple[int, int], bool] | None = None
        self._activity_page_busy_retry_seconds = 0.0
        self._activity_facts: ActivityFactStore | None = None
        self._activity_fact_borrower = 0
        # Set once this generation's start-up check and its pending projection
        # have finished; until then requests serve the canonical path and run
        # none of that work, which the projector does (ADR-0117).
        self._activity_fact_ready = False
        # Whether a projector is running to take the slices of the rolling
        # sweep that reads owe; without one, each read takes its own (#3069).
        self._activity_projecting = False
        self._activity_fact_stamp: (
            tuple[tuple[int, int], _ActivityDatabaseIdentity, Version] | None
        ) = None
        self._activity_fact_schema: int | None = None
        # Set, under the page cache lock, while a pending refresh may abandon
        # its read for bounded catch-up and a retry (#1225).
        self._activity_fact_retry = False
        # A configured reader's pending counts, readiness example and Activity
        # status, each with the stamp it was read at (#1223, #2440).
        self._pending_reads: dict[str, tuple[_ActivityStamp, object]] | None = None
        # The waiting decisions' keys a walk has still to page through (#2822).
        self._pending_keys: _PendingKeys | None = None
        # What the no-change test read for a decision it left waiting, for the
        # one read that follows it (#2829).
        self._kept_authority: (
            tuple[object, tuple[int, int], dict[str, object]] | None
        ) = None
        # What each exact report, case, proposal and outcome text validated
        # as (#1231, #2115). Keyed by the exact text, it maps what the current
        # snapshot read to its parse, so it never serves a value a later
        # commit replaced; every row check around a parse still runs.
        self._documents = documents
        self._reused_case: Callable[[str], ReviewCase] | None = None
        self._reused_outcome: Callable[[str], ShadowOutcomeSet] | None = None
        # Within one write-plan snapshot, each current case is validated once
        # however many of its decisions are listed.
        self._plan_reuse: _PlanReuse | None = None
        # Held by readiness from its fresh check to its snapshot; a background
        # projector takes no step inside it (#1231).
        self._readiness_window = Lock()

    @property
    def _current_cover_policy_reference(self) -> str | None:
        """Read the composing repository's currently bound cover policy."""
        return self._cover_policy_reference()

    @property
    def _current_cover_replay_reference(self) -> str | None:
        """Read the composing repository's currently bound cover replay."""
        return self._cover_replay_reference()

    @local_operation
    def field_effect_authority_source(
        self,
        decision: HumanDecision
        | AutomaticDecision
        | CoverAutomaticDecision
        | AuthoredDescriptionDecision,
    ) -> dict[str, object]:
        """Resolve one exact persisted decision against its current case lineage.

        The read that follows the no-change test takes what that test read,
        once: for the same decision object, outside any transaction, and only
        while nothing has been committed since (#2829). Any other read
        evaluates in full and drops it.
        """
        kept, self._kept_authority = self._kept_authority, None
        try:
            # The revision is asked first: on a closed connection it cannot
            # be read, so the read below refuses as it always has.
            if (
                kept is not None
                and kept[0] is decision
                and kept[1] == database_revision(self._connection)
                and not self._connection.in_transaction
            ):
                return kept[2]
            return self._authority_source(decision)
        except sqlite3.Error as error:
            # Only a storage fault is a storage fault. This is deliberately
            # narrower than the consent resolver, which also reads a decode,
            # key or value failure as `persistence`: here those shapes are how
            # a binding refusal is expressed on purpose -- a document that does
            # not match the decision is a mismatch, not an outage -- so
            # sweeping them in would relabel real refusals as faults, the exact
            # inverse of the untruth this classification exists to remove.
            # Every `FieldEffectError` raised below passes through untouched
            # because nothing but `sqlite3.Error` is caught here.
            raise FieldEffectError("persistence") from error

    def _automatic_genres_stale(self, decision_id: str, review_case_id: str) -> bool:
        """Whether an Automatic genres decision stands on a set the library's
        current genre list reads differently: a list change makes it stale
        until the work is prepared again (ADR-0118 decision 11). Where
        Automatic decides genres from the names a work holds, the set's
        reading covers those names too (#1347 S8). An owner's choice names
        the values picked, so it stands.

        A case whose set, report or list cannot be read back is stale, the way
        an unreadable decision document is: it fails closed, and only a
        storage fault (``sqlite3.Error``) passes through as an outage."""
        if (
            self._connection.execute(
                "SELECT 1 FROM automatic_decisions WHERE decision_id=? "
                "AND destination='genres'",
                (decision_id,),
            ).fetchone()
            is None
        ):
            return False
        try:
            return not self._review_case_genre_list_current(review_case_id)
        except (MetadataReportError, ValueError):
            return True

    def keep_authority_source(
        self,
        decision: AutomaticDecision | AuthoredDescriptionDecision,
        source: dict[str, object],
        revision: tuple[int, int] | None,
    ) -> None:
        """Keep what one evaluation read at ``revision`` for the next read.

        Only an automatic field decision: a cover's authority also stands on
        files and provider state, and an authored description's on settings
        and a reviewer profile held in memory, none of which a revision shows;
        an owner's decision has no no-change test before it.
        """
        if revision is not None and type(decision) is AutomaticDecision:
            self._kept_authority = (decision, revision, source)

    def _authority_source(
        self,
        decision: HumanDecision
        | AutomaticDecision
        | CoverAutomaticDecision
        | AuthoredDescriptionDecision,
    ) -> dict[str, object]:
        paired_bundle_id = None
        paired_decision_id = None
        if not self._review_case_accepts_authority(decision.review_case_id):
            raise FieldEffectError("authority_binding")
        if self._automatic_genres_stale(decision.decision_id, decision.review_case_id):
            raise FieldEffectError("authority_binding")
        if type(decision) is AuthoredDescriptionDecision:
            row = self._connection.execute(
                _authored_description_sql(
                    "SELECT document FROM {table} WHERE decision_id=?"
                ),
                (decision.decision_id, decision.decision_id),
            ).fetchone()
        elif type(decision) is CoverAutomaticDecision:
            row = self._connection.execute(
                "SELECT json_extract(selection.document,'$.decision_document') "
                "FROM automatic_cover_pointers current "
                "JOIN automatic_cover_selections selection "
                "ON selection.selection_id=current.selection_id "
                "WHERE selection.decision_id=?",
                (decision.decision_id,),
            ).fetchone()
        else:
            table = (
                "human_decisions"
                if type(decision) is HumanDecision
                else "automatic_decisions"
            )
            row = self._connection.execute(
                f"SELECT document FROM {table} WHERE decision_id=?",
                (decision.decision_id,),
            ).fetchone()
        if row is None or row[0] != decision.to_json():
            raise FieldEffectError("authority_binding")
        case = self._current_case(decision.review_case_id)
        # ``value`` carries either a human selection envelope or the projected
        # automatic envelope, so it is declared at the widest of the two.
        value: object
        form: str | None = None
        if type(decision) is AuthoredDescriptionDecision:
            value, form = self._description_authority_value(decision)
        elif type(decision) is HumanDecision:
            # A choice of a level alternative stands in the stored offer its
            # digest binds; the check validates, it never decides (#1355).
            decision.validate_for(
                case,
                stored_level_offer_documents(self._connection, case.review_case_id),
            )
            value = decision.selected_value
        else:
            value, paired_bundle_id, paired_decision_id = (
                self._automatic_authority_value(
                    cast(AutomaticDecision | CoverAutomaticDecision, decision), case
                )
            )
        lineage = self._connection.execute(
            "SELECT connection_name,library_name,item_id FROM current_review_case_lineages "
            "WHERE review_case_id=?",
            (decision.review_case_id,),
        ).fetchone()
        if lineage is None:
            raise FieldEffectError("authority_binding")
        case_pre_value = self._case_target_pre_value(case, decision.destination)
        pre_value = case_pre_value
        predecessor = None
        if type(decision) is HumanDecision:
            predecessor = self._human_predecessor(decision)
        if predecessor is not None:
            pre_value = _written_plan(
                predecessor[0], decision.review_case_id, decision.destination
            ).desired_value
        if type(decision) is HumanDecision and decision.outcome == "keep_current":
            # A keep writes only after a write it goes back from. Without one
            # it binds nothing, and the scheduler names and skips it rather
            # than planning an empty value (#1523).
            if predecessor is None:
                raise FieldEffectError("authority_binding")
            value = self._decision_value_for_target(
                decision.destination, case_pre_value
            )
        if decision.destination == "description" and type(decision) in {
            HumanDecision,
            AutomaticDecision,
        }:
            form = self._description_form(
                cast(HumanDecision | AutomaticDecision, decision), case, value
            )
        dependency_digests: tuple[str, ...] = (decision.target_fingerprint,)
        if type(decision) is CoverAutomaticDecision:
            dependency_digests = (
                decision.target_fingerprint,
                decision.consideration_digest,
            )
        if type(decision) is HumanDecision and decision.destination == "cover":
            dependency_digests = self._owner_cover_dependencies(
                decision, value, pre_value, predecessor is None
            )
        return {
            "paired_bundle_id": paired_bundle_id,
            "paired_decision_id": paired_decision_id,
            "connection": lineage[0],
            "library": lineage[1],
            "work_id": lineage[2],
            "destination": decision.destination,
            "review_case_id": decision.review_case_id,
            "target_fingerprint": decision.target_fingerprint,
            "target_version": field_value_version(decision.destination, pre_value),
            "decision_value": value,
            "source": "persisted_review_case",
            "pre_value": pre_value,
            "dependency_digests": dependency_digests,
            "decision_form": form,
        }

    def _description_form(
        self,
        decision: HumanDecision | AutomaticDecision,
        case: ReviewCase,
        value: object,
    ) -> str | None:
        """The formatted copy a description decision writes (#1995, ADR-0107).

        A keep writes back the case's own description's copy, only where
        restoring it loses nothing. An accepted or automatic value writes the
        one copy its cited claims agree on; anything else writes plain text.
        """
        if type(decision) is HumanDecision and decision.outcome == "keep_current":
            field = self._case_target_field(case, decision.destination)
            formatted = field.get("formatted")
            return (
                formatted
                if field.get("restorable") is True and type(formatted) is str
                else None
            )
        if type(decision) is HumanDecision and decision.outcome == "accept":
            references = self._accepted_references(decision, case)
        elif type(decision) is AutomaticDecision:
            references = self._automatic_references(decision)
        else:
            return None
        return alternative_formatted(
            self._plan_report(case.report_id),
            references,
            value.get("value") if type(value) is dict else None,
        )

    def _accepted_references(
        self, decision: HumanDecision, case: ReviewCase
    ) -> tuple[str, ...]:
        """The evidence of the alternative an owner accepted, in its bound offer."""
        return next(
            (
                tuple(cast("list[str]", alternative.get("evidence_references", [])))
                for proposal in decision.bound_offer(
                    DecisionScope.of(
                        case,
                        stored_level_offer_documents(
                            self._connection, case.review_case_id
                        ),
                    )
                )
                if proposal.get("proposal_id") == decision.proposal_id
                for alternative in cast(
                    "list[dict[str, object]]",
                    cast("dict[str, object]", proposal["result"]).get(
                        "alternatives", []
                    ),
                )
                if alternative.get("value") == decision.selected_value
            ),
            (),
        )

    def _automatic_references(self, decision: AutomaticDecision) -> tuple[str, ...]:
        """The citations of the newest outcome an automatic decision came from."""
        row = self._connection.execute(
            "SELECT document FROM shadow_decision_outcomes WHERE review_case_id=? "
            "AND report_id=? AND proposal_set_id=? AND resolved_policy_id=? "
            "ORDER BY json_extract(document,'$.policy_generation') DESC,"
            "evaluated_at DESC,outcome_set_id DESC LIMIT 1",
            (
                decision.review_case_id,
                decision.report_id,
                decision.proposal_set_id,
                decision.resolved_policy_id,
            ),
        ).fetchone()
        if row is None:
            return ()
        return next(
            (
                outcome.citation_ids
                for outcome in self._parsed_outcome(row[0]).outcomes
                if outcome.outcome_id == decision.source_outcome_id
            ),
            (),
        )

    @local_operation
    def field_effect_plan_row(
        self,
        decision: HumanDecision
        | AutomaticDecision
        | CoverAutomaticDecision
        | AuthoredDescriptionDecision,
    ) -> dict[str, object]:
        """Name a resolved decision's work, authors and evidence sources.

        Called after the decision resolved in the same snapshot, so its case is
        current. A source is a provider or the place a local value was read
        (#1797): an owner's accepted value names its alternative's evidence in
        the offer the choice bound (the live proposals or a stored level
        offer), an automatic one its outcome's citations, a cover its
        candidate's citations. An entered or restored value and description
        advice, which keeps digests only, name none.
        """
        try:
            case = self._current_case(decision.review_case_id)
            work, authors = report_work_labels(self._plan_report(case.report_id))
            references: tuple[str, ...] = ()
            report_id = case.report_id
            if type(decision) is HumanDecision and decision.outcome == "accept":
                references = self._accepted_references(decision, case)
            elif type(decision) is CoverAutomaticDecision:
                references = decision.citation_ids
                row = self._connection.execute(
                    "SELECT report_id FROM cover_considerations WHERE consideration_id=?",
                    (decision.consideration_id,),
                ).fetchone()
                report_id = report_id if row is None else row[0]
            elif type(decision) is AutomaticDecision:
                references = self._automatic_references(decision)
            return {
                "work": work,
                "authors": authors,
                "sources": self._plan_source_labels(report_id, references),
            }
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    def _plan_source_labels(
        self, report_id: str, references: tuple[str, ...]
    ) -> list[str]:
        if not references:
            return []
        report = self._plan_report(report_id)
        cited = set(references)
        labels = set(provider_source_labels(report, list(references)))
        # A level alternative cites a refused answer's claims (#1355).
        labels.update(
            provider_label(provider.authority)
            for provider in report.providers
            for candidate in provider.identity_refused_candidates
            if any(claim.reference in cited for claim in candidate.claims)
        )
        for source in report.cover_sources:
            # An owner's cover choice cites the source itself; an automatic one
            # cites its packet reference.
            if (
                source.source_id in cited
                or cover_source_reference(report.report_id, source.source_id) in cited
            ):
                labels.add(
                    LOCAL_COVER_LABELS.get(source.kind)
                    or provider_label(source.kind.value)
                )
        labels.update(
            LOCAL_SOURCE_LABELS[claim.basis]
            for claim in report.local_claims
            if claim.reference in cited
        )
        return sorted(labels)

    def _plan_report(self, report_id: str) -> MetadataReport:
        """Read and parse one report; reused inside a plan read."""
        cached = self._plan_reuse
        return (
            self._read_plan_report(report_id)
            if cached is None
            else cached.report(report_id)
        )

    def _read_plan_report(self, report_id: str) -> MetadataReport:
        row = self._connection.execute(
            "SELECT document FROM metadata_reports WHERE report_id=?", (report_id,)
        ).fetchone()
        if row is None:
            raise FieldEffectError("authority_binding")
        return self._parsed_report(row[0])

    def _parsed_report(self, document: str) -> MetadataReport:
        cached = self._plan_reuse
        return (
            self._documents.report(document)
            if cached is None
            else cached.parse_report(document)
        )

    def _parsed_proposal(self, document: str) -> ProposalSet:
        cached = self._plan_reuse
        return (
            self._documents.proposal(document)
            if cached is None
            else cached.parse_proposal(document)
        )

    def _parsed_outcome(self, document: str) -> ShadowOutcomeSet:
        cached = self._plan_reuse
        return (
            self._documents.outcome(document)
            if cached is None
            else cached.parse_outcome(document)
        )

    @contextmanager
    def _plan_documents(self) -> Iterator[None]:
        """Reuse what one write-plan snapshot validates, for that snapshot only.

        Each cache is bounded and keyed by an exact identity or document, so a
        work's rows, which a plan file lists together, read its case, report,
        proposal set and outcome set once. Safe because the caches live inside
        one fixed snapshot: a file's next snapshot starts empty, so a value
        another connection committed in between is read fresh. Nothing is
        shared with a writer.
        """
        self._plan_reuse = _PlanReuse(
            case=lru_cache(maxsize=_PLAN_REUSE)(self._read_current_case),
            report=lru_cache(maxsize=_PLAN_REUSE)(self._read_plan_report),
            parse_report=lru_cache(maxsize=_PLAN_REUSE)(self._documents.report),
            parse_proposal=lru_cache(maxsize=_PLAN_REUSE)(ProposalSet.from_json),
            parse_outcome=lru_cache(maxsize=_PLAN_REUSE)(ShadowOutcomeSet.from_json),
        )
        try:
            yield
        finally:
            self._plan_reuse = None

    def _current_case(self, review_case_id: str) -> ReviewCase:
        """Read one validated current case; reused inside a plan read."""
        cached = self._plan_reuse
        return (
            self._read_current_case(review_case_id)
            if cached is None
            else cached.case(review_case_id)
        )

    def _recorded_case(self, review_case_id: str) -> ReviewCase:
        """Read one validated case by its id, current or not."""
        row = self._connection.execute(
            "SELECT document FROM review_cases WHERE review_case_id=?",
            (review_case_id,),
        ).fetchone()
        if row is None:
            raise FieldEffectError("authority_binding")
        try:
            return ReviewCase.from_json(row[0])
        except ValueError as error:
            raise FieldEffectError("authority_binding") from error

    def _copied_target_field(self, decision_id: str) -> dict[str, object] | None:
        """An owner decision's copy of its case's target field, which it reads
        in place of the case once a regeneration took it (ADR-0108); None
        where the case read no such field."""
        row = self._connection.execute(
            "SELECT target_field_document FROM human_decisions WHERE decision_id=?",
            (decision_id,),
        ).fetchone()
        field = None if row is None else json.loads(row[0])
        return cast("dict[str, object]", field) if type(field) is dict else None

    def _read_current_case(self, review_case_id: str) -> ReviewCase:
        case, current = self._checked_review_case(review_case_id)
        if not current:
            raise FieldEffectError("authority_binding")
        return case

    def _automatic_authority_value(
        self,
        automatic: AutomaticDecision | CoverAutomaticDecision,
        case: ReviewCase,
    ) -> tuple[object, str | None, str | None]:
        """Bind the automatic value to its newest outcome set and title/subtitle sibling."""
        paired_bundle_id: str | None = None
        paired_decision_id: str | None = None
        value: object
        report_row = self._connection.execute(
            "SELECT document FROM metadata_reports WHERE report_id=?",
            (automatic.report_id,),
        ).fetchone()
        proposal_row = self._connection.execute(
            "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
            (automatic.proposal_set_id,),
        ).fetchone()
        if report_row is None or proposal_row is None:
            raise FieldEffectError("authority_binding")
        try:
            if type(automatic) is CoverAutomaticDecision:
                consideration_row = self._connection.execute(
                    "SELECT consideration.document,report.document,report.document_digest,consideration.document_digest,consideration.report_id FROM current_cover_considerations current "
                    "JOIN cover_considerations consideration ON consideration.consideration_id=current.consideration_id "
                    "LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id "
                    "WHERE current.review_case_id=? AND current.consideration_id=?",
                    (automatic.review_case_id, automatic.consideration_id),
                ).fetchone()
                if consideration_row is None:
                    raise FieldEffectError("authority_binding")
                value = _cover_automatic_decision_value(
                    self._connection,
                    automatic,
                    case,
                    self._parsed_report(report_row[0]),
                    self._parsed_proposal(proposal_row[0]),
                    expand_cover_consideration(
                        *consideration_row, parse_report=self._documents.report
                    ),
                )
            else:
                # A decision authorizes a write only against its case's
                # newest outcome set. Leaving Automatic with the policy
                # unchanged projects the same case again under a new
                # generation (#1568), so an earlier generation's decision
                # fails its binding here whatever order rows are read in.
                outcome_row = self._connection.execute(
                    "SELECT document FROM shadow_decision_outcomes WHERE review_case_id=? "
                    "AND report_id=? AND proposal_set_id=? AND resolved_policy_id=? "
                    "ORDER BY json_extract(document,'$.policy_generation') DESC,"
                    "evaluated_at DESC,outcome_set_id DESC LIMIT 1",
                    (
                        automatic.review_case_id,
                        automatic.report_id,
                        automatic.proposal_set_id,
                        automatic.resolved_policy_id,
                    ),
                ).fetchone()
                if outcome_row is None:
                    raise FieldEffectError("authority_binding")
                report = self._parsed_report(report_row[0])
                proposal = self._parsed_proposal(proposal_row[0])
                outcome_set = self._parsed_outcome(outcome_row[0])
                _, genre_list = proposal_genre_list(
                    self._connection,
                    proposal.proposal_set_id,
                    report.target.library,
                    self._documents,
                )
                value = _automatic_decision_value(
                    cast(AutomaticDecision, automatic),
                    case,
                    report,
                    proposal,
                    outcome_set,
                    genre_list,
                )
                from mechanical_librarian.domain.automatic_decision import (
                    audiobook_title_subtitle_bundle,
                )

                members = tuple(
                    field
                    for field in outcome_set.outcomes
                    if field.destination in {"title", "subtitle"}
                )
                if (
                    automatic.destination in {"title", "subtitle"}
                    and audiobook_title_subtitle_bundle(members) is not None
                ):
                    paired_bundle_id = automatic.bundle_id
                    sibling_source = next(
                        field
                        for field in members
                        if field.destination != automatic.destination
                    )
                    sibling_row = self._connection.execute(
                        # The sibling of the decision's own generation
                        # (#1573).
                        "SELECT document FROM automatic_decisions WHERE review_case_id=? AND destination=? AND policy_generation=?",
                        (
                            automatic.review_case_id,
                            sibling_source.destination,
                            cast(AutomaticDecision, automatic).policy_generation,
                        ),
                    ).fetchone()
                    if sibling_row is None:
                        raise FieldEffectError("authority_binding")
                    sibling = AutomaticDecision.from_json(sibling_row[0])
                    if (
                        sibling.bundle_id != paired_bundle_id
                        or sibling.source_outcome_id != sibling_source.outcome_id
                    ):
                        raise FieldEffectError("authority_binding")
                    _automatic_decision_value(
                        sibling,
                        case,
                        report,
                        proposal,
                        outcome_set,
                        genre_list,
                    )
                    paired_decision_id = sibling.decision_id
        except (
            MetadataReportError,
            ReportValueError,
            ProposalValueError,
            RichMetadataPreviewError,
            ShadowOutcomeError,
        ) as error:
            raise FieldEffectError("authority_binding") from error
        return value, paired_bundle_id, paired_decision_id

    def _case_target_field(
        self, case: ReviewCase, destination: str
    ) -> dict[str, object]:
        """The case's own target field for the destination, if it read one."""
        target_fields = case.target.get("fields")
        if type(target_fields) is not list:
            raise FieldEffectError("authority_binding")
        target_field = next(
            (
                item
                for item in target_fields
                if type(item) is dict and item.get("destination") == destination
            ),
            None,
        )
        if type(target_field) is not dict or target_field.get("state") not in {
            "value",
            "null",
            "empty",
            "missing",
        }:
            raise FieldEffectError("authority_binding")
        return target_field

    def _case_target_pre_value(self, case: ReviewCase, destination: str) -> object:
        """Read the case's own pre-value for the destination, with the cover override."""
        target_field = self._case_target_field(case, destination)
        case_pre_value = (
            target_field.get("value") if target_field["state"] == "value" else None
        )
        if destination == "cover":
            case_pre_value = self._cover_pre_value(case)
        return case_pre_value

    def _episode_write(
        self, review_case_id: str, destination: str, before: str | None
    ) -> sqlite3.Row | tuple[str, ...] | None:
        """The case's verified write to a field that landed last in its
        episode, or the last of its decisions before ``before``. A write is in
        the episode when it landed after the case was last admitted, whichever
        episode planned it (#1973).

        One read for both of its uses: the write an owner decision follows,
        whose desired value is its plan's pre-value, and the value a case that
        wrote a field treats as current for owner entry (#1523, S5). It orders
        by when the write landed, not by the decision or its plan's row: an
        automatic decision returned to after the owner's writes writes after
        them, even through a plan revived in its old row. Its automatic arm
        needs no bound by ``before``: when a decision is recorded nothing is
        after it, and when it is planned it is pending, which a return rules
        out, so no automatic write follows it.
        """
        row: sqlite3.Row | tuple[str, ...] | None = self._connection.execute(
            "SELECT effect.document FROM field_effects effect JOIN ("
            "SELECT decision_id,ordinal FROM human_decisions earlier WHERE "
            "earlier.review_case_id=? AND earlier.destination=? AND earlier.ordinal<"
            "COALESCE((SELECT ordinal FROM human_decisions WHERE decision_id=?),"
            "9223372036854775807) UNION ALL "
            "SELECT decision_id,-1 FROM automatic_decisions earlier WHERE "
            "earlier.review_case_id=? AND earlier.destination=?"
            ") recorded ON (recorded.decision_id=effect.decision_id OR recorded.decision_id="
            + _FIELD_EFFECT_COMPANION_DECISION_SQL
            + ") WHERE effect.state='verified' AND "
            # A write that landed before the case was admitted again is not
            # what the library holds now: the work has left that content
            # and returned to the case's own (#1358). One that lands after
            # is, whichever episode planned it (#1973).
            + _LANDED_IN_EPISODE_SQL
            + _LANDED_LAST_SQL,
            (
                review_case_id,
                destination,
                before,
                review_case_id,
                destination,
                review_case_id,
            ),
        ).fetchone()
        return row

    @local_operation
    def written_field_values(
        self, review_case_id: str
    ) -> tuple[tuple[str, object], ...]:
        return self._written_field_values(review_case_id)

    def _written_field_values(
        self, review_case_id: str
    ) -> tuple[tuple[str, object], ...]:
        """What the case's own write that landed last in its episode put in
        each field but the cover, whichever episode planned it, where that is
        not the value the case read: a field back at that value after a keep,
        a clear or an entry reads as unwritten. ``None`` is a write that
        emptied it (#1523, S5, #1973).

        Owner entry on the case that wrote a field compares with this value
        rather than the target its report read before the write, so the
        written value is the one refused as unchanged and the value it
        replaced can be chosen at once. The case detail also says which
        fields the case wrote, so it offers no keep of what it replaced.
        """
        try:
            case: ReviewCase | None = None
            values: list[tuple[str, object]] = []
            for destination in _WRITTEN_DESTINATIONS:
                row = self._case_write(review_case_id, destination, None)
                if row is None:
                    continue
                written = _written_plan(
                    row[0], review_case_id, destination
                ).desired_value
                case = case or self._recorded_case(review_case_id)
                if field_value_version(destination, written) == field_value_version(
                    destination, self._case_target_pre_value(case, destination)
                ):
                    continue
                values.append((destination, written))
            return tuple(values)
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    def _human_predecessor(
        self, decision: HumanDecision
    ) -> sqlite3.Row | tuple[str, ...] | None:
        """Find the verified effect an owner decision follows: the case's
        write to the field that landed last in its episode before it."""
        return self._case_write(
            decision.review_case_id, decision.destination, decision.decision_id
        )

    def _case_write(
        self, review_case_id: str, destination: str, before: str | None
    ) -> sqlite3.Row | tuple[str, ...] | None:
        """The case's verified write to a field that landed last in its
        episode, before the decision ``before`` when one is named. A
        description follows the case's advice write instead when that landed
        later, by landing order, never by a clock in whole seconds (#1523,
        #1973)."""
        predecessor = self._episode_write(review_case_id, destination, before)
        if destination == "description":
            authored_predecessor = self._connection.execute(
                "SELECT effect.document FROM field_effects effect "
                "WHERE effect.decision_id IN ("
                + _authored_description_sql(
                    "SELECT authored.decision_id FROM {table} authored "
                    "WHERE authored.review_case_id=?"
                )
                + ") AND effect.state='verified' AND "
                + _LANDED_IN_EPISODE_SQL
                + "AND "
                + _LANDED_SQL
                + ">COALESCE((SELECT MAX(rowid) FROM field_effect_events "
                "WHERE plan_id=? AND kind='verified'),0) " + _LANDED_LAST_SQL,
                (
                    review_case_id,
                    review_case_id,
                    review_case_id,
                    None
                    if predecessor is None
                    else FieldEffectOperation.from_json(predecessor[0]).plan.plan_id,
                ),
            ).fetchone()
            if authored_predecessor is not None:
                predecessor = authored_predecessor
        return predecessor

    def _recorded_follows(self, decision: HumanDecision) -> tuple[str | None, bool]:
        """The decision whose write an owner decision follows, frozen with it
        when the store records it (#1523, #1973): its predecessor's, on
        every outcome, and whether the decision has nothing to write. The
        record holds the write lock, so this is exactly the write that landed
        last in its episode before it, which History's From reads and a keep
        goes back on.

        A keep whose predecessor already holds the value the case read names
        none: going back would change nothing, so it is a plain keep, as owner
        entry calls an entry of the written value unchanged. An accept of the
        value that write holds, while the owner decision that made it, or an
        accept of that value with nothing to write, is still the field's
        answer, is refused as `owner_value_unchanged` before anything is
        recorded. Any other such accept, except of a cover, is the owner's
        answer with nothing to write: planning would write nothing, so the
        store records it as settled. `field_value_version` normalises both
        values as planning does, so they are equal exactly when planning
        would write nothing."""
        predecessor = self._human_predecessor(decision)
        if predecessor is None:
            return None, False
        nothing_to_write = False
        if decision.outcome in {"accept", "keep_current"}:
            written = field_value_version(
                decision.destination,
                _written_plan(
                    predecessor[0], decision.review_case_id, decision.destination
                ).desired_value,
            )
            if decision.outcome == "accept":
                if written == field_value_version(
                    decision.destination,
                    project_decision_value(
                        decision.destination, decision.selected_value
                    ),
                ):
                    if self._written_answer_stands(decision, predecessor[0], written):
                        raise HumanDecisionError("owner_value_unchanged")
                    nothing_to_write = decision.destination != "cover"
            elif written == field_value_version(
                decision.destination,
                self._case_target_pre_value(
                    self._recorded_case(decision.review_case_id),
                    decision.destination,
                ),
            ):
                return None, False
        return (
            FieldEffectOperation.from_json(predecessor[0]).plan.authority.decision_id,
            nothing_to_write,
        )

    def _written_answer_stands(
        self, decision: HumanDecision, write: str, written: str
    ) -> bool:
        """Whether the owner's answer that holds the written value still
        stands: the field's latest owner decision in the case's episode, pins
        and unpins aside (ADR-0085, Amendment 2), is the write's own decision
        or an accept of that value recorded with nothing to write, and its
        the record still names it with no Resume open (ADR-0108).

        A later owner decision still unwritten (a keep, an entry, a clear) is
        the field's answer instead, and an accept recorded now replaces it;
        an automatic write is no owner answer (#1980). An answer Resume
        automatic handling took back, or was asked to take back, no longer
        holds the field, so choosing its value again holds it anew, as
        `field_change_waiting_sql` reads the same record for a pin."""
        standing = self._connection.execute(
            "SELECT decision_id,EXISTS(SELECT 1 FROM field_effect_no_changes "
            "no_change WHERE no_change.decision_id=human_decisions.decision_id "
            "AND no_change.origin='human' AND no_change.target_version=?),"
            "EXISTS(SELECT 1 FROM owner_field_answers record "
            "WHERE record.answer_id=human_decisions.decision_id "
            "AND record.open_resume_id IS NULL) "
            "FROM human_decisions WHERE review_case_id=? "
            "AND destination=? AND outcome NOT IN ('pin','unpin') AND "
            + _episode_decision_sql("human_decisions")
            + " ORDER BY ordinal DESC LIMIT 1",
            (written, decision.review_case_id, decision.destination),
        ).fetchone()
        return (
            standing is not None
            and standing[2] == 1
            and (
                standing[1] == 1
                or standing[0]
                == FieldEffectOperation.from_json(write).plan.authority.decision_id
            )
        )

    def _followed_write(
        self, decision: HumanDecision
    ) -> sqlite3.Row | tuple[str, ...] | None:
        """The verified write a decision follows, by the reference frozen
        when it was recorded (#1523, #1973): never read again from episodes."""
        if decision.follows is None:
            return None
        row: sqlite3.Row | tuple[str, ...] | None = self._connection.execute(
            "SELECT document FROM field_effects WHERE decision_id=? "
            "AND state='verified' ORDER BY rowid LIMIT 1",
            (decision.follows,),
        ).fetchone()
        return row

    def _unplanned_keep_values(
        self, decision: HumanDecision
    ) -> dict[str, object] | None:
        """What a keep with no plan yet will write back, as planning would
        bind it: from the write it follows to the case's own value (#1523).

        A keep that follows no write of the case is a plain keep: ``None``.
        Both come from immutable records, the write its document names and
        its own case, so no later return or write changes them.
        """
        followed = self._followed_write(decision)
        if followed is None:
            return None
        try:
            written = _written_plan(
                followed[0], decision.review_case_id, decision.destination
            ).desired_value
            try:
                case = self._recorded_case(decision.review_case_id)
            except FieldEffectError as error:
                # Its case gone, the decision's copy of the field reads as
                # the case's own value did; a cover's bytes are the report's.
                copied = self._copied_target_field(decision.decision_id)
                if error.code != "authority_binding" or (
                    copied is None or decision.destination == "cover"
                ):
                    raise
                before = copied.get("value") if copied.get("state") == "value" else None
            else:
                before = self._case_target_pre_value(case, decision.destination)
        except FieldEffectError:
            return None
        return {
            "written": written,
            "before": before,
            "state": None,
            "failure": None,
        }

    def _replaced_form(
        self, review_case_id: str, decision: HumanDecision | None, value: object
    ) -> str | None:
        """The copy of a description value a write replaced or kept (#2003).

        A value is shown with a copy only from its own pair: the write an
        owner decision follows, then the case's own description, whichever
        reads as exactly this value. A binding that can't be read, or no pair
        that matches, leaves the value plain.
        """
        try:
            pairs: list[tuple[object, object]] = []
            followed = None if decision is None else self._followed_write(decision)
            if followed is not None:
                plan = _written_plan(followed[0], review_case_id, "description")
                pairs.append((plan.desired_value, plan.desired_form))
            try:
                target = self._case_target_field(
                    self._recorded_case(review_case_id), "description"
                )
            except FieldEffectError as error:
                # An owner decision whose case is gone reads its copy of the
                # case's field (ADR-0108).
                copied = (
                    None
                    if decision is None
                    else self._copied_target_field(decision.decision_id)
                )
                if error.code != "authority_binding" or copied is None:
                    raise
                target = copied
            if target["state"] == "value":
                pairs.append((target.get("value"), target.get("formatted")))
        except FieldEffectError as error:
            if error.code != "authority_binding":
                raise
            return None
        return next(
            (form for plain, form in pairs if plain == value and type(form) is str),
            None,
        )

    def _owner_decision(self, decision_id: object) -> HumanDecision | None:
        """The owner decision behind a description row, when an owner made it."""
        row = self._connection.execute(
            "SELECT document FROM human_decisions WHERE decision_id=?", (decision_id,)
        ).fetchone()
        return None if row is None else HumanDecision.from_json(row[0])

    def _write_forms(self, raw: dict[str, Any], plan_id: str) -> dict[str, object]:
        """A description write's copies: what it writes, from its own plan,
        and what it replaced, by the pair rule (#2003)."""
        row = self._connection.execute(
            "SELECT document FROM field_effects WHERE plan_id=?", (plan_id,)
        ).fetchone()
        if row is None:
            return {}
        plan = FieldEffectOperation.from_json(row[0]).plan
        forms: dict[str, object] = {}
        if plan.desired_form is not None and plan.desired_value == raw["desired_value"]:
            forms["desired_form"] = plan.desired_form
        pre_form = self._replaced_form(
            plan.authority.review_case_id,
            self._owner_decision(raw["decision_id"]),
            raw["pre_value"],
        )
        if pre_form is not None:
            forms["pre_form"] = pre_form
        return forms

    def _owner_forms(self, decision: HumanDecision, durable: dict[str, object]) -> None:
        """An owner description decision's copies, beside each value its row
        names: what it replaced, chose, or went back between (#2003)."""
        review_case_id = decision.review_case_id
        if "pre_value" in durable:
            pre_form = self._replaced_form(
                review_case_id, decision, durable["pre_value"]
            )
            if pre_form is not None:
                durable["pre_form"] = pre_form
        if decision.outcome == "accept":
            try:
                selected_form = self._description_form(
                    decision,
                    self._recorded_case(review_case_id),
                    decision.selected_value,
                )
            except FieldEffectError as error:
                if error.code != "authority_binding":
                    raise
                selected_form = None
            if selected_form is not None:
                durable["selected_form"] = selected_form
        went_back = durable.get("went_back")
        if type(went_back) is dict:
            for key, pair in (("written", decision), ("before", None)):
                form = self._replaced_form(review_case_id, pair, went_back[key])
                if form is not None:
                    went_back[f"{key}_form"] = form

    def _cover_pre_value(self, case: ReviewCase) -> str | None:
        """Bind a cover write to the bytes its case's report read (#1362)."""
        row = self._connection.execute(
            "SELECT document FROM metadata_reports WHERE report_id=?",
            (case.report_id,),
        ).fetchone()
        if row is None:
            raise FieldEffectError("authority_binding")
        try:
            return cover_pre_value(MetadataReport.from_json(row[0]))
        except (MetadataReportError, ReportValueError) as error:
            raise FieldEffectError("authority_binding") from error

    def _owner_cover_dependencies(
        self,
        decision: HumanDecision,
        value: object,
        pre_value: object,
        unwritten: bool,
    ) -> tuple[str, ...]:
        """Bind an owner cover choice to its exact current consideration.

        ``unwritten`` means no earlier verified write changed the cover since
        the report, so the report's current cover must still be the one the
        consideration compared.
        """
        consideration_row = self._connection.execute(
            "SELECT consideration.document,report.document,report.document_digest,consideration.document_digest,consideration.report_id FROM current_cover_considerations current "
            "JOIN cover_considerations consideration ON consideration.consideration_id=current.consideration_id "
            "LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id "
            "JOIN cover_consideration_events event ON event.consideration_id=consideration.consideration_id "
            "WHERE current.review_case_id=? AND event.kind='selected' AND event.decision_id=?",
            (decision.review_case_id, decision.decision_id),
        ).fetchone()
        if consideration_row is None:
            raise FieldEffectError("authority_binding")
        try:
            expanded_document = expand_cover_consideration(*consideration_row)
        except MetadataReportError as error:
            raise FieldEffectError("authority_binding") from error
        consideration = json.loads(expanded_document)
        selected_artifact = value.get("value") if type(value) is dict else None
        selected_authority = self._connection.execute(
            "SELECT 1 FROM owner_cover_pointers current JOIN owner_cover_selections selection ON selection.selection_id=current.selection_id WHERE selection.decision_id=?",
            (decision.decision_id,),
        ).fetchone()
        if selected_authority != (1,):
            raise FieldEffectError("authority_binding")
        try:
            self._require_owner_cover(expanded_document, selected_artifact)
        except (ValueError, RuntimeError) as error:
            raise FieldEffectError("authority_binding") from error
        selected_candidate = next(
            (
                candidate
                for candidate in consideration.get("candidates", ())
                if type(candidate) is dict
                and candidate.get("artifact_id") == selected_artifact
                and manual_cover_eligible(candidate)
                and candidate.get("incumbent") is False
            ),
            None,
        )
        incumbent_digest = consideration.get("incumbent_digest")
        if (
            selected_candidate is None
            or consideration.get("target_fingerprint") != decision.target_fingerprint
            or consideration.get("policy_reference")
            != self._current_cover_policy_reference
            or consideration.get("replay_reference")
            != self._current_cover_replay_reference
            or (
                unwritten
                and incumbent_digest is not None
                and pre_value != "cover_" + str(incumbent_digest)
            )
        ):
            raise FieldEffectError("authority_binding")
        return (
            decision.target_fingerprint,
            hashlib.sha256(expanded_document.encode("utf-8")).hexdigest(),
        )

    @local_operation
    def previous_field_values(
        self,
        connection: str,
        library: str,
        work_id: str,
        reading: Mapping[str, object] | None = None,
    ) -> tuple[tuple[str, object], ...]:
        return self._previous_field_values(connection, library, work_id, reading)

    def _previous_field_values(
        self,
        connection: str,
        library: str,
        work_id: str,
        reading: Mapping[str, object] | None = None,
    ) -> tuple[tuple[str, object], ...]:
        """What each owner-entry field held before the work's latest verified write.

        This is a read only: the value is offered as a suggestion, which grants
        no authority, so a write of any origin counts. The latest write is the
        one whose verified event was appended last: `updated_at` has one-second
        resolution, and the append-only event log's rowid does not. A subtitle
        a title plan wrote as its companion is that destination's latest write
        too, and offers nothing. A pre-image the plan and its verified audit
        disagree about is a corruption signal and is never offered (ADR-0085).

        An empty pre-image offers nothing: emptying the input is that choice
        (#1523, amendment 1). ``reading`` is what a case reads in each field
        for owner entry; given, a pre-image is offered only while its field
        still reads the value the write left (#1523, S6).
        """
        try:
            rows = self._connection.execute(
                "SELECT destination,plan_id,verified,document,companion FROM ("
                "SELECT *,row_number() OVER (PARTITION BY destination "
                "ORDER BY verified DESC,plan_id DESC) position FROM ("
                "SELECT effect.destination,effect.plan_id,effect.document,"
                "json_extract(effect.document,'$.plan.subtitle_companion') IS NOT NULL companion,"
                "COALESCE((SELECT MAX(event.rowid) FROM field_effect_events event "
                "WHERE event.plan_id=effect.plan_id AND event.kind='verified'),0) verified "
                "FROM field_effects effect WHERE effect.connection_name=? "
                "AND effect.library_name=? AND effect.work_id=? "
                "AND effect.state='verified'"
                ")) WHERE position=1 ORDER BY destination LIMIT 17",
                (connection, library, work_id),
            ).fetchall()
            if len(rows) > 16:
                raise FieldEffectError("persistence")
            latest = {row[0]: row for row in rows}
            title = latest.get("title")
            subtitle = latest.get("subtitle")
            if (
                title is not None
                and title[4]
                and (
                    subtitle is None
                    or (title[2], title[1]) > (subtitle[2], subtitle[1])
                )
            ):
                latest["subtitle"] = title
            values = []
            for destination, (_, plan_id, _, document, _) in sorted(latest.items()):
                plan = FieldEffectOperation.from_json(document).plan
                if (
                    destination not in OWNER_ENTRY_DESTINATIONS
                    or plan.destination != destination
                    or plan.pre_value is None
                    or (
                        reading is not None
                        and _canonical_json(reading.get(destination))
                        != _canonical_json(plan.desired_value)
                    )
                ):
                    continue
                verified = self._connection.execute(
                    "SELECT document FROM field_effect_events "
                    "WHERE plan_id=? AND kind='verified' ORDER BY sequence DESC LIMIT 1",
                    (plan_id,),
                ).fetchone()
                if verified is None or _canonical_json(
                    json.loads(verified[0]).get("pre_value")
                ) != _canonical_json(plan.pre_value):
                    continue
                try:
                    validate_effect_value(destination, plan.pre_value)
                except FieldEffectError:
                    continue
                values.append((destination, plan.pre_value))
            return tuple(values)
        except (sqlite3.Error, json.JSONDecodeError, AttributeError) as error:
            raise FieldEffectError("persistence") from error

    @staticmethod
    def _decision_value_for_target(
        destination: str, value: object
    ) -> dict[str, object]:
        """The value a keep on a written case writes back: the case's own.

        A clearable field the case read empty goes back to empty, as an
        owner's clear does (#1523).
        """
        if value is None:
            if destination in CLEARABLE_DESTINATIONS:
                return {"kind": EMPTY_DECISION_KIND, "value": None}
            raise FieldEffectError("authority_binding")
        return {"kind": decision_value_kind(destination), "value": value}

    @local_operation
    def field_effect_authority_is_current(self, authority: EffectAuthority) -> bool:
        try:
            return self._authority_is_current(authority)
        except sqlite3.Error as error:
            # `False` here means the authority was revoked, which stales the
            # plan under `authority`. A storage fault knows nothing about the
            # authority, so answering it with `False` would report an outage as
            # a revocation; raising instead reaches the boundary as a mapped
            # refusal rather than escaping this seam untyped. The fail-closed
            # `False` below stays what it always was: scoped to policy
            # resolution, which is a decision, not an outage.
            raise FieldEffectError("persistence") from error

    def _cover_authority_is_current(self, authority: EffectAuthority) -> bool | None:
        """Whether an automatic cover authority is still current; None when
        the authority is not an automatic cover selection.

        Split from ``_authority_is_current`` to keep it under 200 lines
        (AGENTS.md) when #1372 PR 5 added the taste checks.
        """
        cover_selection = self._connection.execute(
            "SELECT selection.decision_id FROM automatic_cover_pointers current "
            "JOIN automatic_cover_selections selection "
            "ON selection.selection_id=current.selection_id "
            "WHERE selection.decision_id=?",
            (authority.decision_id,),
        ).fetchone()
        cover_history = self._connection.execute(
            "SELECT json_extract(document,'$.decision_document') FROM automatic_cover_selections WHERE decision_id=?",
            (authority.decision_id,),
        ).fetchone()
        if cover_history is None:
            return None
        if cover_selection != (authority.decision_id,):
            return False
        try:
            cover = CoverAutomaticDecision.from_json(cover_history[0])
        except AutomaticDecisionError:
            return False
        # Current covers is in the cover policy, so a changed setting
        # moves the live reference and stales the switch before it writes;
        # its next preparation decides again under the new setting (#1363).
        if cover.policy_reference != self._current_cover_policy_reference:
            return False
        # Each recorded identity parses only under its own record, so its
        # authority need only carry that record (#1363, #1362, #1372).
        if cover.qualification_identity is not None and not (
            authority.qualification_identity == cover.qualification_manifest_sha256
            if cover.qualification_identity in RECORDED_IDENTITIES
            else qualification_manifest_is_current(
                cover.policy_category,
                cover.policy_option,
                authority.qualification_identity,
            )
        ):
            return False
        # A taste switch writes only while Switching is Automatic and its
        # verdict's version is the profile's newest (#1372 PR 5, K6).
        return cover.qualification_identity != TASTE_REPLACEMENT_IDENTITY or (
            self._taste_switching()
            and self._connection.execute(
                "SELECT max(version) FROM cover_taste_profile_versions"
            ).fetchone()
            == (cover.taste_version,)
        )

    def _authority_is_current(self, authority: EffectAuthority) -> bool:
        current = (
            self._connection.execute(
                "SELECT current FROM field_effect_authorities WHERE decision_id=?",
                (authority.decision_id,),
            ).fetchone()
            == (1,)
            and self._connection.execute(
                "SELECT 1 FROM current_review_case_lineages WHERE review_case_id=?",
                (authority.review_case_id,),
            ).fetchone()
            == (1,)
            and self._review_case_accepts_authority(authority.review_case_id)
            and not self._automatic_genres_stale(
                authority.decision_id, authority.review_case_id
            )
            # An owner decision from before its case was admitted again
            # authorizes nothing in the new episode (#1358).
            and self._connection.execute(
                "SELECT 1 FROM human_decisions WHERE decision_id=? AND NOT "
                + _episode_decision_sql("human_decisions"),
                (authority.decision_id,),
            ).fetchone()
            is None
            # An automatic decision authorizes nothing outside the Automatic
            # posture; an owner decision is not gated on posture (#1568).
            and self._connection.execute(
                "SELECT 1 WHERE NOT "
                + _AUTOMATIC_POSTURE_SQL
                + " AND (EXISTS (SELECT 1 FROM automatic_decisions "
                "WHERE decision_id=?) OR EXISTS (SELECT 1 FROM "
                "automatic_cover_selections WHERE decision_id=?) OR EXISTS (SELECT 1 FROM "
                "automatic_description_decisions WHERE decision_id=?))",
                (authority.decision_id,) * 3,
            ).fetchone()
            is None
            # Nor does one whose case has not read the work's current book
            # link; an owner's choice waits only until it is claimed (#2246).
            # Nor one whose case no longer stands on the work's current
            # report: its evidence is a reading a newer one replaced (#2325).
            and (
                authority.origin != "automatic_policy"
                or self._connection.execute(
                    "SELECT 1 WHERE "
                    + _link_unread_case_sql("?1")
                    + " OR "
                    + _reading_replaced_case_sql("?1"),
                    (authority.review_case_id,),
                ).fetchone()
                is None
            )
        )
        description = self._connection.execute(
            _authored_description_sql(
                "SELECT document FROM {table} WHERE decision_id=?"
            ),
            (authority.decision_id,) * 2,
        ).fetchone()
        if description is not None:
            if not current:
                return False
            try:
                from mechanical_librarian.application.field_effects import (
                    authority_from_decision,
                )

                authored = AuthoredDescriptionDecision.from_json(description[0])
                projected = authority_from_decision(authored)
                self._description_authority_value(authored)
                return (
                    projected is not None
                    and replace(projected, source="persisted_review_case") == authority
                )
            except ValueError as error:
                # An unreadable book link is an outage, not a revocation.
                if getattr(error, "code", None) == "persistence":
                    raise
                return False
        owner_cover = self._connection.execute(
            "SELECT consideration.document,json_extract(selection.document,'$.candidate_artifact_id'),report.document,report.document_digest,consideration.document_digest,consideration.report_id FROM owner_cover_selections selection JOIN cover_considerations consideration ON consideration.consideration_id=selection.consideration_id LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id WHERE selection.decision_id=?",
            (authority.decision_id,),
        ).fetchone()
        if owner_cover is not None:
            if not current or self._connection.execute(
                "SELECT 1 FROM owner_cover_pointers current JOIN owner_cover_selections selection ON selection.selection_id=current.selection_id JOIN current_cover_considerations consideration ON consideration.consideration_id=selection.consideration_id AND consideration.review_case_id=? WHERE selection.decision_id=? AND NOT EXISTS (SELECT 1 FROM cover_consideration_events event WHERE event.consideration_id=selection.consideration_id AND event.kind='stale')",
                (authority.review_case_id, authority.decision_id),
            ).fetchone() != (1,):
                return False
            try:
                self._require_owner_cover(
                    expand_cover_consideration(owner_cover[0], *owner_cover[2:]),
                    owner_cover[1],
                )
            except (ValueError, RuntimeError):
                return False
        if not current or authority.origin != "automatic_policy":
            return current
        cover_current = self._cover_authority_is_current(authority)
        if cover_current is False:
            return False
        if cover_current is None:
            automatic_row = self._connection.execute(
                "SELECT document FROM automatic_decisions WHERE decision_id=?",
                (authority.decision_id,),
            ).fetchone()
            if automatic_row is None:
                return False
            try:
                decision = AutomaticDecision.from_json(automatic_row[0])
            except AutomaticDecisionError:
                return False
            # The same newest-outcome-set binding as ``_authority_source``: a
            # decision recorded before leaving Automatic belongs to an earlier
            # generation, so a plan from it is stale after Confirm Automatic
            # (#1568).
            if self._connection.execute(
                "SELECT json_extract(document,'$.policy_generation') FROM "
                "shadow_decision_outcomes WHERE review_case_id=? AND report_id=? "
                "AND proposal_set_id=? AND resolved_policy_id=? "
                "ORDER BY json_extract(document,'$.policy_generation') DESC,"
                "evaluated_at DESC,outcome_set_id DESC LIMIT 1",
                (
                    decision.review_case_id,
                    decision.report_id,
                    decision.proposal_set_id,
                    decision.resolved_policy_id,
                ),
            ).fetchone() != (decision.policy_generation,):
                return False
            paired_row = (
                self._connection.execute(
                    "SELECT 1 FROM automatic_decisions WHERE review_case_id=? AND destination='subtitle' AND policy_generation=? AND json_extract(document,'$.bundle_id')=? AND json_extract(document,'$.policy_option')='corroborated_split:audiobook_subtitle_fill'",
                    (
                        decision.review_case_id,
                        decision.policy_generation,
                        decision.bundle_id,
                    ),
                ).fetchone()
                if decision.bundle_id is not None
                else None
            )
            if paired_row is not None:
                try:
                    self._authority_source(decision)
                except (ValueError, FieldEffectError):
                    return False
                # The record's answer for either half holds the bundle.
                if (
                    self._connection.execute(
                        BUNDLE_ANSWERED_SQL, (decision.review_case_id,) * 2
                    ).fetchone()
                    is not None
                ):
                    return False
            if not qualification_manifest_is_current(
                decision.policy_category,
                decision.policy_option,
                authority.qualification_identity,
            ):
                return False
        lineage = self._connection.execute(
            "SELECT library_name FROM current_review_case_lineages "
            "WHERE review_case_id=?",
            (authority.review_case_id,),
        ).fetchone()
        if lineage is None:
            return False
        # The record's answer for the field of the case's book refuses an
        # automatic write, a cover switch's included (ADR-0108).
        if self._connection.execute(
            case_record_sql("?", "'cover'")
            + " AND EXISTS(SELECT 1 FROM automatic_cover_selections "
            "WHERE decision_id=?) UNION ALL "
            + case_record_sql(
                "?",
                "(SELECT automatic.destination FROM automatic_decisions automatic "
                "WHERE automatic.decision_id=?)",
            )
            + " LIMIT 1",
            (
                authority.review_case_id,
                authority.decision_id,
                authority.review_case_id,
                authority.decision_id,
            ),
        ).fetchone() == (1,):
            return False
        try:
            return (
                self.current_resolved_policy_id(lineage[0]) == authority.policy_identity
            )
        except MetadataReportError:
            return False

    @local_operation
    def field_effect_consent_envelope_identity(self, library: str) -> str:
        """Bind consent to the exact current automatic policy semantics."""
        if type(library) is not str or not library:
            raise FieldEffectError("invalid_consent")
        return self._field_effect_consent_envelope_identity(
            library, self.current_resolved_policy_id(library)
        )

    @staticmethod
    def _field_effect_consent_envelope_identity(
        library: str,
        resolved_policy_id: str,
    ) -> str:
        return consent_envelope_identity(
            library,
            resolved_policy_id,
            destinations=SUPPORTED_DESTINATIONS,
            schema_version=FIELD_EFFECT_CONSENT_ENVELOPE_SCHEMA,
        )

    @local_operation
    def pending_field_effect_decision_documents(
        self,
        limit: int,
        after: tuple[int, str] | None = None,
    ) -> tuple[str, ...]:
        return self._pending_field_effect_decision_documents(limit, after)

    @local_operation
    def pending_field_effect_case_decision_documents(
        self, review_case_id: str
    ) -> tuple[str, ...]:
        """The pending documents of one case, as the whole read lists them.

        A full page of 100 may not be the whole case, so the caller walks the
        library instead (#2115).
        """
        if not _REVIEW_CASE_ID(review_case_id):
            raise FieldEffectError("invalid_limit")
        return self._pending_field_effect_decision_documents(
            100, None, review_case_id=review_case_id
        )

    def field_effect_revision(self) -> tuple[int, int]:
        """The database revision, which moves with any committed change."""
        return self._activity_projection_revision()

    @local_operation
    def field_effect_waiting_stamp(self) -> str | None:
        """What evaluating the waiting decisions reads here, as one digest.

        Two equal stamps say that no decision evaluated at the first would be
        answered otherwise at the second, but for what evaluation reads outside
        the database, which the caller checks itself (#2653). ``None`` claims
        nothing: a write permission is current, past which evaluation asks the
        library, or the store could not be read.
        """
        digest = hashlib.sha256()
        transaction = self._transaction("field_effect_waiting_stamp", deferred=True)
        try:
            transaction.begin()
            if self._connection.execute(
                "SELECT EXISTS (SELECT 1 FROM field_effect_consents WHERE current=1)"
            ).fetchone() != (0,):
                return None
            digest.update(
                repr(self._connection.execute(_WAITING_STAMP_SQL).fetchone()).encode()
            )
            for table, columns in _WAITING_STAMP_ROWS.items():
                digest.update(table.encode())
                # The description's facts alone are read, of a table that holds
                # a row for each field of each case.
                for row in self._connection.execute(
                    f"SELECT {columns} FROM {table}"
                    + (
                        " WHERE destination='description'"
                        if table == "review_case_field_facts"
                        else ""
                    )
                ):
                    digest.update(repr(row).encode())
            return digest.hexdigest()
        except sqlite3.Error:
            return None
        finally:
            transaction.rollback()

    def _pending_read(
        self, kind: str, read: Callable[[], _ActivityRead]
    ) -> _ActivityRead:
        """Serve a configured reader's ``read`` once per exact stamp (#1223).

        An entry holds a value with the stamp sampled both before and after it
        was read. It is served while the revision and file identity are
        unchanged, or when Library visits alone are proved to have committed
        since (#2517): no ``read`` given here may read ``library_visit``. So a
        lost race costs a recomputation and never a stale answer. A refusal
        raises out of ``read`` and is never stored, and a stamp that cannot be
        sampled leaves the read exactly as it was.
        """
        entries = self._pending_reads
        if entries is None:
            return read()
        try:
            stamp = self._pending_stamp()
        except FieldEffectError:
            return read()
        entry = entries.get(kind)
        if entry is not None:
            kept, value = entry
            if kept[:2] == stamp[:2]:
                return cast("_ActivityRead", value)
            if (
                self._binding is not None
                # This connection's own writes are never a visit.
                and kept[0][1] == stamp[0][1]
                and self._binding.only_library_visits_between(kept[2], stamp[2])
            ):
                entries[kind] = stamp, value
                return cast("_ActivityRead", value)
        value = read()
        try:
            if stamp == self._pending_stamp():
                entries[kind] = stamp, value
        except FieldEffectError:
            pass
        return value

    def _pending_stamp(self) -> _ActivityStamp:
        """Sample what this connection reads now.

        Reading the revision takes the shared lock, which an open read
        transaction keeps until it ends. No commit can reach the file while it
        is held, so the state read after it is the state the transaction reads.
        Outside a transaction nothing holds the file, so no state is claimed.
        """
        revision = self._activity_projection_revision()
        return (
            revision,
            self._activity_database_identity(),
            self._binding.committed_state()
            if self._binding is not None and self._connection.in_transaction
            else None,
        )

    def _pending_field_effect_decision_documents(
        self,
        limit: int,
        after: tuple[int, str] | None,
        *,
        review_case_id: str | None = None,
    ) -> tuple[str, ...]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise FieldEffectError("invalid_limit")
        if after is not None and (
            type(after) is not tuple
            or len(after) != 2
            or type(after[0]) is not int
            or after[0] < 0
            or type(after[1]) is not str
            or not after[1]
        ):
            raise FieldEffectError("invalid_limit")
        # A read without a cursor keeps nothing: SQLite refuses less of a
        # damaged store in it than in the reads that follow a key.
        if after is not None:
            documents = self._kept_pending_documents(limit, after)
            if documents is not None:
                return documents
        rows = self._pending_field_effect_decision_rows(
            limit, after, review_case_id=review_case_id
        )
        return tuple(row[0] for row in rows)

    def _kept_pending_documents(
        self, limit: int, after: tuple[int, str]
    ) -> tuple[str, ...] | None:
        """The page after a key, from the keys kept since the last commit.

        No index holds the order, so each page of a walk reads the whole
        library. One such read lists the keys of many pages, and while the
        revision stands each page is looked up by key (#2822). ``None`` leaves
        the page to the whole read: any doubt costs that read, never another
        page. A rollback moves no revision, so nothing read inside an open
        transaction is kept.
        """
        if self._connection.in_transaction:
            return None
        kept, self._pending_keys = self._pending_keys, None
        try:
            revision = self._activity_projection_revision()
            start = (
                kept.page(limit, after)
                if kept is not None and kept.revision == revision
                else None
            )
            if kept is None or start is None:
                rows = self._pending_field_effect_decision_rows(
                    _PENDING_KEYS_AHEAD, after, keys=True
                )
                if any(
                    type(row[0]) is not int or type(row[1]) is not str for row in rows
                ):
                    return None
                kept = _PendingKeys(revision, after, [row[:3] for row in rows])
                start = 0
            documents = []
            for _, decision_id, arm in kept.keys[start : start + limit]:
                row = self._connection.execute(
                    _PENDING_ARM_DOCUMENT_SQL[arm], (decision_id,)
                ).fetchone()
                if row is None:
                    return None
                documents.append(row[0])
            if self._activity_projection_revision() != revision:
                return None
        except Exception:
            # The whole read answers or refuses in its own words.
            return None
        self._pending_keys = kept
        return tuple(documents)

    def _pending_field_effect_decision_rows(
        self,
        limit: int,
        after: tuple[int, str] | None,
        *,
        review_case_id: str | None = None,
        keys: bool = False,
    ) -> list[Any]:
        """The first ``limit`` pending decisions after a key: their documents,
        or with ``keys`` each one's order, id, arm and document type. Naming
        the type forms every document, so both refuse the same damage."""
        arms = [f",{arm} arm" if keys else "" for arm in range(5)]
        try:
            cursor = ""
            parameters: tuple[object, ...] = ()
            if after is not None:
                cursor = (
                    "AND (pending.occurred_at>? OR "
                    "(pending.occurred_at=? AND pending.decision_id>?)) "
                )
                parameters = (after[0], after[0], after[1])
            # A case-scoped read adds one leading predicate to each arm, so
            # each arm reaches the case by its case index; without a case
            # every fragment is empty and the whole read's text is unchanged.
            # The automatic arm finds the case's rows by rowid: searched by its
            # case index, the arm would test the published list on the index
            # entry before reading the row, so an unpublished case's malformed
            # outcome would no longer be refused. The cover arm names the item
            # its pointer is keyed by, which the selection's writer keeps equal
            # to its consideration's lineage.
            human = automatic = cover = described = ""
            if review_case_id is not None:
                human = "human.review_case_id=? AND "
                automatic = (
                    "automatic.rowid IN (SELECT rowid FROM automatic_decisions "
                    "WHERE review_case_id=?) AND "
                )
                cover = (
                    "lineage.review_case_id=? AND consideration.review_case_id=? "
                    "AND current.connection_name=lineage.connection_name "
                    "AND current.library_name=lineage.library_name "
                    "AND current.item_id=lineage.item_id AND "
                )
                described = "d.review_case_id=? AND "
                parameters = (review_case_id,) * 6 + parameters
            # A decision's case must hold a current lineage. As a correlated
            # EXISTS that test scanned every lineage once per decision (#1205);
            # as an uncorrelated IN the lineage list is built once per
            # statement. A caseless lineage makes the IN NULL rather than false
            # for a case it lacks, which this never-negated WHERE treats alike.
            # The unary plus keeps the automatic arm a scan, which decides
            # which rows reach the JSON functions: driven from the list, the
            # arm would never extract the outcome of a decision without a
            # current lineage, so a malformed one would no longer be refused.
            # The arm still extracts its outcome before testing membership for
            # the same reason.
            return self._connection.execute(
                "SELECT "
                + (
                    "pending.occurred_at,pending.decision_id,pending.arm,"
                    "typeof(pending.document)"
                    if keys
                    else "pending.document"
                )
                + " FROM ("
                "SELECT human.decision_id,human.occurred_at,human.document"
                + arms[0]
                + " FROM human_decisions human WHERE "
                + human
                + "NOT EXISTS (SELECT 1 FROM current_description_decisions authored "
                "WHERE authored.review_case_id=human.review_case_id AND human.destination='description') AND (human.outcome IN ('accept','owner_entered') OR ("
                + _CORRECTIVE_KEEP_CURRENT_SQL
                + ")) AND "
                + _RECORDED_ONLY_EXCLUDED_SQL
                + _CARRIED_PUBLISHED_SQL
                + "(human.review_case_id IN (SELECT review_case_id FROM current_review_case_lineages) OR ("
                "human.destination='cover' AND EXISTS (SELECT 1 FROM "
                "cover_consideration_events selected JOIN current_cover_considerations current "
                "ON current.consideration_id=selected.consideration_id "
                "WHERE selected.decision_id=human.decision_id AND selected.kind='selected' "
                "AND current.review_case_id=human.review_case_id) AND NOT EXISTS ("
                "SELECT 1 FROM cover_consideration_events stale WHERE "
                "stale.decision_id=human.decision_id AND stale.kind='stale'))) AND "
                "human.ordinal=(SELECT MAX(current.ordinal) FROM human_decisions current "
                "WHERE current.review_case_id=human.review_case_id AND "
                "current.destination=human.destination "
                # A pin or unpin row is never the latest decision (ADR-0085,
                # Amendment 2).
                "AND current.outcome NOT IN ('pin','unpin')) AND "
                # An earlier episode's decision of a case admitted again is
                # history, never pending work (#1358).
                + _episode_decision_sql("human")
                + " AND "
                + _RECORD_NAMES_HUMAN_SQL
                + " UNION ALL "
                "SELECT automatic.decision_id,automatic.occurred_at,automatic.document"
                + arms[1]
                + " FROM automatic_decisions automatic WHERE "
                + automatic
                + "NOT EXISTS (SELECT 1 FROM current_description_decisions authored WHERE authored.review_case_id=automatic.review_case_id AND automatic.destination='description') AND "
                "json_extract(automatic.document,'$.outcome') IN ('candidate','keep_current') AND "
                "+automatic.review_case_id IN ("
                + _PUBLISHED_CASES_SQL
                + ") AND "
                + _AUTOMATIC_UNANSWERED_SQL
                + " AND "
                # Only the active generation's decision is pending (#1573).
                + _active_generation_automatic_sql("automatic")
                + " AND "
                + _AUTOMATIC_POSTURE_SQL
                + " UNION ALL SELECT selection.decision_id,selection.occurred_at,"
                "json_extract(selection.document,'$.decision_document')"
                + arms[2]
                + " FROM automatic_cover_pointers current "
                "JOIN automatic_cover_selections selection "
                "ON selection.selection_id=current.selection_id "
                "JOIN cover_considerations consideration "
                "ON consideration.consideration_id=selection.consideration_id "
                "JOIN current_cover_considerations current_consideration "
                "ON current_consideration.consideration_id=consideration.consideration_id "
                "JOIN current_review_case_lineages lineage "
                "ON lineage.review_case_id=consideration.review_case_id "
                "WHERE "
                + cover
                + _COVER_UNANSWERED_SQL
                + " AND "
                + _AUTOMATIC_POSTURE_SQL
                # An owner's description plans while the record names it; an
                # automatic one under the record's answer waits for Resume
                # (ADR-0085, ADR-0108), and outside the Automatic posture waits
                # for Automatic again.
                + " UNION ALL SELECT d.decision_id,json_extract(d.document,'$.occurred_at'),d.document"
                + arms[3]
                + " FROM current_description_decisions p JOIN owner_authored_descriptions d ON d.decision_id=p.decision_id JOIN current_review_case_lineages l ON l.review_case_id=d.review_case_id"
                " WHERE "
                + described
                + _CARRIED_DESCRIPTION_PUBLISHED_SQL
                + _DESCRIPTION_NOT_SETTLED_SQL
                + _RECORD_NAMES_AUTHORED_SQL
                + " UNION ALL SELECT d.decision_id,json_extract(d.document,'$.occurred_at'),d.document"
                + arms[4]
                + " FROM current_description_decisions p JOIN automatic_description_decisions d ON d.decision_id=p.decision_id JOIN current_review_case_lineages l ON l.review_case_id=d.review_case_id"
                " WHERE "
                + described
                + _DESCRIPTION_UNANSWERED_SQL
                + " AND "
                + _AUTOMATIC_POSTURE_SQL
                + _ACTIVE_GENERATION_DESCRIPTION_SQL
                + ") AS pending WHERE NOT EXISTS (SELECT 1 FROM field_effects WHERE decision_id=pending.decision_id "
                "AND "
                + _FIELD_EFFECT_HOLDS_DECISION_SQL
                + ") AND NOT EXISTS (SELECT 1 FROM field_effects WHERE "
                + _FIELD_EFFECT_COMPANION_DECISION_SQL
                + "=pending.decision_id AND "
                + _FIELD_EFFECT_HOLDS_DECISION_SQL
                + ") AND NOT EXISTS (SELECT 1 FROM field_effect_no_changes no_change WHERE no_change.decision_id=pending.decision_id) "
                + cursor
                + "ORDER BY pending.occurred_at,pending.decision_id LIMIT ?",
                (*parameters, limit),
            ).fetchall()
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def pending_field_effect_decision_counts(self) -> tuple[dict[str, object], ...]:
        """Return exact prepared counts grouped by library, origin and destination.

        Destination is in the grouping because permission is granted per
        destination: an owner asked to enable writes is owed the count each
        destination in the offer accounts for, and a cover destination held back
        by its own gate must not be represented by a number that includes it
        (#639). ``stale_manifest`` counts the group's automatic field
        decisions whose qualification manifest is no longer current: still
        prepared, but no consent can apply them (#1261).
        """
        try:
            # Each group is split once more by the automatic field decision's
            # qualification, so the same execution says how many of its
            # decisions an earlier version's qualification made (#1261).
            statement = (
                _PENDING_PREPARED_SQL
                + "SELECT lineage.connection_name,lineage.library_name,pending.origin,"
                "pending.destination,pending.qualification,count(*) "
                + _PENDING_PREPARED_FROM_SQL
                + "GROUP BY lineage.connection_name,lineage.library_name,pending.origin,"
                "pending.destination,pending.qualification ORDER BY lineage.connection_name,"
                "lineage.library_name,pending.origin,pending.destination"
            )
            rows = self._pending_read(
                "counts",
                lambda: tuple(self._connection.execute(statement).fetchall()),
            )
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error
        groups: dict[tuple[str, str, str, str], dict[str, object]] = {}
        for connection, library, origin, destination, qualification, count in rows:
            group = groups.setdefault(
                (connection, library, origin, destination),
                {
                    "connection": connection,
                    "library": library,
                    "origin": origin,
                    "destination": destination,
                    "count": 0,
                    "stale_manifest": 0,
                },
            )
            group["count"] = cast(int, group["count"]) + count
            if qualification is not None and _earlier_qualification(qualification):
                group["stale_manifest"] = cast(int, group["stale_manifest"]) + count
        return tuple(groups.values())

    @local_operation
    def pending_field_effect_plan_entries(
        self,
        per_group: int | None,
        limit: int,
        library_order: tuple[str, ...],
        configured: tuple[tuple[str, str], ...] | None = None,
    ) -> tuple[tuple[str, str, str, str, str, str], ...]:
        """Return prepared decisions as the counts statement groups them.

        Each row is (connection, library, origin, destination, decision id,
        work id), in plan file order: libraries in ``library_order`` (any other
        after them), then work, field in canonical order, and an owner's
        choice before an automatic one. The relation and its filters are the
        counts statement's own, so a group lists exactly the decisions its
        count counts; ``per_group`` keeps the first of each group by decision id,
        then by work where one case is current for two. ``configured`` keeps the
        (connection, library) pairs configured in Settings, before any group or
        limit is applied (#2605); None keeps every library's.
        """
        if (
            (
                per_group is not None
                and (type(per_group) is not int or not 1 <= per_group <= 100)
            )
            or type(limit) is not int
            or not 1 <= limit <= 100_000
            or type(library_order) is not tuple
            or any(type(library) is not str for library in library_order)
        ):
            raise FieldEffectError("invalid_limit")
        statement = (
            _PENDING_PREPARED_SQL
            + ",ranked AS (SELECT lineage.connection_name,lineage.library_name,"
            "pending.origin,pending.destination,pending.decision_id,lineage.item_id,"
            "ROW_NUMBER() OVER (PARTITION BY lineage.connection_name,"
            "lineage.library_name,pending.origin,pending.destination "
            "ORDER BY pending.decision_id,lineage.item_id) ordinal "
            + _PENDING_PREPARED_FROM_SQL
            + _PLAN_CONFIGURED_SQL
            + ") SELECT connection_name,library_name,origin,destination,decision_id,"
            "item_id FROM ranked WHERE ordinal<=? ORDER BY "
            "coalesce((SELECT key FROM json_each(?) WHERE value=library_name),"
            "1000000),library_name,connection_name,item_id,"
            "coalesce((SELECT key FROM json_each(?) WHERE value=destination),"
            "1000000),destination,origin DESC,decision_id LIMIT ?"
        )
        configured_json = _configured_libraries(configured)
        parameters = (
            configured_json,
            configured_json,
            # Without ``per_group`` every group is whole; only ``limit`` bounds.
            1_000_000 if per_group is None else per_group,
            json.dumps(list(library_order)),
            _PLAN_DESTINATION_ORDER,
            limit,
        )

        def read() -> tuple[tuple[str, str, str, str, str, str], ...]:
            return tuple(self._connection.execute(statement, parameters).fetchall())

        try:
            # Only a bounded inline plan is kept per stamp (#1223); a file's
            # rows are read once and never held.
            return (
                self._pending_read(
                    f"plan:{per_group}:{limit}:{parameters[3]}:{configured_json}",
                    read,
                )
                if limit <= 100
                else read()
            )
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def field_effect_plan_documents(
        self, decision_ids: tuple[str, ...]
    ) -> dict[str, str]:
        """Read the exact documents of up to 100 prepared decisions by id.

        A cover's is its current automatic selection's decision document, as
        the pending documents statement reads it.
        """
        if (
            type(decision_ids) is not tuple
            or len(decision_ids) > 100
            or any(type(value) is not str for value in decision_ids)
        ):
            raise FieldEffectError("invalid_limit")
        if not decision_ids:
            return {}
        marks = ",".join("?" * len(decision_ids))
        try:
            return dict(
                self._connection.execute(
                    f"SELECT decision_id,document FROM human_decisions WHERE decision_id IN ({marks}) "
                    f"UNION ALL SELECT decision_id,document FROM automatic_decisions WHERE decision_id IN ({marks}) "
                    f"UNION ALL SELECT decision_id,document FROM owner_authored_descriptions WHERE decision_id IN ({marks}) "
                    f"UNION ALL SELECT decision_id,document FROM automatic_description_decisions WHERE decision_id IN ({marks}) "
                    "UNION ALL SELECT selection.decision_id,json_extract(selection.document,"
                    "'$.decision_document') FROM automatic_cover_pointers current "
                    "JOIN automatic_cover_selections selection "
                    "ON selection.selection_id=current.selection_id "
                    f"WHERE selection.decision_id IN ({marks})",
                    decision_ids * 5,
                ).fetchall()
            )
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def prepared_field_effect_decisions(
        self, decision_ids: tuple[str, ...]
    ) -> frozenset[str]:
        """Return which of up to 100 decisions are prepared changes now.

        It answers as the counts statement does, so a plan file lists a row only
        while the snapshot that reads it still counts it.
        """
        if (
            type(decision_ids) is not tuple
            or len(decision_ids) > 100
            or any(type(value) is not str for value in decision_ids)
        ):
            raise FieldEffectError("invalid_limit")
        if not decision_ids:
            return frozenset()
        try:
            return frozenset(
                row[0]
                for row in self._connection.execute(
                    _LISTED_PREPARED_SQL + f"({','.join('?' * len(decision_ids))})",
                    decision_ids,
                )
            )
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def pending_owner_field_resumes(
        self,
        limit: int,
        after: tuple[int, str] | None = None,
    ) -> tuple[tuple[str, str, str, str, str, str, int], ...]:
        """The open Resume requests, keyed by item, oldest first: each field
        whose record names an open request, as (connection, library, item,
        destination, request, scan, requested at) (ADR-0108)."""
        if (
            type(limit) is not int
            or not 1 <= limit <= 100
            or (
                after is not None
                and (
                    type(after) is not tuple
                    or len(after) != 2
                    or type(after[0]) is not int
                    or after[0] < 0
                    or type(after[1]) is not str
                    or not after[1]
                )
            )
        ):
            raise FieldEffectError("invalid_manual_hold")
        try:
            cursor_clause = ""
            parameters: tuple[object, ...] = ()
            if after is not None:
                cursor_clause = (
                    "AND (request.occurred_at>? OR "
                    "(request.occurred_at=? AND request.event_id>?)) "
                )
                parameters = (after[0], after[0], after[1])
            rows = self._connection.execute(
                "SELECT record.connection_name,record.library_name,record.item_id,"
                "record.destination,request.event_id,request.scan_id,"
                "request.occurred_at FROM owner_field_answers record "
                "JOIN owner_field_events request "
                "ON request.event_id=record.open_resume_id "
                "WHERE record.open_resume_id IS NOT NULL "
                + cursor_clause
                + "ORDER BY request.occurred_at,request.event_id LIMIT ?",
                (*parameters, limit),
            ).fetchall()
            return tuple(
                (
                    str(connection),
                    str(library),
                    str(item),
                    str(destination),
                    str(request_id),
                    str(scan_id),
                    int(requested_at),
                )
                for connection, library, item, destination, request_id, scan_id, requested_at in rows
            )
        except (sqlite3.Error, TypeError, ValueError) as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def field_effect_restore_refused(self, plan: FieldEffectPlan) -> bool:
        """Whether this plan restores a description its text cannot write back.

        A corrective keep-current writes the case's admitted text. Where
        Audiobookshelf stored that text with formatting the admission rendered
        away, writing it would replace the formatting with its visible text, so
        the restore is refused before any request (#1424). The store now
        refuses such a keep when it is recorded; this catches one recorded
        before that.
        """
        if plan.destination != "description" or plan.authority.origin != "human":
            return False
        outcome = self._connection.execute(
            "SELECT json_extract(document,'$.outcome') FROM human_decisions "
            "WHERE decision_id=?",
            (plan.authority.decision_id,),
        ).fetchone()
        if outcome != ("keep_current",):
            return False
        case = json.loads(self.get_review_case(plan.authority.review_case_id))["case"]
        return description_unrestorable(ReviewCase.from_json(_canonical_json(case)))

    @local_operation
    def field_effect_dependencies_current(self, digests: tuple[str, ...]) -> bool:
        if (
            type(digests) is not tuple
            or not digests
            or any(type(value) is not str or len(value) != 64 for value in digests)
        ):
            return False
        # NOT INDEXED keeps both probes on the rowid-order lineage walk they always
        # had, so the first match is reached by the same rows as before (#1211).
        try:
            return all(
                self._connection.execute(
                    "SELECT 1 FROM current_review_case_lineages lineage NOT INDEXED "
                    "JOIN review_cases review ON review.review_case_id=lineage.review_case_id "
                    "WHERE json_extract(review.document,'$.target_fingerprint')=? LIMIT 1",
                    (digest,),
                ).fetchone()
                == (1,)
                or self._connection.execute(
                    "SELECT 1 FROM current_cover_considerations current "
                    "JOIN cover_considerations consideration ON consideration.consideration_id=current.consideration_id "
                    "LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id "
                    "JOIN current_review_case_lineages lineage NOT INDEXED "
                    "ON lineage.review_case_id=current.review_case_id "
                    "WHERE consideration.document_digest=? "
                    "AND report.report_id=json_extract(consideration.document,'$.report_id') "
                    "AND report.document_digest=json_extract(consideration.document,'$.report_document_digest') "
                    "AND json_extract(consideration.document,'$.policy_reference')=? "
                    "AND json_extract(consideration.document,'$.replay_reference')=? "
                    "AND ml_cover_consideration_current(consideration.currentness_document,?)=1 LIMIT 1",
                    (
                        digest,
                        self._current_cover_policy_reference,
                        self._current_cover_replay_reference,
                        self._current_cover_replay_reference,
                    ),
                ).fetchone()
                == (1,)
                for digest in digests
            )
        except sqlite3.Error:
            return False

    def field_effect_matching_changed(
        self, digests: tuple[str, ...], work_identity_level: str
    ) -> bool:
        """Whether a cover effect's consideration has another Book matching level.

        A cover effect binds the expanded consideration it was chosen from.
        When that consideration's identity was classified under a level other
        than the configured one, the effect is stale because Book matching
        changed, and Activity says so (#1355).
        """
        try:
            for digest in digests:
                row = self._connection.execute(
                    "SELECT json_extract(document,'$.work_identity_level') "
                    "FROM cover_considerations "
                    "WHERE document_digest=? LIMIT 1",
                    (digest,),
                ).fetchone()
                if (
                    row is not None
                    and type(row[0]) is str
                    and row[0] != work_identity_level
                ):
                    return True
        except sqlite3.Error:
            return False
        return False

    def _fresh_database_quick_check(self) -> tuple[object, ...] | None:
        database = self._connection.execute("PRAGMA database_list").fetchone()
        if (
            database is None
            or len(database) != 3
            or database[1] != "main"
            or type(database[2]) is not str
        ):
            raise sqlite3.DatabaseError("invalid main database identity")
        if not database[2]:
            return cast(
                "tuple[object, ...] | None",
                self._connection.execute("PRAGMA quick_check").fetchone(),
            )
        uri = f"{Path(database[2]).resolve().as_uri()}?mode=ro"
        binding = self._binding
        started = None if binding is None else binding.start_full_check()
        row: tuple[object, ...] | None = None
        try:
            with closing(
                sqlite3.connect(
                    uri,
                    uri=True,
                    isolation_level=None,
                    timeout=_ACTIVITY_PAGE_BUSY_TIMEOUT_MILLISECONDS / 1_000,
                )
            ) as verifier:
                row = cast(
                    "tuple[object, ...] | None",
                    verifier.execute("PRAGMA quick_check").fetchone(),
                )
        finally:
            if binding is not None:
                binding.finish_full_check(started, passed=row == ("ok",))
        return row

    def _field_effect_backup_ready_once(
        self, *, fresh: bool, for_write: bool = False
    ) -> bool:
        try:
            with self._activity_page_cache_lock:
                return self._serialized(
                    lambda: self._backup_ready_local(fresh=fresh, for_write=for_write)
                )
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    def _backup_ready_local(self, *, fresh: bool, for_write: bool = False) -> bool:
        """Read under the cache lock, admission and physical connection owner."""
        data_version = self._connection.execute("PRAGMA data_version").fetchone()
        if (
            data_version is None
            or len(data_version) != 1
            or type(data_version[0]) is not int
            or data_version[0] < 0
        ):
            return False
        if for_write and self._binding is not None and self._binding.full_check_holds():
            return not self._connection.in_transaction
        revision = (data_version[0], self._connection.total_changes)
        if (
            not fresh
            and self._backup_ready_cache is not None
            and self._backup_ready_cache[0] == revision
        ):
            return self._backup_ready_cache[1]
        row = (
            self._fresh_database_quick_check()
            if fresh
            else self._connection.execute("PRAGMA quick_check").fetchone()
        )
        ready = row == ("ok",) and not self._connection.in_transaction
        self._backup_ready_cache = (revision, ready)
        return ready

    def field_effect_backup_ready(self, *, fresh: bool = False) -> bool:
        """Prove the exact-current durable store can form a consistent checkpoint."""
        try:
            return self._retry_activity_busy(
                lambda: self._field_effect_backup_ready_once(fresh=fresh)
            )
        except FieldEffectError:
            return False

    def field_effect_write_backup_ready(self) -> bool:
        """The same proof for the write about to be claimed.

        A full check that passed answers for it while the database file shows
        this process's own commits alone, for at most 15 minutes (ADR-0039,
        #2654). Otherwise this runs the full check.
        """
        try:
            return self._retry_activity_busy(
                lambda: self._field_effect_backup_ready_once(fresh=True, for_write=True)
            )
        except FieldEffectError:
            return False

    @local_operation
    def field_effect_activity_summary(
        self, configured: tuple[tuple[str, str], ...] | None = None
    ) -> dict[str, object]:
        """Project Activity status without reading legacy event/report payloads."""
        return self.field_effect_activity_data(
            1, include_events=False, configured=configured
        )

    @local_operation
    def field_effect_consent_summary(
        self, configured: tuple[tuple[str, str], ...] | None = None
    ) -> dict[str, object]:
        """Read only the status the consent read states (#2517).

        Its counts hold the waiting states alone, through the index that lists
        them, and it leaves out the changes that need an owner action. Every
        other read is the summary's own, and it refuses the same damage.
        """
        return self.field_effect_activity_data(
            1, include_events=False, configured=configured, waiting_only=True
        )

    @local_operation
    def field_effect_activity_data(
        self,
        limit: int = 50,
        *,
        include_events: bool = True,
        configured: tuple[tuple[str, str], ...] | None = None,
        waiting_only: bool = False,
    ) -> dict[str, object]:
        """Project a bounded value-free status and chronological audit ledger.

        `configured` names the libraries whose stopped writes can ask the
        owner and whose changes resuming preparation moves; None counts every
        library's.
        """
        if (
            type(limit) is not int
            or not 1 <= limit <= 100
            or type(include_events) is not bool
        ):
            raise FieldEffectError("invalid_limit")
        configured_json = _configured_libraries(configured)
        if include_events:
            return self._activity_status(limit, True, waiting_only, configured_json)
        # Every Activity request reads the status, and on a long history its
        # counts take most of what a page costs, so a configured reader keeps
        # it per exact stamp as it keeps the pending counts: it reads no clock
        # and nothing outside this connection's file (#2440). Each caller gets
        # its own copy to change. The configured libraries are part of the
        # key: they choose which stopped writes ask the owner (#2604).
        return deepcopy(
            self._pending_read(
                ("status:waiting" if waiting_only else "status")
                + f":{configured_json}",
                lambda: self._activity_status(1, False, waiting_only, configured_json),
            )
        )

    def _activity_status(
        self,
        limit: int,
        include_events: bool,
        waiting_only: bool,
        configured_json: str | None,
    ) -> dict[str, object]:
        try:
            consent_rows = self._connection.execute(
                "SELECT c.consent_id,c.updated_at,c.document,s.generation,"
                "r.resolved_policy_id,r.document,d.document "
                "FROM field_effect_consents c JOIN metadata_policy_state s "
                "ON s.singleton=1 JOIN metadata_policy_drafts d "
                "ON d.policy_id=s.active_policy_id "
                "LEFT JOIN metadata_policy_resolutions r "
                "ON r.generation=s.generation AND r.library_name="
                "json_extract(c.document,'$.consent.library') "
                "WHERE c.current=1 ORDER BY "
                "json_extract(c.document,'$.consent.connection'),"
                "json_extract(c.document,'$.consent.library'),"
                "json_extract(c.document,'$.consent.destination')"
            ).fetchall()
            consented_destinations: list[tuple[str, str, str]] = []
            lapsed: set[tuple[str, str, str]] = set()
            profile: MetadataPolicyProfile | None = None
            for (
                consent_id,
                updated_at,
                document,
                generation,
                resolved_id,
                resolved_document,
                draft_document,
            ) in consent_rows:
                raw = json.loads(document)
                if (
                    not _consent_state(raw)
                    or raw["current"] is not True
                    or raw["updated_at"] != updated_at
                    or canonical_effect_json(raw) != document
                ):
                    raise FieldEffectError("persistence")
                consent = EffectConsent.from_data(raw["consent"])
                if consent.consent_id != consent_id:
                    raise FieldEffectError("persistence")
                if consent_library_changed(
                    self._connection,
                    self._consent_library_ids(),
                    consent.connection,
                    consent.library,
                ):
                    # Given for the library Settings named before (#2418).
                    lapsed.add((consent.connection, consent.library, "library_changed"))
                    continue
                if resolved_id is not None:
                    resolved = ResolvedMetadataPolicy.from_data(
                        json.loads(resolved_document)
                    )
                    if (
                        resolved.library != consent.library
                        or resolved.resolved_id != resolved_id
                        or resolved.canonical_json != resolved_document
                    ):
                        raise FieldEffectError("persistence")
                    current_resolved_id = resolved.resolved_id
                elif generation == 1 or (
                    consent.connection,
                    consent.library,
                ) in (self._consent_library_ids() or {}):
                    # A library added since the policy was saved resolves from
                    # it, as a write to it does (#2941); a removed one is
                    # covered by no later policy.
                    if profile is None:
                        profile = MetadataPolicyProfile.from_data(
                            json.loads(draft_document)
                        )
                    current_resolved_id = resolve_policy(
                        profile, consent.library
                    ).resolved_id
                else:
                    lapsed.add(
                        (consent.connection, consent.library, "library_unresolved")
                    )
                    continue
                if (
                    consent.envelope_identity
                    == self._field_effect_consent_envelope_identity(
                        consent.library, current_resolved_id
                    )
                ):
                    consented_destinations.append(
                        (consent.connection, consent.library, consent.destination)
                    )
                else:
                    # A resolved library's consent bound to another envelope
                    # was given for another policy: an upgrade carries every
                    # consent current before it (#2184).
                    lapsed.add((consent.connection, consent.library, "policy_changed"))
            counts = {
                state: count
                for state, count in self._connection.execute(
                    "SELECT state,count(*) FROM field_effects effect WHERE "
                    + (
                        f"effect.state IN {_FIELD_EFFECT_WAITING_STATES_SQL} AND "
                        if waiting_only
                        else ""
                    )
                    + _FIELD_EFFECT_NOT_DEFERRED_SQL
                    # A read-back waiting for its lost connection is not
                    # applying: the connection's suspension counts it as held
                    # for recovery (#2200).
                    + " AND NOT "
                    + readback_waiting_sql("effect")
                    + " GROUP BY state"
                ).fetchall()
            }
            # A stopped write tried again on its own once its wait has passed
            # waits to retry, as its row's note says; one that nothing may
            # try, or that stopped trying, does not (#2245), nor does one that
            # waits for its work to be prepared again (#2346). Its rounds are
            # read before its currentness: the owner-action count reads the
            # rounds of every write stopped on a retried failure, so a damaged
            # history refuses the consent read, which leaves that count out,
            # too (#2517).
            retry_waiting = self._connection.execute(
                "SELECT count(*) FROM field_effects effect WHERE "
                + _RETRIED_STALE_SQL
                + " AND "
                + _RETRY_ROUNDS_SQL
                + "<? AND "
                + _STOPPED_WRITE_CURRENT_SQL
                + " AND "
                + _RETRY_ROOM_SQL
                + " AND NOT "
                + _STOPPED_WRITE_WAITING_SQL
                + " AND NOT "
                + _READING_REPLACED_EFFECT_SQL,
                (FIELD_EFFECT_RETRY_ROUNDS,),
            ).fetchone()[0]
            awaiting_preparation = self._connection.execute(
                _AWAITING_PREPARATION_COUNT_SQL, (configured_json,) * 4
            ).fetchone()[0]
            owner_action = (
                {}
                if waiting_only
                else {
                    "owner_action_required": self._connection.execute(
                        _CONFIGURED_OWNER_ACTION_COUNT_SQL,
                        (configured_json, configured_json),
                    ).fetchone()[0]
                }
            )
            # A retained original's removal is a cleanup too, and one that ran
            # out of attempts holds a place in the bounded store (#1363).
            cleanup = self._connection.execute(
                "SELECT count(*),"
                "coalesce(sum(CASE WHEN attempt>=3 THEN 1 ELSE 0 END),0) FROM ("
                "SELECT attempt FROM field_effect_cleanups WHERE state='pending' "
                "UNION ALL SELECT attempt FROM retained_cover_removals "
                "WHERE state='pending')"
            ).fetchone()
            event_rows = (
                []
                if not include_events
                else self._connection.execute(
                    "SELECT effect.connection_name,effect.destination,json_extract(event.document,'$.failure'),"
                    "effect.library_name,event.occurred_at,"
                    "json_extract(event.document,'$.origin'),lineage.report_id,event.kind,effect.work_id "
                    "FROM field_effect_events event JOIN field_effects effect "
                    "ON effect.plan_id=event.plan_id LEFT JOIN current_metadata_report_lineages lineage "
                    "ON lineage.connection_name=effect.connection_name AND lineage.library_name=effect.library_name AND lineage.item_id=effect.work_id "
                    "ORDER BY event.occurred_at DESC,event.event_id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            )
            report_ids = sorted({row[6] for row in event_rows if row[6] is not None})
            report_documents = (
                {}
                if not report_ids
                else dict(
                    self._connection.execute(
                        "SELECT report_id,document FROM metadata_reports WHERE report_id IN ("
                        + ",".join("?" for _ in report_ids)
                        + ")",
                        report_ids,
                    ).fetchall()
                )
            )
            events = [
                {
                    "connection": connection,
                    "destination": destination,
                    "failure": failure,
                    "library": library,
                    "occurred_at": occurred_at,
                    "origin": origin,
                    "report_id": report_id,
                    "state": state,
                    "work_id": work_id,
                }
                for connection, destination, failure, library, occurred_at, origin, report_id, state, work_id in event_rows
            ]
            suspensions = [
                {
                    "connection": connection,
                    "destination": destination or None,
                    "reason": reason,
                    "scope": scope,
                    "updated_at": updated_at,
                }
                for scope, connection, destination, reason, updated_at in self._connection.execute(
                    "SELECT scope,connection_name,destination,reason,updated_at "
                    "FROM field_effect_suspensions ORDER BY updated_at DESC,scope,"
                    "connection_name,destination LIMIT 64"
                ).fetchall()
            ]
            return {
                "consented_libraries": [
                    {"connection": connection, "library": library}
                    for connection, library in sorted(
                        {
                            (connection, library)
                            for connection, library, _ in consented_destinations
                        }
                    )
                ],
                "consented_destinations": [
                    {
                        "connection": connection,
                        "library": library,
                        "destination": destination,
                    }
                    for connection, library, destination in consented_destinations
                ],
                "lapsed_consents": [
                    {"connection": connection, "library": library, "reason": reason}
                    for connection, library, reason in sorted(lapsed)
                ],
                "counts": counts,
                "retry_waiting": retry_waiting,
                "awaiting_preparation": awaiting_preparation,
                **owner_action,
                "cleanup": {"pending": cleanup[0], "exhausted": cleanup[1]},
                "events": events,
                "report_documents": report_documents,
                "paused": self.field_effect_paused(),
                "suspensions": suspensions,
            }
        except (
            json.JSONDecodeError,
            MetadataPolicyError,
            sqlite3.Error,
            TypeError,
            ValueError,
        ) as error:
            raise FieldEffectError("persistence") from error

    def _project_activity_rows(
        self,
        rows: list[tuple[Any, ...]],
        *,
        document_limit: int,
        scalar_limit: int,
        searched: bool,
    ) -> tuple[list[dict[str, object]], dict[str, str], dict[str, MetadataReport]]:
        """Validate and project one bounded Activity dependency batch.

        This substantial single-caller extraction is intentional: it gives the
        cursor search a directly testable memory-safety and type-validation
        boundary, so immutable report, policy, and authority maps cannot grow
        beyond the batch that names them. Each source kind's own checks and
        record live in its ``_project_<source>`` builder below.
        """
        # Search hands this boundary 64 rows; the established no-search page
        # still has a 100-row public maximum and invokes it once.
        if len(rows) > 100:
            raise FieldEffectError("persistence")
        # A grouped field-effect row stands for its complete immutable
        # lifecycle. Admit it only after the existing bounded canonical
        # validator accepts every transition, rather than trusting the latest
        # row's JSON shape while an earlier transition is inconsistent.
        try:
            for plan_id in {row[15] for row in rows if row[13] == "field_effect"}:
                if type(plan_id) is not str:
                    raise FieldEffectError("persistence")
                self._field_effect_event_documents(plan_id)
        except FieldEffectError as error:
            raise FieldEffectError("persistence") from error
        dependency_limit = 64 if searched else 100
        report_documents, reports = self._activity_reports(
            rows, dependency_limit, document_limit
        )
        policy_profiles = self._activity_policy_profiles(rows, dependency_limit)
        automatic_decisions = _activity_automatic_decisions(rows, document_limit)
        replaced, went_back = self._activity_replaced_values(rows)
        dependencies = _ActivityDependencies(
            report_documents=report_documents,
            reports=reports,
            policy_profiles=policy_profiles,
            automatic_decisions=automatic_decisions,
            automatic_authority=self._activity_automatic_authority(
                automatic_decisions, dependency_limit, document_limit
            ),
            authored_records=self._activity_authored_records(rows),
            replaced=replaced,
            went_back=went_back,
        )
        builders: dict[
            str,
            Callable[[_ActivityRow, _ActivityDependencies], dict[str, object]],
        ] = {
            "field_effect": self._project_field_effect,
            "field_effect_no_change": self._project_field_effect_no_change,
            "human_decision": self._project_human_decision,
            "description_decision": self._project_description_decision,
            "description_preparation": self._project_description_preparation,
            "automatic_decision": self._project_automatic_decision,
            "isbn_refusal": self._project_isbn_refusal,
            "cover_safeguard": self._project_cover_safeguard,
            "policy_transition": self._project_policy_transition,
            "owner_link": self._project_owner_link,
            "identifier_import": self._project_identifier_import,
            "genre_answer_application": self._project_genre_answer_application,
        }
        projected_events: list[dict[str, object]] = []
        for values in rows:
            row = _activity_row(values, document_limit)
            projected_events.append(builders[row.source_kind](row, dependencies))
        return projected_events, report_documents, reports

    def _activity_reports(
        self,
        rows: list[tuple[Any, ...]],
        dependency_limit: int,
        document_limit: int,
    ) -> tuple[dict[str, str], dict[str, MetadataReport]]:
        """Read and validate every report the batch joins, and nothing else."""
        report_ids = sorted({row[6] for row in rows if row[6] is not None})
        report_rows = (
            []
            if not report_ids
            else _bounded_fetch(
                self._connection.execute(
                    "SELECT report_id,connection_name,library_name,item_id,file_identity,content_digest,schema_version,document_digest,document FROM metadata_reports WHERE report_id IN ("
                    + ",".join("?" for _ in report_ids)
                    + ")",
                    report_ids,
                ),
                dependency_limit,
            )
        )
        report_documents = {}
        reports: dict[str, MetadataReport] = {}
        try:
            for report_row in report_rows:
                if (
                    type(report_row[8]) is not str
                    or not 2 <= len(report_row[8].encode("utf-8")) <= document_limit
                ):
                    raise MetadataReportError("persisted report is invalid")
                reports[report_row[0]] = _validated_report_row(
                    report_row, self._documents.report
                )
                report_documents[report_row[0]] = report_row[8]
        except MetadataReportError as error:
            raise FieldEffectError("persistence") from error
        # Every report joined to the selected page participates in the
        # response contract.  Validate it here (not through a corpus-wide
        # preflight) so malformed durable data fails closed without making
        # a bounded poll proportional to unrelated history.
        if set(report_documents) != set(report_ids):
            raise FieldEffectError("persistence")
        return report_documents, reports

    def _activity_policy_profiles(
        self, rows: list[tuple[Any, ...]], dependency_limit: int
    ) -> dict[str, MetadataPolicyProfile]:
        """Read the immutable policy profiles the batch's transitions name."""
        # A Policy row's exact From/To comes from the two immutable
        # profiles its own transition names, not from whatever policy is
        # active now. At most two per row on a closed page, each capped at
        # 16KB by the schema, so this stays a bounded page read.
        policy_ids = sorted(
            {value for row in rows for value in row[18:20] if value is not None}
        )
        policy_profiles: dict[str, MetadataPolicyProfile] = {}
        if policy_ids:
            try:
                for policy_id, policy_document in _bounded_fetch(
                    self._connection.execute(
                        "SELECT policy_id,document FROM metadata_policy_drafts WHERE policy_id IN ("
                        + ",".join("?" for _ in policy_ids)
                        + ")",
                        policy_ids,
                    ),
                    dependency_limit * 2,
                ):
                    profile = MetadataPolicyProfile.from_data(
                        json.loads(policy_document)
                    )
                    if profile.policy_id != policy_id:
                        raise FieldEffectError("persistence")
                    policy_profiles[policy_id] = profile
            except MetadataPolicyError as error:
                raise FieldEffectError("persistence") from error
            if set(policy_profiles) != set(policy_ids):
                raise FieldEffectError("persistence")
        return policy_profiles

    def _activity_automatic_authority(
        self,
        automatic_decisions: dict[str, AutomaticDecision | CoverAutomaticDecision],
        dependency_limit: int,
        document_limit: int,
    ) -> dict[
        tuple[str, str, str, str, int],
        tuple[ReviewCase, ProposalSet, ShadowOutcomeSet],
    ]:
        """Read each review aggregate the batch's automatic decisions name once."""
        automatic_identities = sorted(
            {
                (
                    decision.review_case_id,
                    decision.report_id,
                    decision.proposal_set_id,
                    decision.resolved_policy_id,
                    decision.policy_generation,
                )
                for decision in automatic_decisions.values()
                if type(decision) is AutomaticDecision
            }
        )
        # Each decision binds the outcome set of its own policy generation:
        # leaving Automatic with the policy unchanged projects the same case,
        # report, proposal set and policy again under a new generation (#1568).
        automatic_authority: dict[
            tuple[str, str, str, str, int],
            tuple[ReviewCase, ProposalSet, ShadowOutcomeSet],
        ] = {}
        if automatic_identities:
            authority_rows = _bounded_fetch(
                self._connection.execute(
                    "WITH requested(review_case_id,report_id,proposal_set_id,resolved_policy_id,policy_generation) AS (VALUES "
                    + ",".join("(?,?,?,?,?)" for _ in automatic_identities)
                    + ") SELECT requested.review_case_id,requested.report_id,"
                    "requested.proposal_set_id,requested.resolved_policy_id,"
                    "requested.policy_generation,"
                    "review.document,proposal.document,outcome.document "
                    "FROM requested "
                    "JOIN review_cases review "
                    "ON review.review_case_id=requested.review_case_id "
                    "AND review.report_id=requested.report_id "
                    "AND review.proposal_set_id=requested.proposal_set_id "
                    "JOIN proposal_sets proposal "
                    "ON proposal.proposal_set_id=requested.proposal_set_id "
                    "AND proposal.report_id=requested.report_id "
                    "JOIN shadow_decision_outcomes outcome "
                    "ON outcome.review_case_id=requested.review_case_id "
                    "AND outcome.report_id=requested.report_id "
                    "AND outcome.proposal_set_id=requested.proposal_set_id "
                    "AND outcome.resolved_policy_id=requested.resolved_policy_id "
                    "AND json_extract(outcome.document,'$.policy_generation')"
                    "=requested.policy_generation",
                    tuple(
                        value for identity in automatic_identities for value in identity
                    ),
                ),
                dependency_limit,
            )
            for (
                review_case_id,
                authority_report_id,
                proposal_set_id,
                resolved_policy_id,
                policy_generation,
                case_document,
                proposal_document,
                outcome_document,
            ) in authority_rows:
                identity = (
                    review_case_id,
                    authority_report_id,
                    proposal_set_id,
                    resolved_policy_id,
                    policy_generation,
                )
                if identity in automatic_authority or any(
                    type(value) is not str
                    or not 2 <= len(value.encode("utf-8")) <= document_limit
                    for value in (
                        case_document,
                        proposal_document,
                        outcome_document,
                    )
                ):
                    raise FieldEffectError("persistence")
                try:
                    case = (self._reused_case or ReviewCase.from_json)(case_document)
                    automatic_authority[identity] = (
                        case,
                        case.proposal_set
                        if proposal_document == case.proposal_document
                        else ProposalSet.from_json(proposal_document),
                        (self._reused_outcome or ShadowOutcomeSet.from_json)(
                            outcome_document
                        ),
                    )
                except (
                    ReportValueError,
                    ProposalValueError,
                    RichMetadataPreviewError,
                    ShadowOutcomeError,
                    TypeError,
                    ValueError,
                ) as error:
                    raise FieldEffectError("persistence") from error
            # An absent or no-longer-resolvable authority belongs to its
            # one retained automatic event.  Keep the validated event in
            # the page and let the per-event projection below emit the
            # bounded degraded row; do not turn it into a whole-ledger
            # storage failure (#786).
        return automatic_authority

    def _activity_authored_records(
        self, rows: list[tuple[Any, ...]]
    ) -> dict[str, tuple[AuthoredDescriptionDecision, DescriptionAdviceCandidate]]:
        """Read the authored description decisions the batch names."""
        authored_ids = sorted({row[17] for row in rows if type(row[17]) is str})
        authored_records: dict[
            str, tuple[AuthoredDescriptionDecision, DescriptionAdviceCandidate]
        ] = {}
        if authored_ids:
            # The owner's keep their chosen candidate verbatim, so they read
            # without its derived row (ADR-0108).
            marks = ",".join("?" for _ in authored_ids)
            for document, candidate_document in self._connection.execute(
                "SELECT document,candidate_document FROM owner_authored_descriptions "
                "WHERE decision_id IN (" + marks + ") UNION ALL "
                "SELECT d.document,c.document FROM automatic_description_decisions d "
                "JOIN description_advice_candidates c ON c.candidate_id=d.candidate_id "
                "WHERE d.decision_id IN (" + marks + ")",
                authored_ids * 2,
            ):
                authored = AuthoredDescriptionDecision.from_json(document)
                candidate = DescriptionAdviceCandidate.from_json(candidate_document)
                if candidate.candidate_id != authored.candidate_id:
                    raise FieldEffectError("persistence")
                authored_records[authored.decision_id] = authored, candidate
        return authored_records

    def _activity_replaced_values(
        self, rows: list[tuple[Any, ...]]
    ) -> tuple[dict[str, object], dict[str, dict[str, object]]]:
        """Return what each owner decision's own first plan replaced, and
        where each owner decision's latest write stands (#1523)."""
        # An earlier write on the same case can leave it different from the
        # pinned report, and the decision's row names the same value its
        # Verified row does (#1286).
        human_ids = sorted(
            {
                row[17]
                for row in rows
                if row[13] == "human_decision" and type(row[17]) is str
            }
        )
        replaced: dict[str, object] = {}
        # A keep plans a write only to go back on the case's own write, so its
        # first plan names the written value and the value before it (#1523).
        went_back: dict[str, dict[str, object]] = {}
        if human_ids:
            for decision_id, effect_document in self._connection.execute(
                "SELECT decision_id,document FROM field_effects WHERE decision_id IN ("
                + ",".join("?" for _ in human_ids)
                + ") ORDER BY rowid DESC",
                human_ids,
            ):
                effect = FieldEffectOperation.from_json(effect_document)
                plan = effect.plan
                replaced[decision_id] = plan.pre_value
                # Rows come newest first: the first seen is where the
                # decision's write stands now (#1523).
                latest = went_back.get(decision_id, {})
                went_back[decision_id] = {
                    "destination": plan.destination,
                    "written": plan.pre_value,
                    "before": plan.desired_value,
                    "state": latest.get("state", effect.state),
                    "failure": latest.get("failure", effect.failure),
                }
        return replaced, went_back

    def _project_field_effect(
        self, row: _ActivityRow, dependencies: _ActivityDependencies
    ) -> dict[str, object]:
        raw = row.raw
        with _persisted_source_checks():
            event_keys = {
                "attempt",
                "decision_id",
                "desired_value",
                "destination",
                "event_id",
                "failure",
                "kind",
                "occurred_at",
                "origin",
                "plan_id",
                "pre_value",
                "schema_version",
                "sequence",
                "state",
            }
            paired_event = (
                raw.get("schema_version") == "field-effect-title-subtitle-event-v1"
            )
            if paired_event:
                event_keys.add("subtitle_companion")
                operation_row = self._connection.execute(
                    "SELECT document FROM field_effects WHERE plan_id=?",
                    (row.source_parent_id,),
                ).fetchone()
                operation = (
                    None
                    if operation_row is None
                    else FieldEffectOperation.from_json(operation_row[0])
                )
                if (
                    operation is None
                    or operation.plan.subtitle_companion is None
                    or raw.get("subtitle_companion")
                    != operation.plan.subtitle_companion.to_data()
                ):
                    raise FieldEffectError("persistence")
            if (
                set(raw) != event_keys
                or raw.get("schema_version")
                != (
                    "field-effect-title-subtitle-event-v1"
                    if paired_event
                    else FIELD_EFFECT_EVENT_SCHEMA
                )
                or raw.get("event_id") != row.event_id
                or raw.get("plan_id") != row.source_parent_id
                or raw.get("decision_id") != row.source_identity
                or raw.get("sequence") != row.source_sequence
                or type(raw.get("sequence")) is not int
                or raw["sequence"] < 1
                or type(raw.get("attempt")) is not int
                or not 0 <= raw["attempt"] <= 3
                or raw.get("failure") not in FIELD_EFFECT_FAILURES
                or raw.get("destination") != row.destination
                or raw.get("kind") != row.state
                or raw.get("state") != row.state
                or raw.get("occurred_at") != row.occurred_at
                or raw.get("origin") != row.origin
                or canonical_effect_json(raw) != row.document
                or row.event_id
                != "effect_event_"
                + hashlib.sha256(
                    canonical_effect_json(
                        {key: value for key, value in raw.items() if key != "event_id"}
                    ).encode()
                ).hexdigest()
            ):
                raise FieldEffectError("persistence")
        durable = _shared_activity_record(row, dependencies.authored_records)
        durable["pre_value"] = raw["pre_value"]
        durable["desired_value"] = raw["desired_value"]
        if row.destination == "description":
            durable.update(self._write_forms(raw, row.source_parent_id))
        if "subtitle_companion" in raw:
            durable["subtitle_companion"] = raw["subtitle_companion"]
        if raw["kind"] == "stale" and row.failure == "connection":
            # The decision's connection stales up to this one, from
            # its immutable ledger: earlier seconds, or earlier in this
            # plan, so a row never counts a later event (#1402).
            durable["connection_stales"] = self._connection.execute(
                "SELECT count(*) FROM field_effect_events event "
                "JOIN field_effects effect ON effect.plan_id=event.plan_id "
                "WHERE effect.decision_id=? AND event.kind='stale' AND "
                "json_extract(event.document,'$.failure')='connection' AND "
                "(event.occurred_at<? OR (event.plan_id=? AND event.sequence<=?))",
                (
                    raw["decision_id"],
                    raw["occurred_at"],
                    row.source_parent_id,
                    row.source_sequence,
                ),
            ).fetchone()[0]
        if raw["kind"] == "superseded":
            # A withdrawn plan sent nothing when no attempt of it ever
            # reached the applying step before this event (#1402).
            durable["unsent"] = (
                self._connection.execute(
                    "SELECT 1 FROM field_effect_events WHERE plan_id=? "
                    "AND kind='applying' AND sequence<? LIMIT 1",
                    (row.source_parent_id, row.source_sequence),
                ).fetchone()
                is None
            )
        return _finished_activity_event(row, durable)

    def _project_field_effect_no_change(
        self, row: _ActivityRow, dependencies: _ActivityDependencies
    ) -> dict[str, object]:
        with _persisted_source_checks():
            if row.raw or row.document != "{}" or row.source_document is not None:
                raise FieldEffectError("persistence")
            # The row's event id binds the report and connection it stored,
            # which its row names only while that report is there (ADR-0108).
            report_id, connection, target_fingerprint, target_version, kept = (
                self._connection.execute(
                    "SELECT report_id,connection_name,target_fingerprint,"
                    "target_version,kept_value_document FROM field_effect_no_changes "
                    "WHERE decision_id=?",
                    (row.source_identity,),
                ).fetchone()
            )
            if row.report_id is not None and (
                row.report_id != report_id or row.connection != connection
            ):
                raise FieldEffectError("persistence")
            record = FieldEffectNoChange.create(
                decision_id=row.source_identity,
                review_case_id=row.source_parent_id,
                report_id=report_id,
                connection=connection,
                # _activity_scalar() without nullable=True raises rather than
                # returning None, so these are always str here.
                library=cast(str, row.library),
                work_id=cast(str, row.work_id),
                destination=cast(str, row.destination),
                target_fingerprint=target_fingerprint,
                target_version=target_version,
                occurred_at=row.occurred_at,
                origin=cast("Literal['human', 'automatic_policy']", row.origin),
            )
            if (
                row.state != "no_change_required"
                or row.origin != record.origin
                or row.event_id != record.event_id
            ):
                raise FieldEffectError("persistence")
        durable = _shared_activity_record(row, dependencies.authored_records)
        durable["target_fingerprint"] = target_fingerprint
        owner = self._connection.execute(
            "SELECT selected_value_document,document FROM human_decisions "
            "WHERE decision_id=?",
            (row.source_identity,),
        ).fetchone()
        if owner is not None:
            durable["kept_value"] = project_decision_value(
                record.destination, json.loads(owner[0])
            )
            if record.destination == "description":
                kept_form = self._replaced_form(
                    record.review_case_id,
                    HumanDecision.from_json(owner[1]),
                    durable["kept_value"],
                )
                if kept_form is not None:
                    durable["kept_form"] = kept_form
        elif (
            row.report_id is None
            and record.origin == "human"
            and row.source_identity in dependencies.authored_records
        ):
            # The owner's authored description kept the text it chose, which
            # its report read as the field's value; once a regeneration took
            # the report, the chosen candidate names it (ADR-0108).
            _, candidate = dependencies.authored_records[row.source_identity]
            advised = advised_description(candidate.output.description)
            durable["kept_value"] = (
                candidate.output.description if advised is None else advised[0]
            )
            if advised is not None and advised[1] is not None:
                durable["kept_form"] = advised[1]
        elif row.report_id is None and kept is not None:
            # Automatic kept the value its report showed; once a regeneration
            # took the report, the row's copy names it (ADR-0108).
            durable["kept_value"] = json.loads(kept)
        return _finished_activity_event(row, durable)

    def _project_description_preparation(
        self, row: _ActivityRow, dependencies: _ActivityDependencies
    ) -> dict[str, object]:
        raw = row.raw
        with _persisted_source_checks():
            if (
                set(raw)
                != {
                    "attempt_id",
                    "engine",
                    "model",
                    "state",
                    "failure",
                    "updated_at",
                }
                or raw["attempt_id"] != row.event_id
                or raw["state"] != row.state
                or raw["updated_at"] != row.occurred_at
                or raw["engine"] not in {"anthropic", "openai", "openrouter"}
                or row.state
                not in {
                    "requested",
                    "running",
                    "succeeded",
                    "failed",
                    "interrupted",
                }
                or raw["failure"]
                not in {
                    None,
                    "unavailable",
                    "invalid_output",
                    "daily_limit",
                    "spending_limit",
                    "spending_held",
                    "unconfirmed_charges",
                    "interrupted",
                }
                or row.destination != "description"
                or row.origin != "adviser"
            ):
                raise FieldEffectError("persistence")
            _activity_scalar(raw["model"], 256)
            if row.source_document is not None:
                candidate = DescriptionAdviceCandidate.from_json(row.source_document)
                if (
                    candidate.attempt_id != row.event_id
                    or candidate.engine != raw["engine"]
                    or candidate.model != raw["model"]
                ):
                    raise FieldEffectError("persistence")
        return _finished_activity_event(
            row, _shared_activity_record(row, dependencies.authored_records)
        )

    def _project_description_decision(
        self, row: _ActivityRow, dependencies: _ActivityDependencies
    ) -> dict[str, object]:
        with _persisted_source_checks():
            authored_record = dependencies.authored_records.get(row.source_identity)
            if authored_record is None:
                raise FieldEffectError("persistence")
            authored, candidate = authored_record
            if (
                authored.to_json() != row.document
                or authored.decision_id != row.event_id
                or authored.review_case_id != row.source_parent_id
                # Once a regeneration took its report, the row names none.
                or row.report_id not in {None, authored.report_id}
                or authored.origin != row.origin
                or authored.occurred_at != row.occurred_at
                or row.destination != "description"
                or row.state != "recorded"
                or candidate.to_json() != row.source_document
            ):
                raise FieldEffectError("persistence")
        return _finished_activity_event(
            row, _shared_activity_record(row, dependencies.authored_records)
        )

    def _project_human_decision(
        self, row: _ActivityRow, dependencies: _ActivityDependencies
    ) -> dict[str, object]:
        raw = row.raw
        with _persisted_source_checks():
            if row.source_document is None:
                raise FieldEffectError("persistence")
            decision = HumanDecision.from_json(row.source_document)
            event_keys = {
                "actor",
                "decision_id",
                "destination",
                "event_id",
                "kind",
                "occurred_at",
                "outcome",
                "review_case_id",
                "schema_version",
            }
            if (
                set(raw) != event_keys
                or raw.get("schema_version") != HUMAN_DECISION_EVENT_SCHEMA
                or raw.get("kind") not in HUMAN_DECISION_EVENT_KINDS
                or raw.get("event_id") != row.event_id
                or raw.get("decision_id") != decision.decision_id
                or raw.get("decision_id") != row.source_identity
                or raw.get("destination") != row.destination
                or raw.get("actor") != decision.actor
                or raw.get("outcome") != row.state
                or raw.get("outcome") != decision.outcome
                or raw.get("occurred_at") != row.occurred_at
                or raw.get("occurred_at") != decision.occurred_at
                or raw.get("review_case_id") != decision.review_case_id
                or raw.get("review_case_id") != row.source_parent_id
                or decision.destination != row.destination
                or decision.to_json() != row.source_document
                or _canonical_json(raw) != row.document
                or row.event_id
                != "human_decision_event_"
                + hashlib.sha256(
                    (HUMAN_DECISION_EVENT_SCHEMA + ":" + decision.decision_id).encode(
                        "utf-8"
                    )
                ).hexdigest()
            ):
                raise FieldEffectError("persistence")
        durable = _shared_activity_record(row, dependencies.authored_records)
        if type(decision) is not HumanDecision:
            raise FieldEffectError("persistence")
        durable["selected_value"] = decision.selected_value
        durable["target_fingerprint"] = decision.target_fingerprint
        # Only a decision that chose a new value names what its write
        # replaced as its pre-value (#1286); a keep-current restore
        # reads below as the change its own plan made (#1523).
        if (
            decision.outcome in VALUE_OUTCOMES
            and decision.decision_id in dependencies.replaced
        ):
            durable["pre_value"] = dependencies.replaced[decision.decision_id]
        elif (
            decision.outcome == "accept"
            and self._connection.execute(
                "SELECT 1 FROM field_effect_no_changes WHERE decision_id=? "
                "AND origin='human'",
                (decision.decision_id,),
            ).fetchone()
            is not None
        ):
            # An accept of the value the case's latest write holds replaced
            # that value with itself, as History's From reads it (ADR-0105).
            # Its no-change row commits with the decision and its event, so
            # this row never reads without it.
            durable["pre_value"] = project_decision_value(
                decision.destination, decision.selected_value
            )
        if row.report_id is None:
            self._copied_decision_values(decision, durable)
        if decision.outcome == "keep_current":
            planned = dependencies.went_back.get(decision.decision_id)
            if planned is None:
                # Not planned yet (writes off for the field, say):
                # the write it follows names what it will undo.
                unplanned = self._unplanned_keep_values(decision)
                if unplanned is not None:
                    durable["went_back"] = unplanned
            elif planned["destination"] == decision.destination:
                durable["went_back"] = {
                    key: planned[key]
                    for key in ("written", "before", "state", "failure")
                }
        if decision.destination == "description":
            self._owner_forms(decision, durable)
        return _finished_activity_event(row, durable)

    def _copied_decision_values(
        self, decision: HumanDecision, durable: dict[str, object]
    ) -> None:
        """What an owner decision's row reads from its case and report, read
        from the decision's copies once a regeneration took them (ADR-0108):
        the field's value and copy before it, where no plan named them, and an
        accepted description's chosen copy."""
        if "pre_value" not in durable:
            copied = self._copied_target_field(decision.decision_id)
            if copied is not None:
                durable["pre_value"] = (
                    copied.get("value") if copied.get("state") == "value" else None
                )
                formatted = copied.get("formatted")
                if decision.destination == "description" and type(formatted) is str:
                    durable["pre_form"] = formatted
        if decision.destination == "description" and decision.outcome == "accept":
            (selected_form,) = self._connection.execute(
                "SELECT selected_form FROM human_decisions WHERE decision_id=?",
                (decision.decision_id,),
            ).fetchone()
            if type(selected_form) is str:
                durable["selected_form"] = selected_form

    def _project_automatic_decision(
        self, row: _ActivityRow, dependencies: _ActivityDependencies
    ) -> dict[str, object]:
        with _persisted_source_checks():
            projected_automatic = dependencies.automatic_decisions.get(
                cast(str, row.source_identity)
            )
            if (
                projected_automatic is None
                or projected_automatic.decision_id != row.event_id
                or projected_automatic.decision_id != row.source_identity
                or projected_automatic.destination != row.destination
                or projected_automatic.occurred_at != row.occurred_at
                or row.origin != "automatic_policy"
                or projected_automatic.review_case_id != row.source_parent_id
                or projected_automatic.report_id != row.report_id
                or projected_automatic.to_json() != row.document
            ):
                raise FieldEffectError("persistence")
        durable = _shared_activity_record(row, dependencies.authored_records)
        if projected_automatic is None:
            raise FieldEffectError("persistence")
        automatic_report_document = dependencies.report_documents.get(
            projected_automatic.report_id
        )
        if automatic_report_document is None:
            raise FieldEffectError("persistence")
        try:
            if type(projected_automatic) is CoverAutomaticDecision:
                cover_rows = self._connection.execute(
                    "SELECT review.document,proposal.document,consideration.document,report.document,report.document_digest,consideration.document_digest,consideration.report_id "
                    "FROM review_cases review JOIN proposal_sets proposal "
                    "ON proposal.proposal_set_id=review.proposal_set_id "
                    "JOIN current_cover_considerations current ON current.review_case_id=review.review_case_id "
                    "JOIN cover_considerations consideration ON consideration.consideration_id=current.consideration_id "
                    "LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id "
                    "WHERE review.review_case_id=? AND consideration.consideration_id=?",
                    (
                        projected_automatic.review_case_id,
                        projected_automatic.consideration_id,
                    ),
                ).fetchone()
                if cover_rows is None:
                    raise FieldEffectError("authority_binding")
                cover_case = (self._reused_case or ReviewCase.from_json)(cover_rows[0])
                selected_value = _cover_automatic_decision_value(
                    self._connection,
                    projected_automatic,
                    cover_case,
                    dependencies.reports[projected_automatic.report_id],
                    cover_case.proposal_set
                    if cover_rows[1] == cover_case.proposal_document
                    else ProposalSet.from_json(cover_rows[1]),
                    expand_cover_consideration(
                        *cover_rows[2:], parse_report=self._documents.report
                    ),
                )
            else:
                authority = dependencies.automatic_authority.get(
                    (
                        projected_automatic.review_case_id,
                        projected_automatic.report_id,
                        projected_automatic.proposal_set_id,
                        projected_automatic.resolved_policy_id,
                        cast(AutomaticDecision, projected_automatic).policy_generation,
                    )
                )
                if authority is None:
                    raise FieldEffectError("authority_binding")
                case, proposal, outcome = authority
                report = dependencies.reports[projected_automatic.report_id]
                if projected_automatic.outcome in {"candidate", "keep_current"}:
                    selected_value = _automatic_decision_value(
                        cast(AutomaticDecision, projected_automatic),
                        case,
                        report,
                        proposal,
                        outcome,
                        proposal_genre_list(
                            self._connection,
                            proposal.proposal_set_id,
                            report.target.library,
                            self._documents,
                        )[1],
                    )
                    if (
                        projected_automatic.destination == "description"
                        and projected_automatic.outcome == "candidate"
                        and type(selected_value) is dict
                    ):
                        # The copy its own outcome's citations agree on, as
                        # its write would carry (#2003).
                        selected_form = alternative_formatted(
                            report,
                            next(
                                (
                                    source.citation_ids
                                    for source in outcome.outcomes
                                    if source.outcome_id
                                    == projected_automatic.source_outcome_id
                                ),
                                (),
                            ),
                            selected_value.get("value"),
                        )
                        if selected_form is not None:
                            durable["selected_form"] = selected_form
                else:
                    _validate_automatic_decision_authority(
                        cast(AutomaticDecision, projected_automatic),
                        case,
                        report,
                        proposal,
                        outcome,
                    )
                    selected_value = None
        except FieldEffectError as error:
            # A retained decision can outlive the exact authority
            # aggregate it names. That is an event-local inability
            # to disclose its selected value, not a reason to hide
            # unrelated audit truth. Only the closed authority
            # binding refusal degrades; corrupt persistence still
            # reaches the outer fail-closed boundary.
            if error.code != "authority_binding":
                raise
            durable["source_kind"] = "degraded"
            durable["degraded_reason"] = AUTOMATIC_AUTHORITY_UNAVAILABLE
            return _activity_event(row, None, durable)
        except (
            MetadataReportError,
            ReportValueError,
            ProposalValueError,
            RichMetadataPreviewError,
            ShadowOutcomeError,
            TypeError,
            ValueError,
        ) as error:
            raise FieldEffectError("persistence") from error
        durable["policy_category"] = projected_automatic.policy_category
        durable["policy_option"] = projected_automatic.policy_option
        durable["policy_generation"] = projected_automatic.policy_generation
        durable["outcome"] = projected_automatic.outcome
        durable["selected_value"] = selected_value
        durable["target_fingerprint"] = projected_automatic.target_fingerprint
        if (
            type(projected_automatic) is CoverAutomaticDecision
            and projected_automatic.taste_version is not None
        ):
            # A taste switch names its profile version, never a rule's text
            # (#1372 PR 5, K10; ADR-0095).
            durable["taste_version"] = projected_automatic.taste_version
        return _finished_activity_event(row, durable)

    def _project_isbn_refusal(
        self, row: _ActivityRow, dependencies: _ActivityDependencies
    ) -> dict[str, object]:
        with _persisted_source_checks():
            outcome_row = self._connection.execute(
                "SELECT outcome_set_id,review_case_id,report_id,proposal_set_id,"
                "resolved_policy_id,source_decision_set_id,evaluated_at,document "
                "FROM shadow_decision_outcomes WHERE outcome_set_id=?",
                (row.source_identity,),
            ).fetchone()
            if outcome_row is None:
                raise FieldEffectError("persistence")
            checked_document, checked_at = self._validate_shadow_outcome_row(
                outcome_row
            )
            outcome = (self._reused_outcome or ShadowOutcomeSet.from_json)(
                checked_document
            )
            isbn = next(
                (field for field in outcome.outcomes if field.destination == "isbn"),
                None,
            )
            if (
                checked_document != row.document
                or checked_at != row.occurred_at
                or row.event_id != outcome.outcome_set_id + ":isbn"
                or outcome.review_case_id != row.source_parent_id
                or outcome.report_id != row.report_id
                or row.destination != "isbn"
                or row.state != "unchanged"
                or row.origin != "automatic_policy"
                or row.projected_type != "metadata"
                or isbn is None
                or isbn.candidate_id is not None
                or isbn.reason_code not in ISBN_REFUSAL_REASONS
            ):
                raise FieldEffectError("persistence")
        durable = _shared_activity_record(row, dependencies.authored_records)
        if isbn is None:
            raise FieldEffectError("persistence")
        durable["reason_code"] = isbn.reason_code
        durable["target_fingerprint"] = outcome.target_fingerprint
        return _finished_activity_event(row, durable)

    def _project_cover_safeguard(
        self, row: _ActivityRow, dependencies: _ActivityDependencies
    ) -> dict[str, object]:
        if row.source_document is None:
            return self._project_owner_cover_choice(row, dependencies)
        raw = row.raw
        with _persisted_source_checks():
            consideration = json.loads(row.source_document)
            if type(consideration) is not dict:
                raise FieldEffectError("persistence")
            reviewer_status = consideration.get("reviewer_status")
            event_keys = {
                "consideration_id",
                "decision_id",
                "kind",
                "occurred_at",
                "review_case_id",
                "schema_version",
            }
            origin_type = (row.origin, row.projected_type)
            if (
                set(raw) != event_keys
                or raw.get("schema_version") != "cover-consideration-event-v1"
                or raw.get("consideration_id") != row.source_identity
                or raw.get("kind")
                not in {
                    "automatic_prepared",
                    "owner_retry_prepared",
                    "superseded",
                    "selected",
                    "kept_incumbent",
                    "no_action",
                    "stale",
                }
                or (
                    raw.get("kind") in {"automatic_prepared", "owner_retry_prepared"}
                    and reviewer_status not in {"completed", "unavailable", "failed"}
                )
                or row.state
                != (
                    reviewer_status
                    if raw.get("kind") in {"automatic_prepared", "owner_retry_prepared"}
                    else raw.get("kind")
                )
                or (
                    raw.get("kind") == "automatic_prepared"
                    and origin_type != ("automatic_pipeline", "metadata")
                )
                or (
                    raw.get("kind") == "owner_retry_prepared"
                    and origin_type != ("owner_retry", "review")
                )
                or (
                    raw.get("kind") in {"selected", "kept_incumbent", "no_action"}
                    and origin_type != ("human", "review")
                )
                or (
                    raw.get("kind") in {"stale", "superseded"}
                    and origin_type != ("unknown", "safety")
                )
                or raw.get("occurred_at") != row.occurred_at
                or raw.get("review_case_id") != row.source_parent_id
                or _canonical_json(raw) != row.document
                or row.event_id
                != "cover_consideration_event_"
                + hashlib.sha256(row.document.encode("utf-8")).hexdigest()
            ):
                raise FieldEffectError("persistence")
        durable = _shared_activity_record(row, dependencies.authored_records)
        durable["kind"] = raw["kind"]
        return _finished_activity_event(row, durable)

    def _project_owner_cover_choice(
        self, row: _ActivityRow, dependencies: _ActivityDependencies
    ) -> dict[str, object]:
        """One owner cover choice, checked against the decision it records."""
        with _persisted_source_checks():
            decision = HumanDecision.from_json(row.document)
            if (
                decision.to_json() != row.document
                or row.event_id
                != "cover_selection_"
                + hashlib.sha256(row.document.encode("utf-8")).hexdigest()
                or decision.decision_id != row.source_identity
                or decision.review_case_id != row.source_parent_id
                or decision.occurred_at != row.occurred_at
                or decision.destination != "cover"
                or decision.carried_from is not None
                or OWNER_COVER_EVENT_KINDS.get(decision.outcome) != row.state
                or (row.origin, row.projected_type) != ("human", "review")
            ):
                raise FieldEffectError("persistence")
        durable = _shared_activity_record(row, dependencies.authored_records)
        durable["kind"] = row.state
        return _finished_activity_event(row, durable)

    def _project_policy_transition(
        self, row: _ActivityRow, dependencies: _ActivityDependencies
    ) -> dict[str, object]:
        if row.raw or row.document != "{}" or row.source_document is not None:
            raise FieldEffectError("persistence")
        durable = _shared_activity_record(row, dependencies.authored_records)
        durable["generation"] = _activity_scalar(row.detail)
        durable["policy_changes"] = _policy_changes(
            dependencies.policy_profiles, row.policy_from, row.policy_to
        )
        return _finished_activity_event(row, durable)

    def _project_owner_link(
        self, row: _ActivityRow, dependencies: _ActivityDependencies
    ) -> dict[str, object]:
        """One book link row: what was linked, from which source, as what.

        A file link (#1478) names no source or title, only its identity: an
        ISBN-13 as an edition or an ASIN as a recording.
        """
        raw = row.raw
        state = {
            "link": "linked",
            "replace": "link_changed",
            "withdraw": "link_withdrawn",
        }.get(str(raw.get("action")))
        title = raw.get("title")
        if (
            set(raw) != {"action", "provider", "scope", "title", "source", "identity"}
            or state is None
            or state != row.state
            or row.source_document is not None
            or row.event_id != row.source_identity
            or raw.get("scope") not in {"work", "edition", "recording"}
            or not _owner_link_source_valid(raw)
        ):
            raise FieldEffectError("persistence")
        durable = _shared_activity_record(row, dependencies.authored_records)
        if raw["source"] == "file":
            durable.update(source="file", scope=raw["scope"], identity=raw["identity"])
        else:
            durable.update(provider=raw["provider"], scope=raw["scope"], title=title)
        return _finished_activity_event(row, durable)

    def _project_identifier_import(
        self, row: _ActivityRow, dependencies: _ActivityDependencies
    ) -> dict[str, object]:
        """One identifiers file import or its withdrawal: counts, no values."""
        raw = row.raw
        counts = [raw.get(name) for name in ("rows", "linked", "affected")]
        if (
            set(raw) != {"kind", "import_id", "rows", "linked", "affected"}
            or (raw.get("kind"), row.state)
            not in {("imported", "imported"), ("withdrawn", "withdraw")}
            or row.source_document is not None
            or row.event_id != row.source_identity
            or row.connection is not None
            or row.report_id is not None
            or type(raw.get("import_id")) is not str
            or _IDENTIFIER_IMPORT_ID.fullmatch(raw["import_id"]) is None
            or any(
                type(count) is not int or not 1 <= count <= 5_000 for count in counts
            )
            or not raw["affected"] <= raw["linked"] <= raw["rows"]
        ):
            raise FieldEffectError("persistence")
        durable = _shared_activity_record(row, dependencies.authored_records)
        durable.update(
            kind=raw["kind"],
            import_id=raw["import_id"],
            rows=raw["rows"],
            linked=raw["linked"],
            affected=raw["affected"],
        )
        return _finished_activity_event(row, durable)

    def _project_genre_answer_application(
        self, row: _ActivityRow, dependencies: _ActivityDependencies
    ) -> dict[str, object]:
        """One press that applied a genre answer: its counts, no work's value.

        The name and the genres are the answer's own, as the press recorded
        them; the counts are those of the works it has reached so far.
        """
        raw = row.raw
        counts = raw.get("counts")
        genres = raw.get("genres")
        skipped = counts.get("skipped") if type(counts) is dict else None
        skips = tuple(name for name in GENRE_ANSWER_OUTCOMES if name != "chosen")
        if (
            set(raw) != {"application_id", "name", "genres", "counts"}
            or row.state != "owner_entered"
            or row.destination != "genres"
            or row.source_document is not None
            or row.event_id != row.source_identity
            or row.event_id != raw.get("application_id")
            or row.connection is not None
            or row.report_id is not None
            or _GENRE_ANSWER_ID.fullmatch(row.event_id) is None
            or type(raw.get("name")) is not str
            or not 1 <= len(raw["name"]) <= 512
            or not (
                genres is None
                or (
                    type(genres) is list
                    and 1 <= len(genres) <= 2
                    and all(
                        type(genre) is str and 1 <= len(genre) <= 512
                        for genre in genres
                    )
                )
            )
            or type(counts) is not dict
            or set(counts) != {"listed", "chosen", "skipped"}
            or type(skipped) is not dict
            or tuple(sorted(skipped)) != tuple(sorted(skips))
            or any(
                type(count) is not int or not 0 <= count <= MOST_APPLIED_WORKS
                for count in (counts["listed"], counts["chosen"], *skipped.values())
            )
            or not 1 <= counts["listed"] <= MOST_APPLIED_WORKS
            or counts["chosen"] + sum(skipped.values()) > counts["listed"]
        ):
            raise FieldEffectError("persistence")
        durable = _shared_activity_record(row, dependencies.authored_records)
        durable.update(
            name=raw["name"],
            genres=genres,
            listed=counts["listed"],
            chosen=counts["chosen"],
            skipped={name: skipped[name] for name in skips},
        )
        return _finished_activity_event(row, durable)

    @local_operation
    def _activity_projection_revision(self) -> tuple[int, int]:
        """Return the complete local and cross-connection SQLite revision."""
        try:
            row = self._connection.execute("PRAGMA data_version").fetchone()
            if row is None or len(row) != 1 or type(row[0]) is not int or row[0] < 0:
                raise FieldEffectError("persistence")
            # The connection-local change count and cross-connection data
            # version invalidate every SQL mutation, including in-place
            # document changes that preserve row counts and identifiers.
            return row[0], self._connection.total_changes
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    @local_operation
    def _activity_database_identity(self) -> _ActivityDatabaseIdentity:
        """Return a fresh kernel identity for the database bytes."""
        try:
            information = (
                os.fstat(self._binding.descriptor)
                if self._binding is not None
                else os.stat(self._activity_database_path, follow_symlinks=False)
                if self._activity_database_path is not None
                else None
            )
        except OSError as error:
            raise FieldEffectError("persistence") from error
        if information is None or not stat.S_ISREG(information.st_mode):
            raise FieldEffectError("persistence")
        return (
            information.st_dev,
            information.st_ino,
            information.st_size,
            information.st_mtime_ns,
        )

    def configure_activity_page_reader(
        self,
        facts: ActivityFactStore | None = None,
        *,
        readiness_window: Lock | None = None,
        documents: ActivityDocuments | None = None,
    ) -> None:
        """Constrain the independent reader to queries and bounded busy waits.

        ``readiness_window`` is shared with the generation's permission reader.
        ``documents`` may already hold what root schema validation parsed; this
        reader keeps there the reports it validates, and the cases, proposal
        sets and outcome sets a write-plan or authority read validates outside
        one projection (#1231, #2115).
        """

        try:
            self._connection.execute(
                f"PRAGMA busy_timeout={_ACTIVITY_PAGE_BUSY_TIMEOUT_MILLISECONDS}"
            )
            self._connection.execute("PRAGMA query_only=ON")
            if self._connection.execute("PRAGMA query_only").fetchone() != (1,):
                raise FieldEffectError("persistence")
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error
        self._activity_page_busy_retry_seconds = _ACTIVITY_PAGE_BUSY_RETRY_SECONDS
        # Without ``facts`` this reader always answers from the canonical path.
        self._activity_facts = facts
        self._activity_fact_borrower = 0 if facts is None else facts.borrow()
        self._activity_fact_schema = self._connection.execute(
            "PRAGMA schema_version"
        ).fetchone()[0]
        self._pending_reads = {}
        if readiness_window is not None:
            self._readiness_window = readiness_window
        self._documents = ActivityDocuments() if documents is None else documents

    @staticmethod
    def _retryable_activity_page_busy(error: FieldEffectError) -> bool:
        cause = error.__cause__
        return (
            type(cause) is sqlite3.OperationalError
            and getattr(cause, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY
        )

    def _retry_activity_busy(
        self,
        call: Callable[[], _ActivityRead],
        seconds: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> _ActivityRead:
        """Retry a busy ``call`` for this reader's window, or for ``seconds``.

        ``cancelled`` is asked between attempts and ends the wait at once.
        """
        if seconds is None:
            seconds = self._activity_page_busy_retry_seconds
        deadline = time.monotonic() + seconds
        while True:
            try:
                return call()
            except FieldEffectError as error:
                if (
                    seconds == 0
                    or not self._retryable_activity_page_busy(error)
                    or (cancelled is not None and cancelled())
                    or time.monotonic()
                    + _ACTIVITY_PAGE_BUSY_TIMEOUT_MILLISECONDS / 1_000
                    > deadline
                ):
                    raise

    def field_effect_permission_readiness_snapshot(
        self, call: Callable[[bool | None], dict[str, object]]
    ) -> dict[str, object]:
        """Bind one fresh consistency check to the permission read's revision.

        A save that lands between the two leaves the check standing by the
        rule a write claims by: only this process's own commits followed it
        (ADR-0039, #2654). After any other, readiness is unknown (#2990).
        """
        with self._readiness_window, self._activity_page_cache_lock:
            self._backup_ready_cache = None
            ready = self.field_effect_backup_ready(fresh=True)
            checked = self._backup_ready_cache

            def project() -> dict[str, object]:
                current = self._activity_projection_revision()
                stands = checked is not None and (
                    checked[0] == current
                    or (
                        ready
                        and self._binding is not None
                        and self._binding.full_check_holds()
                    )
                )
                return call(ready if stands else None)

            # Readiness reads no Activity facts, so no catch-up widens the
            # window between the fresh check and this snapshot (#1225), and
            # no background step runs inside it (#1231).
            with self._plan_documents():
                return self._activity_snapshot(project)

    def field_effect_write_plan_snapshot(
        self, call: Callable[[], dict[str, object]], cancelled: Callable[[], bool]
    ) -> dict[str, object]:
        """Run one bounded write-plan file read in its own exact snapshot.

        A file is read as a list snapshot and then one snapshot per chunk of
        rows, each ended before its rows are sent: the store keeps a rollback
        journal, so a read left open would refuse every other connection's
        commit. A busy begin is retried for far longer than a request's, so a
        writer that keeps committing delays the next chunk instead of failing
        the file; ``cancelled`` ends that wait. Its inputs are canonical rows, as the consent read's
        are (#1236), so it catches up no facts.
        """
        with self._activity_page_cache_lock, self._plan_documents():
            return self._activity_snapshot(
                call, _WRITE_PLAN_BUSY_RETRY_SECONDS, cancelled
            )

    def field_effect_activity_snapshot(
        self, call: Callable[[], dict[str, object]]
    ) -> dict[str, object]:
        """Run one Activity projection in a bounded exact read snapshot."""
        with self._activity_page_cache_lock:
            return self._caught_up(lambda: self._activity_snapshot(call))

    def field_effect_consent_snapshot(
        self, call: Callable[[], dict[str, object]]
    ) -> dict[str, object]:
        """Run the consent read in one exact snapshot, catching up no facts.

        Its inputs are canonical rows, so it neither waits for nor runs the
        Activity catch-up, and takes no fresh consistency check (#1236).
        """
        with self._activity_page_cache_lock:
            return self._activity_snapshot(call)

    def _activity_snapshot(
        self,
        call: Callable[[], dict[str, object]],
        busy_seconds: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        transaction = self._transaction("field_effect_activity_snapshot", deferred=True)

        def begin() -> None:
            try:
                transaction.begin()
                self._activity_projection_revision()
            except sqlite3.Error as error:
                transaction.rollback()
                raise FieldEffectError("persistence") from error
            except BaseException:
                transaction.rollback()
                raise

        self._retry_activity_busy(begin, busy_seconds, cancelled)
        try:
            result = call()
            if not self._connection.in_transaction:
                # SQLite ended the snapshot under a fault ``call`` recovered
                # from, so its later reads may not belong to it (#2249).
                raise FieldEffectError("persistence")
            return result
        finally:
            transaction.rollback()

    def _caught_up(self, read: Callable[[], _ActivityRead]) -> _ActivityRead:
        """Run ``read``; if its refresh leaves candidates pending, retry it.

        Before each attempt the pending candidates are projected in bounded
        read transactions of their own, so a writer can commit between them.
        Only the last attempt may serve the canonical page instead (#1225).
        """
        attempt = 1
        while True:
            self._catch_up_activity_facts()
            self._activity_fact_retry = attempt < _ACTIVITY_CATCH_UP_ATTEMPTS
            try:
                return read()
            except _ActivityFactsBehind:
                attempt += 1
            finally:
                self._activity_fact_retry = False

    def _catch_up_activity_facts(self) -> None:
        """Project pending candidates in bounded read transactions of their own.

        A writer commits between steps. Steps stop once none remain, once they
        stop reducing what is pending, or on any refusal: the read that follows
        then decides the outcome exactly as it would have alone.
        """
        store = self._activity_facts
        if store is None or not self._activity_fact_ready:
            return
        head = store.status(self._activity_fact_borrower)
        if head is None or not head.checked or not head.pending:
            return
        least: int | None = None
        stalls = 0
        try:
            while stalls < _ACTIVITY_CATCH_UP_STALLS:
                self._retry_activity_busy(self._activity_fact_step)
                head = self._activity_fact_status(store)
                if head is None or not head.checked or not head.pending:
                    return
                if least is not None and head.pending >= least:
                    stalls += 1
                else:
                    least, stalls = head.pending, 0
        except FieldEffectError:
            return

    def _activity_fact_status(
        self, store: ActivityFactStore
    ) -> ActivityFactStatus | None:
        """The store's status for this reader, while this reader holds it."""
        if store is not self._activity_facts:
            return None
        head = store.status(self._activity_fact_borrower)
        if head is None:
            self._activity_facts = None
        elif head.checked and not head.pending:
            self._activity_fact_ready = True
        return head

    def field_effect_activity_page(
        self,
        *,
        search: str | None,
        stopped_in: tuple[tuple[str, str], ...] | None = None,
        event_type: str,
        occurred_after: int,
        page: int,
        page_size: int,
    ) -> dict[str, object]:
        """Return a current bounded page, retrying only this reader's busy lock."""

        def noted() -> dict[str, object]:
            projection = self._field_effect_activity_page_once(
                search=search,
                stopped_in=stopped_in,
                event_type=event_type,
                occurred_after=occurred_after,
                page=page,
                page_size=page_size,
            )
            # Notes read current state the cached projection never holds, so
            # they are added to each returned page and never cached (#1711).
            # Inside the enclosing read snapshot they read what the page read;
            # a busy lock on either retries both together.
            return {
                **projection,
                "notes": self._activity_page_notes(
                    cast("list[object]", projection["events"])
                ),
            }

        def read() -> dict[str, object]:
            return self._retry_activity_busy(noted)

        with self._activity_page_cache_lock:
            # Inside an enclosing read snapshot this read cannot release its
            # lock between steps; that snapshot owns the catch-up instead.
            return read() if self._connection.in_transaction else self._caught_up(read)

    def _activity_page_notes(self, events: list[object]) -> dict[str, str]:
        """Note the page's rows that current state makes read differently (#1711).

        An owner choice under its case's decision floor no longer counts, so
        the field is asking again; an owner choice Book matching asked again
        no longer counts either; a planned automatic write is held while the
        posture is not Automatic; a planned owner write waits while its case
        waits for its Book matching check (#1355); any unsent write waits
        while its case has not read the work's current book link (#2246); an
        automatic one waits while its work's newer reading is not prepared
        (#2346); an
        automatic choice an owner hold keeps unwritten waits for Resume
        (ADR-0085); a stopped write is tried again, or stopped trying and
        waits for Try again, and a stopped cover waits to be chosen again,
        unless it too waits for the book link (#2245). None changes the row's
        result.
        """
        decisions: list[str] = []
        planned: list[str] = []
        unsent: list[str] = []
        automatic: list[str] = []
        stopped: list[str] = []
        for value in events:
            event = (
                value.to_data()
                if type(value) is ReadableActivityEvent
                else cast("dict[str, object]", value)
            )
            event_id = event.get("event_id")
            if type(event_id) is not str:
                continue
            if event.get("state") in {"planned", "retryable"} and event_id.startswith(
                ("effect_event_", "effect_plan_")
            ):
                unsent.append(event_id)
            if event_id.startswith("human_decision_event_"):
                decisions.append(event_id)
            elif (
                event.get("origin") == "automatic_policy"
                and event.get("state") == "recorded"
                and event_id.startswith("automatic_decision_")
            ):
                automatic.append(event_id)
            elif (
                event.get("event_type") == "metadata"
                and event.get("origin") == "automatic_policy"
                and event.get("state") == "planned"
            ):
                planned.append(event_id)
            elif event.get("state") == "stale" and event_id.startswith(
                ("effect_event_", "effect_plan_")
            ):
                stopped.append(event_id)
        try:
            return self._activity_page_notes_once(
                decisions, planned, unsent, automatic, stopped=stopped
            )
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error

    def _activity_page_notes_once(
        self,
        decisions: list[str],
        planned: list[str],
        unsent: tuple[str, ...] | list[str] = (),
        automatic: tuple[str, ...] | list[str] = (),
        *,
        stopped: tuple[str, ...] | list[str] = (),
    ) -> dict[str, str]:
        notes: dict[str, str] = {}
        if decisions:
            # The choice right before a valueless `matching_changed` row is
            # the one Book matching asked again (#1355, amendment 3). The
            # floor's note, below, wins over it.
            # A choice already written and verified stays in Audiobookshelf,
            # which its note says; the row's own state is the decision's
            # outcome, so the store decides it (#1355, amendment A1.1).
            rows = self._connection.execute(
                "SELECT event.event_id,EXISTS (SELECT 1 FROM field_effects effect "
                "WHERE effect.decision_id=decision.decision_id "
                "AND effect.state='verified') FROM human_decision_events event "
                "JOIN human_decisions decision ON decision.decision_id=event.decision_id "
                "JOIN current_review_packages current "
                "ON current.review_case_id=decision.review_case_id "
                "WHERE event.event_id IN ("
                + ",".join("?" for _ in decisions)
                # A pin or unpin row is neither the choice asked again nor
                # the row that asked (ADR-0085, Amendment 2).
                + ") AND decision.outcome NOT IN ('pin','unpin') "
                "AND (SELECT json_extract(later.document,'$.cause') "
                "FROM human_decisions later "
                "WHERE later.review_case_id=decision.review_case_id "
                "AND later.destination=decision.destination "
                "AND later.ordinal>decision.ordinal "
                "AND later.outcome NOT IN ('pin','unpin') "
                "ORDER BY later.ordinal LIMIT 1)='matching_changed'",
                decisions,
            ).fetchall()
            notes.update(
                (
                    row[0],
                    "asked_again_matching_written"
                    if row[1] == 1
                    else "asked_again_matching",
                )
                for row in rows
            )
            # The record's answer the work's current case asks again (or its
            # root, where it was carried) says why, as Attention and the case
            # page do, and not while Automatic's decision settles the field
            # (`asked_again_unsettled_sql`); it wins over Book matching's note
            # above (contract #2039 3.3). A carried row has no row of its own
            # (Q1). A cover asks only by the cover check's outcome (#2154).
            rows = self._connection.execute(
                "SELECT event.event_id,"
                + asked_again_reason_sql("asked", "current.review_case_id")
                + " FROM human_decision_events event "
                "JOIN human_decisions decision ON decision.decision_id=event.decision_id "
                "JOIN owner_field_answers asked "
                "ON asked.connection_name=decision.connection_name "
                "AND asked.library_name=decision.library_name "
                "AND asked.item_id=decision.item_id "
                "AND asked.destination=decision.destination "
                "JOIN current_review_packages current "
                "ON current.connection_name=asked.connection_name "
                "AND current.library_name=asked.library_name "
                "AND current.item_id=asked.item_id "
                "JOIN review_case_field_facts asked_field "
                "ON asked_field.review_case_id=current.review_case_id "
                "AND asked_field.destination=asked.destination "
                "JOIN review_cases asked_case "
                "ON asked_case.review_case_id=current.review_case_id "
                "WHERE (asked_field.has_owner_decision_actions=1 OR ("
                + lost_answer_sql("asked", "current.review_case_id")
                + " AND NOT "
                + result_ignored_sql("asked_case", "asked.destination")
                + ")) AND event.event_id IN ("
                + ",".join("?" for _ in decisions)
                + ") AND decision.decision_id="
                "COALESCE((SELECT asked_decision.carried_from FROM human_decisions "
                "asked_decision WHERE asked_decision.decision_id=asked.answer_id),"
                "asked.answer_id) AND "
                + asked_again_sql(
                    "asked", "current.review_case_id", "asked.destination"
                )
                + " AND "
                + asked_again_unsettled_sql(
                    "asked", "current.review_case_id", "asked.destination"
                ),
                decisions,
            ).fetchall()
            notes.update(
                (row[0], _ASKED_AGAIN_NOTES[row[1]])
                for row in rows
                if row[1] in _ASKED_AGAIN_NOTES
            )
        if planned:
            posture = self._connection.execute(
                "SELECT posture FROM metadata_policy_state WHERE singleton=1"
            ).fetchone()
            if posture is not None and posture[0] != AUTOMATIC_POSTURE:
                notes.update((event_id, "held_back") for event_id in planned)
        if unsent:
            # A row names its plan or one of the plan's events; the note holds
            # while the plan is ready and its case waits for the check, for its
            # work to be read with the current link, or for the work's newer
            # reading to be prepared (#2346). The link's note wins over the
            # others: the next read replaces the case they are about.
            rows = self._connection.execute(
                "SELECT candidate.event_id,CASE WHEN "
                + _LINK_UNREAD_EFFECT_SQL
                + " THEN 'waiting_for_link' WHEN "
                + _UNRECONCILED_EFFECT_SQL
                + " THEN 'waiting_for_check' WHEN "
                + _READING_REPLACED_EFFECT_SQL
                + " THEN 'waiting_for_preparation' END "
                "FROM (SELECT value AS event_id "
                "FROM json_each(?)) candidate JOIN field_effects effect "
                "ON effect.plan_id=COALESCE((SELECT recorded.plan_id "
                "FROM field_effect_events recorded "
                "WHERE recorded.event_id=candidate.event_id),candidate.event_id) "
                "WHERE effect.state IN ('planned','retryable') "
                "AND json_valid(effect.document)",
                (json.dumps(list(unsent)),),
            ).fetchall()
            # While Automatic is off nothing here is written until the owner
            # turns it on, so that note stays over preparation's (#2346).
            notes.update(
                (row[0], row[1])
                for row in rows
                if row[1] is not None
                and not (row[1] == "waiting_for_preparation" and row[0] in notes)
            )
        if automatic:
            rows = self._connection.execute(
                _HELD_AUTOMATIC_NOTE_SQL, (json.dumps(list(automatic)),) * 2
            ).fetchall()
            notes.update((row[0], "held") for row in rows)
        if stopped:
            # A stopped write's latest row says whether it is tried again or
            # waits for the owner's Try again, and a stopped cover that it
            # waits to be chosen again, while its decision and case are
            # current (#2245). The book link's note wins, as it does on an
            # unsent write: the next read replaces the case (#2246). A write
            # that would be tried again waits for preparation instead while
            # its work's newer reading is not prepared (#2346). A pair with
            # only its subtitle answered left its title unwritten (#2270).
            rows = self._connection.execute(
                "SELECT candidate.event_id,"
                + _RETRY_ROUNDS_SQL
                + ",effect.destination,"
                + _STOPPED_WRITE_BLOCKED_SQL
                + ","
                + _RETRY_ROOM_SQL
                + ","
                + _LINK_UNREAD_EFFECT_SQL
                + ","
                + _READING_REPLACED_EFFECT_SQL
                + ","
                + _STOPPED_WRITE_COMPANION_CURRENT_SQL
                + " FROM (SELECT value AS event_id FROM json_each(?)) candidate "
                "JOIN field_effects effect ON effect.plan_id=COALESCE((SELECT "
                "recorded.plan_id FROM field_effect_events recorded "
                "WHERE recorded.event_id=candidate.event_id),candidate.event_id) "
                "WHERE (("
                + _RETRIED_STALE_SQL
                + ") OR ("
                + _COVER_STOPPED_SQL
                + ")) AND "
                + _STOPPED_WRITE_OWN_CURRENT_SQL
                + " AND NOT EXISTS (SELECT 1 FROM field_effect_events recorded "
                "JOIN field_effect_events later ON later.plan_id=recorded.plan_id "
                "AND later.sequence>recorded.sequence "
                "WHERE recorded.event_id=candidate.event_id)",
                (json.dumps(list(stopped)),),
            ).fetchall()
            # A write that waits without a round, on a pause or a suspension,
            # is not said to be tried again within a day. One whose history
            # has no room for another round is not tried again at all.
            notes.update(
                (
                    row[0],
                    "waiting_for_link"
                    if row[5]
                    else "title_stopped"
                    if not row[7]
                    else "cover_stopped"
                    if row[2] == "cover"
                    else "retry_spent"
                    if not row[4]
                    else "retry_stopped"
                    if row[1] >= FIELD_EFFECT_RETRY_ROUNDS
                    else "waiting_for_preparation"
                    if row[6]
                    else "retry_waiting",
                )
                for row in rows
                if row[5]
                or not row[7]
                or row[2] == "cover"
                or not row[4]
                or row[1] >= FIELD_EFFECT_RETRY_ROUNDS
                or not row[3]
            )
        return notes

    def initialize_activity_facts(self) -> None:
        """Take every step the projector would, synchronously.

        The start-up check and its pending projection each take their bounded
        steps here, one read transaction apiece; steps stop once the store is
        serving, released, or its pending projection is no longer moving
        (#1225, ADR-0117). Every check step moves the check on through the
        stored rows without moving the version, so only checked steps count
        towards a stall.
        """
        with self._activity_page_cache_lock:
            store = self._activity_facts
            seen: object = None
            stalls = 0
            while store is not None and stalls < _ACTIVITY_CATCH_UP_STALLS:
                try:
                    self._retry_activity_busy(self._activity_fact_step)
                except FieldEffectError:
                    return
                head = self._activity_fact_status(store)
                if head is None or (head.checked and not head.pending):
                    return
                progress = (head.version, head.pending)
                stalls = stalls + 1 if head.checked and progress == seen else 0
                seen = progress

    def run_activity_fact_projector(
        self, stop: Event, admitted: Event | None = None
    ) -> None:
        """Keep this reader's facts caught up off the request path (#1231).

        It takes the bounded step a request would take, and only while the
        cache lock, the reader's admission and the readiness window are all
        free: it waits for none of them, so readiness, and a stop, wait at most
        for the one step in progress. A request takes the cache lock between
        steps and finishes any remainder itself. It also takes every step of
        a new generation's start-up check, which requests never take: until
        that check and its pending projection finish, requests serve the
        canonical path (ADR-0117). Once caught up, it takes the slices of
        the rolling sweep that requests owe, which they never wait for
        (#3069). The work is derived and idempotent, reads the application
        database only, and writes only the facts file.

        Given ``admitted``, it takes no step, and holds no read, until its
        generation is admitted: a long first read would otherwise hold the
        database across the Book matching alignment that admission commits
        first (#2122).
        """
        admission = self._admission
        code = "stopped"
        failure: str | None = None
        behind_since: float | None = None
        seen: object = None
        least: int | None = None
        stalls = 0
        self._activity_projecting = True
        try:
            with (
                nullcontext() if admission is None else admission.classify("background")
            ):
                while not stop.is_set():
                    pause = _ACTIVITY_PROJECTOR_POLL_SECONDS
                    owing = False
                    if admitted is not None and not admitted.is_set():
                        stop.wait(pause)
                        continue
                    try:
                        # Nothing is waited for: a request holding the cache
                        # lock or the reader's admission finishes its own
                        # work, so neither stop nor readiness waits it out.
                        # The decision to step needs only those two; the
                        # window is tried last and held for the step alone,
                        # whose own reads re-enter the turn already held.
                        held = self._activity_page_cache_lock.acquire(blocking=False)
                        lease = self._operation_lease()
                        try:
                            if not held or not lease.try_acquire():
                                pause = _ACTIVITY_PROJECTOR_GAP_SECONDS
                                head = None
                            else:
                                store = self._activity_facts
                                if store is None or stop.is_set():
                                    code = "stopped" if stop.is_set() else "released"
                                    return
                                head = self._activity_fact_status(store)
                                if head is None:
                                    code = "released"
                                    return
                                sweep: float | None = None
                                step = (
                                    not self._activity_fact_ready
                                    or not head.checked
                                    or bool(head.pending)
                                )
                                if not step:
                                    stamp = self._activity_fact_stamp
                                    # A stamp for another version steps
                                    # without reading the revision.
                                    revision = (
                                        self._activity_projection_revision()
                                        if stamp is not None
                                        and stamp[2] == head.version
                                        else None
                                    )
                                    if stamp is not None and stamp[0] == revision:
                                        behind_since = None
                                        if store.owed:
                                            step = True
                                            sweep = _ACTIVITY_PROJECTOR_SWEEP_SECONDS
                                    else:
                                        # Coalesce a run of commits into one
                                        # refresh once they pause or age.
                                        now = time.monotonic()
                                        if behind_since is None:
                                            behind_since = now
                                        step = (
                                            revision == seen
                                            or now - behind_since
                                            >= _ACTIVITY_PROJECTOR_COALESCE_SECONDS
                                        )
                                    seen = revision
                                if step and not self._readiness_window.acquire(
                                    blocking=False
                                ):
                                    pause = _ACTIVITY_PROJECTOR_GAP_SECONDS
                                    head = None
                                elif step:
                                    try:
                                        owed = store.owed
                                        if sweep is None:
                                            self._activity_fact_step()
                                        else:
                                            self._activity_fact_step(sweep)
                                    finally:
                                        self._readiness_window.release()
                                    behind_since = None
                                    head = self._activity_fact_status(store)
                                    # A sweep step that a held file stopped
                                    # waits for the next look.
                                    owing = store.owed > 0 and (
                                        sweep is None or store.owed < owed
                                    )
                        finally:
                            lease.release()
                            if held:
                                self._activity_page_cache_lock.release()
                        if head is not None and not head.checked:
                            # A start-up check grows what is pending as it
                            # goes; each of its steps follows the last.
                            least, stalls = None, 0
                            pause = _ACTIVITY_PROJECTOR_GAP_SECONDS
                        elif head is not None and head.pending:
                            # Steps that stop shrinking what is pending back off.
                            if least is not None and head.pending >= least:
                                stalls += 1
                            else:
                                least, stalls = head.pending, 0
                            if stalls < _ACTIVITY_CATCH_UP_STALLS:
                                pause = _ACTIVITY_PROJECTOR_GAP_SECONDS
                        elif head is not None:
                            least, stalls = None, 0
                            if owing:
                                pause = _ACTIVITY_PROJECTOR_GAP_SECONDS
                    except FieldEffectError:
                        pass
                    stop.wait(pause)
        except AdmissionClosedError:
            code = "admission_closed"
        except Exception as error:
            # Requests still catch up themselves; only the thread ends.
            code, failure = "unexpected", type(error).__name__
        finally:
            self._activity_projecting = False
            activity_projector_event(
                code,
                level="info" if failure is None else "warning",
                error=failure,
            )

    def _project_activity_facts(
        self, candidates: set[Candidate] | None
    ) -> dict[Candidate, ActivityFact]:
        """Render ``candidates``' facts, or every candidate's given None."""
        facts: dict[Candidate, ActivityFact] = {}
        # Bounded exact-document reuse of cases and outcomes exists only while
        # this composition or reprojection runs (#1218).
        self._reused_case = lru_cache(maxsize=256)(ReviewCase.from_json)
        self._reused_outcome = lru_cache(maxsize=256)(ShadowOutcomeSet.from_json)
        try:
            self._field_effect_activity_page_uncached(
                search="initialization",
                event_type="all",
                occurred_after=0,
                page=1,
                page_size=25,
                _collect=facts,
                _candidates=candidates,
            )
            return facts
        finally:
            self._reused_case = None
            self._reused_outcome = None

    @local_operation
    def _activity_fact_page(
        self,
        *,
        search: str | None,
        event_type: str,
        occurred_after: int,
        page: int,
        page_size: int,
    ) -> dict[str, object] | None:
        _validate_activity_query(search, event_type, occurred_after, page, page_size)
        store = self._activity_facts
        if store is None or not self._activity_fact_ready:
            return None
        transaction = self._transaction("activity_facts", deferred=True)
        try:
            transaction.begin()
            admitted = self._admit_activity_facts(store)
            if admitted is None:
                return None
            status, identity = admitted
            if not status.serving:
                if status.checked and status.pending and self._activity_fact_retry:
                    raise _ActivityFactsBehind
                return None
            assert status.version is not None
            # The count and the page are read in SQL at the admitted version;
            # a publication since then serves the canonical page instead.
            selected = store.page(
                status.version,
                search=search,
                event_type=event_type,
                occurred_after=occurred_after,
                page=page,
                page_size=page_size,
            )
            if selected is None:
                return None
            events, total, page, page_count = selected
            result: dict[str, object] = {
                "events": events,
                "report_documents": {},
                "current_waiting": self._activity_current_waiting(),
                "page": page,
                "page_count": page_count,
                "page_size": page_size,
                "total": total,
            }
            if identity != self._activity_database_identity():
                raise FieldEffectError("persistence")
            return result
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error
        finally:
            transaction.rollback()

    def _activity_fact_request_steps(self) -> None:
        """Before a request serves the canonical page, take bounded steps of
        this generation's unfinished facts for about
        ``_ACTIVITY_REQUEST_STEP_SECONDS``, at least one.

        A request holds the reader for its whole canonical read, and the
        projector only steps while the reader is free, so requests in a row
        would otherwise hold the build off for as long as they keep coming.
        Steps are taken as the projector takes them: under the cache lock,
        and only while the readiness window is free.
        """
        if self._activity_facts is None or self._activity_fact_ready:
            return
        with self._activity_page_cache_lock:
            if not self._readiness_window.acquire(blocking=False):
                return
            try:
                deadline = time.monotonic() + _ACTIVITY_REQUEST_STEP_SECONDS
                while True:
                    store = self._activity_facts
                    if store is None:
                        return
                    try:
                        self._activity_fact_step()
                    except FieldEffectError:
                        return
                    except AdmissionClosedError:
                        # Shutting down: the request fails as any other would.
                        raise
                    except Exception as error:
                        # As in the projector, an unexpected failure is logged
                        # without its values; this reader then serves the
                        # canonical path, and the request is served (ADR-0117).
                        self._activity_facts = None
                        activity_projector_event(
                            "unexpected", level="warning", error=type(error).__name__
                        )
                        return
                    head = self._activity_fact_status(store)
                    if (
                        head is None
                        or self._activity_fact_ready
                        or time.monotonic() >= deadline
                    ):
                        return
            finally:
                self._readiness_window.release()

    @local_operation
    def _activity_fact_step(self, sweep: float | None = None) -> None:
        """Take the next bounded step in its own read: one share of the
        start-up check, of the pending candidates or, given the seconds to
        ``sweep`` for, of the rolling sweep."""
        store = self._activity_facts
        if store is None:
            return
        transaction = self._transaction("activity_fact_step", deferred=True)
        try:
            transaction.begin()
            self._admit_activity_facts(store, step=True, scope=transaction, sweep=sweep)
        except sqlite3.Error as error:
            raise FieldEffectError("persistence") from error
        finally:
            transaction.rollback()

    def _admit_activity_facts(
        self,
        store: ActivityFactStore,
        *,
        step: bool = False,
        scope: TransactionScope | None = None,
        sweep: float | None = None,
    ) -> tuple[ActivityFactStatus, _ActivityDatabaseIdentity] | None:
        """Refresh ``store`` from this reader's open read snapshot.

        Returns the admitted status, which may still have candidates pending
        or not be this snapshot's to serve, or None when this reader must
        serve the canonical projection from now on. ``step`` lets an unchecked
        generation take the next step of its start-up check. Given the
        outermost ``scope`` of that read, which nothing reads after this, the
        store ends the read before it writes its file, so the file's commit
        holds off no writer of this database (#2518). An unchanged read owes
        its slice of the rolling sweep to a running projector, which passes
        the seconds to ``sweep`` for (#3069).
        """
        if sweep is None and not self._activity_projecting:
            sweep = math.inf
        self._connection.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
        revision = self._activity_projection_revision()
        identity = self._activity_database_identity()
        if self._connection.execute("PRAGMA query_only").fetchone() != (
            1,
        ) or self._connection.execute("PRAGMA schema_version").fetchone() != (
            self._activity_fact_schema,
        ):
            self._activity_facts = None
            self._activity_page_cache.clear()
            self._activity_page_cache_bytes = 0
            return None
        prior = self._activity_fact_stamp
        if prior is not None and prior[0] == revision and prior[1] != identity:
            raise FieldEffectError("persistence")
        released: list[FieldEffectError | None] = []

        def release() -> None:
            # The bytes are compared while the read still holds writers off,
            # as they are below when the read stays open.
            failure: FieldEffectError | None = None
            try:
                if identity != self._activity_database_identity():
                    failure = FieldEffectError("persistence")
            except FieldEffectError as error:
                failure = error
            self._connection.rollback()
            released.append(failure)

        head = store.status(self._activity_fact_borrower)
        current = (
            head is not None
            and head.checked
            and prior == (revision, identity, head.version)
        )
        try:
            # A new borrower generation is checked against every row first;
            # an unchanged revision advances the re-verification sweep.
            status = store.refresh(
                self._connection,
                self._project_activity_facts,
                self._activity_fact_borrower,
                unchanged=head.version if current and head is not None else None,
                step=step,
                release=None if scope is None or scope.nested else release,
                sweep=sweep,
            )
        except (
            FieldEffectError,
            MetadataReportError,
            ValueError,
            TypeError,
            KeyError,
            RecursionError,
            sqlite3.OperationalError,
        ) as error:
            if isinstance(error, sqlite3.OperationalError) and not (
                getattr(error, "sqlite_errorcode", None) is None
                and str(error).startswith("Could not decode to UTF-8 column ")
            ):
                raise
            # Full initialization must not broaden a normal page's
            # candidate validation. Malformed unrelated history uses
            # the original query-scoped canonical path.
            self._activity_facts = None
            self._activity_page_cache.clear()
            self._activity_page_cache_bytes = 0
            return None
        if status is None:
            self._activity_facts = None
            return None
        if released:
            if released[0] is not None:
                raise released[0]
        elif identity != self._activity_database_identity():
            raise FieldEffectError("persistence")
        if status.checked and status.current:
            assert status.version is not None
            # Witnesses admitted at this revision, pending or complete, are
            # reused by the next read only while the revision and file stay.
            self._activity_fact_stamp = revision, identity, status.version
            if not status.pending:
                self._activity_fact_ready = True
        return status, identity

    def _field_effect_activity_page_once(
        self,
        *,
        search: str | None,
        stopped_in: tuple[tuple[str, str], ...] | None = None,
        event_type: str,
        occurred_after: int,
        page: int,
        page_size: int,
    ) -> dict[str, object]:
        """Return a bounded page, reusing only an exact-current projection."""
        if stopped_in is not None:
            # Being stopped for the owner depends on today's case, authority
            # and configured libraries. History facts cannot stand in for it.
            return self._field_effect_activity_page_uncached(
                search=search,
                stopped_in=stopped_in,
                event_type=event_type,
                occurred_after=occurred_after,
                page=page,
                page_size=page_size,
            )[0]
        if self._activity_facts is not None:
            self._activity_fact_request_steps()
            result = self._activity_fact_page(
                search=search,
                event_type=event_type,
                occurred_after=occurred_after,
                page=page,
                page_size=page_size,
            )
            if result is not None:
                return result
        key = (search, event_type, page, page_size)
        with self._activity_page_cache_lock:
            cached = self._activity_page_cache.get(key)
            if cached is not None:
                current = self._activity_projection_revision()
                cached_cutoff, oldest_included = cached[1:3]
                if (
                    cached[0] == current
                    and cached[5] != self._activity_database_identity()
                ):
                    # A normal commit can land between the revision and file
                    # samples. Recheck only this changed-file path: a newer SQL
                    # revision is a cache miss, while unchanged counters prove
                    # the bytes changed outside SQLite and must fail closed.
                    refreshed = self._activity_projection_revision()
                    if refreshed == current:
                        raise FieldEffectError("persistence")
                    current = refreshed
                if (
                    cached[0] == current
                    and occurred_after >= cached_cutoff
                    and (oldest_included is None or occurred_after <= oldest_included)
                ):
                    return deepcopy(cached[4])
            result, revision, oldest_included, database_identity = (
                self._field_effect_activity_page_uncached(
                    search=search,
                    event_type=event_type,
                    occurred_after=occurred_after,
                    page=page,
                    page_size=page_size,
                )
            )
            report_documents = cast("dict[str, str]", result["report_documents"])
            retained_bytes = sum(
                len(document.encode("utf-8")) for document in report_documents.values()
            )
            replaced = self._activity_page_cache.pop(key, None)
            if replaced is not None:
                self._activity_page_cache_bytes -= replaced[3]
            if retained_bytes <= _ACTIVITY_PAGE_CACHE_MAX_BYTES:
                while self._activity_page_cache and (
                    len(self._activity_page_cache) >= 2
                    or self._activity_page_cache_bytes + retained_bytes
                    > _ACTIVITY_PAGE_CACHE_MAX_BYTES
                ):
                    evicted = self._activity_page_cache.pop(
                        next(iter(self._activity_page_cache))
                    )
                    self._activity_page_cache_bytes -= evicted[3]
                self._activity_page_cache[key] = (
                    revision,
                    occurred_after,
                    oldest_included,
                    retained_bytes,
                    deepcopy(
                        {
                            key: value
                            for key, value in result.items()
                            if key != "validated_reports"
                        }
                    ),
                    database_identity,
                )
                self._activity_page_cache_bytes += retained_bytes
            return result

    @local_operation
    def _field_effect_activity_page_uncached(
        self,
        *,
        search: str | None,
        stopped_in: tuple[tuple[str, str], ...] | None = None,
        event_type: str,
        occurred_after: int,
        page: int,
        page_size: int,
        _collect: dict[Candidate, ActivityFact] | None = None,
        _candidates: set[Candidate] | None = None,
    ) -> tuple[
        dict[str, object],
        tuple[int, int],
        int | None,
        _ActivityDatabaseIdentity,
    ]:
        """Return one exact, bounded page from the durable owner activity ledgers."""
        _validate_activity_query(search, event_type, occurred_after, page, page_size)
        stopped_libraries = _configured_libraries(stopped_in)
        document_limit = 12_582_912
        scalar_limit = 512
        # The selected page and its joined report documents are validated
        # below.  Do not rescan every historical document on each poll: that
        # makes a bounded page read proportional to the whole durable corpus.
        transaction = self._transaction("field_effect_activity_page", deferred=True)
        try:
            transaction.begin()
            # Establish the SQLite snapshot before sampling the file identity.
            # A normal writer cannot commit while the resulting SHARED lock is
            # held, while an out-of-band byte write still changes the kernel
            # identity and is refused below.
            self._connection.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
            database_identity = self._activity_database_identity()
        except sqlite3.Error as error:
            transaction.rollback()
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise
        where = ["occurred_at>=?"]
        parameters: list[object] = [occurred_after]
        if event_type != "all":
            where.append("event_type=?")
            parameters.append(event_type)
        if stopped_libraries is not None:
            # Rank only the latest event of the plans the status counts,
            # applying the same restriction before search and pagination.
            where.append(
                "source_kind='field_effect' AND change_id IN (SELECT effect.plan_id"
                + _CONFIGURED_OWNER_ACTION_FROM_SQL
                + ")"
            )
            parameters.extend([stopped_libraries, stopped_libraries])
        predicate = " AND ".join(where)

        try:
            # A witnessed identity holding a NUL is left to the canonical path.
            if _candidates is not None and any(
                "\x00" in identity for _, identity in _candidates
            ):
                raise FieldEffectError("persistence")
            if search is None:
                rows, total, page_count, selected_page, oldest_included = (
                    self._activity_ledger_page(predicate, parameters, page, page_size)
                )
                projected_events, report_documents, validated_reports = (
                    self._project_activity_rows(
                        rows,
                        document_limit=document_limit,
                        scalar_limit=scalar_limit,
                        searched=False,
                    )
                )
            else:
                # Searching is allowed to scan the selected immutable corpus.
                # It renders and validates each row below before deciding a
                # match, rather than indexing raw JSON or consulting current
                # library state.
                (
                    projected_events,
                    report_documents,
                    total,
                    page_count,
                    selected_page,
                    oldest_included,
                ) = self._activity_search_page(
                    predicate,
                    parameters,
                    search=search,
                    page=page,
                    page_size=page_size,
                    document_limit=document_limit,
                    scalar_limit=scalar_limit,
                    collect=_collect,
                    candidates=_candidates,
                )
            waiting = self._activity_current_waiting()
            result = {
                "events": projected_events,
                "page": selected_page,
                "page_count": page_count,
                "page_size": page_size,
                "report_documents": report_documents,
                "current_waiting": waiting,
                "total": total,
            }
            if search is None:
                result["validated_reports"] = validated_reports
            revision = self._activity_projection_revision()
            if database_identity != self._activity_database_identity():
                raise FieldEffectError("persistence")
            transaction.commit()
            return result, revision, oldest_included, database_identity
        except (
            json.JSONDecodeError,
            RecursionError,
            sqlite3.Error,
            TypeError,
            ValueError,
        ) as error:
            transaction.rollback()
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    def _activity_ledger_page(
        self,
        predicate: str,
        parameters: list[object],
        page: int,
        page_size: int,
    ) -> tuple[list[tuple[Any, ...]], int, int, int, int | None]:
        """Select one non-search page with its total and oldest included time."""
        try:
            keys, total, oldest_included = self._ranked_ledger_page(
                predicate, parameters, page, page_size
            )
        except _UnrankedKey:
            keys, total, oldest_included = self._sorted_ledger_page(
                predicate, parameters, page, page_size
            )
        page_count = max(1, (total + page_size - 1) // page_size)
        rows = self._activity_rows(keys, guarded=False) if keys else []
        return rows, total, page_count, min(page, page_count), oldest_included

    def _activity_key_scan(
        self, predicate: str, parameters: list[object]
    ) -> sqlite3.Cursor:
        """The selected keys in the order SQLite reads them, sorting nothing."""
        return self._connection.execute(
            _activity_keys(predicate) + _ACTIVITY_KEY_SCAN, parameters
        )

    def _ranked_ledger_page(
        self,
        predicate: str,
        parameters: list[object],
        page: int,
        page_size: int,
    ) -> tuple[list[tuple[str, str]], int, int | None]:
        """Place one page's keys without ordering the history in SQLite.

        A sort of every key spills the history into the container's 64 MiB
        temp space (#2613). The keys are read unordered instead, and only the
        page's keys, the last page's and, for a deep page, every key's time
        are kept in memory. A deep page is read again between its times.
        """
        window: _RankedWindow[tuple[_RankedKey]] = _RankedWindow(
            (page - 1) * page_size, page_size, _HELD_ACTIVITY_KEYS
        )
        with closing(self._activity_key_scan(predicate, parameters)) as scan:
            keys = window.take((key,) for key in _ranked_keys(scan))
        # The oldest included time is the last key's, as the whole union
        # orders it; anything but an integer there refuses the ledger.
        oldest_included = None if window.last is None else -window.last[0][0]
        if window.total and type(oldest_included) is not int:
            raise FieldEffectError("persistence")
        if page > window.page_count():
            keys = window.final_page()
        elif window.total and not window.held:
            newest, oldest, newer = window.page_times()
            narrowed: _RankedWindow[tuple[_RankedKey]] = _RankedWindow(
                window.offset - newer, page_size, _HELD_ACTIVITY_KEYS, held=True
            )
            with closing(
                self._activity_key_scan(
                    predicate + " AND occurred_at<=? AND occurred_at>=?",
                    [*parameters, newest, oldest],
                )
            ) as scan:
                keys = narrowed.take((key,) for key in _ranked_keys(scan))
        return (
            [_activity_key(key) for (key,) in keys],
            window.total,
            cast(int | None, oldest_included),
        )

    def _sorted_ledger_page(
        self,
        predicate: str,
        parameters: list[object],
        page: int,
        page_size: int,
    ) -> tuple[list[tuple[Any, ...]], int, int | None]:
        """Select one page by SQLite's own order, for keys only it can place.

        One window over the ordered keys finds the count, the oldest time and
        the page's identities. An out-of-range page is a rare second pass:
        only the total says which page is the last.
        """

        def select(page: int) -> tuple[list[tuple[Any, ...]], int, int | None]:
            # Every selected row carries the count and the last key's time,
            # the oldest included; a page past the end selects no row, so it
            # reads them from the first.
            statement = (
                _activity_keys(predicate)
                + "SELECT count(*) OVER whole,last_value(CASE WHEN "
                "typeof(occurred_at)='integer' THEN occurred_at END) OVER whole,"
                "source_kind,change_id FROM activity_keys WINDOW whole AS ("
                + _ACTIVITY_KEY_ORDER.strip()
                + " ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING)"
                + _ACTIVITY_KEY_ORDER
                + " LIMIT ? OFFSET ?"
            )
            rows = self._connection.execute(
                statement, (*parameters, page_size, (page - 1) * page_size)
            ).fetchall()
            keys = [(row[2], row[3]) for row in rows]
            if not rows and page > 1:
                rows = self._connection.execute(
                    statement, (*parameters, 1, 0)
                ).fetchall()
            total, oldest_included = (rows[0][0], rows[0][1]) if rows else (0, None)
            if total and type(oldest_included) is not int:
                raise FieldEffectError("persistence")
            return keys, total, oldest_included

        keys, total, oldest_included = select(page)
        page_count = max(1, (total + page_size - 1) // page_size)
        if total and page > page_count:
            keys, _, _ = select(page_count)
        return keys, total, oldest_included

    def _activity_rows(
        self, keys: list[tuple[Any, ...]], *, guarded: bool
    ) -> list[tuple[Any, ...]]:
        """Read the full-width row of each selected key, in the keys' order."""
        requested, parameters = _requested_activity(keys)
        projection = _activity_projection(
            requested, _activity_events(scoped=True, guarded=guarded)
        )
        predicate = " WHERE " + _REQUESTED_ACTIVITY_PREDICATE
        rows = self._connection.execute(
            projection + _ACTIVITY_SELECT + predicate + _ACTIVITY_ORDER
            if guarded
            else projection
            + _SELECTED_ACTIVITY_PROJECTION
            + _ACTIVITY_SELECT.replace(
                " FROM activity_events", ",report_target FROM activity_events"
            )
            + predicate
            + ") SELECT "
            + _restored_activity_columns()
            + _RESTORED_ACTIVITY_PROJECTION,
            parameters,
        ).fetchall()
        # Both reads rank whole partitions of one snapshot, so anything but the
        # selected rows in their order is a ledger this read cannot trust.
        if [
            (row[13], row[15] if row[13] == "field_effect" else row[0]) for row in rows
        ] != keys:
            raise FieldEffectError("persistence")
        return rows

    def _searched_activity_batches(
        self, predicate: str, parameters: list[object]
    ) -> Iterator[list[tuple[Any, ...]]]:
        """Stream the history newest first, ordering only its keys."""
        keys = self._connection.execute(
            _activity_keys(predicate)
            + "SELECT source_kind,change_id FROM activity_keys"
            + _ACTIVITY_KEY_ORDER,
            parameters,
        )
        while selected := keys.fetchmany(64):
            yield self._activity_rows(selected, guarded=True)

    def _collected_activity_batches(
        self,
        predicate: str,
        parameters: list[object],
        candidates: set[Candidate] | None,
    ) -> Iterator[list[tuple[Any, ...]]]:
        """Stream the rows of ``candidates``, or of the whole history."""
        requested, named = (
            ("", []) if candidates is None else _requested_activity(sorted(candidates))
        )
        cursor = self._connection.execute(
            _activity_projection(requested, _activity_events(scoped=bool(requested)))
            + _SELECTED_ACTIVITY_PROJECTION
            + _ACTIVITY_SELECT.replace(
                " FROM activity_events", ",report_target FROM activity_events"
            )
            + " WHERE "
            + predicate
            + (" AND " + _REQUESTED_ACTIVITY_PREDICATE if requested else "")
            + ") SELECT "
            + _restored_activity_columns()
            # Rows sharing a report reach the bounded parser reuse together;
            # the fact store orders the facts.
            + _RESTORED_ACTIVITY_PROJECTION.replace(
                "ORDER BY ", "ORDER BY event.report_id,"
            ),
            (*named, *parameters),
        )
        while batch := cursor.fetchmany(64):
            yield batch

    def _searched_events(
        self,
        rows: list[tuple[Any, ...]],
        search: str,
        document_limit: int,
        scalar_limit: int,
    ) -> list[tuple[dict[str, object], str | None] | None]:
        """Each row's event and report document if it matches, else None."""
        events, documents, reports = self._project_activity_rows(
            rows,
            document_limit=document_limit,
            scalar_limit=scalar_limit,
            searched=True,
        )
        found: list[tuple[dict[str, object], str | None] | None] = []
        for event in events:
            report_id = event.get("report_id")
            named = type(report_id) is str
            if search not in activity_search_text(
                event, reports.get(cast(str, report_id)) if named else None
            ):
                found.append(None)
                continue
            if type(event.get("occurred_at")) is not int:
                raise FieldEffectError("persistence")
            found.append(
                (event, documents.get(cast(str, report_id)) if named else None)
            )
        return found

    def _ranked_search_page(
        self,
        predicate: str,
        parameters: list[object],
        *,
        search: str,
        page: int,
        page_size: int,
        document_limit: int,
        scalar_limit: int,
    ) -> tuple[list[dict[str, object]], dict[str, str], int, int, int, int | None]:
        """Render and match the corpus in the order SQLite reads it.

        Every row is rendered either way, so the order only decides which
        matches a page shows; `_RankedWindow` places them, with what they
        rendered, as `_ranked_ledger_page` places keys (#2613).
        """
        oldest_included: int | None = None
        Match: TypeAlias = tuple[_RankedKey, tuple[dict[str, object], str | None]]

        def matched(predicate: str, parameters: list[object]) -> Iterator[Match]:
            nonlocal oldest_included
            with closing(self._activity_key_scan(predicate, parameters)) as scan:
                ranked = _ranked_keys(scan)
                # Each batch is read in the ledger's order, as `_activity_rows`
                # checks it.
                while batch := sorted(islice(ranked, 64)):
                    rows = self._activity_rows(
                        [_activity_key(key) for key in batch], guarded=True
                    )
                    for key, retained in zip(
                        batch,
                        self._searched_events(
                            rows, search, document_limit, scalar_limit
                        ),
                        strict=True,
                    ):
                        if retained is not None:
                            occurred_at = cast(int, retained[0]["occurred_at"])
                            oldest_included = (
                                occurred_at
                                if oldest_included is None
                                else min(oldest_included, occurred_at)
                            )
                            yield key, retained

        window: _RankedWindow[Match] = _RankedWindow(
            (page - 1) * page_size, page_size, _HELD_SEARCH_MATCHES
        )
        shown = window.take(matched(predicate, parameters))
        page_count = window.page_count()
        if page > page_count:
            shown = window.final_page()
        elif window.total and not window.held:
            newest, oldest, newer = window.page_times()
            narrowed: _RankedWindow[Match] = _RankedWindow(
                window.offset - newer, page_size, _HELD_SEARCH_MATCHES, held=True
            )
            shown = narrowed.take(
                matched(
                    predicate + " AND occurred_at<=? AND occurred_at>=?",
                    [*parameters, newest, oldest],
                )
            )
        return (
            [event for _, (event, _) in shown],
            {
                cast(str, event["report_id"]): document
                for _, (event, document) in shown
                if type(event.get("report_id")) is str and document is not None
            },
            window.total,
            page_count,
            min(page, page_count),
            oldest_included,
        )

    def _activity_search_page(
        self,
        predicate: str,
        parameters: list[object],
        *,
        search: str,
        page: int,
        page_size: int,
        document_limit: int,
        scalar_limit: int,
        collect: dict[Candidate, ActivityFact] | None,
        candidates: set[Candidate] | None,
    ) -> tuple[list[dict[str, object]], dict[str, str], int, int, int, int | None]:
        """Stream, render and match the corpus, or collect its facts."""
        if collect is None:
            try:
                return self._ranked_search_page(
                    predicate,
                    parameters,
                    search=search,
                    page=page,
                    page_size=page_size,
                    document_limit=document_limit,
                    scalar_limit=scalar_limit,
                )
            except _UnrankedKey:
                pass
        oldest_included: int | None = None
        matched: list[tuple[dict[str, object], str | None]] = []
        trailing: deque[tuple[dict[str, object], str | None]] = deque(maxlen=page_size)
        matched_count = 0
        batches = (
            self._searched_activity_batches(predicate, parameters)
            if collect is None
            else self._collected_activity_batches(predicate, parameters, candidates)
        )
        for batch in batches:
            if collect is None:
                for retained in self._searched_events(
                    batch, search, document_limit, scalar_limit
                ):
                    if retained is None:
                        continue
                    occurred_at = cast(int, retained[0]["occurred_at"])
                    oldest_included = (
                        occurred_at
                        if oldest_included is None
                        else min(oldest_included, occurred_at)
                    )
                    if (page - 1) * page_size <= matched_count < page * page_size:
                        matched.append(retained)
                    trailing.append(retained)
                    matched_count += 1
                continue
            batch_events, _, reports = self._project_activity_rows(
                batch,
                document_limit=document_limit,
                scalar_limit=scalar_limit,
                searched=True,
            )
            for source_row, event in zip(batch, batch_events, strict=True):
                report_id = event.get("report_id")
                report = reports.get(report_id) if type(report_id) is str else None
                if collect is not None:
                    candidate = (
                        source_row[13],
                        source_row[15]
                        if source_row[13] == "field_effect"
                        else source_row[0],
                    )
                    fact = ActivityFact(
                        ReadableActivityEvent.compose(event, report),
                        activity_search_text(event, report),
                        cast(int, event["occurred_at"]),
                        cast(str, event["event_type"]),
                        cast(str, event["event_id"]),
                    )
                    collect[candidate] = fact
        total = matched_count
        page_count = max(1, (total + page_size - 1) // page_size)
        selected_page = min(page, page_count)
        final_page_size = total % page_size or page_size
        selected = (
            matched if selected_page == page else list(trailing)[-final_page_size:]
        )
        projected_events = [event for event, _ in selected]
        report_documents = {
            cast(str, event["report_id"]): document
            for event, document in selected
            if type(event.get("report_id")) is str and document is not None
        }
        return (
            projected_events,
            report_documents,
            total,
            page_count,
            selected_page,
            oldest_included,
        )

    def _activity_current_waiting(self) -> dict[str, object] | None:
        document_limit = 12_582_912
        scalar_limit = 512

        def waiting_scalar(value: object, *, nullable: bool = False) -> str | None:
            if value is None and nullable:
                return None
            if type(value) is not str or not value or len(value) > scalar_limit:
                raise FieldEffectError("persistence")
            return value

        waiting = self._connection.execute(
            "SELECT effect.connection_name,effect.destination,effect.library_name,effect.work_id,effect.state,"
            "COALESCE(human_review.report_id,automatic_review.report_id,cover_review.report_id,description_review.report_id) FROM field_effects effect "
            "LEFT JOIN human_decisions human ON human.decision_id=effect.decision_id "
            "LEFT JOIN review_cases human_review ON human_review.review_case_id=human.review_case_id "
            "LEFT JOIN automatic_decisions automatic ON automatic.decision_id=effect.decision_id "
            "LEFT JOIN review_cases automatic_review ON automatic_review.review_case_id=automatic.review_case_id "
            "LEFT JOIN automatic_cover_selections cover_selection ON cover_selection.decision_id=effect.decision_id "
            "LEFT JOIN cover_considerations cover_consideration ON cover_consideration.consideration_id=cover_selection.consideration_id "
            "LEFT JOIN review_cases cover_review ON cover_review.review_case_id=cover_consideration.review_case_id "
            "LEFT JOIN owner_authored_descriptions owner_description ON owner_description.decision_id=effect.decision_id "
            "LEFT JOIN automatic_description_decisions automatic_description ON automatic_description.decision_id=effect.decision_id "
            "LEFT JOIN review_cases description_review ON description_review.review_case_id=COALESCE(owner_description.review_case_id,automatic_description.review_case_id) "
            "WHERE effect.state IN "
            + _FIELD_EFFECT_WAITING_STATES_SQL
            + " AND "
            + _FIELD_EFFECT_NOT_DEFERRED_SQL
            + " ORDER BY effect.updated_at DESC,effect.plan_id DESC LIMIT 1"
        ).fetchone()
        waiting_title = "Recorded work"
        if waiting is not None:
            for value in waiting[:5]:
                waiting_scalar(value)
            waiting_report_id = waiting_scalar(waiting[5], nullable=True)
            if waiting_report_id is not None:
                waiting_report_row = self._connection.execute(
                    "SELECT report_id,connection_name,library_name,item_id,file_identity,content_digest,schema_version,document_digest,document "
                    "FROM metadata_reports WHERE report_id=?",
                    (waiting_report_id,),
                ).fetchone()
                if (
                    waiting_report_row is None
                    or type(waiting_report_row[8]) is not str
                    or not 2
                    <= len(waiting_report_row[8].encode("utf-8"))
                    <= document_limit
                ):
                    raise FieldEffectError("persistence")
                try:
                    waiting_report_document = _validate_report_row(waiting_report_row)
                    waiting_report = MetadataReport.from_json(waiting_report_document)
                except (MetadataReportError, ReportValueError) as error:
                    raise FieldEffectError("persistence") from error
                if (
                    waiting_report.target.connection != waiting[0]
                    or waiting_report.target.library != waiting[2]
                    or waiting_report.target.item != waiting[3]
                ):
                    raise FieldEffectError("persistence")
                waiting_title = waiting_report.target.current_title or "Untitled"
        return (
            None
            if waiting is None
            else {
                "destination": waiting[1],
                "library": waiting[2],
                "work_id": waiting[3],
                "state": waiting[4],
                "work_label": waiting_title,
            }
        )

    def field_effect_activity_transitions(
        self, event_id: str, after_sequence: int | None = None, limit: int = 20
    ) -> tuple[dict[str, object], ...]:
        """Return the bounded immutable lifecycle for one grouped effect row."""
        if (
            type(event_id) is not str
            or not event_id
            or len(event_id) > 128
            or (
                after_sequence is not None
                and (type(after_sequence) is not int or after_sequence < 1)
            )
            or limit not in {10, 20}
        ):
            raise FieldEffectError("invalid_activity_query")
        return self._retry_activity_busy(
            lambda: self._field_effect_activity_transitions_once(
                event_id, after_sequence, limit
            )
        )

    @local_operation
    def _field_effect_activity_transitions_once(
        self, event_id: str, after_sequence: int | None, limit: int
    ) -> tuple[dict[str, object], ...]:
        transaction = self._transaction(
            "field_effect_activity_transitions", deferred=True
        )
        try:
            transaction.begin()
            row = self._connection.execute(
                "SELECT plan_id FROM field_effect_events WHERE event_id=? "
                "UNION SELECT plan_id FROM field_effects WHERE plan_id=?",
                (event_id, event_id),
            ).fetchone()
            if row is None:
                transaction.commit()
                return ()
            documents = self._field_effect_event_documents(row[0])
            transitions = tuple(json.loads(document) for document in documents)
            if any(
                type(item) is not dict
                or type(item.get("event_id")) is not str
                or type(item.get("occurred_at")) is not int
                or type(item.get("state")) is not str
                or type(item.get("sequence")) is not int
                or (
                    item.get("failure") is not None and type(item["failure"]) is not str
                )
                for item in transitions
            ):
                raise FieldEffectError("persistence")
            result = tuple(
                {
                    "event_id": item["event_id"],
                    "occurred_at": item["occurred_at"],
                    "state": item["state"],
                    "sequence": item["sequence"],
                    # A stale reads as waiting only for a lost connection, so
                    # each transition carries its own failure (#1402).
                    "failure": item.get("failure"),
                }
                for item in transitions
                if after_sequence is None or item["sequence"] > after_sequence
            )[: limit + 1]
            transaction.commit()
            return result
        except (
            FieldEffectError,
            json.JSONDecodeError,
            RecursionError,
            sqlite3.Error,
            TypeError,
            ValueError,
        ) as error:
            transaction.rollback()
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def claim_field_effect(
        self, plan_id: str, expected_state: str, claim_token: str, claimed_at: int
    ) -> FieldEffectOperation:
        transaction = self._transaction("claim_field_effect")
        try:
            transaction.begin()
            if self._connection.execute(
                "SELECT paused FROM field_effect_control WHERE singleton=1"
            ).fetchone() != (0,):
                raise FieldEffectError("paused")
            row = self._connection.execute(
                "SELECT document,state FROM field_effects WHERE plan_id=?", (plan_id,)
            ).fetchone()
            if row is None or row[1] != expected_state:
                raise FieldEffectError("claim_conflict")
            # An owner write, or a description or genre list Automatic fills
            # (#2899), waits unclaimed while its case waits for its Book
            # matching check, even when the check began after the pre-claim
            # guards ran (#1355, S10). So does any write once its
            # work's book link changed (#2246), and a change Automatic
            # decided once its work was read again (#2325).
            if self._connection.execute(
                "SELECT 1 FROM field_effects effect WHERE plan_id=? "
                "AND json_valid(effect.document) AND ("
                + _UNRECONCILED_EFFECT_SQL
                + " OR "
                + _LINK_UNREAD_EFFECT_SQL
                + " OR "
                + _READING_REPLACED_EFFECT_SQL
                + ")",
                (plan_id,),
            ).fetchone():
                raise FieldEffectError("deferred")
            persisted = FieldEffectOperation.from_json(row[0])
            for member in (persisted.plan, persisted.plan.subtitle_plan()):
                if member is None:
                    continue
                if (
                    self.field_effect_capability_suspension(
                        member.connection, member.destination
                    )
                    is not None
                ):
                    raise FieldEffectError("capability")
                if self._connection.execute(
                    "SELECT current FROM field_effect_authorities WHERE decision_id=?",
                    (member.authority.decision_id,),
                ).fetchone() != (1,):
                    raise FieldEffectError("authority")
                if self._connection.execute(
                    "SELECT current FROM field_effect_consents WHERE consent_id=?",
                    (member.consent.consent_id,),
                ).fetchone() != (1,):
                    raise FieldEffectError("consent")
                if member.consent.envelope_identity != self._consent_envelope_identity(
                    member.library
                ) or consent_library_changed(
                    self._connection,
                    self._consent_library_ids(),
                    member.connection,
                    member.library,
                ):
                    raise FieldEffectError("consent")
                # Startup binds a permission an earlier build kept; this
                # binds one it could not, at its first write (#2418).
                bind_consent_library(
                    self._connection,
                    self._consent_library_ids(),
                    member.connection,
                    member.library,
                    claimed_at,
                    granted=False,
                )
                authority = member.authority
                if authority.source == "persisted_review_case":
                    self._require_review_case_authority(member, authority)
                if (
                    member.destination == "cover"
                    and authority.source == "persisted_review_case"
                    and not self._authority_is_current(authority)
                ):
                    raise FieldEffectError("authority")
                if persisted.plan.subtitle_companion is not None:
                    decision_row = self._connection.execute(
                        "SELECT document FROM automatic_decisions WHERE decision_id=?",
                        (member.authority.decision_id,),
                    ).fetchone()
                    if decision_row is None or not self._authority_is_current(
                        member.authority
                    ):
                        raise FieldEffectError("authority")
                    paired_source = self._authority_source(
                        AutomaticDecision.from_json(decision_row[0])
                    )
                    if (
                        paired_source["paired_bundle_id"]
                        != persisted.plan.subtitle_companion.bundle_id
                        or paired_source["pre_value"] != member.pre_value
                        or project_decision_value(
                            member.destination, paired_source["decision_value"]
                        )
                        != member.desired_value
                        or paired_source["target_version"] != member.target_version
                        or cast(tuple[str, ...], paired_source["dependency_digests"])
                        != member.dependency_digests
                    ):
                        raise FieldEffectError("authority_binding")
            operation = persisted.transition(
                "claimed", at=claimed_at, claim_token=claim_token
            )
            self._update_field_effect(operation, expected_state)
            self._record_field_effect_event(operation, "claimed", operation.updated_at)
            transaction.commit()
            return operation
        except (sqlite3.Error, FieldEffectError) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    def _require_review_case_authority(
        self, member: FieldEffectPlan, authority: EffectAuthority
    ) -> None:
        """Check one claimed member's persisted-review-case authority still holds."""
        try:
            case_envelope = json.loads(self.get_review_case(authority.review_case_id))
            case = case_envelope["case"]
            target = case["target"]
        except (
            MetadataReportError,
            KeyError,
            TypeError,
            json.JSONDecodeError,
        ) as error:
            raise FieldEffectError("authority") from error
        if (
            case_envelope.get("current") is not True
            or not self._review_case_accepts_authority(authority.review_case_id)
            or case.get("target_fingerprint") != authority.target_fingerprint
            or (
                target.get("connection"),
                target.get("library"),
                target.get("item"),
            )
            != (
                member.connection,
                member.library,
                member.work_id,
            )
        ):
            raise FieldEffectError("authority")
        authored_row = self._connection.execute(
            _authored_description_sql(
                "SELECT document FROM {table} WHERE decision_id=?"
            ),
            (authority.decision_id,) * 2,
        ).fetchone()
        if authored_row is not None:
            from mechanical_librarian.application.field_effects import (
                authority_from_decision,
            )

            authored = AuthoredDescriptionDecision.from_json(authored_row[0])
            projected = authority_from_decision(authored)
            source = self._authority_source(authored)
            if (
                projected is None
                or source["source"] != "persisted_review_case"
                or replace(projected, source="persisted_review_case") != authority
            ):
                raise FieldEffectError("authority")
        else:
            if authority.origin == "human":
                decision = self._connection.execute(
                    "SELECT document FROM human_decisions WHERE decision_id=? "
                    "AND review_case_id=? AND destination=?",
                    (
                        authority.decision_id,
                        authority.review_case_id,
                        member.destination,
                    ),
                ).fetchone()
            else:
                decision = self._connection.execute(
                    "SELECT document FROM automatic_decisions WHERE decision_id=? "
                    "AND review_case_id=? AND destination=? UNION ALL "
                    "SELECT json_extract(selection.document,'$.decision_document') "
                    "FROM automatic_cover_pointers current "
                    "JOIN automatic_cover_selections selection "
                    "ON selection.selection_id=current.selection_id "
                    "WHERE selection.decision_id=? "
                    "AND ?='cover'",
                    (
                        authority.decision_id,
                        authority.review_case_id,
                        member.destination,
                        authority.decision_id,
                        member.destination,
                    ),
                ).fetchone()
            if (
                decision is None
                or json.loads(decision[0]).get("target_fingerprint")
                != authority.target_fingerprint
            ):
                raise FieldEffectError("authority")
            if authority.origin == "automatic_policy":
                automatic = json.loads(decision[0])
                safety = self._connection.execute(_AUTOMATIC_SAFETY_ROW_SQL).fetchone()
                # Parsed before paused is tested, so a malformed document
                # raises even while paused, unlike the shared row predicate.
                suspended = {} if safety is None else dict(json.loads(safety[2]))
                if (
                    safety is None
                    or safety[0] != 0
                    or safety[1] is not None
                    or automatic_safety_category(
                        automatic["policy_category"],
                        automatic["policy_option"],
                    )
                    in suspended
                    or (
                        member.destination != "cover"
                        and not qualification_manifest_is_current(
                            automatic["policy_category"],
                            automatic["policy_option"],
                            automatic["qualification_manifest_sha256"],
                        )
                    )
                ):
                    raise FieldEffectError("authority")

    @local_operation
    def owner_stop_snapshot(
        self, libraries: Iterable[tuple[str, str]] | None = None
    ) -> dict[str, object]:
        """The signals that say whether work waits on the owner (#2208).

        Status reads them inside `operational_snapshot`, and the anonymous
        owner word's refresh reads them alone, so both answer from one
        definition. Each read is bounded to 64 rows, and that of libraries to
        the 128 that can be configured. `libraries` names the
        configured (connection, library) pairs; a failed book outside them
        is left out before the limit. None leaves nothing out.
        """
        configured = _configured_libraries(libraries)
        try:
            return {"signals": self._owner_stop_signals(configured)}
        except (json.JSONDecodeError, sqlite3.Error, FieldEffectError) as error:
            raise FieldEffectError("persistence") from error

    def _owner_stop_signals(self, configured: str | None) -> list[dict[str, object]]:
        signals: list[dict[str, object]] = []
        safety = self._connection.execute(_AUTOMATIC_SAFETY_ROW_SQL).fetchone()
        if safety is None:
            raise FieldEffectError("persistence")
        # The owner's Automatic pause and Writes pause are two controls,
        # each with its own cause. A suspension is the owner's unless
        # recording an automatic decision failed (#2208).
        if safety[0]:
            signals.append(
                _operational_signal("field_suspended", "automatic_pause", "runtime")
            )
        if safety[1] is not None:
            signals.append(
                _operational_signal(
                    "field_suspended", _suspension_cause(safety[1]), "runtime"
                )
            )
        categories = json.loads(safety[2])
        if type(categories) is not list:
            raise FieldEffectError("persistence")
        for entry in categories[:64]:
            if type(entry) is not list or len(entry) != 2 or type(entry[0]) is not str:
                raise FieldEffectError("persistence")
            category = entry[0]
            signals.append(
                _operational_signal(
                    "category_suspended",
                    _suspension_cause(entry[1]),
                    "category",
                    category=category,
                )
            )
        if self.field_effect_paused():
            signals.append(
                _operational_signal("field_suspended", "owner_pause", "runtime")
            )
        # Audiobookshelf refused the certificate, key or access: only the
        # owner's Check connection again tries it. An unavailable connection
        # is checked again by itself.
        for connection, code in self._connection.execute(
            "SELECT connection_name,code FROM review_preparation_connection_conditions "
            "WHERE state IN ('paused','checking') ORDER BY connection_name LIMIT 64"
        ).fetchall():
            if type(connection) is not str or type(code) is not str:
                raise FieldEffectError("persistence")
            signals.append(
                _operational_signal(
                    "automatic_recovery"
                    if code == "unavailable"
                    else "authentication_failure",
                    "target_connection",
                    "connection",
                    connection=connection,
                    category=code if code in TARGET_REFUSALS else None,
                )
            )
        for retry in (False, True):
            for (
                work_id,
                stage,
                attempt,
                recovery_attempt,
                code,
            ) in self._connection.execute(
                _RETRYING_FAILURES_SQL if retry else _WAITING_FAILURES_SQL,
                (configured, configured),
            ).fetchall():
                if (
                    type(work_id) is not str
                    or type(stage) is not str
                    or type(attempt) is not int
                    or type(recovery_attempt) is not int
                    or type(code) is not str
                ):
                    raise FieldEffectError("persistence")
                signals.append(
                    _operational_signal(
                        "automatic_recovery" if retry else "owner_action_required",
                        "preparation_failure",
                        "work",
                        diagnostic_reference=preparation_failure_reference(
                            work_id, stage, attempt, recovery_attempt, code
                        ),
                        stage=stage,
                        code=code,
                        attempt=attempt,
                    )
                )
        # A library whose check failed. Every reason is checked again on a
        # backoff, but some fail the same way until the owner acts (#2688).
        for connection, library, code in self._connection.execute(
            _FAILED_LIBRARY_CHECKS_SQL, (configured, configured)
        ).fetchall():
            signals.append(
                _operational_signal(
                    "owner_action_required"
                    if ("owner_action_required", code) in NEEDS_OWNER
                    else "automatic_recovery",
                    code,
                    "library",
                    connection=connection,
                    library=library,
                )
            )
        # A write that stopped trying, a description whose formatting can't be
        # written, or a stopped cover waits for the owner's Try again or a new
        # choice (#2245).
        for connection, library, work_id, destination in self._connection.execute(
            _STOPPED_WRITES_SQL, (configured, configured)
        ).fetchall():
            signals.append(
                _operational_signal(
                    "owner_action_required",
                    "write_stopped",
                    "field",
                    connection=connection,
                    library=library,
                    work_id=work_id,
                    field=destination,
                )
            )
        # A write suspension. A refused permission waits on the owner only
        # for a field they consented to write, and is read on its own so the
        # suspensions that clear by themselves never push it past the limit.
        # A lost connection, an unexpected answer's hold and an unavailable
        # field clear by themselves: planning the field's next decision
        # checks it again.
        for sql in (_OWNER_SUSPENSIONS_SQL, _AUTOMATIC_SUSPENSIONS_SQL):
            for scope, connection, destination, reason in self._connection.execute(
                sql
            ).fetchall():
                if reason not in _SUSPENSION_SIGNALS or type(connection) is not str:
                    raise FieldEffectError("persistence")
                kind, cause = _SUSPENSION_SIGNALS[reason]
                signals.append(
                    _operational_signal(
                        kind,
                        cause,
                        "connection" if scope == "connection" else "field",
                        connection=connection,
                        field=destination if scope == "destination" else None,
                    )
                )
        return signals

    @local_operation
    def operational_snapshot(
        self, libraries: Iterable[tuple[str, str]] | None = None
    ) -> dict[str, object]:
        """Return only bounded codes and scopes; never persisted effect values.

        `libraries` is as for `owner_stop_snapshot`."""
        configured = _configured_libraries(libraries)
        try:
            signals: list[dict[str, object]] = []
            authentication = self._connection.execute(
                "SELECT work.failure_root,work.report_id,report.report_id,"
                "report.document FROM review_preparation_work AS work "
                "LEFT JOIN metadata_reports AS report "
                "ON report.report_id=work.report_id "
                "WHERE work.state='failed' "
                "AND work.failure_code='authentication' "
                "ORDER BY work.updated_at DESC,work.work_id LIMIT 256"
            ).fetchall()
            authentication_roots: set[str] = set()
            for failure_root, work_report_id, report_id, document in authentication:
                if work_report_id is None:
                    if failure_root is None:
                        raise FieldEffectError("persistence")
                    authentication_roots.add(failure_root)
                    continue
                if report_id != work_report_id or type(document) is not str:
                    raise FieldEffectError("persistence")
                try:
                    report = MetadataReport.from_json(document)
                except (ReportValueError, TypeError, ValueError) as error:
                    raise FieldEffectError("persistence") from error
                if report.report_id != report_id:
                    raise FieldEffectError("persistence")
                report_roots = {
                    provider.provider
                    for provider in report.providers
                    if any(
                        status
                        in {
                            ProviderStatus.AUTHENTICATION,
                            ProviderStatus.AUTHORIZATION,
                        }
                        for status in (
                            provider.status,
                            *(lane.status for lane in provider.lanes),
                        )
                    )
                }
                if not report_roots:
                    raise FieldEffectError("persistence")
                authentication_roots.update(report_roots)
            for provider_root in sorted(authentication_roots)[:64]:
                signals.append(
                    _operational_signal(
                        "authentication_failure",
                        "provider_authentication",
                        "connection",
                        connection=provider_root,
                    )
                )
            signals.extend(self._owner_stop_signals(configured))
            # A cleanup that failed on each of its three attempts is tried
            # again once a day by itself, so it is automatic recovery, never
            # work that waits on the owner. A retained original's removal a
            # held restore point keeps waiting is still owed, so it is listed
            # too (#2211).
            for _ in self._connection.execute(
                "SELECT plan_id FROM field_effect_cleanups "
                "WHERE state='pending' AND attempt>=3 "
                "UNION ALL SELECT plan_id FROM retained_cover_removals "
                "WHERE state='pending' AND attempt>=3 LIMIT 64"
            ).fetchall():
                signals.append(
                    _operational_signal(
                        "automatic_recovery", "cleanup_retry", "runtime"
                    )
                )
            # A stopped write is read only while its decision and case are
            # current; one that stopped for the owner is read above (#2245).
            rows = self._connection.execute(
                "SELECT connection_name,library_name,work_id,destination,state,"
                "document FROM field_effects effect WHERE state NOT IN "
                "('verified','superseded','abandoned') AND "
                + _FIELD_EFFECT_NOT_DEFERRED_SQL
                + " AND (state!='stale' OR ("
                + _STOPPED_WRITE_CURRENT_SQL
                # Left out here so that history never fills the read's limit.
                + " AND json_extract(document,'$.failure') NOT IN "
                + repr(_CLOSED_FAILURES)
                + " AND NOT ("
                + _STOPPED_FOR_OWNER_SQL
                + "))) ORDER BY updated_at DESC,plan_id LIMIT 256"
            ).fetchall()
            for connection, library, work_id, destination, state, document in rows:
                failure = FieldEffectOperation.from_json(document).failure
                signal = _effect_signal(state, failure, destination)
                if signal is None:
                    continue
                kind, cause = signal
                library_scoped = (kind, cause) == ("backup_failure", "backup")
                signals.append(
                    _operational_signal(
                        kind,
                        cause,
                        "library" if library_scoped else "field",
                        connection=connection,
                        library=library,
                        work_id=None if library_scoped else work_id,
                        field=None if library_scoped else destination,
                    )
                )
            return {"signals": signals}
        except (json.JSONDecodeError, sqlite3.Error, FieldEffectError) as error:
            raise FieldEffectError("persistence") from error
