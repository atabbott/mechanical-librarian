"""Screens that show the same count show the same number (#2563).

Each test builds one synthetic store state and reads it over HTTP through the
composed application: Library's page counts (`/api/v1/library`), Library
progress (`/api/v1/library/progress`, also Activity's Library progress card and
the Attention rail's count line), the Attention queue (`/api/v1/attention`),
the signed-in status (`/api/v1/operations/status`), the anonymous owner word
(`/health/owner`), the support bundle's preparation section
(`/api/v1/operations/support/export`) and Activity (`/api/v1/activity`).
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import cast

from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.operational_evidence import (
    LocalTimingStore,
    SupportBundle,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.application.configuration import ReviewWebConfiguration
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.operations import support_preparation_incidents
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
from tests.support.prepared_library import Library, current_proposal
from tests.support.prepared_library import (
    preview_library as preview_library,  # noqa: F401
)
from tests.support.proposal_evidence import _report, consensus_provider_title
from tests.support.review_cases import _at
from tests.support.review_cases import _report as _unmatched_report
from tests.support.review_web_doubles import idle_preparation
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
    """The bundle's preparation section, built as `bootstrap/composition.py`
    builds its `operational_incidents` producer, with no configured libraries
    and no recovery incidents."""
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
    """The preparation supervisor's read side over the real store, for one
    configured library: what `/api/v1/review-preparation` reads. It runs no
    worker, so the test drives the store itself."""

    recovery_required = False
    recovery_incidents = ()

    def __init__(
        self, repository: SQLiteMetadataReportRepository, configured: tuple[str, str]
    ) -> None:
        self._repository = repository
        self.libraries = ((*configured, configured[1]),)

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
    configured: tuple[str, str] | None = None,
    *,
    reading: bool = False,
) -> Iterator[TestClient]:
    """A signed-in client over the real store and the composed application.
    With `configured`, that (connection, library) is the one library Settings
    names, and Activity reads through its activity projection. With
    `reading`, preparation reads that library from the store."""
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
        if configured is None
        else cast("ReviewPreparationSupervisor", _Preparation(repository, configured))
        if reading
        else idle_preparation(*configured),
        activity_projection=None
        if configured is None
        else ContinuousGuardedApplication(
            repository,
            {},
            {},
            PersistedFieldEffectAuthority(repository),
            (configured,),
            lambda: 5_000,
            lambda *_: None,
            activity_only=True,
        ),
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


def _preparation_references(incidents: object) -> list[str]:
    return sorted(
        str(item["diagnostic_reference"])
        for item in cast("list[dict[str, object]]", incidents)
        if item.get("cause", "preparation_failure") == "preparation_failure"
        and item.get("diagnostic_reference") is not None
    )


def test_library_progress_attention_and_rail_count_the_same_works(
    preview_library: Library, tmp_path: Path
) -> None:
    """In `ebooks` one work with two fields to decide, one a provider matched
    with nothing to decide and one no provider matched; a book that failed
    for a temporary reason in `fiction` and one refused on a setting in
    `history`. Library's line ("{clear} of {all} works settled · {n} need
    you · {f} could not finish"), the rail's "{n} need a decision", Activity's
    Library progress card, the Attention queue and each lens agree."""
    repository = preview_library.root
    for report in (
        _at(
            _report(
                providers=(consensus_provider_title("hardcover", "Current title"),)
            ),
            "ebooks",
            "settled",
        ),
        _at(
            _unmatched_report("Unmatched", "c", "d", actionable=False),
            "ebooks",
            "unmatched",
        ),
    ):
        repository.publish(report, lambda: True)
        proposal = current_proposal(repository, report)
        repository.publish_proposal(proposal)
        repository.admit_review_case(proposal)
    _fail(repository, "fiction", "fiction-book", "transient", 1_000)
    _fail(repository, "history", "history-book", "configuration", 2_000)
    with _served(repository, tmp_path) as client:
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
    assert counts["all"] == 5
    assert counts["needs_attention"] == 1
    assert counts["no_attention_needed"] == 1
    assert counts["not_matched"] == 1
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
    needing_you = cast("list[dict[str, object]]", lenses["needs_attention"]["items"])
    assert {item["review_case_id"] for item in items} == {
        row["review_case_id"] for row in needing_you
    }
    # "Fields that need you" on Activity sums to Attention's total.
    assert sum(cast("int", field["need_you"]) for field in fields) == attention["total"]
    assert attention["total"] == len(items) == 2
    # A Library row's "{n} fields need attention" is the rail's "{n} fields".
    by_case = {item["review_case_id"]: item["work_attention_count"] for item in items}
    matched = [row for row in rows if row.get("review_case_id") in by_case]
    assert {row["review_case_id"] for row in matched} == set(by_case)
    for row in matched:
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
    preview_library: Library, tmp_path: Path
) -> None:
    """With no library configured, Library's "{f} could not finish", the
    signed-in status's preparation incidents and the support bundle's
    preparation section name the same books, and the owner word says one
    waits on the owner. The bundle section is built here as the composition
    builds it, so this pins what status and the bundle project from one
    snapshot, not the bundle's own wiring."""
    repository = preview_library.root
    _fail(repository, "fiction", "fiction-book", "transient", 1_000)
    _fail(repository, "history", "history-book", "configuration", 2_000)
    with _served(repository, tmp_path) as client:
        counts = cast(
            "dict[str, int]", _get(client, "/api/v1/library", lens="all")["counts"]
        )
        status = _get(client, "/api/v1/operations/status")
        exported = client.post("/api/v1/operations/support/export")
        assert exported.status_code == 200, exported.text
        # Every change is in the store before the application starts, and
        # its start computes the word, so the first read is final.
        word = client.get("/health/owner")
    bundle = json.loads(exported.content)["sections"]["operational_incidents"]
    in_status = _preparation_references(status["incidents"])
    assert counts["preparation_failed"] == len(in_status) == 2
    assert _preparation_references(bundle["incidents"]) == in_status
    summary = cast("dict[str, object]", status["summary"])
    # The refused book waits on the owner; the temporary one retries itself.
    assert summary["needs_owner"] is True
    assert word.status_code == 503
    assert word.text == "needs_owner\n"
    assert summary["automatic_recovery"] == 1


def test_the_owner_word_is_ok_when_the_only_failed_book_retries_itself(
    preview_library: Library, tmp_path: Path
) -> None:
    """The control for the word above: with only the temporary failure,
    status and the word both say nothing waits on the owner (ADR-0114)."""
    repository = preview_library.root
    _fail(repository, "fiction", "fiction-book", "transient", 1_000)
    with _served(repository, tmp_path) as client:
        status = _get(client, "/api/v1/operations/status")
        word = client.get("/health/owner")
    summary = cast("dict[str, object]", status["summary"])
    assert summary["needs_owner"] is False
    assert summary["automatic_recovery"] == 1
    assert (word.status_code, word.text) == (200, "ok\n")


def test_a_stopped_write_counts_in_activity_status_and_the_word(
    effects: _EffectEnvironment, tmp_path: Path
) -> None:
    """A write tried every round waits on the owner (#2245): with its
    library configured, Activity's "A stopped change needs you", status's
    write_stopped incident and the owner word agree."""
    exhausted = _plan(effects, destination="language", suffix="f")
    _current_case(effects, exhausted)
    # The same composition answers ok before the stop, so the word below
    # is computed from the stop and not a default.
    (tmp_path / "before").mkdir()
    with _served(
        effects.repository, tmp_path / "before", ("primary", "books")
    ) as client:
        before = client.get("/health/owner")
    assert (before.status_code, before.text) == (200, "ok\n")
    _stop_rounds(effects, exhausted, "retry_exhausted", FIELD_EFFECT_RETRY_ROUNDS)
    with _served(effects.repository, tmp_path, ("primary", "books")) as client:
        activity = _get(client, "/api/v1/activity")
        waiting = _get(client, "/api/v1/activity", result="stopped", range_days=90)
        assert client.get("/api/v1/activity?result=other").status_code == 422
        assert not _get(client, "/api/v1/activity", result="stopped", q="absent")[
            "events"
        ]
        status = _get(client, "/api/v1/operations/status")
        word = client.get("/health/owner")
    incidents = cast("list[dict[str, object]]", status["incidents"])
    stopped = [item for item in incidents if item["cause"] == "write_stopped"]
    assert activity["owner_action_required"] == 1
    changes = cast("list[dict[str, object]]", waiting["events"])
    assert len(changes) == 1
    assert changes[0]["note"] == "retry_stopped"
    assert cast("dict[str, object]", waiting["ledger"])["total"] == 1
    (tmp_path / "removed").mkdir()
    with _served(
        effects.repository, tmp_path / "removed", ("primary", "other")
    ) as client:
        removed = _get(client, "/api/v1/activity", result="stopped")
        assert removed["owner_action_required"] == 0
        assert not removed["events"]
    assert len(stopped) == 1
    assert word.status_code == 503
    assert word.text == "needs_owner\n"


def test_the_masthead_and_owner_word_agree_on_a_book_that_retries_itself(
    preview_library: Library, tmp_path: Path
) -> None:
    """One book failed for a temporary reason and is tried again by itself
    after its backoff (#2198). Status calls it automatic recovery and
    `/health/owner` answers ok, so `/api/v1/review-preparation` is not
    `actionable` either, and the masthead does not say preparation needs you
    (ADR-0114)."""
    repository = preview_library.root
    _fail(repository, "fiction", "fiction-book", "transient", 1_000)
    assert repository._connection.execute(
        "SELECT failed_retry_at IS NOT NULL FROM review_preparation_work "
        "WHERE library_name='fiction'"
    ).fetchone() == (1,)
    # The worker's next claim finds nothing due and closes the scan.
    assert repository.claim_review_pipeline_action(1_005) is None
    with _served(repository, tmp_path, ("primary", "fiction"), reading=True) as client:
        preparation = _get(client, "/api/v1/review-preparation")
        status = _get(client, "/api/v1/operations/status")
        word = client.get("/health/owner")
    summary = cast("dict[str, object]", status["summary"])
    assert summary["needs_owner"] is False
    assert summary["automatic_recovery"] == 1
    assert (word.status_code, word.text) == (200, "ok\n")
    assert preparation["actionable"] is False, preparation


def test_the_masthead_says_preparation_needs_you_for_a_book_waiting_on_you(
    preview_library: Library, tmp_path: Path
) -> None:
    """The control: a book that waits for the owner's Scan now keeps the
    review-preparation `actionable`, as status and the word say (#2198)."""
    repository = preview_library.root
    _fail(repository, "fiction", "fiction-book", "configuration", 1_000)
    assert repository.claim_review_pipeline_action(1_005) is None
    with _served(repository, tmp_path, ("primary", "fiction"), reading=True) as client:
        preparation = _get(client, "/api/v1/review-preparation")
        status = _get(client, "/api/v1/operations/status")
    summary = cast("dict[str, object]", status["summary"])
    assert summary["needs_owner"] is True
    assert preparation["actionable"] is True, preparation
