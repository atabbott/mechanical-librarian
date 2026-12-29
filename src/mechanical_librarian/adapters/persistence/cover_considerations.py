"""The cover-consideration aggregate.

Owns the `cover_considerations` table, its `current_cover_considerations`
pointer, and the append-only `cover_consideration_events` history: the
candidate covers prepared for one review case, which one is current, and every
preparation, supersession, staleness and decision outcome recorded against it.

The lineage joins that keep a consideration bound to a still-current review
case travel with the methods that need them, over the shared connection.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, cast

from mechanical_librarian.adapters.persistence.cover_consideration_documents import (
    compact_cover_consideration,
    expand_cover_consideration,
)
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.field_effect_validation import (
    cover_pre_value,
)
from mechanical_librarian.adapters.persistence.library_edits import (
    cover_changed_in_library,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import (
    COVER_TAKEN_OVER_SQL,
)
from mechanical_librarian.adapters.persistence.retained_covers import (
    live_retained_cover,
    release_kept_retained_covers,
    retained_cover_store_has_room,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _AUTOMATIC_SAFETY_ROW_SQL,
    _OWNER_DECIDED_COVER_SQL,
    _OWNER_SELECTION_COPIES,
    _OWNER_SELECTION_COPY_JOIN_SQL,
)
from mechanical_librarian.adapters.persistence.transactions import (
    ConnectionScoped,
    local_operation,
)
from mechanical_librarian.application.cover_consideration import (
    SCHEMA_VERSION as COVER_CONSIDERATION_SCHEMA,
)
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationError,
    _validated_cover_consideration,
    cover_consideration_currentness_document,
)
from mechanical_librarian.application.cover_policy import (
    SCHEMA_VERSION as POLICY_REPORT_SCHEMA_VERSION,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity,
)
from mechanical_librarian.domain.audiobook_decision_qualification import (
    AudiobookQualificationError,
    identity_for_effect,
    qualification_manifest_sha256,
)
from mechanical_librarian.domain.automatic_decision import (
    AUTOMATIC_POSTURE,
    automatic_safety_row_permits,
)
from mechanical_librarian.domain.cover_automatic_decision import CoverAutomaticDecision
from mechanical_librarian.domain.cover_qualification_policy import (
    RECORDED_IDENTITIES,
    REPLACEMENT_TARGET_STATES,
    TASTE_REPLACEMENT_IDENTITY,
    TASTE_REPLACEMENT_TARGET_STATES,
    replacement_checked,
    replacement_record,
    taste_replacement_record,
)
from mechanical_librarian.domain.cover_taste import TASTE_JUDGE_FAULTS, avoidable_tie_in
from mechanical_librarian.domain.deterministic_cover_election import (
    strictly_better_cover_rank,
)
from mechanical_librarian.domain.field_effect import (
    FieldEffectError,
    FieldEffectOperation,
)
from mechanical_librarian.domain.human_decision import (
    AUTOMATIC_COVER_SELECTION_AUTHORITY_SCHEMA,
    COVER_SELECTION_AUTHORITY_SCHEMA,
    OWNER_COVER_EVENT_KINDS,
    HumanDecision,
    HumanDecisionError,
    keeps_unread_cover,
    manual_cover_eligible,
    owner_cover_selection_kind,
    validate_cover_confirmation,
)
from mechanical_librarian.domain.kindle_inspection import automatic_excluded_format
from mechanical_librarian.domain.metadata_policy import ResolvedMetadataPolicy
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetDestination,
)
from mechanical_librarian.domain.proposal_set import ProposalSet
from mechanical_librarian.domain.review_case import ReviewCase

if TYPE_CHECKING:
    from mechanical_librarian.adapters.persistence.cover_question_check import (
        CoverCarrier,
    )

# An automatic selection whose write has not started: none claimed,
# applying, reconciling or verified, and no retry whose request may have
# reached Audiobookshelf (#1363, #1402).
_UNWRITTEN_SQL = (
    "AND NOT EXISTS (SELECT 1 FROM field_effects effect "
    "WHERE effect.decision_id=selection.decision_id "
    "AND (effect.state IN ('claimed','applying','reconciling','verified') "
    "OR (effect.state='retryable' AND EXISTS (SELECT 1 "
    "FROM field_effect_events event WHERE event.plan_id=effect.plan_id "
    "AND event.kind='applying'))))"
)
# The document of a work's current cover selection, given its connection,
# library and item twice: the owner's pointer or Automatic's, never both.
_CURRENT_SELECTION_DOCUMENT_SQL = " UNION ALL ".join(
    f"SELECT selection.document FROM {kind}_cover_pointers current "
    f"JOIN {kind}_cover_selections selection "
    "ON selection.selection_id=current.selection_id "
    "WHERE current.connection_name=? AND current.library_name=? "
    "AND current.item_id=?"
    for kind in ("owner", "automatic")
)
# What the taste profile counts an owner's choice by, copied when the owner
# chooses as its eligibility reads them (ADR-0108): the offered candidate's
# transport digest and size, the comparison's art count and the report's
# file format. The last parameter is whether the choice took the cover over
# from Automatic (S9).
_OWNER_SELECTION_INSERT_SQL = (
    "INSERT INTO owner_cover_selections(selection_id,connection_name,"
    "library_name,item_id,decision_id,consideration_id,supersedes_selection_id,"
    "occurred_at,document,transport_sha256,width,height,offered_arts,"
    "report_format,cover_took_over) WITH selection(selection_id,connection_name,library_name,"
    "item_id,decision_id,consideration_id,supersedes_selection_id,occurred_at,"
    "document) AS (VALUES(?,?,?,?,?,?,?,?,?)) SELECT selection.*,"
    + ",".join(sql for _, sql in _OWNER_SELECTION_COPIES)
    + ",? FROM selection "
    + _OWNER_SELECTION_COPY_JOIN_SQL
)
# The selection `retire_stale_cover_decision` retires for cover decision `?`:
# its comparison is still its case's current one and it was not retired yet.
_STALE_COVER_DECISION_SQL = (
    "SELECT event.consideration_id,event.review_case_id "
    "FROM cover_consideration_events event "
    "JOIN current_cover_considerations current "
    "ON current.consideration_id=event.consideration_id "
    "WHERE event.decision_id=? AND event.kind='selected' "
    "AND current.review_case_id=event.review_case_id "
    "AND NOT EXISTS (SELECT 1 FROM cover_consideration_events stale "
    "WHERE stale.consideration_id=event.consideration_id "
    "AND stale.kind='stale' AND stale.decision_id=event.decision_id)"
)


def taste_switch_candidate(
    value: Mapping[str, Any],
    policy_report: Mapping[str, Any],
    verdict_document: str,
    protection: object,
) -> dict[str, Any] | None:
    """The candidate a taste verdict would switch to, or None (K4 gates 4-6).

    The verdict chooses a selectable candidate still in the comparison,
    other than the current cover, with a rank key and citations; the stage
    kept a fault-free cover and `protection` lets a preferred cover replace
    it, or the stage would replace a fault the judge cures; and the current
    cover's state is one the taste identity may change. Admission passes the
    comparison's own protection; the preview passes the one asked about.
    """
    chosen = json.loads(verdict_document)
    candidate = next(
        (
            item
            for item in value.get("candidates", ())
            if type(item) is dict
            and item.get("reference") == chosen.get("candidate_reference")
        ),
        None,
    )
    stage = policy_report.get("stage")
    if (
        chosen.get("decision") != "choose"
        or candidate is None
        or candidate.get("incumbent") is not False
        or candidate.get("selectable") is not True
        or not candidate.get("deterministic_citations")
        or type(candidate.get("deterministic_rank_key")) is not list
        or type(stage) is not dict
    ):
        return None
    if not (
        (
            stage.get("outcome") == "keep"
            and stage.get("reason") is None
            and protection == "unprotected"
        )
        or (
            stage.get("outcome") == "replace"
            and stage.get("reason") in TASTE_JUDGE_FAULTS
        )
    ):
        return None
    if policy_report.get("actual_target_state") not in TASTE_REPLACEMENT_TARGET_STATES:
        return None
    return cast("dict[str, Any]", candidate)


class SQLiteCoverConsiderationRepository(ConnectionScoped):
    """Persist, read and retire the cover considerations of one review case."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        *,
        revoke_automatic: Callable[[str, int], object] | None = None,
        current_cover_authority: Callable[[], tuple[str | None, str | None]],
        taste_switching: Callable[[], bool] = lambda: False,
        carry_cover: CoverCarrier,
    ) -> None:
        super().__init__(connection)
        self._carry_cover = carry_cover
        self._current_cover_authority = current_cover_authority
        self._taste_switching = taste_switching
        self.require_owner_cover: Callable[[str, str | None], None] = (
            self._unavailable_owner_cover
        )
        self._revoke_automatic = revoke_automatic or (lambda _decision, _at: None)

    def _check_cover_answer(self, value: Mapping[str, Any], occurred_at: int) -> None:
        """The cover check for a comparison just recorded or admitted again
        (#2154). Imported here: the check reads Book matching's level, whose
        module imports the schema this module is part of."""
        from mechanical_librarian.adapters.persistence.cover_question_check import (
            check_cover_answer,
        )

        check_cover_answer(self._connection, value, self._carry_cover, occurred_at)

    def check_published_cover_answer(
        self, review_case_id: str, occurred_at: int
    ) -> None:
        """The cover check over the case's current comparison, inside the
        transaction that publishes the case's package (#2154). The check
        first runs where the comparison is recorded, before projection; a
        new case's carried cover needs its published package, so that first
        check writes nothing and this one records it.

        A case that owes no cover answer reads no comparison
        (`cover_answer_owed`). The rest runs under one savepoint: a refusal,
        the comparison's evidence included, only puts the check off, for the
        schedule's retry, and publication commits (#2246). Anything else is a
        defect and propagates, as at the comparison's recording."""
        from mechanical_librarian.adapters.persistence.cover_question_check import (
            CHECK_REFUSALS,
            check_cover_answer,
            cover_answer_owed,
            put_off_refused_check,
        )

        if not cover_answer_owed(self._connection, review_case_id):
            return
        self._connection.execute("SAVEPOINT cover_published_check")
        try:
            value = self._published_consideration(review_case_id)
            if value is not None:
                check_cover_answer(
                    self._connection, value, self._carry_cover, occurred_at
                )
        except CHECK_REFUSALS:
            self._connection.execute("ROLLBACK TO cover_published_check")
            put_off_refused_check(self._connection, review_case_id, occurred_at)
        finally:
            self._connection.execute("RELEASE cover_published_check")

    def _published_consideration(self, review_case_id: str) -> Mapping[str, Any] | None:
        """The case's current comparison, expanded, unless it went stale."""
        row = self._connection.execute(
            "SELECT consideration.document,report.document,report.document_digest,"
            "consideration.document_digest,consideration.report_id "
            "FROM current_cover_considerations current "
            "JOIN cover_considerations consideration "
            "ON consideration.consideration_id=current.consideration_id "
            "LEFT JOIN metadata_reports report "
            "ON report.report_id=consideration.report_id "
            "WHERE current.review_case_id=? "
            "AND NOT EXISTS (SELECT 1 FROM cover_consideration_events event "
            "WHERE event.consideration_id=consideration.consideration_id "
            "AND event.kind='stale')",
            (review_case_id,),
        ).fetchone()
        if row is None:
            return None
        return cast("Mapping[str, Any]", json.loads(expand_cover_consideration(*row)))

    @staticmethod
    def _unavailable_owner_cover(_document: str, _artifact_id: str | None) -> None:
        raise HumanDecisionError("unavailable")

    def _admit_automatic_cover(self, document: str, occurred_at: int) -> None:
        """Mint automatic authority for the stage's fill or admitted replacement.

        A fill of a known-empty cover keeps the fixed-source-order path. A
        replacement of a populated cover is admitted only under a shadow
        identity with its own record: the measured one for a confirmed current
        cover (ADR-0093), the unconfirmed one for any other (ADR-0094). It
        needs room for its original in the retained store, unless the write
        replaces nothing (a 404 cover), and no owner choice or hold on the
        field; otherwise it stays the suggestion the policy report records.
        """
        # The mark is worked out again on each admission of the comparison
        # (K9): it goes first, so an admission that stops short, say while
        # safety is paused, leaves no Resume the stage could not act on.
        admitted = json.loads(document)
        self._connection.execute(
            "DELETE FROM cover_automatic_held WHERE review_case_id=? "
            "AND consideration_id=?",
            (admitted.get("review_case_id"), admitted.get("consideration_id")),
        )
        basis = self._cover_admission_basis(document)
        if basis is None:
            return
        value, policy_report, case, report, lineage, resolved, generation = basis
        self._connection.execute(
            "DELETE FROM cover_automatic_held WHERE review_case_id=?",
            (case.review_case_id,),
        )
        stage = cast("dict[str, object]", policy_report["stage"])
        reference = policy_report.get("recommended_candidate_reference")
        candidate = next(
            (
                row
                for row in value.get("candidates", ())
                if type(row) is dict and row.get("reference") == reference
            ),
            None,
        )
        if (
            candidate is None
            or candidate.get("incumbent") is not False
            or candidate.get("selectable") is not True
            or policy_report.get("status") != "recommended"
            or not candidate.get("deterministic_citations")
            or type(candidate.get("deterministic_rank_key")) is not list
        ):
            return
        qualification_identity: str | None
        if stage["outcome"] == "fill":
            if policy_report.get("actual_target_state") != "known_empty":
                return
            qualification_identity = None
            if report.audio is not None:
                current = next(
                    f.value
                    for f in report.target.fields
                    if f.destination is TargetDestination.COVER
                )
                qualification_identity = identity_for_effect(
                    "cover",
                    "cover_order",
                    "fixed_source_order",
                    current,
                    candidate.get("artifact_id"),
                )
                if qualification_identity is None:
                    return
                try:
                    qualification_manifest_sha256(qualification_identity)
                except AudiobookQualificationError:
                    return
        elif stage["outcome"] == "replace":
            qualification_identity = next(
                (
                    identity
                    for identity, state in REPLACEMENT_TARGET_STATES.items()
                    if policy_report.get("actual_target_state") == state
                ),
                None,
            )
            try:
                # A cover Audiobookshelf answered 404 for is written as
                # known-empty, so nothing is kept and no room is needed.
                current_cover = cover_pre_value(report)
            except FieldEffectError:
                return
            if (
                replacement_record(qualification_identity) is None
                or not replacement_checked(
                    audiobook=report.audio is not None,
                    target_state=policy_report.get("actual_target_state"),
                )
                or (
                    current_cover is not None
                    and not retained_cover_store_has_room(self._connection)
                )
            ):
                return
            if (
                self._connection.execute(
                    COVER_TAKEN_OVER_SQL, (case.review_case_id,)
                ).fetchone()
                is not None
            ):
                self._held_for_owner(case.review_case_id, value, occurred_at)
                return
            if cover_changed_in_library(
                self._connection, lineage, report.report_id, current_cover
            ):
                return
        else:
            return
        self._mint_cover_authority(
            document,
            value,
            case,
            lineage,
            resolved,
            generation,
            candidate,
            qualification_identity,
            cast("str | None", stage["reason"])
            if stage["outcome"] == "replace"
            else None,
            occurred_at,
            on_owner=lambda: self._held_for_owner(
                case.review_case_id, value, occurred_at
            ),
        )

    def _held_for_owner(
        self, review_case_id: str, value: Mapping[str, Any], occurred_at: int
    ) -> None:
        """Mark a comparison the stage would switch but for the owner (K9).

        Only the stage marks one: every admission gate passed except the
        owner's hold or choice, so Resume may show for this cover. Taste alone
        never does, because the judge never looks at an owner's cover.
        """
        self._connection.execute(
            "INSERT INTO cover_automatic_held(review_case_id,consideration_id,"
            "occurred_at) VALUES(?,?,?) ON CONFLICT(review_case_id) DO UPDATE SET "
            "consideration_id=excluded.consideration_id,occurred_at=excluded.occurred_at",
            (review_case_id, value["consideration_id"], occurred_at),
        )

    def _resume_automatic_cover(
        self, connection_name: str, library_name: str, item_id: str, changed_at: int
    ) -> None:
        """Hand the book's cover back to Automatic as its Resume completes (K9).

        Inside the completing transaction, after the record's answer went:
        the marks of the book's cases and its owner pointer are released,
        whichever selection the pointer names (an earlier build's
        regeneration may have repointed it), and admission runs again for the work's current
        comparison (ADR-0108). When the stage has nothing to switch, the
        cover stays as it is with no owner pointer, and a later comparison
        may switch it.
        """
        item = (connection_name, library_name, item_id)
        self._connection.execute(
            "DELETE FROM cover_automatic_held WHERE review_case_id IN ("
            "SELECT review_case_id FROM current_review_case_lineages "
            "WHERE connection_name=? AND library_name=? AND item_id=?)",
            item,
        )
        self._connection.execute(
            "DELETE FROM owner_cover_pointers WHERE connection_name=? "
            "AND library_name=? AND item_id=?",
            item,
        )
        row = self._connection.execute(
            "SELECT consideration.document,report.document,report.document_digest,"
            "consideration.document_digest,consideration.report_id "
            "FROM current_review_case_lineages lineage "
            "JOIN current_cover_considerations current "
            "ON current.review_case_id=lineage.review_case_id "
            "JOIN cover_considerations consideration "
            "ON consideration.consideration_id=current.consideration_id "
            "JOIN metadata_reports report ON report.report_id=consideration.report_id "
            "WHERE lineage.connection_name=? AND lineage.library_name=? "
            "AND lineage.item_id=?",
            item,
        ).fetchone()
        if row is not None:
            self._admit_automatic_cover(expand_cover_consideration(*row), changed_at)

    def _admit_taste_automatic_cover(
        self, consideration_id: str, verdict_id: str, occurred_at: int
    ) -> bool:
        """Mint automatic authority for one taste verdict, or nothing (K4).

        The gates run in a fixed order and the first that fails stores
        nothing, so the verdict stays a suggestion: Switching is Automatic,
        the taste identity has its record, the stage's admission basis
        holds, the verdict is the comparison's newest, under the active
        version, and chooses a selectable candidate other than the current
        cover; the stage kept a fault-free cover under "When another is
        preferred" or would replace a fault; the current cover's state is
        one the identity may change; the original has room to be kept; no
        hold; and the mint, which refuses over an owner's choice. Returns
        whether this verdict's selection is the work's current one.
        """
        if not self._taste_switching():
            return False
        record = taste_replacement_record()
        if record is None:
            return False
        row = self._connection.execute(
            "SELECT consideration.document,report.document,report.document_digest,"
            "consideration.document_digest,consideration.report_id "
            "FROM current_cover_considerations current "
            "JOIN cover_considerations consideration "
            "ON consideration.consideration_id=current.consideration_id "
            "LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id "
            "WHERE current.consideration_id=?",
            (consideration_id,),
        ).fetchone()
        if row is None:
            return False
        document = expand_cover_consideration(*row)
        basis = self._cover_admission_basis(document)
        if basis is None:
            return False
        value, policy_report, case, report, lineage, resolved, generation = basis
        verdict = self._connection.execute(
            "SELECT verdict.verdict_id,verdict.version,verdict.document "
            "FROM cover_taste_verdicts verdict WHERE verdict.consideration_id=? "
            "ORDER BY verdict.created_at DESC,verdict.rowid DESC LIMIT 1",
            (consideration_id,),
        ).fetchone()
        active = self._connection.execute(
            "SELECT max(version) FROM cover_taste_profile_versions"
        ).fetchone()[0]
        if verdict is None or verdict[0] != verdict_id or verdict[1] != active:
            return False
        candidate = taste_switch_candidate(
            value,
            policy_report,
            verdict[2],
            json.loads(value["policy_document"]).get("current_protection"),
        )
        if (
            candidate is None
            or not replacement_checked(
                audiobook=report.audio is not None,
                target_state=policy_report.get("actual_target_state"),
            )
            or avoidable_tie_in(value["candidates"], candidate, report.cover_sources)
        ):
            return False
        current = self._connection.execute(
            "SELECT json_extract(json_extract(selection.document,'$.decision_document'),"
            "'$.verdict_id') FROM automatic_cover_pointers current "
            "JOIN automatic_cover_selections selection "
            "ON selection.selection_id=current.selection_id "
            "WHERE current.connection_name=? AND current.library_name=? "
            "AND current.item_id=?",
            lineage,
        ).fetchone()
        if current is not None and current[0] == verdict_id:
            return True
        stage = cast("dict[str, object]", policy_report["stage"])
        try:
            current_cover = cover_pre_value(report)
        except FieldEffectError:
            return False
        if (
            (
                current_cover is not None
                and not retained_cover_store_has_room(self._connection)
            )
            or cover_changed_in_library(
                self._connection, lineage, report.report_id, current_cover
            )
            or self._connection.execute(
                COVER_TAKEN_OVER_SQL, (case.review_case_id,)
            ).fetchone()
            is not None
        ):
            return False
        return self._mint_cover_authority(
            document,
            value,
            case,
            lineage,
            resolved,
            generation,
            candidate,
            TASTE_REPLACEMENT_IDENTITY,
            cast("str | None", stage["reason"]),
            occurred_at,
            verdict_id=verdict_id,
            taste_version=cast(int, verdict[1]),
        )

    def _retire_unwritten_automatic_cover(
        self, review_case_id: str, policy_reference: object, occurred_at: int
    ) -> None:
        """Revoke an automatic switch a changed cover policy left unwritten.

        Current covers is in the cover policy, so a changed setting stales a
        planned switch before it writes. When the work is prepared again under
        the new policy, the selection is revoked as a superseded one is, so no
        screen shows the switch as chosen; the new comparison decides again.
        A switch whose write started stays, because it may have happened: one
        claimed, applying, reconciling or verified, or a retry whose request
        may have reached Audiobookshelf (#1363, #1402).
        """
        # A comparison prepared under no cover policy decides nothing again.
        if type(policy_reference) is not str:
            return
        row = self._connection.execute(
            "SELECT selection.decision_id,"
            "json_extract(json_extract(selection.document,'$.decision_document'),"
            "'$.policy_reference'),current.connection_name,current.library_name,"
            "current.item_id FROM current_review_case_lineages lineage "
            "JOIN automatic_cover_pointers current "
            "ON current.connection_name=lineage.connection_name "
            "AND current.library_name=lineage.library_name "
            "AND current.item_id=lineage.item_id "
            "JOIN automatic_cover_selections selection "
            "ON selection.selection_id=current.selection_id "
            "WHERE lineage.review_case_id=? " + _UNWRITTEN_SQL,
            (review_case_id,),
        ).fetchone()
        if row is None or row[1] == policy_reference:
            return
        self._revoke_automatic(row[0], occurred_at)
        self._connection.execute(
            "DELETE FROM automatic_cover_pointers "
            "WHERE connection_name=? AND library_name=? AND item_id=?",
            row[2:],
        )

    def _retire_unwritten_taste_covers(self, occurred_at: int, limit: int) -> int:
        """Revoke unwritten taste switches the owner's profile or Switching
        no longer stands behind (K6): each current one under an older
        profile version, or any while Switching is Suggest only. Its verdict
        shows as a suggestion again, and a newer version judges it again.
        Returns how many were revoked."""
        rows = self._connection.execute(
            "SELECT selection.decision_id,current.connection_name,"
            "current.library_name,current.item_id "
            "FROM automatic_cover_pointers current "
            "JOIN automatic_cover_selections selection "
            "ON selection.selection_id=current.selection_id "
            "WHERE json_extract(json_extract(selection.document,'$.decision_document'),"
            "'$.qualification_identity')=? "
            "AND (?=0 OR json_extract(json_extract(selection.document,"
            "'$.decision_document'),'$.taste_version')<"
            "(SELECT max(version) FROM cover_taste_profile_versions)) "
            + _UNWRITTEN_SQL
            + " ORDER BY selection.occurred_at,selection.selection_id LIMIT ?",
            (TASTE_REPLACEMENT_IDENTITY, int(self._taste_switching()), limit),
        ).fetchall()
        for decision_id, *lineage in rows:
            self._revoke_automatic(decision_id, occurred_at)
            self._connection.execute(
                "DELETE FROM automatic_cover_pointers "
                "WHERE connection_name=? AND library_name=? AND item_id=?",
                lineage,
            )
        return len(rows)

    def _cover_admission_basis(
        self, document: str
    ) -> (
        tuple[
            dict[str, Any],
            dict[str, Any],
            ReviewCase,
            MetadataReport,
            tuple[str, str, str],
            ResolvedMetadataPolicy,
            int,
        ]
        | None
    ):
        """Read what any automatic cover authority needs, or None to admit nothing.

        The consideration must be the case's current one over its current
        report and lineage, the provider must not be fetching, the posture
        must route ``cover_order`` to Automatic with ``fixed_source_order``,
        and automatic safety must permit it.
        """
        value = json.loads(document)
        if value.get("provider_fetching") is not False:
            return None
        policy_report_document = value.get("policy_report_document")
        if type(policy_report_document) is not str or not policy_report_document:
            return None
        try:
            policy_report = json.loads(policy_report_document)
        except json.JSONDecodeError:
            return None
        if (
            policy_report.get("schema_version") != POLICY_REPORT_SCHEMA_VERSION
            or policy_report.get("owner_ready") is not True
            or type(policy_report.get("stage")) is not dict
        ):
            return None
        case_row = self._connection.execute(
            "SELECT document FROM review_cases WHERE review_case_id=?",
            (value["review_case_id"],),
        ).fetchone()
        if case_row is None:
            return None
        case = ReviewCase.from_json(case_row[0])
        try:
            report = MetadataReport.from_json(value["report_document"])
        except (KeyError, TypeError, ValueError):
            return None
        # A work-route cover on an audiobook with no admitted recording is an
        # owner choice only; it never mints automatic authority (#1642).
        if report.audio is not None and not admitted_audiobook_identity(report):
            return None
        # Nor does a cover of an AZW3 or MOBI work until the owner has run its
        # qualification (#751, #1482).
        if automatic_excluded_format(report.file.format):
            return None
        if (
            report.report_id != case.report_id
            or report.report_id != value.get("report_id")
            or report.target.fingerprint != case.target_fingerprint
        ):
            return None
        target = case.target
        connection_name, library_name, item_id = (
            target.get("connection"),
            target.get("library"),
            target.get("item"),
        )
        if not (
            type(connection_name) is str
            and connection_name
            and type(library_name) is str
            and library_name
            and type(item_id) is str
            and item_id
        ):
            return None
        lineage = (connection_name, library_name, item_id)
        if self._connection.execute(
            "SELECT proposal_set_id,report_id,review_case_id FROM current_review_case_lineages "
            "WHERE connection_name=? AND library_name=? AND item_id=?",
            lineage,
        ).fetchone() != (case.proposal_set_id, case.report_id, case.review_case_id):
            return None
        if self._connection.execute(
            "SELECT report_id FROM current_metadata_reports WHERE connection_name=? "
            "AND library_name=? AND item_id=? AND file_identity=?",
            (*lineage, report.file.identity),
        ).fetchone() != (case.report_id,):
            return None
        if self._connection.execute(
            "SELECT consideration_id FROM current_cover_considerations WHERE review_case_id=?",
            (case.review_case_id,),
        ).fetchone() != (value.get("consideration_id"),):
            return None
        state = self._connection.execute(
            "SELECT s.generation,s.posture,r.document FROM metadata_policy_state s "
            "JOIN metadata_policy_resolutions r ON r.generation=s.generation "
            "AND r.library_name=? WHERE s.singleton=1",
            (library_name,),
        ).fetchone()
        if state is None or state[1] != AUTOMATIC_POSTURE:
            return None
        resolved = ResolvedMetadataPolicy.from_data(json.loads(state[2]))
        if (
            dict(resolved.destinations).get("cover_order") != "automatic"
            or dict(resolved.options).get("cover_order") != "fixed_source_order"
        ):
            return None
        safety = self._connection.execute(_AUTOMATIC_SAFETY_ROW_SQL).fetchone()
        if safety is None or not automatic_safety_row_permits(safety, "cover_order"):
            return None
        return value, policy_report, case, report, lineage, resolved, int(state[0])

    def _mint_cover_authority(
        self,
        document: str,
        value: dict[str, Any],
        case: ReviewCase,
        lineage: tuple[str, str, str],
        resolved: ResolvedMetadataPolicy,
        generation: int,
        candidate: dict[str, Any],
        qualification_identity: str | None,
        reason: str | None,
        occurred_at: int,
        *,
        verdict_id: str | None = None,
        taste_version: int | None = None,
        on_owner: Callable[[], None] = lambda: None,
    ) -> bool:
        """Record one automatic selection over the case's proposal alternative.

        Never over an owner's choice; a fill replaces an earlier automatic
        choice only with a strictly better rank, unless that choice is an
        unwritten one from an earlier comparison, while a replacement or a
        taste switch supersedes it. Returns whether it recorded one.
        """
        connection_name, library_name, item_id = lineage
        proposal_row = self._connection.execute(
            "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
            (case.proposal_set_id,),
        ).fetchone()
        if proposal_row is None:
            return False
        proposal = ProposalSet.from_json(proposal_row[0])
        cover = next(
            (
                result
                for result in proposal.results
                if result.destination is TargetDestination.COVER
            ),
            None,
        )
        if cover is None:
            return False
        alternative = next(
            (
                item
                for item in cover.alternatives
                if item.value.value == candidate["artifact_id"]
            ),
            None,
        )
        proposal_id = next(
            (
                item.get("proposal_id")
                for item in case.proposals
                if item.get("destination") == "cover"
            ),
            None,
        )
        if alternative is None or proposal_id != value["proposal_id"]:
            return False
        current = self._connection.execute(
            _CURRENT_SELECTION_DOCUMENT_SQL, (*lineage, *lineage)
        ).fetchone()
        prior = None if current is None else json.loads(current[0])
        if prior is not None and prior["kind"] == "owner":
            on_owner()
            return False
        # A fill not yet written that an earlier comparison chose is no
        # prior: the new comparison decides again, as after a cover policy
        # change (ADR-0093), and still supersedes it (#2329).
        if (
            prior is not None
            and qualification_identity not in RECORDED_IDENTITIES
            and (
                prior["consideration_id"] == value["consideration_id"]
                or self._connection.execute(
                    "SELECT 1 FROM automatic_cover_selections selection "
                    "WHERE selection.decision_id=? " + _UNWRITTEN_SQL,
                    (prior["decision_id"],),
                ).fetchone()
                is None
            )
            and not strictly_better_cover_rank(
                candidate["deterministic_rank_key"], prior.get("rank_key")
            )
        ):
            return False
        supersedes = None if prior is None else prior["decision_id"]
        decision = CoverAutomaticDecision.create(
            policy_option=(
                "fixed_source_order"
                if qualification_identity is None
                else qualification_identity.split(":", 1)[1]
            ),
            qualification_identity=qualification_identity,
            review_case_id=case.review_case_id,
            report_id=case.report_id,
            proposal_set_id=case.proposal_set_id,
            proposal_id=str(proposal_id),
            target_fingerprint=case.target_fingerprint,
            candidate_id=alternative.alternative_id,
            resolved_policy_id=resolved.resolved_id,
            policy_generation=generation,
            consideration_id=value["consideration_id"],
            consideration_digest=hashlib.sha256(document.encode()).hexdigest(),
            replay_digest=value["replay_digest"],
            policy_reference=value["policy_reference"],
            candidate_reference=candidate["reference"],
            artifact_id=candidate["artifact_id"],
            rank_key=tuple(candidate["deterministic_rank_key"]),
            citation_ids=tuple(sorted(set(candidate["deterministic_citations"]))),
            supersedes_decision_id=supersedes,
            occurred_at=occurred_at,
            reason=reason,
            verdict_id=verdict_id,
            taste_version=taste_version,
        )
        existing = self._connection.execute(
            "SELECT document FROM automatic_cover_selections WHERE decision_id=?",
            (decision.decision_id,),
        ).fetchone()
        if existing is not None:
            try:
                existing_document = json.loads(existing[0])
            except json.JSONDecodeError as error:
                raise MetadataReportError(
                    "cover automatic authority disagrees"
                ) from error
            if existing_document.get("decision_document") != decision.to_json():
                raise MetadataReportError("cover automatic authority disagrees")
            return True
        if supersedes is not None:
            self._revoke_automatic(supersedes, occurred_at)
        selection_id = (
            "cover_selection_" + hashlib.sha256(decision.to_json().encode()).hexdigest()
        )
        selection = _canonical_json(
            {
                "candidate_artifact_id": decision.artifact_id,
                "consideration_id": decision.consideration_id,
                "decision_document": decision.to_json(),
                "decision_id": decision.decision_id,
                "kind": "automatic",
                "rank_key": list(decision.rank_key),
                "schema_version": AUTOMATIC_COVER_SELECTION_AUTHORITY_SCHEMA,
                "selection_id": selection_id,
                "supersedes_selection_id": None
                if prior is None
                else prior["selection_id"],
            }
        )
        self._connection.execute(
            "INSERT INTO automatic_cover_selections(selection_id,connection_name,library_name,item_id,decision_id,consideration_id,supersedes_selection_id,occurred_at,document) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                selection_id,
                connection_name,
                library_name,
                item_id,
                decision.decision_id,
                decision.consideration_id,
                None if prior is None else prior["selection_id"],
                occurred_at,
                selection,
            ),
        )
        self._connection.execute(
            "INSERT INTO automatic_cover_pointers(connection_name,library_name,item_id,selection_id) VALUES(?,?,?,?) "
            "ON CONFLICT(connection_name,library_name,item_id) DO UPDATE SET selection_id=excluded.selection_id",
            (connection_name, library_name, item_id, selection_id),
        )
        self._record_cover_consideration_event(
            decision.consideration_id,
            decision.review_case_id,
            "selected",
            occurred_at,
            decision.decision_id,
        )
        return True

    def _retire_stale_cover_consideration(
        self,
        operation: FieldEffectOperation,
        state: str,
        changed_at: int,
    ) -> None:
        # A cover waiting for its connection keeps its consideration (#1415).
        if (
            state != "stale"
            or operation.plan.destination != "cover"
            or operation.failure == "connection"
        ):
            return
        row = self._connection.execute(
            "SELECT event.consideration_id,event.review_case_id "
            "FROM cover_consideration_events event "
            "JOIN current_cover_considerations current "
            "ON current.consideration_id=event.consideration_id "
            "WHERE event.decision_id=? AND event.kind='selected' "
            "AND current.review_case_id=event.review_case_id",
            (operation.plan.authority.decision_id,),
        ).fetchone()
        if row is None:
            return
        consideration_id, review_case_id = str(row[0]), str(row[1])
        self._record_cover_consideration_event(
            consideration_id,
            review_case_id,
            "stale",
            changed_at,
            operation.plan.authority.decision_id,
        )

    @local_operation
    def retire_stale_cover_decision(self, decision_id: str, changed_at: int) -> bool:
        """Retire a selected cover whose case ceased to be current before planning."""
        with self._connection:
            row = self._connection.execute(
                _STALE_COVER_DECISION_SQL, (decision_id,)
            ).fetchone()
            if row is None:
                return False
            self._record_cover_consideration_event(
                str(row[0]), str(row[1]), "stale", changed_at, decision_id
            )
        return True

    @local_operation
    def current_cover_consideration(
        self, review_case_id: str, replay_digest: str
    ) -> str | None:
        row = self._connection.execute(
            "SELECT consideration.document,report.document,report.document_digest,consideration.document_digest,consideration.report_id FROM current_cover_considerations current "
            "JOIN cover_considerations consideration ON consideration.consideration_id=current.consideration_id "
            "LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id "
            "JOIN current_review_case_lineages lineage ON lineage.review_case_id=current.review_case_id "
            "WHERE current.review_case_id=? AND consideration.replay_digest=? "
            "AND NOT EXISTS (SELECT 1 FROM cover_consideration_events event "
            "WHERE event.consideration_id=consideration.consideration_id "
            "AND event.kind='stale')",
            (review_case_id, replay_digest),
        ).fetchone()
        return None if row is None else expand_cover_consideration(*row)

    @local_operation
    def cover_consideration_decided(self, consideration_id: str) -> bool:
        """Whether the owner kept, chose or left the cover on the comparison;
        an automatic fill is no owner decision."""
        return (
            self._connection.execute(
                "SELECT 1 FROM cover_considerations consideration "
                "WHERE consideration.consideration_id=? AND "
                + _OWNER_DECIDED_COVER_SQL,
                (consideration_id,),
            ).fetchone()
            is not None
        )

    @local_operation
    def current_cover_consideration_level(self, review_case_id: str) -> str | None:
        """The Book matching level the case's current comparison was made at."""
        row = self._connection.execute(
            "SELECT json_extract(consideration.document,'$.work_identity_level') "
            "FROM current_cover_considerations current "
            "JOIN cover_considerations consideration "
            "ON consideration.consideration_id=current.consideration_id "
            "WHERE current.review_case_id=?",
            (review_case_id,),
        ).fetchone()
        return None if row is None or type(row[0]) is not str else row[0]

    @local_operation
    def current_cover_consideration_document(self, review_case_id: str) -> str | None:
        row = self._connection.execute(
            "SELECT consideration.document,report.document,report.document_digest,consideration.document_digest,consideration.report_id FROM current_cover_considerations current "
            "JOIN cover_considerations consideration ON consideration.consideration_id=current.consideration_id "
            "LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id "
            "JOIN current_review_case_lineages lineage ON lineage.review_case_id=current.review_case_id "
            "WHERE current.review_case_id=? "
            "AND NOT EXISTS (SELECT 1 FROM cover_consideration_events event "
            "WHERE event.consideration_id=consideration.consideration_id "
            "AND event.kind='stale')",
            (review_case_id,),
        ).fetchone()
        return None if row is None else expand_cover_consideration(*row)

    @local_operation
    def latest_cover_consideration_document(self, review_case_id: str) -> str | None:
        row = self._connection.execute(
            "SELECT consideration.document,report.document,report.document_digest,consideration.document_digest,consideration.report_id FROM current_cover_considerations current "
            "JOIN cover_considerations consideration "
            "ON consideration.consideration_id=current.consideration_id "
            "LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id "
            "JOIN current_review_case_lineages lineage "
            "ON lineage.review_case_id=current.review_case_id "
            "WHERE current.review_case_id=?",
            (review_case_id,),
        ).fetchone()
        return None if row is None else expand_cover_consideration(*row)

    def _record_cover_consideration_event(
        self,
        consideration_id: str,
        review_case_id: str,
        kind: str,
        occurred_at: int,
        decision_id: str | None = None,
    ) -> None:
        if decision_id is not None and self._connection.execute(
            "SELECT 1 FROM cover_consideration_events WHERE consideration_id=? AND kind=? AND decision_id=?",
            (consideration_id, kind, decision_id),
        ).fetchone() == (1,):
            return
        document = _canonical_json(
            {
                "consideration_id": consideration_id,
                "decision_id": decision_id,
                "kind": kind,
                "occurred_at": occurred_at,
                "review_case_id": review_case_id,
                "schema_version": "cover-consideration-event-v1",
            }
        )
        event_id = (
            "cover_consideration_event_"
            + hashlib.sha256(document.encode("utf-8")).hexdigest()
        )
        self._connection.execute(
            "INSERT OR IGNORE INTO cover_consideration_events(event_id,consideration_id,review_case_id,kind,decision_id,occurred_at,document) VALUES(?,?,?,?,?,?,?)",
            (
                event_id,
                consideration_id,
                review_case_id,
                kind,
                decision_id,
                occurred_at,
                document,
            ),
        )

    def atomic_cover_preparation(self, call: Callable[[], object]) -> object:
        """Serialize staged final-currentness and the durable consideration write."""
        if self._connection.in_transaction:
            return call()
        transaction = self._transaction("atomic_cover_preparation")
        try:
            transaction.begin()
            result = call()
            transaction.commit()
            return result
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def record_cover_consideration(
        self,
        document: str,
        *,
        review_case_id: str,
        report_id: str,
        replay_digest: str,
        supersedes_id: str | None,
        occurred_at: int,
        preparation_kind: str = "automatic_prepared",
        reviewer_access_revision: int | None = None,
        reviewer_asked: bool = False,
    ) -> str:
        try:
            value = json.loads(document)
            if (
                type(value) is not dict
                or value.get("schema_version") != COVER_CONSIDERATION_SCHEMA
                or value.get("review_case_id") != review_case_id
                or value.get("report_id") != report_id
                or value.get("replay_digest") != replay_digest
                or value.get("supersedes_id") != supersedes_id
                or _canonical_json(value) != document
            ):
                raise ValueError
            consideration_id = value["consideration_id"]
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise MetadataReportError("cover consideration is invalid") from error
        if preparation_kind not in {"automatic_prepared", "owner_retry_prepared"}:
            raise MetadataReportError("cover preparation kind is invalid")
        currentness_document = cover_consideration_currentness_document(document)
        transaction = self._transaction("record_cover_consideration")
        try:
            transaction.begin()
            if reviewer_access_revision is not None:
                row = self._connection.execute(
                    "SELECT revision FROM reviewer_access WHERE singleton=1"
                ).fetchone()
                current_revision = 1 if row is None else row[0]
                if current_revision != reviewer_access_revision:
                    raise MetadataReportError("cover consideration changed")
            existing = self._connection.execute(
                "SELECT consideration.document,report.document,report.document_digest,consideration.document_digest,consideration.report_id FROM cover_considerations consideration LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id WHERE consideration.consideration_id=?",
                (consideration_id,),
            ).fetchone()
            if existing is not None:
                if expand_cover_consideration(*existing) != document:
                    raise MetadataReportError("cover consideration disagrees")
                self._check_cover_answer(value, occurred_at)
                self._admit_automatic_cover(document, occurred_at)
                transaction.commit()
                return document
            current = self._connection.execute(
                "SELECT consideration_id FROM current_cover_considerations WHERE review_case_id=?",
                (review_case_id,),
            ).fetchone()
            actual_supersedes = None if current is None else current[0]
            if actual_supersedes != supersedes_id:
                raise MetadataReportError("cover consideration changed")
            report_row = self._connection.execute(
                "SELECT document,document_digest FROM metadata_reports WHERE report_id=?",
                (report_id,),
            ).fetchone()
            if (
                report_row is None
                or type(report_row[0]) is not str
                or hashlib.sha256(report_row[0].encode("utf-8")).hexdigest()
                != report_row[1]
            ):
                raise MetadataReportError("cover consideration is invalid")
            stored_document = compact_cover_consideration(document, report_row[0])
            self._connection.execute(
                "INSERT INTO cover_considerations(consideration_id,review_case_id,report_id,replay_digest,document_digest,supersedes_id,occurred_at,document,currentness_document) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    consideration_id,
                    review_case_id,
                    report_id,
                    replay_digest,
                    hashlib.sha256(document.encode("utf-8")).hexdigest(),
                    supersedes_id,
                    occurred_at,
                    stored_document,
                    currentness_document,
                ),
            )
            if supersedes_id is not None:
                self._record_cover_consideration_event(
                    supersedes_id, review_case_id, "superseded", occurred_at
                )
            self._connection.execute(
                "INSERT INTO current_cover_considerations(review_case_id,consideration_id) VALUES(?,?) "
                "ON CONFLICT(review_case_id) DO UPDATE SET consideration_id=excluded.consideration_id",
                (review_case_id, consideration_id),
            )
            self._record_cover_consideration_event(
                consideration_id, review_case_id, preparation_kind, occurred_at
            )
            # The owner's request to ask a failed answer again is met by a
            # comparison that asked, that holds no failed answer, or whose
            # failure came from an attempt of its own (a dispatch reviewer
            # access refused, or the owner's Retry that failed live), so a
            # projection that fails after it commits does not ask again under
            # the same request; one that copied a failure carries the attempt
            # it copied and keeps the request for the next projection (#2289,
            # #2292).
            superseded = self._connection.execute(
                "SELECT json_extract(document,'$.reviewer_attempt_id') "
                "FROM cover_considerations WHERE consideration_id=?",
                (supersedes_id,),
            ).fetchone()
            superseded_attempt = None if superseded is None else superseded[0]
            if (
                reviewer_asked
                or value.get("reviewer_failure") is None
                or value.get("reviewer_attempt_id") != superseded_attempt
            ):
                self._connection.execute(
                    "UPDATE review_preparation_work SET cover_reask=0 "
                    "WHERE review_case_id=? AND cover_reask=1",
                    (review_case_id,),
                )
            self._connection.execute(
                "DELETE FROM cover_automatic_held WHERE review_case_id=?",
                (review_case_id,),
            )
            self._retire_unwritten_automatic_cover(
                review_case_id, value.get("policy_reference"), occurred_at
            )
            # The record's unwritten cover from an earlier case is checked
            # against this comparison first, so Automatic's admission reads
            # the pointer it leaves (#2154, #2240).
            self._check_cover_answer(value, occurred_at)
            self._admit_automatic_cover(document, occurred_at)
            transaction.commit()
        except sqlite3.Error as error:
            transaction.rollback()
            raise MetadataReportError("cover consideration is unavailable") from error
        except BaseException:
            transaction.rollback()
            raise
        return document

    @local_operation
    def cover_consideration_history(
        self, review_case_id: str, limit: int = 50
    ) -> tuple[dict[str, object], ...]:
        rows = self._connection.execute(
            "SELECT event.document,consideration.document,report.document,report.document_digest,consideration.document_digest,consideration.report_id FROM "
            "cover_consideration_events event JOIN cover_considerations consideration "
            "ON consideration.consideration_id=event.consideration_id "
            "LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id "
            "WHERE event.review_case_id=? ORDER BY event.occurred_at DESC,event.event_id DESC LIMIT ?",
            (review_case_id, min(max(limit, 1), 50)),
        ).fetchall()
        items = []
        for row in rows:
            event = json.loads(row[0])
            event["consideration_document"] = expand_cover_consideration(*row[1:])
            items.append(event)
        return tuple(items)

    def _record_cover_decision_outcome(
        self,
        decision: HumanDecision,
        consideration_id: str | None,
        confirmation: dict[str, object] | None,
        *,
        validate_only: bool = False,
        took_over: bool = False,
        took_over_exact: bool | None = None,
    ) -> None:
        if decision.destination != "cover":
            if consideration_id is not None or confirmation is not None:
                raise HumanDecisionError("invalid_choice")
            return
        if consideration_id is None:
            raise HumanDecisionError("stale")
        kind = OWNER_COVER_EVENT_KINDS.get(decision.outcome)
        if kind is None:
            raise HumanDecisionError("invalid_choice")
        existing = self._connection.execute(
            "SELECT consideration_id,kind FROM cover_consideration_events "
            "WHERE decision_id=? AND kind IN "
            "('selected','kept_incumbent','no_action')",
            (decision.decision_id,),
        ).fetchone()
        if existing is not None:
            if existing != (consideration_id, kind):
                raise HumanDecisionError("idempotency_conflict")
        recorded = self._connection.execute(
            "SELECT document FROM owner_cover_selections WHERE decision_id=?",
            (decision.decision_id,),
        ).fetchone()
        if (
            recorded is not None
            and json.loads(recorded[0]).get("confirmation") != confirmation
        ):
            raise HumanDecisionError("idempotency_conflict")
        row = self._connection.execute(
            "SELECT consideration.document,review.document,report.document,report.document_digest,consideration.document_digest,consideration.report_id FROM current_cover_considerations current "
            "JOIN cover_considerations consideration "
            "ON consideration.consideration_id=current.consideration_id "
            "LEFT JOIN metadata_reports report ON report.report_id=consideration.report_id "
            "JOIN review_cases review ON review.review_case_id=current.review_case_id "
            "JOIN current_review_case_lineages lineage ON lineage.review_case_id=review.review_case_id "
            "JOIN current_review_packages package ON package.review_case_id=lineage.review_case_id AND package.report_id=lineage.report_id AND package.proposal_set_id=lineage.proposal_set_id "
            "WHERE current.review_case_id=? AND current.consideration_id=?",
            (decision.review_case_id, consideration_id),
        ).fetchone()
        if row is None:
            raise HumanDecisionError("stale")
        try:
            expanded_document = expand_cover_consideration(row[0], *row[2:])
            consideration, report = _validated_cover_consideration(expanded_document)
            case = ReviewCase.from_json(row[1])
            if (
                consideration["policy_reference"],
                consideration["replay_reference"],
            ) != self._current_cover_authority():
                raise HumanDecisionError("stale")
            if (
                consideration["proposal_id"] != decision.proposal_id
                or consideration["target_fingerprint"] != decision.target_fingerprint
            ):
                raise HumanDecisionError("stale")
            selected, valid_choice = _owner_selected_candidate(decision, consideration)
        except (KeyError, TypeError, json.JSONDecodeError) as error:
            raise MetadataReportError("cover consideration is unavailable") from error
        target = case.target
        connection_name, library_name, item_id = (
            target.get("connection"),
            target.get("library"),
            target.get("item"),
        )
        if not all(
            type(item) is str and item
            for item in (connection_name, library_name, item_id)
        ):
            raise MetadataReportError("cover consideration is unavailable")
        current = self._connection.execute(
            _CURRENT_SELECTION_DOCUMENT_SQL,
            (connection_name, library_name, item_id) * 2,
        ).fetchone()
        prior = None if current is None else json.loads(current[0])
        confirmation = validate_cover_confirmation(confirmation)
        if existing is not None:
            if prior is None or prior["decision_id"] != decision.decision_id:
                raise HumanDecisionError("stale")
            return
        if confirmation["expected_selection_id"] != (
            None if prior is None else prior["selection_id"]
        ):
            raise HumanDecisionError("stale")
        # Putting an original back needs its switch still listed with no
        # removal. Like every refusal here, it is decided before anything
        # commits (#1363, D3; ADR-0091).
        if (
            selected is not None
            and decision.outcome == "accept"
            and selected.get("candidate_kind") == "retained"
            and live_retained_cover(
                self._connection,
                cast(str, connection_name),
                cast(str, library_name),
                cast(str, item_id),
            )
            != (
                selected.get("original_sha256"),
                selected.get("plan_id"),
                selected.get("decision_id"),
            )
        ):
            raise HumanDecisionError("stale")
        # The decision repository calls this before checking the prior effect,
        # then again just before publication. Files and acquisition are external
        # to SQLite: their bounded recheck does not promise cross-store atomicity.
        if validate_only:
            return
        if not valid_choice or (
            decision.outcome != "accept"
            and confirmation["confirm_unverified_match"] is True
        ):
            raise HumanDecisionError("invalid_choice")
        if (
            selected is not None
            and decision.outcome == "accept"
            and (
                selected["match_state"] == "match_not_confirmed"
                and confirmation["confirm_unverified_match"] is not True
            )
        ):
            raise HumanDecisionError("invalid_choice")
        try:
            self.require_owner_cover(
                expanded_document,
                None if selected is None else cast(str, selected["artifact_id"]),
            )
        except CoverConsiderationError as error:
            raise HumanDecisionError(error.code) from error
        selection_id = (
            "cover_selection_"
            + hashlib.sha256(decision.to_json().encode("utf-8")).hexdigest()
        )
        selection_document = _owner_selection_document(
            decision,
            selected,
            consideration_id,
            confirmation,
            expanded_document,
            dict(case.target),
            selection_id,
            None if prior is None else cast(str, prior["selection_id"]),
        )
        self._connection.execute(
            _OWNER_SELECTION_INSERT_SQL,
            (
                selection_id,
                connection_name,
                library_name,
                item_id,
                decision.decision_id,
                consideration_id,
                None if prior is None else prior["selection_id"],
                decision.occurred_at,
                selection_document,
                # A choice over the owner's own takes over what that one did,
                # so the fact survives every later choice (S9); a carried
                # choice copies its root's exactly (#2154).
                int(
                    took_over_exact
                    if took_over_exact is not None
                    else took_over
                    or (
                        prior is not None
                        and self._connection.execute(
                            "SELECT 1 FROM owner_cover_selections "
                            "WHERE selection_id=? AND cover_took_over=1",
                            (prior["selection_id"],),
                        ).fetchone()
                        is not None
                    )
                ),
            ),
        )
        # The owner's choice takes the work from Automatic in the same
        # transaction: no work has both pointers (ADR-0108).
        self._connection.execute(
            "DELETE FROM automatic_cover_pointers WHERE connection_name=? "
            "AND library_name=? AND item_id=?",
            (connection_name, library_name, item_id),
        )
        self._connection.execute(
            "INSERT INTO owner_cover_pointers(connection_name,library_name,item_id,selection_id) VALUES(?,?,?,?) "
            "ON CONFLICT(connection_name,library_name,item_id) DO UPDATE SET selection_id=excluded.selection_id",
            (connection_name, library_name, item_id, selection_id),
        )
        self._record_cover_consideration_event(
            consideration_id,
            decision.review_case_id,
            kind,
            decision.occurred_at,
            decision.decision_id,
        )
        if decision.outcome == "keep_current":
            release_kept_retained_covers(
                self._connection,
                cast(str, connection_name),
                cast(str, library_name),
                cast(str, item_id),
                decision.occurred_at,
            )


def _owner_selected_candidate(
    decision: HumanDecision, consideration: Mapping[str, object]
) -> tuple[dict[str, object] | None, bool]:
    """The candidate an owner cover decision names, and whether it may name it.

    Accept names one manually eligible candidate that is not the current
    cover, which may be the retained original; keep names the current cover,
    or nothing when the comparison could not read it (#1865); reject names
    nothing.
    """
    candidates = cast("list[dict[str, object]]", consideration["candidates"])
    if decision.outcome == "accept":
        selected = next(
            (
                candidate
                for candidate in candidates
                if decision.selected_value
                == {"kind": "cover", "value": candidate["artifact_id"]}
            ),
            None,
        )
        return selected, (
            selected is not None
            and selected["incumbent"] is not True
            and manual_cover_eligible(selected)
        )
    if decision.outcome == "keep_current":
        selected = next(
            (candidate for candidate in candidates if candidate["incumbent"] is True),
            None,
        )
        return selected, decision.selected_value is None and (
            selected is not None or keeps_unread_cover(consideration)
        )
    return None, decision.selected_value is None


def _owner_selection_document(
    decision: HumanDecision,
    selected: dict[str, object] | None,
    consideration_id: str,
    confirmation: dict[str, object],
    expanded_document: str,
    target: dict[str, object],
    selection_id: str,
    supersedes_selection_id: str | None,
) -> str:
    """The canonical cover-selection authority document of one owner choice."""
    candidate_kind, retained_plan_id = owner_cover_selection_kind(
        decision.outcome, selected
    )
    return _canonical_json(
        {
            "candidate_artifact_id": (
                None if selected is None else selected["artifact_id"]
            ),
            "candidate_kind": candidate_kind,
            "consideration_id": consideration_id,
            "decision_document": decision.to_json(),
            "decision_id": decision.decision_id,
            "kind": "owner",
            "rank_key": (
                None if selected is None else selected["deterministic_rank_key"]
            ),
            "retained_plan_id": retained_plan_id,
            "schema_version": COVER_SELECTION_AUTHORITY_SCHEMA,
            "confirmation": confirmation,
            "observed_identity": None if selected is None else selected["identity"],
            "candidate_reference": None if selected is None else selected["reference"],
            "original_sha256": None
            if selected is None
            else selected["original_sha256"],
            "preview_sha256": None if selected is None else selected["preview_sha256"],
            "consideration_digest": hashlib.sha256(
                expanded_document.encode()
            ).hexdigest(),
            "target": target,
            "selection_id": selection_id,
            "supersedes_selection_id": supersedes_selection_id,
        }
    )


__all__ = ["SQLiteCoverConsiderationRepository"]
