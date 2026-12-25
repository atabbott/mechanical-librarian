"""Activity's canonical reads inside a small temp space (#2249).

A reader whose fact file is not serving (not yet checked, or disabled after a
file error; ADR-0117) reads by the canonical queries, and the supported
container gives SQLite 64 MiB of temp space. A file-size limit stands
in for that bound here: a sort of the history's wide rows fails under it.
"""

from __future__ import annotations

import json
import resource
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import cast

import pytest

from mechanical_librarian.adapters.persistence import field_effect_activity as activity
from mechanical_librarian.adapters.persistence.activity_facts import ActivityFactStore
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.domain.description_advice import DescriptionAdviceCandidate
from mechanical_librarian.domain.field_effect import FieldEffectError
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from tests.support.activity_seed import DAY, SEED_NOW, _environment, _report
from tests.unit.test_activity_fact_witness import (  # noqa: F401
    QUERIES,
    _facts_path,
    _Ledger,
    _pages,
    ledger,
)

ATTEMPTS = 600
# Above SQLite's sorter floor, so the narrow keys stay in memory, and far below
# the wide rows: each carries about 8 KB of advised text.
TEMP_BYTES = 256 * 1024


@contextmanager
def _small_temp_space() -> Iterator[None]:
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (TEMP_BYTES, hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))


def _add_advice(root: SQLiteMetadataReportRepository) -> None:
    """Many adviser attempts, each with its long advised text."""
    connection = root._connection
    (case_id,) = connection.execute(
        "SELECT review_case_id FROM review_cases LIMIT 1"
    ).fetchone()
    for index in range(ATTEMPTS):
        attempt_id = f"description_attempt_{index:032x}"
        candidate = DescriptionAdviceCandidate.create(
            attempt_id=attempt_id,
            **dict.fromkeys(
                (
                    "request_identity",
                    "request_digest",
                    "instruction_digest",
                    "schema_digest",
                    "preferences_digest",
                    "profile_digest",
                ),
                "e" * 64,
            ),
            engine="openai",
            model="oracle-rare" if index == 7 else "oracle",
            access_revision=1,
            output={"description": "Lamplighter. " * 600, "disposition": "ready"},
            created_at=SEED_NOW,
        )
        connection.execute(
            "INSERT INTO description_advice_attempts "
            "VALUES(?,?,?,'openai',?,'succeeded',NULL,?,?)",
            (
                attempt_id,
                "e" * 64,
                json.dumps({"review_case_id": case_id}),
                candidate.model,
                SEED_NOW,
                SEED_NOW + index,
            ),
        )
        connection.execute(
            "INSERT INTO description_advice_candidates VALUES(?,?,?,?)",
            (candidate.candidate_id, attempt_id, "e" * 64, candidate.to_json()),
        )
    connection.commit()


@pytest.fixture
def overflowed(
    ledger: _Ledger,  # noqa: F811
) -> Iterator[tuple[SQLiteMetadataReportRepository, SQLiteMetadataReportRepository]]:
    """A configured reader its fact file does not serve, and one it serves."""
    _add_advice(ledger.root)
    readers = [
        open_repository(ledger.path, create=False, authority=ledger.root.authority)
        for _ in range(2)
    ]
    readers[0].configure_activity_page_reader(None)
    readers[1].configure_activity_page_reader(
        ActivityFactStore(_facts_path(ledger.path))
    )
    # Checked before the temp space shrinks: the limit binds every file this
    # process writes, the fact file too.
    readers[1].initialize_activity_facts()
    try:
        yield readers[0], readers[1]
    finally:
        for reader in readers:
            reader.close()


def _read(
    reader: SQLiteMetadataReportRepository,
    search: str | None = None,
    page: int = 1,
    page_size: int = 25,
    event_type: str = "all",
) -> dict[str, object]:
    """One page as the composed application reads it: inside one snapshot."""
    return reader.field_effect_activity_snapshot(
        lambda: reader.field_effect_activity_page(
            search=search,
            event_type=event_type,
            occurred_after=0,
            page=page,
            page_size=page_size,
        )
    )


def _sort_wide_rows(reader: SQLiteMetadataReportRepository) -> None:
    """Order the history at full width, as a page read did before #2249."""
    reader._field_effect_activity._connection.execute(
        activity._activity_projection("", activity._activity_events())
        + activity._ACTIVITY_SELECT
        + activity._ACTIVITY_ORDER
    ).fetchone()


def test_a_canonical_history_reads_the_same_in_a_small_temp_space(
    overflowed: tuple[SQLiteMetadataReportRepository, SQLiteMetadataReportRepository],
) -> None:
    """Pages, deep pages, pages past the end and searches keep rows and totals."""
    reader, fitting = overflowed
    queries = tuple(
        (search, "all", 90, page, 25)
        for search, page in (
            (None, 7),
            (None, 24),
            (None, 999),
            ("oracle-rare", 1),
            ("oracle", 12),
            ("oracle", 999),
            ("nothing says this", 1),
        )
    )
    expected = cast(list[dict[str, dict[str, int]]], _pages(fitting, queries))
    with _small_temp_space():
        assert _pages(reader, QUERIES + queries) == _pages(fitting) + expected
    serving = fitting._field_effect_activity
    assert serving._activity_facts is not None
    head = serving._activity_facts.status(serving._activity_fact_borrower)
    assert head is not None and head.serving
    assert reader._field_effect_activity._activity_facts is None
    first, deep, last, *searches = [page["ledger"]["total"] for page in expected]
    assert first == deep == last > ATTEMPTS
    assert searches == [1, ATTEMPTS, ATTEMPTS, 0]


def test_an_unreadable_time_refuses_only_the_page_that_shows_it(
    ledger: _Ledger,  # noqa: F811
) -> None:
    """Numbering the history never decodes another page's damaged time."""
    _add_advice(ledger.root)
    connection = ledger.root._connection
    connection.execute(
        "UPDATE description_advice_attempts SET updated_at=CAST(x'61ff' AS TEXT) "
        "WHERE model='oracle-rare'"
    )
    connection.commit()
    # SQLite orders text above every number, so the damaged row is the newest.
    with pytest.raises(FieldEffectError, match="persistence"):
        _read(ledger.canonical)
    assert _read(ledger.canonical, page=2)["page"] == 2


def test_a_failed_read_leaves_the_next_one_answered(
    overflowed: tuple[SQLiteMetadataReportRepository, SQLiteMetadataReportRepository],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full temp space ends SQLite's transaction, not the reader (#2249)."""
    reader, _ = overflowed
    repository = type(reader._field_effect_activity)
    with _small_temp_space():
        with monkeypatch.context() as patched:
            patched.setattr(
                repository,
                "_activity_ledger_page",
                lambda *_: _sort_wide_rows(reader),
            )
            for _ in range(2):
                with pytest.raises(FieldEffectError) as refused:
                    _read(reader)
                # SQLite's own fault each time: the first did not close the
                # connection under the second.
                assert isinstance(refused.value.__cause__, sqlite3.OperationalError)
        assert _read(reader)["total"] == _read(reader, page=2)["total"]


def test_a_fault_recovered_inside_a_snapshot_still_refuses_it(
    overflowed: tuple[SQLiteMetadataReportRepository, SQLiteMetadataReportRepository],
) -> None:
    """Reads after SQLite ended the snapshot are not served as part of it."""
    reader, _ = overflowed

    def recovered() -> dict[str, object]:
        with pytest.raises(sqlite3.OperationalError):
            _sort_wide_rows(reader)
        return reader.field_effect_activity_page(
            search=None, event_type="all", occurred_after=0, page=1, page_size=25
        )

    with _small_temp_space(), pytest.raises(FieldEffectError, match="persistence"):
        reader.field_effect_activity_snapshot(recovered)
    assert _read(reader)["page"] == 1


KEYS = 30_000


def _add_keys(root: SQLiteMetadataReportRepository) -> None:
    """Many narrow adviser attempts: their keys alone outgrow the temp space."""
    connection = root._connection
    (case_id,) = connection.execute(
        "SELECT review_case_id FROM review_cases LIMIT 1"
    ).fetchone()
    # Every third time is shared by two attempts, so ties reach every page.
    connection.execute(
        "WITH RECURSIVE n(i) AS (SELECT 0 UNION ALL SELECT i+1 FROM n WHERE i<?-1) "
        "INSERT INTO description_advice_attempts "
        "SELECT printf('description_attempt_%032x',i),?,?,'openai',"
        "CASE WHEN i%5000=7 THEN 'oracle-rare' ELSE 'oracle' END,"
        "'succeeded',NULL,?,?+i-(i%3=1) FROM n",
        (KEYS, "e" * 64, json.dumps({"review_case_id": case_id}), SEED_NOW, SEED_NOW),
    )
    connection.commit()


def test_pages_and_searches_need_no_temp_space_however_long_the_history(
    ledger: _Ledger,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ledger's own order, placed without a sort of every key (#2613)."""
    _add_keys(ledger.root)
    reads = (
        (None, 1, "all"),
        (None, 2, "all"),
        # Deeper than the keys a page holds: placed by its times first.
        (None, 300, "all"),
        (None, (KEYS + 24) // 25, "all"),
        (None, 999_999, "all"),
        (None, 1, "metadata"),
        ("oracle-rare", 1, "all"),
        ("oracle", 1, "all"),
        ("oracle", 200, "all"),
        ("oracle", 999_999, "all"),
    )
    with _small_temp_space():
        placed = [
            _read(ledger.canonical, search, page, 25, kind)
            for search, page, kind in reads
        ]
    repository = type(ledger.canonical._field_effect_activity)

    def unranked(*_: object, **__: object) -> None:
        raise activity._UnrankedKey

    monkeypatch.setattr(repository, "_ranked_ledger_page", unranked)
    monkeypatch.setattr(repository, "_ranked_search_page", unranked)
    assert placed == [
        _read(ledger.canonical, search, page, 25, kind) for search, page, kind in reads
    ]
    totals = [cast(int, read["total"]) for read in placed]
    assert totals[:5] == [totals[0]] * 5 and totals[0] > KEYS
    assert totals[6:] == [KEYS // 5000, KEYS, KEYS, KEYS]
    last = (totals[0] + 24) // 25
    assert [read["page"] for read in placed][2:5] == [300, (KEYS + 24) // 25, last]


def test_a_full_search_page_names_more_reports_than_one_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 100-row page of matches on 70 reports renders as the batches did."""
    repository, _, _, _ = _environment(tmp_path)
    for index in range(70):
        report = _report(f"Old title {index}", f"case-book-{index}", "1", "2")
        repository.publish(report, lambda: True)
        proposals = evaluate_report(report)
        repository.publish_proposal(proposals)
        case = ReviewCase.create_from_data(
            json.loads(
                repository.get_review_case(
                    json.loads(repository.admit_review_case(proposals))[
                        "review_case_id"
                    ]
                )
            )["case"]
        )
        proposal = next(
            value
            for value in case.proposals
            if value["result"]["outcome"] == "unresolved_choice"
        )
        repository.record_human_decision(
            HumanDecision.create(
                case,
                proposal_id=str(proposal["proposal_id"]),
                target_fingerprint=case.target_fingerprint,
                destination=str(proposal["destination"]),
                actor="owner",
                outcome="reject",
                selected_value=None,
                idempotency_key=f"owner-choice-{index:04d}",
                occurred_at=SEED_NOW - DAY + index * 90,
            )
        )
    reads = [(page, size) for size in (25, 50, 100) for page in (1, 2)]
    placed = [_read(repository, "case-book", page, size) for page, size in reads]

    def unranked(*_: object, **__: object) -> None:
        raise activity._UnrankedKey

    monkeypatch.setattr(
        type(repository._field_effect_activity), "_ranked_search_page", unranked
    )
    assert placed == [
        _read(repository, "case-book", page, size) for page, size in reads
    ]
    assert [len(cast(list[object], read["events"])) for read in placed] == [
        25,
        25,
        50,
        20,
        70,
        70,
    ]
