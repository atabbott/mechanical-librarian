"""Clean-state SQLite repository for immutable reports and ProposalSets."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import sys
from _thread import RLock
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from threading import Event, Lock
from typing import Any, cast
from urllib.parse import quote

from mechanical_librarian.adapters.persistence import genre_answers
from mechanical_librarian.adapters.persistence.activity_documents import (
    ActivityDocuments,
)
from mechanical_librarian.adapters.persistence.activity_facts import ActivityFactStore
from mechanical_librarian.adapters.persistence.binding import (
    _BoundConnection,
    _connect_bound,
    _LinuxDatabaseBinding,
    _LinuxDirectoryChain,
    _PortableDatabaseAuthority,
    _reject_database_sidecars,
    _validate_connection_binding,
    _validate_delete_mode_header,
)
from mechanical_librarian.adapters.persistence.catalogue import CatalogueReadAdmission
from mechanical_librarian.adapters.persistence.cover_considerations import (
    SQLiteCoverConsiderationRepository,
)
from mechanical_librarian.adapters.persistence.cover_taste import (
    SQLiteCoverTasteRepository,
)
from mechanical_librarian.adapters.persistence.cover_taste_judge import (
    SQLiteCoverTasteJudgeRepository,
)
from mechanical_librarian.adapters.persistence.crash_recovery import (
    recover_private_bindings,
)
from mechanical_librarian.adapters.persistence.database_creation import create_database
from mechanical_librarian.adapters.persistence.decisions import (
    SQLiteDecisionRepository,
)
from mechanical_librarian.adapters.persistence.description_advice import (
    SQLiteDescriptionAdviceRepository,
)
from mechanical_librarian.adapters.persistence.duplicate_candidates import (
    read_duplicate_candidates,
)
from mechanical_librarian.adapters.persistence.field_effect_activity import (
    SQLiteFieldEffectActivityRepository,
)
from mechanical_librarian.adapters.persistence.field_effects import (
    SQLiteFieldEffectRepository,
)
from mechanical_librarian.adapters.persistence.file_health import read_file_health
from mechanical_librarian.adapters.persistence.genre_lists import (
    current_genre_list,
    proposal_genre_list,
    read_genre_name_uses,
    read_genre_works,
    record_genre_list_change,
)
from mechanical_librarian.adapters.persistence.identifier_imports import (
    identifier_import_by_preview,
    identifier_import_by_request,
    identifier_import_status,
    library_identifier_candidates,
    record_identifier_import,
    withdraw_identifier_import,
)
from mechanical_librarian.adapters.persistence.level_live_set import (
    level_fills_changed,
)
from mechanical_librarian.adapters.persistence.level_reconciliation import (
    case_level_unreconciled,
    reconcile_case_level_in_transaction,
)
from mechanical_librarian.adapters.persistence.library_edits import (
    notice_library_edits,
)
from mechanical_librarian.adapters.persistence.library_visit import (
    record_library_visit,
)
from mechanical_librarian.adapters.persistence.metadata_policy import (
    SQLiteMetadataPolicyRepository,
)
from mechanical_librarian.adapters.persistence.name_variants import (
    read_name_groups,
    read_name_variant_counts,
    read_name_works,
)
from mechanical_librarian.adapters.persistence.owner_field_answers import (
    fail_open_resumes_for_scan,
)
from mechanical_librarian.adapters.persistence.owner_links import (
    OwnerLinkChanged,
    OwnerLinkIdempotencyConflict,
    OwnerLinkItem,
    OwnerLinkRow,
    choose_owner_link,
    current_owner_link,
    current_owner_link_row,
    owner_link_by_request,
    withdraw_owner_link,
)
from mechanical_librarian.adapters.persistence.owner_settings import OwnerSettingsStore
from mechanical_librarian.adapters.persistence.preparation_presentation import (
    dismiss_preparation_presentation,
    follow_requeued_works,
    preparation_presentation_snapshot,
)
from mechanical_librarian.adapters.persistence.proposal_sets import (
    SQLiteProposalSetRepository,
    _validate_proposal_row,
)
from mechanical_librarian.adapters.persistence.question_check_runner import (
    check_case_answers,
    final_outcomes,
    retry_cases,
)
from mechanical_librarian.adapters.persistence.recovery_outbox import (
    SQLiteRecoveryOutboxRepository,
)
from mechanical_librarian.adapters.persistence.regeneration_backup import (
    database_parent,
    delete_restore_point,
    lapse_restore_point,
    restamp_restore_point,
    restore_point_deletes_at,
    restore_point_holds,
    restore_point_revision,
)
from mechanical_librarian.adapters.persistence.regeneration_notice import (
    SQLiteRegenerationNoticeStore,
)
from mechanical_librarian.adapters.persistence.reports import (
    SQLiteReportRepository,
)
from mechanical_librarian.adapters.persistence.retained_covers import (
    SQLiteRetainedCoverRepository,
)
from mechanical_librarian.adapters.persistence.review_cases import (
    ReviewAttentionPage,
    ReviewLibraryPage,
    SQLiteReviewCaseRepository,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    SQLiteReviewPreparationRepository,
    cover_answer_due,
    request_cover_comparison,
    request_matching_check,
)
from mechanical_librarian.adapters.persistence.review_projections import (
    SQLiteReviewProjectionRepository,
)
from mechanical_librarian.adapters.persistence.review_scans import (
    SQLiteReviewScanRepository,
)
from mechanical_librarian.adapters.persistence.review_sql import (
    _LATEST_PREPARATION_FAILED_SQL,
)
from mechanical_librarian.adapters.persistence.reviewer_access import (
    ReviewerAccessStore,
    ReviewerAccessStoreError,
)
from mechanical_librarian.adapters.persistence.schema import (
    _provider_recovery_outbox_id,
    _register_casefold,
    _validate_existing_read_only,
    _validate_report_row,
    _validate_schema,
)
from mechanical_librarian.adapters.persistence.setup_state import SetupStateStore
from mechanical_librarian.adapters.persistence.store_set_aside import (
    restamp_set_aside,
)
from mechanical_librarian.adapters.persistence.transactions import (
    ConnectionScoped,
    TransactionScope,
    local_operation,
    plain_busy_cause,
    released_plain_busy,
)
from mechanical_librarian.application.catalogue import (
    CatalogueEntry,
    CatalogueError,
)
from mechanical_librarian.application.configuration import LibraryConfiguration
from mechanical_librarian.application.cover_consideration import (
    CoverCurrentnessFacts,
    cover_currentness_facts,
    cover_currentness_from_facts,
)
from mechanical_librarian.application.duplicate_works import DuplicateCandidates
from mechanical_librarian.application.file_health import FileHealthPage
from mechanical_librarian.application.genre_answers import (
    GenreAnswerApplicationRow,
    GenreAnswerWorkState,
)
from mechanical_librarian.application.genre_lists import (
    GenreListChangeOutcome,
    GenreListChangeRequest,
    GenreListRefused,
    GenreNameUse,
    GenreWork,
)
from mechanical_librarian.application.identifier_import import (
    IdentifierImportRecord,
    IdentifierImportRefused,
    LibraryCandidates,
)
from mechanical_librarian.application.metadata_policy import (
    PolicyPreviewCapture,
    PolicyTransition,
)
from mechanical_librarian.application.metadata_report import (
    DatabaseBusyError,
    MetadataReportError,
    ReportRepository,
)
from mechanical_librarian.application.name_variants import (
    NameGroupsPage,
    NameRole,
    NameVariantCount,
    NameWorksPage,
)
from mechanical_librarian.application.operation_admission import OperationAdmission
from mechanical_librarian.application.owner_search import OwnerSearchRefused
from mechanical_librarian.application.review_covers import (
    CalibrationRow,
    CoverKey,
    CoverPageSnapshot,
    CoverView,
)
from mechanical_librarian.application.review_pipeline import (
    PipelineAction,
    PipelineProgress,
    ReviewPipelineStartContention,
    TargetConnectionCondition,
    is_first_boot_scan_id,
)
from mechanical_librarian.application.review_web import (
    BrowseFetchingChanged,
    CoverReadObservation,
    CurrentReviewCaseSnapshot,
    DocumentReuse,
    LibraryLabels,
    LibraryLensFilter,
    ReviewAttentionSnapshot,
    ReviewLibraryProgress,
    ReviewLibrarySnapshot,
    ValidatedDocumentCache,
)
from mechanical_librarian.domain import audiobook_decision_qualification
from mechanical_librarian.domain.audio_health import AudioHealthError
from mechanical_librarian.domain.automatic_decision import (
    AUTOMATIC_POSTURE,
    AutomaticDecision,
    AutomaticDecisionError,
    AutomaticSafetyState,
)
from mechanical_librarian.domain.cover_automatic_decision import CoverAutomaticDecision
from mechanical_librarian.domain.description_advice import (
    AuthoredDescriptionDecision,
    DescriptionAdviceBinding,
)
from mechanical_librarian.domain.field_effect import (
    EffectAuthority,
    EffectConsent,
    FieldEffectError,
    FieldEffectOperation,
    FieldEffectPlan,
)
from mechanical_librarian.domain.genre_list import (
    AppliedGenreAnswer,
    EffectiveGenreList,
    GenreList,
    GenreListError,
)
from mechanical_librarian.domain.human_decision import (
    HumanDecision,
    HumanDecisionError,
)
from mechanical_librarian.domain.identifier_file import WillLink
from mechanical_librarian.domain.library_visit import ListingPositions
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyError,
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
)
from mechanical_librarian.domain.owner_link import OwnerLink, OwnerLinkTarget
from mechanical_librarian.domain.owner_settings import MatchingCheck
from mechanical_librarian.domain.preparation_presentation import (
    PreparationPresentation,
    PreparationTrigger,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalSet,
)
from mechanical_librarian.domain.review_case import (
    ReviewAdmissionStaleError,
    ReviewCase,
    ReviewCaseValueError,
)
from mechanical_librarian.domain.review_field_classification import ReviewFieldCause
from mechanical_librarian.domain.shadow_decision import decide_shadow_packet
from mechanical_librarian.domain.shadow_outcome import (
    ShadowOutcomeError,
    ShadowOutcomeSet,
)
from mechanical_librarian.domain.shadow_review import (
    ShadowReviewPacket,
    ShadowReviewValueError,
)
from mechanical_librarian.domain.validation import non_negative_integer
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

if sys.platform.startswith("linux"):
    import fcntl
else:
    fcntl = None

# Validated currentness facts are tuples of strings and a bool, so a stored
# entry is already frozen and every reader may share it (#1237).
_COVER_CURRENTNESS_REUSE = DocumentReuse[CoverCurrentnessFacts](
    "cover_currentness", lambda facts: facts, lambda facts: facts
)


def cover_currentness_cache() -> ValidatedDocumentCache:
    """A bounded memo of validated currentness facts (ADR-0083, #1237)."""
    return ValidatedDocumentCache(16_384, 8 * 1024 * 1024)


@contextmanager
def _owner_link_refusals() -> Iterator[None]:
    """Answer the store's two owner refusals in the owner search vocabulary."""
    try:
        yield
    except OwnerLinkChanged as error:
        raise OwnerSearchRefused("link_changed") from error
    except OwnerLinkIdempotencyConflict as error:
        raise OwnerSearchRefused("idempotency_conflict") from error


class SQLiteMetadataReportRepository(ConnectionScoped):
    def __init__(
        self,
        connection: sqlite3.Connection,
        binding: _LinuxDatabaseBinding | None = None,
        identity: tuple[int, int] | None = None,
        authority: _PortableDatabaseAuthority | None = None,
        *,
        owns_authority: bool = False,
        documents: ActivityDocuments | None = None,
    ) -> None:
        super().__init__(connection)
        # Validated documents this repository's case reads, authority and
        # Activity reuse by exact text (#2115). Without an injected store it
        # holds nothing, so a pipeline or command repository parses as before.
        self._documents = ActivityDocuments(0, 0) if documents is None else documents
        # Production opens already register the fold (#1199); repeating it
        # here lets directly constructed repositories, mainly in tests, insert
        # reports safely.
        _register_casefold(connection)
        self._setup_serialization_lock = RLock()
        # The Audiobookshelf library Settings names for each library, bound
        # by composition; until then no permission is checked against one.
        self._consent_library_ids: dict[tuple[str, str], str] | None = None
        self._browse_failure_lock = RLock()
        self._browse_unavailable_exception_classes: tuple[str, ...] = ()
        self._binding = binding
        self._authority = authority
        self._owns_authority = owns_authority
        self.identity = identity
        self._library_catalogue: CatalogueReadAdmission | None = None
        self._recovery_outbox = SQLiteRecoveryOutboxRepository(connection)
        self._proposal_sets = SQLiteProposalSetRepository(
            connection,
            binding,
            current_resolved_metadata_policy=(
                lambda library: self.current_resolved_metadata_policy(library)
            ),
            documents=self._documents,
        )
        self._cover_considerations = SQLiteCoverConsiderationRepository(
            connection,
            current_cover_authority=lambda: self._current_cover_authority,
            taste_switching=lambda: self.cover_taste_switching(),
            revoke_automatic=lambda decision_id, changed_at: (
                self._field_effects._withdraw_automatic_cover_in_transaction(
                    decision_id, changed_at
                )
            ),
            # The cover check carries an unwritten cover through the decision
            # store, which is formed below (#2154).
            carry_cover=lambda *carried: self._decisions.record_carried_cover(*carried),
        )
        self._reports = SQLiteReportRepository(
            connection,
            binding,
            current_review_package=(
                lambda name, library, item: self.current_review_package(
                    name, library, item
                )
            ),
        )
        self._metadata_policy = SQLiteMetadataPolicyRepository(
            connection,
            binding,
            restart_metadata_policy_work=(
                lambda work_id, work_stage, report_id, updated_at: (
                    self._restart_metadata_policy_work(
                        work_id, work_stage, report_id, updated_at
                    )
                )
            ),
            restart_for_changed_reading=(
                lambda lineage, report_id, updated_at, transition_id: (
                    self._review_preparation._restart_for_changed_reading(
                        lineage, report_id, updated_at, transition_id
                    )
                )
            ),
            activate_metadata_policy=(
                lambda policy_id, expected, resolutions, activated_at, *, expected_active_generation, reconcile_current=False: (
                    self.activate_metadata_policy(
                        policy_id,
                        expected,
                        resolutions,
                        activated_at,
                        expected_active_generation=expected_active_generation,
                        reconcile_current=reconcile_current,
                    )
                )
            ),
            carry_field_effect_consents=(
                lambda resolved, transition_id, activated_at: (
                    self._field_effects._carry_field_effect_consents_in_transaction(
                        tuple(
                            (
                                library,
                                self._field_effect_activity._field_effect_consent_envelope_identity(
                                    library, resolved_id
                                ),
                            )
                            for library, resolved_id in resolved
                        ),
                        transition_id,
                        activated_at,
                    )
                )
            ),
            supersede_retired_waiting_effects=(
                lambda retired, reactivation, changed_at: (
                    self._field_effects._supersede_retired_case_waiting_plans(
                        retired, reactivation, changed_at
                    )
                )
            ),
            requeue_current_case_projections=(
                lambda updated_at, libraries: (
                    self._review_preparation._requeue_current_case_projections(
                        updated_at, libraries
                    )
                )
            ),
            documents=self._documents,
        )
        self._owner_settings = OwnerSettingsStore(
            connection,
            self._setup_serialization_lock,
            binding=binding,
            book_matching=True,
        )
        self._reviewer_access = ReviewerAccessStore(
            connection, self._setup_serialization_lock
        )
        self._regeneration_notice = SQLiteRegenerationNoticeStore(connection)
        self._description_advice = SQLiteDescriptionAdviceRepository(
            connection,
            lambda decision_id, at: self._revoke_field_effect_authority_in_transaction(
                decision_id, at, required=False
            ),
        )
        self._review_scans = SQLiteReviewScanRepository(connection)
        self._cover_taste = SQLiteCoverTasteRepository(
            connection, self._judge_cover_read
        )
        self._cover_taste_judge = SQLiteCoverTasteJudgeRepository(
            connection,
            self._judge_cover_read,
            self._cover_considerations,
            self.cover_taste_switching,
        )
        self._retained_covers = SQLiteRetainedCoverRepository(connection, binding)
        self._current_cover_authority: tuple[str | None, str | None] = (None, None)
        self._current_work_identity_level = "identifier"
        # Switching (#1372 PR 5, K3): each runtime generation binds the
        # setting it was composed from; Suggest only until bound.
        self._cover_taste_switching = "suggest_only"
        self._capture_cover_read: Callable[[], CoverReadObservation] | None = None
        self._cover_read_observation: CoverReadObservation | None = None
        self._field_effects = SQLiteFieldEffectRepository(
            connection,
            binding,
            record_field_effect_event=(
                lambda operation, kind, occurred_at: self._record_field_effect_event(
                    operation, kind, occurred_at
                )
            ),
            field_effect_consent_envelope_identity=(
                lambda library: self.field_effect_consent_envelope_identity(library)
            ),
            field_effect_authority_source=(
                lambda decision: self.field_effect_authority_source(decision)
            ),
            retire_stale_cover_consideration=(
                lambda operation, state, changed_at: (
                    self._cover_considerations._retire_stale_cover_consideration(
                        operation, state, changed_at
                    )
                )
            ),
            current_cover_authority=(lambda: self._cover_read_authority()),
            resume_automatic_cover=(
                lambda connection_name, library_name, item_id, changed_at: (
                    self._cover_considerations._resume_automatic_cover(
                        connection_name, library_name, item_id, changed_at
                    )
                )
            ),
            consent_library_ids=lambda: self._consent_library_ids,
            keep_authority_source=(
                lambda decision, source, revision: (
                    self._field_effect_activity.keep_authority_source(
                        decision, source, revision
                    )
                )
            ),
        )
        # Each injected callable resolves through this repository at call time,
        # so tests substituting a seam here still bite (review_preparation.py).
        self._review_preparation = SQLiteReviewPreparationRepository(
            connection,
            binding,
            has_open_resume_for_scan=(
                lambda scan_id: self.has_open_resume_for_scan(scan_id)
            ),
            fail_open_resumes_for_scan=(
                lambda scan_id, at, items: self._fail_open_resumes_for_scan(
                    scan_id, at, items
                )
            ),
            require_staged_shadow_projection_current=(
                lambda review_case_id, action: (
                    self._require_staged_shadow_projection_current(
                        review_case_id, action
                    )
                )
            ),
            refresh_metadata_policy_transition=(
                lambda transition_id, updated_at: (
                    self._metadata_policy._refresh_metadata_policy_transition(
                        transition_id, updated_at
                    )
                )
            ),
            enqueue_provider_recovery_outbox=(
                lambda name, library, item, pointer, created_at: (
                    self._recovery_outbox.enqueue(
                        name, library, item, pointer, created_at
                    )
                )
            ),
            supersede_displaced_waiting_effects=(
                lambda name, library, item, case_id, changed_at: (
                    self._field_effects._supersede_displaced_case_waiting_plans(
                        name, library, item, case_id, changed_at
                    )
                )
            ),
            current_resolved_metadata_policy=(
                lambda library: self.current_resolved_metadata_policy(library)
            ),
            check_published_cover=(
                lambda review_case_id, at: (
                    self._cover_considerations.check_published_cover_answer(
                        review_case_id, at
                    )
                )
            ),
            documents=self._documents,
        )
        self._review_cases = SQLiteReviewCaseRepository(
            connection,
            binding,
            current_resolved_metadata_policy=(
                lambda library: self.current_resolved_metadata_policy(library)
            ),
            policy_destinations_for=(
                lambda report, proposal: self._metadata_policy._policy_destinations_for(
                    report, proposal
                )
            ),
            current_cover_authority=(lambda: self._cover_read_authority()),
            record_browse_unavailable_exception=(
                lambda error: self._record_browse_unavailable_exception(error)
            ),
            # A choice Book matching asks again closes its pending effect as
            # `matching_changed` (#1355, amendment 17).
            revoke_matching_changed=(
                lambda decision_id, at: (
                    self._revoke_field_effect_authority_in_transaction(
                        decision_id, at, required=False, failure="matching_changed"
                    )
                )
            ),
            documents=self._documents,
        )
        # The two cover references are rebound by `bind_current_cover_policy`
        # and `bind_current_cover_replay` long after this point, so the
        # projection side reads them through a callable rather than receiving
        # the `None` they hold here.
        self._field_effect_activity = SQLiteFieldEffectActivityRepository(
            connection,
            binding,
            validate_shadow_outcome_row=self._validate_shadow_outcome_row,
            review_case_accepts_authority=(
                lambda review_case_id: self._review_case_accepts_authority(
                    review_case_id
                )
            ),
            review_case_genre_list_current=(
                lambda review_case_id: (
                    self._review_cases.review_case_genre_list_current(review_case_id)
                )
            ),
            get_review_case=(
                lambda review_case_id: self.get_review_case(review_case_id)
            ),
            checked_review_case=(
                lambda review_case_id: self._review_cases.checked_review_case(
                    review_case_id
                )
            ),
            current_resolved_policy_id=(
                lambda library: self.current_resolved_policy_id(library)
            ),
            field_effect_paused=(lambda: self.field_effect_paused()),
            field_effect_capability_suspension=(
                lambda connection_name, destination: (
                    self.field_effect_capability_suspension(
                        connection_name, destination
                    )
                )
            ),
            consent_envelope_identity=(
                lambda library: self.field_effect_consent_envelope_identity(library)
            ),
            update_field_effect=(
                lambda operation, expected_state: self._update_field_effect(
                    operation, expected_state
                )
            ),
            record_field_effect_event=(
                lambda operation, kind, occurred_at: self._record_field_effect_event(
                    operation, kind, occurred_at
                )
            ),
            field_effect_event_documents=(
                lambda plan_id: self.field_effect_event_documents(plan_id)
            ),
            current_cover_policy_reference=(lambda: self._current_cover_authority[0]),
            current_cover_replay_reference=(lambda: self._current_cover_authority[1]),
            taste_switching=lambda: self.cover_taste_switching(),
            consent_library_ids=lambda: self._consent_library_ids,
            require_owner_cover=lambda document, artifact: (
                self._cover_considerations.require_owner_cover(document, artifact)
            ),
            description_authority_value=self._description_advice.authority_value,
            documents=self._documents,
        )
        self._decisions = SQLiteDecisionRepository(
            connection,
            binding,
            review_case_genre_list_current=(
                lambda review_case_id: (
                    self._review_cases.review_case_genre_list_current(review_case_id)
                )
            ),
            requeue_title_projections=(
                lambda updated_at: self._review_preparation._requeue_title_projections(
                    updated_at
                )
            ),
            get_review_case=(
                lambda review_case_id: self.get_review_case(review_case_id)
            ),
            review_case_accepts_authority=(
                lambda review_case_id: self._review_case_accepts_authority(
                    review_case_id
                )
            ),
            record_cover_decision_outcome=(
                lambda decision, consideration_id, confirmation, **kwargs: (
                    self._cover_considerations._record_cover_decision_outcome(
                        decision, consideration_id, confirmation, **kwargs
                    )
                )
            ),
            revoke_field_effect_authority_in_transaction=(
                lambda decision_id, changed_at, *, required: (
                    self._revoke_field_effect_authority_in_transaction(
                        decision_id, changed_at, required=required
                    )
                )
            ),
            validate_shadow_outcome_row=(
                lambda row: self._validate_shadow_outcome_row(row)
            ),
            previous_field_values=self._field_effect_activity._previous_field_values,
            written_field_values=self._field_effect_activity._written_field_values,
            recorded_follows=self._field_effect_activity._recorded_follows,
            followed_write=self._field_effect_activity._followed_write,
            description_form=self._field_effect_activity._description_form,
        )
        self._review_projections = SQLiteReviewProjectionRepository(
            connection,
            binding,
            current_resolved_metadata_policy=(
                lambda library: self.current_resolved_metadata_policy(library)
            ),
            require_staged_shadow_projection_current=(
                lambda review_case_id, action: (
                    self._require_staged_shadow_projection_current(
                        review_case_id, action
                    )
                )
            ),
            get_review_case=(
                lambda review_case_id: self.get_review_case(review_case_id)
            ),
            get_review_case_source_report=(
                lambda review_case_id: self._review_cases.get_review_case_source_report(
                    review_case_id
                )
            ),
            get_review_case_decisions=(
                lambda review_case_id, case_document: (
                    self._decisions.get_review_case_decisions(
                        review_case_id, case_document
                    )
                )
            ),
            get_review_case_history=(
                lambda review_case_id, limit: self.get_review_case_history(
                    review_case_id, limit
                )
            ),
            description_advice=self._description_advice.read,
            current_cover_consideration_document=(
                lambda review_case_id: self.current_cover_consideration_document(
                    review_case_id
                )
            ),
            cover_consideration_history=(
                lambda review_case_id, limit: self.cover_consideration_history(
                    review_case_id, limit
                )
            ),
            read_current_library_page=(
                lambda search, limit, offset, lens, library_labels, now: (
                    self.read_current_library_page(
                        search, limit, offset, lens, library_labels, now
                    )
                )
            ),
            read_current_attention_page=(
                lambda search, limit, offset, library_labels: (
                    self.read_current_attention_page(
                        search, limit, offset, library_labels
                    )
                )
            ),
            read_current_library_progress=(
                lambda library_labels, now: self.read_current_library_progress(
                    library_labels, now
                )
            ),
            current_cover_authority=(lambda: self._cover_read_authority()),
            previous_field_values=self._field_effect_activity._previous_field_values,
            written_field_values=self._field_effect_activity._written_field_values,
            documents=self._documents,
        )
        self.bind_operation_admission(None)

    @property
    def operation_lock(self) -> RLock:
        """The one physical owner shared by facade and directly borrowed stores."""
        return self._setup_serialization_lock

    @property
    def operation_admission(self) -> OperationAdmission | None:
        return self._admission

    @property
    def activity_documents(self) -> ActivityDocuments:
        """The validated documents this repository was opened over (#2115)."""
        return self._documents

    def bind_operation_admission(
        self,
        admission: OperationAdmission | None,
        serialization_lock: RLock | None = None,
    ) -> None:
        lock = serialization_lock or self._setup_serialization_lock
        self._setup_serialization_lock = lock
        super().bind_operation_admission(admission, lock)
        for aggregate in (
            self._recovery_outbox,
            self._proposal_sets,
            self._cover_considerations,
            self._reports,
            self._metadata_policy,
            self._owner_settings,
            self._reviewer_access,
            self._regeneration_notice,
            self._description_advice,
            self._review_scans,
            self._cover_taste,
            self._cover_taste_judge,
            self._retained_covers,
            self._field_effects,
            self._review_preparation,
            self._review_cases,
            self._field_effect_activity,
            self._decisions,
            self._review_projections,
        ):
            aggregate.bind_operation_admission(admission, lock)

    def _record_browse_unavailable_exception(self, error: sqlite3.Error) -> None:
        """Retain bounded storage-failure classes for the support export only."""
        name = type(error).__name__
        if not name.isidentifier() or len(name) > 64:
            return
        with self._browse_failure_lock:
            self._browse_unavailable_exception_classes = tuple(
                sorted({*self._browse_unavailable_exception_classes, name})[-8:]
            )

    def browse_unavailable_exception_classes(self) -> tuple[str, ...]:
        with self._browse_failure_lock:
            return self._browse_unavailable_exception_classes

    def bind_current_cover_policy(self, reference: str) -> None:
        """Bind guarded cover effects to this process's validated policy."""
        if re.fullmatch(r"cover_policy_[0-9a-f]{64}", reference) is None:
            raise ValueError("cover policy reference is invalid")
        self._current_cover_authority = (reference, self._current_cover_authority[1])

    def bind_current_cover_replay(self, reference: str) -> None:
        """Bind guarded cover effects to the current observer/contract profile."""
        if re.fullmatch(r"cover_replay_[0-9a-f]{64}", reference) is None:
            raise ValueError("cover replay reference is invalid")
        self._current_cover_authority = (self._current_cover_authority[0], reference)

    def bind_current_cover_authority(
        self,
        policy_reference: str,
        replay_reference: str,
        work_identity_level: str = "identifier",
    ) -> None:
        """Validate then replace both live cover authority references together.

        The Book matching level the replay reference was built under travels
        with it, so a cover effect bound to another level closes as
        ``matching_changed`` rather than as an unnamed dependency (#1355).
        """
        if re.fullmatch(r"cover_policy_[0-9a-f]{64}", policy_reference) is None:
            raise ValueError("cover policy reference is invalid")
        if re.fullmatch(r"cover_replay_[0-9a-f]{64}", replay_reference) is None:
            raise ValueError("cover replay reference is invalid")
        if work_identity_level not in {level.value for level in WorkIdentityLevel}:
            raise ValueError("work identity level is invalid")
        self._current_cover_authority = (policy_reference, replay_reference)
        self._current_work_identity_level = work_identity_level

    def bind_cover_taste_switching(self, value: str) -> None:
        """Bind whether taste choices switch covers in this generation."""
        if value not in {"suggest_only", "automatic"}:
            raise ValueError("taste switching is invalid")
        self._cover_taste_switching = value

    def cover_taste_switching(self) -> bool:
        """Whether Switching is Automatic in this generation."""
        return self._cover_taste_switching == "automatic"

    @contextmanager
    def _judge_cover_read(self) -> Iterator[tuple[str | None, str | None]]:
        """The live cover authority with provider fetching captured once, as
        a browse read captures them; the bound pair when nothing captures.

        The observation is installed only once this reader holds the operation
        lease, so a concurrent browse read queues on admission instead of
        meeting it as a second observation (#2158)."""
        observation = self.capture_browse_observation()
        if observation is None:
            yield self._current_cover_authority
            return
        lease = self._operation_lease()
        lease.acquire()
        try:
            with self.install_browse_observation(observation):
                yield observation[0]
        finally:
            lease.release()

    def _cover_read_authority(self) -> tuple[str | None, str | None]:
        return (
            self._current_cover_authority
            if self._cover_read_observation is None
            else self._cover_read_observation[0]
        )

    def bind_cover_read_observation(
        self, capture: Callable[[], CoverReadObservation]
    ) -> None:
        """Bind external authority capture for bounded browse operations."""
        self._capture_cover_read = capture

    def capture_browse_observation(self) -> CoverReadObservation | None:
        """Read external authorities before acquiring local database admission."""
        if self._capture_cover_read is None:
            return None
        try:
            return self._capture_cover_read()
        except Exception:
            raise MetadataReportError("review snapshot is unavailable") from None

    @contextmanager
    def install_browse_observation(
        self, observation: CoverReadObservation | None
    ) -> Iterator[None]:
        """Install immutable facts while this reader's physical owner is held."""
        if self._cover_read_observation is not None:
            raise MetadataReportError("review snapshot is unavailable")
        self._cover_read_observation = observation
        try:
            yield
        finally:
            self._cover_read_observation = None

    def recheck_browse_observation(
        self, observation: CoverReadObservation | None
    ) -> None:
        """Reject external drift after releasing the local operation and owner."""
        current = self.capture_browse_observation()
        if current != observation:
            if (
                observation is not None
                and current is not None
                and current[0] == observation[0]
            ):
                raise BrowseFetchingChanged("review snapshot is unavailable")
            raise MetadataReportError("review snapshot is unavailable")

    @contextmanager
    def browse_observation(self) -> Iterator[None]:
        """Convenience scope for directly owned readers; nested reads reuse facts."""
        if (
            self._cover_read_observation is not None
            and self._serialization_lock is not None
            and self._serialization_lock.depth() > 0
        ):
            yield
            return
        observation = self.capture_browse_observation()
        lease = self._operation_lease()
        lease.acquire()
        try:
            with self.install_browse_observation(observation):
                yield
        finally:
            lease.release()
        self.recheck_browse_observation(observation)

    def bind_owner_cover_validation(
        self, require_current: Callable[[str, str | None], None]
    ) -> None:
        """Install bounded artifact/currentness reads; never acquire another app connection."""

        def require_bound(document: str, artifact_id: str | None) -> None:
            value = json.loads(document)
            if (
                value.get("policy_reference"),
                value.get("replay_reference"),
            ) != self._current_cover_authority:
                raise HumanDecisionError("stale")
            require_current(document, artifact_id)

        self._cover_considerations.require_owner_cover = require_bound

    def bind_cover_consideration_currentness(
        self,
        provider_fetching: Callable[[str, str, str, str], bool],
        validated: ValidatedDocumentCache | None = None,
    ) -> None:
        """Bind the repository-local live-cover predicate used by review SQL.

        What a currentness document's exact bytes validate as is reused from
        ``validated``, or from a memo of this binding's own; provider fetching
        and the replay reference are read on every call (#1237).
        """
        memo = cover_currentness_cache() if validated is None else validated

        def facts(document: str) -> CoverCurrentnessFacts | None:
            held = memo.reused(_COVER_CURRENTNESS_REUSE, document)
            if held is None:
                held = cover_currentness_facts(document)
                if held is not None:
                    memo.retain(_COVER_CURRENTNESS_REUSE, held, document)
            return held

        def current(document: object, replay_reference: object) -> int:
            if type(document) is not str or type(replay_reference) is not str:
                return 0
            try:
                observation = self._cover_read_observation
                result = cover_currentness_from_facts(
                    document,
                    replay_reference,
                    provider_fetching
                    if observation is None
                    else lambda connection, library, item, report: (
                        (connection, library, item, report) in observation[1]
                    ),
                    facts,
                )
                return {
                    "inactive": 0,
                    "current": 1,
                    "refresh_required": 2,
                }.get(result, 0)
            except Exception:
                return 0

        self._connection.create_function("ml_cover_consideration_current", 2, current)

    def field_effect_authority_source(
        self,
        decision: HumanDecision
        | AutomaticDecision
        | CoverAutomaticDecision
        | AuthoredDescriptionDecision,
    ) -> dict[str, object]:
        return self._field_effect_activity.field_effect_authority_source(decision)

    def record_current_field_effect_no_change(
        self,
        decision: AutomaticDecision | AuthoredDescriptionDecision,
        occurred_at: int,
    ) -> bool:
        return self._field_effects.record_current_field_effect_no_change(
            decision,
            occurred_at,
        )

    def field_effect_authority_is_current(self, authority: EffectAuthority) -> bool:
        return self._field_effect_activity.field_effect_authority_is_current(authority)

    def previous_field_values(
        self,
        connection: str,
        library: str,
        work_id: str,
        reading: Mapping[str, object] | None = None,
    ) -> tuple[tuple[str, object], ...]:
        return self._field_effect_activity.previous_field_values(
            connection, library, work_id, reading
        )

    def written_field_values(
        self, review_case_id: str
    ) -> tuple[tuple[str, object], ...]:
        return self._field_effect_activity.written_field_values(review_case_id)

    def grant_field_effect_consents(
        self,
        connection: str,
        libraries: tuple[str, ...],
        destinations: tuple[str, ...],
        granted_at: int,
    ) -> tuple[EffectConsent, ...]:
        return self._field_effects.grant_field_effect_consents(
            connection,
            libraries,
            destinations,
            granted_at,
        )

    def grant_field_effect_consent_matrix(
        self,
        connection: str,
        grants: tuple[tuple[str, tuple[str, ...]], ...],
        granted_at: int,
    ) -> tuple[EffectConsent, ...]:
        return self._field_effects.grant_field_effect_consent_matrix(
            connection,
            grants,
            granted_at,
        )

    def current_field_effect_consent(
        self,
        connection: str,
        library: str,
        destination: str,
    ) -> EffectConsent:
        return self._field_effects.current_field_effect_consent(
            connection,
            library,
            destination,
        )

    def field_effect_consent_is_current(self, consent: EffectConsent) -> bool:
        return self._field_effects.field_effect_consent_is_current(consent)

    def bind_consent_library_ids(
        self,
        libraries: Iterable[LibraryConfiguration],
        adopted_at: int | None = None,
    ) -> None:
        """Check write permission against the library Settings names (#2418).

        ``adopted_at`` is given only for the Settings a process starts with,
        which bind any permission an earlier build kept.
        """
        self._consent_library_ids = {
            (library.connection, library.name): library.library_id
            for library in libraries
        }
        if adopted_at is not None:
            self._field_effects.adopt_consent_libraries(adopted_at)

    def field_effect_consent_envelope_identity(self, library: str) -> str:
        return self._field_effect_activity.field_effect_consent_envelope_identity(
            library
        )

    def revoke_library_field_effect_consents(
        self,
        connection: str,
        library: str,
        changed_at: int,
    ) -> int:
        return self._field_effects.revoke_library_field_effect_consents(
            connection,
            library,
            changed_at,
        )

    def pending_field_effect_decision_documents(
        self,
        limit: int,
        after: tuple[int, str] | None = None,
    ) -> tuple[str, ...]:
        return self._field_effect_activity.pending_field_effect_decision_documents(
            limit, after
        )

    def pending_field_effect_case_decision_documents(
        self, review_case_id: str
    ) -> tuple[str, ...]:
        return self._field_effect_activity.pending_field_effect_case_decision_documents(
            review_case_id
        )

    def field_effect_revision(self) -> tuple[int, int]:
        return self._field_effect_activity.field_effect_revision()

    def field_effect_waiting_stamp(self) -> str | None:
        return self._field_effect_activity.field_effect_waiting_stamp()

    def pending_field_effect_plan_entries(
        self,
        per_group: int | None,
        limit: int,
        library_order: tuple[str, ...],
        configured: tuple[tuple[str, str], ...] | None = None,
    ) -> tuple[tuple[str, str, str, str, str, str], ...]:
        return self._field_effect_activity.pending_field_effect_plan_entries(
            per_group, limit, library_order, configured
        )

    def field_effect_plan_documents(
        self, decision_ids: tuple[str, ...]
    ) -> dict[str, str]:
        return self._field_effect_activity.field_effect_plan_documents(decision_ids)

    def prepared_field_effect_decisions(
        self, decision_ids: tuple[str, ...]
    ) -> frozenset[str]:
        return self._field_effect_activity.prepared_field_effect_decisions(decision_ids)

    def field_effect_plan_row(
        self,
        decision: HumanDecision
        | AutomaticDecision
        | CoverAutomaticDecision
        | AuthoredDescriptionDecision,
    ) -> dict[str, object]:
        return self._field_effect_activity.field_effect_plan_row(decision)

    def field_effect_permission_readiness_snapshot(
        self, call: Callable[[bool | None], dict[str, object]]
    ) -> dict[str, object]:
        return self._field_effect_activity.field_effect_permission_readiness_snapshot(
            call
        )

    def field_effect_activity_snapshot(
        self, call: Callable[[], dict[str, object]]
    ) -> dict[str, object]:
        return self._field_effect_activity.field_effect_activity_snapshot(call)

    def field_effect_consent_snapshot(
        self, call: Callable[[], dict[str, object]]
    ) -> dict[str, object]:
        return self._field_effect_activity.field_effect_consent_snapshot(call)

    def field_effect_write_plan_snapshot(
        self, call: Callable[[], dict[str, object]], cancelled: Callable[[], bool]
    ) -> dict[str, object]:
        return self._field_effect_activity.field_effect_write_plan_snapshot(
            call, cancelled
        )

    def pending_field_effect_decision_counts(self) -> tuple[dict[str, object], ...]:
        return self._field_effect_activity.pending_field_effect_decision_counts()

    def owner_field_resume_context(
        self,
        review_case_id: str,
        destination: str,
    ) -> tuple[str, str, str] | None:
        return self._field_effects.owner_field_resume_context(
            review_case_id,
            destination,
        )

    def request_owner_field_resume(
        self,
        review_case_id: str,
        destination: str,
        answer_token: str,
        scan_id: str,
        requested_at: int,
        changed_at: int,
    ) -> bool:
        return self._field_effects.request_owner_field_resume(
            review_case_id,
            destination,
            answer_token,
            scan_id,
            requested_at,
            changed_at,
        )

    def pending_owner_field_resumes(
        self,
        limit: int,
        after: tuple[int, str] | None = None,
    ) -> tuple[tuple[str, str, str, str, str, str, int], ...]:
        return self._field_effect_activity.pending_owner_field_resumes(limit, after)

    def has_open_resume_for_scan(self, scan_id: str) -> bool:
        return self._field_effects.has_open_resume_for_scan(scan_id)

    def _fail_open_resumes_for_scan(
        self, scan_id: str, at: int, item_ids: frozenset[str] | None = None
    ) -> int:
        return fail_open_resumes_for_scan(self._connection, scan_id, at, item_ids)

    def complete_owner_field_resume(
        self,
        connection_name: str,
        library_name: str,
        item_id: str,
        destination: str,
        request_id: str,
        changed_at: int,
    ) -> bool:
        return self._field_effects.complete_owner_field_resume(
            connection_name,
            library_name,
            item_id,
            destination,
            request_id,
            changed_at,
        )

    def field_effect_dependencies_current(self, digests: tuple[str, ...]) -> bool:
        return self._field_effect_activity.field_effect_dependencies_current(digests)

    def field_effect_matching_changed(self, digests: tuple[str, ...]) -> bool:
        return self._field_effect_activity.field_effect_matching_changed(
            digests, self._current_work_identity_level
        )

    def field_effect_restore_refused(self, plan: FieldEffectPlan) -> bool:
        return self._field_effect_activity.field_effect_restore_refused(plan)

    def field_effect_backup_ready(self, *, fresh: bool = False) -> bool:
        return self._field_effect_activity.field_effect_backup_ready(fresh=fresh)

    def field_effect_write_backup_ready(self) -> bool:
        return self._field_effect_activity.field_effect_write_backup_ready()

    def next_field_effect_plan_id(
        self,
        last_library: str | None,
    ) -> tuple[str, str] | None:
        return self._field_effects.next_field_effect_plan_id(last_library)

    def field_effect_deferred(self, plan_id: str) -> bool:
        return self._field_effects.field_effect_deferred(plan_id)

    def pending_field_effect_action_plan_ids(
        self, limit: int, *, served: frozenset[tuple[str, str]] | None = None
    ) -> tuple[str, ...]:
        return self._field_effects.pending_field_effect_action_plan_ids(
            limit, served=served
        )

    def field_effect_authority_held(self, decision_id: str) -> bool:
        return self._field_effects.field_effect_authority_held(decision_id)

    def field_effect_readback_pending(
        self, connection: str, library: str, work_id: str, destination: str
    ) -> bool:
        return self._field_effects.field_effect_readback_pending(
            connection, library, work_id, destination
        )

    def field_effect_readbacks_waiting(self) -> frozenset[tuple[str, str]]:
        return self._field_effects.field_effect_readbacks_waiting()

    def field_effect_exhausted_waiting(self, now: int) -> frozenset[tuple[str, str]]:
        return self._field_effects.field_effect_exhausted_waiting(now)

    def field_effect_activity_summary(
        self, configured: tuple[tuple[str, str], ...] | None = None
    ) -> dict[str, object]:
        return self._field_effect_activity.field_effect_activity_summary(configured)

    def field_effect_consent_summary(
        self, configured: tuple[tuple[str, str], ...] | None = None
    ) -> dict[str, object]:
        return self._field_effect_activity.field_effect_consent_summary(configured)

    def field_effect_activity_data(
        self, limit: int = 50, *, include_events: bool = True
    ) -> dict[str, object]:
        return self._field_effect_activity.field_effect_activity_data(
            limit, include_events=include_events
        )

    def configure_activity_page_reader(
        self,
        facts: ActivityFactStore | None = None,
        *,
        readiness_window: Lock | None = None,
        documents: ActivityDocuments | None = None,
    ) -> None:
        """Bound the independently opened Activity projection reader only."""
        self._field_effect_activity.configure_activity_page_reader(
            facts, readiness_window=readiness_window, documents=documents
        )

    def run_activity_fact_projector(
        self, stop: Event, admitted: Event | None = None
    ) -> None:
        """Keep Activity facts caught up off the request path until ``stop``."""
        self._field_effect_activity.run_activity_fact_projector(stop, admitted)

    def initialize_activity_facts(self) -> None:
        """Admit initial readable history before this reader becomes ready."""
        self._field_effect_activity.initialize_activity_facts()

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
        return self._field_effect_activity.field_effect_activity_page(
            search=search,
            stopped_in=stopped_in,
            event_type=event_type,
            occurred_after=occurred_after,
            page=page,
            page_size=page_size,
        )

    def field_effect_activity_transitions(
        self, event_id: str, after_sequence: int | None = None, limit: int = 20
    ) -> tuple[dict[str, object], ...]:
        return self._field_effect_activity.field_effect_activity_transitions(
            event_id, after_sequence, limit
        )

    def record_field_effect(
        self, operation: FieldEffectOperation
    ) -> FieldEffectOperation:
        return self._field_effects.record_field_effect(operation)

    def get_field_effect(self, plan_id: str) -> FieldEffectOperation:
        return self._field_effects.get_field_effect(plan_id)

    def field_effect_event_documents(self, plan_id: str) -> tuple[str, ...]:
        return self._field_effects.field_effect_event_documents(plan_id)

    def field_effect_connection_stales(self, decision_id: str) -> int:
        return self._field_effects.field_effect_connection_stales(decision_id)

    def field_effect_connection_replan(
        self, decision_id: str
    ) -> FieldEffectOperation | None:
        return self._field_effects.field_effect_connection_replan(decision_id)

    def next_field_effect_connection_replan(
        self,
        connection: str,
        library: str,
        after: str | None,
        now: int | None = None,
    ) -> tuple[str, str, str] | None:
        return self._field_effects.next_field_effect_connection_replan(
            connection, library, after, now
        )

    def suspend_field_effect_capability(
        self,
        *,
        scope: str,
        connection: str,
        destination: str,
        reason: str,
        changed_at: int,
    ) -> tuple[str, ...]:
        return self._field_effects.suspend_field_effect_capability(
            scope=scope,
            connection=connection,
            destination=destination,
            reason=reason,
            changed_at=changed_at,
        )

    def field_effect_capability_suspension(
        self, connection: str, destination: str
    ) -> str | None:
        return self._field_effects.field_effect_capability_suspension(
            connection,
            destination,
        )

    def clear_field_effect_capability_suspension(
        self,
        *,
        scope: str,
        connection: str,
        destination: str,
        reason: str,
        observed_at: int,
    ) -> None:
        self._field_effects.clear_field_effect_capability_suspension(
            scope=scope,
            connection=connection,
            destination=destination,
            reason=reason,
            observed_at=observed_at,
        )

    def lift_field_effect_holds(self, now: int) -> int:
        return self._field_effects.lift_field_effect_holds(now)

    def revive_due_field_effect_retries(self, now: int, limit: int = 100) -> int:
        return self._field_effects.revive_due_field_effect_retries(now, limit)

    def next_refused_field_effect_writes(
        self,
        libraries: tuple[tuple[str, str], ...],
        after: Mapping[tuple[str, str], str],
    ) -> tuple[tuple[str, str, str, str, str], ...]:
        return self._field_effects.next_refused_field_effect_writes(libraries, after)

    def retry_stopped_field_effect(
        self, plan_id: str, changed_at: int
    ) -> FieldEffectOperation:
        return self._field_effects.retry_stopped_field_effect(plan_id, changed_at)

    def claim_field_effect(
        self, plan_id: str, expected_state: str, claim_token: str, claimed_at: int
    ) -> FieldEffectOperation:
        return self._field_effect_activity.claim_field_effect(
            plan_id, expected_state, claim_token, claimed_at
        )

    def transition_field_effect(
        self,
        plan_id: str,
        expected_state: str,
        state: str,
        changed_at: int,
        failure: str | None = None,
    ) -> FieldEffectOperation:
        return self._field_effects.transition_field_effect(
            plan_id,
            expected_state,
            state,
            changed_at,
            failure,
        )

    def revoke_field_effect_authority(self, decision_id: str, changed_at: int) -> int:
        transaction = self._transaction("revoke_field_effect_authority")
        try:
            transaction.begin()
            count = self._revoke_field_effect_authority_in_transaction(
                decision_id, changed_at, required=True
            )
            transaction.commit()
            return count
        except (sqlite3.Error, FieldEffectError) as error:
            transaction.rollback()
            if isinstance(error, FieldEffectError):
                raise
            raise FieldEffectError("persistence") from error
        except BaseException:
            transaction.rollback()
            raise

    def _revoke_field_effect_authority_in_transaction(
        self,
        decision_id: str,
        changed_at: int,
        *,
        required: bool,
        failure: str | None = None,
    ) -> int:
        return self._field_effects._revoke_field_effect_authority_in_transaction(
            decision_id,
            changed_at,
            required=required,
            failure=failure,
        )

    def revoke_field_effect_consent(self, consent_id: str, changed_at: int) -> int:
        return self._field_effects.revoke_field_effect_consent(consent_id, changed_at)

    def schedule_field_effect_reconciliation(
        self,
        plan_id: str,
        expected_state: str,
        changed_at: int,
        failure: str = "ambiguous",
    ) -> FieldEffectOperation:
        return self._field_effects.schedule_field_effect_reconciliation(
            plan_id,
            expected_state,
            changed_at,
            failure,
        )

    def complete_field_effect_reconciliation(
        self,
        plan_id: str,
        state: str,
        failure: str | None,
        changed_at: int,
        reevaluate: bool = False,
    ) -> FieldEffectOperation:
        return self._field_effects.complete_field_effect_reconciliation(
            plan_id,
            state,
            failure,
            changed_at,
            reevaluate,
        )

    def retire_stale_cover_decision(self, decision_id: str, changed_at: int) -> bool:
        return self._cover_considerations.retire_stale_cover_decision(
            decision_id, changed_at
        )

    def claim_next_field_effect_action(
        self, changed_at: int, plan_id: str | None = None
    ) -> dict[str, object] | None:
        return self._field_effects.claim_next_field_effect_action(changed_at, plan_id)

    def complete_forward_reevaluation(self, action_id: str, changed_at: int) -> None:
        self._field_effects.complete_forward_reevaluation(action_id, changed_at)

    def field_effect_cleanup_pending(self, plan_id: str) -> bool:
        return self._field_effects.field_effect_cleanup_pending(plan_id)

    def pending_field_effect_cleanups(self, limit: int, now: int) -> tuple[str, ...]:
        return self._field_effects.pending_field_effect_cleanups(limit, now)

    def pending_field_effect_plan_ids(
        self,
        limit: int,
        *,
        served: frozenset[tuple[str, str]] | None = None,
        interrupted: bool = False,
    ) -> tuple[str, ...]:
        return self._field_effects.pending_field_effect_plan_ids(
            limit, served=served, interrupted=interrupted
        )

    def complete_field_effect_cleanup(self, plan_id: str, changed_at: int) -> None:
        self._field_effects.complete_field_effect_cleanup(plan_id, changed_at)

    def fail_field_effect_cleanup(self, plan_id: str, changed_at: int) -> None:
        self._field_effects.fail_field_effect_cleanup(plan_id, changed_at)

    def record_retained_cover(
        self, plan_id: str, original_digest: str, byte_count: int, retained_at: int
    ) -> None:
        self._retained_covers.record_retained_cover(
            plan_id, original_digest, byte_count, retained_at
        )

    def pending_retained_cover_removals(
        self, limit: int, now: int
    ) -> tuple[tuple[str, str, bool], ...]:
        return self._retained_covers.pending_retained_cover_removals(limit, now)

    def complete_retained_cover_removal(self, plan_id: str, changed_at: int) -> None:
        self._retained_covers.complete_retained_cover_removal(plan_id, changed_at)

    def fail_retained_cover_removal(self, plan_id: str, changed_at: int) -> None:
        self._retained_covers.fail_retained_cover_removal(plan_id, changed_at)

    def retained_cover_original(
        self, connection: str, library: str, work_id: str
    ) -> tuple[str, str, str] | None:
        return self._retained_covers.retained_cover_original(
            connection, library, work_id
        )

    def set_field_effect_paused(self, paused: bool, changed_at: int) -> None:
        self._field_effects.set_field_effect_paused(paused, changed_at)

    def field_effect_paused(self) -> bool:
        return self._field_effects.field_effect_paused()

    def operational_snapshot(
        self, libraries: Iterable[tuple[str, str]] | None = None
    ) -> dict[str, object]:
        return self._field_effect_activity.operational_snapshot(libraries)

    def owner_stop_snapshot(
        self, libraries: Iterable[tuple[str, str]] | None = None
    ) -> dict[str, object]:
        return self._field_effect_activity.owner_stop_snapshot(libraries)

    def _update_field_effect(
        self, operation: FieldEffectOperation, expected_state: str
    ) -> None:
        self._field_effects._update_field_effect(operation, expected_state)

    def _record_field_effect_event(
        self, operation: FieldEffectOperation, kind: str, occurred_at: int
    ) -> None:
        self._field_effects._append_field_effect_event(operation, kind, occurred_at)

    def require_current(self) -> None:
        if self._binding is not None:
            self._binding.require_current()

    @property
    def authority(self) -> object | None:
        # A dependent presents the same authority its root does, so a further
        # dependent of either borrows one live root admission.
        return self._binding if self._binding is not None else self._authority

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
    ) -> PipelineProgress:
        return self._review_scans.request_review_scan(
            connection,
            library,
            library_id,
            producer_fingerprint,
            requested_at,
            first_boot=first_boot,
            trigger=trigger,
        )

    def request_library_addition(
        self,
        connection: str,
        library: str,
        library_id: str,
        producer_fingerprint: str,
        requested_at: int,
    ) -> PipelineProgress | None:
        return self._review_scans.request_library_addition(
            connection,
            library,
            library_id,
            producer_fingerprint,
            requested_at,
        )

    def deferred_library_additions(self) -> tuple[tuple[str, str], ...]:
        return self._review_scans.deferred_library_additions()

    @local_operation
    def preparation_presentation(self, now: int) -> PreparationPresentation | None:
        return preparation_presentation_snapshot(self._connection, now)

    @local_operation
    def dismiss_preparation_presentation(self, run_id: str, dismissed_at: int) -> None:
        transaction = self._transaction("dismiss_preparation_presentation")
        try:
            transaction.begin()
            dismiss_preparation_presentation(self._connection, run_id, dismissed_at)
            transaction.commit()
            return
        except BaseException as error:
            transaction.rollback()
            failure = error
        raise failure from None

    @local_operation
    def record_library_visit(self, listing: ListingPositions | None, now: int) -> bool:
        transaction = self._transaction("record_library_visit")
        binding = self._binding
        stored = "SELECT * FROM library_visit"
        try:
            transaction.begin()
            before = None if binding is None else binding.committed_state()
            held = self._connection.execute(stored).fetchall()
            # This may write `library_visit` alone: Activity and settings keep
            # their counts across this commit, and never read it (#2517).
            moved = record_library_visit(self._connection, listing, now)
            # A visit that leaves its row as it was does not move the file, so
            # a commit just after it could pass for the visit's own.
            changed = self._connection.execute(stored).fetchall() != held
            transaction.commit(
                after_commit=(lambda: binding.record_library_visit(before))
                if binding is not None and changed
                else None
            )
            return moved
        except BaseException as error:
            transaction.rollback()
            failure = error
        if isinstance(failure, sqlite3.Error):
            # Begin and commit run outside the helper's own wrapper; a lock
            # wait, a full disk or an I/O error there is a store fault too.
            raise MetadataReportError("library visit is unavailable") from failure
        raise failure from None

    def review_pipeline_progress(
        self, connection: str, library: str
    ) -> PipelineProgress | None:
        return self._review_scans.review_pipeline_progress(connection, library)

    def review_pipeline_status(
        self, libraries: tuple[tuple[str, str], ...]
    ) -> tuple[tuple[PipelineProgress | None, ...], bool]:
        return self._review_scans.review_pipeline_status(libraries)

    def review_pipeline_paused(self) -> bool:
        return self._review_scans.review_pipeline_paused()

    def set_review_pipeline_paused(self, paused: bool, updated_at: int) -> None:
        self._review_scans.set_review_pipeline_paused(paused, updated_at)

    def resume_review_pipeline(
        self,
        libraries: tuple[tuple[str, str, str, str], ...],
        updated_at: int,
    ) -> None:
        self._review_scans.resume_review_pipeline(libraries, updated_at)

    def drain_library_additions(
        self,
        libraries: tuple[tuple[str, str, str, str], ...],
        updated_at: int,
    ) -> None:
        self._review_scans.drain_library_additions(libraries, updated_at)

    def recover_review_pipeline(
        self, producers: tuple[tuple[str, str, str, str], ...]
    ) -> None:
        self._review_scans.recover_review_pipeline(producers)

    def target_connection_conditions(self) -> tuple[TargetConnectionCondition, ...]:
        return self._review_scans.target_connection_conditions()

    def guard_target_connection(self, action: PipelineAction, checked_at: int) -> bool:
        return self._review_scans.guard_target_connection(
            action,
            checked_at,
            claim_released=self._review_preparation.release_review_pipeline_claim,
        )

    def discovery_requires_qualification(self, action: PipelineAction) -> bool:
        return self._review_scans.discovery_requires_qualification(action)

    def qualify_review_discovery(
        self, action: PipelineAction, qualified_at: int
    ) -> bool:
        return self._review_scans.qualify_review_discovery(
            action,
            qualified_at,
            claim_released=self._review_preparation.release_review_pipeline_claim,
        )

    def defer_for_target_connection(
        self, action: PipelineAction, code: str, updated_at: int
    ) -> None:
        self._review_scans.defer_for_target_connection(
            action,
            code,
            updated_at,
            claim_released=self._review_preparation.release_review_pipeline_claim,
        )

    def hold_target_connection(
        self, connection: str, code: str, updated_at: int
    ) -> None:
        self._review_scans.hold_target_connection(connection, code, updated_at)

    def begin_target_connection_check(
        self,
        connection: str,
        checked_at: int,
        *,
        expected_epoch: int | None = None,
        expected_updated_at: int | None = None,
    ) -> TargetConnectionCondition | None:
        return self._review_scans.begin_target_connection_check(
            connection,
            checked_at,
            expected_epoch=expected_epoch,
            expected_updated_at=expected_updated_at,
        )

    def finish_target_connection_check(
        self, connection: str, epoch: int, code: str | None, checked_at: int
    ) -> bool:
        return self._review_scans.finish_target_connection_check(
            connection, epoch, code, checked_at
        )

    def claim_review_pipeline_action(self, claimed_at: int) -> PipelineAction | None:
        return self._review_preparation.claim_review_pipeline_action(claimed_at)

    def claim_review_pipeline_work(
        self, work_id: str, claimed_at: int
    ) -> PipelineAction | None:
        return self._review_preparation.claim_review_pipeline_work(work_id, claimed_at)

    def stage_provider_retry_successor(
        self, source_report_id: str, report: MetadataReport, staged_at: int
    ) -> str:
        return self._review_preparation.stage_provider_retry_successor(
            source_report_id, report, staged_at
        )

    def mark_owner_link_work_fresh(self, report: MetadataReport) -> None:
        self._review_preparation.mark_owner_link_work_fresh(report)

    def provider_retry_work_id(self, report_id: str) -> str:
        return self._review_preparation.provider_retry_work_id(report_id)

    def provider_retry_complete(self, report_id: str) -> bool:
        return self._review_preparation.provider_retry_complete(report_id)

    def provider_retry_awaits_discovery(self, work_id: str) -> bool:
        return self._review_preparation.provider_retry_awaits_discovery(work_id)

    def provider_retry_awaits_target(self, work_id: str) -> bool:
        return self._review_preparation.provider_retry_awaits_target(work_id)

    def completed_provider_retry_successor(self, source_report_id: str) -> str | None:
        return self._review_preparation.completed_provider_retry_successor(
            source_report_id
        )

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
        self._review_preparation.complete_review_discovery(
            action,
            generation,
            fingerprint,
            entries,
            completed_at,
            cover_policy_reference=cover_policy_reference,
            cover_replay_reference=cover_replay_reference,
            cover_ready_reviewer=cover_ready_reviewer,
        )

    def advance_review_pipeline_action(
        self,
        action: PipelineAction,
        output_id: str | None,
        completed_at: int,
        claim_next: bool = False,
        exact_next: bool = False,
    ) -> PipelineAction | None:
        return self._review_preparation.advance_review_pipeline_action(
            action, output_id, completed_at, claim_next, exact_next
        )

    def begin_review_pipeline_output(self) -> None:
        self._review_preparation.begin_review_pipeline_output()

    def take_review_pipeline_claim(self) -> PipelineAction | None:
        return self._review_preparation.take_review_pipeline_claim()

    def take_extraction_ended(self) -> bool:
        return self._review_preparation.take_extraction_ended()

    def bind_review_pipeline_owner(
        self,
        owner: Callable[[PipelineAction | None], None] | None,
        publication_guard: Callable[[], AbstractContextManager[bool]] | None = None,
    ) -> None:
        self._review_preparation.bind_review_pipeline_owner(owner, publication_guard)

    def rollback_review_pipeline_output(self) -> None:
        self._review_preparation.rollback_review_pipeline_output()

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
        return self._review_preparation.complete_review_extraction_publication(
            action,
            report_id,
            completed_at,
            recovery_delay_seconds,
            provider_failure_code,
            claim_next,
            provider_failure_root,
            recording_unmatched,
        )

    def fail_review_pipeline_action(
        self,
        action: PipelineAction,
        code: str,
        retryable: bool,
        completed_at: int,
        failure_root: str | None = None,
    ) -> None:
        self._review_preparation.fail_review_pipeline_action(
            action, code, retryable, completed_at, failure_root
        )

    def publish(
        self,
        report: MetadataReport,
        currentness: Callable[[], bool],
        expected_current: str | None = None,
        after_publication: Callable[[ReportRepository, MetadataReport], bool | None]
        | None = None,
        *,
        expected_package: tuple[str | None, str, str | None, int | None, str]
        | None = None,
    ) -> str:
        return self._reports.publish(
            report,
            currentness,
            expected_current,
            after_publication,
            expected_package=expected_package,
            bound=self,
            committed_claim=self._review_preparation.commit_review_pipeline_claim,
            publication_guard=self._review_preparation.publication_claim_guard,
        )

    def get(self, report_id: str) -> str:
        return self._reports.get(report_id)

    def get_proposal_input(self, report_id: str) -> str:
        return self._reports.get_proposal_input(report_id)

    def publish_proposal(self, proposal_set: ProposalSet) -> str:
        return self._proposal_sets.publish_proposal(proposal_set)

    def derived_epoch(self) -> int:
        return self._proposal_sets.derived_epoch()

    def current_genre_list(self, library: str) -> tuple[int, GenreList]:
        """The library's genre list revision and its reader (#1347)."""
        try:
            revision, effective = current_genre_list(
                self._connection, library, self._documents
            )
        except (sqlite3.Error, GenreListError) as error:
            raise MetadataReportError("genre list is unavailable") from error
        return revision, effective.reader

    def book_matching_level(self) -> WorkIdentityLevel:
        return self._proposal_sets.book_matching_level()

    def get_proposal(self, proposal_set_id: str) -> str:
        return self._proposal_sets.get_proposal(proposal_set_id)

    def admit_review_case(
        self, proposal_set: ProposalSet, *, now: int | None = None
    ) -> str:
        return self._review_cases.admit_review_case(proposal_set, now=now)

    def review_case_exists(self, review_case_id: str) -> bool:
        return self._review_cases.review_case_exists(review_case_id)

    def review_case_kept(self, review_case_id: str) -> bool:
        return self._review_cases.review_case_kept(review_case_id)

    def current_review_case_successor(self, review_case_id: str) -> str | None:
        return self._review_cases.current_review_case_successor(review_case_id)

    def get_review_case(self, review_case_id: str) -> str:
        return self._review_cases.get_review_case(review_case_id)

    def description_advice_store(self) -> SQLiteDescriptionAdviceRepository:
        return self._description_advice

    def cover_taste_store(self) -> SQLiteCoverTasteRepository:
        return self._cover_taste

    def cover_taste_judge_store(self) -> SQLiteCoverTasteJudgeRepository:
        return self._cover_taste_judge

    def cover_taste_switching_store(self) -> SQLiteCoverTasteJudgeRepository:
        return self._cover_taste_judge

    def read_staged_description_preparation(
        self, action: PipelineAction
    ) -> tuple[str, str]:
        return self._review_projections.read_staged_description_preparation(action)

    def read_staged_cover_preparation(
        self, action: PipelineAction
    ) -> tuple[str, str, bool] | None:
        return self._review_projections.read_staged_cover_preparation(action)

    def get_review_case_report(self, review_case_id: str) -> str:
        return self._review_cases.get_review_case_report(review_case_id)

    def review_case_ready_at(self, review_case_id: str) -> int | None:
        return self._review_preparation.review_case_ready_at(review_case_id)

    def read_current_review_case(
        self, review_case_id: str, history_limit: int | None
    ) -> CurrentReviewCaseSnapshot:
        return self._review_projections.read_current_review_case(
            review_case_id, history_limit
        )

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
        try:
            with (
                self.browse_observation(),
                (
                    self._library_catalogue.attach(self._connection)
                    if self._library_catalogue is not None
                    else nullcontext()
                ),
            ):
                return self._review_projections.read_review_library(
                    search, limit, offset, lens, library_labels, validated, now
                )
        except (CatalogueError, OSError, sqlite3.Error) as error:
            raise MetadataReportError("review library is unavailable") from error

    def read_duplicate_candidates(
        self, also: frozenset[tuple[str, str, str]] = frozenset()
    ) -> DuplicateCandidates:
        """The Duplicates view's copies, over the catalogue attached as
        `read_review_library` attaches it; none while there is no catalogue.
        `also` names copies compared whatever their title (#1344)."""
        try:
            with (
                self.browse_observation(),
                (
                    self._library_catalogue.attach(self._connection)
                    if self._library_catalogue is not None
                    else nullcontext()
                ),
            ):
                if (
                    self._library_catalogue is None
                    or not self._library_catalogue.active
                ):
                    return DuplicateCandidates((), (), ())
                return read_duplicate_candidates(
                    self._connection, self._library_catalogue.fingerprint, also
                )
        except (CatalogueError, OSError, sqlite3.Error) as error:
            raise MetadataReportError("review library is unavailable") from error

    def read_file_health(
        self,
        libraries: tuple[tuple[str, str, str], ...] | None,
        kind: str | None,
        limit: int,
        offset: int,
        search: str | None = None,
        library: str | None = None,
    ) -> FileHealthPage:
        """A page of the works with something wrong with their files (#1343),
        over the catalogue attached as `read_review_library` attaches it."""
        try:
            with (
                self.browse_observation(),
                (
                    self._library_catalogue.attach(self._connection)
                    if self._library_catalogue is not None
                    else nullcontext()
                ),
            ):
                return read_file_health(
                    self._connection,
                    self._library_catalogue.fingerprint
                    if self._library_catalogue is not None
                    and self._library_catalogue.active
                    else None,
                    libraries,
                    kind,
                    limit,
                    offset,
                    search,
                    library,
                )
        except (AudioHealthError, CatalogueError, OSError, sqlite3.Error) as error:
            raise MetadataReportError("review library is unavailable") from error

    def read_work_counts(self) -> dict[tuple[str, str], int]:
        """How many works each library's preparation holds (#1344)."""
        try:
            with self.browse_observation():
                return {
                    (connection, library): works
                    for connection, library, works in self._connection.execute(
                        "SELECT connection_name,library_name,count(*) "
                        "FROM review_preparation_work "
                        "GROUP BY connection_name,library_name"
                    )
                }
        except sqlite3.Error as error:
            raise MetadataReportError("review library is unavailable") from error

    def read_name_variant_counts(self) -> tuple[NameVariantCount, ...]:
        """Each library and role's name groups and the works they touch (#1522)."""
        try:
            with self.browse_observation():
                return read_name_variant_counts(self._connection)
        except sqlite3.Error as error:
            raise MetadataReportError("review library is unavailable") from error

    def read_genre_list(self, library: str) -> tuple[int, EffectiveGenreList]:
        """The library's genre list revision and its effective list (#1347)."""
        try:
            with self.browse_observation():
                return current_genre_list(self._connection, library, self._documents)
        except (sqlite3.Error, GenreListError) as error:
            raise MetadataReportError("review library is unavailable") from error

    def read_genre_name_uses(self, library: str) -> tuple[GenreNameUse, ...]:
        try:
            with self.browse_observation():
                return read_genre_name_uses(self._connection, library)
        except sqlite3.Error as error:
            raise MetadataReportError("review library is unavailable") from error

    def read_genre_works(
        self, library: str, name_token: str, limit: int, offset: int = 0
    ) -> tuple[int, tuple[GenreWork, ...]]:
        try:
            with self.browse_observation():
                return read_genre_works(
                    self._connection, library, name_token, limit, offset
                )
        except sqlite3.Error as error:
            raise MetadataReportError("review library is unavailable") from error

    def read_genre_answer_listing(
        self,
        library: str,
        token: str,
        name_key: str,
        genres: tuple[str, ...] | None,
        limit: int,
    ) -> tuple[int, tuple[tuple[str, str, str | None], ...]]:
        """The works a press of Apply reaches, first by title (#1347)."""
        try:
            with self.browse_observation():
                return genre_answers.read_listing(
                    self._connection, library, token, name_key, genres, limit
                )
        except sqlite3.Error as error:
            raise MetadataReportError("review library is unavailable") from error

    def read_genre_held_forms(self, library: str, token: str) -> tuple[str, ...]:
        try:
            return genre_answers.held_forms(self._connection, library, token)
        except sqlite3.Error as error:
            raise MetadataReportError("review library is unavailable") from error

    def genre_answer_application(
        self,
        *,
        idempotency_digest: str | None = None,
        application_id: str | None = None,
    ) -> GenreAnswerApplicationRow | None:
        try:
            if idempotency_digest is not None:
                return genre_answers.application_by_key(
                    self._connection, idempotency_digest
                )
            assert application_id is not None
            return genre_answers.application_by_id(self._connection, application_id)
        except sqlite3.Error as error:
            raise MetadataReportError("genre answer is unavailable") from error

    def latest_genre_answer_application(
        self, library: str, name_key: str, genres: tuple[str, ...] | None
    ) -> GenreAnswerApplicationRow | None:
        try:
            return genre_answers.latest_application(
                self._connection, library, name_key, genres
            )
        except sqlite3.Error as error:
            raise MetadataReportError("genre answer is unavailable") from error

    def genre_answer_work_states(
        self, application_id: str
    ) -> tuple[GenreAnswerWorkState, ...]:
        try:
            return genre_answers.work_states(self._connection, application_id)
        except sqlite3.Error as error:
            raise MetadataReportError("genre answer is unavailable") from error

    def genre_answer_work_outcome(
        self, application_id: str, work: tuple[str, str]
    ) -> tuple[str, str | None] | None:
        try:
            return genre_answers.work_outcome(self._connection, application_id, work)
        except sqlite3.Error as error:
            raise MetadataReportError("genre answer is unavailable") from error

    def genre_answer_hold(self, connection: str, library: str, item: str) -> str | None:
        """What holds a work's genres against an applied answer, read before
        its value (#1347 contract 3.1); the write transaction reads it again."""
        try:
            return genre_answers.genre_hold(self._connection, connection, library, item)
        except sqlite3.Error as error:
            raise MetadataReportError("review library is unavailable") from error

    def current_work_review_case(
        self, connection: str, library: str, item: str
    ) -> str | None:
        """The work's current case in this library; None without one."""
        try:
            row = self._connection.execute(
                "SELECT review_case_id FROM current_review_packages "
                "WHERE connection_name=? AND library_name=? AND item_id=? "
                "AND outcome IN ('admitted','superseded')",
                (connection, library, item),
            ).fetchone()
        except sqlite3.Error as error:
            raise MetadataReportError("review library is unavailable") from error
        return None if row is None else cast(str, row[0])

    def review_case_genre_list_current(self, review_case_id: str) -> bool:
        """Whether the case's genres question was read under its library's
        current list: false in the gap a list change leaves (#1347)."""
        try:
            return self._review_cases.review_case_genre_list_current(review_case_id)
        except sqlite3.Error as error:
            raise MetadataReportError("review library is unavailable") from error

    def genres_ignored(self, library: str) -> bool:
        """Whether the library's policy sets genres to Ignore, which takes
        no owner entry (#1347)."""
        policy = self.current_resolved_metadata_policy(library)
        if policy is None:
            policy = resolve_policy(
                MetadataPolicyProfile.from_data(
                    json.loads(self.active_metadata_policy())
                ),
                library,
            )
        return dict(policy.destinations).get("genres") == "ignore"

    @local_operation
    def begin_genre_answer_application(
        self, application: GenreAnswerApplicationRow
    ) -> None:
        """Keep one press's ledger row in its own write transaction."""
        transaction = self._transaction("begin_genre_answer_application")
        try:
            transaction.begin()
            genre_answers.insert_application(self._connection, application)
            transaction.commit()
        except sqlite3.Error as error:
            transaction.rollback()
            raise MetadataReportError("genre answer is unavailable") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def record_genre_answer_skip(
        self,
        application_id: str,
        work: tuple[str, str],
        position: int,
        review_case_id: str | None,
        outcome: str,
        recorded_at: int,
    ) -> None:
        """Keep one work a press reached and did not decide, in its own
        small write transaction."""
        transaction = self._transaction("record_genre_answer_skip")
        try:
            transaction.begin()
            genre_answers.insert_skip(
                self._connection,
                application_id,
                work,
                position,
                review_case_id,
                outcome,
                recorded_at,
            )
            transaction.commit()
        except sqlite3.Error as error:
            transaction.rollback()
            raise MetadataReportError("genre answer is unavailable") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def record_genre_list_change(
        self,
        request: GenreListChangeRequest,
        idempotency_digest: str,
        created_at: int,
    ) -> GenreListChangeOutcome:
        """Append one genre list change and restart the works it moves, in
        one write transaction; a refusal writes nothing (#1347)."""
        transaction = self._transaction("record_genre_list_change")
        try:
            transaction.begin()
            outcome, restarted = record_genre_list_change(
                self._connection,
                request,
                idempotency_digest,
                created_at,
                lambda lineage, report_id, at, transition_id: (
                    self._review_preparation._restart_for_changed_reading(
                        lineage, report_id, at, transition_id, reread_moved=True
                    )
                ),
                self._documents,
            )
            follow_requeued_works(self._connection, restarted, created_at)
            transaction.commit()
            return outcome
        except GenreListRefused:
            transaction.rollback()
            raise
        except (sqlite3.Error, GenreListError) as error:
            transaction.rollback()
            raise MetadataReportError("genre list change is unavailable") from error
        except BaseException:
            transaction.rollback()
            raise
        finally:
            self._documents.forget_genre_list_contents(self._connection)

    def read_name_groups(
        self, connection: str, library: str, role: NameRole, limit: int, offset: int
    ) -> NameGroupsPage:
        try:
            with self.browse_observation():
                return read_name_groups(
                    self._connection, connection, library, role, limit, offset
                )
        except sqlite3.Error as error:
            raise MetadataReportError("review library is unavailable") from error

    def read_name_works(
        self,
        connection: str,
        library: str,
        role: NameRole,
        form_digest: str,
        limit: int,
        offset: int,
    ) -> NameWorksPage:
        try:
            with self.browse_observation():
                return read_name_works(
                    self._connection,
                    connection,
                    library,
                    role,
                    form_digest,
                    limit,
                    offset,
                )
        except sqlite3.Error as error:
            raise MetadataReportError("review library is unavailable") from error

    def bind_library_catalogue(self, path: Path, fingerprint: str) -> None:
        if self._library_catalogue is not None:
            raise MetadataReportError("library catalogue is already bound")
        self._library_catalogue = CatalogueReadAdmission(path, fingerprint)
        self._review_cases.catalogue = self._library_catalogue

    def read_review_attention(
        self,
        search: str | None,
        limit: int,
        offset: int,
        library_labels: LibraryLabels = (),
    ) -> ReviewAttentionSnapshot:
        with self.browse_observation():
            return self._review_projections.read_review_attention(
                search, limit, offset, library_labels
            )

    def read_review_library_progress(
        self, library_labels: LibraryLabels = (), now: int = 0
    ) -> ReviewLibraryProgress:
        # Attached as `read_review_library` attaches it, so the terminal
        # failures Library counts are the ones counted here (#1335).
        try:
            with (
                self.browse_observation(),
                (
                    self._library_catalogue.attach(self._connection)
                    if self._library_catalogue is not None
                    else nullcontext()
                ),
            ):
                return self._review_projections.read_review_library_progress(
                    library_labels, now
                )
        except (CatalogueError, OSError, sqlite3.Error) as error:
            raise MetadataReportError("review library is unavailable") from error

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
        try:
            with self.browse_observation():
                return self._review_projections.read_review_covers(
                    view,
                    limit,
                    after,
                    review_case_id,
                    before=before,
                    search=search,
                    show=show,
                )
        except sqlite3.Error as error:
            raise MetadataReportError("review covers are unavailable") from error

    def read_cover_calibration(self) -> tuple[CalibrationRow, ...]:
        try:
            with self.browse_observation():
                return self._review_projections.read_cover_calibration()
        except sqlite3.Error as error:
            raise MetadataReportError("review covers are unavailable") from error

    def read_switch_cover_previews(self, plan_id: str) -> frozenset[str]:
        try:
            return self._review_projections.read_switch_cover_previews(plan_id)
        except sqlite3.Error as error:
            raise MetadataReportError("review covers are unavailable") from error

    def read_earlier_cover_choice_preview(self, review_case_id: str) -> str | None:
        try:
            return self._review_projections.read_earlier_cover_choice_preview(
                review_case_id
            )
        except sqlite3.Error as error:
            raise MetadataReportError("review covers are unavailable") from error

    def read_history_cover_choice(
        self, review_case_id: str, consideration_id: str, decision_id: str
    ) -> tuple[str, str, str] | None:
        try:
            return self._review_projections.read_history_cover_choice(
                review_case_id, consideration_id, decision_id
            )
        except sqlite3.Error as error:
            raise MetadataReportError("review covers are unavailable") from error

    def read_current_report_document(
        self, connection: str, library: str, item: str
    ) -> str | None:
        return self._review_projections.read_current_report_document(
            connection, library, item
        )

    def read_current_library_page(
        self,
        search: str | None,
        limit: int,
        offset: int,
        lens: LibraryLensFilter | None,
        library_labels: LibraryLabels = (),
        now: int = 0,
    ) -> ReviewLibraryPage:
        with self.browse_observation():
            return self._review_cases.read_current_library_page(
                search, limit, offset, lens, library_labels, now
            )

    def read_current_attention_page(
        self,
        search: str | None,
        limit: int,
        offset: int,
        library_labels: LibraryLabels = (),
    ) -> ReviewAttentionPage:
        with self.browse_observation():
            return self._review_cases.read_current_attention_page(
                search, limit, offset, library_labels
            )

    def read_current_library_progress(
        self, library_labels: LibraryLabels = (), now: int = 0
    ) -> ReviewLibraryProgress:
        with self.browse_observation():
            return self._review_cases.read_current_library_progress(library_labels, now)

    def list_current_review_case_documents(
        self,
        search: str | None,
        limit: int,
        offset: int,
        lens: LibraryLensFilter | None,
        library_labels: LibraryLabels = (),
    ) -> tuple[tuple[str | None, str], ...]:
        with self.browse_observation():
            return self._review_cases.list_current_review_case_documents(
                search, limit, offset, lens, library_labels
            )

    def count_current_review_cases(
        self,
        search: str | None,
        library_labels: LibraryLabels = (),
    ) -> tuple[int, int]:
        with self.browse_observation():
            return self._review_cases.count_current_review_cases(search, library_labels)

    def list_current_attention_documents(
        self,
        search: str | None,
        limit: int,
        offset: int,
        library_labels: LibraryLabels = (),
    ) -> tuple[
        tuple[
            str,
            str,
            str,
            int,
            str | None,
            ReviewFieldCause | None,
            bool,
            bool,
            str | None,
        ],
        ...,
    ]:
        with self.browse_observation():
            return self._review_cases.list_current_attention_documents(
                search, limit, offset, library_labels
            )

    def count_current_attention_fields(
        self,
        search: str | None,
        library_labels: LibraryLabels = (),
    ) -> int:
        with self.browse_observation():
            return self._review_cases.count_current_attention_fields(
                search, library_labels
            )

    def shadow_posture(self) -> str:
        return self._metadata_policy.shadow_posture()

    def enter_shadow_preview(self, updated_at: int, libraries: tuple[str, ...]) -> str:
        return self._metadata_policy.enter_shadow_preview(updated_at, libraries)

    def activate_qualified_automatic(
        self, updated_at: int, libraries: tuple[str, ...] | None = None
    ) -> str:
        return self._metadata_policy.activate_qualified_automatic(updated_at, libraries)

    def _schedule_current_shadow_work(self, case: ReviewCase, updated_at: int) -> None:
        self._review_preparation._schedule_current_shadow_work(case, updated_at)

    @local_operation
    def _persisted_shadow_sources(
        self,
        review_case_id: str,
        *,
        include_policy_ignored: bool = False,
    ) -> tuple[ReviewCase, ShadowReviewPacket, MetadataReport, ProposalSet]:
        case, report, proposal = self._persisted_case_sources(review_case_id)
        return (
            case,
            ShadowReviewPacket.create(
                case,
                proposal,
                report,
                include_policy_ignored=include_policy_ignored,
            ),
            report,
            proposal,
        )

    def _persisted_case_sources(
        self, review_case_id: str
    ) -> tuple[ReviewCase, MetadataReport, ProposalSet]:
        case_row = self._connection.execute(
            "SELECT document FROM review_cases WHERE review_case_id=?",
            (review_case_id,),
        ).fetchone()
        if case_row is None or type(case_row[0]) is not str:
            raise MetadataReportError("shadow outcome source is unavailable")
        case = ReviewCase.from_json(case_row[0])
        proposal_row = self._connection.execute(
            "SELECT proposal_set_id,report_id,policy_version,document FROM proposal_sets "
            "WHERE proposal_set_id=?",
            (case.proposal_set_id,),
        ).fetchone()
        report_row = self._connection.execute(
            "SELECT report_id,connection_name,library_name,item_id,file_identity,"
            "content_digest,schema_version,document_digest,document "
            "FROM metadata_reports WHERE report_id=?",
            (case.report_id,),
        ).fetchone()
        if proposal_row is None or report_row is None:
            raise MetadataReportError("shadow outcome source is unavailable")
        proposal = ProposalSet.from_json(_validate_proposal_row(proposal_row))
        report = MetadataReport.from_json(_validate_report_row(report_row))
        return case, report, proposal

    @local_operation
    def reconcile_case_level(self, review_case_id: str, reconciled_at: int) -> str:
        """Reconcile one current case to the configured Book matching level.

        The projection's first step (#1355, S10), from stored data only: the
        case's level storage is written and each field whose offer changed is
        asked again, in one transaction that moves the case's marker. A case no
        longer current, or already reconciled, writes nothing, and neither does
        one whose empty fields the level now fills differently: "refill" sends
        that work back to its proposal, and to a case of its own (#2899). A failure
        leaves the case gated, so its owner writes keep waiting.
        """
        if (
            type(review_case_id) is not str
            or re.fullmatch(r"review_case_[0-9a-f]{64}", review_case_id) is None
            or type(reconciled_at) is not int
            or reconciled_at < 0
        ):
            raise MetadataReportError("level reconciliation request is invalid")
        transaction = self._transaction("reconcile_case_level")
        try:
            transaction.begin()
            if (
                self._connection.execute(
                    "SELECT 1 FROM current_review_case_lineages WHERE review_case_id=?",
                    (review_case_id,),
                ).fetchone()
                is None
            ):
                transaction.commit()
                return "stale"
            if not case_level_unreconciled(self._connection, review_case_id):
                transaction.commit()
                return "reconciled"
            case, report, proposal = self._persisted_case_sources(review_case_id)
            library = case.target["library"]
            if type(library) is not str:
                raise MetadataReportError("level reconciliation source is invalid")
            policy = self.current_resolved_metadata_policy(library)
            if level_fills_changed(
                self._connection, report, policy, proposal, self._documents
            ):
                transaction.commit()
                return "refill"
            reconcile_case_level_in_transaction(
                self._connection,
                case,
                proposal,
                report,
                policy,
                lambda decision_id, at: (
                    self._revoke_field_effect_authority_in_transaction(
                        decision_id, at, required=False, failure="matching_changed"
                    )
                ),
                reconciled_at,
                self._documents,
            )
            if self._binding is not None:
                self._binding.require_current()
            transaction.commit()
            return "reconciled"
        except (sqlite3.Error, FieldEffectError, ReviewCaseValueError) as error:
            transaction.rollback()
            raise MetadataReportError("level reconciliation failed") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def align_book_matching(
        self,
        work_identity_level: str,
        aligned_at: int,
        *,
        libraries: tuple[tuple[str, str], ...] | None = None,
    ) -> None:
        """Make the configured Book matching level the one every case follows.

        Startup calls this in both modes (#1355, amendment 5): the level is
        written where the gates read it and every case reconciled or compared
        at another level is checked again, so a level changed while the
        server was stopped is reconciled before any owner write. Given the
        configured ``libraries``, it checks only theirs: it runs before
        preparation recovers, which would close again the scan of a removed
        library that checking had reopened (#2657).
        """
        if (
            work_identity_level not in {level.value for level in WorkIdentityLevel}
            or type(aligned_at) is not int
            or aligned_at < 0
            or (
                libraries is not None
                and (
                    type(libraries) is not tuple
                    or any(
                        type(pair) is not tuple
                        or len(pair) != 2
                        or any(type(part) is not str for part in pair)
                        for pair in libraries
                    )
                )
            )
        ):
            raise MetadataReportError("book matching alignment request is invalid")
        transaction = self._transaction("align_book_matching")
        try:
            transaction.begin()
            request_matching_check(
                self._connection,
                work_identity_level,
                updated_at=aligned_at,
                libraries=libraries,
            )
            transaction.commit()
        except sqlite3.Error as error:
            transaction.rollback()
            raise MetadataReportError("book matching alignment failed") from error
        except BaseException:
            transaction.rollback()
            raise

    @local_operation
    def request_cover_comparison(
        self,
        replay_reference: str,
        ready_reviewer: tuple[int, str] | None,
        requested_at: int,
    ) -> int:
        """Queue each current cover due to be compared again after a reviewer
        save (#2289); returns how many works were queued."""
        if (
            re.fullmatch(r"cover_replay_[0-9a-f]{64}", replay_reference) is None
            or (
                ready_reviewer is not None
                and not non_negative_integer(ready_reviewer[0])
            )
            or not non_negative_integer(requested_at)
        ):
            raise MetadataReportError("cover comparison request is invalid")
        transaction = self._transaction("request_cover_comparison")
        try:
            transaction.begin()
            queued = request_cover_comparison(
                self._connection,
                replay_reference,
                ready_reviewer,
                updated_at=requested_at,
            )
            transaction.commit()
            return queued
        except BaseException as error:
            transaction.rollback()
            failure = error
        if isinstance(failure, sqlite3.Error):
            raise MetadataReportError("cover comparison request failed") from failure
        raise failure

    def require_reconciled_case(self, review_case_id: str, refused_at: int) -> None:
        self._decisions.require_reconciled_case(review_case_id, refused_at)

    @local_operation
    def matching_check(
        self,
        work_identity_level: str,
        libraries: tuple[tuple[str, str], ...] | None = None,
    ) -> MatchingCheck:
        """How far current works follow ``work_identity_level`` (Policy's counts).

        File mode reads it here; a store reads it with its settings (#1355).
        """
        try:
            return self._owner_settings.matching_check(work_identity_level, libraries)
        except sqlite3.Error as error:
            raise MetadataReportError("matching check is unavailable") from error

    def _persisted_shadow_packet_source(
        self,
        review_case_id: str,
        *,
        include_policy_ignored: bool = False,
    ) -> tuple[ReviewCase, ShadowReviewPacket]:
        case, packet, _, _ = self._persisted_shadow_sources(
            review_case_id, include_policy_ignored=include_policy_ignored
        )
        return case, packet

    @local_operation
    def _validate_shadow_outcome_row(
        self, row: tuple[object, ...] | sqlite3.Row
    ) -> tuple[str, int]:
        if len(row) != 8:
            raise MetadataReportError("shadow outcome persistence is invalid")
        # The eight-column shadow outcome projection stores its document last.
        outcome = ShadowOutcomeSet.from_json(cast(str, row[7]))
        if (
            type(row[6]) is not int
            or row[6] < 0
            or (
                outcome.outcome_set_id,
                outcome.review_case_id,
                outcome.report_id,
                outcome.proposal_set_id,
                outcome.resolved_policy_id,
                outcome.source_decision_set_id,
            )
            != row[:6]
        ):
            raise MetadataReportError("shadow outcome persistence is invalid")
        case, packet, report, proposal = self._persisted_shadow_sources(
            outcome.review_case_id, include_policy_ignored=True
        )
        library = case.target["library"]
        if type(library) is not str:
            raise MetadataReportError("shadow outcome persistence is invalid")
        resolution = self._connection.execute(
            "SELECT document FROM metadata_policy_resolutions "
            "WHERE generation=? AND library_name=?",
            (outcome.policy_generation, library),
        ).fetchone()
        if resolution is None and outcome.policy_generation == 1:
            draft = self._connection.execute(
                "SELECT document FROM metadata_policy_drafts WHERE policy_id=?",
                (outcome.policy_profile_id,),
            ).fetchone()
            if draft is None or type(draft[0]) is not str:
                raise MetadataReportError("shadow outcome persistence is invalid")
            policy = resolve_policy(
                MetadataPolicyProfile.from_data(json.loads(draft[0])), library
            )
        else:
            if resolution is None or type(resolution[0]) is not str:
                raise MetadataReportError("shadow outcome persistence is invalid")
            policy = ResolvedMetadataPolicy.from_data(json.loads(resolution[0]))
            if policy.canonical_json != resolution[0]:
                raise MetadataReportError("shadow outcome persistence is invalid")
        if (
            policy.profile_id != outcome.policy_profile_id
            or policy.resolved_id != outcome.resolved_policy_id
        ):
            raise MetadataReportError("shadow outcome persistence is invalid")
        expected = ShadowOutcomeSet.create(
            case,
            decide_shadow_packet(packet),
            policy,
            outcome.policy_generation,
            report,
            proposal,
            media_kind=case.media_kind,
            genre_list=proposal_genre_list(
                self._connection, proposal.proposal_set_id, library
            )[1],
        )
        if expected.to_json() != row[7]:
            raise MetadataReportError("shadow outcome persistence is invalid")
        return outcome.to_json(), row[6]

    @local_operation
    def persist_shadow_outcome(
        self,
        review_case_id: str,
        evaluated_at: int,
        *,
        staged_action: PipelineAction | None = None,
    ) -> str:
        """Atomically publish or replay one exact Preview decision set."""
        if (
            type(review_case_id) is not str
            or re.fullmatch(r"review_case_[0-9a-f]{64}", review_case_id) is None
            or type(evaluated_at) is not int
            or evaluated_at < 0
            or (staged_action is not None and type(staged_action) is not PipelineAction)
        ):
            raise MetadataReportError("shadow outcome request is invalid")
        case_for_recovery: ReviewCase | None = None
        transaction = self._transaction("persist_shadow_outcome")
        try:
            transaction.begin()
            raw_case = self._connection.execute(
                "SELECT document FROM review_cases WHERE review_case_id=?",
                (review_case_id,),
            ).fetchone()
            if raw_case is None:
                raise MetadataReportError("shadow outcome source is unavailable")
            case_for_recovery = ReviewCase.from_json(raw_case[0])
            if case_for_recovery.media_kind == "audiobook" and not (
                audiobook_decision_qualification.F46_PASSING_AUTOMATIC_OPTIONS
            ):
                # While no audiobook tranche is qualified the projection
                # abstains here rather than deciding and holding the decision
                # back: no shadow outcome is published and no automatic
                # decision can be minted from one. The work still completes,
                # because abstaining is an answer (#966). Once a record
                # qualifies one identity the ordinary projection runs and
                # withdraws Automatic from every destination that record does
                # not name (#967). The question check still runs on the case
                # under the projection's guard; where the guard fails it is
                # left to the retry, and the work still completes.
                try:
                    self._require_shadow_projection_current(
                        review_case_id, staged_action
                    )
                except ReviewAdmissionStaleError:
                    pass
                else:
                    self._check_record_answers(case_for_recovery, evaluated_at)
                transaction.commit()
                return "inactive"
            self._require_shadow_projection_current(review_case_id, staged_action)
            state = self._connection.execute(
                "SELECT s.generation,s.posture,d.document FROM metadata_policy_state s "
                "JOIN metadata_policy_drafts d ON d.policy_id=s.active_policy_id "
                "WHERE s.singleton=1"
            ).fetchone()
            if state is None or state[1] not in {"review", "preview", "automatic"}:
                raise MetadataReportError("shadow posture is unavailable")
            if state[1] == "review":
                self._check_record_answers(case_for_recovery, evaluated_at)
                transaction.commit()
                return "inactive"
            case, packet, report, proposal = self._persisted_shadow_sources(
                review_case_id, include_policy_ignored=True
            )
            library = case.target["library"]
            if type(library) is not str:
                raise MetadataReportError("shadow outcome source is invalid")
            policy = self.current_resolved_metadata_policy(library)
            if policy is None and state[0] == 1:
                policy = resolve_policy(
                    MetadataPolicyProfile.from_data(json.loads(state[2])), library
                )
            if policy is None:
                raise MetadataReportError("shadow policy is unavailable")
            if staged_action is not None and (
                staged_action.report_id != report.report_id
                or staged_action.proposal_set_id != proposal.proposal_set_id
                or staged_action.review_case_id != case.review_case_id
                or proposal.resolved_policy_id != policy.resolved_id
            ):
                raise ReviewAdmissionStaleError
            outcome = ShadowOutcomeSet.create(
                case,
                decide_shadow_packet(packet),
                policy,
                state[0],
                report,
                proposal,
                media_kind=case.media_kind,
                genre_list=proposal_genre_list(
                    self._connection, proposal.proposal_set_id, library
                )[1],
            )
            serialized = outcome.to_json()
            existing = self._connection.execute(
                "SELECT outcome_set_id,review_case_id,report_id,proposal_set_id,"
                "resolved_policy_id,source_decision_set_id,evaluated_at,document "
                "FROM shadow_decision_outcomes WHERE outcome_set_id=?",
                (outcome.outcome_set_id,),
            ).fetchone()
            if existing is not None:
                stored, _ = self._validate_shadow_outcome_row(existing)
                if stored != serialized:
                    raise MetadataReportError("shadow outcome identity conflicts")
            if existing is None:
                self._connection.execute(
                    "INSERT INTO shadow_decision_outcomes(outcome_set_id,review_case_id,"
                    "report_id,proposal_set_id,resolved_policy_id,source_decision_set_id,"
                    "evaluated_at,document) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        outcome.outcome_set_id,
                        outcome.review_case_id,
                        outcome.report_id,
                        outcome.proposal_set_id,
                        outcome.resolved_policy_id,
                        outcome.source_decision_set_id,
                        evaluated_at,
                        serialized,
                    ),
                )
            # A value changed in Audiobookshelf since the product left it is
            # noticed before Automatic decides, so its decision never writes
            # over it (ADR-0085, Amendment 7).
            notice_library_edits(self._connection, case, evaluated_at)
            # Preview remains an immutable observation even once it has become
            # the input to decision-only automatic handling.  Decisions are
            # derived inside this same exact-current transaction, never by a
            # later queue or apply worker.
            if state[1] == AUTOMATIC_POSTURE:
                attempted_categories: set[str] = set()
                while True:
                    admission = self._transaction("automatic_admission")
                    admission.begin()
                    try:
                        self._record_automatic_outcomes(outcome, evaluated_at)
                        admission.commit()
                        break
                    except AutomaticDecisionError as error:
                        # Keep the outer report/case/outcome projection intact.
                        # A category defect is suspended, then unaffected
                        # categories are retried from the same exact outcome.
                        admission.rollback()
                        current = self.automatic_safety_state()
                        message = str(error)
                        category = (
                            message.removeprefix("category:")
                            if message.startswith("category:")
                            else None
                        )
                        if category:
                            categories = dict(current.category_suspensions)
                            categories[category] = "automatic_admission_failed"
                            safety = AutomaticSafetyState(
                                current.paused,
                                current.global_suspension,
                                tuple(sorted(categories.items())),
                            )
                            self._set_automatic_safety_state(safety, evaluated_at)
                            if category not in attempted_categories:
                                attempted_categories.add(category)
                                continue
                        else:
                            safety = AutomaticSafetyState(
                                current.paused,
                                "automatic_authority_failed",
                                current.category_suspensions,
                            )
                            self._set_automatic_safety_state(safety, evaluated_at)
                        break
                    except BaseException:
                        admission.rollback()
                        raise
            # After the automatic block, so mint and carry commit together.
            self._check_record_answers(case, evaluated_at)
            if self._binding is not None:
                self._binding.require_current()
            transaction.commit()
            return serialized
        except ReviewAdmissionStaleError:
            try:
                if staged_action is None and case_for_recovery is not None:
                    self._schedule_current_shadow_work(case_for_recovery, evaluated_at)
                transaction.commit()
                return "stale"
            except (sqlite3.Error, MetadataReportError) as error:
                transaction.rollback()
                if isinstance(error, MetadataReportError):
                    raise
                raise MetadataReportError(
                    "shadow outcome persistence failed"
                ) from error
            except BaseException:
                transaction.rollback()
                raise
        except (
            sqlite3.Error,
            MetadataReportError,
            MetadataPolicyError,
            ReviewCaseValueError,
            ShadowOutcomeError,
        ) as error:
            transaction.rollback()
            if isinstance(error, MetadataReportError):
                raise
            raise MetadataReportError("shadow outcome persistence failed") from error
        except BaseException:
            transaction.rollback()
            raise

    def _require_shadow_projection_current(
        self, review_case_id: str, staged_action: PipelineAction | None
    ) -> None:
        if staged_action is not None:
            self._require_staged_shadow_projection_current(
                review_case_id, staged_action
            )
        else:
            self._require_shadow_case_current(review_case_id)

    def _record_automatic_outcomes(
        self, outcome: ShadowOutcomeSet, occurred_at: int
    ) -> None:
        self._decisions._record_automatic_outcomes(outcome, occurred_at)

    def _check_record_answers(self, case: ReviewCase, checked_at: int) -> None:
        """The question check on a case the projection reached, inside its
        transaction and under its guard, on every path out of it (ADR-0108)."""
        check_case_answers(
            self._connection,
            case,
            checked_at,
            self._decisions.record_carried_decision,
            self._description_advice,
        )

    @local_operation
    def retry_question_checks(
        self,
        library: tuple[str, str] | None,
        retried_at: int,
        *,
        provisional_only: bool = False,
        settled: Callable[[str, bool], object] = lambda _case, _asked_again: None,
        busy_contends: bool = False,
    ) -> int:
        """Run the question check again on each published current case that
        still owes an outcome, in one transaction per case under the current
        case checks an owner's request has: at startup, dormant start and
        scan start, and from the schedule (``provisional_only``) once a
        deferring plan or a Resume has ended (ADR-0108, contract T12).
        Names to ``settled``, once committed, each case where an answer gained
        its final outcome, and whether one is asked again there. Returns how
        many cases it checked. With ``busy_contends``, a released plain busy
        read or case raises ``ReviewPipelineStartContention`` instead, so the
        start or scan tries again: every case checked before it stays
        committed, and the cases still owed are read again then (#2466,
        #2963)."""
        if type(retried_at) is not int or retried_at < 0:
            raise MetadataReportError("question check retry is invalid")
        try:
            cases = retry_cases(
                self._connection, library, provisional_only=provisional_only
            )
        except sqlite3.Error as error:
            try:
                released = not self._connection.in_transaction
            except sqlite3.Error:
                released = False
            if (
                busy_contends
                and released
                and getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY
            ):
                raise ReviewPipelineStartContention() from error
            raise MetadataReportError("question check retry failed") from error
        checked = 0
        for review_case_id in cases:
            transaction = self._transaction("retry_question_check")
            try:
                transaction.begin()
                try:
                    self._require_shadow_case_current(review_case_id)
                except ReviewAdmissionStaleError:
                    transaction.rollback()
                    continue
                raw = self._connection.execute(
                    "SELECT document FROM review_cases WHERE review_case_id=?",
                    (review_case_id,),
                ).fetchone()
                if raw is None:
                    transaction.rollback()
                    continue
                final, asked = final_outcomes(self._connection, review_case_id)
                check_case_answers(
                    self._connection,
                    ReviewCase.from_json(raw[0]),
                    retried_at,
                    self._decisions.record_carried_decision,
                    self._description_advice,
                    retry=True,
                )
                self._cover_considerations.check_published_cover_answer(
                    review_case_id, retried_at
                )
                now_final, now_asked = final_outcomes(self._connection, review_case_id)
                if self._binding is not None:
                    self._binding.require_current()
                transaction.commit()
                checked += 1
            except (sqlite3.Error, MetadataReportError, ReviewCaseValueError) as error:
                transaction.rollback()
                if isinstance(error, MetadataReportError):
                    raise
                if busy_contends and released_plain_busy(error, transaction):
                    raise ReviewPipelineStartContention() from error
                raise MetadataReportError("question check retry failed") from error
            except BaseException:
                transaction.rollback()
                raise
            if now_final > final:
                settled(review_case_id, now_asked > asked)
        return checked

    @local_operation
    def list_shadow_outcomes(self, limit: int) -> tuple[tuple[str, int], ...]:
        return tuple(
            (document, evaluated_at)
            for document, evaluated_at, _ in self._shadow_sample(limit)
        )

    @local_operation
    def list_shadow_sample(self, limit: int) -> tuple[tuple[str, int, bool], ...]:
        """The recent outcomes, each with whether Automatic recorded a
        decision for its review case in any generation, read by one statement
        so the flags describe the listed rows (#2612)."""
        return self._shadow_sample(limit)

    def _shadow_sample(self, limit: int) -> tuple[tuple[str, int, bool], ...]:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise MetadataReportError("shadow outcome sample is unavailable")
        try:
            rows = self._connection.execute(
                "SELECT outcome_set_id,review_case_id,report_id,proposal_set_id,"
                "resolved_policy_id,source_decision_set_id,evaluated_at,document,"
                "EXISTS (SELECT 1 FROM automatic_decisions decided "
                "WHERE decided.review_case_id=outcome.review_case_id) "
                "FROM shadow_decision_outcomes outcome "
                "ORDER BY evaluated_at DESC,outcome_set_id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            sample: list[tuple[str, int, bool]] = []
            for row in rows:
                *outcome, decided = tuple(row)
                if type(decided) is not int or decided not in (0, 1):
                    raise ValueError("shadow outcome decision flag")
                document, evaluated_at = self._validate_shadow_outcome_row(
                    tuple(outcome)
                )
                sample.append((document, evaluated_at, decided == 1))
            return tuple(sample)
        except (
            sqlite3.Error,
            MetadataPolicyError,
            ReviewCaseValueError,
            ShadowOutcomeError,
            TypeError,
            ValueError,
        ) as error:
            raise MetadataReportError("shadow outcome sample is unavailable") from error

    def create_metadata_policy_draft(self, document: str) -> str:
        return self._metadata_policy.create_metadata_policy_draft(document)

    def get_metadata_policy_draft(self, policy_id: str) -> str:
        return self._metadata_policy.get_metadata_policy_draft(policy_id)

    def active_metadata_policy(self) -> str:
        return self._metadata_policy.active_metadata_policy()

    def current_resolved_policy_id(self, library: str) -> str:
        return self._metadata_policy.current_resolved_policy_id(library)

    def current_resolved_metadata_policy(
        self, library: str
    ) -> ResolvedMetadataPolicy | None:
        return self._metadata_policy.current_resolved_metadata_policy(library)

    def capture_policy_preview(
        self,
        libraries: tuple[str, ...],
        limit: int,
        drafts: tuple[ResolvedMetadataPolicy, ...] = (),
    ) -> PolicyPreviewCapture:
        return self._metadata_policy.capture_policy_preview(libraries, limit, drafts)

    def metadata_policy_preview_baseline(
        self, libraries: tuple[str, ...]
    ) -> tuple[str, tuple[tuple[str, ResolvedMetadataPolicy | None], ...]]:
        return self._metadata_policy.metadata_policy_preview_baseline(libraries)

    def bind_metadata_policy_resolution(self, document: str) -> str:
        return self._metadata_policy.bind_metadata_policy_resolution(document)

    def _restart_metadata_policy_work(
        self,
        work_id: str,
        work_stage: str,
        report_id: str,
        updated_at: int,
    ) -> str:
        return self._review_preparation._restart_metadata_policy_work(
            work_id, work_stage, report_id, updated_at
        )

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
        return self._metadata_policy.activate_metadata_policy(
            policy_id,
            expected_active_policy_id,
            resolutions,
            activated_at,
            expected_active_generation=expected_active_generation,
            reconcile_current=reconcile_current,
        )

    def metadata_policy_transition(self) -> PolicyTransition | None:
        return self._metadata_policy.metadata_policy_transition()

    def retry_metadata_policy_transition(
        self, transition_id: str, retried_at: int
    ) -> PolicyTransition:
        return self._metadata_policy.retry_metadata_policy_transition(
            transition_id, retried_at
        )

    def acknowledge_metadata_policy_transition(
        self, transition_id: str, acknowledged_at: int
    ) -> PolicyTransition:
        return self._metadata_policy.acknowledge_metadata_policy_transition(
            transition_id, acknowledged_at
        )

    def current_unapplied_count(self, library: str) -> int:
        return self._metadata_policy.current_unapplied_count(library)

    def current_policy_impact_pairs(
        self, library: str, limit: int
    ) -> tuple[int, tuple[tuple[MetadataReport, ProposalSet], ...]]:
        return self._metadata_policy.current_policy_impact_pairs(library, limit)

    def get_review_case_decisions(self, review_case_id: str) -> tuple[str, ...]:
        return self._decisions.get_review_case_decisions(review_case_id)

    def current_cover_consideration(
        self, review_case_id: str, replay_digest: str
    ) -> str | None:
        return self._cover_considerations.current_cover_consideration(
            review_case_id, replay_digest
        )

    def cover_consideration_decided(self, consideration_id: str) -> bool:
        return self._cover_considerations.cover_consideration_decided(consideration_id)

    def cover_answer_due(
        self,
        action: PipelineAction,
        replay_reference: str | None,
        ready_reviewer: tuple[int, str] | None,
        now: int,
    ) -> bool:
        """Whether this projection asks its case's failed cover answer again
        (#2289)."""
        if action.review_case_id is None:
            return False
        try:
            return cover_answer_due(
                self._connection,
                action.action_id,
                action.review_case_id,
                replay_reference,
                ready_reviewer,
                now,
            )
        except sqlite3.Error as error:
            raise MetadataReportError("cover answer check failed") from error

    def meet_cover_reask(self, action: PipelineAction) -> None:
        """Meet the owner's request to ask this work's failed cover answer
        again (#2292), for a dispatch that recorded no comparison, in a
        transaction of its own."""
        transaction = self._transaction("meet_cover_reask")
        try:
            transaction.begin()
            self._connection.execute(
                "UPDATE review_preparation_work SET cover_reask=0 "
                "WHERE work_id=? AND cover_reask=1",
                (action.action_id,),
            )
            transaction.commit()
        except sqlite3.Error as error:
            transaction.rollback()
            raise MetadataReportError("cover re-ask update failed") from error
        except BaseException:
            transaction.rollback()
            raise

    def current_cover_consideration_level(self, review_case_id: str) -> str | None:
        return self._cover_considerations.current_cover_consideration_level(
            review_case_id
        )

    def current_cover_consideration_document(self, review_case_id: str) -> str | None:
        return self._cover_considerations.current_cover_consideration_document(
            review_case_id
        )

    def latest_cover_consideration_document(self, review_case_id: str) -> str | None:
        return self._cover_considerations.latest_cover_consideration_document(
            review_case_id
        )

    def atomic_cover_preparation(self, call: Callable[[], object]) -> object:
        return self._cover_considerations.atomic_cover_preparation(call)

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
        return self._cover_considerations.record_cover_consideration(
            document,
            review_case_id=review_case_id,
            report_id=report_id,
            replay_digest=replay_digest,
            supersedes_id=supersedes_id,
            occurred_at=occurred_at,
            preparation_kind=preparation_kind,
            reviewer_access_revision=reviewer_access_revision,
            reviewer_asked=reviewer_asked,
        )

    def cover_consideration_history(
        self, review_case_id: str, limit: int = 50
    ) -> tuple[dict[str, object], ...]:
        return self._cover_considerations.cover_consideration_history(
            review_case_id, limit
        )

    def request_description_retry(
        self, review_case_id: str, now: int
    ) -> tuple[str, str]:
        return self._description_advice.request_retry(review_case_id, now)

    def record_authored_description_decision(
        self,
        candidate_id: str,
        binding: DescriptionAdviceBinding,
        idempotency_digest: str,
        now: int,
    ) -> str:
        return self._description_advice.admit(
            candidate_id, binding, "human", idempotency_digest, now
        ).to_json()

    def find_human_decision(self, idempotency_digest: str) -> str | None:
        return self._decisions.find_human_decision(idempotency_digest)

    def review_case_level_offer(self, review_case_id: str) -> str | None:
        return self._decisions.review_case_level_offer(review_case_id)

    def record_human_decision(
        self,
        decision: HumanDecision,
        *,
        cover_consideration_id: str | None = None,
        cover_confirmation: dict[str, object] | None = None,
        applied: AppliedGenreAnswer | None = None,
        pinned_over: tuple[str | None] | None = None,
    ) -> str:
        return self._decisions.record_human_decision(
            decision,
            cover_consideration_id=cover_consideration_id,
            cover_confirmation=cover_confirmation,
            applied=applied,
            pinned_over=pinned_over,
        )

    def automatic_safety_state(self) -> AutomaticSafetyState:
        return self._decisions.automatic_safety_state()

    def set_automatic_safety_state(
        self, state: AutomaticSafetyState, updated_at: int
    ) -> None:
        self._decisions.set_automatic_safety_state(state, updated_at)

    def pause_automatic_safety(
        self, paused: bool, updated_at: int
    ) -> AutomaticSafetyState:
        return self._decisions.pause_automatic_safety(paused, updated_at)

    def recover_automatic_safety(
        self, updated_at: int, category: str | None
    ) -> AutomaticSafetyState:
        return self._decisions.recover_automatic_safety(updated_at, category)

    def _set_automatic_safety_state(
        self, state: AutomaticSafetyState, updated_at: int
    ) -> None:
        self._decisions._set_automatic_safety_state(state, updated_at)

    def get_review_case_history(
        self, review_case_id: str, limit: int
    ) -> tuple[dict[str, object], ...]:
        return self._decisions.get_review_case_history(review_case_id, limit)

    @local_operation
    def preview_shadow_packet(
        self, review_case_id: str, *, include_policy_ignored: bool = False
    ) -> ShadowReviewPacket:
        """Project the exact provider-independent packet without durable state.

        The decision preview reads it with ignored fields included, as the
        stored decision does, so an ignored subtitle or series leaves the
        title decided as on Ask me (#2722).
        """
        try:
            return self._shadow_packet(
                review_case_id, include_policy_ignored=include_policy_ignored
            )
        except MetadataReportError:
            raise
        except (
            sqlite3.Error,
            ReviewCaseValueError,
            ShadowReviewValueError,
        ) as error:
            raise MetadataReportError("shadow review preview failed") from error

    @local_operation
    def _shadow_packet(
        self, review_case_id: str, *, include_policy_ignored: bool = False
    ) -> ShadowReviewPacket:
        return self._shadow_packet_source(
            review_case_id, include_policy_ignored=include_policy_ignored
        )[1]

    @local_operation
    def _shadow_packet_source(
        self,
        review_case_id: str,
        *,
        include_policy_ignored: bool = False,
    ) -> tuple[ReviewCase, ShadowReviewPacket]:
        self._require_shadow_case_current(review_case_id)
        return self._persisted_shadow_packet_source(
            review_case_id,
            include_policy_ignored=include_policy_ignored,
        )

    def _require_shadow_case_current(self, review_case_id: str) -> None:
        reopened = json.loads(self.get_review_case(review_case_id))
        if (
            type(reopened) is not dict
            or reopened.get("current") is not True
            or type(reopened.get("case")) is not dict
            or not self._review_case_accepts_authority(review_case_id)
        ):
            raise ReviewAdmissionStaleError

    @local_operation
    def _require_staged_shadow_projection_current(
        self, review_case_id: str, action: PipelineAction
    ) -> None:
        """Admit only the exact claimed staged case to package-internal projection."""
        if (
            action.lineage_checkpoint is None
            or action.policy_generation is None
            or self._connection.execute(
                "SELECT 1 FROM review_preparation_work work "
                "JOIN current_review_case_lineages staged ON "
                "staged.connection_name=work.connection_name AND "
                "staged.library_name=work.library_name AND "
                "staged.item_id=work.item_id AND "
                "staged.proposal_set_id=work.proposal_set_id AND "
                "staged.report_id=work.report_id AND "
                "staged.review_case_id=work.review_case_id "
                "JOIN current_metadata_reports report ON "
                "report.connection_name=staged.connection_name AND "
                "report.library_name=staged.library_name AND "
                "report.item_id=staged.item_id AND "
                "report.report_id=staged.report_id "
                "JOIN metadata_policy_state policy ON policy.singleton=1 "
                "WHERE work.work_id=? AND work.stage='projection' "
                "AND work.state='running' AND work.attempt=? "
                "AND work.connection_name=? AND work.library_name=? "
                "AND work.item_id=? AND work.report_id=? "
                "AND work.proposal_set_id=? AND work.review_case_id=? "
                "AND staged.checkpoint=? AND policy.generation=?",
                (
                    action.action_id,
                    action.attempt,
                    action.connection,
                    action.library,
                    action.item_id,
                    action.report_id,
                    action.proposal_set_id,
                    review_case_id,
                    action.lineage_checkpoint,
                    action.policy_generation,
                ),
            ).fetchone()
            != (1,)
        ):
            raise ReviewAdmissionStaleError

    def _review_case_accepts_authority(self, review_case_id: str) -> bool:
        return self._review_cases._review_case_accepts_authority(review_case_id)

    def current(
        self, connection: str, library: str, item: str, file_identity: str
    ) -> str:
        document = self.current_optional(connection, library, item, file_identity)
        if document is None:
            raise MetadataReportError("persisted current report is unavailable")
        return document

    def current_review_package(
        self, connection: str, library: str, item: str
    ) -> tuple[str | None, str, str | None, int | None, str] | None:
        return self._review_cases.current_review_package(connection, library, item)

    def current_review_package_report(
        self, connection: str, library: str, item: str
    ) -> str | None:
        return self._review_cases.current_review_package_report(
            connection, library, item
        )

    def pending_provider_recovery_outbox(
        self,
        *,
        limit: int = 100,
        after: tuple[int, str] | None = None,
    ) -> tuple[tuple[object, ...], ...]:
        """Return bounded exact package cutovers awaiting recovery enqueue."""
        return self._recovery_outbox.pending_provider_recovery_outbox(
            limit=limit, after=after
        )

    def complete_provider_recovery_outbox(
        self,
        outbox_id: str,
        *,
        delivered_at: int,
    ) -> None:
        """Mark one exact cutover delivered only after idempotent enqueue."""
        self._recovery_outbox.complete_provider_recovery_outbox(
            outbox_id, delivered_at=delivered_at
        )

    def current_optional(
        self, connection: str, library: str, item: str, file_identity: str
    ) -> str | None:
        return self._reports.current_optional(connection, library, item, file_identity)

    @local_operation
    def current_owner_link(
        self, connection: str, library: str, item: str
    ) -> OwnerLink | None:
        """The item's current owner link, read first by preparation (#1477)."""
        return current_owner_link(self._connection, connection, library, item)

    @local_operation
    def owner_link_replay(self, request_id: str) -> dict[str, object] | None:
        """The answer a recorded link request gave, read by its id (S16 step 3)."""
        row = owner_link_by_request(self._connection, request_id)
        return None if row is None else self._owner_link_answer(row, True)

    @local_operation
    def choose_owner_link(
        self,
        connection: str,
        library: str,
        item: str,
        *,
        medium: str,
        expected_current: str | None,
        target: OwnerLinkTarget,
        actor: str,
        occurred_at: int,
        request_id: str,
        request_sha256: str,
    ) -> dict[str, object]:
        """Record a chosen link or replace in one write transaction (S16)."""
        with _owner_link_refusals():
            row, replayed = choose_owner_link(
                self._connection,
                item=OwnerLinkItem(connection, library, item),
                expected_current=expected_current,
                target=target,
                medium=medium,
                actor=actor,
                occurred_at=occurred_at,
                request_id=request_id,
                request_sha256=request_sha256,
                transaction=self._transaction("choose_owner_link"),
            )
        return self._owner_link_answer(row, replayed)

    @local_operation
    def withdraw_owner_link(
        self,
        connection: str,
        library: str,
        item: str,
        *,
        medium: str,
        expected_current: str,
        actor: str,
        occurred_at: int,
        request_id: str,
        request_sha256: str,
    ) -> dict[str, object]:
        """Withdraw the current link in one write transaction (S16)."""
        with _owner_link_refusals():
            row, replayed = withdraw_owner_link(
                self._connection,
                item=OwnerLinkItem(connection, library, item),
                expected_current=expected_current,
                medium=medium,
                actor=actor,
                occurred_at=occurred_at,
                request_id=request_id,
                request_sha256=request_sha256,
                transaction=self._transaction("withdraw_owner_link"),
            )
        return self._owner_link_answer(row, replayed)

    def _owner_link_answer(
        self, row: OwnerLinkRow, replayed: bool
    ) -> dict[str, object]:
        """What a link write answers, and the work's case to announce."""
        case = self._connection.execute(
            "SELECT review_case_id FROM current_review_packages "
            "WHERE connection_name=? AND library_name=? AND item_id=?",
            (row.item.connection_name, row.item.library_name, row.item.item_id),
        ).fetchone()
        return {
            "action": row.action.value,
            "connection": row.item.connection_name,
            "library": row.item.library_name,
            "link_row_id": row.link_row_id,
            "replayed": replayed,
            "request_sha256": row.request_sha256,
            "review_case_id": None if case is None else case[0],
        }

    @local_operation
    def owner_link_view_inputs(
        self, connection: str, library: str, item: str
    ) -> tuple[OwnerLink, OwnerLinkTarget, dict[str, object] | None, bool] | None:
        """The current link, its display, the current report's link facts and
        whether the work's latest preparation could not finish (#1941).

        `None` when the work has no link. The facts are the `owner_link`
        member of the work's current report, or `None` when it has none. The
        flag follows Library's Could not finish rule and is read in the facts'
        statement; the caller serializes this read with the link row's.
        """
        row = current_owner_link_row(
            self._connection, OwnerLinkItem(connection, library, item)
        )
        if row is None or row.target is None:
            return None
        read = self._connection.execute(
            "SELECT json_extract(report.document,'$.owner_link'),"
            + _LATEST_PREPARATION_FAILED_SQL
            + " FROM current_review_packages ml JOIN metadata_reports report "
            "ON report.report_id=ml.report_id WHERE ml.connection_name=? "
            "AND ml.library_name=? AND ml.item_id=?",
            (connection, library, item),
        ).fetchone()
        facts, failed = (None, 0) if read is None else read
        if failed not in {0, 1}:
            raise MetadataReportError("owner link view is unavailable")
        target = row.target
        return (
            OwnerLink(
                row.link_row_id,
                row.medium,
                target.scope,
                target.provider,
                target.identity,
            ),
            target,
            None if facts is None else json.loads(facts),
            bool(failed),
        )

    # Identifiers file imports (#1478): reads and the two writes.

    @contextmanager
    def _identifier_catalogue(self) -> Iterator[str]:
        """The catalogue attached read-only, answering its fingerprint.

        A failure to attach it is `library_unreadable`; one after the work
        completed is a plain failure, since that work may have committed.
        """
        admission = self._library_catalogue
        if admission is None:
            raise IdentifierImportRefused("library_unreadable")
        attached = completed = False
        try:
            with admission.attach(self._connection):
                attached = True
                yield admission.fingerprint
                completed = True
        except (CatalogueError, OSError, sqlite3.Error) as error:
            if completed:
                # Detaching failed after the work committed: never a refusal.
                raise MetadataReportError("identifier import is unavailable") from error
            if attached and isinstance(error, sqlite3.Error):
                raise
            raise IdentifierImportRefused("library_unreadable") from error

    @local_operation
    def identifier_candidates(self, connection: str, library: str) -> LibraryCandidates:
        """The library's eligible entries, digest and linked items, read together."""
        with self._identifier_catalogue() as fingerprint:
            scope = self._transaction("identifier_candidates", deferred=True)
            scope.begin()
            try:
                return library_identifier_candidates(
                    self._connection, fingerprint, connection, library
                )
            finally:
                scope.rollback()

    @local_operation
    def identifier_import_replay(
        self, request_id: str
    ) -> IdentifierImportRecord | None:
        return identifier_import_by_request(self._connection, request_id)

    @local_operation
    def identifier_import_for_preview(
        self, preview_digest: str
    ) -> IdentifierImportRecord | None:
        return identifier_import_by_preview(self._connection, preview_digest)

    @local_operation
    def identifier_import_status(self, import_id: str) -> dict[str, object] | None:
        return identifier_import_status(self._connection, import_id)

    @local_operation
    def import_identifiers(
        self,
        connection: str,
        library: str,
        *,
        preview_digest: str,
        catalogue_digest: str,
        rows: int,
        counts: Mapping[str, int],
        links: tuple[WillLink, ...],
        actor: str,
        occurred_at: int,
        request_id: str,
        request_sha256: str,
    ) -> tuple[IdentifierImportRecord, bool]:
        """Record an import in one BEGIN IMMEDIATE with the catalogue attached (S9)."""
        with self._identifier_catalogue() as fingerprint:
            scope = self._transaction("import_identifiers")
            scope.begin()
            try:
                current = library_identifier_candidates(
                    self._connection, fingerprint, connection, library
                )
                result = record_identifier_import(
                    self._connection,
                    connection_name=connection,
                    library_name=library,
                    preview_digest=preview_digest,
                    catalogue_digest=catalogue_digest,
                    current_digest=current.digest,
                    rows=rows,
                    counts=counts,
                    links=links,
                    actor=actor,
                    occurred_at=occurred_at,
                    request_id=request_id,
                    request_sha256=request_sha256,
                )
                scope.commit()
            except BaseException:
                scope.rollback()
                raise
        return result

    @local_operation
    def withdraw_identifier_import(
        self,
        import_id: str,
        *,
        actor: str,
        occurred_at: int,
        request_id: str,
        request_sha256: str,
    ) -> tuple[IdentifierImportRecord, int, bool]:
        """Withdraw the import's still-current links in one transaction."""
        scope = self._transaction("withdraw_identifier_import")
        scope.begin()
        try:
            result = withdraw_identifier_import(
                self._connection,
                import_id=import_id,
                actor=actor,
                occurred_at=occurred_at,
                request_id=request_id,
                request_sha256=request_sha256,
            )
            scope.commit()
        except BaseException:
            scope.rollback()
            raise
        return result

    @local_operation
    def read_owner_search_work(
        self, connection: str, library: str, item: str
    ) -> tuple[str, str | None, bool] | None:
        """One work as an owner search reads it (#1477), or `None`.

        Its current report document, its current link row and whether its
        latest preparation could not finish, in one statement so the three
        agree. The link row is the one a choice must still find current.
        """
        try:
            row = self._connection.execute(
                "SELECT mr.document,(SELECT ol.link_row_id FROM current_owner_links ol "
                "WHERE ol.connection_name=ml.connection_name "
                "AND ol.library_name=ml.library_name AND ol.item_id=ml.item_id),"
                + _LATEST_PREPARATION_FAILED_SQL
                + " FROM current_review_packages ml "
                "JOIN metadata_reports mr ON mr.report_id=ml.report_id "
                "WHERE ml.connection_name=? AND ml.library_name=? AND ml.item_id=?",
                (connection, library, item),
            ).fetchone()
        except sqlite3.Error as error:
            raise MetadataReportError("owner search work is unavailable") from error
        if row is None:
            return None
        document, link_row_id, failed = row
        if (
            type(document) is not str
            or (link_row_id is not None and type(link_row_id) is not str)
            or failed not in {0, 1}
        ):
            raise MetadataReportError("owner search work is unavailable")
        return document, link_row_id, bool(failed)

    def preview_digest(
        self, report_id: str, artifact_id: str, preview_variant: str
    ) -> str:
        return self._reports.preview_digest(report_id, artifact_id, preview_variant)

    def preview_digest_for_artifact(
        self, artifact_id: str, preview_variant: str
    ) -> str:
        return self._reports.preview_digest_for_artifact(artifact_id, preview_variant)

    def artifact_is_referenced(self, digest: str) -> bool:
        return self._reports.artifact_is_referenced(digest)

    def artifact_reference_check(self, store: Path) -> Callable[[str], bool]:
        return self._reports.artifact_reference_check(store)

    def close(self) -> None:
        if self._library_catalogue is not None:
            self._library_catalogue.close()
        if self._owns_authority and self._admission is not None:
            self._admission.close()
        try:
            self._connection.close()
        finally:
            if self._binding is not None:
                self._binding.close()
            # Only the root retires the authority; a dependent that closes
            # first must leave its siblings a live one.
            if self._authority is not None and self._owns_authority:
                self._authority.close()

    def owner_settings_store(self) -> OwnerSettingsStore:
        return self._owner_settings

    def reviewer_access_store(self) -> ReviewerAccessStore:
        return self._reviewer_access

    def regeneration_notice_store(self) -> SQLiteRegenerationNoticeStore:
        """The upgrade notice's state for C3 (#2039; contract S14)."""
        return self._regeneration_notice

    # The restore point `regenerate-derived` keeps beside the database, its
    # day, its delete from Settings (#2164), the server's own delete on that
    # day (#2187) and its restamp after a clock step (#2769). None touches
    # the database.
    def restore_point_revision(self) -> str | None:
        with database_parent(self._connection, self._binding) as parent:
            return None if parent is None else restore_point_revision(parent)

    def restore_point_deletes_at(self) -> int | None:
        with database_parent(self._connection, self._binding) as parent:
            return None if parent is None else restore_point_deletes_at(parent)

    def restore_point_holds(self, epoch: int) -> bool:
        with database_parent(self._connection, self._binding) as parent:
            return parent is not None and restore_point_holds(parent, epoch)

    def delete_restore_point(self, expected_revision: str) -> bool:
        binding = self._binding
        with database_parent(self._connection, binding) as parent:
            return parent is not None and delete_restore_point(
                parent,
                expected_revision,
                (lambda: None) if binding is None else binding.require_current,
            )

    def lapse_restore_point(self, now: int) -> bool:
        binding = self._binding
        with database_parent(self._connection, binding) as parent:
            return parent is not None and lapse_restore_point(
                parent,
                now,
                (lambda: None) if binding is None else binding.require_current,
            )

    def restamp_kept_copies(self) -> None:
        """After a clock step forward, start the restore point's copies and
        the set-aside copies beside the database counting from now (#2769).
        A failure in one still renews the other, then raises."""
        with database_parent(self._connection, self._binding) as parent:
            if parent is not None:
                try:
                    restamp_restore_point(parent)
                finally:
                    restamp_set_aside(parent)

    def setup_state_store(self) -> SetupStateStore:
        """The setup-only composition is the sole caller of this incomplete-state port."""
        store = SetupStateStore(self._connection, self._setup_serialization_lock)
        if self._admission is not None:
            store.bind_operation_admission(
                self._admission, self._setup_serialization_lock
            )
        return store

    @local_operation
    def has_first_boot_preparation(self) -> bool:
        """Read whether setup's first preparation is still the one to show.

        A scan setup started says so by its identity. A store with no scan at
        all has not started one: a stop between saving setup and recording the
        first scan leaves it so (#2588). A regeneration removes scans too, so
        a store that has had one is not read that way.
        """
        acknowledged = self._connection.execute(
            "SELECT first_boot_acknowledged FROM review_preparation_owner_control WHERE singleton=1"
        ).fetchone()
        if acknowledged != (0,):
            return False
        rows = self._connection.execute(
            "SELECT scan_id,connection_name,library_name FROM review_preparation_scans"
        ).fetchall()
        if not rows:
            return (
                self._connection.execute(
                    "SELECT 1 FROM derived_regenerations LIMIT 1"
                ).fetchone()
                is None
            )
        return any(
            is_first_boot_scan_id(scan_id, connection, library)
            for scan_id, connection, library in rows
        )

    @local_operation
    def acknowledge_first_boot_preparation(self) -> None:
        """Durably retire only the setup-origin handover presentation."""
        transaction = self._transaction("acknowledge_first_boot_preparation")
        try:
            transaction.begin()
            cursor = self._connection.execute(
                "UPDATE review_preparation_owner_control SET first_boot_acknowledged=1 "
                "WHERE singleton=1"
            )
            if cursor.rowcount != 1:
                raise MetadataReportError("review preparation state is invalid")
            transaction.commit()
            return
        except BaseException as error:
            transaction.rollback()
            failure = error
        raise failure from None


class SQLiteShadowPreviewRepository:
    """Narrow packet reader backed by a no-create, immutable SQLite connection."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        descriptor: int,
        path: Path,
        identity: tuple[int, int, int, int, int],
    ) -> None:
        self._connection = connection
        self._descriptor = descriptor
        self._path = path
        self._identity = identity
        self._reader = SQLiteMetadataReportRepository(connection)
        self._closed = False

    def _require_current(self) -> None:
        try:
            named = self._path.lstat()
            opened = os.fstat(self._descriptor)
        except OSError as error:
            raise MetadataReportError("database authority changed") from error
        named_identity = (
            named.st_dev,
            named.st_ino,
            named.st_size,
            named.st_mtime_ns,
            named.st_ctime_ns,
        )
        opened_identity = (
            opened.st_dev,
            opened.st_ino,
            opened.st_size,
            opened.st_mtime_ns,
            opened.st_ctime_ns,
        )
        if (
            not stat.S_ISREG(named.st_mode)
            or named_identity != self._identity
            or opened_identity != self._identity
        ):
            raise MetadataReportError("database authority changed")
        _reject_database_sidecars(self._path)

    def current_unapplied_count(self, library: str) -> int:
        self._require_current()
        value = self._reader.current_unapplied_count(library)
        self._require_current()
        return value

    def active_metadata_policy(self) -> str:
        self._require_current()
        value = self._reader.active_metadata_policy()
        self._require_current()
        return value

    def capture_policy_preview(
        self,
        libraries: tuple[str, ...],
        limit: int,
        drafts: tuple[ResolvedMetadataPolicy, ...] = (),
    ) -> PolicyPreviewCapture:
        self._require_current()
        value = self._reader.capture_policy_preview(libraries, limit, drafts)
        self._require_current()
        return value

    def metadata_policy_preview_baseline(
        self, libraries: tuple[str, ...]
    ) -> tuple[str, tuple[tuple[str, ResolvedMetadataPolicy | None], ...]]:
        self._require_current()
        value = self._reader.metadata_policy_preview_baseline(libraries)
        self._require_current()
        return value

    def current_policy_impact_pairs(
        self, library: str, limit: int
    ) -> tuple[int, tuple[tuple[MetadataReport, ProposalSet], ...]]:
        self._require_current()
        value = self._reader.current_policy_impact_pairs(library, limit)
        self._require_current()
        return value

    def preview_shadow_packet(
        self, review_case_id: str, *, include_policy_ignored: bool = False
    ) -> ShadowReviewPacket:
        if self._closed:
            raise MetadataReportError("database is unavailable")
        self._require_current()
        transaction = TransactionScope(
            self._connection, "preview_shadow_packet", deferred=True
        )
        try:
            transaction.begin()
            packet = self._reader._shadow_packet(
                review_case_id, include_policy_ignored=include_policy_ignored
            )
            transaction.commit()
            self._require_current()
            return packet
        except (
            sqlite3.Error,
            ReviewCaseValueError,
            ShadowReviewValueError,
        ) as error:
            transaction.rollback()
            raise MetadataReportError("shadow decision preview failed") from error
        except BaseException:
            transaction.rollback()
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._connection.close()
        finally:
            os.close(self._descriptor)


def open_shadow_preview_repository(path: Path) -> SQLiteShadowPreviewRepository:
    """Open an exact-current SQLite database without create or write authority."""
    descriptor = -1
    connection: sqlite3.Connection | None = None
    try:
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        if not nofollow:
            raise MetadataReportError("database no-follow access is unavailable")
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | nofollow,
        )
        information = os.fstat(descriptor)
        if not stat.S_ISREG(information.st_mode):
            raise MetadataReportError("database path is invalid")
        identity = (
            information.st_dev,
            information.st_ino,
            information.st_size,
            information.st_mtime_ns,
            information.st_ctime_ns,
        )
        _validate_delete_mode_header(descriptor)
        _reject_database_sidecars(path)
        _validate_existing_read_only(path, descriptor)
        _reject_database_sidecars(path)
        absolute = str(path.absolute())
        uri = f"file:{quote(absolute, safe='/')}?mode=ro&immutable=1"
        connection = sqlite3.connect(uri, uri=True, isolation_level=None)
        _validate_connection_binding(connection, path, descriptor)
        _register_casefold(connection)
        connection.execute("PRAGMA query_only=ON")
        if connection.execute("PRAGMA query_only").fetchone() != (1,):
            raise MetadataReportError("database query-only mode is unavailable")
        if connection.execute("PRAGMA database_list").fetchall() == []:
            raise MetadataReportError("database connection identity is unavailable")
        _validate_schema(connection, read_only=True)
        _reject_database_sidecars(path)
        current = path.lstat()
        if (
            not stat.S_ISREG(current.st_mode)
            or (
                current.st_dev,
                current.st_ino,
                current.st_size,
                current.st_mtime_ns,
                current.st_ctime_ns,
            )
            != identity
        ):
            raise MetadataReportError("database authority changed")
        repository = SQLiteShadowPreviewRepository(
            connection, descriptor, path, identity
        )
        connection = None
        descriptor = -1
        return repository
    except MetadataReportError:
        raise
    except (OSError, sqlite3.Error, ValueError) as error:
        raise MetadataReportError("database is unavailable or incompatible") from error
    finally:
        if connection is not None:
            connection.close()
        if descriptor >= 0:
            os.close(descriptor)


def _database_open_flags() -> int:
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow:
        raise MetadataReportError("database no-follow access is unavailable")
    return os.O_RDWR | getattr(os, "O_CLOEXEC", 0) | nofollow


def open_existing_database(
    path: Path,
    flags: int | None = None,
    expected_identity: tuple[int, int] | None = None,
) -> tuple[int, os.stat_result]:
    """Open an existing database without following a link, and admit only a
    regular file with a rollback-journal header; the caller owns the
    descriptor. The server's open and regenerate-derived share this."""
    descriptor = os.open(path, _database_open_flags() if flags is None else flags)
    try:
        information = os.fstat(descriptor)
        if (
            expected_identity is not None
            and (information.st_dev, information.st_ino) != expected_identity
        ):
            raise MetadataReportError("database authority changed")
        if not stat.S_ISREG(information.st_mode):
            raise MetadataReportError("database path is invalid")
        _validate_delete_mode_header(descriptor)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor, information


# The connection that serves owner requests re-reads the same pages on every
# browse read; SQLite's 2 MiB default sends them to the filesystem each time
# (#2116). Every other connection keeps the default.
_REQUEST_PAGE_CACHE_KIB = 64 * 1024


def open_repository(
    path: Path,
    *,
    create: bool = True,
    expected_identity: tuple[int, int] | None = None,
    cross_thread: bool = False,
    authority: object | None = None,
    admission: OperationAdmission | None = None,
    recover_stale_bindings: bool = False,
    activity_documents: ActivityDocuments | None = None,
    request_cache: bool = False,
) -> SQLiteMetadataReportRepository:
    if type(recover_stale_bindings) is not bool or (
        recover_stale_bindings and authority is not None
    ):
        raise MetadataReportError("database recovery authority is invalid")
    descriptor = -1
    connection: _BoundConnection | None = None
    binding: _LinuxDatabaseBinding | None = None
    portable_authority: _PortableDatabaseAuthority | None = None
    owns_authority = False
    try:
        flags = _database_open_flags()
        if (
            create
            and authority is None
            and expected_identity is None
            and not os.path.lexists(path)
        ):
            create_database(path)
        if os.path.lexists(path):
            descriptor, information = open_existing_database(
                path, flags, expected_identity
            )
            if sys.platform.startswith("linux"):
                binding = _LinuxDatabaseBinding.create(
                    path,
                    descriptor,
                    authority,
                    recover_stale=(
                        lambda parent, database, current: recover_private_bindings(
                            parent,
                            database,
                            path.name,
                            _validate_existing_read_only,
                            current,
                        )
                    )
                    if recover_stale_bindings
                    else None,
                )
                descriptor = -1
                if not binding.borrows_schema_validation():
                    _validate_existing_read_only(
                        binding.alias_path, binding.descriptor, activity_documents
                    )
                binding.require_current()
            elif authority is None:
                _reject_database_sidecars(path)
                _validate_existing_read_only(path, descriptor, activity_documents)
                _reject_database_sidecars(path)
            else:
                # A dependent of a live root: it borrows that root's inode
                # identity and schema admission, and the rollback journal it
                # may see is that root's open transaction rather than
                # recovery state. `-wal` and `-shm` stay refused.
                if type(authority) is not _PortableDatabaseAuthority:
                    raise MetadataReportError("database authority changed")
                authority.require_current()
                if path.absolute() != authority.configured_path:
                    raise MetadataReportError("database authority changed")
                if authority.expected_identity != (
                    information.st_dev,
                    information.st_ino,
                ):
                    raise MetadataReportError("database authority changed")
                portable_authority = authority
                _reject_database_sidecars(path, allow_rollback_journal=True)
                if not authority.borrows_schema_validation():
                    _validate_existing_read_only(path, descriptor)
        elif expected_identity is not None:
            raise MetadataReportError("database authority changed")
        else:
            raise MetadataReportError("database is unavailable")
        database_path = binding.alias_path if binding is not None else path
        database_descriptor = binding.descriptor if binding is not None else descriptor
        connection = _connect_bound(
            database_path,
            database_descriptor,
            binding.require_current if binding is not None else None,
            cross_thread=cross_thread,
            allow_rollback_journal=portable_authority is not None,
        )
        connection.binding = binding
        _register_casefold(connection)
        connection.create_function(
            "ml_cover_consideration_current",
            2,
            lambda _document, _replay_reference: 0,
        )
        if binding is not None:
            binding.require_current()
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA journal_mode=DELETE")
        connection.execute("PRAGMA synchronous=EXTRA")
        connection.execute("PRAGMA busy_timeout=5000")
        if request_cache:
            connection.execute(f"PRAGMA cache_size=-{_REQUEST_PAGE_CACHE_KIB}")
        if binding is not None:
            binding.mark_schema_validated()
        if binding is None and portable_authority is None:
            portable_authority = _PortableDatabaseAuthority(
                path, (information.st_dev, information.st_ino)
            )
            owns_authority = True
            portable_authority.mark_schema_validated()
        if binding is None:
            os.close(descriptor)
            descriptor = -1
        repository = SQLiteMetadataReportRepository(
            connection,
            binding,
            (information.st_dev, information.st_ino),
            portable_authority,
            owns_authority=owns_authority,
            documents=activity_documents,
        )
        try:
            repository.reviewer_access_store().snapshot()
        except ReviewerAccessStoreError as error:
            raise MetadataReportError("reviewer access state is unavailable") from error
        if admission is not None:
            repository.bind_operation_admission(admission)
        connection = None
        binding = None
        return repository
    except BaseException as error:
        if connection is not None:
            connection.close()
        if binding is not None:
            try:
                binding.close()
            except MetadataReportError:
                pass
        if authority is not None and plain_busy_cause(error):
            # A dependent of a live root only reads here, and its connection
            # is closed, so the same open can be tried again (#2963).
            raise DatabaseBusyError() from error
        if not isinstance(error, (OSError, sqlite3.Error)):
            raise
        raise MetadataReportError("database is unavailable or incompatible") from error
    finally:
        if descriptor >= 0:
            os.close(descriptor)


class NonClosingRepository:
    """Let one composed service borrow a pipeline-owned repository connection."""

    def __init__(self, repository: SQLiteMetadataReportRepository) -> None:
        self._repository = repository

    # A delegating proxy resolves every other member dynamically, so ``Any`` is
    # the only description of what borrowing a member actually yields.
    def __getattr__(self, name: str) -> Any:
        return getattr(self._repository, name)

    def close(self) -> None:
        return None


# The schema spine now lives in `schema.py`, but 33 test modules and the
# composition root import these names from here. Re-export rather than rewrite
# the call sites.
__all__ = [
    "NonClosingRepository",
    "SQLiteMetadataReportRepository",
    "SQLiteShadowPreviewRepository",
    "_LinuxDirectoryChain",
    "_provider_recovery_outbox_id",
    "open_repository",
    "open_shadow_preview_repository",
]
