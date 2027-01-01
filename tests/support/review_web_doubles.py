"""Shared review-web test doubles and the authenticated transport fixture.

The fake repository, preparation control, and activity application are
used by the review-web cohorts and by three modules outside them, which
previously reached into another module's tests to get them.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Generic, Literal, NoReturn, TypeVar, cast

from fastapi.testclient import TestClient

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence.regeneration_backup import (
    delete_restore_point,
    lapse_restore_point,
    restamp_restore_point,
    restore_point_deletes_at,
    restore_point_holds,
    restore_point_revision,
)
from mechanical_librarian.adapters.persistence.schema import _review_casefold
from mechanical_librarian.application.configuration import ReviewWebConfiguration
from mechanical_librarian.application.continuous_field_effects import (
    CONTINUOUS_FIELD_ACTIVITY_SCHEMA,
    ContinuousGuardedApplication,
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
    GenreNameUse,
    GenreWork,
)
from mechanical_librarian.application.identifier_import import IdentifierImportRefused
from mechanical_librarian.application.metadata_policy import (
    PolicyContentionError,
    PolicyPreviewCapture,
    PolicyPreviewLibraryCapture,
    PolicyTransition,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.name_variants import (
    NameGroupsPage,
    NameRole,
    NameVariantCount,
    NameWorksPage,
)
from mechanical_librarian.application.owner_search import OwnerSearchRefused
from mechanical_librarian.application.regeneration_notice import (
    RegenerationNotice,
    RegenerationNoticeDismissalInvalid,
    RegenerationNoticeStore,
)
from mechanical_librarian.application.review_covers import (
    CalibrationRow,
    CoverKey,
    CoverPageSnapshot,
    CoverView,
)
from mechanical_librarian.application.review_pipeline import (
    PipelineProgress,
)
from mechanical_librarian.application.review_web import (
    CurrentReviewCaseSnapshot,
    LibraryLabels,
    LibraryLensFilter,
    ReviewAttentionSnapshot,
    ReviewLibraryProgress,
    ReviewLibrarySnapshot,
    ValidatedDocumentCache,
    _single_source_choice,
)
from mechanical_librarian.application.write_plan import (
    PlanFileEncoder,
    PlanRow,
    ProducedStream,
)
from mechanical_librarian.domain.automatic_decision import AutomaticSafetyState
from mechanical_librarian.domain.description_advice import DescriptionAdviceBinding
from mechanical_librarian.domain.failure_diagnostics import FailureCategory
from mechanical_librarian.domain.field_effect import LIST_DESTINATIONS
from mechanical_librarian.domain.genre_list import (
    EffectiveGenreList,
    starter_effective_list,
)
from mechanical_librarian.domain.human_decision import (
    HUMAN_DECISION_EVENT_SCHEMA,
    HumanDecision,
)
from mechanical_librarian.domain.library_visit import ListingPositions
from mechanical_librarian.domain.metadata_policy import (
    MetadataPolicyProfile,
    ResolvedMetadataPolicy,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    DispatchOutcome,
    FileFacts,
    MetadataReport,
    ProviderLaneObservation,
    ProviderObservation,
    ProviderStatus,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    TargetSeries,
    field_evidence_providers,
)
from mechanical_librarian.domain.preparation_presentation import (
    PreparationPresentation,
    PreparationPresentationError,
    PreparationTrigger,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.review_field_classification import (
    ReviewFieldCause,
)
from mechanical_librarian.domain.value_flags import report_source_titles, value_flags
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from mechanical_librarian.interfaces.web import StoreOwnerPassword
from tests.support.activity_seed import seed_activity  # noqa: E402
from tests.support.owner_verifier import owner_verifier
from tests.support.review_cases import _report
from tests.unit.review_app_fixture import (
    TEST_REACT_BUILD_IDENTITY,
    create_transport_test_app,
)

_T = TypeVar("_T")

# The exact attention row `ReviewAttentionSnapshot` declares. `rows` below is
# annotated with it so a narrowed row fails the gate rather than reaching the
# reader as padding (#703).
# The statuses `metadata_report_browse_facts.provider_limited` flags.
_LIMITING_STATUSES = frozenset(
    {
        "authentication",
        "authorization",
        "rate_limited",
        "unavailable",
        "incomplete",
        "malformed",
        "oversized",
        "candidate_limit_exceeded",
        "query_limit_exceeded",
    }
)
_AttentionRow = tuple[
    str, str, str, int, str | None, ReviewFieldCause | None, bool, bool, str | None
]


def _flagged(report: MetadataReport) -> bool:
    """Whether a report meets a value flag, by the rules the adapter stores."""
    return bool(
        value_flags(
            report.target.fields,
            report_source_titles(json.loads(report.to_json())["providers"]),
        )
    )


# The exact library row `ReviewLibrarySnapshot` declares, annotated for the
# same reason (#711). The double emitted five of these seven columns behind a
# standing `type: ignore[misc]`, so `suspended_destinations`,
# `shadow_abstention_destinations` and `terminal_document` reached
# `BrowseReviewLibrary.library()` as the padding its `len(row)` guards
# supplied rather than as anything the double had said.
_LibraryRow = tuple[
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


class FakeReviewRepository:
    def __init__(self, case: ReviewCase, report) -> None:
        self.case = case
        self.report = report
        self.browse_cases = [(case, report)]
        self.browse_without_cases: list[MetadataReport] = []
        self.advice: dict[str, object] = {
            "results": [],
            "state": "not_requested",
        }
        # (occurred_at, client_digest), as the session store keeps them.
        self.failures: list[tuple[int, str]] = []
        self.sessions: dict[str, tuple[str, str, int, int | None]] = {}
        self.decisions: dict[str, str] = {}
        self.automatic_selected_values: tuple[tuple[str, dict[str, object]], ...] = ()
        self.history: list[dict[str, object]] = [
            {
                "checkpoint": 1,
                "kind": "admitted",
                "reason": "actionable",
                "transition_id": "review_transition_" + "a" * 64,
            }
        ]
        # Destinations whose recorded decision has advanced past the reversible
        # effect states, and can therefore no longer be changed.
        self.override_blocked_destinations: tuple[str, ...] = ()
        # Capability suspensions keyed by `(connection, destination)`, read by
        # the detail composition whenever a real applier is attached.
        self.capability_suspensions: dict[tuple[str, str], str] = {}
        self.revoke_failure = False
        self.revoke_result = "revoked"
        self.end_others_failure = False
        self.end_others_result = "ended"
        self.rotate_failure = False
        self.rotate_result = "rotated"
        self.existence_failure = False
        self.case_current = True
        self.current_successor: str | None = None
        self.successor_failure = False
        self.policy_documents: dict[str, str] = {}
        self.policy_count_calls: list[str] = []
        builtin = MetadataPolicyProfile.builtin()
        self.active_policy_id = builtin.policy_id
        self.policy_transition: PolicyTransition | None = None
        self.shadow_mode = "review"
        self.shadow_outcomes: tuple[tuple[str, int], ...] = ()
        self.shadow_outcomes_decided = False
        self.case_ready_at = 990
        # The two trailing attention columns the real adapter selects, keyed by
        # destination so a work's rows carry different values: the shadow
        # disposition recorded for that destination, and the cause when
        # automatic handling is suspended for it.
        self.attention_dispositions: dict[str, str] = {}
        self.attention_causes: dict[str, ReviewFieldCause] = {}
        self.policy_attention_destinations: tuple[str, ...] = ()
        # The four library columns the real adapter derives per row, keyed so a
        # page carries a different value for each work: the first three by the
        # review case the adapter looks them up by, the terminal document by
        # the target item the adapter reads it for. A work absent from a map
        # gets the empty answer, which is the adapter's answer for a row with
        # no case or no failed work.
        self.library_automatic_attention: dict[str, tuple[str, ...]] = {}
        self.library_suspensions: dict[str, tuple[str, ...]] = {}
        self.library_shadow_abstentions: dict[str, tuple[str, ...]] = {}
        self.library_terminal_documents: dict[str, str] = {}
        self.library_attention_counts: dict[str, int] = {}
        self.preparation_presentation_value: PreparationPresentation | None = None
        self.dismissed_preparation_runs: list[str] = []
        self.dismiss_preparation_error: Exception | None = None
        # The latest regeneration of the derived rows (#2039); none by
        # default, as the ledger's store answers before the first.
        self.regeneration_notice: RegenerationNotice | None = None
        self.dismissed_regenerations: list[int] = []
        self.upgrade_notice_error: Exception | None = None
        self.notice_configured: frozenset[tuple[str, str]] | None = None
        # The real private folder whose `regeneration-backup` the restore
        # point reads and deletes (#2164); none by default, so none is kept.
        self.restore_point_parent: Path | None = None
        # Each recorded use of Library, and what the next one answers (#1351).
        self.library_visits: list[tuple[ListingPositions | None, int]] = []
        self.library_visit_moves: bool | Exception = False
        # The clock each Library and progress read was given (#1351).
        self.library_read_clocks: list[int] = []
        self.progress_read_clocks: list[int] = []
        self.duplicate_candidates = DuplicateCandidates((), (), ())
        self.file_health = FileHealthPage({}, 0, 0, ())
        self.file_health_reads: list[tuple[object, ...]] = []
        self.name_variant_counts: tuple[NameVariantCount, ...] = ()
        self.name_groups = NameGroupsPage(0, 0, ())
        self.name_works = NameWorksPage(None, 0, ())
        self.name_reads: list[tuple[object, ...]] = []
        # The durable safety posture a fresh store starts with (#780). The
        # double previously had none, so every safety read through it was
        # "automatic safety is unavailable" whether or not a test meant it.
        self.automatic_safety = AutomaticSafetyState(False, None, ())
        # Each owner-entry field's value before the work's latest verified
        # write; empty is the store's answer for a work never written.
        self.previous_values: tuple[tuple[str, object], ...] = ()
        # An attribute rather than a method so a test can substitute a
        # degraded or failing status read; the default is a quiet store.
        # Each takes the configured libraries, as the store does.
        self.operational_snapshot: Callable[..., dict[str, object]] = lambda *_: {
            "signals": []
        }
        self.owner_stop_snapshot: Callable[..., dict[str, object]] = lambda *_: {
            "signals": []
        }

    def close(self) -> None:
        # The double holds no connection, so the owner's shutdown has nothing
        # to release; a test that proves the call is made records it itself.
        return None

    def automatic_safety_state(self) -> AutomaticSafetyState:
        return self.automatic_safety

    def set_automatic_safety_state(
        self, state: AutomaticSafetyState, _updated_at: int
    ) -> None:
        self.automatic_safety = state

    def pause_automatic_safety(
        self, paused: bool, _updated_at: int
    ) -> AutomaticSafetyState:
        current = self.automatic_safety
        self.automatic_safety = AutomaticSafetyState(
            paused, current.global_suspension, current.category_suspensions
        )
        return self.automatic_safety

    def recover_automatic_safety(
        self, _updated_at: int, category: str | None
    ) -> AutomaticSafetyState:
        current = self.automatic_safety
        self.automatic_safety = AutomaticSafetyState(
            current.paused,
            None if category is None else current.global_suspension,
            tuple(item for item in current.category_suspensions if item[0] != category),
        )
        return self.automatic_safety

    def activate_qualified_automatic(
        self, _updated_at: int, _libraries: tuple[str, ...] | None
    ) -> str:
        # Deliberately refused: the double seals no qualification, so it can
        # never confirm Automatic. Qualified confirmation is proved against
        # the real persisted store.
        raise MetadataReportError("automatic posture qualification is unavailable")

    def previous_field_values(
        self,
        _connection: str,
        _library: str,
        _work_id: str,
        _reading: Mapping[str, object] | None = None,
    ) -> tuple[tuple[str, object], ...]:
        return self.previous_values

    def written_field_values(
        self, _review_case_id: str
    ) -> tuple[tuple[str, object], ...]:
        return ()

    def preparation_presentation(self, _now: int) -> PreparationPresentation | None:
        return self.preparation_presentation_value

    def dismiss_preparation_presentation(self, run_id: str, _dismissed_at: int) -> None:
        if self.dismiss_preparation_error is not None:
            raise self.dismiss_preparation_error
        presentation = self.preparation_presentation_value
        if presentation is None or presentation.run_id != run_id:
            raise PreparationPresentationError("stale")
        if not presentation.dismissible:
            raise PreparationPresentationError("not_dismissible")
        self.dismissed_preparation_runs.append(run_id)
        self.preparation_presentation_value = None

    def _restore_point(self, read: Callable[[int], _T], none: _T) -> _T:
        if self.restore_point_parent is None:
            return none
        parent = os.open(self.restore_point_parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return read(parent)
        finally:
            os.close(parent)

    def restore_point_revision(self) -> str | None:
        return self._restore_point(restore_point_revision, None)

    def restore_point_deletes_at(self) -> int | None:
        return self._restore_point(restore_point_deletes_at, None)

    def delete_restore_point(self, expected_revision: str) -> bool:
        return self._restore_point(
            lambda parent: delete_restore_point(
                parent, expected_revision, lambda: None
            ),
            False,
        )

    def lapse_restore_point(self, now: int) -> bool:
        return self._restore_point(
            lambda parent: lapse_restore_point(parent, now, lambda: None), False
        )

    def restamp_kept_copies(self) -> None:
        self._restore_point(restamp_restore_point, None)

    def regeneration_notice_store(self) -> RegenerationNoticeStore:
        return self

    def read_regeneration_notice(
        self, configured: frozenset[tuple[str, str]]
    ) -> RegenerationNotice | None:
        self.notice_configured = configured
        if self.upgrade_notice_error is not None:
            raise self.upgrade_notice_error
        return self.regeneration_notice

    def restore_point_holds(self, epoch: int) -> bool:
        return self._restore_point(
            lambda parent: restore_point_holds(parent, epoch), False
        )

    def dismiss_regeneration_notice(
        self, regeneration_id: int, finished_at: int, dismissed_at: int
    ) -> bool:
        # As the ledger's store answers: one dismissal per regeneration, a
        # second one changes nothing, and a run that is not the latest, with
        # another finish, or not finished at `dismissed_at` is refused.
        if self.upgrade_notice_error is not None:
            raise self.upgrade_notice_error
        notice = self.regeneration_notice
        if (
            notice is None
            or notice.regeneration_id != regeneration_id
            or notice.finished_at != finished_at
            or dismissed_at < notice.finished_at
        ):
            raise RegenerationNoticeDismissalInvalid
        if notice.dismissed:
            return False
        self.dismissed_regenerations.append(regeneration_id)
        self.regeneration_notice = replace(notice, dismissed=True)
        return True

    def record_library_visit(self, listing: ListingPositions | None, now: int) -> bool:
        if isinstance(self.library_visit_moves, Exception):
            raise self.library_visit_moves
        self.library_visits.append((listing, now))
        return self.library_visit_moves

    # Find this book (#1477): the double holds no links. A view reads none and
    # a write is refused as the store refuses an unknown work; the real store
    # is proved in `test_find_this_book_routes.py`.
    def owner_link_replay(self, request_id: str) -> dict[str, object] | None:
        return None

    def owner_link_view_inputs(self, connection: str, library: str, item: str) -> None:
        return None

    def choose_owner_link(self, *args: object, **kwargs: object) -> dict[str, object]:
        raise OwnerSearchRefused("work_not_found")

    def withdraw_owner_link(self, *args: object, **kwargs: object) -> dict[str, object]:
        raise OwnerSearchRefused("work_not_found")

    # Identifiers file imports (#1478): the double has no catalogue, so a
    # preview is refused unreadable and nothing is ever imported; the real
    # store is proved in `test_identifier_import_web.py`.
    def identifier_candidates(self, connection: str, library: str) -> NoReturn:
        raise IdentifierImportRefused("library_unreadable")

    def identifier_import_replay(self, request_id: str) -> None:
        return None

    def identifier_import_for_preview(self, preview_digest: str) -> None:
        return None

    def import_identifiers(self, *args: object, **kwargs: object) -> NoReturn:
        raise IdentifierImportRefused("preview_not_found")

    def withdraw_identifier_import(self, *args: object, **kwargs: object) -> NoReturn:
        raise IdentifierImportRefused("import_not_found")

    def identifier_import_status(self, import_id: str) -> None:
        return None

    def review_case_ready_at(self, review_case_id: str) -> int | None:
        if review_case_id != self.case.review_case_id:
            return None
        return self.case_ready_at

    def capture_policy_preview(
        self,
        libraries: tuple[str, ...],
        limit: int,
        drafts: tuple[ResolvedMetadataPolicy, ...] = (),
    ) -> PolicyPreviewCapture:
        return PolicyPreviewCapture(
            MetadataPolicyProfile.from_data(json.loads(self.active_metadata_policy())),
            1 if self.policy_transition is None else self.policy_transition.generation,
            tuple(
                PolicyPreviewLibraryCapture(
                    library,
                    None,
                    self.current_unapplied_count(library),
                    (),
                    WorkIdentityLevel.IDENTIFIER,
                )
                for library in libraries
            ),
        )

    def current_unapplied_count(self, library: str) -> int:
        self.policy_count_calls.append(library)
        return 0

    def create_metadata_policy_draft(self, document: str) -> str:
        policy_id = "policy_" + hashlib.sha256(document.encode()).hexdigest()
        self.policy_documents[policy_id] = document
        return policy_id

    def get_metadata_policy_draft(self, policy_id: str) -> str:
        return self.policy_documents[policy_id]

    def active_metadata_policy(self) -> str:
        if self.active_policy_id == MetadataPolicyProfile.builtin().policy_id:
            return MetadataPolicyProfile.builtin().canonical_json
        return self.policy_documents[self.active_policy_id]

    def activate_metadata_policy(
        self,
        policy_id,
        expected_active_policy_id,
        resolutions,
        activated_at,
        *,
        expected_active_generation,
    ):
        generation = (
            1 if self.policy_transition is None else self.policy_transition.generation
        )
        if (
            expected_active_policy_id != self.active_policy_id
            or expected_active_generation != generation
        ):
            # The real seam signals contention with a typed condition, and this
            # double only ever satisfied the old message search by accident of
            # the word it chose.
            raise PolicyContentionError("stale", "policy state moved")
        if policy_id == self.active_policy_id:
            return None
        previous = self.active_policy_id
        self.active_policy_id = policy_id
        self.policy_transition = PolicyTransition(
            "policy_transition_" + "a" * 64,
            previous,
            policy_id,
            generation + 1,
            "completed",
            0,
            0,
            0,
            False,
        )
        return self.policy_transition

    def metadata_policy_transition(self):
        return self.policy_transition

    def retry_metadata_policy_transition(self, transition_id, retried_at):
        return self.policy_transition

    def acknowledge_metadata_policy_transition(self, transition_id, acknowledged_at):
        value = cast(PolicyTransition, self.policy_transition)
        self.policy_transition = replace(value, acknowledged=True)
        return self.policy_transition

    def current_resolved_policy_id(self, library):
        return self.current_resolved_metadata_policy(library).resolved_id

    def current_resolved_metadata_policy(self, library: str) -> ResolvedMetadataPolicy:
        return resolve_policy(
            MetadataPolicyProfile.from_data(json.loads(self.active_metadata_policy())),
            library,
        )

    def shadow_posture(self):
        return self.shadow_mode

    def enter_shadow_preview(self, updated_at, libraries):
        self.shadow_mode = "preview"
        return self.shadow_mode

    def list_shadow_outcomes(self, limit):
        return self.shadow_outcomes[:limit]

    def list_shadow_sample(self, limit):
        return tuple(
            (document, evaluated_at, self.shadow_outcomes_decided)
            for document, evaluated_at in self.shadow_outcomes[:limit]
        )

    def begin_login(
        self,
        now: int,
        client_digest: str,
        window_seconds: int,
        client_maximum: int,
        global_maximum: int,
    ) -> bool | Literal["overall_limit"]:
        self.failures = [
            value for value in self.failures if value[0] >= now - window_seconds
        ]
        own = (
            sum(client == client_digest for _, client in self.failures) < client_maximum
        )
        permitted = len(self.failures) < global_maximum and own
        if permitted:
            self.failures.append((now, client_digest))
        return "overall_limit" if not permitted and own else permitted

    def create_review_session(
        self,
        session_digest: str,
        csrf_digest: str,
        created_at: int,
        expires_at: int,
        client_digest: str,
    ) -> None:
        self.sessions[session_digest] = ("owner", csrf_digest, expires_at, None)
        self.failures = [value for value in self.failures if value[1] != client_digest]

    def authenticate_review_session(
        self, session_digest: str, now: int
    ) -> tuple[str, str, int]:
        actor, csrf, expires, revoked = self.sessions[session_digest]
        if revoked is not None or expires <= now:
            raise RuntimeError
        return actor, csrf, expires

    def rotate_review_session_csrf(
        self, session_digest: str, csrf_digest: str, now: int
    ) -> str:
        if self.rotate_failure:
            raise RuntimeError
        if self.rotate_result != "rotated":
            return self.rotate_result
        actor, _, expires, revoked = self.sessions[session_digest]
        if revoked is not None or expires <= now:
            return "unauthorized"
        self.sessions[session_digest] = (actor, csrf_digest, expires, None)
        return "rotated"

    def revoke_review_session(
        self, session_digest: str, csrf_digest: str, now: int
    ) -> str:
        if self.revoke_failure:
            raise RuntimeError
        if self.revoke_result != "revoked":
            return self.revoke_result
        session = self.sessions.get(session_digest)
        if session is None:
            return "unauthorized"
        actor, csrf, expires, revoked = session
        if revoked is not None or expires <= now:
            return "unauthorized"
        if csrf != csrf_digest:
            return "csrf"
        self.sessions[session_digest] = (actor, csrf, expires, now)
        return "revoked"

    def end_review_sessions_except(self, session_digest: str) -> int:
        ended = len(self.sessions) - (session_digest in self.sessions)
        self.sessions = {
            digest: session
            for digest, session in self.sessions.items()
            if digest == session_digest
        }
        self.failures = []
        return ended

    def end_other_review_sessions(
        self, session_digest: str, csrf_digest: str, now: int
    ) -> tuple[str, int]:
        if self.end_others_failure:
            raise RuntimeError
        if self.end_others_result != "ended":
            return self.end_others_result, 0
        session = self.sessions.get(session_digest)
        if session is None:
            return "unauthorized", 0
        _actor, csrf, expires, revoked = session
        if revoked is not None or expires <= now:
            return "unauthorized", 0
        if csrf != csrf_digest:
            return "csrf", 0
        ended = len(self.sessions) - 1
        self.sessions = {session_digest: session}
        return "ended", ended

    def review_case_exists(self, review_case_id: str) -> bool:
        if self.existence_failure:
            raise RuntimeError
        return review_case_id == self.case.review_case_id

    def get_review_case(self, review_case_id: str) -> str:
        if review_case_id != self.case.review_case_id:
            raise RuntimeError
        return json.dumps(
            {
                "case": self.case.to_data(),
                "current": self.case_current,
                "schema_version": "review-case-get-v1",
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )

    def get_review_case_history(
        self, review_case_id: str, limit: int
    ) -> tuple[dict[str, object], ...]:
        if review_case_id != self.case.review_case_id:
            raise RuntimeError
        return tuple(self.history[-limit:])

    def get_review_case_decisions(self, review_case_id: str) -> tuple[str, ...]:
        return tuple(self.decisions.values())

    def record_authored_description_decision(
        self,
        candidate_id: str,
        binding: DescriptionAdviceBinding,
        idempotency_digest: str,
        now: int,
    ) -> str:
        # Authored admission is exercised against the real persisted service;
        # ordinary fake decisions cannot mint authored authority.
        raise ValueError("authored description candidate is not configured")

    def request_description_retry(
        self, review_case_id: str, now: int
    ) -> tuple[str, str]:
        raise ValueError("description preparation is not configured")

    def review_case_level_offer(self, review_case_id: str) -> str | None:
        """The double stores no Book matching offers: every field is live."""
        return None

    def require_reconciled_case(self, review_case_id: str, refused_at: int) -> None:
        """The double is always at identifier: no case waits for a check."""

    def find_human_decision(self, idempotency_digest: str) -> str | None:
        return next(
            (
                document
                for document in self.decisions.values()
                if HumanDecision.from_json(document).idempotency_digest
                == idempotency_digest
            ),
            None,
        )

    def record_human_decision(
        self,
        decision: HumanDecision,
        *,
        cover_consideration_id: str | None = None,
        cover_confirmation: dict[str, object] | None = None,
        applied: object | None = None,
        pinned_over: object | None = None,
    ) -> str:
        del cover_consideration_id, pinned_over
        # A press's applied answer is the real store's to bind (#1347).
        assert applied is None
        existing = self.decisions.get(decision.destination)
        if existing is not None:
            return existing
        self.decisions[decision.destination] = decision.to_json()
        event_id = (
            "human_decision_event_"
            + hashlib.sha256(
                (HUMAN_DECISION_EVENT_SCHEMA + ":" + decision.decision_id).encode(
                    "utf-8"
                )
            ).hexdigest()
        )
        target = next(
            field
            for field in self.case.target["fields"]
            if field["destination"] == decision.destination
        )
        current = target.get("value") if target.get("state") == "value" else None
        kind = (
            "list"
            if decision.destination in LIST_DESTINATIONS
            else "series"
            if decision.destination == "series"
            else "text"
        )
        self.history.append(
            {
                "actor": decision.actor,
                "decision_id": decision.decision_id,
                "destination": decision.destination,
                "event_id": event_id,
                "kind": "human_decision_recorded",
                "kept_from": None,
                "occurred_at": decision.occurred_at,
                "outcome": decision.outcome,
                "previous_value": None
                if current is None
                else {"kind": kind, "value": current},
                "review_case_id": decision.review_case_id,
                "schema_version": HUMAN_DECISION_EVENT_SCHEMA,
                "selected_value": decision.selected_value
                if decision.outcome == "accept"
                else None
                if decision.outcome == "reject" or current is None
                else {"kind": kind, "value": current},
            }
        )
        return decision.to_json()

    def get_review_case_report(self, review_case_id: str) -> str:
        if review_case_id != self.case.review_case_id:
            raise RuntimeError
        return self.report.to_json()

    def current_review_case_successor(self, review_case_id: str) -> str | None:
        if self.successor_failure:
            raise RuntimeError
        if review_case_id != self.case.review_case_id:
            raise RuntimeError
        return self.current_successor

    def read_current_review_case(
        self, review_case_id: str, history_limit: int | None
    ) -> CurrentReviewCaseSnapshot:
        return CurrentReviewCaseSnapshot(
            case_document=self.get_review_case(review_case_id),
            report_document=self.get_review_case_report(review_case_id),
            report=self.report,
            decision_documents=self.get_review_case_decisions(review_case_id),
            automatic_selected_values=self.automatic_selected_values,
            history=(
                ()
                if history_limit is None
                else self.get_review_case_history(review_case_id, history_limit)
            ),
            override_blocked_destinations=self.override_blocked_destinations,
            policy_attention_destinations=self.policy_attention_destinations,
            resolved_policy_document=None,
        )

    def field_effect_capability_suspension(
        self, connection: str, destination: str
    ) -> str | None:
        return self.capability_suspensions.get((connection, destination))

    @staticmethod
    def _field_attention(case: ReviewCase, proposal: dict[str, object]) -> bool:
        result = proposal["result"]
        assert isinstance(result, dict)
        # A single-source choice is the owner's to choose but is not queued
        # (#1310), so the double reads the same shape as the case page.
        return (
            result["outcome"] == "unresolved_choice"
            and not _single_source_choice(proposal)
        ) or (
            proposal["destination"] in {"title", "subtitle", "series"}
            and any(
                sibling["result"]["reasons"] == ["no_safe_bibliographic_combination"]
                for sibling in case.proposals
            )
        )

    @staticmethod
    def _match_reason(report: MetadataReport) -> str | None:
        """A caseless report's #1407 reason, as the browse fact derives it.

        A cover-only authority's lanes on an audio report count for nothing
        (#1779).
        """
        lanes = [
            lane
            for provider in field_evidence_providers(report)
            for lane in provider.lanes or (provider,)
        ]
        if any(lane.status is ProviderStatus.CANDIDATES for lane in lanes):
            return None
        if any(
            lane.status is ProviderStatus.NO_MATCH
            and (
                type(lane) is ProviderLaneObservation
                and lane.dispatch is not None
                and lane.dispatch.outcome is DispatchOutcome.REFUSED
                or any(
                    value.category is FailureCategory.WORK_IDENTITY_REFUSED
                    for value in lane.diagnostics
                )
            )
            for lane in lanes
        ):
            return "refused"

        def faulted(lane: ProviderObservation | ProviderLaneObservation) -> bool:
            return any(
                value.category is FailureCategory.ADAPTER_FAULT
                for value in lane.diagnostics
            )

        if any(
            lane.status.value in _LIMITING_STATUSES and not faulted(lane)
            for lane in lanes
        ):
            return "unavailable"
        if any(faulted(lane) for lane in lanes):
            return "adapter_fault"
        return "no_match"

    @staticmethod
    def _attention(case: ReviewCase) -> bool:
        return any(
            FakeReviewRepository._field_attention(case, proposal)
            for proposal in case.proposals
        )

    def _searched(self, search: str | None, library_labels: LibraryLabels = ()):
        if search is None:
            return self.browse_cases
        # The store's own fold, so a run of spaces matches one (#2238).
        query = _review_casefold(search)
        return [
            (case, report)
            for case, report in self.browse_cases
            if query
            in _review_casefold(
                " ".join(
                    (
                        report.target.current_title or "",
                        " ".join(
                            value
                            for field in report.target.fields
                            if field.destination is TargetDestination.AUTHORS
                            and type(field.value) is tuple
                            for value in field.value
                        ),
                        next(
                            (
                                label
                                for connection, library, label in library_labels
                                if (connection, library)
                                == (report.target.connection, report.target.library)
                            ),
                            "",
                        ),
                        report.target.library,
                        report.target.item,
                        report.file.format,
                    )
                )
            )
        ]

    def _current_review_cases(
        self,
        search: str | None,
        lens: LibraryLensFilter | None,
        library_labels: LibraryLabels = (),
    ) -> list[tuple[ReviewCase | None, MetadataReport]]:
        # A case is in attention or it is not; a caseless report is matched,
        # or it is the Not matched lens's (#1407). Looks wrong reads every
        # work through the rules the adapter stored (#1334).
        if lens == "new":
            # The double holds no visit, so nothing is new (#1351).
            return []
        if lens == "flagged":
            return [
                row
                for row in self._current_review_cases(search, None, library_labels)
                if _flagged(row[1])
            ]
        rows: list[tuple[ReviewCase | None, MetadataReport]] = [
            (case, report)
            for case, report in self._searched(search, library_labels)
            if lens is None
            or (
                lens != "not_matched"
                and self._attention(case) is (lens == "needs_attention")
            )
        ]
        if lens != "needs_attention":
            query = None if search is None else _review_casefold(search)
            rows.extend(
                (None, report)
                for report in self.browse_without_cases
                if (
                    lens is None
                    or (self._match_reason(report) is None)
                    is (lens == "no_attention_needed")
                )
                and (
                    query is None
                    or query
                    in _review_casefold(
                        " ".join(
                            (
                                report.target.current_title or "",
                                " ".join(
                                    value
                                    for field in report.target.fields
                                    if field.destination is TargetDestination.AUTHORS
                                    and type(field.value) is tuple
                                    for value in cast(tuple[str, ...], field.value)
                                ),
                                next(
                                    (
                                        label
                                        for connection, library, label in library_labels
                                        if (connection, library)
                                        == (
                                            report.target.connection,
                                            report.target.library,
                                        )
                                    ),
                                    "",
                                ),
                                report.target.library,
                                report.target.item,
                                report.file.format,
                            )
                        )
                    )
                )
            )
        rows.sort(
            key=lambda value: (
                value[0] is None or not self._attention(value[0]),
                value[0] is not None or self._match_reason(value[1]) is None,
                (value[1].target.current_title or "").casefold(),
                "" if value[0] is None else value[0].review_case_id,
            )
        )
        return rows

    def list_current_review_case_documents(
        self,
        search: str | None,
        limit: int,
        offset: int,
        lens: LibraryLensFilter | None,
        library_labels: LibraryLabels = (),
    ) -> tuple[tuple[str | None, str], ...]:
        return tuple(
            (None if case is None else case.to_json(), report.to_json())
            for case, report in self._current_review_cases(
                search, lens, library_labels
            )[offset : offset + limit]
        )

    def read_current_report_document(
        self, connection: str, library: str, item: str
    ) -> str | None:
        """Answer for exactly the reports the library page already lists.

        `None` where no such work is listed; the store-failure path is driven
        by tests that replace this method with one that raises.
        """
        for report in (
            *self.browse_without_cases,
            *(value for _case, value in self.browse_cases),
        ):
            target = report.target
            if (target.connection, target.library, target.item) == (
                connection,
                library,
                item,
            ):
                return report.to_json()
        return None

    def count_current_review_cases(
        self,
        search: str | None,
        library_labels: LibraryLabels = (),
    ) -> tuple[int, int]:
        rows = self._current_review_cases(search, None, library_labels)[:100_000]
        return len(rows), sum(
            case is not None and self._attention(case) for case, _ in rows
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
        self.library_read_clocks.append(now)
        rows = self.list_current_review_case_documents(
            search, limit, offset, lens, library_labels
        )
        everything = self._current_review_cases(search, None, library_labels)
        total, attention_total = self.count_current_review_cases(search, library_labels)
        identified = [
            (
                None
                if case_document is None
                else ReviewCase.from_json(case_document).review_case_id,
                case_document,
                report_document,
            )
            for case_document, report_document in rows
        ]
        # Annotated so a narrowed row fails the gate. This once had to be one
        # comprehension as well, because that form reports `misc` while
        # appending reports `arg-type`, which was disabled for `tests.*`; #693
        # enforces `arg-type` here, so both forms are now guarded (#703, #711).
        projected: list[_LibraryRow] = [
            (
                case_document,
                report_document,
                () if case_id is None else self.get_review_case_decisions(case_id),
                ()
                if case_id is None
                else self.library_automatic_attention.get(case_id, ()),
                () if case_id is None else self.library_suspensions.get(case_id, ()),
                ()
                if case_id is None
                else self.library_shadow_abstentions.get(case_id, ()),
                self.library_terminal_documents.get(
                    MetadataReport.from_json(report_document).target.item
                ),
                0
                if case_id is None
                else self.library_attention_counts.get(
                    case_id,
                    sum(
                        self._field_attention(
                            ReviewCase.from_json(cast(str, case_document)), proposal
                        )
                        for proposal in ReviewCase.from_json(
                            cast(str, case_document)
                        ).proposals
                    ),
                ),
                # The double holds no pin.
                0,
            )
            for case_id, case_document, report_document in identified
        ]
        return ReviewLibrarySnapshot(
            rows=tuple(projected),
            total=total,
            attention_total=attention_total,
            not_matched_total=sum(
                case is None and self._match_reason(report) is not None
                for case, report in everything[:100_000]
            ),
            match_reasons=tuple(
                None
                if case_document is not None
                else self._match_reason(MetadataReport.from_json(report_document))
                for _case_id, case_document, report_document in identified
            ),
            # The double holds no terminal row of its own.
            preparation_failed_total=0,
            flagged_total=sum(
                _flagged(report) for _case, report in everything[:100_000]
            ),
            new_total=0,
            listing=ListingPositions(0, 0, 0),
        )

    def list_current_attention_documents(
        self,
        search: str | None,
        limit: int,
        offset: int,
        library_labels: LibraryLabels = (),
    ) -> tuple[_AttentionRow, ...]:
        rows = [
            (case, report, proposal)
            for case, report in self._searched(search, library_labels)
            for proposal in case.proposals
            if self._field_attention(case, proposal)
            or proposal["destination"] in self.policy_attention_destinations
        ]
        projected: list[_AttentionRow] = [
            (
                case.to_json(),
                report.to_json(),
                cast(str, proposal["destination"]),
                sum(self._field_attention(case, other) for other in case.proposals),
                self.attention_dispositions.get(cast(str, proposal["destination"])),
                self.attention_causes.get(cast(str, proposal["destination"])),
                proposal["destination"] in self.policy_attention_destinations,
                False,
                None,
            )
            for case, report, proposal in rows[offset : offset + limit]
        ]
        return tuple(projected)

    def count_current_attention_fields(
        self,
        search: str | None,
        library_labels: LibraryLabels = (),
    ) -> int:
        return sum(
            1
            for case, _ in self._searched(search, library_labels)
            for proposal in case.proposals
            if self._field_attention(case, proposal)
        )

    def read_review_attention(
        self,
        search: str | None,
        limit: int,
        offset: int,
        library_labels: LibraryLabels = (),
    ) -> ReviewAttentionSnapshot:
        return ReviewAttentionSnapshot(
            rows=self.list_current_attention_documents(
                search, limit, offset, library_labels
            ),
            total=self.count_current_attention_fields(search, library_labels),
        )

    def read_review_library_progress(
        self, library_labels: LibraryLabels = (), now: int = 0
    ) -> ReviewLibraryProgress:
        self.progress_read_clocks.append(now)
        # The Library and Attention answers above, grouped as the adapter
        # groups them; the double holds no terminal row of its own.
        works: dict[tuple[str, str], list[int]] = {}
        fields: dict[tuple[str, str, str], int] = {}
        for case, report in self._current_review_cases(None, None, library_labels):
            key = (report.target.connection, report.target.library)
            counts = works.setdefault(key, [0, 0, 0, 0, 0])
            counts[0] += 1
            counts[1] += case is not None and self._attention(case)
            counts[2] += case is None and self._match_reason(report) is not None
            counts[4] += _flagged(report)
            if case is None:
                continue
            for proposal in case.proposals:
                if self._field_attention(case, proposal):
                    field = (*key, cast(str, proposal["destination"]))
                    fields[field] = fields.get(field, 0) + 1
        return ReviewLibraryProgress(
            tuple(
                (connection, library, total, attention, not_matched, failed, flagged, 0)
                for (connection, library), (
                    total,
                    attention,
                    not_matched,
                    failed,
                    flagged,
                ) in sorted(works.items())
            ),
            tuple((*field, count) for field, count in sorted(fields.items())),
        )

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
        # The served double holds no cover groups; the Covers view's own
        # suite reads them from real reports (tests/unit/test_review_covers.py).
        del view, limit, after, review_case_id, before, search, show
        return CoverPageSnapshot((), {"decide": 0, "kept": 0, "switched": 0, "all": 0})

    def read_cover_calibration(self) -> tuple[CalibrationRow, ...]:
        # As read_review_covers: no cover groups, so nothing to pick.
        return ()

    def read_switch_cover_previews(self, plan_id: str) -> frozenset[str]:
        del plan_id
        return frozenset()

    def read_earlier_cover_choice_preview(self, review_case_id: str) -> str | None:
        # No record of owner answers here, so no cover is asked again.
        del review_case_id
        return None

    def read_history_cover_choice(
        self, review_case_id: str, consideration_id: str, decision_id: str
    ) -> tuple[str, str, str] | None:
        # No cover comparisons here, so History names no cover picture.
        del review_case_id, consideration_id, decision_id
        return None

    def read_duplicate_candidates(
        self, also: frozenset[tuple[str, str, str]] = frozenset()
    ) -> DuplicateCandidates:
        # The copies a test sets; a fresh double holds none (#1342).
        del also
        return self.duplicate_candidates

    def read_file_health(
        self,
        libraries: tuple[tuple[str, str, str], ...] | None,
        kind: str | None,
        limit: int,
        offset: int,
        search: str | None = None,
        library: str | None = None,
    ) -> FileHealthPage:
        # The page a test sets; a fresh double holds none (#1343).
        self.file_health_reads.append((libraries, kind, limit, offset, search, library))
        return self.file_health

    def read_name_variant_counts(self) -> tuple[NameVariantCount, ...]:
        # The counts a test sets; a fresh double holds none (#1522).
        return self.name_variant_counts

    def read_name_groups(
        self, connection: str, library: str, role: NameRole, limit: int, offset: int
    ) -> NameGroupsPage:
        self.name_reads.append(("groups", connection, library, role, limit, offset))
        return self.name_groups

    def read_name_works(
        self,
        connection: str,
        library: str,
        role: NameRole,
        form_digest: str,
        limit: int,
        offset: int,
    ) -> NameWorksPage:
        self.name_reads.append(
            ("works", connection, library, role, form_digest, limit, offset)
        )
        return self.name_works

    # No library holds a genre value and no owner has changed a list (#1347).
    def read_genre_list(self, library: str) -> tuple[int, EffectiveGenreList]:
        return 0, starter_effective_list()

    def read_genre_name_uses(self, library: str) -> tuple[GenreNameUse, ...]:
        return ()

    def read_genre_works(
        self, library: str, name_token: str, limit: int, offset: int = 0
    ) -> tuple[int, tuple[GenreWork, ...]]:
        return 0, ()

    def record_genre_list_change(
        self,
        request: GenreListChangeRequest,
        idempotency_digest: str,
        created_at: int,
    ) -> GenreListChangeOutcome:
        return GenreListChangeOutcome(request.revision + 1, False, 0)

    # With no genre value held, no work is offered to a genre answer press
    # and none has been pressed (#1347 PR C).
    def read_genre_answer_listing(
        self,
        library: str,
        token: str,
        name_key: str,
        genres: tuple[str, ...] | None,
        limit: int,
    ) -> tuple[int, tuple[tuple[str, str, str | None], ...]]:
        return 0, ()

    def read_genre_held_forms(self, library: str, token: str) -> tuple[str, ...]:
        return ()

    def genre_answer_application(
        self,
        *,
        idempotency_digest: str | None = None,
        application_id: str | None = None,
    ) -> GenreAnswerApplicationRow | None:
        return None

    def latest_genre_answer_application(
        self, library: str, name_key: str, genres: tuple[str, ...] | None
    ) -> GenreAnswerApplicationRow | None:
        return None

    def begin_genre_answer_application(
        self, application: GenreAnswerApplicationRow
    ) -> None:
        raise AssertionError("no work is offered to a genre answer press here")

    def record_genre_answer_skip(
        self,
        application_id: str,
        work: tuple[str, str],
        position: int,
        review_case_id: str | None,
        outcome: str,
        recorded_at: int,
    ) -> None:
        raise AssertionError("no work is offered to a genre answer press here")

    def genre_answer_work_states(
        self, application_id: str
    ) -> tuple[GenreAnswerWorkState, ...]:
        return ()

    def genre_answer_work_outcome(
        self, application_id: str, work: tuple[str, str]
    ) -> tuple[str, str | None] | None:
        return None

    def genre_answer_hold(self, connection: str, library: str, item: str) -> None:
        return None

    def current_work_review_case(
        self, connection: str, library: str, item: str
    ) -> str | None:
        return None

    def review_case_genre_list_current(self, review_case_id: str) -> bool:
        return True

    def genres_ignored(self, library: str) -> bool:
        return False

    def field_effect_paused(self) -> bool:
        return False


class FakePreparation:
    recovery_required = False
    recovery_incidents = ()
    libraries = (("primary", "fiction", "lib-1"),)

    def __init__(self) -> None:
        self.is_paused = False
        self.status_calls = 0
        self.requests: list[tuple[str, str, PreparationTrigger | None]] = []

    def attach_updates(self, announce: object) -> None:
        return None

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def progress(self, connection: str, library: str):
        if (connection, library) != ("primary", "fiction"):
            return None
        return PipelineProgress(
            "review_scan_" + "a" * 64,
            connection,
            library,
            "processing",
            2,
            5,
            1,
            0,
            0,
            0,
            False,
            0,
            (
                ("queued", 1),
                ("extracting", 1),
                ("providers", 1),
                ("proposals", 0),
                ("admission", 0),
                ("projection", 0),
                ("ready", 1),
                ("recorded", 0),
                ("not_matched", 0),
                ("failed", 1),
            ),
        )

    def request(
        self,
        connection: str,
        library: str,
        *,
        trigger: PreparationTrigger | None = None,
    ):
        self.requests.append((connection, library, trigger))
        return self.progress(connection, library)

    def status(self):
        self.status_calls += 1
        return ((self.progress("primary", "fiction"),), self.is_paused)

    def connection_conditions(self):
        return ()

    def next_scan_at(self, connection: str, library: str, progress) -> int | None:
        return None

    def check_connection(self, connection: str) -> bool:
        return connection == "primary"

    def paused(self) -> bool:
        return self.is_paused

    def set_paused(self, paused: bool) -> None:
        self.is_paused = paused

    def retry(self, connection: str, library: str):
        return self.progress(connection, library)


# A ledger the installed surface can actually be looked at.
#
# The row this harness used to serve was one hand-written display literal with
# no work title, no field, and no values, so every Activity proof that drove a
# browser -- including the glyph-width guard -- was measuring an eight-character
# change column and a fabricated evidence label. It could not have shown the row
# #636 exists to produce, and it could not have failed if that row were wrong.
#
# So the events below are not display text. They are the durable records each
# source kind actually carries, run through the same `readable_activity_event`
# the application layer calls, against a report the decision records name by
# fingerprint. Break the projection and this ledger changes; the fixture cannot
# quietly disagree with the product because it does not restate any of its
# words. The values are chosen to be the widest realistic ones a real library
# produces -- a long title, a series with an index, unicode contributors, an
# unbounded description -- so a layout measured here is measured against
# something that can overflow.
_LEDGER_DESCRIPTION = (
    "A quiet, unhurried account of the salt marshes east of the station, "
    "collected over eleven winters and set down without much hurry, which is "
    "the sort of description a real catalogue supplies and a row column has "
    "to survive without growing to meet it."
)


def _ledger_report() -> MetadataReport:
    """One report the decision records below are pinned to by fingerprint."""
    values: dict[TargetDestination, object] = {
        TargetDestination.TITLE: "Paper Moons: Larkspur",
        TargetDestination.AUTHORS: ("Ursula K. Le Guin", "雨の地図"),
        TargetDestination.SERIES: (TargetSeries("Earthsea Cycle", "1"),),
        TargetDestination.DESCRIPTION: _LEDGER_DESCRIPTION,
    }
    fields = tuple(
        TargetField(destination, TargetFieldState.VALUE, values[destination])  # type: ignore[arg-type]
        if destination in values
        else TargetField(destination, TargetFieldState.MISSING)
        for destination in TargetDestination
    )
    return MetadataReport.create(
        target=TargetFacts("primary", "fiction", "book-1", fields),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(),
        local_reasons=("no_opening_claims",),
        providers=(),
    )


def _seeded_projection() -> ContinuousGuardedApplication:
    """One real, seeded Activity projection shared by every fake application.

    The ledger this serves is written through the real guarded application and
    read through the real activity query, so the installed surface shows rows
    an owner could actually have produced. Before this, the page was served a
    single hand-written literal, which meant every width measurement, filter
    chip, search box, date range and page control on it had only ever been
    exercised against text no event produces (#636).

    Seeding takes about half a second, and several on a loaded runner. It is
    built once per process because the ledger is immutable once written and
    every caller wants the identical one. A served page must not wait for it:
    the browser servers build it before they open (#2215).
    """
    global _SEEDED_PROJECTION
    if _SEEDED_PROJECTION is None:
        root = Path(tempfile.mkdtemp(prefix="ml-activity-seed-"))
        atexit.register(shutil.rmtree, root, True)
        seeded = seed_activity(root)
        _SEEDED_PROJECTION = ContinuousGuardedApplication(
            seeded.repository,
            {},
            {},
            PersistedFieldEffectAuthority(seeded.repository),
            (("primary", "books"),),
            seeded.reader_now,
            lambda *_: None,
            activity_only=True,
        )
    return _SEEDED_PROJECTION


_SEEDED_PROJECTION: ContinuousGuardedApplication | None = None


class FakeActivityApplication(ContinuousGuardedApplication):
    # The base `__init__` never runs here, so the real consent read has no
    # state to read. A review surface asks this to choose between "nothing is
    # written yet" and "each decision began applying"; the double answers for
    # the whole fake so a test can put the surface on either branch.
    writes_consented = False

    def __init__(self) -> None:
        self.enabled_libraries: set[str] = set()
        self.paused = False

    def classify_request(self, work_class):
        # Composed as the export reader too, which has no admission here.
        del work_class
        return nullcontext()

    def destinations_consented(
        self, connection: str, library: str, destinations: tuple[str, ...]
    ) -> bool:
        del connection, library, destinations
        return self.writes_consented

    def attach_serialization(self, serialize) -> None:
        self.serialize = serialize

    def attach_timing(self, timing) -> None:
        return None

    def start(self):
        return (0, 0, 0)

    # Every production call site invokes `begin_drain()` with no argument, so
    # this fake deliberately narrows the base signature.
    def begin_drain(self) -> None:  # type: ignore[override]  # reason: the fake narrows the base signature; every production call site invokes it with no argument
        return None

    def close_admission(self) -> None:
        return None

    def wait_for_drain(self, deadline=None) -> None:
        return None

    def activity(self, **query):
        # Only the ledger halves are answered by the real projection. Consent,
        # capabilities and the waiting counts stay with the double because
        # they are what #639's proofs drive, and moving them would put that
        # unit's coverage at risk to improve this one's.
        projected = _seeded_projection().activity(**query)
        return {
            "backup_ready": None,
            "configured_libraries": [
                {
                    "connection": "primary",
                    "library": "fiction",
                    "prepared": {
                        "automatic": 1,
                        "human": 1,
                        "total": 2,
                        "stale_manifest": 0,
                    },
                },
                {
                    "connection": "primary",
                    "library": "history",
                    "prepared": {
                        "automatic": 1,
                        "human": 0,
                        "total": 1,
                        "stale_manifest": 0,
                    },
                },
            ],
            "consented_libraries": [
                {"connection": "primary", "library": library}
                for library in sorted(self.enabled_libraries)
            ],
            "capabilities": [
                {
                    "connection": "primary",
                    "library": "fiction",
                    "state": "allowed",
                    "destinations": [
                        {
                            "destination": "title",
                            "state": "allowed",
                            "consented": "fiction" in self.enabled_libraries,
                            "prepared": 2,
                        }
                    ],
                },
                {
                    "connection": "primary",
                    "library": "history",
                    "state": "allowed",
                    "destinations": [
                        {
                            "destination": "title",
                            "state": "allowed",
                            "consented": "history" in self.enabled_libraries,
                            "prepared": 1,
                        }
                    ],
                },
            ],
            "counts": {},
            "enabled_libraries": [
                {"connection": "primary", "library": library}
                for library in sorted(self.enabled_libraries)
            ],
            "events": projected["events"],
            "example": None,
            "lapsed_consents": [],
            "last_failure": None,
            "writes_failing": False,
            "paused": self.paused,
            "ledger": projected["ledger"],
            "current_waiting": None,
            "owner_action_required": projected["owner_action_required"],
            "prepared": {
                "automatic": 1,
                "human": 1,
                "total": 2,
                "stale_manifest": 0,
            },
            "schema_version": CONTINUOUS_FIELD_ACTIVITY_SCHEMA,
            "suspensions": [],
            "waiting": {
                "applying": 0,
                "awaiting_permission": 0 if self.enabled_libraries else 3,
                "awaiting_preparation": 0,
                "held_for_recovery": 0,
                "retrying": 0,
                "scheduled": 3 if self.enabled_libraries else 0,
            },
        }

    def activity_permission_readiness(self):
        history = self.activity()
        return {
            **{
                key: history[key]
                for key in ("configured_libraries", "capabilities", "prepared")
            },
            "backup_ready": True,
            "plan": {
                "total": 2,
                "groups": [
                    {
                        "library": "fiction",
                        "destination": "title",
                        "kind": "human",
                        "count": 1,
                        "rows": [
                            {
                                "work": "Book One",
                                "authors": "An Author",
                                "current": "Before",
                                "new": "After",
                                "reason": "You chose this value",
                                "sources": ["Hardcover"],
                            }
                        ],
                    },
                    {
                        "library": "fiction",
                        "destination": "title",
                        "kind": "automatic",
                        "count": 1,
                        "rows": [],
                    },
                ],
            },
        }

    # A test replaces this to drive the write plan route's stream (#1336).
    plan_file: Callable[..., None] | None = None

    def activity_write_plan_file(self, format, closing, library_labels):
        def produce(emit, cancelled) -> None:
            if self.plan_file is not None:
                self.plan_file(format, emit, cancelled)
                return
            encoder = PlanFileEncoder(format, library_labels)
            emit(encoder.head)
            emit(
                encoder.row(
                    PlanRow(
                        library="fiction",
                        work="Book One",
                        authors="An Author",
                        destination="title",
                        kind="human",
                        current="=Before",
                        new="After",
                        reason="You chose this value",
                        sources=("Hardcover",),
                    )
                )
                or b""
            )
            emit(encoder.tail(total=1, unreadable=0, changed=0, made_at=1))

        return ProducedStream(produce, closing)

    def activity_consent(self):
        history = self.activity()
        return {
            key: history[key]
            for key in (
                "backup_ready",
                "capabilities",
                "configured_libraries",
                "lapsed_consents",
                "paused",
                "waiting",
            )
        }

    def activity_transitions(
        self, event_id: str, after_sequence: int | None = None
    ) -> dict[str, object]:
        return _seeded_projection().activity_transitions(event_id, after_sequence)

    def enable(self, grants):
        self.enabled_libraries.update(library for library, _ in grants)
        return self.activity()

    def revoke(self, connection, library):
        self.enabled_libraries.discard(library)
        return self.activity()

    def set_paused(self, paused):
        self.paused = paused

    def return_to_automatic(self, review_case_id, destination):
        return None


RepositoryT = TypeVar("RepositoryT", bound=FakeReviewRepository)


class MemoryOwnerVerifierStore:
    """The stored owner verifier behind a store-mode transport application."""

    def __init__(self, value: str) -> None:
        self.value = value
        self.replace_failure = False

    def replace_owner_verifier(self, expected: str, replacement: str) -> bool:
        if self.replace_failure:
            raise RuntimeError("synthetic verifier write failure")
        if expected != self.value:
            return False
        self.value = replacement
        return True


@dataclass
class ReviewWebContext(Generic[RepositoryT]):
    """One authenticated transport-test application over the fake repository.

    The shared builder both review-web cohorts use, rather than the
    `TestCase` base they inherited: a support-tier helper keeps them
    independent of each other, which
    `docs/development/testing-strategy.md` requires. `now` and `client`
    stay rebindable because the transport cohort advances the clock and
    substitutes applications mid-test, and the clock reads `now` back
    through the instance so a test that advances it is seen.
    """

    temporary: tempfile.TemporaryDirectory[str]
    hash_path: Path
    case: ReviewCase
    repository: RepositoryT
    now: int
    client: TestClient
    origin: dict[str, str]
    cleanup: ExitStack
    # Present only in store mode, where Settings can change the password.
    verifier_store: MemoryOwnerVerifierStore | None = None

    def login(self) -> dict[str, object]:
        response = self.client.post(
            "/api/v1/session/login",
            headers=self.origin,
            json={"password": "correct horse"},
        )
        assert response.status_code == 200, response.text
        self.client.headers["x-ml-build-identity"] = TEST_REACT_BUILD_IDENTITY
        return response.json()

    def close(self) -> None:
        # The stack exits any client a test entered before the field is
        # replaced, so a substituted application still shuts down.
        self.cleanup.close()
        self.client.close()
        self.temporary.cleanup()


def review_web_context(
    repository_factory: Callable[[ReviewCase, MetadataReport], RepositoryT],
    *,
    mode: str = "direct",
    store_mode: bool = False,
    review_preparation: FakePreparation | None = None,
    restore_point_lapse: bool = False,
) -> Iterator[ReviewWebContext[RepositoryT]]:
    """Yield one signed-out transport application over `repository_factory`.

    ``store_mode`` serves the owner verifier from an in-memory store, as a
    store deployment does, instead of from the hash file;
    ``review_preparation`` is the preparation lane, none by default;
    ``restore_point_lapse`` composes the served generation's lapse (#2187).
    """

    temporary = tempfile.TemporaryDirectory()
    hash_path = Path(temporary.name) / "owner.hash"
    hash_path.write_text(owner_verifier("correct horse"), encoding="utf-8")
    os.chmod(hash_path, 0o600)
    report = _report()
    case = ReviewCase.create(evaluate_report(report), report)
    repository = repository_factory(case, report)
    origin = "http://review.test" if mode == "http" else "https://review.test"
    configuration = ReviewWebConfiguration(
        tls_certificate_file="/synthetic/review.crt" if mode == "direct" else None,
        tls_private_key_file="/synthetic/review.key" if mode == "direct" else None,
        trusted_proxy_ips=("127.0.0.1",) if mode == "proxy" else (),
        canonical_origin=origin,
        owner_password_hash_file=str(hash_path),
        session_lifetime_seconds=600,
    )
    verifier_store = owner_password = None
    if store_mode:
        verifier_store = MemoryOwnerVerifierStore(hash_path.read_text("utf-8"))
        owner_password = StoreOwnerPassword(verifier_store)
        owner_password.seed(verifier_store.value)
    # The clock reads `context.now` when it is called, not when it is built,
    # so a test that advances the field is seen by the running application.
    context: ReviewWebContext[RepositoryT]
    client = TestClient(
        create_transport_test_app(
            repository,
            configuration,
            clock=lambda: context.now,
            owner_password=owner_password,
            review_preparation=cast(Any, review_preparation),
            restore_point_lapse=restore_point_lapse,
        ),
        base_url="http://review.test" if mode == "proxy" else origin,
        client=("127.0.0.1", 12345),
        headers={"x-forwarded-host": "review.test", "x-forwarded-proto": "https"}
        if mode == "proxy"
        else {},
    )
    context = ReviewWebContext(
        temporary=temporary,
        hash_path=hash_path,
        case=case,
        repository=repository,
        now=1_000,
        client=client,
        origin={"Origin": origin},
        cleanup=ExitStack(),
        verifier_store=verifier_store,
    )
    yield context
    context.close()


class _IdlePreparation(FakePreparation):
    """A preparation lane that reads one configured library and runs
    nothing, and drains and stops as an application lifespan asks."""

    def __init__(self, connection: str, library: str) -> None:
        super().__init__()
        self.libraries = ((connection, library, "lib-1"),)

    def progress(self, connection: str, library: str):
        return None

    def status(self):
        self.status_calls += 1
        return ((None,), self.is_paused)

    def begin_drain(self) -> None:
        return None

    def resume_admission(self) -> None:
        return None

    def stop(self, deadline: float | None = None) -> None:
        del deadline


def idle_preparation(connection: str, library: str) -> Any:
    """What the server tells the upgrade notice is configured, while idle:
    a stand-in for the preparation supervisor."""
    return _IdlePreparation(connection, library)
