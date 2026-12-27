"""The picture of the cover a History entry chose or kept (#2276).

The real review pipeline prepares the work and Automatic switches its cover;
the owner keeps the cover, declines a change and chooses the other cover
through the real command, and the guarded writer writes that choice, so the
cover the keep kept is replaced. The real app serves History and the route.
History names a picture exactly where the route serves one, and the route
serves the chosen or kept cover's own preview, after the real artifact sweep,
and nothing else.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import secrets
import types
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from mechanical_librarian.adapters.persistence.cover_artifacts import CoverArtifactStore
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.review_web import REVIEW_CASE_HISTORY_SCHEMA
from mechanical_librarian.domain import cover_qualification_policy
from mechanical_librarian.domain.cover_evidence import CoverSourceState
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.interfaces.web.app import _HistoryCoverItem
from tests.support import carried_cover_choices as covers
from tests.support import cover_rule_changes
from tests.support.audiobook_covers import SYNTHETIC_MEASURED_RECORD
from tests.support.cover_history_client import (
    _assert_not_found,
    _client,
)
from tests.support.cover_rule_changes import (
    _UNDECODABLE,
    _keep_current,
    _selections,
)

_ROUTE = "/api/v1/covers/history-choice"


def _decide(prepared: Any, outcome: str, key: str, at: int) -> None:
    """The owner keeps the cover or declines the change, through the real
    command, over the current comparison and selection."""
    repository = prepared.repository
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(prepared.review_case_id))["case"]
    )
    proposal = next(row for row in case.proposals if row["destination"] == "cover")
    document = repository.current_cover_consideration_document(prepared.review_case_id)
    assert document is not None
    current = _selections(repository)
    repository.record_human_decision(
        HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination="cover",
            actor="owner",
            outcome=outcome,
            selected_value=None,
            idempotency_key=key,
            occurred_at=at,
        ),
        cover_consideration_id=json.loads(document)["consideration_id"],
        cover_confirmation={
            "expected_selection_id": current[0]["selection_id"] if current else None,
            "confirm_unverified_match": False,
        },
    )


@contextmanager
def _served(prepared: Any, tmp_path: Path) -> Iterator[TestClient]:
    """The store reopened across threads, as the product reads it, and the
    real app over it."""
    reopened = open_repository(tmp_path / "reports.sqlite", cross_thread=True)
    try:
        later = dataclasses.replace(prepared, repository=reopened)
        served = types.SimpleNamespace(
            later=later, service=cover_rule_changes._service(later)
        )
        with _client(cast("covers._Upgraded", served), tmp_path) as client:
            yield client
    finally:
        reopened.close()


@dataclasses.dataclass(frozen=True)
class _Decided:
    client: TestClient
    review_case_id: str
    chosen_preview: str
    kept_preview: str
    orphan: Path


@contextmanager
def _decided(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Decided]:
    """Automatic switches the cover; the owner keeps the current cover,
    declines a change, then chooses the other cover, which is written. An
    unreferenced preview is staged and the real sweep runs before serving."""
    monkeypatch.setattr(
        cover_qualification_policy,
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        SYNTHETIC_MEASURED_RECORD,
    )
    with cover_rule_changes._prepared(
        tmp_path, duplicate_size=(1200, 1800)
    ) as prepared:
        cover_rule_changes._service(prepared)
        document = prepared.repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        (kept,) = (
            row for row in json.loads(document)["candidates"] if row["incumbent"]
        )
        _decide(prepared, "keep_current", "synthetic-owner-history-keep-0001", 20)
        _decide(prepared, "reject", "synthetic-owner-history-decline-0001", 21)
        decision, chosen = covers._choose(prepared, at=22)
        written = covers._write(prepared, decision).plan
        # The write replaced the cover the keep kept.
        assert (written.pre_value, written.desired_value) == (
            kept["artifact_id"],
            chosen["artifact_id"],
        )
        prepared.repository.close()
    artifacts = tmp_path / "artifacts"
    orphan_bytes = b"synthetic unreferenced preview"
    orphan = artifacts / hashlib.sha256(orphan_bytes).hexdigest()
    CoverArtifactStore(artifacts)._put(orphan.name, orphan_bytes)
    swept = open_repository(tmp_path / "reports.sqlite")
    try:
        CoverArtifactStore(artifacts).recover_unreferenced(
            swept.artifact_reference_check(artifacts)
        )
    finally:
        swept.close()
    with _served(prepared, tmp_path) as client:
        yield _Decided(
            client,
            prepared.review_case_id,
            chosen["preview_sha256"],
            kept["preview_sha256"],
            orphan,
        )


def _history(client: TestClient, case: str) -> list[dict[str, Any]]:
    response = client.get(f"/api/v1/review-cases/{case}/history")
    assert response.status_code == 200, response.text
    assert response.json()["schema_version"] == REVIEW_CASE_HISTORY_SCHEMA
    return [
        item
        for item in response.json()["items"]
        if item.get("consideration_id") is not None
    ]


def _picture(client: TestClient, case: str, consideration: str, decision: str) -> Any:
    return client.get(
        _ROUTE,
        params={"case": case, "consideration": consideration, "decision": decision},
    )


def test_each_choice_shows_the_cover_it_chose_or_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Automatic's choice and the owner's choice show the chosen cover, the
    keep shows the cover it kept though a later write replaced it, and the
    declined change and the comparison show none. Each picture is the
    candidate's own preview, a private PNG, after the sweep removed the
    unreferenced preview."""
    with _decided(tmp_path, monkeypatch) as decided:
        assert not decided.orphan.exists()
        client, case = decided.client, decided.review_case_id
        items = _history(client, case)
        pictured = {
            (
                item["kind"],
                item["decision"]["outcome"] if item["decision"] else None,
            ): item["picture_url"]
            for item in items
        }
        assert set(pictured) == {
            ("selected", "candidate"),
            ("automatic_prepared", None),
            ("kept_incumbent", "keep_current"),
            ("no_action", "reject"),
            ("selected", "accept"),
        }
        assert pictured[("automatic_prepared", None)] is None
        assert pictured[("no_action", "reject")] is None
        # The owner's decision entries name no picture of their own.
        response = client.get(f"/api/v1/review-cases/{case}/history")
        assert all(
            "picture_url" not in item
            for item in response.json()["items"]
            if item.get("consideration_id") is None
        )
        expected = {
            ("selected", "candidate"): decided.chosen_preview,
            ("selected", "accept"): decided.chosen_preview,
            ("kept_incumbent", "keep_current"): decided.kept_preview,
        }
        for key, preview in expected.items():
            (item,) = (
                row
                for row in items
                if (row["kind"], row["decision"] and row["decision"]["outcome"]) == key
            )
            assert item["picture_url"] == (
                f"{_ROUTE}?case={case}&consideration={item['consideration_id']}"
                f"&decision={item['decision_id']}"
            )
            served = client.get(item["picture_url"])
            assert served.status_code == 200, served.text
            assert served.headers["content-type"] == "image/png"
            assert served.headers["content-security-policy"].startswith(
                "default-src 'none'"
            )
            assert served.headers["x-content-type-options"] == "nosniff"
            assert served.headers["cache-control"] == "no-store, private"
            assert hashlib.sha256(served.content).hexdigest() == preview
        assert decided.kept_preview != decided.chosen_preview

        client.cookies.clear()
        url = pictured[("kept_incumbent", "keep_current")]
        assert client.get(url).status_code == 401


def test_the_route_serves_only_what_history_shows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every pairing of the case's comparisons and decisions is served
    exactly where History names a picture for it: a declined change's ids
    and a pairing no entry has serve nothing, nor do guessed, malformed or
    swapped ids. An over-long or missing id is refused before it is read."""
    with _decided(tmp_path, monkeypatch) as decided:
        client, case = decided.client, decided.review_case_id
        items = _history(client, case)
        named = {
            (item["consideration_id"], item["decision_id"])
            for item in items
            if item["picture_url"] is not None
        }
        assert len(named) == 3
        considerations = {item["consideration_id"] for item in items}
        decisions = {item["decision_id"] for item in items if item["decision_id"]}
        assert len(decisions) == 4
        for consideration in considerations:
            for decision in decisions:
                response = _picture(client, case, consideration, decision)
                if (consideration, decision) in named:
                    assert response.status_code == 200, response.text
                else:
                    _assert_not_found(response)
        consideration, decision = sorted(named)[0]
        for guessed in (
            (case, "cover_consideration_" + secrets.token_hex(32), decision),
            (case, consideration, "human_decision_" + secrets.token_hex(32)),
            (case, consideration, "automatic_decision_" + secrets.token_hex(32)),
            ("review_case_" + secrets.token_hex(32), consideration, decision),
            (case, consideration, "human_decision_" + "G" * 64),
            (case, decision, decision),
            (case, consideration, decision.replace("_decision_", "_choice_")),
            (case, consideration, decided.chosen_preview),
        ):
            _assert_not_found(_picture(client, *guessed))
        assert _picture(client, case + "0", consideration, decision).status_code == 422
        assert _picture(client, case, consideration + "0", decision).status_code == 422
        assert _picture(client, case, consideration, decision + "0").status_code == 422
        assert _picture(client, case, decision, consideration).status_code == 422
        assert client.get(_ROUTE, params={"case": case}).status_code == 422


def test_a_choice_carried_across_an_upgrade_shows_its_cover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the upgrade the book's current case carries the owner's choice:
    its entry shows the chosen cover. The decision the owner made on the
    earlier case names no entry of this one."""
    with (
        covers._upgraded(tmp_path, monkeypatch, retire_pending=False) as upgraded,
        _client(upgraded, tmp_path) as client,
    ):
        later = upgraded.later.review_case_id
        (carried,) = (
            item for item in _history(client, later) if item["picture_url"] is not None
        )
        assert (carried["kind"], carried["decision"]["outcome"]) == (
            "selected",
            "accept",
        )
        assert carried["decision_id"] != upgraded.root.decision_id
        served = client.get(carried["picture_url"])
        assert served.status_code == 200, served.text
        assert (
            hashlib.sha256(served.content).hexdigest()
            == upgraded.chosen["preview_sha256"]
        )
        consideration = carried["consideration_id"]
        _assert_not_found(
            _picture(client, later, consideration, upgraded.root.decision_id)
        )
        _assert_not_found(
            _picture(
                client,
                upgraded.root.review_case_id,
                consideration,
                carried["decision_id"],
            )
        )


def test_a_case_no_longer_current_serves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The work is read again, so the case the owner chose on is no longer
    its current one. Its chosen event is still stored, but History no longer
    shows it, so its ids serve nothing, under either case; the current
    case's carried choice is served."""
    with cover_rule_changes._prepared(
        tmp_path, duplicate_size=(1200, 1800)
    ) as prepared:
        repository = prepared.repository
        cover_rule_changes._service(prepared)
        decision, chosen = covers._choose(prepared)
        offered = {
            row["artifact_id"]
            for row in json.loads(
                repository.current_cover_consideration_document(prepared.review_case_id)
                or "{}"
            )["candidates"]
        }
        other = next(
            source.artifact.artifact_id
            for source in prepared.report.cover_sources
            if source.artifact is not None
            and source.artifact.artifact_id not in offered | {chosen["artifact_id"]}
        )
        later, _ = cover_rule_changes._read_again(
            prepared.root,
            repository,
            covers._without(prepared.report, other),
            prepared.report,
        )
        assert later.review_case_id != prepared.review_case_id
        (earlier_event,) = repository._connection.execute(
            "SELECT consideration_id,decision_id FROM cover_consideration_events "
            "WHERE review_case_id=? AND kind='selected' AND decision_id=?",
            (prepared.review_case_id, decision.decision_id),
        ).fetchall()
        repository.close()
    with _served(later, tmp_path) as client:
        _assert_not_found(_picture(client, prepared.review_case_id, *earlier_event))
        _assert_not_found(_picture(client, later.review_case_id, *earlier_event))
        (carried,) = (
            item
            for item in _history(client, later.review_case_id)
            if item["picture_url"] is not None
        )
        served = client.get(carried["picture_url"])
        assert served.status_code == 200, served.text
        assert hashlib.sha256(served.content).hexdigest() == chosen["preview_sha256"]


def test_a_kept_cover_that_could_not_be_read_shows_no_picture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The decoder refused the current cover, so the comparison holds no
    picture of it: the keep's entry names none and the route serves none."""
    for record in (
        "MEASURED_REPLACEMENT_QUALIFICATION_SHA256",
        "UNCONFIRMED_REPLACEMENT_QUALIFICATION_SHA256",
    ):
        monkeypatch.setattr(cover_qualification_policy, record, None)
    with cover_rule_changes._prepared(
        tmp_path,
        readable_current=False,
        abs_state=CoverSourceState.DECODE_FAILED,
        abs_digest=hashlib.sha256(_UNDECODABLE).hexdigest(),
    ) as prepared:
        document = prepared.repository.current_cover_consideration_document(
            prepared.review_case_id
        )
        assert document is not None
        _keep_current(prepared, document, "synthetic-owner-keeps-unread-0001")
        prepared.repository.close()
    with _served(prepared, tmp_path) as client:
        case = prepared.review_case_id
        (kept,) = (
            item for item in _history(client, case) if item["kind"] == "kept_incumbent"
        )
        assert kept["decision"]["outcome"] == "keep_current"
        assert kept["picture_url"] is None
        _assert_not_found(
            _picture(client, case, kept["consideration_id"], kept["decision_id"])
        )


def test_swapped_preview_bytes_are_refused_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bytes stored under the kept cover's digest that do not hash to it (a
    test-side overwrite) are refused as unavailable, and nothing of them
    reaches the body."""
    with _decided(tmp_path, monkeypatch) as decided:
        client = decided.client
        (kept,) = (
            item
            for item in _history(client, decided.review_case_id)
            if item["kind"] == "kept_incumbent"
        )
        assert client.get(kept["picture_url"]).status_code == 200
        stored = tmp_path / "artifacts" / decided.kept_preview
        assert stored.is_file()
        stored.write_bytes(
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>synthetic</script></svg>'
        )
        response = client.get(kept["picture_url"])
        assert response.status_code == 503, response.text
        assert response.json() == {
            "error": {"code": "unavailable"},
            "schema_version": "review-error-v1",
        }
        assert response.headers["cache-control"] == "no-store, private"
        assert b"script" not in response.content
        assert b"synthetic" not in response.content


def test_the_history_model_refuses_a_picture_that_is_not_its_own_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The response model passes a real entry's own picture and refuses one
    naming another comparison, one on a declined change and one on an entry
    with no decision, so a wrong join can't reach the browser."""
    with _decided(tmp_path, monkeypatch) as decided:
        items = _history(decided.client, decided.review_case_id)
    (chosen, *_) = (item for item in items if item["picture_url"] is not None)
    declined = next(item for item in items if item["kind"] == "no_action")
    other = "cover_consideration_" + "0" * 64
    _HistoryCoverItem.model_validate(chosen)
    refused = (
        {
            **chosen,
            "picture_url": chosen["picture_url"].replace(
                chosen["consideration_id"], other
            ),
        },
        {
            **declined,
            "picture_url": "/api/v1/covers/history-choice?"
            + urlencode(
                {
                    "case": declined["review_case_id"],
                    "consideration": declined["consideration_id"],
                    "decision": declined["decision_id"],
                }
            ),
        },
        {**chosen, "decision": None},
    )
    for item in refused:
        with pytest.raises(ValidationError, match="own cover choice"):
            _HistoryCoverItem.model_validate(item)
