"""Which cover fields the taste judge sees, and with which covers (#1372 PR 4).

Every field is prepared by the real producers: a report, its proposal and
case, and the cover consideration the Covers page reads. The judge then runs
against the real store with a fake engine, so J1's eligibility and J2's
candidate set are read from what the judge was actually sent.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any, cast

import pytest

from mechanical_librarian.application.contained_reviewer_contract import canonical_json
from mechanical_librarian.application.cover_taste_judge import (
    CoverTasteJudgeService,
    JudgeDue,
    judge_candidates,
)
from mechanical_librarian.application.cover_taste_judge_contract import (
    AdmittedTasteJudgeRequest,
    TasteJudgeReply,
)
from mechanical_librarian.application.review_web import RecordHumanDecision
from mechanical_librarian.application.reviewer_contracts import QuestionCharge
from mechanical_librarian.domain.cover_taste import (
    TASTE_JUDGE_MAX_ALTERNATIVES,
)
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.cover_taste import _Library, _version
from tests.support.cover_taste_library import WORKS, _library, _took_over_for_owner
from tests.support.question_charges import LedgerCharge, RecordingCharge, charged

NOW = 10_000
JUDGED = {
    "keep",
    "keep_many",
    "wrong_shape",
    "below_floor",
    "unreadable",
    "released_hold",
}
SKIPPED = {"larger_copy_alone"}


def _decide(library: _Library, item: str) -> None:
    """The owner chooses another cover through the real decision command."""
    repository = library.repository
    case_id = library.cases[item]
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(case_id))["case"]
    )
    proposal = next(row for row in case.proposals if row["destination"] == "cover")
    consideration = library.considerations[item]
    chosen = next(
        candidate
        for candidate in consideration["candidates"]
        if not candidate["incumbent"] and candidate["selectable"]
    )
    RecordHumanDecision(repository, lambda: 50).run(
        case_id,
        proposal_id=str(proposal["proposal_id"]),
        target_fingerprint=case.target_fingerprint,
        destination="cover",
        actor="owner",
        outcome="accept",
        selected_value={"kind": "cover", "value": chosen["artifact_id"]},
        idempotency_key="judge-owner-cover-answer-0001",
        consideration_id=str(consideration["consideration_id"]),
        cover_confirmation={
            "expected_selection_id": None,
            "confirm_unverified_match": True,
        },
    )


def _hold_for_owner(library: _Library, item: str, active: bool) -> None:
    """The record holds an owner's cover for the item that took it over from
    Automatic, with no answer on the item's own case, as one carried from an
    earlier case does (ADR-0108, S9). A completed Resume deletes the row, so
    a released field has none."""
    if active:
        _took_over_for_owner(library, item)


class _Client:
    """Keeps a current cover, else chooses the first alternative it was sent,
    each question charged by `charging` as it is sent (ADR-0120)."""

    def __init__(self) -> None:
        self.requests: list[AdmittedTasteJudgeRequest] = []
        self.closed = 0
        self.charging: Callable[[], QuestionCharge] = RecordingCharge

    def run_taste_judge(
        self,
        _profile: bytes,
        request: AdmittedTasteJudgeRequest,
        *,
        sent: Callable[[], object] | None = None,
        owner: bool = False,
    ) -> TasteJudgeReply:
        return charged(self.charging(), lambda: self._answer(request, sent))

    def _answer(
        self,
        request: AdmittedTasteJudgeRequest,
        sent: Callable[[], object] | None,
    ) -> TasteJudgeReply:
        if sent is not None:
            sent()
        self.requests.append(request)
        if request.current is not None:
            return TasteJudgeReply(
                canonical_json(
                    {
                        "candidate": None,
                        "confidence": 90,
                        "decision": "keep_current",
                        "rules": [1],
                    }
                ),
                True,
            )
        return TasteJudgeReply(
            canonical_json(
                {
                    "candidate": request.images[0][0],
                    "confidence": 60,
                    "decision": "choose",
                    "rules": [2],
                }
            ),
            True,
        )

    def close(self) -> None:
        self.closed += 1


class _Access:
    def __init__(self, client: _Client) -> None:
        self.client = client

    def current_taste_judge_model(self) -> str | None:
        return "example/vision"

    def suggestions_cleared(self, due: int) -> bool:
        return True

    def no_suggestions_due(self) -> None:
        return None

    def open_taste_judge(self, *, cleared: bool = False):
        return "openrouter", "example/vision", b"profile", self.client

    def counting(self, _task: str) -> Callable[[], None]:
        return lambda: None


def _judge(library: _Library, client: _Client) -> CoverTasteJudgeService:
    store = library.repository.cover_taste_judge_store()
    client.charging = lambda: LedgerCharge(
        library.repository.reviewer_access_store(),
        "cover_taste_judge",
        lambda: NOW,
        50,
    )
    return CoverTasteJudgeService(
        lambda: store,
        _Access(client),  # type: ignore[arg-type]  # reason: the two methods the service reads
        library.artifacts.read_preview_digest,
        daily_limit=50,
        clock=lambda: NOW,
    )


def _pass(service: CoverTasteJudgeService) -> int:
    """Wake until nothing more is due; return how many fields were judged or
    skipped, one per wake."""
    handled = 0
    while service.wake(NOW):
        handled += 1
        assert handled <= len(WORKS)
    return handled


def _attempts(library: _Library) -> dict[str, tuple[str, str | None]]:
    return {
        library.item(consideration_id): (state, failure)
        for consideration_id, state, failure in library.repository._connection.execute(
            "SELECT consideration_id,state,failure FROM cover_taste_judgements"
        )
    }


@pytest.fixture(scope="module")
def judged(tmp_path_factory: pytest.TempPathFactory) -> tuple[_Library, _Client]:
    library = _library(tmp_path_factory.mktemp("judge"), WORKS)
    _decide(library, "owner_decided")
    _hold_for_owner(library, "held_for_owner", True)
    _hold_for_owner(library, "released_hold", False)
    _version(library.repository)
    client = _Client()
    assert _pass(_judge(library, client)) == len(JUDGED) + len(SKIPPED)
    return library, client


def test_each_branch_is_judged_once_and_every_exclusion_is_not(judged) -> None:
    """J1: branches a and b are judged; HOLD, FILL, a same-art pair, an
    unknown read, a fault with no other art, a sharper copy of the current
    art alone, an owner's answer and an
    active owner hold are not. A field the full report leaves with one
    alternative is recorded `skipped` once, with no request."""
    library, client = judged
    attempts = _attempts(library)
    assert attempts == {
        **{item: ("succeeded", None) for item in JUDGED},
        **{item: ("skipped", None) for item in SKIPPED},
    }
    assert len(client.requests) == len(JUDGED)
    assert client.closed == len(JUDGED)
    # The skipped and judged pairs are never selected again under this version.
    assert _pass(_judge(library, _Client())) == 0
    assert library.repository._connection.execute(
        "SELECT requests FROM reviewer_task_requests WHERE task='cover_taste_judge'"
    ).fetchall() == [(len(JUDGED),)]


def _sent(library: _Library, client: _Client) -> dict[str, list[dict[str, Any]]]:
    """Each judged item's covers as sent: the consideration's own candidates."""
    sent: dict[str, list[dict[str, Any]]] = {}
    for request in client.requests:
        real = dict(request.references)
        packet = json.loads(request.packet_document)
        consideration_id = next(
            consideration["consideration_id"]
            for consideration in library.considerations.values()
            if {candidate["reference"] for candidate in consideration["candidates"]}
            >= set(real.values())
        )
        item = library.item(cast(str, consideration_id))
        candidates = {
            candidate["reference"]: candidate
            for candidate in library.considerations[item]["candidates"]
        }
        sent[item] = [
            {**candidates[real[entry["reference"]]], "sent_current": entry["current"]}
            for entry in packet["candidates"]
        ]
    return sent


def _groups(library: _Library, item: str) -> dict[str, str]:
    stage = json.loads(library.considerations[item]["policy_report_document"])["stage"]
    return {
        member: group["representative"]
        for group in stage["groups"]
        for member in group["members"]
    }


def test_the_candidate_set_is_one_cover_of_each_art_beside_the_current(
    judged,
) -> None:
    """J2: the current cover is marked when readable; an art's representative
    stands for it; the current art is offered only as a resolution fault's
    cure; alternatives stop at 12."""
    library, client = judged
    sent = _sent(library, client)
    assert set(sent) == JUDGED
    for item, covers in sent.items():
        current = [cover for cover in covers if cover["sent_current"]]
        if item == "unreadable":
            assert current == []
        else:
            [only] = current
            assert only["incumbent"] is True
        groups = _groups(library, item)
        arts = [groups.get(cover["reference"], cover["reference"]) for cover in covers]
        assert len(set(arts)) == len(arts) or item == "below_floor", item
        for cover in covers:
            if not cover["sent_current"]:
                assert cover["candidate_kind"] in {"candidate", "larger_copy"}
                assert cover["preview_sha256"] and cover["transport_sha256"]

    # Branch a: no copy of the current art; another art is its representative.
    keep = sent["keep"]
    assert [cover["sent_current"] for cover in keep].count(False) == 1
    # Branch b, an art fault: the current art offers no alternative.
    wrong_shape = sent["wrong_shape"]
    groups = _groups(library, "wrong_shape")
    incumbent = library.considerations["wrong_shape"]["incumbent"]["reference"]
    current_art = groups.get(incumbent, incumbent)
    assert all(
        groups.get(cover["reference"], cover["reference"]) != current_art
        or cover["sent_current"]
        for cover in wrong_shape
    )
    assert len(wrong_shape) == 3
    # Branch b, a resolution fault: the larger copy cures the current art.
    below_floor = sent["below_floor"]
    assert [
        cover["candidate_kind"] for cover in below_floor if not cover["sent_current"]
    ].count("larger_copy") == 1
    assert len(below_floor) == 3
    # Every acceptable other art, in rank order, and nothing unacceptable.
    many = library.considerations["keep_many"]
    policy = json.loads(many["policy_report_document"])
    alternatives = [cover for cover in sent["keep_many"] if not cover["sent_current"]]
    assert {cover["reference"] for cover in alternatives} == set(
        policy["acceptable_candidate_references"]
    ) - {many["incumbent"]["reference"]}
    assert len(alternatives) > 2


def test_alternatives_stop_at_twelve_in_rank_order(judged) -> None:
    """J2's cap. A report holds at most twelve provider covers, so a real
    field never reaches it: the keep_many field's stored consideration is
    widened with more ranked copies of its own arts under new references."""
    library, _client = judged
    stored = library.considerations["keep_many"]
    stage = json.loads(stored["policy_report_document"])["stage"]
    due = JudgeDue(
        str(stored["consideration_id"]),
        library.cases["keep_many"],
        stored,
        "epub",
        stage["outcome"],
        stage["reason"],
    )
    consideration = dict(due.consideration)
    policy = json.loads(cast(str, consideration["policy_report_document"]))
    others = [
        candidate
        for candidate in cast("list[dict[str, Any]]", consideration["candidates"])
        if candidate["reference"] in policy["acceptable_candidate_references"]
        and not candidate["incumbent"]
    ]
    widened = [
        {
            **candidate,
            "reference": f"cover_ref_{index:064x}",
            "deterministic_rank": 100 + index,
            "ordinal": 100 + index,
        }
        for index, candidate in enumerate(others * 3)
    ]
    consideration["candidates"] = [
        *cast("list[dict[str, Any]]", consideration["candidates"]),
        *widened,
    ]
    policy["acceptable_candidate_references"] = [
        *policy["acceptable_candidate_references"],
        *(candidate["reference"] for candidate in widened),
    ]
    consideration["policy_report_document"] = json.dumps(policy)
    candidates = judge_candidates(replace(due, consideration=consideration))
    assert candidates is not None
    alternatives = [candidate for candidate in candidates if not candidate.current]
    assert len(alternatives) == TASTE_JUDGE_MAX_ALTERNATIVES
    ranked = sorted(
        (*others, *widened), key=lambda candidate: candidate["deterministic_rank"]
    )
    assert [candidate.reference for candidate in alternatives] == [
        candidate["reference"] for candidate in ranked[:TASTE_JUDGE_MAX_ALTERNATIVES]
    ]


def test_judge_candidates_leaves_the_stage_standing_when_too_few_remain(
    judged,
) -> None:
    library, _client = judged
    store = library.repository.cover_taste_judge_store()
    # A fresh version makes every never-judged eligible field due again.
    version = _version(library.repository, created_at=1)
    seen: dict[str, object] = {}
    for consideration_id in store.due(version, 64):
        due = store.due_one(consideration_id, version)
        assert due is not None
        item = library.item(due.consideration_id)
        seen[item] = judge_candidates(due)
        # A stage that no longer matches the statement's facts is not judged.
        assert judge_candidates(replace(due, reason="edition_preference")) is None
        store.record(due.consideration_id, version, NOW)
    assert store.due(version, 64) == ()
    # A same-art sharper copy on its own is never selected.
    assert "sharper_copy_alone" not in seen
    assert seen["larger_copy_alone"] is None
    # keep_current verdicts are never judged again under a newer version (S22).
    assert not {"keep", "keep_many", "wrong_shape", "below_floor"} & set(seen)
    # The unreadable field's verdict chose: it is judged again, first.
    assert "unreadable" in seen
