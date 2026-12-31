"""Review web transport: anonymous surface, authentication, CSRF
rotation, bounded bodies, the generated OpenAPI document, and the
served composition.
"""

from __future__ import annotations

import ast
import hashlib
import html
import json
import os
import re
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import ANY, Mock, call, patch

import pytest
import uvicorn
from argon2 import PasswordHasher
from argon2.low_level import Type
from fastapi.testclient import TestClient

from mechanical_librarian.adapters.operational_evidence import (
    LocalTimingStore,
    SupportBundle,
)
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.adapters.persistence.metadata_reports import (
    open_repository,
)
from mechanical_librarian.adapters.persistence.owner_settings import OwnerSettingsStore
from mechanical_librarian.adapters.persistence.provider_recovery import (
    ProviderRecoveryStoreError,
)
from mechanical_librarian.adapters.persistence.review_preparation import _FAILURE_CODES
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    ReviewWebConfiguration,
)
from mechanical_librarian.application.cover_consideration import (
    CoverConsiderationError,
)
from mechanical_librarian.application.duplicate_works import (
    DuplicateCandidate,
    DuplicateCandidates,
)
from mechanical_librarian.application.file_health import FileHealthPage, FileHealthWork
from mechanical_librarian.application.metadata_policy import (
    PolicyContentionError,
    PolicyTransition,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.name_variants import (
    HeldNameForm,
    HeldNameGroup,
    NameGroupsPage,
    NameVariantCount,
    NameWork,
    NameWorksPage,
)
from mechanical_librarian.application.operation_admission import AdmissionClosedError
from mechanical_librarian.application.operations import (
    OperationalStatus,
    support_preparation_incidents,
)
from mechanical_librarian.application.owner_settings import (
    FileOwnerSettingsRepository,
    OwnerSettingsOperations,
)
from mechanical_librarian.application.regeneration_notice import (
    RegenerationNotice,
    RegenerationNoticeDismissalInvalid,
    SetAsideWork,
)
from mechanical_librarian.application.review_application import (
    REVIEW_PREPARATION_SCHEMA,
    ReviewApplication,
)
from mechanical_librarian.application.review_web import (
    REVIEW_CASE_EVIDENCE_SCHEMA,
    REVIEW_CASE_HISTORY_SCHEMA,
    BrowseReviewLibrary,
    OwnerSessionService,
    ReviewWebError,
    _encode_cursor,
    library_work_id,
)
from mechanical_librarian.bootstrap.composition import run_review_server
from mechanical_librarian.domain.automatic_decision import AutomaticSafetyState
from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
    cover_source_id,
)
from mechanical_librarian.domain.cover_taste import TasteProfile, apply_taste_edit
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.library_visit import ListingPositions
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from mechanical_librarian.domain.preparation_presentation import (
    PreparationActiveBook,
    PreparationCompletion,
    PreparationPassage,
    PreparationPresentation,
    PreparationRunState,
    PreparationTrigger,
    PreparationTriggerRecord,
)
from mechanical_librarian.domain.proposal_set import (
    ProposalAlternative,
    ProposalAssessment,
    ProposalOutcome,
    ProposalResult,
    ProposalSet,
    ProposalValue,
    evaluate_report,
)
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.rich_metadata_qualification import (
    F20_OPTION_DISPOSITIONS,
)
from mechanical_librarian.domain.upgrade_notice import UPGRADE_NOTICE_SCHEMA
from mechanical_librarian.interfaces.web.app import (
    _BODY_PATH_LIMITS,
    METADATA_POLICY_TRANSITION_SCHEMA,
    REVIEW_TASTE_PROFILE_SCHEMA,
    owner_password_binding,
)
from tests.support.proposal_evidence import _report as _proposal_report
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


@pytest.fixture
def web() -> Iterator[ReviewWebContext[FakeReviewRepository]]:
    yield from review_web_context(FakeReviewRepository)


def test_policy_transition_says_whether_failed_works_are_left_to_retry(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """The transition carries `items_present` to the wire (#2039).

    A regeneration keeps the header's failed count and removes the per-work
    rows, so the browser hides Retry when none are left.
    """

    web.login()
    left = PolicyTransition(
        "policy_transition_" + "b" * 64,
        "policy_" + "0" * 64,
        "policy_" + "1" * 64,
        2,
        "completed_with_failures",
        0,
        1,
        1,
        False,
        items_present=True,
    )
    for transition in (left, replace(left, items_present=False)):
        web.repository.policy_transition = transition
        response = web.client.get("/api/v1/metadata-policy/transition")
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["schema_version"] == METADATA_POLICY_TRANSITION_SCHEMA
        assert (body["failed"], body["items_present"]) == (
            1,
            transition.items_present,
        )


def test_library_cover_serves_only_the_preview_its_current_report_binds(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """The works list shows a cover by a digest only its current report binds.

    The route is a read of retained bytes, so it is held to the row: signed-out
    reads are refused before any preview is read, and a digest the report does
    not bind to the library's own cover -- an EPUB's, a guess, another item's --
    is not found rather than served (#1290).
    """

    def source(kind: CoverSourceKind) -> CoverSource:
        return CoverSource(
            cover_source_id(kind, "item-1"),
            kind,
            CoverSourceState.RETRIEVED,
            CoverArtifact.create(
                b"original-" + kind.value.encode(),
                b"preview-" + kind.value.encode(),
                "image/png",
                302,
                452,
            ),
        )

    library, epub = source(CoverSourceKind.ABS), source(CoverSourceKind.EPUB)
    assert library.artifact is not None and epub.artifact is not None
    report = _proposal_report(covers=(library, epub))
    case = ReviewCase.create(evaluate_report(report), report)
    previews = {
        library.artifact.preview_digest: b"\x89PNG\r\n\x1a\nlibrary",
        epub.artifact.preview_digest: b"\x89PNG\r\n\x1a\nepub",
    }
    covers = Mock()
    covers.retained_preview.side_effect = previews.__getitem__
    web.client.close()
    web.client = TestClient(
        create_transport_test_app(
            FakeReviewRepository(case, report),
            ReviewWebConfiguration(
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
                canonical_origin="https://review.test",
                owner_password_hash_file=str(web.hash_path),
            ),
            clock=lambda: web.now,
            cover_considerations=covers,
        ),
        base_url="https://review.test",
    )

    def path(preview: str, item: str = "item-1") -> str:
        return (
            "/api/v1/library/cover?connection=primary&library=ebooks"
            f"&item={item}&preview={preview}"
        )

    signed_out = web.client.get(path(library.artifact.preview_digest))
    assert 401 == signed_out.status_code
    assert "no-store, private" == signed_out.headers["cache-control"]
    covers.retained_preview.assert_not_called()

    web.login()
    row = web.client.get("/api/v1/library?lens=all").json()["items"][0]
    assert row["cover"] == {
        "height": 452,
        "preview_sha256": library.artifact.preview_digest,
        "url": path(library.artifact.preview_digest),
        "width": 302,
    }
    served = web.client.get(row["cover"]["url"])
    assert 200 == served.status_code
    assert previews[library.artifact.preview_digest] == served.content
    assert "image/png" == served.headers["content-type"]
    assert "private, max-age=31536000, immutable" == served.headers["cache-control"]
    # Every response carries the application's policy, which grants nothing
    # by default.
    assert served.headers["content-security-policy"].startswith("default-src 'none';")
    assert "nosniff" == served.headers["x-content-type-options"]
    covers.retained_preview.assert_called_once_with(library.artifact.preview_digest)

    for refused in (
        path(epub.artifact.preview_digest),
        path("0" * 64),
        path("not-a-digest"),
        path(library.artifact.preview_digest, item="item-2"),
    ):
        response = web.client.get(refused)
        assert 404 == response.status_code, refused
        assert "not_found" == response.json()["error"]["code"]
        assert "no-store, private" == response.headers["cache-control"]
    covers.retained_preview.assert_called_once()

    covers.retained_preview.side_effect = CoverConsiderationError("unavailable")
    unavailable = web.client.get(path(library.artifact.preview_digest))
    assert 503 == unavailable.status_code
    assert "unavailable" == unavailable.json()["error"]["code"]


def test_only_liveness_and_login_are_anonymous(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    live = web.client.get("/health/live")
    assert live.status_code == 200
    assert len(live.content) <= 3
    login_page = web.client.get("/login")
    assert "Owner session" not in login_page.text
    assert 'class="sign-out"' not in login_page.text
    denied = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}")
    assert denied.status_code == 401
    assert denied.json()["error"]["code"] == "unauthorized"
    assert denied.headers["cache-control"] == "no-store, private"


def test_sign_in_page_speaks_the_owners_language(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    page = web.client.get("/login")
    assert page.status_code == 200
    assert '<h1 id="login-title">Sign in to review your library</h1>' in page.text
    # One heading: no eyebrow, tagline or reassurance stacked around it, and no
    # implementation words in the recovery steps (#1765 entry 1).
    for removed in (
        "Private owner access",
        "Private review workspace",
        "Review your library with confidence.",
        "Nothing changes in your library until you give write permission",
        "verifier",
    ):
        assert removed not in page.text
    # The design document's vocabulary never reaches the owner (#1286).
    for term in ("exact-current", "exception cases", "safeguards"):
        assert term not in page.text


def test_settings_file_authority_transport_is_private_and_locked(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    document = OwnerSettingsDocument.model_validate(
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
        }
    )
    web.client.close()
    web.client = TestClient(
        create_transport_test_app(
            web.repository,
            ReviewWebConfiguration(
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
                canonical_origin="https://review.test",
                owner_password_hash_file=str(web.hash_path),
            ),
            clock=lambda: web.now,
            settings=OwnerSettingsOperations(FileOwnerSettingsRepository(document)),
        ),
        base_url="https://review.test",
    )
    web.cleanup.enter_context(web.client)
    assert web.client.get("/api/v1/settings").status_code == 401
    session = web.login()
    appearance = web.client.get("/api/v1/appearance")
    assert appearance.json() == {"reduced_motion": "follow_system"}
    assert appearance.headers["cache-control"] == "no-store, private"
    assert "old-secret" not in appearance.text
    response = web.client.get("/api/v1/settings")
    assert len(response.content) <= 65_536
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store, private"
    assert response.json()["authority"] == "file"
    assert all(item["managed_by_file"] for item in response.json()["fields"])
    locked = web.client.patch(
        "/api/v1/settings",
        json={
            "expected_revision": 1,
            "document": document.model_dump(exclude={"schema_version"})
            | {"revision": 2},
            "secrets": [],
        },
        headers={
            **web.origin,
            "x-csrf-token": session["csrf_token"],
            "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
        },
    )
    assert locked.status_code == 409
    assert locked.json() == {
        "error": {
            "code": "settings_managed_by_file",
            "managed_by_file": "/data/config.json",
        },
        "schema_version": "review-error-v1",
    }


def test_a_malformed_request_key_on_a_description_choice_is_refused(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """The decisions operation refuses the same key the same way (#2577)."""
    session = web.login()
    case_id = "review_case_" + "0" * 64
    choice = {
        "candidate_id": "description_candidate_" + "0" * 64,
        "binding": {
            "review_case_id": case_id,
            "report_id": "report_" + "0" * 64,
            "proposal_set_id": "proposal_set_" + "0" * 64,
            "target_fingerprint": "0" * 64,
            "policy_generation": 1,
            "access_revision": 1,
            "preferences_digest": "0" * 64,
        },
    }

    refused = web.client.post(
        f"/api/v1/review-cases/{case_id}/description-advice/selection",
        json=choice,
        headers={
            **web.origin,
            "x-csrf-token": session["csrf_token"],
            "idempotency-key": "a b" * 8,
        },
    )

    assert refused.status_code == 422, refused.text
    assert refused.json()["error"]["code"] == "invalid"


def test_settings_store_transport_redacts_secret_and_derives_effects(
    web: ReviewWebContext[FakeReviewRepository],
    caplog: pytest.LogCaptureFixture,
) -> None:
    document = OwnerSettingsDocument.model_validate(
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
        }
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
        (_canonical_json(document.model_dump()),),
    )
    connection.execute(
        "INSERT INTO owner_setting_secrets VALUES('connection.primary.key','old-secret-1234')"
    )
    connection.commit()
    web.client.close()
    web.client = TestClient(
        create_transport_test_app(
            web.repository,
            ReviewWebConfiguration(
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
                canonical_origin="https://review.test",
                owner_password_hash_file=str(web.hash_path),
            ),
            clock=lambda: web.now,
            settings=OwnerSettingsOperations(OwnerSettingsStore(connection)),
        ),
        base_url="https://review.test",
    )
    web.cleanup.enter_context(web.client)
    valid = {
        "expected_revision": 1,
        "document": document.model_dump(exclude={"schema_version"}) | {"revision": 2},
        "secrets": [],
    }
    unauthenticated = web.client.patch(
        "/api/v1/settings",
        json=valid,
        headers={**web.origin, "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY},
    )
    assert unauthenticated.status_code == 401
    assert unauthenticated.headers["cache-control"] == "no-store, private"
    session = web.login()
    missing_csrf = web.client.patch(
        "/api/v1/settings",
        json=valid,
        headers={**web.origin, "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY},
    )
    assert missing_csrf.status_code == 422
    bad_csrf = web.client.patch(
        "/api/v1/settings",
        json=valid,
        headers={
            **web.origin,
            "x-csrf-token": "bad",
            "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
        },
    )
    assert bad_csrf.status_code == 403
    assert bad_csrf.headers["cache-control"] == "no-store, private"
    del web.client.headers["x-ml-build-identity"]
    missing_build = web.client.patch(
        "/api/v1/settings",
        json=valid,
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert missing_build.status_code == 409
    assert missing_build.headers["cache-control"] == "no-store, private"
    assert missing_csrf.headers["cache-control"] == "no-store, private"
    assert "old-secret" not in web.client.get("/api/v1/settings").text
    web.client.headers["x-ml-build-identity"] = TEST_REACT_BUILD_IDENTITY
    malformed = web.client.patch(
        "/api/v1/settings",
        json=valid | {"unexpected": True},
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert malformed.status_code == 422
    wrong_type = web.client.patch(
        "/api/v1/settings",
        json=valid | {"expected_revision": "1"},
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert wrong_type.status_code == 422
    canary = "Bearer settings-secret-canary"
    invalid_secret = web.client.patch(
        "/api/v1/settings",
        json=valid
        | {
            "secrets": [
                {
                    "field_id": "connection.primary.key",
                    "operation": "replace",
                    "value": canary,
                }
            ]
        },
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert invalid_secret.status_code == 422
    assert canary not in invalid_secret.text
    assert canary not in caplog.text
    oversized = web.client.patch(
        "/api/v1/settings",
        content=b"{" + b"x" * 262_144,
        headers={
            **web.origin,
            "x-csrf-token": session["csrf_token"],
            "content-type": "application/json",
        },
    )
    assert oversized.status_code == 413
    for field, changed in (
        ("mount", "invented"),
        (
            "policy_override",
            {"options": {"date_precision": "full_date"}, "destinations": {}},
        ),
    ):
        forbidden_document = document.model_dump(exclude={"schema_version"}) | {
            "revision": 2
        }
        forbidden_document["libraries"][0][field] = changed
        forbidden = web.client.patch(
            "/api/v1/settings",
            json={
                "expected_revision": 1,
                "document": forbidden_document,
                "secrets": [],
            },
            headers={**web.origin, "x-csrf-token": session["csrf_token"]},
        )
        assert forbidden.status_code == 422
        assert forbidden.json()["error"]["code"] == "settings_invalid"
        assert OwnerSettingsStore(connection).read().document.revision == 1
    # A library's languages are refused exactly as the configuration file's
    # field is, before anything is stored (#1466).
    for languages in (
        ["de", "deu"],
        ["und"],
        ["mul"],
        ["mis"],
        ["zxx"],
        ["qqq"],
        ["de-latn"],
        ["de", "en", "fr", "es", "it", "nl", "pt", "sv", "da"],
        [1],
    ):
        invalid_document = document.model_dump(exclude={"schema_version"}) | {
            "revision": 2
        }
        invalid_document["libraries"][0]["languages"] = languages
        refused = web.client.patch(
            "/api/v1/settings",
            json={
                "expected_revision": 1,
                "document": invalid_document,
                "secrets": [],
            },
            headers={**web.origin, "x-csrf-token": session["csrf_token"]},
        )
        assert refused.status_code == 422
        assert refused.json()["error"]["code"] == "invalid"
        assert OwnerSettingsStore(connection).read().document.revision == 1
    # The browser's body has no storage version, so the document's own
    # cross-field checks run on the request body itself and refuse it before
    # anything is stored (#1847).
    base: dict[str, Any] = document.model_dump(exclude={"schema_version"}) | {
        "revision": 2
    }
    for broken in (
        base | {"connections": [*base["connections"], *base["connections"]]},
        base | {"libraries": [base["libraries"][0] | {"connection": "absent"}]},
    ):
        refused = web.client.patch(
            "/api/v1/settings",
            json={"expected_revision": 1, "document": broken, "secrets": []},
            headers={**web.origin, "x-csrf-token": session["csrf_token"]},
        )
        assert refused.status_code == 422
        assert refused.json()["error"]["code"] == "invalid"
        assert OwnerSettingsStore(connection).read().document.revision == 1
    response = web.client.patch(
        "/api/v1/settings",
        json={
            "expected_revision": 1,
            "document": document.model_dump(exclude={"schema_version"})
            | {
                "revision": 2,
                "provider_recovery_generation": 2,
                "reduced_motion": "always_reduced",
            },
            "secrets": [
                {
                    "field_id": "connection.primary.key",
                    "operation": "replace",
                    "value": "new-secret-5678",
                }
            ],
        },
        headers={
            **web.origin,
            "x-csrf-token": session["csrf_token"],
            "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
        },
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store, private"
    assert "pending_restart" not in response.json()
    assert response.json()["secrets"][0]["indicator"] == "Configured · ····5678"
    assert "new-secret" not in response.text
    OwnerSettingsStore(connection).acknowledge_runtime(2)
    assert OwnerSettingsStore(connection).read().document.revision == 2
    assert "languages" not in response.json()["document"]["libraries"][0]
    with_languages = response.json()["document"] | {"revision": 3}
    with_languages["libraries"][0]["languages"] = ["fr", "de", "en"]
    stale_after_ack = web.client.patch(
        "/api/v1/settings",
        json={"expected_revision": 2, "document": with_languages, "secrets": []},
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert stale_after_ack.status_code == 200
    assert web.client.get("/api/v1/settings").json()["document"]["libraries"][0][
        "languages"
    ] == ["fr", "de", "en"]
    connection.close()
    unavailable = web.client.get("/api/v1/settings")
    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["code"] == "settings_unavailable"


def test_book_matching_saves_only_through_the_guarded_settings_write(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """Book matching (#1355) saves through the CSRF-, Origin- and revision-bound
    settings write like every other group, and reads back as saved."""
    document = OwnerSettingsDocument.model_validate(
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
        }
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
        (_canonical_json(document.model_dump()),),
    )
    connection.execute(
        "INSERT INTO owner_setting_secrets VALUES('connection.primary.key','synthetic-key-1234')"
    )
    connection.commit()
    web.client.close()
    web.client = TestClient(
        create_transport_test_app(
            web.repository,
            ReviewWebConfiguration(
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
                canonical_origin="https://review.test",
                owner_password_hash_file=str(web.hash_path),
            ),
            clock=lambda: web.now,
            settings=OwnerSettingsOperations(OwnerSettingsStore(connection)),
        ),
        base_url="https://review.test",
    )
    web.cleanup.enter_context(web.client)
    wider = document.model_dump(exclude={"schema_version"}) | {
        "revision": 2,
        "matching": {"work_identity": "title_and_creator"},
    }
    write = {"expected_revision": 1, "document": wider, "secrets": []}
    session = web.login()
    build = {"x-ml-build-identity": TEST_REACT_BUILD_IDENTITY}
    missing_csrf = web.client.patch(
        "/api/v1/settings", json=write, headers={**web.origin, **build}
    )
    assert missing_csrf.status_code == 422
    foreign = web.client.patch(
        "/api/v1/settings",
        json=write,
        headers={
            "Origin": "https://elsewhere.invalid",
            "x-csrf-token": session["csrf_token"],
            **build,
        },
    )
    assert foreign.status_code == 403
    assert foreign.json()["error"]["code"] == "origin"
    assert web.client.get("/api/v1/settings").json()["document"]["matching"] == {
        "work_identity": "identifier"
    }
    saved = web.client.patch(
        "/api/v1/settings",
        json=write,
        headers={**web.origin, "x-csrf-token": session["csrf_token"], **build},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["document"]["matching"] == {
        "work_identity": "title_and_creator"
    }
    stale = web.client.patch(
        "/api/v1/settings",
        json=write,
        headers={**web.origin, "x-csrf-token": session["csrf_token"], **build},
    )
    assert stale.status_code == 409
    assert web.client.get("/api/v1/settings").json()["document"]["revision"] == 2


def test_operational_status_and_support_are_authenticated_bounded_surfaces(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    web.repository.operational_snapshot = lambda *_: {
        "signals": [
            {
                "attempt": 1,
                "cause": "preparation_failure",
                "code": "unreadable_media",
                "diagnostic_reference": "prep-0123456789abcdef",
                "kind": "owner_action_required",
                "path": "/private/book.epub",
                "scope": "work",
                "stage": "extraction",
                "work_id": "private-book-1",
            }
        ]
    }
    configuration = ReviewWebConfiguration(
        tls_certificate_file="/synthetic/review.crt",
        tls_private_key_file="/synthetic/review.key",
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
        session_lifetime_seconds=600,
    )
    timings = LocalTimingStore(Path(web.temporary.name) / "timings.json")
    support = SupportBundle(
        (
            (
                "runtime",
                lambda: {
                    "status": "degraded",
                    "secret": "never-export",
                },
            ),
            (
                "operational_incidents",
                lambda: support_preparation_incidents(
                    web.repository.operational_snapshot()
                ),
            ),
        )
    )
    web.client.close()
    web.client = TestClient(
        create_transport_test_app(
            web.repository,
            configuration,
            clock=lambda: web.now,
            operational_timings=timings,
            operational_support=support,
        ),
        base_url="https://review.test",
    )
    web.cleanup.enter_context(web.client)
    assert web.client.get("/health/ready").status_code == 200
    assert web.client.get("/api/v1/operations/status").status_code == 401
    session = web.login()
    status = web.client.get("/api/v1/operations/status")
    assert status.status_code == 200
    assert not status.json()["summary"]["healthy"]
    preview = web.client.get("/api/v1/operations/support/preview")
    assert preview.status_code == 200
    assert "never-export" not in preview.text
    assert "/private/book.epub" not in preview.text
    support_incident = preview.json()["payload"]["sections"]["operational_incidents"][
        "incidents"
    ][0]
    status_incident = status.json()["incidents"][0]
    assert support_incident == {
        key: status_incident[key]
        for key in ("attempt", "code", "diagnostic_reference", "stage")
    }
    exported = web.client.post(
        "/api/v1/operations/support/export",
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert exported.status_code == 200
    assert "never-export" not in exported.text
    assert (
        exported.json()["sections"]["operational_incidents"]
        == preview.json()["payload"]["sections"]["operational_incidents"]
    )
    web.repository.operational_snapshot = lambda *_: (_ for _ in ()).throw(
        FieldEffectError("persistence")
    )
    failed = web.client.get("/api/v1/operations/status")
    assert failed.status_code == 503
    assert failed.json()["error"]["code"] == "operations_unavailable"
    # The same storage fault reaches the support reads (#2542).
    for refused in (
        web.client.get("/api/v1/operations/support/preview"),
        web.client.post(
            "/api/v1/operations/support/export",
            headers={**web.origin, "x-csrf-token": session["csrf_token"]},
        ),
    ):
        assert refused.status_code == 503
        assert refused.json()["error"]["code"] == "support_unavailable"


_REFUSED_BOOK = {
    "attempt": 1,
    "cause": "preparation_failure",
    "code": "configuration",
    "diagnostic_reference": "prep-0123456789abcdef",
    "kind": "owner_action_required",
    "scope": "work",
    "stage": "extraction",
}


def test_owner_health_tells_a_monitor_one_cached_word_without_a_session(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """#2208: `/health/owner` answers `ok` or `needs_owner` from the word the
    background refresh keeps; a request never reads the store."""
    reads: list[bool] = []
    signals: list[dict[str, object]] = []

    def owner_stops(*_: object) -> dict[str, object]:
        reads.append(True)
        return {"signals": list(signals)}

    web.repository.owner_stop_snapshot = owner_stops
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
        operational_timings=LocalTimingStore(Path(web.temporary.name) / "t.json"),
    )
    web.client = TestClient(app, base_url="https://review.test")
    web.cleanup.enter_context(web.client)
    application = cast(ReviewApplication, app.state.review_application)
    operations = application._operations
    assert operations is not None
    ready = web.client.get("/health/ready")
    ok = web.client.get("/health/owner")
    assert (ok.status_code, ok.text) == (200, "ok\n")
    assert ok.headers["content-type"] == "text/plain; charset=utf-8"
    # The same security headers as the readiness word, and no cookie.
    assert {
        key: value for key, value in ok.headers.items() if key != "content-length"
    } == {key: value for key, value in ready.headers.items() if key != "content-length"}
    assert "set-cookie" not in ok.headers
    # No origin is checked, and a hundred probes read nothing.
    before = len(reads)
    for _ in range(100):
        probe = web.client.get("/health/owner", headers={"Host": "elsewhere.invalid"})
        assert (probe.status_code, probe.text) == (200, "ok\n")
    assert len(reads) == before
    signals.append(_REFUSED_BOOK)
    assert web.client.get("/health/owner").text == "ok\n"
    operations.refresh_owner_word()
    waiting = web.client.get("/health/owner")
    assert (waiting.status_code, waiting.text) == (503, "needs_owner\n")
    # A book tried again by itself is not the owner's to fix.
    signals[:] = [{**_REFUSED_BOOK, "kind": "automatic_recovery"}]
    operations.refresh_owner_word()
    assert web.client.get("/health/owner").text == "ok\n"
    # A currentness conflict is ordinary review, not a stop.
    signals[:] = [
        {
            "kind": "owner_action_required",
            "cause": "currentness_conflict",
            "scope": "field",
            "connection": "primary",
            "library": "books",
            "work_id": "one",
            "field": "title",
        }
    ]
    operations.refresh_owner_word()
    assert web.client.get("/health/owner").status_code == 200
    # Not ready answers exactly what readiness answers.
    application.begin_drain()
    drained = web.client.get("/health/owner")
    readiness = web.client.get("/health/ready")
    assert (drained.status_code, drained.text) == (503, "draining\n")
    assert (readiness.status_code, readiness.text) == (503, "draining\n")


def test_unreadable_provider_recovery_fails_status_rather_than_hiding_stops(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """#2208: status that cannot read the provider recovery store answers the
    route's documented 503, not a status without provider stops."""
    web.repository.owner_stop_snapshot = lambda *_: {"signals": []}
    rows: list[dict[str, object]] = []
    failure: list[Exception] = []

    def provider_recovery_rows() -> list[dict[str, object]]:
        if failure:
            raise failure[0]
        return rows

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
            operational_timings=LocalTimingStore(Path(web.temporary.name) / "t.json"),
            provider_recovery_rows=provider_recovery_rows,
        ),
        base_url="https://review.test",
    )
    web.cleanup.enter_context(web.client)
    web.login()
    assert web.client.get("/api/v1/operations/status").status_code == 200
    rows.append(
        {
            "connection": "hardcover-main",
            "adapter": "hardcover",
            "scope": "fiction",
            "state": "dormant",
            "next_eligible_at": None,
            "reason": "authentication",
            "deferred": 2,
            "waiting_since": 10,
        }
    )
    counted = web.client.get("/api/v1/operations/status")
    assert counted.json()["summary"]["needs_owner"] is True
    failure.append(ProviderRecoveryStoreError("provider recovery is unavailable"))
    failed = web.client.get("/api/v1/operations/status")
    assert failed.status_code == 503
    assert failed.json()["error"]["code"] == "operations_unavailable"


def test_owner_health_without_operational_status_cannot_say_nothing_waits(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    answer = web.client.get("/health/owner")
    assert (answer.status_code, answer.text) == (503, "needs_owner\n")


def test_real_terminal_configuration_failure_correlates_library_and_support_without_raw_work_values() -> (
    None
):
    """One persisted terminal work row supplies every value-free diagnostic surface."""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        database = root / "review.sqlite"
        repository = open_repository(database)
        repository.request_review_scan("primary", "fiction", "lib-1", "f" * 64, 10)
        discovery = repository.claim_review_pipeline_action(11)
        assert discovery is not None
        repository.complete_review_discovery(
            discovery,
            1,
            "a" * 64,
            (
                CatalogueEntry(
                    "primary",
                    "fiction",
                    "lib-1",
                    "terminal-item",
                    1,
                    "Terminal title",
                    (),
                    True,
                    False,
                    "singular-supported",
                    "b" * 64,
                    "/private/work/path/credential.epub",
                    "epub",
                    "/private/root",
                ),
            ),
            12,
        )
        extraction = repository.claim_review_pipeline_action(13)
        assert extraction is not None
        repository.fail_review_pipeline_action(extraction, "configuration", False, 14)
        support = SupportBundle(
            (
                (
                    "operational_incidents",
                    lambda: support_preparation_incidents(
                        repository.operational_snapshot()
                    ),
                ),
            )
        )
        library = BrowseReviewLibrary(repository).library(
            lens="all", search=None, limit=25, cursor=None
        )
        operations = OperationalStatus(
            snapshot=repository.operational_snapshot,
            timings=LocalTimingStore(root / "timings.json"),
            support=support,
        )
        status = operations.status()
        preview = operations.support_preview()
        exported = json.loads(operations.support_export())
        repository.close()
    preparation = library["items"][0]["preparation"]
    assert isinstance(preparation, dict)
    incident = next(
        item for item in status["incidents"] if item["diagnostic_reference"] is not None
    )
    support_incident = preview["payload"]["sections"]["operational_incidents"][
        "incidents"
    ][0]
    expected = {
        "diagnostic_reference": preparation["diagnostic_reference"],
        "stage": preparation["stage"],
        "code": preparation["status"],
    }
    assert expected == {
        key: incident[key] for key in ("diagnostic_reference", "stage", "code")
    }
    assert expected == {
        key: support_incident[key] for key in ("diagnostic_reference", "stage", "code")
    }
    assert (
        preview["payload"]["sections"]["operational_incidents"]
        == exported["sections"]["operational_incidents"]
    )
    operational_payload = " ".join(
        json.dumps(value) for value in (status, preview, exported)
    )
    for raw in (
        "terminal-item",
        "/private/work/path/credential.epub",
        "/private/root",
        "configuration exception",
    ):
        assert raw not in operational_payload


def test_trust_boundary_failures_match_declared_api_statuses(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    bad_host = web.client.get(
        f"/api/v1/review-cases/{web.case.review_case_id}",
        headers={"Host": "elsewhere.invalid"},
    )
    assert bad_host.status_code == 400
    assert bad_host.json()["error"]["code"] == "invalid_origin"
    bad_origin = web.client.post(
        "/api/v1/session/login",
        headers={"Origin": "https://elsewhere.invalid"},
        json={"password": "correct horse"},
    )
    assert bad_origin.status_code == 403
    assert bad_origin.json()["error"]["code"] == "origin"


def test_activity_transition_transport_rejects_malformed_ids_and_guards_persistence(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    web.login()
    application = web.client.app.state.review_application
    valid_id = "effect_event_" + "a" * 64
    with patch.object(
        application,
        "activity_transitions",
        side_effect=FieldEffectError("persistence"),
    ) as transitions:
        malformed = web.client.get("/api/v1/activity/not-a-transition/transitions")
        assert malformed.status_code == 422
        assert malformed.json()["error"]["code"] == "invalid"
        transitions.assert_not_called()

        unavailable = web.client.get(
            f"/api/v1/activity/{valid_id}/transitions?after_sequence=7"
        )
        assert unavailable.status_code == 503
        assert unavailable.json()["error"]["code"] == "persistence"
        transitions.assert_called_once_with(valid_id, 7)


def test_seeded_activity_details_retain_real_transitions(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    configuration = ReviewWebConfiguration(
        canonical_origin="http://review.test",
        owner_password_hash_file=str(web.hash_path),
    )
    with TestClient(
        create_transport_test_app(
            web.repository, configuration, field_application=FakeActivityApplication()
        ),
        base_url="http://review.test",
    ) as client:
        assert (
            client.post(
                "/api/v1/session/login",
                json={"password": "correct horse"},
                headers={"Origin": "http://review.test"},
            ).status_code
            == 200
        )
        events = client.get("/api/v1/activity").json()["events"]
        # The seeded refusal stops at the pre-write read. A later title no
        # longer inherits its lost connection and stale with it (#1382).
        event = next(
            item
            for item in events
            if item["state"] == "stale" and item["destination"] == "genres"
        )
        path = f"/api/v1/activity/{event['transition_id']}/transitions"
        response = client.get(path)
        assert response.status_code == 200
        transitions = response.json()
        assert [
            (item["state"], item["sequence"]) for item in transitions["events"]
        ] == [("planned", 1), ("stale", 2)]
        assert transitions["has_more"] is False
        assert (
            client.get(path, params={"after_sequence": 1}).json()["events"]
            == (transitions["events"][1:])
        )


def test_host_header_cannot_relabel_a_routed_path_as_a_health_probe(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    # `request.url` is reconstructed from the `Host` header, so a header
    # carrying a path plus a `#` terminator reads as an exact health path
    # on a request the router dispatched somewhere else entirely
    # (GHSA-86qp-5c8j-p5mr). The trust boundary exempts the two health
    # endpoints from origin validation, so a decision taken on that
    # reconstructed value skips origin and CSRF checking for the real
    # route. Every path-based decision reads the routed ASGI path instead.
    poisoned = {"Host": "review.test/health/live#"}
    assert web.client.get("/health/live").status_code == 200
    read = web.client.get(
        f"/api/v1/review-cases/{web.case.review_case_id}", headers=poisoned
    )
    assert read.status_code == 400
    assert read.json()["error"]["code"] == "invalid_origin"
    # The owner word's exemption is the routed path's too (#2208).
    for health in ("/health/ready", "/health/owner"):
        relabelled = web.client.get(
            f"/api/v1/review-cases/{web.case.review_case_id}",
            headers={"Host": f"review.test{health}#"},
        )
        assert relabelled.status_code == 400, health
        assert relabelled.json()["error"]["code"] == "invalid_origin"
    # Login is the one mutating route with no CSRF-token requirement of its
    # own, so the origin check is the whole of its cross-site defence.
    forged_login = web.client.post(
        "/api/v1/session/login",
        headers=poisoned,
        json={"password": "correct horse"},
    )
    assert forged_login.status_code == 400
    assert forged_login.json()["error"]["code"] == "invalid_origin"
    assert web.client.cookies.get("ml_session") is None
    web.login()
    page = web.client.get("/library")
    csrf = re.search(r'data-csrf-token="([A-Za-z0-9_-]+)"', page.text)
    assert csrf is not None
    del web.client.headers["x-ml-build-identity"]
    forged_logout = web.client.post(
        "/api/v1/session/logout",
        headers={**poisoned, "X-CSRF-Token": csrf.group(1)},
    )
    assert forged_logout.status_code == 400
    assert forged_logout.json()["error"]["code"] == "invalid_origin"
    assert web.client.get("/library").status_code == 200


def test_an_encoded_fragment_cannot_borrow_the_health_exemption(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    # `%23` decodes into the routed ASGI path but still terminates the
    # reconstructed URL's path component, so `/health/live%23x` routes
    # nowhere while `request.url.path` reads as the health endpoint. The
    # divergence here comes from the request path rather than the `Host`
    # header, so no amount of header validation in the framework closes
    # it and this keeps the routed-path decision pinned on its own.
    for path in (
        "/health/live%23x",
        "/health/live%3Fx",
        "/health/owner%23x",
        "/health/owner%3Fx",
    ):
        refused = web.client.get(path, headers={"Host": "elsewhere.invalid"})
        assert refused.status_code == 400, refused.text
        assert refused.json()["error"]["code"] == "invalid_origin"
    probe = web.client.get("/health/live", headers={"Host": "elsewhere.invalid"})
    assert probe.status_code == 200
    assert probe.text == "ok\n"


def test_build_identity_gate_reads_the_routed_path_behind_a_trusted_proxy(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    # Behind a trusted proxy the origin decision moves to `X-Forwarded-Host`
    # while `request.url` keeps following the raw `Host` header, so the two
    # path-based decisions have to be pinned separately: here the trust
    # boundary legitimately admits the request and the build-identity gate
    # is the only remaining path-based check.
    configuration = ReviewWebConfiguration(
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
        session_lifetime_seconds=600,
        trusted_proxy_ips=("127.0.0.1",),
    )
    web.client.close()
    web.client = TestClient(
        create_transport_test_app(web.repository, configuration, clock=lambda: web.now),
        base_url="https://review.test",
        client=("127.0.0.1", 50_000),
    )
    web.cleanup.enter_context(web.client)
    proxied = {
        "Origin": "https://review.test",
        "X-Forwarded-Host": "review.test",
        "X-Forwarded-Proto": "https",
    }
    login = web.client.post(
        "/api/v1/session/login", headers=proxied, json={"password": "correct horse"}
    )
    assert login.status_code == 200, login.text
    for host, expected in (({}, 409), ({"Host": "review.test#"}, 409)):
        page = web.client.get("/library", headers=proxied)
        csrf = re.search(r'data-csrf-token="([A-Za-z0-9_-]+)"', page.text)
        assert csrf is not None
        denied = web.client.post(
            "/api/v1/session/logout",
            headers={**proxied, **host, "X-CSRF-Token": csrf.group(1)},
        )
        assert denied.status_code == expected, denied.text
        assert denied.json()["error"]["code"] == "browser_build_mismatch"
    page = web.client.get("/library", headers=proxied)
    csrf = re.search(r'data-csrf-token="([A-Za-z0-9_-]+)"', page.text)
    assert csrf is not None
    accepted = web.client.post(
        "/api/v1/session/logout",
        headers={
            **proxied,
            "Host": "review.test#",
            "X-CSRF-Token": csrf.group(1),
            "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
        },
    )
    assert accepted.status_code == 204, accepted.text


def _signed_in(web: ReviewWebContext[FakeReviewRepository]) -> dict[str, str]:
    """Sign in, then send no build identity unless a row adds it."""
    login = web.login()
    del web.client.headers["x-ml-build-identity"]
    return {
        **web.origin,
        "x-csrf-token": str(login["csrf_token"]),
        "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
    }


def _signed_in_updates(
    web: ReviewWebContext[FakeReviewRepository], headers: dict[str, str]
) -> object:
    _signed_in(web)
    # A closed channel ends an admitted stream at once, so the read is finite.
    web.client.app.state.review_application.updates.close()
    return web.client.get(
        "/api/v1/updates", headers={"Accept": "text/event-stream", **headers}
    )


def _expired_read(web: ReviewWebContext[FakeReviewRepository]) -> object:
    _signed_in(web)
    web.now += 601
    return web.client.get("/api/v1/library")


def _settings_patch(
    web: ReviewWebContext[FakeReviewRepository], headers: dict[str, str]
) -> object:
    return web.client.patch("/api/v1/settings", json={}, headers=headers)


# Each row: what the request does, its exact status, and its code (None when
# the body is not an error envelope).
_IDENTITY_PRESENT: dict[str, tuple[Callable[..., object], int, str | None]] = {
    "sync_read": (
        lambda web: (
            _signed_in(web),
            web.client.get("/api/v1/review-preparation"),
        )[1],
        200,
        None,
    ),
    "async_read": (
        lambda web: (_signed_in(web), web.client.get("/api/v1/library"))[1],
        200,
        None,
    ),
    "handled_404": (
        lambda web: (
            _signed_in(web),
            web.client.get("/api/v1/review-cases/not-a-case/successor"),
        )[1],
        404,
        "not_found",
    ),
    "unmatched_404": (
        lambda web: (_signed_in(web), web.client.get("/api/v1/no-such-route"))[1],
        404,
        None,
    ),
    "build_mismatch_409": (
        lambda web: _settings_patch(
            web, {**_signed_in(web), "x-ml-build-identity": "b" * 64}
        ),
        409,
        "browser_build_mismatch",
    ),
    "missing_csrf_header_422": (
        lambda web: _settings_patch(
            web,
            {
                key: value
                for key, value in _signed_in(web).items()
                if key != "x-csrf-token"
            },
        ),
        422,
        "invalid",
    ),
    "bad_csrf_403": (
        lambda web: web.client.post(
            "/api/v1/reviewer-access/openrouter/refresh",
            headers={**_signed_in(web), "x-csrf-token": "bad"},
        ),
        403,
        "csrf",
    ),
    "policy_missing_csrf_403": (
        lambda web: web.client.post(
            "/api/v1/metadata-policy/validate",
            json={},
            headers={
                key: value
                for key, value in _signed_in(web).items()
                if key != "x-csrf-token"
            },
        ),
        403,
        "csrf",
    ),
    "unavailable_503": (
        lambda web: (_signed_in(web), web.client.get("/api/v1/reviewer-access"))[1],
        503,
        "reviewer_access_unavailable",
    ),
    "updates_stream": (
        lambda web: _signed_in_updates(web, web.origin),
        200,
        None,
    ),
    "updates_cross_origin_403": (
        lambda web: _signed_in_updates(web, {"Origin": "https://x.test"}),
        403,
        "origin",
    ),
}

_IDENTITY_ABSENT: dict[str, tuple[Callable[..., object], int, str | None]] = {
    "no_cookie_401": (
        lambda web: web.client.get("/api/v1/library"),
        401,
        "unauthorized",
    ),
    "no_cookie_unmatched_404": (
        lambda web: web.client.get("/api/v1/no-such-route"),
        404,
        None,
    ),
    "invalid_cookie_401": (
        lambda web: web.client.get(
            "/api/v1/library", headers={"cookie": "ml_session=" + "x" * 43}
        ),
        401,
        "unauthorized",
    ),
    "invalid_cookie_unmatched_404": (
        lambda web: web.client.get(
            "/api/v1/no-such-route", headers={"cookie": "ml_session=" + "x" * 43}
        ),
        404,
        None,
    ),
    "login_200": (
        lambda web: web.client.post(
            "/api/v1/session/login",
            headers=web.origin,
            json={"password": "correct horse"},
        ),
        200,
        None,
    ),
    "signed_in_login_401": (
        lambda web: (
            _signed_in(web),
            web.client.post(
                "/api/v1/session/login",
                headers=web.origin,
                json={"password": "wrong horse"},
            ),
        )[1],
        401,
        "invalid_credentials",
    ),
    "expired_session_401": (
        _expired_read,
        401,
        "unauthorized",
    ),
    "invalid_origin_400": (
        lambda web: (
            _signed_in(web),
            web.client.get("/api/v1/library", headers={"host": "other.test"}),
        )[1],
        400,
        "invalid_origin",
    ),
    "early_origin_403": (
        lambda web: _settings_patch(
            web, {**_signed_in(web), "Origin": "https://x.test"}
        ),
        403,
        "origin",
    ),
    "body_limit_413": (
        lambda web: web.client.post(
            "/api/v1/review-preparation/dismiss",
            content=b"{" + b" " * 4096 + b"}",
            headers={**_signed_in(web), "content-type": "application/json"},
        ),
        413,
        "body_too_large",
    ),
}


def _identity_row(
    web: ReviewWebContext[FakeReviewRepository],
    row: tuple[Callable[..., object], int, str | None],
) -> object:
    request, status, code = row
    response = cast("Any", request(web))
    assert response.status_code == status, response.text
    if code is not None:
        assert response.json()["error"]["code"] == code
    return response


@pytest.mark.parametrize("row", tuple(_IDENTITY_PRESENT), ids=tuple(_IDENTITY_PRESENT))
def test_build_identity_header_is_sent_to_authenticated_api_responses(
    web: ReviewWebContext[FakeReviewRepository], row: str
) -> None:
    response = cast("Any", _identity_row(web, _IDENTITY_PRESENT[row]))

    assert response.headers["x-ml-build-identity"] == TEST_REACT_BUILD_IDENTITY


@pytest.mark.parametrize("row", tuple(_IDENTITY_ABSENT), ids=tuple(_IDENTITY_ABSENT))
def test_build_identity_header_is_never_sent_without_an_authenticated_session(
    web: ReviewWebContext[FakeReviewRepository], row: str
) -> None:
    response = cast("Any", _identity_row(web, _IDENTITY_ABSENT[row]))

    assert "x-ml-build-identity" not in response.headers


def test_retired_shadow_paths_are_unmatched(
    web: ReviewWebContext[FakeReviewRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The Preview mode routes moved from /shadow to /preview-mode with no alias.
    # A stale tab's read is an unmatched 404 that carries the build identity, so
    # the reload notice shows, and its writes route nowhere and change nothing.
    headers = _signed_in(web)
    activate = Mock(return_value="automatic")
    monkeypatch.setattr(web.repository, "activate_qualified_automatic", activate)
    before = web.repository.shadow_mode
    retired = "/api/v1/metadata-policy/shadow"

    for path in (retired, f"{retired}/leave-preview", f"{retired}/outcomes"):
        read = web.client.get(path, headers=web.origin)
        assert read.status_code == 404, (path, read.text)
        assert read.headers["x-ml-build-identity"] == TEST_REACT_BUILD_IDENTITY
    for path in (f"{retired}/enter", f"{retired}/confirm-automatic"):
        write = web.client.post(path, headers=headers)
        assert write.status_code == 404, (path, write.text)

    assert web.repository.shadow_mode == before == "review"
    activate.assert_not_called()
    paths = cast(
        "dict[str, object]", web.client.get("/api/v1/openapi.json").json()["paths"]
    )
    assert not [path for path in paths if path.startswith(retired)]


def test_build_identity_header_is_withheld_in_asset_recovery_mode(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    from mechanical_librarian.interfaces.web.react_assets import ReactAssetRecovery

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
            react_asset_loader=cast(
                "Any", SimpleNamespace(load=lambda: ReactAssetRecovery())
            ),
        ),
        base_url="https://review.test",
    )
    web.login()

    response = web.client.get("/api/v1/library")

    assert response.status_code == 200, response.text
    assert "x-ml-build-identity" not in response.headers


def test_decision_authentication_precedes_required_input_validation(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    web.client.cookies.set("ml_session", "malformed")
    denied = web.client.post(
        f"/api/v1/review-cases/{web.case.review_case_id}/decisions",
        headers=web.origin,
        json={},
    )
    assert denied.status_code == 401
    assert denied.json()["error"]["code"] == "unauthorized"


def test_login_case_evidence_history_and_logout_round_trip(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    login = web.login()
    cookie = web.client.cookies.get("ml_session")
    assert cookie is not None
    detail = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["current"]
    assert detail.json()["review_case_id"] == web.case.review_case_id
    assert detail.json()["target"]["title"] == "Title"
    title = detail.json()["fields"][0]
    assert title["current"]["value"] == "Title"
    assert title["proposed_values"][0]["value"] == "Exact evaluator candidate"
    assert title["deterministic_disposition"] == "unresolved_choice"
    assert title["needs_attention"]
    contexts = title["choice_contexts"]
    assert len(contexts) == len(title["proposed_values"]) + 1
    assert contexts[0]["selection"] == "current"
    assert contexts[0]["evidence"][0]["source"] == "Audiobookshelf record"
    # The current value's card carries its value and nothing more (#1519).
    assert contexts[0]["rationale"] == ""
    assert all(context["recommendation_reason"] == "" for context in contexts)
    assert all(context["recommendation"] == "no_recommendation" for context in contexts)
    assert all(
        "{" not in observation["observation"]
        for context in contexts
        for observation in context["evidence"]
    )
    # The fixture's opening matter and a provider propose different titles,
    # so the choice asks (#1310).
    assert "competing_evidence" in title["notices"]
    assert all(context["limitations"] == [] for context in contexts)
    assert not detail.json()["fields"][-1]["needs_attention"]
    assert "model_advice" not in detail.json()
    evidence = web.client.get(
        f"/api/v1/review-cases/{web.case.review_case_id}/evidence"
    )
    history = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}/history")
    assert evidence.status_code == 200
    assert evidence.json()["schema_version"] == REVIEW_CASE_EVIDENCE_SCHEMA
    assert evidence.json()["items"][0]["source"] == "Opening pages"
    assert evidence.json()["items"][0]["destinations"] == ["title"]
    assert "Exact evaluator candidate" in evidence.json()["items"][0]["observation"]
    assert "reference" not in evidence.json()["items"][0]
    assert evidence.headers["cache-control"] == "no-store, private"
    invalid_cursor = web.client.get(
        f"/api/v1/review-cases/{web.case.review_case_id}/evidence?cursor=bad"
    )
    assert invalid_cursor.status_code == 400
    assert invalid_cursor.json()["error"]["code"] == "request"
    assert history.json()["items"][0]["kind"] == "admitted"
    assert history.json()["schema_version"] == REVIEW_CASE_HISTORY_SCHEMA
    assert history.headers["cache-control"] == "no-store, private"
    assert "default-src 'none'" in detail.headers["content-security-policy"]
    missing = web.client.post(
        "/api/v1/session/logout",
        headers=web.origin,
    )
    assert missing.status_code == 422
    wrong = web.client.post(
        "/api/v1/session/logout",
        headers={**web.origin, "X-CSRF-Token": "x" * 32},
    )
    assert wrong.status_code == 403
    logout = web.client.post(
        "/api/v1/session/logout",
        headers={**web.origin, "X-CSRF-Token": login["csrf_token"]},
    )
    assert logout.status_code == 204
    denied = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}")
    assert denied.status_code == 401


def test_session_cookie_lifetime_and_logout_deletion_attributes_match(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    login = web.client.post(
        "/api/v1/session/login", headers=web.origin, json={"password": "correct horse"}
    )
    assert login.status_code == 200
    created = login.headers["set-cookie"]
    assert "Max-Age=600" in created
    assert "Path=/" in created
    assert "HttpOnly" in created
    assert "SameSite=lax" in created
    assert "Secure" in created
    session = web.client.cookies.get("ml_session")
    assert session is not None
    logout = web.client.post(
        "/api/v1/session/logout",
        headers={
            **web.origin,
            "X-CSRF-Token": login.json()["csrf_token"],
            "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
        },
    )
    assert logout.status_code == 204
    assert session not in web.repository.sessions
    deleted = logout.headers["set-cookie"]
    assert "Max-Age=0" in deleted
    assert "Path=/" in deleted
    assert "HttpOnly" in deleted
    assert "SameSite=lax" in deleted
    assert "Secure" in deleted


# A top-level navigation from another site, a local file or a chat, as the
# browser sends it: no Origin, no page-set header, a foreign Referer.
_CROSS_SITE_NAVIGATION = {
    "Sec-Fetch-Site": "cross-site",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Dest": "document",
    "Referer": "https://chat.elsewhere.invalid/thread",
}


@pytest.mark.parametrize(
    "path", ["/library", "/review/{case}", "/settings", "/policy", "/activity"]
)
def test_a_link_from_another_site_opens_the_workspace_page_signed_in(
    web: ReviewWebContext[FakeReviewRepository], path: str
) -> None:
    # #2109: the session cookie is Lax so the browser sends it on this GET,
    # and nothing on the server gates a page read on where the link was.
    # TestClient ignores SameSite, so this guards only against a server-side
    # site gate; the browser test proves the cookie is sent.
    web.login()
    del web.client.headers["x-ml-build-identity"]
    page = web.client.get(
        path.format(case=web.case.review_case_id),
        headers=_CROSS_SITE_NAVIGATION,
        follow_redirects=False,
    )
    assert page.status_code == 200, page.text
    assert re.search(r'data-csrf-token="[A-Za-z0-9_-]{32,128}"', page.text)
    root = web.client.get("/", headers=_CROSS_SITE_NAVIGATION, follow_redirects=False)
    assert (root.status_code, root.headers["location"]) == (303, "/library")


@pytest.mark.parametrize(
    ("origin", "csrf", "build", "refusal"),
    [
        ("https://elsewhere.invalid", True, True, (403, "origin")),
        ("null", True, True, (403, "origin")),
        ("https://review.test", False, True, (403, "csrf")),
        ("https://review.test", True, False, (409, "browser_build_mismatch")),
    ],
    ids=["foreign-origin", "null-origin", "wrong-csrf", "no-build-identity"],
)
def test_a_cross_site_write_carrying_the_session_is_still_refused(
    web: ReviewWebContext[FakeReviewRepository],
    origin: str,
    csrf: bool,
    build: bool,
    refusal: tuple[int, str],
) -> None:
    # #2109: Lax sends the cookie on a cross-site top-level GET only, and no
    # forgery defence relies on SameSite: Origin, the CSRF token and the build
    # identity each refuse a write that does carry the session.
    login = web.login()
    del web.client.headers["x-ml-build-identity"]
    sessions = set(web.repository.sessions)
    assert len(sessions) == 1
    refused = web.client.post(
        "/api/v1/session/logout",
        headers={
            **_CROSS_SITE_NAVIGATION,
            "Sec-Fetch-Mode": "cors",
            "Origin": origin,
            "X-CSRF-Token": str(login["csrf_token"]) if csrf else "x" * 32,
            **({"x-ml-build-identity": TEST_REACT_BUILD_IDENTITY} if build else {}),
        },
    )
    assert (refused.status_code, refused.json()["error"]["code"]) == refusal
    assert set(web.repository.sessions) == sessions
    assert web.client.get("/api/v1/library").status_code == 200


def test_case_detail_orders_selectable_contexts_before_preservation_contexts(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    proposal_set = ProposalSet.from_json(web.case.proposal_document)
    original = next(
        result for result in proposal_set.results if result.destination.value == "title"
    )
    original_alternative = original.alternatives[0]
    preserved = ProposalAlternative.create(
        ProposalValue(original_alternative.value.kind, "Title"),
        ProposalAssessment.PRESERVES_TARGET,
        original_alternative.evidence_references,
        original_alternative.correlations,
        original_alternative.scope,
    )
    eligible = ProposalAlternative.create(
        ProposalValue(original_alternative.value.kind, "Zulu"),
        ProposalAssessment.REPLACES_TARGET,
        original_alternative.evidence_references,
        original_alternative.correlations,
        original_alternative.scope,
    )
    # Canonical alternative order can put a preserved incumbent first. The
    # ordinary choice projection must still pair its first selectable value
    # with the eligible context, keeping the retained context after it.
    assert preserved.alternative_id < eligible.alternative_id
    title = ProposalResult(
        original.destination,
        ProposalOutcome.UNRESOLVED_CHOICE,
        tuple(sorted((preserved, eligible), key=lambda value: value.alternative_id)),
        None,
        ("competing_evidence",),
    )
    case = type(web.case).create(
        ProposalSet.create(
            report_id=proposal_set.report_id,
            target_fingerprint=proposal_set.target_fingerprint,
            results=tuple(
                title if result.destination is title.destination else result
                for result in proposal_set.results
            ),
            resolved_policy_id=proposal_set.resolved_policy_id,
        ),
        web.repository.report,
    )
    web.case = case
    web.repository.case = case

    web.login()
    response = web.client.get(f"/api/v1/review-cases/{case.review_case_id}")
    assert response.status_code == 200, response.text
    title = next(
        field for field in response.json()["fields"] if field["destination"] == "title"
    )
    assert [eligible.value.to_data()] == title["proposed_values"]
    assert [None, eligible.alternative_id, preserved.alternative_id] == [
        context["alternative_id"] for context in title["choice_contexts"]
    ]


def test_case_successor_is_authenticated_bounded_and_serialized(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    path = f"/api/v1/review-cases/{web.case.review_case_id}/successor"
    denied = web.client.get(path)
    assert denied.status_code == 401

    successor = "review_case_" + "d" * 64
    web.repository.current_successor = successor
    web.login()
    resolved = web.client.get(path)
    assert resolved.status_code == 200, resolved.text
    assert resolved.json() == {"review_case_id": successor}

    web.repository.current_successor = None
    closed = web.client.get(path)
    assert closed.status_code == 200
    assert closed.json() == {"review_case_id": None}

    web.repository.successor_failure = True
    unavailable = web.client.get(path)
    assert unavailable.status_code == 404
    assert unavailable.json()["error"]["code"] == "unavailable"

    malformed = web.client.get("/api/v1/review-cases/not-a-case/successor")
    assert malformed.status_code == 404
    assert malformed.json()["error"]["code"] == "not_found"


def test_logout_persistence_failure_keeps_the_session_active(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    login = web.login()
    web.repository.revoke_failure = True
    failed = web.client.post(
        "/api/v1/session/logout",
        headers={**web.origin, "X-CSRF-Token": login["csrf_token"]},
    )
    assert failed.status_code == 503
    assert failed.json()["error"]["code"] == "persistence"
    assert web.client.cookies.get("ml_session") is not None
    detail = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}")
    assert detail.status_code == 200


def test_logout_concurrent_revocation_is_unauthorized_not_an_outage(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    login = web.login()
    web.repository.revoke_result = "unauthorized"
    failed = web.client.post(
        "/api/v1/session/logout",
        headers={**web.origin, "X-CSRF-Token": login["csrf_token"]},
    )
    assert failed.status_code == 401
    assert failed.json()["error"]["code"] == "unauthorized"
    assert "set-cookie" not in failed.headers


def test_logout_maps_expired_and_malformed_sessions_to_unauthorized(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    web.login()
    web.now += 601
    expired = web.client.post(
        "/api/v1/session/logout",
        headers=web.origin,
    )
    assert expired.status_code == 401
    assert expired.json()["error"]["code"] == "unauthorized"
    assert "set-cookie" not in expired.headers

    web.client.cookies.clear()
    web.client.cookies.set("ml_session", "malformed")
    malformed = web.client.post(
        "/api/v1/session/logout",
        headers=web.origin,
    )
    assert malformed.status_code == 401
    assert malformed.json()["error"]["code"] == "unauthorized"
    assert "set-cookie" not in malformed.headers


def test_absent_decision_case_is_not_a_persistence_outage(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    login = web.login()
    detail = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}").json()
    field = detail["fields"][0]
    payload = {
        "destination": field["destination"],
        "outcome": "accept",
        "proposal_id": field["proposal_id"],
        "selected_value": field["proposed_values"][0],
        "target_fingerprint": field["target_fingerprint"],
        "offered_alternatives_digest": field["offer_digest"],
    }
    url = "/api/v1/review-cases/review_case_" + "f" * 64 + "/decisions"
    headers = {
        **web.origin,
        "X-CSRF-Token": login["csrf_token"],
        "Idempotency-Key": "decision-request-absent",
    }
    absent = web.client.post(url, headers=headers, json=payload)
    assert absent.status_code == 404
    assert absent.json()["error"]["code"] == "not_found"
    assert not web.repository.decisions

    web.repository.existence_failure = True
    unavailable = web.client.post(url, headers=headers, json=payload)
    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["code"] == "persistence"


def test_one_explicit_decision_requires_csrf_and_is_server_authoritative(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    timings = LocalTimingStore(
        Path(web.temporary.name) / "private" / "decision-timings.json",
        enabled=True,
    )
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
            operational_timings=timings,
        ),
        base_url="https://review.test",
    )
    login = web.login()
    detail = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}").json()
    field = detail["fields"][0]
    payload = {
        "destination": field["destination"],
        "outcome": "accept",
        "proposal_id": field["proposal_id"],
        "selected_value": field["proposed_values"][0],
        "target_fingerprint": field["target_fingerprint"],
        "offered_alternatives_digest": field["offer_digest"],
    }
    denied = web.client.post(
        f"/api/v1/review-cases/{web.case.review_case_id}/decisions",
        headers={**web.origin, "Idempotency-Key": "decision-request-0001"},
        json=payload,
    )
    assert denied.status_code == 422
    accepted = web.client.post(
        f"/api/v1/review-cases/{web.case.review_case_id}/decisions",
        headers={
            **web.origin,
            "X-CSRF-Token": login["csrf_token"],
            "Idempotency-Key": "decision-request-0001",
        },
        json=payload,
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["outcome"] == "accept"
    assert [
        (value.stage, value.wait_class, value.duration_ms) for value in timings.list()
    ] == [("human_wait", "owner", 10_000)]
    refreshed = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}").json()
    assert not refreshed["fields"][0]["needs_attention"]
    assert (
        refreshed["fields"][0]["human_decision"]["decision_id"]
        == accepted.json()["decision_id"]
    )
    assert refreshed["fields"][0]["current"] == field["current"]
    assert (
        refreshed["fields"][0]["human_decision"]["selected_value"]
        == field["proposed_values"][0]
    )
    history = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}/history")
    assert history.status_code == 200, history.text
    recorded = next(
        item
        for item in history.json()["items"]
        if item["kind"] == "human_decision_recorded"
        and item["destination"] == field["destination"]
        and item["outcome"] == "accept"
    )
    assert recorded["previous_value"] == {
        "kind": "text",
        "value": field["current"]["value"],
    }
    assert recorded["selected_value"] == field["proposed_values"][0]
    web.repository.case_current = False
    web.now += 1
    replay = web.client.post(
        f"/api/v1/review-cases/{web.case.review_case_id}/decisions",
        headers={
            **web.origin,
            "X-CSRF-Token": login["csrf_token"],
            "Idempotency-Key": "decision-request-0001",
        },
        json=payload,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json()["decision_id"] == accepted.json()["decision_id"]
    assert len(timings.list()) == 1
    conflict_payload = {**payload, "outcome": "reject", "selected_value": None}
    conflict = web.client.post(
        f"/api/v1/review-cases/{web.case.review_case_id}/decisions",
        headers={
            **web.origin,
            "X-CSRF-Token": login["csrf_token"],
            "Idempotency-Key": "decision-request-0001",
        },
        json=conflict_payload,
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"]["code"] == "idempotency_conflict"
    assert len(web.repository.decisions) == 1


def test_decision_replay_after_post_commit_failure_confirms_the_recorded_decision(
    web: ReviewWebContext[FakeReviewRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    import mechanical_librarian.application.review_web as review_web

    login = web.login()
    detail = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}").json()
    field = detail["fields"][0]
    payload = {
        "destination": field["destination"],
        "outcome": "accept",
        "proposal_id": field["proposal_id"],
        "selected_value": field["proposed_values"][0],
        "target_fingerprint": field["target_fingerprint"],
        "offered_alternatives_digest": field["offer_digest"],
    }
    headers = {
        **web.origin,
        "X-CSRF-Token": login["csrf_token"],
        "Idempotency-Key": "decision-request-0002",
    }
    projection = review_web._decision_projection
    failures = [RuntimeError("acknowledgement projection failed")]

    def fail_once(decision: object) -> dict[str, object]:
        if failures:
            raise failures.pop()
        return projection(decision)

    monkeypatch.setattr(review_web, "_decision_projection", fail_once)
    path = f"/api/v1/review-cases/{web.case.review_case_id}/decisions"

    uncertain = web.client.post(path, headers=headers, json=payload)
    assert uncertain.status_code == 503, uncertain.text
    assert uncertain.json()["error"]["code"] == "unavailable"
    assert len(web.repository.decisions) == 1
    (recorded,) = web.repository.decisions.values()
    # The recorded decision has made the case non-current; only the same-key
    # replay branch, which runs before the currentness checks, can answer 200.
    web.repository.case_current = False
    web.now += 1

    replay = web.client.post(path, headers=headers, json=payload)
    assert replay.status_code == 200, replay.text
    assert replay.json()["decision_id"] == json.loads(recorded)["decision_id"]
    assert len(web.repository.decisions) == 1


def test_pre_call_code_is_raised_only_by_the_session_dependency() -> None:
    # The browser treats an unsafe 5xx as an uncertain outcome unless its code
    # is proven to be raised before any handler body runs. This pins that
    # proof for the one allow-listed code, react_assets_unavailable.
    source = Path(__file__).resolve().parents[2] / "src"
    web = source / "mechanical_librarian" / "interfaces" / "web"
    hits = sorted(
        path.relative_to(source).as_posix()
        for path in source.rglob("*.py")
        if "react_assets_unavailable" in path.read_text(encoding="utf-8")
    )
    assert hits == ["mechanical_librarian/interfaces/web/react_assets.py"]

    tree = ast.parse((web / "app.py").read_text(encoding="utf-8"))
    functions = {
        node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
    }

    def references(node: ast.AST, name: str) -> bool:
        return any(
            isinstance(child, ast.Name) and child.id == name for child in ast.walk(node)
        )

    def own_nodes(function: ast.FunctionDef) -> Iterator[ast.AST]:
        # The function's own body, not the bodies of functions nested in it.
        pending: list[ast.AST] = list(function.body)
        while pending:
            node = pending.pop()
            yield node
            if not isinstance(node, ast.FunctionDef):
                pending.extend(ast.iter_child_nodes(node))

    def get_page(node: ast.FunctionDef) -> bool:
        # A GET route outside /api/v1, which no unsafe request reaches.
        return any(
            isinstance(decorator, ast.Call)
            and ast.unparse(decorator.func) == "app.get"
            and isinstance(decorator.args[0], ast.Constant)
            and not str(decorator.args[0].value).startswith("/api/")
            for decorator in node.decorator_list
        )

    consumers = {
        name
        for name, node in functions.items()
        if references(node, "ReactAssetRecovery")
        and not any(
            inner is not node
            and isinstance(inner, ast.FunctionDef)
            and references(inner, "ReactAssetRecovery")
            for inner in ast.walk(node)
        )
    }
    assert "authenticated_session_cookie" in consumers
    dependency = functions["authenticated_session_cookie"]
    (guard,) = (
        node
        for node in ast.walk(dependency)
        if isinstance(node, ast.If)
        and references(node, "ReactAssetRecovery")
        and "request.method" in ast.unparse(node.test)
    )
    guard_source = ast.unparse(guard.test)
    assert "startswith('/api/v1/')" in guard_source
    assert "request.method not in {'GET', 'HEAD', 'OPTIONS'}" in guard_source
    for name in consumers - {"authenticated_session_cookie"}:
        node = functions[name]
        assert not any(
            isinstance(child, ast.Attribute) and child.attr == "code"
            for child in ast.walk(node)
        ), name
        callers = [
            caller
            for caller in functions.values()
            if any(
                isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == name
                for call in own_nodes(caller)
            )
        ]
        assert get_page(node) or (
            callers and all(get_page(caller) for caller in callers)
        ), name


def _preparation_presentation(state: PreparationRunState) -> PreparationPresentation:
    terminal = state in {
        PreparationRunState.COMPLETED_CLEAN,
        PreparationRunState.COMPLETED_WITH_FAILURES,
        PreparationRunState.DISMISSED,
    }
    return PreparationPresentation(
        run_id="preparation_run_" + "a" * 64,
        state=state,
        triggers=(
            PreparationTriggerRecord(
                PreparationTrigger.MANUAL_SCAN,
                1,
                100,
                100,
            ),
        ),
        passage=PreparationPassage(1, 1, 1, 1, 1, 0),
        active_books=(),
        active_overflow=0,
        recent_completions=(),
        throughput_per_minute=1.0,
        started_at=100,
        updated_at=101,
        completed_at=101 if terminal else None,
        total=1,
    )


def test_preparation_dismissal_is_authenticated_guarded_and_stale_safe(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    path = "/api/v1/review-preparation/dismiss"
    run_id = "preparation_run_" + "a" * 64
    anonymous = web.client.post(path, headers=web.origin, json={"run_id": run_id})
    assert anonymous.status_code == 401
    assert anonymous.headers["cache-control"] == "no-store, private"

    login = web.login()
    missing_csrf = web.client.post(path, headers=web.origin, json={"run_id": run_id})
    assert missing_csrf.status_code == 422
    bad_csrf = web.client.post(
        path,
        headers={**web.origin, "x-csrf-token": "wrong"},
        json={"run_id": run_id},
    )
    assert bad_csrf.status_code == 403
    headers = {**web.origin, "x-csrf-token": login["csrf_token"]}
    stale = web.client.post(path, headers=headers, json={"run_id": run_id})
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "stale"

    web.repository.preparation_presentation_value = _preparation_presentation(
        PreparationRunState.BLOCKED
    )
    blocked = web.client.post(path, headers=headers, json={"run_id": run_id})
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "blocked"

    web.repository.dismiss_preparation_error = RuntimeError("database unavailable")
    unavailable = web.client.post(path, headers=headers, json={"run_id": run_id})
    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["code"] == "persistence"
    web.repository.dismiss_preparation_error = None

    web.repository.preparation_presentation_value = _preparation_presentation(
        PreparationRunState.COMPLETED_WITH_FAILURES
    )
    accepted = web.client.post(path, headers=headers, json={"run_id": run_id})
    assert accepted.status_code == 200
    assert accepted.headers["cache-control"] == "no-store, private"
    assert accepted.json()["presentation"] is None
    assert web.repository.dismissed_preparation_runs == [run_id]
    current = web.client.get("/api/v1/review-preparation")
    assert current.status_code == 200
    assert current.headers["cache-control"] == "no-store, private"
    assert current.json()["presentation"] is None


def _regeneration(
    *,
    kept: int,
    asked_again: int,
    not_yet_checked: int = 0,
    added_destinations: tuple[str, ...] = (),
) -> RegenerationNotice:
    return RegenerationNotice(
        regeneration_id=7,
        derived_epoch=2,
        finished_at=900,
        kept=kept,
        asked_again=asked_again,
        not_yet_checked=not_yet_checked,
        dismissed=False,
        added_destinations=added_destinations,
    )


def test_upgrade_notice_reads_nothing_before_the_first_regeneration(
    tmp_path: Path,
) -> None:
    """The real repository's store: no regeneration has run in a new store,
    so there is no notice and no regeneration to dismiss."""
    repository = open_repository(tmp_path / "application.sqlite3")
    try:
        store = repository.regeneration_notice_store()
        assert store.read_regeneration_notice(frozenset()) is None
        with pytest.raises(RegenerationNoticeDismissalInvalid):
            store.dismiss_regeneration_notice(1, 10, 10)
    finally:
        repository.close()


_NOTHING_SET_ASIDE: dict[str, object] = {
    "set_aside": [],
    "set_aside_total": 0,
    "policy_check_settled": False,
    "reviewer_requests": 0,
    "writes_kept_for_readback": 0,
}


@pytest.mark.parametrize(
    ("regeneration", "notice"),
    [
        (None, None),
        (
            _regeneration(kept=12, asked_again=3),
            {
                "regeneration_id": "7-900",
                "preparing": False,
                "kept": 12,
                "asked_again": 3,
                "not_yet_checked": 0,
                **_NOTHING_SET_ASIDE,
                "added_destinations": [],
                "restore_point_kept": False,
                "reset": [],
                "changed_options": [],
            },
        ),
        (
            _regeneration(kept=0, asked_again=0),
            {
                "regeneration_id": "7-900",
                "preparing": False,
                "kept": 0,
                "asked_again": 0,
                "not_yet_checked": 0,
                **_NOTHING_SET_ASIDE,
                "added_destinations": [],
                "restore_point_kept": False,
                "reset": [],
                "changed_options": [],
            },
        ),
        # Answers not yet checked can stay so for good, so they never make it
        # preparing: only preparation running does (below). The count is
        # sent, so an idle notice can say no total.
        (
            _regeneration(kept=1, asked_again=1, not_yet_checked=4),
            {
                "regeneration_id": "7-900",
                "preparing": False,
                "kept": 1,
                "asked_again": 1,
                "not_yet_checked": 4,
                **_NOTHING_SET_ASIDE,
                "added_destinations": [],
                "restore_point_kept": False,
                "reset": [],
                "changed_options": [],
            },
        ),
        # What the run set aside, in its order, with the record's title and
        # the work's case where there are any (#2155).
        (
            replace(
                _regeneration(kept=2, asked_again=1),
                set_aside=(
                    SetAsideWork(
                        "resume_closed",
                        "primary",
                        "fiction",
                        "item-1",
                        "authors",
                        "Dune",
                        "case-1",
                    ),
                    SetAsideWork(
                        "cover_asked",
                        "primary",
                        "fiction",
                        "item-2",
                        "cover",
                        None,
                        None,
                    ),
                ),
                set_aside_total=2,
                policy_check_settled=True,
                reviewer_requests=5,
                writes_kept_for_readback=4,
            ),
            {
                "regeneration_id": "7-900",
                "preparing": False,
                "kept": 2,
                "asked_again": 1,
                "not_yet_checked": 0,
                "set_aside": [
                    {
                        "kind": "resume_closed",
                        "connection": "primary",
                        "library": "fiction",
                        "item_id": "item-1",
                        "destination": "authors",
                        "title": "Dune",
                        "review_case_id": "case-1",
                    },
                    {
                        "kind": "cover_asked",
                        "connection": "primary",
                        "library": "fiction",
                        "item_id": "item-2",
                        "destination": "cover",
                        "title": None,
                        "review_case_id": None,
                    },
                ],
                "set_aside_total": 2,
                "policy_check_settled": True,
                "reviewer_requests": 5,
                "writes_kept_for_readback": 4,
                "added_destinations": [],
                "restore_point_kept": False,
                "reset": [],
                "changed_options": [],
            },
        ),
        # The fields the upgrade's build writes for the first time (#2184).
        (
            _regeneration(
                kept=0, asked_again=0, added_destinations=("explicit", "narrators")
            ),
            {
                "regeneration_id": "7-900",
                "preparing": False,
                "kept": 0,
                "asked_again": 0,
                "not_yet_checked": 0,
                **_NOTHING_SET_ASIDE,
                "added_destinations": ["explicit", "narrators"],
                "restore_point_kept": False,
                "reset": [],
                "changed_options": [],
            },
        ),
        # What the upgrade's ledger migrations reset, in the steps' words
        # (#2156).
        (
            replace(
                _regeneration(kept=0, asked_again=0),
                reset=("the test shelf and its labels", "notes you made on test items"),
            ),
            {
                "regeneration_id": "7-900",
                "preparing": False,
                "kept": 0,
                "asked_again": 0,
                "not_yet_checked": 0,
                **_NOTHING_SET_ASIDE,
                "added_destinations": [],
                "restore_point_kept": False,
                "reset": [
                    "the test shelf and its labels",
                    "notes you made on test items",
                ],
                "changed_options": [],
            },
        ),
        (replace(_regeneration(kept=2, asked_again=1), dismissed=True), None),
    ],
)
def test_upgrade_notice_reads_the_latest_regeneration_until_dismissed(
    web: ReviewWebContext[FakeReviewRepository],
    regeneration: RegenerationNotice | None,
    notice: dict[str, object] | None,
) -> None:
    path = "/api/v1/upgrade-notice"
    web.repository.regeneration_notice = regeneration
    anonymous = web.client.get(path)
    assert anonymous.status_code == 401
    assert anonymous.headers["cache-control"] == "no-store, private"

    web.login()
    response = web.client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store, private"
    assert response.json() == {
        "schema_version": UPGRADE_NOTICE_SCHEMA,
        "notice": notice,
    }

    web.repository.upgrade_notice_error = MetadataReportError(
        "regeneration notice is unavailable"
    )
    unavailable = web.client.get(path)
    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["code"] == "persistence"


@pytest.mark.parametrize(
    ("state", "recovery_required", "preparing"),
    [
        ("processing", False, True),
        ("queued", False, True),
        ("discovering", False, True),
        ("completed", False, False),
        ("completed_with_failures", False, False),
        ("processing", True, False),
    ],
)
def test_upgrade_notice_is_preparing_only_while_preparation_runs(
    state: str, recovery_required: bool, preparing: bool
) -> None:
    """`preparing` is the preparation read's `active`: a library queued,
    discovering or processing, with no recovery required. The notice's own
    not-yet-checked count does not decide it."""
    lane = FakePreparation()
    lane.recovery_required = recovery_required
    running = lane.progress("primary", "fiction")
    assert running is not None
    lane.progress = lambda *_: replace(running, state=state)  # type: ignore[method-assign]
    contexts = review_web_context(FakeReviewRepository, review_preparation=lane)
    web = next(contexts)
    try:
        web.repository.regeneration_notice = _regeneration(
            kept=3, asked_again=2, not_yet_checked=0
        )
        web.login()
        notice = web.client.get("/api/v1/upgrade-notice").json()["notice"]
        assert notice["preparing"] is preparing
        assert (notice["kept"], notice["asked_again"]) == (3, 2)
        # The read is told the libraries preparation reads now.
        assert web.repository.notice_configured == frozenset(
            (connection, library) for connection, library, *_ in lane.libraries
        )
        assert (
            web.client.get("/api/v1/review-preparation").json()["active"] is preparing
        )
    finally:
        next(contexts, None)


@pytest.mark.parametrize(("held", "kept"), [((1,), True), ((2,), False), ((), False)])
def test_upgrade_notice_says_a_restore_point_is_kept_only_for_its_own_copy(
    web: ReviewWebContext[FakeReviewRepository],
    tmp_path: Path,
    held: tuple[int, ...],
    kept: bool,
) -> None:
    """#2195: the run at epoch 2 took `epoch-1.sqlite3` before it changed
    the database; a restore point holding only a later copy (an index
    update's, or a later run's) is not the one the notice describes."""
    parent = tmp_path / "data"
    parent.mkdir(mode=0o700)
    if held:
        folder = parent / "regeneration-backup"
        folder.mkdir(mode=0o700)
        for epoch in held:
            copy = folder / f"epoch-{epoch}.sqlite3"
            copy.write_bytes(b"copy")
            copy.chmod(0o600)
    web.repository.restore_point_parent = parent
    web.repository.regeneration_notice = _regeneration(kept=1, asked_again=0)
    web.login()
    notice = web.client.get("/api/v1/upgrade-notice").json()["notice"]
    assert notice["restore_point_kept"] is kept


def test_upgrade_notice_dismissal_is_authenticated_guarded_and_stale_safe(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    path = "/api/v1/upgrade-notice/7-900/dismiss"
    anonymous = web.client.post(path, headers=web.origin)
    assert anonymous.status_code == 401
    assert anonymous.headers["cache-control"] == "no-store, private"

    login = web.login()
    headers = {**web.origin, "x-csrf-token": login["csrf_token"]}
    missing_csrf = web.client.post(path, headers=web.origin)
    assert missing_csrf.status_code == 422
    bad_csrf = web.client.post(path, headers={**web.origin, "x-csrf-token": "wrong"})
    assert bad_csrf.status_code == 403
    bad_origin = web.client.post(
        path,
        headers={
            "Origin": "https://elsewhere.invalid",
            "x-csrf-token": login["csrf_token"],
        },
    )
    assert bad_origin.status_code == 403
    assert bad_origin.json()["error"]["code"] == "origin"

    # No regeneration has run: the store refuses the id, so it is stale.
    nothing = web.client.post(path, headers=headers)
    assert nothing.status_code == 409
    assert nothing.json()["error"]["code"] == "stale"

    web.repository.regeneration_notice = _regeneration(kept=12, asked_again=3)
    # A run the store does not know, the run's id with another finish (a
    # restored database ran the same id again, #2232), an id alone as a tab
    # from before #2232 names it, or a segment that names no ledger run (zero,
    # a leading zero, beyond a SQLite integer, not decimal).
    for unknown in (
        "6-900",
        "7-899",
        "7-901",
        "7",
        "0-900",
        "07-900",
        "7-0900",
        "9" * 19 + "-900",
        "7-" + "9" * 19,
        "regeneration_1",
        "7.0",
        "-7",
        "7-900-1",
        "7--900",
    ):
        stale = web.client.post(
            f"/api/v1/upgrade-notice/{unknown}/dismiss", headers=headers
        )
        assert stale.status_code == 409, unknown
        assert stale.json()["error"]["code"] == "stale"

    # A dismissal before the regeneration finished is refused as stale.
    web.repository.regeneration_notice = replace(
        _regeneration(kept=12, asked_again=3), finished_at=web.now + 1
    )
    early = web.client.post(path, headers=headers)
    assert (early.status_code, early.json()["error"]["code"]) == (409, "stale")
    web.repository.regeneration_notice = _regeneration(kept=12, asked_again=3)

    web.repository.upgrade_notice_error = MetadataReportError(
        "regeneration notice is unavailable"
    )
    unavailable = web.client.post(path, headers=headers)
    assert unavailable.status_code == 503
    assert unavailable.json()["error"]["code"] == "persistence"
    # The facade maps the store's refusal by its type, not its text: a plain
    # MetadataReportError is the store being unavailable, whatever it says.
    web.repository.upgrade_notice_error = MetadataReportError(
        "regeneration notice dismissal is invalid"
    )
    plain = web.client.post(path, headers=headers)
    assert (plain.status_code, plain.json()["error"]["code"]) == (503, "persistence")
    web.repository.upgrade_notice_error = RegenerationNoticeDismissalInvalid()
    typed = web.client.post(path, headers=headers)
    assert (typed.status_code, typed.json()["error"]["code"]) == (409, "stale")
    web.repository.upgrade_notice_error = None
    assert web.repository.dismissed_regenerations == []

    accepted = web.client.post(path, headers=headers)
    assert accepted.status_code == 204
    assert accepted.content == b""
    assert web.client.get("/api/v1/upgrade-notice").json()["notice"] is None
    # One dismissal per regeneration: dismissing it again is accepted and
    # records nothing more.
    again = web.client.post(path, headers=headers)
    assert again.status_code == 204
    assert web.repository.dismissed_regenerations == [7]


def test_library_visit_is_guarded_and_publishes_only_a_moved_boundary(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """The visit command is an ordinary owner command (#1351, AC6)."""
    path = "/api/v1/library/visit"
    listing = {"packages": 7, "reports": 9, "works": 8}
    anonymous = web.client.post(path, headers=web.origin, json={"listing": None})
    assert anonymous.status_code == 401
    login = web.login()
    assert (
        web.client.post(path, headers=web.origin, json={"listing": None}).status_code
        == 422
    )
    bad_csrf = web.client.post(
        path, headers={**web.origin, "x-csrf-token": "wrong"}, json={"listing": None}
    )
    assert bad_csrf.status_code == 403
    headers = {**web.origin, "x-csrf-token": str(login["csrf_token"])}
    foreign = web.client.post(
        path, headers={**headers, "Origin": "https://x.test"}, json={"listing": None}
    )
    assert (foreign.status_code, foreign.json()["error"]["code"]) == (403, "origin")
    stale_build = web.client.post(
        path,
        headers={**headers, "x-ml-build-identity": "b" * 64},
        json={"listing": None},
    )
    assert (stale_build.status_code, stale_build.json()["error"]["code"]) == (
        409,
        "browser_build_mismatch",
    )
    for invalid in (
        {},
        {"listing": listing, "seen": listing},
        {"listing": {**listing, "works": -1}},
        {"listing": {**listing, "works": True}},
        {"listing": {**listing, "works": "8"}},
        {"listing": {**listing, "works": 2**53}},
        {"listing": {"packages": 7, "reports": 9}},
        {"listing": {**listing, "active_at": 1}},
    ):
        refused = web.client.post(path, headers=headers, json=invalid)
        assert refused.status_code == 422, invalid
    oversized = web.client.post(
        path,
        headers={**headers, "content-type": "application/json"},
        content=b'{"listing":null' + b" " * 2048 + b"}",
    )
    assert oversized.status_code == 413
    assert web.repository.library_visits == []

    updates = web.client.app.state.review_application.updates
    before = updates.sequence
    kept_alive = web.client.post(path, headers=headers, json={"listing": None})
    assert kept_alive.status_code == 204
    assert kept_alive.content == b""
    assert kept_alive.headers["cache-control"] == "no-store, private"
    shown = web.client.post(path, headers=headers, json={"listing": listing})
    assert shown.status_code == 204
    assert web.repository.library_visits == [
        (None, web.now),
        (ListingPositions(7, 8, 9), web.now),
    ]
    # Neither changed what counts as new, so no other tab is told to read.
    assert updates.sequence == before

    web.repository.library_visit_moves = True
    assert (
        web.client.post(path, headers=headers, json={"listing": None}).status_code
        == 204
    )
    assert updates.sequence == before + 1

    web.repository.library_visit_moves = MetadataReportError("unavailable")
    failed = web.client.post(path, headers=headers, json={"listing": None})
    assert failed.status_code == 503
    assert failed.json()["error"]["code"] == "persistence"
    assert updates.sequence == before + 1

    # Only a store failure is a 503; a programming error is not hidden as one.
    web.repository.library_visit_moves = RuntimeError("defect")
    with pytest.raises(RuntimeError):
        web.client.post(path, headers=headers, json={"listing": None})


def test_library_reads_are_given_the_application_clock(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """Both Library reads see the clock, so New can end at the gap (#1351, AC4).

    A read left without it would fall back to time zero and keep the last
    boundary for good, on every device, until a visit was posted.
    """
    web.login()
    web.now += 123
    assert web.client.get("/api/v1/library").status_code == 200
    assert web.client.get("/api/v1/library/progress").status_code == 200
    assert web.repository.library_read_clocks == [web.now]
    assert web.repository.progress_read_clocks == [web.now]


def _duplicate(item: str, **facts: Any) -> DuplicateCandidate:
    return DuplicateCandidate(
        "primary",
        "ebooks",
        item,
        "Synthetic duplicated work",
        ("Ada Example",),
        False,
        "epub",
        7,
        None,
        "books",
        f"Shelf/{item}",
        **facts,
    )


def test_duplicates_are_read_only_signed_in_and_default_to_any_author(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """#1342: a signed-in GET at the default level; a closed `match`."""
    web.repository.duplicate_candidates = DuplicateCandidates(
        (_duplicate("item-1", isbn="9780306406157"), _duplicate("item-2")),
        (),
        (("primary", "ebooks", "unread"),),
    )
    assert web.client.get("/api/v1/library/duplicates").status_code == 401
    web.login()
    response = web.client.get("/api/v1/library/duplicates")
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["schema_version"], body["match"], body["left_out"]) == (
        "review-duplicates-v2",
        "title_and_creator",
        1,
    )
    (group,) = body["groups"]
    assert (group["tier"], group["reason"]) == ("same_work", "fullest_edition")
    assert group["recommended"] == group["members"][0]["key"]
    assert [member["path"] for member in group["members"]] == [
        "Shelf/item-1",
        "Shelf/item-2",
    ]
    exact = web.client.get(
        "/api/v1/library/duplicates", params={"match": "title_and_creator_exact"}
    )
    assert exact.json()["match"] == "title_and_creator_exact"
    refused = web.client.get(
        "/api/v1/library/duplicates", params={"match": "identifier"}
    )
    assert refused.status_code == 422


def test_duplicates_answer_unavailable_when_the_store_fails(
    web: ReviewWebContext[FakeReviewRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    web.login()
    monkeypatch.setattr(
        web.repository,
        "read_duplicate_candidates",
        lambda: (_ for _ in ()).throw(MetadataReportError("unavailable")),
    )
    response = web.client.get("/api/v1/library/duplicates")
    assert response.status_code == 503


def test_a_duplicates_answer_the_wire_refuses_is_unavailable_and_quotes_nothing(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """#1344: a value past a bound is the 503 the store's failure is, and the
    refused value, which can be a path, is not in the answer."""
    marker = "Marker Title " * 60
    web.repository.duplicate_candidates = DuplicateCandidates(
        (
            replace(_duplicate("item-1"), title=marker),
            replace(_duplicate("item-2"), title=marker),
        ),
        (),
        (),
    )
    web.login()
    response = web.client.get("/api/v1/library/duplicates")
    assert response.status_code == 503
    assert response.json()["error"] == {"code": "unavailable"}
    assert "Marker" not in response.text


def test_file_health_is_read_only_signed_in_and_closed(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """#1343: a signed-in GET of the first page of every kind; both parameters
    are closed."""
    route = "/api/v1/library/file-health"
    web.repository.file_health = FileHealthPage(
        {"format_not_prepared": 51},
        51,
        51,
        (
            FileHealthWork(
                "primary",
                "ebooks",
                "item-1",
                "Synthetic work",
                tuple(f"Author {index}" for index in range(40)),
                False,
                None,
                excluded=("format_not_prepared", "pdf", False),
            ),
        ),
    )
    refused = web.client.get(route)
    assert refused.status_code == 401
    assert web.repository.file_health_reads == []
    web.login()
    response = web.client.get(route)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store, private"
    body = response.json()
    assert (body["schema_version"], body["page"], body["total"]) == (
        "review-file-health-v2",
        1,
        51,
    )
    (item,) = body["items"]
    assert item["authors"] == [f"Author {index}" for index in range(32)]
    assert item["excluded"] == {
        "reason": "format_not_prepared",
        "format": "pdf",
        "audiobook": False,
    }
    paged = web.client.get(route, params={"kind": "format_not_prepared", "page": "2"})
    assert (paged.status_code, paged.json()["page"]) == (200, 2)
    filtered = web.client.get(route, params={"q": "  title  ", "library": "ebooks"})
    assert filtered.status_code == 200
    assert [read[1:] for read in web.repository.file_health_reads] == [
        (None, 50, 0, None, None),
        ("format_not_prepared", 50, 50, None, None),
        (None, 50, 0, "title", "ebooks"),
    ]
    for params in (
        # Its work fails as `multi_file_budget_exceeded`, so it is no kind here.
        {"kind": "too_many_audio_files"},
        {"q": "a" * 129},
        {"library": "a" * 129},
        {"library": ""},
        {"kind": "multi_file_time_exceeded"},
        {"kind": ""},
        {"page": "0"},
        {"page": "1000001"},
    ):
        assert web.client.get(route, params=params).status_code == 422, params
    assert web.client.post(route).status_code in {403, 405}


def test_file_health_answers_unavailable_when_the_store_fails(
    web: ReviewWebContext[FakeReviewRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    web.login()
    monkeypatch.setattr(
        web.repository,
        "read_file_health",
        lambda *_: (_ for _ in ()).throw(MetadataReportError("unavailable")),
    )
    response = web.client.get("/api/v1/library/file-health")
    assert response.status_code == 503


_NAME_LABELS = {("primary", "ebooks"): "Ebooks"}
_NAME_TOKEN = "a" * 64
_NAME_ROUTES: tuple[tuple[str, dict[str, str]], ...] = (
    ("/api/v1/library/names", {}),
    (
        "/api/v1/library/names/groups",
        {"connection": "primary", "library": "ebooks", "role": "authors"},
    ),
    (
        "/api/v1/library/names/works",
        {
            "connection": "primary",
            "library": "ebooks",
            "role": "narrators",
            "form": _NAME_TOKEN,
        },
    ),
)


@pytest.fixture
def names_web(
    web: ReviewWebContext[FakeReviewRepository], monkeypatch: pytest.MonkeyPatch
) -> ReviewWebContext[FakeReviewRepository]:
    """The transport application with one configured library (#1522)."""
    monkeypatch.setattr(
        web.client.app.state.review_application,
        "_library_labels",
        lambda: dict(_NAME_LABELS),
    )
    return web


def test_name_routes_are_read_only_signed_in_and_private(
    names_web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """#1522: three signed-in GETs, never cached, over the store's reads."""
    web = names_web
    for path, params in _NAME_ROUTES:
        signed_out = web.client.get(path, params=params)
        assert signed_out.status_code == 401, path
    web.login()
    web.repository.name_variant_counts = (
        NameVariantCount("primary", "ebooks", "narrators", 1, 2),
        # A library no longer configured is not listed.
        NameVariantCount("primary", "retired", "authors", 4, 9),
    )
    web.repository.name_groups = NameGroupsPage(
        1,
        2,
        (
            HeldNameGroup(
                2,
                (
                    HeldNameForm("Given Family", "b" * 64, 1),
                    HeldNameForm("GIVEN FAMILY", "c" * 64, 1),
                ),
            ),
        ),
    )
    web.repository.name_works = NameWorksPage(
        "Reader One",
        1,
        (NameWork("item-1", "A Title", ("Given Family",), None),),
    )
    bodies = []
    for path, params in _NAME_ROUTES:
        response = web.client.get(path, params=params)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store, private"
        bodies.append(response.json())
    summary, groups, works = bodies
    assert summary == {
        "schema_version": "review-name-variants-v1",
        "libraries": [
            {
                "connection": "primary",
                "library": "ebooks",
                "label": "Ebooks",
                "authors": {"groups": 0, "works": 0},
                "narrators": {"groups": 1, "works": 2},
            }
        ],
    }
    (group,) = groups["groups"]
    assert group == {
        "token": "c" * 64,
        "works": 2,
        "forms": [
            {
                "form": "GIVEN FAMILY",
                "token": "c" * 64,
                "works": 1,
                "composition_only": False,
            },
            {
                "form": "Given Family",
                "token": "b" * 64,
                "works": 1,
                "composition_only": False,
            },
        ],
        "more_forms": 0,
        "folds": ["case"],
    }
    assert (groups["role"], groups["next_cursor"], groups["previous_cursor"]) == (
        "authors",
        None,
        None,
    )
    assert works["form"] == {"form": "Reader One", "works": 1}
    assert works["works"] == [
        {
            "title": "A Title",
            "authors": ["Given Family"],
            "review_case_id": None,
            "work_id": library_work_id("primary", "ebooks", "item-1"),
        }
    ]
    # Each page is read at its bound plus one, from the cursor's offset.
    assert web.repository.name_reads == [
        ("groups", "primary", "ebooks", "authors", 51, 0),
        ("works", "primary", "ebooks", "narrators", _NAME_TOKEN, 21, 0),
    ]


@pytest.mark.parametrize(
    ("path", "params", "status", "code"),
    [
        ("/api/v1/library/names", {"q": "Given Family"}, 422, "invalid"),
        ("/api/v1/library/names", {"library": "ebooks"}, 422, "invalid"),
        (
            "/api/v1/library/names/groups",
            {**_NAME_ROUTES[1][1], "name": "Given Family"},
            422,
            "invalid",
        ),
        (
            "/api/v1/library/names/groups",
            {**_NAME_ROUTES[1][1], "limit": "500"},
            422,
            "invalid",
        ),
        (
            "/api/v1/library/names/groups",
            {**_NAME_ROUTES[1][1], "role": "publishers"},
            422,
            "invalid",
        ),
        (
            "/api/v1/library/names/groups",
            {"connection": "primary", "library": "ebooks"},
            422,
            "invalid",
        ),
        (
            "/api/v1/library/names/groups",
            [*_NAME_ROUTES[1][1].items(), ("role", "narrators")],
            422,
            "invalid",
        ),
        (
            "/api/v1/library/names/groups",
            {**_NAME_ROUTES[1][1], "library": "unconfigured"},
            400,
            "request",
        ),
        (
            "/api/v1/library/names/groups",
            {**_NAME_ROUTES[1][1], "cursor": "not-a-cursor"},
            400,
            "request",
        ),
        (
            "/api/v1/library/names/works",
            {**_NAME_ROUTES[2][1], "form": "Given Family"},
            422,
            "invalid",
        ),
        (
            "/api/v1/library/names/works",
            {**_NAME_ROUTES[2][1], "form": "A" * 64},
            422,
            "invalid",
        ),
        (
            "/api/v1/library/names/works",
            {**_NAME_ROUTES[2][1], "item": "item-1"},
            422,
            "invalid",
        ),
        (
            "/api/v1/library/names/works",
            {**_NAME_ROUTES[2][1], "connection": "other"},
            400,
            "request",
        ),
        (
            "/api/v1/library/names/works",
            {
                **_NAME_ROUTES[2][1],
                "cursor": _encode_cursor(20, "name-groups", "narrators", None),
            },
            400,
            "request",
        ),
    ],
    ids=[
        "summary_text_search",
        "summary_takes_no_parameter",
        "groups_name_text",
        "groups_limit",
        "groups_role",
        "groups_missing_role",
        "groups_repeated_role",
        "groups_unconfigured_library",
        "groups_malformed_cursor",
        "works_form_text",
        "works_token_alphabet",
        "works_item",
        "works_unconfigured_connection",
        "works_foreign_cursor",
    ],
)
def test_name_routes_refuse_anything_outside_their_closed_parameters(
    names_web: ReviewWebContext[FakeReviewRepository],
    path: str,
    params: object,
    status: int,
    code: str,
) -> None:
    names_web.login()
    response = names_web.client.get(path, params=params)
    assert response.status_code == status, response.text
    assert response.json() == {
        "error": {"code": code},
        "schema_version": "review-error-v1",
    }
    assert names_web.repository.name_reads == []


def test_name_routes_answer_unavailable_when_the_store_fails(
    names_web: ReviewWebContext[FakeReviewRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names_web.login()

    def fail(*_args: object) -> object:
        raise MetadataReportError("review library is unavailable")

    for method in ("read_name_variant_counts", "read_name_groups", "read_name_works"):
        monkeypatch.setattr(names_web.repository, method, fail)
    for path, params in _NAME_ROUTES:
        response = names_web.client.get(path, params=params)
        assert response.status_code == 503, path
        assert response.json()["error"] == {"code": "unavailable"}


def _locked_read(*_args: object, **_kwargs: object) -> object:
    raise sqlite3.OperationalError("database is locked")


def test_committed_dismissal_after_failed_read_answers_persistence(
    web: ReviewWebContext[FakeReviewRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The dismissal commits; only the read that builds the response fails. The
    # server keeps answering 503 persistence, a code the browser treats as an
    # uncertain outcome rather than a refusal.
    run_id = "preparation_run_" + "a" * 64
    login = web.login()
    headers = {**web.origin, "x-csrf-token": login["csrf_token"]}
    web.repository.preparation_presentation_value = _preparation_presentation(
        PreparationRunState.COMPLETED_WITH_FAILURES
    )
    real_dismiss = web.repository.dismiss_preparation_presentation

    def dismiss_then_lock(run: str, at: int) -> None:
        real_dismiss(run, at)
        monkeypatch.setattr(web.repository, "preparation_presentation", _locked_read)

    monkeypatch.setattr(
        web.repository, "dismiss_preparation_presentation", dismiss_then_lock
    )
    response = web.client.post(
        "/api/v1/review-preparation/dismiss", headers=headers, json={"run_id": run_id}
    )
    assert web.repository.dismissed_preparation_runs == [run_id]
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "persistence"


def test_committed_automatic_pause_after_failed_read_answers_persistence(
    web: ReviewWebContext[FakeReviewRepository], monkeypatch: pytest.MonkeyPatch
) -> None:
    login = web.login()
    headers = {**web.origin, "x-csrf-token": login["csrf_token"]}
    real_pause = web.repository.pause_automatic_safety

    def pause_then_lock(paused: bool, at: int) -> AutomaticSafetyState:
        result = real_pause(paused, at)
        monkeypatch.setattr(web.repository, "automatic_safety_state", _locked_read)
        return result

    monkeypatch.setattr(web.repository, "pause_automatic_safety", pause_then_lock)
    response = web.client.post(
        "/api/v1/metadata-policy/automatic-safety/pause",
        headers=headers,
        json={"paused": True},
    )
    assert web.repository.automatic_safety.paused is True
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "persistence"


def test_admission_closed_after_committed_automatic_pause_is_not_a_refusal(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    login = web.login()
    headers = {**web.origin, "x-csrf-token": login["csrf_token"]}
    application = web.client.app.state.review_application
    operations = application.automatic_safety
    real_pause = operations.pause

    def pause_then_close(paused: object, at: object) -> None:
        real_pause(paused, at)
        # Shutdown closes admission between the commit and the read-back.
        application._admission.close()

    operations.pause = pause_then_close
    response = web.client.post(
        "/api/v1/metadata-policy/automatic-safety/pause",
        headers=headers,
        json={"paused": True},
    )
    assert web.repository.automatic_safety.paused is True
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "unavailable"


@pytest.mark.parametrize(
    ("failure", "status", "code"),
    (
        (
            PolicyContentionError("processing", "state moved"),
            409,
            "policy_transition_is_processing",
        ),
        (MetadataReportError("state moved"), 503, "persistence"),
    ),
)
def test_entering_preview_says_when_a_policy_change_is_still_running(
    web: ReviewWebContext[FakeReviewRepository],
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    status: int,
    code: str,
) -> None:
    """A refusal that changed nothing is not an answer that never came (#2715)."""
    login = web.login()

    def refused(*_: object) -> str:
        raise failure

    monkeypatch.setattr(web.repository, "enter_shadow_preview", refused)

    response = web.client.post(
        "/api/v1/metadata-policy/preview-mode/enter",
        headers={**web.origin, "x-csrf-token": login["csrf_token"]},
    )

    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


@pytest.mark.parametrize(
    ("activated", "status", "code"),
    (("automatic", 503, "persistence"), ("review", 422, "automatic_unavailable")),
)
def test_confirm_automatic_read_back_failure_is_uncertain_not_refused(
    web: ReviewWebContext[FakeReviewRepository],
    monkeypatch: pytest.MonkeyPatch,
    activated: str,
    status: int,
    code: str,
) -> None:
    login = web.login()
    headers = {**web.origin, "x-csrf-token": login["csrf_token"]}
    monkeypatch.setattr(
        web.repository, "activate_qualified_automatic", lambda *_: activated
    )
    monkeypatch.setattr(web.repository, "shadow_posture", _locked_read)

    response = web.client.post(
        "/api/v1/metadata-policy/preview-mode/confirm-automatic", headers=headers
    )

    assert response.status_code == status, response.text
    assert response.json()["error"]["code"] == code


@pytest.mark.parametrize(
    ("method", "path", "body"),
    (
        ("get", "/api/v1/reviewer-access", None),
        (
            "put",
            "/api/v1/reviewer-access/openrouter",
            {"api_key": "synthetic", "expected_revision": 1, "model": "a/b"},
        ),
        (
            "put",
            "/api/v1/reviewer-access/selection",
            {"engine": None, "expected_revision": 1},
        ),
        ("get", "/api/v1/reviewer-access/labs", None),
        (
            "put",
            "/api/v1/reviewer-access/openai",
            {"api_key": "synthetic", "expected_revision": 1, "family": "gpt_luna"},
        ),
        ("delete", "/api/v1/reviewer-access/anthropic", {"expected_revision": 1}),
    ),
)
def test_closed_admission_on_reviewer_routes_is_a_structured_unavailability(
    web: ReviewWebContext[FakeReviewRepository],
    method: str,
    path: str,
    body: dict[str, object] | None,
) -> None:
    from mechanical_librarian.application.review_application import (
        ReviewApplicationError,
    )
    from mechanical_librarian.application.reviewer_access import (
        ReviewerAccessOperations,
    )

    access = Mock(spec=ReviewerAccessOperations)
    for name in (
        "read",
        "configure_openrouter",
        "select_none",
        "read_labs",
        "configure_lab",
        "clear_lab",
    ):
        getattr(access, name).side_effect = ReviewApplicationError("unavailable")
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
            reviewer_access=access,
        ),
        base_url="https://review.test",
    )
    login = web.login()

    response = web.client.request(
        method,
        path,
        headers={**web.origin, "x-csrf-token": login["csrf_token"]},
        json=body,
    )

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "reviewer_access_unavailable"


class _SavedKeyOpenRouter:
    """A synthetic provider that accepts every key and model it is given."""

    def __init__(self, _key: str, model: str) -> None:
        self._model = model

    def probe(self) -> object:
        from mechanical_librarian.application.reviewer_contracts import (
            OpenRouterAccountStatus,
        )

        return OpenRouterAccountStatus(
            tier="free",
            model=self._model,
            input_modalities=("text", "image"),
            output_modalities=("text",),
            structured_outputs=True,
            observed_at=1,
        )

    def close(self) -> None:
        return None


def _real_reviewer_access_client(
    web: ReviewWebContext[FakeReviewRepository],
    root: Path,
    lab_factory: object | None = None,
) -> tuple[TestClient, object, object]:
    """Serve real reviewer access over a real store; 500s are answered, not raised."""
    from mechanical_librarian.application.reviewer_access import (
        ReviewerAccessOperations,
    )

    repository = open_repository(root / "reviewer.sqlite", cross_thread=True)
    store = repository.reviewer_access_store()
    access = ReviewerAccessOperations(
        store,
        openrouter_factory=_SavedKeyOpenRouter,
        lab_factory=lab_factory,
    )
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
            reviewer_access=access,
        ),
        base_url="https://review.test",
        raise_server_exceptions=False,
    )
    return web.client, store, repository


def test_committed_openrouter_key_with_a_failed_view_is_a_server_error(
    web: ReviewWebContext[FakeReviewRepository],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mechanical_librarian.application import reviewer_access as module

    client, store, repository = _real_reviewer_access_client(web, tmp_path)
    try:
        login = web.login()
        headers = {**web.origin, "x-csrf-token": login["csrf_token"]}
        # The fault fires only after `replace` committed the key: the view's
        # own status construction.
        real_status = module.ReviewerEngineStatus

        def status(**fields: object) -> object:
            if fields.get("state") == "usable":
                return real_status.model_validate({**fields, "engine": "unknown"})
            return real_status(**fields)

        monkeypatch.setattr(module, "ReviewerEngineStatus", status)

        refused = client.put(
            "/api/v1/reviewer-access/openrouter",
            headers=headers,
            json={
                "api_key": "bearer-synthetic",
                "expected_revision": 1,
                "model": "a/b",
            },
        )
        assert refused.status_code == 422, refused.text
        assert refused.json()["error"]["code"] == "reviewer_access_invalid"
        document, keys = store.snapshot()
        assert (document.revision, keys) == (1, {})

        response = client.put(
            "/api/v1/reviewer-access/openrouter",
            headers=headers,
            json={"api_key": "synthetic-key", "expected_revision": 1, "model": "a/b"},
        )

        assert response.status_code == 500, response.text
        document, keys = store.snapshot()
        assert (document.revision, keys) == (2, {"openrouter": "synthetic-key"})
        assert document.cover_observation is not None
        assert document.cover_observation.model == "a/b"
    finally:
        repository.close()


@pytest.mark.parametrize(
    "task",
    ("cover_observation", "description_rewrite", "cover_taste_build"),
)
def test_a_codex_selection_is_refused_before_any_write(
    web: ReviewWebContext[FakeReviewRepository], tmp_path: Path, task: str
) -> None:
    """Codex is no longer a reviewer: the selection accepts only no reviewer,
    so a Codex choice is refused and nothing is written (#2056 A1)."""
    client, store, repository = _real_reviewer_access_client(web, tmp_path)
    try:
        login = web.login()
        headers = {**web.origin, "x-csrf-token": login["csrf_token"]}
        before = store.snapshot()

        refused = client.put(
            "/api/v1/reviewer-access/selection",
            headers=headers,
            json={"engine": "codex", "expected_revision": 1, "task": task},
        )

        assert refused.status_code == 422, refused.text
        assert store.snapshot() == before
        for method, path in (
            ("post", "/api/v1/reviewer-access/codex/device"),
            ("post", "/api/v1/reviewer-access/codex/recheck"),
            ("delete", "/api/v1/reviewer-access/codex"),
            ("post", "/api/v1/reviewer-access/description-model/contained"),
        ):
            gone = client.request(method, path, headers=headers, json={})
            assert gone.status_code in {404, 405}, (method, path)
        assert store.snapshot() == before
        accepted = client.put(
            "/api/v1/reviewer-access/selection",
            headers=headers,
            json={"engine": None, "expected_revision": 1, "task": task},
        )
        assert accepted.status_code == 200, accepted.text
        assert store.snapshot()[0].revision == 2
    finally:
        repository.close()


class _CheckedLab:
    """A lab adapter whose key check passes unless its key says otherwise."""

    checks: list[tuple[str, str]] = []

    def __init__(self, engine: str, key: str, model: str) -> None:
        self.engine, self.key, self.model = engine, key, model

    def check(self) -> None:
        from mechanical_librarian.application.reviewer_contracts import (
            OpenRouterReviewerError,
        )

        _CheckedLab.checks.append((self.engine, self.model))
        if self.key == "refused-key":
            raise OpenRouterReviewerError("invalid_key")

    def close(self) -> None:
        return None


def test_lab_routes_check_save_read_and_clear_each_labs_key(
    web: ReviewWebContext[FakeReviewRepository], tmp_path: Path
) -> None:
    """PUT checks the family's pinned model and saves the task's choice and
    the key; GET reads without any adapter; DELETE forgets the key and its
    tasks. The key never comes back (ADR-0109 s5)."""
    _CheckedLab.checks = []
    client, store, repository = _real_reviewer_access_client(web, tmp_path, _CheckedLab)
    try:
        login = web.login()
        headers = {**web.origin, "x-csrf-token": login["csrf_token"]}
        read = client.get("/api/v1/reviewer-access/labs", headers=web.origin)
        assert read.status_code == 200, read.text
        from mechanical_librarian.application.reviewer_access import (
            REVIEWER_LAB_ACCESS_VIEW_SCHEMA,
        )

        assert read.json()["schema_version"] == REVIEWER_LAB_ACCESS_VIEW_SCHEMA
        assert [family["family"] for family in read.json()["families"]] == [
            "claude_haiku",
            "claude_sonnet",
            "claude_opus",
            "gpt_luna",
            "gpt_terra",
            "gpt_sol",
        ]
        assert _CheckedLab.checks == []
        for path, body in (
            # The other lab's family, a model in place of a family, a field
            # the request does not have.
            ("/api/v1/reviewer-access/anthropic", {"family": "gpt_luna"}),
            ("/api/v1/reviewer-access/openai", {"family": "claude_opus"}),
            ("/api/v1/reviewer-access/openai", {"model": "gpt-6-luna"}),
            (
                "/api/v1/reviewer-access/openai",
                {"family": "gpt_luna", "base_url": "https://example.test"},
            ),
            # A family and a task go together or not at all.
            ("/api/v1/reviewer-access/openai", {"family": "gpt_luna"}),
            ("/api/v1/reviewer-access/anthropic", {"task": "cover_observation"}),
        ):
            refused = client.put(
                path,
                headers=headers,
                json={"api_key": "lab-key", "expected_revision": 1, **body},
            )
            assert refused.status_code == 422, (path, body, refused.text)
        no_csrf = client.put(
            "/api/v1/reviewer-access/openai",
            headers={**web.origin, "x-csrf-token": "not-the-token"},
            json={"api_key": "lab-key", "expected_revision": 1, "family": "gpt_luna"},
        )
        assert no_csrf.status_code == 403
        assert _CheckedLab.checks == []
        failed = client.put(
            "/api/v1/reviewer-access/openai",
            headers=headers,
            json={
                "api_key": "refused-key",
                "expected_revision": 1,
                "family": "gpt_luna",
                "task": "cover_observation",
            },
        )
        assert failed.status_code == 422
        assert failed.json()["error"]["code"] == "invalid_key"
        assert store.snapshot()[1] == {}
        saved = client.put(
            "/api/v1/reviewer-access/openai",
            headers=headers,
            json={
                "api_key": "lab-key",
                "expected_revision": 1,
                "family": "gpt_terra",
                "task": "description_rewrite",
            },
        )
        assert saved.status_code == 200, saved.text
        assert "lab-key" not in saved.text
        assert saved.json()["keys_configured"] == {
            "anthropic": False,
            "openai": True,
            "openrouter": False,
        }
        assert saved.json()["mappings"]["description_rewrite"] == {
            "engine": "openai",
            "family": "gpt_terra",
        }
        assert _CheckedLab.checks[-1] == ("openai", "gpt-6.1-terra")
        stale = client.put(
            "/api/v1/reviewer-access/anthropic",
            headers=headers,
            json={
                "api_key": "other-key",
                "expected_revision": 1,
                "family": "claude_haiku",
                "task": "cover_observation",
            },
        )
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "reviewer_access_stale"
        assert store.snapshot()[1] == {"openai": "lab-key"}
        # Replace key: no family or task, so only the key is checked, on the
        # family a task already uses, and saved; every choice stays.
        replaced = client.put(
            "/api/v1/reviewer-access/openai",
            headers=headers,
            json={"api_key": "new-lab-key", "expected_revision": 2},
        )
        assert replaced.status_code == 200, replaced.text
        assert "new-lab-key" not in replaced.text
        assert _CheckedLab.checks[-1] == ("openai", "gpt-6.1-terra")
        assert replaced.json()["mappings"]["description_rewrite"] == {
            "engine": "openai",
            "family": "gpt_terra",
        }
        assert store.snapshot()[1] == {"openai": "new-lab-key"}
        # Check and save on a lab no task uses checks its setup family.
        added = client.put(
            "/api/v1/reviewer-access/anthropic",
            headers=headers,
            json={"api_key": "anthropic-key", "expected_revision": 3},
        )
        assert added.status_code == 200, added.text
        assert _CheckedLab.checks[-1] == ("anthropic", "claude-sonnet-5-5")
        assert added.json()["keys_configured"]["anthropic"] is True
        assert added.json()["mappings"]["cover_observation"] is None
        # Choosing a family for a task sends no key: the saved one is reused.
        chosen = client.put(
            "/api/v1/reviewer-access/anthropic",
            headers=headers,
            json={
                "api_key": "",
                "expected_revision": 4,
                "family": "claude_opus",
                "task": "cover_observation",
            },
        )
        assert chosen.status_code == 200, chosen.text
        assert _CheckedLab.checks[-1] == ("anthropic", "claude-opus-5-5")
        assert store.snapshot()[1]["anthropic"] == "anthropic-key"
        cleared = client.request(
            "DELETE",
            "/api/v1/reviewer-access/openai",
            headers=headers,
            json={"expected_revision": 5},
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["keys_configured"]["openai"] is False
        assert cleared.json()["mappings"]["description_rewrite"] is None
        assert cleared.json()["mappings"]["cover_observation"] == {
            "engine": "anthropic",
            "family": "claude_opus",
        }
        assert store.snapshot()[1] == {"anthropic": "anthropic-key"}
    finally:
        repository.close()


def test_openrouter_put_without_a_model_saves_only_the_key_and_reuses_it(
    web: ReviewWebContext[FakeReviewRepository], tmp_path: Path
) -> None:
    """Check and save on the OpenRouter row sends a key and no model; a later
    cover choice sends a model and no key, which reuses the saved one."""
    client, store, repository = _real_reviewer_access_client(web, tmp_path)
    try:
        login = web.login()
        headers = {**web.origin, "x-csrf-token": login["csrf_token"]}
        empty = client.put(
            "/api/v1/reviewer-access/openrouter",
            headers=headers,
            json={"api_key": "", "expected_revision": 1},
        )
        assert empty.status_code == 422
        assert empty.json()["error"]["code"] == "reviewer_access_invalid"
        saved = client.put(
            "/api/v1/reviewer-access/openrouter",
            headers=headers,
            json={"api_key": "openrouter-key", "expected_revision": 1},
        )
        assert saved.status_code == 200, saved.text
        assert "openrouter-key" not in saved.text
        assert saved.json()["openrouter_key_configured"] is True
        assert saved.json()["mapping"] is None
        chosen = client.put(
            "/api/v1/reviewer-access/openrouter",
            headers=headers,
            json={"api_key": "", "expected_revision": 2, "model": "example/vision"},
        )
        assert chosen.status_code == 200, chosen.text
        assert chosen.json()["mapping"] == {
            "engine": "openrouter",
            "model": "example/vision",
        }
        assert store.snapshot()[1] == {"openrouter": "openrouter-key"}
    finally:
        repository.close()


def test_preparation_dismissal_rejects_declared_and_streamed_oversized_bodies(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    path = "/api/v1/review-preparation/dismiss"
    login = web.login()
    headers = {**web.origin, "x-csrf-token": login["csrf_token"]}

    declared = web.client.post(
        path,
        headers={**headers, "content-length": "2049"},
        content=b"{}",
    )
    streamed = web.client.post(
        path,
        headers={**headers, "content-type": "application/json"},
        content=iter((b'{"run_id":"', b"x" * 2048, b'"}')),
    )

    for response in (declared, streamed):
        assert response.status_code == 413
        assert response.headers["cache-control"] == "no-store, private"
        assert response.json() == {
            "schema_version": "review-error-v1",
            "error": {"code": "body_too_large"},
        }
    assert web.repository.dismissed_preparation_runs == []


def test_review_page_rotates_one_memory_only_csrf_token(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    login = web.login()
    inactive = web.client.get("/api/v1/review-preparation")
    assert inactive.status_code == 200, inactive.text
    assert inactive.json() == {
        "schema_version": REVIEW_PREPARATION_SCHEMA,
        "recovery_required": False,
        "libraries": [],
        "paused": False,
        "active": False,
        "actionable": False,
        "connections": [],
        "first_boot": False,
        "first_boot_complete": False,
        "first_boot_works": None,
        "presentation": None,
        "provider_throttling": None,
        "reviewer_pauses": [],
        "reviewer_limits": [],
    }
    page = web.client.get(f"/review/{web.case.review_case_id}")
    assert page.status_code == 200, page.text
    match = re.search(r'data-csrf-token="([A-Za-z0-9_-]{32,128})"', page.text)
    assert match is not None
    assert match is not None
    browser_csrf = match.group(1)
    assert browser_csrf != login["csrf_token"]
    assert f'data-build-identity="{TEST_REACT_BUILD_IDENTITY}"' in page.text
    script = web.client.get("/assets/review-app/assets/index-deadbeef.js")
    assert script.status_code == 200
    field = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}").json()[
        "fields"
    ][0]
    payload = {
        "destination": field["destination"],
        "outcome": "keep_current",
        "proposal_id": field["proposal_id"],
        "selected_value": None,
        "target_fingerprint": field["target_fingerprint"],
        "offered_alternatives_digest": field["offer_digest"],
    }
    stale = web.client.post(
        f"/api/v1/review-cases/{web.case.review_case_id}/decisions",
        headers={
            **web.origin,
            "X-CSRF-Token": login["csrf_token"],
            "Idempotency-Key": "browser-decision-rotate-0001",
        },
        json=payload,
    )
    assert stale.status_code == 403
    accepted = web.client.post(
        f"/api/v1/review-cases/{web.case.review_case_id}/decisions",
        headers={
            **web.origin,
            "X-CSRF-Token": browser_csrf,
            "Idempotency-Key": "browser-decision-rotate-0001",
        },
        json=payload,
    )
    assert accepted.status_code == 200, accepted.text


@pytest.mark.parametrize("name", ("x" * 2048, "界" * 682 + "ab"))
def test_preparation_http_preserves_maximum_display_names(
    web: ReviewWebContext[FakeReviewRepository], name: str
) -> None:
    assert len(name.encode("utf-8")) == 2048
    presentation = _preparation_presentation(PreparationRunState.RUNNING)
    web.repository.preparation_presentation_value = replace(
        presentation,
        active_books=(PreparationActiveBook(name, "Reading your files"),),
        recent_completions=(PreparationCompletion(name, "ready", 101),),
    )
    web.login()

    response = web.client.get("/api/v1/review-preparation")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store, private"
    assert response.json()["presentation"]["active_books"][0]["name"] == name
    assert response.json()["presentation"]["recent_completions"][0]["name"] == name


def test_authenticated_page_preserves_csrf_rotation_persistence_failure(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    web.login()
    web.repository.rotate_failure = True
    for path in (
        "/library",
        f"/review/{web.case.review_case_id}",
    ):
        unavailable = web.client.get(path)
        assert unavailable.status_code == 503, path
        assert unavailable.json()["error"]["code"] == "persistence", path


def test_authenticated_page_preserves_expired_rotation_as_unauthorized(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    web.login()
    web.repository.rotate_result = "unauthorized"
    for path in (
        "/library",
        f"/review/{web.case.review_case_id}",
    ):
        denied = web.client.get(path)
        assert denied.status_code == 401, path
        assert denied.json()["error"]["code"] == "unauthorized", path


def test_expired_session_redirects_html_shell_while_api_remains_json(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    web.login()
    web.now += 601
    shell = web.client.get("/library", follow_redirects=False)
    assert shell.status_code == 303
    assert shell.headers["location"] == "/login"
    api = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}")
    assert api.status_code == 401
    assert api.json()["error"]["code"] == "unauthorized"


@pytest.mark.parametrize("signed_in", [False, True], ids=["signed_out", "signed_in"])
@pytest.mark.parametrize(
    "query", ["", "?q=x&cursor=c&next=//evil.invalid"], ids=["bare", "with_query"]
)
def test_retired_attention_page_opens_library_with_the_attention_rail(
    web: ReviewWebContext[FakeReviewRepository], signed_in: bool, query: str
) -> None:
    if signed_in:
        web.login()
    bookmark = web.client.get("/attention" + query, follow_redirects=False)
    assert bookmark.status_code == 308
    assert bookmark.headers["location"] == "/library?lens=all&attention=open"
    landed = web.client.get(bookmark.headers["location"], follow_redirects=False)
    if signed_in:
        assert landed.status_code == 200
    else:
        assert landed.status_code == 303
        assert landed.headers["location"] == (
            "/login?next=%2Flibrary%3Flens%3Dall%26attention%3Dopen"
        )


def test_root_opens_library_only_with_a_valid_session(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    signed_out = web.client.get("/", follow_redirects=False)
    assert signed_out.status_code == 303
    assert signed_out.headers["location"] == "/login"
    web.login()
    signed_in = web.client.get("/", follow_redirects=False)
    assert signed_in.status_code == 303
    assert signed_in.headers["location"] == "/library"
    web.now += 601
    expired = web.client.get("/", follow_redirects=False)
    assert expired.headers["location"] == "/login"


@pytest.mark.parametrize(
    ("requested", "location"),
    [
        ("/library", "/login"),
        ("/library?lens=all", "/login?next=%2Flibrary%3Flens%3Dall"),
        (
            "/review/case-1?field=title",
            "/login?next=%2Freview%2Fcase-1%3Ffield%3Dtitle",
        ),
        ("/settings", "/login?next=%2Fsettings"),
        ("/policy", "/login?next=%2Fpolicy"),
        ("/activity", "/login?next=%2Factivity"),
        ("/review/case%201", "/login"),
    ],
    ids=[
        "library_plain",
        "library_query",
        "review_query",
        "settings",
        "policy",
        "activity",
        "undecodable_case",
    ],
)
def test_signed_out_workspace_page_signs_in_with_its_return_path(
    web: ReviewWebContext[FakeReviewRepository], requested: str, location: str
) -> None:
    shell = web.client.get(requested, follow_redirects=False)
    assert shell.status_code == 303
    assert shell.headers["location"] == location


@pytest.mark.parametrize(
    "next_path",
    [
        "/library?lens=all&attention=open",
        "/library?lens=all&page=2",
        "/review/review_case_" + "a" * 64,
        "/review/case-1?field=title",
        "/activity?filter=stopped",
    ],
    ids=[
        "library_attention_rail",
        "library_query",
        "review_case_id",
        "review_query",
        "activity_query",
    ],
)
def test_sign_in_page_carries_a_workspace_return_path(
    web: ReviewWebContext[FakeReviewRepository], next_path: str
) -> None:
    page = web.client.get("/login", params={"next": next_path})
    assert page.status_code == 200
    assert f' data-next="{html.escape(next_path)}"' in page.text


@pytest.mark.parametrize(
    "next_path",
    [
        "//evil.invalid/library",
        "///evil.invalid",
        "/\\evil.invalid",
        "https://evil.invalid/library",
        "javascript:alert(1)",
        "evil.invalid/library",
        "/library/../../evil",
        "/library/x",
        "/login",
        "/api/v1/library",
        "/attention",
        "/unknown",
        "/library#top",
        "/library?q=a b",
        '/library?q="><script>',
        "/library?q=\\evil",
        "/library\n",
        "/review/" + "a" * 129,
        "/library?" + "a" * 2049,
        "",
    ],
    ids=[
        "protocol_relative",
        "triple_slash",
        "backslash_host",
        "absolute_url",
        "javascript",
        "bare_host",
        "dot_segments",
        "nested_path",
        "login",
        "api",
        "retired_attention",
        "unknown_page",
        "fragment",
        "space",
        "markup",
        "query_backslash",
        "newline",
        "long_case_id",
        "long_query",
        "empty",
    ],
)
def test_sign_in_page_refuses_any_other_return_path(
    web: ReviewWebContext[FakeReviewRepository], next_path: str
) -> None:
    page = web.client.get("/login", params={"next": next_path})
    assert page.status_code == 200
    assert "data-next" not in page.text


def test_malformed_case_decision_body_is_bounded_before_validation(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    oversized = b"{" + b'"private":"' + b"x" * 9_000 + b'"}'
    declared = web.client.post(
        "/api/v1/review-cases/not-a-case/decisions",
        headers={**web.origin, "Content-Type": "application/json"},
        content=oversized,
    )
    assert declared.status_code == 413
    assert b"private" not in declared.content
    streamed = web.client.post(
        "/api/v1/review-cases/not-a-case/decisions",
        headers={**web.origin, "Content-Type": "application/json"},
        content=(chunk for chunk in (oversized[:4_500], oversized[4_500:])),
    )
    assert streamed.status_code == 413
    assert b"private" not in streamed.content


_REVIEWER_MUTATIONS = (
    ("post", "/api/v1/reviewer-access/openrouter/refresh"),
    ("put", "/api/v1/reviewer-access/openrouter"),
    ("delete", "/api/v1/reviewer-access/openrouter"),
    ("put", "/api/v1/reviewer-access/anthropic"),
    ("delete", "/api/v1/reviewer-access/anthropic"),
    ("put", "/api/v1/reviewer-access/openai"),
    ("delete", "/api/v1/reviewer-access/openai"),
    ("put", "/api/v1/reviewer-access/selection"),
    ("put", "/api/v1/reviewer-spending/limit"),
    ("post", "/api/v1/reviewer-spending/ask"),
)


@pytest.mark.parametrize(("method", "path"), _REVIEWER_MUTATIONS)
def test_reviewer_mutation_bodies_are_bounded_before_json_parsing(
    web: ReviewWebContext[FakeReviewRepository], method: str, path: str
) -> None:
    private = b'"api_key":"' + b"s" * 4_100 + b'"'
    response = web.client.request(
        method,
        path,
        headers={**web.origin, "Content-Type": "application/json"},
        content=(chunk for chunk in (b"{" + private[:2_000], private[2_000:] + b"}")),
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "body_too_large"
    assert b"api_key" not in response.content


def test_openrouter_body_limit_admits_the_largest_valid_key_envelope(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    response = web.client.put(
        "/api/v1/reviewer-access/openrouter",
        headers={**web.origin, "Content-Type": "application/json"},
        json={
            "api_key": "s" * 2_048,
            "expected_revision": 1,
            "model": "provider/model",
        },
    )

    assert response.status_code != 413


def test_origin_host_proxy_expiry_and_throttle_fail_closed(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    invalid_origin = web.client.post(
        "/api/v1/session/login",
        headers={"Origin": "https://evil.test"},
        json={"password": "correct horse"},
    )
    assert invalid_origin.status_code == 403
    for name in (
        "cache-control",
        "content-security-policy",
        "strict-transport-security",
        "x-frame-options",
    ):
        assert name in invalid_origin.headers
    forwarded = web.client.get("/login", headers={"X-Forwarded-Host": "review.test"})
    assert forwarded.status_code == 400
    for name in (
        "cache-control",
        "content-security-policy",
        "strict-transport-security",
        "x-frame-options",
    ):
        assert name in forwarded.headers
    for _ in range(5):
        failure = web.client.post(
            "/api/v1/session/login",
            headers=web.origin,
            json={"password": "wrong"},
        )
        assert failure.status_code == 401
    throttled = web.client.post(
        "/api/v1/session/login",
        headers=web.origin,
        json={"password": "correct horse"},
    )
    assert throttled.status_code == 429
    # The five attempts above pin the count the throttle counts to. These two
    # pin the window it counts over, from both sides: the recorded failures are
    # still inside a 300-second window at exactly 300 seconds, and outside it
    # one second later, where the next attempt is refused for the password
    # rather than for the throttle. The clock is `web.now`, an integer the
    # composition reads back through the context, so nothing here waits or
    # measures elapsed time.
    #
    # What this cannot see: the window is applied by the store, and the store
    # here is `FakeReviewRepository`, which mirrors
    # `adapters/persistence/review_sessions.py::begin_login` rather than being
    # it. The mutant this kills is in the constants `login` passes, so the two
    # agreeing about what a window means is an assumption, not a check.
    web.now += 300
    inside = web.client.post(
        "/api/v1/session/login",
        headers=web.origin,
        json={"password": "correct horse"},
    )
    assert inside.status_code == 429
    web.now += 1
    released = web.client.post(
        "/api/v1/session/login",
        headers=web.origin,
        json={"password": "wrong"},
    )
    assert released.status_code == 401
    web.repository.failures.clear()
    web.login()
    web.now += 601
    expired = web.client.get(f"/api/v1/review-cases/{web.case.review_case_id}")
    assert expired.status_code == 401


class _FailingSessionStore:
    """One session-store port whose login writes fail.

    `login` converts a store fault into `ReviewWebError("persistence")`, and
    #698 makes that identity the thing the failure reports rather than a
    generic runtime error. Forcing the fault through a separate implementation
    of the port keeps it on the boundary `login` must cross, instead of
    substituting a member on the shared fake -- which would stop reaching the
    call the moment the store's internals moved.
    """

    def __init__(self, *, failing_begin: bool) -> None:
        self._failing_begin = failing_begin

    def begin_login(
        self, now, client_digest, window_seconds, client_maximum, global_maximum
    ):
        if self._failing_begin:
            raise RuntimeError("session store unavailable")
        return True

    def create_review_session(
        self, session_digest, csrf_digest, created_at, expires_at, client_digest
    ):
        raise RuntimeError("session store unavailable")


def _session_service(repository, token: str, requested: list[int]):
    """One `OwnerSessionService` over a recording token factory and a fixed clock."""

    def token_factory(length: int) -> str:
        requested.append(length)
        return token

    return OwnerSessionService(
        repository,
        lambda _password: True,
        lambda token: hashlib.sha256(token.encode()).hexdigest(),
        lambda: 1_000,
        600,
        token_factory=token_factory,
        client_digest=lambda identity: hashlib.sha256(identity.encode()).hexdigest(),
    )


def test_login_pins_the_token_and_password_bounds_it_declares(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    requested: list[int] = []
    issued = _session_service(web.repository, "a" * 32, requested).login(
        "correct horse", "client:192.0.2.10"
    )
    # Two tokens, each requested at exactly the declared length, and a token of
    # exactly the lower bound admitted rather than refused.
    assert [32, 32] == requested
    assert 32 == len(issued.session_token) == len(issued.csrf_token)

    for length in (31, 129):
        with pytest.raises(ReviewWebError) as refused:
            _session_service(web.repository, "a" * length, []).login(
                "correct horse", "client:192.0.2.10"
            )
        assert "runtime" == refused.value.code

    # One byte is inside the declared password length, so it reaches the
    # verifier rather than being refused for its size.
    admitted = _session_service(web.repository, "a" * 32, []).login(
        "x", "client:192.0.2.10"
    )
    assert 32 == len(admitted.session_token)

    for failing_begin in (True, False):
        with pytest.raises(ReviewWebError) as unavailable:
            _session_service(
                _FailingSessionStore(failing_begin=failing_begin), "a" * 32, []
            ).login("correct horse", "client:192.0.2.10")
        assert "persistence" == unavailable.value.code


def test_verifier_bound_session_digest_invalidates_replaced_owner_verifier(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    old_verifier = PasswordHasher().hash("correct horse")
    old_verify, old_digest, old_client = owner_password_binding(old_verifier)
    tokens = iter(("s" * 32, "c" * 32))
    old_sessions = OwnerSessionService(
        web.repository,
        old_verify,
        old_digest,
        lambda: 1_000,
        600,
        lambda _length: next(tokens),
        client_digest=old_client,
    )
    issued = old_sessions.login("correct horse", "client:192.0.2.10")
    assert old_sessions.authenticate(issued.session_token) == "owner"

    new_verifier = PasswordHasher().hash("correct horse")
    new_verify, new_digest, new_client = owner_password_binding(new_verifier)
    replaced_sessions = OwnerSessionService(
        web.repository,
        new_verify,
        new_digest,
        lambda: 1_000,
        600,
        lambda _length: "n" * 32,
        client_digest=new_client,
    )
    with pytest.raises(ReviewWebError, match="unauthorized"):
        replaced_sessions.authenticate(issued.session_token)
    assert (
        replaced_sessions.login("correct horse", "client:192.0.2.10").session_token
        == "n" * 32
    )
    assert issued.session_token not in web.repository.sessions
    assert old_verifier not in repr(web.repository.sessions)


def test_openapi_is_deterministic_and_secret_free(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    anonymous = web.client.get("/api/v1/openapi.json")
    assert anonymous.status_code == 401
    web.login()
    first = web.client.get("/api/v1/openapi.json")
    second = web.client.get("/api/v1/openapi.json")
    assert first.content == second.content
    expected = json.loads(
        Path("docs/reference/review-openapi-v1.json").read_text(encoding="utf-8")
    )
    assert first.json() == expected

    assert (
        expected["components"]["schemas"]["SecretWrite"]["properties"]["value"][
            "writeOnly"
        ]
        is True
    )
    assert (
        set(
            first.json()["components"]["schemas"]["_OperationalIncident"]["properties"][
                "code"
            ]["anyOf"][0]["enum"]
        )
        == _FAILURE_CODES
    )
    assert (
        "413"
        in expected["paths"]["/api/v1/metadata-policy/drafts"]["post"]["responses"]
    )
    assert (
        "413"
        in expected["paths"]["/api/v1/metadata-policy/activate"]["post"]["responses"]
    )
    for path, path_item in expected["paths"].items():
        if path == "/api/v1/session/login":
            continue
        for method in ("post", "put", "patch", "delete"):
            operation = path_item.get(method)
            if operation is None:
                continue
            build_parameters = [
                parameter
                for parameter in operation.get("parameters", [])
                if parameter.get("name") == "x-ml-build-identity"
            ]
            assert len(build_parameters) == 1, (path, method)
            assert build_parameters[0]["required"]
            assert build_parameters[0]["in"] == "header"
            assert "409" in operation["responses"]
    schemas = expected["components"]["schemas"]
    automatic_destination = schemas["_AutomaticDecisionProjection"]["properties"][
        "destination"
    ]
    assert "cover" not in automatic_destination["enum"]
    cover_automatic = schemas["_CoverAutomaticDecisionProjection"]
    assert cover_automatic["properties"]["destination"]["const"] == "cover"
    assert "supersedes_decision_id" in cover_automatic["required"]
    qualification_items = schemas["_PolicyProfileResponse"]["properties"][
        "rich_qualification"
    ]["items"]
    closed_qualification: dict[str, str] = {}
    for reference in qualification_items["anyOf"]:
        schema = schemas[reference["$ref"].rsplit("/", 1)[-1]]
        properties = schema["properties"]
        field = properties["field"]["const"]
        disposition = properties["disposition"]["const"]
        option_schema = properties["option"]
        options = (
            option_schema["enum"]
            if "enum" in option_schema
            else [option_schema["const"]]
        )
        closed_qualification.update(
            {f"{field}:{option}": disposition for option in options}
        )
    assert {
        **dict(F20_OPTION_DISPOSITIONS),
        "cover_order:fixed_source_order": "pass",
        **{
            key: "pass"
            for key in (
                "title_layout:preserve",
                "title_layout:title_and_subtitle",
                "date_precision:year",
                "date_precision:full_date",
                "language_rendering:display_name",
                "contributor_names:preserve",
                "contributor_names:canonical",
                "publisher_preference:publisher",
            )
        },
        **{
            key: "not_qualified"
            for key in (
                "publisher_preference:imprint",
                "series:add_qualified",
                "series:replace_qualified",
                "description_fill:replace_safe_plain_text",
                "explicit:adult_product",
            )
        },
    } == closed_qualification
    assert "HTTPValidationError" not in schemas
    assert all(
        schema.get("additionalProperties") is False
        for schema in schemas.values()
        if schema.get("type") == "object"
    )
    for path, schema in (
        ("/api/v1/metadata-policy/automatic-safety/pause", "_AutomaticPauseRequest"),
        (
            "/api/v1/metadata-policy/automatic-safety/recover",
            "_AutomaticRecoveryRequest",
        ),
        (
            "/api/v1/metadata-policy/automatic-safety/suspend",
            "_AutomaticSuspendRequest",
        ),
    ):
        assert {"$ref": f"#/components/schemas/{schema}"} == expected["paths"][path][
            "post"
        ]["requestBody"]["content"]["application/json"]["schema"]
    assert str(web.hash_path).encode() not in first.content
    assert b"correct horse" not in first.content
    decision_operation = expected["paths"][
        "/api/v1/review-cases/{review_case_id}/decisions"
    ]["post"]
    assert "404" in decision_operation["responses"]
    assert expected["components"]["securitySchemes"]["OwnerSession"] == {
        "in": "cookie",
        "name": "ml_session",
        "type": "apiKey",
    }
    assert decision_operation["security"] == [{"OwnerSession": []}]
    protected_operations = {
        (method, path)
        for path, path_item in expected["paths"].items()
        for method, operation in path_item.items()
        if operation.get("security") == [{"OwnerSession": []}]
    }
    assert protected_operations == {
        ("post", "/api/v1/reviewer-access/description-model/test"),
        ("post", "/api/v1/reviewer-access/taste-model/test"),
        ("post", "/api/v1/reviewer-access/judge-model/test"),
        ("post", "/api/v1/review-cases/{review_case_id}/description-advice/retry"),
        ("post", "/api/v1/review-cases/{review_case_id}/description-advice/selection"),
        ("get", "/api/v1/appearance"),
        ("get", "/api/v1/reviewer-access"),
        ("delete", "/api/v1/reviewer-access/openrouter"),
        ("put", "/api/v1/reviewer-access/openrouter"),
        ("post", "/api/v1/reviewer-access/openrouter/refresh"),
        ("put", "/api/v1/reviewer-access/selection"),
        ("get", "/api/v1/reviewer-access/labs"),
        ("get", "/api/v1/reviewer-spending"),
        ("put", "/api/v1/reviewer-spending/limit"),
        ("post", "/api/v1/reviewer-spending/ask"),
        ("put", "/api/v1/reviewer-access/anthropic"),
        ("delete", "/api/v1/reviewer-access/anthropic"),
        ("put", "/api/v1/reviewer-access/openai"),
        ("delete", "/api/v1/reviewer-access/openai"),
        ("get", "/api/v1/settings"),
        ("patch", "/api/v1/settings"),
        ("post", "/api/v1/provider-recovery/retry"),
        ("get", "/api/v1/activity"),
        ("get", "/api/v1/activity/permission-readiness"),
        ("get", "/api/v1/activity/consent-state"),
        ("get", "/api/v1/activity/write-plan"),
        ("get", "/api/v1/activity/{event_id}/transitions"),
        ("post", "/api/v1/activity/consent"),
        ("post", "/api/v1/activity/{connection}/{library}/revoke"),
        ("get", "/api/v1/attention"),
        ("get", "/api/v1/library"),
        ("get", "/api/v1/library/cover"),
        ("get", "/api/v1/library/duplicates"),
        ("get", "/api/v1/library/file-health"),
        ("get", "/api/v1/library/file-census"),
        ("get", "/api/v1/library/names"),
        ("get", "/api/v1/library/names/groups"),
        ("get", "/api/v1/library/names/works"),
        ("get", "/api/v1/library/genres"),
        ("get", "/api/v1/library/genres/search"),
        ("get", "/api/v1/library/genres/unknown"),
        ("get", "/api/v1/library/genres/works"),
        ("post", "/api/v1/library/genres/changes"),
        ("post", "/api/v1/library/genres/apply"),
        ("post", "/api/v1/library/genres/applications/{application_id}/retry"),
        ("get", "/api/v1/library/progress"),
        ("get", "/api/v1/library/report"),
        ("post", "/api/v1/library/visit"),
        ("get", "/api/v1/library/link"),
        ("post", "/api/v1/library/link/withdraw"),
        ("post", "/api/v1/library/find/searches"),
        ("post", "/api/v1/libraries/{connection}/{library}/identifier-previews"),
        ("get", "/api/v1/identifier-previews/{preview_id}"),
        ("post", "/api/v1/identifier-previews/{preview_id}/import"),
        ("get", "/api/v1/identifier-imports/{import_id}"),
        ("post", "/api/v1/identifier-imports/{import_id}/withdraw"),
        ("get", "/api/v1/library/find/searches/{search_id}/previews/{position}"),
        ("post", "/api/v1/library/find/searches/{search_id}/choice"),
        ("get", "/api/v1/covers"),
        ("get", "/api/v1/covers/calibration"),
        ("get", "/api/v1/covers/replaced"),
        ("get", "/api/v1/covers/earlier-choice"),
        ("get", "/api/v1/covers/history-choice"),
        ("get", "/api/v1/covers/taste"),
        ("get", "/api/v1/covers/taste/preview"),
        ("post", "/api/v1/covers/taste/retry"),
        ("post", "/api/v1/covers/taste/suggestions/retry"),
        ("post", "/api/v1/covers/taste/rules"),
        ("get", "/api/v1/operations/status"),
        ("get", "/api/v1/operations/support/preview"),
        ("post", "/api/v1/operations/support/export"),
        ("get", "/api/v1/field-effects/{plan_id}"),
        (
            "post",
            "/api/v1/review-cases/{review_case_id}/fields/{destination}/return-to-automatic",
        ),
        ("post", "/api/v1/field-effects/{plan_id}/apply"),
        ("post", "/api/v1/field-effects/{plan_id}/reconcile"),
        ("post", "/api/v1/field-effects/{plan_id}/retry"),
        ("post", "/api/v1/field-effects/pause"),
        ("post", "/api/v1/field-effects/resume"),
        ("post", "/api/v1/metadata-policy/activate"),
        ("post", "/api/v1/metadata-policy/drafts"),
        ("get", "/api/v1/metadata-policy/drafts/{policy_id}"),
        ("post", "/api/v1/metadata-policy/preview"),
        ("get", "/api/v1/metadata-policy/preview-mode"),
        ("post", "/api/v1/metadata-policy/preview-mode/enter"),
        ("post", "/api/v1/metadata-policy/preview-mode/confirm-automatic"),
        ("get", "/api/v1/metadata-policy/preview-mode/leave-preview"),
        ("get", "/api/v1/metadata-policy/preview-mode/outcomes"),
        ("get", "/api/v1/metadata-policy/automatic-safety"),
        ("post", "/api/v1/metadata-policy/automatic-safety/pause"),
        ("post", "/api/v1/metadata-policy/automatic-safety/recover"),
        ("post", "/api/v1/metadata-policy/automatic-safety/suspend"),
        ("get", "/api/v1/metadata-policy/state"),
        ("get", "/api/v1/metadata-policy/transition"),
        (
            "post",
            "/api/v1/metadata-policy/transitions/{transition_id}/acknowledge",
        ),
        (
            "post",
            "/api/v1/metadata-policy/transitions/{transition_id}/retry",
        ),
        ("post", "/api/v1/metadata-policy/validate"),
        ("get", "/api/v1/review-preparation"),
        ("post", "/api/v1/review-preparation/dismiss"),
        ("post", "/api/v1/review-preparation/first-boot/acknowledge"),
        ("get", "/api/v1/upgrade-notice"),
        ("post", "/api/v1/upgrade-notice/{regeneration_id}/dismiss"),
        ("get", "/api/v1/restore-point"),
        ("delete", "/api/v1/restore-point"),
        # The live invalidation stream is a protected read like any other.
        ("get", "/api/v1/updates"),
        ("get", "/api/v1/review-cases/{review_case_id}"),
        ("get", "/api/v1/review-cases/{review_case_id}/successor"),
        (
            "get",
            "/api/v1/review-cases/{review_case_id}/cover-considerations/{consideration_id}/images/{reference}",
        ),
        (
            "post",
            "/api/v1/review-cases/{review_case_id}/cover-considerations/retry",
        ),
        ("get", "/api/v1/review-cases/{review_case_id}/evidence"),
        ("get", "/api/v1/review-cases/{review_case_id}/history"),
        ("post", "/api/v1/review-cases/{review_case_id}/decisions"),
        (
            "post",
            "/api/v1/review-preparation/{connection}/{library_name}/scan",
        ),
        (
            "post",
            "/api/v1/review-preparation/{connection}/{library_name}/retry",
        ),
        ("post", "/api/v1/review-preparation/{connection}/check-connection"),
        ("post", "/api/v1/review-preparation/pause"),
        ("post", "/api/v1/review-preparation/resume"),
        ("post", "/api/v1/session/logout"),
        ("post", "/api/v1/session/logout-others"),
        ("post", "/api/v1/session/password"),
    }
    response_statuses = {
        (method, path): set(operation["responses"])
        for path, path_item in expected["paths"].items()
        for method, operation in path_item.items()
    }
    assert response_statuses[("get", "/api/v1/restore-point")] == {
        "200",
        "400",
        "401",
        "503",
    }
    assert response_statuses[("delete", "/api/v1/restore-point")] == {
        "204",
        "400",
        "401",
        "403",
        "409",
        "413",
        "422",
        "503",
    }
    assert response_statuses[("post", "/api/v1/session/login")] == {
        "200",
        "400",
        "401",
        "403",
        "413",
        "422",
        "429",
        "503",
    }
    assert response_statuses[("post", "/api/v1/session/logout")] == {
        "204",
        "400",
        "401",
        "403",
        "409",
        "413",
        "422",
        "503",
    }
    assert response_statuses[("post", "/api/v1/session/password")] == {
        "204",
        "400",
        "401",
        "403",
        "409",
        "413",
        "422",
        "429",
        "503",
    }
    assert response_statuses[("post", "/api/v1/session/logout-others")] == {
        "204",
        "400",
        "401",
        "403",
        "409",
        "413",
        "422",
        "503",
    }
    assert response_statuses[
        ("post", "/api/v1/review-cases/{review_case_id}/decisions")
    ] == {
        "200",
        "400",
        "401",
        "403",
        "404",
        "409",
        "413",
        "422",
        "503",
    }
    for operation in _REVIEWER_MUTATIONS:
        assert "413" in response_statuses[operation]
    for path in (
        "/api/v1/review-cases/{review_case_id}",
        "/api/v1/review-cases/{review_case_id}/successor",
        "/api/v1/review-cases/{review_case_id}/evidence",
        "/api/v1/review-cases/{review_case_id}/history",
    ):
        assert response_statuses[("get", path)] == {
            "200",
            "400",
            "401",
            "404",
            "409",
            "422",
        }
    for path in ("/api/v1/library", "/api/v1/attention"):
        assert response_statuses[("get", path)] == {
            "200",
            "400",
            "401",
            "422",
            "503",
        }
    assert response_statuses[("get", "/api/v1/review-preparation")] == {
        "200",
        "400",
        "401",
        "503",
    }
    assert response_statuses[("get", "/api/v1/field-effects/{plan_id}")] == {
        "200",
        "400",
        "401",
        "404",
        "422",
        "503",
    }
    for path in (
        "/api/v1/field-effects/{plan_id}/apply",
        "/api/v1/field-effects/{plan_id}/reconcile",
    ):
        assert response_statuses[("post", path)] == {
            "200",
            "400",
            "401",
            "403",
            "404",
            "409",
            "413",
            "422",
            "503",
        }
    for path in (
        "/api/v1/field-effects/pause",
        "/api/v1/field-effects/resume",
    ):
        assert response_statuses[("post", path)] == {
            "204",
            "400",
            "401",
            "403",
            "409",
            "413",
            "422",
            "503",
        }
    assert response_statuses[("post", "/api/v1/field-effects/{plan_id}/retry")] == {
        "204",
        "400",
        "401",
        "403",
        "404",
        "409",
        "413",
        "422",
        "503",
    }
    assert response_statuses[
        (
            "post",
            "/api/v1/review-preparation/{connection}/{library_name}/scan",
        )
    ] == {
        "202",
        "400",
        "401",
        "403",
        "404",
        "409",
        "413",
        "422",
        "503",
    }
    assert response_statuses[("post", "/api/v1/review-preparation/pause")] == {
        "200",
        "400",
        "401",
        "403",
        "409",
        "413",
        "422",
        "503",
    }
    assert response_statuses[("post", "/api/v1/review-preparation/resume")] == {
        "200",
        "400",
        "401",
        "403",
        "409",
        "413",
        "422",
        "503",
    }
    assert response_statuses[
        ("post", "/api/v1/review-preparation/{connection}/{library_name}/retry")
    ] == {
        "202",
        "400",
        "401",
        "403",
        "404",
        "409",
        "413",
        "422",
        "503",
    }
    assert response_statuses[
        ("post", "/api/v1/review-preparation/{connection}/check-connection")
    ] == {
        "200",
        "400",
        "401",
        "403",
        "404",
        "409",
        "413",
        "422",
        "503",
    }
    headers = {
        value["name"]: value
        for value in decision_operation["parameters"]
        if value["in"] == "header"
    }
    assert headers["x-csrf-token"]["required"]
    assert headers["idempotency-key"]["required"]
    invalid = web.client.post(
        "/api/v1/session/login",
        headers=web.origin,
        json={"password": "secret", "unexpected": "private-value"},
    )
    assert invalid.status_code == 422
    assert b"private-value" not in invalid.content


def _shadow_mentions(value: object, pointer: str = "") -> Iterator[tuple[str, str]]:
    # Every key or string value that says "shadow", with its JSON pointer.
    if isinstance(value, dict):
        for key, item in cast("dict[str, object]", value).items():
            child = pointer + "/" + key.replace("~", "~0").replace("/", "~1")
            if "shadow" in key.lower():
                yield child, key
            yield from _shadow_mentions(item, child)
    elif isinstance(value, list):
        for index, item in enumerate(cast("list[object]", value)):
            yield from _shadow_mentions(item, f"{pointer}/{index}")
    elif isinstance(value, str) and "shadow" in value.lower():
        yield pointer, value


def test_openapi_never_names_shadow() -> None:
    # The read-time API says "preview". The stored outcome set's version, the
    # last "shadow", stays in the store (#1847).
    document = json.loads(
        Path("docs/reference/review-openapi-v1.json").read_text(encoding="utf-8")
    )

    assert set(_shadow_mentions(document)) == set()


def test_openrouter_request_validation_redacts_the_write_only_key() -> None:
    from mechanical_librarian.interfaces.web.app import _OpenRouterWriteRequest

    canary = "secret-canary-" + "x" * 2048
    request = _OpenRouterWriteRequest.model_validate(
        {"expected_revision": 1, "api_key": canary, "model": "example/vision"}
    )
    assert canary not in str(request)
    assert canary not in repr(request.model_dump())


def test_parallel_failures_reserve_the_five_attempt_bound(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    def attempt(_: int) -> int:
        return web.client.post(
            "/api/v1/session/login",
            headers=web.origin,
            json={"password": "wrong"},
        ).status_code

    with ThreadPoolExecutor(max_workers=6) as executor:
        statuses = list(executor.map(attempt, range(6)))
    assert sorted(statuses) == [401, 401, 401, 401, 401, 429]
    assert len(web.repository.failures) == 5


def test_login_body_is_bounded_before_json_parsing_or_throttling(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    oversized = web.client.post(
        "/api/v1/session/login",
        headers=web.origin,
        content=b'{"password":"' + b"x" * 4096 + b'"}',
    )
    assert oversized.status_code == 413
    assert oversized.json()["error"]["code"] == "body_too_large"
    assert web.repository.failures == []
    streamed = web.client.post(
        "/api/v1/session/login",
        headers=web.origin,
        content=iter([b'{"password":"', b"x" * 4096, b'"}']),
    )
    assert streamed.status_code == 413
    assert web.repository.failures == []


def test_browser_asset_loads_all_read_models_without_html_injection(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    script = web.client.get("/assets/review-app/assets/index-deadbeef.js")
    assert script.status_code == 200
    assert script.headers["content-type"].startswith("text/javascript")


def test_argon2i_hash_file_is_rejected(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    web.client.close()
    web.hash_path.write_text(
        PasswordHasher(type=Type.I).hash("correct horse"), encoding="utf-8"
    )
    os.chmod(web.hash_path, 0o600)
    configuration = ReviewWebConfiguration(
        tls_certificate_file="/synthetic/review.crt",
        tls_private_key_file="/synthetic/review.key",
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
    )
    with pytest.raises(ReviewWebError):
        create_transport_test_app(web.repository, configuration)


def _served(server: uvicorn.Server) -> None:
    """Uvicorn's own serving, over at once and without a listener."""
    server.started = True


def test_composition_uses_one_application_owner_for_worker_threads(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    from threading import RLock

    from mechanical_librarian.application.operation_admission import OperationAdmission
    from tests.support.tls import synthetic_tls_identity

    admission = OperationAdmission()
    repository = Mock()
    repository.operation_admission = admission
    repository.operation_lock = RLock()
    repository.reviewer_access_store.return_value.read.return_value = (
        SimpleNamespace(cover_observation=None),
        frozenset(),
    )
    repository.reviewer_access_store.return_value.snapshot.return_value = (
        SimpleNamespace(cover_observation=None),
        {},
    )
    database = Path(web.temporary.name) / "application.sqlite3"
    certificate, private_key = synthetic_tls_identity(Path(web.temporary.name))
    configuration = ReviewWebConfiguration(
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
        tls_certificate_file=str(certificate),
        tls_private_key_file=str(private_key),
    )
    with (
        patch(
            "mechanical_librarian.bootstrap.composition.OperationAdmission",
            return_value=admission,
        ),
        patch(
            "mechanical_librarian.bootstrap.composition.load_configuration_file",
            return_value=ApplicationConfiguration(
                review=configuration,
                connections=(),
                providers=(),
                libraries=(),
                mounts=(),
            ),
        ),
        patch(
            "mechanical_librarian.bootstrap.composition.open_repository",
            return_value=repository,
        ) as opened,
        patch(
            "mechanical_librarian.bootstrap.composition.file_settings_projection",
            return_value=SimpleNamespace(document=Mock(), secrets=()),
        ),
        patch(
            "mechanical_librarian.bootstrap.composition.create_review_app",
            return_value=object(),
        ),
        patch(
            "mechanical_librarian.bootstrap.composition.create_review_pipeline",
            # Status reads the pipeline's configured libraries (#2208).
            return_value=Mock(libraries=()),
        ),
        patch(
            "mechanical_librarian.bootstrap.composition.CoverArtifactStore",
            return_value=Mock(),
        ),
        patch("uvicorn.Server.run", _served),
    ):
        run_review_server(
            Path("/config.json"),
            database,
            Path(web.temporary.name) / "catalogue.sqlite3",
            Path(web.temporary.name) / "artifacts",
            "127.0.0.1",
            8443,
        )
    assert opened.call_args_list == [
        call(
            database,
            create=True,
            cross_thread=True,
            admission=admission,
            recover_stale_bindings=True,
            activity_documents=ANY,
            request_cache=True,
        ),
    ]


def test_store_composition_fault_preserves_pending_restart_acknowledgement(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    repository = Mock()
    store = repository.owner_settings_store.return_value
    document = Mock(revision=7, pending_restart=["libraries"])
    store.activate_runtime.return_value = (
        SimpleNamespace(document=document),
        {"connection.primary.key": "synthetic-secret"},
        web.hash_path.read_text(encoding="utf-8").strip(),
    )
    review = ReviewWebConfiguration(
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
        tls_certificate_file="/synthetic/certificate.pem",
        tls_private_key_file="/synthetic/private-key.pem",
    )
    configuration = ApplicationConfiguration(
        review=review, connections=(), providers=(), libraries=(), mounts=()
    )
    tls = SimpleNamespace(
        certificate_file="/synthetic/certificate.pem",
        private_key_file="/synthetic/private-key.pem",
    )
    with (
        patch(
            "mechanical_librarian.bootstrap.composition.load_configuration_file",
            side_effect=FileNotFoundError,
        ),
        patch(
            "mechanical_librarian.bootstrap.composition.resolve_review_bootstrap",
            return_value=SimpleNamespace(
                tls_certificate_file=Path(tls.certificate_file),
                tls_private_key_file=Path(tls.private_key_file),
            ),
        ),
        patch(
            "mechanical_librarian.bootstrap.composition.open_review_tls_identity",
            return_value=nullcontext(tls),
        ),
        patch(
            "mechanical_librarian.bootstrap.composition.open_repository",
            return_value=repository,
        ),
        patch(
            "mechanical_librarian.bootstrap.composition.store_runtime_configuration",
            return_value=configuration,
        ),
        patch(
            "mechanical_librarian.bootstrap.composition.create_review_pipeline",
            side_effect=RuntimeError("synthetic later composition fault"),
        ),
    ):
        with pytest.raises(RuntimeError, match="later composition fault"):
            run_review_server(
                Path("/data/config.json"),
                Path(web.temporary.name) / "application.sqlite3",
                Path("/synthetic/catalogue.sqlite3"),
                Path("/synthetic/artifacts"),
                "127.0.0.1",
                18444,
            )

    store.acknowledge_runtime.assert_not_called()


def test_served_composition_keeps_automatic_safety_reachable(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    # Every other test in this suite hands `compose_review_application` a
    # repository directly, so nothing exercised what the server actually
    # composes. `AutomaticSafetyControls` duck-types through `object` and
    # converts a missing member into "automatic safety is unavailable", so a
    # composition that dropped the safety seam read as a domain error rather
    # than a wiring fault and every safety read and mutation failed silently.
    from tests.support.tls import synthetic_tls_identity

    root = Path(web.temporary.name)
    database = root / "application.sqlite3"
    private = root / "private"
    private.mkdir()
    os.chmod(private, 0o700)
    repository = open_repository(database)
    certificate, private_key = synthetic_tls_identity(root)
    configuration = ReviewWebConfiguration(
        canonical_origin="https://review.test",
        owner_password_hash_file=str(web.hash_path),
        tls_certificate_file=str(certificate),
        tls_private_key_file=str(private_key),
    )
    composed: list[object] = []
    try:
        with (
            patch(
                "mechanical_librarian.bootstrap.composition.load_configuration_file",
                return_value=ApplicationConfiguration(
                    review=configuration,
                    connections=(),
                    providers=(),
                    libraries=(),
                    mounts=(),
                ),
            ),
            patch(
                "mechanical_librarian.bootstrap.composition.open_repository",
                return_value=repository,
            ),
            patch(
                "mechanical_librarian.bootstrap.composition.file_settings_projection",
                return_value=SimpleNamespace(document=Mock(), secrets=()),
            ),
            patch(
                "mechanical_librarian.bootstrap.composition.create_review_app",
                side_effect=lambda application, _: composed.append(application),
            ),
            patch(
                "mechanical_librarian.bootstrap.composition.create_review_pipeline",
                # Status reads the pipeline's configured libraries (#2208).
                return_value=Mock(libraries=()),
            ),
            patch(
                "mechanical_librarian.bootstrap.composition.CoverArtifactStore",
                return_value=Mock(),
            ),
            patch("uvicorn.Server.run", _served),
        ):
            run_review_server(
                Path("/config.json"),
                database,
                root / "catalogue.sqlite3",
                root / "artifacts",
                "127.0.0.1",
                8443,
            )
        application = composed[0]
        safety = application.automatic_safety
        assert not safety.state().paused
        safety.pause(True, 5)
        assert safety.state().paused
    finally:
        repository.close()


def test_first_boot_acknowledgement_is_authenticated_csrf_bound_and_durable(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    acknowledgements: list[str] = []
    web.client.close()
    app = create_transport_test_app(
        web.repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin="https://review.test",
            owner_password_hash_file=str(web.hash_path),
        ),
        first_boot=True,
        acknowledge_first_boot=lambda: acknowledgements.append("acknowledged"),
    )
    web.client = TestClient(app, base_url="https://review.test")
    web.client.headers["x-ml-build-identity"] = TEST_REACT_BUILD_IDENTITY
    anonymous = web.client.post(
        "/api/v1/review-preparation/first-boot/acknowledge",
        headers={**web.origin, "x-csrf-token": "x" * 32},
    )
    assert anonymous.status_code == 401
    login = web.login()
    wrong_csrf = web.client.post(
        "/api/v1/review-preparation/first-boot/acknowledge",
        headers={**web.origin, "x-csrf-token": "x" * 32},
    )
    assert wrong_csrf.status_code == 403
    acknowledged = web.client.post(
        "/api/v1/review-preparation/first-boot/acknowledge",
        headers={**web.origin, "x-csrf-token": str(login["csrf_token"])},
    )
    assert acknowledged.status_code == 200, acknowledged.text
    assert acknowledged.json()["first_boot"] is False
    assert acknowledgements == ["acknowledged"]


@pytest.mark.parametrize("mode", ["http", "direct", "proxy"])
def test_browser_transport_cookie_hsts_and_session_contract(mode: str) -> None:
    context = review_web_context(FakeReviewRepository, mode=mode)
    web = next(context)
    try:
        secure = mode != "http"
        for path, status in [
            ("/login", 200),
            ("/api/v1/library", 401),
            ("/health/ready", 200),
            # No operational status is composed here, so nothing can say no
            # work waits on the owner (#2208).
            ("/health/owner", 503),
        ]:
            response = web.client.get(path)
            assert response.status_code == status
            assert ("strict-transport-security" in response.headers) is secure
        response = web.client.post(
            "/api/v1/session/login",
            headers=web.origin,
            json={"password": "correct horse"},
        )
        assert response.status_code == 200
        cookie = response.headers["set-cookie"]
        assert ("; Secure" in cookie) is secure
        assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Path=/" in cookie
        assert "Max-Age=600" in cookie
        # A real TLS proxy forwards this Secure cookie to its HTTP backend.
        web.client.headers["cookie"] = cookie.split(";", 1)[0]
        web.client.headers["x-ml-build-identity"] = TEST_REACT_BUILD_IDENTITY
        assert web.client.get("/api/v1/library").status_code == 200
        logout = web.client.post(
            "/api/v1/session/logout",
            headers={**web.origin, "x-csrf-token": response.json()["csrf_token"]},
        )
        assert logout.status_code == 204
        assert ("; Secure" in logout.headers["set-cookie"]) is secure
        assert "Max-Age=0" in logout.headers["set-cookie"]
        assert web.client.get("/api/v1/library").status_code == 401
    finally:
        context.close()
        web.close()


@pytest.mark.parametrize("mode", ["http", "direct", "proxy"])
@pytest.mark.parametrize(
    "failure", ["host", "origin", "validation", "declared", "streamed"]
)
def test_browser_transport_hsts_in_early_failures(mode: str, failure: str) -> None:
    context = review_web_context(FakeReviewRepository, mode=mode)
    web = next(context)
    try:
        headers = dict(web.origin)
        if failure == "host":
            headers["host"] = "wrong.invalid"
            if mode == "proxy":
                headers["x-forwarded-host"] = "wrong.invalid"
        if failure == "origin":
            headers["Origin"] = "https://wrong.invalid"
        if failure == "declared":
            headers["content-length"] = "999999"
        if failure == "streamed":
            response = web.client.post(
                "/api/v1/session/login", headers=headers, content=iter([b"x" * 2049])
            )
        else:
            response = web.client.post(
                "/api/v1/session/login", headers=headers, json={}
            )
        assert (
            response.status_code
            == {
                "host": 400,
                "origin": 403,
                "validation": 422,
                "declared": 413,
                "streamed": 413,
            }[failure]
        )
        assert ("strict-transport-security" in response.headers) is (mode != "http")
        assert response.headers["x-frame-options"] == "DENY"
    finally:
        context.close()
        web.close()


@pytest.mark.parametrize("peer", ["127.0.0.1", "192.0.2.1", None])
@pytest.mark.parametrize(
    "headers",
    [
        [("host", "review.test")],
        [("host", "review.test"), ("x-forwarded-host", "review.test")],
        [("host", "review.test"), ("x-forwarded-proto", "https")],
        [
            ("host", "review.test"),
            ("x-forwarded-host", "review.test"),
            ("x-forwarded-proto", "https"),
        ],
        [
            ("host", "review.test"),
            ("host", "review.test"),
            ("x-forwarded-host", "review.test"),
            ("x-forwarded-proto", "https"),
        ],
        [
            ("host", "review.test"),
            ("x-forwarded-host", "review.test"),
            ("x-forwarded-host", "review.test"),
            ("x-forwarded-proto", "https"),
        ],
        [
            ("host", "review.test"),
            ("x-forwarded-host", "review.test"),
            ("x-forwarded-proto", "https"),
            ("x-forwarded-proto", "https"),
        ],
        [
            ("host", "review.test"),
            ("x-forwarded-host", "review.test,other"),
            ("x-forwarded-proto", "https"),
        ],
        [
            ("host", "review.test"),
            ("x-forwarded-host", "review.test"),
            ("x-forwarded-proto", "https"),
            ("forwarded", "proto=https"),
        ],
        [
            ("host", "review.test"),
            ("x-forwarded-host", "review.test"),
            ("x-forwarded-proto", "http"),
        ],
    ],
)
def test_raw_proxy_admission_is_exact(
    peer: str | None, headers: list[tuple[str, str]]
) -> None:
    from starlette.requests import Request

    from mechanical_librarian.interfaces.web.app import _request_matches_origin

    request = Request(
        {
            "type": "http",
            "scheme": "http",
            "path": "/login",
            "headers": [(k.encode(), v.encode()) for k, v in headers],
            "client": None if peer is None else (peer, 12345),
            "server": ("review.test", 80),
        }
    )
    expected = peer == "127.0.0.1" and headers == [
        ("host", "review.test"),
        ("x-forwarded-host", "review.test"),
        ("x-forwarded-proto", "https"),
    ]
    assert (
        _request_matches_origin(
            request, "https://review.test", ("127.0.0.1",), require_forwarding=True
        )
        is expected
    )


@pytest.mark.parametrize(
    "fault",
    [
        "missing-selection",
        "missing-snapshot",
        "binding",
        "candidate",
        "extra",
        "outcome",
    ],
)
def test_description_response_rejects_mixed_selected_snapshot(tmp_path, fault):
    from copy import deepcopy

    from pydantic import ValidationError

    from mechanical_librarian.interfaces.web.app import _DescriptionAdviceResponse
    from tests.support.description_advice import _prepared

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    store.admit(candidate.candidate_id, binding, "human", "a" * 64, 11)
    advice = store.read(binding.review_case_id)
    assert _DescriptionAdviceResponse.model_validate(advice).selected_advice is not None
    changed = deepcopy(advice)
    if fault == "missing-selection":
        changed["selection"] = None
    elif fault == "missing-snapshot":
        changed["selected_advice"] = None
    elif fault == "binding":
        changed["selected_advice"]["binding"]["access_revision"] += 1
    elif fault == "candidate":
        changed["selected_advice"]["candidate"]["candidate_id"] = (
            "description_candidate_" + "f" * 64
        )
    elif fault == "extra":
        changed["selected_advice"]["extra"] = True
    else:
        changed.update(
            selection=None, selected_advice=None, application_outcome="verified"
        )
    with pytest.raises(ValidationError):
        _DescriptionAdviceResponse.model_validate(changed)
    repository.close()


@pytest.mark.parametrize(
    "fault",
    [
        "partial-attempt",
        "candidate-without-attempt",
        "current-without-attempt",
        "no-selection-without-attempt",
    ],
)
def test_description_response_without_attempt_carries_only_a_selection(tmp_path, fault):
    from copy import deepcopy

    from pydantic import ValidationError

    from mechanical_librarian.interfaces.web.app import _DescriptionAdviceResponse
    from tests.support.description_advice import _prepared

    repository, store, binding, candidate, _ = _prepared(tmp_path)
    store.admit(candidate.candidate_id, binding, "human", "a" * 64, 11)
    advice = store.read(binding.review_case_id)
    carried = deepcopy(advice)
    carried.update(
        state=None,
        engine=None,
        model=None,
        attempt_id=None,
        failure=None,
        candidate=None,
        current=False,
    )
    assert _DescriptionAdviceResponse.model_validate(carried).attempt_id is None
    changed = deepcopy(carried)
    if fault == "partial-attempt":
        changed["engine"] = advice["engine"]
    elif fault == "candidate-without-attempt":
        changed["candidate"] = advice["candidate"]
    elif fault == "current-without-attempt":
        changed["current"] = True
    else:
        changed.update(selection=None, selected_advice=None)
    with pytest.raises(ValidationError):
        _DescriptionAdviceResponse.model_validate(changed)
    repository.close()


def test_current_audiobook_qualification_inventory_crosses_closed_api_contract():
    from pydantic import ValidationError

    from mechanical_librarian.domain.audiobook_decision_qualification import (
        public_summary,
    )
    from mechanical_librarian.interfaces.web.app import _AudiobookQualification

    records = public_summary()
    for record in records:
        assert _AudiobookQualification.model_validate(record).model_dump() == record
    assert {record["destination"] for record in records} >= {"isbn", "explicit"}
    assert {record["option"] for record in records} >= {
        "adult_product",
        "prefer_isbn13",
        "replace_descriptive",
    }
    for field in ("destination", "field", "option", "operation"):
        with pytest.raises(ValidationError):
            _AudiobookQualification.model_validate({**records[0], field: "unknown"})

    for identity in (
        "bad1:preserve:audiobook_title_fill",
        "title_layout:preserve:bad1",
        "title_layout:bad-option:audiobook_title_fill",
    ):
        with pytest.raises(ValidationError):
            _AudiobookQualification.model_validate({**records[0], "identity": identity})


def test_preview_sample_refuses_genuine_predecessor_outcome_before_the_browser():
    # The browser's copy carries no storage version (#1847), so the stored
    # outcome set's parser is what refuses a predecessor, before any response.
    from mechanical_librarian.domain.shadow_outcome import (
        ShadowOutcomeError,
        ShadowOutcomeSet,
    )

    document = Path("tests/support/audiobook_predecessors/outcome.json").read_bytes()
    outcome = json.loads(document)
    assert outcome["schema_version"] == "shadow-outcome-set-v5"
    with pytest.raises(ShadowOutcomeError):
        ShadowOutcomeSet.from_json(document.decode("utf-8"))
    assert (
        Path("tests/support/audiobook_predecessors/outcome.json").read_bytes()
        == document
    )


@pytest.mark.parametrize("release", ["title", "pause", "global"])
def test_owner_title_recovery_route_requeues_actual_completed_work(
    tmp_path, web: ReviewWebContext[FakeReviewRepository], release: str
):
    from mechanical_librarian.application.live_updates import LiveUpdateChannel
    from mechanical_librarian.domain.automatic_decision import AutomaticSafetyState
    from tests.support.evidence_led_titles import complete_title_work, isbn_title_report

    repository = open_repository(tmp_path / "state.sqlite", cross_thread=True)
    case_id, _ = complete_title_work(
        repository,
        isbn_title_report(current="Example Title"),
        safety=AutomaticSafetyState(
            release == "pause",
            "retained_global" if release == "global" else None,
            (("title_layout", "automatic_admission_failed"),)
            if release == "title"
            else (),
        ),
    )
    web.client.close()
    web.client = TestClient(
        create_transport_test_app(
            repository,
            ReviewWebConfiguration(
                canonical_origin="https://review.test",
                owner_password_hash_file=str(web.hash_path),
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
            ),
            clock=lambda: web.now,
        ),
        base_url="https://review.test",
    )
    context = web
    try:
        route = "/api/v1/metadata-policy/automatic-safety/" + (
            "pause" if release == "pause" else "recover"
        )
        body = (
            {"paused": False}
            if release == "pause"
            else {"category": "title_layout" if release == "title" else None}
        )
        assert (
            context.client.post(route, headers=context.origin, json=body).status_code
            == 401
        )
        login = context.login()
        assert (
            context.client.post(route, headers=context.origin, json=body).status_code
            == 403
        )
        published: list[str] = []
        publish = LiveUpdateChannel.publish

        def observe(
            channel: LiveUpdateChannel, topic: str, subject: str | None = None
        ) -> int | None:
            published.append(topic)
            return publish(channel, topic, subject)

        with patch.object(LiveUpdateChannel, "publish", observe):
            response = context.client.post(
                route,
                headers={**context.origin, "x-csrf-token": login["csrf_token"]},
                json=body,
            )
        assert published == ["preparation"]
        assert response.status_code == 200
        assert response.json()["category_suspensions"] == {}
        action = repository.claim_review_pipeline_action(1001)
        assert action is not None and action.stage == "projection"
        repository.persist_shadow_outcome(case_id, 1002, staged_action=action)
        repository.advance_review_pipeline_action(action, None, 1003)
        assert repository.claim_review_pipeline_action(1004) is None
        assert len(repository.get_review_case_decisions(case_id)) == 1
    finally:
        repository.close()


def test_taste_profile_routes_are_owner_only_no_store_and_csrf_bound(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """Covers → Taste profile is a protected read and a CSRF-bound retry (#1372)."""
    retry = {"build_id": "taste_build_" + "0" * 32}
    signed_out = web.client.get("/api/v1/covers/taste")
    assert signed_out.status_code == 401
    assert signed_out.headers["cache-control"] == "no-store, private"
    signed_out_retry = web.client.post(
        "/api/v1/covers/taste/retry",
        json=retry,
        headers={**web.origin, "x-csrf-token": "any"},
    )
    assert signed_out_retry.status_code == 401
    session = web.login()
    missing_csrf = web.client.post(
        "/api/v1/covers/taste/retry", json=retry, headers=web.origin
    )
    assert missing_csrf.status_code == 422
    bad_csrf = web.client.post(
        "/api/v1/covers/taste/retry",
        json=retry,
        headers={**web.origin, "x-csrf-token": "bad"},
    )
    assert bad_csrf.status_code == 403
    assert bad_csrf.headers["cache-control"] == "no-store, private"
    # This app has no taste profile service wired, so both answer unavailable.
    unwired = web.client.get("/api/v1/covers/taste")
    assert unwired.status_code == 503
    assert unwired.json()["error"]["code"] == "unavailable"
    assert unwired.headers["cache-control"] == "no-store, private"
    unwired_retry = web.client.post(
        "/api/v1/covers/taste/retry",
        json=retry,
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert unwired_retry.status_code == 503
    malformed = web.client.post(
        "/api/v1/covers/taste/retry",
        json={"build_id": "not-a-build"},
        headers={**web.origin, "x-csrf-token": session["csrf_token"]},
    )
    assert malformed.status_code == 422
    # Try again for suggestions is bound the same way (#1372 PR 4b).
    suggestions = "/api/v1/covers/taste/suggestions/retry"
    assert (
        web.client.post(
            suggestions, json={"version": 1}, headers=web.origin
        ).status_code
        == 422
    )
    assert (
        web.client.post(
            suggestions,
            json={"version": 1},
            headers={**web.origin, "x-csrf-token": "bad"},
        ).status_code
        == 403
    )
    assert (
        web.client.post(
            suggestions,
            json={"version": 1},
            headers={"x-csrf-token": session["csrf_token"]},
        ).status_code
        == 403
    )
    for body, status in (({"version": 0}, 422), ({"version": 1}, 503)):
        assert (
            web.client.post(
                suggestions,
                json=body,
                headers={**web.origin, "x-csrf-token": session["csrf_token"]},
            ).status_code
            == status
        )


class _TasteEdits:
    """A taste service whose edits run the real domain edit over one profile
    held in memory, so each closed refusal is the application's own."""

    def __init__(self, rules: list[str]) -> None:
        self.profile = TasteProfile.from_output(
            {
                "sections": {
                    "drawn_to": rules,
                    "avoid": [],
                    "trade_offs": [],
                    "keep_or_switch": [],
                }
            }
        )
        self.saved: list[tuple[object, ...]] = []

    def read(self) -> dict[str, object]:
        document = {
            "source": "build",
            "built_at": 900,
            "input": {"included": 25},
            "rules": self.profile.rules_data(),
        }
        return {
            "eligible": 25,
            "since_upgrade": False,
            "build": None,
            "versions": [(1, 900, document)],
            "configured": True,
            "daily_limit": 8,
            "judge": {
                "configured": False,
                "daily_limit": 5000,
                "stopped": None,
                "retry_after": None,
                "failed": 0,
            },
            "confirmed": {"confirmed": 0, "suggested": 0},
            "automatic_available": False,
        }

    def edit(self, version, action, number, section, text) -> None:
        edited = apply_taste_edit(
            self.profile if version == 1 else None, (), action, number, section, text
        )
        self.saved.append((action, number, section, text, edited is not None))


_TASTE_RULES = "/api/v1/covers/taste/rules"
_MARKER = "MarkerRuleText"


def _taste_client(
    web: ReviewWebContext[FakeReviewRepository], service: _TasteEdits
) -> TestClient:
    return TestClient(
        create_transport_test_app(
            web.repository,
            ReviewWebConfiguration(
                tls_certificate_file="/synthetic/review.crt",
                tls_private_key_file="/synthetic/review.key",
                canonical_origin="https://review.test",
                owner_password_hash_file=str(web.hash_path),
            ),
            clock=lambda: web.now,
            cover_taste=service,
        ),
        base_url="https://review.test",
    )


class _RefusedTaste(_TasteEdits):
    """A taste service whose every read and retry meets a refused store."""

    def __init__(self, error: Exception) -> None:
        super().__init__(["Bold art."])
        self.error = error

    def read(self) -> dict[str, object]:
        raise self.error

    def preview(self, _protection: str) -> dict[str, object]:
        raise self.error

    def retry_judge(self, _version: int) -> None:
        raise self.error


@pytest.mark.parametrize(
    "error",
    [
        MetadataReportError("review snapshot is unavailable"),
        AdmissionClosedError("database admission is closed"),
    ],
    ids=["refused_read", "admission_closed"],
)
def test_a_refused_taste_read_or_retry_answers_unavailable(
    web: ReviewWebContext[FakeReviewRepository], error: Exception
) -> None:
    """A store refusal on the three taste routes is a handled 503, never an
    unhandled 500 (#2158)."""
    web.client.close()
    web.client = _taste_client(web, _RefusedTaste(error))
    web.cleanup.enter_context(web.client)
    session = web.login()
    responses = (
        web.client.get("/api/v1/covers/taste"),
        web.client.get("/api/v1/covers/taste/preview?protection=protected"),
        web.client.post(
            "/api/v1/covers/taste/suggestions/retry",
            json={"version": 1},
            headers={**web.origin, "x-csrf-token": str(session["csrf_token"])},
        ),
    )
    for response in responses:
        assert response.status_code == 503, response.text
        assert response.json()["error"] == {"code": "unavailable"}
        assert response.headers["cache-control"] == "no-store, private"


def test_the_taste_preview_is_an_owner_only_no_store_read(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """The preview reads what Automatic would switch by taste; it takes one
    of the two protections and nothing else (#1372 PR 5, K7)."""
    route = "/api/v1/covers/taste/preview?protection=protected"
    signed_out = web.client.get(route)
    assert signed_out.status_code == 401
    assert signed_out.headers["cache-control"] == "no-store, private"
    web.login()
    for query in ("", "?protection=everything", "?protection=Protected"):
        refused = web.client.get("/api/v1/covers/taste/preview" + query)
        assert refused.status_code == 422, query
    unwired = web.client.get(route)
    assert unwired.status_code == 503
    assert unwired.json()["error"]["code"] == "unavailable"
    document = {
        "schema_version": "review-taste-preview-v1",
        "version": 2,
        "checked": 7,
        "found": [
            {
                "review_case_id": "review_case_" + "a" * 64,
                "title": "Example Title",
                "authors": ["Example Author"],
                "media_kind": "epub",
                "current": None,
                "new": {
                    "height": 300,
                    "preview_sha256": "b" * 64,
                    "url": "/api/v1/review-cases/review_case_"
                    + "a" * 64
                    + "/cover-considerations/cover_consideration_"
                    + "c" * 64
                    + "/images/cover_ref_"
                    + "d" * 64,
                    "width": 200,
                },
                "reason": "wrong_shape",
                "rules": [
                    {"number": 1, "section": "drawn_to", "text": "Example rule."}
                ],
                "answer": "looks_right",
            }
        ],
        "state": "checking",
        "rerun": False,
    }
    asked: list[str] = []

    def preview(_self: object, protection: str) -> dict[str, object]:
        asked.append(protection)
        return document

    with patch.object(ReviewApplication, "taste_preview", preview):
        wired = web.client.get(route.replace("=protected", "=unprotected"))
    assert wired.status_code == 200, wired.text
    assert wired.headers["cache-control"] == "no-store, private"
    assert wired.json() == document
    assert asked == ["unprotected"]


def test_taste_rule_edits_are_owner_only_csrf_bound_and_answer_closed_codes(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """#1372 PR 2 S10: session, CSRF, Origin and build identity, then the
    application's closed codes; an error body never echoes the rule text."""
    service = _TasteEdits(["Bold art."])
    web.client.close()
    web.client = _taste_client(web, service)
    web.cleanup.enter_context(web.client)
    body = {"version": 1, "action": "edit", "number": 1, "text": f"{_MARKER} art."}
    signed_out = web.client.post(
        _TASTE_RULES, json=body, headers={**web.origin, "x-csrf-token": "any"}
    )
    assert signed_out.status_code == 401
    session = web.login()
    headers = {**web.origin, "x-csrf-token": str(session["csrf_token"])}
    assert (
        web.client.post(_TASTE_RULES, json=body, headers=web.origin).status_code == 422
    )
    bad_csrf = web.client.post(
        _TASTE_RULES, json=body, headers={**web.origin, "x-csrf-token": "bad"}
    )
    assert bad_csrf.status_code == 403
    no_origin = web.client.post(
        _TASTE_RULES, json=body, headers={"x-csrf-token": str(session["csrf_token"])}
    )
    assert no_origin.status_code == 403
    mismatch = web.client.post(
        _TASTE_RULES,
        json=body,
        headers={**headers, "x-ml-build-identity": "b" * 64},
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["error"]["code"] == "browser_build_mismatch"
    assert service.saved == []

    def refused(change: dict[str, object]) -> tuple[int, str]:
        response = web.client.post(
            _TASTE_RULES, json={**body, **change}, headers=headers
        )
        assert _MARKER not in response.text
        assert response.headers["cache-control"] == "no-store, private"
        return response.status_code, response.json()["error"]["code"]

    assert refused({"text": "   "}) == (422, "rule_empty")
    assert refused({"text": _MARKER * 30}) == (422, "rule_too_long")
    assert refused({"text": f"{_MARKER} https://example.invalid"}) == (422, "rule_text")
    assert refused({"version": 2}) == (409, "stale")
    assert refused({"number": 7}) == (409, "stale")
    assert refused({"text": "   ", "version": 2}) == (422, "rule_empty")
    # Shape is refused before the handler, with no text echoed.
    assert refused({"action": "rename"}) == (422, "invalid")
    assert refused({"version": True}) == (422, "invalid")
    assert refused({"section": "avoid"}) == (422, "invalid")
    assert refused({"text": _MARKER * 300}) == (422, "invalid")
    saved = web.client.post(_TASTE_RULES, json=body, headers=headers)
    assert saved.status_code == 200
    assert saved.json()["schema_version"] == REVIEW_TASTE_PROFILE_SCHEMA
    assert saved.headers["cache-control"] == "no-store, private"
    added = web.client.post(
        _TASTE_RULES,
        json={"version": 1, "action": "add", "section": "avoid", "text": "Busy type."},
        headers=headers,
    )
    removed = web.client.post(
        _TASTE_RULES,
        json={"version": 1, "action": "remove", "number": 1},
        headers=headers,
    )
    unchanged = web.client.post(
        _TASTE_RULES, json={**body, "text": "Bold art."}, headers=headers
    )
    assert (added.status_code, removed.status_code, unchanged.status_code) == (
        200,
        200,
        200,
    )
    assert service.saved == [
        ("edit", 1, None, f"{_MARKER} art.", True),
        ("add", None, "avoid", "Busy type.", True),
        ("remove", 1, None, None, True),
        ("edit", 1, None, "Bold art.", False),
    ]


@pytest.mark.parametrize(
    ("rules", "change", "code"),
    [
        ([f"Rule {index}." for index in range(40)], {}, "rule_limit"),
        (["a " * 39 + "a"] * 30, {"text": "word " * 9 + "word"}, "profile_full"),
    ],
    ids=["rule-limit", "profile-full"],
)
def test_taste_rule_limits_answer_422(
    web: ReviewWebContext[FakeReviewRepository], rules, change, code
) -> None:
    web.client.close()
    web.client = _taste_client(web, _TasteEdits(rules))
    web.cleanup.enter_context(web.client)
    session = web.login()
    response = web.client.post(
        _TASTE_RULES,
        json={
            "version": 1,
            "action": "add",
            "section": "avoid",
            "text": "Thin type.",
            **change,
        },
        headers={**web.origin, "x-csrf-token": str(session["csrf_token"])},
    )
    assert (response.status_code, response.json()["error"]["code"]) == (422, code)


def test_a_400_code_point_rule_fits_the_body_cap_in_any_json_encoding(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """Dry proof d: 400 astral code points as escaped surrogate pairs (about
    4.9 KB) are admitted at 8,192 bytes, refused at 4,096, and 8,193 is 413."""
    text = "".join(chr(0x20000 + index) for index in range(400))
    payload = json.dumps(
        {"version": 1, "action": "edit", "number": 1, "text": text}
    ).encode()
    assert 4_096 < len(payload) < 8_192
    service = _TasteEdits(["Bold art."])
    web.client.close()
    web.client = _taste_client(web, service)
    web.cleanup.enter_context(web.client)
    session = web.login()
    headers = {
        **web.origin,
        "x-csrf-token": str(session["csrf_token"]),
        "content-type": "application/json",
    }
    admitted = web.client.post(_TASTE_RULES, content=payload, headers=headers)
    assert admitted.status_code == 200, admitted.text
    assert service.saved == [("edit", 1, None, text, True)]
    padded = payload[:-1] + b" " * (8_193 - len(payload)) + b"}"
    assert len(padded) == 8_193
    too_large = web.client.post(_TASTE_RULES, content=padded, headers=headers)
    assert too_large.status_code == 413
    # The middleware reads the limits when the first request builds it.
    with (
        patch.dict(_BODY_PATH_LIMITS, {_TASTE_RULES: 4_096}),
        _taste_client(web, _TasteEdits(["Bold art."])) as narrow,
    ):
        login = narrow.post(
            "/api/v1/session/login",
            headers=web.origin,
            json={"password": "correct horse"},
        ).json()
        refused = narrow.post(
            _TASTE_RULES,
            content=payload,
            headers={
                **headers,
                "x-csrf-token": login["csrf_token"],
                "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
            },
        )
    assert refused.status_code == 413


def _decision_poster(web: Any, login: dict[str, Any], case_id: str, prefix: str):
    """Post owner decisions on the case's fields as the page shows them now."""
    keys = iter(f"{prefix}-{index:04d}" for index in range(10))

    def decide(
        destination: str,
        outcome: str,
        selected_value: object = None,
        shown: tuple[str | None] | None = None,
    ):
        """``shown`` stands in for the owner's answer a page read earlier."""
        field = next(
            field
            for field in web.client.get(f"/api/v1/review-cases/{case_id}").json()[
                "fields"
            ]
            if field["destination"] == destination
        )
        answer = field["human_decision"]
        return web.client.post(
            f"/api/v1/review-cases/{case_id}/decisions",
            headers={
                **web.origin,
                "X-CSRF-Token": login["csrf_token"],
                "Idempotency-Key": next(keys),
            },
            json={
                "destination": destination,
                "outcome": outcome,
                "proposal_id": field["proposal_id"],
                "selected_value": selected_value,
                "target_fingerprint": field["target_fingerprint"],
                "offered_alternatives_digest": field["offer_digest"],
                "expected_decision_id": shown[0]
                if shown is not None
                else answer and answer["decision_id"],
            },
        )

    return decide


def test_pin_and_unpin_through_the_decision_route(tmp_path: Path) -> None:
    """Pin and unpin are owner decisions on the guarded route, and each store
    refusal is a conflict (#1346, AC1, AC12-AC14)."""
    from tests.support.automatic_title import queued_write as _queued
    from tests.support.automatic_title import title_store as _store

    store, report, _ = _store(tmp_path)
    store.publish(report)
    context = review_web_context(lambda *_: cast(Any, store.repository))
    web = next(context)
    try:
        decide = _decision_poster(
            web, web.login(), store.case.review_case_id, "pin-request"
        )
        # Automatic's planned change to the title waits to be written.
        queued = _queued(store)
        assert queued is not None
        store.plan(queued)
        waiting = decide("title", "pin")
        assert (waiting.status_code, waiting.json()["error"]["code"]) == (
            409,
            "pin_change_waiting",
        )
        pinned = decide("subtitle", "pin")
        assert pinned.status_code == 200, pinned.text
        assert (pinned.json()["outcome"], pinned.json()["selected_value"]) == (
            "pin",
            None,
        )
        repeated = decide("subtitle", "pin")
        assert (repeated.status_code, repeated.json()["error"]["code"]) == (
            409,
            "already_pinned",
        )
        unpinned = decide("subtitle", "unpin")
        assert unpinned.status_code == 200, unpinned.text
        assert unpinned.json()["outcome"] == "unpin"
        again = decide("subtitle", "unpin")
        assert (again.status_code, again.json()["error"]["code"]) == (
            409,
            "not_pinned",
        )
        assert store.repository._connection.execute(
            "SELECT outcome FROM human_decisions ORDER BY ordinal"
        ).fetchall() == [("pin",), ("unpin",)]
    finally:
        next(context, None)
        store.close()


@pytest.mark.parametrize("chosen_first", (True, False), ids=["followed", "alone"])
@pytest.mark.parametrize("pinned_too", (False, True), ids=["chosen", "pinned"])
def test_a_pin_never_pins_a_choice_made_in_another_tab(
    tmp_path: Path, chosen_first: bool, pinned_too: bool
) -> None:
    """One tab's pin arrives after the other tab chose another value. The pin
    names the answer its page showed, so it is refused and the newer choice
    keeps the pin it has, or none (#3017)."""
    from tests.support.genre_reports import genre_report
    from tests.support.owner_values import OwnerStore

    store = OwnerStore(tmp_path, genre_report())
    context = review_web_context(lambda *_: cast(Any, store.repository))
    web = next(context)
    try:
        case_id = store.case.review_case_id
        decide = _decision_poster(web, web.login(), case_id, "two-tabs-request")

        def enter(title: str) -> str:
            entered = decide("title", "owner_entered", {"kind": "text", "value": title})
            assert entered.status_code == 200, entered.text
            return cast(str, entered.json()["decision_id"])

        shown = (enter("The Silent Orchard") if chosen_first else None,)
        newer = enter("The Glass Harbour")
        if pinned_too:
            assert decide("title", "pin").status_code == 200
        before = store.repository._connection.execute(
            "SELECT decision_id,outcome FROM human_decisions ORDER BY ordinal"
        ).fetchall()

        refused = decide("title", "pin", shown=shown)

        assert (refused.status_code, refused.json()["error"]["code"]) == (
            409,
            "answer_changed",
        )
        field = next(
            field
            for field in web.client.get(f"/api/v1/review-cases/{case_id}").json()[
                "fields"
            ]
            if field["destination"] == "title"
        )
        assert field["human_decision"]["decision_id"] == newer
        assert (field["pin"] is not None) is pinned_too
        assert (
            store.repository._connection.execute(
                "SELECT decision_id,outcome FROM human_decisions ORDER BY ordinal"
            ).fetchall()
            == before
        )
        if not pinned_too:
            # The newer choice withdrawn, a pin of it is refused too, and one
            # over no choice stands.
            assert decide("title", "withdraw").status_code == 200
            gone = decide("title", "pin", shown=(newer,))
            assert gone.json()["error"]["code"] == "answer_changed"
            assert decide("title", "pin").status_code == 200
    finally:
        next(context, None)
        store.close()


@pytest.mark.parametrize(
    "destination,selected",
    [
        ("genres", {"kind": "list", "value": ["Fantasy"]}),
        ("explicit", {"kind": "boolean", "value": True}),
    ],
    ids=["list", "boolean"],
)
def test_choose_then_pin_through_the_decision_route(
    tmp_path: Path, destination: str, selected: dict[str, Any]
) -> None:
    """The one press is two requests: the value command, then the pin, each
    accepted before the write lands; the answer then cannot be withdrawn
    while its field is pinned. The pinned value is read back with its own
    JSON type, in the acknowledgement and the case (#1346, KC9, K-D18)."""
    from tests.support.audiobook_reports import (
        synthetic_audiobook_bibliographic_report,
    )
    from tests.support.genre_reports import genre_report
    from tests.support.owner_values import OwnerStore

    store = OwnerStore(
        tmp_path,
        genre_report()
        if destination == "genres"
        else synthetic_audiobook_bibliographic_report(adult_product=True),
    )
    context = review_web_context(lambda *_: cast(Any, store.repository))
    web = next(context)
    try:
        case_id = store.case.review_case_id
        decide = _decision_poster(web, web.login(), case_id, "choose-pin-request")
        chosen = decide(destination, "accept", selected)
        assert chosen.status_code == 200, chosen.text
        pinned = decide(destination, "pin")
        assert pinned.status_code == 200, pinned.text
        read = web.client.get(f"/api/v1/review-cases/{case_id}")
        assert read.status_code == 200, read.text
        field = next(
            field
            for field in read.json()["fields"]
            if field["destination"] == destination
        )
        assert field["pin"] == {
            "state": "waiting",
            "value": {
                "destination": destination,
                "state": "value",
                "value": selected["value"],
                # Only a description carries a formatted copy (#1995).
                "formatted": None,
            },
        }
        assert type(field["pin"]["value"]["value"]) is type(selected["value"])
        assert field["pin_control"] == {"pin": "available", "unpin": True}
        assert field["human_decision"]["decision_id"] == chosen.json()["decision_id"]
        assert (field["owner_control"] or {"withdraw": None})["withdraw"] is None
        withdrawn = decide(destination, "withdraw")
        assert (withdrawn.status_code, withdrawn.json()["error"]["code"]) == (
            409,
            "pinned",
        )
        assert store.repository._connection.execute(
            "SELECT outcome FROM human_decisions ORDER BY ordinal"
        ).fetchall() == [("accept",), ("pin",)]
    finally:
        next(context, None)
        store.close()


def test_keeping_a_formatted_description_the_case_wrote_over_is_a_conflict(
    tmp_path: Path,
) -> None:
    """The description the case read was stored with formatting a restore
    from here would lose: Keep current is refused before anything is recorded
    or planned (#1424)."""
    from tests.support.genre_reports import genre_report
    from tests.support.owner_values import OwnerStore, rewritten

    # `rewritten` reads the text back as Audiobookshelf stored it with markup.
    store = OwnerStore(
        tmp_path, rewritten(genre_report(), description="Fish & chips, formatted.")
    )
    store.write(
        store.decide(
            "accept",
            {"kind": "text", "value": "A qualified description."},
            destination="description",
        )
    )
    context = review_web_context(lambda *_: cast(Any, store.repository))
    web = next(context)
    try:
        decide = _decision_poster(
            web, web.login(), store.case.review_case_id, "keep-formatted-request"
        )

        def counts() -> tuple[int, int]:
            return store.repository._connection.execute(
                "SELECT (SELECT count(*) FROM human_decisions),"
                "(SELECT count(*) FROM field_effects)"
            ).fetchone()

        before = counts()
        kept = decide("description", "keep_current")
        assert (kept.status_code, kept.json()["error"]["code"]) == (
            409,
            "restore_unavailable",
        )
        assert counts() == before
        assert store.repository.pending_field_effect_decision_documents(10) == ()
    finally:
        next(context, None)
        store.close()


def test_keep_and_empty_values_the_route_refuses_append_nothing(
    tmp_path: Path,
) -> None:
    """On the case that wrote an ISBN it read empty, Keep current would go
    back to empty, which an ISBN cannot be: a mapped refusal. An empty value
    carrying text is refused as a choice and as an entry. None appends a
    decision or plans a write (#1523)."""
    from tests.support.genre_reports import genre_report
    from tests.support.owner_values import OwnerStore

    store = OwnerStore(tmp_path, genre_report())
    store.write(
        store.decide(
            "accept", {"kind": "text", "value": "9780306406157"}, destination="isbn"
        )
    )
    context = review_web_context(lambda *_: cast(Any, store.repository))
    web = next(context)
    try:
        case_id = store.case.review_case_id
        decide = _decision_poster(web, web.login(), case_id, "keep-empty-request")

        def counts() -> tuple[int, int]:
            return store.repository._connection.execute(
                "SELECT (SELECT count(*) FROM human_decisions),"
                "(SELECT count(*) FROM field_effects)"
            ).fetchone()

        before = counts()
        kept = decide("isbn", "keep_current")
        assert (kept.status_code, kept.json()["error"]["code"]) == (
            422,
            "owner_value_required",
        )
        carried = {"kind": "empty", "value": "Fantasy"}
        chosen = decide("genres", "accept", carried)
        assert chosen.status_code == 422, chosen.text
        assert chosen.json()["error"]["code"] == "invalid_selection"
        entered = decide("genres", "owner_entered", carried)
        assert (entered.status_code, entered.json()["error"]["code"]) == (
            422,
            "owner_value_invalid",
        )
        assert counts() == before
        assert store.repository.pending_field_effect_decision_documents(10) == ()
    finally:
        next(context, None)
        store.close()


def test_a_description_card_carries_its_formatted_copy(tmp_path: Path) -> None:
    """Each proposed description and the stored one carry their formatted
    copy beside the visible text; every other field's are null (#1995)."""
    from tests.support.genre_reports import (
        OFFERED_DESCRIPTION_COPY as offered,
    )
    from tests.support.genre_reports import (
        STORED_DESCRIPTION_COPY as stored,
    )
    from tests.support.genre_reports import formatted_description_report
    from tests.support.owner_values import OwnerStore

    report = formatted_description_report()
    store = OwnerStore(tmp_path, report)
    context = review_web_context(lambda *_: cast(Any, store.repository))
    web = next(context)
    try:
        web.login()
        detail = web.client.get(f"/api/v1/review-cases/{store.case.review_case_id}")
        assert detail.status_code == 200, detail.text
        fields_by_destination = {
            field["destination"]: field for field in detail.json()["fields"]
        }
        description = fields_by_destination["description"]
        assert description["current"]["value"] == "Fish & chips. • Formatted."
        assert description["current"]["formatted"] == stored
        assert [value["value"] for value in description["proposed_values"]] == [
            "A qualified description."
        ]
        assert description["proposed_formatted"] == [offered]
        assert all(
            field["proposed_formatted"] == [None] * len(field["proposed_values"])
            and field["current"].get("formatted") is None
            for destination, field in fields_by_destination.items()
            if destination != "description"
        )
    finally:
        next(context, None)
        store.close()


def test_history_carries_each_description_values_copy(tmp_path: Path) -> None:
    """An accepted formatted description's History item carries the copy of
    each value beside it, through the response model (#2003)."""
    from tests.support.genre_reports import (
        OFFERED_DESCRIPTION_COPY,
        STORED_DESCRIPTION_COPY,
        formatted_description_report,
    )
    from tests.support.owner_values import OwnerStore

    store = OwnerStore(tmp_path, formatted_description_report())
    store.decide(
        "accept",
        {"kind": "text", "value": "A qualified description."},
        destination="description",
    )
    context = review_web_context(lambda *_: cast(Any, store.repository))
    web = next(context)
    try:
        web.login()
        response = web.client.get(
            f"/api/v1/review-cases/{store.case.review_case_id}/history"
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["schema_version"] == REVIEW_CASE_HISTORY_SCHEMA
        (item,) = (
            item for item in body["items"] if item["kind"] == "human_decision_recorded"
        )
        assert (item["previous_formatted"], item["selected_formatted"]) == (
            STORED_DESCRIPTION_COPY,
            OFFERED_DESCRIPTION_COPY,
        )
    finally:
        next(context, None)
        store.close()


def test_the_spending_routes_without_reviewer_access_are_spending_unavailable(
    web: ReviewWebContext[FakeReviewRepository],
) -> None:
    """With no reviewer access authority, the spending view and the limit's
    save answer 503 `spending_unavailable` (ADR-0120)."""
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
            reviewer_access=None,
        ),
        base_url="https://review.test",
    )
    login = web.login()
    headers = {**web.origin, "x-csrf-token": login["csrf_token"]}
    for response in (
        web.client.get("/api/v1/reviewer-spending"),
        web.client.put(
            "/api/v1/reviewer-spending/limit",
            headers=headers,
            json={"limit": 30, "expected_revision": 0},
        ),
        web.client.post(
            "/api/v1/reviewer-spending/ask",
            headers=headers,
            json={"expected_revision": 0},
        ),
    ):
        assert response.status_code == 503, response.text
        assert response.json()["error"]["code"] == "spending_unavailable"


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "/api/v1/reviewer-spending/ask", {"expected_revision": 0}),
        *(
            (
                "put",
                f"/api/v1/reviewer-access/{engine}",
                {
                    "expected_revision": 1,
                    "api_key": "synthetic-key",
                    "spending": "ask",
                    **({"model": "example/vision"} if engine == "openrouter" else {}),
                },
            )
            for engine in ("openrouter", "anthropic", "openai")
        ),
        (
            "put",
            "/api/v1/reviewer-access/selection",
            {"expected_revision": 1, "engine": None, "spending": "ask"},
        ),
    ],
)
def test_an_answer_that_lets_questions_be_asked_needs_the_session_and_its_token(
    web: ReviewWebContext[FakeReviewRepository],
    tmp_path: Path,
    method: str,
    path: str,
    body: dict[str, object],
) -> None:
    """The press and each reviewer save carrying `spending` need the owner
    session and its request token (ADR-0120 decision 21); refused, nothing
    is answered and nothing is released."""
    client, store, repository = _real_reviewer_access_client(web, tmp_path)
    try:
        store.set_spending_limit(30, 0, 100)
        assert (
            client.request(method, path, headers=web.origin, json=body).status_code
            == 401
        )
        web.login()
        # A save without the header at all is refused as invalid before it
        # is read, as every reviewer save is.
        for token, status in (
            ({}, 403 if "spending" in path else 422),
            ({"x-csrf-token": "bad"}, 403),
        ):
            refused = client.request(
                method, path, headers={**web.origin, **token}, json=body
            )
            assert refused.status_code == status, refused.text
        assert store._connection.execute(
            "SELECT answer,pressed FROM reviewer_spending_limit"
        ).fetchall() == [(None, 0)]
    finally:
        client.close()
        repository.close()


def test_the_monthly_limit_needs_the_session_and_its_token_and_echoes_no_amount(
    web: ReviewWebContext[FakeReviewRepository], tmp_path: Path
) -> None:
    """The spending view and the limit's save need the owner session, the
    save its token as well (ADR-0120 decision 21); a stale save is 409 and a
    bad amount 422, neither echoing what was sent."""
    client, _store, repository = _real_reviewer_access_client(web, tmp_path)
    try:
        body = {"limit": 30, "expected_revision": 0}
        assert client.get("/api/v1/reviewer-spending").status_code == 401
        unsigned = client.put(
            "/api/v1/reviewer-spending/limit", headers=web.origin, json=body
        )
        assert unsigned.status_code == 401
        login = web.login()
        for token in ({}, {"x-csrf-token": "bad"}):
            refused = client.put(
                "/api/v1/reviewer-spending/limit",
                headers={**web.origin, **token},
                json=body,
            )
            assert refused.status_code == 403, refused.text
        view = client.get("/api/v1/reviewer-spending")
        assert view.status_code == 200
        assert (view.json()["limit"], view.json()["revision"]) == (None, 0)
        headers = {**web.origin, "x-csrf-token": login["csrf_token"]}
        saved = client.put(
            "/api/v1/reviewer-spending/limit", headers=headers, json=body
        )
        assert saved.status_code == 200, saved.text
        assert (saved.json()["limit"], saved.json()["revision"]) == (30, 1)
        stale = client.put(
            "/api/v1/reviewer-spending/limit",
            headers=headers,
            json={"limit": 4321, "expected_revision": 0},
        )
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "spending_stale"
        assert b"4321" not in stale.content
        for limit in (0, 10_001, "4321", 43.5):
            invalid = client.put(
                "/api/v1/reviewer-spending/limit",
                headers=headers,
                json={"limit": limit, "expected_revision": 1},
            )
            assert invalid.status_code == 422, invalid.text
            assert invalid.json()["error"]["code"] == "spending_invalid"
            assert str(limit).encode() not in invalid.content
        removed = client.put(
            "/api/v1/reviewer-spending/limit",
            headers=headers,
            json={"limit": None, "expected_revision": 1},
        )
        assert removed.json()["limit"] is None
    finally:
        client.close()
        repository.close()
