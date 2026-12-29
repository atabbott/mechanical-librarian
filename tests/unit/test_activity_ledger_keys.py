"""Activity's page keys, read kind by kind, against the whole union ranked.

A reader the fact file does not serve pages by `_activity_keys` (ADR-0117).
It reads each kind on its own and ranks only a kind whose partition can hold
several rows, so it must select exactly the keys the whole union ranks, and
refuse exactly where the whole union fails to read a row. Rows here are
planted around the writers and their checks, as only damage or an
out-of-band copy can make them.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterator
from functools import partial
from typing import Any
from unittest.mock import patch

import pytest

from mechanical_librarian.adapters.persistence import field_effect_activity as activity
from mechanical_librarian.domain.field_effect import FieldEffectError
from tests.support.activity_fact_witness import (  # noqa: F401
    _bypassing_triggers,
    _Ledger,
    ledger,
)
from tests.support.activity_seed import SEED_NOW

PREDICATES = (
    ("occurred_at>=?", (0,)),
    ("occurred_at>=?", (SEED_NOW + 700,)),
    ("occurred_at>=?", (SEED_NOW + 10**9,)),
    *(
        ("occurred_at>=? AND event_type=?", (0, event_type))
        for event_type in ("review", "metadata", "safety", "policy", "unknown")
    ),
)
KINDS = {
    "field_effect",
    "human_decision",
    "automatic_decision",
    "description_preparation",
    "description_decision",
    "field_effect_no_change",
    "cover_safeguard",
    "policy_transition",
    "owner_link",
    "identifier_import",
    "genre_answer_application",
    "isbn_refusal",
}


def _id(prefix: str, length: int, number: int) -> str:
    return prefix + format(number, "x").rjust(length - len(prefix), "0")


OWN_REPORT = _id("report_", 71, 7)
OWN_CASE = _id("review_case_", 76, 7)


def _insert(raw: sqlite3.Connection, table: str, **values: object) -> None:
    """Insert a row, filling every other required column with a stand-in."""
    for name, kind, required in (
        (row[1], row[2].upper(), row[3])
        for row in raw.execute(f"PRAGMA table_info({table})")
    ):
        if name not in values and required:
            values[name] = 1 if "INT" in kind else "0" * 64
    raw.execute(
        f"INSERT INTO {table}({','.join(values)}) VALUES "
        f"({','.join('?' * len(values))})",
        tuple(values.values()),
    )


def _plant(raw: sqlite3.Connection) -> None:
    """One or more rows of every kind, and every partition that holds several."""
    raw.execute("PRAGMA ignore_check_constraints=ON")
    raw.execute("PRAGMA foreign_keys=OFF")
    case, report = raw.execute(
        "SELECT review_case_id,report_id FROM review_cases LIMIT 1"
    ).fetchone()
    at = SEED_NOW + 500
    consideration = _id("cover_consideration_", 84, 1)
    _insert(
        raw,
        "cover_considerations",
        consideration_id=consideration,
        review_case_id=case,
        report_id=report,
        occurred_at=at,
        document=json.dumps({"reviewer_status": "completed"}),
    )
    for number, kind in enumerate(("automatic_prepared", "stale", "selected"), 1):
        _insert(
            raw,
            "cover_consideration_events",
            event_id=_id("cover_consideration_event_", 90, number),
            consideration_id=consideration,
            review_case_id=case,
            kind=kind,
            decision_id=_id("automatic_decision_", 83, 99),
            occurred_at=at + number,
            document="{}",
        )
    # A preparation that asked no reviewer is left out; its owner retry is not.
    (digest,) = raw.execute(
        "SELECT document_digest FROM metadata_reports WHERE report_id=?", (report,)
    ).fetchone()
    unasked = _id("cover_consideration_", 84, 2)
    _insert(
        raw,
        "cover_considerations",
        consideration_id=unasked,
        review_case_id=case,
        report_id=report,
        occurred_at=at,
        document=json.dumps(
            {"reviewer_status": "unavailable", "report_document_digest": digest}
        ),
    )
    for number, kind in enumerate(("automatic_prepared", "owner_retry_prepared"), 4):
        _insert(
            raw,
            "cover_consideration_events",
            event_id=_id("cover_consideration_event_", 90, number),
            consideration_id=unasked,
            review_case_id=case,
            kind=kind,
            decision_id=_id("automatic_decision_", 83, 98),
            occurred_at=at + number,
            document="{}",
        )
    # One automatic decision id in both decision ledgers, the selection
    # earlier, at the same time and later; and a selection alone.
    for number, offset in enumerate((-50, 0, 50), 1):
        decision = _id("automatic_decision_", 83, number)
        _insert(
            raw,
            "automatic_decisions",
            decision_id=decision,
            review_case_id=case,
            destination=f"field{number}",
            idempotency_digest=format(number, "064x"),
            occurred_at=at,
            document=json.dumps({"policy_generation": 1}),
            policy_generation=1,
        )
        _insert(
            raw,
            "automatic_cover_selections",
            selection_id=_id("automatic_cover_selection_", 90, number),
            decision_id=decision,
            consideration_id=consideration,
            occurred_at=at + offset,
            document=json.dumps({"decision_document": "{}"}),
        )
    _insert(
        raw,
        "automatic_cover_selections",
        selection_id=_id("automatic_cover_selection_", 90, 9),
        decision_id=_id("automatic_decision_", 83, 99),
        consideration_id=consideration,
        occurred_at=at + 9,
        document=json.dumps({"decision_document": "{}"}),
    )
    # An automatic decision and a cover selection whose case and report
    # nothing else reads.
    _insert(raw, "metadata_reports", report_id=OWN_REPORT, document="{}")
    _insert(raw, "review_cases", review_case_id=OWN_CASE, report_id=OWN_REPORT)
    _insert(
        raw,
        "automatic_decisions",
        decision_id=_id("automatic_decision_", 83, 7),
        review_case_id=OWN_CASE,
        destination="field7",
        idempotency_digest=format(7, "064x"),
        occurred_at=at,
        document=json.dumps({"policy_generation": 1}),
        policy_generation=1,
    )
    own = _id("cover_consideration_", 84, 3)
    _insert(
        raw,
        "cover_considerations",
        consideration_id=own,
        review_case_id=OWN_CASE,
        report_id=OWN_REPORT,
        occurred_at=at,
        document=json.dumps({"reviewer_status": "completed"}),
    )
    _insert(
        raw,
        "automatic_cover_selections",
        selection_id=_id("automatic_cover_selection_", 90, 7),
        decision_id=_id("automatic_decision_", 83, 8),
        consideration_id=own,
        occurred_at=at + 7,
        document=json.dumps({"decision_document": "{}"}),
    )
    # A cover the owner chose, closed later, and the same choice carried: the
    # choice's own row stands for both `selected` events (#2649).
    for number, carried_from in ((1, None), (2, _id("human_decision_", 79, 51))):
        decision = _id("human_decision_", 79, 50 + number)
        _insert(
            raw,
            "human_decisions",
            ordinal=9000 + number,
            decision_id=decision,
            review_case_id=case,
            destination="cover",
            outcome="accept",
            occurred_at=at + 40 + number,
            idempotency_digest=format(200 + number, "064x"),
            document="{}",
            carried_from=carried_from,
        )
        _insert(
            raw,
            "owner_cover_selections",
            selection_id=_id("cover_selection_", 80, number),
            decision_id=decision,
            consideration_id=consideration,
            occurred_at=at + 40 + number,
            document="{}",
        )
        for index, kind in enumerate(("selected", "stale")):
            _insert(
                raw,
                "cover_consideration_events",
                event_id=_id("cover_consideration_event_", 90, 10 * number + index),
                consideration_id=consideration,
                review_case_id=case,
                kind=kind,
                decision_id=decision,
                occurred_at=at + 40 + number,
                document="{}",
            )
    # An attempt with three candidates, and one with none.
    for number in (1, 2):
        attempt = f"description_attempt_{number:032x}"
        _insert(
            raw,
            "description_advice_attempts",
            attempt_id=attempt,
            binding_document=json.dumps({"review_case_id": case}),
            engine="openai",
            model="oracle",
            state="succeeded",
            created_at=at,
            updated_at=at + 20 * number,
        )
        for index in range(3 if number == 1 else 0):
            _insert(
                raw,
                "description_advice_candidates",
                candidate_id=_id("description_candidate_", 86, 10 * number + index),
                attempt_id=attempt,
                document="{}",
            )
    # The owner's and Automatic's description, one id in both tables, and an
    # owner's the question check carried.
    candidate = _id("description_candidate_", 86, 10)
    owner, carried = _id("human_decision_", 79, 1), _id("human_decision_", 79, 2)
    for number, (table, decision, when) in enumerate(
        (
            ("owner_authored_descriptions", owner, at + 60),
            ("owner_authored_descriptions", carried, at + 61),
            (
                "automatic_description_decisions",
                _id("automatic_decision_", 83, 7),
                at + 62,
            ),
            ("automatic_description_decisions", owner, at + 30),
        ),
        1,
    ):
        owners = table == "owner_authored_descriptions"
        _insert(
            raw,
            table,
            decision_id=decision,
            review_case_id=case,
            candidate_id=candidate,
            idempotency_digest=format(100 + number, "064x"),
            document=json.dumps(
                {"occurred_at": when, "origin": "human" if owners else "automatic"}
            ),
            **({"ordinal": number, "episode": 0} if owners else {}),
        )
    _insert(
        raw,
        "owner_authored_description_questions",
        decision_id=carried,
        carried_from=owner,
    )
    # An ISBN outcome with three ISBN fields, and its BLOB twin later.
    fields = [{"destination": "isbn", "reason_code": "source_value_absent"}] * 3
    fields.append({"destination": "title", "reason_code": "source_value_absent"})
    outcome = _id("shadow_outcome_set_", 83, 1)
    for identity, when in ((outcome, at + 70), (outcome.encode(), at + 80)):
        _insert(
            raw,
            "shadow_decision_outcomes",
            outcome_set_id=identity,
            review_case_id=case,
            report_id=report,
            evaluated_at=when,
            document=json.dumps({"outcomes": fields}),
        )
    for number, action in enumerate(("link", "withdraw"), 1):
        _insert(
            raw,
            "owner_links",
            link_row_id=_id("owner_link_", 75, number),
            connection_name="primary",
            library_name="books",
            item_id="planted-item",
            sequence=number,
            action=action,
            source="search",
            medium="ebook",
            scope="work" if action == "link" else None,
            provider="hardcover" if action == "link" else None,
            display_title="Planted" if action == "link" else None,
            occurred_at=at + 90 + number,
            request_id=f"planted-link-request-{number}",
            import_id=None,
        )
    imported = "identifier_import_" + "1" * 64
    _insert(
        raw,
        "identifier_imports",
        import_id=imported,
        row_count=1,
        will_link=1,
        request_id="planted-import-request",
    )
    _insert(
        raw,
        "identifier_import_events",
        event_id="identifier_import_event_" + "2" * 64,
        import_id=imported,
        kind="imported",
        occurred_at=at + 95,
        affected=1,
        request_id="planted-import-event-request",
    )
    applied = "3" * 64
    _insert(
        raw,
        "genre_answer_applications",
        application_id=applied,
        library_name="books",
        revision=1,
        name="Planted",
        name_key="planted",
        genres=json.dumps(["Fantasy"]),
        listed=2,
        created_at=at + 96,
    )
    for number, outcome in enumerate(("chosen", "pinned")):
        _insert(
            raw,
            "genre_answer_application_works",
            application_id=applied,
            connection_name="primary",
            item_id=f"planted-genre-{number}",
            position=number,
            review_case_id=case,
            outcome=outcome,
            decision_id=_id("human_decision_", 79, 90) if outcome == "chosen" else None,
            recorded_at=at + 97,
        )
    _insert(
        raw,
        "field_effect_no_changes",
        decision_id="planted-no-change",
        review_case_id=case,
        report_id=report,
        origin="human",
        occurred_at=at + 99,
        event_id="planted-no-change-event",
    )


def _damage(subject: _Ledger, statement: str) -> None:
    def change(raw: sqlite3.Connection) -> None:
        raw.execute("PRAGMA ignore_check_constraints=ON")
        assert raw.execute(statement).rowcount

    _bypassing_triggers(subject.path, change)


@pytest.fixture
def planted(ledger: _Ledger) -> Iterator[_Ledger]:  # noqa: F811
    _bypassing_triggers(ledger.path, _plant)
    yield ledger


def _union_keys(
    connection: sqlite3.Connection, predicate: str, parameters: tuple[object, ...]
) -> list[tuple[Any, ...]]:
    """The keys of the whole union, ranked whole, as the wide reads rank it."""
    return connection.execute(
        activity._activity_projection("", activity._activity_events())
        + "SELECT source_kind,"
        + activity._ACTIVITY_GROUP_IDENTITY
        + ",occurred_at,event_id FROM activity_events WHERE "
        + predicate
        + activity._ACTIVITY_ORDER,
        parameters,
    ).fetchall()


def _keys(
    connection: sqlite3.Connection, predicate: str, parameters: tuple[object, ...]
) -> list[tuple[Any, ...]]:
    return connection.execute(
        activity._activity_keys(predicate)
        + "SELECT source_kind,change_id,occurred_at,event_id FROM activity_keys"
        + activity._ACTIVITY_KEY_ORDER,
        parameters,
    ).fetchall()


def _outcome(read: Callable[[], object]) -> object:
    try:
        return read()
    except sqlite3.Error as error:
        return type(error), str(error)


def _page(
    subject: _Ledger,
    predicate: str,
    parameters: tuple[object, ...],
    page: int,
    size: int,
) -> object:
    """The page's keys, total, page and oldest time, as the ledger selects them."""
    repository = subject.canonical._field_effect_activity
    with patch.object(
        repository, "_activity_rows", side_effect=lambda keys, guarded: list(keys)
    ):
        try:
            keys, total, _, selected, oldest = repository._activity_ledger_page(
                predicate, list(parameters), page, size
            )
        except FieldEffectError as error:
            return "refused", str(error)
        except sqlite3.Error as error:
            return type(error), str(error)
    return keys, total, selected, oldest


def _expected_page(union: list[tuple[Any, ...]], page: int, size: int) -> object:
    total = len(union)
    if total and type(union[-1][2]) is not int:
        return "refused", "persistence"
    pages = max(1, (total + size - 1) // size)
    selected = min(page, pages)
    keys = [(kind, change) for kind, change, _, _ in union][
        (selected - 1) * size : selected * size
    ]
    return keys, total, selected, union[-1][2] if total else None


def test_the_keys_are_the_whole_union_ranked(planted: _Ledger) -> None:
    """Every kind, each shared partition, every range, type and page."""
    connection = planted.canonical._field_effect_activity._connection
    union = _union_keys(connection, "occurred_at>=?", (0,))
    assert {key[0] for key in union} == KINDS
    covers = {change for kind, change, _, _ in union if kind == "cover_safeguard"}
    assert _id("cover_consideration_event_", 90, 4) not in covers
    assert _id("cover_consideration_event_", 90, 5) in covers
    assert {
        change
        for change in covers
        if change.startswith("cover_selection_")
        or change[-2:] in {"0a", "0b", "14", "15"}
    } == {
        _id("cover_selection_", 80, 1),
        _id("cover_consideration_event_", 90, 11),
        _id("cover_consideration_event_", 90, 21),
    }
    # One row each for the decision id in both ledgers, the description id
    # in both tables, the attempt with three candidates and the ISBN set.
    assert len(union) == len(set((kind, change) for kind, change, _, _ in union))
    for predicate, parameters in PREDICATES:
        expected = _union_keys(connection, predicate, parameters)
        assert _keys(connection, predicate, parameters) == expected
        for page in (1, 2, 4, 999):
            for size in (1, 7, 25):
                assert _page(planted, predicate, parameters, page, size) == (
                    _expected_page(expected, page, size)
                )


@pytest.mark.parametrize("document", ("'{damaged'", "x'00ff'"))
def test_a_report_only_automatic_choices_name_is_not_read(
    planted: _Ledger, document: str
) -> None:
    """The union joins an automatic choice's report but reads none of it, so
    damage there refuses no page, in either statement."""
    connection = planted.canonical._field_effect_activity._connection
    union = _union_keys(connection, "occurred_at>=?", (0,))
    assert {change for kind, change, _, _ in union if kind == "automatic_decision"} >= {
        _id("automatic_decision_", 83, 7),
        _id("automatic_decision_", 83, 8),
    }
    _damage(
        planted,
        f"UPDATE metadata_reports SET document={document} "
        f"WHERE report_id='{OWN_REPORT}'",
    )
    for predicate, parameters in PREDICATES:
        expected = _union_keys(connection, predicate, parameters)
        assert _keys(connection, predicate, parameters) == expected
        for page in (1, 3):
            assert _page(planted, predicate, parameters, page, 5) == (
                _expected_page(expected, page, 5)
            )


@pytest.mark.parametrize(
    "damage",
    (
        "UPDATE cover_considerations SET document='{damaged'",
        "UPDATE automatic_cover_selections SET document='{damaged' "
        "WHERE selection_id LIKE '%9'",
        "UPDATE metadata_reports SET document='{damaged'",
        "UPDATE owner_authored_descriptions SET document='{damaged' WHERE ordinal=1",
        "UPDATE description_advice_attempts SET binding_document='{damaged' "
        "WHERE updated_at=(SELECT max(updated_at) FROM description_advice_attempts)",
        "UPDATE description_advice_attempts SET model=x'00ff'",
        "UPDATE owner_links SET display_title=x'00ff' WHERE action='link'",
        "UPDATE shadow_decision_outcomes SET document=json_insert(document,"
        "'$.outcomes[#]','plain')",
    ),
)
def test_a_row_the_union_cannot_read_refuses_every_page(
    planted: _Ledger, damage: str
) -> None:
    """Wherever the damaged row falls, and whatever the page or type shows."""
    _damage(planted, damage)
    connection = planted.canonical._field_effect_activity._connection
    for predicate, parameters in PREDICATES:
        refused = _outcome(partial(_union_keys, connection, predicate, parameters))
        assert isinstance(refused, tuple) and refused[0] is sqlite3.OperationalError
        assert _outcome(partial(_keys, connection, predicate, parameters)) == refused
        for page in (1, 3):
            assert _page(planted, predicate, parameters, page, 5) == refused
    with pytest.raises(FieldEffectError, match="persistence"):
        planted.canonical.field_effect_activity_page(
            search=None, event_type="policy", occurred_after=0, page=1, page_size=25
        )


def _jsonb_damaged_past(
    connection: sqlite3.Connection, document: str, last: str
) -> bytes:
    """``document`` as JSONB with the element holding ``last`` made unreadable.

    SQLite reads a BLOB as JSONB and walks only the path it is asked for, so
    every path but the one reaching ``last`` still reads.
    """
    encoded = bytearray(
        connection.execute("SELECT jsonb(?)", (document,)).fetchone()[0]
    )
    at = bytes(encoded).rindex(last.encode()) - 1
    encoded[at] = 0xFF
    return bytes(encoded)


@pytest.mark.skipif(
    sqlite3.sqlite_version_info < (3, 45), reason="SQLite reads JSONB from 3.45"
)
@pytest.mark.parametrize(
    ("table", "document", "last"),
    (
        (
            "metadata_reports",
            json.dumps(
                {
                    "target": {
                        "connection": "primary",
                        "library": "books",
                        "item": "planted-item",
                        "fields": [{"value": "Planted title"}],
                    }
                }
            ),
            "Planted title",
        ),
        (
            "owner_authored_descriptions",
            json.dumps({"occurred_at": SEED_NOW + 60, "origin": "planted-origin"}),
            "planted-origin",
        ),
    ),
)
def test_a_binary_document_unreadable_at_one_path_refuses_every_page(
    planted: _Ledger, table: str, document: str, last: str
) -> None:
    """Each path the union reads is read, not one standing for all."""
    connection = planted.canonical._field_effect_activity._connection
    damaged = _jsonb_damaged_past(connection, document, last)
    # The path before the damaged element still reads.
    readable = "$.target.connection" if table == "metadata_reports" else "$.occurred_at"
    assert connection.execute(
        "SELECT json_extract(?,?) IS NOT NULL", (damaged, readable)
    ).fetchone() == (1,)

    def change(raw: sqlite3.Connection) -> None:
        raw.execute("PRAGMA ignore_check_constraints=ON")
        assert raw.execute(f"UPDATE {table} SET document=?", (damaged,)).rowcount

    _bypassing_triggers(planted.path, change)
    for predicate, parameters in PREDICATES:
        refused = _outcome(partial(_union_keys, connection, predicate, parameters))
        assert isinstance(refused, tuple) and refused[0] is sqlite3.OperationalError
        assert _outcome(partial(_keys, connection, predicate, parameters)) == refused
        assert _page(planted, predicate, parameters, 2, 5) == refused


@pytest.mark.parametrize(
    ("damage", "refused"),
    (
        # The oldest row's time is not an integer: every page refuses.
        (
            "UPDATE metadata_policy_transitions SET updated_at=updated_at+0.5 "
            "WHERE updated_at=(SELECT min(updated_at) FROM metadata_policy_transitions)",
            True,
        ),
        # Any other row's may be anything.
        ("UPDATE human_decision_events SET occurred_at=occurred_at+0.5", False),
        # A text time sorts above every number, so its row is the newest and
        # the oldest time stays readable: no page refuses for it here.
        (
            "UPDATE owner_authored_descriptions SET document="
            "json_set(document,'$.occurred_at','late') WHERE ordinal=1",
            False,
        ),
        # Older events of a write plan are never its key.
        (
            "UPDATE field_effect_events SET occurred_at='soon',document='{damaged' "
            "WHERE sequence=1",
            False,
        ),
        # A plan's latest event is its highest sequence in SQLite's order,
        # whatever the sequence's type: text and BLOB above every number.
        ("UPDATE field_effect_events SET sequence='late' WHERE sequence=1", False),
        ("UPDATE field_effect_events SET sequence=x'01' WHERE sequence=2", False),
        (
            "UPDATE field_effect_events SET sequence=sequence+0.5 WHERE sequence=1",
            False,
        ),
    ),
)
def test_only_the_oldest_included_time_must_be_an_integer(
    planted: _Ledger, damage: str, refused: bool
) -> None:
    _damage(planted, damage)
    connection = planted.canonical._field_effect_activity._connection
    union = _union_keys(connection, "occurred_at>=?", (0,))
    assert _keys(connection, "occurred_at>=?", (0,)) == union
    page = _page(planted, "occurred_at>=?", (0,), 1, 25)
    assert page == _expected_page(union, 1, 25)
    assert (page == ("refused", "persistence")) is refused
