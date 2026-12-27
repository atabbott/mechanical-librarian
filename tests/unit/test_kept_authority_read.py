"""The read after the no-change test may take what that test read (#2829).

Once, for the same decision object, outside any transaction, and only while
nothing has been committed since. Everything else evaluates in full.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mechanical_librarian.adapters.field_effect_authority import (
    PersistedFieldEffectAuthority,
)
from mechanical_librarian.adapters.persistence import (
    field_effect_activity,
    field_effects,
    regeneration,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.transactions import (
    TransactionScope,
    database_revision,
)
from mechanical_librarian.domain.automatic_decision import AutomaticDecision
from mechanical_librarian.domain.cover_automatic_decision import CoverAutomaticDecision
from mechanical_librarian.domain.description_advice import AuthoredDescriptionDecision
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.automatic_decisions import _automatic_decisions
from tests.support.automatic_no_change import _automatic_no_change_inputs
from tests.support.description_advice import (
    _prepared,
    _preserved_description_report,
)
from tests.support.prepared_library import accept

# Two changes the authority read answers to: the first refuses every decision,
# the second takes it back.
_REFUSING = "UPDATE ledger_meta SET derived_epoch=derived_epoch+1"
_RESTORING = "UPDATE ledger_meta SET derived_epoch=derived_epoch-1"
# One it does not.
_UNRELATED = "UPDATE automatic_safety_state SET updated_at=updated_at+1"


@pytest.fixture(scope="module")
def prepared(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One case with an equal automatic decision and two that would write."""
    path = tmp_path_factory.mktemp("one-case") / "reports.sqlite"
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
    finally:
        repository.close()
    return path


class _Store:
    """One copy of the store, its reads counted, and a second connection."""

    def __init__(self, repository: SQLiteMetadataReportRepository, path: Path) -> None:
        self.repository = repository
        self.connection = repository._connection
        self.other = sqlite3.connect(path, isolation_level=None)
        self.other.execute("PRAGMA foreign_keys=OFF")
        self.authority = PersistedFieldEffectAuthority(repository)
        self.evaluated: list[object] = []
        activity: Any = repository._field_effect_activity
        evaluate = activity._authority_source

        def counted(decision: object) -> dict[str, object]:
            self.evaluated.append(decision)
            return evaluate(decision)

        activity._authority_source = counted

    @property
    def kept(self) -> object:
        return self.repository._field_effect_activity._kept_authority

    def decisions(self, outcome: str) -> list[AutomaticDecision]:
        ((case_id,),) = self.connection.execute(
            "SELECT review_case_id FROM current_review_packages"
        ).fetchall()
        return [
            decision
            for decision in map(
                AutomaticDecision.from_json,
                self.repository.get_review_case_decisions(case_id),
            )
            if decision.outcome == outcome
        ]

    def declined(self) -> AutomaticDecision:
        """A decision the no-change test has just left waiting."""
        decision = self.decisions("candidate")[0]
        assert not self.repository.record_current_field_effect_no_change(decision, 5)
        self.evaluated.clear()
        return decision

    def reads(self, call: Callable[[], object]) -> int:
        """How many evaluations ``call`` made."""
        self.evaluated.clear()
        call()
        return len(self.evaluated)


@pytest.fixture
def store(prepared: Path, tmp_path: Path) -> Iterator[_Store]:
    path = tmp_path / "reports.sqlite"
    shutil.copy(prepared, path)
    repository = open_repository(path)
    value = _Store(repository, path)
    yield value
    value.other.close()
    repository.close()


def test_the_read_after_the_no_change_test_takes_what_it_read_once(
    store: _Store,
) -> None:
    decision = store.declined()
    taken = store.authority.resolve(decision)
    assert store.evaluated == []
    assert store.kept is None
    # A second use evaluates in full, and to the same answer.
    assert store.authority.resolve(decision) == taken
    assert store.evaluated == [decision]


@pytest.mark.parametrize("by", ("this_connection", "another_connection"))
@pytest.mark.parametrize("change", (_REFUSING, _UNRELATED))
def test_any_commit_between_the_two_reads_is_read(
    store: _Store, by: str, change: str
) -> None:
    decision = store.declined()
    if by == "this_connection":
        store.connection.execute(change)
        store.connection.commit()
    else:
        store.other.execute(change)
    if change == _REFUSING:
        with pytest.raises(Exception, match="review case source disagrees"):
            store.authority.resolve(decision)
    else:
        store.authority.resolve(decision)
    assert store.evaluated == [decision]


def test_a_commit_just_after_the_no_change_test_is_read(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revision is the one its transaction read at, not one read later."""
    commit = TransactionScope.commit

    def raced(
        scope: TransactionScope, *, after_commit: Callable[[], None] | None = None
    ) -> None:
        def late() -> None:
            store.other.execute(_REFUSING)
            assert after_commit is not None
            after_commit()

        commit(scope, after_commit=None if after_commit is None else late)

    with monkeypatch.context() as patched:
        patched.setattr(TransactionScope, "commit", raced)
        decision = store.declined()
    assert store.kept is not None
    with pytest.raises(Exception, match="review case source disagrees"):
        store.authority.resolve(decision)


def test_an_open_transaction_reads_in_full(store: _Store) -> None:
    decision = store.declined()
    store.connection.execute("BEGIN")
    store.authority.resolve(decision)
    store.connection.rollback()
    assert store.evaluated == [decision]


def test_a_connection_closed_between_the_two_reads_is_a_storage_fault(
    store: _Store,
) -> None:
    """As without a kept read: the worker reports `persistence`."""
    decision = store.declined()
    assert store.kept is not None
    store.connection.close()
    with pytest.raises(FieldEffectError) as refused:
        store.authority.resolve(decision)
    assert refused.value.code == "persistence"
    assert type(refused.value.__cause__) is sqlite3.ProgrammingError
    assert store.evaluated == [decision]
    assert store.kept is None


def test_a_test_inside_another_transaction_keeps_nothing(store: _Store) -> None:
    """What it read may be rolled back, which moves no revision."""
    decision = store.decisions("candidate")[0]
    store.other.execute(_REFUSING)
    store.connection.execute("BEGIN IMMEDIATE")
    store.connection.execute(_RESTORING)
    assert not store.repository.record_current_field_effect_no_change(decision, 5)
    revision = database_revision(store.connection)
    store.connection.rollback()
    assert database_revision(store.connection) == revision
    assert store.kept is None
    with pytest.raises(Exception, match="review case source disagrees"):
        store.authority.resolve(decision)


def test_only_the_same_decision_object_takes_it(store: _Store) -> None:
    """An equal decision read from its document, as the plan rows, readiness
    and a title's subtitle are, evaluates in full, and drops what was kept."""
    decision = store.declined()
    equal = AutomaticDecision.from_json(decision.to_json())
    assert equal == decision
    store.authority.resolve(equal)
    assert store.evaluated == [equal]
    assert store.reads(lambda: store.authority.resolve(decision)) == 1


def test_another_decision_reads_its_own_answer(store: _Store) -> None:
    store.declined()
    other = store.decisions("candidate")[1]
    assert store.authority.resolve(other).destination == other.destination
    assert store.evaluated == [other]


def test_a_recorded_row_keeps_nothing(store: _Store) -> None:
    """Neither for the decision it settles nor for the one before it."""
    decision = store.declined()
    equal = store.decisions("keep_current")[0]
    assert store.repository.record_current_field_effect_no_change(equal, 6)
    assert store.kept is None
    assert store.reads(lambda: store.authority.resolve(equal)) == 1
    assert store.reads(lambda: store.authority.resolve(decision)) == 1


def test_a_refusal_is_never_kept(store: _Store) -> None:
    decision = store.declined()
    store.other.execute(_REFUSING)
    with pytest.raises(Exception, match="review case source disagrees"):
        store.repository.record_current_field_effect_no_change(decision, 5)
    assert store.kept is None
    store.other.execute(_RESTORING)
    assert store.reads(lambda: store.authority.resolve(decision)) == 1


@pytest.mark.parametrize(
    "readers",
    (
        (field_effects,),
        (field_effect_activity,),
        (field_effects, field_effect_activity),
    ),
    ids=("when_kept", "when_taken", "both"),
)
def test_a_revision_that_cannot_be_read_keeps_nothing(
    store: _Store, monkeypatch: pytest.MonkeyPatch, readers: tuple[object, ...]
) -> None:
    for reader in readers:
        monkeypatch.setattr(reader, "database_revision", lambda _: None)
    decision = store.declined()
    store.authority.resolve(decision)
    assert store.evaluated == [decision]


def test_the_revision_is_none_when_it_cannot_be_read() -> None:
    connection = sqlite3.connect(":memory:")
    assert database_revision(connection) == (
        connection.execute("PRAGMA data_version").fetchone()[0],
        connection.total_changes,
    )
    connection.close()
    assert database_revision(connection) is None


@pytest.mark.parametrize("kind", (HumanDecision, CoverAutomaticDecision))
def test_an_owner_or_cover_decision_is_never_kept(
    store: _Store, kind: type[Any]
) -> None:
    """A cover's authority stands on files and provider state too."""
    decision = object.__new__(kind)
    with pytest.raises(FieldEffectError, match="authority_binding"):
        store.repository.record_current_field_effect_no_change(decision, 5)
    store.repository._field_effect_activity.keep_authority_source(
        decision, {}, database_revision(store.connection)
    )
    assert store.kept is None


def test_an_owner_decision_after_a_declined_one_reads_in_full(store: _Store) -> None:
    declined = store.declined()
    case = ReviewCase.create_from_data(
        json.loads(store.repository.get_review_case(declined.review_case_id))["case"]
    )
    owner = accept(case, declined.destination, "owner-answer-0001", 9)
    store.repository.record_human_decision(owner)
    assert not store.repository.record_current_field_effect_no_change(declined, 9)
    store.evaluated.clear()
    snapshot = store.authority.resolve(owner)
    assert store.evaluated == [owner]
    assert snapshot.destination == owner.destination


def test_an_authored_description_is_always_read_in_full(tmp_path: Path) -> None:
    """Its evaluation also uses description settings and a reviewer profile held
    in memory, which the database revision does not show."""
    repository, advice, binding, candidate, _ = _prepared(
        tmp_path, report_override=_preserved_description_report()
    )
    store = _Store(repository, tmp_path / "reports.sqlite")
    try:
        decision = advice.admit(
            candidate.candidate_id, binding, "automatic_policy", "b" * 64, 11
        )
        assert type(decision) is AuthoredDescriptionDecision
        full = store.authority.resolve(decision)
        assert not repository.record_current_field_effect_no_change(decision, 12)
        assert store.kept is None
        store.evaluated.clear()
        assert store.authority.resolve(decision) == full
        assert store.evaluated == [decision]
        # A reviewer changed between the two reads refuses, as it did.
        assert not repository.record_current_field_effect_no_change(decision, 13)
        store.other.execute(
            "UPDATE reviewer_access SET revision=revision+1,"
            "document=json_set(document,'$.revision',revision+1)"
        )
        with pytest.raises(FieldEffectError, match="authority_binding"):
            store.authority.resolve(decision)
    finally:
        store.other.close()
        repository.close()


def test_regeneration_builds_the_writer_without_a_kept_read(store: _Store) -> None:
    binding = store.repository._binding
    assert binding is not None
    effects = regeneration._field_effects(store.connection, binding)
    effects.field_effect_authority_source = (
        store.repository.field_effect_authority_source
    )
    decision = store.decisions("candidate")[0]
    assert not effects.record_current_field_effect_no_change(decision, 5)
    assert store.kept is None
    assert store.reads(lambda: store.authority.resolve(decision)) == 1
