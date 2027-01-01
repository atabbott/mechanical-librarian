"""Review web read models: preparation and activity controls, policy
and shadow surfaces, cover omission, evidence and choice
projections, and the Library and Attention lenses.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any, cast, get_args
from unittest.mock import Mock, patch

import anyio
import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter, ValidationError

from mechanical_librarian.adapters.evidence_extractors.audio_local import (
    AudioPathContext,
    AudioSidecar,
    interpret,
)
from mechanical_librarian.adapters.evidence_extractors.isolated_kindle import (
    kindle_claims,
)
from mechanical_librarian.application import write_plan
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    ReviewWebConfiguration,
)
from mechanical_librarian.application.continuous_field_effects import (
    CONTINUOUS_FIELD_ACTIVITY_SCHEMA,
)
from mechanical_librarian.application.cover_consideration import (
    SCHEMA_VERSION as COVER_CONSIDERATION_SCHEMA,
)
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationError,
)
from mechanical_librarian.application.cover_policy import (
    POLICY_SCHEMA_VERSION as COVER_POLICY_SCHEMA,
)
from mechanical_librarian.application.field_effects import GuardedApplicationError
from mechanical_librarian.application.metadata_policy import (
    PREVIEW_OUTCOME_SAMPLE_SCHEMA,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.review_application import (
    REVIEW_PREPARATION_SCHEMA,
    ReviewApplication,
)
from mechanical_librarian.application.review_pipeline import (
    ReviewPipelineError,
)
from mechanical_librarian.application.review_web import (
    REVIEW_CASE_DETAIL_SCHEMA,
    REVIEW_CASE_EVIDENCE_SCHEMA,
    REVIEW_CASE_HISTORY_SCHEMA,
    REVIEW_REPORT_DETAIL_SCHEMA,
    BrowseReviewLibrary,
    InspectCurrentReviewCase,
    ReviewAttentionSnapshot,
    ReviewWebError,
    _attention_item,
    _case_and_report,
    _choice_contexts,
    _choice_limitations,
    _choice_observation,
    _choice_passage,
    _choice_rationale,
    _choice_source_label,
    _current_value_present,
    _decode_cursor,
    _encode_cursor,
    _evidence_by_reference,
    _field_inventory_role,
    _library_item,
    _provider_comparison_notices,
)
from mechanical_librarian.domain import audiobook_decision_qualification
from mechanical_librarian.domain.activity_records import readable_activity_event
from mechanical_librarian.domain.audio_health import (
    AUDIO_HEALTH_BOUNDS,
    AWAITING_OWNER_QUALIFICATION,
    MAX_HEALTH_OBSERVATIONS,
    AudioHealthKind,
    derive_audio_health,
)
from mechanical_librarian.domain.audio_inspection import (
    SIDECAR_FIELDS,
    AudioChapter,
    AudioEvidenceSurface,
    AudioInspectionField,
    AudioInspectionLimits,
    AudioSidecarRefusal,
    AudioTrackDigest,
)
from mechanical_librarian.domain.audiobook_decision_qualification import (
    F46_ASIN_IDENTITY,
)
from mechanical_librarian.domain.automatic_decision import (
    F19A_QUALIFICATION_MANIFEST_SHA256,
    AutomaticDecision,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
    cover_source_id,
)
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.identifiers import Fingerprint, SchemaVersion
from mechanical_librarian.domain.kindle_inspection import (
    KindleEncryption,
    KindleGeneration,
    KindleHeaderFacts,
    KindleHeaderSection,
    KindleHeaderValue,
    KindleRecord,
)
from mechanical_librarian.domain.metadata_report import (
    AudioFacts,
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderClaim,
    ProviderObservation,
    ProviderStatus,
    ReportValueError,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    default_target_fields,
)
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    provider_label,
    provider_source_labels,
)
from mechanical_librarian.domain.preparation_presentation import PreparationTrigger
from mechanical_librarian.domain.proposal_set import ProposalSet, evaluate_report
from mechanical_librarian.domain.review_browse import ReviewBrowseValueError
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.review_field_classification import ReviewFieldState
from mechanical_librarian.interfaces.web.app import (
    METADATA_POLICY_ACTIVATION_SCHEMA,
    METADATA_POLICY_NOTEBOOK_SCHEMA,
    METADATA_POLICY_TRANSITION_SCHEMA,
    AbortedResponseBody,
    _CaseDetailResponse,
    _ChoiceEvidence,
    _CoverOmission,
    _marking_aborted,
    _MediaHealthObservation,
    _ReportDetailResponse,
    _ReviewField,
    _SidecarsSetAside,
    _unless_aborted,
)
from tests.support.audiobook_reports import (
    admitted_audiobook_report,
    asserted_asin_report,
    numbered_audiobook_report,
    one_chapter_audiobook_report,
    per_file_audiobook_report,
    set_aside_sidecars,
)
from tests.support.cover_packet_cases import (
    _report as _cover_report,
)
from tests.support.cover_producers import _preview as _cover_preview
from tests.support.cover_producers import _source as _cover_source
from tests.support.proposal_evidence import (
    _claim as _proposal_claim,
)
from tests.support.proposal_evidence import (
    _provider as _proposal_provider,
)
from tests.support.proposal_evidence import (
    _report as _proposal_report,
)
from tests.support.proposal_evidence import (
    bibliographic_report as _bibliographic_report,
)
from tests.support.proposal_evidence import (
    bibliographic_source as _bibliographic_source,
)
from tests.support.review_cases import _report
from tests.support.review_web_doubles import (
    FakeActivityApplication,
    FakePreparation,
    FakeReviewRepository,
    ReviewWebContext,
    review_web_context,
)
from tests.unit.review_app_fixture import (
    TEST_REACT_BUILD_IDENTITY,
    create_transport_test_app,
)


class _CloseRecordingRepository(FakeReviewRepository):
    """The fake repository with the transport-owned close recorded, not run.

    The shared fake's `close` releases nothing and records nothing, and the
    two shutdown proofs below need one that records the call. Overriding it
    here keeps the seam a real member of a local double rather than an
    assignment onto a bound name, so a rename reaches this file instead of
    passing silently.
    """

    def __init__(self, case: ReviewCase, report) -> None:
        super().__init__(case, report)
        self.closes: list[bool] = []

    def close(self) -> None:
        self.closes.append(True)


@pytest.fixture
def web() -> Iterator[ReviewWebContext[_CloseRecordingRepository]]:
    yield from review_web_context(_CloseRecordingRepository)


def test_cover_omission_response_models_every_valid_shape() -> None:
    duplicate = _CoverOmission.model_validate(
        {
            "preview_sha256": "a" * 64,
            "reason": "duplicate_preview",
            "reference": "cover_ref_" + "b" * 64,
            "retained_reference": "cover_ref_" + "c" * 64,
        }
    )
    bounded = _CoverOmission.model_validate(
        {
            "preview_bytes": 1_048_577,
            "reason": "preview_byte_limit",
            "reference": "cover_ref_" + "d" * 64,
        }
    )
    unavailable = _CoverOmission.model_validate(
        {
            "reason": "source_unavailable",
            "reference": "cover_ref_" + "e" * 64,
        }
    )

    assert duplicate.preview_sha256 == "a" * 64
    assert duplicate.retained_reference == "cover_ref_" + "c" * 64
    assert bounded.preview_bytes == 1_048_577
    assert unavailable.preview_bytes is None


def test_cover_transport_retry_and_owner_outcome_are_protected_end_to_end(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    payloads = (_cover_preview(1), _cover_preview(2))
    sources = (
        _cover_source(1, payloads[0], incumbent=True),
        _cover_source(2, payloads[1], embedded=True),
    )
    base = _cover_report(sources)
    incumbent_artifact = sources[0].artifact
    assert incumbent_artifact is not None
    report = MetadataReport.create(
        target=TargetFacts(
            base.target.connection,
            base.target.library,
            base.target.item,
            tuple(
                TargetField(
                    field.destination,
                    TargetFieldState.VALUE,
                    incumbent_artifact.artifact_id,
                )
                if field.destination is TargetDestination.COVER
                else field
                for field in base.target.fields
            ),
        ),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        cover_sources=base.cover_sources,
    )
    case = ReviewCase.create(evaluate_report(report), report)
    repository = FakeReviewRepository(case, report)
    candidate_reference = "cover_ref_" + "a" * 64
    consideration_id = "cover_consideration_" + "b" * 64
    view = {
        "candidates": [
            {
                "artifact_id": "cover_" + "c" * 64,
                "candidate_kind": "candidate",
                "deterministic_citations": [candidate_reference],
                "deterministic_rank": None,
                "deterministic_rank_key": [
                    1,
                    0,
                    -960000,
                    -800,
                    -1200,
                    0,
                    candidate_reference,
                ],
                "height": 1200,
                "identity": {
                    "candidate_reference": candidate_reference,
                    "evidence_references": [],
                    "outcome": "verified_work_match",
                    "preview_reference": "cover_preview_" + "d" * 64,
                    "reasons": [],
                },
                "incumbent": True,
                "match_reason": None,
                "match_state": "same_book",
                "observation": None,
                "original_sha256": "e" * 64,
                "ordinal": 0,
                "preview_sha256": "f" * 64,
                "reference": candidate_reference,
                "selectable": False,
                "manual_eligible": False,
                "source_kinds": ["abs"],
                "state": "available",
                "transport_sha256": "1" * 64,
                "width": 800,
            }
        ],
        "consideration_id": consideration_id,
        "choice_contexts": [
            {
                "alternative_id": None,
                "evidence": [
                    {
                        "language": None,
                        "observation": "Your current cover.",
                        "role": "local_presence",
                        "source": "Audiobookshelf record",
                    }
                ],
                "limitations": [],
                "rationale": "Keep the retained local cover.",
                "recommendation": "no_recommendation",
                "recommendation_reason": "",
                "selection": "current",
            }
        ],
        "current": True,
        "incumbent": {"reference": candidate_reference, "state": "available"},
        "omissions": [],
        "policy": None,
        "policy_preferences": {
            "avoid_promotional_text": False,
            "avoid_tie_in_branding": False,
            "current_protection": "protected",
            "prefer_edition": False,
            "prefer_minimal_composition": False,
            "schema_version": COVER_POLICY_SCHEMA,
        },
        "policy_reference": "cover_policy_" + "2" * 64,
        "provider_fetching": False,
        "ready": False,
        "reviewer_access_revision": None,
        "reviewer_engine": None,
        "reviewer_model": None,
        "reviewer_status": "unavailable",
        "reviewer_unavailable_reason": None,
        "schema_version": COVER_CONSIDERATION_SCHEMA,
        "supersedes_id": None,
        "target_fingerprint": case.target_fingerprint,
    }
    covers = Mock()
    covers.project.return_value = view
    covers.project_for_review.return_value = (view, "current")
    covers.ensure.return_value = view
    covers.image.return_value = (b"\x89PNG\r\n\x1a\nsynthetic", False)
    configuration = ReviewWebConfiguration(
        tls_certificate_file="/synthetic/review.crt",
        tls_private_key_file="/synthetic/review.key",
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
        session_lifetime_seconds=600,
    )
    web.client.close()
    app = create_transport_test_app(
        repository,
        configuration,
        clock=lambda: web.now,
        cover_considerations=covers,
    )
    web.client = TestClient(app, base_url="https://review.test")
    image_path = (
        f"/api/v1/review-cases/{case.review_case_id}"
        f"/cover-considerations/{consideration_id}/images/{candidate_reference}"
    )
    signed_out = web.client.get(image_path)
    assert 401 == signed_out.status_code
    assert "no-store, private" == signed_out.headers["cache-control"]
    covers.image.assert_not_called()
    login = web.login()
    image = web.client.get(image_path)
    assert 200 == image.status_code
    assert "image/png" == image.headers["content-type"]
    # The URL fixes these bytes, so the browser may keep them privately.
    assert "private, max-age=31536000, immutable" == image.headers["cache-control"]
    assert "nosniff" == image.headers["x-content-type-options"]
    covers.image.side_effect = CoverConsiderationError("stale")
    stale = web.client.get(image_path)
    assert 409 == stale.status_code
    assert "no-store, private" == stale.headers["cache-control"]
    covers.image.side_effect = None
    retry_path = (
        f"/api/v1/review-cases/{case.review_case_id}/cover-considerations/retry"
    )
    assert web.client.post(retry_path, headers=web.origin).status_code == 422
    denied = web.client.post(
        retry_path,
        headers={
            "Origin": "https://hostile.test",
            "X-CSRF-Token": str(login["csrf_token"]),
        },
    )
    assert 403 == denied.status_code
    retried = web.client.post(
        retry_path,
        headers={
            **web.origin,
            "X-CSRF-Token": str(login["csrf_token"]),
        },
    )
    assert 200 == retried.status_code, retried.text
    # A retry whose projection fails after the record committed answers a bare
    # 500 that is not a refusal; the browser reads it as uncertain (#1572).
    covers.ensure.reset_mock()
    covers.ensure.side_effect = ValueError("synthetic projection failure")
    with TestClient(
        app,
        base_url="https://review.test",
        cookies=web.client.cookies,
        headers=web.client.headers,
        raise_server_exceptions=False,
    ) as unraised:
        projection_failure = unraised.post(
            retry_path,
            headers={**web.origin, "X-CSRF-Token": str(login["csrf_token"])},
        )
    assert 500 == projection_failure.status_code, projection_failure.text
    assert not projection_failure.headers["content-type"].startswith("application/json")
    covers.ensure.assert_called_once()
    covers.ensure.side_effect = CoverConsiderationError("stale")
    refused = web.client.post(
        retry_path,
        headers={**web.origin, "X-CSRF-Token": str(login["csrf_token"])},
    )
    assert 409 == refused.status_code
    assert "stale" == refused.json()["error"]["code"]
    covers.ensure.side_effect = None
    detail = web.client.get(f"/api/v1/review-cases/{case.review_case_id}").json()
    cover = next(field for field in detail["fields"] if field["destination"] == "cover")
    with patch.object(
        repository, "record_human_decision", wraps=repository.record_human_decision
    ) as record:
        decision = web.client.post(
            f"/api/v1/review-cases/{case.review_case_id}/decisions",
            headers={
                **web.origin,
                "X-CSRF-Token": str(login["csrf_token"]),
                "Idempotency-Key": "protected-cover-outcome-0001",
            },
            json={
                "consideration_id": consideration_id,
                "cover_confirmation": {
                    "expected_selection_id": None,
                    "confirm_unverified_match": False,
                },
                "destination": "cover",
                "outcome": "keep_current",
                "proposal_id": cover["proposal_id"],
                "selected_value": None,
                "target_fingerprint": cover["target_fingerprint"],
                "offered_alternatives_digest": cover["offer_digest"],
            },
        )
    assert 200 == decision.status_code, decision.text
    covers.validate_decision.assert_not_called()
    assert record.call_args.kwargs == {
        "cover_consideration_id": consideration_id,
        "cover_confirmation": {
            "expected_selection_id": None,
            "confirm_unverified_match": False,
        },
        # An owner's own answer applies no remembered genre answer (#1347).
        "applied": None,
        # The request named no decision of the owner's for the cover (#3017).
        "pinned_over": (None,),
    }
    assert (
        json.loads(repository.decisions["cover"])["decision_id"]
        == decision.json()["decision_id"]
    )
    logout = web.client.post(
        "/api/v1/session/logout",
        headers={**web.origin, "X-CSRF-Token": str(login["csrf_token"])},
    )
    assert 204 == logout.status_code, logout.text
    reads = covers.image.call_count
    revoked = web.client.get(image_path)
    assert 401 == revoked.status_code
    assert "no-store, private" == revoked.headers["cache-control"]
    assert reads == covers.image.call_count


def test_a_full_packet_with_a_larger_copy_and_a_put_back_reaches_the_browser(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    # Codex R1 on #1363: twelve reviewed previews, the larger copy of the
    # current picture and the retained original make fourteen cards, which the
    # retry answer and the work detail must both carry.
    sources = (
        _cover_source(1, _cover_preview(1), incumbent=True),
        _cover_source(2, _cover_preview(2), embedded=True),
    )
    base = _cover_report(sources)
    incumbent_artifact = sources[0].artifact
    assert incumbent_artifact is not None
    report = MetadataReport.create(
        target=TargetFacts(
            base.target.connection,
            base.target.library,
            base.target.item,
            tuple(
                TargetField(
                    field.destination,
                    TargetFieldState.VALUE,
                    incumbent_artifact.artifact_id,
                )
                if field.destination is TargetDestination.COVER
                else field
                for field in base.target.fields
            ),
        ),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=base.providers,
        cover_sources=base.cover_sources,
    )
    case = ReviewCase.create(evaluate_report(report), report)
    repository = FakeReviewRepository(case, report)

    def card(ordinal: int, kind: str) -> dict[str, object]:
        reference = f"cover_ref_{ordinal:064x}"
        retained = kind == "retained"
        return {
            "artifact_id": f"cover_{ordinal:064x}",
            "candidate_kind": kind,
            "deterministic_citations": [reference],
            "deterministic_rank": None,
            "deterministic_rank_key": None
            if retained
            else [1, 0, -960000, -800, -1200, ordinal, reference],
            "height": 1200,
            "identity": None
            if retained
            else {
                "candidate_reference": reference,
                "evidence_references": [],
                "outcome": "verified_work_match",
                "preview_reference": f"cover_preview_{ordinal:064x}",
                "reasons": [],
            },
            "incumbent": ordinal == 0,
            "match_reason": None,
            "match_state": "match_not_confirmed" if retained else "same_book",
            "observation": None,
            "original_sha256": f"{ordinal:064x}",
            "ordinal": ordinal,
            "preview_sha256": f"{ordinal + 100:064x}",
            "reference": reference,
            "selectable": ordinal != 0,
            "manual_eligible": ordinal != 0,
            "source_kinds": ["retained"]
            if retained
            else ["epub"]
            if kind == "larger_copy"
            else ["abs"]
            if ordinal == 0
            else ["hardcover"],
            "state": "available",
            "transport_sha256": f"{ordinal + 200:064x}",
            "width": 800,
        }

    candidates = [
        *(card(ordinal, "candidate") for ordinal in range(12)),
        card(12, "larger_copy"),
        card(13, "retained"),
    ]
    view = {
        "candidates": candidates,
        "consideration_id": "cover_consideration_" + "b" * 64,
        "choice_contexts": [],
        "current": True,
        "incumbent": {
            "reference": candidates[0]["reference"],
            "state": "available",
        },
        "omissions": [],
        "policy": None,
        "policy_preferences": {
            "avoid_promotional_text": False,
            "avoid_tie_in_branding": False,
            "current_protection": "protected",
            "prefer_edition": False,
            "prefer_minimal_composition": False,
            "schema_version": COVER_POLICY_SCHEMA,
        },
        "policy_reference": "cover_policy_" + "2" * 64,
        "provider_fetching": False,
        "ready": True,
        "reviewer_access_revision": None,
        "reviewer_engine": None,
        "reviewer_model": None,
        "reviewer_status": "unavailable",
        "reviewer_unavailable_reason": None,
        "schema_version": COVER_CONSIDERATION_SCHEMA,
        "supersedes_id": None,
        "target_fingerprint": case.target_fingerprint,
    }
    covers = Mock()
    covers.project.return_value = view
    covers.project_for_review.return_value = (view, "current")
    covers.ensure.return_value = view
    web.client.close()
    app = create_transport_test_app(
        repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin="https://review.test",
            owner_password_hash_file=str(web.hash_path),
            session_lifetime_seconds=600,
        ),
        clock=lambda: web.now,
        cover_considerations=covers,
    )
    web.client = TestClient(app, base_url="https://review.test")
    login = web.login()
    retried = web.client.post(
        f"/api/v1/review-cases/{case.review_case_id}/cover-considerations/retry",
        headers={**web.origin, "X-CSRF-Token": str(login["csrf_token"])},
    )
    assert 200 == retried.status_code, retried.text
    assert [row["candidate_kind"] for row in retried.json()["candidates"]] == [
        *(["candidate"] * 12),
        "larger_copy",
        "retained",
    ]
    detail = web.client.get(f"/api/v1/review-cases/{case.review_case_id}")
    assert 200 == detail.status_code, detail.text
    cover = next(
        field for field in detail.json()["fields"] if field["destination"] == "cover"
    )
    assert len(cover["cover_consideration"]["candidates"]) == 14


def test_shutdown_timeout_preserves_shared_repository_for_live_worker(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    class _DrainingApplication:
        started = False

        def attach_timing(self, timing) -> None:
            return None

        def start(self) -> None:
            self.started = True

        def begin_drain(self) -> None:
            raise GuardedApplicationError("shutdown_timeout")

    application = _DrainingApplication()
    configuration = ReviewWebConfiguration(
        tls_certificate_file="/synthetic/review.crt",
        tls_private_key_file="/synthetic/review.key",
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
        session_lifetime_seconds=600,
    )
    app = create_transport_test_app(
        web.repository,
        configuration,
        close_repository=True,
        field_application=application,
    )
    with pytest.raises(GuardedApplicationError, match="shutdown_timeout"):
        with TestClient(app, base_url="https://review.test"):
            pass
    assert application.started
    assert web.repository.closes == []


@pytest.mark.parametrize("failing_worker", ("field", "preparation"))
def test_shutdown_closes_both_admissions_before_one_shared_deadline(
    web: ReviewWebContext[_CloseRecordingRepository], failing_worker: str
) -> None:
    configuration = ReviewWebConfiguration(
        tls_certificate_file="/synthetic/review.crt",
        tls_private_key_file="/synthetic/review.key",
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
        session_lifetime_seconds=600,
        graceful_shutdown_seconds=1,
    )
    calls = []

    class _FieldApplication(FakeActivityApplication):
        def start(self):
            calls.append("field-start")
            return (0, 0, 0)

        def close_admission(self) -> None:
            calls.append("field-close")

        def wait_for_drain(self, deadline=None) -> None:
            calls.append(("field-wait", deadline))
            if failing_worker == "field":
                raise GuardedApplicationError("shutdown_timeout")

    class FakePreparation:
        def attach_updates(self, announce: object) -> None:
            return None

        def start(self) -> None:
            calls.append("preparation-start")

        def begin_drain(self) -> None:
            calls.append("preparation-close")

        def stop(self, deadline=None) -> None:
            calls.append(("preparation-wait", deadline))
            if failing_worker == "preparation":
                raise ReviewPipelineError("shutdown_timeout")

    app = create_transport_test_app(
        web.repository,
        configuration,
        close_repository=True,
        field_application=_FieldApplication(),
        review_preparation=FakePreparation(),
    )
    with pytest.raises(Exception, match="shutdown_timeout"):
        with TestClient(app, base_url="https://review.test"):
            pass
    field_close = calls.index("field-close")
    preparation_close = calls.index("preparation-close")
    field_wait = next(
        index
        for index, value in enumerate(calls)
        if isinstance(value, tuple) and value[0] == "field-wait"
    )
    preparation_wait = next(
        index
        for index, value in enumerate(calls)
        if isinstance(value, tuple) and value[0] == "preparation-wait"
    )
    assert field_close < field_wait
    assert preparation_close < field_wait
    assert field_close < preparation_wait
    assert preparation_close < preparation_wait
    deadlines = [
        value[1]
        for value in calls
        if isinstance(value, tuple) and value[0].endswith("wait")
    ]
    assert len(deadlines) == 2
    assert deadlines[0] == deadlines[1]
    assert web.repository.closes == []


def _write_plan_web(
    web: ReviewWebContext[_CloseRecordingRepository],
    application: FakeActivityApplication,
    *,
    export: bool = True,
) -> Any:
    configuration = ReviewWebConfiguration(
        tls_certificate_file="/synthetic/review.crt",
        tls_private_key_file="/synthetic/review.key",
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
        session_lifetime_seconds=600,
    )
    web.client.close()
    app = create_transport_test_app(
        web.repository,
        configuration,
        clock=lambda: web.now,
        field_application=application,
        export_projection=application if export else None,
    )
    web.client = TestClient(app, base_url="https://review.test")
    return app


@pytest.mark.parametrize(
    ("format", "media_type", "head"),
    (
        ("csv", "text/csv; charset=utf-8", b"\xef\xbb\xbf"),
        ("json", "application/json", b'{"changes":[\n'),
    ),
    ids=("csv", "json"),
)
def test_write_plan_file_is_an_owner_only_uncached_attachment(
    web: ReviewWebContext[_CloseRecordingRepository],
    format: str,
    media_type: str,
    head: bytes,
) -> None:
    _write_plan_web(web, FakeActivityApplication())
    path = f"/api/v1/activity/write-plan?format={format}"
    assert web.client.get(path).status_code == 401
    web.login()

    response = web.client.get(path)

    assert response.status_code == 200
    assert response.headers["content-type"] == media_type
    assert response.headers["content-disposition"] == (
        f'attachment; filename="mechanical-librarian-write-plan.{format}"'
    )
    assert response.headers["cache-control"] == "no-store, private"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.content.startswith(head)
    # One line feed per row plus the head's, in either format.
    assert response.content.count(b"\n") == 1 + 1
    if format == "json":
        document = json.loads(response.content)
        assert document["changes"][0]["current_value"] == "=Before"
        assert (document["listed"], document["total"]) == (1, 1)
    else:
        assert b'"\'=Before"' in response.content


@pytest.mark.parametrize("format", ("csv", "json"))
@pytest.mark.parametrize(
    ("fetch_site", "served"),
    (
        ("cross-site", False),
        ("same-site", False),
        ("same-origin", True),
        (None, True),
    ),
    ids=("cross-site", "same-site", "same-origin", "unmarked"),
)
def test_write_plan_file_refuses_a_download_another_site_starts(
    web: ReviewWebContext[_CloseRecordingRepository],
    format: str,
    fetch_site: str | None,
    served: bool,
) -> None:
    """The Lax session reaches a cross-site navigation (#2109); the file does not."""
    application = FakeActivityApplication()
    started: list[str] = []
    application.plan_file = lambda _format, emit, _cancelled: started.append(format)
    _write_plan_web(web, application)
    web.login()

    response = web.client.get(
        f"/api/v1/activity/write-plan?format={format}",
        headers={} if fetch_site is None else {"Sec-Fetch-Site": fetch_site},
    )

    if served:
        assert response.status_code == 200
        assert response.headers["content-disposition"] == (
            f'attachment; filename="mechanical-librarian-write-plan.{format}"'
        )
        assert started == [format]
    else:
        assert response.status_code == 403
        assert response.json()["error"] == {"code": "origin"}
        assert "content-disposition" not in response.headers
        assert started == []


@pytest.mark.parametrize(
    "query", ("", "?format=xlsx", "?format=CSV"), ids=("missing", "xlsx", "upper")
)
def test_write_plan_file_refuses_an_unknown_format(
    web: ReviewWebContext[_CloseRecordingRepository], query: str
) -> None:
    _write_plan_web(web, FakeActivityApplication())
    web.login()

    assert web.client.get(f"/api/v1/activity/write-plan{query}").status_code == 422


def test_write_plan_file_is_refused_without_its_own_reader(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    """Never served from the permission reader, which can be the writer (#1336)."""
    application = FakeActivityApplication()
    started: list[str] = []

    def producing(_format, _emit, _cancelled) -> None:
        started.append("produced")

    application.plan_file = producing
    _write_plan_web(web, application, export=False)
    web.login()

    response = web.client.get("/api/v1/activity/write-plan?format=csv")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "unavailable"
    assert "content-disposition" not in response.headers
    assert started == []
    review = web.client.app.state.review_application
    assert review._active_browses == 0


@pytest.mark.parametrize(
    "fault",
    (
        GuardedApplicationError("unavailable"),
        FieldEffectError("persistence"),
    ),
    ids=("unavailable", "persistence"),
)
def test_write_plan_fault_before_the_first_byte_is_unavailable(
    web: ReviewWebContext[_CloseRecordingRepository], fault: Exception
) -> None:
    application = FakeActivityApplication()

    def failing(_format, _emit, _cancelled) -> None:
        raise fault

    application.plan_file = failing
    _write_plan_web(web, application)
    web.login()

    response = web.client.get("/api/v1/activity/write-plan?format=csv")

    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store, private"
    assert "content-disposition" not in response.headers


class _EndlessPlan:
    """A file that never ends by itself, recording its snapshot's life."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.ended = threading.Event()

    def __call__(self, _format, emit, cancelled) -> None:
        self.events.append("snapshot began")
        try:
            emit(b'\xef\xbb\xbf"Library"\r\n')
            while not cancelled():
                emit(b'"fiction"\r\n')
        finally:
            self.events.append("snapshot ended")
            self.ended.set()


def _write_plan_asgi(
    web: ReviewWebContext[_CloseRecordingRepository],
    plan: Callable[..., None],
) -> tuple[Any, dict[str, object], list[ReviewApplication]]:
    """The app, an authenticated CSV request scope, and its application."""
    application = FakeActivityApplication()
    application.plan_file = plan
    app = _write_plan_web(web, application)
    web.login()
    cookie = "; ".join(f"{name}={value}" for name, value in web.client.cookies.items())
    scope: dict[str, object] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": "/api/v1/activity/write-plan",
        "raw_path": b"/api/v1/activity/write-plan",
        "query_string": b"format=csv",
        "root_path": "",
        "headers": [
            (b"host", b"review.test"),
            (b"cookie", cookie.encode()),
            (b"x-ml-build-identity", TEST_REACT_BUILD_IDENTITY.encode()),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("review.test", 443),
    }
    # The review application that counted the file as an accepted read.
    started: list[ReviewApplication] = []
    original = ReviewApplication.activity_write_plan_file

    def recording(self: ReviewApplication, format: Any) -> Any:
        started.append(self)
        return original(self, format)

    patcher = patch.object(ReviewApplication, "activity_write_plan_file", recording)
    patcher.start()
    web.cleanup.callback(patcher.stop)
    return app, scope, started


def _released(plan: _EndlessPlan, started: list[ReviewApplication]) -> None:
    """The producer left its snapshot and gave back its accepted read."""
    assert plan.ended.wait(5)
    assert plan.events == ["snapshot began", "snapshot ended"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and (
        started[0]._active_browses
        or any(
            thread.name == "write-plan-file" and thread.is_alive()
            for thread in threading.enumerate()
        )
    ):
        time.sleep(0.02)
    assert started[0]._active_browses == 0
    assert not any(
        thread.name == "write-plan-file" and thread.is_alive()
        for thread in threading.enumerate()
    )


def test_write_plan_client_disconnect_stops_the_file_and_releases_its_reader(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    plan = _EndlessPlan()
    app, scope, started = _write_plan_asgi(web, plan)

    async def drive() -> list[dict[str, object]]:
        sent: list[dict[str, object]] = []
        gone = anyio.Event()

        async def receive() -> dict[str, object]:
            await gone.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, object]) -> None:
            sent.append(message)
            if message["type"] == "http.response.body" and len(sent) >= 3:
                gone.set()

        with anyio.fail_after(10):
            await app(scope, receive, send)
        return sent

    sent = anyio.run(drive)

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 200
    # The producer saw the client go, ended its snapshot and was released.
    _released(plan, started)


def test_write_plan_cancelled_by_an_enclosing_scope_still_releases_its_reader(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    """A cancel scope skips every await in cleanup; the release must not need one."""
    plan = _EndlessPlan()
    app, scope, started = _write_plan_asgi(web, plan)

    async def drive() -> int:
        bodies = 0
        with anyio.CancelScope() as cancelled:

            async def receive() -> dict[str, object]:
                await anyio.sleep_forever()
                raise AssertionError("unreachable")

            async def send(message: dict[str, object]) -> None:
                nonlocal bodies
                if message["type"] == "http.response.body":
                    bodies += 1
                    if bodies == 2:
                        cancelled.cancel()

            with anyio.fail_after(10):
                await app(scope, receive, send)
        return bodies

    assert anyio.run(drive) >= 2
    _released(plan, started)


class _FaultAfterTheHead(_EndlessPlan):
    """A file whose storage fails after its head and one row."""

    def __call__(self, _format, emit, cancelled) -> None:
        self.events.append("snapshot began")
        try:
            emit(b'\xef\xbb\xbf"Library"\r\n')
            emit(b'"fiction"\r\n')
            raise FieldEffectError("persistence")
        finally:
            self.events.append("snapshot ended")
            self.ended.set()


@pytest.mark.parametrize(
    "abort", ("fault", "closing", "stall"), ids=("fault", "closing", "stall")
)
def test_write_plan_aborted_after_the_head_never_completes_the_response(
    web: ReviewWebContext[_CloseRecordingRepository],
    monkeypatch: pytest.MonkeyPatch,
    abort: str,
) -> None:
    """Behind the app's own middleware, an abort sends no final body frame (#1336).

    The server then closes the connection instead of ending the body, so a
    short file is never received as a complete one.
    """
    if abort == "stall":
        monkeypatch.setattr(write_plan, "STALLED_CONSUMER_SECONDS", 0.3)
    plan = _FaultAfterTheHead() if abort == "fault" else _EndlessPlan()
    app, scope, started = _write_plan_asgi(web, plan)

    async def drive() -> tuple[list[dict[str, object]], BaseException | None]:
        sent: list[dict[str, object]] = []

        async def receive() -> dict[str, object]:
            await anyio.sleep_forever()
            raise AssertionError("unreachable")

        async def send(message: dict[str, object]) -> None:
            sent.append(message)
            if message["type"] != "http.response.body" or len(sent) != 2:
                return
            if abort == "closing":
                await anyio.to_thread.run_sync(started[0].begin_drain)
            elif abort == "stall":
                # Nobody takes a chunk for longer than the stall bound.
                await anyio.sleep(1.0)

        raised = None
        try:
            with anyio.fail_after(10):
                await app(scope, receive, send)
        except Exception as error:  # noqa: BLE001 - the server sees what escapes
            raised = error
        return sent, raised

    sent, raised = anyio.run(drive)

    assert sent[0]["type"] == "http.response.start"
    assert sent[0]["status"] == 200
    bodies = [message for message in sent if message["type"] == "http.response.body"]
    assert bodies and bodies[0]["body"].startswith(b"\xef\xbb\xbf")
    assert all(message.get("more_body", False) for message in bodies)
    assert isinstance(raised, AbortedResponseBody)
    # Each abort is an ordinary exception, so the route marked its request.
    assert scope["mechanical_librarian.aborted_body"] in {
        "FieldEffectError",
        "GuardedApplicationError",
    }
    # Value-free: the message names only the original error's type.
    assert str(raised) in {
        "response body aborted by FieldEffectError",
        "response body aborted by GuardedApplicationError",
    }
    _released(plan, started)


@pytest.mark.parametrize(
    "end", ("closed", "cancelled", "fault"), ids=("closed", "cancelled", "fault")
)
def test_only_a_faulted_body_marks_its_request_aborted(end: str) -> None:
    """An abandoned download is closed or cancelled, never logged as aborted (#1336)."""
    scope: dict[str, object] = {}

    async def body() -> Any:
        yield b"head"
        if end == "fault":
            raise FieldEffectError("persistence")
        await anyio.sleep_forever()

    async def relayed() -> Any:
        return
        yield

    async def drive() -> None:
        content = _marking_aborted(scope, body())
        assert await anext(content) == b"head"
        if end == "closed":
            await content.aclose()
        elif end == "cancelled":
            with anyio.CancelScope() as cancelled:
                cancelled.cancel()
                await anext(content)
            assert cancelled.cancelled_caught
        else:
            with pytest.raises(FieldEffectError):
                await anext(content)
        relay = _unless_aborted(scope, relayed())
        if end == "fault":
            with pytest.raises(AbortedResponseBody, match="by FieldEffectError$"):
                await anext(relay)
        else:
            with pytest.raises(StopAsyncIteration):
                await anext(relay)

    anyio.run(drive)
    assert scope == (
        {"mechanical_librarian.aborted_body": "FieldEffectError"}
        if end == "fault"
        else {}
    )


def test_activity_is_permanent_and_consent_is_csrf_bound(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    application = FakeActivityApplication()
    configuration = ReviewWebConfiguration(
        tls_certificate_file="/synthetic/review.crt",
        tls_private_key_file="/synthetic/review.key",
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
        session_lifetime_seconds=600,
    )
    web.client.close()
    web.client = TestClient(
        create_transport_test_app(
            web.repository,
            configuration,
            clock=lambda: web.now,
            field_application=application,
        ),
        base_url="https://review.test",
    )
    assert web.client.get("/api/v1/activity/permission-readiness").status_code == 401
    assert web.client.get("/api/v1/activity/consent-state").status_code == 401
    # A cookie is not a session: the read authenticates it (#1236).
    web.client.cookies.set("ml_session", "malformed")
    assert web.client.get("/api/v1/activity/consent-state").status_code == 401
    web.client.cookies.clear()
    login = web.login()
    page = web.client.get("/activity")
    assert page.status_code == 200
    assert f'data-build-identity="{TEST_REACT_BUILD_IDENTITY}"' in page.text
    script = web.client.get("/assets/review-app/assets/index-deadbeef.js")
    assert script.status_code == 200
    assert web.client.get("/api/v1/activity").json()["prepared"]["total"] == 2
    history = web.client.get("/api/v1/activity").json()
    assert history["schema_version"] == CONTINUOUS_FIELD_ACTIVITY_SCHEMA
    assert history["backup_ready"] is None and history["example"] is None
    readiness = web.client.get("/api/v1/activity/permission-readiness")
    assert readiness.status_code == 200
    assert readiness.headers["cache-control"] == "no-store, private"
    assert readiness.json() == application.activity_permission_readiness()
    for invalid in (
        {"backup_ready": True},
        {"backup_ready": False},
        # History keeps its empty example and never carries the plan (#1336).
        {"example": {"after": "After", "before": "Before"}},
        {"plan": readiness.json()["plan"]},
    ):
        with (
            patch.object(application, "activity", return_value={**history, **invalid}),
            pytest.raises(ValidationError),
        ):
            web.client.get("/api/v1/activity")
    assert set(readiness.json()) == {
        "backup_ready",
        "configured_libraries",
        "capabilities",
        "prepared",
        "plan",
    }
    assert readiness.json()["plan"]["total"] == history["prepared"]["total"]
    with patch.object(
        application, "activity_permission_readiness", side_effect=RuntimeError
    ):
        unavailable = web.client.get("/api/v1/activity/permission-readiness")
    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["code"] == "unavailable"
    # The notice's read is Activity's consent inputs and nothing else (#1236).
    consent = web.client.get("/api/v1/activity/consent-state")
    assert consent.status_code == 200
    assert consent.headers["cache-control"] == "no-store, private"
    assert consent.json() == {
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
    for invalid in (
        {"backup_ready": True},
        {"events": []},
        # A lapse names one of three closed reasons and nothing else (#1370).
        {
            "lapsed_consents": [
                {"connection": "primary", "library": "fiction", "reason": "expired"}
            ]
        },
    ):
        with (
            patch.object(
                application,
                "activity_consent",
                return_value={**consent.json(), **invalid},
            ),
            pytest.raises(ValidationError),
        ):
            web.client.get("/api/v1/activity/consent-state")
    with patch.object(application, "activity_consent", side_effect=RuntimeError):
        unavailable = web.client.get("/api/v1/activity/consent-state")
    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["code"] == "unavailable"
    filtered = web.client.get(
        "/api/v1/activity?event_type=all&range_days=30&page=1&page_size=25"
    )
    assert filtered.status_code == 200, filtered.text
    # The ledger block is the projection's own, echoed unchanged. Comparing
    # against the projection rather than a copied literal keeps this a proof
    # that the transport does not reshape it, and stops the seeded ledger's
    # size from being restated in a second place that can drift from it.
    ledger = filtered.json()["ledger"]
    assert (
        ledger
        == application.activity(event_type="all", range_days=30, page=1, page_size=25)[
            "ledger"
        ]
    )
    assert ledger["page_count"] > 1, "the seeded ledger must cross a page boundary"
    assert (
        ledger["event_type"],
        ledger["page"],
        ledger["page_size"],
        ledger["query"],
        ledger["range_days"],
    ) == ("all", 1, 25, None, 30)
    second_page = web.client.get(
        "/api/v1/activity?event_type=all&range_days=30&page=2&page_size=25"
    )
    assert second_page.status_code == 200, second_page.text
    second_ledger = second_page.json()["ledger"]
    assert second_ledger["page"] == 2
    assert second_ledger["page_count"] == ledger["page_count"]
    assert second_page.json()["events"]
    assert {event["event_id"] for event in filtered.json()["events"]}.isdisjoint(
        {event["event_id"] for event in second_page.json()["events"]}
    )
    assert web.client.get("/api/v1/activity?range_days=8").status_code == 422
    denied = web.client.post(
        "/api/v1/activity/consent",
        headers={**web.origin, "X-CSRF-Token": "invalid"},
        json={"grants": [{"library": "fiction", "destinations": ["title"]}]},
    )
    assert denied.status_code == 403
    login = web.login()
    enabled = web.client.post(
        "/api/v1/activity/consent",
        headers={**web.origin, "X-CSRF-Token": login["csrf_token"]},
        json={"grants": [{"library": "fiction", "destinations": ["title"]}]},
    )
    assert enabled.status_code == 200
    assert enabled.json()["enabled_libraries"][0]["library"] == "fiction"
    later = web.client.post(
        "/api/v1/activity/consent",
        headers={**web.origin, "X-CSRF-Token": login["csrf_token"]},
        json={"grants": [{"library": "history", "destinations": ["title"]}]},
    )
    assert later.status_code == 200
    assert {item["library"] for item in later.json()["enabled_libraries"]} == {
        "fiction",
        "history",
    }
    revoked = web.client.post(
        "/api/v1/activity/primary/fiction/revoke",
        headers={**web.origin, "X-CSRF-Token": login["csrf_token"]},
    )
    assert revoked.status_code == 200
    assert [item["library"] for item in revoked.json()["enabled_libraries"]] == [
        "history"
    ]


def test_activity_loads_after_a_verified_write_of_a_long_value(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    """A verified description longer than the evidence bound keeps Activity up.

    The confirmation once restated the bounded value behind a prefix, so the
    response model refused the whole ledger and the page answered 500 (#1278).
    """
    application = FakeActivityApplication()
    web.client.close()
    web.client = TestClient(
        create_transport_test_app(
            web.repository,
            ReviewWebConfiguration(
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
                canonical_origin="https://review.test",
                owner_password_hash_file=str(web.hash_path),
                session_lifetime_seconds=600,
            ),
            clock=lambda: web.now,
            field_application=application,
        ),
        base_url="https://review.test",
    )
    web.login()
    history = application.activity()
    written: dict[str, object] = {
        "destination": "description",
        "event_type": "metadata",
        "origin": "human",
        "state": "verified",
        "record": {
            "source_kind": "field_effect",
            "pre_value": None,
            "desired_value": "A long synthetic description. " * 70,
        },
    }
    readable_activity_event(written, None)
    events = [{**history["events"][0], **written}, *history["events"][1:]]
    with patch.object(
        application, "activity", return_value={**history, "events": events}
    ):
        response = web.client.get("/api/v1/activity")
    assert response.status_code == 200, response.text
    assert {
        "label": "Confirmed in Audiobookshelf",
        "value": "Matches the new value",
    } in response.json()["events"][0]["evidence"]


def test_review_preparation_is_authenticated_csrf_bound_and_bounded(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    configuration = ReviewWebConfiguration(
        tls_certificate_file="/synthetic/review.crt",
        tls_private_key_file="/synthetic/review.key",
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
        session_lifetime_seconds=600,
    )
    preparation = FakePreparation()
    web.client = TestClient(
        create_transport_test_app(
            web.repository,
            configuration,
            clock=lambda: web.now,
            review_preparation=preparation,
        ),
        base_url="https://review.test",
    )
    anonymous = web.client.get("/api/v1/review-preparation")
    assert anonymous.status_code == 401
    session = web.login()
    status = web.client.get("/api/v1/review-preparation")
    assert status.status_code == 200
    assert preparation.status_calls == 1
    assert status.json()["active"]
    assert not status.json()["paused"]
    assert status.json()["libraries"][0] == {
        "blocked": 0,
        "checked": 2,
        "connection": "primary",
        "discovery_failure": None,
        "library": "fiction",
        "library_id": "lib-1",
        "next_scan_at": None,
        "not_matched": 0,
        "ready": 1,
        "recorded": 0,
        "rescan_requested": False,
        "scan_id": "review_scan_" + "a" * 64,
        # Every bucket #641 names, in owner reading order, carried whole rather
        # than collapsed into the three "how far through" numbers beside it.
        "stages": [
            {"stage": "queued", "count": 1},
            {"stage": "extracting", "count": 1},
            {"stage": "providers", "count": 1},
            {"stage": "proposals", "count": 0},
            {"stage": "admission", "count": 0},
            {"stage": "projection", "count": 0},
            {"stage": "ready", "count": 1},
            {"stage": "recorded", "count": 0},
            {"stage": "not_matched", "count": 0},
            {"stage": "failed", "count": 1},
        ],
        "state": "processing",
        "total": 5,
    }
    check_missing_csrf = web.client.post(
        "/api/v1/review-preparation/primary/check-connection",
        headers=web.origin,
    )
    assert check_missing_csrf.status_code == 422
    checked = web.client.post(
        "/api/v1/review-preparation/primary/check-connection",
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert checked.status_code == 200
    assert checked.json()["connections"] == []
    with patch.object(
        preparation, "check_connection", side_effect=ReviewPipelineError("unavailable")
    ):
        unavailable = web.client.post(
            "/api/v1/review-preparation/primary/check-connection",
            headers={**web.origin, "x-csrf-token": session["csrf_token"]},
        )
    assert unavailable.status_code == 503
    assert unavailable.json() == {
        "error": {"code": "unavailable"},
        "schema_version": "review-error-v1",
    }
    retried = web.client.post(
        "/api/v1/review-preparation/primary/check-connection",
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert retried.status_code == 200
    missing_csrf = web.client.post(
        "/api/v1/review-preparation/primary/fiction/scan",
        headers=web.origin,
    )
    assert missing_csrf.status_code == 422
    requested = web.client.post(
        "/api/v1/review-preparation/primary/fiction/scan",
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert requested.status_code == 202
    assert requested.json()["state"] == "processing"
    assert preparation.requests == [
        ("primary", "fiction", PreparationTrigger.MANUAL_SCAN)
    ]
    retried = web.client.post(
        "/api/v1/review-preparation/primary/fiction/retry",
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert retried.status_code == 202
    with patch.object(
        preparation, "request", side_effect=ReviewPipelineError("paused")
    ):
        paused_request = web.client.post(
            "/api/v1/review-preparation/primary/fiction/scan",
            headers={**web.origin, "x-csrf-token": session["csrf_token"]},
        )
    assert paused_request.status_code == 409
    assert paused_request.json()["error"]["code"] == "paused"
    with patch.object(preparation, "retry", side_effect=ReviewPipelineError("retry")):
        unavailable_retry = web.client.post(
            "/api/v1/review-preparation/primary/fiction/retry",
            headers={**web.origin, "x-csrf-token": session["csrf_token"]},
        )
    assert unavailable_retry.status_code == 409
    assert unavailable_retry.json()["error"]["code"] == "retry"
    paused = web.client.post(
        "/api/v1/review-preparation/pause",
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert paused.status_code == 200
    assert paused.json()["paused"]
    resumed = web.client.post(
        "/api/v1/review-preparation/resume",
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert resumed.status_code == 200
    assert not resumed.json()["paused"]
    with patch.object(FakePreparation, "set_paused", side_effect=RuntimeError):
        failed = web.client.post(
            "/api/v1/review-preparation/pause",
            headers={**web.origin, "x-csrf-token": session["csrf_token"]},
        )
    assert failed.status_code == 503
    assert failed.json()["error"]["code"] == "persistence"


@pytest.mark.parametrize(
    "path",
    (
        "/api/v1/review-preparation/primary/fiction/scan",
        "/api/v1/review-preparation/primary/fiction/retry",
        "/api/v1/review-preparation/pause",
        "/api/v1/review-preparation/resume",
    ),
    ids=("scan", "retry", "pause", "resume"),
)
def test_unconfigured_review_preparation_controls_remain_unavailable(
    web: ReviewWebContext[_CloseRecordingRepository], path: str
) -> None:
    session = web.login()
    headers = {**web.origin, "x-csrf-token": session["csrf_token"]}
    response = web.client.post(path, headers=headers)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "unavailable"


@pytest.mark.parametrize(
    ("path", "method"),
    (
        ("/api/v1/review-preparation/primary/fiction/scan", "request"),
        ("/api/v1/review-preparation/primary/fiction/retry", "retry"),
        ("/api/v1/review-preparation/pause", "set_paused"),
        ("/api/v1/review-preparation/resume", "set_paused"),
    ),
    ids=("scan", "retry", "pause", "resume"),
)
def test_review_preparation_control_runtime_failures_remain_persistence(
    web: ReviewWebContext[_CloseRecordingRepository], path: str, method: str
) -> None:
    configuration = ReviewWebConfiguration(
        tls_certificate_file="/synthetic/review.crt",
        tls_private_key_file="/synthetic/review.key",
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
        session_lifetime_seconds=600,
    )
    preparation = FakePreparation()
    web.client = TestClient(
        create_transport_test_app(
            web.repository,
            configuration,
            clock=lambda: web.now,
            review_preparation=preparation,
        ),
        base_url="https://review.test",
    )
    session = web.login()
    headers = {**web.origin, "x-csrf-token": session["csrf_token"]}
    with patch.object(preparation, method, side_effect=RuntimeError):
        response = web.client.post(path, headers=headers)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "persistence"


def test_policy_mutations_return_specific_bounded_problems_and_fail_closed(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    anonymous = web.client.post(
        "/api/v1/metadata-policy/validate", headers=web.origin, json={}
    )
    assert 401 == anonymous.status_code
    login = web.login()
    headers = {**web.origin, "X-CSRF-Token": login["csrf_token"]}
    active = web.client.get("/api/v1/metadata-policy/state")
    payload = active.json()["profile"]
    payload["name"] = "Draft"
    payload["options"]["removed"] = "unknown"
    invalid = web.client.post(
        "/api/v1/metadata-policy/validate", headers=headers, json=payload
    )
    assert 422 == invalid.status_code
    assert "policy_option_unavailable" == invalid.json()["error"]["code"]
    assert "review-error-v1" == invalid.json()["schema_version"]
    assert "no-store, private" == invalid.headers["cache-control"]
    valid_payload = active.json()["profile"]
    denied = web.client.post(
        "/api/v1/metadata-policy/preview", headers=web.origin, json=valid_payload
    )
    assert 403 == denied.status_code
    assert "csrf" == denied.json()["error"]["code"]


def test_the_policy_state_names_every_audiobook_tranche_and_a_record_opens_one(
    web: ReviewWebContext[_CloseRecordingRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner's routing surface can see an audiobook record.

    Routing is one library-wide owner choice, so the page that offers
    Automatic has to read the audiobook envelope as well as the ebook one.
    While no record is published every tranche states itself unavailable and
    names no digest, which is what keeps the page rendering exactly what it
    renders today. Publishing one record makes exactly that identity's own
    category and option routable and moves no ebook record and no other
    tranche, so activation needs no further change on any surface (#967).
    """
    monkeypatch.setattr(
        audiobook_decision_qualification, "F46_PASSING_AUTOMATIC_OPTIONS", frozenset()
    )
    monkeypatch.setattr(
        audiobook_decision_qualification, "F46_QUALIFICATION_MANIFEST_SHA256", None
    )
    web.login()
    inert = web.client.get("/api/v1/metadata-policy/state").json()
    entries = inert["audiobook_qualification"]
    assert {entry["identity"] for entry in entries} == set(
        audiobook_decision_qualification.F46_AUDIOBOOK_IDENTITIES
    )
    assert len(entries) == len(
        audiobook_decision_qualification.F46_AUDIOBOOK_IDENTITIES
    )
    for entry in entries:
        assert set(entry) == {
            "automatic_available",
            "destination",
            "field",
            "identity",
            "option",
            "operation",
            "record_sha256",
        }
        assert entry["automatic_available"] is False
        assert entry["record_sha256"] is None
    assert {entry["operation"] for entry in entries} == {
        "preserve",
        "fill",
        "normalize",
        "add",
        "replace",
        "replace_invalid",
        "replace_recording",
    }

    record = "7" * 64
    monkeypatch.setattr(
        audiobook_decision_qualification,
        "F46_PASSING_AUTOMATIC_OPTIONS",
        frozenset({F46_ASIN_IDENTITY}),
    )
    monkeypatch.setattr(
        audiobook_decision_qualification, "F46_QUALIFICATION_MANIFEST_SHA256", record
    )
    qualified = web.client.get("/api/v1/metadata-policy/state").json()
    assert {
        (entry["identity"], entry["operation"], entry["record_sha256"])
        for entry in qualified["audiobook_qualification"]
        if entry["automatic_available"]
    } == {(F46_ASIN_IDENTITY, "fill", record)}
    # The ebook records are the same bytes either way: an audiobook record
    # never speaks for one, and the ASIN it names is exactly the option the
    # ebook envelope still leaves unqualified.
    assert inert["rich_qualification"] == qualified["rich_qualification"]
    assert {
        (entry["field"], entry["option"], entry["automatic_available"])
        for entry in qualified["rich_qualification"]
        if entry["field"] == "asin"
    } == {("asin", "preserve_exact", False), ("asin", "ebook_manifestation", False)}


def test_policy_routes_are_closed_read_only_and_schema_deterministic(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    login = web.login()
    headers = {**web.origin, "X-CSRF-Token": login["csrf_token"]}
    active = web.client.get("/api/v1/metadata-policy/state")
    assert 200 == active.status_code
    payload = active.json()["profile"]
    payload["name"] = "<hostile draft>"
    payload["options"]["date_precision"] = "full_date"
    before = (dict(web.repository.decisions), dict(web.repository.policy_documents))
    validated = web.client.post(
        "/api/v1/metadata-policy/validate", headers=headers, json=payload
    )
    assert 200 == validated.status_code
    assert METADATA_POLICY_NOTEBOOK_SCHEMA == validated.json()["schema_version"]
    created = web.client.post(
        "/api/v1/metadata-policy/drafts", headers=headers, json=payload
    )
    assert 201 == created.status_code
    policy_id = created.json()["policy_id"]
    read = web.client.get(f"/api/v1/metadata-policy/drafts/{policy_id}")
    assert validated.json() == read.json()
    preview = web.client.post(
        "/api/v1/metadata-policy/preview", headers=headers, json=payload
    )
    assert 200 == preview.status_code
    assert "metadata-policy-preview-v1" == preview.json()["schema_version"]
    denied_activation = web.client.post(
        "/api/v1/metadata-policy/activate",
        headers=web.origin,
        json={
            "policy_id": policy_id,
            "expected_active_policy_id": active.json()["policy_id"],
            "expected_active_generation": preview.json()["active_generation"],
        },
    )
    assert 403 == denied_activation.status_code
    activated = web.client.post(
        "/api/v1/metadata-policy/activate",
        headers=headers,
        json={
            "policy_id": policy_id,
            "expected_active_policy_id": active.json()["policy_id"],
            "expected_active_generation": preview.json()["active_generation"],
        },
    )
    assert 200 == activated.status_code
    assert METADATA_POLICY_ACTIVATION_SCHEMA == activated.json()["schema_version"]
    assert (
        policy_id == web.client.get("/api/v1/metadata-policy/state").json()["policy_id"]
    )
    transition = web.client.get("/api/v1/metadata-policy/transition")
    assert METADATA_POLICY_TRANSITION_SCHEMA == transition.json()["schema_version"]
    dismissed = web.client.post(
        f"/api/v1/metadata-policy/transitions/{transition.json()['transition_id']}/acknowledge",
        headers=headers,
    )
    assert dismissed.json()["acknowledged"]
    assert before[0] == web.repository.decisions
    assert 1 == len(web.repository.policy_documents)
    assert [] == web.repository.policy_count_calls


def test_preview_posture_and_sample_are_authenticated_non_authoritative(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    anonymous = web.client.get("/api/v1/metadata-policy/preview-mode")
    assert 401 == anonymous.status_code
    login = web.login()
    headers = {**web.origin, "X-CSRF-Token": login["csrf_token"]}
    state = web.client.get("/api/v1/metadata-policy/preview-mode")
    assert {
        "authority": "none",
        "can_leave_preview": False,
        "posture": "review",
        "schema_version": "preview-posture-v1",
    } == state.json()
    active = web.client.get("/api/v1/metadata-policy/state").json()
    automatic_payload = active["profile"]
    automatic_payload["name"] = "Preview automatic intent"
    automatic_payload["destinations"]["title_layout"] = "automatic"
    validated_before_preview = web.client.post(
        "/api/v1/metadata-policy/validate", headers=headers, json=automatic_payload
    )
    assert 200 == validated_before_preview.status_code
    denied = web.client.post(
        "/api/v1/metadata-policy/preview-mode/enter", headers=web.origin
    )
    assert 403 == denied.status_code
    entered = web.client.post(
        "/api/v1/metadata-policy/preview-mode/enter", headers=headers
    )
    assert "preview" == entered.json()["posture"]
    assert "none" == entered.json()["authority"]
    validated = web.client.post(
        "/api/v1/metadata-policy/validate",
        headers=headers,
        json=automatic_payload,
    )
    assert 200 == validated.status_code, validated.text
    created = web.client.post(
        "/api/v1/metadata-policy/drafts",
        headers=headers,
        json=automatic_payload,
    )
    assert 201 == created.status_code, created.text
    policy_id = created.json()["policy_id"]
    previewed = web.client.post(
        "/api/v1/metadata-policy/preview",
        headers=headers,
        json=automatic_payload,
    )
    assert 200 == previewed.status_code, previewed.text
    activated = web.client.post(
        "/api/v1/metadata-policy/activate",
        headers=headers,
        json={
            "policy_id": policy_id,
            "expected_active_policy_id": active["policy_id"],
            "expected_active_generation": previewed.json()["active_generation"],
        },
    )
    assert 200 == activated.status_code, activated.text
    assert (
        "automatic"
        == web.client.get("/api/v1/metadata-policy/state").json()["profile"][
            "destinations"
        ]["title_layout"]
    )
    sample = web.client.get("/api/v1/metadata-policy/preview-mode/outcomes?limit=10")
    assert PREVIEW_OUTCOME_SAMPLE_SCHEMA == sample.json()["schema_version"]
    assert [] == sample.json()["items"]
    leaving = web.client.get("/api/v1/metadata-policy/preview-mode/leave-preview")
    assert leaving.json()["confirmation_required"]
    assert not leaving.json()["can_confirm"]
    assert "preview" == web.repository.shadow_mode
    assert "qualified_decision_only_unavailable" == leaving.json()["requested_posture"]


@pytest.mark.parametrize("posture", ("review", "preview", "automatic"))
def test_leaving_preview_is_described_in_every_posture(
    web: ReviewWebContext[_CloseRecordingRepository], posture: str
) -> None:
    """Automatic is a posture too, as the posture read already says (#2578)."""
    web.login()
    web.repository.shadow_mode = posture

    answer = web.client.get("/api/v1/metadata-policy/preview-mode/leave-preview")

    assert answer.status_code == 200, answer.text
    assert answer.json()["posture"] == posture
    assert answer.json()["can_confirm"] is False


def test_policy_draft_persistence_failure_is_unavailable_not_validation(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    class _FailingDraftRepository(_CloseRecordingRepository):
        """The fake repository with only its draft write failing at the store."""

        def create_metadata_policy_draft(self, document: str) -> str:
            raise RuntimeError("policy draft store is unavailable")

    configuration = ReviewWebConfiguration(
        tls_certificate_file="/synthetic/review.crt",
        tls_private_key_file="/synthetic/review.key",
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
        session_lifetime_seconds=600,
    )
    web.client.close()
    web.client = TestClient(
        create_transport_test_app(
            _FailingDraftRepository(web.case, web.repository.report),
            configuration,
            clock=lambda: web.now,
        ),
        base_url="https://review.test",
    )
    login = web.login()
    headers = {**web.origin, "X-CSRF-Token": login["csrf_token"]}
    payload = web.client.get("/api/v1/metadata-policy/state").json()["profile"]
    response = web.client.post(
        "/api/v1/metadata-policy/drafts", headers=headers, json=payload
    )
    assert 503 == response.status_code
    assert "persistence" == response.json()["error"]["code"]


def test_policy_activation_body_is_bounded_before_validation(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    login = web.login()
    headers = {
        **web.origin,
        "Content-Type": "application/json",
        "X-CSRF-Token": login["csrf_token"],
    }
    oversized = b'{"policy_id":"' + b"x" * 16_384 + b'"}'
    before = web.repository.active_policy_id
    declared = web.client.post(
        "/api/v1/metadata-policy/activate",
        headers=headers,
        content=oversized,
    )
    streamed = web.client.post(
        "/api/v1/metadata-policy/activate",
        headers=headers,
        content=(chunk for chunk in (oversized[:8_000], oversized[8_000:])),
    )
    assert (413, 413) == (declared.status_code, streamed.status_code)
    assert b"x" * 128 not in declared.content
    assert b"x" * 128 not in streamed.content
    assert before == web.repository.active_policy_id


def test_automatic_detail_uses_a_closed_projection_without_human_commit(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    # Durable automatic documents carry authority bindings that must never
    # cross the authenticated case read model.
    web.login()
    candidate_id = web.case.proposals[0]["result"]["alternatives"][0]["alternative_id"]
    authority = AutomaticDecision.create(
        review_case_id=web.case.review_case_id,
        report_id=web.repository.report.report_id,
        proposal_set_id=web.case.proposal_set_id,
        proposal_id=web.case.proposals[0]["proposal_id"],
        target_fingerprint=web.case.target_fingerprint,
        destination="title",
        outcome="candidate",
        candidate_id=candidate_id,
        resolved_policy_id="resolved_policy_" + "0" * 64,
        policy_generation=1,
        rule_id="shadow_rule_" + "1" * 64,
        policy_category="title_layout",
        policy_option="preserve",
        qualification_manifest_sha256=F19A_QUALIFICATION_MANIFEST_SHA256,
        source_outcome_id="shadow_outcome_" + "3" * 64,
        bundle_id="automatic_bundle_" + "4" * 64,
        occurred_at=7,
    )
    web.repository.decisions["title"] = authority.to_json()
    web.repository.automatic_selected_values = (
        (
            authority.decision_id,
            web.case.proposals[0]["result"]["alternatives"][0]["value"],
        ),
    )
    detail = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}")
    assert 200 == detail.status_code
    field = next(
        value for value in detail.json()["fields"] if value["destination"] == "title"
    )
    assert field["human_decision"] is None
    assert not field["needs_attention"]
    assert {
        "candidate_id",
        "decision_id",
        "destination",
        "occurred_at",
        "outcome",
        "proposal_id",
        "review_case_id",
        "target_fingerprint",
        "selected_value",
    } == set(field["automatic_decision"])
    assert "actor" not in field["automatic_decision"]
    assert "candidate" == field["automatic_decision"]["outcome"]
    assert (
        web.case.proposals[0]["result"]["alternatives"][0]["alternative_id"]
        == field["automatic_decision"]["candidate_id"]
    )
    assert (
        web.case.proposals[0]["result"]["alternatives"][0]["value"]
        == field["automatic_decision"]["selected_value"]
    )
    recommended = [
        context
        for context in field["choice_contexts"]
        if context["recommendation"] == "recommended"
    ]
    assert 1 == len(recommended)
    assert (
        web.case.proposals[0]["result"]["alternatives"][0]["alternative_id"]
        == recommended[0]["alternative_id"]
    )
    assert "qualification_manifest_sha256" not in field["automatic_decision"]
    ignored = AutomaticDecision.create(
        **{
            **authority._core(),
            "outcome": "ignore",
            "candidate_id": None,
        },
        occurred_at=8,
    )
    web.repository.decisions["title"] = ignored.to_json()
    ignored_detail = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}")
    assert 200 == ignored_detail.status_code
    ignored_field = next(
        value
        for value in ignored_detail.json()["fields"]
        if value["destination"] == "title"
    )
    assert all(
        context["recommendation"] == "no_recommendation"
        for context in ignored_field["choice_contexts"]
    )
    malformed = json.loads(web.repository.decisions["title"])
    malformed["outcome"] = "candidate"
    malformed["candidate_id"] = "alternative_" + "f" * 64
    web.repository.decisions["title"] = json.dumps(
        malformed, separators=(",", ":"), sort_keys=True
    )
    assert (
        404
        == web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}").status_code
    )


def test_choice_contexts_build_the_evidence_index_once(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    proposal = web.case.proposals[0]
    result = cast(dict[str, Any], proposal["result"])
    alternatives = json.loads(json.dumps(result["alternatives"]))
    references = alternatives[0]["evidence_references"]
    alternatives[0]["evidence_references"] = references * 4
    repeated_result = {**result, "alternatives": alternatives}
    with patch(
        "mechanical_librarian.application.review_web._evidence_by_reference",
        wraps=_evidence_by_reference,
    ) as indexed:
        contexts = _choice_contexts(
            alternatives,
            repeated_result,
            web.repository.report,
            {"state": "value", "value": "Title"},
        )

    assert 1 == indexed.call_count
    assert len(alternatives) + 1 == len(contexts)
    assert len(json.dumps(contexts)) < 16_384
    selected_result = {
        **result,
        "selected_alternative_id": result["alternatives"][0]["alternative_id"],
    }
    ignored_contexts = _choice_contexts(
        result["alternatives"],
        selected_result,
        web.repository.report,
        {"state": "value", "value": "Title"},
        {"outcome": "ignore", "candidate_id": None},
    )
    assert all(
        context["recommendation"] == "no_recommendation" for context in ignored_contexts
    )


def test_choice_contexts_classifies_local_identifier_evidence_as_local_presence(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    proposal = web.case.proposals[0]
    result = cast(dict[str, Any], proposal["result"])
    alternatives = json.loads(json.dumps(result["alternatives"]))
    alternatives[0]["evidence_references"] = ["local_isbn_9780000000000"]
    contexts = _choice_contexts(
        alternatives,
        {**result, "alternatives": alternatives},
        web.repository.report,
        {"state": "value", "value": "Title"},
        evidence={
            "local_isbn_9780000000000": {
                "basis": "package_metadata",
                "candidate": None,
                "fact": json.dumps({"kind": "isbn", "value": "9780000000000"}),
                "kind": "evidence",
                "provider": None,
                "reference": "local_isbn_9780000000000",
                "source": "identifier",
            }
        },
    )

    evidence = contexts[1]["evidence"]
    assert [
        {
            "language": None,
            "observation": "ISBN: 9780000000000",
            "role": "local_presence",
            "source": "EPUB metadata",
        }
    ] == evidence


def test_a_choice_names_each_file_source_its_value_was_read_from() -> None:
    """One title in two places of a book's files is two rows, one per place;
    the same title twice in one place is one row (#1797)."""
    bases = ("package_metadata", "opening_matter", "path", "path")
    claims = tuple(
        LocalClaim.create(
            kind=ClaimKind.TITLE,
            observed="New Title",
            canonical="New Title",
            excerpt="New Title",
            applicability="not_applicable",
            checksum="not_applicable",
            applicability_basis="not_applicable",
            scope=ClaimScope.WORK,
            basis=basis,
            occurrence=occurrence,
        )
        for occurrence, basis in enumerate(bases)
    )
    alternatives: list[dict[str, object]] = [
        {
            "alternative_id": "proposed",
            "assessment": "proposed",
            "evidence_references": [claim.reference for claim in claims],
        }
    ]
    current, proposed = _choice_contexts(
        alternatives,
        {"alternatives": alternatives, "reasons": []},
        _proposal_report(local_claims=claims),
        {"state": "value", "value": "Old Title"},
    )

    assert [
        (row["source"], row["observation"])
        for row in cast("list[dict[str, object]]", current["evidence"])
    ] == [("Audiobookshelf record", "Your current value.")]
    assert [
        (row["source"], row["observation"], row["role"])
        for row in cast("list[dict[str, object]]", proposed["evidence"])
    ] == [
        (source, "Title: New Title", "local_presence")
        for source in ("EPUB metadata", "Opening pages", "Folder and file name")
    ]
    # Only providers are named on the card's own source line.
    assert proposed["rationale"] == ""


def _series_choice_evidence(
    *candidates: tuple[tuple[ClaimKind, str], ...],
) -> tuple[dict[str, dict[str, str | None]], list[list[str]]]:
    """Hardcover candidates' claims in raw order, indexed as the API reads them.

    Returns the evidence index and each candidate's claim references.
    """
    evidence: dict[str, dict[str, str | None]] = {}
    references: list[list[str]] = []
    for number, claims in enumerate(candidates):
        identity = f"hardcover-work-{number}"
        stated = tuple(
            ProviderClaim(
                "provider_"
                + hashlib.sha256(f"{identity}:{order}".encode()).hexdigest(),
                kind,
                value,
                FieldState.VALID,
                ClaimScope.WORK,
                "not_applicable",
                raw_order=order,
            )
            for order, (kind, value) in enumerate(claims)
        )
        for claim in stated:
            evidence[claim.reference] = {
                "candidate": identity,
                "fact": json.dumps(claim.to_data(), sort_keys=True),
                "kind": claim.kind.value,
                "provider": "hardcover",
                "reference": claim.reference,
                "source": "provider_claim",
            }
        references.append([claim.reference for claim in stated])
    return evidence, references


def _series_choice_observations(
    evidence: dict[str, dict[str, str | None]],
    cited: list[str],
) -> tuple[list[object], list[object]]:
    """The current-value and proposed contexts' evidence sentences."""
    alternatives: list[dict[str, object]] = [
        {
            "alternative_id": "current",
            "assessment": "preserves_target",
            "evidence_references": cited,
        },
        {
            "alternative_id": "proposed",
            "assessment": "proposed",
            "evidence_references": cited,
        },
    ]
    contexts = _choice_contexts(
        alternatives,
        {"alternatives": alternatives, "reasons": []},
        # The evidence index is given, so the report is never read.
        cast("MetadataReport", None),
        {"state": "missing", "value": None},
        evidence=evidence,
    )
    current, proposed = (
        [
            row["observation"]
            for row in cast("list[dict[str, object]]", context["evidence"])
        ]
        for context in (contexts[0], contexts[2])
    )
    return current, proposed


def test_choice_contexts_state_each_identical_evidence_row_once() -> None:
    """Two candidates stating the same facts read once per choice."""
    evidence, (first, second) = _series_choice_evidence(
        ((ClaimKind.PUBLISHER, "Tor"), (ClaimKind.TITLE, "Arcanum Unbounded")),
        ((ClaimKind.PUBLISHER, "Tor"), (ClaimKind.TITLE, "Arcanum Unbounded")),
    )
    cited = [*first, *second, *first]
    expected = ["Publisher: Tor", "Title: Arcanum Unbounded"]

    assert (expected, expected) == _series_choice_observations(evidence, cited)


def _local_claim(
    observed: str, excerpt: str, *, occurrence: int = 1, **changes: Any
) -> LocalClaim:
    return LocalClaim.create(
        **{
            "kind": ClaimKind.PUBLISHER,
            "observed": observed,
            "canonical": observed,
            "excerpt": excerpt,
            "applicability": "not_applicable",
            "basis": "opening_matter",
            "checksum": "not_applicable",
            "applicability_basis": "not_applicable",
            "state": FieldState.VALID,
            "occurrence": occurrence,
        }
        | changes
    )


def _local_rows(*claims: LocalClaim) -> list[dict[str, object]]:
    """The proposed choice's rows over a file's own claims."""
    evidence: dict[str, dict[str, str | None]] = {
        claim.reference: {
            "candidate": None,
            "fact": json.dumps(claim.to_data(), sort_keys=True),
            "kind": claim.kind.value,
            "provider": None,
            "reference": claim.reference,
            "source": "local",
        }
        for claim in claims
    }
    alternatives: list[dict[str, object]] = [
        {
            "alternative_id": "proposed",
            "assessment": "proposed",
            "evidence_references": list(evidence),
        }
    ]
    contexts = _choice_contexts(
        alternatives,
        {"alternatives": alternatives, "reasons": []},
        cast("MetadataReport", None),
        {"state": "missing", "value": None},
        evidence=evidence,
    )
    return cast("list[dict[str, object]]", contexts[-1]["evidence"])


def test_a_choice_quotes_the_words_a_file_value_was_read_from() -> None:
    """Where they are and what they say (#2877)."""
    (row,) = _local_rows(_local_claim("Tor", "First published by Tor in 1990"))

    assert row["observation"] == "Publisher: Tor"
    assert row["passage"] == {
        "basis": "opening_matter",
        "text": "First published by Tor in 1990",
    }
    # The wire admits exactly this shape.
    assert _ChoiceEvidence.model_validate(row).model_dump() == row


@pytest.mark.parametrize(
    "claim",
    (
        _local_claim("Tor", "Tor"),
        _local_claim("Tor Books", "Tor Books", canonical="Tor"),
        _local_claim("T. O. R.", "\u201cT. O. R.\u201d", canonical=None),
        _local_claim("Tor", "Publisher folder: Tor", basis="path"),
        _local_claim("A summary.", "Summary: A summary.", kind=ClaimKind.DESCRIPTION),
    ),
    ids=("same", "same_as_read", "punctuation_only", "path", "description"),
)
def test_a_passage_that_says_no_more_than_its_value_is_left_out(
    claim: LocalClaim,
) -> None:
    (row,) = _local_rows(claim)
    assert "passage" not in row


def test_a_value_read_twice_keeps_one_row_and_its_first_passage() -> None:
    """The first reading may quote nothing; the row then takes the next one's
    words, and a later passage never makes a second row."""
    (row,) = _local_rows(
        _local_claim("Tor", "Tor", basis="package_metadata", occurrence=1),
        _local_claim("Tor", "Published by Tor", occurrence=2),
        _local_claim("Tor", "Tor, New York", occurrence=3),
    )
    assert row["passage"] == {"basis": "opening_matter", "text": "Published by Tor"}


@pytest.mark.parametrize(
    "fact",
    ("not json", "[]", '{"kind":"publisher","observed":"Tor"}'),
    ids=("unreadable", "not_an_object", "partial"),
)
def test_a_local_fact_that_names_no_words_is_shown_without_a_passage(
    fact: str,
) -> None:
    """An unreadable or partial fact never refuses the case it stands in."""
    assert (
        _choice_passage({"source": "local", "fact": fact, "reference": "local_1"})
        is None
    )


def test_a_source_record_is_never_quoted_as_the_owners_file() -> None:
    provider = {"basis": "opening_matter", "excerpt": "By Tor", "kind": "publisher"}
    assert (
        _choice_passage({"source": "provider_claim", "fact": json.dumps(provider)})
        is None
    )


def test_choice_contexts_state_a_series_with_its_paired_position() -> None:
    """A series name reads with its position as one row (the Cosmere case)."""
    stated = (
        (ClaimKind.SERIES, "The Cosmere"),
        (ClaimKind.SERIES_SEQUENCE, "35"),
        (ClaimKind.SERIES, "Arcanum Unbounded"),
        (ClaimKind.SERIES_SEQUENCE, "1"),
    )
    evidence, (first, second) = _series_choice_evidence(stated, stated)
    # Cited out of raw order and twice, as the owner saw it.
    cited = [first[1], first[2], first[0], first[3], *second]
    expected = ["Series: Arcanum Unbounded (1)", "Series: The Cosmere (35)"]

    assert (expected, expected) == _series_choice_observations(evidence, cited)


def test_choice_contexts_pair_a_series_with_the_position_before_it_first() -> None:
    """The domain's rule: the preceding position, else the following one."""
    evidence, (first, second) = _series_choice_evidence(
        (
            (ClaimKind.SERIES_SEQUENCE, "0.5"),
            (ClaimKind.SERIES, "The Mistborn Saga"),
            (ClaimKind.SERIES_SEQUENCE, "7"),
        ),
        ((ClaimKind.SERIES, "Elsecaller"), (ClaimKind.SERIES_SEQUENCE, "2")),
    )

    # The position after a paired name is no one's, so it keeps its own row;
    # a position never pairs across candidates.
    assert [
        "Series: The Mistborn Saga (0.5)",
        "Series position: 7",
        "Series: Elsecaller (2)",
    ] == _series_choice_observations(evidence, [*first, *second])[1]


def test_choice_contexts_keep_an_unpaired_series_or_position_alone() -> None:
    evidence, (first, second) = _series_choice_evidence(
        ((ClaimKind.SERIES, "The Cosmere"), (ClaimKind.TITLE, "Arcanum Unbounded")),
        ((ClaimKind.SERIES_SEQUENCE, "35"),),
    )

    assert [
        "Series: The Cosmere",
        "Title: Arcanum Unbounded",
        "Series position: 35",
    ] == _series_choice_observations(evidence, [*first, *second])[1]


def test_work_evidence_states_a_series_as_its_choice_cards_do() -> None:
    """The work's evidence reads a series name with its position, so Other
    source values does not repeat what a choice card already cites."""
    claims = [
        ProviderClaim(
            "provider_" + digit * 64,
            kind,
            value,
            FieldState.VALID,
            ClaimScope.WORK,
            "not_applicable",
            raw_order=order,
        )
        for order, (digit, kind, value) in enumerate(
            (("a", ClaimKind.SERIES, "Mistborn"), ("b", ClaimKind.SERIES_SEQUENCE, "1"))
        )
    ]
    name, position = (claim.reference for claim in claims)
    data = {
        "local": {"claims": []},
        "providers": [
            {
                "provider": "hardcover-main",
                "authority": "hardcover",
                "recording_lookup_candidates": [],
                "identity_refused_candidates": [],
                "audio_editions": [],
                "candidates": [
                    {
                        "identity": "candidate-1",
                        "claims": [claim.to_data() for claim in claims],
                        "evidence": [],
                    }
                ],
            }
        ],
        "identifier_evidence": [],
        "covers": [],
    }
    report = SimpleNamespace(
        audio=None,
        companion=None,
        local_claims=(),
        providers=(),
        owner_link=None,
        to_data=lambda: data,
    )
    cases = InspectCurrentReviewCase(Mock())

    def observations(provenance: list[str]) -> list[object]:
        detail = {"fields": [{"destination": "series", "provenance": provenance}]}
        with patch.object(cases, "_read", return_value=(detail, report, ())):
            items = cases.evidence("review_case_" + "c" * 64)["items"]
        assert type(items) is list
        return [item["observation"] for item in items]

    assert ["Series: Mistborn (1)"] == observations([name, position])
    # A position whose name is not listed keeps its own row.
    assert ["Series position: 1"] == observations([position])


@pytest.mark.parametrize(
    ("path", "payload"),
    (
        (
            "/api/v1/metadata-policy/automatic-safety/pause",
            {"paused": True, "extra": True},
        ),
        (
            "/api/v1/metadata-policy/automatic-safety/recover",
            {"category": None, "extra": True},
        ),
        (
            "/api/v1/metadata-policy/automatic-safety/suspend",
            {"reason": "test", "extra": True},
        ),
    ),
    ids=("pause", "recover", "suspend"),
)
def test_automatic_safety_bodies_are_closed_before_control_access(
    web: ReviewWebContext[_CloseRecordingRepository],
    path: str,
    payload: dict[str, object],
) -> None:
    login = web.login()
    headers = {**web.origin, "X-CSRF-Token": login["csrf_token"]}
    response = web.client.post(path, headers=headers, json=payload)
    assert 422 == response.status_code


def test_complete_evidence_projection_is_page_bounded_and_case_bound() -> None:
    local = [
        {
            "basis": "opening_matter",
            "kind": "title",
            "observed": f"hostile </pre><script>{index}</script>",
            "reference": f"local_{index:064x}",
        }
        for index in range(55)
    ]
    provider_evidence = {
        "kind": "edition_statement",
        "scope": "edition",
        "source_ordinal": 0,
        "value": "Second edition",
    }
    rich_reference = (
        "evidence_"
        + hashlib.sha256(
            json.dumps(
                {
                    "candidate": "candidate-1",
                    "evidence": provider_evidence,
                    "provider": "hardcover-main",
                },
                ensure_ascii=False,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
    )
    provider_claim_reference = "provider_" + "a" * 64
    sibling_claim_reference = "provider_" + "d" * 64
    identifier_reference = "provider_identifier_" + "e" * 64
    cover_reference = "provider_cover_" + "b" * 64
    data = {
        "local": {"claims": local},
        "providers": [
            {
                "provider": "hardcover-main",
                "authority": "hardcover",
                "recording_lookup_candidates": [],
                "identity_refused_candidates": [],
                "audio_editions": [],
                "candidates": [
                    {
                        "identity": "candidate-1",
                        "claims": [
                            {
                                "kind": "publisher",
                                "reference": provider_claim_reference,
                                "value": "Example Press",
                            }
                        ],
                        "evidence": [provider_evidence],
                    }
                ],
            },
            {
                "provider": "open-library-main",
                "recording_lookup_candidates": [],
                "identity_refused_candidates": [],
                "audio_editions": [],
                "authority": "open_library",
                "candidates": [
                    {
                        "identity": "candidate-2",
                        "claims": [
                            {
                                "kind": "title",
                                "reference": sibling_claim_reference,
                                "value": "Sibling candidate",
                            }
                        ],
                        "evidence": [],
                    }
                ],
            },
        ],
        "identifier_evidence": [
            {
                "candidate_identity": "candidate-2",
                "kind": "identifier_relation",
                "provider": "open-library-main",
                "reference": identifier_reference,
            }
        ],
        "covers": [
            {
                "kind": "provider",
                "provenance": {"provider": "hardcover-main"},
                "source_id": cover_reference,
                "state": "retrieved",
            }
        ],
    }
    references = {
        *(item["reference"] for item in local),
        provider_claim_reference,
        sibling_claim_reference,
        identifier_reference,
        rich_reference,
        cover_reference,
    }
    detail = {
        "fields": [
            {"destination": "title", "provenance": sorted(references)},
            {"destination": "authors", "provenance": [provider_claim_reference]},
        ],
    }
    report = SimpleNamespace(
        audio=None,
        companion=None,
        local_claims=(),
        providers=(),
        owner_link=None,
        to_data=lambda: data,
    )
    cases = InspectCurrentReviewCase(Mock())
    with patch.object(cases, "_read", return_value=(detail, report, ())):
        first = cases.evidence("review_case_" + "c" * 64, limit=50)
        second = cases.evidence(
            "review_case_" + "c" * 64,
            limit=50,
            cursor=first["next_cursor"],
        )
        with pytest.raises(ReviewWebError):
            cases.evidence(
                "review_case_" + "d" * 64,
                cursor=first["next_cursor"],
            )
        changed_detail: dict[str, Any] = {
            "fields": [{"destination": "title", "provenance": []}]
        }
        with patch.object(
            cases,
            "_read",
            return_value=(changed_detail, report, ()),
        ):
            with pytest.raises(ReviewWebError):
                cases.evidence(
                    "review_case_" + "c" * 64,
                    cursor=first["next_cursor"],
                )
        missing_detail: dict[str, Any] = {
            "fields": [
                {
                    "destination": "title",
                    "provenance": sorted(references | {"missing-lineage"}),
                }
            ]
        }
        with patch.object(cases, "_read", return_value=(missing_detail, report, ())):
            partial = cases.evidence("review_case_" + "c" * 64, limit=50)
    reopened_cases = InspectCurrentReviewCase(Mock())
    with patch.object(
        reopened_cases,
        "_read",
        return_value=(detail, report, ()),
    ):
        reopened = reopened_cases.evidence(
            "review_case_" + "c" * 64,
            limit=50,
        )

    assert first["next_cursor"] == reopened["next_cursor"]
    assert first["schema_version"] == REVIEW_CASE_EVIDENCE_SCHEMA
    assert first["missing_lineage_count"] == 0
    assert first["source_ledger"] == []
    assert partial["missing_lineage_count"] == 1
    assert len(partial["items"]) == 50
    assert len(first["items"]) == 50
    assert len(second["items"]) == 10
    assert second["next_cursor"] is None
    items = cast(list[Any], first["items"]) + cast(list[Any], second["items"])
    assert all(
        set(item) == {"destinations", "language", "observation", "role", "source"}
        for item in items
    )
    shared = next(item for item in items if "Example Press" in item["observation"])
    assert shared["destinations"] == ["authors", "title"]
    assert {item["source"] for item in items} >= {
        "Hardcover",
        "Opening pages",
        "Open Library",
    }
    assert all(len(item["observation"]) <= 188 for item in items)
    hostile = next(
        item for item in items if "hostile </pre><script>" in item["observation"]
    )
    assert hostile["role"] == "local_presence"
    assert not any(
        reference in json.dumps(items, ensure_ascii=False) for reference in references
    )


@pytest.mark.parametrize(
    "mismatch",
    [
        None,
        "missing",
        "review_case_id",
        "report_id",
        "proposal_set_id",
        "target_fingerprint",
        "proposal_id",
        "candidate_id",
    ],
)
def test_automatic_history_values_require_an_exact_decision_identity(
    tmp_path, mismatch
) -> None:
    from dataclasses import asdict, replace

    from mechanical_librarian.domain.automatic_decision import AutomaticDecision
    from tests.support.description_advice import _prepared

    repository, _store, binding, _candidate, automatic = _prepared(
        tmp_path, automatic=False
    )
    cases = InspectCurrentReviewCase(repository)
    detail, report, snapshot, citations = cases._read_cited(binding.review_case_id, 50)
    event = next(
        value
        for value in snapshot.history
        if value.get("decision_id") == automatic.decision_id
    )
    other = {**event, "decision_id": "automatic_decision_" + "b" * 64, "occurred_at": 0}
    documents = snapshot.decision_documents
    if mismatch is not None:
        documents = tuple(
            value
            for value in documents
            if json.loads(value)["decision_id"] != automatic.decision_id
        )
        if mismatch != "missing":
            values = asdict(automatic)
            for key in ("decision_id", "idempotency_digest"):
                values.pop(key)
            prefix = {
                "review_case_id": "review_case_",
                "report_id": "report_",
                "proposal_set_id": "proposal_set_",
                "proposal_id": "review_proposal_",
                "target_fingerprint": "",
                "candidate_id": "alternative_",
            }[mismatch]
            values[mismatch] = prefix + "f" * 64
            if mismatch == "candidate_id":
                values["outcome"] = "candidate"
            changed = AutomaticDecision.create(**values)
            documents += (changed.to_json(),)
            event = {**event, "decision_id": changed.decision_id}
    snapshot = replace(snapshot, decision_documents=documents, history=(event, other))
    with patch.object(
        cases, "_read_cited", return_value=(detail, report, snapshot, citations)
    ):
        history = cases.history(binding.review_case_id)
    expected = (
        {"kind": "text", "value": "Existing description."} if mismatch is None else None
    )
    assert history["schema_version"] == REVIEW_CASE_HISTORY_SCHEMA
    assert history["items"][0]["previous_value"] == expected
    assert history["items"][0]["selected_value"] == expected
    assert history["items"][1]["previous_value"] is None
    assert history["items"][1]["selected_value"] is None
    repository.close()


def test_choice_projection_is_bounded_and_never_leaks_unknown_provider_names() -> None:
    observation, language = _choice_observation(
        {
            "fact": json.dumps(
                {
                    "kind": "title\x00private",
                    "value": "\x00" + "hostile-value" * 40,
                }
            ),
            "provider": "private-connection-name",
            "source": "provider_claim",
        }
    )
    assert language is None
    assert len(observation) <= 188
    assert "\x00" not in observation
    assert "private" not in observation
    assert observation.startswith("Metadata: ")
    assert (
        _choice_source_label(
            {
                "fact": "{}",
                "provider": "private-connection-name",
                "source": "provider_claim",
            }
        )
        == "Unnamed source"
    )
    # A choice names its known sources once each, never a local record or an
    # unnamed provider, and says nothing when no source is known (#1519).
    assert (
        _choice_rationale(
            [
                {"role": "external_corroboration", "source": "Open Library"},
                {"role": "external_corroboration", "source": "Hardcover"},
                {"role": "external_observation", "source": "Open Library"},
                {"role": "local_presence", "source": "EPUB metadata"},
                {
                    "role": "external_observation",
                    "source": "Unnamed source",
                },
            ]
        )
        == "Hardcover, Open Library"
    )
    assert _choice_rationale([]) == ""
    assert (
        _choice_rationale([{"role": "local_presence", "source": "EPUB metadata"}]) == ""
    )
    assert _current_value_present("Present title")
    assert _current_value_present(["Ada Example"])
    assert _current_value_present("2024-01-01")
    assert not _current_value_present(None)
    assert not _current_value_present("")
    assert not _current_value_present([])


def test_provider_comparison_notices_never_create_a_permanent_case_banner(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    source = _report()
    report = MetadataReport.create(
        target=source.target,
        file=source.file,
        local_claims=source.local_claims,
        local_reasons=source.local_reasons,
        providers=(
            ProviderObservation(
                "hardcover-main", ProviderStatus.DISABLED, authority="hardcover"
            ),
            ProviderObservation(
                "open-library-main", ProviderStatus.NO_MATCH, authority="open_library"
            ),
            ProviderObservation("private-connection", ProviderStatus.UNAVAILABLE),
        ),
    )
    # Provider outcomes remain in the source/choice disclosure. They do not
    # turn a terminal outcome into a permanent case-level warning.
    assert _provider_comparison_notices(report) == []
    affected_case = ReviewCase.create(evaluate_report(report), report)
    projected = InspectCurrentReviewCase(
        FakeReviewRepository(affected_case, report)
    ).run(affected_case.review_case_id)
    assert _provider_comparison_notices(report) == projected["comparison_notices"]
    unaffected = InspectCurrentReviewCase(web.repository).run(web.case.review_case_id)
    assert [] == unaffected["comparison_notices"]
    assert "Google Books" == provider_label("google_books")
    assert "Unnamed source" == provider_label(None)
    for spoofed_name in (
        "google-books-private-instance",
        "open-library-owner-home",
    ):
        spoofed = MetadataReport.create(
            target=source.target,
            file=source.file,
            local_claims=source.local_claims,
            local_reasons=source.local_reasons,
            providers=(
                ProviderObservation(
                    spoofed_name,
                    ProviderStatus.UNAVAILABLE,
                ),
            ),
        )
        assert _provider_comparison_notices(spoofed) == []


def test_choice_limitations_leave_multi_alternative_global_reasons_field_scoped() -> (
    None
):
    first = {"alternative_id": "alternative-a"}
    result: dict[str, Any] = {
        "alternatives": [first, {"alternative_id": "alternative-b"}],
        "reasons": ["competing_evidence"],
    }
    assert [] == _choice_limitations(first, result)
    assert "competing_evidence" in result["reasons"]


def test_choice_limitations_attach_only_single_exact_choice_reason() -> None:
    alternative = {"alternative_id": "alternative-a"}
    result = {
        "alternatives": [alternative],
        "reasons": ["insufficient_independent_corroboration"],
    }
    assert ["insufficient_independent_corroboration"] == _choice_limitations(
        alternative, result
    )
    assert [] == _choice_limitations({"alternative_id": "alternative-b"}, result)


def test_choice_limitations_do_not_invent_provider_terminal_attribution() -> None:
    alternative = {"alternative_id": "alternative-a"}
    result = {
        "alternatives": [alternative],
        "reasons": ["provider_no_match", "provider_unavailable"],
    }
    assert [] == _choice_limitations(alternative, result)


def test_attention_first_library_lenses_queue_and_cursor_binding(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    providers = tuple(
        _proposal_provider(
            name,
            f"{name}-edition",
            (
                _proposal_claim(
                    name,
                    f"{name}-edition",
                    ClaimKind.TITLE,
                    "Corrected title",
                    scope=ClaimScope.WORK,
                ),
            ),
            authority=authority,
        )
        for name, authority in (
            ("hardcover_primary", "hardcover"),
            ("open_library_primary", "open_library"),
        )
    )
    automatic_report = _proposal_report(providers=providers)
    automatic_case = ReviewCase.create(
        evaluate_report(automatic_report), automatic_report
    )
    web.repository.browse_cases.append((automatic_case, automatic_report))
    web.login()

    attention_first = web.client.get("/api/v1/library?limit=1")
    assert attention_first.status_code == 200, attention_first.text
    body = attention_first.json()
    assert body["counts"] == {
        "all": 2,
        "needs_attention": 1,
        "no_attention_needed": 1,
        "not_matched": 0,
        "preparation_failed": 0,
        "flagged": 0,
        "new": 0,
    }
    assert len(body["items"]) == 1
    assert body["items"][0]["attention_state"] == "needs_attention"
    assert body["next_cursor"] is None

    all_first = web.client.get("/api/v1/library?lens=all&limit=1")
    cursor = all_first.json()["next_cursor"]
    assert cursor is not None
    all_second = web.client.get(f"/api/v1/library?lens=all&limit=1&cursor={cursor}")
    assert all_second.status_code == 200
    assert all_second.json()["items"][0]["attention_state"] == "no_attention_needed"
    rebound = web.client.get(
        f"/api/v1/library?lens=all&q=other&limit=1&cursor={cursor}"
    )
    assert rebound.status_code == 400

    no_attention = web.client.get("/api/v1/library?lens=no_attention_needed")
    assert len(no_attention.json()["items"]) == 1
    assert (
        no_attention.json()["items"][0]["review_case_id"]
        == automatic_case.review_case_id
    )
    queue = web.client.get("/api/v1/attention")
    assert queue.status_code == 200
    assert queue.json()["total"] == 1
    assert len(queue.json()["items"]) == 1
    assert queue.json()["items"][0]["destination"] == "title"
    assert queue.json()["items"][0]["work_attention_count"] == 1
    assert "?field=title" in queue.json()["items"][0]["detail_url"]
    assert automatic_case.review_case_id not in json.dumps(queue.json())

    assert web.client.get("/library").status_code == 200


def test_complete_library_includes_current_report_without_review_lineage(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    current = _report(title="In-progress report", actionable=False)
    web.repository.browse_without_cases.append(current)
    web.login()

    response = web.client.get("/api/v1/library?lens=all&q=In-progress")

    assert response.status_code == 200, response.text
    # A local-only report carries no provider evidence, so it is not matched.
    assert response.json()["counts"] == {
        "all": 1,
        "needs_attention": 0,
        "no_attention_needed": 0,
        "not_matched": 1,
        "preparation_failed": 0,
        "flagged": 0,
        "new": 0,
    }
    item = response.json()["items"][0]
    assert item["review_case_id"] is None
    # No case to open, but the evidence is still addressable: the row points at
    # the report it stands for rather than at nothing, and says which of the
    # two it is rather than leaving a reader to guess from the URL's shape.
    assert (
        item["detail_url"]
        == "/api/v1/library/report?connection=primary&library=ebooks&item=item-1"
    )
    assert item["detail_kind"] == "report"
    assert item["work_id"].startswith("library_work_")
    assert item["attention_state"] == "not_matched"
    assert item["summary"]["state"] == "not_matched_no_match"
    assert item["dispositions"] == []


def test_library_reads_the_three_trailing_columns_its_row_declares(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    """`suspended`, `shadow_abstention` and `terminal` reach the reader.

    `ReviewLibrarySnapshot.rows` declares eight columns and the double
    emitted five, so `library()` padded the last three with `()` and `None`
    behind four `len(row)` guards. Every assertion below therefore held on
    padding the reader invented rather than on anything a repository said
    (#711). The two works carry different values for each column, so an
    answer that collapsed back to a constant fails here.
    """
    base = web.repository.report
    successor = MetadataReport.create(
        target=TargetFacts("primary", "ebooks", "item-2", base.target.fields),
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=(),
    )
    successor_case = ReviewCase.create(evaluate_report(successor), successor)
    web.repository.browse_cases.append((successor_case, successor))
    web.repository.library_suspensions[web.case.review_case_id] = ("title",)
    web.repository.library_shadow_abstentions[successor_case.review_case_id] = (
        "subtitle",
    )
    web.repository.library_automatic_attention[successor_case.review_case_id] = (
        "series",
    )
    web.repository.library_attention_counts[web.case.review_case_id] = 0
    web.repository.library_attention_counts[successor_case.review_case_id] = 3
    web.repository.library_terminal_documents["item-2"] = json.dumps(
        {
            "attempt": 2,
            "connection": "primary",
            "failure_root": None,
            "item": "item-2",
            "lane": "projection",
            "library": "ebooks",
            "recovery_attempt": 1,
            "schema_version": "review-terminal-work-v1",
            "status": "projection",
            "work_id": "review_work_" + "c" * 64,
        }
    )
    web.login()

    response = web.client.get("/api/v1/library?lens=all&limit=10")

    assert response.status_code == 200, response.text
    items = {item["item"]: item for item in response.json()["items"]}
    assert {"item-1", "item-2"} == set(items)
    # `title` is the one field this fixture leaves unresolved. Suspending it
    # on the first work retires its attention; on the second work an abstained
    # `subtitle` and a safety-suspended `series` each add one that no proposal
    # asks for. The eighth column is the persisted authoritative count.
    assert items["item-1"]["attention_count"] == 0
    assert items["item-1"]["attention_state"] == "no_attention_needed"
    assert items["item-2"]["attention_count"] == 3
    assert items["item-2"]["attention_state"] == "needs_attention"
    assert items["item-2"]["preparation"] is not None
    assert items["item-2"]["preparation"]["stage"] == "projection"
    assert items["item-2"]["preparation"]["status"] == "projection"
    assert items["item-1"]["preparation"] is None


def test_row_projection_refuses_every_document_the_parsers_cannot_read() -> None:
    """Every unreadable stored document is `unavailable`, surrogates included.

    `MetadataReport.from_json` used to run its length guard outside the
    block converting `UnicodeError`, so a row holding an unpaired surrogate
    escaped it as `UnicodeEncodeError` and neither handler here could
    narrow to the parser's declared type. The guard now sits under that
    boundary, so both handlers match `ReportValueError` and refuse the row
    rather than admitting every `ValueError` this projection can raise
    (#698).
    """
    report = _report()
    case = ReviewCase.create(evaluate_report(report), report)
    surrogate = '{"a": "\ud800"}'

    # The fix: the surrogate now reaches both handlers as the parser's one
    # declared refusal rather than as a raw codec fault.
    with pytest.raises(ReportValueError):
        MetadataReport.from_json(surrogate)

    for document in ("{not a report}", surrogate):
        with pytest.raises(ReviewWebError) as raised:
            _library_item(None, document, ())
        assert raised.value.code == "unavailable"
        with pytest.raises(ReviewWebError) as raised:
            _case_and_report(case.to_json(), document)
        assert raised.value.code == "unavailable"

    with pytest.raises(ReviewWebError) as raised:
        _case_and_report(case.to_json(), report.to_json()[:-1])
    assert raised.value.code == "unavailable"

    # Both handlers let a fault in the projection itself past. They catch only
    # the bounded readers' declared refusal, not arbitrary faults.
    fault = RuntimeError("projection is broken")
    with patch.object(TargetFacts, "from_data", side_effect=fault):
        with pytest.raises(RuntimeError) as surfaced:
            _case_and_report(case.to_json(), report.to_json())
        assert surfaced.value is fault
        with pytest.raises(RuntimeError) as surfaced:
            _library_item(case.to_json(), report.to_json(), ())
        assert surfaced.value is fault


def test_attention_cursor_keeps_the_complete_work_field_count(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    report = _bibliographic_report(
        current_title="Mistborn Secret History",
        providers=(
            _bibliographic_source(
                "catalogue",
                "edition-1",
                titles=(),
                series="Mistborn",
            ),
        ),
    )
    case = ReviewCase.create(evaluate_report(report), report)
    web.repository.browse_cases = [(case, report)]
    web.login()

    first = web.client.get("/api/v1/attention?limit=1")
    assert first.status_code == 200, first.text
    assert first.json()["items"][0]["work_attention_count"] == 3
    cursor = first.json()["next_cursor"]
    assert cursor is not None
    second = web.client.get(f"/api/v1/attention?limit=1&cursor={cursor}")
    assert second.status_code == 200, second.text
    assert second.json()["items"][0]["work_attention_count"] == 3


def test_attention_reads_the_automatic_outcome_and_cause_columns(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    """The queue retains automatic precedence in the seven-column contract.

    The reader consumed the last two positionally behind `len(row)`
    guards, so a store that stopped at four columns produced a plain
    "needs your choice" queue with no failure anywhere (#703).
    """
    report = _bibliographic_report(
        current_title="Mistborn Secret History",
        providers=(
            _bibliographic_source(
                "catalogue",
                "edition-1",
                titles=(),
                series="Mistborn",
            ),
        ),
    )
    case = ReviewCase.create(evaluate_report(report), report)
    web.repository.browse_cases = [(case, report)]
    web.repository.attention_causes["title"] = "automatic_safety_suspended"
    web.repository.attention_dispositions["series"] = "abstention"
    web.login()

    response = web.client.get("/api/v1/attention?limit=10")

    assert response.status_code == 200, response.text
    reasons = {
        item["destination"]: item["classification_reason"]
        for item in response.json()["items"]
    }
    assert reasons["title"] == "Automatic is paused, so this field needs your choice."
    # An abstention and a row with neither column read the same sentence, so
    # only the title row proves the reader read a column rather than a
    # constant the double always emits.
    assert reasons["series"] == "This field needs your choice."
    assert reasons["subtitle"] == "This field needs your choice."


def test_retained_policy_attention_fact_reaches_detail_and_attention(web):
    from tests.support.proposal_evidence import retained_decoration_report

    report = retained_decoration_report("subtitle")
    case = ReviewCase.create(evaluate_report(report), report)
    web.repository.case = case
    web.repository.report = report
    web.repository.browse_cases = [(case, report)]
    web.repository.policy_attention_destinations = ("title", "subtitle")
    web.login()
    detail = web.client.get(f"/api/v1/review-cases/{case.review_case_id}")
    assert detail.status_code == 200, detail.text
    fields = {field["destination"]: field for field in detail.json()["fields"]}
    assert fields["subtitle"]["classification"] == "needs_attention"
    assert fields["subtitle"]["editable"] is True
    attention = web.client.get("/api/v1/attention?limit=10")
    assert attention.status_code == 200, attention.text
    assert {"title", "subtitle"} <= {
        item["destination"] for item in attention.json()["items"]
    }


def test_epub_inventory_and_attention_omit_narrator_and_explicit() -> None:
    report = _proposal_report()
    case = ReviewCase.create(evaluate_report(report), report)
    assert {
        destination: _field_inventory_role(
            "needs_attention", destination, report.file.format, [], False
        )
        for destination in ("narrators", "explicit")
    } == {"narrators": "omitted", "explicit": "omitted"}
    assert all(
        _attention_item(case, report, destination, 1) is None
        for destination in ("narrators", "explicit")
    )


def test_cursor_encoder_never_emits_an_unreachable_offset() -> None:
    boundary = _encode_cursor(100_000, "library", "all", None)
    assert _decode_cursor(boundary, "library", "all", None) == 100_000
    with pytest.raises(ReviewWebError):
        _encode_cursor(100_001, "library", "all", None)
    with pytest.raises(ReviewWebError):
        _encode_cursor(True, "library", "all", None)


def test_large_library_payload_and_dom_inputs_remain_page_bounded(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    web.repository.browse_cases = [
        (web.case, web.repository.report) for _ in range(2_001)
    ]
    web.login()
    library = web.client.get("/api/v1/library?lens=all&limit=50")
    assert library.status_code == 200, library.text
    assert len(library.json()["items"]) == 50
    assert library.json()["next_cursor"] is not None
    assert len(library.content) < 100_000
    attention = web.client.get("/api/v1/attention?limit=50")
    assert len(attention.json()["items"]) == 50
    assert attention.json()["next_cursor"] is not None
    assert len(attention.content) < 100_000


def _decide(web: ReviewWebContext[_CloseRecordingRepository]) -> str:
    """Record one owner decision through the exact-case command."""
    login = web.login()
    detail = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}").json()
    field = detail["fields"][0]
    recorded = web.client.post(
        f"/api/v1/review-cases/{web.case.review_case_id}/decisions",
        headers={
            **web.origin,
            "X-CSRF-Token": str(login["csrf_token"]),
            "Idempotency-Key": "revisable-decision-0001",
        },
        json={
            "destination": field["destination"],
            "outcome": "accept",
            "proposal_id": field["proposal_id"],
            "selected_value": field["proposed_values"][0],
            "target_fingerprint": field["target_fingerprint"],
            "offered_alternatives_digest": field["offer_digest"],
        },
    )
    assert recorded.status_code == 200, recorded.text
    return str(field["destination"])


def test_a_recorded_decision_stays_revisable_until_its_effect_leaves_reversible_states(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    destination = _decide(web)
    revisable = next(
        field
        for field in web.client.get(
            f"/api/v1/review-cases/{web.case.review_case_id}"
        ).json()["fields"]
        if field["destination"] == destination
    )
    assert revisable["classification"] == "human_recorded"
    assert revisable["needs_attention"] is False
    # Editability is what lets the surface show every eligible option again and
    # mark the recorded one, and the store would accept the change.
    assert revisable["editable"] is True
    assert "You can change it here." in revisable["classification_reason"]

    web.repository.override_blocked_destinations = (destination,)
    advanced = next(
        field
        for field in web.client.get(
            f"/api/v1/review-cases/{web.case.review_case_id}"
        ).json()["fields"]
        if field["destination"] == destination
    )
    assert advanced["classification"] == "human_recorded"
    assert advanced["editable"] is False
    # In-flight authority is temporary: a settled reversible scalar effect is
    # voluntarily revisitable again.
    assert "cannot be changed yet" in advanced["classification_reason"]


def test_one_decision_and_its_exact_case_read_never_project_the_whole_library(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    projections: list[str] = []
    for name in ("read_review_library", "read_review_attention"):
        original = getattr(web.repository, name)

        def record(*arguments: object, _name: str = name, _original: Any = original):
            projections.append(_name)
            return _original(*arguments)

        setattr(web.repository, name, record)

    _decide(web)
    detail = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}").json()
    # Next-field authority is available from the exact case alone.
    assert projections == []
    assert any(field["needs_attention"] for field in detail["fields"]) or all(
        field["classification"] != "needs_attention" for field in detail["fields"]
    )

    # The counter is real: the Library lens does reach the projection it is for.
    assert web.client.get("/api/v1/library?lens=all&limit=5").status_code == 200
    assert web.client.get("/api/v1/attention?limit=5").status_code == 200
    assert projections == ["read_review_library", "read_review_attention"]


@pytest.mark.parametrize("consented", (False, True))
def test_case_detail_reports_write_consent_it_never_asked_the_read_model_for(
    web: ReviewWebContext[_CloseRecordingRepository], consented: bool
) -> None:
    """The surface's reassurance copy needs the truth, and reads cannot know it.

    A read model has no write authority and must not acquire one. The
    composition root stamps what the applier's own consent says, so a recorded
    decision can be described as "nothing is written yet" or as "applying
    began when you decided it" without either being a guess.
    """
    application = FakeActivityApplication()
    application.writes_consented = consented
    web.client.close()
    web.client = TestClient(
        create_transport_test_app(
            web.repository,
            ReviewWebConfiguration(
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
                canonical_origin="https://review.test",
                owner_password_hash_file=str(web.hash_path),
                session_lifetime_seconds=600,
            ),
            clock=lambda: web.now,
            field_application=application,
        ),
        base_url="https://review.test",
    )
    web.login()
    detail = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["writes_consented"] is consented


@pytest.mark.parametrize(
    ("kind", "value", "expected", "language"),
    (
        (
            "contributor",
            "Recorded Narrator",
            "Narration credit: Recorded Narrator",
            None,
        ),
        ("duration", "43200.000", "Running time: 12 h", None),
        ("performance_type", "unabridged", "Performance: unabridged", None),
        # Named as the Library names them, never as "Metadata" (#1286 X7).
        ("creator", "Ada Example", "Author: Ada Example", None),
        # Only a language row states a language the browser names (#1802).
        ("language", "en", "Language: en", "en"),
        ("authors", "Ada Example", "Author: Ada Example", None),
    ),
)
def test_audio_observations_are_labelled_for_the_owner(
    kind: str, value: str, expected: str, language: str | None
) -> None:
    assert _choice_observation(
        {
            "fact": json.dumps({"kind": kind, "value": value}),
            "provider": None,
            "source": "local_claim",
        }
    ) == (expected, language)


def test_every_claim_kind_is_named_as_the_library_names_it() -> None:
    """No claim kind reads as the bare word "Metadata" on the evidence page."""
    named = {
        kind: _choice_observation(
            {
                "fact": json.dumps(
                    {"kind": kind.value, "role": "translator", "value": "x"}
                ),
                "provider": None,
                "source": "local_claim",
            }
        )[0]
        for kind in ClaimKind
    }
    assert not [kind for kind, text in named.items() if text.startswith("Metadata")]
    assert named[ClaimKind.CONTRIBUTOR] == "Contributor: x"


def _recorded_audiobook() -> MetadataReport:
    """Build one audiobook report the way the isolated inspector builds it.

    `interpret` is the same pure grammar the inspection child runs, fed a
    recorded ffprobe document rather than a probe, so the claims this report
    carries are the ones a real m4b produces and not a hand-written imitation
    of them.
    """
    interpretation = interpret(
        json.dumps(
            {
                "chapters": [
                    {
                        "start_time": "0.000",
                        "end_time": "1800.000",
                        "tags": {"title": "Chapter One"},
                    }
                ],
                "format": {
                    "duration": "43200.000000",
                    "format_name": "mov,mp4,m4a,3gp,3g2,mj2",
                    "tags": {"PERFORMANCETYPE": "unabridged"},
                },
                "streams": [
                    {
                        "codec_type": "audio",
                        "codec_name": "aac",
                        "tags": {"language": "eng"},
                    },
                    {
                        "codec_type": "video",
                        "codec_name": "mjpeg",
                        "disposition": {"attached_pic": 1},
                    },
                ],
            }
        ),
        (
            AudioSidecar(
                AudioEvidenceSurface.SIDECAR_LIBATION,
                "book.metadata.json",
                json.dumps(
                    {
                        "asin": "B0CW1KL2QD",
                        "narrators": [{"name": "Recorded Narrator"}],
                        "publisherSummary": "A recorded summary.",
                        "series": [{"title": "Synthetic Series", "sequence": "3"}],
                        "title": "Recorded work",
                    }
                ),
            ),
        ),
        AudioPathContext("book.m4b"),
        Fingerprint("sha256", SchemaVersion("local-file-v1"), "a" * 64),
        AudioInspectionLimits(),
    )
    claims = tuple(
        LocalClaim.create(
            kind=ClaimKind(fact.field.value),
            observed=fact.observed_value,
            canonical=fact.canonical_value,
            excerpt=fact.supporting_context,
            applicability="not_applicable",
            basis=fact.basis,
            checksum="not_applicable",
            applicability_basis="not_applicable",
            state=FieldState(fact.state),
            role=fact.role,
            occurrence=occurrence,
        )
        for occurrence, fact in enumerate(
            (
                *interpretation.facts,
                *(fact for value in interpretation.sidecars for fact in value.facts),
            ),
            1,
        )
    )
    return MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", "item-9", default_target_fields("Recorded work")
        ),
        file=FileFacts(0, "a" * 64, "b" * 64, "m4b"),
        local_claims=claims,
        local_reasons=tuple(
            sorted({f"{claim.basis}_{claim.kind.value}" for claim in claims})
        )
        or ("no_local_audio_claims",),
        providers=(),
        audio=AudioFacts(
            interpretation.chapters,
            interpretation.chapters_truncated,
            interpretation.embedded_cover,
            chapter_rows_omitted=interpretation.chapter_rows_omitted,
            tracks=(AudioTrackDigest(1, "c" * 64, "b" * 64, "m4b", "book.m4b"),),
        ),
    )


def test_an_audiobooks_recorded_evidence_is_reachable_from_the_library(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """The owner can get from the listing to what the inspection recorded.

    An audiobook acquires no review case, so its row carried no address and
    every field the F43 inspection wrote -- ASIN, narrator, series, duration,
    performance type, language, description, chapters, cover presence -- was
    recorded, retained and unreachable.  This walks the only route an owner
    has: the listing, the address it hands back, and the document behind it.
    """
    web.repository.browse_without_cases.append(_recorded_audiobook())
    web.login()

    listing = web.client.get("/api/v1/library?lens=all&q=Recorded work")
    assert listing.status_code == 200, listing.text
    item = next(value for value in listing.json()["items"] if value["item"] == "item-9")
    assert item["review_case_id"] is None

    detail = web.client.get(cast(str, item["detail_url"]))

    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["schema_version"] == REVIEW_REPORT_DETAIL_SCHEMA
    assert (body["connection"], body["library"], body["item"]) == (
        "primary",
        "ebooks",
        "item-9",
    )
    assert body["media_kind"] == "m4b"
    evidence = {
        (value["kind"], value["role"], value["value"], value["state"])
        for value in body["evidence"]
    }
    assert {
        ("asin", None, "B0CW1KL2QD", "valid"),
        ("contributor", "narrator", "Recorded Narrator", "valid"),
        ("description", None, "A recorded summary.", "valid"),
        ("duration", None, "43200.000", "valid"),
        ("language", None, "eng", "valid"),
        ("performance_type", None, "unabridged", "valid"),
        ("series_sequence", None, "3", "valid"),
    } <= evidence
    # Each value quotes the tag or entry it was read from; a description is
    # its own passage, and a running time says no more than itself (#2877).
    assert all("excerpt" not in value for value in body["evidence"])
    assert {value["kind"]: value["passage"] for value in body["evidence"]} == {
        "asin": "asin: B0CW1KL2QD",
        "contributor": "narrators: Recorded Narrator",
        "description": None,
        "duration": None,
        "language": "language: eng",
        "performance_type": "performancetype: unabridged",
        "series_sequence": "series: 3",
    }
    # Every claim states where it came from and what the extraction made of
    # it, so the owner reads evidence rather than an assertion -- and a
    # malformed or oversized claim cannot render as a sound one.
    assert all(value["basis"] for value in body["evidence"])
    assert body["evidence_truncated"] is False
    assert body["chapters"] == [
        {
            "end_milliseconds": 1_800_000,
            "ordinal": 1,
            "start_milliseconds": 0,
            "title": "Chapter One",
        }
    ]
    assert body["chapters_truncated"] is False
    # Presence and its surface, and deliberately no bytes.
    assert body["embedded_cover"] == {
        "present": True,
        "surface": "container_stream",
    }
    # A recording with nothing wrong with it states nothing: the section is
    # present and empty rather than absent, so the owner reads a checked
    # silence rather than a missing surface.
    assert body["media_health"] == []


def test_a_recordings_media_health_reaches_the_owner_with_its_bound(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """The derived section on the wire, in the one closed shape both surfaces use.

    This item carries its own ASIN, so the per-ASIN answer keeps the running
    time it stated and the derivation has two sides to compare. What the owner
    reads is the statement, what it was read from, and the rule it broke.
    """
    web.repository.browse_without_cases.append(
        asserted_asin_report(
            provider_duration="72000.000",
            local_asin="B0SYNE7P1K",
            library="ebooks",
            item="item-10",
        )
    )
    web.login()

    response = web.client.get(
        "/api/v1/library/report?connection=primary&library=ebooks&item=item-10"
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["schema_version"] == REVIEW_REPORT_DETAIL_SCHEMA
    assert len(body["media_health"]) == 1
    stated = body["media_health"][0]
    assert stated["kind"] == "runtime_short_of_provider"
    assert (
        stated["bound"]
        == (AUDIO_HEALTH_BOUNDS[AudioHealthKind.RUNTIME_SHORT_OF_PROVIDER])
    )
    assert stated["observed"] == (
        "16 h 11 min of local audio, 3 h 49 min shorter than this edition"
    )
    assert stated["expected"] == "20 h stated by this edition"
    assert stated["cited"][-1] == "audible-product-B0SYNE7P1K"
    assert stated["tracks"] == []


def test_an_audiobook_case_states_its_media_health_beside_its_fields() -> None:
    """The surface Library opens for an admitted audiobook carries the section.

    An audiobook whose identity was admitted acquires a review case, so its row
    opens `/review/<id>` and never the recorded-evidence view. Deriving the
    section only there would have hidden it from exactly the items it was built
    for, and it is read from the same retained report the fields beside it were
    read from rather than from a second source.
    """
    report = admitted_audiobook_report(
        chapters=(
            AudioChapter(1, 0, 100_000, "One"),
            AudioChapter(2, 100_000, 300_000, "Two"),
        )
    )
    case = ReviewCase.create(evaluate_report(report), report)

    detail = InspectCurrentReviewCase(FakeReviewRepository(case, report)).run(
        case.review_case_id
    )

    stated = cast(list[dict[str, Any]], detail["media_health"])
    assert [value["kind"] for value in stated] == ["chapter_structure_mismatch"]
    assert stated[0]["cited"] == ["single_file", "audible-product-B0SYNE7P1K"]
    assert (
        stated[0]["bound"]
        == (AUDIO_HEALTH_BOUNDS[AudioHealthKind.CHAPTER_STRUCTURE_MISMATCH])
    )
    # A recording with nothing wrong with it states a present and empty
    # section rather than an absent member, so a reader can tell a checked
    # silence from a surface that was never asked.
    silent = admitted_audiobook_report()
    silent_case = ReviewCase.create(evaluate_report(silent), silent)

    assert (
        InspectCurrentReviewCase(FakeReviewRepository(silent_case, silent)).run(
            silent_case.review_case_id
        )["media_health"]
        == []
    )


def test_the_kinds_awaiting_the_owners_qualification_are_named() -> None:
    assert {kind.value for kind in AWAITING_OWNER_QUALIFICATION} == {
        "runtime_longer_than_every_edition",
        "runtime_short_of_every_edition",
        "chapter_titles_positional",
        "chapters_absent",
        "track_sequence_disorder",
        "track_sequence_gap",
    }


def _short_of_the_edition(library: str, item: str) -> MetadataReport:
    return asserted_asin_report(
        provider_duration="72000.000",
        local_asin="B0SYNE7P1K",
        library=library,
        item=item,
    )


@pytest.mark.parametrize(
    ("build", "held", "shown"),
    (
        (
            numbered_audiobook_report,
            {"track_sequence_gap", "track_sequence_disorder"},
            "container_unexpected",
        ),
        (
            _short_of_the_edition,
            {"runtime_short_of_every_edition"},
            "runtime_short_of_provider",
        ),
        (
            per_file_audiobook_report,
            {"chapter_titles_positional"},
            "chapter_structure_mismatch",
        ),
        (
            one_chapter_audiobook_report,
            {"chapters_absent"},
            "chapter_structure_mismatch",
        ),
    ),
    ids=("track_sequence", "running_time", "chapter_titles", "one_chapter"),
)
def test_the_kinds_awaiting_qualification_are_held_out_of_a_works_media_health(
    web: ReviewWebContext[FakeReviewRepository],
    build: Callable[..., MetadataReport],
    held: set[str],
    shown: str,
) -> None:
    """Until their owner-run qualification passes, a work never states them.

    The derivation still states them, so the file-health listing that reads it
    keeps them; only the work's own section, on both surfaces that carry it,
    leaves them out.
    """
    recorded = build(library="ebooks", item="item-11")
    assert {value.kind.value for value in derive_audio_health(recorded)} == {
        *held,
        shown,
    }
    web.repository.browse_without_cases[:] = [recorded]
    web.login()

    response = web.client.get(
        "/api/v1/library/report?connection=primary&library=ebooks&item=item-11"
    )

    assert response.status_code == 200, response.text
    assert [value["kind"] for value in response.json()["media_health"]] == [shown]
    report = build(library="audio", item="item-1")
    case = ReviewCase.create(evaluate_report(report), report)
    detail = InspectCurrentReviewCase(FakeReviewRepository(case, report)).run(
        case.review_case_id
    )
    assert [
        value["kind"] for value in cast(list[dict[str, Any]], detail["media_health"])
    ] == [shown]


def test_the_field_classification_wire_vocabulary_is_the_domain_vocabulary(
    tmp_path,
) -> None:
    """The wire states exactly the classifications the domain can produce.

    The response model reads the domain's own vocabulary rather than a copy,
    so a new state, such as a recording's optional choice (#1249), reaches the
    generated OpenAPI and the browser's types with it, and nothing else does.
    """
    from contextlib import closing

    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from tests.support.audiobook_reports import publish_audiobook_preview

    published = _ReviewField.model_json_schema()["properties"]["classification"]
    assert set(published["enum"]) == set(get_args(ReviewFieldState))
    with closing(open_repository(tmp_path / "application.sqlite3")) as repository:
        case_id, _ = publish_audiobook_preview(
            repository, admitted_audiobook_report(), ("isbn_form",)
        )
        detail = InspectCurrentReviewCase(repository).run(case_id)
    # The application layer adds the field's effect capability on the way out.
    asin = {
        **next(f for f in detail["fields"] if f["destination"] == "asin"),
        "effect_capability": "unavailable",
    }

    assert _ReviewField.model_validate(asin).classification == "owner_choosable"
    with pytest.raises(ValidationError):
        _ReviewField.model_validate({**asin, "classification": "queued"})


def test_the_media_health_wire_vocabulary_is_the_closed_domain_vocabulary() -> None:
    """The wire admits the kinds the domain states, and nothing else.

    A bounded string would let a build widen the vocabulary without the client
    ever being told, so the response model closes it and this pins the two sets
    equal -- including in the generated OpenAPI, which is what the frontend's
    types and any other reader are built from.
    """
    observation = {
        "bound": AUDIO_HEALTH_BOUNDS[AudioHealthKind.MEDIA_UNREADABLE],
        "cited": ["track 2"],
        "expected": None,
        "kind": AudioHealthKind.MEDIA_UNREADABLE.value,
        "observed": None,
        "tracks": [2],
    }
    published = _MediaHealthObservation.model_json_schema()["properties"]["kind"]

    assert set(published["enum"]) == {kind.value for kind in AudioHealthKind}
    assert {
        _MediaHealthObservation.model_validate({**observation, "kind": kind.value}).kind
        for kind in AudioHealthKind
    } == {kind.value for kind in AudioHealthKind}
    with pytest.raises(ValidationError):
        _MediaHealthObservation.model_validate(
            {**observation, "kind": "media_shredded"}
        )
    # An observation citing nothing cannot be checked against the report, which
    # is the whole of what separates this vocabulary from an accusation. The
    # domain shape refuses to build one; the wire refuses to carry one.
    with pytest.raises(ValidationError):
        _MediaHealthObservation.model_validate({**observation, "cited": []})


def test_the_media_health_transport_cap_is_the_domain_ceiling() -> None:
    """The wire carries every observation the domain can state, and no fewer.

    The domain truncates at one observation per kind per track and stops there,
    so a transport bound below that ceiling would not protect anything -- it
    would turn a report the domain built legally into a 500 at response
    validation, on exactly the crowded item whose health the owner most needs
    to read. The two bounds are read from one constant here so that widening
    the vocabulary moves them together.
    """
    for model in (_ReportDetailResponse, _CaseDetailResponse):
        field = model.model_fields["media_health"]
        (constraint,) = [item for item in field.metadata if hasattr(item, "max_length")]
        assert constraint.max_length == MAX_HEALTH_OBSERVATIONS


# What `set_aside_sidecars` projects to: every code in declaration order, its
# files in manifest order, one entry per disputed field in field order, and
# nothing for the file that only repeated the target or hid behind a mark.
_SET_ASIDE = [
    {
        "code": "target_record",
        "field": None,
        "files": ["metadata.abs", "metadata.json"],
    },
    {"code": "shared_folder", "field": None, "files": ["Folder notes.nfo"]},
    {"code": "other_file", "field": None, "files": ["Recorded audiobook.cue"]},
    {"code": "other_book", "field": None, "files": ["Author interview.nfo"]},
    {"code": "initials_spelling", "field": None, "files": ["R. F. Author.opf"]},
    {
        "code": "collection",
        "field": None,
        "files": ["RecordedAudiobookCompleteBoxSetBooksOneThroughNineUnabridged.opf"],
    },
    {
        "code": "other_edition",
        "field": None,
        "files": ["Recorded audiobook.metadata.json"],
    },
    {
        "code": "sidecars_disagree",
        "field": "series_sequence",
        "files": ["Recorded audiobook.nfo", "Recorded audiobook.opf"],
    },
    {
        "code": "sidecars_disagree",
        "field": "description",
        "files": [
            "Recorded audiobook.metadata.json",
            "Recorded audiobook.nfo",
            "Recorded audiobook.opf",
        ],
    },
]


def test_recorded_evidence_names_each_file_set_aside_and_why(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """Media health on the report detail lists the set-aside files by code (#1795)."""
    web.repository.browse_without_cases.append(
        admitted_audiobook_report(
            library="ebooks", item="item-12", sidecars=set_aside_sidecars()
        )
    )
    web.login()

    response = web.client.get(
        "/api/v1/library/report?connection=primary&library=ebooks&item=item-12"
    )

    assert response.status_code == 200, response.text
    assert response.json()["sidecars_set_aside"] == _SET_ASIDE


def test_an_audiobook_case_names_each_file_set_aside_and_why() -> None:
    """The case detail carries the same list, from the same retained report."""
    report = admitted_audiobook_report(sidecars=set_aside_sidecars())
    case = ReviewCase.create(evaluate_report(report), report)

    detail = InspectCurrentReviewCase(FakeReviewRepository(case, report)).run(
        case.review_case_id
    )

    assert detail["sidecars_set_aside"] == _SET_ASIDE
    # No manifest, or no audio at all, states a present and empty list.
    for silent in (admitted_audiobook_report(), _report()):
        silent_case = ReviewCase.create(evaluate_report(silent), silent)
        assert (
            InspectCurrentReviewCase(FakeReviewRepository(silent_case, silent)).run(
                silent_case.review_case_id
            )["sidecars_set_aside"]
            == []
        )


def test_the_set_aside_wire_vocabulary_is_the_manifest_vocabulary() -> None:
    """The two variants admit exactly the manifest's codes and fields.

    The literals are transcribed for strict mode, so this pins them to
    `AudioSidecarRefusal` and to `SIDECAR_FIELDS` in `AudioInspectionField`
    order, and the discriminator refuses a field on the wrong variant.
    """
    adapter: TypeAdapter[list[object]] = TypeAdapter(_SidecarsSetAside)
    schemas = adapter.json_schema()["$defs"]
    codes = schemas["_SidecarSetAside"]["properties"]["code"]["enum"]
    fields = schemas["_SidecarsDisagree"]["properties"]["field"]["enum"]

    assert codes == [
        code.value
        for code in AudioSidecarRefusal
        if code is not AudioSidecarRefusal.SIDECARS_DISAGREE
    ]
    assert fields == [
        field.value for field in AudioInspectionField if field in SIDECAR_FIELDS
    ]
    assert adapter.validate_python(_SET_ASIDE) is not None
    refusals: tuple[dict[str, object], ...] = (
        {"code": "sidecars_disagree", "field": None, "files": ["a.opf", "b.nfo"]},
        {"code": "other_book", "field": "series", "files": ["a.opf"]},
        {"code": "other_book", "field": None, "files": []},
        {"code": "other_book", "field": None, "files": [""]},
        {"code": "echoed", "field": None, "files": ["a.opf"]},
    )
    for refused in refusals:
        with pytest.raises(ValidationError):
            adapter.validate_python([refused])


def _claim_rich_report(count: int) -> MetadataReport:
    return MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", "item-8", default_target_fields("Crowded work")
        ),
        file=FileFacts(0, "c" * 64, "d" * 64),
        local_claims=tuple(
            LocalClaim.create(
                kind=ClaimKind.SUBJECT,
                observed=f"Subject {index:04d}",
                canonical=f"Subject {index:04d}",
                excerpt=f"Subject {index:04d}",
                applicability="not_applicable",
                basis="opening_matter",
                checksum="not_applicable",
                applicability_basis="not_applicable",
                scope=ClaimScope.WORK,
                occurrence=index,
            )
            for index in range(1, count + 1)
        ),
        local_reasons=("opening_matter_subject",),
        providers=(),
    )


@pytest.mark.parametrize(
    ("claims", "returned", "truncated"),
    (
        pytest.param(1_024, 1_024, False, id="at-the-bound"),
        pytest.param(1_025, 1_024, True, id="past-the-bound"),
    ),
)
def test_a_claim_rich_report_is_truncated_rather_than_refused(
    web: ReviewWebContext[FakeReviewRepository],
    claims: int,
    returned: int,
    truncated: bool,
) -> None:
    """Nothing but the report's byte ceiling caps how many claims it carries.

    A transport bound on the evidence list would therefore be a number the
    domain never agreed to, and the work that exceeded it would answer 500
    instead of showing its evidence.  The projection truncates in the report's
    own order and says so.
    """
    report = _claim_rich_report(claims)
    web.repository.browse_without_cases.append(report)
    web.login()

    response = web.client.get(
        "/api/v1/library/report?connection=primary&library=ebooks&item=item-8"
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["evidence"]) == returned
    assert body["evidence_truncated"] is truncated
    # The kept prefix is the report's own, so two reads agree on what was cut.
    assert [value["value"] for value in body["evidence"][:3]] == [
        "Subject 0001",
        "Subject 0002",
        "Subject 0003",
    ]


@pytest.mark.parametrize("file_format", ["azw3", "mobi"])
def test_a_kindle_report_shows_its_header_as_the_files_own_evidence(
    web: ReviewWebContext[FakeReviewRepository], file_format: str
) -> None:
    """An AZW3 or MOBI report crosses the detail route with its media kind and
    every header claim under the `kindle_header` basis (#751)."""
    claims, records = kindle_claims(
        (
            KindleHeaderValue(KindleRecord.LONG_TITLE, "Header Title"),
            KindleHeaderValue(KindleRecord.AUTHOR, "Ada Example"),
            KindleHeaderValue(KindleRecord.PUBLISHER, "Example Press"),
        )
    )
    report = MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", "item-9", default_target_fields("Kindle work")
        ),
        file=FileFacts(0, "c" * 64, "d" * 64, file_format),
        local_claims=claims,
        local_reasons=("kindle_header_title",),
        providers=(),
        kindle=KindleHeaderSection(
            KindleHeaderFacts(KindleEncryption.NONE, KindleGeneration.KF8, False),
            records,
        ),
    )
    web.repository.browse_without_cases.append(report)
    web.login()

    response = web.client.get(
        "/api/v1/library/report?connection=primary&library=ebooks&item=item-9"
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["media_kind"] == file_format
    assert [
        (value["basis"], value["kind"], value["value"]) for value in body["evidence"]
    ] == [
        ("kindle_header", "title", "Header Title"),
        ("kindle_header", "creator", "Ada Example"),
        ("kindle_header", "publisher", "Example Press"),
    ]
    assert _ReportDetailResponse.model_validate(body).media_kind == file_format


def test_an_item_id_holding_a_slash_is_reachable_at_the_address_it_advertises(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """A library server's item id may contain a slash, and both ends must hold.

    Percent-encoded in a path segment it is decoded before the router matches,
    so such a work answered 404 at exactly the address its own row handed out.
    The row's `detail_url` is followed here verbatim rather than rebuilt, so
    the generator and the route are proved to agree.
    """
    report = MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", "col/1", default_target_fields("Slashed work")
        ),
        file=FileFacts(0, "e" * 64, "f" * 64),
        local_claims=(),
        local_reasons=("no_opening_claims",),
        providers=(),
    )
    web.repository.browse_without_cases.append(report)
    web.login()

    listing = web.client.get("/api/v1/library?lens=all&q=Slashed")
    assert listing.status_code == 200, listing.text
    advertised = next(
        value["detail_url"]
        for value in listing.json()["items"]
        if value["item"] == "col/1"
    )
    response = web.client.get(cast(str, advertised))

    assert advertised == (
        "/api/v1/library/report?connection=primary&library=ebooks&item=col%2F1"
    )
    assert response.status_code == 200, response.text
    assert response.json()["item"] == "col/1"


def test_a_store_that_cannot_answer_is_not_a_work_that_is_not_there(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """Absence is 404 and a persistence fault is 503, never one for the other.

    Collapsing them told an owner their audiobook had vanished whenever the
    database was busy or unreadable, which is the opposite of what happened.
    """
    web.login()

    missing = web.client.get(
        "/api/v1/library/report?connection=primary&library=ebooks&item=no-such-item"
    )

    def unavailable(_connection: str, _library: str, _item: str) -> str | None:
        raise MetadataReportError("review snapshot is unavailable")

    web.repository.read_current_report_document = unavailable  # type: ignore[method-assign,assignment]
    failed = web.client.get(
        "/api/v1/library/report?connection=primary&library=ebooks&item=item-1"
    )

    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "missing")
    assert (failed.status_code, failed.json()["error"]["code"]) == (
        503,
        "unavailable",
    )


def test_a_shaped_but_corrupt_document_is_refused_rather_than_projected(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """The browse envelope closes the shape; it does not check the report.

    Every member arrives from it on trust, so a document that satisfies the
    envelope while contradicting the domain would have projected arbitrary
    text to the owner as recorded evidence. Reconstructing the report is what
    refuses it, and the report id below is exactly the kind of member the
    envelope has no opinion about.
    """
    document = json.loads(_report(title="Corrupt work", actionable=False).to_json())
    document["report_id"] = "report_" + "0" * 64
    corrupted = json.dumps(document)

    def corrupt(_connection: str, _library: str, _item: str) -> str | None:
        return corrupted

    web.repository.read_current_report_document = corrupt  # type: ignore[method-assign,assignment]
    web.login()

    response = web.client.get(
        "/api/v1/library/report?connection=primary&library=ebooks&item=item-1"
    )

    assert (response.status_code, response.json()["error"]["code"]) == (
        503,
        "unavailable",
    )


def test_every_library_row_names_what_its_address_opens() -> None:
    """The three shapes a row can have, and the one word that tells them apart.

    A reader that inferred the kind from the URL -- a `/api/` prefix against a
    `/review/` one -- would be silently re-orphaned by a route rename, which is
    how this evidence became unreachable in the first place. The discriminator
    is asserted here rather than only through the browser, so the joint is held
    by the contract.
    """
    report = _report()
    case = ReviewCase.create(evaluate_report(report), report)
    terminal = json.dumps(
        {
            "attempt": 1,
            "connection": "primary",
            "failure_root": None,
            "item": "item-3",
            "lane": "extraction",
            "library": "ebooks",
            "recovery_attempt": 0,
            "schema_version": "review-terminal-work-v1",
            "status": "unreadable_media",
            "work_id": "review_work_" + "c" * 64,
        }
    )

    opened = _library_item(case.to_json(), report.to_json(), ())
    recorded = _library_item(None, report.to_json(), ())
    stopped = _library_item(None, terminal, ())

    assert (opened["detail_kind"], opened["detail_url"]) == (
        "case",
        f"/review/{case.review_case_id}",
    )
    assert (recorded["detail_kind"], recorded["detail_url"]) == (
        "report",
        "/api/v1/library/report?connection=primary&library=ebooks&item=item-1",
    )
    # Preparation stopped before a report existed, so there is nothing to open
    # and the row says so rather than offering an address that answers nothing.
    assert (stopped["detail_kind"], stopped["detail_url"]) == (None, None)


def _library_cover_source(
    kind: CoverSourceKind,
    state: CoverSourceState,
    *,
    size: tuple[int, int] = (302, 452),
) -> CoverSource:
    return CoverSource(
        cover_source_id(kind, "item-1"),
        kind,
        state,
        CoverArtifact.create(
            b"original-" + kind.value.encode(),
            b"preview-" + kind.value.encode(),
            "image/png",
            *size,
        )
        if state is CoverSourceState.RETRIEVED
        else None,
        timeout_scope="attempted" if state is CoverSourceState.TIMEOUT else None,
    )


def test_library_row_names_its_retained_library_cover() -> None:
    """A row carries the library's own cover only, as its report retained it.

    The ABS source is the cover the library shows; an EPUB's embedded image or
    a provider's candidate is never presented as the work's cover, and a work
    whose library cover was absent, timed out or never reported has none
    (#1290).
    """
    library = _library_cover_source(CoverSourceKind.ABS, CoverSourceState.RETRIEVED)
    epub = _library_cover_source(
        CoverSourceKind.EPUB, CoverSourceState.RETRIEVED, size=(600, 900)
    )
    assert library.artifact is not None
    expected = {
        "height": 452,
        "preview_sha256": library.artifact.preview_digest,
        "url": "/api/v1/library/cover?connection=primary&library=ebooks&item=item-1"
        f"&preview={library.artifact.preview_digest}",
        "width": 302,
    }
    retained = _proposal_report(covers=(library, epub))
    case = ReviewCase.create(evaluate_report(retained), retained)

    assert _library_item(None, retained.to_json(), ())["cover"] == expected
    assert _library_item(case.to_json(), retained.to_json(), ())["cover"] == expected
    for covers in (
        (),
        (_library_cover_source(CoverSourceKind.ABS, CoverSourceState.ABSENT),),
        (_library_cover_source(CoverSourceKind.ABS, CoverSourceState.TIMEOUT),),
        (epub,),
    ):
        report = _proposal_report(covers=covers)
        assert _library_item(None, report.to_json(), ())["cover"] is None
    terminal = json.dumps(
        {
            "attempt": 1,
            "connection": "primary",
            "failure_root": None,
            "item": "item-1",
            "lane": "extraction",
            "library": "ebooks",
            "recovery_attempt": 0,
            "schema_version": "review-terminal-work-v1",
            "status": "unreadable_media",
            "work_id": "review_work_" + "c" * 64,
        }
    )
    assert _library_item(None, terminal, ())["cover"] is None


def test_a_terminal_unreadable_item_states_the_track_it_could_not_read() -> None:
    """The terminal row carries media health in the report detail's own shape.

    An item that stopped before publishing a report has no evidence to derive
    from, so the one statement its record supports is the file that could not
    be read -- and the owner reads it in the same vocabulary the evidence view
    uses rather than only inside a sentence of prose.
    """

    def _terminal(status: str, root: str | None) -> str:
        return json.dumps(
            {
                "attempt": 1,
                "connection": "primary",
                "failure_root": root,
                "item": "item-4",
                "lane": "extraction",
                "library": "audio",
                "recovery_attempt": 0,
                "schema_version": "review-terminal-work-v1",
                "status": status,
                "work_id": "review_work_" + "d" * 64,
            }
        )

    unreadable = _library_item(None, _terminal("unreadable_media", "track_2"), ())
    whole_item = _library_item(None, _terminal("unreadable_media", None), ())
    refused = _library_item(None, _terminal("parser_refused", "track_2"), ())
    malformed = _library_item(None, _terminal("unreadable_media", "shredded"), ())
    past_bound = _library_item(None, _terminal("unreadable_media", "track_600"), ())
    padded = _library_item(None, _terminal("unreadable_media", "track_007"), ())
    zeroed = _library_item(None, _terminal("unreadable_media", "track_0"), ())

    assert cast(dict[str, Any], unreadable["preparation"])["media_health"] == [
        {
            "bound": AUDIO_HEALTH_BOUNDS[AudioHealthKind.MEDIA_UNREADABLE],
            "cited": ["track 2"],
            "expected": None,
            "kind": "media_unreadable",
            "observed": None,
            "tracks": [2],
        }
    ]
    # A single-file item records no ordinal and cites the item instead.
    assert cast(dict[str, Any], whole_item["preparation"])["media_health"] == [
        {
            "bound": AUDIO_HEALTH_BOUNDS[AudioHealthKind.MEDIA_UNREADABLE],
            "cited": ["this item's audio files"],
            "expected": None,
            "kind": "media_unreadable",
            "observed": None,
            "tracks": [],
        }
    ]
    # Every other terminal status is about preparation rather than the bytes.
    assert cast(dict[str, Any], refused["preparation"])["media_health"] == []
    # The writer records either no root or one track ordinal within the
    # composition bound, so anything else is malformed retained content. It
    # states nothing rather than being read as "no track was named", which
    # would turn a corrupt row into an accusation about every file of the item.
    assert cast(dict[str, Any], malformed["preparation"])["media_health"] == []
    assert cast(dict[str, Any], past_bound["preparation"])["media_health"] == []
    # The reader admits exactly the grammar the writer emits -- `track_{ordinal}`
    # from an integer that is never zero and never zero-padded -- so a row
    # naming `track_007` or `track_0` names no file this build ever wrote. The
    # observation and the refusing-file sentence agree by construction because
    # both are read through that one grammar.
    assert cast(dict[str, Any], padded["preparation"])["media_health"] == []
    assert cast(dict[str, Any], zeroed["preparation"])["media_health"] == []
    for corrupt in (padded, zeroed):
        assert "refusing file" not in str(
            cast(dict[str, Any], corrupt["preparation"])["reason"]
        )


def test_a_package_row_pointing_at_another_work_serves_no_evidence(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """The report must be the report of the work that was asked for.

    `current_review_packages` names a report by id, and the report names its
    own target. Nothing made the two agree here, so a row corrupted to point
    at another work's canonical report would have served that work's ASIN,
    narrator and description under this item's name -- evidence attributed to
    the wrong book, which is worse than no evidence at all. The browse path
    already compares the two; this is the same comparison.
    """
    stranger = MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", "someone-else", default_target_fields("Other work")
        ),
        file=FileFacts(0, "9" * 64, "8" * 64),
        local_claims=(),
        local_reasons=("no_opening_claims",),
        providers=(),
    )

    def crossed(_connection: str, _library: str, _item: str) -> str | None:
        return stranger.to_json()

    web.repository.read_current_report_document = crossed  # type: ignore[method-assign,assignment]
    web.login()

    response = web.client.get(
        "/api/v1/library/report?connection=primary&library=ebooks&item=item-1"
    )

    assert (response.status_code, response.json()["error"]["code"]) == (
        503,
        "unavailable",
    )


@pytest.mark.parametrize("omitted", (False, True))
def test_chapter_runtime_admission_is_attributed_in_case_and_report(
    web, omitted: bool
) -> None:
    from mechanical_librarian.application.review_web import _report_detail
    from tests.support.audiobook_reports import chapter_runtime_report

    report = chapter_runtime_report(chapter_rows_omitted=omitted)
    case = ReviewCase.create(evaluate_report(report), report)
    repository = _CloseRecordingRepository(case, report)
    web.client.close()
    web.client = TestClient(
        create_transport_test_app(
            repository,
            ReviewWebConfiguration(
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
                canonical_origin="https://review.test",
                owner_password_hash_file=str(web.hash_path),
                session_lifetime_seconds=600,
            ),
            clock=lambda: web.now,
        ),
        base_url="https://review.test",
    )
    web.login()
    response = web.client.get(f"/api/v1/review-cases/{case.review_case_id}")
    assert response.status_code == 200
    basis = response.json()["recording_identity_basis"]
    assert (basis is None) is omitted
    assert _report_detail(report.to_data(), report)["recording_identity_basis"] == basis
    assert response.json()["schema_version"] == REVIEW_CASE_DETAIL_SCHEMA
    if basis is not None:
        assert basis == {
            "basis": "chapter_runtime_and_structure",
            "provider": "catalogue",
            "candidate": "audible-product-B0SYNE7P1K",
        }
        observation = next(
            p for p in report.providers if p.provider == basis["provider"]
        )
        assert basis["candidate"] in {c.identity for c in observation.candidates}
        assert not any(f["automatic_decision"] for f in response.json()["fields"])


def test_an_alternative_admission_is_attributed_in_case_and_report(web) -> None:
    """How the matched recording was found reaches both details (#1723)."""
    from mechanical_librarian.application.review_web import _report_detail
    from mechanical_librarian.interfaces.web.app import (
        _CaseDetailResponse,
        _ReportDetailResponse,
    )
    from tests.support.companion_recordings import _companion_report

    report = _companion_report()
    case = ReviewCase.create(evaluate_report(report), report)
    web.client.close()
    web.client = TestClient(
        create_transport_test_app(
            _CloseRecordingRepository(case, report),
            ReviewWebConfiguration(
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
                canonical_origin="https://review.test",
                owner_password_hash_file=str(web.hash_path),
                session_lifetime_seconds=600,
            ),
            clock=lambda: web.now,
        ),
        base_url="https://review.test",
    )
    web.login()
    response = web.client.get(f"/api/v1/review-cases/{case.review_case_id}")
    assert response.status_code == 200
    body = response.json()
    expected = {
        "basis": "companion_isbn_work",
        "searched": {"title": None, "authors": None, "isbn": "9780306406157"},
        "provider": "enrichment",
        "candidate": "enrichment-B0LINKED01",
    }
    assert body["schema_version"] == REVIEW_CASE_DETAIL_SCHEMA
    assert body["recording_admission_basis"] == expected
    assert body["recording_identity_basis"] is None
    assert body["audiobook_review_scope"] == "recording"
    detail = _report_detail(report.to_data(), report)
    assert detail["recording_admission_basis"] == expected
    assert detail["schema_version"] == REVIEW_REPORT_DETAIL_SCHEMA

    # The scope validators refuse a basis the scope cannot carry, and the two
    # notes together.
    chapter = {
        "basis": "chapter_runtime_and_structure",
        "provider": "enrichment",
        "candidate": "enrichment-B0LINKED01",
    }
    _CaseDetailResponse.model_validate(body)
    for changed in (
        {"audiobook_review_scope": "work"},
        {"audiobook_review_scope": None},
        {"recording_identity_basis": chapter},
    ):
        with pytest.raises(ValidationError):
            _CaseDetailResponse.model_validate({**body, **changed})
    report_body = web.client.get(
        "/api/v1/library/report?connection=primary&library=audio&item=item-1"
    ).json()
    assert report_body["schema_version"] == REVIEW_REPORT_DETAIL_SCHEMA
    assert report_body["recording_admission_basis"] == expected
    _ReportDetailResponse.model_validate(report_body)
    for changed in (
        {"audiobook_review_scope": "work"},
        {"recording_identity_basis": chapter},
    ):
        with pytest.raises(ValidationError):
            _ReportDetailResponse.model_validate({**report_body, **changed})


def _band_case_body(web, report) -> dict[str, object]:
    case = ReviewCase.create(evaluate_report(report), report)
    web.client.close()
    web.client = TestClient(
        create_transport_test_app(
            _CloseRecordingRepository(case, report),
            ReviewWebConfiguration(
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
                canonical_origin="https://review.test",
                owner_password_hash_file=str(web.hash_path),
                session_lifetime_seconds=600,
            ),
            clock=lambda: web.now,
        ),
        base_url="https://review.test",
    )
    web.login()
    response = web.client.get(f"/api/v1/review-cases/{case.review_case_id}")
    assert response.status_code == 200
    return cast("dict[str, object]", response.json())


def test_a_band_admission_says_why_its_recording_was_accepted(web) -> None:
    """The case states the runtime agreement and the production (#1300)."""
    from mechanical_librarian.application.review_web import _report_detail
    from mechanical_librarian.interfaces.web.app import _CaseDetailResponse
    from tests.support.band_admission import band_report

    report = band_report()
    body = _band_case_body(web, report)
    expected = {
        "provider": "catalogue",
        "candidate": "audible-product-B0SYNE7P1K",
        "source": "Audible",
        "file_seconds": 58244,
        "provider_seconds": 58200,
        "band_seconds": 90,
        "whole_minutes": False,
        "title_match": "band_parenthesized_series_name",
        "series_name": "Example Saga",
        "series_numbered": False,
        "series_kept": False,
    }
    assert body["schema_version"] == REVIEW_CASE_DETAIL_SCHEMA
    assert body["recording_match_basis"] == expected
    assert body["recording_admission_basis"] is None
    assert body["recording_identity_basis"] is None
    assert body["audiobook_review_scope"] == "recording"
    # Recorded evidence keeps its own notes; the basis is the case's (#1300).
    assert "recording_match_basis" not in _report_detail(report.to_data(), report)

    _CaseDetailResponse.model_validate(body)
    chapter = {
        "basis": "chapter_runtime_and_structure",
        "provider": "catalogue",
        "candidate": "audible-product-B0SYNE7P1K",
    }
    for changed in (
        {"audiobook_review_scope": "work"},
        {"recording_identity_basis": chapter},
        {"recording_match_basis": {**expected, "series_name": None}},
        {"recording_match_basis": {**expected, "title_match": None}},
        {"recording_match_basis": {**expected, "title_match": "exact"}},
        {"recording_match_basis": {**expected, "file_seconds": 58400}},
        {"recording_match_basis": {**expected, "band_seconds": 0}},
        {
            "recording_match_basis": {
                **expected,
                "title_match": "band_initials_fold",
                "series_name": None,
                "series_kept": True,
            }
        },
        # A number goes only with a series name, and an inverted prefix
        # always carries one (#1300).
        {
            "recording_match_basis": {
                **expected,
                "title_match": "band_initials_fold",
                "series_name": None,
                "series_numbered": True,
            }
        },
        {
            "recording_match_basis": {
                **expected,
                "title_match": "band_order_inverted_series_prefix",
            }
        },
        {"recording_match_basis": {**expected, "series_numbered": None}},
    ):
        with pytest.raises(ValidationError):
            _CaseDetailResponse.model_validate({**body, **changed})
    _CaseDetailResponse.model_validate(
        {
            **body,
            "recording_match_basis": {
                **expected,
                "title_match": "band_order_inverted_series_prefix",
                "series_numbered": True,
            },
        }
    )
    # A whole-minute reading may sit past the band from the stated value.
    _CaseDetailResponse.model_validate(
        {
            **body,
            "recording_match_basis": {
                **expected,
                "file_seconds": 58330,
                "whole_minutes": True,
            },
        }
    )


def test_an_alternative_admission_states_its_running_times_too(web) -> None:
    from tests.support.companion_recordings import _companion_report

    body = _band_case_body(web, _companion_report())
    basis = cast("dict[str, object]", body["recording_match_basis"])
    assert basis["candidate"] == "enrichment-B0LINKED01"
    assert basis["title_match"] is None and basis["series_name"] is None


@pytest.mark.parametrize(
    "searched",
    (
        {"title": None, "authors": None, "isbn": None},
        {"title": "Dune", "authors": None, "isbn": "9780306406157"},
        {"title": None, "authors": ["Ada Author"], "isbn": "9780306406157"},
        {"title": "Dune", "authors": [], "isbn": None},
        {"title": None, "authors": None, "isbn": "978-0306406157"},
        {"title": None, "authors": None, "isbn": "080442957x"},
    ),
)
def test_recording_admission_search_shape_is_closed(searched) -> None:
    from mechanical_librarian.interfaces.web.app import _RecordingAdmissionBasis

    value = {"basis": "path_leaf", "provider": "audible", "candidate": "product-1"}
    _RecordingAdmissionBasis.model_validate(
        {**value, "searched": {"title": "Dune", "authors": None, "isbn": None}}
    )
    _RecordingAdmissionBasis.model_validate(
        {
            **value,
            "basis": "companion_isbn_work",
            "searched": {"title": None, "authors": None, "isbn": "080442957X"},
        }
    )
    with pytest.raises(ValidationError):
        _RecordingAdmissionBasis.model_validate({**value, "searched": searched})
    with pytest.raises(ValidationError):
        _RecordingAdmissionBasis.model_validate(
            {**value, "basis": "target", "searched": {"title": "Dune"}}
        )


@pytest.mark.parametrize(
    "basis",
    (
        {},
        {"basis": "other", "provider": "source", "candidate": "item"},
        {
            "basis": "chapter_runtime_and_structure",
            "provider": "source",
            "candidate": "item",
            "authority": True,
        },
    ),
)
def test_recording_identity_wire_shape_is_closed(basis) -> None:
    from mechanical_librarian.interfaces.web.app import _RecordingIdentityBasis

    with pytest.raises(ValidationError):
        _RecordingIdentityBasis.model_validate(basis)


@pytest.mark.parametrize(
    "field,value",
    (
        ("provider", " "),
        ("candidate", "bad\nreference"),
        ("candidate", "x" * 129),
        ("provider", None),
        ("candidate", 1),
    ),
)
def test_recording_identity_wire_references_are_bounded_canonical_text(
    field: str, value: object
) -> None:
    from mechanical_librarian.interfaces.web.app import _RecordingIdentityBasis

    data = {
        "basis": "chapter_runtime_and_structure",
        "provider": "source",
        "candidate": "recording",
    }
    with pytest.raises(ValidationError):
        _RecordingIdentityBasis.model_validate({**data, field: value})


def test_current_policy_exposes_exact_accepted_audiobook_operations(web):
    web.login()
    entries = web.client.get("/api/v1/metadata-policy/state").json()[
        "audiobook_qualification"
    ]
    available = {entry["identity"] for entry in entries if entry["automatic_available"]}
    assert available == audiobook_decision_qualification.F46_PASSING_AUTOMATIC_OPTIONS
    # #1363 retired the audiobook cover replacement, F46's only cover option;
    # #1347 added Tidy and add's genres renames and removals; #2992 the
    # cover fill, the year date fill and the language replace.
    assert len(available) == 75
    assert {
        entry["destination"] for entry in entries if entry["automatic_available"]
    } == {
        "cover",
        "title",
        "authors",
        "narrators",
        "language",
        "series",
        "genres",
        "asin",
        "publishedDate",
        "description",
        "explicit",
        "isbn",
        "publisher",
        "subtitle",
        "tags",
    }
    assert all(
        entry["record_sha256"]
        == audiobook_decision_qualification.F46_QUALIFICATION_MANIFEST_SHA256
        for entry in entries
        if entry["automatic_available"]
    )
    assert all(
        entry["record_sha256"] is None
        for entry in entries
        if not entry["automatic_available"]
    )


@pytest.mark.parametrize(
    "shape", ("conflict", "malformed", "unassociated", "absent", "unavailable")
)
def test_retained_audiobook_identifiers_are_paged_observations_without_choices(
    tmp_path, shape
):
    from collections import Counter
    from pathlib import Path

    from argon2 import PasswordHasher

    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from tests.support.audiobook_reports import (
        publish_audiobook_preview,
        synthetic_audiobook_isbn_reason_report,
    )

    report = synthetic_audiobook_isbn_reason_report(shape)
    repository = open_repository(tmp_path / "state.sqlite", cross_thread=True)
    case_id, _ = publish_audiobook_preview(
        repository,
        report,
        ("isbn_form",),
        selected_options={"isbn_form": "preserve_exact"},
    )
    password = tmp_path / "owner.hash"
    password.write_text(PasswordHasher().hash("correct horse"))
    password.chmod(0o600)
    app = create_transport_test_app(
        repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin="https://review.test",
            owner_password_hash_file=str(password),
            session_lifetime_seconds=600,
        ),
        clock=lambda: 10,
    )
    if shape == "unavailable":
        from mechanical_librarian.application.review_web import _report_detail
        from mechanical_librarian.domain.audiobook_corroboration import (
            admitted_audiobook_identity,
        )

        assert not admitted_audiobook_identity(report)
        assert case_id is None
        recorded = _report_detail(report.to_data(), report)
        assert recorded["audiobook_review_scope"] is None
        assert recorded["recording_identity_basis"] is None
        assert {source["status"] for source in recorded["provider_sources"]} == {
            "no_match",
            "unavailable",
        }
        assert not any(
            claim.kind is ClaimKind.ISBN
            for provider in report.providers
            for candidate in (
                *provider.candidates,
                *provider.recording_lookup_candidates,
            )
            for claim in candidate.claims
        )
        assert repository._connection.execute(
            "SELECT count(*) FROM human_decisions"
        ).fetchone() == (0,)
        assert repository._connection.execute(
            "SELECT count(*) FROM field_effects"
        ).fetchone() == (0,)
        with TestClient(app, base_url="https://review.test") as client:
            assert (
                client.post(
                    "/api/v1/session/login",
                    json={"password": "correct horse"},
                    headers={"Origin": "https://review.test"},
                ).status_code
                == 200
            )
            response = client.get(
                "/api/v1/library/report",
                params={
                    "connection": report.target.connection,
                    "library": report.target.library,
                    "item": report.target.item,
                },
            )
            assert response.status_code == 200
            assert response.json()["audiobook_review_scope"] is None
            assert {
                source["status"] for source in response.json()["provider_sources"]
            } == {"no_match", "unavailable"}
        repository.close()
        return
    repository.persist_shadow_outcome(case_id, 4)
    before = repository.get_review_case_decisions(case_id)
    inspector = InspectCurrentReviewCase(repository)
    detail = inspector.run(case_id)
    for field in detail["fields"]:
        if field["destination"] == "isbn":
            assert field["proposed_values"] == []
            assert field["automatic_decision"] is None
        if field["destination"] == "asin":
            assert {value["value"] for value in field["proposed_values"]} == {
                "B000000001",
                "B000000002",
            }
            assert set(field["provenance"]) <= {
                claim.reference
                for provider in report.providers
                for candidate in provider.candidates
                for claim in candidate.claims
                if claim.kind is ClaimKind.ASIN
                and claim.value in {"B000000001", "B000000002"}
            }
            assert field["provenance"]
            assert field["automatic_decision"] is None
    linked = {
        reference for field in detail["fields"] for reference in field["provenance"]
    }
    claims = {
        claim.reference: (provider.authority, candidate, claim)
        for provider in report.providers
        for candidate in (*provider.candidates, *provider.recording_lookup_candidates)
        for claim in candidate.claims
        if claim.kind in {ClaimKind.ISBN, ClaimKind.ASIN}
        and claim.reference not in linked
    }
    expected = inspector.evidence(case_id)
    # The wire names an absent passage null (#2877).
    expected["items"] = [{"passage": None, **item} for item in expected["items"]]
    observations = [
        item for item in expected["items"] if item["role"] == "external_observation"
    ]
    assert len(observations) == len(claims)
    expected_facts: Counter[tuple[str, str, tuple[str, ...], str]] = Counter()
    for reference, (authority, candidate, claim) in claims.items():
        fact = (
            claim.value if claim.state is FieldState.VALID else "no readable identifier"
        )
        expected_facts[
            (
                {"audible_catalog": "Audible", "audnexus": "Audnexus"}[authority],
                "external_observation",
                (claim.kind.value,),
                f"{claim.kind.value.upper()}: {fact}. Not offered as a choice."
                + (
                    " It belongs to one edition."
                    if claim.scope is ClaimScope.EDITION
                    else ""
                ),
            )
        ] += 1
        assert all(reference not in item["observation"] for item in observations)
        assert all(
            candidate.identity not in item["observation"] for item in observations
        )
    assert (
        Counter(
            (
                item["source"],
                item["role"],
                tuple(item["destinations"]),
                item["observation"],
            )
            for item in observations
        )
        == expected_facts
    )
    # An identifier row states no language (#1802).
    assert all(item["language"] is None for item in observations)
    if shape == "conflict":
        assert {
            claim.value
            for _, _, claim in claims.values()
            if claim.kind is ClaimKind.ISBN
        } == {"9781250077004", "9780593135204"}
        assert {fact.reference for fact in report.identifier_evidence} <= set(claims)
    if shape == "malformed":
        assert any(
            "no readable identifier" in item["observation"] for item in observations
        )
    with TestClient(app, base_url="https://review.test") as client:
        assert (
            client.post(
                "/api/v1/session/login",
                json={"password": "correct horse"},
                headers={"Origin": "https://review.test"},
            ).status_code
            == 200
        )
        items = []
        cursor = None
        while True:
            response = client.get(
                f"/api/v1/review-cases/{case_id}/evidence",
                params={"limit": 1, **({"cursor": cursor} if cursor else {})},
            )
            assert response.status_code == 200
            page = response.json()
            assert page["missing_lineage_count"] == 0
            assert len(page["items"]) <= 1
            items.extend(page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        assert items == expected["items"]
        if shape == "conflict":
            response = client.get(f"/api/v1/review-cases/{case_id}")
            assert response.status_code == 200
            fixture = json.loads(
                Path("frontend/tests/identifierEvidenceFixture.json").read_text()
            )
            from mechanical_librarian.domain.review_case import (
                ReviewCase,
            )

            case = ReviewCase.from_json(
                repository._connection.execute(
                    "SELECT document FROM review_cases WHERE review_case_id=?",
                    (case_id,),
                ).fetchone()[0]
            )
            proposal_ids = {
                proposal["destination"]: proposal["proposal_id"]
                for proposal in case.proposals
            }
            for field in fixture["detail"]["fields"]:
                field["proposal_id"] = proposal_ids[field["destination"]]
            fixture["detail"]["review_case_id"] = case_id
            fixture["evidence"]["review_case_id"] = case_id
            assert fixture == {"detail": response.json(), "evidence": expected}
        retained = [item for item in items if item["role"] == "external_observation"]
        assert retained == observations
        assert len(retained) == sum(expected_facts.values())
        assert repository.get_review_case_decisions(case_id) == before
        assert inspector.run(case_id) == detail
        assert repository._connection.execute(
            "SELECT count(*) FROM field_effects"
        ).fetchone() == (0,)
    repository.close()


def test_linked_audiobook_identifier_evidence_is_not_duplicated(tmp_path):
    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from tests.support.audiobook_reports import publish_audiobook_preview

    repository = open_repository(tmp_path / "state.sqlite")
    try:
        case_id, _ = publish_audiobook_preview(
            repository, admitted_audiobook_report(), ("isbn_form",)
        )
        inspector = InspectCurrentReviewCase(repository)
        field = next(
            item
            for item in inspector.run(case_id)["fields"]
            if item["destination"] == "asin"
        )
        assert field["proposed_values"] == [{"kind": "text", "value": "B0SYNE7P1K"}]
        assert len(field["provenance"]) == 1
        items = [
            item
            for item in inspector.evidence(case_id)["items"]
            if "asin" in item["destinations"]
        ]
        assert len(items) == 1
        assert items[0]["role"] == "external_corroboration"
        assert items[0]["observation"] == "ASIN: B0SYNE7P1K"
    finally:
        repository.close()


@pytest.mark.parametrize(
    "statements", (("abridged", "unabridged"), ("abridged", "full cast"))
)
def test_conflicting_recording_statements_remain_nonselectable_evidence(statements):
    from dataclasses import replace

    from mechanical_librarian.application.review_web import (
        _review_unselectable_evidence,
    )
    from mechanical_librarian.domain.metadata_report import (
        ClaimScope,
        MetadataReport,
        ProviderEvidence,
        ProviderEvidenceKind,
        TargetDestination,
        recording_variant_conflict,
    )
    from mechanical_librarian.domain.proposal_set import evaluate_report
    from tests.support.audiobook_reports import admitted_audiobook_report

    base = admitted_audiobook_report()
    provider = base.providers[0]
    candidate = provider.candidates[0]
    candidate = replace(
        candidate,
        evidence=tuple(
            sorted(
                (
                    *candidate.evidence,
                    *(
                        ProviderEvidence(
                            ProviderEvidenceKind.EDITION_STATEMENT,
                            value,
                            ClaimScope.EDITION,
                        )
                        for value in statements
                    ),
                ),
                key=lambda evidence: (
                    evidence.scope.value,
                    evidence.kind.value,
                    evidence.value,
                ),
            )
        ),
    )
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=(replace(provider, candidates=(candidate,)),),
        audio=base.audio,
    )
    reopened = MetadataReport.from_json(report.to_json())
    assert reopened == report
    assert (
        recording_variant_conflict(
            candidate, reopened.local_claims, reopened.target.current_title or ""
        )
        == "recording_variant_conflict"
    )
    narrator = next(
        result
        for result in evaluate_report(reopened).results
        if result.destination is TargetDestination.NARRATORS
    )
    assert narrator.alternatives == ()
    claim = next(claim for claim in candidate.claims if claim.role == "narrator")
    evidence = _review_unselectable_evidence(reopened, set())[claim.reference]
    assert evidence["role"] == "external_observation"
    assert evidence["destinations"] == ["narrators"]
    assert evidence["observation"] == (
        "Narrator: Ilsa Brandt. Not offered as a choice. "
        "That recording is a different version of this audiobook."
        + (" It belongs to one edition." if claim.scope is ClaimScope.EDITION else "")
    )
    assert evidence["language"] is None
    assert "Scope:" not in evidence["observation"]
    assert claim.reference not in _review_unselectable_evidence(
        reopened, {claim.reference}
    )


@pytest.mark.parametrize(
    ("genres", "performance", "statement"),
    (
        (("Radio Drama",), None, "unabridged"),
        (("Radio Drama",), None, "abridged"),
        ((), "unabridged", "dramatized"),
    ),
    ids=("drama_genre_unabridged", "drama_genre_abridged", "reading_dramatized"),
)
def test_a_dramatisation_and_a_reading_are_different_recordings(
    genres, performance, statement
):
    """Both directions of #1880, end to end through the stored report."""
    from dataclasses import replace

    from mechanical_librarian.application.review_web import (
        _review_unselectable_evidence,
    )
    from mechanical_librarian.domain.metadata_report import (
        ClaimScope,
        MetadataReport,
        ProviderEvidence,
        ProviderEvidenceKind,
        TargetDestination,
        TargetField,
        TargetFieldState,
        recording_variant_conflict,
        target_performance_claims,
    )
    from mechanical_librarian.domain.proposal_set import evaluate_report
    from tests.support.audiobook_providers import audio_claim
    from tests.support.audiobook_reports import admitted_audiobook_report

    base = admitted_audiobook_report()
    target = replace(
        base.target,
        fields=tuple(
            TargetField(TargetDestination.GENRES, TargetFieldState.VALUE, genres)
            if field.destination is TargetDestination.GENRES and genres
            else field
            for field in base.target.fields
        ),
    )
    provider = base.providers[0]
    candidate = provider.candidates[0]
    candidate = replace(
        candidate,
        evidence=tuple(
            sorted(
                (
                    *candidate.evidence,
                    ProviderEvidence(
                        ProviderEvidenceKind.EDITION_STATEMENT,
                        statement,
                        ClaimScope.EDITION,
                    ),
                ),
                key=lambda evidence: (
                    evidence.scope.value,
                    evidence.kind.value,
                    evidence.value,
                ),
            )
        ),
    )
    report = MetadataReport.create(
        target=target,
        file=base.file,
        local_claims=(
            *target_performance_claims(target.fields),
            *base.local_claims,
            *(
                ()
                if performance is None
                else (audio_claim(ClaimKind.PERFORMANCE_TYPE, performance, 3),)
            ),
        ),
        local_reasons=base.local_reasons,
        providers=(replace(provider, candidates=(candidate,)),),
        audio=base.audio,
    )
    reopened = MetadataReport.from_json(report.to_json())
    assert reopened == report
    assert (
        recording_variant_conflict(
            candidate, reopened.local_claims, reopened.target.current_title or ""
        )
        == "recording_dramatization_conflict"
    )
    narrator = next(
        result
        for result in evaluate_report(reopened).results
        if result.destination is TargetDestination.NARRATORS
    )
    assert narrator.alternatives == ()
    claim = next(claim for claim in candidate.claims if claim.role == "narrator")
    evidence = _review_unselectable_evidence(reopened, set())[claim.reference]
    assert evidence["observation"].startswith(
        "Narrator: Ilsa Brandt. Not offered as a choice. "
        "That recording is a different version of this audiobook."
    )


def _local_language(value: str) -> LocalClaim:
    return LocalClaim.create(
        kind=ClaimKind.LANGUAGE,
        observed=value,
        canonical=value,
        state=FieldState.VALID,
        scope=ClaimScope.EDITION,
        basis="package_metadata",
        excerpt=value,
        applicability="not_applicable",
        checksum="not_applicable",
        applicability_basis="not_applicable",
    )


def _language_rows() -> list[tuple[str, dict[str, object]]]:
    """One row from each producer of a language sentence (#1802)."""
    from mechanical_librarian.application.review_web import (
        _choice_evidence,
        _review_unselectable_evidence,
    )

    rows: list[tuple[str, dict[str, object]]] = []
    for value in ("pt-BR", "und", "Language: en", "English", "French (fr)", "as"):
        report = _proposal_report(local_claims=(_local_language(value),))
        (row,) = _review_unselectable_evidence(report, set()).values()
        rows.append((f"unlinked local {value}", row))
    for value, scope in (
        ("fr", ClaimScope.WORK),
        ("pt-BR", ClaimScope.EDITION),
        ("UND", ClaimScope.EDITION),
        ("English", ClaimScope.WORK),
    ):
        claim = _proposal_claim(
            "provider", "c1", ClaimKind.LANGUAGE, value, scope=scope
        )
        report = _proposal_report(
            providers=(_proposal_provider("provider", "c1", (claim,)),)
        )
        (row,) = _review_unselectable_evidence(report, set()).values()
        rows.append((f"unlinked provider {value} {scope.value}", row))
    for source, key, value in (
        ("local", "observed", "pt-BR"),
        ("local", "observed", "Language: en"),
        ("provider_claim", "value", "en"),
        ("provider_claim", "value", "French (fr)"),
    ):
        fact = json.dumps({"kind": "language", key: value})
        provider = None if source == "local" else "openlibrary"
        row = _choice_evidence({"source": source, "provider": provider, "fact": fact})
        rows.append((f"linked {source} {value}", row))
    return rows


def test_every_language_row_states_its_value() -> None:
    """The browser names the language from this member, not the words (#1802)."""
    assert [(name, row["language"]) for name, row in _language_rows()] == [
        ("unlinked local pt-BR", "pt-BR"),
        ("unlinked local und", "und"),
        ("unlinked local Language: en", "Language: en"),
        ("unlinked local English", "English"),
        ("unlinked local French (fr)", "French (fr)"),
        ("unlinked local as", "as"),
        ("unlinked provider fr work", "fr"),
        ("unlinked provider pt-BR edition", "pt-BR"),
        ("unlinked provider UND edition", "UND"),
        ("unlinked provider English work", "English"),
        # A local record's own label is named once, so it is not stated.
        ("linked local pt-BR", "pt-BR"),
        ("linked local Language: en", "en"),
        ("linked provider_claim en", "en"),
        ("linked provider_claim French (fr)", "French (fr)"),
    ]


def test_the_stated_language_is_the_first_whole_word_in_its_sentence() -> None:
    """Library names the first whole-word match, so it must be the stated one.

    In "Language: as. Not offered as a choice." the later "as" is a word of
    the sentence, not the language (#1802).
    """
    for name, row in _language_rows():
        language = cast(str, row["language"])
        observation = cast(str, row["observation"])
        match = re.search(
            rf"(?<![A-Za-z0-9-]){re.escape(language)}(?![A-Za-z0-9-])", observation
        )
        assert match is not None, name
        # The value stands right after the sentence's lead, and nothing before
        # it reads as the same word.
        assert match.start() == len("Language: "), name
    # Negative control: a value inside a longer word is not a whole word.
    assert re.search(r"(?<![A-Za-z0-9-])as(?![A-Za-z0-9-])", "asas, Basque") is None


@pytest.mark.parametrize("mode", ("automatic", "ask", "ignore"))
def test_unrecorded_synopsis_does_not_reconstruct_a_refusal(mode):
    from dataclasses import replace

    from mechanical_librarian.domain.metadata_policy import (
        MetadataPolicyProfile,
        resolve_policy,
    )
    from tests.support.ebook_synopsis import synopsis_report

    report = synopsis_report(summaries=("(duplicate)",))
    builtin = MetadataPolicyProfile.builtin()
    policy = resolve_policy(
        MetadataPolicyProfile.create(
            "Unrecorded synopsis",
            dict(builtin.options) | {"description_fill": "safe_plain_text"},
            dict(builtin.destinations) | {"description_fill": mode},
        ),
        report.target.library,
    )
    proposal = evaluate_report(report, policy.resolved_id, dict(policy.destinations))
    case = ReviewCase.create(proposal, report)
    repository = FakeReviewRepository(case, report)
    snapshot = replace(
        repository.read_current_review_case(case.review_case_id, None),
        resolved_policy_document=policy.canonical_json,
    )
    with patch.object(repository, "read_current_review_case", return_value=snapshot):
        detail = InspectCurrentReviewCase(repository).run(case.review_case_id)
    field = next(f for f in detail["fields"] if f["destination"] == "description")
    assert field["automatic_withheld_reason"] == (
        "Automatic has no record for this field." if mode == "automatic" else None
    )


_EMPTY = {"state": "missing", "value": None}
_ONE = [{"kind": "text", "value": "Proposed"}]
_TWO = [{"kind": "text", "value": "One"}, {"kind": "text", "value": "Two"}]


@pytest.mark.parametrize(
    ("destination", "reason", "option", "fields", "paused", "expected"),
    (
        (
            "title",
            "isbn_title_material_conflict",
            None,
            {"current": _EMPTY, "proposed_values": _TWO},
            False,
            (
                "The sources disagree about the work or title. Choose the title "
                "yourself.",
                "isbn_title_material_conflict",
            ),
        ),
        (
            "description",
            "ambiguous_evidence",
            None,
            {"current": _EMPTY, "proposed_values": _ONE},
            False,
            (
                "Another source gave a value that is not offered here. "
                "Choose whether to use this one.",
                "competing_evidence",
            ),
        ),
        # Negative controls: the same code with two candidates, a reason that
        # does not state the subtitle notice it sits beside (so the box stays,
        # #1818), and a branch earlier in the chain.
        (
            "description",
            "ambiguous_evidence",
            None,
            {"current": _EMPTY, "proposed_values": _TWO},
            False,
            ("The sources do not agree on one value.", None),
        ),
        (
            "subtitle",
            "evidence_sufficiency_manual",
            None,
            {
                "current": _EMPTY,
                "proposed_values": _TWO,
                "notices": ["subtitle_segment_provider_dissent"],
            },
            False,
            (
                "No value was chosen for you, and no more specific reason is known.",
                None,
            ),
        ),
        (
            "language",
            "isbn_title_material_conflict",
            "audiobook_language_replace",
            {
                "current": _EMPTY,
                "proposed_values": _ONE,
                "notices": ["language_display_name"],
            },
            False,
            # An audiobook's regional tag has no text of its own now that it
            # is respelled for you (#2992): the reason's own text stands.
            (
                "The sources disagree about the work or title. Choose the title "
                "yourself.",
                "isbn_title_material_conflict",
            ),
        ),
        (
            "narrators",
            "candidate_credit_prefixed",
            None,
            {"current": _EMPTY, "proposed_values": []},
            False,
            (
                'The current value starts with a credit label such as "Narrated '
                'by", so it is never confirmed for you.',
                None,
            ),
        ),
        (
            "title",
            "invented_reason",
            None,
            {"current": _EMPTY, "proposed_values": _TWO},
            False,
            (
                "No value was chosen for you, and no more specific reason is known.",
                None,
            ),
        ),
        (
            "title",
            None,
            None,
            {"current": _EMPTY, "proposed_values": _TWO},
            False,
            ("Automatic has no record for this field.", None),
        ),
        # Disagreement is stated only where a source offered another value: a
        # series whose every source value matches the current one, unresolved
        # with its title, has none to state (#2012).
        (
            "series",
            "ambiguous_evidence",
            None,
            {"current": {"state": "value", "value": []}, "proposed_values": _TWO},
            False,
            ("The sources do not agree on one value.", None),
        ),
        (
            "series",
            "ambiguous_evidence",
            None,
            {"current": {"state": "value", "value": []}, "proposed_values": []},
            False,
            (None, None),
        ),
        (
            "series",
            "ambiguous_evidence",
            None,
            {"current": {"state": "value", "value": []}, "proposed_values": []},
            True,
            ("Changes made for you are paused for this field.", None),
        ),
        # Where the sources disagree the field's note says so, so the header
        # is left out and the note is kept (#2321).
        (
            "title",
            "evidence_sufficiency_manual",
            None,
            {
                "current": {"state": "value", "value": "Alice in Wonderland"},
                "proposed_values": _TWO,
                "notices": ["competing_evidence"],
            },
            False,
            (None, None),
        ),
        (
            "title",
            "evidence_sufficiency_manual",
            None,
            {
                "current": {"state": "value", "value": "Alice in Wonderland"},
                "proposed_values": _TWO,
                "notices": ["competing_evidence"],
            },
            True,
            ("Changes made for you are paused for this field.", None),
        ),
        # Without that note no other words state the reason, so the fallback
        # stays rather than leave the field without one.
        (
            "title",
            "evidence_sufficiency_manual",
            None,
            {"current": _EMPTY, "proposed_values": _TWO},
            False,
            (
                "No value was chosen for you, and no more specific reason is known.",
                None,
            ),
        ),
        # A current value no source confirms is named (#2321).
        (
            "title",
            "target_only_preservation",
            None,
            {
                "current": {"state": "value", "value": "Alice in Wonderland"},
                "proposed_values": _TWO,
            },
            False,
            (
                "No source confirms the current value, so changing it is left to you.",
                None,
            ),
        ),
        # Each remaining reason states itself, or leaves the header out where
        # the field says it already (#2326).
        (
            "title",
            "bibliographic_combination_unresolved",
            None,
            {"current": _EMPTY, "proposed_values": _TWO},
            False,
            (None, None),
        ),
        (
            "title",
            "bibliographic_combination_unresolved",
            None,
            {"current": _EMPTY, "proposed_values": _TWO},
            True,
            ("Changes made for you are paused for this field.", None),
        ),
        (
            "cover",
            "unsupported_destination",
            None,
            {"current": _EMPTY, "proposed_values": _ONE},
            False,
            (None, None),
        ),
        (
            "narrators",
            "unsupported_destination",
            None,
            {"current": _EMPTY, "proposed_values": _ONE},
            False,
            ("No source confirms narrators for this recording.", None),
        ),
        (
            "authors",
            "no_eligible_action",
            None,
            {"current": _EMPTY, "proposed_values": []},
            False,
            ("No source value meets the rules for choosing one for you.", None),
        ),
        (
            "authors",
            "unique_supported_preservation",
            None,
            {"current": _EMPTY, "proposed_values": []},
            False,
            ("No change is needed, so the current value stays.", None),
        ),
        (
            "title",
            "ambiguous_eligible_actions",
            None,
            {"current": _EMPTY, "proposed_values": _TWO},
            False,
            (
                "More than one source value meets the rules, so the choice is left to you.",
                None,
            ),
        ),
        (
            "publisher",
            "unique_supported_candidate",
            None,
            {"current": _EMPTY, "proposed_values": _ONE},
            False,
            (
                "This change is not made for you on this book, so it is left to you.",
                None,
            ),
        ),
        # A paused field still states the condition after its prefix (#1802).
        (
            "title",
            "isbn_title_material_conflict",
            None,
            {"current": _EMPTY, "proposed_values": _TWO},
            True,
            (
                "Changes made for you are paused for this field. The sources "
                "disagree about the work or title. Choose the title yourself.",
                "isbn_title_material_conflict",
            ),
        ),
        # A subtitle reason states its comparison condition, so the box drops
        # the repeat, paused or not (#1818).
        *(
            (
                "subtitle",
                code,
                None,
                {"current": _EMPTY, "proposed_values": _TWO},
                paused,
                (
                    (
                        "Changes made for you are paused for this field. "
                        if paused
                        else ""
                    )
                    + reason,
                    code,
                ),
            )
            for code, reason in (
                (
                    "subtitle_segment_provider_dissent",
                    "The sources disagree with splitting the title this way.",
                ),
                (
                    "subtitle_segment_decorated_consensus",
                    "The sources do not support splitting this text into a subtitle.",
                ),
            )
            for paused in (False, True)
        ),
    ),
)
def test_a_withheld_reason_names_the_condition_it_states(
    destination: str,
    reason: str | None,
    option: str | None,
    fields: dict[str, object],
    paused: bool,
    expected: tuple[str | None, str | None],
) -> None:
    """Library leaves out a restated notice by its code, never its words (#1802)."""
    from mechanical_librarian.application.review_web import _automatic_withheld
    from mechanical_librarian.domain.shadow_outcome import ShadowFieldOutcome

    outcome = (
        None
        if reason is None
        else cast(
            ShadowFieldOutcome,
            SimpleNamespace(reason_code=reason, policy_option=option),
        )
    )
    field = {"destination": destination, "notices": [], **fields}
    assert _automatic_withheld(field, outcome, destination, paused) == expected


def test_identifier_relationship_preserves_actual_claim_value() -> None:
    from mechanical_librarian.application.review_web import (
        _choice_evidence,
        _evidence_by_reference,
    )
    from tests.support.proposal_evidence import _image_unavailable_isbn_report

    report = _image_unavailable_isbn_report()
    evidence = _evidence_by_reference(report)
    for relationship in report.identifier_evidence:
        retained = evidence[relationship.reference]
        fact = json.loads(retained["fact"])
        assert retained["source"] in {"local", "provider_claim"}
        assert fact["kind"] == "isbn"
        expected = fact.get("value", fact.get("observed"))
        assert expected
        assert _choice_evidence(retained)["observation"] == f"ISBN: {expected}"
        changed = {**retained, "fact": json.dumps({**fact, "value": "9780593135204"})}
        assert _choice_evidence(changed)["observation"] == "ISBN: 9780593135204"


def test_choice_observation_never_repeats_its_label() -> None:
    """A local record that carries its own label is named once (#1286)."""
    from mechanical_librarian.application.review_web import _choice_observation

    def observed(value: str) -> str:
        return _choice_observation(
            {
                "source": "local",
                "fact": json.dumps({"kind": "isbn", "observed": value}),
            }
        )[0]

    assert observed("ISBN: 9780593135204") == "ISBN: 9780593135204"
    assert observed("isbn:9780593135204") == "ISBN: 9780593135204"
    # Negative controls: a bare value, and a label that is not the kind.
    assert observed("9780593135204") == "ISBN: 9780593135204"
    assert observed("ASIN: B0SYNE7P1K") == "ISBN: ASIN: B0SYNE7P1K"
    # A value that is only the label keeps it rather than reading empty.
    assert observed("ISBN:") == "ISBN: ISBN:"


def test_choice_observation_reads_a_running_time_in_hours_and_minutes() -> None:
    """A recorded running time never reaches the owner as raw seconds (#1286)."""
    from mechanical_librarian.application.review_web import _choice_observation

    def observed(value: object) -> str:
        return _choice_observation(
            {
                "source": "local",
                "fact": json.dumps({"kind": "duration", "value": value}),
            }
        )[0]

    assert observed("43200.000") == "Running time: 12 h"
    assert observed("30846.400") == "Running time: 8 h 34 min"
    assert observed(90) == "Running time: 1 min 30 s"
    assert observed("0.000") == "Running time: 0 s"
    # Negative controls: an unreadable or negative value is not a running time.
    assert observed("unstated") == "Running time: unstated"
    assert observed(-5) == "Running time: -5"


@pytest.mark.parametrize(
    "fact",
    [
        None,
        "{",
        "[]",
        '{"kind":"isbn","value":{"secret":"never displayed"}}',
        '{"kind":"isbn","value":["never displayed",null]}',
    ],
)
def test_choice_observation_does_not_invent_nested_values(fact: str | None) -> None:
    from mechanical_librarian.application.review_web import _choice_observation

    text, language = _choice_observation({"source": "provider_claim", "fact": fact})
    assert language is None
    assert "never displayed" not in text
    assert "supports" not in text


@pytest.mark.parametrize("provider", [None, "unknown-provider"])
def test_unknown_choice_authority_is_observation_not_corroboration(
    provider: str | None,
) -> None:
    from mechanical_librarian.application.review_web import _choice_evidence

    projected = _choice_evidence(
        {
            "source": "provider_claim",
            "provider": provider,
            "fact": '{"kind":"isbn","value":"9780593135204"}',
        }
    )
    assert projected == {
        "language": None,
        "observation": "ISBN: 9780593135204",
        "role": "external_observation",
        "source": "Unnamed source",
    }


@pytest.mark.parametrize("backup_ready", [True, False, None])
def test_activity_history_defers_permission_fields(backup_ready: bool | None) -> None:
    from mechanical_librarian.interfaces.web.app import (
        _ActivityPermissionReadiness,
        _ActivityResponse,
    )

    application = FakeActivityApplication()
    history = application.activity()
    assert _ActivityResponse.model_validate(history).backup_ready is None
    permission = application.activity_permission_readiness()
    permission["backup_ready"] = backup_ready
    checked = _ActivityPermissionReadiness.model_validate(permission)
    assert checked.backup_ready is backup_ready
    assert checked.plan.total == 2
    if backup_ready is not None:
        with pytest.raises(ValidationError):
            _ActivityResponse.model_validate({**history, "backup_ready": backup_ready})
    with pytest.raises(ValidationError):
        _ActivityResponse.model_validate({**history, "plan": permission["plan"]})
    for field in ("backup_ready", "example"):
        with pytest.raises(ValidationError):
            _ActivityResponse.model_validate(
                {key: value for key, value in history.items() if key != field}
            )


@pytest.fixture
def canonical_attention_pair():
    report = _report()
    case = ReviewCase.create(evaluate_report(report), report)
    return case, report


def test_attention_consecutive_documents_keep_row_specific_classification():
    from tests.support.proposal_evidence import retained_decoration_report

    report = retained_decoration_report("subtitle")
    case = ReviewCase.create(evaluate_report(report), report)
    flags = (
        (1, None, None, False),
        (2, None, None, True),
        (3, "abstention", None, True),
        (4, None, "automatic_safety_suspended", False),
    )
    rows = tuple(
        (case.to_json(), report.to_json(), "title", *flag, False, None)
        for flag in flags
    )
    expected = [
        item
        for count, outcome, cause, policy in flags
        if (
            item := _attention_item(
                *_case_and_report(case.to_json(), report.to_json()),
                "title",
                count,
                outcome,
                cause,
                policy,
            )
        )
        is not None
    ]
    repository = Mock()
    repository.read_review_attention.return_value = ReviewAttentionSnapshot(
        rows, len(rows)
    )
    with patch(
        "mechanical_librarian.application.review_web._case_and_report",
        wraps=_case_and_report,
    ) as parse:
        page = BrowseReviewLibrary(repository).attention(
            search=None, limit=10, cursor=None
        )
    parse.assert_called_once_with(case.to_json(), report.to_json())
    assert page["items"] == expected
    assert [item["work_attention_count"] for item in expected] == [2, 3, 4]
    assert [item["classification_reason"] for item in expected] == [
        "This field needs your choice.",
        "This field needs your choice.",
        "Automatic is paused, so this field needs your choice.",
    ]
    assert page["total"] == 4 and page["next_cursor"] is None


@pytest.mark.parametrize(
    "changed", ("case", "report", "both", "case_subclass", "report_subclass")
)
def test_attention_equal_ids_never_replace_exact_document_validation(
    canonical_attention_pair, changed
):
    case, report = canonical_attention_pair
    original = (case.to_json(), report.to_json())
    documents = list(original)

    class Document(str):
        pass

    if changed.endswith("subclass"):
        index = 0 if changed == "case_subclass" else 1
        documents[index] = Document(documents[index])
    else:
        for index in (
            (0, 1) if changed == "both" else (0,) if changed == "case" else (1,)
        ):
            value = json.loads(documents[index])
            value["unexpected"] = (
                True  # The claimed case/report identities are unchanged.
            )
            documents[index] = json.dumps(value)
    rows = tuple(
        (*pair, "title", 1, None, None, False, False, None)
        for pair in (original, documents)
    )
    repository = Mock()
    repository.read_review_attention.return_value = ReviewAttentionSnapshot(rows, 2)
    with (
        patch(
            "mechanical_librarian.application.review_web._case_and_report",
            wraps=_case_and_report,
        ) as parse,
        pytest.raises(ReviewWebError, match="unavailable") as failure,
    ):
        BrowseReviewLibrary(repository).attention(search=None, limit=1, cursor=None)
    assert parse.call_count == 2  # Even the lookahead row must validate.
    assert isinstance(failure.value.__cause__, ReviewWebError)
    refusal = failure.value.__cause__.__cause__
    assert type(refusal) is ReviewBrowseValueError
    assert (
        str(refusal)
        == {
            "case": "review browse case is invalid",
            "report": "review browse report is invalid",
            "both": "review browse case is invalid",
            "case_subclass": "review browse document is invalid",
            "report_subclass": "review browse document is invalid",
        }[changed]
    )


def test_attention_revalidates_each_raw_page_and_fresh_request(
    canonical_attention_pair,
):
    case, report = canonical_attention_pair
    documents = (case.to_json(), report.to_json())
    rows = tuple(
        (*documents, destination, 1, None, None, False, False, None)
        for destination in ("authors", "authors", "title")
    )
    repository = Mock()
    repository.read_review_attention.side_effect = (
        lambda search, limit, offset, labels: ReviewAttentionSnapshot(
            rows[offset : offset + limit], len(rows)
        )
    )
    browse = BrowseReviewLibrary(repository)
    with patch(
        "mechanical_librarian.application.review_web._case_and_report",
        wraps=_case_and_report,
    ) as parse:
        first = browse.attention(search=None, limit=1, cursor=None)
        assert parse.call_count == 2
        second = browse.attention(search=None, limit=1, cursor=None)
        assert parse.call_count == 4
    assert first == second
    assert [item["destination"] for item in first["items"]] == ["title"]
    assert first["total"] == 3 and first["next_cursor"] is None
    assert [
        call.args[2] for call in repository.read_review_attention.call_args_list
    ] == [0, 2, 0, 2]


def test_library_item_projects_proposals_without_the_canonical_case(
    canonical_attention_pair,
):
    case, report = canonical_attention_pair
    with (
        patch.object(ReviewCase, "from_json", side_effect=AssertionError),
        patch.object(MetadataReport, "from_json", side_effect=AssertionError),
        patch.object(ProposalSet, "from_json", side_effect=AssertionError),
    ):
        item = _library_item(case.to_json(), report.to_json(), ())
    assert item["title"] == "Title"
    assert item["attention_count"] == 1
    assert item["attention_state"] == "needs_attention"
    assert item["detail_url"] == f"/review/{case.review_case_id}"
    dispositions = item["dispositions"]
    assert type(dispositions) is list
    assert "unresolved_choice" in dispositions


def test_attention_nonconsecutive_pair_is_parsed_again(canonical_attention_pair):
    case, report = canonical_attention_pair
    other_report = _report(title="Other")
    other_case = ReviewCase.create(evaluate_report(other_report), other_report)
    rows = tuple(
        (
            selected_case.to_json(),
            selected_report.to_json(),
            "title",
            1,
            None,
            None,
            False,
            False,
            None,
        )
        for selected_case, selected_report in (
            (case, report),
            (other_case, other_report),
            (case, report),
        )
    )
    repository = Mock()
    repository.read_review_attention.return_value = ReviewAttentionSnapshot(rows, 3)
    with patch(
        "mechanical_librarian.application.review_web._case_and_report",
        wraps=_case_and_report,
    ) as parse:
        page = BrowseReviewLibrary(repository).attention(
            search=None, limit=10, cursor=None
        )
    assert parse.call_count == 3
    assert [item["title"] for item in page["items"]] == ["Title", "Other", "Title"]


def _throttle_row(
    connection: str,
    adapter: str,
    scope: str,
    state: str,
    reason: str | None,
    deferred: int,
    next_eligible_at: int | None = None,
    waiting_since: int | None = None,
) -> dict[str, object]:
    return {
        "connection": connection,
        "adapter": adapter,
        "scope": scope,
        "state": state,
        "next_eligible_at": next_eligible_at,
        "reason": reason,
        "deferred": deferred,
        "waiting_since": waiting_since,
    }


@pytest.mark.parametrize(
    ("rows", "providers", "entries"),
    (
        pytest.param(
            (
                _throttle_row(
                    "google-a",
                    "google_books",
                    "books",
                    "waiting",
                    "burst_throttled",
                    3,
                    90,
                ),
                _throttle_row(
                    "google-b",
                    "google_books",
                    "books",
                    "waiting",
                    "quota_exhausted",
                    4,
                    70,
                ),
            ),
            {"google-a": False, "google-b": False},
            [("books", "google_books", "waiting", 7, 70, "add_api_key")],
            id="two-keyless-google-instances-summed",
        ),
        pytest.param(
            (
                _throttle_row(
                    "google",
                    "google_books",
                    "books",
                    "waiting",
                    "burst_throttled",
                    1,
                    9,
                ),
                _throttle_row(
                    "google", "google_books", "audio", "dormant", "authentication", 2
                ),
            ),
            {"google": False},
            [
                ("audio", "google_books", "dormant", 2, None, "check_api_key"),
                ("books", "google_books", "waiting", 1, 9, "add_api_key"),
            ],
            id="split-by-library",
        ),
        pytest.param(
            (
                _throttle_row(
                    "google-a", "google_books", "books", "exhausted", None, 1
                ),
                _throttle_row("google-b", "google_books", "books", "dormant", None, 1),
                _throttle_row(
                    "google-c", "google_books", "books", "waiting", None, 1, 5
                ),
                _throttle_row("google-d", "google_books", "books", "fanout", None, 1),
            ),
            {},
            [("books", "google_books", "checking", 4, 5, None)],
            id="checking-precedes-waiting-dormant-exhausted",
        ),
        pytest.param(
            (
                _throttle_row(
                    "google-a", "google_books", "books", "exhausted", None, 1
                ),
                _throttle_row("google-b", "google_books", "books", "dormant", None, 1),
            ),
            {},
            [("books", "google_books", "dormant", 2, None, None)],
            id="dormant-precedes-exhausted",
        ),
        pytest.param(
            (
                _throttle_row(
                    "google", "google_books", "books", "waiting", "rate_limited", 0, 4
                ),
            ),
            {"google": True},
            [("books", "google_books", "waiting", 0, 4, None)],
            id="google-with-a-key-has-no-remedy",
        ),
        pytest.param(
            (
                _throttle_row(
                    "google", "google_books", "books", "waiting", "rate_limited", 2, 4
                ),
            ),
            {},
            [("books", "google_books", "waiting", 2, 4, None)],
            id="unknown-instance-has-no-remedy",
        ),
        pytest.param(
            (
                _throttle_row(
                    "hc", "hardcover", "books", "waiting", "burst_throttled", 2, 4
                ),
            ),
            {"hc": False},
            [("books", "hardcover", "waiting", 2, 4, None)],
            id="throttled-hardcover-has-no-remedy",
        ),
        pytest.param(
            (_throttle_row("hc", "hardcover", "books", "dormant", "authorization", 2),),
            {"hc": True},
            [("books", "hardcover", "dormant", 2, None, "check_api_key")],
            id="hardcover-key-check",
        ),
        pytest.param(
            (
                _throttle_row(
                    "ol", "open_library", "books", "waiting", "transient", 0, 4
                ),
                _throttle_row(
                    "ol", "open_library", "audio", "dormant", "authentication", 0
                ),
            ),
            {"ol": False},
            [],
            id="nothing-deferred-and-not-throttled-is-dropped",
        ),
        pytest.param(
            (
                _throttle_row(
                    "google", "google_books", "books", "exhausted", "rate_limited", 0
                ),
                _throttle_row(
                    "hc", "hardcover", "books", "exhausted", "burst_throttled", 1
                ),
            ),
            {"google": True, "hc": True},
            [("books", "hardcover", "exhausted", 1, None, None)],
            id="exhausted-throttle-with-nothing-deferred-is-dropped",
        ),
        pytest.param(
            (
                _throttle_row(
                    "spent", "google_books", "books", "exhausted", "rate_limited", 0
                ),
                _throttle_row(
                    "busy", "google_books", "books", "waiting", "transient", 3, 4
                ),
            ),
            {"spent": False, "busy": False},
            # The dropped throttle lends its keyless sibling no key remedy.
            [("books", "google_books", "waiting", 3, 4, None)],
            id="dropped-member-leaves-its-group-unchanged",
        ),
    ),
)
def test_provider_throttling_view_totals_each_library_and_source(
    rows: tuple[dict[str, object], ...],
    providers: dict[str, bool],
    entries: list[tuple[object, ...]],
) -> None:
    from mechanical_librarian.application.review_application import (
        provider_throttling_view,
    )

    view = provider_throttling_view(rows, providers, 4, "available")

    assert (4, "available") == (view["generation"], view["retry"])
    assert entries == [
        (
            entry["library"],
            entry["adapter"],
            entry["state"],
            entry["deferred"],
            entry["next_retry_at"],
            entry["remedy"],
        )
        for entry in cast("list[dict[str, object]]", view["entries"])
    ]
    assert all(
        set(entry)
        == {
            "library",
            "adapter",
            "state",
            "reasons",
            "deferred",
            "next_retry_at",
            "remedy",
            "notice_at",
            "untried",
        }
        for entry in cast("list[dict[str, object]]", view["entries"])
    )


def test_a_removed_account_leaves_no_limit_on_the_account_that_remains() -> None:
    """Its limit is left out once nothing waits on it; waiting lookups still show."""
    from mechanical_librarian.application.review_application import (
        provider_throttling_view,
    )

    def shown(connection: str, deferred: int) -> list[tuple[object, object]]:
        view = provider_throttling_view(
            (
                _throttle_row(
                    connection,
                    "google_books",
                    "books",
                    "waiting",
                    "quota_exhausted",
                    deferred,
                    90,
                ),
            ),
            {"google-a": True, "google-b": True},
            1,
            "available",
            libraries=cast(
                "tuple[LibraryConfiguration, ...]",
                (
                    SimpleNamespace(name="books", provider_connections=("google-b",)),
                    SimpleNamespace(name="audio", provider_connections=("google-a",)),
                ),
            ),
        )
        return [
            (entry["library"], entry["deferred"])
            for entry in cast("list[dict[str, object]]", view["entries"])
        ]

    assert [] == shown("google-a", 0)
    assert [("books", 2)] == shown("google-a", 2)
    assert [("books", 0)] == shown("google-b", 0)


@pytest.mark.parametrize(
    ("waiting_since", "notice_at"),
    (
        pytest.param((500, 200), 86_600, id="earliest-member-wait"),
        pytest.param((None, 300), 86_700, id="member-in-a-quota-wait-is-skipped"),
        pytest.param((None, None), None, id="every-member-in-a-quota-wait"),
        pytest.param(
            (8_640_000_000_000, None),
            8_640_000_000_000,
            id="capped-at-the-largest-timestamp",
        ),
    ),
)
def test_provider_throttling_notice_is_a_day_after_the_longest_wait(
    waiting_since: tuple[int | None, int | None], notice_at: int | None
) -> None:
    from mechanical_librarian.application.review_application import (
        provider_throttling_view,
    )

    rows = tuple(
        _throttle_row(
            name,
            "google_books",
            "books",
            "waiting",
            "quota_exhausted" if since is None else "burst_throttled",
            1,
            90,
            since,
        )
        for name, since in zip(("google-a", "google-b"), waiting_since, strict=True)
    )
    view = provider_throttling_view(rows, {}, 1, "available")
    assert [notice_at] == [
        entry["notice_at"] for entry in cast("list[dict[str, object]]", view["entries"])
    ]


@pytest.mark.parametrize(
    ("members", "state", "reasons", "untried"),
    (
        pytest.param(
            (("waiting", "transient"), ("waiting", None)),
            "waiting",
            ["transient"],
            True,
            id="one-connection-failed-and-one-not-tried-yet",
        ),
        pytest.param(
            (("waiting", "transient"), ("exhausted", None)),
            "waiting",
            ["transient"],
            False,
            id="a-connection-with-no-retry-left-is-not-waited-for",
        ),
        pytest.param(
            (("waiting", "transient"), ("waiting", "rate_limited")),
            "waiting",
            ["rate_limited", "transient"],
            False,
            id="every-connection-tried",
        ),
        pytest.param(
            (("waiting", "transient"), ("dormant", None)),
            "waiting",
            ["transient"],
            False,
            id="a-dormant-connection-is-not-waited-for",
        ),
        pytest.param(
            (("waiting", None),), "waiting", [], True, id="one-connection-untried"
        ),
        pytest.param(
            (("checking", None),), "checking", [], True, id="one-connection-checking"
        ),
        pytest.param(
            (("fanout", None),), "checking", [], True, id="one-connection-in-fanout"
        ),
        pytest.param(
            (("dormant", None),), "dormant", [], False, id="one-connection-dormant"
        ),
        pytest.param(
            (("exhausted", None),),
            "exhausted",
            [],
            False,
            id="one-connection-exhausted",
        ),
    ),
)
def test_provider_throttling_entry_says_while_a_connection_is_untried(
    members: tuple[tuple[str, str | None], ...],
    state: str,
    reasons: list[str],
    untried: bool,
) -> None:
    from mechanical_librarian.application.review_application import (
        provider_throttling_view,
    )

    rows = tuple(
        _throttle_row(
            f"google-{index}",
            "google_books",
            "books",
            member,
            reason,
            1,
            90 if member == "waiting" else None,
        )
        for index, (member, reason) in enumerate(members)
    )
    view = provider_throttling_view(rows, {}, 2, "available")
    # The state, reasons and count the owner reads are as they were (#1494).
    assert [(state, reasons, len(members), untried)] == [
        (entry["state"], entry["reasons"], entry["deferred"], entry["untried"])
        for entry in cast("list[dict[str, object]]", view["entries"])
    ]


def test_preparation_read_carries_value_free_provider_throttling(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    from mechanical_librarian.application.review_application import (
        provider_throttling_view,
    )

    configuration = ReviewWebConfiguration(
        tls_certificate_file="/synthetic/review.crt",
        tls_private_key_file="/synthetic/review.key",
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
    )
    rows = (
        _throttle_row(
            "private-google-instance",
            "google_books",
            "books",
            "waiting",
            "burst_throttled",
            214,
            90,
            100,
        ),
    )
    web.client = TestClient(
        create_transport_test_app(
            web.repository,
            configuration,
            clock=lambda: web.now,
            review_preparation=FakePreparation(),
            provider_throttling=lambda: provider_throttling_view(
                rows,
                {"private-google-instance": False},
                3,
                "available",
                (("books", "google_books"),),
            ),
        ),
        base_url="https://review.test",
    )
    web.login()
    response = web.client.get("/api/v1/review-preparation")
    assert response.status_code == 200
    assert response.json()["schema_version"] == REVIEW_PREPARATION_SCHEMA
    assert response.json()["provider_throttling"] == {
        "generation": 3,
        "retry": "available",
        "entries": [
            {
                "library": "books",
                "adapter": "google_books",
                "state": "waiting",
                "reasons": ["burst_throttled"],
                "deferred": 214,
                "next_retry_at": 90,
                "remedy": "add_api_key",
                "notice_at": 86_500,
                "untried": False,
            }
        ],
        "answered": [{"library": "books", "adapter": "google_books"}],
    }
    assert "private-google-instance" not in response.text


def _retry_client(
    web: ReviewWebContext[_CloseRecordingRepository], settings: object | None
) -> None:
    configuration = ReviewWebConfiguration(
        tls_certificate_file="/synthetic/review.crt",
        tls_private_key_file="/synthetic/review.key",
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
    )
    web.client = TestClient(
        create_transport_test_app(
            web.repository,
            configuration,
            clock=lambda: web.now,
            settings=cast("Any", settings),
        ),
        base_url="https://review.test",
    )


def _retry_settings_document(generation: int):
    from mechanical_librarian.domain.owner_settings import OwnerSettingsDocument

    return OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": 1,
            "connections": [
                {"name": "primary", "endpoint": "https://library.example.invalid"}
            ],
            "libraries": [
                {
                    "name": "books",
                    "connection": "primary",
                    "library_id": "library-1",
                    "media_kind": "ebook",
                }
            ],
            "provider_recovery_generation": generation,
        }
    )


def test_provider_recovery_retry_raises_the_generation_exactly_once(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    import sqlite3

    from mechanical_librarian.adapters.persistence.documents import _canonical_json
    from mechanical_librarian.adapters.persistence.owner_settings import (
        OwnerSettingsStore,
    )
    from mechanical_librarian.application.owner_settings import (
        OwnerSettingsOperations,
    )

    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.execute(
        "CREATE TABLE owner_settings (singleton INTEGER PRIMARY KEY,revision INTEGER NOT NULL,document TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE owner_setting_secrets (field_id TEXT PRIMARY KEY,value TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO owner_settings VALUES(1,1,?)",
        (_canonical_json(_retry_settings_document(4).model_dump()),),
    )
    connection.execute(
        "INSERT INTO owner_setting_secrets VALUES('connection.primary.key','old-secret-1234')"
    )
    connection.commit()
    _retry_client(web, OwnerSettingsOperations(OwnerSettingsStore(connection)))
    route = "/api/v1/provider-recovery/retry"
    body = {"expected_generation": 4}
    assert web.client.post(route, json=body, headers=web.origin).status_code == 401
    session = web.login()
    csrf = {**web.origin, "x-csrf-token": session["csrf_token"]}
    assert web.client.post(route, json=body, headers=web.origin).status_code == 422
    assert (
        web.client.post(
            route, json=body, headers={**web.origin, "x-csrf-token": "bad"}
        ).status_code
        == 403
    )
    for invalid in (
        {"expected_generation": True},
        {"expected_generation": 0},
        {"expected_generation": "4"},
        {"expected_generation": 4, "generation": 5},
        {},
    ):
        assert web.client.post(route, json=invalid, headers=csrf).status_code == 422
    oversized = web.client.post(
        route,
        content=b"{" + b"x" * 4096,
        headers={**csrf, "content-type": "application/json"},
    )
    assert oversized.status_code == 413
    assert OwnerSettingsStore(connection).read().document.revision == 1

    raised = web.client.post(route, json=body, headers=csrf)
    assert raised.status_code == 200, raised.text
    assert raised.json()["document"]["provider_recovery_generation"] == 5
    assert raised.json()["document"]["revision"] == 2
    assert "old-secret" not in raised.text
    repeated = web.client.post(route, json=body, headers=csrf)
    assert repeated.status_code == 409
    assert repeated.json()["error"] == {"code": "provider_recovery_stale"}
    stored = OwnerSettingsStore(connection).read().document
    assert (stored.revision, stored.provider_recovery_generation) == (2, 5)
    # Nothing but the generation and its revision moved.
    assert stored.model_dump() == _retry_settings_document(5).model_dump() | {
        "revision": 2
    }
    connection.close()
    unavailable = web.client.post(route, json={"expected_generation": 5}, headers=csrf)
    assert unavailable.status_code == 503
    assert unavailable.json()["error"] == {"code": "settings_unavailable"}


@pytest.mark.parametrize("expected", (3, 4), ids=("current", "mismatched"))
def test_provider_recovery_retry_refuses_file_authority_first(
    web: ReviewWebContext[_CloseRecordingRepository], expected: int
) -> None:
    from mechanical_librarian.application.owner_settings import (
        FileOwnerSettingsRepository,
        OwnerSettingsOperations,
    )

    _retry_client(
        web,
        OwnerSettingsOperations(
            FileOwnerSettingsRepository(_retry_settings_document(3))
        ),
    )
    session = web.login()
    locked = web.client.post(
        "/api/v1/provider-recovery/retry",
        json={"expected_generation": expected},
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert locked.status_code == 409
    assert locked.json()["error"] == {
        "code": "settings_managed_by_file",
        "managed_by_file": "/data/config.json",
    }


def test_provider_recovery_retry_without_settings_is_unavailable(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    _retry_client(web, None)
    session = web.login()
    response = web.client.post(
        "/api/v1/provider-recovery/retry",
        json={"expected_generation": 1},
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert response.status_code == 503
    assert response.json()["error"] == {"code": "settings_unavailable"}


def test_an_edition_narrator_choice_names_the_audio_edition_it_came_from() -> None:
    """Edition references reach the packet and the owner's choice (#1642)."""
    from mechanical_librarian.domain.proposal_set import evaluate_report
    from mechanical_librarian.domain.review_case import ReviewCase
    from mechanical_librarian.domain.shadow_review import ShadowReviewPacket
    from tests.support.hardcover_work_route import (
        LOCAL_SECONDS,
        NARRATOR,
        audio_edition,
        hardcover_work_report,
    )

    # Two editions crediting the same cast are told apart by number and
    # runtime (#1642).
    report = hardcover_work_report(
        editions=(
            audio_edition(3),
            audio_edition(4, seconds=LOCAL_SECONDS - 60),
        )
    )
    proposal = evaluate_report(report)
    narrators = next(
        value for value in proposal.results if value.destination.value == "narrators"
    )
    (alternative,) = narrators.alternatives
    edition_references = {
        claim.reference
        for provider in report.providers
        for edition in provider.audio_editions
        for claim in edition.claims
    }
    assert set(alternative.evidence_references) <= edition_references
    packet = ShadowReviewPacket.create(
        ReviewCase.create(proposal, report), proposal, report
    )
    assert set(alternative.evidence_references) <= {
        citation["citation_id"] for citation in packet.citations
    }
    data = narrators.to_data()
    contexts = _choice_contexts(
        cast("list[dict[str, object]]", data["alternatives"]),
        data,
        report,
        {"state": "missing", "value": None},
    )
    proposed = contexts[1]
    assert sorted(
        cast("list[dict[str, str]]", proposed["evidence"]),
        key=lambda row: row["observation"],
    ) == [
        {
            "language": None,
            "observation": f"Narration credit: {NARRATOR} (Edition 3, 16 h 11 min)",
            "role": "external_corroboration",
            "source": "Hardcover audio edition",
        },
        {
            "language": None,
            "observation": f"Narration credit: {NARRATOR} (Edition 4, 16 h 10 min)",
            "role": "external_corroboration",
            "source": "Hardcover audio edition",
        },
    ]
    assert proposed["rationale"] == "Hardcover audio edition"
    assert provider_source_labels(report, list(alternative.evidence_references)) == [
        "Hardcover audio edition"
    ]
    assert set(alternative.evidence_references) <= set(_evidence_by_reference(report))


@pytest.mark.parametrize(
    ("release_date", "stated"),
    (
        ("1999-05-01", "1999-05-01"),
        # Its January 1 states the year; the supplied date stays (#2218).
        ("1999-01-01", "1999, given as 1999-01-01"),
    ),
)
def test_a_work_route_date_reads_as_the_books_first_publication(
    release_date: str, stated: str
) -> None:
    """The owner can tell a work date from an edition's release (#1642)."""
    from mechanical_librarian.domain.proposal_set import evaluate_report
    from tests.support.hardcover_work_route import hardcover_work_report

    report = hardcover_work_report(release_date=release_date)
    date = next(
        value
        for value in evaluate_report(report).results
        if value.destination.value == "publishedDate"
    )
    data = date.to_data()
    contexts = _choice_contexts(
        cast("list[dict[str, object]]", data["alternatives"]),
        data,
        report,
        {"state": "missing", "value": None},
    )
    assert contexts[1]["evidence"] == [
        {
            "language": None,
            "observation": f"First published (book): {stated}",
            "role": "external_corroboration",
            "source": "Hardcover",
        }
    ]


@pytest.mark.parametrize(
    ("written", "reason"),
    (
        ("1999", "Your settings write this date as its year."),
        ("1999-05-01", "Your settings choose this value."),
    ),
)
def test_a_date_written_as_its_year_says_so_on_its_card(
    written: str, reason: str
) -> None:
    """The card holds the whole date, so it never says it is what is written
    (#2992)."""
    from mechanical_librarian.domain.proposal_set import evaluate_report
    from tests.support.hardcover_work_route import hardcover_work_report

    report = hardcover_work_report(release_date="1999-05-01")
    data = next(
        value
        for value in evaluate_report(report).results
        if value.destination.value == "publishedDate"
    ).to_data()
    alternatives = cast("list[dict[str, object]]", data["alternatives"])
    contexts = _choice_contexts(
        alternatives,
        data,
        report,
        {"state": "missing", "value": None},
        {
            "outcome": "candidate",
            "candidate_id": alternatives[0]["alternative_id"],
            "selected_value": {"kind": "text", "value": written},
        },
    )
    assert contexts[1]["recommendation_reason"] == reason


def _retained_cover_candidate(**changed: object) -> dict[str, object]:
    """A retained candidate the decoder refused, as the API states it (#1362)."""
    return {
        "artifact_id": "cover_" + "9" * 64,
        "candidate_kind": "retained",
        "deterministic_citations": ["cover_ref_" + "1" * 64],
        "deterministic_rank": None,
        "deterministic_rank_key": None,
        "height": None,
        "identity": None,
        "incumbent": False,
        "match_state": "match_not_confirmed",
        "match_reason": None,
        "observation": None,
        "original_sha256": "9" * 64,
        "ordinal": 2,
        "preview_sha256": None,
        "reference": "cover_ref_" + "1" * 64,
        "selectable": True,
        "manual_eligible": True,
        "source_kinds": ["retained"],
        "state": "available",
        "transport_sha256": None,
        "width": None,
        **changed,
    }


_PREVIEW = {
    "height": 600,
    "preview_sha256": "a" * 64,
    "transport_sha256": "a" * 64,
    "width": 400,
}


def test_only_a_retained_cover_candidate_may_have_no_preview() -> None:
    from mechanical_librarian.interfaces.web.app import _CoverCandidate

    _CoverCandidate.model_validate(_retained_cover_candidate())
    _CoverCandidate.model_validate(_retained_cover_candidate(**_PREVIEW))
    for key in _PREVIEW:
        # A partial set is never a candidate the page can show or not show.
        with pytest.raises(ValidationError):
            _CoverCandidate.model_validate(
                _retained_cover_candidate(**{**_PREVIEW, key: None})
            )
    for kind, sources in (("candidate", ["hardcover"]), ("larger_copy", ["abs"])):
        with pytest.raises(ValidationError):
            _CoverCandidate.model_validate(
                _retained_cover_candidate(candidate_kind=kind, source_kinds=sources)
            )
        _CoverCandidate.model_validate(
            _retained_cover_candidate(
                candidate_kind=kind, source_kinds=sources, **_PREVIEW
            )
        )


def test_library_progress_answers_library_counts_and_attention_fields(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    """`GET /api/v1/library/progress` (#1335): counts and library names only."""
    unmatched = _report(title="Private unmatched title", actionable=False)
    web.repository.browse_without_cases.append(
        MetadataReport.create(
            target=TargetFacts(
                unmatched.target.connection,
                "audiobooks",
                "private-item-2",
                unmatched.target.fields,
            ),
            file=unmatched.file,
            local_claims=unmatched.local_claims,
            local_reasons=unmatched.local_reasons,
            providers=unmatched.providers,
        )
    )
    assert web.client.get("/api/v1/library/progress").status_code == 401
    web.login()

    response = web.client.get("/api/v1/library/progress")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "totals": {
            "all": 2,
            "needs_attention": 1,
            "no_attention_needed": 0,
            "not_matched": 1,
            "preparation_failed": 0,
            "flagged": 0,
            "new": 0,
        },
        # No settings name either library: each reads as its stable name, and
        # the unconfigured names come alphabetically.
        "libraries": [
            {
                "connection": "primary",
                "counts": {
                    "all": 1,
                    "needs_attention": 0,
                    "no_attention_needed": 0,
                    "not_matched": 1,
                    "preparation_failed": 0,
                    "flagged": 0,
                    "new": 0,
                },
                "library": "audiobooks",
                "library_display_name": "audiobooks",
            },
            {
                "connection": "primary",
                "counts": {
                    "all": 1,
                    "needs_attention": 1,
                    "no_attention_needed": 0,
                    "not_matched": 0,
                    "preparation_failed": 0,
                    "flagged": 0,
                    "new": 0,
                },
                "library": "ebooks",
                "library_display_name": "ebooks",
            },
        ],
        "fields": [{"destination": "title", "need_you": 1}],
    }
    library = web.client.get("/api/v1/library?lens=all")
    assert library.json()["counts"] == body["totals"]
    attention = web.client.get("/api/v1/attention")
    assert [item["destination"] for item in attention.json()["items"]] == ["title"]
    for private in (
        "Private unmatched title",
        "private-item-2",
        "item-1",
        web.case.review_case_id,
        "report_",
    ):
        assert private not in response.text

    with patch.object(
        web.repository,
        "read_review_library_progress",
        side_effect=MetadataReportError("review library is unavailable"),
    ):
        refused = web.client.get("/api/v1/library/progress")
    assert refused.status_code == 503
    assert refused.json() == {
        "error": {"code": "unavailable"},
        "schema_version": "review-error-v1",
    }


def test_library_progress_model_is_closed_and_bounded() -> None:
    from mechanical_librarian.interfaces.web.app import _LibraryProgressResponse

    counts = {
        "all": 1,
        "needs_attention": 1,
        "no_attention_needed": 0,
        "not_matched": 0,
        "preparation_failed": 0,
        "flagged": 0,
        "new": 0,
    }
    valid: dict[str, Any] = {
        "totals": counts,
        "libraries": [
            {
                "connection": "primary",
                "counts": counts,
                "library": "ebooks",
                "library_display_name": "Reading Room",
            }
        ],
        "fields": [{"destination": "cover", "need_you": 1}],
    }
    assert _LibraryProgressResponse.model_validate(valid).model_dump() == valid
    for invalid in (
        {**valid, "run_id": "run"},
        {**valid, "libraries": [{**valid["libraries"][0], "item": "item-1"}]},
        {**valid, "fields": [{"destination": "cover", "need_you": 0}]},
        {**valid, "fields": [{"destination": "shelf", "need_you": 1}]},
        {**valid, "fields": [{"destination": "title", "need_you": 1}] * 17},
        {**valid, "totals": {**counts, "all": -1}},
    ):
        with pytest.raises(ValidationError):
            _LibraryProgressResponse.model_validate(invalid)


@pytest.mark.parametrize("path", ("/api/v1/library/progress", "/api/v1/library"))
def test_library_reads_answer_503_once_admission_closes(
    web: ReviewWebContext[_CloseRecordingRepository], path: str
) -> None:
    """A closing application refuses a browse read as 503, never 500 (#1335)."""
    web.login()
    assert web.client.get(path).status_code == 200
    # Shutdown closes admission; the read is refused before it starts.
    web.client.app.state.review_application._admission.close()

    refused = web.client.get(path)

    assert refused.status_code == 503, refused.text
    assert refused.json() == {
        "error": {"code": "unavailable"},
        "schema_version": "review-error-v1",
    }


_EVERY_FIXED_ROLE = "+".join(
    (
        "author",
        "editor",
        "translator",
        "illustrator",
        "foreword",
        "designer",
        "photographer",
        "cartographer",
        "adapter",
        "other",
    )
)


def test_a_report_shows_a_contributor_with_every_fixed_role(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    """A contributor keeps all their roles, joined with `+`: every fixed
    role at once is 94 characters, past the free-text role bound, and the
    report detail still shows it."""
    role = _EVERY_FIXED_ROLE
    report = MetadataReport.create(
        target=TargetFacts(
            "primary", "ebooks", "item-8", default_target_fields("Many hats")
        ),
        file=FileFacts(0, "c" * 64, "d" * 64),
        local_claims=(
            LocalClaim.create(
                kind=ClaimKind.CONTRIBUTOR,
                observed="Many Hats",
                canonical="Many Hats",
                excerpt="Many Hats",
                applicability="not_applicable",
                basis="package_metadata",
                checksum="not_applicable",
                applicability_basis="not_applicable",
                role=role,
                occurrence=1,
            ),
        ),
        local_reasons=("package_contributor",),
        providers=(),
    )
    web.repository.browse_without_cases.append(report)
    web.login()
    response = web.client.get(
        "/api/v1/library/report?connection=primary&library=ebooks&item=item-8"
    )
    assert response.status_code == 200, response.text
    assert [entry["role"] for entry in response.json()["evidence"]] == [role]


def test_a_report_shows_a_provider_contributor_with_every_fixed_role(
    web: ReviewWebContext[_CloseRecordingRepository],
) -> None:
    """A provider's contributor keeps the same joined roles on the report."""
    from dataclasses import replace

    from mechanical_librarian.domain.metadata_report import (
        _provider_reference_data,
        stable_reference,
    )
    from tests.support.audiobook_reports import admitted_audiobook_report

    role = _EVERY_FIXED_ROLE
    base = admitted_audiobook_report(library="ebooks", item="item-9")
    provider = base.providers[0]
    candidate = provider.candidates[0]
    order = max(claim.raw_order for claim in candidate.claims) + 1
    stated = ProviderClaim(
        stable_reference(
            "provider",
            _provider_reference_data(
                provider.provider,
                candidate.identity,
                ClaimKind.CONTRIBUTOR,
                "Many Hats",
                FieldState.VALID,
                ClaimScope.WORK,
                "not_applicable",
                role,
                order,
                None,
                None,
                None,
                None,
            ),
        ),
        ClaimKind.CONTRIBUTOR,
        "Many Hats",
        FieldState.VALID,
        ClaimScope.WORK,
        "not_applicable",
        role=role,
        raw_order=order,
    )
    report = MetadataReport.create(
        target=base.target,
        file=base.file,
        local_claims=base.local_claims,
        local_reasons=base.local_reasons,
        providers=(
            replace(
                provider,
                candidates=(
                    replace(candidate, claims=(*candidate.claims, stated)),
                    *provider.candidates[1:],
                ),
            ),
            *base.providers[1:],
        ),
        audio=base.audio,
    )
    web.repository.browse_without_cases.append(report)
    web.login()
    response = web.client.get(
        "/api/v1/library/report?connection=primary&library=ebooks&item=item-9"
    )
    assert response.status_code == 200, response.text
    assert role in [entry["role"] for entry in response.json()["provider_evidence"]]
