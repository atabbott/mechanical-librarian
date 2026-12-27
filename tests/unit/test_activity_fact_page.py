"""Pages and counts read from the Activity fact file equal the same query
over the facts in Python, at the cost ADR-0117 allows a search."""

from __future__ import annotations

import random
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence.activity_fact_file import (
    open_fact_file,
)
from mechanical_librarian.adapters.persistence.activity_facts import (
    ActivityFact,
    ActivityFactStore,
    _insert_facts,
)
from mechanical_librarian.domain.activity_records import ReadableActivityEvent

_BINDING = (1, 1, 1, "0" * 64)
_WORDS = ("dune", "émile", "\ud800", "a", "isbn 978", "ß")
_PAGES: dict[str, Callable[[int], int]] = {
    "first": lambda last: 1,
    "second": lambda last: 2,
    "before last": lambda last: max(1, last - 1),
    "last": lambda last: last,
    "after last": lambda last: last + 1,
    "far after": lambda last: 1_000_000,
}


def _facts() -> dict[tuple[str, str], ActivityFact]:
    """240 facts in few moments and event ids, so that a page often ends
    between two that only their kind or identity orders."""
    chosen = random.Random(2108)
    return {
        (kind, f"{index:03}"): ActivityFact(
            ReadableActivityEvent(f'{{"id":"{kind}{index}"}}'.encode()),
            " ".join(chosen.sample(_WORDS, chosen.randint(1, 4))),
            chosen.randint(1, 4) * 100,
            chosen.choice(("review", "policy", "safety")),
            chosen.choice(("event", "éclair", "")),
        )
        for index in range(80)
        for kind in ("decision", "write", "Zed")
    }


def _bytes(text: str) -> bytes:
    return text.encode("utf-8", "surrogatepass")


@pytest.fixture
def store(tmp_path: Path) -> Iterator[ActivityFactStore]:
    tmp_path.chmod(0o700)
    store = ActivityFactStore(tmp_path / "activity-facts.sqlite")
    db = open_fact_file(store._path, _BINDING)
    assert db is not None
    db.execute("BEGIN")
    _insert_facts(db, _facts())
    db.execute("COMMIT")
    store._db = db
    yield store
    store.close()


@pytest.mark.parametrize("page_name", _PAGES)
@pytest.mark.parametrize("size", [1, 7, 25, 240])
@pytest.mark.parametrize("after", [0, 200, 900])
@pytest.mark.parametrize("event_type", ["all", "review", "unknown"])
@pytest.mark.parametrize("search", [None, *_WORDS, "none of these", "d"], ids=ascii)
def test_every_page_and_count_equals_the_same_query_in_python(
    store: ActivityFactStore,
    search: str | None,
    event_type: str,
    after: int,
    size: int,
    page_name: str,
) -> None:
    """Pages are named by where they lie, as the total decides which is last."""
    ordered = sorted(
        _facts().items(),
        key=lambda item: (_bytes(item[0][0]), _bytes(item[0][1])),
    )
    ordered.sort(
        key=lambda item: (item[1].occurred_at, _bytes(item[1].event_id)), reverse=True
    )
    matching = [
        fact.event.document
        for _, fact in ordered
        if (search is None or search in fact.search)
        and event_type in ("all", fact.event_type)
        and fact.occurred_at >= after
    ]
    last = max(1, -(-len(matching) // size))
    page = _PAGES[page_name](last)
    served = min(page, last)
    selected = store.page(
        (store._incarnation, store._version),
        search=search,
        event_type=event_type,
        occurred_after=after,
        page=page,
        page_size=size,
    )
    assert selected is not None
    events, *rest = selected
    assert [event.document for event in events] == matching[
        (served - 1) * size : served * size
    ]
    assert rest == [len(matching), served, last]


@pytest.mark.parametrize("page", [1, 3, 99])
@pytest.mark.parametrize("search", ["a", "none of these"])
def test_a_search_reads_each_event_once(
    store: ActivityFactStore, search: str, page: int
) -> None:
    """The page and its count share one pass, so neither a common nor a rare
    word reads the search text twice. Only events of the moment and id a page
    ends in are read by both. A page past the last is counted, and the last
    page then read, afresh."""
    read: list[bytes] = []

    def instr(text: bytes, word: bytes) -> int:
        read.append(text)
        return text.find(word) + 1

    assert store._db is not None
    store._db.create_function("instr", 2, instr, deterministic=True)
    selected = store.page(
        (store._incarnation, store._version),
        search=search,
        event_type="all",
        occurred_after=0,
        page=page,
        page_size=25,
    )
    assert selected is not None
    facts = _facts().values()
    tied = Counter((fact.occurred_at, fact.event_id) for fact in facts)
    if page <= selected[3]:
        assert 0 <= len(read) - len(facts) <= max(tied.values())
    else:
        assert len(read) <= len(facts) * (3 if selected[1] else 2)


def test_a_page_and_its_count_are_of_one_snapshot(store: ActivityFactStore) -> None:
    """Another process's write cannot fall between the two."""
    db = store._db
    assert db is not None
    refused: list[str] = []

    def between(statement: str) -> None:
        if not statement.startswith("SELECT count(*)"):
            return
        with closing(sqlite3.connect(store._path, timeout=0)) as other:
            try:
                other.execute("DELETE FROM facts_order WHERE occurred_at=100")
                other.commit()
            except sqlite3.OperationalError as error:
                refused.append(str(error))

    db.set_trace_callback(between)
    served = store.page(
        (store._incarnation, store._version),
        search="",
        event_type="all",
        occurred_after=0,
        page=1,
        page_size=10,
    )
    db.set_trace_callback(None)
    assert served is not None and served[1] == 240
    assert refused == ["database is locked"] and not db.in_transaction


@pytest.mark.parametrize("column", ["event_id", "search"])
def test_a_damaged_order_row_is_refused_when_its_page_is_read(
    store: ActivityFactStore, column: str
) -> None:
    """The bytes are not text, so the row was not written by the product."""
    assert store._db is not None
    store._db.execute(
        f"UPDATE facts_order SET {column}=x'ff' WHERE occurred_at=400 AND kind=?",
        (b"write",),
    )
    assert (
        store.page(
            (store._incarnation, store._version),
            search=None,
            event_type="all",
            occurred_after=0,
            page=1,
            page_size=240,
        )
        is None
    )
    assert store._rebuilt and not store._disabled


def test_the_pending_count_is_read_once_until_the_file_changes(
    store: ActivityFactStore,
) -> None:
    """A step of a build asks several times how many are pending, and there
    are then as many as there are events."""
    counted: list[str] = []

    def pending() -> int:
        head = store.status(0)
        assert head is not None
        return head.pending

    def publish(statement: str) -> None:
        store._publish(store._version, lambda db: db.execute(statement))

    assert store._db is not None
    store._db.set_trace_callback(
        lambda sql: counted.append(sql) if "count(*) FROM pending" in sql else None
    )
    assert [pending(), pending()] == [0, 0]
    assert len(counted) == 1
    publish("INSERT INTO pending VALUES(x'00',x'00',x'00')")
    assert [pending(), pending()] == [1, 1]
    assert len(counted) == 2
    # Another process's write moves no version, and is seen all the same.
    with closing(sqlite3.connect(store._path)) as other:
        other.execute("DELETE FROM pending")
        other.commit()
    assert [pending(), pending()] == [0, 0]
    assert len(counted) == 3


def test_a_file_made_again_is_counted_again(store: ActivityFactStore) -> None:
    """A new file can reach the version the discarded one was counted at."""
    version = store._version
    store._publish(
        version, lambda db: db.execute("INSERT INTO pending VALUES(x'00',x'00',x'00')")
    )
    head = store.status(0)
    assert head is not None and head.pending == 1
    with store._lock:
        store._fail(damaged=True)
    store._db = open_fact_file(store._path, _BINDING)
    store._version, store._incarnation = version, object()
    store._publish(version, lambda db: None)
    head = store.status(0)
    assert head is not None and head.pending == 0
