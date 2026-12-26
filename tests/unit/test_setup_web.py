from __future__ import annotations

import json
import re
from pathlib import Path
from threading import Event, Thread, current_thread
from types import SimpleNamespace
from typing import Any, Callable, Literal, TypeVar, cast
from unittest.mock import Mock

import pytest
from argon2 import PasswordHasher
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import mechanical_librarian
from mechanical_librarian.adapters.library_services.audiobookshelf_setup import (
    AudiobookshelfSetupProbeError,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.reviewers.openrouter import OpenRouterAccountStatus
from mechanical_librarian.application.configuration import (
    AUDIOBOOK_DISPATCH_ADAPTERS,
    EBOOK_DISPATCH_ADAPTERS,
)
from mechanical_librarian.application.review_web import OwnerSessionService
from mechanical_librarian.application.reviewer_access import (
    REVIEWER_LAB_ACCESS_VIEW_SCHEMA,
    ReviewerAccessApplicationError,
    ReviewerAccessOperations,
    ReviewerAccessRepositoryError,
)
from mechanical_librarian.application.setup_connection import SetupConnectionError
from mechanical_librarian.application.setup_journey import (
    SetupJourneyOperation,
    SetupLibraryDiscovery,
)
from mechanical_librarian.domain.owner_settings import PROVIDER_LABELS
from mechanical_librarian.domain.setup_state import (
    SETUP_STATE_SCHEMA,
    SetupClaimTokenError,
    SetupLibraryCandidate,
    SetupStateDocument,
    claim_token_digest,
    claim_token_matches,
)
from mechanical_librarian.interfaces.web import setup as setup_web
from mechanical_librarian.interfaces.web.app import (
    BodyLimitMiddleware,
    owner_password_binding,
    owner_password_verifier,
    reviewer_failure_response,
)
from mechanical_librarian.interfaces.web.review_frontend import (
    THEME_JS,
    inter_font_faces,
)
from mechanical_librarian.interfaces.web.setup import create_setup_app
from mechanical_librarian.interfaces.web.setup_frontend import (
    SETUP_CSS,
    SETUP_HANDOFF_CSS,
    SETUP_ORIGIN_REFUSAL_HTML,
)
from mechanical_librarian.interfaces.web.setup_frontend import (
    SETUP_JS as SHIPPED_SETUP_JS,
)
from tests.unit.review_app_fixture import font_asset_loader

# The shipped script sets one statement per indented line. The substring pins
# below read it with that layout removed, so a pin can span statements.
SETUP_JS = re.sub(r"\n *", "", SHIPPED_SETUP_JS)


@pytest.mark.parametrize(
    ("error", "expected"),
    (
        (
            ReviewerAccessApplicationError("access_changed"),
            (409, "reviewer_access_stale"),
        ),
        (ReviewerAccessApplicationError("unreachable"), (503, "unreachable")),
        (ReviewerAccessApplicationError("timed_out"), (503, "timed_out")),
        *(
            (ReviewerAccessApplicationError(code), (422, code))
            for code in (
                "response_too_large",
                "data_policy_refused",
                "image_limit_exceeded",
                "spend_limit_reached",
                "request_refused",
                "quota_exhausted",
            )
        ),
        (
            ReviewerAccessRepositoryError("reviewer access is unavailable"),
            (503, "reviewer_access_unavailable"),
        ),
        (ValueError("invalid"), (422, "reviewer_access_invalid")),
        (
            ReviewerAccessApplicationError("reviewer_access_invalid"),
            (422, "reviewer_access_invalid"),
        ),
    ),
)
def test_reviewer_failure_translation_is_shared_and_closed(
    error: Exception, expected: tuple[int, str]
) -> None:
    assert reviewer_failure_response(error) == expected


def test_setup_reviewer_read_translates_repository_unavailability() -> None:
    reviewer = Mock(spec=ReviewerAccessOperations)
    reviewer.read.side_effect = ReviewerAccessRepositoryError(
        "reviewer access is unavailable"
    )
    client, _state, _connection = _client(reviewer)
    session = _claim(client)
    response = client.get(
        "/api/setup/reviewer-access",
        headers={"cookie": _session_cookie(session)},
    )
    assert response.status_code == 503
    assert response.json() == {"detail": {"error": "reviewer_access_unavailable"}}


@pytest.mark.parametrize("boundary", ("snapshot", "replace"))
def test_setup_generation_serializes_reviewer_local_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, boundary: str
) -> None:
    repository = open_repository(tmp_path / "review.sqlite", cross_thread=True)
    store = repository.reviewer_access_store()
    reviewer = ReviewerAccessOperations(store, openrouter_factory=Mock())
    _client(reviewer)
    entered = Event()
    release = Event()
    second_started = Event()
    second_done = Event()
    calls: list[str] = []
    errors: list[BaseException] = []
    original = getattr(store, boundary)

    def held(*args: object, **kwargs: object) -> object:
        calls.append(boundary)
        entered.set()
        assert release.wait(timeout=5)
        return original(*args, **kwargs)

    monkeypatch.setattr(store, boundary, held)

    def first_call() -> None:
        try:
            if boundary == "replace":
                reviewer.select_none(expected_revision=1)
            else:
                reviewer.read()
        except BaseException as error:
            errors.append(error)

    def second_call() -> None:
        second_started.set()
        try:
            reviewer.read()
        except BaseException as error:
            errors.append(error)
        finally:
            second_done.set()

    first = Thread(target=first_call)
    second = Thread(target=second_call)
    try:
        first.start()
        assert entered.wait(timeout=5)
        second.start()
        assert second_started.wait(timeout=5)
        assert not second_done.wait(timeout=0.05)
        assert calls == [boundary]
        release.set()
        first.join(timeout=5)
        second.join(timeout=5)
        assert not first.is_alive() and not second.is_alive()
        assert errors == []
        assert store.snapshot()[0].revision == (2 if boundary == "replace" else 1)
    finally:
        release.set()
        first.join(timeout=5)
        if second.ident is not None:
            second.join(timeout=5)
        repository.close()


class _SetupLab:
    """A lab adapter that records each key check; it runs nothing."""

    def __init__(self, calls: list[tuple[str, str]], engine: str, model: str) -> None:
        self._calls = calls
        self._engine = engine
        self._model = model

    def check(self) -> None:
        self._calls.append((self._engine, self._model))

    def close(self) -> None:
        return None


def test_setup_key_box_recognises_the_service_then_reads_both_views(
    tmp_path: Path,
) -> None:
    """Setup's one key: an unrecognised key is refused before any adapter
    is built, a recognised one is checked once and points all four tasks at
    its preset, and setup reads the labs view beside the OpenRouter one."""
    repository = open_repository(tmp_path / "review.sqlite", cross_thread=True)
    store = repository.reviewer_access_store()
    built: list[str] = []
    calls: list[tuple[str, str]] = []

    def lab(engine: str, key: str, model: str) -> Any:
        built.append(key)
        return _SetupLab(calls, engine, model)

    def openrouter(_key: str, _model: str) -> Any:
        raise AssertionError("an Anthropic key never reaches OpenRouter")

    reviewer = ReviewerAccessOperations(
        store, openrouter_factory=openrouter, lab_factory=cast(Any, lab)
    )
    client, _state, _connection = _client(reviewer)
    login = _claim(client)
    headers = {
        "cookie": _session_cookie(login),
        "origin": "https://setup.invalid",
        "x-csrf-token": login.json()["csrf_token"],
    }
    try:
        labs = client.get(
            "/api/setup/reviewer-access/labs", headers={"cookie": headers["cookie"]}
        )
        assert labs.status_code == 200
        assert labs.json()["schema_version"] == REVIEWER_LAB_ACCESS_VIEW_SCHEMA
        assert labs.json()["recommendations"] == {
            "cover_observation": "gpt_luna",
            "description_rewrite": "gpt_luna",
            "cover_taste_build": "claude_sonnet",
            "cover_taste_judge": "gpt_luna",
        }
        refused = client.post(
            "/api/setup/reviewer/key",
            json={"expected_revision": 1, "api_key": "pk-synthetic"},
            headers=headers,
        )
        assert refused.status_code == 422
        assert refused.json() == {"detail": {"error": "key_unrecognised"}}
        # The body names no engine; one that does is refused as a body.
        named = client.post(
            "/api/setup/reviewer/key",
            json={
                "expected_revision": 1,
                "api_key": "sk-ant-synthetic",
                "engine": "openai",
            },
            headers=headers,
        )
        assert named.status_code == 422
        assert built == [] and store.snapshot()[0].revision == 1
        saved = client.post(
            "/api/setup/reviewer/key",
            json={"expected_revision": 1, "api_key": "sk-ant-synthetic"},
            headers=headers,
        )
        assert saved.status_code == 200
        assert "sk-ant-synthetic" not in saved.text
        assert calls == [("anthropic", "claude-sonnet-5-5")]
        assert saved.json()["mappings"] == dict.fromkeys(
            (
                "cover_observation",
                "description_rewrite",
                "cover_taste_build",
                "cover_taste_judge",
            ),
            {"engine": "anthropic", "family": "claude_sonnet"},
        )
        assert reviewer.setup_reviewer_state() == (2, True)
        stale = client.post(
            "/api/setup/reviewer/key",
            json={"expected_revision": 1, "api_key": "sk-ant-synthetic"},
            headers=headers,
        )
        assert stale.status_code == 409
        assert stale.json() == {"detail": {"error": "reviewer_access_stale"}}
        assert store.snapshot()[0].revision == 2
    finally:
        repository.close()


def test_setup_external_reviewer_observation_allows_commit_and_refuses_stale_view(
    tmp_path: Path,
) -> None:
    repository = open_repository(tmp_path / "review.sqlite", cross_thread=True)
    store = repository.reviewer_access_store()
    entered = Event()
    release = Event()
    errors: list[BaseException] = []

    class _HeldOpenRouter:
        """An OpenRouter client whose probe holds while a check is running."""

        def __init__(self, _key: str, model: str) -> None:
            self._model = model

        def probe(self) -> OpenRouterAccountStatus:
            if current_thread().name == "held-reviewer-observation":
                assert not repository._connection.in_transaction
                entered.set()
                assert release.wait(timeout=5)
            return OpenRouterAccountStatus(
                tier="paid",
                model=self._model,
                input_modalities=("text", "image"),
                output_modalities=("text",),
                structured_outputs=True,
                observed_at=1,
            )

        def close(self) -> None:
            return None

    reviewer = ReviewerAccessOperations(
        store,
        openrouter_factory=lambda key, model: cast(Any, _HeldOpenRouter(key, model)),
    )
    _client(reviewer)
    configured = reviewer.configure_openrouter(
        expected_revision=1, api_key="synthetic-key", model="example/vision"
    )
    assert configured.revision == 2

    def refresh() -> None:
        try:
            reviewer.refresh_openrouter()
        except BaseException as error:
            errors.append(error)

    worker = Thread(target=refresh, name="held-reviewer-observation")
    try:
        worker.start()
        assert entered.wait(timeout=5)
        assert reviewer.select_none(expected_revision=2).revision == 3
        with pytest.raises(ReviewerAccessRepositoryError, match="stale"):
            reviewer.select_none(expected_revision=2)
        assert store.snapshot()[0].revision == 3
        release.set()
        worker.join(timeout=5)
        assert not worker.is_alive()
        assert len(errors) == 1
        assert isinstance(errors[0], ReviewerAccessApplicationError)
        assert str(errors[0]) == "access_changed"
    finally:
        release.set()
        worker.join(timeout=5)
        repository.close()


class _Sessions:
    def __init__(self) -> None:
        # One entry per recorded attempt, naming its client digest.
        self.failures: list[str] = []
        self.fail_create = False
        self.records: dict[str, tuple[str, int]] = {}

    def begin_login(
        self, _now: int, client: str, _window: int, maximum: int, ceiling: int
    ) -> bool:
        if len(self.failures) >= ceiling or self.failures.count(client) >= maximum:
            return False
        self.failures.append(client)
        return True

    def create_review_session(
        self, token: str, csrf: str, _now: int, expires: int, client: str
    ) -> None:
        if self.fail_create:
            raise RuntimeError("synthetic session persistence failure")
        self.records[token] = (csrf, expires)
        self.failures = [value for value in self.failures if value != client]

    def authenticate_review_session(self, token: str, now: int) -> tuple[str, str, int]:
        csrf, expires = self.records[token]
        if now >= expires:
            raise KeyError(token)
        return "owner", csrf, expires

    def rotate_review_session_csrf(self, token: str, csrf: str, now: int) -> str:
        record = self.records.get(token)
        if record is None:
            return "inactive"
        _old_csrf, expires = record
        if now >= expires:
            return "inactive"
        self.records[token] = (csrf, expires)
        return "rotated"

    def revoke_review_session(self, token: str, csrf: str, now: int) -> str:
        record = self.records.get(token)
        if record is None or record[1] <= now:
            return "unauthorized"
        if record[0] != csrf:
            return "csrf"
        del self.records[token]
        return "revoked"

    def end_review_sessions_except(self, token: str) -> int:
        ended = len(self.records) - (token in self.records)
        self.records = {
            key: value for key, value in self.records.items() if key == token
        }
        self.failures = []
        return ended

    def end_other_review_sessions(
        self, token: str, csrf: str, now: int
    ) -> tuple[str, int]:
        record = self.records.get(token)
        if record is None or record[1] <= now:
            return "unauthorized", 0
        if record[0] != csrf:
            return "csrf", 0
        ended = len(self.records) - 1
        self.records = {token: record}
        return "ended", ended


_CLAIM_TOKEN = "deployment-held-claim-token-0123456789abcdef"


class _State:
    def __init__(self, sessions: _Sessions | None = None) -> None:
        self.sessions = sessions
        self.document = SetupStateDocument(
            schema_version=SETUP_STATE_SCHEMA,
            revision=1,
            bootstrap_verifier_digest="0" * 64,
            claim_token_digest=claim_token_digest(_CLAIM_TOKEN),
        )
        self.promoted = False
        self.owner_verifier: str | None = None
        self.claim_attempts = 0

    def claim_owner(
        self,
        *,
        expected_revision: int,
        owner_verifier: str,
        claim_token: str,
    ) -> SetupStateDocument:
        self.claim_attempts += 1
        assert owner_verifier.startswith("$argon2id$")
        if not claim_token_matches(claim_token, self.document.claim_token_digest):
            raise SetupClaimTokenError("setup claim token is unavailable")
        self.owner_verifier = owner_verifier
        assert expected_revision == self.document.revision
        self.document = SetupStateDocument.model_validate(
            {
                **self.document.model_dump(),
                "revision": expected_revision + 1,
                "completed_steps": ["claim"],
                "claimed": True,
                "claim_token_digest": None,
            }
        )
        return self.document

    def read(self, _bootstrap: str) -> SetupStateDocument:
        return self.document

    def use_owner_verifier(self, consumer: Callable[[str], _T]) -> _T:
        assert self.owner_verifier is not None
        return consumer(self.owner_verifier)

    def write(
        self,
        document: SetupStateDocument,
        _expected_revision: int,
        _bootstrap_verifier: str,
        _secret_values: dict[str, str | None] | None = None,
    ) -> SetupStateDocument:
        self.document = document
        return document

    def promote(
        self,
        _bootstrap_verifier: str,
        _owner_verifier: str,
        _expected_revision: int | None = None,
    ) -> None:
        self.promoted = True

    def transition_reviewer(
        self,
        document: SetupStateDocument,
        _expected_revision: int,
        _reviewer_revision: int,
        _outcome: Literal["skipped", "configured"],
    ) -> SetupStateDocument:
        self.document = document
        return document


class _FailingState(_State):
    def read(self, _bootstrap: str) -> SetupStateDocument:
        raise RuntimeError("private failure detail")


class _Connection:
    def __init__(self, state: _State) -> None:
        self.state = state
        self.requests: list[tuple[int, str, str, str]] = []
        self.failure: str | None = None

    def connect(
        self, expected_revision: int, name: str, endpoint: str, key: str
    ) -> SetupStateDocument:
        self.requests.append((expected_revision, name, endpoint, key))
        if self.failure is not None:
            raise SetupConnectionError(self.failure)
        current = self.state.document
        self.state.document = SetupStateDocument.model_validate(
            {
                **current.model_dump(),
                "revision": current.revision + 1,
                "completed_steps": ["claim", "connect"],
                "connection": {"name": name, "endpoint": endpoint},
            }
        )
        return self.state.document


_T = TypeVar("_T")


def _client(
    reviewer_access: ReviewerAccessOperations | None = None,
    *,
    mode: str = "direct",
    retire_claim_token: Callable[[], None] = lambda: None,
    discover: SetupLibraryDiscovery | None = None,
) -> tuple[TestClient, _State, _Connection]:
    origin = "http://setup.invalid" if mode == "http" else "https://setup.invalid"
    verifier = PasswordHasher().hash("correct horse battery staple")
    session_store = _Sessions()
    state = _State(session_store)
    sessions = OwnerSessionService(
        session_store,
        # Mirror the composition root: verify against the claimed verifier,
        # which is what serves the first login right after the claim (#912).
        lambda password: state.use_owner_verifier(
            lambda encoded: owner_password_verifier(encoded)(password)
        ),
        lambda token: state.use_owner_verifier(
            lambda encoded: owner_password_binding(encoded)[1](token)
        ),
        lambda: 1_000,
        3,
        lambda _n: "x" * 32,
        client_digest=lambda identity: state.use_owner_verifier(
            lambda encoded: owner_password_binding(encoded)[2](identity)
        ),
    )
    connection = _Connection(state)
    journey = SetupJourneyOperation(
        state,
        verifier,
        discover
        or (
            lambda _document: (
                SetupLibraryCandidate(
                    library_id="books", name="Books", media_kind="book"
                ),
                SetupLibraryCandidate(
                    library_id="podcasts", name="Podcasts", media_kind="unsupported"
                ),
            )
        ),
        {"/library": ("books",)},
    )
    return (
        TestClient(
            create_setup_app(
                sessions,
                state,
                verifier,
                connection,
                origin,
                journey,
                reviewer_access,
                trusted_proxy_ips=("127.0.0.1",) if mode == "proxy" else (),
                require_forwarding=mode == "proxy",
                retire_claim_token=retire_claim_token,
            ),
            base_url="http://setup.invalid" if mode == "proxy" else origin,
            client=("127.0.0.1", 12345),
            headers={"x-forwarded-host": "setup.invalid", "x-forwarded-proto": "https"}
            if mode == "proxy"
            else {},
        ),
        state,
        connection,
    )


def _claim(
    client: TestClient,
    password: str = "correct horse battery staple",
    claim_token: str | None = _CLAIM_TOKEN,
    nonce: Any = None,
) -> Any:
    nonce = client.get("/api/setup/claim") if nonce is None else nonce
    nonce_cookie = nonce.headers["set-cookie"].split(";", 1)[0]
    return client.post(
        "/api/setup/session",
        json={
            "password": password,
            "confirmation": password,
            "expected_revision": nonce.json()["revision"],
            **({} if claim_token is None else {"claim_token": claim_token}),
        },
        headers={
            "cookie": nonce_cookie,
            "origin": "https://setup.invalid",
            "x-setup-nonce": nonce.json()["nonce"],
        },
    )


def _session_cookie(response: Any) -> str:
    return next(
        value.strip().split(";", 1)[0]
        for value in response.headers["set-cookie"].split(",")
        if value.strip().startswith("ml_session=")
    )


def test_setup_surface_exposes_only_health_shell_session_and_redacted_state() -> None:
    client, _state, _connection = _client()

    assert client.get("/health/ready").text == "ready\n"
    assert client.get("/api/library").status_code == 404
    assert client.get("/openapi.json").status_code == 404
    assert client.get("/docs").status_code == 404
    shell = client.get("/")
    assert shell.status_code == 200
    assert 'id="setup-ledger"' in shell.text
    # A first-time owner reads the steps, not deployment prerequisites (#1516).
    assert "prerequisites" not in shell.text
    # The saved theme is applied by a blocking same-origin script before the
    # stylesheet, so the first frame is already in that theme.
    head = shell.text.split("</head>", 1)[0]
    assert '<script src="/assets/theme.js"></script>' in head
    assert head.index("/assets/theme.js") < head.index("/assets/setup.css")
    assert "Before you start" not in shell.text
    assert "<li>" not in shell.text
    assert "https://openlibrary.org/account/create" not in shell.text
    assert '<script type="module" src="/assets/setup.js"></script>' in shell.text
    assert 'rel="preload" href="/assets/setup-handoff.css" as="style"' in shell.text
    assert 'id="setup-handoff-motion"' in shell.text
    assert 'href="/assets/setup-handoff.css" disabled' in shell.text
    assert "content-security-policy" in shell.headers
    assert shell.headers["cache-control"] == "private, no-store"
    css = client.get("/assets/setup.css")
    handoff_css = client.get("/assets/setup-handoff.css")
    script = client.get("/assets/setup.js")
    assert css.status_code == 200
    # The stacking breakpoint is stated in rem, so browser text zoom moves it
    # and the step card never collapses beside a fixed-width aside.
    assert "@media(max-width:47.5rem)" in css.text
    assert "max-width:760px" not in css.text
    assert "prefers-reduced-motion" in css.text
    assert handoff_css.status_code == 200
    assert handoff_css.headers["content-type"].startswith("text/css")
    assert handoff_css.text == "@view-transition{navigation:auto}"
    assert script.status_code == 200
    assert script.text == SHIPPED_SETUP_JS
    # Open Library asks only for a contact email, so it links to no account.
    assert "openlibrary.org" not in SETUP_JS
    assert "https://hardcover.app/account/api" in SETUP_JS
    assert "localStorage" not in SETUP_JS
    assert "sessionStorage" not in SETUP_JS
    assert "csrf=state.csrf_token" in SETUP_JS
    assert "location.assign('/library')" not in SETUP_JS
    # Start lands in Library with the existing session; no progress page polls.
    assert "location.replace(" in SETUP_JS
    assert "setInterval" not in SETUP_JS
    assert "encodeURIComponent(visible.run_id)" not in SETUP_JS
    assert ".field[hidden]{display:none}" in css.text
    assert "input[aria-invalid=true]" in css.text
    assert "MutationObserver" not in SETUP_JS
    assert "Writes stay off until you turn them on in Activity." in SETUP_JS
    assert client.get("/api/setup/state").status_code == 401

    login = _claim(client)

    assert login.status_code == 200
    assert "HttpOnly" in login.headers["set-cookie"]
    assert "Secure" in login.headers["set-cookie"]
    assert "SameSite=lax" in login.headers["set-cookie"]
    assert "Path=/" in login.headers["set-cookie"]
    assert "Max-Age=2592000" in login.headers["set-cookie"]
    state = client.get(
        "/api/setup/state",
        headers={"cookie": _session_cookie(login)},
    )
    assert state.json() == {
        "csrf_token": "x" * 32,
        "completed_steps": ["claim"],
        "next_step": "connect",
        "revision": 2,
        "connection": None,
        "providers": [],
        "libraries": [],
        "mounts": [],
    }
    assert "bootstrap_verifier" not in state.text


def test_setup_app_does_not_change_the_owner_password() -> None:
    client, state, _connection = _client()
    login = _claim(client)
    verifier = state.owner_verifier

    refused = client.post(
        "/api/v1/session/password",
        json={
            "current_password": "correct horse battery staple",
            "new_password": "a replacement passphrase",
            "confirmation": "a replacement passphrase",
        },
        headers={
            "cookie": _session_cookie(login),
            "origin": "https://setup.invalid",
            "x-csrf-token": "x" * 32,
        },
    )

    assert refused.status_code == 404
    assert state.owner_verifier == verifier
    assert not any(
        isinstance(route, APIRoute) and route.path == "/api/v1/session/password"
        for route in cast(Any, client.app).routes
    )


def test_setup_app_does_not_sign_out_other_browsers() -> None:
    client, state, _connection = _client()
    login = _claim(client)
    sessions = state.sessions
    assert sessions is not None
    before = dict(sessions.records)

    refused = client.post(
        "/api/v1/session/logout-others",
        headers={
            "cookie": _session_cookie(login),
            "origin": "https://setup.invalid",
            "x-csrf-token": "x" * 32,
        },
    )

    assert refused.status_code == 404
    assert sessions.records == before
    assert not any(
        isinstance(route, APIRoute) and route.path == "/api/v1/session/logout-others"
        for route in cast(Any, client.app).routes
    )


def test_setup_app_has_no_restore_point() -> None:
    client, _state, _connection = _client()
    login = _claim(client)

    refused = client.request(
        "DELETE",
        "/api/v1/restore-point",
        headers={
            "cookie": _session_cookie(login),
            "origin": "https://setup.invalid",
            "x-csrf-token": "x" * 32,
        },
        json={"expected_revision": "0" * 64},
    )

    assert refused.status_code == 404
    assert not any(
        isinstance(route, APIRoute) and route.path == "/api/v1/restore-point"
        for route in cast(Any, client.app).routes
    )


def test_wrong_setup_password_is_rate_limited() -> None:
    client, _state, _connection = _client()
    _claim(client)
    for _ in range(5):
        assert (
            client.post(
                "/api/setup/session",
                json={"password": "wrong"},
                headers={"origin": "https://setup.invalid"},
            ).status_code
            == 401
        )
    assert (
        client.post(
            "/api/setup/session",
            json={"password": "wrong"},
            headers={"origin": "https://setup.invalid"},
        ).status_code
        == 429
    )


def test_session_failure_after_owner_claim_is_retryable_unavailability() -> None:
    client, state, _connection = _client()
    assert state.sessions is not None
    state.sessions.fail_create = True

    failed = _claim(client)

    assert failed.status_code == 503
    assert failed.json() == {"detail": {"error": "persistence"}}
    assert state.document.claimed
    assert state.document.revision == 2
    assert state.sessions.records == {}

    state.sessions.fail_create = False
    retried = client.post(
        "/api/setup/session",
        json={"password": "correct horse battery staple"},
        headers={"origin": "https://setup.invalid"},
    )

    assert retried.status_code == 200
    assert "ml_session=" in retried.headers["set-cookie"]


@pytest.mark.parametrize(
    "path",
    (
        "/api/setup/session",
        "/api/setup/connect",
        "/api/setup/providers",
        "/api/setup/libraries",
        "/api/setup/mounts",
        "/api/setup/change",
        "/api/setup/kick-off",
        "/api/setup/reviewer/key",
    ),
)
def test_setup_json_bodies_are_bounded_before_parsing_or_authentication(
    path: str,
) -> None:
    client, _state, _connection = _client()

    response = client.post(
        path,
        content=b'{"private":"' + b"x" * 262_145 + b'"}',
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "body_too_large"


def test_every_unsafe_setup_route_is_bounded_before_parsing_or_authentication() -> None:
    """A setup route needs no entry in the table to be bounded (default 2,048)."""
    client, _state, _connection = _client(reviewer_access=Mock())
    limits = BodyLimitMiddleware(
        cast(Any, None), path_limits=setup_web._SETUP_BODY_LIMITS
    )
    unsafe = sorted(
        (method, route.path)
        for route in client.app.routes
        if isinstance(route, APIRoute)
        for method in (route.methods or set()) - {"GET", "HEAD", "OPTIONS"}
    )
    assert ("POST", "/api/setup/reviewer/selection") in unsafe
    assert ("POST", "/api/setup/reviewer/key") in unsafe
    assert limits.limit_for("/api/setup/reviewer/key") == 4_096
    assert not any("codex" in path for _method, path in unsafe)
    # Setup's one key box replaced its OpenRouter-only route.
    assert not any(path.endswith("/openrouter") for _method, path in unsafe)
    for method, path in unsafe:
        response = client.request(
            method,
            path,
            content=b"x" * (limits.limit_for(path) + 1),
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 413, (method, path)
        assert response.json()["error"]["code"] == "body_too_large"


def test_setup_refuses_a_codex_selection_before_any_write() -> None:
    """Setup offers no Codex: the selection accepts only no reviewer, so a
    Codex choice is refused before reviewer access is touched (#2056 A1)."""
    reviewer_access = Mock(spec=ReviewerAccessOperations)
    client, _state, _connection = _client(reviewer_access)
    login = _claim(client)
    headers = {
        "cookie": _session_cookie(login),
        "origin": "https://setup.invalid",
        "x-csrf-token": login.json()["csrf_token"],
    }
    for task in ("cover_observation", "description_rewrite"):
        response = client.post(
            "/api/setup/reviewer/selection",
            json={"expected_revision": 1, "task": task, "engine": "codex"},
            headers=headers,
        )
        assert response.status_code == 422
    for path in (
        "/api/setup/reviewer/codex/start",
        "/api/setup/reviewer/codex/recheck",
        "/api/setup/reviewer/codex/cancel",
    ):
        assert client.post(path, json={}, headers=headers).status_code == 404
    # Only the setup app's own serialization was attached; nothing was read,
    # selected or written.
    assert [call[0] for call in reviewer_access.method_calls] == [
        "attach_serialization"
    ]


def test_oversized_setup_login_does_not_consume_the_login_throttle() -> None:
    client, _state, _connection = _client()
    _claim(client)
    oversized = client.post(
        "/api/setup/session",
        content=b"{" + b"x" * 13_184,
        headers={"content-type": "application/json"},
    )
    assert oversized.status_code == 413

    for _ in range(5):
        assert (
            client.post(
                "/api/setup/session",
                json={"password": "wrong"},
                headers={"origin": "https://setup.invalid"},
            ).status_code
            == 401
        )
    assert (
        client.post(
            "/api/setup/session",
            json={"password": "wrong"},
            headers={"origin": "https://setup.invalid"},
        ).status_code
        == 429
    )


def test_maximum_setup_password_pair_reaches_owner_claim() -> None:
    client, state, _connection = _client()
    password = "\0" * 1_024

    # The largest token the request model admits, escaped sixfold, still
    # reaches the token check rather than the transport limit.
    refused = _claim(client, password, "\0" * 128)
    assert refused.status_code == 403
    assert refused.json() == {"detail": {"error": "claim_token"}}

    response = _claim(client, password)

    assert response.status_code == 200
    assert state.document.claimed


@pytest.mark.parametrize(
    ("password", "status"),
    (
        ("a" * 11, 422),
        ("a" * 12, 200),
        ("\u00e9" * 11, 422),
        ("\u00e9" * 12, 200),
        ("\U0001f600" * 11, 422),
        ("\U0001f600" * 12, 200),
        ("\u20ac" * 342, 422),
    ),
    ids=(
        "eleven-characters",
        "twelve-characters",
        "eleven-characters-in-twenty-two-bytes",
        "twelve-two-byte-characters",
        "eleven-astral-characters-in-forty-four-bytes",
        "twelve-astral-characters",
        "over-the-byte-bound",
    ),
)
def test_a_new_owner_password_needs_twelve_characters_within_1024_bytes(
    password: str, status: int
) -> None:
    client, state, _connection = _client()

    response = _claim(client, password)

    assert response.status_code == status
    if status == 200:
        assert state.document.claimed
        return
    # The fixed envelope names no value, the claim is untouched and the token
    # still claims once the owner chooses a longer password.
    assert response.json() == {"detail": {"error": "invalid_password"}}
    assert not state.document.claimed and state.claim_attempts == 0
    assert _claim(client, "b" * 12).status_code == 200


def test_an_established_short_owner_password_still_signs_in() -> None:
    client, state, _connection = _client()
    assert _claim(client).status_code == 200
    # An owner whose verifier predates the length rule (#1384).
    state.owner_verifier = PasswordHasher().hash("short")

    response = client.post(
        "/api/setup/session",
        json={"password": "short"},
        headers={"origin": "https://setup.invalid"},
    )

    assert response.status_code == 200


def test_a_reloading_owner_retires_their_oldest_nonce_instead_of_being_refused() -> (
    None
):
    client, state, _connection = _client()

    issued = [client.get("/api/setup/claim") for _ in range(11)]

    # A reload replaces the cookie without spending the nonce it held, so the
    # eleventh page load retires the oldest rather than refusing the owner.
    assert [response.status_code for response in issued] == [200] * 11
    stale = _claim(client, nonce=issued[0])
    assert stale.status_code == 403
    assert stale.json() == {"detail": {"error": "csrf"}}
    assert _claim(client, nonce=issued[10]).status_code == 200
    assert state.document.claimed


def test_one_client_cannot_exhaust_the_claim_nonce_pool() -> None:
    client, _state, _connection = _client()
    for _ in range(15):
        assert client.get("/api/setup/claim").status_code == 200
    others = [
        TestClient(
            client.app, base_url="https://setup.invalid", client=(f"192.0.2.{host}", 1)
        )
        for host in range(20, 30)
    ]
    # However often it asks, one client holds only its ten, so nine more clients
    # fill the unchanged global pool of 100 and a tenth is refused for the pool.
    for other in others[:9]:
        for _ in range(10):
            assert other.get("/api/setup/claim").status_code == 200

    refused = others[9].get("/api/setup/claim")

    assert refused.status_code == 503
    assert refused.json() == {"detail": {"error": "unavailable"}}
    assert "192.0.2." not in refused.text
    # A client already at its share still renews within it at a full pool.
    assert client.get("/api/setup/claim").status_code == 200


@pytest.mark.parametrize(
    ("first", "second"),
    (
        ("2001:db8:1:2::a", "2001:db8:1:2:ffff::b"),
        ("::ffff:192.0.2.40", "192.0.2.40"),
    ),
    ids=("one-ipv6-64", "mapped-and-plain-ipv4"),
)
def test_one_client_holds_one_nonce_share_across_its_addresses(
    first: str, second: str
) -> None:
    client, _state, _connection = _client()
    holders = [
        TestClient(client.app, base_url="https://setup.invalid", client=(peer, 1))
        for peer in (first, second, "2001:db8:1:3::a")
    ]
    issued = [holders[0].get("/api/setup/claim") for _ in range(10)]
    for _ in range(10):
        assert holders[2].get("/api/setup/claim").status_code == 200

    # The second address renews the first one's share, retiring its oldest
    # nonce; another /64's ten retired none of them.
    assert holders[1].get("/api/setup/claim").status_code == 200
    assert _claim(holders[0], nonce=issued[0]).status_code == 403
    assert _claim(holders[0], nonce=issued[1]).status_code == 200


def test_first_owner_claim_requires_the_deployment_claim_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    retired: list[str] = []
    client, state, _connection = _client(
        retire_claim_token=lambda: retired.append("retired")
    )
    assert state.sessions is not None
    before = state.document
    hashed: list[str] = []
    original_hash = PasswordHasher.hash

    def counted_hash(self: PasswordHasher, password: str | bytes, **kwargs: Any) -> str:
        hashed.append("argon2")
        return original_hash(self, password, **kwargs)

    monkeypatch.setattr(PasswordHasher, "hash", counted_hash)

    for token in (None, "", "wrong-token", _CLAIM_TOKEN + "x", _CLAIM_TOKEN[:-1]):
        refused = _claim(client, claim_token=token)
        assert refused.status_code == 403
        assert refused.json() == {"detail": {"error": "claim_token"}}
        assert "set-cookie" not in refused.headers

    # A refusal records nothing, runs no Argon2, leaves the token valid and
    # owes the login throttle nothing.
    assert state.document == before
    assert state.document.claim_token_digest == claim_token_digest(_CLAIM_TOKEN)
    assert state.claim_attempts == 0
    assert hashed == []
    assert state.sessions.failures == []
    assert retired == []

    # The refused request consumed its nonce, so the same nonce cannot carry a
    # corrected token; a fresh nonce can.
    nonce = client.get("/api/setup/claim")
    cookie = nonce.headers["set-cookie"].split(";", 1)[0]
    body = {
        "password": "correct horse battery staple",
        "confirmation": "correct horse battery staple",
        "expected_revision": nonce.json()["revision"],
    }
    headers = {
        "cookie": cookie,
        "origin": "https://setup.invalid",
        "x-setup-nonce": nonce.json()["nonce"],
    }
    typo = client.post(
        "/api/setup/session",
        json={**body, "claim_token": _CLAIM_TOKEN.upper()},
        headers=headers,
    )
    assert typo.json() == {"detail": {"error": "claim_token"}}
    reused = client.post(
        "/api/setup/session",
        json={**body, "claim_token": _CLAIM_TOKEN},
        headers=headers,
    )
    assert reused.status_code == 403
    assert reused.json() == {"detail": {"error": "csrf"}}
    assert not state.document.claimed

    claimed = _claim(client)

    assert claimed.status_code == 200
    assert state.document.claimed
    assert state.document.claim_token_digest is None
    assert hashed == ["argon2"]
    assert retired == ["retired"]
    # A retry after the claim lands in the claimed branch and needs no token.
    assert (
        client.post(
            "/api/setup/session",
            json={"password": "correct horse battery staple"},
            headers={"origin": "https://setup.invalid"},
        ).status_code
        == 200
    )
    assert retired == ["retired"]


def test_concurrent_correct_claim_loser_still_receives_claimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, state, _connection = _client()
    original = state.claim_owner

    def lose_the_race(**kwargs: Any) -> SetupStateDocument:
        # A competing request with the same token commits first; this request
        # passed its pre-check against the unclaimed document it read.
        original(**kwargs)
        return original(**kwargs)

    monkeypatch.setattr(state, "claim_owner", lose_the_race)

    response = _claim(client)

    assert response.status_code == 409
    assert response.json() == {"detail": {"error": "claimed"}}
    assert state.document.claimed and state.claim_attempts == 2


def test_setup_claim_token_never_reaches_a_response_or_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client, state, _connection = _client()
    caplog.set_level("DEBUG")
    responses = []

    claim = client.get("/api/setup/claim")
    assert set(claim.json()) == {"claimed", "revision", "nonce"}
    responses.append(claim)
    for body in (
        # Each of these is refused by request validation, whose default answer
        # would echo the submitted input back.
        {"password": _CLAIM_TOKEN * 30, "claim_token": _CLAIM_TOKEN},
        {"password": "x", "claim_token": _CLAIM_TOKEN * 3},
        {"password": "x", "claim_token": [_CLAIM_TOKEN]},
        {"password": "x", "unexpected": _CLAIM_TOKEN},
    ):
        refused = client.post(
            "/api/setup/session",
            json=body,
            headers={"origin": "https://setup.invalid"},
        )
        assert refused.status_code == 422
        assert refused.json() == {"detail": {"error": "invalid_request"}}
        responses.append(refused)
    responses.append(_claim(client, claim_token=_CLAIM_TOKEN[::-1]))
    responses.append(_claim(client))
    assert responses[-1].status_code == 200
    responses.append(
        client.get(
            "/api/setup/state",
            headers={"cookie": _session_cookie(responses[-1])},
        )
    )

    digest = claim_token_digest(_CLAIM_TOKEN)
    for response in responses:
        exposed = response.text + repr(dict(response.headers))
        assert _CLAIM_TOKEN not in exposed and _CLAIM_TOKEN[::-1] not in exposed
        assert digest not in exposed
    assert _CLAIM_TOKEN not in caplog.text and digest not in caplog.text
    assert _CLAIM_TOKEN not in repr(state.document)


@pytest.mark.parametrize(
    ("method", "path"),
    (
        ("GET", "/health/ready"),
        ("GET", "/"),
        ("GET", "/assets/setup.css"),
        ("GET", "/assets/setup.js"),
        ("GET", "/missing"),
        ("GET", "/api/setup/state"),
        ("POST", "/api/setup/session"),
    ),
)
def test_every_setup_response_carries_the_normal_hsts_policy(
    method: str, path: str
) -> None:
    client, _state, _connection = _client()

    response = client.request(method, path)

    assert response.headers["strict-transport-security"] == "max-age=31536000"


def test_unexpected_setup_failure_returns_fixed_secure_response() -> None:
    verifier = PasswordHasher().hash("correct horse battery staple")
    sessions = OwnerSessionService(
        _Sessions(),
        owner_password_verifier(verifier),
        owner_password_binding(verifier)[1],
        lambda: 1_000,
        3,
        lambda _n: "x" * 32,
        client_digest=owner_password_binding(verifier)[2],
    )
    client = TestClient(
        create_setup_app(sessions, _FailingState(), verifier),
        raise_server_exceptions=False,
        base_url="https://testserver",
    )

    response = client.get(
        "/api/setup/state", headers={"cookie": "ml_session=surviving-session"}
    )

    assert response.status_code == 500
    assert response.text == '{"detail":{"error":"unavailable"}}'
    assert "private failure detail" not in response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["content-security-policy"] == (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "img-src 'self'; font-src 'self'; connect-src 'self'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    )
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["strict-transport-security"] == "max-age=31536000"


@pytest.mark.parametrize(
    ("method", "path", "body"),
    (
        ("GET", "/api/setup/reviewer-access", None),
        ("GET", "/api/setup/reviewer-access/labs", None),
        ("POST", "/api/setup/reviewer/key", {"api_key": "sk-or-v1-" + "0" * 64}),
        ("POST", "/api/setup/reviewer/selection", {"engine": None}),
    ),
    ids=("reviewer-access", "reviewer-labs", "reviewer-key", "reviewer-selection"),
)
def test_setup_reviewer_routes_answer_unavailable_without_reviewer_access(
    method: str, path: str, body: dict[str, object] | None
) -> None:
    client, state, _connection = _client()
    login = _claim(client)
    before = state.document

    response = client.request(
        method,
        path,
        json=None if body is None else {"expected_revision": 2, **body},
        headers={
            "cookie": _session_cookie(login),
            "origin": "https://setup.invalid",
            "x-csrf-token": login.json()["csrf_token"],
        },
    )

    assert response.status_code == 503
    assert response.json() == {"detail": {"error": "reviewer_access_unavailable"}}
    assert state.document == before


def test_connect_requires_session_csrf_and_origin_and_never_returns_key() -> None:
    client, _state, connection = _client()
    login = _claim(client)
    cookie = _session_cookie(login)
    request = {
        "expected_revision": 2,
        "name": "primary",
        "endpoint": "https://abs.invalid",
        "key": "secret-value",
    }

    client.cookies.clear()  # This assertion deliberately sends no owner session.
    assert client.post("/api/setup/connect", json=request).status_code == 401
    assert (
        client.post(
            "/api/setup/connect",
            json=request,
            headers={"cookie": cookie, "origin": "https://setup.invalid"},
        ).status_code
        == 403
    )
    response = client.post(
        "/api/setup/connect",
        json=request,
        headers={
            "cookie": cookie,
            "origin": "https://setup.invalid",
            "x-csrf-token": login.json()["csrf_token"],
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "completed_steps": ["claim", "connect"],
        "next_step": "libraries",
        "revision": 3,
    }
    assert "secret-value" not in response.text
    assert connection.requests == [
        (2, "primary", "https://abs.invalid", "secret-value")
    ]


@pytest.mark.parametrize(
    ("path", "body"),
    (
        ("/api/setup/providers", {"providers": []}),
        (
            "/api/setup/libraries",
            {"libraries": [{"name": "books", "library_id": "books"}]},
        ),
        ("/api/setup/mounts", {"service_paths": {"books": "/library"}}),
        ("/api/setup/change", {"step": "connect"}),
        ("/api/setup/reviewer", {"outcome": "skipped"}),
        ("/api/setup/reviewer/key", {"api_key": "sk-or-v1-" + "0" * 64}),
        ("/api/setup/reviewer/selection", {"engine": None}),
        ("/api/setup/kick-off", {}),
    ),
    ids=(
        "providers",
        "libraries",
        "mounts",
        "change",
        "reviewer",
        "reviewer-key",
        "reviewer-selection",
        "kick-off",
    ),
)
def test_setup_change_without_the_csrf_header_is_refused_before_any_write(
    path: str, body: dict[str, object]
) -> None:
    reviewer_access = Mock(spec=ReviewerAccessOperations)
    reviewer_access.setup_reviewer_state.return_value = (7, False)
    client, state, _connection = _client(reviewer_access)
    login = _claim(client)
    headers = {
        "cookie": _session_cookie(login),
        "origin": "https://setup.invalid",
        "x-csrf-token": login.json()["csrf_token"],
    }
    revision = _reach_sources(client, headers)
    before = state.document
    reviewer_access.reset_mock()
    del headers["x-csrf-token"]

    response = client.post(
        path, json={"expected_revision": revision, **body}, headers=headers
    )

    assert response.status_code == 403
    assert response.json() == {"detail": {"error": "csrf"}}
    assert state.document == before
    assert state.promoted is False
    assert reviewer_access.method_calls == []


@pytest.mark.parametrize(
    "path",
    (
        "/api/setup/libraries?expected_revision=2",
        "/api/setup/reviewer-access",
        "/api/setup/reviewer-access/labs",
    ),
    ids=("libraries", "reviewer-access", "reviewer-labs"),
)
@pytest.mark.parametrize(
    "cookie",
    ({"cookie": "ml_session=" + "f" * 40}, {}),
    ids=("unknown-session", "no-cookie"),
)
def test_setup_reads_refuse_a_request_without_a_live_session(
    path: str, cookie: dict[str, str]
) -> None:
    reviewer_access = Mock(spec=ReviewerAccessOperations)
    reviewer_access.read.return_value = {}
    reviewer_access.read_labs.return_value = {}
    client, _state, _connection = _client(reviewer_access)
    assert _claim(client).status_code == 200
    reviewer_access.reset_mock()
    client.cookies.clear()  # Only the cookie below, if any, is sent.

    response = client.get(path, headers=cookie)

    assert response.status_code == 401
    assert response.json() == {"detail": {"error": "unauthorized"}}
    assert reviewer_access.method_calls == []


def test_surviving_session_rotates_csrf_for_mutation_after_restart() -> None:
    verifier = PasswordHasher().hash("correct horse battery staple")
    session_store = _Sessions()
    state = _State(session_store)
    connection = _Connection(state)
    login_tokens = iter(("s" * 32, "c" * 32))
    first_sessions = OwnerSessionService(
        session_store,
        owner_password_verifier(verifier),
        lambda token: state.use_owner_verifier(
            lambda encoded: owner_password_binding(encoded)[1](token)
        ),
        lambda: 1_000,
        3,
        lambda _n: next(login_tokens),
        client_digest=owner_password_binding(verifier)[2],
    )
    first_client = TestClient(
        create_setup_app(
            first_sessions,
            state,
            verifier,
            connection,
            "https://setup.invalid",
        ),
        base_url="https://setup.invalid",
    )
    login = _claim(first_client)
    cookie = _session_cookie(login)
    old_csrf = login.json()["csrf_token"]

    resumed_sessions = OwnerSessionService(
        session_store,
        owner_password_verifier(verifier),
        lambda token: state.use_owner_verifier(
            lambda encoded: owner_password_binding(encoded)[1](token)
        ),
        lambda: 1_000,
        3,
        lambda _n: "r" * 32,
        client_digest=owner_password_binding(verifier)[2],
    )
    resumed_client = TestClient(
        create_setup_app(
            resumed_sessions,
            state,
            verifier,
            connection,
            "https://setup.invalid",
        ),
        base_url="https://setup.invalid",
    )
    resumed_state = resumed_client.get("/api/setup/state", headers={"cookie": cookie})
    recovered_csrf = resumed_state.json()["csrf_token"]
    assert resumed_state.status_code == 200
    assert resumed_state.headers["cache-control"] == "private, no-store"
    assert recovered_csrf == "r" * 32
    assert recovered_csrf != old_csrf
    request = {
        "expected_revision": 2,
        "name": "primary",
        "endpoint": "https://abs.invalid",
        "key": "secret-value",
    }

    for csrf in (None, "wrong" * 8, old_csrf):
        headers = {"cookie": cookie, "origin": "https://setup.invalid"}
        if csrf is not None:
            headers["x-csrf-token"] = csrf
        assert (
            resumed_client.post(
                "/api/setup/connect", json=request, headers=headers
            ).status_code
            == 403
        )
    assert (
        resumed_client.post(
            "/api/setup/connect",
            json=request,
            headers={
                "cookie": cookie,
                "origin": "https://setup.invalid",
                "x-csrf-token": recovered_csrf,
            },
        ).status_code
        == 200
    )
    assert connection.requests == [
        (2, "primary", "https://abs.invalid", "secret-value")
    ]


def test_connect_failure_returns_closed_code_and_does_not_advance_state() -> None:
    client, state, connection = _client()
    login = _claim(client)
    connection.failure = "timeout"

    response = client.post(
        "/api/setup/connect",
        json={
            "expected_revision": 2,
            "name": "primary",
            "endpoint": "https://abs.invalid",
            "key": "secret-value",
        },
        headers={
            "cookie": _session_cookie(login),
            "origin": "https://setup.invalid",
            "x-csrf-token": login.json()["csrf_token"],
        },
    )

    assert response.status_code == 502
    assert response.json() == {"detail": {"error": "timeout"}}
    assert state.document.next_step() == "connect"
    assert "secret-value" not in response.text


def test_library_discovery_failure_returns_its_closed_code() -> None:
    def discover(document: SetupStateDocument) -> tuple[SetupLibraryCandidate, ...]:
        raise AudiobookshelfSetupProbeError("timeout")

    client, _state, _connection = _client(discover=discover)
    login = _claim(client)
    cookie = _session_cookie(login)
    connect = client.post(
        "/api/setup/connect",
        json={
            "expected_revision": 2,
            "name": "primary",
            "endpoint": "https://abs.invalid",
            "key": "secret-value",
        },
        headers={
            "cookie": cookie,
            "origin": "https://setup.invalid",
            "x-csrf-token": login.json()["csrf_token"],
        },
    )

    response = client.get(
        "/api/setup/libraries",
        params={"expected_revision": connect.json()["revision"]},
        headers={"cookie": cookie, "content-type": "application/json"},
    )

    assert response.status_code == 502
    assert response.json() == {"detail": {"error": "timeout"}}


def test_duplicate_local_library_names_return_closed_validation_without_mutation() -> (
    None
):
    client, state, _connection = _client()
    login = _claim(client)
    headers = {
        "cookie": _session_cookie(login),
        "origin": "https://setup.invalid",
        "x-csrf-token": login.json()["csrf_token"],
    }
    assert (
        client.post(
            "/api/setup/connect",
            json={
                "expected_revision": 2,
                "name": "primary",
                "endpoint": "https://abs.invalid",
                "key": "secret-value",
            },
            headers=headers,
        ).status_code
        == 200
    )
    duplicate = {
        "name": "books",
        "library_id": "books",
        "media_kind": "book",
        "provider_connections": [],
    }

    response = client.post(
        "/api/setup/libraries",
        json={"expected_revision": 3, "libraries": [duplicate, duplicate]},
        headers=headers,
    )

    assert response.status_code == 422
    assert response.json() == {"detail": {"error": "invalid_libraries"}}
    assert state.document.revision == 3
    assert state.document.next_step() == "libraries"


@pytest.mark.parametrize(
    "library",
    (
        {"name": "books", "library_id": "books", "display_name": "My Shelf"},
        {"name": "books", "library_id": "books", "provider_connections": ["open"]},
    ),
    ids=("display-name", "provider-connections"),
)
def test_library_selection_refuses_an_owner_display_name(
    library: dict[str, object],
) -> None:
    client, state, _connection = _client()
    login = _claim(client)
    headers = {
        "cookie": _session_cookie(login),
        "origin": "https://setup.invalid",
        "x-csrf-token": login.json()["csrf_token"],
    }
    assert (
        client.post(
            "/api/setup/connect",
            json={
                "expected_revision": 2,
                "name": "primary",
                "endpoint": "https://abs.invalid",
                "key": "secret-value",
            },
            headers=headers,
        ).status_code
        == 200
    )

    response = client.post(
        "/api/setup/libraries",
        json={"expected_revision": 3, "libraries": [library]},
        headers=headers,
    )

    assert response.status_code == 422
    assert response.json() == {"detail": {"error": "invalid_request"}}
    assert state.document.revision == 3
    assert state.document.next_step() == "libraries"


def test_seven_step_journey_closes_setup_routes_after_exact_kickoff_copy() -> None:
    reviewer_access = Mock(spec=ReviewerAccessOperations)
    reviewer_access.setup_reviewer_state.return_value = (7, True)
    client, state, _connection = _client(reviewer_access)
    login = _claim(client)
    headers = {
        "cookie": _session_cookie(login),
        "origin": "https://setup.invalid",
        "x-csrf-token": login.json()["csrf_token"],
    }
    connect = client.post(
        "/api/setup/connect",
        json={
            "expected_revision": 2,
            "name": "primary",
            "endpoint": "https://abs.invalid",
            "key": "secret-value",
        },
        headers=headers,
    )
    discovery = client.get(
        "/api/setup/libraries",
        params={"expected_revision": connect.json()["revision"]},
        headers={"cookie": headers["cookie"], "content-type": "application/json"},
    )
    libraries = client.post(
        "/api/setup/libraries",
        json={
            "expected_revision": connect.json()["revision"],
            "libraries": [
                {
                    "name": "books",
                    "library_id": "books",
                    "media_kind": "book",
                }
            ],
        },
        headers=headers,
    )
    # Audiobookshelf reported no folder, so the folder step is next.
    assert libraries.json()["next_step"] == "mounts"
    mounts = client.post(
        "/api/setup/mounts",
        json={
            "expected_revision": libraries.json()["revision"],
            "service_paths": {"books": "/library"},
        },
        headers=headers,
    )
    assert mounts.json()["next_step"] == "providers"
    # The sources step reads the libraries too, to tick what suits them.
    suggestions = client.get(
        "/api/setup/libraries",
        params={"expected_revision": mounts.json()["revision"]},
        headers={"cookie": headers["cookie"], "content-type": "application/json"},
    )
    providers = client.post(
        "/api/setup/providers",
        json={"expected_revision": mounts.json()["revision"], "providers": []},
        headers=headers,
    )
    stale_reviewer = client.post(
        "/api/setup/reviewer",
        json={
            "expected_revision": providers.json()["revision"] - 1,
            "outcome": "skipped",
        },
        headers=headers,
    )
    assert stale_reviewer.status_code == 409
    reviewer_access.select_none.assert_not_called()
    reviewer = client.post(
        "/api/setup/reviewer",
        json={"expected_revision": providers.json()["revision"], "outcome": "skipped"},
        headers=headers,
    )
    kickoff = client.post(
        "/api/setup/kick-off",
        json={"expected_revision": reviewer.json()["revision"]},
        headers=headers,
    )

    assert suggestions.status_code == 200
    assert suggestions.json() == discovery.json()
    assert discovery.json() == {
        "libraries": [
            {
                "library_id": "books",
                "name": "Books",
                "media_kind": "book",
                "audiobooks_only": False,
                "service_path": None,
                "service_path_state": "unavailable",
            },
            {
                "library_id": "podcasts",
                "name": "Podcasts",
                "media_kind": "unsupported",
                "audiobooks_only": False,
                "service_path": None,
                "service_path_state": "unavailable",
            },
        ]
    }
    assert [
        connect.json()["revision"],
        libraries.json()["revision"],
        mounts.json()["revision"],
        providers.json()["revision"],
        reviewer.json()["revision"],
    ] == [3, 4, 5, 6, 7]
    assert kickoff.status_code == 202
    # Start reuses the owner's session: no credential, and no cookie but the
    # one that tells this browser's Library the first review guide is owed.
    assert kickoff.headers.get_list("set-cookie") == [
        "ml_first_review=owed; Max-Age=2592000; Path=/; SameSite=strict; Secure"
    ]
    reviewer_access.select_none.assert_not_called()
    assert state.document.reviewer_setup == "skipped"
    assert state.document.libraries[0].display_name == "Books"
    assert kickoff.json() == {
        "status": "active",
        "message": "Nothing in your library changes. Writes stay off until you turn them on in Activity.",
    }
    assert state.promoted is True
    closed = client.get("/")
    assert closed.status_code == 404
    assert closed.headers["strict-transport-security"] == "max-age=31536000"
    assert client.get("/health/ready").status_code == 200


def _ready_to_start(
    mode: str,
) -> tuple[TestClient, _State, dict[str, str], int]:
    """Drive setup to the point where only Start is left."""
    reviewer_access = Mock(spec=ReviewerAccessOperations)
    reviewer_access.setup_reviewer_state.return_value = (7, False)
    client, state, _connection = _client(reviewer_access, mode=mode)
    origin = "http://setup.invalid" if mode == "http" else "https://setup.invalid"
    nonce = client.get("/api/setup/claim")
    login = client.post(
        "/api/setup/session",
        json={
            "password": "correct horse battery staple",
            "confirmation": "correct horse battery staple",
            "expected_revision": nonce.json()["revision"],
            "claim_token": _CLAIM_TOKEN,
        },
        headers={
            "cookie": nonce.headers["set-cookie"].split(";", 1)[0],
            "origin": origin,
            "x-setup-nonce": nonce.json()["nonce"],
        },
    )
    headers = {
        "cookie": _session_cookie(login),
        "origin": origin,
        "x-csrf-token": login.json()["csrf_token"],
    }
    revision = 2
    for path, body in (
        (
            "/api/setup/connect",
            {"name": "primary", "endpoint": "https://abs.invalid", "key": "secret"},
        ),
        (
            "/api/setup/libraries",
            {
                "libraries": [
                    {"name": "books", "library_id": "books", "media_kind": "book"}
                ]
            },
        ),
        ("/api/setup/mounts", {"service_paths": {"books": "/library"}}),
        ("/api/setup/providers", {"providers": []}),
        ("/api/setup/reviewer", {"outcome": "skipped"}),
    ):
        step = client.post(
            path, json={"expected_revision": revision, **body}, headers=headers
        )
        assert step.status_code == 200, path
        revision = step.json()["revision"]
    return client, state, headers, revision


@pytest.mark.parametrize("mode", ["http", "direct", "proxy"])
def test_start_marks_the_first_review_as_owed_with_one_plain_cookie(mode: str) -> None:
    client, _state, headers, revision = _ready_to_start(mode)

    kickoff = client.post(
        "/api/setup/kick-off", json={"expected_revision": revision}, headers=headers
    )

    assert kickoff.status_code == 202
    # Exactly this cookie and nothing else: not a credential, readable by the
    # page that clears it, sent to this site only, gone after 30 days.
    assert kickoff.headers.get_list("set-cookie") == [
        "ml_first_review=owed; Max-Age=2592000; Path=/; SameSite=strict"
        + ("" if mode == "http" else "; Secure")
    ]
    assert "HttpOnly" not in kickoff.headers["set-cookie"]
    assert "authorization" not in kickoff.headers
    assert set(kickoff.json()) == {"status", "message"}


@pytest.mark.parametrize(
    ("fault", "status", "code"),
    [
        ("signed_out", 401, "unauthorized"),
        ("unknown_session", 401, "unauthorized"),
        ("csrf", 403, "csrf"),
        ("origin", 403, "csrf"),
        ("stale", 409, "stale"),
        ("folder_not_found", 422, "mounts_unready"),
    ],
)
def test_a_refused_start_owes_no_first_review(
    fault: str, status: int, code: str
) -> None:
    client, state, headers, revision = _ready_to_start("direct")
    sent = dict(headers)
    if fault == "signed_out":
        del sent["cookie"]
        client.cookies.clear()
    elif fault == "unknown_session":
        sent["cookie"] = "ml_session=" + "f" * 40
        client.cookies.clear()
    elif fault == "csrf":
        sent["x-csrf-token"] = "wrong"
    elif fault == "origin":
        sent["origin"] = "https://elsewhere.invalid"
    elif fault == "folder_not_found":
        # The books library's folder went missing after the mounts step.
        state.document = SetupStateDocument.model_validate(
            {
                **state.document.model_dump(),
                "mounts": [{"library": "books", "state": "missing"}],
            }
        )

    refused = client.post(
        "/api/setup/kick-off",
        json={"expected_revision": revision - (fault == "stale")},
        headers=sent,
    )

    assert refused.status_code == status
    assert refused.json() == {"detail": {"error": code}}
    assert "set-cookie" not in refused.headers
    assert state.promoted is False


def test_a_failed_start_owes_no_first_review(monkeypatch: pytest.MonkeyPatch) -> None:
    client, state, headers, revision = _ready_to_start("direct")

    def fail(*_arguments: object) -> None:
        raise RuntimeError("private failure detail")

    monkeypatch.setattr(state, "promote", fail)

    failed = client.post(
        "/api/setup/kick-off", json={"expected_revision": revision}, headers=headers
    )

    assert failed.status_code == 503
    assert failed.json() == {"detail": {"error": "activation_failed"}}
    assert "set-cookie" not in failed.headers


def test_only_setup_start_owes_a_first_review() -> None:
    """No other response sets the cookie, so an installation that never ran
    setup here (settings managed by a file, or an upgrade) shows no guide."""
    package = Path(mechanical_librarian.__file__).parent
    setters = {
        path.relative_to(package).as_posix(): path.read_text(encoding="utf-8").count(
            "ml_first_review"
        )
        for path in package.rglob("*.py")
        if "ml_first_review" in path.read_text(encoding="utf-8")
    }

    assert setters == {"interfaces/web/setup.py": 1}
    assert "ml_first_review" not in SETUP_JS


def test_setup_library_step_uses_audiobookshelf_book_kind_without_owner_choice() -> (
    None
):
    assert "Library kind" not in SETUP_JS
    assert "media_kind:'book'" in SETUP_JS
    # Every book library starts ticked and keeps its Audiobookshelf name.
    assert "selected.checked=true" in SETUP_JS
    assert (
        "display_name"
        not in SETUP_JS.split("const renderLibraries=", 1)[1].split(
            "const renderMounts=", 1
        )[0]
    )
    assert "New name for" not in SETUP_JS
    assert "Change name" not in SETUP_JS
    assert "row.dataset.name=stableName" in SETUP_JS
    assert (
        "libraries=selected.map(row=>({name:row.dataset.name,"
        "library_id:row.dataset.id,media_kind:'book'}))" in SETUP_JS
    )
    assert "Podcast libraries aren’t supported, so they’re not shown." in SETUP_JS
    assert "className='provider-access'" in SETUP_JS
    assert "['inventaire','inventaire']" in SETUP_JS
    # Each cover source the step turns on is saved with its covers on (#2014).
    assert (
        "cover_enabled:settingsVocabulary.cover_switch_provider_adapters"
        ".includes(row.adapter)" in SETUP_JS
    )
    assert "cover_enabled:row.adapter==='inventaire'" not in SETUP_JS
    assert "Suggested for" not in SETUP_JS
    # The folder step asks only about the libraries whose folder was not found.
    assert (
        "const asked=state.libraries.filter(library=>"
        "results.get(library.name)!=='matched')" in SETUP_JS
    )
    assert "field(`${shown(library)} folder in Audiobookshelf`,path)" in SETUP_JS
    assert "button('Check again',true)" in SETUP_JS
    assert (
        "const mountState={matched:'Found',missing:'Not found',"
        "ambiguous:'Not found',unavailable:'Not found'}" in SETUP_JS
    )
    assert "label.className='mount-state'" in SETUP_JS
    assert "mountCopy" not in SETUP_JS
    # Codex is no longer offered (ADR-0109): no sign-in and no Codex route.
    assert "codex" not in SETUP_JS.lower()
    assert "Sign in with ChatGPT" not in SETUP_JS
    assert "reviewer_access_stale:'Reviewer settings changed elsewhere." in SETUP_JS
    # A refused key names the service it is for (#2056).
    assert "invalid_key:`${reviewerService} rejected this key." in SETUP_JS


def test_first_run_states_its_rules_transport_and_recoveries_without_raw_codes() -> (
    None
):
    """Pin the #1008 disclosure, association and recovery surface.

    These are substring pins on the shipped asset because the behaviour they
    guard is proved in `frontend/tests/setup.first-run.test.ts` against the
    same string; what stays here is the copy a person reads and the exact
    seams a later `.replace` layer could silently drop.
    """
    # UX-002: the rules and the reveal control come from the vocabulary.
    assert "settingsVocabulary.owner_password.minimum_characters" in SETUP_JS
    assert "settingsVocabulary.owner_password.maximum_bytes" in SETUP_JS
    assert "minimum_bytes" not in SETUP_JS
    assert "invalid_password:settingsVocabulary.errors.owner_password" in SETUP_JS
    # #1384: the length is counted in characters, as the server counts it, and
    # the byte ceiling stays a byte ceiling.
    assert "const length=[...password.value].length" in SETUP_JS
    assert "new TextEncoder().encode(password.value).length" in SETUP_JS
    # One sentence per refusal: empty, mismatched and out-of-range are distinct.
    assert (
        "error(form,length===0?'invalid_password_empty':'invalid_password_long',password)"
        in SETUP_JS
    )
    # A short password is refused on the rule it breaks, said once.
    assert "lengthRule.classList.add('rule-refused')" in SETUP_JS
    assert "if(e.message==='invalid_password')refuseLength();" in SETUP_JS
    assert (
        "invalid_password_long:settingsVocabulary.errors.owner_password_long"
        in SETUP_JS
    )
    assert "error(form,'invalid_password_mismatch',confirmation)" in SETUP_JS
    assert "settingsVocabulary.errors.owner_password_mismatch" in SETUP_JS
    assert "settingsVocabulary.errors.owner_password_empty" in SETUP_JS
    assert "toggle.setAttribute('aria-pressed','false')" in SETUP_JS
    assert "control.type=reveal?'text':'password'" in SETUP_JS
    assert "secretField('Owner password',password,'the owner password')" in SETUP_JS
    # #1384: the rules follow the password field they govern, are linked to it,
    # and are not stated under the claim-token field.
    assert (
        "form.append(secretField('Owner password',password,'the owner password'));"
        "if(!claim.claimed){const list=rules([`At least "
        "${settingsVocabulary.owner_password.minimum_characters} characters.`,"
        "'There’s no password reset, so keep it somewhere safe.']);" in SETUP_JS
    )
    assert (
        "list.id='setup-password-rules';lengthRule=list.children[0];"
        "password.dataset.hint=list.id;describe(password,false);form.append(list)}"
        in SETUP_JS
    )
    # The match rule and its hint are gone; the mismatch refusal stays.
    assert "setup-password-match" not in SETUP_JS
    # ADR-0086: the unclaimed form asks for the deployment-held token, says
    # where it is and that a restart replaces it, and recovers a typo in place.
    assert (
        "const tokenField=secretField('Setup claim token',claimToken,"
        "'the setup claim token');const source=hint(claimToken,"
        "'It’s in the container log. Restarting the container replaces it.');"
        in SETUP_JS
    )
    assert "command.textContent='docker compose logs mechanical-librarian'" in SETUP_JS
    assert "private/setup-claim-token" not in SETUP_JS
    assert "claim_token:claimToken.value.trim()" in SETUP_JS
    assert (
        "if(claimToken&&['claim_token','invalid_password'].includes(e.message))"
        "{try{const fresh=await api('/api/setup/claim');" in SETUP_JS
    )
    assert "claim.nonce=fresh.nonce;claim.revision=fresh.revision" in SETUP_JS
    # #1384: a refused password spent the nonce too, so it is refreshed the
    # same way and the refusal lands on the password, not on the token.
    assert (
        "error(form,e.message,e.message==='claim_token'?claimToken:password);return}"
        in SETUP_JS
    )
    assert "claim_token:'That setup claim token was not accepted." in SETUP_JS
    assert "The first visitor creates the only owner password" not in SETUP_JS
    assert "toggle.setAttribute('aria-label',`Show ${subject}`)" in SETUP_JS
    assert (
        "secretField('Audiobookshelf API key',key,'the Audiobookshelf API key')"
        in SETUP_JS
    )

    # UX-001: one alert node, associated with the control it refuses.
    assert "completed_steps:[]};drawLedger()" in SETUP_JS
    assert "node.id='setup-error'" in SETUP_JS
    assert "control.setAttribute('aria-invalid','true')" in SETUP_JS
    assert "describe(control,true)" in SETUP_JS
    assert "`${refused?'setup-error ':''}${control.dataset.hint||''}`" in SETUP_JS
    # #1384: the refusal sits with the field it refuses, not above the form.
    assert (
        "const anchor=control?.closest('.field');if(anchor)anchor.after(node);"
        "else form.prepend(node)" in SETUP_JS
    )
    assert "control.addEventListener('input',()=>{" in SETUP_JS
    assert "{once:true})" in SETUP_JS

    # ADR-0072: plain HTTP is stated once; HTTPS needs no notice, and a
    # public http:// address is warned about while it is typed.
    assert "const insecureTransport=()=>location.protocol!=='https:'" in SETUP_JS
    assert (
        "if(insecureTransport()){const transport=document.createElement('p');"
        in SETUP_JS
    )
    assert "This page uses plain HTTP. Use it only on a network you trust." in SETUP_JS
    assert "https that your browser already trusts" not in SETUP_JS
    assert (
        "warning.hidden=!/^http:\\/\\//i.test(address)||privateHost(address)"
        in SETUP_JS
    )
    assert "preserve TLS verification" not in SETUP_JS

    # UX-004/005: every named state carries a safe cause and a remedy.
    assert "failure.status=response.status" in SETUP_JS
    assert (
        "const refusal=e=>e.status===401?'session_expired':"
        "e.status===403&&e.message==='csrf'?'stale':e.message" in SETUP_JS
    )
    assert "const code=refusal(e)" in SETUP_JS
    for code in (
        "invalid_endpoint",
        "unavailable",
        "activation_failed",
        "invalid_mounts",
        "invalid_providers",
        "session_expired",
        "invalid_credentials",
        "throttled",
    ):
        assert f"{code}:'" in SETUP_JS
    # The origin refusal is authored once, in the shared vocabulary, because a
    # refused navigation is answered in Python before any asset can load.
    assert "invalid_origin:settingsVocabulary.errors.invalid_origin" in SETUP_JS
    # An address or contact email the browser itself rejects is refused in the
    # page's own words instead of a silent native bubble, and a stray space
    # never reaches the probe.
    assert "form.noValidate=true" in SETUP_JS
    assert (
        "const address=endpoint.value.trim();if(address!==endpoint.value)"
        "endpoint.value=address;if(!address||!endpoint.checkValidity()||"
        "!bareOrigin(address))"
        "{error(form,'invalid_endpoint',endpoint);return}" in SETUP_JS
    )
    assert "endpoint:address,key:key.value" in SETUP_JS
    # A key the contract cannot carry is refused on the key, and a refusal
    # that is about neither field marks neither.
    assert (
        "if(!settingsSecretValid(key.value)){error(form,'invalid_secret',key);return}"
        in SETUP_JS
    )
    assert (
        "control:(code,reached)=>code==='unauthorized'?key:"
        "reached||addressCodes.includes(code)?endpoint:null,address" in SETUP_JS
    )
    assert (
        "const addressCodes=['invalid_endpoint','invalid_origin','name_resolution',"
        "'refused','tls','timeout','redirect','malformed','oversize']" in SETUP_JS
    )
    assert (
        "const emailInvalid=control=>!control.checkValidity()||"
        "!settingsOpenLibraryEmailValid(control.value)" in SETUP_JS
    )
    # Every reopen control names its own step.
    assert "change.setAttribute('aria-label',`Change ${label}`)" in SETUP_JS
    assert "prerequisites" not in SETUP_JS
    assert "one X-Forwarded-Host and one X-Forwarded-Proto" in SETUP_JS
    assert "Mechanical Librarian never skips verification." not in SETUP_JS
    assert (
        "reviewer_unconfigured:'AI advice is not set up any more. "
        "Check a key again, or skip for now.'" in SETUP_JS
    )

    # UX-006: per-provider relevance and disambiguated credential labels.
    assert "settingsVocabulary.provider_contributions[adapter]" in SETUP_JS
    assert "secretField(`${label} API key`,key,`the ${label} API key`)" in SETUP_JS
    assert "field(`${label} contact email`,email)" in SETUP_JS
    assert "stays off until you turn it on in Settings." not in SETUP_JS

    # UX-008/009: the entered service paths survive a refused comparison.
    assert "path.value=mountDraft&&library.name in mountDraft" in SETUP_JS
    assert "mountDraft=draft;" in SETUP_JS
    assert "if(state.next_step!=='mounts')mountDraft=null" in SETUP_JS
    assert "the path inside that service" not in SETUP_JS
    # The folders that are not mounted share one remedy, the guide's own
    # command and one guide link, after the folder fields.
    assert (
        "const mountMissing=names=>[`Mechanical Librarian cannot see the "
        "${names.length>1?'folders':'folder'} for "
        "${names.length>1?`${names.slice(0,-1).join(', ')} and "
        "${names.at(-1)}`:names[0]}. In compose.yaml, add "
        "${names.length>1?'each':'it'} as a read-only volume with an `,"
        "' variable, then run this command and check again.'];" in SETUP_JS
    )
    assert "const mountCommand='docker compose up -d';" in SETUP_JS
    assert (
        "for(const part of ['ML_','MOUNT_'])"
        "variable.append(part,document.createElement('wbr'));" in SETUP_JS
    )
    assert "remedy.append(before,variable,after,command,guide);" in SETUP_JS
    assert SETUP_JS.count("guide.href=mountGuide") == 1
    for retired in ("bootstrap file entry", "recreate the container", "innerHTML"):
        assert retired not in SETUP_JS
    assert (
        "ambiguous:'More than one read-only volume matches this library’s "
        "folders. Keep one, then check again.'" in SETUP_JS
    )
    assert (
        "unavailable:'Audiobookshelf reported no folder for this library. "
        "Enter its folder, then check again.'" in SETUP_JS
    )
    assert "guide.textContent='Media mounts in the deployment guide'" in SETUP_JS
    assert "Audiobookshelf reported no folder for this library." in SETUP_JS

    # UX-013: the kickoff summary reuses one reopen seam and hides no secret.
    assert "change.addEventListener('click',()=>reopen(step))" in SETUP_JS
    assert "change.addEventListener('click',()=>reopen(id))" in SETUP_JS
    assert "'Change the Audiobookshelf address'" in SETUP_JS
    assert "'Change AI advice'" in SETUP_JS
    assert "summary.className='summary'" in SETUP_JS
    # Kickoff stays focusable while it runs: marked, not natively disabled.
    assert (
        "if(submit.getAttribute('aria-disabled')==='true')return;"
        "submit.setAttribute('aria-disabled','true')" in SETUP_JS
    )
    assert "if(mutating)return;mutating=true" in SETUP_JS
    assert "already=(await api('/api/setup/claim')).claimed" in SETUP_JS
    # One refusal listener at a time, and no draft discarded for a change the
    # server refused.
    assert "refusalGuard=new AbortController()" in SETUP_JS
    # A refusal carried by a fresh render keeps the focus it asked for: the
    # card's own frame would otherwise move it to the heading.
    assert (
        "control.focus();const settle=requestAnimationFrame(()=>{if("
        "control.isConnected)control.focus({preventScroll:true})})" in SETUP_JS
    )
    # That frame never takes focus back from another field the owner has moved
    # to since, or typing there lands in the refused one.
    assert (
        "form.addEventListener('focusin',event=>{if(event.target!==control&&"
        "event.target.matches('input,select,textarea'))cancelAnimationFrame("
        "settle)},{signal:refusalGuard.signal})" in SETUP_JS
    )
    assert "{once:true,signal:refusalGuard.signal}" in SETUP_JS
    assert "mutation:true});mountDraft=null;confirmation=null;await load()" in SETUP_JS
    assert "for(const action of actions)action.disabled=true" in SETUP_JS
    assert (
        "submit.removeAttribute('aria-disabled');if(refusal(e)==='stale')" in SETUP_JS
    )
    assert "const node=error(form,refusal(e));submit.after(node)" in SETUP_JS
    assert "submit.disabled" not in SETUP_JS


def test_setup_text_boxes_are_edged_with_the_field_line_and_hints_are_quiet_ink() -> (
    None
):
    """A text box's or select's edge holds 3:1 on the box and on the paper, and
    a hint holds 4.5:1 on the box, in every theme (#2353, DESIGN.md Field Line,
    WCAG 1.4.11 and 1.4.3). A button keeps the strong line."""
    rules = dict(
        (selector.strip(), body)
        for selector, body in re.findall(r"([^{}@]+)\{([^{}]*)\}", SETUP_CSS)
    )
    assert "border:1px solid var(--strong)" in rules["button,input,select"]
    assert (
        rules["input,select"]
        == "border-color:color-mix(in srgb,var(--strong) 64%,var(--ink))"
    )
    assert rules["::placeholder"] == "color:var(--quiet);opacity:1"
    # An invalid field's red edge comes later with a higher specificity.
    assert SETUP_CSS.index("input,select{border-color") < SETUP_CSS.index(
        "input[aria-invalid=true],select[aria-invalid=true]{"
    )

    def luminance(colour: tuple[float, ...]) -> float:
        channels = [
            value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
            for value in (channel / 255 for channel in colour)
        ]
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]

    def contrast(one: tuple[float, ...], other: tuple[float, ...]) -> float:
        lighter, darker = sorted((luminance(one), luminance(other)), reverse=True)
        return (lighter + 0.05) / (darker + 0.05)

    for selector in (":root", ":root[data-theme=dark]", ":root:not([data-theme])"):
        tokens = {
            name: tuple(float(int(value[at : at + 2], 16)) for at in (0, 2, 4))
            for name, value in re.findall(r"(--[\w-]+):#([\da-f]{6})", rules[selector])
        }
        edge = tuple(
            0.64 * strong + 0.36 * ink
            for strong, ink in zip(tokens["--strong"], tokens["--ink"], strict=True)
        )
        for ground in ("--sheet", "--paper"):
            assert contrast(edge, tokens[ground]) >= 3, (selector, ground)
            assert contrast(tokens["--strong"], tokens[ground]) < 3
        assert contrast(tokens["--quiet"], tokens["--sheet"]) >= 4.5, selector


def test_setup_pending_buttons_dim_their_colours_not_their_focus_outline() -> None:
    """A pending button keeps an unmixed focus outline (DESIGN.md, #1698)."""
    rules = re.findall(r"([^{}]+)\{([^{}]*)\}", SETUP_CSS)
    dimmed = [
        body
        for selector, body in rules
        if ":disabled" in selector or "[aria-disabled=true]" in selector
    ]
    assert len(dimmed) == 2
    assert all("opacity" not in body for body in dimmed)
    assert all("color-mix(in srgb," in body for body in dimmed)
    assert all("outline" not in body for body in dimmed)
    assert "cursor:not-allowed" in dimmed[0]
    # The dark themes change the primary colours the dimmed rule mixes, so
    # they never outrank it.
    assert ":root[data-theme=dark] .primary{--primary-fill:#61b29f;" in SETUP_CSS
    assert ":root:not([data-theme]) .primary{--primary-fill:#61b29f;" in SETUP_CSS
    assert ".primary{background:" not in SETUP_CSS.replace(
        ".primary{--primary-fill", ""
    )


def test_setup_enables_cross_document_motion_only_for_the_workspace_handoff() -> None:
    assert "@view-transition{navigation:auto}" not in SETUP_CSS
    assert SETUP_HANDOFF_CSS == "@view-transition{navigation:auto}"
    assert "sessionStorage" not in SETUP_JS
    assert "createElement('style')" not in SETUP_JS
    # Only the handoff into a known run's detail turns the motion on.
    assert "/^preparation_run_[0-9a-f]{64}$/.test(value)" in SETUP_JS
    assert "if(run!==null){handoffMotion();" in SETUP_JS
    # The sheet applies on the next frame, so Library opens after it, or
    # after 200 ms in a tab that draws no frames.
    assert (
        "await Promise.race([frame().then(frame),"
        "new Promise(resolve=>setTimeout(resolve,200))])"
    ) in SETUP_JS
    assert "motion.disabled=false" in SETUP_JS
    assert "addEventListener('pageswap'" in SETUP_JS
    assert "handoff.viewTransition.finished.then(disable,disable)" in SETUP_JS
    # A skipped transition rejects `ready`; it is handled, not a page error.
    assert "handoff.viewTransition.ready.catch(()=>{})" in SETUP_JS
    assert "addEventListener('pageshow',disable,{once:true})" in SETUP_JS
    assert "fallback=setTimeout(disable,2000)" in SETUP_JS
    assert ".finally(" not in SETUP_JS


def _reach_sources(client: TestClient, headers: dict[str, str]) -> int:
    """Connect, choose the one book library and find its folder."""
    revision = 2
    for path, body in (
        (
            "/api/setup/connect",
            {
                "name": "primary",
                "endpoint": "https://abs.invalid",
                "key": "secret-value",
            },
        ),
        (
            "/api/setup/libraries",
            {"libraries": [{"name": "books", "library_id": "books"}]},
        ),
        ("/api/setup/mounts", {"service_paths": {"books": "/library"}}),
    ):
        response = client.post(
            path, json={"expected_revision": revision, **body}, headers=headers
        )
        assert response.status_code == 200, path
        revision = response.json()["revision"]
    assert response.json() == {
        "completed_steps": ["claim", "connect", "libraries", "mounts"],
        "next_step": "providers",
        "revision": revision,
    }
    return revision


@pytest.mark.parametrize(
    ("path", "body", "code"),
    (
        pytest.param(
            "/api/setup/change",
            {"step": "reviewer"},
            "invalid_change",
            id="change-an-unanswered-step",
        ),
        pytest.param(
            "/api/setup/providers",
            {
                "providers": [
                    {"name": "source", "adapter": "inventaire", "enabled": True},
                    {"name": "source", "adapter": "audnexus", "enabled": True},
                ]
            },
            "invalid_providers",
            id="one-source-name-twice",
        ),
        pytest.param(
            "/api/setup/providers",
            {
                "providers": [
                    {"name": "source", "adapter": "hardcover", "enabled": True}
                ]
            },
            "missing_provider_key",
            id="source-without-its-key",
        ),
    ),
)
def test_setup_names_what_is_wrong_with_an_answer_and_keeps_its_place(
    path: str, body: dict[str, object], code: str
) -> None:
    client, state, _connection = _client()
    login = _claim(client)
    headers = {
        "cookie": _session_cookie(login),
        "origin": "https://setup.invalid",
        "x-csrf-token": login.json()["csrf_token"],
    }
    revision = _reach_sources(client, headers)
    before = state.document

    response = client.post(
        path, json={"expected_revision": revision, **body}, headers=headers
    )

    assert (response.status_code, response.json()) == (422, {"detail": {"error": code}})
    assert state.document == before


def test_setup_admits_the_keyless_audiobook_providers_with_no_credential() -> None:
    client, state, _connection = _client()
    login = _claim(client)
    headers = {
        "cookie": _session_cookie(login),
        "origin": "https://setup.invalid",
        "x-csrf-token": login.json()["csrf_token"],
    }
    revision = _reach_sources(client, headers)

    accepted = client.post(
        "/api/setup/providers",
        json={
            "expected_revision": revision,
            "providers": [
                {"name": name, "adapter": adapter, "enabled": True}
                for name, adapter in (
                    ("audible", "audible_catalog"),
                    ("audiosilo", "audiosilo"),
                    ("audnexus", "audnexus"),
                    ("itunes", "itunes_search"),
                )
            ],
        },
        headers=headers,
    )

    assert accepted.status_code == 200
    assert [item.adapter for item in state.document.providers] == [
        "audible_catalog",
        "audiosilo",
        "audnexus",
        "itunes_search",
    ]
    # Keyless throughout: nothing was collected, so nothing is required to
    # resume or promote the journey beyond the target connection's own key.
    assert state.document.secret_fields() == frozenset({"connection.primary.key"})
    assert state.document.required_secret_fields() == frozenset(
        {"connection.primary.key"}
    )


def test_setup_stores_cover_evidence_on_for_every_cover_source() -> None:
    """The server stores exactly what the providers step now sends (#2014).

    The browser test can only see the request it builds; this posts the same
    payload, with cover flags read from the one vocabulary list the script
    uses, and reads back the stored document.
    """
    vocabulary = json.loads(
        (
            Path(mechanical_librarian.__file__).parent
            / "interfaces"
            / "web"
            / "settings_vocabulary.json"
        ).read_text(encoding="utf-8")
    )
    cover_sources = vocabulary["cover_switch_provider_adapters"]
    client, state, _connection = _client()
    login = _claim(client)
    headers = {
        "cookie": _session_cookie(login),
        "origin": "https://setup.invalid",
        "x-csrf-token": login.json()["csrf_token"],
    }
    revision = _reach_sources(client, headers)
    providers: list[dict[str, object]] = [
        {
            "name": name,
            "adapter": adapter,
            "enabled": True,
            "cover_enabled": adapter in cover_sources,
            "contact_email": (
                "owner@example.invalid" if adapter == "open_library" else None
            ),
            "key": (
                "provider-key" if adapter in ("hardcover", "google_books") else None
            ),
        }
        for name, adapter in (
            ("inventaire", "inventaire"),
            ("open", "open_library"),
            ("hardcover", "hardcover"),
            ("google", "google_books"),
            ("itunes", "itunes_search"),
            ("audible", "audible_catalog"),
            ("audnexus", "audnexus"),
            ("audiosilo", "audiosilo"),
        )
    ]

    # Negative control: a source that cannot supply a cover is refused one.
    refused = client.post(
        "/api/setup/providers",
        json={
            "expected_revision": revision,
            "providers": [
                {**item, "cover_enabled": True}
                if item["adapter"] == "audnexus"
                else item
                for item in providers
            ],
        },
        headers=headers,
    )
    assert refused.status_code == 422
    assert refused.json()["detail"] == {"error": "invalid_providers"}
    assert not state.document.providers

    accepted = client.post(
        "/api/setup/providers",
        json={"expected_revision": revision, "providers": providers},
        headers=headers,
    )

    assert accepted.status_code == 200
    assert {item.adapter: item.cover_enabled for item in state.document.providers} == {
        "inventaire": True,
        "open_library": True,
        "hardcover": True,
        "google_books": False,
        "itunes_search": True,
        "audible_catalog": True,
        "audnexus": False,
        "audiosilo": False,
    }


def test_setup_providers_step_offers_the_audiobook_providers_without_a_key() -> None:
    assert "['audible','audible_catalog']" in SETUP_JS
    assert "['audnexus','audnexus']" in SETUP_JS
    assert "['audiosilo','audiosilo']" in SETUP_JS
    assert "['itunes','itunes_search']" in SETUP_JS
    # The step names a provider from the one shared label map (#967), so no
    # spec row, account link, or heading carries a display name of its own.
    assert (
        "for(const [name,adapter] of specs){"
        "const label=settingsVocabulary.provider_labels[adapter];" in SETUP_JS
    )
    _, separator, authored = SETUP_JS.partition(";const settingsTextValid=")
    assert separator
    for label in PROVIDER_LABELS.values():
        assert label not in authored, label
    # No credential control and no account link is constructed for one.
    assert (
        "const key=adapter==='open_library'||settingsProviderKeyless(adapter)"
        "?null:input(`${name}-key`,'password');" in SETUP_JS
    )
    assert "if(accessHref){" in SETUP_JS
    assert (
        "const settingsProviderKeyless=adapter=>"
        "settingsVocabulary.keyless_provider_adapters.includes(adapter);" in SETUP_JS
    )


@pytest.mark.parametrize("mode", ["http", "direct", "proxy"])
def test_setup_transport_claim_cookie_deletion_and_security(mode: str) -> None:
    client, _state, _connection = _client(mode=mode)
    origin = "http://setup.invalid" if mode == "http" else "https://setup.invalid"
    secure = mode != "http"
    with client:
        nonce = client.get("/api/setup/claim")
        assert nonce.status_code == 200
        nonce_cookie = nonce.headers["set-cookie"]
        assert ("; Secure" in nonce_cookie) is secure
        assert "HttpOnly" not in nonce_cookie
        assert "SameSite=strict" in nonce_cookie
        login = client.post(
            "/api/setup/session",
            json={
                "password": "correct horse battery staple",
                "confirmation": "correct horse battery staple",
                "expected_revision": nonce.json()["revision"],
                "claim_token": _CLAIM_TOKEN,
            },
            headers={
                "origin": origin,
                "cookie": nonce_cookie.split(";", 1)[0],
                "x-setup-nonce": nonce.json()["nonce"],
            },
        )
        assert login.status_code == 200
        cookies = login.headers.get_list("set-cookie")
        assert len(cookies) == 2
        assert all(("; Secure" in cookie) is secure for cookie in cookies)
        assert "Max-Age=0" in cookies[0] and "ml_setup_nonce=" in cookies[0]
        assert "SameSite=strict" in cookies[0]
        assert "HttpOnly" in cookies[1] and "SameSite=lax" in cookies[1]
        client.headers["cookie"] = _session_cookie(login)
        assert client.get("/api/setup/state").status_code == 200
        for path, expected in [("/health/ready", 200), ("/missing", 404)]:
            response = client.get(path)
            assert response.status_code == expected
            assert ("strict-transport-security" in response.headers) is secure
        overflow = client.post(
            "/api/setup/session", content=iter([b"x" * (2 * 1024 * 6 + 128 * 6 + 129)])
        )
        assert overflow.status_code == 413
        assert ("strict-transport-security" in overflow.headers) is secure
        denied = client.get(
            "/api/setup/state",
            headers={"host": "evil.invalid", "x-forwarded-host": "evil.invalid"},
        )
        assert denied.status_code == 400
        assert ("strict-transport-security" in denied.headers) is secure


def test_refused_navigation_reads_the_origin_remedy_and_callers_keep_json() -> None:
    """A browser sent to the wrong host reads the remedy it can act on (#1008).

    The wizard's own script and stylesheet are refused on that origin too, so a
    JSON body renders as the whole page and the recovery sentence the loaded
    wizard would have shown is never reachable. The refusal keeps its status,
    its headers and its JSON shape for every caller that parses one.
    """
    client, _state, _connection = _client()
    wrong_host = {"host": "evil.invalid", "x-forwarded-host": "evil.invalid"}
    # One authored sentence reaches both the refused navigation and the loaded
    # wizard, through the same shared vocabulary.
    remedy = "one X-Forwarded-Host and one X-Forwarded-Proto"
    assert remedy in SETUP_JS

    for headers in (
        # A real Chromium navigation, which states no quality for HTML at all.
        {"accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
        {"accept": "*/*", "sec-fetch-dest": "document"},
        # Preference is stated by quality value, never by listing order.
        {"accept": "application/json;q=0.8, text/html;q=0.9"},
        {"accept": "text/html;q=0.9, application/json;q=0.8"},
    ):
        navigation = client.get("/", headers={**wrong_host, **headers})
        assert navigation.status_code == 400
        assert navigation.headers["content-type"].startswith("text/html")
        assert navigation.text == SETUP_ORIGIN_REFUSAL_HTML
        assert remedy in navigation.text
        assert "invalid_origin" not in navigation.text
        # Nothing this page needs can load from a refused origin, and nothing
        # about the owner's session may appear on it.
        assert "<script" not in navigation.text
        assert "<style" not in navigation.text
        assert "src=" not in navigation.text and "href=" not in navigation.text
        # It carries no stylesheet, so it follows the reader's own theme
        # instead of arriving stark white.
        assert '<meta name="color-scheme" content="light dark">' in navigation.text
        assert "csrf" not in navigation.text.lower()
        assert "set-cookie" not in navigation.headers
        assert navigation.headers["cache-control"] == "private, no-store"
        assert "content-security-policy" in navigation.headers

    for headers in (
        {"accept": "application/json"},
        # Equal quality is no preference, and a wildcard states nothing about
        # HTML in particular; both keep the shape a caller can parse.
        {"accept": "application/json, text/html"},
        {"accept": "text/html, application/json"},
        {"accept": "*/*"},
        {"accept": "text/*"},
        # `q=0` states that HTML is not acceptable at all.
        {"accept": "text/html;q=0, application/json"},
        {"accept": "text/html;q=0"},
        {},
    ):
        refused = client.get("/api/setup/state", headers={**wrong_host, **headers})
        assert refused.status_code == 400
        assert refused.headers["content-type"].startswith("application/json")
        assert refused.json() == {"detail": {"error": "invalid_origin"}}
    client.close()


@pytest.mark.parametrize("mode", ["http", "direct", "proxy"])
def test_claimed_setup_login_still_requires_canonical_origin(mode: str) -> None:
    client, _state, _connection = _client(mode=mode)
    origin = "http://setup.invalid" if mode == "http" else "https://setup.invalid"
    nonce = client.get("/api/setup/claim")
    claimed = client.post(
        "/api/setup/session",
        json={
            "password": "correct horse battery staple",
            "confirmation": "correct horse battery staple",
            "expected_revision": nonce.json()["revision"],
            "claim_token": _CLAIM_TOKEN,
        },
        headers={
            "origin": origin,
            "cookie": nonce.headers["set-cookie"].split(";", 1)[0],
            "x-setup-nonce": nonce.json()["nonce"],
        },
    )
    assert claimed.status_code == 200
    for headers in ({}, {"origin": "https://wrong.invalid"}):
        denied = client.post(
            "/api/setup/session",
            json={"password": "correct horse battery staple"},
            headers=headers,
        )
        assert denied.status_code == 403
        assert "set-cookie" not in denied.headers
    assert (
        client.post(
            "/api/setup/session",
            json={"password": "correct horse battery staple"},
            headers={"origin": origin},
        ).status_code
        == 200
    )
    client.close()


def test_setup_has_no_progress_page() -> None:
    # Start opens Library directly; the wizard keeps no progress page (#1516).
    for removed in (
        "renderPreparation",
        "books/min",
        "Preparation is starting",
        "Open workspace",
        "Sign in to workspace",
        "setup-preparation",
        "Recent completions",
    ):
        assert removed not in SETUP_JS, removed
        assert removed not in SETUP_CSS, removed
    assert (
        "location.replace(run===null?'/library?lens=all':"
        "`/library?lens=all&preparation=${run}`)" in SETUP_JS
    )
    assert "const deadline=Date.now()+10000" in SETUP_JS
    assert "setTimeout(resolve,500)" in SETUP_JS
    # No credential travels in the landing address, and none is added.
    assert "document.cookie" not in SETUP_JS
    assert "token=" not in SETUP_JS


def test_setup_injects_the_dispatch_role_sets() -> None:
    prefix = "const sourceRoles="
    start = SETUP_JS.index(prefix) + len(prefix)
    roles = json.JSONDecoder().raw_decode(SETUP_JS, start)[0]
    assert roles == {
        "ebook": sorted(EBOOK_DISPATCH_ADAPTERS),
        "audiobook": sorted(AUDIOBOOK_DISPATCH_ADAPTERS),
    }
    # Injected ahead of the authored script, which only reads it.
    assert SETUP_JS.index(prefix) < SETUP_JS.index(";const settingsTextValid=")
    assert SETUP_JS.count(prefix) == 1


_SETUP_FONTS = {
    "assets/inter-latin-wght-normal-Dx4kXJAl.woff2": b"latin",
    "assets/inter-latin-ext-wght-normal-DO1Apj_S.woff2": b"latin-ext",
}


def test_setup_paints_the_saved_theme_first_and_serves_only_the_workspace_fonts() -> (
    None
):
    state = SimpleNamespace(
        read=lambda _verifier: SetupStateDocument(
            schema_version=SETUP_STATE_SCHEMA,
            revision=1,
            bootstrap_verifier_digest="0" * 64,
            claim_token_digest=claim_token_digest(_CLAIM_TOKEN),
        )
    )
    with TestClient(
        create_setup_app(
            cast(Any, object()),
            cast(Any, state),
            "",
            react_asset_loader=font_asset_loader(_SETUP_FONTS),
        ),
        base_url="https://testserver",
    ) as client:
        shell = client.get("/")
        assert shell.headers["content-security-policy"] == (
            "default-src 'none'; script-src 'self'; style-src 'self'; "
            "img-src 'self'; font-src 'self'; connect-src 'self'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
        )
        theme = client.get("/assets/theme.js")
        assert theme.status_code == 200
        assert theme.headers["content-type"].startswith("text/javascript")
        assert theme.text == THEME_JS
        css = client.get("/assets/setup.css").text
        assert css.startswith("@font-face{font-family:Inter;")
        assert css.endswith(SETUP_CSS)
        for path, payload in _SETUP_FONTS.items():
            assert f"src:url(/assets/review-app/{path}) format('woff2')" in css
            font = client.get(f"/assets/review-app/{path}")
            assert font.status_code == 200
            assert font.headers["content-type"] == "font/woff2"
            assert font.content == payload
        # The workspace's shell and scripts stay unreachable before setup ends.
        for path in ("index.html", "assets/index-deadbeef.js", "assets/missing.woff2"):
            assert client.get(f"/assets/review-app/{path}").status_code == 404


def test_setup_without_a_workspace_build_keeps_the_fallback_stack() -> None:
    assert inter_font_faces(()) == ""
    assert inter_font_faces(("assets/inter-latin-wght-normal.woff2",)) == ""


def test_sign_in_and_setup_state_the_workspace_inter_ranges_exactly() -> None:
    styles = (
        Path(__file__).resolve().parents[2] / "frontend" / "src" / "styles.css"
    ).read_text(encoding="utf-8")
    workspace = dict(
        re.findall(
            r"url\('\./fonts/([a-z-]+)\.woff2'\) format\('woff2'\); "
            r"unicode-range:([^;]+);",
            styles,
        )
    )
    served = dict(
        re.findall(
            r"assets/([a-z-]+)-[A-Za-z0-9_-]{8}\.woff2\) format\('woff2'\);"
            r"unicode-range:([^}]+)\}",
            inter_font_faces(_SETUP_FONTS),
        )
    )
    assert len(workspace) == 2
    assert served == workspace


@pytest.mark.parametrize(
    ("request_headers", "status"),
    [
        ({}, 200),
        ({"sec-fetch-site": "same-origin"}, 200),
        ({"origin": "https://setup.invalid", "accept": "*/*"}, 200),
        ({"sec-fetch-site": "cross-site"}, 403),
        ({"sec-fetch-site": "same-site"}, 403),
        ({"sec-fetch-site": "none"}, 403),
        # Over plain HTTP a browser sends no Sec-Fetch-Site at all.
        ({"origin": "https://setup.invalid:13378"}, 403),
        ({"origin": "null"}, 403),
        (
            {
                "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "*/*;q=0.8"
            },
            403,
        ),
        ({"content-type": "application/json; charset=utf-8"}, 200),
        # Another page can load the address with no Origin and no
        # Sec-Fetch-Site, but cannot add the setup page's own JSON
        # Content-Type without a CORS preflight.
        ({"content-type": "", "accept": "image/avif,image/webp,*/*"}, 403),
        ({"content-type": "", "accept": "*/*"}, 403),
        ({"content-type": "text/plain"}, 403),
    ],
    ids=[
        "no-header",
        "same-origin",
        "own-origin",
        "cross-site",
        "same-site",
        "typed-address",
        "other-port",
        "opaque-origin",
        "navigation",
        "json-with-charset",
        "image",
        "script",
        "plain-text",
    ],
)
def test_library_discovery_answers_only_the_setup_page_itself(
    request_headers: dict[str, str], status: int
) -> None:
    # The session cookie is Lax (#2109): a navigation from another site would
    # carry it, and this read asks Audiobookshelf for its libraries.
    client, _state, _connection = _client()
    login = _claim(client)
    headers = {
        "cookie": _session_cookie(login),
        "origin": "https://setup.invalid",
        "x-csrf-token": login.json()["csrf_token"],
    }
    connect = client.post(
        "/api/setup/connect",
        json={
            "expected_revision": 2,
            "name": "primary",
            "endpoint": "https://abs.invalid",
            "key": "secret-value",
        },
        headers=headers,
    )
    discovery = client.get(
        "/api/setup/libraries",
        params={"expected_revision": connect.json()["revision"]},
        headers={
            name: value
            for name, value in {
                "cookie": headers["cookie"],
                "content-type": "application/json",
                **request_headers,
            }.items()
            if value
        },
    )
    assert discovery.status_code == status, discovery.text
    if status == 403:
        assert discovery.json() == {"detail": {"error": "origin"}}
    else:
        assert [value["library_id"] for value in discovery.json()["libraries"]] == [
            "books",
            "podcasts",
        ]
