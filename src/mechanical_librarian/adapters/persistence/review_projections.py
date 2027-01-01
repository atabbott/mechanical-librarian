"""The review web projections: one consistent snapshot over six aggregates.

Every method here owns no table. Each opens one deferred snapshot through
`_consistent_review_read` and assembles a browser-facing view from the review
case, decision, cover-consideration, field-effect suspension, preparation and
metadata-policy aggregates, so the answer a reader gets is internally consistent even while a
writer is committing.

Splitting these out is what makes `CurrentReviewCaseStore` and
`ReviewLibraryStore` narrow enough for the composition root to satisfy without
handing the whole repository to the application layer.

Every seam crosses the boundary as a callable resolved
through the composing repository at call time. That is load-bearing rather than
stylistic: five review-web tests substitute `get_review_case`,
`read_current_library_page` and `read_current_attention_page` on
the composing repository *instance* -- to interleave a competing writer at an
exact statement, or to force a snapshot rollback -- and then drive
`read_current_review_case`, `read_review_library` and `read_review_attention`.
A bound method captured at construction would bypass every one of those
substitutions and leave the tests passing while testing nothing.

`read_staged_cover_preparation` is here rather than in `review_preparation.py`
because it reads the review case and its report to answer a pipeline question;
the preparation aggregate owns the staged work rows, not this projection.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from typing import Iterator, cast

from mechanical_librarian.adapters.persistence.activity_documents import (
    ActivityDocuments,
)
from mechanical_librarian.adapters.persistence.binding import _LinuxDatabaseBinding
from mechanical_librarian.adapters.persistence.cover_consideration_documents import (
    expand_cover_consideration,
)
from mechanical_librarian.adapters.persistence.decisions import (
    _automatic_decision_documents,
    field_change_waiting_sql,
    field_write_waiting_sql,
    owner_keeps_automatic_off,
    pin_in_force_sql,
)
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.field_effect_validation import (
    _automatic_decision_value,
)
from mechanical_librarian.adapters.persistence.genre_lists import proposal_genre_list
from mechanical_librarian.adapters.persistence.level_live_set import (
    target_level,
)
from mechanical_librarian.adapters.persistence.level_reconciliation import (
    case_level_unreconciled,
    current_level_offer,
    stored_level_offer_documents,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import (
    answer_written_sql,
)
from mechanical_librarian.adapters.persistence.owner_links import (
    current_owner_link,
    pending_owner_link,
)
from mechanical_librarian.adapters.persistence.review_cases import (
    ReviewAttentionPage,
    ReviewLibraryPage,
)
from mechanical_librarian.adapters.persistence.review_covers import (
    read_calibration_rows,
    read_cover_page,
    read_earlier_choice_preview,
    read_switch_previews,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    matching_check_given_up,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _ATTENTION_FACT_CURRENT_SQL,
    _AUTOMATIC_SAFETY_BLOCKED_SQL,
    _LATEST_PREPARATION_WORK_SQL,
    _NO_OFFER_RULE_SQL,
    _POLICY_ASK_ATTENTION_SQL,
    _episode_decision_sql,
    _read_as_own_sql,
    _resumed_decision_sql,
    _withdrawn_automatic_sql,
    asked_again_document_sql,
    carry_deferred_sql,
    carry_waiting_sql,
    cover_read_again_sql,
    library_edit_held_sql,
    lost_answer_sql,
)
from mechanical_librarian.adapters.persistence.schema import (
    _FIELD_EFFECT_COMPANION_DECISION_SQL,
    _policy_settles_choice_sql,
    _resume_offer_sql,
)
from mechanical_librarian.adapters.persistence.transactions import (
    ConnectionScoped,
    local_operation,
)
from mechanical_librarian.application.catalogue import TargetConnectionError
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.review_covers import (
    CalibrationRow,
    CoverKey,
    CoverPageSnapshot,
    CoverView,
)
from mechanical_librarian.application.review_pipeline import PipelineAction
from mechanical_librarian.application.review_web import (
    BROWSE_SCOPE_REUSE,
    CurrentReviewCaseSnapshot,
    LibraryLabels,
    LibraryLensFilter,
    LibraryRowLink,
    ReviewAttentionSnapshot,
    ReviewLibraryProgress,
    ReviewLibrarySnapshot,
    ValidatedDocumentCache,
)
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.human_decision import (
    DecisionScope,
    HumanDecision,
    HumanDecisionError,
)
from mechanical_librarian.domain.metadata_policy import ResolvedMetadataPolicy
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    ReportValueError,
    TargetFieldState,
)
from mechanical_librarian.domain.offer_without_asking import OFFER_RULES, OfferRule
from mechanical_librarian.domain.review_case import (
    ReviewCase,
    ReviewCaseValueError,
)
from mechanical_librarian.domain.review_field_classification import ReviewFieldCause

# The record's rows for the book of current case `:case`, each field's
# answer, as `{alias}` (ADR-0108).
_CASE_RECORD_ROWS_SQL = (
    "current_review_case_lineages {alias}_case JOIN owner_field_answers {alias} "
    "ON {alias}.connection_name={alias}_case.connection_name "
    "AND {alias}.library_name={alias}_case.library_name "
    "AND {alias}.item_id={alias}_case.item_id AND {alias}_case.review_case_id=:case"
)

# The owner's no-change decisions on case `?1`. A no-change names its human
# decision's case (`field_effect_validation` refuses another), so the case's
# few decisions lead, by index, instead of every no-change in the library
# (#2116).
_CASE_NO_CHANGE_DECISIONS_SQL = (
    "SELECT no_change.decision_id FROM human_decisions human "
    "CROSS JOIN field_effect_no_changes no_change "
    "ON no_change.decision_id=human.decision_id "
    "WHERE human.review_case_id=?1 AND no_change.review_case_id=?1"
)


class SQLiteReviewProjectionRepository(ConnectionScoped):
    """Assemble the browser's review views over one consistent snapshot."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        binding: _LinuxDatabaseBinding | None = None,
        *,
        require_staged_shadow_projection_current: Callable[[str, PipelineAction], None],
        get_review_case: Callable[[str], str],
        get_review_case_source_report: Callable[[str], MetadataReport],
        get_review_case_decisions: Callable[[str, str | None], tuple[str, ...]],
        get_review_case_history: Callable[[str, int], tuple[dict[str, object], ...]],
        description_advice: Callable[[str], dict[str, object] | None],
        current_cover_consideration_document: Callable[[str], str | None],
        cover_consideration_history: Callable[
            [str, int], tuple[dict[str, object], ...]
        ],
        read_current_library_page: Callable[
            [str | None, int, int, LibraryLensFilter | None, LibraryLabels, int],
            ReviewLibraryPage,
        ],
        read_current_attention_page: Callable[
            [str | None, int, int, LibraryLabels], ReviewAttentionPage
        ],
        read_current_library_progress: Callable[
            [LibraryLabels, int], ReviewLibraryProgress
        ],
        current_cover_authority: Callable[[], tuple[str | None, str | None]],
        current_resolved_metadata_policy: Callable[
            [str], ResolvedMetadataPolicy | None
        ],
        previous_field_values: Callable[
            [str, str, str, Mapping[str, object] | None],
            tuple[tuple[str, object], ...],
        ],
        written_field_values: Callable[[str], tuple[tuple[str, object], ...]],
        documents: ActivityDocuments,
    ) -> None:
        super().__init__(connection, binding)
        # Detail reads its case, proposal set and outcome sets once per exact
        # text (#2115).
        self._documents = documents
        self._require_staged_shadow_projection_current = (
            require_staged_shadow_projection_current
        )
        self.description_advice = description_advice
        self.get_review_case = get_review_case
        self.get_review_case_source_report = get_review_case_source_report
        self.get_review_case_decisions = get_review_case_decisions
        self.get_review_case_history = get_review_case_history
        self.current_cover_consideration_document = current_cover_consideration_document
        self.cover_consideration_history = cover_consideration_history
        self.read_current_library_page = read_current_library_page
        self.read_current_attention_page = read_current_attention_page
        self.read_current_library_progress = read_current_library_progress
        self._current_cover_authority = current_cover_authority
        self.current_resolved_metadata_policy = current_resolved_metadata_policy
        self._previous_field_values = previous_field_values
        self._written_field_values = written_field_values

    @contextmanager
    def _consistent_review_read(self) -> Iterator[None]:
        """Keep one review projection on one authoritative SQLite snapshot."""
        transaction = self._transaction("consistent_review_read", deferred=True)
        try:
            if self._binding is not None:
                self._binding.require_current()
            transaction.begin()
            yield
            transaction.commit()
            if self._binding is not None:
                self._binding.require_current()
        except TargetConnectionError:
            transaction.rollback()
            raise
        except MetadataReportError:
            transaction.rollback()
            raise
        except Exception as error:
            transaction.rollback()
            raise MetadataReportError("review snapshot is unavailable") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def read_staged_description_preparation(
        self, action: PipelineAction
    ) -> tuple[str, str]:
        if action.review_case_id is None:
            raise MetadataReportError("review case is unavailable")
        self._require_staged_shadow_projection_current(action.review_case_id, action)
        row = self._connection.execute(
            "SELECT c.document,r.document FROM review_cases c JOIN metadata_reports r ON r.report_id=c.report_id WHERE c.review_case_id=? AND c.report_id=?",
            (action.review_case_id, action.report_id),
        ).fetchone()
        if row is None:
            raise MetadataReportError("review case is unavailable")
        return str(row[0]), str(row[1])

    @local_operation
    def read_staged_cover_preparation(
        self, action: PipelineAction
    ) -> tuple[str, str, bool] | None:
        """Read only the claimed staged cover facts before F22 package cutover."""
        if action.review_case_id is None:
            raise MetadataReportError("review case is unavailable")
        try:
            self._require_staged_shadow_projection_current(
                action.review_case_id, action
            )
            row = self._connection.execute(
                "SELECT review.document,report.document FROM review_cases review "
                "JOIN metadata_reports report ON report.report_id=review.report_id "
                "WHERE review.review_case_id=? AND review.report_id=?",
                (action.review_case_id, action.report_id),
            ).fetchone()
            if row is None or len(row) != 2:
                raise MetadataReportError("review case is unavailable")
            case = ReviewCase.from_json(row[0])
            report = MetadataReport.from_json(row[1])
            if (
                case.review_case_id != action.review_case_id
                or case.report_id != report.report_id
            ):
                raise MetadataReportError("review case is unavailable")
            cover = next(
                (
                    proposal
                    for proposal in case.proposals
                    if proposal["destination"] == "cover"
                ),
                None,
            )
            # Every ReviewCase proposal carries a "result" object; the
            # surrounding except clause turns any drift into MetadataReportError.
            if (
                cover is None
                or cast("dict[str, object]", cover["result"])["outcome"] == "ineligible"
            ):
                return None
            return report.to_json(), str(cover["proposal_id"]), False
        except (
            sqlite3.Error,
            ReviewCaseValueError,
            ReportValueError,
            KeyError,
            TypeError,
        ) as error:
            raise MetadataReportError("review case is unavailable") from error

    def read_current_review_case(
        self, review_case_id: str, history_limit: int | None
    ) -> CurrentReviewCaseSnapshot:
        if history_limit is not None and (
            type(history_limit) is not int or not 1 <= history_limit <= 100
        ):
            raise MetadataReportError("review case snapshot is unavailable")
        with self._consistent_review_read():
            case_document = self.get_review_case(review_case_id)
            report = self.get_review_case_source_report(review_case_id)
            policy = self.current_resolved_metadata_policy(report.target.library)
            # The same read of the same case: its decisions are proved
            # against the document validated above, not a second read (#1202).
            decision_documents, earlier_documents = self._current_generation_decisions(
                self.get_review_case_decisions(review_case_id, case_document)
            )
            source_documents = self._automatic_source_outcome_documents(review_case_id)
            selected_values, earlier_values = self._automatic_selected_values(
                case_document,
                report,
                decision_documents,
                earlier_documents,
                source_documents,
            )
            checking = case_level_unreconciled(self._connection, review_case_id)
            # What the case's own verified writes put in each owner-entry
            # field: owner entry reads it as current (#1523, S5).
            written = dict(self._written_field_values(review_case_id))
            snapshot = CurrentReviewCaseSnapshot(
                level_offer_document=current_level_offer(
                    self._connection, review_case_id
                ),
                checking=checking,
                check_given_up=checking
                and matching_check_given_up(
                    self._connection,
                    target_level(self._connection).value,
                    review_case_id,
                ),
                link_pending=pending_owner_link(self._connection, review_case_id),
                description_advice=self.description_advice(review_case_id),
                case_document=case_document,
                report_document=report.to_json(),
                report=report,
                resolved_policy_document=None
                if policy is None
                else policy.canonical_json,
                decision_documents=decision_documents,
                automatic_source_outcome_documents=source_documents,
                final_outcome_document=self._latest_final_outcome_document(
                    case_document, policy
                ),
                automatic_selected_values=selected_values,
                earlier_automatic_values=earlier_values,
                history=(
                    ()
                    if history_limit is None
                    else self.get_review_case_history(review_case_id, history_limit)
                ),
                policy_attention_destinations=self._policy_attention_destinations(
                    review_case_id
                ),
                settled_choice_destinations=self._settled_choice_destinations(
                    review_case_id
                ),
                offer_rules=self._offer_rules(review_case_id),
                policy_kept_destinations=self._policy_kept_destinations(review_case_id),
                automatic_attention_destinations=self._automatic_attention_destinations(
                    review_case_id
                ),
                automatic_safety_suspended_destinations=self._automatic_attention_destinations(
                    review_case_id
                ),
                shadow_abstention_destinations=self._shadow_abstention_destinations(
                    review_case_id
                ),
                override_blocked_destinations=tuple(
                    blocked := self._override_blocked_destinations(review_case_id)
                ),
                written_cover_decision_ids=blocked.get("cover", frozenset()),
                suspended_destinations=self._field_effect_capability_suspended_destinations(
                    review_case_id
                ),
                suspension_causes=self._field_effect_capability_suspension_causes(
                    review_case_id
                ),
                cover_consideration_document=(
                    self.current_cover_consideration_document(review_case_id)
                ),
                cover_taste_verdict=self._cover_taste_verdict(review_case_id),
                cover_history=(
                    ()
                    if history_limit is None
                    else self.cover_consideration_history(review_case_id, history_limit)
                ),
                current_cover_selection=next(
                    (
                        row
                        for row in self._connection.execute(
                            " UNION ALL ".join(
                                f"SELECT current.selection_id,'{kind}',json_extract(selection.document,'$.candidate_artifact_id'),selection.decision_id FROM {kind}_cover_pointers current JOIN {kind}_cover_selections selection ON selection.selection_id=current.selection_id JOIN current_review_case_lineages lineage ON lineage.connection_name=current.connection_name AND lineage.library_name=current.library_name AND lineage.item_id=current.item_id WHERE lineage.review_case_id=?"
                                for kind in ("owner", "automatic")
                            ),
                            (review_case_id, review_case_id),
                        )
                    ),
                    None,
                ),
                current_cover_automatic_decision_id=(
                    self._current_cover_automatic_decision_id(review_case_id)
                ),
                cover_automatic_held=self._connection.execute(
                    "SELECT 1 FROM cover_automatic_held held "
                    "JOIN current_cover_considerations current "
                    "ON current.review_case_id=held.review_case_id "
                    "AND current.consideration_id=held.consideration_id "
                    "WHERE held.review_case_id=?",
                    (review_case_id,),
                ).fetchone()
                is not None,
                decision_effect_states=self._decision_effect_states(review_case_id),
                **self._record_states(review_case_id),
                earlier_cover_picture=read_earlier_choice_preview(
                    self._connection, review_case_id, served=False
                )
                is not None,
                pins=self._pins(review_case_id),
                change_waiting_destinations=tuple(
                    row[0]
                    for row in self._connection.execute(
                        "SELECT field.destination FROM (SELECT destination FROM "
                        "human_decisions WHERE review_case_id=:review_case_id UNION "
                        "SELECT destination FROM automatic_decisions WHERE "
                        "review_case_id=:review_case_id UNION SELECT 'description') "
                        "field WHERE "
                        + field_change_waiting_sql(
                            ":review_case_id", "field.destination"
                        )
                        + " ORDER BY field.destination",
                        {"review_case_id": review_case_id},
                    )
                ),
                no_change_decisions=tuple(
                    row[0]
                    for row in self._connection.execute(
                        _CASE_NO_CHANGE_DECISIONS_SQL,
                        (review_case_id,),
                    )
                ),
                write_waiting_destinations=tuple(
                    row[0]
                    for row in self._connection.execute(
                        "SELECT field.destination FROM (SELECT destination FROM "
                        "human_decisions WHERE review_case_id=:review_case_id UNION "
                        "SELECT destination FROM automatic_decisions WHERE "
                        "review_case_id=:review_case_id UNION SELECT 'description') "
                        "field WHERE "
                        + field_write_waiting_sql(
                            ":review_case_id", "field.destination"
                        )
                        + " ORDER BY field.destination",
                        {"review_case_id": review_case_id},
                    )
                ),
                previous_values=self._previous_field_values(
                    report.target.connection,
                    report.target.library,
                    report.target.item,
                    {
                        **{
                            field.destination.value: field.to_data()["value"]
                            for field in report.target.fields
                            if field.state is TargetFieldState.VALUE
                        },
                        **written,
                    },
                ),
                written_values=tuple(written.items()),
                preview=self._connection.execute(
                    "SELECT posture FROM metadata_policy_state WHERE singleton=1"
                ).fetchone()
                == ("preview",),
            )
        return snapshot

    def _pins(self, review_case_id: str) -> tuple[tuple[str, bool, str], ...]:
        """Each pin on the record of the case's book (ADR-0085, Amendment 2;
        ADR-0108), in force or not as read on this case (S15).

        The pinned value is the chosen value where the pinned answer chose
        one, and otherwise the value of that answer's case, read from the
        answer's own copy of its case's target field (ADR-0108), never from
        the case, which a regeneration deletes. The chosen value is parsed
        here, not extracted in SQL, which would read a JSON boolean as an
        integer. Kept apart so `read_current_review_case` stays under the
        code-size guide.
        """
        return tuple(
            (
                row[0],
                row[1] == 1,
                _canonical_json(
                    {
                        "destination": row[0],
                        "state": "value",
                        "value": json.loads(row[3])["value"],
                    }
                )
                if row[2] in {"accept", "owner_entered"}
                else row[4],
            )
            for row in self._connection.execute(
                "SELECT pinned.destination,"
                + pin_in_force_sql(":case", "pinned.destination")
                + ",human.outcome,human.selected_value_document,"
                "human.target_field_document FROM "
                + _CASE_RECORD_ROWS_SQL.format(alias="pinned")
                + " JOIN human_decisions human ON human.decision_id=pinned.answer_id "
                "AND human.outcome IN ('pin','keep_current','accept','owner_entered') "
                "WHERE pinned.pin_fingerprint IS NOT NULL "
                "AND json_type(human.target_field_document)='object' "
                "ORDER BY pinned.destination",
                {"case": review_case_id},
            )
        )

    def _record_states(self, review_case_id: str) -> dict[str, tuple[str, ...]]:
        """What the record of the case's book holds for the case page
        (ADR-0108): each field it holds an answer for; each with a Resume
        open over it, as requested or, once its scan ended with failures, as
        failed (the owner asks again, which requeues the scan, #1755); each
        that offers Resume (C0 `resume_offer`; a cover where the owner's
        cover took it over from Automatic, S9); each whose answer the case
        reads as its own (`_read_as_own_sql`), which decides the field here
        (C2b-15), a pin taken back only where Automatic decided it (C2b-27,
        C2b-28); each the owner withdrew beside Automatic's decision on the
        case, which then settles nothing (`_withdrawn_automatic_sql`); each
        the question check asks again here (`asked_again_sql`), with why and
        the earlier answer (`asked_again_document_sql`), and whether its write
        was lost with nothing to choose (`lost_answer_sql`, #3013), or left
        waiting for a plan or a Resume (`carry_waiting_sql`, ADR-0108); the
        record answer's decision for each the check put off here while its
        plan is in flight and that is not yet written, covers included, which
        the case shows as the owner's meanwhile (#2264); and the case's owner
        decisions a completed Resume took back, which no longer decide their
        field (D3). Kept apart so `read_current_review_case` stays under the
        code-size guide."""
        states: dict[str, list[str]] = {
            "held_destinations": [],
            "return_requested_destinations": [],
            "return_failed_destinations": [],
            "resume_offer_destinations": [],
            "own_answer_destinations": [],
            "asked_again_destinations": [],
            "asked_again_answers": [],
            "lost_answer_destinations": [],
            "carry_waiting_destinations": [],
            "put_off_decision_documents": [],
        }
        put_off_answers: list[tuple[str, str]] = []
        for (
            destination,
            opened,
            failed,
            offered,
            own,
            asked_again,
            lost,
            waiting,
            put_off,
            answer_id,
        ) in self._connection.execute(
            "SELECT held.destination,held.open_resume_id IS NOT NULL,"
            "EXISTS (SELECT 1 FROM owner_field_events failed "
            "WHERE failed.request_id=held.open_resume_id "
            "AND failed.kind='resume_failed'),CASE WHEN held.destination='cover' "
            "THEN EXISTS (SELECT 1 FROM owner_cover_selections took "
            "WHERE took.selection_id=held.cover_selection_id "
            "AND took.cover_took_over=1) ELSE "
            + _resume_offer_sql(":case", "held.destination")
            + " END,"
            + _read_as_own_sql("held", ":case", "held.destination")
            + ","
            + asked_again_document_sql("held", ":case", "held.destination")
            + ",EXISTS (SELECT 1 FROM review_case_field_facts lost_field "
            "WHERE lost_field.review_case_id=:case "
            "AND lost_field.destination=held.destination "
            "AND lost_field.has_owner_decision_actions=0) AND "
            + lost_answer_sql("held", ":case")
            + ","
            + carry_waiting_sql("held", ":case")
            + ",(SELECT put_off.document FROM human_decisions put_off "
            "WHERE put_off.decision_id=held.answer_id AND "
            + carry_deferred_sql("held", ":case")
            + "),held.answer_id FROM "
            + _CASE_RECORD_ROWS_SQL.format(alias="held")
            + " ORDER BY held.destination",
            {"case": review_case_id},
        ):
            states["held_destinations"].append(destination)
            if opened:
                states[
                    "return_failed_destinations"
                    if failed
                    else "return_requested_destinations"
                ].append(destination)
            if offered:
                states["resume_offer_destinations"].append(destination)
            if own:
                states["own_answer_destinations"].append(destination)
            if asked_again is not None:
                states["asked_again_destinations"].append(destination)
                states["asked_again_answers"].append(
                    json.dumps(
                        {"destination": destination, **json.loads(asked_again)},
                        sort_keys=True,
                    )
                )
                if lost:
                    states["lost_answer_destinations"].append(destination)
            if waiting and destination != "cover":
                states["carry_waiting_destinations"].append(destination)
            if put_off is not None:
                put_off_answers.append((answer_id, put_off))
        # Whether a put-off answer is written yet is asked only of those: no
        # index finds the rows carried from its root, so asking it of every
        # record row would read every owner decision for each.
        for answer_id, put_off in put_off_answers:
            (written,) = self._connection.execute(
                "SELECT " + answer_written_sql("?"), (answer_id,)
            ).fetchone()
            if not written:
                states["put_off_decision_documents"].append(put_off)
        return {
            **{name: tuple(values) for name, values in states.items()},
            "withdrawn_destinations": tuple(
                row[0]
                for row in self._connection.execute(
                    "SELECT DISTINCT decision.destination FROM human_decisions "
                    "decision WHERE decision.review_case_id=:case AND "
                    + _withdrawn_automatic_sql(":case", "decision.destination")
                    + " ORDER BY decision.destination",
                    {"case": review_case_id},
                )
            ),
            # Fields a value changed in Audiobookshelf holds against
            # Automatic (ADR-0085, Amendment 7).
            "library_edit_destinations": tuple(
                row[0]
                for row in self._connection.execute(
                    "SELECT edit.destination FROM current_review_case_lineages "
                    "edit_case JOIN owner_library_edits edit "
                    "ON edit.connection_name=edit_case.connection_name "
                    "AND edit.library_name=edit_case.library_name "
                    "AND edit.item_id=edit_case.item_id "
                    "WHERE edit_case.review_case_id=? AND "
                    + library_edit_held_sql("edit")
                    + " ORDER BY edit.destination",
                    (review_case_id,),
                )
            ),
            "covered_decision_ids": tuple(
                row[0]
                for row in self._connection.execute(
                    "SELECT decision.decision_id FROM human_decisions decision "
                    "WHERE decision.review_case_id=? AND "
                    + _resumed_decision_sql("decision")
                    + " ORDER BY decision.ordinal",
                    (review_case_id,),
                )
            ),
        }

    def _current_generation_decisions(
        self, decision_documents: tuple[str, ...]
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Split off field automatic decisions of an earlier policy generation.

        Leaving Automatic with the policy unchanged admits the same case again
        under a new generation (#1568). A field automatic decision recorded
        before stays on the case, bound to its own generation's outcome set,
        and decides nothing now, so the case reads that field as any case of
        the current generation does.

        In Preview, the earlier candidates come back separately so the case can
        show what Automatic chose before (#1575). Outside Preview an
        earlier-generation-only field is about to be decided again, so none
        are returned.
        """
        row = self._connection.execute(
            "SELECT generation,posture FROM metadata_policy_state WHERE singleton=1"
        ).fetchone()
        if row is None:
            return decision_documents, ()
        kept = []
        earlier = []
        for document in decision_documents:
            value = json.loads(document)
            if (
                type(value) is dict
                and value.get("schema_version") == "automatic-decision-v1"
                and type(value.get("policy_generation")) is int
                and value["policy_generation"] != row[0]
            ):
                if row[1] == "preview" and value.get("outcome") == "candidate":
                    earlier.append(document)
                continue
            kept.append(document)
        return tuple(kept), tuple(earlier)

    def _decision_effect_states(
        self, review_case_id: str
    ) -> tuple[tuple[str, str], ...]:
        """Whether each latest owner decision's write is in flight or written."""
        rows = self._connection.execute(
            "SELECT human.destination,MAX(CASE WHEN effect.state IN "
            "('claimed','applying','reconciling') THEN 2 WHEN effect.state='verified' "
            "THEN 1 ELSE 0 END) FROM human_decisions human JOIN field_effects effect "
            "ON effect.rowid IN (SELECT rowid FROM field_effects WHERE "
            "decision_id=human.decision_id UNION ALL SELECT rowid FROM field_effects "
            "WHERE " + _FIELD_EFFECT_COMPANION_DECISION_SQL + "=human.decision_id) "
            "WHERE human.review_case_id=? AND "
            + _episode_decision_sql("human")
            + " AND human.ordinal=(SELECT MAX(latest.ordinal) "
            "FROM human_decisions latest WHERE latest.review_case_id=human.review_case_id "
            "AND latest.destination=human.destination "
            "AND latest.outcome NOT IN ('pin','unpin')) GROUP BY human.destination "
            "ORDER BY human.destination",
            (review_case_id,),
        ).fetchall()
        return tuple(
            (row[0], "in_progress" if row[1] == 2 else "written")
            for row in rows
            if row[1] in {1, 2}
        )

    def _latest_final_outcome_document(
        self, case_document: str, policy: ResolvedMetadataPolicy | None
    ) -> str | None:
        """Read retained explanation independently of effect-bearing decisions."""
        if policy is None:
            return None
        case = self._documents.case(_canonical_json(json.loads(case_document)["case"]))
        row = self._connection.execute(
            "SELECT o.document,o.outcome_set_id,o.source_decision_set_id,s.generation "
            "FROM shadow_decision_outcomes o CROSS JOIN metadata_policy_state s "
            "WHERE s.singleton=1 AND o.review_case_id=? AND o.report_id=? "
            "AND o.proposal_set_id=? AND o.resolved_policy_id=? "
            "AND json_extract(o.document,'$.policy_generation')=s.generation "
            "ORDER BY o.evaluated_at DESC,o.outcome_set_id DESC LIMIT 1",
            (
                case.review_case_id,
                case.report_id,
                case.proposal_set_id,
                policy.resolved_id,
            ),
        ).fetchone()
        if row is None:
            return None
        outcome = self._documents.outcome(row[0])
        if (
            outcome.outcome_set_id != row[1]
            or outcome.source_decision_set_id != row[2]
            or outcome.policy_generation != row[3]
            or outcome.review_case_id != case.review_case_id
            or outcome.report_id != case.report_id
            or outcome.proposal_set_id != case.proposal_set_id
            or outcome.target_fingerprint != case.target_fingerprint
            or outcome.resolved_policy_id != policy.resolved_id
            or outcome.policy_profile_id != policy.profile_id
        ):
            raise MetadataReportError("review case snapshot is unavailable")
        return outcome.to_json()

    def _automatic_selected_values(
        self,
        case_document: str,
        report: MetadataReport,
        decision_documents: tuple[str, ...],
        earlier_documents: tuple[str, ...],
        source_documents: tuple[str, ...],
    ) -> tuple[
        tuple[tuple[str, dict[str, object]], ...],
        tuple[tuple[str, dict[str, object]], ...],
    ]:
        """Read the same exact value as effect authority within this snapshot.

        The first tuple maps each current candidate decision to its value and
        fails closed. The second maps a destination to the value its latest
        earlier-generation candidate chose; one that no longer binds is left
        out, so the case reads as it would without it (#1575). So is one the
        owner keeps Automatic off, on its field or another of its bundle, by
        the rows that refuse its decision or a hold that refuses its write:
        the page says turning Automatic on decides the field again.
        """
        decisions = tuple(
            AutomaticDecision.from_json(document)
            for document in decision_documents
            if json.loads(document).get("schema_version") == "automatic-decision-v1"
            and json.loads(document).get("outcome") == "candidate"
        )
        if not decisions and not earlier_documents:
            return (), ()
        case = self._documents.case(_canonical_json(json.loads(case_document)["case"]))
        row = self._connection.execute(
            "SELECT document FROM proposal_sets WHERE proposal_set_id=?",
            (case.proposal_set_id,),
        ).fetchone()
        if row is None:
            if decisions:
                raise MetadataReportError("review case snapshot is unavailable")
            return (), ()
        proposal = self._documents.proposal(row[0])
        _, genre_list = proposal_genre_list(
            self._connection,
            proposal.proposal_set_id,
            report.target.library,
            self._documents,
        )
        # Outcome ids repeat across generations, so each decision binds to the
        # outcome set of its own generation (#1575).
        sources = {
            (source.policy_generation, field.outcome_id): source
            for document in source_documents
            for source in (self._documents.outcome(document),)
            for field in source.outcomes
        }
        values: list[tuple[str, dict[str, object]]] = []
        try:
            for decision in decisions:
                value = _automatic_decision_value(
                    decision,
                    case,
                    report,
                    proposal,
                    sources[(decision.policy_generation, decision.source_outcome_id)],
                    genre_list,
                )
                if type(value) is not dict:
                    raise FieldEffectError("authority_binding")
                values.append((decision.decision_id, value))
        except (KeyError, FieldEffectError) as error:
            raise MetadataReportError("review case snapshot is unavailable") from error
        earlier: dict[str, tuple[int, dict[str, object], str | None]] = {}
        for document in earlier_documents:
            try:
                decision = AutomaticDecision.from_json(document)
                value = _automatic_decision_value(
                    decision,
                    case,
                    report,
                    proposal,
                    sources[(decision.policy_generation, decision.source_outcome_id)],
                    genre_list,
                )
            except (KeyError, ValueError, FieldEffectError):
                continue
            if (
                type(value) is dict
                and decision.policy_generation
                >= earlier.get(decision.destination, (0, {}, None))[0]
            ):
                earlier[decision.destination] = (
                    decision.policy_generation,
                    value,
                    decision.bundle_id,
                )
        return tuple(values), tuple(
            (destination, value)
            for destination, (generation, value, bundle) in sorted(earlier.items())
            if not owner_keeps_automatic_off(
                self._connection,
                case.review_case_id,
                {destination}
                if bundle is None
                else self._automatic_bundle_destinations(case.review_case_id, bundle),
                # Automatic decides again only in a later generation.
                generation + 1,
            )
        )

    def _automatic_bundle_destinations(
        self, review_case_id: str, bundle_id: str
    ) -> set[str]:
        """Every field of one automatic bundle on the case, whatever each
        member decided, as the mint drops the bundle all or none."""
        return {
            str(destination)
            for (destination,) in self._connection.execute(
                "SELECT destination FROM automatic_decisions WHERE review_case_id=? "
                "AND json_extract(document,'$.bundle_id')=?",
                (review_case_id, bundle_id),
            )
        }

    def _cover_taste_verdict(
        self, review_case_id: str
    ) -> tuple[str, str, str, int] | None:
        """The newest verdict on the case's current comparison, with its
        profile version, when it chose a cover and no owner selection, nor an
        automatic one on that comparison, has answered the work (J8)."""
        row = self._connection.execute(
            "SELECT verdict.verdict_id,version.document,verdict.document,"
            "(SELECT max(newest.version) FROM cover_taste_profile_versions newest) "
            "FROM current_review_case_lineages lineage "
            "JOIN current_cover_considerations pointer "
            "ON pointer.review_case_id=lineage.review_case_id "
            "JOIN cover_taste_verdicts verdict "
            "ON verdict.consideration_id=pointer.consideration_id "
            "JOIN cover_taste_profile_versions version "
            "ON version.version=verdict.version "
            "WHERE lineage.review_case_id=? "
            "AND verdict.rowid=(SELECT newest.rowid FROM cover_taste_verdicts newest "
            "WHERE newest.consideration_id=pointer.consideration_id "
            "ORDER BY newest.created_at DESC,newest.rowid DESC LIMIT 1) "
            "AND json_extract(verdict.document,'$.decision')='choose' "
            "AND NOT EXISTS (SELECT 1 FROM owner_cover_pointers current "
            "WHERE current.connection_name=lineage.connection_name "
            "AND current.library_name=lineage.library_name "
            "AND current.item_id=lineage.item_id "
            "UNION ALL SELECT 1 FROM automatic_cover_pointers current "
            "JOIN automatic_cover_selections answered "
            "ON answered.selection_id=current.selection_id "
            "WHERE current.connection_name=lineage.connection_name "
            "AND current.library_name=lineage.library_name "
            "AND current.item_id=lineage.item_id "
            "AND answered.consideration_id=pointer.consideration_id)",
            (review_case_id,),
        ).fetchone()
        if row is None:
            return None
        if any(type(value) is not str for value in row[:3]) or type(row[3]) is not int:
            raise MetadataReportError("review case snapshot is unavailable")
        return cast("tuple[str, str, str, int]", tuple(row))

    def _current_cover_automatic_decision_id(self, review_case_id: str) -> str | None:
        row = self._connection.execute(
            "SELECT selection.decision_id FROM current_review_case_lineages lineage "
            "JOIN current_cover_considerations current_cover "
            "ON current_cover.review_case_id=lineage.review_case_id "
            "JOIN automatic_cover_pointers current_selection ON "
            "current_selection.connection_name=lineage.connection_name AND "
            "current_selection.library_name=lineage.library_name AND "
            "current_selection.item_id=lineage.item_id "
            "JOIN automatic_cover_selections selection ON "
            "selection.selection_id=current_selection.selection_id AND "
            "selection.consideration_id=current_cover.consideration_id "
            "WHERE lineage.review_case_id=?",
            (review_case_id,),
        ).fetchone()
        if row is None:
            return None
        if len(row) != 1 or type(row[0]) is not str:
            raise MetadataReportError("review case snapshot is unavailable")
        return row[0]

    def _automatic_source_outcome_documents(
        self, review_case_id: str
    ) -> tuple[str, ...]:
        rows = self._connection.execute(
            "SELECT DISTINCT outcome_set.document, outcome_set.evaluated_at, "
            "outcome_set.outcome_set_id FROM automatic_decisions decision "
            "JOIN shadow_decision_outcomes outcome_set "
            "ON outcome_set.review_case_id=decision.review_case_id "
            "JOIN json_each(outcome_set.document,'$.outcomes') outcome "
            "ON json_extract(outcome.value,'$.outcome_id')="
            "json_extract(decision.document,'$.source_outcome_id') "
            "WHERE decision.review_case_id=? "
            "ORDER BY outcome_set.evaluated_at,outcome_set.outcome_set_id",
            (review_case_id,),
        ).fetchall()
        return tuple(cast(str, row[0]) for row in rows)

    def read_review_library(
        self,
        search: str | None,
        limit: int,
        offset: int,
        lens: LibraryLensFilter | None,
        library_labels: LibraryLabels = (),
        validated: ValidatedDocumentCache | None = None,
        now: int = 0,
    ) -> ReviewLibrarySnapshot:
        with self._consistent_review_read():
            page = self.read_current_library_page(
                search, limit, offset, lens, library_labels, now
            )
            projected_rows: list[
                tuple[
                    str | None,
                    str,
                    tuple[str, ...],
                    tuple[str, ...],
                    tuple[str, ...],
                    tuple[str, ...],
                    str | None,
                    int,
                    int,
                ]
            ] = []
            scopes: list[DecisionScope | None] = []
            links: list[LibraryRowLink | None] = []
            for (case_document, report_document), envelope in zip(
                page.rows, page.envelopes, strict=True
            ):
                if (
                    case_document is None
                    and '"schema_version":"review-terminal-work-v1"' in report_document
                ):
                    projected_rows.append(
                        (case_document, report_document, (), (), (), (), None, 0, 0)
                    )
                    scopes.append(None)
                    # A work with no report was never searched, so never linked.
                    links.append(None)
                    continue
                # The page read validated these envelopes from these bytes.
                if envelope is None:
                    raise MetadataReportError("review library is unavailable")
                case, case_id, report = envelope
                target = report["target"]
                if type(target) is not dict:
                    raise MetadataReportError("review library is unavailable")
                terminal = self._connection.execute(
                    _LATEST_PREPARATION_WORK_SQL,
                    (
                        target["connection"],
                        target["library"],
                        target["item"],
                    ),
                ).fetchone()
                terminal_document = (
                    None
                    if (
                        terminal is None
                        or terminal[4] != "failed"
                        or terminal[5] is None
                    )
                    else _canonical_json(
                        {
                            "attempt": terminal[2],
                            "check_given_up": case_id is not None
                            and case_level_unreconciled(self._connection, case_id)
                            and matching_check_given_up(
                                self._connection,
                                target_level(self._connection).value,
                                case_id,
                            ),
                            "connection": target["connection"],
                            "failure_root": terminal[6],
                            "item": target["item"],
                            "lane": terminal[1],
                            "library": target["library"],
                            "recovery_attempt": terminal[3],
                            "schema_version": "review-terminal-work-v1",
                            "status": terminal[5],
                            "work_id": terminal[0],
                        }
                    )
                )
                decisions, scope = (
                    ((), None)
                    if case is None
                    else self._browse_decision_documents(
                        cast("str", case_id), case, case_document, validated
                    )
                )
                scopes.append(scope)
                links.append(self._library_row_link(target, report_document))
                projected_rows.append(
                    (
                        case_document,
                        report_document,
                        decisions,
                        ()
                        if case_id is None
                        else self._automatic_attention_destinations(case_id),
                        ()
                        if case_id is None
                        else self._field_effect_capability_suspended_destinations(
                            case_id
                        ),
                        ()
                        if case_id is None
                        else self._shadow_abstention_destinations(case_id),
                        terminal_document,
                        0
                        if case_id is None
                        else self._current_attention_count(case_id),
                        0
                        if case_id is None
                        else self._connection.execute(
                            "SELECT COUNT(*) FROM "
                            + _CASE_RECORD_ROWS_SQL.format(alias="pinned").replace(
                                ":case", "?"
                            )
                            + " WHERE pinned.pin_fingerprint IS NOT NULL",
                            (case_id,),
                        ).fetchone()[0],
                    )
                )
            projected = tuple(projected_rows)
            snapshot = ReviewLibrarySnapshot(
                rows=projected,
                total=page.total,
                attention_total=page.attention_total,
                not_matched_total=page.not_matched_total,
                match_reasons=page.match_reasons,
                preparation_failed_total=page.preparation_failed_total,
                flagged_total=page.flagged_total,
                new_total=page.new_total,
                listing=page.listing,
                decision_scopes=tuple(scopes),
                links=tuple(links),
            )
        return snapshot

    def _library_row_link(
        self, target: dict[str, object], report_document: str
    ) -> LibraryRowLink | None:
        """One visible row's current link and its report's link facts (#1477).

        A point read per page row, inside the page's consistent read and
        never on the count path; the report is parsed only for a linked work.
        """
        link = current_owner_link(
            self._connection,
            cast(str, target["connection"]),
            cast(str, target["library"]),
            cast(str, target["item"]),
        )
        if link is None:
            return None
        facts = self._connection.execute(
            "SELECT json_extract(?,'$.owner_link')", (report_document,)
        ).fetchone()[0]
        return link, None if facts is None else json.loads(facts)

    def _browse_decision_documents(
        self,
        review_case_id: str,
        case: dict[str, object],
        case_document: str | None = None,
        validated: ValidatedDocumentCache | None = None,
    ) -> tuple[tuple[str, ...], DecisionScope | None]:
        """Validate only the decision documents attached to one visible row.

        The row's case is projected once, when its first decision has parsed,
        so every refusal is still raised at the step and in the order it was
        when each decision projected the case again (#1215). The scope goes
        out with the documents so the row's projection need not project the
        same case a third time. The page read derived `review_case_id` and
        `case` from `case_document`, so a scope retained for those exact bytes
        is the one this projection would build (#1226).
        """
        human_rows = self._connection.execute(
            "SELECT decision_id,proposal_id,target_fingerprint,destination,"
            "actor,outcome,selected_value_document,idempotency_digest,"
            "request_digest,occurred_at,document FROM human_decisions "
            "WHERE review_case_id=? AND "
            + _episode_decision_sql("human_decisions")
            + " ORDER BY ordinal",
            (review_case_id,),
        ).fetchall()
        documents: list[str] = []
        scope: DecisionScope | None = None
        # A level offer can be stored after the case, so the cached scope is
        # keyed by the case's bytes and every stored offer's (#1355, AC1).
        offer_documents = (
            stored_level_offer_documents(self._connection, review_case_id)
            if human_rows
            else ()
        )
        try:
            for row in human_rows:
                if len(row) != 11 or type(row[10]) is not str:
                    raise MetadataReportError("review library is unavailable")
                decision = HumanDecision.from_json(row[10])
                if scope is None and validated is not None:
                    scope = validated.reused(
                        BROWSE_SCOPE_REUSE, case_document, *offer_documents
                    )
                if scope is None:
                    scope = DecisionScope.of_browse_case(
                        review_case_id, case, offer_documents
                    )
                    if validated is not None:
                        validated.retain(
                            BROWSE_SCOPE_REUSE, scope, case_document, *offer_documents
                        )
                decision.validate_in(scope)
                if (
                    decision.decision_id,
                    decision.proposal_id,
                    decision.target_fingerprint,
                    decision.destination,
                    decision.actor,
                    decision.outcome,
                    _canonical_json(decision.selected_value),
                    decision.idempotency_digest,
                    decision.request_digest,
                    decision.occurred_at,
                ) != row[:10]:
                    raise MetadataReportError("review library is unavailable")
                documents.append(decision.to_json())
            documents.extend(
                _automatic_decision_documents(self._connection, review_case_id)
            )
        except (HumanDecisionError, TypeError) as error:
            raise MetadataReportError("review library is unavailable") from error
        return tuple(documents), scope

    def _current_attention_count(self, review_case_id: str) -> int:
        """Count the case's persisted attention facts that are current (#1232).

        A fact exists only for a current package and a stored report, so the
        package's self-join and the report join of the other attention reads
        add nothing here; leaving them out keeps planning this per-row read to
        a few dozen steps instead of about a thousand.
        """
        cover_authority = self._current_cover_authority()
        row = self._connection.execute(
            "SELECT count(*) FROM review_cases rc "
            "JOIN current_review_packages c ON c.review_case_id=rc.review_case_id "
            "JOIN review_attention_facts f ON f.connection_name=c.connection_name "
            "AND f.library_name=c.library_name AND f.item_id=c.item_id "
            "AND f.report_id=rc.report_id WHERE rc.review_case_id=? AND "
            + _ATTENTION_FACT_CURRENT_SQL,
            (review_case_id, *cover_authority),
        ).fetchone()
        if row is None or len(row) != 1 or type(row[0]) is not int or row[0] < 0:
            raise MetadataReportError("review library is unavailable")
        return row[0]

    def _policy_attention_destinations(self, review_case_id: str) -> tuple[str, ...]:
        return tuple(
            row[0]
            for row in self._connection.execute(
                "SELECT result.destination FROM review_cases rc "
                "JOIN metadata_reports mr ON mr.report_id=rc.report_id "
                "JOIN review_case_field_facts result ON result.review_case_id=rc.review_case_id "
                "WHERE rc.review_case_id=? AND "
                + _POLICY_ASK_ATTENTION_SQL
                + " ORDER BY result.destination",
                (review_case_id,),
            )
        )

    def _settled_choice_destinations(self, review_case_id: str) -> tuple[str, ...]:
        rows = self._connection.execute(
            "SELECT destination FROM review_case_field_facts "
            "WHERE review_case_id=? AND unresolved_choice=0 ORDER BY destination",
            (review_case_id,),
        ).fetchall()
        if any(type(row[0]) is not str for row in rows):
            raise MetadataReportError("review attention is unavailable")
        return tuple(row[0] for row in rows)

    def _offer_rules(self, review_case_id: str) -> tuple[tuple[str, OfferRule], ...]:
        rows = self._connection.execute(
            "SELECT result.destination,result.offer_rule "
            "FROM review_case_field_facts result JOIN review_cases rc "
            "ON rc.review_case_id=result.review_case_id "
            "WHERE result.review_case_id=? AND NOT "
            + _NO_OFFER_RULE_SQL
            + " ORDER BY result.destination",
            (review_case_id,),
        ).fetchall()
        if any(
            type(destination) is not str or rule not in OFFER_RULES
            for destination, rule in rows
        ):
            raise MetadataReportError("review attention is unavailable")
        return tuple((destination, rule) for destination, rule in rows)

    def _policy_kept_destinations(self, review_case_id: str) -> tuple[str, ...]:
        # Read from the policy the case's proposal set was evaluated under, by
        # the predicate its facts use: a fill's fact cannot say it (#1661).
        rows = self._connection.execute(
            "SELECT DISTINCT json_extract(result.value,'$.destination') "
            "FROM review_cases rc, json_each(rc.document,'$.results') result "
            "WHERE rc.review_case_id=? AND "
            + _policy_settles_choice_sql("rc.proposal_set_id")
            + " ORDER BY 1",
            (review_case_id,),
        ).fetchall()
        if any(type(row[0]) is not str for row in rows):
            raise MetadataReportError("review attention is unavailable")
        return tuple(row[0] for row in rows)

    def _automatic_attention_destinations(self, review_case_id: str) -> tuple[str, ...]:
        rows = self._connection.execute(
            "SELECT DISTINCT outcome.destination FROM shadow_outcome_field_facts outcome, "
            "automatic_safety_state safety WHERE outcome.review_case_id=? "
            "AND outcome.automatic_destination=1 AND ("
            + _AUTOMATIC_SAFETY_BLOCKED_SQL
            + ") ORDER BY 1",
            (review_case_id,),
        ).fetchall()
        if any(type(row[0]) is not str for row in rows):
            raise MetadataReportError("review attention is unavailable")
        return tuple(row[0] for row in rows)

    def _shadow_abstention_destinations(self, review_case_id: str) -> tuple[str, ...]:
        rows = self._connection.execute(
            "SELECT DISTINCT outcome.destination FROM shadow_outcome_field_facts outcome "
            "WHERE outcome.review_case_id=? AND outcome.disposition='abstention' ORDER BY 1",
            (review_case_id,),
        ).fetchall()
        if any(type(row[0]) is not str for row in rows):
            raise MetadataReportError("review attention is unavailable")
        return tuple(row[0] for row in rows)

    def _override_blocked_destinations(
        self,
        review_case_id: str,
    ) -> dict[str, frozenset[str]]:
        """Each destination whose decision cannot be replaced now, with the
        decisions whose write is checked; none while one is in flight (#2611)."""
        # An owner's own recorded decision is superseded by the next one. Only
        # an in-flight effect blocks scalar replacement; a verified cover effect
        # does too until the book is read again, because the comparison still
        # shows the cover it replaced. `record_human_decision` enforces this
        # exact boundary on write.
        rows = self._connection.execute(
            "SELECT DISTINCT recorded.destination,recorded.decision_id,"
            "effect.state<>'verified' FROM ("
            "SELECT destination,decision_id FROM automatic_decisions WHERE review_case_id=? "
            "UNION ALL "
            + " UNION ALL ".join(
                "SELECT 'cover',selection.decision_id FROM current_review_case_lineages lineage "
                f"JOIN {kind}_cover_pointers current ON "
                "current.connection_name=lineage.connection_name AND "
                "current.library_name=lineage.library_name AND current.item_id=lineage.item_id "
                f"JOIN {kind}_cover_selections selection ON selection.selection_id=current.selection_id "
                "WHERE lineage.review_case_id=?"
                for kind in ("owner", "automatic")
            )
            + " "
            "UNION ALL "
            "SELECT destination,decision_id FROM human_decisions WHERE review_case_id=?"
            ") recorded JOIN field_effects effect ON (effect.decision_id=recorded.decision_id OR "
            + _FIELD_EFFECT_COMPANION_DECISION_SQL
            + "=recorded.decision_id) "
            "WHERE effect.state IN ('claimed','applying','reconciling') OR "
            "(effect.state='verified' AND recorded.destination='cover' AND NOT "
            + cover_read_again_sql("?", "recorded.decision_id", "effect")
            + ") ORDER BY recorded.destination,recorded.decision_id",
            (review_case_id,) * 5,
        ).fetchall()
        if any(type(row[0]) is not str for row in rows):
            raise MetadataReportError("review attention is unavailable")
        in_flight = {destination for destination, _, flying in rows if flying}
        return {
            destination: frozenset(
                decision_id
                for written, decision_id, _ in rows
                if written == destination and destination not in in_flight
            )
            for destination, _, _ in rows
        }

    def _field_effect_capability_suspended_destinations(
        self,
        review_case_id: str,
    ) -> tuple[str, ...]:
        rows = self._connection.execute(
            "SELECT result.destination FROM current_review_case_lineages c "
            "JOIN review_case_field_facts result "
            "ON result.review_case_id=c.review_case_id "
            "WHERE result.review_case_id=? AND EXISTS(SELECT 1 "
            "FROM field_effect_suspensions suspension "
            "WHERE suspension.connection_name=c.connection_name AND ("
            "(suspension.scope='connection' AND suspension.destination='') OR "
            "(suspension.scope='destination' AND suspension.destination="
            "result.destination))) ORDER BY 1",
            (review_case_id,),
        ).fetchall()
        if any(type(row[0]) is not str for row in rows):
            raise MetadataReportError("review attention is unavailable")
        return tuple(row[0] for row in rows)

    def _field_effect_capability_suspension_causes(
        self,
        review_case_id: str,
    ) -> tuple[tuple[str, ReviewFieldCause], ...]:
        rows = self._connection.execute(
            "SELECT result.destination,(SELECT "
            "suspension.scope FROM field_effect_suspensions suspension "
            "WHERE suspension.connection_name=c.connection_name AND (("
            "suspension.scope='connection' AND suspension.destination='') OR "
            "(suspension.scope='destination' AND suspension.destination="
            "result.destination)) ORDER BY CASE "
            "suspension.scope WHEN 'connection' THEN 0 ELSE 1 END LIMIT 1) "
            "FROM current_review_case_lineages c JOIN review_case_field_facts result "
            "ON result.review_case_id=c.review_case_id "
            "WHERE result.review_case_id=? AND EXISTS(SELECT 1 FROM "
            "field_effect_suspensions suspension WHERE "
            "suspension.connection_name=c.connection_name AND (("
            "suspension.scope='connection' AND suspension.destination='') OR "
            "(suspension.scope='destination' AND suspension.destination="
            "result.destination))) ORDER BY 1",
            (review_case_id,),
        ).fetchall()
        causes: dict[str, ReviewFieldCause] = {
            "connection": "external_connection_failure",
            "destination": "external_field_failure",
        }
        if any(
            type(destination) is not str or scope not in causes
            for destination, scope in rows
        ):
            raise MetadataReportError("review attention is unavailable")
        return tuple((destination, causes[scope]) for destination, scope in rows)

    @local_operation
    def read_current_report_document(
        self, connection: str, library: str, item: str
    ) -> str | None:
        """Return one item's current report document, or ``None`` for no row.

        The same package row that puts a work in the library is what makes its
        report addressable, so a document reachable here is reachable there and
        nowhere else.

        Absence is a return value and a store fault is a raise, deliberately:
        the two mean different things to an owner -- there is no such work
        against this database cannot answer -- and a caller that had to read
        them off one exception could not tell them apart.  The document is
        returned unvalidated, as the browse listing's are; the projection that
        reads it reconstructs the domain report.
        """
        with self._consistent_review_read():
            row = self._connection.execute(
                "SELECT mr.document FROM current_review_packages ml "
                "JOIN metadata_reports mr ON mr.report_id=ml.report_id "
                "WHERE ml.connection_name=? AND ml.library_name=? AND ml.item_id=?",
                (connection, library, item),
            ).fetchone()
            if row is None:
                return None
            if type(row[0]) is not str:
                raise MetadataReportError("review report is unavailable")
            return row[0]

    def read_review_covers(
        self,
        view: CoverView,
        limit: int,
        after: CoverKey | None,
        review_case_id: str | None = None,
        *,
        before: CoverKey | None = None,
        search: str | None = None,
        show: int | str | None = None,
    ) -> CoverPageSnapshot:
        with self._consistent_review_read():
            return read_cover_page(
                self._connection,
                view,
                limit,
                after,
                review_case_id,
                self._current_cover_authority(),
                before=before,
                search=search,
                show=show,
            )

    def read_cover_calibration(self) -> tuple[CalibrationRow, ...]:
        with self._consistent_review_read():
            return read_calibration_rows(
                self._connection, self._current_cover_authority()
            )

    def read_switch_cover_previews(self, plan_id: str) -> frozenset[str]:
        with self._consistent_review_read():
            return read_switch_previews(self._connection, plan_id)

    def read_earlier_cover_choice_preview(self, review_case_id: str) -> str | None:
        with self._consistent_review_read():
            return read_earlier_choice_preview(self._connection, review_case_id)

    def read_history_cover_choice(
        self, review_case_id: str, consideration_id: str, decision_id: str
    ) -> tuple[str, str, str] | None:
        """The kind, comparison and decision of one History cover choice.

        Only an entry History names a picture for (#2276): the case is
        current, the comparison has a chosen or kept event with this
        decision, and the decision is one History joins, the same decisions
        the case reads. History's newest-50 page is not a bound: an older
        entry was shown when it was newer. Anything else is None; a store
        fault raises.
        """
        with self._consistent_review_read():
            if (
                self._connection.execute(
                    "SELECT 1 FROM current_review_case_lineages WHERE review_case_id=?",
                    (review_case_id,),
                ).fetchone()
                is None
            ):
                return None
            rows = self._connection.execute(
                "SELECT event.kind,consideration.document,report.document,"
                "report.document_digest,consideration.document_digest,"
                "consideration.report_id FROM cover_consideration_events event "
                "JOIN cover_considerations consideration "
                "ON consideration.consideration_id=event.consideration_id "
                "LEFT JOIN metadata_reports report "
                "ON report.report_id=consideration.report_id "
                "WHERE event.consideration_id=? AND event.review_case_id=? "
                "AND event.decision_id=? AND event.kind IN ('selected','kept_incumbent') "
                "LIMIT 2",
                (consideration_id, review_case_id, decision_id),
            ).fetchall()
            if len(rows) != 1:
                return None
            case_document = self.get_review_case(review_case_id)
            if json.loads(case_document).get("current") is not True:
                return None
            decision = next(
                (
                    document
                    for document in self._current_generation_decisions(
                        self.get_review_case_decisions(review_case_id, case_document)
                    )[0]
                    if json.loads(document).get("decision_id") == decision_id
                ),
                None,
            )
            if decision is None:
                return None
            return (
                str(rows[0][0]),
                expand_cover_consideration(*rows[0][1:]),
                decision,
            )

    def read_review_attention(
        self,
        search: str | None,
        limit: int,
        offset: int,
        library_labels: LibraryLabels = (),
    ) -> ReviewAttentionSnapshot:
        with self._consistent_review_read():
            page = self.read_current_attention_page(
                search, limit, offset, library_labels
            )
            snapshot = ReviewAttentionSnapshot(rows=page.rows, total=page.total)
        return snapshot

    def read_review_library_progress(
        self, library_labels: LibraryLabels = (), now: int = 0
    ) -> ReviewLibraryProgress:
        # Its work and field statements are one answer only on one snapshot.
        with self._consistent_review_read():
            progress = self.read_current_library_progress(library_labels, now)
        return progress
