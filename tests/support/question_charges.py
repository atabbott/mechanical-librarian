"""Doubles for a question's charge (ADR-0120)."""

from __future__ import annotations

from collections.abc import Callable

from mechanical_librarian.application.reviewer_access import (
    LimitedTask,
    OpenedQuestion,
    ReviewerAccessApplicationError,
    ReviewerAccessRepository,
)
from mechanical_librarian.application.reviewer_contracts import QuestionCharge


class RecordingCharge:
    """A charge that records each call made on it, in order. `on_open` runs
    as it opens, before `refuse`, if given, is raised."""

    def __init__(
        self,
        *,
        refuse: BaseException | None = None,
        on_open: Callable[[], object] | None = None,
    ) -> None:
        self.calls: list[tuple[str, int | None]] = []
        self._refuse = refuse
        self._on_open = on_open

    def open(self, worst_case: int | None) -> None:
        self.calls.append(("open", worst_case))
        if self._on_open is not None:
            self._on_open()
        if self._refuse is not None:
            raise self._refuse

    def settle(self, cost: int | None) -> None:
        self.calls.append(("settle", cost))

    def release(self) -> None:
        self.calls.append(("release", None))


def charged[Answer](
    charge: QuestionCharge,
    answer: Callable[[], Answer],
    *,
    worst_case: int | None = None,
    cost: int | None = 0,
) -> Answer:
    """What an adapter does around its one completion, for a fake client:
    open the charge, ask, and settle it at `cost`, or unconfirmed when the
    asking raises."""
    charge.open(worst_case)
    try:
        result = answer()
    except BaseException:
        charge.settle(None)
        raise
    charge.settle(cost)
    return result


class LedgerCharge:
    """A charge opened in a library's own ledger, as reviewer access opens
    it, for a fake taste question: it counts the question toward its
    task's daily limit as it is sent, or refuses it unsent."""

    def __init__(
        self,
        store: ReviewerAccessRepository,
        task: LimitedTask,
        now: Callable[[], int],
        limit: int,
    ) -> None:
        self._store = store
        self._task = task
        self._now = now
        self._limit = limit
        self._charge_id: int | None = None

    def open(self, worst_case: int | None) -> None:
        opened = self._store.open_question(
            self._task,
            "openrouter",
            "example/vision",
            1,
            self._now(),
            self._limit,
            worst_case,
            early=False,
        )
        if not isinstance(opened, OpenedQuestion):
            raise ReviewerAccessApplicationError(opened)
        self._charge_id = opened.charge_id

    def settle(self, cost: int | None) -> None:
        charge_id, self._charge_id = self._charge_id, None
        if charge_id is not None:
            self._store.settle_question(charge_id, cost)

    def release(self) -> None:
        charge_id, self._charge_id = self._charge_id, None
        if charge_id is not None:
            self._store.release_question(charge_id)
