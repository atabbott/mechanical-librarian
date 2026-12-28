"""Clearing a field and entering names against a real store (#1523, ADR-0105).

Every write goes through the guarded path over the fake library, so a clear is
shown planned with an empty desired value, written, read back and held, and a
refusal is shown to have appended nothing.
"""

from __future__ import annotations

import json
import sqlite3
import unicodedata
from collections.abc import Iterator
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.level_reconciliation import (
    HUMAN_DECISION_INSERT_SQL,
    decision_copies,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.owner_field_answers import next_ordinal
from mechanical_librarian.application.metadata_report import LedgerAltered
from mechanical_librarian.application.review_web import (
    InspectCurrentReviewCase,
    RecordHumanDecision,
    ReviewWebError,
)
from mechanical_librarian.domain.evidence_bounds import without_spelling_marks
from mechanical_librarian.domain.human_decision import (
    HumanDecisionError,
    owner_name,
    validate_owner_value,
)
from tests.support.genre_reports import genre_report
from tests.support.owner_field_record import hold_token
from tests.support.owner_values import OwnerStore, rewritten

EMPTY = {"kind": "empty", "value": None}
# Synthetic sentinels: no decision or effect event may carry them.
SENTINEL_NAMES = ("Quillon Sentinelle", "Zebulon Markwright")
SENTINEL_SUBTITLE = "Sentinel Subtitle Ninety"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[OwnerStore]:
    value = OwnerStore(
        tmp_path,
        rewritten(
            genre_report(current=("Drama",)),
            subtitle=SENTINEL_SUBTITLE,
            publisher="Harbour Press",
        ),
    )
    yield value
    value.close()


def _rows(store: OwnerStore) -> int:
    return store.repository._connection.execute(
        "SELECT (SELECT count(*) FROM human_decisions)"
        "+(SELECT count(*) FROM human_decision_events)"
    ).fetchone()[0]


def _refused(store: OwnerStore, code: str, *args, **kwargs) -> None:
    before = _rows(store)
    with pytest.raises(HumanDecisionError) as error:
        store.decide(*args, **kwargs)
    assert error.value.code == code
    assert _rows(store) == before


def _field(store: OwnerStore, destination: str) -> dict[str, object]:
    detail = InspectCurrentReviewCase(store.repository).run(store.case.review_case_id)
    return next(
        value for value in detail["fields"] if value["destination"] == destination
    )


def _hold(store: OwnerStore, destination: str) -> str | None:
    return hold_token(store.repository, store.case.review_case_id, destination)


@pytest.mark.parametrize(
    ("destination", "held"),
    (
        ("subtitle", SENTINEL_SUBTITLE),
        ("publisher", "Harbour Press"),
        ("genres", ["Drama"]),
    ),
    ids=("subtitle", "publisher", "genres"),
)
def test_a_clear_is_written_read_back_held_and_audited(
    store: OwnerStore, destination: str, held: object
) -> None:
    control = _field(store, destination)["owner_control"]
    # No source returns a subtitle or publisher here, so those rows are
    # context only and offer no control (#1527); the store still takes a clear.
    assert (control and control["clear"]) is (True if destination == "genres" else None)
    decision = store.decide("owner_entered", EMPTY, destination=destination)
    # Every clear holds its field, with no automatic decision on the case.
    assert _hold(store, destination) == decision.decision_id
    written = store.write(decision)
    assert (written.plan.pre_value, written.plan.desired_value) == (held, None)
    assert store.target.read(written.plan).value is None
    events = store.repository._connection.execute(
        "SELECT kind FROM human_decision_events WHERE decision_id=?",
        (decision.decision_id,),
    ).fetchall()
    assert events == [("human_decision_recorded",)]
    assert _field(store, destination)["human_decision"]["selected_value"] == EMPTY


def test_title_and_authors_refuse_an_empty_value_and_append_nothing(
    store: OwnerStore,
) -> None:
    _refused(store, "owner_value_required", "owner_entered", EMPTY)
    _refused(
        store, "owner_value_required", "owner_entered", {"kind": "text", "value": ""}
    )
    _refused(
        store, "owner_value_required", "owner_entered", EMPTY, destination="authors"
    )
    _refused(
        store,
        "owner_value_required",
        "owner_entered",
        {"kind": "list", "value": []},
        destination="authors",
    )
    assert _field(store, "title")["owner_control"]["clear"] is False
    assert _field(store, "authors")["owner_control"]["clear"] is False


def test_the_web_command_states_a_required_value_as_its_own_refusal(
    store: OwnerStore,
) -> None:
    field = _field(store, "title")
    before = _rows(store)
    with pytest.raises(ReviewWebError) as refused:
        RecordHumanDecision(store.repository, clock=store.clock).run(
            store.case.review_case_id,
            proposal_id=str(field["proposal_id"]),
            target_fingerprint=str(field["target_fingerprint"]),
            destination="title",
            actor="owner",
            outcome="owner_entered",
            selected_value=dict(EMPTY),
            idempotency_key="owner-command-required-0001",
            offered_alternatives_digest=str(field["offer_digest"]),
        )
    assert refused.value.code == "owner_value_required"
    assert _rows(store) == before


def test_an_empty_field_refuses_a_clear_as_unchanged(tmp_path: Path) -> None:
    store = OwnerStore(tmp_path, genre_report())
    try:
        _refused(
            store, "owner_value_unchanged", "owner_entered", EMPTY, destination="genres"
        )
    finally:
        store.close()


def test_authors_take_names_in_the_owner_order_and_no_event_carries_one(
    store: OwnerStore, capfd: pytest.CaptureFixture[str]
) -> None:
    names = {"kind": "list", "value": list(reversed(SENTINEL_NAMES))}
    control = _field(store, "authors")["owner_control"]
    assert control["names"] == {
        "max_items": 32,
        "max_characters": 512,
        "previous": None,
    }
    assert control["current"] == ["Ada Example"]
    written = store.write(store.decide("owner_entered", names, destination="authors"))
    assert written.plan.desired_value == list(reversed(SENTINEL_NAMES))
    store.write(store.decide("owner_entered", EMPTY, destination="subtitle"))
    captured = capfd.readouterr()
    documents = [
        row[0]
        for row in store.repository._connection.execute(
            "SELECT document FROM human_decision_events"
        )
    ]
    assert len(documents) == 2
    for sentinel in (*SENTINEL_NAMES, SENTINEL_SUBTITLE):
        assert sentinel not in captured.err
        assert sentinel not in captured.out
        assert all(sentinel not in document for document in documents)
    for document in map(json.loads, documents):
        assert set(document) == {
            "actor",
            "decision_id",
            "destination",
            "event_id",
            "kind",
            "occurred_at",
            "outcome",
            "review_case_id",
            "schema_version",
        }


def test_the_longest_name_is_written_in_any_script(store: OwnerStore) -> None:
    # Four bytes for each of its 512 code points (#2110).
    longest = _names("\U00020000" * 512)
    written = store.write(store.decide("owner_entered", longest, destination="authors"))
    assert store.target.read(written.plan).value == longest["value"]


def test_authors_are_taken_only_in_the_order_audiobookshelf_keeps(
    store: OwnerStore,
) -> None:
    """Audiobookshelf keeps the authors a work has in their order and adds new
    names after them, so a list in another order is refused (#2880)."""
    _refused(
        store,
        "owner_value_invalid",
        "owner_entered",
        _names("Bo Writer", "Ada Example"),
        destination="authors",
    )
    written = store.write(
        store.decide(
            "owner_entered", _names("Ada Example", "Bo Writer"), destination="authors"
        )
    )
    assert written.plan.desired_value == ["Ada Example", "Bo Writer"]


def test_previous_names_are_offered_once_the_field_moved_on(store: OwnerStore) -> None:
    store.write(
        store.decide(
            "owner_entered",
            {"kind": "list", "value": list(SENTINEL_NAMES)},
            destination="authors",
        )
    )
    store.publish(
        rewritten(
            genre_report(current=("Drama",)),
            subtitle=SENTINEL_SUBTITLE,
            publisher="Harbour Press",
            authors=SENTINEL_NAMES,
        )
    )
    names = _field(store, "authors")["owner_control"]["names"]
    assert names["previous"] == ["Ada Example"]


def test_previous_names_the_owner_cannot_enter_are_not_offered(tmp_path: Path) -> None:
    """The form takes each name once, and a mark nobody sees tells none apart."""
    twice = ("Ada\u200d Example", "Ada Example")
    store = OwnerStore(
        tmp_path, rewritten(genre_report(current=("Drama",)), authors=twice)
    )
    try:
        store.write(
            store.decide("owner_entered", _names("Bo Writer"), destination="authors")
        )
        store.publish(
            rewritten(genre_report(current=("Drama",)), authors=("Bo Writer",))
        )
        control = _field(store, "authors")["owner_control"]
        assert control["current"] == ["Bo Writer"]
        assert control["names"]["previous"] is None
    finally:
        store.close()


def _insert(store: OwnerStore, outcome: str, selected: str) -> None:
    store.repository._connection.execute(
        HUMAN_DECISION_INSERT_SQL,
        (
            next_ordinal(store.repository._connection),
            "human_decision_" + "f" * 64,
            store.case.review_case_id,
            "review_proposal_" + "e" * 64,
            "d" * 64,
            "subtitle",
            "owner",
            outcome,
            selected,
            "c" * 64,
            "b" * 64,
            1,
            "{}",
            *decision_copies(store.case, "subtitle"),
            None,
            None,
            None,
            None,
        ),
    )


@pytest.mark.parametrize(
    ("outcome", "selected"),
    (
        ("owner_entered", '{"kind":"unknown","value":"x"}'),
        ("owner_entered", '"just text"'),
        ("owner_entered", '{"kind":"empty","value":"x"}'),
        ("accept", '{"kind":"empty","value":null}'),
        ("keep_current", '{"kind":"empty","value":null}'),
    ),
    ids=(
        "unknown-kind",
        "not-an-object",
        "empty-with-value",
        "empty-accept",
        "empty-keep",
    ),
)
def test_the_store_admits_only_closed_selected_kinds(
    store: OwnerStore, outcome: str, selected: str
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        _insert(store, outcome, selected)


def test_the_store_admits_the_empty_kind_on_an_owner_entered_row(
    store: OwnerStore,
) -> None:
    _insert(store, "owner_entered", '{"kind":"empty","value":null}')
    stored = store.repository._connection.execute(
        "SELECT count(*) FROM human_decisions WHERE selected_value_document="
        '\'{"kind":"empty","value":null}\''
    ).fetchone()
    assert stored == (1,)


def test_a_store_built_before_the_empty_kind_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current = schema._HUMAN_DECISIONS_SQL
    earlier = current[: current.index(", CHECK(selected_value_document='null'")] + ")"
    monkeypatch.setattr(schema, "_HUMAN_DECISIONS_SQL", earlier)
    path = tmp_path / "earlier.sqlite"
    open_repository(path).close()
    monkeypatch.setattr(schema, "_HUMAN_DECISIONS_SQL", current)
    before = path.read_bytes()
    # Same ledger format, ledger table stored differently: an altered ledger
    # (#2379).
    with pytest.raises(LedgerAltered):
        open_repository(path, create=False)
    assert path.read_bytes() == before


# One name for each invisible spelling mark (ADR-0018), as a library lists it.
_MARKED_NAMES = {
    "soft-hyphen": "Don\u00adau Writer",
    "non-joiner": "\u0639\u0644\u06cc\u200c\u0631\u0636\u0627",
    "joiner": "\u0915\u094d\u200d\u0937",
    "word-joiner": "Ada\u2060Example",
    "byte-order-mark": "Ada\ufeff Example",
    "left-to-right": "Ada Example\u200e",
    "right-to-left": "\u05e1\u05e4\u05e8\u200f",
    "arabic-letter": "\u0633\u0641\u0631\u061c",
}


@pytest.fixture(params=list(_MARKED_NAMES.values()), ids=list(_MARKED_NAMES))
def marked(tmp_path: Path, request: pytest.FixtureRequest) -> Iterator[OwnerStore]:
    value = OwnerStore(
        tmp_path,
        rewritten(genre_report(current=("Drama",)), authors=(request.param,)),
    )
    yield value
    value.close()


def _names(*names: str) -> dict[str, object]:
    return {"kind": "list", "value": list(names)}


def test_a_name_is_added_beside_one_with_an_invisible_mark(marked: OwnerStore) -> None:
    (listed,) = _field(marked, "authors")["owner_control"]["current"]
    names = _names(listed, "Bo Writer")
    written = marked.write(marked.decide("owner_entered", names, destination="authors"))
    # The mark goes back exactly as the library spelled it.
    assert written.plan.desired_value == [listed, "Bo Writer"]
    assert marked.target.read(written.plan).value == [listed, "Bo Writer"]
    # The case now holds what it wrote, so the next change starts from there.
    marked.decide(
        "owner_entered", _names(listed, "Bo Writer", "Cy Writer"), destination="authors"
    )


def test_a_mark_the_field_does_not_list_is_still_refused(marked: OwnerStore) -> None:
    (listed,) = _field(marked, "authors")["owner_control"]["current"]
    for refused in (
        ["Bo\u200c Writer"],
        [listed, "Bo Writer\u200f"],
        # The listed name, changed: that is a typed name now.
        [f"{listed} Jr"],
        # The same name twice, to anyone reading it.
        [listed, without_spelling_marks(listed)],
    ):
        _refused(
            marked,
            "owner_value_invalid",
            "owner_entered",
            _names(*refused),
            destination="authors",
        )


@pytest.mark.parametrize(
    "stored",
    (
        "\u05e9\u05c1\u05bc\u05dc\u05d5\u05b9\u05dd\u200f",
        "Jose\u0301\u200e",
        "Ali  Re\u200cza",
    ),
    ids=("mark-order", "decomposed", "two-spaces"),
)
def test_a_marked_name_the_library_spells_loosely_is_kept(
    tmp_path: Path, stored: str
) -> None:
    store = OwnerStore(
        tmp_path, rewritten(genre_report(current=("Drama",)), authors=(stored,))
    )
    # What the form sends: the listed name as owner text is spelled.
    sent = " ".join(unicodedata.normalize("NFC", stored).split())
    assert sent != stored
    try:
        written = store.write(
            store.decide(
                "owner_entered", _names(sent, "Bo Writer"), destination="authors"
            )
        )
        assert written.plan.desired_value == [sent, "Bo Writer"]
    finally:
        store.close()


def test_a_marked_name_a_source_proposes_is_taken(store: OwnerStore) -> None:
    proposed = "\u0639\u0644\u06cc\u200c\u0631\u0636\u0627"
    proposal: dict[str, object] = {
        "destination": "authors",
        "result": {
            "alternatives": [
                {
                    "assessment": "changes_target",
                    "value": {"kind": "list", "value": [proposed]},
                }
            ]
        },
    }
    entered = _names("Ada Example", proposed)
    validate_owner_value(store.case, proposal, entered)
    with pytest.raises(HumanDecisionError):
        validate_owner_value(store.case, {**proposal, "result": {}}, entered)


@pytest.mark.parametrize(
    "name",
    (
        "Ada\u200b Example",
        "Ada\u202e Example",
        "\u200d",
        "https:\u200d//example.test",
        " Ada\u200d Example",
        "Ada \u200d" + "e" * 512,
    ),
    ids=("zero-width-space", "override", "mark-alone", "address", "blank", "long"),
)
def test_a_mark_admits_nothing_else(name: str) -> None:
    assert not owner_name(name)


def test_previous_names_with_a_mark_are_offered_and_taken(marked: OwnerStore) -> None:
    (listed,) = _field(marked, "authors")["owner_control"]["current"]
    marked.write(
        marked.decide("owner_entered", _names("Bo Writer"), destination="authors")
    )
    marked.publish(rewritten(genre_report(current=("Drama",)), authors=("Bo Writer",)))
    names = _field(marked, "authors")["owner_control"]["names"]
    assert names["previous"] == [listed]
    marked.decide("owner_entered", _names(listed), destination="authors")
