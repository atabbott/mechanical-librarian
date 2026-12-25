"""The lookups that notice a value changed in Audiobookshelf read by index
(ADR-0085 Amendment 7). Each runs once for every field of every book a
projection reaches, inside its transaction, so a scan of a ledger table that
grows with every write or keep would cost each book more as the library ages
(#2394 review: 25,000 no-change rows took about 2.6 million SQLite steps per
book before the index, about 625 after). Synthetic fixtures only."""

from __future__ import annotations

from pathlib import Path

from mechanical_librarian.adapters.persistence.library_edits import (
    LATEST_KEEP_SQL,
    LATEST_WRITE_SQL,
    RESUMED_SINCE_BASIS_SQL,
    UNVERIFIED_WRITES_SQL,
)
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository

_KEY = ("primary", "ebooks", "item-1", "title")


def _plan(tmp_path: Path, sql: str, parameters: tuple[object, ...]) -> list[str]:
    repository = open_repository(tmp_path / "plans.sqlite")
    try:
        return [
            str(row[3])
            for row in repository._connection.execute(
                "EXPLAIN QUERY PLAN " + sql, parameters
            )
        ]
    finally:
        repository.close()


def test_the_latest_keep_reads_one_row_by_index_without_a_sort(
    tmp_path: Path,
) -> None:
    assert _plan(tmp_path, LATEST_KEEP_SQL, _KEY) == [
        "SEARCH field_effect_no_changes USING INDEX field_effect_no_changes_key "
        "(connection_name=? AND library_name=? AND work_id=? AND destination=?)"
    ]


def test_the_latest_write_and_the_superseding_check_scan_no_table(
    tmp_path: Path,
) -> None:
    # The latest write sorts only the work's own verified writes, which its
    # index search bounds to one book.
    for sql, parameters in (
        (LATEST_WRITE_SQL, (*_KEY, "title")),
        (RESUMED_SINCE_BASIS_SQL, (*_KEY, 1)),
        (UNVERIFIED_WRITES_SQL, (*_KEY, "title")),
    ):
        plan = _plan(tmp_path, sql, parameters)
        assert not [step for step in plan if step.startswith("SCAN")], plan
