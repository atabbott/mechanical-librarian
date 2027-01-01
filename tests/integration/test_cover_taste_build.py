"""A taste profile written from recorded owner cover choices, end to end (#1372).

Decisions go through the real decision command; the builder answers through a
fake OpenRouter client behind the real reviewer access, so every seam from the eligible-decision SQL to the read
route is the shipped one.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.operational_evidence import SupportBundle
from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.cover_taste import _ELIGIBLE
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.cover_taste_build import CoverTasteBuildService
from mechanical_librarian.application.cover_taste_contract import (
    AdmittedTasteBuildRequest,
    TasteBuildReply,
    TasteChargeUnknownError,
)
from mechanical_librarian.application.cover_taste_inputs import assemble_taste_inputs
from mechanical_librarian.application.cover_taste_judge_contract import (
    AdmittedTasteJudgeRequest,
    TasteJudgeReply,
)
from mechanical_librarian.application.operations import support_preparation_incidents
from mechanical_librarian.application.reviewer_access import (
    OpenRouterFactory,
    ReviewerAccessApplicationError,
    ReviewerAccessOperations,
)
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterReviewerError,
    QuestionCharge,
)
from mechanical_librarian.domain.cover_taste import TASTE_MIN_ARTS, TasteProfile
from mechanical_librarian.interfaces.web.app import REVIEW_TASTE_PROFILE_SCHEMA
from tests.support.cover_selections import ALL_COVER_SELECTIONS
from tests.support.cover_taste import record_owner_cover_decisions
from tests.support.cover_taste_builds import (
    NOW,
    SENTINEL,
    _Built,
    _client,
    _TasteOpenRouter,
)
from tests.support.ledger_copies import assert_ledger_copies
from tests.support.ledger_partition import (
    copied_store,
    regenerate,
    reopen_without_derived_rows,
)

MODEL = "example/vision"


def _reviewer_access(
    repository: SQLiteMetadataReportRepository,
    factory: Callable[[str, str], _TasteOpenRouter],
) -> ReviewerAccessOperations:
    return ReviewerAccessOperations(
        repository.reviewer_access_store(),
        # A taste build uses only `run_taste_build` and `close`.
        openrouter_factory=cast("OpenRouterFactory", factory),
    )


@contextmanager
def _built(
    root: Path,
    decisions: int = 25,
    *,
    daily_limit: int = 8,
    check: Callable[[AdmittedTasteJudgeRequest], TasteJudgeReply] | None = None,
) -> Iterator[_Built]:
    """Select OpenRouter for the taste build."""
    repository = open_repository(root / "reports.sqlite", cross_thread=True)
    clients: list[_TasteOpenRouter] = []

    def factory(key: str, model: str) -> _TasteOpenRouter:
        client = _TasteOpenRouter(key, model, opened=clients, verdict=check)
        if clients and clients[0].answer is not None:
            client.answer = clients[0].answer
        return client

    access = _reviewer_access(repository, factory)
    try:
        record_owner_cover_decisions(root, repository, decisions)
        revision = access.read().revision
        access.test_taste_model("synthetic-key", MODEL)
        access.configure_openrouter(
            expected_revision=revision,
            api_key="synthetic-key",
            model=MODEL,
            task="cover_taste_build",
        )
        clients.clear()
        service = CoverTasteBuildService(
            repository.cover_taste_store,
            access,
            CoverArtifactStore(root / "artifacts", create=False).read_preview_digest,
            daily_limit=daily_limit,
            clock=lambda: NOW,
        )
        yield _Built(root, repository, access, service, clients)
    finally:
        repository.close()


def test_a_profile_is_written_from_owner_choices_and_shown(tmp_path) -> None:
    with _built(tmp_path) as built:
        before = built.repository._connection.execute(
            "SELECT count(*) FROM " + ALL_COVER_SELECTIONS
        ).fetchone()
        # Each owner choice the build sends carries the facts it is counted
        # and sent by (ADR-0108).
        checked = assert_ledger_copies(built.repository)
        assert checked["taste_decision"] > 0
        assert checked["taste_eligible"] > 0
        # Cover choices not yet written need the owner's go-ahead (ADR-0108
        # step 4); the choices themselves stand.
        assert reopen_without_derived_rows(
            built.repository, tmp_path / "regenerated", retire_pending=True
        )["owner_cover_selections.transport_sha256"]
        built.service.wake(NOW)
        [client] = built.openrouter
        [request] = client.requests
        packet = json.loads(request.packet_document)
        assert len(packet["decisions"]) == 25
        assert {
            image["role"] for d in packet["decisions"] for image in d["images"]
        } == {
            "chosen",
            "passed_over",
        }
        # The original's decoded size, never the preview's.
        assert {
            image["width"] for d in packet["decisions"] for image in d["images"]
        } == {
            301,
            1200,
        }
        assert len(request.images) == 50
        state = built.service.read()
        assert state["configured"] is True
        assert state["eligible"] == 25
        assert state["build"] is None
        [(version, created, document)] = cast(
            "list[tuple[int, int, dict[str, Any]]]", state["versions"]
        )
        assert (version, created) == (1, NOW)
        assert document["rules"][0]["text"] == SENTINEL
        assert document["input"]["included"] == 25
        assert document["model"] == MODEL
        # It influences nothing: no selection, stage or decision moved.
        assert (
            built.repository._connection.execute(
                "SELECT count(*) FROM " + ALL_COVER_SELECTIONS
            ).fetchone()
            == before
        )
        with _client(built) as (client_, headers):
            response = client_.get("/api/v1/covers/taste", headers=headers)
            assert response.status_code == 200
            assert "no-store" in response.headers["cache-control"]
            body = response.json()
            assert body["schema_version"] == REVIEW_TASTE_PROFILE_SCHEMA
            assert body["chosen"] == 25
            # No upgrade left a pick out, so the count is today's (#2039).
            assert body["since_upgrade"] is False
            assert body["profile"]["version"] == 1
            assert body["profile"]["kind"] == "built"
            assert body["profile"]["rules"][0] == {
                "number": 1,
                "section": "drawn_to",
                "text": SENTINEL,
                "provenance": "model",
            }
            assert body["versions"] == [
                {"version": 1, "kind": "built", "created_at": NOW, "decisions": 25}
            ]


def test_a_failed_build_is_retried_once_by_the_owner(tmp_path) -> None:
    with _built(tmp_path) as built:
        built.openrouter.append(
            _TasteOpenRouter("k", MODEL, answer=RuntimeError("private"))
        )
        built.service.wake(NOW)
        state = built.service.read()
        build = state["build"]
        assert isinstance(build, dict) and build["failure"] == "unavailable"
        with _client(built) as (client, headers):
            refused = client.post(
                "/api/v1/covers/taste/retry",
                json={"build_id": build["build_id"]},
                headers={
                    key: value
                    for key, value in headers.items()
                    if key != "X-CSRF-Token"
                },
            )
            assert refused.status_code in {403, 422}
            stale = client.post(
                "/api/v1/covers/taste/retry",
                json={"build_id": "taste_build_" + "0" * 32},
                headers=headers,
            )
            assert stale.status_code == 409
            first = client.post(
                "/api/v1/covers/taste/retry",
                json={"build_id": build["build_id"]},
                headers=headers,
            )
            again = client.post(
                "/api/v1/covers/taste/retry",
                json={"build_id": build["build_id"]},
                headers=headers,
            )
            assert first.status_code == again.status_code == 200
            assert first.json()["build"]["state"] == "building"
            assert (
                first.json()["build"]["build_id"] == again.json()["build"]["build_id"]
            )
        built.openrouter.clear()
        built.service.wake(NOW + 1)
        assert [row[0] for row in built.service.read()["versions"]] == [1]


def test_a_retry_after_credit_is_added_is_sent_at_once(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A build refused for credit pauses its service. The owner's Try again
    does not wait for the pause's next check, since on a service only the
    profile uses no other question would end it (#2817)."""
    with _built(tmp_path) as built:
        now = [NOW]
        built.access._clock = built.service._clock = lambda: now[0]
        refused = _TasteOpenRouter(
            "k", MODEL, answer=OpenRouterReviewerError("quota_exhausted")
        )
        built.openrouter.append(refused)

        def retry() -> object:
            build = cast("dict[str, Any]", built.service.read()["build"])
            built.service.retry(build["build_id"])
            built.service.wake(now[0])
            return built.service.read()["build"]

        def sent() -> int:
            return sum(len(client.requests) for client in built.openrouter)

        opened: list[bool] = []
        open_build = built.access.open_taste_build

        def noted(*, owner: bool = False):
            opened.append(owner)
            return open_build(owner=owner)

        monkeypatch.setattr(built.access, "open_taste_build", noted)
        built.service.wake(NOW)
        assert (sent(), len(built.access.paused_services())) == (1, 1)
        now[0] = NOW + 60
        assert cast("dict[str, Any]", retry())["failure"] == "unavailable"
        assert (sent(), len(built.access.paused_services())) == (2, 1)
        # Every other question still waits for the pause.
        with pytest.raises(ReviewerAccessApplicationError, match="^quota_exhausted$"):
            open_build()
        refused.answer = None
        now[0] = NOW + 120
        assert retry() is None
        assert [row[0] for row in built.service.read()["versions"]] == [1]
        assert (sent(), built.access.paused_services()) == (3, ())
        assert opened == [False, True, True]


def test_profile_content_never_reaches_operational_output(
    tmp_path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with _built(tmp_path) as built:
        built.service.wake(NOW)
        [request] = built.openrouter[0].requests
        references = [reference for reference, _jpeg in request.images]
        # A failed build's history carries a closed code only.
        built.openrouter.clear()
        built.openrouter.append(
            _TasteOpenRouter("k", MODEL, answer=RuntimeError(f"echo {SENTINEL}"))
        )
        record_owner_cover_decisions(tmp_path, built.repository, 10, start=25)
        built.service.wake(NOW + 120)
        bundle = (
            SupportBundle(
                (
                    (
                        "operational_incidents",
                        lambda: support_preparation_incidents(
                            built.repository.operational_snapshot()
                        ),
                    ),
                )
            )
            .export()
            .decode()
        )
        failures = json.dumps(
            built.repository._connection.execute(
                "SELECT * FROM cover_taste_builds"
            ).fetchall()
        )
        status = json.dumps(built.repository.operational_snapshot(), default=str)
    captured = capsys.readouterr()
    outputs = {
        "stdout": captured.out,
        "stderr": captured.err,
        "log": caplog.text,
        "support bundle": bundle,
        "failure history": failures,
        "status": status,
    }
    for name, text in outputs.items():
        assert "SENTINELQUILL" not in text, name
        assert "taste_image_" not in text, name
        for reference in references:
            assert reference not in text, name
        assert "data:image" not in text, name
    assert '"unavailable"' in failures


OWNER_TEXT = "Drawn to OWNERQUILL painted art."
REPEATED = "Prefers a sharper copy of the same art."


def _owner_edits(built: _Built) -> None:
    """Edit rule 1, remove rule 2 and add a rule, each over HTTP."""
    edits: tuple[dict[str, object], ...] = (
        {"action": "edit", "number": 1, "text": OWNER_TEXT},
        {"action": "remove", "number": 2},
        {"action": "add", "section": "keep_or_switch", "text": "Keeps sharp art."},
    )
    with _client(built) as (client, headers):
        for version, body in enumerate(edits, start=1):
            response = client.post(
                "/api/v1/covers/taste/rules",
                json={"version": version, **body},
                headers=headers,
            )
            assert response.status_code == 200, response.text
        stale = client.post(
            "/api/v1/covers/taste/rules",
            json={"version": 1, "action": "remove", "number": 1},
            headers=headers,
        )
        assert (stale.status_code, stale.json()["error"]["code"]) == (409, "stale")
        assert OWNER_TEXT not in stale.text


def test_owner_edits_survive_a_rebuild_and_removed_rules_stay_out(tmp_path) -> None:
    """#1372 PR 2 E13: the builder is sent the kept rules and removed texts,
    and the rebuild keeps the owner's rules word for word and leaves out the
    model's repeats of a removed or replaced text."""
    with _built(tmp_path) as built:
        built.service.wake(NOW)
        _owner_edits(built)
        record_owner_cover_decisions(tmp_path, built.repository, 10, start=25)
        built.openrouter.clear()
        built.service.wake(NOW + 120)
        [client] = built.openrouter
        [request] = client.requests
        packet = json.loads(request.packet_document)
        assert packet["kept"] == [
            {"section": "drawn_to", "text": OWNER_TEXT},
            {"section": "keep_or_switch", "text": "Keeps sharp art."},
        ]
        assert packet["left_out"] == [REPEATED, SENTINEL]
        assert packet["budget"] == {"characters": 8_144, "rules": 38, "words": 1_192}
        with _client(built) as (http, headers):
            body = http.get("/api/v1/covers/taste", headers=headers).json()
        assert body["profile"]["kind"] == "built"
        assert body["profile"]["rules"] == [
            {
                "number": 1,
                "section": "drawn_to",
                "text": OWNER_TEXT,
                "provenance": "edited",
            },
            {
                "number": 2,
                "section": "keep_or_switch",
                "text": "Keeps sharp art.",
                "provenance": "owner",
            },
        ]
        assert [(row["version"], row["kind"]) for row in body["versions"]] == [
            (5, "built"),
            (4, "edited"),
            (3, "edited"),
            (2, "edited"),
            (1, "built"),
        ]
        versions = cast(
            "list[tuple[int, int, dict[str, Any]]]", built.service.read()["versions"]
        )
        # The newest version is first.
        document = versions[0][2]
        assert document["left_out"] == 2


def test_owner_rule_text_never_reaches_operational_output(
    tmp_path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with _built(tmp_path) as built:
        built.service.wake(NOW)
        _owner_edits(built)
        built.openrouter.clear()
        built.openrouter.append(
            _TasteOpenRouter("k", MODEL, answer=RuntimeError(f"echo {OWNER_TEXT}"))
        )
        record_owner_cover_decisions(tmp_path, built.repository, 10, start=25)
        built.service.wake(NOW + 120)
        bundle = (
            SupportBundle(
                (
                    (
                        "operational_incidents",
                        lambda: support_preparation_incidents(
                            built.repository.operational_snapshot()
                        ),
                    ),
                )
            )
            .export()
            .decode()
        )
        failures = json.dumps(
            built.repository._connection.execute(
                "SELECT * FROM cover_taste_builds"
            ).fetchall()
        )
        status = json.dumps(built.repository.operational_snapshot(), default=str)
    captured = capsys.readouterr()
    for name, text in {
        "stdout": captured.out,
        "stderr": captured.err,
        "log": caplog.text,
        "support bundle": bundle,
        "failure history": failures,
        "status": status,
    }.items():
        assert "OWNERQUILL" not in text, name
    assert '"unavailable"' in failures


def _taste_reading(path: Path, watermark: int) -> tuple[object, ...]:
    """Which choices were made, then those a build can use: the count, the
    count shown, those since `watermark`, and whether a cadence build is then
    due."""
    repository = open_repository(path, create=False)
    try:
        store = repository.cover_taste_store()
        made = [
            row[0]
            for row in repository._connection.execute(
                f"SELECT selection.selection_id {_ELIGIBLE} ORDER BY selection.rowid",
                (TASTE_MIN_ARTS,),
            )
        ]
        new = store._usable(watermark)
        return (
            made,
            store.eligible_count(),
            store.read()["eligible"],
            new,
            store.schedule(NOW + 86_400, True, 8),
        )
    finally:
        repository.close()


def _decide_then_regenerate(
    tmp_path: Path, count: int, at_25: Callable[[Any], None]
) -> tuple[Path, Path]:
    """`count` owner keeps, calling `at_25` with the store once 25 are made,
    and a copy of the store after the real `regenerate-derived`. Keeps: a
    regeneration keeps the owner's pointer to a keep, but repoints or clears
    one to a choice never written."""
    path = tmp_path / "reports.sqlite"
    repository = open_repository(path, cross_thread=True)
    try:
        store = repository.cover_taste_store()

        def first_build(_case_id: str) -> None:
            if store.eligible_count() == 25 and not store.read()["versions"]:
                assert store.schedule(NOW, True, 8)
                at_25(store)

        record_owner_cover_decisions(
            tmp_path, repository, count, keep=True, before_decision=first_build
        )
        regenerated = copied_store(repository, tmp_path / "regenerated")
    finally:
        repository.close()
    regenerate(regenerated)
    return path, regenerated


def _taste_body(root: Path, repository: SQLiteMetadataReportRepository) -> Any:
    """The owner's taste read over HTTP, through the shipped route."""

    def factory(key: str, model: str) -> _TasteOpenRouter:
        return _TasteOpenRouter(key, model)

    access = _reviewer_access(repository, factory)
    service = CoverTasteBuildService(
        repository.cover_taste_store,
        access,
        CoverArtifactStore(root / "artifacts", create=False).read_preview_digest,
        daily_limit=8,
        clock=lambda: NOW,
    )
    with _client(_Built(root, repository, access, service, [])) as (client, headers):
        response = client.get("/api/v1/covers/taste", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_a_build_waits_for_choices_it_can_use_after_a_regeneration(
    tmp_path,
) -> None:
    """ADR-0108: after a regeneration a new profile is built from choices
    made since. The copies still name every earlier choice, but the count
    shown, the thresholds and Try again read only choices a build can use:
    no build is due and no failure is shown, as before 25 picks, until 25 new
    choices make one due with inputs to send."""
    failed: list[str] = []

    def fail(store: Any) -> None:
        # The first build fails, so the next one is due 10 choices later.
        build_id = store.pending()
        store.fail(build_id, NOW, "unavailable")
        failed.append(build_id)

    path, regenerated = _decide_then_regenerate(tmp_path, 35, fail)
    (build_id,) = failed
    repository = open_repository(path, create=False)
    try:
        (watermark,) = repository._connection.execute(
            "SELECT selection_watermark FROM cover_taste_builds"
        ).fetchone()
    finally:
        repository.close()
    before = _taste_reading(path, watermark)
    assert before[1:] == (35, 35, 10, True)
    assert _taste_reading(regenerated, watermark) == (before[0], 0, 0, 0, False)
    # A store never regenerated left no pick out of its count (#2039).
    repository = open_repository(path, create=False, cross_thread=True)
    try:
        assert repository.cover_taste_store().read()["since_upgrade"] is False
    finally:
        repository.close()

    repository = open_repository(regenerated, create=False, cross_thread=True)
    try:
        store = repository.cover_taste_store()
        shown = store.read()
        # Today's state before 25 picks: no profile, no build, no failure.
        assert (shown["eligible"], shown["build"], shown["versions"]) == (0, None, [])
        # The count says it started again after the upgrade (#2039).
        assert shown["since_upgrade"] is True
        assert store.request_retry(build_id, NOW + 86_400, 8) is None
        assert store.decisions() == ()
        record_owner_cover_decisions(tmp_path, repository, 1, start=35, keep=True)
        body = _taste_body(tmp_path, repository)
        assert (body["chosen"], body["since_upgrade"], body["build"]) == (1, True, None)
        assert body["profile"] is None
        record_owner_cover_decisions(tmp_path, repository, 23, start=36, keep=True)
        assert (store.eligible_count(), store.schedule(NOW + 86_400, True, 8)) == (
            24,
            False,
        )
        record_owner_cover_decisions(tmp_path, repository, 1, start=59, keep=True)
        assert store.schedule(NOW + 86_400, True, 8)
        inputs = assemble_taste_inputs(
            store.decisions(),
            CoverArtifactStore(
                tmp_path / "artifacts", create=False
            ).read_preview_digest,
            kept=(),
            left_out=(),
        )
        assert inputs is not None
        assert (inputs.record["eligible"], inputs.record["included"]) == (25, 25)
    finally:
        repository.close()


def _succeed(store: Any, build_id: str) -> object:
    """End a claimed build with a one-rule profile."""
    return store.succeed(
        build_id,
        NOW,
        TasteProfile.from_output(
            {
                "sections": {
                    "drawn_to": ["Calm colour."],
                    "avoid": [],
                    "trade_offs": [],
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


def test_only_a_first_profile_is_scheduled_while_books_are_waiting(
    tmp_path,
) -> None:
    """#2979: the owner is told a first profile is being written, so it does
    not wait for the books; a later one waits until all are read."""
    repository = open_repository(tmp_path / "reports.sqlite", cross_thread=True)
    try:
        store = repository.cover_taste_store()
        record_owner_cover_decisions(tmp_path, repository, 24, keep=True)
        assert not store.schedule(NOW, True, 8, True)
        record_owner_cover_decisions(tmp_path, repository, 1, start=24, keep=True)
        assert store.schedule(NOW, True, 8, True)
        build_id = store.pending()
        assert build_id is not None
        assert store.claim(build_id, NOW, MODEL, 8) is None
        assert _succeed(store, build_id) == 1
        record_owner_cover_decisions(tmp_path, repository, 10, start=25, keep=True)
        assert not store.schedule(NOW, True, 8, True)
        assert store.schedule(NOW, True, 8)
    finally:
        repository.close()


def test_a_later_profile_is_not_paid_for_while_books_are_waiting(tmp_path) -> None:
    """#2979: a wake that says books are waiting asks for a first profile and
    for no later one, until one says that none are."""
    with _built(tmp_path) as built:
        built.service.wake(NOW, preparing=True)
        assert len(built.openrouter) == 1
        record_owner_cover_decisions(tmp_path, built.repository, 10, start=25)
        built.service.wake(NOW + 120, preparing=True)
        assert len(built.openrouter) == 1
        built.service.wake(NOW + 240)
        assert [len(client.requests) for client in built.openrouter] == [1, 1]


def test_a_profile_is_kept_after_a_regeneration(tmp_path) -> None:
    """A store with a profile keeps it after a regeneration, shows no
    failure, and rebuilds once it has 25 new choices a build can use."""

    def succeed(store: Any) -> None:
        build_id = store.pending()
        assert store.claim(build_id, NOW, MODEL, 8) is None
        assert _succeed(store, build_id) == 1

    _path, regenerated = _decide_then_regenerate(tmp_path, 26, succeed)
    repository = open_repository(regenerated, create=False, cross_thread=True)
    try:
        store = repository.cover_taste_store()
        shown = store.read()
        assert [version for version, *_ in shown["versions"]] == [1]
        assert (shown["eligible"], shown["build"]) == (0, None)
        assert not store.schedule(NOW + 86_400, True, 8)
        # As before a first profile, a build is due on 25 it can use.
        record_owner_cover_decisions(tmp_path, repository, 24, start=26, keep=True)
        assert not store.schedule(NOW + 86_400, True, 8)
        record_owner_cover_decisions(tmp_path, repository, 1, start=50, keep=True)
        assert store.schedule(NOW + 86_400, True, 8)
        assert [version for version, *_ in store.read()["versions"]] == [1]
    finally:
        repository.close()


@dataclass
class _TasteLab(_TasteOpenRouter):
    """A lab adapter for one pinned model: its key check passes, and it
    records the profile each build sends."""

    engine: str = ""
    profiles: list[bytes] = field(default_factory=list)

    def check(self) -> None:
        return None

    def run_taste_build(
        self,
        profile: bytes,
        request: AdmittedTasteBuildRequest,
        *,
        charge: QuestionCharge,
    ) -> TasteBuildReply:
        self.profiles.append(profile)
        return super().run_taste_build(profile, request, charge=charge)


def _ends_on(wanted: str) -> Callable[[AdmittedTasteJudgeRequest], TasteJudgeReply]:
    """A judge that ends each pick on the owner's cover, the only wide one, or
    on the one they passed over."""

    def answer(request: AdmittedTasteJudgeRequest) -> TasteJudgeReply:
        covers = json.loads(request.packet_document)["candidates"]
        assert {cover["width"] for cover in covers} == {301, 1200}
        [cover] = [c for c in covers if (c["width"] == 1200) == (wanted == "chosen")]
        verdict = (
            {"decision": "keep_current", "candidate": None}
            if cover["current"]
            else {"decision": "choose", "candidate": cover["reference"]}
        )
        return TasteJudgeReply(
            json.dumps({**verdict, "confidence": 90, "rules": [1]}), True
        )

    return answer


def _judge_questions(built: _Built) -> int:
    row = built.repository._connection.execute(
        "SELECT requests FROM reviewer_task_requests WHERE task='cover_taste_judge'"
    ).fetchone()
    return 0 if row is None else row[0]


def test_a_profile_that_goes_against_the_owners_picks_is_not_kept(tmp_path) -> None:
    """The judge reads the new rules on 12 of the picks before they are kept,
    on the profile's own model while no suggestion model is chosen (#1418)."""
    with _built(tmp_path, check=_ends_on("passed over")) as built:
        built.service.wake(NOW)
        state = built.service.read()
        assert cast("dict[str, Any]", state["build"])["failure"] == "unavailable"
        assert state["versions"] == []
        assert _judge_questions(built) == 12
    (tmp_path / "kept").mkdir(mode=0o700)
    with _built(tmp_path / "kept", check=_ends_on("chosen")) as built:
        built.service.wake(NOW)
        assert [row[0] for row in built.service.read()["versions"]] == [1]
        assert _judge_questions(built) == 12


@pytest.mark.parametrize(
    ("reply", "failure", "asked"),
    (
        # Eight answers are needed, so the fifth silence settles it.
        (TasteJudgeReply("not a verdict", True), "unavailable", 5),
        (TasteJudgeReply(None, False), "unknown_charge", 1),
    ),
)
def test_a_profile_nobody_could_check_is_not_kept(
    tmp_path, reply: TasteJudgeReply, failure: str, asked: int
) -> None:
    with _built(tmp_path, check=lambda _request: reply) as built:
        built.service.wake(NOW)
        state = built.service.read()
        assert cast("dict[str, Any]", state["build"])["failure"] == failure
        assert state["versions"] == []
        assert _judge_questions(built) == asked


def test_a_lost_check_answer_ends_the_build_though_its_first_write_fails(
    tmp_path,
) -> None:
    """The database is busy as the build is ended: the end is written once
    more, so no build is left running, and its day stops (#1418)."""

    def lost(_request: AdmittedTasteJudgeRequest) -> TasteJudgeReply:
        raise TasteChargeUnknownError

    with _built(tmp_path, check=lost) as built:
        store = built.repository.cover_taste_store()
        fail = store.fail
        refusals = [sqlite3.OperationalError("database is locked")]

        def busy_once(*args: Any, **options: Any) -> None:
            if refusals:
                raise refusals.pop()
            fail(*args, **options)

        store.fail = busy_once  # type: ignore[method-assign]
        built.service._repository = lambda: store
        with pytest.raises(sqlite3.OperationalError):
            built.service.wake(NOW)
        assert refusals == []
        assert _build_failure(built) == "unknown_charge"
        assert built.service.read()["versions"] == []
        assert built.repository._connection.execute(
            "SELECT state FROM cover_taste_builds"
        ).fetchall() == [("failed",)]
        assert built.repository._connection.execute(
            "SELECT stopped FROM reviewer_task_requests WHERE task='cover_taste_build'"
        ).fetchone() == ("unknown_charge",)


def test_a_rebuild_with_no_rule_beside_the_owners_keeps_theirs(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There is no new rule to ask the judge about, so the merge with the
    owner's rules decides, and the build is not paid for in vain (#1418)."""
    with _built(tmp_path) as built:
        built.service.wake(NOW)
        _owner_edits(built)
        record_owner_cover_decisions(tmp_path, built.repository, 10, start=25)
        asked = _judge_questions(built)
        sections: dict[str, list[str]] = {
            name: [] for name in ("drawn_to", "avoid", "trade_offs", "keep_or_switch")
        }
        monkeypatch.setattr(
            _TasteOpenRouter,
            "_answer",
            lambda _client, _request: TasteBuildReply({"sections": sections}, True),
        )
        built.service.wake(NOW + 120)
        version, _at, document = cast(
            "list[tuple[int, int, dict[str, Any]]]", built.service.read()["versions"]
        )[0]
        assert version == 5
        assert [rule["text"] for rule in document["rules"]] == [
            OWNER_TEXT,
            "Keeps sharp art.",
        ]
        assert _judge_questions(built) == asked


def _build_failure(built: _Built) -> str | None:
    build = cast("dict[str, Any] | None", built.service.read()["build"])
    return None if build is None else build["failure"]


@pytest.mark.parametrize(
    ("requests", "stopped", "failure"),
    ((0, "unknown_charge", "unknown_charge"), (4_989, None, "ceiling")),
)
def test_a_profile_is_not_paid_for_on_a_day_it_cannot_be_checked(
    tmp_path, requests: int, stopped: str | None, failure: str
) -> None:
    """The judge's day is stopped, or has room for 11 of the 12 questions."""
    with _built(tmp_path, check=_ends_on("chosen")) as built:
        built.repository._connection.execute(
            "INSERT INTO reviewer_task_requests(task,day,requests,stopped) "
            "VALUES('cover_taste_judge',?,?,?)",
            (NOW // 86_400, requests, stopped),
        )
        built.repository._connection.commit()
        built.service.wake(NOW)
        assert _build_failure(built) == failure
        assert built.openrouter == []
        assert _judge_questions(built) == requests


@pytest.mark.parametrize(("limit", "asked"), ((7, 0), (8, 8)))
def test_a_low_daily_limit_never_keeps_an_unchecked_profile(
    tmp_path, limit: int, asked: int
) -> None:
    """Too few questions a day to tell whether a profile goes against the
    owner: none is written. With just enough, one that does is refused."""
    with _built(tmp_path, check=_ends_on("passed over")) as built:
        built.service._judge_daily_limit = limit
        built.service.wake(NOW)
        assert _build_failure(built) == ("unavailable" if asked else "ceiling")
        assert built.service.read()["versions"] == []
        assert _judge_questions(built) == asked
        assert len(built.openrouter) == (1 if asked else 0)


def test_a_check_refused_at_the_daily_limit_names_the_limit(tmp_path) -> None:
    """The day filled up after the profile was asked for: the first refused
    question ends the build as the limit, not as an unreadable answer."""
    with _built(tmp_path) as built:

        def last(request: AdmittedTasteJudgeRequest) -> TasteJudgeReply:
            built.repository._connection.execute(
                "UPDATE reviewer_task_requests SET requests=5000 "
                "WHERE task='cover_taste_judge'"
            )
            built.repository._connection.commit()
            return _ends_on("chosen")(request)

        built.openrouter.append(_TasteOpenRouter("k", MODEL))
        checks: list[object] = []
        judge = built.access.open_taste_judge

        def opened(**options: bool):
            question = judge(**options)
            cast("Any", question[3])._client.verdict = last
            checks.append(options)
            return question

        built.access.open_taste_judge = opened  # type: ignore[method-assign]
        built.service.wake(NOW)
        assert _build_failure(built) == "ceiling"
        assert built.service.read()["versions"] == []
        # The opening before the build, the last question and the refused one.
        assert len(checks) == 3


def test_a_paused_check_service_costs_no_profile_and_try_again_goes_through(
    tmp_path,
) -> None:
    """The suggestion model runs on a service of its own that is out of
    credit: a scheduled build is not paid for, and the owner's Try again does
    not wait for the pause (#2817)."""
    with _built(tmp_path) as built:
        now = [NOW]
        built.access._clock = built.service._clock = lambda: now[0]
        out_of_credit = [True]

        def answer(request: AdmittedTasteJudgeRequest) -> TasteJudgeReply:
            if out_of_credit[0]:
                raise OpenRouterReviewerError("quota_exhausted")
            return _ends_on("chosen")(request)

        built.access._lab_factory = cast(
            "Any",
            lambda engine, key, model: _TasteLab(
                key, model, engine=engine, verdict=answer
            ),
        )
        built.access.configure_lab(
            "anthropic",
            built.access.read().revision,
            "synthetic-lab-key",
            "claude_sonnet",
            "cover_taste_judge",
        )

        def sent() -> int:
            return sum(len(client.requests) for client in built.openrouter)

        built.service.wake(NOW)
        assert (_build_failure(built), sent()) == ("unavailable", 1)
        assert len(built.access.paused_services()) == 1

        now[0] = NOW + 60
        record_owner_cover_decisions(tmp_path, built.repository, 10, start=25)
        built.service.wake(now[0])
        assert (_build_failure(built), sent()) == ("unavailable", 1)

        out_of_credit[0] = False
        now[0] = NOW + 120
        build = cast("dict[str, Any]", built.service.read()["build"])
        built.service.retry(build["build_id"])
        built.service.wake(now[0])
        assert [row[0] for row in built.service.read()["versions"]] == [1]
        assert (sent(), built.access.paused_services()) == (2, ())


def test_a_profile_is_written_by_a_lab_family_and_names_its_pinned_model(
    tmp_path,
) -> None:
    """A taste build on a lab runs the family's exact model with the lab
    profile, and the profile records that model (ADR-0109 s2)."""
    from mechanical_librarian.application.reviewer_contracts import lab_profile

    repository = open_repository(tmp_path / "reports.sqlite", cross_thread=True)
    labs: list[_TasteLab] = []

    def lab_factory(engine: str, key: str, model: str) -> _TasteLab:
        return _TasteLab(key, model, opened=cast("Any", labs), engine=engine)

    def no_openrouter(*_args: object) -> object:
        raise AssertionError("a lab build opens no OpenRouter client")

    access = ReviewerAccessOperations(
        repository.reviewer_access_store(),
        openrouter_factory=cast("OpenRouterFactory", no_openrouter),
        lab_factory=cast("Any", lab_factory),
    )
    try:
        record_owner_cover_decisions(tmp_path, repository, 25)
        access.configure_lab(
            "anthropic",
            access.read().revision,
            "synthetic-lab-key",
            "claude_sonnet",
            "cover_taste_build",
        )
        labs.clear()
        service = CoverTasteBuildService(
            repository.cover_taste_store,
            access,
            CoverArtifactStore(
                tmp_path / "artifacts", create=False
            ).read_preview_digest,
            daily_limit=8,
            clock=lambda: NOW,
        )
        assert service.read()["configured"] is True
        service.wake(NOW)
        [lab] = labs
        assert (lab.engine, lab.key, lab.model) == (
            "anthropic",
            "synthetic-lab-key",
            "claude-sonnet-5-5",
        )
        [request] = lab.requests
        assert len(request.images) == 50
        assert lab.profiles == [
            lab_profile("anthropic", "claude-sonnet-5-5", "cover_taste_build")
        ]
        [(_version, _created, document)] = cast(
            "list[tuple[int, int, dict[str, Any]]]", service.read()["versions"]
        )
        assert document["model"] == "claude-sonnet-5-5"
        assert document["rules"][0]["text"] == SENTINEL
    finally:
        repository.close()
