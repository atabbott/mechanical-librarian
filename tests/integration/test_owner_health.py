"""The anonymous owner word over the real store and composition (#2208).

`/health/owner` answers from the word the composed background refresh reads
under admission and the gate: a book whose refused setting waits for Scan now
answers `needs_owner`, Scan now answers `ok`, and a book tried again by itself
never asks for the owner.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from mechanical_librarian.adapters.operational_evidence import LocalTimingStore
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application import operations
from mechanical_librarian.application.configuration import ReviewWebConfiguration
from mechanical_librarian.application.review_application import ReviewApplication
from mechanical_librarian.domain.preparation_presentation import PreparationTrigger
from tests.support.preparation_pipeline import PRODUCER, entry
from tests.unit.review_app_fixture import create_transport_test_app


@pytest.fixture
def served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, ReviewApplication, SQLiteMetadataReportRepository]]:
    # The composed refresher, a little faster than once a minute.
    monkeypatch.setattr(operations, "OWNER_WORD_REFRESH_SECONDS", 0.02)
    os.chmod(tmp_path, 0o700)
    hash_path = tmp_path / "owner.hash"
    hash_path.write_text(PasswordHasher().hash("correct horse"), encoding="utf-8")
    os.chmod(hash_path, 0o600)
    repository = open_repository(tmp_path / "review.sqlite", cross_thread=True)
    app = create_transport_test_app(
        repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin="https://review.test",
            owner_password_hash_file=str(hash_path),
            session_lifetime_seconds=600,
        ),
        clock=lambda: 100,
        close_repository=True,
        operational_timings=LocalTimingStore(tmp_path / "timings.json"),
    )
    with TestClient(app, base_url="https://review.test") as client:
        yield client, cast(ReviewApplication, app.state.review_application), repository


def _fail(
    application: ReviewApplication,
    repository: SQLiteMetadataReportRepository,
    library: str,
    code: str,
    at: int,
) -> None:
    """Prepare one book of `library` and fail it with `code`."""

    def prepare() -> None:
        repository.request_review_scan("primary", library, library, PRODUCER, at)
        discovery = repository.claim_review_pipeline_action(at + 1)
        assert discovery is not None
        book = replace(entry("book", "1" * 64), library=library, library_id=library)
        repository.complete_review_discovery(discovery, 1, "a" * 64, (book,), at + 2)
        action = repository.claim_review_pipeline_action(at + 3)
        assert action is not None
        repository.fail_review_pipeline_action(action, code, False, at + 4)

    application.serialized(prepare)


def _word(client: TestClient, expected: str) -> str:
    """The word once the refresh has had time to reach `expected`."""
    deadline = time.monotonic() + 10
    answer = client.get("/health/owner")
    while answer.text != expected + "\n" and time.monotonic() < deadline:
        time.sleep(0.02)
        answer = client.get("/health/owner")
    assert answer.status_code == (200 if answer.text == "ok\n" else 503)
    return answer.text.removesuffix("\n")


def test_a_refused_setting_waits_on_the_owner_until_scan_now(
    served: tuple[TestClient, ReviewApplication, SQLiteMetadataReportRepository],
) -> None:
    client, application, repository = served
    assert _word(client, "ok") == "ok"
    # A transient failure is tried again after its backoff.
    _fail(application, repository, "fiction", "transient", 10)
    assert application.serialized(
        lambda: repository._connection.execute(
            "SELECT failure_code,failed_retry_at IS NOT NULL "
            "FROM review_preparation_work"
        ).fetchall()
    ) == [("transient", 1)]
    time.sleep(0.2)
    assert _word(client, "ok") == "ok"
    # A refused setting is not tried again until the owner acts.
    _fail(application, repository, "nonfiction", "configuration", 20)
    assert _word(client, "needs_owner") == "needs_owner"
    status = application.operations_status()
    assert cast("dict[str, object]", status["summary"])["needs_owner"] is True
    # Scan now makes the book due again: nothing waits on the owner.
    application.serialized(
        lambda: repository.request_review_scan(
            "primary",
            "nonfiction",
            "nonfiction",
            PRODUCER,
            30,
            trigger=PreparationTrigger.MANUAL_SCAN,
        )
    )
    assert _word(client, "ok") == "ok"
    assert (
        cast("dict[str, object]", application.operations_status()["summary"])[
            "needs_owner"
        ]
        is False
    )
