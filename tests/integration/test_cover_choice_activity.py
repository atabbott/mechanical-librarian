"""The owner's cover choices on Activity across an upgrade (#2649, ADR-0108).

Each choice is recorded through the real decision command and the store then
regenerates its derived tables, as an upgrade makes it. Activity is read from
the fact store and from the canonical union, which must agree.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from mechanical_librarian.domain import cover_qualification_policy
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.review_case import ReviewCase
from tests.integration.test_cover_choice_carry import _choose, _upgraded, _write
from tests.integration.test_cover_rules_activation import (
    _Prepared,
    _selections,
    _service,
)
from tests.integration.test_cover_rules_activation import (
    _prepared as _cover_prepared,
)
from tests.support.ledger_partition import copied_store
from tests.unit.test_activity_end_to_end import (
    _activity_paths,
    _regenerated_reading,
)


def _decide(prepared: _Prepared, outcome: str) -> None:
    """The owner keeps the current cover or leaves the work's as it is."""
    repository = prepared.repository
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(prepared.review_case_id))["case"]
    )
    document = repository.current_cover_consideration_document(prepared.review_case_id)
    assert document is not None
    proposal = next(row for row in case.proposals if row["destination"] == "cover")
    repository.record_human_decision(
        HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination="cover",
            actor="owner",
            outcome=outcome,
            selected_value=None,
            idempotency_key="synthetic-owner-cover-activity-0001",
            occurred_at=11,
        ),
        cover_consideration_id=json.loads(document)["consideration_id"],
        cover_confirmation={
            "expected_selection_id": None,
            "confirm_unverified_match": False,
        },
    )


@pytest.mark.parametrize(
    ("outcome", "state", "change"),
    [
        ("accept", "selected", "Chose a different cover"),
        ("keep_current", "kept_incumbent", "Kept the current cover"),
        ("reject", "no_action", "Left the cover unchanged"),
    ],
)
def test_an_owner_cover_choice_keeps_its_row_across_an_upgrade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    state: str,
    change: str,
) -> None:
    """A cover chosen and written, kept or left reads the same before and
    after the regeneration that takes its comparison, and has one row."""
    monkeypatch.setattr(
        cover_qualification_policy, "MEASURED_REPLACEMENT_QUALIFICATION_SHA256", None
    )
    with _cover_prepared(tmp_path) as prepared:
        _service(prepared)
        if outcome == "accept":
            decision, _ = _choose(prepared)
            _write(prepared, decision)
        else:
            _decide(prepared, outcome)
        (selection,) = _selections(prepared.repository)
        path = copied_store(prepared.repository, tmp_path / "store")
    assert _activity_paths(path)[selection["selection_id"]]["change"] == change
    owner, _ = _regenerated_reading(path)
    assert selection["selection_id"] in owner
    states = [event["state"] for event in _activity_paths(path).values()]
    assert states.count(state) == 1


def test_a_carried_cover_choice_has_one_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A choice the first comparison after the upgrade carried to its new case
    is still the one the owner made, on the day they made it."""
    with _upgraded(tmp_path, monkeypatch, retire_pending=True) as upgraded:
        repository = upgraded.later.repository
        assert (
            len(
                repository._connection.execute(
                    "SELECT 1 FROM owner_cover_selections"
                ).fetchall()
            )
            == 2
        )
        path = copied_store(repository, tmp_path / "store")
        chosen = [
            (row, event["occurred_at"])
            for row, event in _activity_paths(path).items()
            if event["state"] == "selected"
        ]
        assert chosen == [
            (upgraded.root_selection["selection_id"], upgraded.root.occurred_at)
        ]


def test_a_closed_cover_choice_shows_the_choice_and_its_closing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row that says a chosen cover was closed before its write names the
    same decision as the choice; each has its own row."""
    monkeypatch.setattr(
        cover_qualification_policy, "MEASURED_REPLACEMENT_QUALIFICATION_SHA256", None
    )
    with _cover_prepared(tmp_path) as prepared:
        _service(prepared)
        decision, _ = _choose(prepared)
        assert prepared.repository.retire_stale_cover_decision(decision.decision_id, 12)
        path = copied_store(prepared.repository, tmp_path / "store")
    changes = [
        event["change"]
        for event in _activity_paths(path).values()
        if event["state"] in {"selected", "stale"}
    ]
    assert changes == ["Prepared cover closed", "Chose a different cover"]


def test_a_cover_choice_reaches_an_activity_already_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fact file Activity filled before the choice gains the choice's row,
    as the canonical reading does."""
    monkeypatch.setattr(
        cover_qualification_policy, "MEASURED_REPLACEMENT_QUALIFICATION_SHA256", None
    )
    with _cover_prepared(tmp_path) as prepared:
        _service(prepared)
        path = copied_store(prepared.repository, tmp_path / "store")
        before = _activity_paths(path)
        _choose(prepared)
        (selection,) = _selections(prepared.repository)
        later = copied_store(prepared.repository, tmp_path / "later")
    with (
        closing(sqlite3.connect(later)) as source,
        closing(sqlite3.connect(path)) as store,
    ):
        source.backup(store)
    after = _activity_paths(path)
    assert selection["selection_id"] in set(after) - set(before)
