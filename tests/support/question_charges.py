"""Doubles for a question's charge (ADR-0120)."""

from __future__ import annotations

from collections.abc import Callable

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
