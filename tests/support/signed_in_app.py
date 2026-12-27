"""One signed-in client of the real review application over a real repository."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.application.configuration import ReviewWebConfiguration
from mechanical_librarian.application.reviewer_access import ReviewerAccessOperations
from tests.unit.review_app_fixture import (
    TEST_REACT_BUILD_IDENTITY,
    create_transport_test_app,
)

ORIGIN = "https://review.test"
NOW = 1_000


@dataclass
class _Live:
    """One signed-in client over a real repository, and its random ids."""

    client: TestClient
    headers: dict[str, str]
    repository: SQLiteMetadataReportRepository
    access: ReviewerAccessOperations | None

    def call(
        self, method: str, path: str, body: object = None, **headers: str
    ) -> tuple[str, str, int, object]:
        response = self.client.request(
            method,
            path,
            headers={**self.headers, **headers},
            json=body,
        )
        assert 200 <= response.status_code < 300, response.text
        return method, path, response.status_code, response.json()

    def placeholders(self) -> dict[str, str]:
        """Each random identity, oldest first, mapped from its placeholder."""
        rows = (
            (
                "description_attempt_",
                32,
                "SELECT attempt_id FROM description_advice_attempts ORDER BY rowid",
            ),
            (
                "description_candidate_",
                64,
                "SELECT candidate_id FROM description_advice_candidates ORDER BY rowid",
            ),
        )
        found: dict[str, str] = {}
        for prefix, width, statement in rows:
            for index, (value,) in enumerate(
                self.repository._connection.execute(statement).fetchall(), start=1
            ):
                found[prefix + format(index, f"0{width}x")] = value
        # An authored decision's identity binds the random candidate it chose.
        for index, (value,) in enumerate(
            self.repository._connection.execute(
                "SELECT decision_id FROM owner_authored_descriptions UNION ALL "
                "SELECT decision_id FROM automatic_description_decisions"
            ).fetchall(),
            start=1,
        ):
            origin = value[: value.index("_decision_")]
            found[f"{origin}_decision_{index:064x}"] = value
        return found


@contextmanager
def _signed_in(
    root: Path,
    repository: SQLiteMetadataReportRepository,
    access: ReviewerAccessOperations | None = None,
    **composition: Any,
) -> Iterator[_Live]:
    password = root / "owner.hash"
    password.write_text(PasswordHasher().hash("correct horse"), encoding="utf-8")
    os.chmod(password, 0o600)
    app = create_transport_test_app(
        repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin=ORIGIN,
            owner_password_hash_file=str(password),
            session_lifetime_seconds=600,
        ),
        clock=lambda: NOW,
        reviewer_access=access,
        **composition,
    )
    with TestClient(app, base_url=ORIGIN) as client:
        login = client.post(
            "/api/v1/session/login",
            json={"password": "correct horse"},
            headers={"Origin": ORIGIN},
        )
        assert login.status_code == 200, login.text
        yield _Live(
            client,
            {
                "Origin": ORIGIN,
                "X-CSRF-Token": login.json()["csrf_token"],
                "x-ml-build-identity": TEST_REACT_BUILD_IDENTITY,
            },
            repository,
            access,
        )
