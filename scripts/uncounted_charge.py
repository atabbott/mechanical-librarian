"""The one charge a script's direct adapter call carries (ADR-0120).

A script asks a reviewer outside the application: nothing it sends counts
toward a daily limit or a month's spending, so its charge records nothing.
"""

from __future__ import annotations


class UncountedCharge:
    """A `QuestionCharge` that opens, settles and releases nothing."""

    def open(self, worst_case: int | None) -> None:
        return None

    def settle(self, cost: int | None) -> None:
        return None

    def release(self) -> None:
        return None


UNCOUNTED = UncountedCharge()

__all__ = ["UNCOUNTED", "UncountedCharge"]
