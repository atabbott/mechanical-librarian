"""What happens on which simulated day."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from scripts.soak.sources import Fault

FAULTS = (
    Fault("open_library", "503", 3.25, 3.5),
    Fault("hardcover", "500", 6, 8),
    Fault("*", "offline", 11.4, 11.8),
    Fault("google_books", "503", 13, 13.5),
    Fault("itunes", "403", 17, 18),
    Fault("audible", "503", 19, 22),
    Fault("open_library", "timeout", 23, 23.3),
    Fault("inventaire", "garbage", 24, 24.3),
    # A refused key is the one fault here that only the owner can end.
    Fault("hardcover", "401", 26, 28),
)


@dataclass(frozen=True)
class Event:
    """`consent`, `restart`, `kill`, `upgrade`, or a `shelf` change."""

    day: float
    kind: str
    change: dict[str, Any] | None = None


def _shelf(day: float, change: str, count: int = 0) -> Event:
    return Event(day, "shelf", {"change": change, "count": count})


def month(works: int, days: int) -> list[Event]:
    """A library in daily use, a bulk import, outages, restarts and an upgrade."""
    few = max(1, works // 700)
    events = [
        Event(0, "consent"),
        Event(4.5, "restart"),
        _shelf(9.2, "add", max(1, works // 30)),
        Event(12.5, "kill"),
        _shelf(14.1, "down"),
        _shelf(14.35, "up"),
        _shelf(15.6, "error"),
        _shelf(15.7, "up"),
        _shelf(16.1, "missing", few),
        Event(20.5, "upgrade"),
        Event(25.5, "restart"),
        Event(29.5, "restart"),
    ]
    for day in range(1, days):
        events += [
            _shelf(day + 0.3, "add", max(1, works // 500)),
            _shelf(day + 0.45, "edit", few),
            _shelf(day + 0.6, "replace", max(1, few // 2)),
            _shelf(day + 0.75, "remove", max(1, few // 2)),
        ]
    return sorted((e for e in events if e.day < days), key=lambda event: event.day)
