"""A write that ends in an error its handler does not name is undone, and
leaves the store usable (#2594, #2538)."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence import (
    provider_responses,
    recovery_outbox,
    reviewer_answers,
    schema,
)
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.adapters.persistence.provider_recovery import (
    ProviderRecoveryStoreError,
    SQLiteProviderRecoveryStore,
)
from mechanical_librarian.adapters.persistence.review_sessions import (
    SQLiteReviewSessionRepository,
)
from mechanical_librarian.domain.automatic_decision import AutomaticSafetyState
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.integration.test_book_matching_fields import _change, _check, _marker
from tests.integration.test_book_matching_fields import _store as _level_store
from tests.support.owner_values import OwnerStore
from tests.support.provider_recovery_rail import _job

_FAULTS = (RuntimeError, MemoryError, KeyboardInterrupt)


def _raises(fault: type[BaseException]) -> Callable[..., object]:
    def raising(*_args: object, **_kwargs: object) -> object:
        raise fault

    return raising


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OwnerStore]:
    opened = _level_store(tmp_path / "data", WorkIdentityLevel.IDENTIFIER)
    try:
        yield opened
    finally:
        opened.close()


def _assert_usable(repository: SQLiteMetadataReportRepository, path: Path) -> None:
    """The next write is on disk, and another thread can make it."""
    assert not repository._connection.in_transaction
    paused = AutomaticSafetyState(True, None, ())
    writer = threading.Thread(
        target=repository.set_automatic_safety_state, args=(paused, 200), daemon=True
    )
    writer.start()
    writer.join(timeout=20)
    assert not writer.is_alive()
    with sqlite3.connect(path) as other:
        assert other.execute(
            "SELECT count(*) FROM automatic_safety_state WHERE updated_at=200"
        ).fetchone() == (1,)


@pytest.mark.parametrize("fault", _FAULTS)
def test_a_store_creation_that_fails_unexpectedly_can_be_tried_again(
    tmp_path: Path, fault: type[BaseException], monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "data" / "application.sqlite3"
    path.parent.mkdir(mode=0o700)
    with monkeypatch.context() as patched:
        patched.setattr(schema, "_create_ledger_state", _raises(fault))
        with pytest.raises(fault):
            open_repository(path)

    open_repository(path).close()


@pytest.mark.parametrize("fault", _FAULTS)
def test_a_safety_change_that_fails_unexpectedly_is_undone(
    store: OwnerStore, fault: type[BaseException], monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = store.repository
    with monkeypatch.context() as patched:
        patched.setattr(
            repository._decisions, "_set_automatic_safety_state", _raises(fault)
        )
        with pytest.raises(fault):
            repository.set_automatic_safety_state(
                AutomaticSafetyState(True, None, ()), 100
            )

    _assert_usable(repository, store.root / "owner.sqlite")


@pytest.mark.parametrize("fault", _FAULTS)
def test_a_level_check_that_fails_unexpectedly_is_undone(
    store: OwnerStore, fault: type[BaseException], monkeypatch: pytest.MonkeyPatch
) -> None:
    _change(store, WorkIdentityLevel.TITLE_AND_CREATOR, 100)
    with monkeypatch.context() as patched:
        patched.setattr(store.repository, "_persisted_case_sources", _raises(fault))
        with pytest.raises(fault):
            _check(store, 101)

    assert _marker(store) != WorkIdentityLevel.TITLE_AND_CREATOR.value
    _assert_usable(store.repository, store.root / "owner.sqlite")
    assert _check(store, 201) == "reconciled"


@pytest.mark.parametrize("fault", _FAULTS)
def test_an_outbox_delivery_that_fails_unexpectedly_is_undone(
    store: OwnerStore, fault: type[BaseException], monkeypatch: pytest.MonkeyPatch
) -> None:
    repository = store.repository
    target = store.case.target
    repository._recovery_outbox.enqueue(
        str(target["connection"]),
        str(target["library"]),
        str(target["item"]),
        (None, store.case.report_id, None, None, "report_only"),
        7,
    )
    (row,) = repository.pending_provider_recovery_outbox()
    with monkeypatch.context() as patched:
        patched.setattr(
            recovery_outbox, "_validate_provider_recovery_outbox_row", _raises(fault)
        )
        with pytest.raises(fault):
            repository.complete_provider_recovery_outbox(str(row[0]), delivered_at=100)

    assert repository.pending_provider_recovery_outbox() == (row,)
    _assert_usable(repository, store.root / "owner.sqlite")


@pytest.mark.parametrize("fault", _FAULTS)
def test_a_recovery_write_that_fails_unexpectedly_is_undone(
    tmp_path: Path, fault: type[BaseException], monkeypatch: pytest.MonkeyPatch
) -> None:
    recovery = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    with monkeypatch.context() as patched:
        patched.setattr(
            recovery, "_terminalize_exhausted_jobs", _raises(fault), raising=True
        )
        with pytest.raises(fault):
            recovery.resume_fanout(generation=1, now=1, token="token", lease_seconds=60)

    assert not recovery._connection.in_transaction
    assert recovery.enqueue_jobs((_job("one"),), enqueued_at=3) == 1
    recovery.close()


def test_a_recovery_write_is_undone_before_another_thread_is_let_in(
    tmp_path: Path,
) -> None:
    recovery = SQLiteProviderRecoveryStore.open(tmp_path / "recovery.sqlite")
    recovery._connection.execute(
        "CREATE TEMP TRIGGER refuse BEFORE INSERT ON provider_recovery_jobs "
        "BEGIN SELECT RAISE(ABORT, 'refused'); END"
    )
    undone = []

    def traced(statement: str) -> None:
        if statement == "ROLLBACK":
            undone.append(recovery._lock._is_owned())

    recovery._connection.set_trace_callback(traced)
    with pytest.raises(ProviderRecoveryStoreError, match="persistence is unavailable"):
        recovery.enqueue_jobs((_job("one"),), enqueued_at=3)

    assert undone == [True]
    recovery.close()


@pytest.mark.parametrize("fault", _FAULTS)
def test_a_kept_answer_that_fails_unexpectedly_is_undone(
    tmp_path: Path, fault: type[BaseException], monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = provider_responses.SQLiteProviderResponseStore.open(
        tmp_path / "provider-responses.sqlite"
    )
    reviewer = reviewer_answers.SQLiteReviewerAnswerStore.open(
        tmp_path / "reviewer-answers.sqlite"
    )
    rows = (("a" * 64, 7, b"{}"),)
    with monkeypatch.context() as patched:
        patched.setattr(provider_responses, "_prune", _raises(fault))
        patched.setattr(reviewer_answers, "_prune", _raises(fault))
        with pytest.raises(fault):
            provider.commit("open_library", rows)
        with pytest.raises(fault):
            reviewer.put("description_rewrite", "a" * 64, "answer")

    assert provider.get("open_library", "a" * 64) is None
    assert reviewer.get("description_rewrite", "a" * 64) is None
    provider.commit("open_library", rows)
    reviewer.put("description_rewrite", "a" * 64, "answer")
    assert not provider._connection.in_transaction
    assert not reviewer._connection.in_transaction
    assert provider.get("open_library", "a" * 64) == (b"{}", 7)
    assert reviewer.get("description_rewrite", "a" * 64) == "answer"
    provider.close()
    reviewer.close()


def test_a_sign_in_that_fails_unexpectedly_is_undone() -> None:
    sessions = SQLiteReviewSessionRepository.open_ephemeral()
    with pytest.raises(TypeError):
        # Refused by the count comparison, inside the transaction.
        sessions.begin_login(1, "c" * 64, 60, 5, None)  # type: ignore[arg-type]

    assert not sessions._connection.in_transaction
    assert sessions.begin_login(2, "c" * 64, 60, 5, 50)
    sessions.close()
