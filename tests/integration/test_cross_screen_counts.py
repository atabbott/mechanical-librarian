"""Two screens never count the same thing differently (status-truth, st-server).

One synthetic store, read through every surface that counts the same works:
Library's page counts (`/api/v1/library`), Library progress
(`/api/v1/library/progress`, also Activity's Library progress card and the
Attention rail's count line), the Attention queue (`/api/v1/attention`), the
signed-in status (`/api/v1/operations/status`), the anonymous owner word
(`/health/owner`), the support bundle (`/api/v1/operations/support/export`)
and Activity's stopped-change count (`owner_action_required`).

Each test builds one store state and asserts that every surface showing the
same count shows the same number.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from mechanical_librarian.adapters.operational_evidence import (
    LocalTimingStore,
    SupportBundle,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.application import operations
from mechanical_librarian.application.configuration import ReviewWebConfiguration
from mechanical_librarian.application.operations import (
    OperationalStatus,
    support_preparation_incidents,
)
from mechanical_librarian.application.review_pipeline import ReviewPreparationSupervisor
from mechanical_librarian.domain.field_effect import FIELD_EFFECT_RETRY_ROUNDS
from tests.support.field_effects import (
    _current_case,
    _EffectEnvironment,
    _plan,
    _stop_rounds,
)
from tests.support.field_effects import effects as effects  # noqa: F401
from tests.support.preparation_pipeline import PRODUCER, entry
from tests.support.prepared_library import Library
from tests.support.prepared_library import (
    preview_library as preview_library,  # noqa: F401
)
from tests.unit.review_app_fixture import (
    TEST_REACT_BUILD_IDENTITY,
    create_transport_test_app,
)

_ORIGIN = "https://review.test"
_PASSWORD = "correct horse"
_LENSES = (
    "needs_attention",
    "no_attention_needed",
    "not_matched",
    "preparation_failed",
)


def _fail(
    repository: SQLiteMetadataReportRepository,
    library: str,
    item: str,
    code: str,
    at: int,
) -> None:
    """Discover one book of `library` and fail its extraction with `code`.

    `transient` is tried again by itself; `configuration` waits for the
    owner's Scan now (#2198)."""
    repository.request_review_scan("primary", library, library, PRODUCER, at)
    discovery = repository.claim_review_pipeline_action(at + 1)
    assert discovery is not None
    book = replace(entry(item, f"{at:064x}"), library=library, library_id=library)
    repository.complete_review_discovery(discovery, 1, "a" * 64, (book,), at + 2)
    action = repository.claim_review_pipeline_action(at + 3)
    assert action is not None
    repository.fail_review_pipeline_action(action, code, False, at + 4)


def _support(repository: SQLiteMetadataReportRepository) -> SupportBundle:
    """The served bundle's preparation section, as
    `bootstrap/composition.py` composes it (`support_bundle`, the
    `operational_incidents` producer): read with no configured libraries."""
    return SupportBundle(
        (
            (
                "operational_incidents",
                lambda: support_preparation_incidents(
                    repository.operational_snapshot(), ()
                ),
            ),
        )
    )


class _Preparation:
    """The preparation supervisor's read side over the real store, for the
    configured `libraries`: what `/api/v1/review-preparation` and status's
    configured-library filter read. It runs no worker, so the test drives
    the store itself."""

    recovery_required = False
    recovery_incidents = ()

    def __init__(
        self,
        repository: SQLiteMetadataReportRepository,
        libraries: tuple[tuple[str, str], ...],
    ) -> None:
        self._repository = repository
        self.libraries = tuple(
            (connection, library, library) for connection, library in sorted(libraries)
        )

    def status(self):  # noqa: ANN201 - the supervisor's own return type
        return self._repository.review_pipeline_status(
            tuple((connection, library) for connection, library, _ in self.libraries)
        )

    def paused(self) -> bool:
        return self._repository.review_pipeline_paused()

    def connection_conditions(self):  # noqa: ANN201
        return self._repository.target_connection_conditions()

    def next_scan_at(self, *_: object) -> None:
        return None

    def next_connection_check_at(self, *_: object) -> None:
        return None

    def attach_updates(self, *_: object) -> None: ...
    def start(self) -> None: ...
    def start_dormant(self) -> None: ...
    def admit(self) -> None: ...
    def suspend_admission(self) -> None: ...
    def resume_admission(self) -> None: ...
    def begin_drain(self) -> None: ...
    def stop(self, *_: object) -> None: ...
    def wait_for_drain(self, *_: object) -> None: ...


@contextmanager
def _served(
    repository: SQLiteMetadataReportRepository,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    libraries: tuple[tuple[str, str], ...] | None = None,
) -> Iterator[TestClient]:
    """A signed-in client over the real store and the composed application.
    With `libraries`, those are the configured ones, as Settings names them."""
    monkeypatch.setattr(operations, "OWNER_WORD_REFRESH_SECONDS", 0.02)
    os.chmod(root, 0o700)
    password = root / "owner.hash"
    password.write_text(PasswordHasher().hash(_PASSWORD), encoding="utf-8")
    password.chmod(0o600)
    app = create_transport_test_app(
        repository,
        ReviewWebConfiguration(
            tls_certificate_file="/synthetic/review.crt",
            tls_private_key_file="/synthetic/review.key",
            canonical_origin=_ORIGIN,
            owner_password_hash_file=str(password),
            session_lifetime_seconds=600,
        ),
        clock=lambda: 5_000,
        operational_timings=LocalTimingStore(root / "timings.json"),
        operational_support=_support(repository),
        review_preparation=None
        if libraries is None
        else cast("ReviewPreparationSupervisor", _Preparation(repository, libraries)),
    )
    with TestClient(app, base_url=_ORIGIN) as client:
        login = client.post(
            "/api/v1/session/login",
            json={"password": _PASSWORD},
            headers={"Origin": _ORIGIN},
        )
        assert login.status_code == 200, login.text
        client.headers["x-ml-build-identity"] = TEST_REACT_BUILD_IDENTITY
        client.headers["Origin"] = _ORIGIN
        client.headers["X-CSRF-Token"] = login.json()["csrf_token"]
        yield client


def _get(client: TestClient, path: str, **params: str | int) -> dict[str, object]:
    answer = client.get(path, params=params)
    assert answer.status_code == 200, answer.text
    return cast("dict[str, object]", answer.json())


def _word(client: TestClient, expected: str) -> str:
    """The owner word once its background refresh has had time to reach
    `expected` (as `tests/integration/test_owner_health.py` reads it)."""
    deadline = time.monotonic() + 10
    answer = client.get("/health/owner")
    while answer.text != expected + "\n" and time.monotonic() < deadline:
        time.sleep(0.02)
        answer = client.get("/health/owner")
    return answer.text.removesuffix("\n")


def _preparation_references(incidents: object) -> list[str]:
    return sorted(
        str(item["diagnostic_reference"])
        for item in cast("list[dict[str, object]]", incidents)
        if item.get("cause", "preparation_failure") == "preparation_failure"
        and item.get("diagnostic_reference") is not None
    )


def _status(
    repository: SQLiteMetadataReportRepository,
    configured: list[tuple[str, str]] | None,
) -> OperationalStatus:
    """Status and the owner word as `compose_review_application` wires them
    for these configured libraries (`configured_libraries`, `owner_stops`)."""
    status = OperationalStatus(
        snapshot=lambda: repository.operational_snapshot(configured),
        timings=Mock(list=lambda: ()),
        owner_stops=lambda: repository.owner_stop_snapshot(configured),
    )
    status.start()
    return status


# --- Equalities that hold today -------------------------------------------


def test_library_progress_attention_and_rail_count_the_same_works(
    preview_library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One work with two fields to decide in `ebooks`, a book that failed
    for a temporary reason in `fiction` and one refused on a setting in
    `history`. Library's line ("{clear} of {all} works settled · {n} need
    you · {f} could not finish"), the rail's "{n} need a decision", Activity's
    Library progress card, the Attention queue and each lens agree."""
    repository = preview_library.root
    _fail(repository, "fiction", "fiction-book", "transient", 1_000)
    _fail(repository, "history", "history-book", "configuration", 2_000)
    with _served(repository, tmp_path, monkeypatch) as client:
        page = _get(client, "/api/v1/library", lens="all", limit=50)
        progress = _get(client, "/api/v1/library/progress")
        attention = _get(client, "/api/v1/attention", limit=50)
        lenses = {
            lens: _get(client, "/api/v1/library", lens=lens, limit=50)
            for lens in _LENSES
        }
        details = {
            str(item["review_case_id"]): _get(
                client, f"/api/v1/review-cases/{item['review_case_id']}"
            )
            for item in cast("list[dict[str, object]]", attention["items"])
        }
    counts = cast("dict[str, int]", page["counts"])
    totals = cast("dict[str, int]", progress["totals"])
    libraries = cast("list[dict[str, object]]", progress["libraries"])
    fields = cast("list[dict[str, object]]", progress["fields"])
    items = cast("list[dict[str, object]]", attention["items"])
    rows = cast("list[dict[str, object]]", page["items"])

    # Library's page and Library progress: one candidate relation (#1335).
    assert counts == totals
    assert counts["all"] == 3
    assert counts["needs_attention"] == 1
    assert counts["preparation_failed"] == 2
    # Every lens's own page holds as many works as its count says.
    for lens, read in lenses.items():
        assert len(cast("list[object]", read["items"])) == counts[lens], lens
        assert read["counts"] == counts, lens
    # The four lenses partition All, so "{clear} of {all} settled" adds up.
    assert sum(counts[lens] for lens in _LENSES) == counts["all"]
    # Per library, the rows add up to the totals.
    for key in counts:
        assert (
            sum(cast("dict[str, int]", row["counts"])[key] for row in libraries)
            == counts[key]
        )
    # Attention lists fields; its works are Library's "need you" works.
    assert len({item["review_case_id"] for item in items}) == counts["needs_attention"]
    # "Fields that need you" on Activity sums to Attention's total.
    assert sum(cast("int", field["need_you"]) for field in fields) == attention["total"]
    assert attention["total"] == len(items) == 2
    # A Library row's "{n} fields need attention" is the rail's "{n} fields".
    by_case = {item["review_case_id"]: item["work_attention_count"] for item in items}
    for row in rows:
        if row.get("review_case_id") in by_case:
            assert row["attention_count"] == by_case[row["review_case_id"]]
    # The work page's "Needs you" counts the case's fields that need the
    # owner (Python classification, `review_web.py`), the same fields.
    for case_id, detail in details.items():
        needing = [
            str(field["destination"])
            for field in cast("list[dict[str, object]]", detail["fields"])
            if field["needs_attention"]
        ]
        assert len(needing) == by_case[case_id]
        assert sorted(needing) == sorted(
            str(item["destination"])
            for item in items
            if item["review_case_id"] == case_id
        )


def test_failed_books_agree_between_library_status_word_and_bundle(
    preview_library: Library, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With every library configured, Library's "{f} could not finish", the
    signed-in status's preparation incidents and the support bundle's list
    name the same books, and the owner word says one waits on the owner."""
    repository = preview_library.root
    _fail(repository, "fiction", "fiction-book", "transient", 1_000)
    _fail(repository, "history", "history-book", "configuration", 2_000)
    with _served(repository, tmp_path, monkeypatch) as client:
        counts = cast(
            "dict[str, int]", _get(client, "/api/v1/library", lens="all")["counts"]
        )
        status = _get(client, "/api/v1/operations/status")
        exported = client.post("/api/v1/operations/support/export")
        assert exported.status_code == 200, exported.text
        word = _word(client, "needs_owner")
    bundle = json.loads(exported.content)["sections"]["operational_incidents"]
    in_status = _preparation_references(status["incidents"])
    assert counts["preparation_failed"] == len(in_status) == 2
    assert _preparation_references(bundle["incidents"]) == in_status
    summary = cast("dict[str, object]", status["summary"])
    # The refused book waits on the owner; the temporary one retries itself.
    assert summary["needs_owner"] is True
    assert word == "needs_owner"
    assert summary["automatic_recovery"] == 1


def test_a_stopped_write_counts_in_activity_status_and_the_word(
    effects: _EffectEnvironment,
) -> None:
    """A write tried every round waits on the owner (#2245): Activity's
    "A stopped change needs you", status's write_stopped and the owner word
    agree while its library is configured."""
    exhausted = _plan(effects, destination="language", suffix="f")
    _current_case(effects, exhausted)
    _stop_rounds(effects, exhausted, "retry_exhausted", FIELD_EFFECT_RETRY_ROUNDS)
    repository = effects.repository
    activity = repository.field_effect_activity_data(1, include_events=False)
    status = _status(repository, [("primary", "books")])
    incidents = cast("list[dict[str, object]]", status.status()["incidents"])
    stopped = [item for item in incidents if item["cause"] == "write_stopped"]
    assert activity["owner_action_required"] == 1
    assert len(stopped) == 1
    assert status.owner_word() == "needs_owner"


# --- Disagreements found on 25 December 2026 (each fails today) -----------
