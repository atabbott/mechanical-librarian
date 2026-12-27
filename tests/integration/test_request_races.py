"""Owner requests and background work, overlapping in chosen orders.

The real service runs in this process on a copy of a prepared demo library.
Each run lets one actor pass some of its scheduling points, lets the others
finish, then lets it go on, so a run's order is exact and repeats. Whatever the
order, the outcome must be one that taking the actors in turn also gives.

By default each pair runs a few evenly spaced orders and one random seed.
`ML_RACE_ORDERS=all` runs every order with one overlap, and `ML_RACE_SEEDS=N`
runs N random ones. A failure names the steps or the seed that repeat it on the
same prepared library. A new one plans its writes in another order, which can
move the point, so look for it again with `ML_RACE_ORDERS=all`.
"""

from __future__ import annotations

import copy
import hashlib
import itertools
import json
import os
import random
import sqlite3
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from functools import cache, partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from tests.support.interleaving import Interleaver, Run, Step
from tests.support.race_service import Answer, PreparedLibrary, RaceService, Tab
from tests.support.readme_demo import (
    FakeAudiobookshelf,
    prepared_state,
    running_demo,
    set_up_demo,
)

_BOOK, _QUIET_BOOK = "li_pride", "li_frankenstein"
_SCAN = "/api/v1/review-preparation/primary/books/scan"
_ALL = os.environ.get("ML_RACE_ORDERS") == "all"
_SEEDS = int(os.environ.get("ML_RACE_SEEDS", "1"))

# Why the write lane may give up a turn that an owner's request overtook. It
# takes the work up again at its next turn, which `_Races.end` checks.
_HARMLESS = {"claim_conflict", "draining", "paused", "transition_conflict"}

# A choice is refused only while a write to its own field is under way. The page
# says so, and everything else must end as if the choice had not been made.
_UNDER_WAY = [409, "already_decided"]

Actors = dict[str, Callable[[], object]]
Scenario = Callable[[RaceService, Sequence[Tab]], Actors]


@dataclass(frozen=True, slots=True)
class _Ended:
    """What one run answered, and the state it left once all work was done."""

    run: Run
    answers: dict[str, object]
    state: dict[str, object]
    # Each write sent, by whom, in order.
    writes: list[tuple[str, str]]

    @property
    def outcome(self) -> str:
        return json.dumps([self.answers, self.state], sort_keys=True, default=str)


@dataclass(slots=True)
class _Races:
    """One prepared library, and the runs made on copies of it."""

    library: PreparedLibrary
    copies: Iterator[Path]
    # Every run starts at this moment, however long the runs before it took: a
    # later start would find the next library check due.
    starts_at: int

    def end(
        self,
        scenario: Scenario,
        steps: Sequence[Step] = (),
        seed: int | None = None,
    ) -> _Ended:
        now = [self.starts_at]
        with patch("time.time", lambda: float(now[0])):
            service = self.library.service(next(self.copies))
            with service.running():
                tabs = [service.sign_in(), service.sign_in()]
                actors = scenario(service, tabs)
                before = len(service.sent)
                service.stopped_short.clear()
                rng = None if seed is None else random.Random(seed)
                run = Interleaver(steps, rng).run(actors)
                now[0] += 5
                answers = {
                    name: _answer(outcome.error or outcome.value)
                    for name, outcome in run.outcomes.items()
                }
                for _ in range(3):
                    assert set(service.stopped_short) <= _HARMLESS, run.schedule()
                    service.stopped_short.clear()
                    service.run_preparation()
                    service.run_writes()
                assert not service.stopped_short, run.schedule()
                writers = [
                    (actor, label)
                    for actor, label in run.trace
                    if label.startswith(("PATCH ", "POST /api/items"))
                ]
                sent = [
                    f"{call} {body.decode('latin-1')}"
                    for call, body in service.sent[before:]
                ]
                state = _state(service, tabs[0])
                assert not run.stalled, run.schedule()
                assert not service.shutdown_requested, run.schedule()
        return _Ended(
            run,
            answers,
            {**state, "sent": sorted(sent)},
            [(actor, body) for (actor, _), body in zip(writers, sent, strict=False)],
        )


def _answer(value: object) -> object:
    if isinstance(value, Answer):
        body: Any = value.body
        failed = isinstance(body, dict) and "error" in body
        return [value.status, body["error"]["code"] if failed else None]
    if isinstance(value, BaseException):
        raise value
    return value


def _get(tab: Tab, path: str) -> Any:
    answer = tab.get(path)
    assert answer.status == 200, (path, answer)
    return answer.body


def _state(service: RaceService, tab: Tab) -> dict[str, object]:
    """What the owner reads, and what Audiobookshelf holds, without the times."""
    fields: dict[str, object] = {}
    for item in _get(tab, "/api/v1/library?lens=all")["items"]:
        case = _get(tab, f"/api/v1/review-cases/{item['review_case_id']}")
        for field in case["fields"]:
            decision = field["human_decision"] or {}
            fields[f"{item['item']} {field['destination']}"] = [
                field["current"],
                field["manual_hold"],
                field["needs_attention"],
                decision.get("outcome"),
                decision.get("selected_value"),
            ]
    consent = _get(tab, "/api/v1/activity/consent-state")
    settings = _get(tab, "/api/v1/settings")["document"]
    presentation = _get(tab, "/api/v1/review-preparation")["presentation"]
    preparation = service.application._preparation
    assert preparation is not None and not preparation.recovery_required
    return {
        "fields": fields,
        "waiting": consent["waiting"],
        "consented": [
            entry["destination"]
            for capability in consent["capabilities"]
            for entry in capability["destinations"]
            if entry["consented"]
        ],
        "settings": settings,
        "preparation": presentation["state"],
        "library": {
            item: value["media"]["metadata"]
            for item, value in service.library.items.items()
        },
    }


# ------------------------------------------------------------------ the actors


def _case(tab: Tab, item: str) -> str:
    rows = _get(tab, "/api/v1/library?lens=all")["items"]
    return str(next(row["review_case_id"] for row in rows if row["item"] == item))


def _choose(
    tab: Tab,
    item: str,
    destination: str,
    value: str,
    outcome: str = "owner_entered",
) -> Callable[[], Answer]:
    """The owner's choice for a field, over what the tab shows now."""
    case = _case(tab, item)
    fields = _get(tab, f"/api/v1/review-cases/{case}")["fields"]
    field = next(entry for entry in fields if entry["destination"] == destination)
    body = {
        "destination": destination,
        "outcome": outcome,
        "selected_value": {"kind": "text", "value": value},
        "proposal_id": field["proposal_id"],
        "target_fingerprint": field["target_fingerprint"],
        "offered_alternatives_digest": field["offer_digest"],
    }
    path = f"/api/v1/review-cases/{case}/decisions"
    key = hashlib.sha256(value.encode()).hexdigest()
    return lambda: tab.post(path, body, idempotency_key=key)


def _accept_title(tab: Tab) -> Callable[[], Answer]:
    return _choose(tab, _BOOK, "title", "Pride and Prejudice", "accept")


def _save(tab: Tab, edit: Callable[[Any], None]) -> Callable[[], Answer]:
    """A Settings save of one change over what the tab shows now."""
    document = copy.deepcopy(_get(tab, "/api/v1/settings")["document"])
    revision = document["revision"]
    edit(document)
    document["revision"] = revision + 1
    body = {"document": document, "expected_revision": revision, "secrets": []}
    return lambda: tab.send("PATCH", "/api/v1/settings", body)


def _reduce_motion(document: Any) -> None:
    document["reduced_motion"] = "always_reduced"


def _poll_less(document: Any) -> None:
    document["server"]["library_polling_interval_seconds"] = 1800


def _one_source(document: Any) -> None:
    document["libraries"][0]["provider_connections"] = ["open"]


def _grants(tab: Tab) -> object:
    capability = _get(tab, "/api/v1/activity/consent-state")["capabilities"][0]
    allowed = [
        entry["destination"]
        for entry in capability["destinations"]
        if entry["state"] == "allowed"
    ]
    return {"grants": [{"library": "books", "destinations": allowed}]}


# ----------------------------------------------------------------- the library


@pytest.fixture(scope="module")
def prepared(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_Races]:
    """Two prepared works, with permission given and changes to write."""
    root = tmp_path_factory.mktemp("race-library")
    media = root / "media" / "books"
    copies = (tmp_path_factory.mktemp("race") / "data" for _ in itertools.count())
    with running_demo(root) as demo:
        for item in set(demo.audiobookshelf.items) - {_BOOK, _QUIET_BOOK}:
            del demo.audiobookshelf.items[item]
        with httpx.Client(
            base_url=demo.origin,
            headers={"origin": demo.origin},
            timeout=30,
            trust_env=False,
        ) as client:
            set_up_demo(client, demo)
            prepared_state(client)
    library = FakeAudiobookshelf(media)
    library.items = demo.audiobookshelf.items
    library.start()
    try:
        granted = next(copies)
        first = PreparedLibrary(root / "data", demo.origin, media, library)
        service = first.service(granted)
        with service.running():
            tab = service.sign_in()
            assert tab.post("/api/v1/activity/consent", _grants(tab)).status == 200
        yield _Races(
            PreparedLibrary(granted, demo.origin, media, library),
            copies,
            int(time.time()) + 120,
        )
    finally:
        library.close()


# ------------------------------------------------- any order ends as some turn


def _two_values(service: RaceService, tabs: Sequence[Tab]) -> Actors:
    return {
        "first": _accept_title(tabs[0]),
        "second": _choose(tabs[1], _BOOK, "title", "Pride & Prejudice"),
    }


def _two_saves(service: RaceService, tabs: Sequence[Tab]) -> Actors:
    return {
        "first": _save(tabs[0], _reduce_motion),
        "second": _save(tabs[1], _poll_less),
    }


def _save_and_choice(service: RaceService, tabs: Sequence[Tab]) -> Actors:
    return {
        "save": _save(tabs[0], _reduce_motion),
        "choice": _accept_title(tabs[1]),
    }


def _choice_and_scan(service: RaceService, tabs: Sequence[Tab]) -> Actors:
    choice = _accept_title(tabs[0])
    service.library.edit_on_next_read(_BOOK, "Pride and Prejudice (Annotated)")
    assert tabs[1].post(_SCAN).status == 202
    return {"choice": choice, "preparation": service.run_preparation}


def _choice_and_writes(service: RaceService, tabs: Sequence[Tab]) -> Actors:
    choice = _choose(tabs[0], _QUIET_BOOK, "publisher", "Penguin")

    def choose() -> Answer:
        under_way = _under_way(service, _QUIET_BOOK, "publisher")
        answer = choice()
        if _answer(answer) == _UNDER_WAY:
            assert under_way or _under_way(service, _QUIET_BOOK, "publisher")
        return answer

    return {"choice": choose, "writes": service.run_writes}


def _scan_and_writes(service: RaceService, tabs: Sequence[Tab]) -> Actors:
    return {"scan": lambda: tabs[0].post(_SCAN), "writes": service.run_writes}


def _consent_and_revoke(service: RaceService, tabs: Sequence[Tab]) -> Actors:
    grants = _grants(tabs[0])
    return {
        "consent": lambda: tabs[0].post("/api/v1/activity/consent", grants),
        "revoke": lambda: tabs[1].post("/api/v1/activity/primary/books/revoke"),
    }


def _without_choice(
    scenario: Scenario, service: RaceService, tabs: Sequence[Tab]
) -> Actors:
    actors = scenario(service, tabs)
    del actors["choice"]
    return actors


def _some(points: int) -> list[int]:
    """How many points the first actor passes before the others run."""
    if _ALL or points <= 2:
        return list(range(1, points + 1))
    return [points // 3, points * 2 // 3]


@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(_two_values, id="two-values-for-one-field"),
        pytest.param(_two_saves, id="two-settings-saves"),
        pytest.param(_save_and_choice, id="settings-save-and-choice"),
        pytest.param(_choice_and_scan, id="choice-and-scan"),
        pytest.param(_choice_and_writes, id="choice-and-writes"),
        pytest.param(_scan_and_writes, id="scan-now-and-writes"),
        pytest.param(_consent_and_revoke, id="permission-given-and-withdrawn"),
    ],
)
def test_an_overlap_ends_as_taking_turns_does(
    prepared: _Races, scenario: Scenario
) -> None:
    in_turn = prepared.end(scenario)
    first, second = in_turn.answers
    turns = {
        (first, second): in_turn,
        (second, first): prepared.end(scenario, [(second, None), (first, None)]),
    }
    for order, ended in turns.items():
        answer: Any = ended.answers[order[0]]
        assert answer is None or answer[1] is None, (order, answer)
    outcomes = {ended.outcome for ended in turns.values()}

    @cache
    def never_chosen() -> dict[str, object]:
        return prepared.end(partial(_without_choice, scenario)).state

    def as_in_turn(ended: _Ended) -> bool:
        if scenario is _choice_and_writes and ended.answers["choice"] == _UNDER_WAY:
            return ended.state == never_chosen()
        return ended.outcome in outcomes

    for (one, other), ended in turns.items():
        for passed in _some(ended.run.points(one)):
            steps: list[Step] = [(one, passed), (other, None)]
            assert as_in_turn(prepared.end(scenario, steps)), steps
    for seed in range(_SEEDS):
        assert as_in_turn(prepared.end(scenario, seed=seed)), f"seed {seed}"


def test_stop_writing_lets_only_the_write_under_way_finish(prepared: _Races) -> None:
    def scenario(service: RaceService, tabs: Sequence[Tab]) -> Actors:
        return {
            "writes": service.run_writes,
            "stop": lambda: tabs[0].post("/api/v1/field-effects/pause"),
            "resume": lambda: tabs[0].post("/api/v1/field-effects/resume"),
            "later writes": service.run_writes,
        }

    alone = prepared.end(scenario, [("writes", None)])
    for passed in _some(alone.run.points("writes")):
        steps: list[Step] = [("writes", passed), ("stop", None), ("writes", None)]
        ended = prepared.end(scenario, steps)
        stopped = max(i for i, (who, _) in enumerate(ended.run.trace) if who == "stop")
        sent = [
            label
            for who, label in ended.run.trace[stopped:]
            if who == "writes" and label.startswith("PATCH ")
        ]
        assert len(sent) <= 1, (passed, sent)
        assert ended.answers["stop"] == [204, None], passed
        assert ended.outcome == alone.outcome, passed


def test_everything_at_once_loses_and_repeats_nothing(prepared: _Races) -> None:
    """Two tabs and both background lanes, switched at random."""

    def scenario(service: RaceService, tabs: Sequence[Tab]) -> Actors:
        assert tabs[1].post(_SCAN).status == 202
        saves = {
            "motion": _save(tabs[0], _reduce_motion),
            "polling": _save(tabs[1], _poll_less),
        }
        choices = {
            "title": _accept_title(tabs[0]),
            "publisher": _choose(tabs[1], _QUIET_BOOK, "publisher", "Penguin"),
        }
        lanes = {
            "writes": service.run_writes,
            "preparation": service.run_preparation,
            "later writes": service.run_writes,
            "later preparation": service.run_preparation,
        }
        return {**saves, **choices, **lanes}

    for seed in range(_SEEDS):
        ended = prepared.end(scenario, seed=seed)
        repeat = f"seed {seed}: {ended.run.schedule()}"
        state: Any = ended.state
        saved = {
            "motion": state["settings"]["reduced_motion"] == "always_reduced",
            "polling": state["settings"]["server"]["library_polling_interval_seconds"]
            == 1800,
        }
        for name, landed in saved.items():
            expected = [200, None] if landed else [409, "settings_stale"]
            assert ended.answers[name] == expected, (name, repeat)
        assert any(saved.values()), repeat
        for name, item, value in (
            ("title", _BOOK, "Pride and Prejudice"),
            ("publisher", _QUIET_BOOK, "Penguin"),
        ):
            assert ended.answers[name] == [200, None], (name, repeat)
            assert state["library"][item][name] == value, (name, repeat)
        assert len(set(state["sent"])) == len(state["sent"]), repeat


# ---------------------------------------------------------------- found by these


def _work(service: RaceService) -> tuple[object, ...]:
    """The stage, state and attempt of the book being read."""
    connection = sqlite3.connect(
        f"file:{service.data / 'application.sqlite3'}?mode=ro", uri=True
    )
    try:
        row = connection.execute(
            "SELECT stage,state,attempt,failure_code FROM review_preparation_work"
            " WHERE item_id=?",
            (_BOOK,),
        ).fetchone()
    finally:
        connection.close()
    return tuple(row)


def _under_way(service: RaceService, item: str, destination: str) -> bool:
    """Whether a write to this field is claimed and its result not yet known."""
    connection = sqlite3.connect(
        f"file:{service.data / 'application.sqlite3'}?mode=ro", uri=True
    )
    try:
        row = connection.execute(
            "SELECT 1 FROM field_effects WHERE work_id=? AND destination=?"
            " AND state IN ('claimed','applying','reconciling')",
            (item, destination),
        ).fetchone()
    finally:
        connection.close()
    return row is not None


def _planned(service: RaceService) -> str:
    """A write planned and not begun."""
    connection = sqlite3.connect(
        f"file:{service.data / 'application.sqlite3'}?mode=ro", uri=True
    )
    try:
        row = connection.execute(
            "SELECT plan_id FROM field_effects WHERE state='planned'"
        ).fetchone()
    finally:
        connection.close()
    return str(row[0])


def _until_reading(ended: _Ended) -> int:
    """The point where preparation has claimed the changed book to read it."""
    labels = [label for actor, label in ended.run.trace if actor == "preparation"]
    listed = max(
        i for i, label in enumerate(labels) if label.endswith("/lib-books/items")
    )
    reads = [
        index
        for index, label in enumerate(labels)
        if index > listed and label == f"GET /api/items/{_BOOK}"
    ]
    return reads[1]


def test_settings_saves_spend_no_attempt_of_the_book_being_read(
    prepared: _Races,
) -> None:
    """Each save's runtime took the book from the worker still on it (#2626)."""

    def scenario(service: RaceService, tabs: Sequence[Tab]) -> Actors:
        service.library.edit_on_next_read(_BOOK, "Pride and Prejudice (Annotated)")
        assert tabs[1].post(_SCAN).status == 202
        return {
            "preparation": service.run_preparation,
            "motion": lambda: _save(tabs[0], _reduce_motion)(),
            "polling": lambda: _save(tabs[0], _poll_less)(),
            "motion again": lambda: _save(tabs[0], _reduce_motion)(),
            "claimed": lambda: _work(service),
            "next preparation": service.run_preparation,
        }

    alone = prepared.end(scenario, [("preparation", None)])
    ended = prepared.end(
        scenario,
        [
            ("preparation", _until_reading(alone)),
            *((name, None) for name in ("motion", "polling", "motion again")),
            ("claimed", None),
            ("next preparation", None),
        ],
    )
    assert ended.answers["claimed"] == ("extraction", "running", 1, None)
    # The book changed again as it was read, so the run says one book failed.
    assert ended.state["fields"] == alone.state["fields"]
    assert ended.state["preparation"] == alone.state["preparation"]


def test_changing_sources_leaves_the_book_being_read_alone(prepared: _Races) -> None:
    """The old worker's result was recorded on the new claim (#2632)."""

    def scenario(service: RaceService, tabs: Sequence[Tab]) -> Actors:
        service.library.edit_on_next_read(_BOOK, "Pride and Prejudice (Annotated)")
        assert tabs[1].post(_SCAN).status == 202
        return {
            "preparation": service.run_preparation,
            "save": _save(tabs[0], _one_source),
            "claimed": lambda: _work(service),
            "next preparation": service.run_preparation,
        }

    alone = prepared.end(scenario, [("preparation", None)])
    reading = _until_reading(alone)
    for passed in range(20, 200, 20 if _ALL else 90):
        ended = prepared.end(
            scenario,
            [
                ("preparation", reading),
                ("claimed", None),
                ("save", None),
                ("next preparation", passed),
                ("preparation", None),
            ],
        )
        assert ended.answers["claimed"] == ("extraction", "running", 1, None)
        assert ended.state["preparation"] == alone.state["preparation"], passed


def _before_write(ended: _Ended, number: int) -> range:
    """The points in which a write is read, checked, claimed and sent."""
    labels = [label for actor, label in ended.run.trace if actor == "writes"]
    sent = [index for index, label in enumerate(labels) if label.startswith("PATCH ")]
    return range(sent[number] - 12, sent[number] + 1, 1 if _ALL else 4)


def test_a_settings_save_sends_the_write_under_way_once(prepared: _Races) -> None:
    """The next runtime sent the held write again (#2633)."""

    def scenario(service: RaceService, tabs: Sequence[Tab]) -> Actors:
        return {
            "writes": service.run_writes,
            "save": _save(tabs[0], _reduce_motion),
            "next writes": service.run_writes,
        }

    alone = prepared.end(scenario, [("writes", None)])
    for passed in _before_write(alone, 0):
        steps: list[Step] = [("writes", passed), ("save", None), ("next writes", None)]
        ended = prepared.end(scenario, steps)
        assert ended.state == alone.state, steps


def test_a_write_the_api_was_asked_for_is_sent_once(prepared: _Races) -> None:
    """The next runtime's recovery sent the held request's write too (#2633)."""

    def scenario(service: RaceService, tabs: Sequence[Tab]) -> Actors:
        # A save that stops the lane early leaves writes planned and not begun.
        stop = _save(tabs[0], _reduce_motion)
        steps: list[Step] = [("writes", 70), ("stop", None), ("writes", None)]
        begun = Interleaver(steps).run({"writes": service.run_writes, "stop": stop})
        assert begun.outcomes["stop"].error is None and not begun.stalled
        plan = _planned(service)
        return {
            "request": lambda: tabs[1].post(f"/api/v1/field-effects/{plan}/apply"),
            "save": _save(tabs[0], _poll_less),
            "writes": service.run_writes,
        }

    alone = prepared.end(scenario, [("request", None)])
    labels = [label for actor, label in alone.run.trace if actor == "request"]
    sent = next(i for i, label in enumerate(labels) if label.startswith("PATCH "))
    for passed in range(sent - 4, sent + 1, 1 if _ALL else 2):
        steps: list[Step] = [("request", passed), ("save", None), ("writes", None)]
        ended = prepared.end(scenario, steps)
        assert ended.state == alone.state, steps


def test_a_held_write_never_replaces_a_newer_choice(prepared: _Races) -> None:
    """The old runtime's late write put its older value back (#2633)."""

    def scenario(service: RaceService, tabs: Sequence[Tab]) -> Actors:
        return {
            "writes": service.run_writes,
            "save": _save(tabs[0], _reduce_motion),
            "next writes": service.run_writes,
            "choice": lambda: _choose(tabs[1], _QUIET_BOOK, "publisher", "Penguin")(),
            "later writes": service.run_writes,
        }

    alone = prepared.end(scenario, [("writes", None)])
    publisher = next(
        index for index, (_, body) in enumerate(alone.writes) if "publisher" in body
    )
    recorded = 0
    for passed in _before_write(alone, publisher):
        steps: list[Step] = [
            ("writes", passed),
            ("save", None),
            ("next writes", None),
            ("choice", None),
            ("later writes", None),
        ]
        ended = prepared.end(scenario, steps)
        library: Any = ended.state["library"]
        if ended.answers["choice"] == [200, None]:
            recorded += 1
            assert library[_QUIET_BOOK]["publisher"] == "Penguin", steps
        else:
            # A field whose write is under way takes no new choice (#1573).
            assert ended.answers["choice"] == [409, "already_decided"], steps
            assert library[_QUIET_BOOK]["publisher"] == "Lackington", steps
    assert recorded


@pytest.mark.parametrize(
    "page", ["library?lens=all", "attention"], ids=["library", "attention"]
)
def test_a_page_opened_as_a_save_takes_effect_is_answered(
    prepared: _Races, page: str
) -> None:
    """The replaced runtime refused the reads it had accepted (#2627)."""

    def scenario(service: RaceService, tabs: Sequence[Tab]) -> Actors:
        return {
            "save": _save(tabs[0], _reduce_motion),
            "read": lambda: tabs[1].get(f"/api/v1/{page}"),
        }

    alone = prepared.end(scenario, [("read", None)])
    for passed in range(1, alone.run.points("read") + 1 if _ALL else 5):
        ended = prepared.end(scenario, [("read", passed), ("save", None)])
        assert ended.answers == {"save": [200, None], "read": [200, None]}, passed


def test_an_overtaken_settings_save_is_out_of_date(prepared: _Races) -> None:
    """One order answered a server fault, so the page dropped the edits (#2628)."""
    for passed in range(1, 6):
        ended = prepared.end(_two_saves, [("first", passed), ("second", None)])
        assert sorted(ended.answers.values(), key=str) == [
            [200, None],
            [409, "settings_stale"],
        ], passed


_RETOLD = "Frankenstein, Retold for the Race"


def _scan_during_the_write(service: RaceService, tabs: Sequence[Tab]) -> Actors:
    """The owner's chosen title is written while a library check reads it."""
    chosen = _choose(tabs[0], _QUIET_BOOK, "title", _RETOLD)()
    assert chosen.status == 200, chosen

    def scan() -> object:
        answer = tabs[1].post(_SCAN)
        service.run_preparation()
        return answer

    return {"writes": service.run_writes, "scan": scan}


@pytest.fixture(scope="module")
def claimed_write(prepared: _Races) -> tuple[int, int]:
    """The writer's steps, run alone, at which the title's claim is written
    and its PATCH is sent."""
    alone = prepared.end(_scan_during_the_write, [("writes", None)])
    labels = [label for actor, label in alone.run.trace if actor == "writes"]
    sent = [index for index, label in enumerate(labels) if label.startswith("PATCH ")]
    written = next(
        index for index, (_, body) in enumerate(alone.writes) if _RETOLD in body
    )
    # The step after the claim's lock writes the claim. A reading published
    # before it replaces the plan, as #2264 has it.
    lock = max(
        index
        for index in range(sent[written])
        if labels[index].startswith("lock application.field_effects")
    )
    return lock + 1, sent[written]


# How far the writer is before its PATCH when the library check runs whole.
_OVERLAPS = {
    "claim-written": 4,
    "claim-read-back": 3,
    "before-the-current-value-is-asked": 2,
    "current-value-asked": 1,
    "before-the-title-is-sent": 0,
    "title-sent": -1,
}


def test_the_overlaps_cover_the_claim_through_the_write(
    claimed_write: tuple[int, int],
) -> None:
    claim, sent = claimed_write
    assert list(_OVERLAPS.values()) == list(range(sent - claim - 1, -2, -1))


@pytest.mark.parametrize("before", _OVERLAPS.values(), ids=_OVERLAPS.keys())
def test_a_reading_published_while_its_write_is_sent_asks_nothing(
    prepared: _Races, claimed_write: tuple[int, int], before: int
) -> None:
    """A library check that read the book after the owner's title was claimed
    for writing, and before it was sent, saw the title the write replaces. The
    choice was written once, then asked again as a changed value until the
    next reading (#2695)."""
    passed = claimed_write[1] - before
    steps: list[Step] = [("writes", passed), ("scan", None), ("writes", None)]
    ended = prepared.end(_scan_during_the_write, steps)
    fields: Any = ended.state["fields"]
    library: Any = ended.state["library"]
    assert library[_QUIET_BOOK]["title"] == _RETOLD, steps
    assert fields[f"{_QUIET_BOOK} title"][2:4] == [False, "owner_entered"], steps
