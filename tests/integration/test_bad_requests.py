"""Bad requests to the published operations.

Each request is right or wrong in one place, over a real store that holds an
owner's answers, a verified write and an earlier case. No answer may be a
server error, every answer has a published status and the error envelope, and a
refusal leaves the store as it was. The requests come from the published
schema, so a new operation is covered when it is published. They are drawn with
a fixed seed, so a failure repeats.
"""

from __future__ import annotations

import json
import random
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import quote

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.field_effect_fakes import FakeCapabilityObserver
from mechanical_librarian.adapters.persistence.documents import _canonical_json
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    ReviewWebConfiguration,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.owner_search import OwnerSearchService
from mechanical_librarian.application.owner_settings import OwnerSettingsOperations
from mechanical_librarian.application.reviewer_access import ReviewerAccessOperations
from mechanical_librarian.application.reviewer_contracts import OpenRouterReviewerError
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from tests.support.genre_reports import genre_report
from tests.support.owner_values import CAPABILITY, OwnerStore, rewritten
from tests.support.review_web_doubles import idle_preparation
from tests.unit.review_app_fixture import (
    TEST_REACT_BUILD_IDENTITY,
    create_transport_test_app,
)

_ORIGIN = "https://review.test"
_PASSWORD = "correct horse"
_NOW = 1_700_000_500
_PUBLISHED: dict[str, Any] = json.loads(
    (Path(__file__).parents[2] / "docs/reference/review-openapi-v1.json").read_text()
)
_OPERATIONS = {
    f"{method.upper()} {path}": operation
    for path, methods in _PUBLISHED["paths"].items()
    for method, operation in methods.items()
}
_REQUESTS = 20
_NO_ROUTE = '{"detail":"Not Found"}'
_NOT_SENT = {
    # Answers for as long as its reader stays.
    "GET /api/v1/updates",
    # Each ends this session or costs a password hash.
    "POST /api/v1/session/login",
    "POST /api/v1/session/logout",
    "POST /api/v1/session/password",
}
# These need a part of the workspace or an outside service that is not composed
# here, so a good request is answered 503.
_NOT_SERVED = {
    "GET /api/v1/activity/write-plan",
    "GET /api/v1/covers/earlier-choice",
    "GET /api/v1/covers/history-choice",
    "GET /api/v1/covers/replaced",
    "GET /api/v1/covers/taste",
    "GET /api/v1/covers/taste/preview",
    "GET /api/v1/library/cover",
    "GET /api/v1/library/file-census",
    "GET /api/v1/operations/status",
    "GET /api/v1/operations/support/preview",
    "POST /api/v1/covers/taste/retry",
    "POST /api/v1/covers/taste/rules",
    "POST /api/v1/covers/taste/suggestions/retry",
    "POST /api/v1/libraries/{connection}/{library}/identifier-previews",
    "POST /api/v1/operations/support/export",
    "POST /api/v1/review-preparation/first-boot/acknowledge",
    "POST /api/v1/review-preparation/{connection}/{library_name}/retry",
    "POST /api/v1/review-preparation/{connection}/{library_name}/scan",
    "PUT /api/v1/reviewer-access/anthropic",
    "PUT /api/v1/reviewer-access/openai",
    "PUT /api/v1/reviewer-access/openrouter",
}

# Values no field expects; each is put in one place of a request at a time.
_ODD: tuple[object, ...] = (
    None,
    True,
    0,
    -1,
    1.5,
    2**63,
    10**400,
    "",
    " ",
    "a\x00b",
    "\ud800",
    "\u202e",
    "e\u0301",
    "../../etc",
    "a" * 1_500,
    [],
    [None],
    {},
    {"extra": 1},
)
_IDENTITY = re.compile(r"([a-z_]+)_[0-9a-f]{64}")


def _resolved(schema: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        schema = _PUBLISHED["components"]["schemas"][name]
    return schema


def _branches(schema: dict[str, Any]) -> list[dict[str, Any]]:
    schema = _resolved(schema)
    options = schema.get("anyOf") or schema.get("oneOf")
    return [_resolved(option) for option in options] if options else [schema]


class _Requests:
    """Draws one wrong request at a time for an operation."""

    def __init__(self, operation: str, identities: dict[str, list[str]]) -> None:
        self.method, self.path = operation.split(" ", 1)
        self.published = _OPERATIONS[operation]
        self.random = random.Random(operation)
        self.identities = identities

    def _identity(self, name: str) -> str:
        """An identity the store holds, of this kind where it holds one, and
        otherwise one of another kind."""
        held = self.identities.get(name.removesuffix("_id"))
        if held is None or self.random.random() < 0.1:
            held = self.identities[self.random.choice(sorted(self.identities))]
        return self.random.choice(held)

    def example(self, schema: dict[str, Any], name: str = "") -> Any:
        """A value the schema admits, as far as its shape alone says."""
        schema = _branches(schema)[0]
        if "default" in schema:
            return schema["default"]
        if "const" in schema:
            return schema["const"]
        if "enum" in schema:
            return self.random.choice(schema["enum"])
        kind = schema.get("type")
        if kind == "object":
            return {
                key: self.example(value, key)
                for key, value in schema.get("properties", {}).items()
            }
        if kind == "array":
            count = max(1, schema.get("minItems", 0))
            return [self.example(schema.get("items", {}), name) for _ in range(count)]
        if kind == "integer":
            return max(1, schema.get("minimum", 1))
        if kind == "boolean":
            return True
        if match := re.match(r"\^([a-z_]*?)_?\[0-9a-f\]", schema.get("pattern", "")):
            return self._identity(match[1]) if match[1] else "0" * 64
        if name.endswith("_id") or name in self.identities:
            return self._identity(name)
        return "x" * max(1, schema.get("minLength", 1))

    def wrong(self, schema: dict[str, Any], value: Any, name: str = "") -> Any:
        """``value`` with one place changed."""
        schema = self.random.choice(_branches(schema))
        if type(value) is dict and value and self.random.random() < 0.8:
            key = self.random.choice(sorted(value))
            if self.random.random() < 0.15:
                return {k: v for k, v in value.items() if k != key}
            inner = schema.get("properties", {}).get(key, {})
            return {**value, key: self.wrong(inner, value[key], key)}
        if type(value) is list and value and self.random.random() < 0.6:
            if self.random.random() < 0.3:
                return value + value
            inner = schema.get("items", {})
            return [self.wrong(inner, value[0], name), *value[1:]]
        limits: list[object] = []
        if type(value) is str:
            limits = [value + "\n", value.upper(), value[:-1], self._identity(name)]
            if "maxLength" in schema:
                limits.append("a" * (min(schema["maxLength"], 1_500) + 1))
        if type(value) is int:
            limits = [value - 1, value + 1, schema.get("maximum", 100) + 1]
        return self.random.choice((*_ODD, *limits, *schema.get("enum", ())))

    def draw(self, body: Any) -> tuple[str, dict[str, Any]]:
        """The path and the other arguments of one request with one fault."""
        parameters = self.published.get("parameters", [])
        optional = [value["name"] for value in parameters if value["in"] == "query"]
        faulty = self.random.choice(optional) if optional else None
        values = {
            place: {
                item["name"]: self.example(item["schema"], item["name"])
                for item in parameters
                if item["in"] == place
                # The page leaves out what it has no value for.
                and (item.get("required") or item["name"] == faulty)
            }
            for place in ("path", "query", "header")
        }
        headers = {
            name: "synthetic-request-key" if name == "idempotency-key" else value
            for name, value in values["header"].items()
            if name not in {"x-csrf-token", "x-ml-build-identity"}
        }
        plain = type(body) is str
        sent = None if body is None else (body if plain else json.dumps(body)).encode()
        place = self.random.choice(
            ["none"]  # As the page would send it.
            + [name for name in ("path", "query") if values[name]]
            + ["header"] * bool(headers)
            + ["body"] * (4 * (body is not None))
        )
        if place in {"path", "query"}:
            item = self.random.choice(
                [value for value in parameters if value["name"] in values[place]]
            )
            name = item["name"]
            values[place][name] = self.wrong(item["schema"], values[place][name], name)
        elif place == "header":
            headers[self.random.choice(sorted(headers))] = self.random.choice(
                ("", "a", "a b" * 8, "a" * 129, "-1", "1.5", "9" * 400)
            )
        elif place == "body":
            media = self.published["requestBody"]["content"]
            schema = next(iter(media.values()))["schema"]
            wrong = self.wrong(schema, body)
            sent = (wrong if type(wrong) is str else json.dumps(wrong)).encode(
                "utf-8", "surrogatepass"
            )
        path = self.path
        for name, value in values["path"].items():
            path = path.replace("{" + name + "}", _text(value, empty="%00"))
        query = "&".join(
            f"{name}={_text(value)}"
            for name, value in values["query"].items()
            if value is not None
        )
        if sent is not None:
            headers["content-type"] = "text/plain" if plain else "application/json"
        return path + ("?" + query if query else ""), {
            "headers": headers,
            "content": sent,
        }


def _text(value: object, empty: str = "") -> str:
    text = value if type(value) is str else json.dumps(value)
    return quote(str(text).encode("utf-8", "surrogatepass"), safe="") or empty


class _Workspace:
    """The signed-in application over a store with history."""

    def __init__(
        self, client: TestClient, database: Path, token: str, store: OwnerStore
    ) -> None:
        self.client = client
        self.repository = store.repository
        self.case = store.case
        self.watch = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        self.headers = {
            "origin": _ORIGIN,
            "x-csrf-token": token,
            "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
        }

    def version(self) -> int:
        """A number that moves whenever another connection commits a change."""
        return int(self.watch.execute("PRAGMA data_version").fetchone()[0])

    def identities(self) -> dict[str, list[str]]:
        """Every identity in the store, by its kind."""
        found: dict[str, set[str]] = {}
        tables = self.watch.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        for (table,) in tables:
            for row in self.watch.execute(f'SELECT * FROM "{table}"'):
                for match in _IDENTITY.finditer(repr(row)):
                    found.setdefault(match[1], set()).add(match[0])
        target = self.case.target
        plans = self.watch.execute("SELECT plan_id FROM field_effects")
        found["plan"] = {str(row[0]) for row in plans}
        found["transition"] = found["policy_transition"]
        found["connection"] = {str(target["connection"])}
        found["library"] = found["library_name"] = {str(target["library"])}
        found["item"] = {str(target["item"])}
        found["destination"] = {"title", "genres", "authors"}
        return {kind: sorted(values) for kind, values in found.items()}

    def get(self, path: str) -> dict[str, Any]:
        return cast("dict[str, Any]", self.client.get(f"/api/v1/{path}").json())

    def body(self, operation: str) -> dict[str, Any] | str | None:
        """What the page sends for an operation whose schema cannot say."""
        kind = operation.split("/api/v1/")[1]
        if kind == "libraries/{connection}/{library}/identifier-previews":
            return f"item,isbn\n{self.case.target['item']},9780306406157\n"
        if kind == "library/find/searches":
            return {
                **{key: self.case.target[key] for key in ("connection", "library")},
                "item": self.case.target["item"],
                "provider": "open_library",
                "lane": "isbn",
                "isbn": "9780306406157",
            }
        if kind.startswith("reviewer-access/") and operation.startswith("PUT"):
            bodies: dict[str, dict[str, Any]] = {
                "selection": {"task": "description_rewrite", "engine": None},
                "openrouter": {
                    "task": "description_rewrite",
                    "api_key": "synthetic-key",
                    "model": "example/vision",
                },
            }
            chosen = bodies.get(kind.rsplit("/", 1)[-1], {"api_key": "synthetic-key"})
            revision = self.get("reviewer-access")["revision"]
            return {"expected_revision": revision, **chosen}
        if kind == "review-cases/{review_case_id}/decisions":
            detail = self.get(f"review-cases/{self.case.review_case_id}")
            field = next(v for v in detail["fields"] if v["destination"] == "genres")
            return {
                "destination": "genres",
                "outcome": "owner_entered",
                "proposal_id": field["proposal_id"],
                "selected_value": {"kind": "list", "value": ["Drama", "Mystery"]},
                "target_fingerprint": field["target_fingerprint"],
                "offered_alternatives_digest": field["offer_digest"],
            }
        if kind.startswith("metadata-policy/"):
            state = self.get("metadata-policy/state")
            if kind == "metadata-policy/activate":
                return {
                    "policy_id": state["policy_id"],
                    "expected_active_policy_id": state["policy_id"],
                    "expected_active_generation": 1,
                }
            if kind.rsplit("/", 1)[-1] in {"drafts", "preview", "validate"}:
                profile = state["profile"]
                return {
                    "name": "Synthetic policy",
                    "options": profile["options"],
                    "destinations": profile["destinations"],
                }
        if kind == "settings":
            document = self.get("settings")["document"]
            revision = document["revision"]
            return {
                "expected_revision": revision,
                "document": {**document, "revision": revision + 1},
            }
        return None


def _unreachable(*_arguments: object) -> Any:
    raise OpenRouterReviewerError("unreachable")


def _not_running(*_arguments: object) -> Any:
    raise RuntimeError("no preparation runs here")


def _never(*_arguments: object, **_named: object) -> Any:
    raise AssertionError("these tests reach no other service")


class _NoSources:
    """The served library with no metadata source configured."""

    limits = SimpleNamespace(timeout_seconds=30)

    def select(self, connection: str, library: str) -> tuple[Any, ...]:
        selected = LibraryConfiguration(
            library, connection, f"{library}-id", "book", None, ()
        )
        return None, selected, None, ()


def _store(root: Path) -> OwnerStore:
    """A work written once, read again as a new case, and answered again."""
    report = genre_report(current=("Drama", "Mystery"))
    store = OwnerStore(root, report)
    genres = {"kind": "list", "value": ["Drama"]}
    store.write(store.decide("owner_entered", genres, destination="genres"))
    store.publish(rewritten(report, genres=("Drama",)))
    store.decide("owner_entered", {"kind": "text", "value": "The Silent Orchard"})
    target = store.case.target
    settings = OwnerSettingsDocument.model_validate(
        {
            "schema_version": OWNER_SETTINGS_SCHEMA,
            "revision": 1,
            "connections": [
                {"name": target["connection"], "endpoint": "https://library.invalid"}
            ],
            "libraries": [
                {
                    "name": target["library"],
                    "connection": target["connection"],
                    "library_id": "library-1",
                    "media_kind": "ebook",
                }
            ],
        }
    )
    connection = store.repository._connection
    connection.execute(
        "INSERT INTO owner_settings VALUES(1,?,?)",
        (1, _canonical_json(settings.model_dump())),
    )
    connection.executemany(
        "INSERT INTO owner_setting_secrets VALUES(?,?)",
        (
            (f"connection.{target['connection']}.key", "synthetic-key"),
            ("owner.password.verifier", "$argon2id$synthetic"),
        ),
    )
    connection.commit()
    return store


@contextmanager
def _workspace(root: Path) -> Iterator[_Workspace]:
    store = _store(root)
    repository, target = store.repository, store.case.target
    served = (str(target["connection"]), str(target["library"]))
    password = root / "owner.hash"
    password.write_text(PasswordHasher().hash(_PASSWORD), encoding="utf-8")
    password.chmod(0o600)
    authority = PersistedFieldEffectAuthority(repository)
    preparation = idle_preparation(*served)
    preparation.retry = _not_running
    app = create_transport_test_app(
        repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin=_ORIGIN,
            owner_password_hash_file=str(password),
        ),
        clock=lambda: _NOW,
        policy_libraries=((served[1], None),),
        review_preparation=preparation,
        field_application=ContinuousGuardedApplication(
            repository,
            {served: store.service},
            {served: FakeCapabilityObserver(CAPABILITY)},
            authority,
            (served,),
            lambda: _NOW,
            lambda *_: None,
        ),
        activity_projection=ContinuousGuardedApplication(
            repository,
            {},
            {},
            authority,
            (served,),
            lambda: _NOW,
            lambda *_: None,
            activity_only=True,
        ),
        settings=OwnerSettingsOperations(repository.owner_settings_store()),
        reviewer_access=ReviewerAccessOperations(
            repository.reviewer_access_store(), openrouter_factory=_unreachable
        ),
        owner_search=OwnerSearchService(
            configuration=cast(Any, _NoSources()),
            works=repository,
            adapter=_never,
            pacers={},
            throttling=lambda: {"entries": []},
            fetch_preview=_never,
            clock=lambda: _NOW,
            monotonic=lambda: float(_NOW),
        ),
    )
    # Entered as no lifespan, so nothing works in the background and every
    # change to the store is the request's own.
    client = TestClient(app, base_url=_ORIGIN, raise_server_exceptions=False)
    try:
        login = client.post(
            "/api/v1/session/login",
            json={"password": _PASSWORD},
            headers={"origin": _ORIGIN},
        )
        assert login.status_code == 200, login.text
        yield _Workspace(
            client, root / "owner.sqlite", login.json()["csrf_token"], store
        )
    finally:
        client.close()
        store.close()


def _faults(workspace: _Workspace, operation: str) -> Iterator[str]:
    """Send one operation its requests and say what is wrong with an answer."""
    requests = _Requests(operation, workspace.identities())
    content = requests.published.get("requestBody", {}).get("content", {})
    schema = next(iter(content.values()))["schema"] if content else None
    excused = 503 if operation in _NOT_SERVED else None
    for _ in range(_REQUESTS):
        body = None
        if schema is not None:
            body = workspace.body(operation) or requests.example(schema)
        path, sent = requests.draw(body)
        before = workspace.version()
        answer = workspace.client.request(
            requests.method,
            path,
            headers={**workspace.headers, **sent["headers"]},
            content=sent["content"],
        )
        # Anything written after this would be reported saved and then lost.
        assert not workspace.repository._connection.in_transaction, path
        changed = workspace.version() != before
        status = answer.status_code
        if status < 400:
            continue
        said = f"{requests.method} {path} {sent} {status} {answer.text[:80]}"
        if changed:
            yield f"changed the store: {said}"
        if answer.text == _NO_ROUTE:
            continue  # The fault made the path another one.
        if status in {401, 403}:
            yield f"refused for who asked: {said}"
        elif status >= 500 and status != excused:
            yield f"server error: {said}"
        elif str(status) not in requests.published["responses"] and status != 500:
            yield f"status not published: {said}"
        elif status != 500 and set(answer.json()) != {"error", "schema_version"}:
            yield f"not the published error: {said}"


def test_no_bad_request_is_a_server_error_or_half_saved(tmp_path: Path) -> None:
    assert set(_OPERATIONS) >= _NOT_SENT | _NOT_SERVED
    with _workspace(tmp_path) as workspace:
        faults = [
            fault
            for operation in sorted(set(_OPERATIONS) - _NOT_SENT)
            for fault in _faults(workspace, operation)
        ]
    assert faults == []


def _gone(kind: str) -> str:
    return f"{kind}_{'0' * 64}"


def test_a_request_its_state_refuses_is_not_answered_as_a_fault(
    tmp_path: Path,
) -> None:
    """Each names something gone, malformed or not ready, so sending it again
    cannot succeed: 404, 409 or 422, not the 503 of a fault (#2579)."""
    with _workspace(tmp_path) as workspace:
        state = workspace.get("metadata-policy/state")
        case = f"review-cases/{workspace.case.review_case_id}/fields"
        library = str(workspace.case.target["library"])
        grant = [{"library": library, "destinations": ["title"]}]
        activation = {
            "policy_id": _gone("policy"),
            "expected_active_policy_id": state["policy_id"],
            "expected_active_generation": 1,
        }
        suspension = {"reason": "synthetic", "category": "\ud800"}
        transition = _gone("policy_transition")
        sent: tuple[tuple[str, object, int, str], ...] = (
            (
                f"metadata-policy/transitions/{transition}/acknowledge",
                None,
                409,
                "policy_transition_is_stale",
            ),
            ("metadata-policy/activate", activation, 404, "policy_draft_is_not_found"),
            ("metadata-policy/automatic-safety/suspend", suspension, 422, "request"),
            (f"{case}/publisher/return-to-automatic", None, 409, "manual_hold"),
        )
        for path, body, status, code in sent:
            before = workspace.version()
            answer = workspace.client.post(
                f"/api/v1/{path}",
                headers={**workspace.headers, "content-type": "application/json"},
                content=None if body is None else json.dumps(body).encode(),
            )
            assert (answer.status_code, answer.json()["error"]["code"]) == (
                status,
                code,
            ), path
            assert workspace.version() == before, path

        # Every decision in this store is written, so nothing is prepared.
        repository = workspace.repository
        repository.field_effect_backup_ready = lambda **_named: True  # type: ignore[method-assign]
        repository.pending_field_effect_decision_counts = lambda: ()  # type: ignore[method-assign]
        before = workspace.version()
        answer = workspace.client.post(
            "/api/v1/activity/consent",
            headers=workspace.headers,
            json={"grants": grant},
        )
        assert (answer.status_code, answer.json()["error"]["code"]) == (
            409,
            "not_ready",
        ), answer.text
        assert workspace.version() == before


def _at(operation: str) -> tuple[str, str]:
    """An operation's method and its path with a name in each place."""
    method, path = operation.split(" ", 1)
    return method, re.sub(r"\{[a-z_]+\}", "x", path)


@pytest.mark.parametrize("body", (b'{"a": "\xff"}', b"1" * 1_900 * 3))
def test_a_body_that_cannot_be_read_answers_in_the_published_form(
    tmp_path: Path, body: bytes
) -> None:
    """Neither text that is not UTF-8 nor a number too long to read is JSON, and
    each is refused as every other request is (#2580)."""
    with _workspace(tmp_path) as workspace:
        read = 0
        for operation, published in sorted(_OPERATIONS.items()):
            content = published.get("requestBody", {}).get("content", {})
            if "application/json" not in content or operation in _NOT_SENT:
                continue
            method, path = _at(operation)
            answer = workspace.client.request(
                method,
                path,
                headers={**workspace.headers, "content-type": "application/json"},
                content=body,
            )
            if answer.status_code == 413:
                continue  # Over this operation's own bound.
            assert (answer.status_code, answer.json()) == (
                400,
                {"error": {"code": "request"}, "schema_version": "review-error-v1"},
            ), operation
            assert "400" in published["responses"], operation
            read += 1
        assert read


def test_every_answer_of_the_trust_boundary_is_published(tmp_path: Path) -> None:
    """The boundary answers before a route does, so each operation publishes
    what it can say there (#2580)."""
    missing = []
    with _workspace(tmp_path) as workspace:
        stranger = {**workspace.headers, "origin": "https://other.test"}
        for operation, published in sorted(_OPERATIONS.items()):
            method, path = _at(operation)
            asked: list[tuple[int, dict[str, str], bytes | None]] = [
                (400, {**workspace.headers, "host": "other.test"}, None)
            ]
            if method != "GET":
                asked += [
                    (403, stranger, None),
                    (413, workspace.headers, b" " * 2_000_000),
                ]
            for status, headers, content in asked:
                answer = workspace.client.request(
                    method, path, headers=headers, content=content
                )
                assert answer.status_code == status, (operation, answer.text)
                assert set(answer.json()) == {"error", "schema_version"}, operation
                if str(status) not in published["responses"]:
                    missing.append(f"{operation} {status}")
        workspace.client.cookies.clear()
        for operation, published in sorted(_OPERATIONS.items()):
            if operation == "POST /api/v1/session/login":
                continue  # The one that needs no session.
            method, path = _at(operation)
            answer = workspace.client.request(method, path, headers=workspace.headers)
            # Some routes read their arguments before their session.
            status = answer.status_code
            assert status in {401, 422}, (operation, answer.text)
            if str(status) not in published["responses"]:
                missing.append(f"{operation} {status}")
    assert missing == []
