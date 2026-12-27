"""The authority read is handed its checked case, not that case's text (#2829).

Every check of the stored rows still runs on each evaluation, in the same
order and with the same refusal, down to the causes the write worker reads.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from mechanical_librarian.adapters.persistence.activity_documents import (
    ActivityDocuments,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.schema import _register_casefold
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.metadata_report import MetadataReport, TargetFacts
from mechanical_librarian.domain.review_case import ReviewCase, ReviewTransition
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.prepared_library import current_proposal

_LINEAGE = "connection_name=? AND library_name=? AND item_id=?"


def _canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


@pytest.fixture(scope="module")
def prepared(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Two books, each with a current case and waiting automatic decisions."""
    path = tmp_path_factory.mktemp("two-books") / "reports.sqlite"
    report, category, option, _ = _automatic_no_change_inputs("genres_fill_empty")
    repository = open_repository(path)
    try:
        _automatic_decisions(
            SimpleNamespace(repository=repository),
            report,
            category,
            option,
            qualified=True,
            also=(("description_fill", "safe_plain_text"), ("tags", "fill_empty")),
        )
        target = report.target
        other = MetadataReport.create(
            target=TargetFacts(
                target.connection, target.library, "item-2", target.fields
            ),
            file=report.file,
            local_claims=report.local_claims,
            local_reasons=report.local_reasons,
            providers=report.providers,
        )
        repository.publish(other, lambda: True)
        proposal = current_proposal(repository, other)
        repository.publish_proposal(proposal)
        admitted = json.loads(repository.admit_review_case(proposal))
        repository.persist_shadow_outcome(admitted["review_case_id"], 4)
    finally:
        repository.close()
    return path


class _Store:
    """One copy of the two books, with a second connection that damages it."""

    def __init__(self, path: Path) -> None:
        self.repository: SQLiteMetadataReportRepository = open_repository(
            path, create=False, activity_documents=ActivityDocuments()
        )
        self.damage = sqlite3.connect(path, isolation_level=None)
        _register_casefold(self.damage)
        self.damage.execute("PRAGMA foreign_keys=OFF")
        self.damage.execute("PRAGMA ignore_check_constraints=ON")
        for (name,) in self.damage.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        ).fetchall():
            self.damage.execute(f'DROP TRIGGER "{name}"')
        self.case_id, self.other_id = (
            row[0]
            for row in self.damage.execute(
                "SELECT review_case_id FROM current_review_packages ORDER BY item_id<>'item-1'"
            )
        )
        self.decision = next(
            decision
            for decision in map(
                AutomaticDecision.from_json,
                self.repository.get_review_case_decisions(self.case_id),
            )
            if decision.outcome == "candidate"
        )
        case = ReviewCase.from_json(self.document("review_cases", self.case_id))
        self.lineage = (
            str(case.target["connection"]),
            str(case.target["library"]),
            str(case.target["item"]),
        )

    def document(self, table: str, identity: str) -> str:
        key = {"review_cases": "review_case_id", "metadata_reports": "report_id"}
        (document,) = self.damage.execute(
            f"SELECT document FROM {table} WHERE {key[table]}=?", (identity,)
        ).fetchone()
        return str(document)

    def close(self) -> None:
        self.damage.close()
        self.repository.close()


@pytest.fixture
def store(prepared: Path, tmp_path: Path):
    path = tmp_path / "reports.sqlite"
    shutil.copy(prepared, path)
    value = _Store(path)
    yield value
    value.close()


def _refusal(call: Callable[[], object]) -> tuple[str, ...]:
    """The refusal's message, then the type of it and of each of its causes."""
    with pytest.raises(Exception) as refused:
        call()
    error: BaseException | None = refused.value
    message = getattr(error, "code", str(error))
    names = []
    while error is not None:
        names.append(type(error).__name__)
        error = error.__cause__
    return (message, *names)


def _case_text(store: _Store) -> None:
    case = json.loads(store.document("review_cases", store.case_id))
    case["results"][0]["reasons"] = ["changed"]
    store.damage.execute(
        "UPDATE review_cases SET document=? WHERE review_case_id=?",
        (_canonical(case), store.case_id),
    )


def _case_row(store: _Store) -> None:
    store.damage.execute(
        "UPDATE review_cases SET report_id=(SELECT report_id FROM review_cases "
        "WHERE review_case_id=?) WHERE review_case_id=?",
        (store.other_id, store.case_id),
    )


def _pointer_checkpoint(store: _Store) -> None:
    for table in ("current_review_case_lineages", "current_review_packages"):
        store.damage.execute(
            f"UPDATE {table} SET checkpoint=checkpoint+1 WHERE {_LINEAGE}",
            store.lineage,
        )


def _pointer_transition(store: _Store) -> None:
    store.damage.execute(
        f"UPDATE review_case_transitions SET reason='recent_write' WHERE {_LINEAGE}",
        store.lineage,
    )


def _proposal_row(store: _Store) -> None:
    store.damage.execute(
        "UPDATE proposal_sets SET policy_version='other' WHERE proposal_set_id=?",
        (store.decision.proposal_set_id,),
    )


def _report_digest(store: _Store) -> None:
    store.damage.execute(
        "UPDATE metadata_reports SET document_digest=? WHERE report_id=?",
        ("0" * 64, store.decision.report_id),
    )


def _evaluation(store: _Store) -> None:
    store.damage.execute("UPDATE ledger_meta SET derived_epoch=derived_epoch+1")


def _policy(store: _Store) -> None:
    store.damage.execute("UPDATE metadata_policy_resolutions SET document='{}'")


def _damaged_policy(store: _Store) -> None:
    store.damage.execute("UPDATE metadata_policy_resolutions SET document='{'")


def _outcome_text(store: _Store) -> None:
    store.damage.execute("UPDATE shadow_decision_outcomes SET document='{}'")


def _outcome_missing(store: _Store) -> None:
    store.damage.execute("DELETE FROM shadow_decision_outcomes")


def _pointer_table(store: _Store) -> None:
    store.damage.execute(
        "ALTER TABLE review_case_transitions RENAME COLUMN reason TO because"
    )


def _current_for_another_book(store: _Store) -> None:
    """The case stands as the current one of a book it is not about."""
    for table in ("current_review_case_lineages", "current_review_packages"):
        store.damage.execute(
            f"UPDATE {table} SET item_id='item-3' WHERE {_LINEAGE}", store.lineage
        )


def _pointed_at_another_books_case(store: _Store) -> None:
    """The book's pointer and transition agree on the other book's case."""
    other = ReviewCase.from_json(store.document("review_cases", store.other_id))
    transition = ReviewTransition(
        *store.lineage,
        9,
        other.proposal_set_id,
        other.report_id,
        "admitted",
        None,
        other.review_case_id,
        "actionable",
    )
    store.damage.execute(
        "INSERT INTO review_case_transitions(transition_id,connection_name,"
        "library_name,item_id,checkpoint,actor,from_review_case_id,"
        "to_review_case_id,proposal_set_id,report_id,kind,reason) "
        "VALUES(?,?,?,?,9,?,NULL,?,?,?,'admitted','actionable')",
        (
            transition.transition_id,
            *store.lineage,
            transition.actor,
            other.review_case_id,
            other.proposal_set_id,
            other.report_id,
        ),
    )
    # The decision's case stays current under a third book's rows, so the
    # read gets as far as its own book's pointer.
    _current_for_another_book(store)
    store.damage.execute(
        "INSERT INTO current_review_case_lineages(connection_name,library_name,"
        "item_id,checkpoint,transition_id,outcome,proposal_set_id,report_id,"
        "review_case_id) VALUES(?,?,?,9,?,'admitted',?,?,?)",
        (
            *store.lineage,
            transition.transition_id,
            other.proposal_set_id,
            other.report_id,
            other.review_case_id,
        ),
    )


REFUSALS: dict[str, tuple[Callable[[_Store], None], tuple[str, ...]]] = {
    "case_text": (
        _case_text,
        (
            "review case is unavailable",
            "MetadataReportError",
            "ReviewCaseValueError",
            "ReviewCaseValueError",
        ),
    ),
    "case_row": (_case_row, ("review case is invalid", "MetadataReportError")),
    "pointer_checkpoint": (
        _pointer_checkpoint,
        ("review pointer is invalid", "MetadataReportError"),
    ),
    "pointer_transition": (
        _pointer_transition,
        ("review pointer is invalid", "MetadataReportError"),
    ),
    "pointer_table": (
        _pointer_table,
        ("review case is unavailable", "MetadataReportError", "OperationalError"),
    ),
    "pointed_at_another_books_case": (
        _pointed_at_another_books_case,
        ("review pointer is invalid", "MetadataReportError"),
    ),
    "proposal_row": (
        _proposal_row,
        ("persisted proposal is invalid", "MetadataReportError"),
    ),
    "report_digest": (
        _report_digest,
        ("persisted report is invalid", "MetadataReportError"),
    ),
    "evaluation": (
        _evaluation,
        ("review case source disagrees", "MetadataReportError"),
    ),
    "policy": (_policy, ("resolved policy document is invalid", "MetadataPolicyError")),
    "damaged_policy": (
        _damaged_policy,
        (
            "Expecting property name enclosed in double quotes: line 1 column 2 (char 1)",
            "JSONDecodeError",
        ),
    ),
    "current_for_another_book": (
        _current_for_another_book,
        ("authority_binding", "FieldEffectError"),
    ),
    "outcome_text": (
        _outcome_text,
        ("authority_binding", "FieldEffectError", "ShadowOutcomeError", "KeyError"),
    ),
    "outcome_missing": (_outcome_missing, ("authority_binding", "FieldEffectError")),
}


@pytest.mark.parametrize("damage", REFUSALS)
def test_a_damaged_row_is_refused_as_it_was(store: _Store, damage: str) -> None:
    """A case read once and held is checked against its rows again each time."""
    before = store.repository.field_effect_authority_source(store.decision)
    assert before["review_case_id"] == store.case_id
    change, expected = REFUSALS[damage]
    change(store)
    for _ in range(2):
        assert (
            _refusal(
                lambda: store.repository.field_effect_authority_source(store.decision)
            )
            == expected
        )


def test_the_authority_read_is_handed_the_case_and_never_its_text(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The checked case is the held object; no envelope is written or read."""
    text = store.document("review_cases", store.case_id)
    activity = store.repository._field_effect_activity
    case, current = store.repository._review_cases.checked_review_case(store.case_id)
    assert current
    assert activity._read_current_case(store.case_id) is case
    assert case is store.repository._documents.case(text)

    def unread(*_: object) -> str:
        raise AssertionError("the case was wrapped as text")

    source = store.repository.field_effect_authority_source(store.decision)
    monkeypatch.setattr(store.repository, "get_review_case", unread)
    monkeypatch.setattr(ReviewCase, "to_data", unread)
    assert store.repository.field_effect_authority_source(store.decision) == source


def test_the_case_read_keeps_its_text_for_its_other_callers(store: _Store) -> None:
    """Its envelope, and whether the case is current, read as they did."""

    def envelope(current: bool) -> str:
        case = json.loads(store.document("review_cases", store.case_id))
        return _canonical(
            {"case": case, "current": current, "schema_version": "review-case-get-v1"}
        )

    assert store.repository.get_review_case(store.case_id) == envelope(True)
    _current_for_another_book(store)
    assert store.repository.get_review_case(store.case_id) == envelope(False)


def test_a_case_names_its_lineage_as_its_target_does(store: _Store) -> None:
    case = ReviewCase.from_json(store.document("review_cases", store.case_id))
    assert case.lineage == store.lineage
