"""Taste judgements: storage, the daily ceiling, charge, cadence and order
(#1372 PR 4, J5-J7).

Fields are prepared by the real producers (`tests/support/cover_taste_library.py`);
the engine is a fake whose answers each test chooses.
"""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo

from mechanical_librarian.adapters.persistence import cover_taste_judge, schema
from mechanical_librarian.adapters.persistence.cover_taste_judge import (
    _DUE_ONE_SQL,
    _DUE_SQL,
    _PREVIEW_WALK_SQL,
    SQLiteCoverTasteJudgeRepository,
    request_taste_judge_retries,
    taste_preview_walk,
    validate_cover_taste_verdicts,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    MetadataReportError,
    open_repository,
)
from mechanical_librarian.adapters.persistence.reviewer_answers import (
    SQLiteReviewerAnswerStore,
)
from mechanical_librarian.adapters.persistence.schema import _COVER_TASTE_TRIGGERS
from mechanical_librarian.application.contained_reviewer_contract import (
    canonical_json,
)
from mechanical_librarian.application.cover_packet_semantics import (
    normalize_cover_preview,
)
from mechanical_librarian.application.cover_taste_contract import (
    TasteChargeUnknownError,
)
from mechanical_librarian.application.cover_taste_judge import (
    CoverTasteBackground,
    CoverTasteJudgeService,
    JudgeCandidate,
)
from mechanical_librarian.application.cover_taste_judge_contract import (
    AdmittedTasteJudgeRequest,
    TasteJudgeReply,
    taste_judge_answer_keys,
)
from mechanical_librarian.application.cover_taste_switching import (
    PREVIEW_CHECKED,
    PREVIEW_SWITCHES,
    TastePreviewWalk,
    taste_preview,
)
from mechanical_librarian.application.review_web import (
    CoverReadObservation,
    ReviewWebError,
)
from mechanical_librarian.application.reviewer_access import (
    ReviewerAccessApplicationError,
    ReviewerAccessOperations,
)
from mechanical_librarian.application.reviewer_contracts import (
    OpenRouterReviewerError,
    QuestionCharge,
)
from mechanical_librarian.domain.cover_automatic_decision import (
    SCHEMA_VERSION as COVER_AUTOMATIC_DECISION_SCHEMA,
)
from mechanical_librarian.domain.cover_taste import (
    TASTE_JUDGE_NOTICE_SECONDS,
    TASTE_JUDGE_OUTAGE_PAUSE_SECONDS,
    TASTE_JUDGE_SETTLE_SECONDS,
    TASTE_MIN_ARTS,
)
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.cover_taste import _Library, _version
from tests.support.cover_taste_judgements import (
    _choose,
    _judge,
    _other,
    _suggested,
    _taste,
)
from tests.support.cover_taste_library import WORKS, _library
from tests.support.question_charges import LedgerCharge, RecordingCharge, charged

NOW = 1_000_000
DAY = 86_400
Answer = Callable[[str, AdmittedTasteJudgeRequest], object]


def _verdict(request: AdmittedTasteJudgeRequest) -> TasteJudgeReply:
    """keep_current when a current cover was sent, else choose the first."""
    if request.current is not None:
        value: dict[str, object] = {
            "candidate": None,
            "confidence": 90,
            "decision": "keep_current",
            "rules": [1],
        }
    else:
        value = {
            "candidate": request.images[0][0],
            "confidence": 70,
            "decision": "choose",
            "rules": [2],
        }
    return TasteJudgeReply(canonical_json(value), True)


class _Client:
    """The engine: it sends each question, then answers it; `unsent` is
    raised before a question is sent, as a refused lookup is (#2189). Each
    question's charge, from `charging`, opens just before it is sent
    (ADR-0120)."""

    def __init__(self, library: _Library, answer: Answer | None = None) -> None:
        self.library = library
        self.answer = answer
        self.items: list[str] = []
        self.check: Callable[[], None] = lambda: None
        self.unsent: BaseException | None = None
        self.charging: Callable[[], QuestionCharge] = RecordingCharge
        # How often a question was about to be sent.
        self.opened = 0
        # Whether each question came with a count for the upgrade notice.
        self.counted: list[bool] = []

    def item(self, request: AdmittedTasteJudgeRequest) -> str:
        real = {reference for _opaque, reference in request.references}
        return next(
            item
            for item, consideration in self.library.considerations.items()
            if real
            <= {candidate["reference"] for candidate in consideration["candidates"]}
        )

    def run_taste_judge(
        self,
        _profile: bytes,
        request: AdmittedTasteJudgeRequest,
        *,
        sent: Callable[[], object] | None = None,
        owner: bool = False,
    ) -> TasteJudgeReply:
        self.counted.append(sent is not None)
        if self.unsent is not None:
            raise self.unsent

        def ask() -> TasteJudgeReply:
            if sent is not None:
                sent()
            item = self.item(request)
            self.items.append(item)
            self.check()
            answer = (
                _verdict(request) if self.answer is None else self.answer(item, request)
            )
            if isinstance(answer, BaseException):
                raise answer
            return cast(TasteJudgeReply, answer)

        self.opened += 1
        return charged(self.charging(), ask)

    def close(self) -> None:
        pass


class _Access:
    def __init__(self, client: _Client) -> None:
        self.client = client
        self.engine = "openrouter"
        self.out = False
        self.tasks: list[str] = []

    def current_taste_judge_model(self) -> str | None:
        return "example/vision"

    def suggestions_cleared(self, due: int) -> bool:
        return True

    def no_suggestions_due(self) -> None:
        return None

    def open_taste_judge(self, *, cleared: bool = False):
        if self.out:
            raise ReviewerAccessApplicationError("unreachable")
        return self.engine, "example/vision", b"profile", self.client

    def counting(self, task: str) -> Callable[[], None]:
        """Reviewer access's own count, over the library's store."""
        self.tasks.append(task)
        store = self.client.library.repository.reviewer_access_store()
        return ReviewerAccessOperations(
            store, openrouter_factory=lambda *_args: pytest.fail("no client")
        ).counting(cast(Any, task))


class _Clock:
    def __init__(self, now: int = NOW) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


def _service(
    library: _Library, client: _Client, clock: _Clock, limit: int = 50
) -> tuple[CoverTasteJudgeService, _Access]:
    store = library.repository.cover_taste_judge_store()
    access = _Access(client)
    client.charging = lambda: LedgerCharge(
        library.repository.reviewer_access_store(), "cover_taste_judge", clock, limit
    )
    service = CoverTasteJudgeService(
        lambda: store,
        access,  # type: ignore[arg-type]  # reason: the two methods the service reads
        library.artifacts.read_preview_digest,
        daily_limit=limit,
        clock=clock,
    )
    return service, access


def _works(*names: str) -> dict[str, dict[str, object]]:
    return {name: WORKS[name] for name in names}


def _rows(library: _Library) -> list[tuple[str, int, str, str | None]]:
    return [
        (library.item(consideration_id), version, state, failure)
        for consideration_id, version, state, failure in library.repository._connection.execute(
            "SELECT consideration_id,version,state,failure FROM cover_taste_judgements "
            "ORDER BY rowid"
        )
    ]


def _count(library: _Library) -> list[tuple[int, str | None]]:
    return library.repository._connection.execute(
        "SELECT requests,stopped FROM reviewer_task_requests "
        "WHERE task='cover_taste_judge'"
    ).fetchall()


@pytest.fixture
def library(tmp_path: Path):
    value = _library(tmp_path, _works("keep", "wrong_shape", "unreadable"))
    try:
        yield value
    finally:
        value.repository.close()


def test_verdicts_are_append_only_and_a_pair_is_attempted_once(library) -> None:
    _version(library.repository)
    client = _Client(library)
    service, _access = _service(library, client, _Clock())
    assert service.wake(NOW)
    connection = library.repository._connection
    for statement in (
        "UPDATE cover_taste_verdicts SET created_at=created_at+1",
        "DELETE FROM cover_taste_verdicts",
    ):
        with pytest.raises(
            sqlite3.IntegrityError, match="taste verdicts are append-only"
        ):
            connection.execute(statement)
    [(consideration_id, version)] = connection.execute(
        "SELECT consideration_id,version FROM cover_taste_judgements"
    ).fetchall()
    store = library.repository.cover_taste_judge_store()
    # The same cadence pair cannot be claimed or recorded again.
    assert store.claim(consideration_id, version, NOW, "example/vision", 50) is None
    with pytest.raises(sqlite3.IntegrityError):
        store.record(consideration_id, version, NOW)
    assert _count(library) == [(1, None)]
    document = json.loads(
        connection.execute("SELECT document FROM cover_taste_verdicts").fetchone()[0]
    )
    assert document["current_marker"] is True
    assert document["consideration_id"] == consideration_id


@pytest.mark.parametrize(
    ("statement", "last"), ((_DUE_SQL, 64), (_DUE_ONE_SQL, "cover_consideration_x"))
)
def test_the_due_statements_and_verdict_reads_search_their_indexes(
    library, statement: str, last: object
) -> None:
    policy, replay = library.repository._current_cover_authority
    plan = " ".join(
        row[-1]
        for row in library.repository._connection.execute(
            "EXPLAIN QUERY PLAN " + statement,
            (policy, replay, TASTE_MIN_ARTS, TASTE_MIN_ARTS, 1, 1, last),
        )
    )
    assert "SEARCH attempted USING COVERING INDEX cover_taste_judgements_pair" in plan
    assert "SEARCH retried USING INDEX cover_taste_judgements_pair" in plan
    assert "SEARCH verdict USING INDEX cover_taste_verdicts_consideration" in plan
    assert "SCAN attempted" not in plan and "SCAN verdict" not in plan
    assert "SCAN retried" not in plan
    assert "SCAN consideration" not in plan


def test_a_judgement_is_counted_before_dispatch_with_no_transaction_open(
    library, tmp_path: Path
) -> None:
    _version(library.repository)
    client = _Client(library)
    seen: list[object] = []

    def check() -> None:
        connection = library.repository._connection
        seen.append(connection.in_transaction)
        seen.append(_count(library))
        seen.append(
            connection.execute("SELECT state FROM cover_taste_judgements").fetchall()
        )
        other = sqlite3.connect(tmp_path / "application.sqlite3", timeout=0.5)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        finally:
            other.close()

    client.check = check
    service, _access = _service(library, client, _Clock())
    assert service.wake(NOW)
    assert seen == [False, [(1, None)], [("running",)]]


def test_the_ceiling_stops_dispatch_and_counts_failures(library) -> None:
    _version(library.repository)
    client = _Client(library, lambda _item, _request: TasteJudgeReply("not json", True))
    clock = _Clock()
    service, _access = _service(library, client, clock, limit=2)
    assert service.wake(NOW) and service.wake(NOW)
    assert service.wake(NOW) is False
    assert len(client.items) == 2
    assert [row[2:] for row in _rows(library)] == [("failed", "invalid_output")] * 2
    assert _count(library) == [(2, None)]
    # The next UTC day has its own count.
    clock.now = NOW + DAY
    assert service.wake(clock.now)
    assert len(client.items) == 3
    assert sorted(_count(library)) == [(1, None), (2, None)]


@pytest.mark.parametrize(
    ("answer", "failure", "stopped"),
    (
        (TasteChargeUnknownError("taste outcome unknown"), "unknown_charge", True),
        (TasteJudgeReply(None, False), "unknown_charge", True),
        (TasteJudgeReply("[]", True), "invalid_output", False),
    ),
)
def test_an_unknown_charge_stops_the_day(library, answer, failure, stopped) -> None:
    _version(library.repository)
    client = _Client(library, lambda _item, _request: answer)
    service, _access = _service(library, client, _Clock())
    assert service.wake(NOW)
    assert [row[2:] for row in _rows(library)] == [("failed", failure)]
    assert _count(library) == [(1, "unknown_charge" if stopped else None)]
    assert service.wake(NOW) is (not stopped)
    assert len(client.items) == (1 if stopped else 2)


def test_a_run_that_sends_no_verdict_pauses_the_judge_without_stopping_the_day(
    library,
) -> None:
    """A run that fails without a reply is `unavailable`: counted, never a
    stopped day, and judging pauses 600 seconds so an outage costs a few
    requests an hour."""
    _version(library.repository)
    client = _Client(
        library, lambda _item, _request: OpenRouterReviewerError("unreachable")
    )
    clock = _Clock()
    service, _access = _service(library, client, clock)
    assert service.wake(NOW)
    assert [row[2:] for row in _rows(library)] == [("failed", "unavailable")]
    assert _count(library) == [(1, None)]
    assert service.wake(NOW + TASTE_JUDGE_OUTAGE_PAUSE_SECONDS - 1) is False
    client.answer = None
    clock.now = NOW + TASTE_JUDGE_OUTAGE_PAUSE_SECONDS
    assert service.wake(clock.now)
    # The failed pair is not re-sent under the same version.
    assert len(client.items) == 2 and client.items[0] != client.items[1]


def test_an_engine_that_cannot_open_pauses_without_recording(library) -> None:
    _version(library.repository)
    client = _Client(library)
    service, access = _service(library, client, _Clock())
    access.out = True
    service.wake(NOW)
    assert _rows(library) == [] and _count(library) == []
    assert client.opened == 0
    access.out = False
    assert service.wake(NOW + TASTE_JUDGE_OUTAGE_PAUSE_SECONDS - 1) is False
    assert service.wake(NOW + TASTE_JUDGE_OUTAGE_PAUSE_SECONDS)


@pytest.mark.parametrize("code", ["quota_exhausted", "spending_limit"])
def test_a_check_another_question_took_pauses_without_recording(
    library, code: str
) -> None:
    """While its service is out of credit, a judgement whose turn another
    question took is refused unsent as its charge opens: not counted or
    recorded, and tried again after the outage pause (#2817, ADR-0120). One
    refused at the monthly limit stays due the same way (#2278)."""
    _version(library.repository)
    client = _Client(library)
    clock = _Clock()
    service, _access = _service(library, client, clock)
    ledger = client.charging
    client.charging = lambda: RecordingCharge(
        refuse=ReviewerAccessApplicationError(cast("Any", code))
    )
    service.wake(NOW)
    assert (client.opened, client.items) == (1, [])
    # It waits as a credit refusal's judgement does, uncounted; which item is
    # due first is not this test's.
    assert [row[1:] for row in _rows(library)] == [(1, "requested", None)]
    assert _count(library) == []
    client.charging = ledger
    clock.now = NOW + TASTE_JUDGE_OUTAGE_PAUSE_SECONDS
    assert service.wake(clock.now - 1) is False
    assert service.wake(clock.now)
    assert len(client.items) == 1 and _count(library) == [(1, None)]


def test_a_missing_preview_ends_the_attempt_unavailable_uncounted(library) -> None:
    _version(library.repository)
    client = _Client(library)
    service, _access = _service(library, client, _Clock())

    def missing(_digest: str) -> bytes:
        raise OSError("gone")

    service._read_preview = missing
    assert service.wake(NOW)
    assert client.items == []
    assert [row[2:] for row in _rows(library)] == [("failed", "unavailable")]
    assert _count(library) == []


def test_a_restart_ends_a_running_judgement_interrupted(library) -> None:
    version = _version(library.repository)
    store = library.repository.cover_taste_judge_store()
    due = store.due_one(store.due(version, 1)[0], version)
    assert due is not None
    assert store.claim(due.consideration_id, version, NOW, "example/vision", 50)
    client = _Client(library)
    service, _access = _service(library, client, _Clock())
    assert service.wake(NOW + 5)
    rows = _rows(library)
    assert rows[0][2:] == ("failed", "interrupted")
    assert rows[0][0] not in client.items
    # The interrupted claim was never sent, so only the wake's question counts
    # toward the day (ADR-0120).
    assert _count(library) == [(1, None)]


def test_a_version_settles_before_it_is_judged(library) -> None:
    _version(library.repository, created_at=NOW - TASTE_JUDGE_SETTLE_SECONDS + 1)
    client = _Client(library)
    service, _access = _service(library, client, _Clock())
    assert service.wake(NOW) is False
    assert service.wake(NOW + 1)


def test_a_new_version_rejudges_pending_suggestions_first(library) -> None:
    """S22: an older version's `choose` comes first, then fields whose last
    attempt failed; `keep_current` and `abstain` are not judged again."""
    _version(library.repository)
    client = _Client(
        library,
        lambda item, request: (
            TasteJudgeReply("{}", True) if item == "wrong_shape" else _verdict(request)
        ),
    )
    service, _access = _service(library, client, _Clock())
    while service.wake(NOW):
        pass
    assert sorted(client.items) == ["keep", "unreadable", "wrong_shape"]
    _version(library.repository, created_at=NOW)
    client.items.clear()
    client.answer = None
    later = NOW + TASTE_JUDGE_SETTLE_SECONDS + 60
    while service.wake(later):
        pass
    assert client.items == ["unreadable", "wrong_shape"]


def test_changed_is_called_at_most_every_ten_seconds_and_when_a_pass_ends(
    tmp_path: Path,
) -> None:
    library = _library(tmp_path, _works("keep", "wrong_shape", "unreadable"))
    _version(library.repository)
    client = _Client(library)
    service, _access = _service(library, client, _Clock())
    calls: list[int] = []
    for now in (NOW, NOW + 1, NOW + TASTE_JUDGE_NOTICE_SECONDS, NOW + 11):

        def changed(at: int = now) -> None:
            calls.append(at)

        service.wake(now, changed)
    assert calls == [NOW, NOW + TASTE_JUDGE_NOTICE_SECONDS, NOW + 11]
    assert len(client.items) == 3
    library.repository.close()


def test_the_background_lane_withdraws_stale_switches_before_a_build() -> None:
    """One step per wake (ADR-0095 K6, #2382): stale unwritten taste switches
    are revoked first, before a due build; else a due build; else a taste
    switch admitted (#1372 PR 5); else at most one judgement."""
    calls: list[str] = []

    class _Lane:
        def __init__(self, name: str, ran: bool) -> None:
            self.name, self.ran = name, ran

        def wake(
            self, _now: int, _changed: object = None, preparing: bool = False
        ) -> bool:
            calls.append(f"{self.name} preparing" if preparing else self.name)
            return self.ran

    class _Switching:
        def __init__(self, retired: bool, admitted: bool) -> None:
            self.retired, self.admitted = retired, admitted

        def retire(self, _now: int) -> bool:
            calls.append("retire")
            return self.retired

        def admit(self, _now: int) -> bool:
            calls.append("admit")
            return self.admitted

    def wake(
        retired: bool, build: bool, admitted: bool, preparing: bool = False
    ) -> list[str]:
        calls.clear()
        changed: list[str] = []
        ran = CoverTasteBackground(
            _Lane("build", build),  # type: ignore[arg-type]  # reason: wake-only lanes
            _Lane("judge", True),  # type: ignore[arg-type]  # reason: as above
            _Switching(retired, admitted),  # type: ignore[arg-type]  # reason: as above
        ).wake(1, lambda: changed.append("changed"), preparing)
        assert ran is (retired or build or admitted or not preparing)
        return [*calls, *changed]

    # A due build waits for the withdrawal, which tells the browser.
    assert wake(True, True, True) == ["retire", "changed"]
    assert wake(False, True, True) == ["retire", "build"]
    assert wake(False, False, True) == ["retire", "build", "admit", "changed"]
    assert wake(False, False, False) == ["retire", "build", "admit", "judge"]
    # While books are waiting, everything but a paid comparison runs (#2979).
    assert wake(True, True, True, True) == ["retire", "changed"]
    assert wake(False, True, True, True) == ["retire", "build preparing"]
    assert wake(False, False, True, True) == [
        "retire",
        "build preparing",
        "admit",
        "changed",
    ]
    assert wake(False, False, False, True) == ["retire", "build preparing", "admit"]


def test_switching_retires_and_admits_as_separate_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`retire` only revokes and `admit` never revokes, and neither touches
    the store until a qualification record exists (#2382)."""
    from mechanical_librarian.application import cover_taste_switching

    calls: list[str] = []

    class _Store:
        def retire_switches(self, _now: int, limit: int) -> int:
            calls.append(f"retire {limit}")
            return 1

        def taste_switching(self) -> bool:
            calls.append("switching")
            return False

    store = _Store()
    switching = cover_taste_switching.CoverTasteSwitching(lambda: store)  # type: ignore[arg-type, return-value]  # reason: two-method store
    monkeypatch.setattr(cover_taste_switching, "taste_replacement_record", lambda: None)
    assert not switching.retire(1)
    assert not switching.admit(1)
    assert calls == []

    monkeypatch.setattr(
        cover_taste_switching, "taste_replacement_record", lambda: object()
    )
    assert switching.retire(1)
    assert calls == [f"retire {cover_taste_switching.RETIRE_LIMIT}"]
    assert not switching.admit(1)
    assert calls[1:] == ["switching"]


def test_binding_admission_reaches_every_aggregate_store(tmp_path: Path) -> None:
    """The judge store shares the runtime's admission and connection lock, as
    every other aggregate does, so its reads and writes queue with foreground
    work instead of meeting it as a busy database."""
    import threading

    from mechanical_librarian.adapters.persistence.metadata_reports import (
        open_repository,
    )
    from mechanical_librarian.application.operation_admission import (
        OperationAdmission,
    )

    repository = open_repository(tmp_path / "state.sqlite")
    try:
        admission = OperationAdmission()
        repository.bind_operation_admission(admission, threading.RLock())
        stores = {
            name: value
            for name, value in vars(repository).items()
            if hasattr(value, "bind_operation_admission")
            and hasattr(value, "_admission")
        }
        assert "_cover_taste_judge" in stores
        unbound = sorted(
            name for name, store in stores.items() if store._admission is not admission
        )
        assert unbound == []
    finally:
        repository.close()


def test_a_lost_verdict_write_after_a_usage_reported_reply_ends_unavailable(
    library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reply was admitted and its usage reported, so a verdict write lost
    afterwards is no fault of the reply: the attempt ends `unavailable`, and
    the day is not stopped."""
    _version(library.repository)
    client = _Client(library)
    service, _access = _service(library, client, _Clock())

    def lost(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(SQLiteCoverTasteJudgeRepository, "succeed", lost)
    with pytest.raises(sqlite3.OperationalError):
        service.wake(NOW)
    assert [row[2:] for row in _rows(library)] == [("failed", "unavailable")]
    assert _count(library) == [(1, None)]


def test_at_most_one_skip_and_one_due_scan_per_wake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A field the full report leaves with one alternative is skipped one per
    wake, so preparation runs between skips; each wake scans at most once."""
    works = {
        "larger_copy_alone": WORKS["larger_copy_alone"],
        "larger_copy_again": WORKS["larger_copy_alone"],
        "larger_copy_third": WORKS["larger_copy_alone"],
    }
    library = _library(tmp_path, works)
    try:
        _version(library.repository)
        scans: list[int] = []
        due = SQLiteCoverTasteJudgeRepository.due

        def counted(
            self: SQLiteCoverTasteJudgeRepository, version: int, limit: int
        ) -> tuple[str, ...]:
            scans.append(limit)
            return due(self, version, limit)

        monkeypatch.setattr(SQLiteCoverTasteJudgeRepository, "due", counted)
        client = _Client(library)
        service, _access = _service(library, client, _Clock())
        for wake in range(1, 4):
            assert service.wake(NOW)
            assert [row[2:] for row in _rows(library)] == [("skipped", None)] * wake
            assert len(scans) == 1
        # The batch is spent: the next wake scans once, finds nothing, idles.
        assert service.wake(NOW) is False
        assert len(scans) == 2
        assert client.items == [] and _count(library) == []
    finally:
        library.repository.close()


def _automatic(library: _Library, item: str, consideration_id: str, tag: str) -> None:
    """An automatic cover decision answering `item` from `consideration_id`."""
    connection = library.repository._connection
    connection_name, library_name, item_id = connection.execute(
        "SELECT connection_name,library_name,item_id FROM current_review_packages "
        "WHERE review_case_id=?",
        (library.cases[item],),
    ).fetchone()
    selection = "cover_selection_" + tag * 64
    connection.execute(
        "INSERT INTO automatic_cover_selections VALUES(?,?,?,?,?,?,?,?,?)",
        (
            selection,
            connection_name,
            library_name,
            item_id,
            "automatic_decision_" + tag * 64,
            consideration_id,
            None,
            1,
            json.dumps(
                {
                    "decision_document": json.dumps(
                        {"schema_version": COVER_AUTOMATIC_DECISION_SCHEMA}
                    )
                }
            ),
        ),
    )
    connection.execute(
        "INSERT INTO automatic_cover_pointers VALUES(?,?,?,?)",
        (connection_name, library_name, item_id, selection),
    )
    connection.commit()


def test_a_field_an_automatic_decision_answered_is_not_due(library) -> None:
    """An automatic decision from the field's own consideration answered it,
    as Covers' stage reads; one from an older consideration did not."""
    version = _version(library.repository)
    considerations = {
        item: library.considerations[item]["consideration_id"]
        for item in ("keep", "wrong_shape", "unreadable")
    }
    _automatic(library, "keep", considerations["keep"], "a")
    _automatic(library, "wrong_shape", considerations["unreadable"], "b")
    store = library.repository.cover_taste_judge_store()
    due = store.due(version, 64)
    assert {library.item(consideration_id) for consideration_id in due} == {
        "wrong_shape",
        "unreadable",
    }
    assert store.due_one(considerations["keep"], version) is None
    assert store.due_one(considerations["wrong_shape"], version) is not None


def _png(text: str) -> bytes:
    buffer = io.BytesIO()
    info = PngInfo()
    info.add_text("Comment", text)
    Image.new("RGBA", (32, 48), (40, 90, 160, 255)).save(buffer, "PNG", pnginfo=info)
    return buffer.getvalue()


def test_only_a_larger_copy_may_send_its_stored_preview_as_transport(
    library,
) -> None:
    """A larger copy records its stored preview's digest as its transport; any
    other candidate must record the canonical PNG's."""
    stored = _png("not canonical")
    stored_digest = hashlib.sha256(stored).hexdigest()
    canonical = normalize_cover_preview(stored, source_sha256=stored_digest).digest
    assert canonical != stored_digest
    service, _access = _service(library, _Client(library), _Clock())
    service._read_preview = lambda _digest: stored

    def candidate(transport: str, larger_copy: bool) -> JudgeCandidate:
        return JudgeCandidate(
            "cover-a", False, 32, 48, stored_digest, transport, larger_copy
        )

    [image] = service._seal((candidate(stored_digest, True),))
    assert image.transport_sha256 == canonical
    [image] = service._seal((candidate(canonical, False),))
    assert image.transport_sha256 == canonical
    with pytest.raises(ValueError, match="cover preview changed"):
        service._seal((candidate(stored_digest, False),))


def _judged_verdict(library: _Library) -> None:
    _version(library.repository)
    service, _access = _service(library, _Client(library), _Clock())
    assert service.wake(NOW)
    library.repository._connection.commit()


def _rewrite_verdict(library: _Library, column: str, value: str) -> None:
    """Replace one stored verdict column, as only a direct database edit could."""
    connection = library.repository._connection
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("DROP TRIGGER cover_taste_verdicts_no_update")
    connection.execute(f"UPDATE cover_taste_verdicts SET {column}=?", (value,))
    connection.execute(_COVER_TASTE_TRIGGERS["cover_taste_verdicts_no_update"])
    connection.commit()
    connection.execute("PRAGMA foreign_keys=ON")


@pytest.fixture
def versions_unchecked(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_version` seeds a bare profile version, which the version validator
    (tested in `test_cover_taste_persistence`) refuses; only the verdicts are
    checked here."""
    monkeypatch.setattr(schema, "validate_cover_taste_versions", lambda _c: None)


def test_open_accepts_the_verdict_a_judgement_wrote(
    tmp_path: Path, versions_unchecked: None
) -> None:
    library = _library(tmp_path, _works("keep"))
    _judged_verdict(library)
    validate_cover_taste_verdicts(library.repository._connection)
    library.repository.close()
    open_repository(tmp_path / "application.sqlite3").close()


@pytest.mark.parametrize(
    "change",
    [
        {"rules": [99]},
        {"rules": [1, 1]},
        {"rules": []},
        {"confidence": 101},
        {"version": 2},
        {"consideration_id": "cover_consideration_" + "0" * 64},
        {"current_marker": False},
        {"decision": "choose"},
        {"engine": "elsewhere"},
        # Codex is no longer an engine a judgement runs on (ADR-0109).
        {"engine": "codex"},
        {"packet_sha256": "X" * 64},
        {"note": "x"},
        None,
    ],
    ids=[
        "rule-not-in-version",
        "rule-repeat",
        "no-rule",
        "confidence-over-100",
        "other-version",
        "other-consideration",
        "not-current",
        "choose-without-candidate",
        "engine",
        "codex",
        "digest",
        "extra-key",
        "not-canonical",
    ],
)
def test_open_refuses_a_verdict_no_judgement_wrote(
    tmp_path: Path, versions_unchecked: None, change: dict[str, object] | None
) -> None:
    library = _library(tmp_path, _works("keep"))
    _judged_verdict(library)
    value = json.loads(
        library.repository._connection.execute(
            "SELECT document FROM cover_taste_verdicts"
        ).fetchone()[0]
    )
    document = (
        json.dumps(value, indent=1)
        if change is None
        else canonical_json({**value, **change})
    )
    _rewrite_verdict(library, "document", document)
    library.repository.close()
    with pytest.raises(MetadataReportError):
        open_repository(tmp_path / "application.sqlite3")


@pytest.mark.parametrize("engine", ["anthropic", "openai", "openrouter"])
def test_open_admits_a_verdict_from_each_live_engine(
    tmp_path: Path, versions_unchecked: None, engine: str
) -> None:
    library = _library(tmp_path, _works("keep"))
    _judged_verdict(library)
    value = json.loads(
        library.repository._connection.execute(
            "SELECT document FROM cover_taste_verdicts"
        ).fetchone()[0]
    )
    _rewrite_verdict(library, "document", canonical_json({**value, "engine": engine}))
    validate_cover_taste_verdicts(library.repository._connection)
    library.repository.close()


def test_open_refuses_a_verdict_without_its_succeeded_judgement(
    tmp_path: Path,
) -> None:
    library = _library(tmp_path, _works("keep"))
    _judged_verdict(library)
    _rewrite_verdict(library, "judgement_id", "taste_judgement_" + "0" * 32)
    with pytest.raises(ValueError, match="taste verdict is invalid"):
        validate_cover_taste_verdicts(library.repository._connection)
    library.repository.close()


def test_a_due_read_captures_provider_fetching_once_instead_of_per_row(
    library,
) -> None:
    """With an observation bound, the due read takes provider fetching from
    one capture and never asks the recovery store row by row (review S1)."""
    version = _version(library.repository)
    repository = library.repository
    store = repository.cover_taste_judge_store()
    expected = store.due(version, 64)
    assert len(expected) >= 2
    fetches = captures = 0

    def fetching(*_facts: str) -> bool:
        nonlocal fetches
        fetches += 1
        return False

    def capture():
        nonlocal captures
        captures += 1
        return (repository._current_cover_authority, frozenset())

    repository.bind_cover_consideration_currentness(fetching)
    assert store.due(version, 64) == expected
    assert fetches > 0  # unbound: every current row asks the store
    fetches = 0
    repository.bind_cover_read_observation(capture)
    assert store.due(version, 64) == expected
    assert (captures, fetches) == (1, 0)


_JUDGE_READERS: dict[str, Callable[[Any, int], object]] = {
    "judge_read": lambda repository, _version: (
        repository.cover_taste_store().judge_read(NOW, 50)
    ),
    "due": lambda repository, version: repository.cover_taste_judge_store().due(
        version, 64
    ),
}


def _observed(library: _Library) -> tuple[Any, int, list[CoverReadObservation]]:
    """Bind admission and a capture whose every observation is a new object."""
    import threading

    from mechanical_librarian.application.operation_admission import (
        OperationAdmission,
    )

    repository = library.repository
    version = _version(repository)
    admission = OperationAdmission()
    repository.bind_operation_admission(admission, threading.RLock())
    captured: list[CoverReadObservation] = []

    def capture() -> CoverReadObservation:
        policy, replay = repository._current_cover_authority
        assert policy is not None and replay is not None
        observation: CoverReadObservation = ((policy, replay), frozenset())
        captured.append(observation)
        return observation

    repository.bind_cover_read_observation(capture)
    return admission, version, captured


@pytest.mark.parametrize("reader", sorted(_JUDGE_READERS))
def test_each_cover_reader_alone_reads_and_one_thread_refuses_a_second_observation(
    library, reader
) -> None:
    """Controls for the race below: each reader alone succeeds with the
    capture bound, and one thread still cannot install a second observation."""
    repository = library.repository
    _admission, version, captured = _observed(library)
    _JUDGE_READERS[reader](repository, version)
    with repository.browse_observation():
        repository.count_current_review_cases(None)
        with (
            pytest.raises(MetadataReportError),
            repository.install_browse_observation(captured[0]),
        ):
            pass
    assert repository._cover_read_observation is None


@pytest.mark.parametrize("order", ["browse_first", "judge_first"])
@pytest.mark.parametrize("reader", sorted(_JUDGE_READERS))
def test_a_browse_read_and_a_judge_read_queue_instead_of_refusing_each_other(
    library, reader, order
) -> None:
    """A Covers browse read and a taste or judge read on two threads both
    complete, in either order, with their solo results; a judge reader waiting
    for admission has installed no observation (#2158)."""
    import threading

    repository = library.repository
    admission, version, captured = _observed(library)
    hold, entered = threading.Event(), threading.Event()
    hold.set()

    def browse() -> object:
        with repository.browse_observation():
            entered.set()
            hold.wait(10)
            return repository.count_current_review_cases(None)

    solo = {"browse": browse(), "judge": _JUDGE_READERS[reader](repository, version)}
    hold.clear()
    entered.clear()
    results: dict[str, object] = {}
    errors: dict[str, BaseException] = {}

    def run(name: str, read: Callable[[], object]) -> threading.Thread:
        def target() -> None:
            try:
                results[name] = read()
            except BaseException as error:
                errors[name] = error
            finally:
                with admission._condition:
                    admission._condition.notify_all()

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread

    def until(ready: Callable[[], bool]) -> bool:
        with admission._condition:
            return admission._condition.wait_for(ready, timeout=10)

    def judge() -> object:
        return _JUDGE_READERS[reader](repository, version)

    held = False
    threads: list[threading.Thread] = []
    first = len(captured)
    try:
        if order == "browse_first":
            threads.append(run("browse", browse))
            assert entered.wait(10)
            threads.append(run("judge", judge))
            queued = until(lambda: bool(admission._waiting) or "judge" in errors)
            installed = repository._cover_read_observation
            expected = captured[first]
        else:
            hold.set()
            admission.acquire()
            held = True
            threads.append(run("judge", judge))
            queued = until(lambda: len(admission._waiting) == 1 or "judge" in errors)
            installed = repository._cover_read_observation
            expected = None
            threads.append(run("browse", browse))
            until(lambda: len(admission._waiting) == 2 or bool(errors))
    finally:
        if held:
            admission.release()
        hold.set()
        for thread in threads:
            thread.join(10)
    assert not any(thread.is_alive() for thread in threads)
    assert errors == {}
    assert queued
    assert installed is expected
    assert results == solo
    assert repository._cover_read_observation is None


# K7: the preview walks what the judge stored under the version in use.
_PREVIEW_PLAN = {
    "keep": ("choose", 70, [1]),
    "keep_many": ("choose", 90, [1, 2]),
    "wrong_shape": ("choose", 80, [2]),
    "below_floor": ("choose", 75, [3]),
}


@pytest.fixture
def previewed(tmp_path: Path):
    value = _library(
        tmp_path,
        _works("keep", "keep_many", "wrong_shape", "below_floor", "unreadable"),
    )
    _version(value.repository)
    try:
        yield value
    finally:
        value.repository.close()


def _walk(
    library: _Library, protection: str, checked: int = 100, switches: int = 5
) -> TastePreviewWalk:
    return taste_preview_walk(
        library.repository._connection,
        library.repository._current_cover_authority,
        protection,
        checked,
        switches,
    )


def _found(library: _Library, walk: TastePreviewWalk) -> list[tuple[str, object]]:
    return [
        (
            next(
                item
                for item, case in library.cases.items()
                if case == switch.review_case_id
            ),
            switch.answer,
        )
        for switch in walk.switches
    ]


def test_the_preview_shows_five_switches_among_100_checked_covers() -> None:
    assert (PREVIEW_SWITCHES, PREVIEW_CHECKED) == (5, 100)


def test_the_preview_walk_stops_at_its_switch_and_checked_bounds(previewed) -> None:
    """Each current comparison's newest verdict is one checked cover; the
    walk stops at the last switch it may show, or when it has checked its
    bound, oldest verdict first."""
    _judge(previewed, {**_PREVIEW_PLAN, "unreadable": ("choose", 60, [1])})
    walk = _walk(previewed, "unprotected")
    order = [item for item, _answer in _found(previewed, walk)]
    # `unreadable` is a suggestion the stage holds, never a switch.
    assert sorted(order) == ["below_floor", "keep", "keep_many", "wrong_shape"]
    assert walk.checked == 5
    two = _walk(previewed, "unprotected", switches=2)
    assert [item for item, _answer in _found(previewed, two)] == order[:2]
    # The walk ends at the second switch: at most one non-switch before it.
    assert 2 <= two.checked <= 3
    one = _walk(previewed, "unprotected", checked=1)
    assert one.checked == 1 and len(one.switches) <= 1


@pytest.mark.parametrize(
    ("check", "answer"), (("recording_decides", False), ("avoidable_tie_in", True))
)
def test_the_preview_leaves_out_what_automatic_would_only_suggest(
    previewed, monkeypatch: pytest.MonkeyPatch, check: str, answer: bool
) -> None:
    """An audiobook's confirmed cover, and a film or TV cover that should wait
    (#1418): the preview asks what admission asks."""
    _judge(previewed, _PREVIEW_PLAN)
    shown = {row.reference for row in _walk(previewed, "unprotected").switches}
    asked = []

    def shared(*arguments: object) -> bool:
        asked.append(arguments)
        return answer

    monkeypatch.setattr(cover_taste_judge, check, shared)
    assert _walk(previewed, "unprotected").switches == ()
    assert len(asked) == len(_PREVIEW_PLAN)
    if check == "recording_decides":
        assert {state for _report, state in asked} <= {"confirmed", "unknown"}
    else:
        assert {chosen["reference"] for _covers, chosen, _sources in asked} == shown


def test_protected_shows_only_switches_that_cure_a_fault(previewed) -> None:
    _judge(previewed, _PREVIEW_PLAN)
    protected = _walk(previewed, "protected")
    assert sorted(item for item, _answer in _found(previewed, protected)) == [
        "below_floor",
        "wrong_shape",
    ]
    assert {switch.reason for switch in protected.switches} == {
        "below_floor",
        "wrong_shape",
    }
    unprotected = _walk(previewed, "unprotected")
    reasons = {
        item: switch.reason
        for (item, _answer), switch in zip(
            _found(previewed, unprotected), unprotected.switches, strict=True
        )
    }
    assert reasons["keep"] is None and reasons["keep_many"] is None
    # The cited rules come from the version in use, in the verdict's order.
    keep_many = next(
        switch
        for (item, _answer), switch in zip(
            _found(previewed, unprotected), unprotected.switches, strict=True
        )
        if item == "keep_many"
    )
    assert [number for number, _section, _text in keep_many.rules] == [1, 2]
    assert keep_many.reference == _suggested(previewed, "keep_many")


def test_an_answered_switch_keeps_its_answer_and_any_other_leaves(previewed) -> None:
    _judge(previewed, _PREVIEW_PLAN)
    _choose(previewed, "wrong_shape", _suggested(previewed, "wrong_shape"), NOW + 5)
    _choose(previewed, "below_floor", None, NOW + 5)
    _choose(
        previewed,
        "keep_many",
        _other(previewed, "keep_many", _suggested(previewed, "keep_many")),
        NOW + 5,
    )
    walk = _walk(previewed, "unprotected")
    assert dict(_found(previewed, walk)) == {
        "wrong_shape": "looks_right",
        "below_floor": "kept_current",
        "keep": None,
    }
    # An answered cover was still checked.
    assert walk.checked == 4


def test_a_switch_chosen_under_an_earlier_version_is_a_rerun(previewed) -> None:
    taste = _taste(previewed)
    assert taste.preview("unprotected")["state"] == "checking"
    _judge(previewed, _PREVIEW_PLAN)
    first = taste.preview("unprotected")
    assert first["rerun"] is False
    assert first["state"] == "done"
    assert first["version"] == 1
    _version(previewed.repository, created_at=NOW)
    later = NOW + TASTE_JUDGE_SETTLE_SECONDS + 60
    # Nothing is judged under the new version yet: nothing checked, checking.
    waiting = taste.preview("unprotected")
    assert (waiting["version"], waiting["checked"], waiting["found"]) == (2, 0, [])
    assert waiting["state"] == "checking"
    _judge(previewed, {"wrong_shape": ("choose", 80, [2])}, later)
    again = taste.preview("protected")
    assert [item["review_case_id"] for item in again["found"]] == [
        previewed.cases["wrong_shape"]
    ]
    assert again["rerun"] is True
    # Every other field was attempted under version 2 and failed: none is due.
    assert again["state"] == "done"


def test_the_preview_document_names_both_covers_and_closes_on_five(
    previewed,
) -> None:
    _judge(previewed, _PREVIEW_PLAN)
    taste = _taste(previewed)
    document = taste.preview("protected")
    assert document["schema_version"] == "review-taste-preview-v1"
    item = next(
        row
        for row in cast("list[dict[str, Any]]", document["found"])
        if row["review_case_id"] == previewed.cases["wrong_shape"]
    )
    consideration = previewed.considerations["wrong_shape"]
    assert item["new"]["url"] == (
        f"/api/v1/review-cases/{previewed.cases['wrong_shape']}/cover-considerations/"
        f"{consideration['consideration_id']}/images/{_suggested(previewed, 'wrong_shape')}"
    )
    assert item["current"]["url"].startswith("/api/v1/library/cover?")
    assert item["reason"] == "wrong_shape"
    assert item["answer"] is None
    assert [rule["number"] for rule in item["rules"]] == [2]
    with pytest.raises(ReviewWebError):
        taste.preview("everything")
    five = taste_preview(
        TastePreviewWalk(1, 7, (_walk(previewed, "protected").switches[0],) * 5, True)
    )
    assert five["state"] == "done"
    assert taste_preview(TastePreviewWalk(1, 100, (), True))["state"] == "done"
    assert taste_preview(TastePreviewWalk(1, 99, (), True))["state"] == "checking"


def test_the_preview_walk_reads_through_the_version_index(previewed) -> None:
    plan = " ".join(
        row[-1]
        for row in previewed.repository._connection.execute(
            "EXPLAIN QUERY PLAN " + _PREVIEW_WALK_SQL, (1, 100)
        )
    )
    assert "SEARCH verdict USING INDEX cover_taste_verdicts_version" in plan
    assert "SCAN verdict" not in plan
    assert "USE TEMP B-TREE" not in plan


def _successor_case(library: _Library, item: str) -> str:
    """Publish `item` again with another publisher, so it is reviewed as a
    new case whose cover is compared afresh, and return the new case."""
    repository = library.repository
    report = MetadataReport.from_json(
        repository._connection.execute(
            "SELECT document FROM metadata_reports WHERE report_id=?",
            (library.considerations[item]["report_id"],),
        ).fetchone()[0]
    )
    target = report.target
    successor = MetadataReport.create(
        target=replace(
            target,
            fields=tuple(
                TargetField(field.destination, TargetFieldState.VALUE, "Elsewhere")
                if field.destination.value == "publisher"
                else field
                for field in target.fields
            ),
        ),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=report.providers,
        cover_sources=report.cover_sources,
    )
    repository.publish(successor, lambda: True, expected_current=report.report_id)
    proposal_set = evaluate_report(successor)
    repository.publish_proposal(proposal_set)
    case_id = json.loads(repository.admit_review_case(proposal_set))["review_case_id"]
    assert case_id != library.cases[item]
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )
    proposal = next(row for row in case.proposals if row["destination"] == "cover")
    ensured = library.service.ensure(case_id, successor.to_json(), proposal)
    library.considerations[item] = json.loads(
        repository._connection.execute(
            "SELECT document FROM cover_considerations WHERE consideration_id=?",
            (ensured["consideration_id"],),
        ).fetchone()[0]
    )
    library.cases[item] = case_id
    return case_id


def test_the_preview_shows_a_work_once_from_its_current_case(previewed) -> None:
    """A work reviewed again as a new case keeps a comparison pointer on its
    earlier case. The preview reads only the current case: the earlier one's
    verdict is not shown or counted, and once the new comparison is judged
    the work shows once, from the case the owner can answer."""
    plan = {"keep": ("choose", 70, [1])}
    _judge(previewed, plan)
    earlier = previewed.cases["keep"]
    assert [
        switch.review_case_id for switch in _walk(previewed, "unprotected").switches
    ] == [earlier]
    current = _successor_case(previewed, "keep")
    assert previewed.repository._connection.execute(
        "SELECT count(*) FROM current_cover_considerations WHERE review_case_id=?",
        (earlier,),
    ).fetchone() == (1,)
    waiting = _walk(previewed, "unprotected")
    assert (waiting.checked, waiting.switches) == (0, ())
    _judge(previewed, plan, NOW + TASTE_JUDGE_SETTLE_SECONDS + 60)
    walk = _walk(previewed, "unprotected")
    assert [switch.review_case_id for switch in walk.switches] == [current]
    assert walk.checked == 1


def test_the_preview_keeps_checking_while_a_judgement_is_in_flight(
    previewed,
) -> None:
    """A field whose judgement under the version in use is claimed and not
    yet answered is still being checked: the preview says `checking`, not
    `done`, until it ends."""
    taste = _taste(previewed)
    store = previewed.repository.cover_taste_judge_store()
    due = store.due(1, 64)
    assert due
    claimed = [store.claim(field, 1, NOW, "example/vision", 50) for field in due]
    assert all(claimed)
    assert store.due(1, 64) == ()
    in_flight = taste.preview("unprotected")
    assert (in_flight["checked"], in_flight["state"]) == (0, "checking")
    for claim in claimed:
        assert claim is not None
        store.fail(claim[0], NOW + 1, "invalid_output")
    assert taste.preview("unprotected")["state"] == "done"


def test_a_waiting_retry_on_a_field_no_longer_due_lets_the_preview_finish(
    tmp_path: Path,
) -> None:
    """Review S3: the owner's Try again waits as `requested` until its field
    is claimed as due. Once the owner answers that cover, the field is no
    longer due, so the waiting retry never runs, and the preview is `done`
    rather than checking for ever."""
    library = _library(tmp_path, _works("keep"))
    _version(library.repository)
    try:
        taste = _taste(library)
        _judge(library, {})
        assert _rows(library)[0][2] == "failed"
        assert taste.preview("unprotected")["state"] == "done"
        assert library.repository.cover_taste_store().request_judge_retry(1, NOW + 1)
        assert taste.preview("unprotected")["state"] == "checking"
        _choose(library, "keep", None, NOW + 2)
        store = library.repository.cover_taste_judge_store()
        assert store.due(1, 64) == ()
        assert library.repository._connection.execute(
            "SELECT count(*) FROM cover_taste_judgements WHERE state='requested'"
        ).fetchone() == (1,)
        assert taste.preview("unprotected")["state"] == "done"
    finally:
        library.repository.close()


def _kept_service(
    library: _Library, client: _Client, answers: SQLiteReviewerAnswerStore
) -> CoverTasteJudgeService:
    store = library.repository.cover_taste_judge_store()
    clock = _Clock()
    client.charging = lambda: LedgerCharge(
        library.repository.reviewer_access_store(), "cover_taste_judge", clock, 50
    )
    return CoverTasteJudgeService(
        lambda: store,
        _Access(client),  # type: ignore[arg-type]  # reason: the two methods the service reads
        library.artifacts.read_preview_digest,
        daily_limit=50,
        clock=clock,
        answers=answers,
    )


def _events(captured: str) -> list[dict[str, object]]:
    return [json.loads(line) for line in captured.splitlines() if line]


def _root(tmp_path: Path, name: str) -> Path:
    root = tmp_path / name
    root.mkdir(mode=0o700)
    return root


def test_a_kept_answer_is_stored_as_a_judgement_without_a_request_or_a_count(
    tmp_path: Path, versions_unchecked: None
) -> None:
    """A library read again (here a second database over the same pictures)
    takes the kept verdict: no request, no count, one succeeded judgement whose
    verdict the reopen check accepts (#2150, ADR-0112)."""
    answers = SQLiteReviewerAnswerStore.open(tmp_path / "reviewer-answers.sqlite")
    first = _library(_root(tmp_path, "first"), _works("keep"))
    _version(first.repository)
    asked = _Client(first)
    assert _kept_service(first, asked, answers).wake(NOW)
    assert len(asked.items) == 1 and _count(first) == [(1, None)]
    kept = answers._connection.execute(
        "SELECT task,key FROM reviewer_answers"
    ).fetchall()
    assert [task for task, _key in kept] == ["cover_taste_judge"]
    first.repository.close()

    again = _library(_root(tmp_path, "again"), _works("keep"))
    _version(again.repository)
    silent = _Client(again)
    assert _kept_service(again, silent, answers).wake(NOW)
    assert silent.items == []
    assert _count(again) == []
    assert _rows(again) == [("keep", 1, "succeeded", None)]
    connection = again.repository._connection
    (document,) = connection.execute(
        "SELECT document FROM cover_taste_verdicts"
    ).fetchone()
    assert json.loads(document)["decision"] == "keep_current"
    assert (
        connection.execute("SELECT model FROM cover_taste_judgements").fetchone()[0]
        == "example/vision"
    )
    connection.commit()
    validate_cover_taste_verdicts(connection)
    # The field is answered: nothing is due again.
    assert not _kept_service(again, silent, answers).wake(NOW + 1)
    assert silent.items == []
    assert (
        answers._connection.execute("SELECT task,key FROM reviewer_answers").fetchall()
        == kept
    )
    again.repository.close()
    answers.close()


def test_a_verdict_of_unknown_charge_is_used_but_not_kept(
    tmp_path: Path, versions_unchecked: None
) -> None:
    """A reply without usage is admitted as today but never kept, so the next
    read asks again (#2150, ADR-0112 decision 5)."""
    answers = SQLiteReviewerAnswerStore.open(tmp_path / "reviewer-answers.sqlite")
    library = _library(_root(tmp_path, "first"), _works("keep"))
    _version(library.repository)
    client = _Client(
        library,
        lambda _item, request: TasteJudgeReply(_verdict(request).text, False),
    )
    assert _kept_service(library, client, answers).wake(NOW)
    assert len(client.items) == 1
    assert [row[2] for row in _rows(library)] == ["succeeded"]
    assert answers._connection.execute(
        "SELECT count(*) FROM reviewer_answers"
    ).fetchone() == (0,)
    library.repository.close()
    answers.close()


def test_reuse_refuses_a_pair_already_attempted_or_waiting_for_try_again(
    library,
) -> None:
    version = _version(library.repository)
    client = _Client(library, lambda _item, _request: TasteJudgeReply("{}", True))
    service, _access = _service(library, client, _Clock())
    assert service.wake(NOW)
    store = library.repository.cover_taste_judge_store()
    connection = library.repository._connection
    ((consideration_id, state),) = connection.execute(
        "SELECT consideration_id,state FROM cover_taste_judgements"
    ).fetchall()
    assert state == "failed"
    document = canonical_json({"schema_version": "cover-taste-verdict-v1"})
    assert not store.reuse(consideration_id, version, NOW, "example/vision", document)
    connection.execute("BEGIN IMMEDIATE")
    assert request_taste_judge_retries(
        connection, library.repository._current_cover_authority, version, NOW
    )
    connection.execute("COMMIT")
    assert not store.reuse(consideration_id, version, NOW, "example/vision", document)
    assert connection.execute(
        "SELECT count(*) FROM cover_taste_verdicts"
    ).fetchone() == (0,)
    assert _count(library) == [(1, None)]


@pytest.mark.parametrize(
    "kept",
    (
        {"candidate": "f" * 64, "confidence": 60, "decision": "choose", "rules": [1]},
        # Not a closed decision at all: refused, not raised.
        {"candidate": None, "confidence": 80, "decision": [], "rules": [1]},
    ),
    ids=("absent_picture", "unhashable_decision"),
)
def test_a_kept_verdict_naming_a_picture_not_sent_is_refused_and_judged_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], kept: dict[str, object]
) -> None:
    answers = SQLiteReviewerAnswerStore.open(tmp_path / "reviewer-answers.sqlite")
    library = _library(_root(tmp_path, "library"), _works("keep"))
    _version(library.repository)
    planted: list[str] = []

    def plant(_item: str, request: AdmittedTasteJudgeRequest) -> TasteJudgeReply:
        key, *_ = taste_judge_answer_keys(
            request, "openrouter", "example/vision", b"profile"
        )
        planted.append(key)
        return _verdict(request)

    # Learn this field's key from one request, then forget that judgement.
    probe = _library(_root(tmp_path, "probe"), _works("keep"))
    _version(probe.repository)
    assert _kept_service(probe, _Client(probe, plant), answers).wake(NOW)
    probe.repository.close()
    answers.put("cover_taste_judge", planted[0], canonical_json(kept))
    capsys.readouterr()

    client = _Client(library)
    assert _kept_service(library, client, answers).wake(NOW)
    assert client.items == ["keep"]
    assert _rows(library) == [("keep", 1, "succeeded", None)]
    assert _count(library) == [(1, None)]
    assert _events(capsys.readouterr().err) == [
        {
            "event": "reviewer_answer_store",
            "level": "warning",
            "reviewer_task": "cover_taste_judge",
            "store_fault": "answer_refused",
        }
    ]
    replaced = answers.get("cover_taste_judge", planted[0])
    assert replaced is not None and json.loads(replaced)["decision"] == "keep_current"
    library.repository.close()
    answers.close()


def _reviewer_requests(library) -> list[tuple[str, int]]:
    return library.repository._connection.execute(
        "SELECT task,requests FROM reviewer_requests"
    ).fetchall()


def test_the_upgrade_notice_counts_a_first_question_once_it_is_sent(
    library,
) -> None:
    """A claim says whether it is the pair's first question and counts
    nothing: its charge counts it against the day's ceiling as it is sent
    (ADR-0120); the upgrade notice counts a first question as it is sent,
    and not one a restart ended before it was, nor the owner's Try again
    (#2189, #2155).

    Negative control: with the count made in the claim (main before
    #2189), the claim the restart interrupted is counted too."""
    version = _version(library.repository)
    store = library.repository.cover_taste_judge_store()
    due = store.due_one(store.due(version, 1)[0], version)
    assert due is not None
    claimed = store.claim(due.consideration_id, version, NOW, "example/vision", 50)
    assert claimed is not None and claimed[1] is True
    assert _reviewer_requests(library) == []
    assert _count(library) == []
    client = _Client(library)
    service, access = _service(library, client, _Clock())
    # The restart ends that claim, never sent; the wake's own first question
    # at the next field is sent and counted.
    assert service.wake(NOW + 5)
    assert _rows(library)[0][2:] == ("failed", "interrupted")
    assert (client.counted, access.tasks) == ([True], ["cover_taste_judge"])
    assert _reviewer_requests(library) == [("cover_taste_judge", 1)]

    assert library.repository.cover_taste_store().request_judge_retry(version, NOW + 6)
    again = store.due_one(store.due(version, 1)[0], version)
    assert again is not None and again.consideration_id == due.consideration_id
    retried = store.claim(
        again.consideration_id, version, NOW + 7, "example/vision", 50
    )
    assert retried is not None and retried[1] is False
    assert _reviewer_requests(library) == [("cover_taste_judge", 1)]


def test_the_owners_try_again_is_sent_without_a_count(library) -> None:
    """The owner's Try again of a failed check asks a question asked before:
    it is sent with no count (#2189)."""
    version = _version(library.repository)
    replies: list[TasteJudgeReply] = [TasteJudgeReply(None, True)]

    def answer(_item: str, request: AdmittedTasteJudgeRequest) -> object:
        return replies.pop() if replies else _verdict(request)

    client = _Client(library, answer)
    clock = _Clock()
    service, access = _service(library, client, clock)
    assert service.wake(NOW)
    [first] = client.items
    assert _rows(library)[0][2:] == ("failed", "invalid_output")
    assert library.repository.cover_taste_store().request_judge_retry(version, NOW + 1)
    for _wake in range(len(WORKS)):
        if first in client.items[1:]:
            break
        clock.now += 1
        assert service.wake(clock.now)
    asked = list(zip(client.items, client.counted, strict=True))
    # Every question is a pair's first one but the Try again.
    assert [counted for item, counted in asked[1:] if item == first] == [False]
    firsts = sum(counted for _item, counted in asked)
    assert firsts == len(asked) - 1
    assert access.tasks == ["cover_taste_judge"] * firsts
    assert _reviewer_requests(library) == [("cover_taste_judge", firsts)]


@pytest.mark.parametrize(
    ("outcome", "state", "counted"),
    (
        ("unsent", ("failed", "unavailable"), []),
        ("unknown_charge", ("failed", "unknown_charge"), [("cover_taste_judge", 1)]),
        ("ceiling", ("succeeded", None), [("cover_taste_judge", 1)]),
    ),
    ids=("unsent", "unknown_charge", "ceiling"),
)
def test_a_first_question_is_counted_only_when_it_was_sent(
    library,
    outcome: str,
    state: tuple[str, str | None],
    counted: list[tuple[str, int]],
) -> None:
    """A question refused before it is sent is not counted; one whose charge
    is unknown was sent and is; past the day's ceiling nothing more is
    claimed or sent (#2189)."""
    _version(library.repository)
    client = _Client(
        library,
        (lambda _item, _request: TasteChargeUnknownError("taste outcome unknown"))
        if outcome == "unknown_charge"
        else None,
    )
    if outcome == "unsent":
        client.unsent = OpenRouterReviewerError("model_unavailable")
    service, _access = _service(
        library, client, _Clock(), limit=1 if outcome == "ceiling" else 50
    )
    assert service.wake(NOW)
    if outcome == "ceiling":
        assert service.wake(NOW + 1) is False
    assert client.counted == [True]
    assert [row[2:] for row in _rows(library)] == [state]
    assert _reviewer_requests(library) == counted
