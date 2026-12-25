"""The parts of the soak whose fault would look like the product's."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from scripts.soak import library
from scripts.soak.audiobookshelf import Shelf
from scripts.soak.sources import Fault, Sources

_START = 1_798_761_600.0


def _sources(faults: list[Fault] | None = None, *, daily: int = 5000) -> Sources:
    return Sources(50, faults or [], _START, daily, daily, [])


def _known(source: str) -> library.Work:
    return next(w for w in map(library.work, range(50)) if source in w.known)


def _google(sources: Sources, isbn: str) -> httpx.Response:
    client = httpx.Client(transport=sources)
    address = "https://www.googleapis.com/books/v1/volumes"
    return client.get(address, params={"q": f"isbn:{isbn}"})


def test_the_clock_jumps_only_while_every_waiting_thread_is_idle() -> None:
    # In a child, because installing the clock replaces `time` for the process.
    program = """
import threading, time
from scripts.soak import clock
real = time.monotonic
clock.install(1000.0)
woken = []
def waiter():
    threading.Event().wait(3600)
    woken.append(time.time())
thread = threading.Thread(target=waiter)
thread.start()
while not clock.idle():
    clock.real_sleep(0.001)
began = real()
clock.jump(3599)
assert clock.idle() and not woken
clock.jump(2)
thread.join()
time.sleep(30)
assert woken[0] >= 4600 and time.time() >= 4630 and real() - began < 5
"""
    subprocess.run(
        [sys.executable, "-c", program],
        cwd=Path(__file__).parents[2],
        check=True,
        timeout=30,
    )


def test_a_source_refuses_once_its_daily_count_is_spent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("time.time", lambda: _START)
    sources, work = _sources(daily=2), _known("google_books")

    answers = [_google(sources, work.isbn).status_code for _ in range(3)]

    assert answers == [200, 200, 429]
    (row,) = sources.take_day(0)
    assert (row["answered"], row["refused"], row["most_in_a_minute"]) == (2, 1, 3)
    assert sources.take_day(0) == []


def test_a_source_fails_only_between_the_days_of_its_fault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sources, work = (
        _sources([Fault("google_books", "503", 1, 2)]),
        _known("google_books"),
    )
    answers = []
    for day in (0.9, 1.5, 2.0):
        monkeypatch.setattr("time.time", lambda at=day: _START + at * 86_400)
        answers.append(_google(sources, work.isbn).status_code)

    assert answers == [200, 503, 200]


def test_covers_are_counted_apart_from_the_source_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("time.time", lambda: _START)
    sources = _sources()

    sources.cover("https://covers.openlibrary.org/b/id/100001-L.jpg")

    assert [row["source"] for row in sources.take_day(0)] == ["covers.openlibrary.org"]


def test_a_resumed_shelf_has_every_change_the_stopped_one_took(tmp_path: Path) -> None:
    stopped = Shelf(tmp_path, 12)
    key = next(iter(stopped.items))
    stopped.change("patch", key, b'{"metadata": {"publisher": "Ninth Bridge"}}')
    stopped.change("cover", key, b"picture")
    for change in ("add", "replace", "remove"):
        step = {"change": change, "count": 2, "at": _START}
        stopped.change("soak", "", json.dumps(step).encode())

    resumed = Shelf(tmp_path, 12)

    assert resumed.items == stopped.items
    assert resumed.covers == stopped.covers
    assert len(resumed.items) == 12
