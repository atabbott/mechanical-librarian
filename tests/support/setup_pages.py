"""The setup pages over fake connections and sessions."""

from __future__ import annotations

from typing import Any, Callable, Literal, TypeVar
from unittest.mock import Mock

from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from mechanical_librarian.application.review_web import OwnerSessionService
from mechanical_librarian.application.reviewer_access import ReviewerAccessOperations
from mechanical_librarian.application.setup_connection import SetupConnectionError
from mechanical_librarian.application.setup_journey import (
    SetupJourneyOperation,
    SetupLibraryDiscovery,
)
from mechanical_librarian.domain.setup_state import (
    SETUP_STATE_SCHEMA,
    SetupClaimTokenError,
    SetupLibraryCandidate,
    SetupStateDocument,
    claim_token_digest,
    claim_token_matches,
)
from mechanical_librarian.interfaces.web.app import (
    owner_password_binding,
    owner_password_verifier,
)
from mechanical_librarian.interfaces.web.setup import create_setup_app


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


def _session_cookie(response: Any) -> str:
    return next(
        value.strip().split(";", 1)[0]
        for value in response.headers["set-cookie"].split(",")
        if value.strip().startswith("ml_session=")
    )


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
