"""The metadata-policy aggregate.

Owns the policy drafts, the singleton policy state, the per-library
resolutions, and the transition and transition-item tables that record one
activation working its way through the affected libraries.

These seams cross this aggregate's boundary, and each is resolved differently:

- `_restart_metadata_policy_work` writes only `review_preparation_work`, so it
  belongs to review preparation and is injected as one narrow typed callable
  rather than moved here. Preparation follows the restarted works once per
  activation or retry, through `follow_requeued_works`, so an open run never
  shows one complete over queued work (#2445).
- `activate_metadata_policy` writes `current_review_case_lineages`,
  `review_case_transitions` and `review_preparation_scans` inside its own
  transaction. Those writes travel with it until the aggregates that own those
  tables are extracted; the transaction is this method's own, so they stay
  atomic with the activation either way.
- `_carry_field_effect_consents` writes `field_effect_consents`, which the
  field-effect aggregate owns, so activation hands it each library's incoming
  resolved policy inside this transaction rather than writing consent SQL here
  (#1370).
- `_supersede_retired_waiting_effects` writes `field_effects`, so activation
  hands the field-effect aggregate every case it retires, and whether the
  policy is unchanged, inside this transaction (#1599), and also every case an
  earlier activation retired that preparation never readmitted (#1657).
- `activate_qualified_automatic` requeues every complete current case work to
  projection, which writes `review_preparation_work` and the scans, so review
  preparation's requeue is injected as a callable and runs inside this
  method's transaction (#1573).
- `enter_shadow_preview` writes `metadata_policy_state` and now lives here. It
  calls `activate_metadata_policy` to reconcile the automatic cohort, and a
  unit test replaces that call on the composing repository to prove the posture
  rolls back when reconciliation fails; the call therefore travels as an
  injected callable resolved through that repository at call time, so the
  substitution point is still real. Calling this class's own method directly
  would have silently disarmed the assertion.

The shared current-review join lives in `review_sql.py` and the browse-row
validator in `schema.py`, so neither is copied here.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from typing import cast

from mechanical_librarian.adapters.persistence.binding import _LinuxDatabaseBinding
from mechanical_librarian.adapters.persistence.genre_lists import (
    current_genre_list,
    proposal_genre_list,
)
from mechanical_librarian.adapters.persistence.preparation_presentation import (
    follow_requeued_works,
)
from mechanical_librarian.adapters.persistence.proposal_sets import (
    _validate_proposal_row,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _CURRENT_REVIEW_FROM_SQL,
    _LIBRARY_LATEST_SCAN_SQL,
    _REDISCOVER_FAILED_LATEST_SCAN_SQL,
    _REOPEN_LATEST_SCAN_SQL,
    _REOPENED_AT_SQL,
)
from mechanical_librarian.adapters.persistence.schema import (
    _validate_review_browse_row,
    refresh_policy_settled_field_facts,
)
from mechanical_librarian.adapters.persistence.transactions import (
    ConnectionScoped,
    local_operation,
)
from mechanical_librarian.application.cover_policy import (
    SCHEMA_VERSION as COVER_POLICY_REPORT_SCHEMA,
)
from mechanical_librarian.application.metadata_policy import (
    PolicyContentionError,
    PolicyDraftNotFoundError,
    PolicyPreviewCapture,
    PolicyPreviewCover,
    PolicyPreviewLibraryCapture,
    PolicyTransition,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.cover_qualification_policy import (
    cover_aware_qualified_policy_options,
)
from mechanical_librarian.domain.cover_rules import CoverOutcome
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyError,
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import MetadataReport
from mechanical_librarian.domain.proposal_set import (
    ProposalSet,
    ignored_policy_targets,
)
from mechanical_librarian.domain.review_case import (
    ReviewCase,
    ReviewCaseValueError,
    ReviewTransition,
)

# Each work whose current case an earlier activation retired and preparation
# never readmitted: it can return only as a new episode, so nothing waiting on
# that case is due back (#1657). The lineage's current transition excludes any
# later readmission, supersession, tombstone or admission retirement.
_UNRETURNED_CASES_SQL = (
    "SELECT awaiting.connection_name,awaiting.library_name,awaiting.item_id,"
    "retirement.from_review_case_id "
    "FROM current_review_case_lineages awaiting JOIN review_case_transitions retirement "
    "ON retirement.transition_id=awaiting.transition_id "
    "AND retirement.actor='policy-activation-v1' "
    "WHERE awaiting.review_case_id IS NULL AND awaiting.outcome='retired' "
    "ORDER BY awaiting.connection_name,awaiting.library_name,awaiting.item_id"
)


# A work read again for a transition (ADR-0034) waits for a fresh listing of
# its library, so the next scan finds its written title and authors already
# listed and extracts it once. Its library's latest scan, which the restart
# put it on (#2023), is queued for discovery with the standard reset when
# idle. A processing scan counts as idle when nothing in it is in flight and
# every queued work belongs to this transition: an earlier work of the same
# cohort reopened it. A discovering or busy scan is left as it is.
_REQUEUE_SCAN_FOR_DISCOVERY_SQL = (
    "UPDATE review_preparation_scans SET state='queued',discovery_failure=NULL,"
    "requested_at=?,updated_at=" + _REOPENED_AT_SQL + ","
    "catalogue_generation=NULL,catalogue_fingerprint=NULL,total=0,"
    "qualification_epoch=NULL,refresh_count=0,rescan_requested=0 "
    "WHERE scan_id=" + _LIBRARY_LATEST_SCAN_SQL + " "
    "AND (state IN ('completed','completed_with_failures') OR (state='processing' "
    "AND NOT EXISTS(SELECT 1 FROM review_preparation_work w "
    "WHERE w.scan_id=review_preparation_scans.scan_id AND w.work_id<>? "
    "AND (w.state IN ('delayed','running') OR (w.state='queued' AND NOT EXISTS("
    "SELECT 1 FROM metadata_policy_transition_items i WHERE i.transition_id=? "
    "AND i.work_id=w.work_id AND i.state='pending'))))))"
)


# Each finished work of a library whose stored proposal set leaves alone a
# target the policy being read no longer ignores (#2735). It has no case, so
# the current-review join never lists it, and the change may give it something
# to decide. The second parameter is the JSON list of the targets that policy
# still ignores. Any other finished work has nothing to gain and is left as it
# is. Work still in preparation reaches the current policy on its own.
_FINISHED_WORK_TURNED_ON_FROM_SQL = (
    "FROM current_review_packages c JOIN review_preparation_work w "
    "ON w.connection_name=c.connection_name AND w.library_name=c.library_name "
    "AND w.item_id=c.item_id AND w.state='complete' AND w.outcome='no_case' "
    "AND w.report_id=c.report_id AND w.proposal_set_id=c.proposal_set_id "
    "JOIN proposal_sets p ON p.proposal_set_id=c.proposal_set_id "
    "JOIN metadata_reports mr ON mr.report_id=c.report_id "
    "WHERE c.library_name=? AND c.review_case_id IS NULL "
    "AND EXISTS (SELECT 1 FROM json_each(p.document,'$.results') result "
    "WHERE json_extract(result.value,'$.reasons[0]')='policy_ignored' "
    "AND json_extract(result.value,'$.destination') "
    "NOT IN (SELECT value FROM json_each(?))) "
)


def _still_ignored(resolved: ResolvedMetadataPolicy) -> str:
    """The targets a library's policy leaves alone, as a JSON list."""
    ignored = ignored_policy_targets(human_review_destinations(resolved))
    return json.dumps(sorted(target.value for target in ignored))


class SQLiteMetadataPolicyRepository(ConnectionScoped):
    """Draft, resolve, activate and settle the exact metadata policy."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        binding: _LinuxDatabaseBinding | None = None,
        *,
        restart_metadata_policy_work: Callable[[str, str, str, int], str],
        activate_metadata_policy: Callable[..., PolicyTransition | None],
        carry_field_effect_consents: Callable[
            [tuple[tuple[str, str], ...], str, int], None
        ],
        supersede_retired_waiting_effects: Callable[
            [tuple[tuple[str, str, str, str], ...], bool, int], int
        ],
        requeue_current_case_projections: Callable[[int], None],
    ) -> None:
        super().__init__(connection, binding)
        # Review preparation owns `review_preparation_work`, so the restart it
        # performs is injected under the name the moved call sites already use.
        self._restart_metadata_policy_work = restart_metadata_policy_work
        # `enter_shadow_preview` reconciles through the composing repository
        # rather than calling this class's own `activate_metadata_policy`,
        # because a unit test replaces that call on the repository to prove the
        # posture rolls back when reconciliation fails. The hook cannot carry
        # the public name: binding it there would shadow the definition below
        # and make the composing repository's delegating stub recurse.
        self._activate_metadata_policy = activate_metadata_policy
        self._carry_field_effect_consents = carry_field_effect_consents
        self._supersede_retired_waiting_effects = supersede_retired_waiting_effects
        self._requeue_current_case_projections = requeue_current_case_projections

    @local_operation
    def shadow_posture(self) -> str:
        """Return the closed global posture without implying authority."""
        try:
            row = self._connection.execute(
                "SELECT posture FROM metadata_policy_state WHERE singleton=1"
            ).fetchone()
            if row is None or row[0] not in {"review", "preview", "automatic"}:
                raise MetadataReportError("shadow posture is unavailable")
            return cast(str, row[0])
        except sqlite3.Error as error:
            raise MetadataReportError("shadow posture is unavailable") from error

    @local_operation
    def enter_shadow_preview(self, updated_at: int, libraries: tuple[str, ...]) -> str:
        """Enter Preview and reconcile the exact-current cohort when leaving automatic."""
        if (
            type(updated_at) is not int
            or updated_at < 0
            or type(libraries) is not tuple
            or any(type(library) is not str or not library for library in libraries)
        ):
            raise MetadataReportError("shadow posture request is invalid")
        transaction = self._transaction("enter_shadow_preview")
        try:
            transaction.begin()
            row = self._connection.execute(
                "SELECT active_policy_id,generation,posture FROM metadata_policy_state WHERE singleton=1"
            ).fetchone()
            if row is None or row[2] not in {"review", "preview", "automatic"}:
                raise MetadataReportError("shadow posture is unavailable")
            # Automatic decisions must never survive a posture change without
            # re-projecting the exact-current cohort through the established
            # F09 transition/work protocol.  A fresh generation makes both the
            # bounded progress signal and the later confirmation check durable.
            if row[2] == "automatic":
                active_document = self._connection.execute(
                    "SELECT document FROM metadata_policy_drafts WHERE policy_id=?",
                    (row[0],),
                ).fetchone()
                if active_document is None or type(active_document[0]) is not str:
                    raise MetadataReportError(
                        "shadow posture reconciliation is unavailable"
                    )
                active_profile = MetadataPolicyProfile.from_data(
                    json.loads(active_document[0])
                )
                # Field decisions and cover selections are automatic only under
                # a policy destination, so a policy with none has no affected
                # field or cover cohort.  An automatic description is admitted
                # by the description advice setting where an earlier policy
                # set Description to Automatic, and its decision can outlive
                # that policy, so it always counts.
                terms = [
                    "SELECT 1 FROM current_description_decisions current "
                    "JOIN automatic_description_decisions decision ON decision.decision_id=current.decision_id"
                ]
                if any(
                    value == "automatic" for _, value in active_profile.destinations
                ):
                    terms[:0] = [
                        "SELECT 1 FROM automatic_decisions",
                        "SELECT 1 FROM automatic_cover_pointers",
                    ]
                affected = self._connection.execute(
                    " UNION ALL ".join(terms) + " LIMIT 1"
                ).fetchone()
                # There is no prior automatic authority to reconcile until a
                # current cohort has actually received an automatic field
                # decision, cover selection or description decision.  Initial
                # Preview, and Preview with none of them, remains a harmless
                # report-only entry.
                if affected is not None:
                    resolutions = tuple(
                        self._connection.execute(
                            "SELECT library_name,resolved_policy_id,document FROM metadata_policy_resolutions WHERE generation=? ORDER BY library_name",
                            (row[1],),
                        ).fetchall()
                    )
                    if not resolutions:
                        # Every configured library is resolved, as activation
                        # resolves it, beside any library holding current work,
                        # so a consented library with none keeps its consent
                        # into the next generation (#1370).
                        resolutions = tuple(
                            (library, resolved.resolved_id, resolved.canonical_json)
                            for library in sorted(
                                set(libraries)
                                | {
                                    row[0]
                                    for row in self._connection.execute(
                                        "SELECT DISTINCT c.library_name "
                                        + _CURRENT_REVIEW_FROM_SQL
                                    )
                                }
                            )
                            for resolved in (resolve_policy(active_profile, library),)
                        )
                    self._activate_metadata_policy(
                        row[0],
                        row[0],
                        resolutions,
                        updated_at,
                        expected_active_generation=row[1],
                        reconcile_current=True,
                    )
            self._connection.execute(
                "UPDATE metadata_policy_state SET posture='preview' WHERE singleton=1"
            )
            transaction.commit()
            return "preview"
        except (sqlite3.Error, MetadataReportError) as error:
            transaction.rollback()
            if isinstance(error, MetadataReportError):
                raise
            raise MetadataReportError("shadow posture persistence failed") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def activate_qualified_automatic(self, updated_at: int) -> str:
        """Confirm Preview only when every requested automatic option is sealed."""
        if type(updated_at) is not int or updated_at < 0:
            raise MetadataReportError("automatic posture request is invalid")
        transaction = self._transaction("activate_qualified_automatic")
        try:
            transaction.begin()
            row = self._connection.execute(
                "SELECT s.posture,d.document FROM metadata_policy_state s JOIN metadata_policy_drafts d ON d.policy_id=s.active_policy_id WHERE s.singleton=1"
            ).fetchone()
            if row is None or row[0] != "preview":
                raise MetadataReportError(
                    "automatic posture confirmation is unavailable"
                )
            policy = MetadataPolicyProfile.from_data(json.loads(row[1]))
            requested = {
                f"{field}:{option}"
                for field, option in policy.options
                if dict(policy.destinations)[field] == "automatic"
            }
            if not requested or not requested.issubset(
                cover_aware_qualified_policy_options()
            ):
                raise MetadataReportError(
                    "automatic posture qualification is unavailable"
                )
            transition = self.metadata_policy_transition()
            if (
                transition is None
                or transition.generation
                != self._connection.execute(
                    "SELECT generation FROM metadata_policy_state WHERE singleton=1"
                ).fetchone()[0]
                or transition.state != "completed"
                or transition.completed != transition.total
                or transition.failed != 0
            ):
                raise MetadataReportError(
                    "automatic posture confirmation is unavailable"
                )
            self._connection.execute(
                "UPDATE metadata_policy_state SET posture='automatic' WHERE singleton=1"
            )
            # Each work prepared so far is decided again in Automatic from its
            # outcome under this generation, the one Preview showed (#1573).
            # A projection that commits after this reads the Automatic posture
            # in its own transaction, so no current work misses its decision.
            self._requeue_current_case_projections(updated_at)
            transaction.commit()
            return "automatic"
        except (
            sqlite3.Error,
            MetadataReportError,
            MetadataPolicyError,
            ValueError,
            TypeError,
        ) as error:
            transaction.rollback()
            if isinstance(error, MetadataReportError):
                raise
            raise MetadataReportError("automatic posture persistence failed") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def create_metadata_policy_draft(self, document: str) -> str:
        """Persist an exact canonical draft; there is intentionally no update."""
        transaction = self._transaction("create_metadata_policy_draft")
        try:
            profile = MetadataPolicyProfile.from_data(json.loads(document))
            if profile.canonical_json != document:
                raise MetadataPolicyError("policy document is not canonical")
            transaction.begin()
            posture = self._connection.execute(
                "SELECT posture FROM metadata_policy_state WHERE singleton=1"
            ).fetchone()
            if posture is None or posture[0] not in {"review", "preview", "automatic"}:
                raise MetadataReportError("metadata policy posture is unavailable")
            requested_automatic = {
                f"{category}:{dict(profile.options)[category]}"
                for category, destination in profile.destinations
                if destination == "automatic"
            }
            if not requested_automatic.issubset(cover_aware_qualified_policy_options()):
                raise MetadataReportError(
                    "metadata policy automatic intent is unqualified"
                )
            self._connection.execute(
                "INSERT OR IGNORE INTO metadata_policy_drafts(policy_id,document) VALUES(?,?)",
                (profile.policy_id, document),
            )
            row = self._connection.execute(
                "SELECT document FROM metadata_policy_drafts WHERE policy_id=?",
                (profile.policy_id,),
            ).fetchone()
            if row != (document,):
                raise MetadataReportError("metadata policy draft is unavailable")
            transaction.commit()
            return profile.policy_id
        except (
            MetadataReportError,
            MetadataPolicyError,
            ValueError,
            TypeError,
            sqlite3.Error,
        ) as error:
            transaction.rollback()
            if isinstance(error, MetadataReportError):
                raise
            raise MetadataReportError("metadata policy draft is unavailable") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def get_metadata_policy_draft(self, policy_id: str) -> str:
        try:
            row = self._connection.execute(
                "SELECT document FROM metadata_policy_drafts WHERE policy_id=?",
                (policy_id,),
            ).fetchone()
            if row is None:
                raise PolicyDraftNotFoundError("metadata policy draft is not found")
            if type(row[0]) is not str:
                raise MetadataReportError("metadata policy draft is unavailable")
            profile = MetadataPolicyProfile.from_data(json.loads(row[0]))
            if profile.policy_id != policy_id or profile.canonical_json != row[0]:
                raise MetadataReportError("metadata policy draft is unavailable")
            return row[0]
        except (MetadataPolicyError, ValueError, TypeError, sqlite3.Error) as error:
            raise MetadataReportError("metadata policy draft is unavailable") from error

    @local_operation
    def active_metadata_policy(self) -> str:
        try:
            row = self._connection.execute(
                "SELECT d.document FROM metadata_policy_state s JOIN metadata_policy_drafts d "
                "ON d.policy_id=s.active_policy_id WHERE s.singleton=1"
            ).fetchone()
            if row is None or type(row[0]) is not str:
                raise MetadataReportError("active metadata policy is unavailable")
            profile = MetadataPolicyProfile.from_data(json.loads(row[0]))
            if profile.canonical_json != row[0]:
                raise MetadataReportError("active metadata policy is unavailable")
            return row[0]
        except (MetadataPolicyError, ValueError, TypeError, sqlite3.Error) as error:
            raise MetadataReportError(
                "active metadata policy is unavailable"
            ) from error

    @local_operation
    def current_resolved_policy_id(self, library: str) -> str:
        if type(library) is not str or not library:
            raise MetadataReportError("active metadata policy is unavailable")
        try:
            row = self._connection.execute(
                "SELECT s.generation,r.resolved_policy_id,d.document FROM metadata_policy_state s "
                "JOIN metadata_policy_drafts d ON d.policy_id=s.active_policy_id "
                "LEFT JOIN metadata_policy_resolutions r ON r.generation=s.generation AND r.library_name=? "
                "WHERE s.singleton=1",
                (library,),
            ).fetchone()
            if row is None:
                raise MetadataReportError("active metadata policy is unavailable")
            if row[1] is not None:
                resolved = self.current_resolved_metadata_policy(library)
                if resolved is None:
                    raise MetadataReportError(
                        "active metadata policy resolution is unavailable"
                    )
                return resolved.resolved_id
            if row[0] != 1:
                raise MetadataReportError(
                    "active metadata policy resolution is unavailable"
                )
            profile = MetadataPolicyProfile.from_data(json.loads(row[2]))
            return resolve_policy(profile, library).resolved_id
        except (MetadataPolicyError, ValueError, TypeError, sqlite3.Error) as error:
            raise MetadataReportError(
                "active metadata policy is unavailable"
            ) from error

    @local_operation
    def current_resolved_metadata_policy(
        self, library: str
    ) -> ResolvedMetadataPolicy | None:
        return self._metadata_policy_resolution(library, allow_missing=False)

    @local_operation
    def metadata_policy_resolution_for_preview(
        self, library: str
    ) -> ResolvedMetadataPolicy | None:
        return self._metadata_policy_resolution(library, allow_missing=True)

    @local_operation
    def capture_policy_preview(
        self,
        libraries: tuple[str, ...],
        limit: int,
        drafts: tuple[ResolvedMetadataPolicy, ...] = (),
    ) -> PolicyPreviewCapture:
        """Capture policy, resolutions and ordered inputs in one deferred snapshot.

        With the draft's resolution of a library in ``drafts``, the finished
        works its activation would prepare again are counted beside the
        library's current cases, and sampled after them.
        """
        if type(limit) is not int or not 1 <= limit <= 20:
            raise MetadataReportError("policy preview is unavailable")
        transaction = self._transaction("capture_policy_preview", deferred=True)
        try:
            transaction.begin()
            document, resolutions = self.metadata_policy_preview_baseline(libraries)
            profile = MetadataPolicyProfile.from_data(json.loads(document))
            row = self._connection.execute(
                "SELECT generation FROM metadata_policy_state WHERE singleton=1"
            ).fetchone()
            if row is None or type(row[0]) is not int or row[0] < 1:
                raise MetadataReportError("policy preview is unavailable")
            # Activating the active policy changes nothing, so it returns none.
            changed = {
                draft.library: draft
                for draft in drafts
                if draft.profile_id != profile.policy_id
            }
            captured = []
            remaining = limit
            for library, resolution in resolutions:
                total, pairs = (
                    self.current_policy_impact_pairs(library, remaining)
                    if remaining
                    else (self.current_unapplied_count(library), ())
                )
                if resolution is not None and any(
                    proposal.resolved_policy_id != resolution.resolved_id
                    for _, proposal in pairs
                ):
                    raise MetadataReportError("policy preview is unavailable")
                if library in changed:
                    finished, finished_pairs = self._finished_impact_pairs(
                        changed[library], remaining - len(pairs)
                    )
                    total, pairs = total + finished, pairs + finished_pairs
                captured.append(
                    PolicyPreviewLibraryCapture(
                        library,
                        resolution,
                        total,
                        pairs,
                        tuple(self._preview_cover(report) for report, _ in pairs),
                        current_genre_list(self._connection, library)[1].reader,
                    )
                )
                remaining -= len(pairs)
            result = PolicyPreviewCapture(profile, row[0], tuple(captured))
            transaction.commit()
            return result
        except BaseException:
            transaction.rollback()
            raise

    def _preview_cover(self, report: MetadataReport) -> PolicyPreviewCover | None:
        """Read what the work's current cover comparison decided, and no image.

        The comparison is the one current for the work's current case. One
        that is stale, was made for another report or carries no stage at the
        current schema keeps its fetching flag and loses its outcome.
        """
        # A stored document the SQL cannot read is this work's alone: CASE
        # checks its JSON, in order, before any of it is read, and the last
        # column is NULL for it. A database that cannot be read still fails
        # the preview.
        row = self._connection.execute(
            "SELECT CASE WHEN json_valid(c.document) THEN "
            "json_extract(c.document,'$.provider_fetching') END,"
            "CASE WHEN json_valid(c.document) THEN "
            "json_extract(c.document,'$.policy_report_document') END,"
            "c.report_id=l.report_id AND NOT EXISTS (SELECT 1 FROM "
            "cover_consideration_events e WHERE e.consideration_id=c.consideration_id "
            "AND e.kind='stale'),"
            # A comparison stored while sources are fetching has no policy
            # report (JSON null); SQLite 3.40 gives json_valid(NULL)=0, so
            # only a present report is checked.
            "CASE WHEN NOT json_valid(c.document) THEN NULL "
            "WHEN json_extract(c.document,'$.policy_report_document') IS NOT NULL "
            "AND NOT json_valid(json_extract(c.document,'$.policy_report_document')) "
            "THEN NULL WHEN EXISTS (SELECT 1 FROM json_each(c.document,'$.candidates') "
            "candidate WHERE candidate.type<>'object') THEN NULL "
            "ELSE EXISTS (SELECT 1 FROM json_each(c.document,'$.candidates') candidate "
            "WHERE json_extract(candidate.value,'$.reference')=json_extract("
            "json_extract(c.document,'$.policy_report_document'),"
            "'$.recommended_candidate_reference') "
            "AND json_extract(candidate.value,'$.incumbent')=0 "
            "AND json_extract(candidate.value,'$.selectable')=1 "
            "AND json_array_length(candidate.value,'$.deterministic_citations')>0 "
            "AND json_type(candidate.value,'$.deterministic_rank_key')='array') END "
            "FROM current_review_case_lineages l "
            "JOIN current_cover_considerations current "
            "ON current.review_case_id=l.review_case_id "
            "JOIN cover_considerations c ON c.consideration_id=current.consideration_id "
            "WHERE l.report_id=?",
            (report.report_id,),
        ).fetchone()
        if row is None:
            return None
        if row[3] is None:
            return PolicyPreviewCover(False, None, None, False)
        try:
            policy = json.loads(row[1])
            stage = policy["stage"]
            current = (
                row[2] == 1
                and policy["schema_version"] == COVER_POLICY_REPORT_SCHEMA
                and stage["outcome"] in {outcome.value for outcome in CoverOutcome}
                and (stage["reason"] is None or type(stage["reason"]) is str)
            )
        except (KeyError, TypeError, ValueError):
            current = False
        return PolicyPreviewCover(
            row[0] != 0,
            stage["outcome"] if current else None,
            stage["reason"] if current else None,
            current
            and row[3] == 1
            and policy.get("status") == "recommended"
            and policy.get("actual_target_state") == "known_empty",
        )

    @local_operation
    def metadata_policy_preview_baseline(
        self, libraries: tuple[str, ...]
    ) -> tuple[str, tuple[tuple[str, ResolvedMetadataPolicy | None], ...]]:
        if (
            type(libraries) is not tuple
            or libraries != tuple(sorted(set(libraries)))
            or any(type(library) is not str or not library for library in libraries)
        ):
            raise MetadataReportError("active metadata policy is unavailable")
        try:
            join_filter = "0"
            parameters: tuple[str, ...] = ()
            if libraries:
                join_filter = (
                    "r.library_name IN (" + ",".join("?" for _ in libraries) + ")"
                )
                parameters = libraries
            rows = self._connection.execute(
                "SELECT s.active_policy_id,d.document,r.library_name,r.resolved_policy_id,r.document "
                "FROM metadata_policy_state s JOIN metadata_policy_drafts d "
                "ON d.policy_id=s.active_policy_id LEFT JOIN metadata_policy_resolutions r "
                f"ON r.generation=s.generation AND {join_filter} "
                "WHERE s.singleton=1 ORDER BY r.library_name",
                parameters,
            ).fetchall()
            if not rows or type(rows[0][0]) is not str or type(rows[0][1]) is not str:
                raise MetadataReportError("active metadata policy is unavailable")
            profile = MetadataPolicyProfile.from_data(json.loads(rows[0][1]))
            if (
                profile.policy_id != rows[0][0]
                or profile.canonical_json != rows[0][1]
                or any(row[:2] != rows[0][:2] for row in rows)
            ):
                raise MetadataReportError("active metadata policy is unavailable")
            resolutions: dict[str, ResolvedMetadataPolicy | None] = {
                library: None for library in libraries
            }
            for _, _, library, resolved_id, document in rows:
                if library is None:
                    continue
                resolved = ResolvedMetadataPolicy.from_data(json.loads(document))
                if (
                    library not in resolutions
                    or resolved.profile_id != profile.policy_id
                    or resolved.library != library
                    or resolved.resolved_id != resolved_id
                    or resolved.canonical_json != document
                ):
                    raise MetadataReportError(
                        "active metadata policy resolution is unavailable"
                    )
                resolutions[library] = resolved
            return rows[0][1], tuple(sorted(resolutions.items()))
        except MetadataReportError:
            raise
        except (MetadataPolicyError, ValueError, TypeError, sqlite3.Error) as error:
            raise MetadataReportError(
                "active metadata policy is unavailable"
            ) from error

    def _metadata_policy_resolution(
        self, library: str, *, allow_missing: bool
    ) -> ResolvedMetadataPolicy | None:
        if type(library) is not str or not library:
            raise MetadataReportError("active metadata policy is unavailable")
        try:
            row = self._connection.execute(
                "SELECT s.generation,r.resolved_policy_id,r.document "
                "FROM metadata_policy_state s LEFT JOIN metadata_policy_resolutions r "
                "ON r.generation=s.generation AND r.library_name=? WHERE s.singleton=1",
                (library,),
            ).fetchone()
            if row is None:
                raise MetadataReportError("active metadata policy is unavailable")
            if row[1] is None:
                if row[0] == 1 or allow_missing:
                    return None
                raise MetadataReportError(
                    "active metadata policy resolution is unavailable"
                )
            resolved = ResolvedMetadataPolicy.from_data(json.loads(row[2]))
            if (
                resolved.library != library
                or resolved.resolved_id != row[1]
                or resolved.canonical_json != row[2]
            ):
                raise MetadataReportError(
                    "active metadata policy resolution is unavailable"
                )
            return resolved
        except MetadataReportError:
            raise
        except (MetadataPolicyError, ValueError, TypeError, sqlite3.Error) as error:
            raise MetadataReportError(
                "active metadata policy is unavailable"
            ) from error

    @local_operation
    def bind_initial_metadata_policy_resolution(self, document: str) -> str:
        """Bind one exact configured resolution while generation one is active."""
        transaction = self._transaction("bind_initial_metadata_policy_resolution")
        try:
            resolved = ResolvedMetadataPolicy.from_data(json.loads(document))
            if resolved.canonical_json != document:
                raise MetadataPolicyError("policy resolution is not canonical")
            transaction.begin()
            state = self._connection.execute(
                "SELECT s.generation,s.active_policy_id,d.document "
                "FROM metadata_policy_state s JOIN metadata_policy_drafts d "
                "ON d.policy_id=s.active_policy_id WHERE s.singleton=1"
            ).fetchone()
            if state is None or state[0] != 1 or resolved.profile_id != state[1]:
                raise MetadataReportError(
                    "active metadata policy resolution is unavailable"
                )
            profile = MetadataPolicyProfile.from_data(json.loads(state[2]))
            if profile.policy_id != resolved.profile_id:
                raise MetadataReportError(
                    "active metadata policy resolution is unavailable"
                )
            requested = {
                f"{category}:{dict(resolved.options)[category]}"
                for category, destination in resolved.destinations
                if destination == "automatic"
            }
            if (
                state[0] == 1
                and state[1] == profile.policy_id
                and requested
                and not requested.issubset(cover_aware_qualified_policy_options())
            ):
                raise MetadataReportError(
                    "active metadata policy resolution is unqualified"
                )
            first_row = not _policy_resolution_stored(
                self._connection, resolved.resolved_id
            )
            self._connection.execute(
                "INSERT OR IGNORE INTO metadata_policy_resolutions("
                "generation,library_name,resolved_policy_id,document) VALUES(1,?,?,?)",
                (resolved.library, resolved.resolved_id, document),
            )
            if first_row:
                refresh_policy_settled_field_facts(
                    self._connection, resolved.resolved_id
                )
            stored = self._connection.execute(
                "SELECT resolved_policy_id,document FROM metadata_policy_resolutions "
                "WHERE generation=1 AND library_name=?",
                (resolved.library,),
            ).fetchone()
            if stored != (resolved.resolved_id, document):
                raise MetadataReportError(
                    "active metadata policy resolution is unavailable"
                )
            transaction.commit()
            return resolved.resolved_id
        except (
            MetadataReportError,
            MetadataPolicyError,
            sqlite3.Error,
            TypeError,
            ValueError,
        ) as error:
            transaction.rollback()
            if isinstance(error, MetadataReportError):
                raise
            raise MetadataReportError(
                "active metadata policy resolution is unavailable"
            ) from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def activate_metadata_policy(
        self,
        policy_id: str,
        expected_active_policy_id: str,
        resolutions: tuple[tuple[str, str, str], ...],
        activated_at: int,
        *,
        expected_active_generation: int,
        reconcile_current: bool = False,
    ) -> PolicyTransition | None:
        if (
            type(policy_id) is not str
            or type(expected_active_policy_id) is not str
            or type(expected_active_generation) is not int
            or expected_active_generation < 1
            or type(resolutions) is not tuple
            or resolutions != tuple(sorted(resolutions))
            or len(resolutions) != len({library for library, _, _ in resolutions})
            or any(
                type(library) is not str
                or not library
                or re.fullmatch(r"resolved_policy_[0-9a-f]{64}", resolved_id) is None
                or type(document) is not str
                or not 2 <= len(document.encode("utf-8")) <= 16_384
                for library, resolved_id, document in resolutions
            )
            or type(activated_at) is not int
            or activated_at < 0
            or type(reconcile_current) is not bool
        ):
            raise MetadataReportError("metadata policy activation is invalid")
        transaction = self._transaction("activate_metadata_policy")
        try:
            transaction.begin()
            state = self._connection.execute(
                "SELECT active_policy_id,generation,posture FROM metadata_policy_state WHERE singleton=1"
            ).fetchone()
            if state is None or state[2] not in {"review", "preview", "automatic"}:
                raise PolicyContentionError(
                    "stale", "metadata policy activation is stale"
                )
            if (
                state[0] != expected_active_policy_id
                or state[1] != expected_active_generation
            ):
                replay = self._connection.execute(
                    "SELECT transition_id,from_policy_id,to_policy_id,generation,state,total,acknowledged "
                    "FROM metadata_policy_transitions WHERE generation=?",
                    (state[1],),
                ).fetchone()
                if (
                    state[0] == policy_id
                    and state[1] == expected_active_generation + 1
                    and (policy_id != expected_active_policy_id or reconcile_current)
                    and replay is not None
                    and replay[1] == expected_active_policy_id
                    and replay[2] == policy_id
                    and replay[3] == expected_active_generation + 1
                ):
                    result = self.metadata_policy_transition()
                    if result is None or result.transition_id != replay[0]:
                        raise MetadataReportError(
                            "metadata policy transition is unavailable"
                        )
                    transaction.commit()
                    return result
                raise PolicyContentionError(
                    "stale", "metadata policy activation is stale"
                )
            if policy_id == state[0] and not reconcile_current:
                transaction.commit()
                return None
            active_transition = self._connection.execute(
                "SELECT state,acknowledged FROM metadata_policy_transitions WHERE generation=?",
                (state[1],),
            ).fetchone()
            if active_transition is not None and active_transition[0] == "processing":
                raise PolicyContentionError(
                    "processing", "metadata policy transition is processing"
                )
            # A new activation supersedes a finished transition the owner has
            # not dismissed, so its notice ends here. Its items and time stay
            # as recorded: Activity dates the transition by updated_at (#1369).
            self._connection.execute(
                "UPDATE metadata_policy_transitions SET acknowledged=1 "
                "WHERE generation=? AND acknowledged=0 AND state IN ('completed','completed_with_failures')",
                (state[1],),
            )
            draft = self._connection.execute(
                "SELECT document FROM metadata_policy_drafts WHERE policy_id=?",
                (policy_id,),
            ).fetchone()
            if draft is None:
                raise MetadataReportError("metadata policy draft is unavailable")
            profile = MetadataPolicyProfile.from_data(json.loads(draft[0]))
            if profile.policy_id != policy_id or profile.canonical_json != draft[0]:
                raise MetadataReportError("metadata policy draft is unavailable")
            automatic_options = {
                f"{category}:{dict(profile.options)[category]}"
                for category, destination in profile.destinations
                if destination == "automatic"
            }
            if automatic_options and (
                state[2] not in {"preview", "automatic"}
                or not automatic_options.issubset(
                    cover_aware_qualified_policy_options()
                )
            ):
                raise PolicyContentionError(
                    "unqualified",
                    "metadata policy automatic intent is unqualified outside preview",
                )
            generation = state[1] + 1
            # The id's hash input, not the wire version: the response document
            # moved to v2 (items_present), but changing this label would change
            # every stored transition id.
            material = (
                f"metadata-policy-transition-v1\0{state[0]}\0{policy_id}\0{generation}"
            )
            transition_id = (
                "policy_transition_" + hashlib.sha256(material.encode()).hexdigest()
            )
            cohort = self._connection.execute(
                "SELECT c.connection_name,c.library_name,c.item_id,c.proposal_set_id,c.report_id,"
                "c.review_case_id,c.checkpoint "
                + _CURRENT_REVIEW_FROM_SQL
                + " WHERE 1 ORDER BY c.connection_name,c.library_name,c.item_id"
            ).fetchall()
            # Before this activation retires its cohort, so only an earlier
            # activation's retirements are read (#1657).
            awaiting = self._connection.execute(_UNRETURNED_CASES_SQL).fetchall()
            parsed_resolutions = _parsed_activation_resolutions(
                policy_id, state[2], resolutions
            )
            configured = {library for library, _, _ in parsed_resolutions}
            if any(row[1] not in configured for row in cohort):
                raise MetadataReportError("metadata policy resolution scope changed")
            # Reactivating the unchanged policy ignores what it ignored.
            finished = (
                []
                if policy_id == state[0]
                else self._finished_works_turned_on(parsed_resolutions)
            )
            self._connection.execute(
                "INSERT INTO metadata_policy_transitions(transition_id,from_policy_id,to_policy_id,generation,state,total,acknowledged,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    transition_id,
                    state[0],
                    policy_id,
                    generation,
                    "processing",
                    len(cohort) + len(finished),
                    0,
                    activated_at,
                    activated_at,
                ),
            )
            first_rows = {
                resolved_id
                for _, resolved_id, _ in parsed_resolutions
                if not _policy_resolution_stored(self._connection, resolved_id)
            }
            self._connection.executemany(
                "INSERT INTO metadata_policy_resolutions(generation,library_name,resolved_policy_id,document) VALUES(?,?,?,?)",
                (
                    (generation, library, resolved_id, document)
                    for library, resolved_id, document in parsed_resolutions
                ),
            )
            for resolved_id in sorted(first_rows):
                refresh_policy_settled_field_facts(self._connection, resolved_id)
            for row in cohort:
                self._retire_for_policy_transition(transition_id, row, activated_at)
            for lineage, report_id in finished:
                self._prepare_for_policy_transition(
                    transition_id, lineage, report_id, activated_at
                )
            # A plan waiting for its connection on a retired case would wait for
            # good when the case cannot authorize it again: a changed policy's
            # case never returns, and the unchanged policy's returns without
            # its earlier generation's automatic decisions (#1599).
            self._supersede_retired_waiting_effects(
                tuple((row[0], row[1], row[2], row[5]) for row in cohort),
                policy_id == state[0],
                activated_at,
            )
            # A case an earlier activation retired and preparation never
            # readmitted returns only as a new episode, so its waiting plans
            # close whatever their origin and whatever this policy (#1657).
            self._supersede_retired_waiting_effects(
                tuple((row[0], row[1], row[2], row[3]) for row in awaiting),
                False,
                activated_at,
            )
            # Before the state moves, so each library's outgoing resolution is
            # still the active one: the owner's write permission follows the
            # policy they activate, and nothing else carries it (#1370).
            self._carry_field_effect_consents(
                tuple(
                    (library, resolved_id)
                    for library, resolved_id, _ in parsed_resolutions
                ),
                transition_id,
                activated_at,
            )
            changed = self._connection.execute(
                "UPDATE metadata_policy_state SET active_policy_id=?,generation=?,activated_at=? WHERE singleton=1 AND active_policy_id=? AND generation=?",
                (policy_id, generation, activated_at, state[0], state[1]),
            ).rowcount
            if changed != 1:
                raise PolicyContentionError(
                    "stale", "metadata policy activation is stale"
                )
            self._follow_transition_works(transition_id, activated_at)
            self._refresh_metadata_policy_transition(transition_id, activated_at)
            result = self.metadata_policy_transition()
            if result is None or result.transition_id != transition_id:
                raise MetadataReportError("metadata policy transition is unavailable")
            transaction.commit()
            return result
        except (
            MetadataReportError,
            MetadataPolicyError,
            ReviewCaseValueError,
            sqlite3.Error,
            ValueError,
            TypeError,
        ) as error:
            transaction.rollback()
            if isinstance(error, MetadataReportError):
                raise
            raise MetadataReportError(
                "metadata policy activation is unavailable"
            ) from error
        except BaseException:
            transaction.rollback()
            raise

    def _retire_for_policy_transition(
        self,
        transition_id: str,
        row: tuple[str, str, str, str, str, str, int],
        activated_at: int,
    ) -> None:
        """Retire one current case for an activation and queue its re-review."""
        connection, library, item, proposal_id, report_id, case_id, checkpoint = row
        transition = ReviewTransition(
            connection,
            library,
            item,
            checkpoint + 1,
            proposal_id,
            report_id,
            "retired",
            case_id,
            None,
            "policy_changed",
            "policy-activation-v1",
        )
        self._connection.execute(
            "INSERT INTO review_case_transitions(transition_id,connection_name,library_name,item_id,checkpoint,actor,from_review_case_id,to_review_case_id,proposal_set_id,report_id,kind,reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                transition.transition_id,
                connection,
                library,
                item,
                checkpoint + 1,
                transition.actor,
                case_id,
                None,
                proposal_id,
                report_id,
                "retired",
                "policy_changed",
            ),
        )
        updated = self._connection.execute(
            "UPDATE current_review_case_lineages SET review_case_id=NULL,transition_id=?,checkpoint=?,outcome='retired' "
            "WHERE connection_name=? AND library_name=? AND item_id=? AND review_case_id=? AND checkpoint=?",
            (
                transition.transition_id,
                checkpoint + 1,
                connection,
                library,
                item,
                case_id,
                checkpoint,
            ),
        ).rowcount
        # The current-review join reads the package, so an item that
        # fails reconciliation must not keep its old-policy case there
        # (#1369).
        retired = self._connection.execute(
            "UPDATE current_review_packages SET review_case_id=NULL,checkpoint=?,outcome='retired' "
            "WHERE connection_name=? AND library_name=? AND item_id=? AND review_case_id=? AND checkpoint=?",
            (checkpoint + 1, connection, library, item, case_id, checkpoint),
        ).rowcount
        if updated != 1 or retired != 1:
            raise MetadataReportError("metadata policy cohort changed")
        self._prepare_for_policy_transition(
            transition_id, (connection, library, item), report_id, activated_at
        )

    def _finished_works_turned_on(
        self, resolutions: list[tuple[str, str, str]]
    ) -> list[tuple[tuple[str, str, str], str]]:
        """Each finished work an activated resolution may give something to
        decide, with the report it was prepared from (#2735)."""
        return [
            ((connection, library, item), report_id)
            for library, _, document in resolutions
            for connection, item, report_id in self._connection.execute(
                "SELECT c.connection_name,c.item_id,c.report_id "
                + _FINISHED_WORK_TURNED_ON_FROM_SQL
                + "ORDER BY c.connection_name,c.item_id",
                (
                    library,
                    _still_ignored(
                        ResolvedMetadataPolicy.from_data(json.loads(document))
                    ),
                ),
            ).fetchall()
        ]

    def _prepare_for_policy_transition(
        self,
        transition_id: str,
        lineage: tuple[str, str, str],
        report_id: str,
        activated_at: int,
    ) -> None:
        """Queue one work's preparation under an activation, and record its item."""
        connection, library, item = lineage
        work = self._connection.execute(
            "SELECT work_id,scan_id,stage,state,report_id FROM review_preparation_work WHERE connection_name=? AND library_name=? AND item_id=?",
            (connection, library, item),
        ).fetchone()
        item_state = "failed" if work is None else "pending"
        failure = "pipeline_unavailable" if work is None else None
        work_id = None if work is None else work[0]
        if work is not None:
            restarted = None
            if work[2] == "provider" and work[4] != report_id:
                item_state = "failed"
                failure = "stale"
            elif work[2] not in {"extraction", "provider"} or work[3] in {
                "failed",
                "stale",
            }:
                if work[4] != report_id and not (
                    work[2] == "extraction" and work[4] is None
                ):
                    raise MetadataReportError("metadata policy cohort evidence changed")
                restarted = self._restart_metadata_policy_work(
                    work[0], work[2], report_id, activated_at
                )
            if restarted == "extraction" != work[2]:
                self._connection.execute(
                    _REQUEUE_SCAN_FOR_DISCOVERY_SQL,
                    (activated_at, activated_at, work[0], work[0], transition_id),
                )
            # A queued or discovering scan has yet to finish discovering its
            # library: it keeps that discovery, which leaves it processing,
            # rather than skipping or interrupting it. One whose discovery
            # failed is queued for another. Only a reopen moves the time past
            # the close and, as `_REOPEN_LATEST_SCAN_SQL`, starts no
            # rediscovery on the closed run's count: every work of the cohort
            # runs this, and an open scan keeps its count and never goes back
            # in time.
            self._connection.execute(
                _REDISCOVER_FAILED_LATEST_SCAN_SQL,
                (activated_at, activated_at, work[0]),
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
                (activated_at, activated_at, work[0]),
            )
        self._connection.execute(
            "INSERT INTO metadata_policy_transition_items(transition_id,connection_name,library_name,item_id,report_id,work_id,state,failure_code,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                transition_id,
                connection,
                library,
                item,
                report_id,
                work_id,
                item_state,
                failure,
                activated_at,
            ),
        )

    def _follow_transition_works(self, transition_id: str, updated_at: int) -> None:
        """Keep Preparation true for the works this transition restarted."""
        follow_requeued_works(
            self._connection,
            tuple(
                cast(str, row[0])
                for row in self._connection.execute(
                    "SELECT work_id FROM metadata_policy_transition_items "
                    "WHERE transition_id=? AND work_id IS NOT NULL",
                    (transition_id,),
                ).fetchall()
            ),
            updated_at,
        )

    def _refresh_metadata_policy_transition(
        self, transition_id: str, updated_at: int
    ) -> None:
        counts = self._connection.execute(
            "SELECT COUNT(*),COALESCE(SUM(state='complete'),0),COALESCE(SUM(state='failed'),0) FROM metadata_policy_transition_items WHERE transition_id=?",
            (transition_id,),
        ).fetchone()
        state = (
            "processing"
            if counts[1] + counts[2] < counts[0]
            else ("completed_with_failures" if counts[2] else "completed")
        )
        self._connection.execute(
            "UPDATE metadata_policy_transitions SET state=?,completed=?,failed=?,"
            "updated_at=? WHERE transition_id=?",
            (state, counts[1], counts[2], updated_at, transition_id),
        )

    @local_operation
    def metadata_policy_transition(self) -> PolicyTransition | None:
        try:
            row = self._connection.execute(
                "SELECT t.transition_id,t.from_policy_id,t.to_policy_id,t.generation,"
                "t.state,t.total,t.acknowledged,t.completed,t.failed,"
                "EXISTS(SELECT 1 FROM metadata_policy_transition_items i "
                "WHERE i.transition_id=t.transition_id) "
                "FROM metadata_policy_transitions t "
                "ORDER BY t.generation DESC LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            return PolicyTransition(
                row[0],
                row[1],
                row[2],
                row[3],
                row[4],
                row[7],
                row[5],
                row[8],
                bool(row[6]),
                "baseline" if row[3] == 1 else "activation",
                bool(row[9]),
            )
        except sqlite3.Error as error:
            raise MetadataReportError(
                "metadata policy transition is unavailable"
            ) from error

    @local_operation
    def retry_metadata_policy_transition(
        self, transition_id: str, retried_at: int
    ) -> PolicyTransition:
        transaction = self._transaction("retry_metadata_policy_transition")
        try:
            transaction.begin()
            row = self._connection.execute(
                "SELECT generation,state FROM metadata_policy_transitions WHERE transition_id=?",
                (transition_id,),
            ).fetchone()
            current = self._connection.execute(
                "SELECT generation FROM metadata_policy_state WHERE singleton=1"
            ).fetchone()
            if row is None or current != (row[0],):
                raise PolicyContentionError(
                    "stale", "metadata policy transition is stale"
                )
            # A regeneration drops the item rows and keeps the settled header
            # (ADR-0108); recounting none would write counts open refuses.
            if (
                self._connection.execute(
                    "SELECT 1 FROM metadata_policy_transition_items "
                    "WHERE transition_id=? LIMIT 1",
                    (transition_id,),
                ).fetchone()
                is None
            ):
                raise PolicyContentionError(
                    "stale", "metadata policy transition has no items"
                )
            failed = self._connection.execute(
                "SELECT connection_name,library_name,item_id,report_id,work_id FROM metadata_policy_transition_items WHERE transition_id=? AND state='failed'",
                (transition_id,),
            ).fetchall()
            for connection, library, item, report_id, work_id in failed:
                found = self._connection.execute(
                    "SELECT work_id,stage,state,report_id FROM review_preparation_work WHERE "
                    + (
                        "connection_name=? AND library_name=? AND item_id=?"
                        if work_id is None
                        else "work_id=?"
                    ),
                    (connection, library, item) if work_id is None else (work_id,),
                ).fetchone()
                if found is None:
                    # No preparation work exists to restart, so the item stays
                    # failed with its typed code.
                    continue
                work_id, work_stage, work_state, work_report = found
                if work_report not in (
                    {None, report_id} if work_stage == "extraction" else {report_id}
                ):
                    # The work moved on to a newer report, which prepares under
                    # the current policy: this item is superseded, not
                    # skipped, and keeps the stale code that says why (#1369).
                    self._connection.execute(
                        "UPDATE metadata_policy_transition_items SET work_id=?,state='complete',failure_code='stale',updated_at=? WHERE transition_id=? AND connection_name=? AND library_name=? AND item_id=?",
                        (work_id, retried_at, transition_id, connection, library, item),
                    )
                    continue
                restarted = None
                if work_state in {"failed", "stale"} or work_stage not in {
                    "extraction",
                    "provider",
                }:
                    restarted = self._restart_metadata_policy_work(
                        work_id, work_stage, report_id, retried_at
                    )
                self._connection.execute(
                    "UPDATE metadata_policy_transition_items SET work_id=?,state='pending',failure_code=NULL,updated_at=? WHERE transition_id=? AND connection_name=? AND library_name=? AND item_id=?",
                    (work_id, retried_at, transition_id, connection, library, item),
                )
                if restarted == "extraction" != work_stage:
                    self._connection.execute(
                        _REQUEUE_SCAN_FOR_DISCOVERY_SQL,
                        (retried_at, retried_at, work_id, work_id, transition_id),
                    )
                # Pending work is claimed only from a processing scan, and an
                # idle claim may already have closed this one (#1369).
                self._connection.execute(
                    _REDISCOVER_FAILED_LATEST_SCAN_SQL,
                    (retried_at, retried_at, work_id),
                )
                self._connection.execute(_REOPEN_LATEST_SCAN_SQL, (retried_at, work_id))
            self._follow_transition_works(transition_id, retried_at)
            self._refresh_metadata_policy_transition(transition_id, retried_at)
            result = self.metadata_policy_transition()
            if result is None or result.transition_id != transition_id:
                raise MetadataReportError("metadata policy transition is unavailable")
            transaction.commit()
            return result
        except (sqlite3.Error, MetadataReportError) as error:
            transaction.rollback()
            if isinstance(error, MetadataReportError):
                raise
            raise MetadataReportError(
                "metadata policy transition is unavailable"
            ) from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def acknowledge_metadata_policy_transition(
        self, transition_id: str, acknowledged_at: int
    ) -> PolicyTransition:
        transaction = self._transaction("acknowledge_metadata_policy_transition")
        try:
            transaction.begin()
            updated = self._connection.execute(
                "UPDATE metadata_policy_transitions SET acknowledged=1,updated_at=? WHERE transition_id=? AND state IN ('completed','completed_with_failures')",
                (acknowledged_at, transition_id),
            ).rowcount
            if updated != 1:
                running = self._connection.execute(
                    "SELECT 1 FROM metadata_policy_transitions "
                    "WHERE transition_id=? AND state='processing'",
                    (transition_id,),
                ).fetchone()
                raise PolicyContentionError(
                    "stale" if running is None else "processing",
                    "metadata policy transition cannot be acknowledged",
                )
            result = self.metadata_policy_transition()
            if result is None or result.transition_id != transition_id:
                raise PolicyContentionError(
                    "stale", "metadata policy transition is stale"
                )
            transaction.commit()
            return result
        except (sqlite3.Error, MetadataReportError) as error:
            transaction.rollback()
            if isinstance(error, MetadataReportError):
                raise
            raise MetadataReportError(
                "metadata policy transition is unavailable"
            ) from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def current_unapplied_count(self, library: str) -> int:
        """Count only current, undecided review cases for one configured library."""
        if type(library) is not str or not library:
            raise MetadataReportError("policy preview is unavailable")
        try:
            row = self._connection.execute(
                "SELECT count(*) "
                + _CURRENT_REVIEW_FROM_SQL
                + " WHERE c.library_name=?",
                (library,),
            ).fetchone()
            if row is None or type(row[0]) is not int or row[0] < 0:
                raise MetadataReportError("policy preview is unavailable")
            return row[0]
        except (sqlite3.Error, TypeError, ValueError) as error:
            raise MetadataReportError("policy preview is unavailable") from error

    @local_operation
    def current_policy_impact_pairs(
        self, library: str, limit: int
    ) -> tuple[int, tuple[tuple[MetadataReport, ProposalSet], ...]]:
        """Return bounded exact current review pairs for a no-effect policy preview."""
        if (
            type(library) is not str
            or not library
            or type(limit) is not int
            or not 1 <= limit <= 20
        ):
            raise MetadataReportError("policy preview is unavailable")
        transaction = self._transaction("current_policy_impact_pairs", deferred=True)
        try:
            transaction.begin()
            total_row = self._connection.execute(
                "SELECT count(*) "
                + _CURRENT_REVIEW_FROM_SQL
                + " WHERE c.library_name=?",
                (library,),
            ).fetchone()
            if total_row is None or type(total_row[0]) is not int or total_row[0] < 0:
                raise MetadataReportError("policy preview is unavailable")
            rows = self._connection.execute(
                "SELECT rc.document,mr.document,p.proposal_set_id,p.report_id,"
                "p.policy_version,p.document "
                + _CURRENT_REVIEW_FROM_SQL
                + " JOIN proposal_sets p ON p.proposal_set_id=rc.proposal_set_id "
                "AND p.report_id=rc.report_id" + " WHERE c.library_name=? "
                "ORDER BY c.connection_name,c.item_id,c.review_case_id LIMIT ?",
                (library, limit),
            ).fetchall()
            pairs_list: list[tuple[MetadataReport, ProposalSet]] = []
            for row in rows:
                case = ReviewCase.from_json(row[0])
                report = MetadataReport.from_json(row[1])
                proposal = ProposalSet.from_json(case.proposal_document)
                case_document, report_document = _validate_review_browse_row(
                    row[:2],
                    self._policy_destinations_for(report, proposal),
                    proposal_genre_list(
                        self._connection,
                        proposal.proposal_set_id,
                        report.target.library,
                    )[1],
                )
                case = ReviewCase.from_json(case_document)
                report = MetadataReport.from_json(report_document)
                proposal = ProposalSet.from_json(case.proposal_document)
                persisted_proposal = ProposalSet.from_json(
                    _validate_proposal_row(row[2:])
                )
                if persisted_proposal.to_json() != proposal.to_json():
                    raise MetadataReportError("policy preview is unavailable")
                pairs_list.append((report, proposal))
            pairs = tuple(pairs_list)
            if len(pairs) > total_row[0]:
                raise MetadataReportError("policy preview is unavailable")
            transaction.commit()
            return total_row[0], pairs
        except (sqlite3.Error, TypeError, ValueError) as error:
            transaction.rollback()
            raise MetadataReportError("policy preview is unavailable") from error
        except BaseException:
            transaction.rollback()
            raise

    def _finished_impact_pairs(
        self, draft: ResolvedMetadataPolicy, limit: int
    ) -> tuple[int, tuple[tuple[MetadataReport, ProposalSet], ...]]:
        """The finished works activating ``draft`` prepares again, and a sample.

        Call it inside the preview's snapshot.
        """
        scope = (draft.library, _still_ignored(draft))
        (total,) = self._connection.execute(
            "SELECT count(*) " + _FINISHED_WORK_TURNED_ON_FROM_SQL, scope
        ).fetchone()
        rows = self._connection.execute(
            "SELECT mr.document,p.proposal_set_id,p.report_id,p.policy_version,"
            "p.document "
            + _FINISHED_WORK_TURNED_ON_FROM_SQL
            + "ORDER BY c.connection_name,c.item_id LIMIT ?",
            (*scope, limit),
        ).fetchall()
        return total, tuple(
            (
                MetadataReport.from_json(row[0]),
                ProposalSet.from_json(_validate_proposal_row(row[1:])),
            )
            for row in rows
        )

    def _policy_destinations_for(
        self, report: MetadataReport, proposal: ProposalSet
    ) -> dict[str, str] | None:
        rows = self._connection.execute(
            "SELECT document FROM metadata_policy_resolutions "
            "WHERE library_name=? AND resolved_policy_id=? ORDER BY generation",
            (report.target.library, proposal.resolved_policy_id),
        ).fetchall()
        if not rows:
            # Generation 1 did not persist resolutions and used the original
            # evaluator semantics, irrespective of its identity-only binding.
            return None
        if any(len(row) != 1 or type(row[0]) is not str for row in rows):
            raise MetadataReportError("proposal policy resolution is unavailable")
        documents = {row[0] for row in rows}
        if len(documents) != 1:
            raise MetadataReportError("proposal policy resolution is unavailable")
        resolved = ResolvedMetadataPolicy.from_data(json.loads(next(iter(documents))))
        if (
            resolved.library != report.target.library
            or resolved.resolved_id != proposal.resolved_policy_id
        ):
            raise MetadataReportError("proposal policy resolution is unavailable")
        return human_review_destinations(resolved)


__all__ = ["SQLiteMetadataPolicyRepository"]


def _parsed_activation_resolutions(
    policy_id: str, posture: str, resolutions: tuple[tuple[str, str, str], ...]
) -> list[tuple[str, str, str]]:
    """Check each library's resolution belongs to the activated profile."""
    parsed_resolutions: list[tuple[str, str, str]] = []
    for library, resolved_id, document in resolutions:
        resolved = ResolvedMetadataPolicy.from_data(json.loads(document))
        if (
            resolved.profile_id != policy_id
            or resolved.library != library
            or resolved.resolved_id != resolved_id
            or resolved.canonical_json != document
            or (
                any(value == "automatic" for _, value in resolved.destinations)
                and (
                    posture not in {"preview", "automatic"}
                    or not {
                        f"{category}:{dict(resolved.options)[category]}"
                        for category, destination in resolved.destinations
                        if destination == "automatic"
                    }.issubset(cover_aware_qualified_policy_options())
                )
            )
        ):
            raise MetadataReportError("metadata policy resolution is invalid")
        parsed_resolutions.append((library, resolved_id, document))
    return parsed_resolutions


def _policy_resolution_stored(
    connection: sqlite3.Connection, resolved_policy_id: str
) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM metadata_policy_resolutions WHERE resolved_policy_id=? LIMIT 1",
            (resolved_policy_id,),
        ).fetchone()
        is not None
    )
