"""A signed-in client for the pictures of earlier cover choices."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from mechanical_librarian.application.configuration import ReviewWebConfiguration
from tests.support import carried_cover_choices as covers
from tests.unit.review_app_fixture import (
    TEST_REACT_BUILD_IDENTITY,
    create_transport_test_app,
)

_ORIGIN = "https://review.test"


_PASSWORD = "correct horse"


@contextmanager
def _client(upgraded: covers._Upgraded, root: Path) -> Iterator[TestClient]:
    password = root / "owner.hash"
    password.write_text(PasswordHasher().hash(_PASSWORD), encoding="utf-8")
    password.chmod(0o600)
    app = create_transport_test_app(
        upgraded.later.repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin=_ORIGIN,
            owner_password_hash_file=str(password),
        ),
        cover_considerations=upgraded.service,
    )
    with TestClient(app, base_url=_ORIGIN) as client:
        login = client.post(
            "/api/v1/session/login",
            json={"password": _PASSWORD},
            headers={"Origin": _ORIGIN},
        )
        assert login.status_code == 200, login.text
        client.headers["x-ml-build-identity"] = TEST_REACT_BUILD_IDENTITY
        yield client


def _assert_not_found(response: Any) -> None:
    assert response.status_code == 404, response.text
    assert response.json() == {
        "error": {"code": "not_found"},
        "schema_version": "review-error-v1",
    }
    assert response.headers["content-type"].startswith("application/json")
