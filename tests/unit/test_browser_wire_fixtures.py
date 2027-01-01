"""The browser's wire fixtures are what the in-repo server sends.

Each fixture under `frontend/tests` that this module names is compared with a
response of the real review application, driven through a signed-in
`TestClient` over the in-repo repository and fakes. The decode test in
`frontend/tests/wireFixtures.decode.test.ts` then decodes every one with the
generated response decoders, so a fixture can neither drift from the server
nor from the decoders (#1576).

Server-generated random identifiers (attempt and candidate identities and what
derives from them) are committed as stable placeholders and substituted from
the live scenario before each comparison, as the identifier-evidence capture
in `test_review_web_read_models.py` does.

Nothing edits these files by hand. After a response changes, or after taking
in `main` with a conflict in one of them, regenerate them all from the server
(keys sorted, formatted by the frontend's Prettier) and review the diff:

    ML_WRITE_WIRE_FIXTURES=1 uv run pytest tests/unit/test_browser_wire_fixtures.py
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence import ledger_migrations, schema
from mechanical_librarian.adapters.persistence.ledger_migrations import (
    LedgerMigration,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.contained_reviewer_contract import (
    ContainedReviewRequest,
    canonical_json,
)
from mechanical_librarian.application.continuous_field_effects import (
    ContinuousGuardedApplication,
)
from mechanical_librarian.application.cover_taste_build import CoverTasteBuildService
from mechanical_librarian.application.description_advice import DescriptionAdviceService
from mechanical_librarian.application.owner_settings import (
    FileOwnerSettingsRepository,
    OwnerSettingsOperations,
)
from mechanical_librarian.application.review_pipeline import ReviewPipelineError
from mechanical_librarian.application.reviewer_access import ReviewerAccessOperations
from mechanical_librarian.application.reviewer_contracts import (
    QuestionCharge,
    openrouter_profile,
)
from mechanical_librarian.domain.cover_taste import TasteProfile
from mechanical_librarian.domain.description_advice import (
    DescriptionAdviceBinding,
    DescriptionAdviceSettings,
)
from mechanical_librarian.domain.genre_list import genre_id_for_starter
from mechanical_librarian.domain.metadata_report import (
    FileFacts,
    MetadataReport,
    TargetDestination,
    TargetFacts,
    TargetFieldState,
    default_target_fields,
)
from mechanical_librarian.domain.name_variants import name_form_digest
from mechanical_librarian.domain.owner_settings import (
    OWNER_SETTINGS_SCHEMA,
    OwnerSettingsDocument,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.audiobook_reports import numbered_audiobook_report
from tests.support.close_recordings import (
    _own_cover_beside,
    cover_library,
    unadmitted_own_asin,
)
from tests.support.confirmed_reset import _confirmed_start
from tests.support.cover_taste import record_owner_cover_decisions
from tests.support.description_advice import _prepared, _preserved_description_report
from tests.support.duplicate_library import MOUNTS, Copy, DuplicateLibrary
from tests.support.field_effects import _EffectEnvironment, _plan
from tests.support.field_effects import effects as effects
from tests.support.file_census import MountedLibrary
from tests.support.file_health_library import (
    FileHealthLibrary,
    audio_files,
    catalogued,
    ebook_file,
    over_512,
    several_epubs,
)
from tests.support.genre_list_store import LIBRARY as GENRE_LIBRARY
from tests.support.genre_list_store import genre_store, name_token, prepare_again
from tests.support.identifier_import_site import identifier_web
from tests.support.kindle_fixtures import KindleBook, kindle_report
from tests.support.ledger_chain import chain
from tests.support.ledger_fixture import FIXTURE as LEDGER_FIXTURE
from tests.support.listed_files import plant, recorded_details
from tests.support.name_variants import named_report
from tests.support.question_charges import charged
from tests.support.review_cases import _report
from tests.support.review_web_doubles import FakePreparation
from tests.support.reviewer_access_doubles import _Lab, _OpenRouter
from tests.support.set_aside import set_aside_of_each_kind
from tests.support.signed_in_app import NOW, _Live, _signed_in

FIXTURES = Path("frontend/tests")
WIRE = FIXTURES / "wire"
WRITE = os.environ.get("ML_WRITE_WIRE_FIXTURES") == "1"
PRETTIER = "frontend/node_modules/.bin/prettier"


def _runner(
    _profile: bytes,
    instruction: bytes,
    inputs: bytes,
    schema: bytes,
    _images: tuple[tuple[str, str, bytes], ...],
) -> str:
    """The reviewer's answer: the authored synthetic description."""
    request = ContainedReviewRequest(
        instruction.decode(), inputs.decode(), schema.decode()
    )
    return canonical_json(
        {
            "request_sha256": request.digest,
            "result": {
                "description": "Authored synthetic description.",
                "disposition": "ready",
            },
        }
    )


def _access(repository: SQLiteMetadataReportRepository) -> ReviewerAccessOperations:
    """Reviewer access as `_prepared` binds it, with a fake OpenRouter."""
    return ReviewerAccessOperations(
        repository.reviewer_access_store(),
        openrouter_factory=lambda key, model: _WireOpenRouter(key, model, []),
        lab_factory=lambda engine, key, model: cast(Any, _Lab(engine, key, model, [])),
        # A fixed day, so the spending view names the same month (ADR-0120).
        clock=lambda: 1_798_372_800,
    )


class _WireOpenRouter(_OpenRouter):
    """The fake OpenRouter, whose description requests `_runner` answers."""

    def run_description(
        self,
        profile: bytes,
        instruction: bytes,
        packet: bytes,
        schema: bytes,
        *,
        charge: QuestionCharge,
        sent: Callable[[], object] | None = None,
    ) -> str:
        def ask() -> str:
            if sent is not None:
                sent()
            return _runner(profile, instruction, packet, schema, ())

        return charged(charge, ask)


@contextmanager
def _description_case(
    root: Path, *, review_preparation: Any = None, **prepared: Any
) -> Iterator[tuple[_Live, DescriptionAdviceBinding]]:
    """A case with succeeded description advice, served by the real app.

    `_prepared` owns a single-thread connection, so the same database is
    reopened for the threaded transport with the store bindings it made.
    """
    first, _store, binding, _candidate, _ = _prepared(root, **prepared)
    first.close()
    repository = open_repository(root / "reports.sqlite", cross_thread=True)
    store = repository.description_advice_store()
    store.bind_settings(
        DescriptionAdviceSettings(automatic_application=prepared.get("automatic", True))
    )
    store.bind_identity(
        lambda engine, model: (
            (model, hashlib.sha256(openrouter_profile(model)).hexdigest())
            if engine == "openrouter" and model is not None
            else None
        )
    )
    activity = ContinuousGuardedApplication(
        repository,
        {},
        {},
        PersistedFieldEffectAuthority(repository),
        (("primary", "ebooks"),),
        lambda: NOW,
        lambda *_: None,
        activity_only=True,
    )
    try:
        with _signed_in(
            root,
            repository,
            _access(repository),
            activity_projection=activity,
            review_preparation=review_preparation,
        ) as live:
            yield live, binding
    finally:
        repository.close()


def _advice(live: _Live, case_id: str) -> object:
    _method, _path, _status, detail = live.call(
        "GET", f"/api/v1/review-cases/{case_id}"
    )
    assert isinstance(detail, dict)
    return next(
        field["description_advice"]
        for field in detail["fields"]
        if field["destination"] == "description"
    )


def _attempt(
    live: _Live, binding: DescriptionAdviceBinding, now: int
) -> tuple[str, Callable[[], bool]]:
    """Begin one retried attempt, exactly as preparation does, and stop."""
    store = live.repository.description_advice_store()
    request_identity, engine, model = live.repository._connection.execute(
        "SELECT request_identity,engine,model FROM description_advice_attempts "
        "ORDER BY rowid LIMIT 1"
    ).fetchone()
    current = lambda: store.binding_is_current(binding)  # noqa: E731
    began = store.begin_attempt(
        request_identity, binding, engine, model, now, current, retry=True
    )
    assert began is not None and began[1] is None
    return began[0], current


def _report_of(live: _Live, case_id: str) -> MetadataReport:
    return MetadataReport.from_json(
        live.repository._connection.execute(
            "SELECT m.document FROM review_cases c JOIN metadata_reports m "
            "ON m.report_id=c.report_id WHERE c.review_case_id=?",
            (case_id,),
        ).fetchone()[0]
    )


def _expect(name: Path, actual: object, placeholders: dict[str, str]) -> None:
    if WRITE:
        text = json.dumps(actual, indent=2, sort_keys=True, ensure_ascii=False)
        # Longest first, so no identity is replaced inside a longer one.
        for placeholder, value in sorted(
            placeholders.items(), key=lambda item: -len(item[1])
        ):
            text = text.replace(value, placeholder)
        name.write_text(
            subprocess.run(
                [PRETTIER, "--stdin-filepath", str(name)],
                input=text,
                capture_output=True,
                text=True,
                check=True,
            ).stdout,
            encoding="utf-8",
        )
    text = name.read_text(encoding="utf-8")
    for placeholder, value in placeholders.items():
        text = text.replace(placeholder, value)
    # Round-trip the response so both sides are plain JSON values.
    assert json.loads(text) == json.loads(json.dumps(actual)), name


def _expect_wire(
    slug: str, capture: tuple[str, str, int, object], placeholders: dict[str, str]
) -> None:
    method, path, status, body = capture
    _expect(
        WIRE / f"{slug}.{status}.json",
        {"method": method, "path": path, "status": status, "body": body},
        placeholders,
    )


def test_description_advice_detail_retry_and_reviewer_access(tmp_path) -> None:
    """The case detail, each retry state, and the reviewer-access writes."""
    with _description_case(tmp_path, automatic=False) as (live, binding):
        case_id = binding.review_case_id
        detail = live.call("GET", f"/api/v1/review-cases/{case_id}")[3]
        advice = _advice(live, case_id)
        assert isinstance(advice, dict) and advice["state"] == "succeeded"
        captures = {
            "post-review-cases-description-advice-selection": live.call(
                "POST",
                f"/api/v1/review-cases/{case_id}/description-advice/selection",
                {
                    "candidate_id": advice["candidate"]["candidate_id"],
                    "binding": advice["binding"],
                },
                **{"Idempotency-Key": "synthetic-selection-key"},
            )
        }
        retries = {"selected": _advice(live, case_id)}
        captures["post-review-cases-description-advice-retry"] = live.call(
            "POST", f"/api/v1/review-cases/{case_id}/description-advice/retry"
        )
        attempt, current = _attempt(live, binding, 1_001)
        retries["requested"] = _advice(live, case_id)
        store = live.repository.description_advice_store()
        assert store.start(attempt, 1_001, current)
        retries["running"] = _advice(live, case_id)
        store.finish(attempt, None, 1_002, current, failure="unavailable")
        retries["failed"] = _advice(live, case_id)
        live.call("POST", f"/api/v1/review-cases/{case_id}/description-advice/retry")
        _attempt(live, binding, 1_003)
        store.interrupt_recovered(1_004)
        retries["interrupted"] = _advice(live, case_id)
        live.call("POST", f"/api/v1/review-cases/{case_id}/description-advice/retry")
        assert live.access is not None
        DescriptionAdviceService(
            store, live.access, store.current_settings, lambda: 1_005
        ).prepare(_report_of(live, case_id), binding, current, retry=True)
        retries["succeeded"] = _advice(live, case_id)
        live.call("POST", f"/api/v1/review-cases/{case_id}/description-advice/retry")
        attempt, current = _attempt(live, binding, 1_006)
        assert store.start(attempt, 1_006, current)
        store.finish(attempt, None, 1_007, current, failure="daily_limit")
        retries["limited"] = _advice(live, case_id)
        live.call("POST", f"/api/v1/review-cases/{case_id}/description-advice/retry")
        attempt, current = _attempt(live, binding, 1_008)
        assert store.start(attempt, 1_008, current)
        store.finish(attempt, None, 1_009, current, failure="spending_limit")
        retries["left_out"] = _advice(live, case_id)
        revision = lambda: live.client.get("/api/v1/reviewer-access").json()[  # noqa: E731
            "revision"
        ]
        key: dict[str, str | None] = {
            "api_key": "synthetic-key",
            "model": "example/vision",
        }
        reviewer: tuple[tuple[str, str, str, dict[str, str | None] | None], ...] = (
            ("put-reviewer-access-openrouter", "PUT", "openrouter", key),
            (
                "post-reviewer-access-openrouter-refresh",
                "POST",
                "openrouter/refresh",
                None,
            ),
            (
                "post-reviewer-access-description-model-test",
                "POST",
                "description-model/test",
                {**key, "task": "description_rewrite"},
            ),
            ("delete-reviewer-access-openrouter", "DELETE", "openrouter", {}),
            ("put-reviewer-access-selection", "PUT", "selection", {"engine": None}),
            ("get-reviewer-access-labs", "GET", "labs", None),
            (
                "put-reviewer-access-anthropic",
                "PUT",
                "anthropic",
                {
                    "api_key": "synthetic-key",
                    "family": "claude_sonnet",
                    "task": "cover_taste_build",
                },
            ),
            ("delete-reviewer-access-anthropic", "DELETE", "anthropic", {}),
        )
        for slug, method, suffix, body in reviewer:
            payload = (
                None if body is None else {**body, "expected_revision": revision()}
            )
            captures[slug] = live.call(
                method, f"/api/v1/reviewer-access/{suffix}", payload
            )
        # The monthly limit's view and its save (ADR-0120).
        captures["get-reviewer-spending"] = live.call(
            "GET", "/api/v1/reviewer-spending"
        )
        captures["put-reviewer-spending-limit"] = live.call(
            "PUT",
            "/api/v1/reviewer-spending/limit",
            {"limit": 30, "expected_revision": 0},
        )
        placeholders = live.placeholders()
    _expect(FIXTURES / "descriptionAdviceFixture.json", detail, placeholders)
    _expect(FIXTURES / "descriptionAdviceRetryFixture.json", retries, placeholders)
    for slug, capture in captures.items():
        _expect_wire(slug, capture, placeholders)


class _StoppablePreparation(FakePreparation):
    """The shared preparation fake, able to take part in app shutdown."""

    def begin_drain(self) -> None:
        return None

    def stop(self, deadline: float | None = None) -> None:
        return None


@pytest.mark.parametrize(
    "refusal",
    [None, "paused", "preparation_restart_required", "library", "persistence"],
)
def test_description_advice_retry_survives_a_refused_preparation_wake(
    tmp_path, refusal: str | None
) -> None:
    """A committed retry is answered as queued whatever the wake says (#1784).

    With no refusal, preparation is running and the retry wakes it for the
    case's library. With a refusal, preparation is paused and the wake raises
    that pipeline code: the retry stays recorded, the case is announced and
    the answer is still 200, never a post-commit failure (ADR-0091).
    """
    preparation = _StoppablePreparation()
    with _description_case(
        tmp_path, automatic=False, review_preparation=preparation
    ) as (live, binding):
        case_id = binding.review_case_id
        connection = live.repository._connection
        lineage = connection.execute(
            "SELECT connection_name,library_name FROM current_review_case_lineages "
            "WHERE review_case_id=?",
            (case_id,),
        ).fetchone()
        attempts = connection.execute(
            "SELECT count(*) FROM description_advice_attempts"
        ).fetchone()
        updates = live.client.app.state.review_application.updates
        subscription = updates.subscribe(updates.sequence)
        try:
            if refusal is None:
                capture = live.call(
                    "POST", f"/api/v1/review-cases/{case_id}/description-advice/retry"
                )
                assert preparation.requests == [(*lineage, None)]
            else:
                live.repository.set_review_pipeline_paused(True, NOW)
                with patch.object(
                    preparation,
                    "request",
                    side_effect=ReviewPipelineError(refusal),
                ) as wake:
                    capture = live.call(
                        "POST",
                        f"/api/v1/review-cases/{case_id}/description-advice/retry",
                    )
                wake.assert_called_once_with(*lineage)
            assert capture[2:] == (200, {"queued": True})
            assert connection.execute(
                "SELECT retry FROM description_preparation_pending "
                "WHERE review_case_id=?",
                (case_id,),
            ).fetchall() == [(2,)]
            assert (
                connection.execute(
                    "SELECT count(*) FROM description_advice_attempts"
                ).fetchone()
                == attempts
            )
            assert ("case", case_id) in {
                (update.topic, update.subject) for update in subscription.take()
            }
        finally:
            updates.release(subscription)


def test_description_advice_retry_wake_defect_stays_a_failure(tmp_path) -> None:
    """A defect in the wake is not absorbed, and the case is still announced.

    Only the supervisor's own refusals are settled as queued (#1784). Any
    other exception after the commit stays a server failure, which ADR-0091
    allows, and the saved retry and its case update survive it.
    """
    preparation = _StoppablePreparation()
    with _description_case(
        tmp_path, automatic=False, review_preparation=preparation
    ) as (live, binding):
        case_id = binding.review_case_id
        updates = live.client.app.state.review_application.updates
        subscription = updates.subscribe(updates.sequence)
        try:
            with (
                patch.object(
                    preparation, "request", side_effect=RuntimeError("defect")
                ),
                pytest.raises(RuntimeError, match="defect"),
            ):
                live.call(
                    "POST", f"/api/v1/review-cases/{case_id}/description-advice/retry"
                )
            assert live.repository._connection.execute(
                "SELECT retry FROM description_preparation_pending "
                "WHERE review_case_id=?",
                (case_id,),
            ).fetchall() == [(2,)]
            assert ("case", case_id) in {
                (update.topic, update.subject) for update in subscription.take()
            }
        finally:
            updates.release(subscription)


def test_description_advice_activity(tmp_path) -> None:
    """Activity after one succeeded and one failed description attempt."""
    with _description_case(tmp_path, automatic=False) as (live, binding):
        live.call(
            "POST",
            f"/api/v1/review-cases/{binding.review_case_id}/description-advice/retry",
        )
        attempt, current = _attempt(live, binding, 1_001)
        store = live.repository.description_advice_store()
        assert store.start(attempt, 1_001, current)
        store.finish(attempt, None, 1_002, current, failure="unavailable")
        activity = live.call("GET", "/api/v1/activity")[3]
        attention = live.call("GET", "/api/v1/attention")
        placeholders = live.placeholders()
    assert isinstance(attention[3], dict) and attention[3]["items"]
    _expect(FIXTURES / "descriptionAdviceActivityFixture.json", activity, placeholders)
    _expect_wire("get-attention", attention, placeholders)


def test_description_advice_preservation(tmp_path: Path) -> None:
    """Retained automatic advice on a preservation-only field during a retry.

    Every source repeats the current description, so the field offers the
    adviser's text and Keep current while its advice is shown (#1905): the
    retained selection keeps both available during the retry.
    """

    with _description_case(
        tmp_path, report_override=_preserved_description_report()
    ) as (live, binding):
        store = live.repository.description_advice_store()
        advice = _advice(live, binding.review_case_id)
        assert isinstance(advice, dict) and advice["candidate"] is not None
        store.admit(
            advice["candidate"]["candidate_id"],
            binding,
            "automatic_policy",
            "c" * 64,
            20,
        )
        live.call(
            "POST",
            f"/api/v1/review-cases/{binding.review_case_id}/description-advice/retry",
        )
        _attempt(live, binding, 1_001)
        detail = live.call("GET", f"/api/v1/review-cases/{binding.review_case_id}")[3]
        placeholders = live.placeholders()
    _expect(
        FIXTURES / "descriptionAdvicePreservationFixture.json", detail, placeholders
    )


def test_description_advice_repeated(tmp_path: Path) -> None:
    """Advice on a description every source repeats, with no decision on it.

    The field offers the adviser's text and Keep current as an optional
    choice that never enters Attention (#1905).
    """
    with _description_case(
        tmp_path,
        automatic=False,
        report_override=_preserved_description_report(),
        ask_only_policy=True,
        automatic_policy=("cover_order", "fixed_source_order"),
    ) as (live, binding):
        detail = live.call("GET", f"/api/v1/review-cases/{binding.review_case_id}")[3]
        placeholders = live.placeholders()
    assert isinstance(detail, dict)
    description = next(
        field for field in detail["fields"] if field["destination"] == "description"
    )
    assert description["classification"] == "owner_choosable"
    assert description["decision_actions"] == ["keep_current", "accept"]
    _expect(FIXTURES / "descriptionAdviceRepeatedFixture.json", detail, placeholders)


def test_policy_documents_and_automatic_confirmation(tmp_path) -> None:
    """One document per policy response the browser reads, then Automatic."""
    repository = open_repository(tmp_path / "policy.sqlite", cross_thread=True)
    try:
        with _signed_in(
            tmp_path, repository, policy_libraries=(("ebooks", None),)
        ) as live:
            state = live.call("GET", "/api/v1/metadata-policy/state")
            profile = dict(state[3]["profile"])
            profile["name"] = "Synthetic automatic covers"
            profile["destinations"] = {
                **profile["destinations"],
                "cover_order": "automatic",
            }
            live.call("POST", "/api/v1/metadata-policy/preview-mode/enter")
            draft = live.call("POST", "/api/v1/metadata-policy/drafts", profile)
            preview = live.call("POST", "/api/v1/metadata-policy/preview", profile)
            captures = {
                "get-metadata-policy-state": state,
                "post-metadata-policy-preview": preview,
                "post-metadata-policy-drafts": draft,
                "post-metadata-policy-activate": live.call(
                    "POST",
                    "/api/v1/metadata-policy/activate",
                    {
                        "policy_id": draft[3]["policy_id"],
                        "expected_active_policy_id": state[3]["policy_id"],
                        "expected_active_generation": preview[3]["active_generation"],
                    },
                ),
                "get-metadata-policy-transition": live.call(
                    "GET", "/api/v1/metadata-policy/transition"
                ),
                "get-metadata-policy-preview-mode": live.call(
                    "GET", "/api/v1/metadata-policy/preview-mode"
                ),
                "get-metadata-policy-preview-mode-outcomes": live.call(
                    "GET", "/api/v1/metadata-policy/preview-mode/outcomes"
                ),
                "get-metadata-policy-automatic-safety": live.call(
                    "GET", "/api/v1/metadata-policy/automatic-safety"
                ),
                "post-metadata-policy-preview-mode-confirm-automatic": live.call(
                    "POST", "/api/v1/metadata-policy/preview-mode/confirm-automatic"
                ),
                "post-metadata-policy-automatic-safety-suspend": live.call(
                    "POST",
                    "/api/v1/metadata-policy/automatic-safety/suspend",
                    {"reason": "synthetic"},
                ),
            }
    finally:
        repository.close()
    assert captures["get-metadata-policy-transition"][3] is not None
    for slug, capture in captures.items():
        _expect_wire(slug, capture, {})


def test_field_effect_reconciliation(effects: _EffectEnvironment, tmp_path) -> None:
    """Reconciling a verified effect answers with its recorded state."""
    operation = _plan(effects, suffix="b")
    with _signed_in(
        tmp_path, effects.repository, field_application=effects.service
    ) as live:
        path = f"/api/v1/field-effects/{operation.plan.plan_id}"
        live.call("POST", f"{path}/apply")
        capture = live.call("POST", f"{path}/reconcile")
    assert isinstance(capture[3], dict) and capture[3]["state"] == "verified"
    _expect_wire("post-field-effects-reconcile", capture, {})


def test_taste_profile(tmp_path) -> None:
    """Covers → Taste profile with one version written from 25 choices (#1372)."""
    repository = open_repository(tmp_path / "reports.sqlite", cross_thread=True)
    try:
        record_owner_cover_decisions(tmp_path, repository, 25)
        access = _access(repository)
        access.configure_openrouter(
            expected_revision=access.read().revision,
            api_key="synthetic-key",
            model="example/vision",
            task="cover_taste_build",
        )
        store = repository.cover_taste_store()
        store.schedule(NOW, True, 8)
        build = store.pending()
        assert build is not None
        assert store.claim(build, NOW, "example/vision", 8) is None
        store.succeed(
            build,
            NOW,
            TasteProfile.from_output(
                {
                    "sections": {
                        "drawn_to": ["Bold illustrated art over photography."],
                        "avoid": ["Covers whose title is hard to read at a glance."],
                        "trade_offs": ["Takes a sharper copy of the same art."],
                        "keep_or_switch": [],
                    }
                }
            ),
            {
                "corrections": 0,
                "dropped": 0,
                "eligible": 25,
                "images": 50,
                "included": 25,
                "input_sha256": "0" * 64,
                "truncated": False,
            },
            failure="invalid_output",
        )
        service = CoverTasteBuildService(
            repository.cover_taste_store,
            access,
            lambda _digest: b"",
            daily_limit=8,
            clock=lambda: NOW,
        )
        with _signed_in(tmp_path, repository, access, cover_taste=service) as live:
            capture = live.call("GET", "/api/v1/covers/taste")
            # An owner edit writes version 2 at once (#1372 PR 2).
            edited = live.call(
                "POST",
                "/api/v1/covers/taste/rules",
                {
                    "version": 1,
                    "action": "edit",
                    "number": 1,
                    "text": "Bold illustrated art, never photography.",
                },
            )
            # Nothing is judged under version 2 yet (#1372 PR 5, K7).
            preview = live.call(
                "GET", "/api/v1/covers/taste/preview?protection=protected"
            )
    finally:
        repository.close()
    _expect_wire("get-covers-taste", capture, {})
    _expect_wire("post-covers-taste-rules", edited, {})
    _expect_wire("get-covers-taste-preview", preview, {})


def test_library_progress(tmp_path) -> None:
    """Library progress over a work needing the owner and one not matched (#1335)."""
    repository = open_repository(tmp_path / "reports.sqlite", cross_thread=True)
    try:
        for report in (
            _report("Synthetic attention work"),
            MetadataReport.create(
                target=TargetFacts(
                    "primary",
                    "audiobooks",
                    "item-2",
                    default_target_fields("Synthetic unmatched work"),
                ),
                file=FileFacts(0, "c" * 64, "d" * 64),
                local_claims=(),
                local_reasons=("no_opening_claims",),
                providers=(),
            ),
        ):
            repository.publish(report, lambda: True)
            proposal = evaluate_report(report)
            repository.publish_proposal(proposal)
            repository.admit_review_case(proposal)
        with _signed_in(tmp_path, repository) as live:
            capture = live.call("GET", "/api/v1/library/progress")
    finally:
        repository.close()
    _expect_wire("get-library-progress", capture, {})


def test_library_duplicates(tmp_path: Path) -> None:
    """#1342: one group per tier, one with a copy not read, a pair, a resolved
    work and a left-out copy."""
    library = DuplicateLibrary(tmp_path)
    resolved = (
        Copy("resolved-1", title="Synthetic resolved work"),
        Copy("resolved-2", title="Synthetic resolved work"),
    )
    copies = (
        Copy("same-1", title="Synthetic identical work", content="same", added_at=1),
        Copy("same-2", title="Synthetic identical work", content="same", added_at=2),
        *(
            Copy(
                item,
                title="Synthetic edition work",
                library=shelf,
                fields={
                    TargetDestination.ISBN: "9780306406157",
                    TargetDestination.PUBLISHER: "Synthetic Press",
                    TargetDestination.PUBLISHED_YEAR: "2001",
                    TargetDestination.LANGUAGE: "English",
                },
                size=size,
            )
            for item, shelf, size in (
                ("edition-1", "ebooks", 6_400_000),
                ("edition-2", "shelf", 6_500_000),
            )
        ),
        Copy(
            "recording-1",
            title="Synthetic recorded work",
            duration="42120",
            size=412_000_000,
            fields={TargetDestination.NARRATORS: ("Nia Reader",)},
            library="audiobooks",
            audio=True,
            format="mp3",
        ),
        Copy(
            "recording-2",
            title="Synthetic recorded work",
            duration="26100",
            size=250_000_000,
            fields={TargetDestination.NARRATORS: ("Omar Reader",)},
            library="audiobooks",
            audio=True,
            format="m4b",
        ),
        Copy("paired", title="Synthetic paired work"),
        Copy(
            "paired-recording",
            title="Synthetic paired work",
            library="audiobooks",
            audio=True,
            format="m4b",
        ),
        Copy("unread-1", title="Synthetic unread work"),
        Copy(
            "unread-2",
            title="Synthetic unread work",
            format="azw3",
            classification="needs-attention",
        ),
        Copy(
            "unmounted",
            title="Synthetic unseen work",
            mounted=False,
            classification="needs-attention",
        ),
    )
    try:
        library.scan(*copies, *resolved)
        with _signed_in(tmp_path, library.repository, mount_paths=MOUNTS) as live:
            live.call("GET", "/api/v1/library/duplicates")
            library.scan(*copies, resolved[0])
            capture = live.call("GET", "/api/v1/library/duplicates")
    finally:
        library.close()
    _expect_wire("get-library-duplicates", capture, {})


def test_library_file_health(tmp_path: Path) -> None:
    """#1343, #2845: a work of each source, with and without a row Library opens."""
    library = FileHealthLibrary(tmp_path)
    try:
        cased = numbered_audiobook_report(library="audiobooks", item="numbered")
        library.publish(
            cased, kindle_report("kindle", "azw3", KindleBook(encryption=2))
        )
        proposal = evaluate_report(cased)
        library.repository.publish_proposal(proposal)
        library.repository.admit_review_case(proposal)
        library.scan(
            over_512("audiobooks", "wide", "Synthetic wide work"),
            catalogued(
                "audiobooks", "flac", "Synthetic flac work", audio_files(2, "flac")
            ),
            catalogued("ebooks", "pdf", "Synthetic pdf work", ebook_file("pdf")),
            catalogued("ebooks", "locked", "Synthetic locked work", ebook_file("epub")),
            several_epubs("ebooks", "folder", "Synthetic folder work"),
        )
        library.fail("ebooks", "locked", "unsupported_media", "encrypted")
        with _signed_in(
            tmp_path, library.repository, settings=_shelf_settings()
        ) as live:
            capture = live.call("GET", "/api/v1/library/file-health")
    finally:
        library.close()
    _expect_wire("get-library-file-health", capture, {})


def test_library_file_census(tmp_path: Path) -> None:
    """#1344: one mount with a file of each kind to check but the ebook an
    audiobook library refuses."""
    mounted = MountedLibrary(tmp_path)
    plant(mounted.mount)
    (mounted.mount / "New Author").mkdir()
    (mounted.mount / "New Author/New Book.epub").write_bytes(b"synthetic")
    mounted.details = recorded_details()
    mounted.works = 20
    mounted.settle()
    repository = open_repository(mounted.data / "application.sqlite3", create=True)
    try:
        with _signed_in(tmp_path, repository, file_census=mounted.census) as live:
            capture = live.call("GET", "/api/v1/library/file-census")
    finally:
        repository.close()
    _expect_wire("get-library-file-census", capture, {})


def _shelf_settings() -> OwnerSettingsOperations:
    """An audiobook library, and an ebook one shown under its own name."""
    return OwnerSettingsOperations(
        FileOwnerSettingsRepository(
            OwnerSettingsDocument.model_validate(
                {
                    "schema_version": OWNER_SETTINGS_SCHEMA,
                    "revision": 1,
                    "connections": [
                        {
                            "name": "primary",
                            "endpoint": "https://library.example.invalid",
                        }
                    ],
                    "libraries": [
                        {
                            "name": "audiobooks",
                            "connection": "primary",
                            "library_id": "library-2",
                            "media_kind": "audiobook",
                        },
                        {
                            "name": "ebooks",
                            "connection": "primary",
                            "library_id": "library-1",
                            "media_kind": "ebook",
                            "display_name": "Synthetic Shelf",
                        },
                    ],
                }
            )
        )
    )


def test_library_names(tmp_path: Path) -> None:
    """#1522: each library's counts, an author group and one form's works."""
    repository = open_repository(tmp_path / "reports.sqlite", cross_thread=True)
    try:
        authors = ("Given O'Family", "Given O\u2019Family", "O'Family, Given")
        for index, form in enumerate(authors):
            report = named_report(index, (form,), title=f"Synthetic named work {index}")
            repository.publish(report, lambda: True)
            if index == 0:
                proposal = evaluate_report(report)
                repository.publish_proposal(proposal)
                repository.admit_review_case(proposal)
        for index, form in enumerate(("Reader One", "READER ONE")):
            repository.publish(
                named_report(
                    10 + index, TargetFieldState.MISSING, (form,), library="audiobooks"
                ),
                lambda: True,
            )
        with _signed_in(tmp_path, repository, settings=_shelf_settings()) as live:
            summary = live.call("GET", "/api/v1/library/names")
            groups = live.call(
                "GET",
                "/api/v1/library/names/groups?connection=primary&library=ebooks"
                "&role=authors",
            )
            works = live.call(
                "GET",
                "/api/v1/library/names/works?connection=primary&library=ebooks"
                f"&role=authors&form={name_form_digest(authors[0])}",
            )
    finally:
        repository.close()
    _expect_wire("get-library-names", summary, {})
    _expect_wire("get-library-names-groups", groups, {})
    _expect_wire("get-library-names-works", works, {})


def _genre_settings() -> OwnerSettingsOperations:
    """One ebook library, shown under its own name."""
    return OwnerSettingsOperations(
        FileOwnerSettingsRepository(
            OwnerSettingsDocument.model_validate(
                {
                    "schema_version": OWNER_SETTINGS_SCHEMA,
                    "revision": 1,
                    "connections": [
                        {
                            "name": "primary",
                            "endpoint": "https://library.example.invalid",
                        }
                    ],
                    "libraries": [
                        {
                            "name": GENRE_LIBRARY,
                            "connection": "primary",
                            "library_id": "library-1",
                            "media_kind": "ebook",
                            "display_name": "Synthetic Shelf",
                        }
                    ],
                }
            )
        )
    )


def test_genre_list(tmp_path: Path) -> None:
    """#1347: a library's list, its unknown names, a search, one name's works,
    and a change that maps the unknown name to a genre."""
    unknown = "Synthetic Weird Tales"
    repository, _ = genre_store(
        tmp_path / "store",
        (
            ((unknown, "Fantasy"), (unknown,)),
            ((unknown,), None),
            (("Fantasy",), ("Horror",)),
        ),
        cross_thread=True,
    )
    try:
        with _signed_in(tmp_path, repository, settings=_genre_settings()) as live:
            summary = live.call("GET", "/api/v1/library/genres")
            names = live.call(
                "GET", f"/api/v1/library/genres/unknown?library={GENRE_LIBRARY}"
            )
            search = live.call(
                "GET", f"/api/v1/library/genres/search?library={GENRE_LIBRARY}&q=weird"
            )
            works = live.call(
                "GET",
                f"/api/v1/library/genres/works?library={GENRE_LIBRARY}"
                f"&name={name_token(unknown)}",
            )
            change = live.call(
                "POST",
                "/api/v1/library/genres/changes",
                {
                    "library": GENRE_LIBRARY,
                    "revision": 0,
                    "change": "map_name",
                    "name_token": name_token(unknown),
                    "genres": [genre_id_for_starter("Horror")],
                    "replace": False,
                },
                **{"Idempotency-Key": "genre-wire-change-0001"},
            )
            # The change restarts the works that hold the name; they are
            # offered once prepared again (#1347 S-7).
            prepare_again(repository, ("item-0", "item-1"))
            offered = live.call(
                "GET",
                f"/api/v1/library/genres/works?library={GENRE_LIBRARY}"
                f"&name={name_token(unknown)}",
            )
            offer = cast("dict[str, Any]", offered[3])["apply"]
            applied = live.call(
                "POST",
                "/api/v1/library/genres/apply",
                {
                    "library": GENRE_LIBRARY,
                    "revision": offer["revision"],
                    "name_token": name_token(unknown),
                    "group_digest": offer["group_digest"],
                    "works": offer["works"],
                },
                **{"Idempotency-Key": "genre-wire-apply-0001"},
            )
    finally:
        repository.close()
    _expect_wire("get-library-genres", summary, {})
    _expect_wire("get-library-genres-unknown", names, {})
    _expect_wire("get-library-genres-search", search, {})
    _expect_wire("get-library-genres-works", works, {})
    _expect_wire("post-library-genres-changes", change, {})
    _expect_wire("get-library-genres-works-apply", offered, {})
    _expect_wire("post-library-genres-apply", applied, {})


def test_identifier_import(tmp_path: Path) -> None:
    """#1478: a preview, its import and status, and Withdraw this import."""

    def capture(response: Any, method: str) -> tuple[str, str, int, object]:
        assert 200 <= response.status_code < 300, response.text
        return method, response.request.url.path, response.status_code, response.json()

    with identifier_web(tmp_path) as live:
        previewed = capture(live.preview(), "POST")
        preview_id = cast("dict[str, Any]", previewed[3])["preview_id"]
        imported = capture(live.confirm(preview_id), "POST")
        import_id = cast("dict[str, Any]", imported[3])["import_id"]
        captures = {
            "post-libraries-identifier-previews": previewed,
            "post-identifier-previews-import": imported,
            "get-identifier-previews": capture(
                live.client.get(f"/api/v1/identifier-previews/{preview_id}"), "GET"
            ),
            "get-identifier-imports": capture(
                live.client.get(f"/api/v1/identifier-imports/{import_id}"), "GET"
            ),
            "post-identifier-imports-withdraw": capture(
                live.withdraw(import_id), "POST"
            ),
        }
    placeholders = {
        "identifier-preview-placeholder-000000000000": preview_id,
        "identifier_import_" + "0" * 63 + "1": import_id,
    }
    for slug, wire in captures.items():
        _expect_wire(slug, wire, placeholders)


def test_upgrade_notice(tmp_path: Path) -> None:
    """#2039: the notice read; no regeneration is recorded until #2040."""
    repository = open_repository(tmp_path / "reports.sqlite", cross_thread=True)
    try:
        with _signed_in(tmp_path, repository) as live:
            capture = live.call("GET", "/api/v1/upgrade-notice")
    finally:
        repository.close()
    _expect_wire("get-upgrade-notice", capture, {})


def test_upgrade_notice_after_a_start_that_set_aside_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2155: the notice after a start regenerated a store, closing a Resume
    request and a policy check and asking a description and a cover again."""
    root = tmp_path / "owner"
    root.mkdir(mode=0o700)
    path = set_aside_of_each_kind(root, monkeypatch)
    repository = open_repository(path, cross_thread=True)
    try:
        with _signed_in(tmp_path, repository) as live:
            capture = live.call("GET", "/api/v1/upgrade-notice")
    finally:
        repository.close()
    body = cast("dict[str, Any]", capture[3])["notice"]
    assert [item["kind"] for item in body["set_aside"]] == [
        "resume_closed",
        "description_asked",
        "cover_asked",
    ]
    assert (body["set_aside_total"], body["policy_check_settled"]) == (3, True)
    _expect_wire("get-upgrade-notice-set-aside", capture, {})


def test_upgrade_notice_after_a_start_that_reset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#2156: the notice after the owner confirmed a start whose ledger
    migration reset two test tables, in its step's words."""
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    path = root / "application.sqlite3"
    shutil.copyfile(LEDGER_FIXTURE, path)
    path.chmod(0o600)
    current = schema.LEDGER_FORMAT_VERSION
    chain(
        monkeypatch,
        *ledger_migrations.LEDGER_MIGRATIONS,
        LedgerMigration(
            current,
            lambda _connection: None,
            resets=("cover_taste_profile_versions", "cover_taste_builds"),
            reset_words=(
                "the test shelf and its labels",
                "notes you made on test items",
            ),
        ),
        current=current + 1,
    )
    _confirmed_start(path, 1_700_000_000)
    repository = open_repository(path, cross_thread=True)
    try:
        with _signed_in(tmp_path, repository) as live:
            capture = live.call("GET", "/api/v1/upgrade-notice")
    finally:
        repository.close()
    body = cast("dict[str, Any]", capture[3])["notice"]
    assert body["reset"] == [
        "the test shelf and its labels",
        "notes you made on test items",
    ]
    _expect_wire("get-upgrade-notice-reset", capture, {})


def test_restore_point(tmp_path: Path) -> None:
    """#2164: the read while `regenerate-derived` keeps a restore point, and
    the day the server deletes it (#2187). The copy's file time is long past,
    so the day counts from when it arrived (#2769); the fixture's day stands
    for that one."""
    path = tmp_path / "reports.sqlite"
    repository = open_repository(path, cross_thread=True)
    try:
        folder = tmp_path / "regeneration-backup"
        folder.mkdir(mode=0o700)
        copy = folder / "epoch-0.sqlite3"
        copy.write_bytes(b"a verified copy")
        os.utime(copy, (1_700_000_000, 1_700_000_000))
        arrived = -(-copy.lstat().st_ctime_ns // 1_000_000_000)
        revision = repository.restore_point_revision()
        assert revision is not None
        with _signed_in(tmp_path, repository) as live:
            capture = live.call("GET", "/api/v1/restore-point")
    finally:
        repository.close()
    _expect_wire(
        "get-restore-point",
        capture,
        {"f" * 64: revision, "1702592000": str(arrived + 30 * 86_400)},
    )


@pytest.mark.parametrize(
    ("slug", "size"), [("suggested-switch", (100, 100)), ("healthy-kept", (1000, 1000))]
)
def test_covers_beside_a_close_link(
    tmp_path: Path, slug: str, size: tuple[int, int]
) -> None:
    """#2220: a recording only the owner's link keeps, beside one the files'
    own ASIN names: a switch Current covers Never leaves as a suggestion, and
    a healthy cover kept."""
    report = _own_cover_beside(tmp_path / "report", size)
    protection = "proposals_only" if slug == "suggested-switch" else "unprotected"
    with (
        cover_library(tmp_path / slug, report, protection=protection) as library,
        _signed_in(
            tmp_path / slug, library.repository, cover_considerations=library.service
        ) as live,
    ):
        case = library.case.review_case_id
        _expect_wire(
            f"get-review-cases-close-link-{slug}",
            live.call("GET", f"/api/v1/review-cases/{case}"),
            {},
        )
        if slug == "suggested-switch":
            _expect_wire(
                "get-covers-close-link", live.call("GET", "/api/v1/covers"), {}
            )


@pytest.mark.parametrize(
    ("slug", "size"), [("missing-cover", None), ("tiny-cover", (100, 100))]
)
def test_covers_while_the_recording_is_not_admitted(
    tmp_path: Path, slug: str, size: tuple[int, int] | None
) -> None:
    """#2239: files with their own ASIN and no running time, whose Audible
    product has a cover: nothing is ranked or recommended, and the book opens."""
    report = unadmitted_own_asin(tmp_path / "report", size)
    with (
        cover_library(tmp_path / slug, report, link=None) as library,
        _signed_in(
            tmp_path / slug, library.repository, cover_considerations=library.service
        ) as live,
    ):
        case = library.case.review_case_id
        _expect_wire(
            f"get-review-cases-unadmitted-recording-{slug}",
            live.call("GET", f"/api/v1/review-cases/{case}"),
            {},
        )
        # Covers agrees with the opened work: a cover its comparison does not
        # recommend is listed under Choose, not "Switch suggested" (#2281).
        if slug == "missing-cover":
            covers = live.call("GET", "/api/v1/covers")
            groups = {
                item["review_case_id"]: item["group"] for item in covers[3]["items"]
            }
            assert groups[case] == "choice"
            _expect_wire("get-covers-unadmitted-recording-missing-cover", covers, {})
