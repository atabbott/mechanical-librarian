"""Decisions sent to the review API, valid and not."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from mechanical_librarian.domain import human_decision
from mechanical_librarian.domain.human_decision import HumanDecision, decision_actions
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.owner_responsiveness import OwnerResponsivenessFixture

_REVISIONS = 3


_DESTINATIONS = ("title", "description", "isbn")


def _decide(
    fixture: OwnerResponsivenessFixture, case: ReviewCase, revisions: int, tag: str
) -> None:
    """Record every revision through the repository; all but the last are superseded."""
    proposals = [
        value
        for value in case.proposals
        if value["destination"] in _DESTINATIONS
        and "keep_current" in decision_actions(value)
    ]
    assert proposals
    for revision in range(revisions):
        for proposal in proposals:
            fixture.repository.record_human_decision(
                HumanDecision.create(
                    case,
                    proposal_id=str(proposal["proposal_id"]),
                    target_fingerprint=case.target_fingerprint,
                    destination=str(proposal["destination"]),
                    actor="owner",
                    outcome="keep_current",
                    selected_value=None,
                    idempotency_key=f"scope-{tag}-{revision}-{proposal['destination']}",
                    occurred_at=1_000 + revision,
                )
            )


@contextmanager
def _decided(tmp_path: Path) -> Iterator[OwnerResponsivenessFixture]:
    fixture = OwnerResponsivenessFixture(tmp_path, 6, mixed=True)
    try:
        _decide(fixture, fixture.cases[3], _REVISIONS, "many")
        _decide(fixture, fixture.cases[4], 1, "one")
        yield fixture
    finally:
        fixture.close()


def _rows(fixture: OwnerResponsivenessFixture, case: ReviewCase) -> list[tuple]:
    return fixture.repository._connection.execute(
        "SELECT ordinal,document FROM human_decisions WHERE review_case_id=? "
        "ORDER BY ordinal",
        (case.review_case_id,),
    ).fetchall()


def _sealed(decision: HumanDecision, **changes: object) -> HumanDecision:
    """Re-seal a decision so it parses: only the case can refuse it."""
    value = dataclasses.replace(decision, **changes)  # type: ignore[arg-type]
    request = {
        key: value.to_data()[key]
        for key in (
            "actor",
            "application",
            "destination",
            "idempotency_digest",
            "outcome",
            "proposal_id",
            "review_case_id",
            "selected_value",
            "target_fingerprint",
            "cause",
            "offered_alternatives_digest",
        )
    }
    digest = human_decision._sha256(human_decision._canonical(request))
    identity = "human_decision_" + human_decision._sha256(
        human_decision._canonical(
            {"request_digest": digest, "occurred_at": value.occurred_at}
        )
    )
    return dataclasses.replace(value, request_digest=digest, decision_id=identity)


def _replace(
    fixture: OwnerResponsivenessFixture, ordinal: int, document: str, **columns: object
) -> None:
    connection = fixture.repository._connection
    connection.commit()
    # A re-sealed decision has a new identity its recorded event no longer names.
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("DROP TRIGGER IF EXISTS human_decisions_no_update")
    assignments = ",".join(f"{name}=?" for name in ("document", *columns))
    connection.execute(
        f"UPDATE human_decisions SET {assignments} WHERE ordinal=?",
        (document, *columns.values(), ordinal),
    )
    connection.commit()
    connection.execute("PRAGMA foreign_keys=ON")


def _resealed(
    fixture: OwnerResponsivenessFixture, ordinal: int, **changes: object
) -> None:
    document = fixture.repository._connection.execute(
        "SELECT document FROM human_decisions WHERE ordinal=?", (ordinal,)
    ).fetchone()[0]
    decision = _sealed(HumanDecision.from_json(document), **changes)
    _replace(
        fixture,
        ordinal,
        decision.to_json(),
        decision_id=decision.decision_id,
        proposal_id=decision.proposal_id,
        target_fingerprint=decision.target_fingerprint,
        destination=decision.destination,
        outcome=decision.outcome,
        selected_value_document=json.dumps(decision.selected_value),
        request_digest=decision.request_digest,
    )


def _first(fixture: OwnerResponsivenessFixture) -> int:
    return int(_rows(fixture, fixture.cases[3])[0][0])


def _later(fixture: OwnerResponsivenessFixture) -> int:
    return int(_rows(fixture, fixture.cases[3])[-1][0])


def _superseded(fixture: OwnerResponsivenessFixture) -> int:
    # The middle revision: a later one supersedes it, as one supersedes the first.
    rows = _rows(fixture, fixture.cases[3])
    return int(rows[len(rows) // 2][0])


_OTHER = "f" * 64


_UNKNOWN_PROPOSAL = "review_proposal_" + "e" * 64


# Each mutation leaves the case's other decisions valid, so the refusal is the
# mutated decision's: a malformed or inconsistent first, later or superseded
# revision on a case with several destinations decided three times each.
_MUTATIONS: dict[str, Callable[[OwnerResponsivenessFixture], None]] = {
    "valid": lambda fixture: None,
    "first malformed": lambda fixture: _replace(fixture, _first(fixture), "{}"),
    "later malformed": lambda fixture: _replace(fixture, _later(fixture), "{}"),
    "later unknown proposal": lambda fixture: _resealed(
        fixture, _later(fixture), proposal_id=_UNKNOWN_PROPOSAL
    ),
    "later other target": lambda fixture: _resealed(
        fixture, _later(fixture), target_fingerprint=_OTHER
    ),
    "later other case": lambda fixture: _resealed(
        fixture, _later(fixture), review_case_id=fixture.cases[4].review_case_id
    ),
    "later recorded only": lambda fixture: _resealed(
        fixture, _later(fixture), application="recorded_only"
    ),
    "later unoffered selection": lambda fixture: _resealed(
        fixture, _later(fixture), outcome="accept", selected_value={"value": "x"}
    ),
    "later column disagrees": lambda fixture: _replace(
        fixture,
        _later(fixture),
        _rows(fixture, fixture.cases[3])[-1][1],
        occurred_at=7,
    ),
    "superseded unknown proposal": lambda fixture: _resealed(
        fixture, _superseded(fixture), proposal_id=_UNKNOWN_PROPOSAL
    ),
}


def _refusal(call: Callable[[], object]) -> list[tuple[str, str]] | None:
    """The refusal and every error it was raised from, or None."""
    try:
        call()
    except Exception as error:
        chain: list[tuple[str, str]] = []
        current: BaseException | None = error
        while current is not None:
            chain.append((type(current).__name__, str(current)))
            current = current.__cause__ or (
                None if current.__suppress_context__ else current.__context__
            )
        return chain
    return None


def _outcome(call: Callable[[], object]) -> object:
    """A result's digest, or its refusal chain."""
    results: list[object] = []
    refusal = _refusal(lambda: results.append(call()))
    if refusal is not None:
        return refusal
    serialized = json.dumps(
        dataclasses.asdict(results[0]),  # type: ignore[call-overload]
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


_UNAVAILABLE = ("ReviewWebError", "unavailable")


_LIBRARY = ("MetadataReportError", "review library is unavailable")


_DETAIL = ("MetadataReportError", "human decision is unavailable")


def _store_refusal(*cause: tuple[str, str]) -> dict[str, object]:
    """The page refusal every Library route raises, and the detail's."""
    return {
        **{
            name: [_UNAVAILABLE, _LIBRARY, *cause]
            for name in ("library", "lens", "search", "read-ahead")
        },
        "detail": [_UNAVAILABLE, _DETAIL, *cause],
    }


_STALE = ("HumanDecisionError", "stale")


_INVALID = ("HumanDecisionError", "invalid")


# Captured at base a1d73710, before the case was projected once per row, and
# verified unchanged at da64015c.
_PINNED: dict[str, object] = {
    "first malformed": _store_refusal(_INVALID, ("ValueError", "")),
    "later malformed": _store_refusal(_INVALID, ("ValueError", "")),
    "later unknown proposal": _store_refusal(_STALE),
    "later other target": _store_refusal(_STALE),
    "later other case": _store_refusal(_STALE),
    "later recorded only": _store_refusal(_STALE),
    "later unoffered selection": _store_refusal(
        ("HumanDecisionError", "invalid_selection")
    ),
    "later column disagrees": {
        **{
            name: [_UNAVAILABLE, _LIBRARY]
            for name in ("library", "lens", "search", "read-ahead")
        },
        "detail": [_UNAVAILABLE, ("MetadataReportError", "human decision is invalid")],
    },
    "superseded unknown proposal": _store_refusal(_STALE),
}
