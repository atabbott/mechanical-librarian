"""Canonical Activity reads stay within a small temp space and recover (#2249).

Once the fact store is not serving, Activity reads the canonical queries.
Those once ranked, counted and searched the full-width projection of the
whole history, so a large library filled the container's temp space; SQLite
then ended the read transaction and the reader closed its connection for
good. These tests read a history whose documents far exceed the temp space
each statement may use, in a child process whose file-size limit caps every
temp file, and fail a read the way a full temp file does.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence.activity_facts import ActivityFactStore
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.domain.field_effect import FieldEffectError
from tests.support import activity_seed

_ROOT = Path(__file__).resolve().parents[2]
_PLANS = 80
_DESCRIPTION_BYTES = 30_000
# Every temp file a read writes is capped at this size. Today's history holds
# about 6 MB of write documents; ranking them whole needed about 14 MiB.
_TEMP_FILE_CAP = 2 * 1024 * 1024
_QUERIES: tuple[tuple[str | None, int], ...] = (
    (None, 1),
    (None, 3),
    (None, 999),
    ("plan 42 lorem", 1),
    ("no such words anywhere", 1),
)
_CHILD = """
import json, resource, signal, sys
from pathlib import Path
sys.path[:0] = [sys.argv[3]]
from tests.unit.test_activity_canonical_temp_space import _read_all, _reader
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
path = Path(sys.argv[1])
root, reader = _reader(path)
try:
    _, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    resource.setrlimit(resource.RLIMIT_FSIZE, (int(sys.argv[2]), hard))
    print(json.dumps(_read_all(reader)))
finally:
    reader.close()
    root.close()
"""


def _grow(root: Path) -> Path:
    """Write many real description changes, each event carrying the text."""
    root.mkdir(mode=0o700)
    repository, service, doubles, _ = activity_seed._environment(root)
    try:
        for index in range(_PLANS):
            text = f"Plan {index} " + "lorem ipsum dolor sit amet " * 1200
            operation = activity_seed._write(
                service,
                doubles,
                destination="description",
                pre="A short note.",
                desired=text[:_DESCRIPTION_BYTES],
                suffix=hashlib.sha256(f"wide-{index}".encode()).hexdigest(),
            )
            if index % 2 == 0:
                service.apply(operation.plan.plan_id)
    finally:
        repository.close()
    return root / "activity.sqlite"


def _reader(
    path: Path,
) -> tuple[SQLiteMetadataReportRepository, SQLiteMetadataReportRepository]:
    """A configured Activity reader whose fact store cannot hold the history."""
    root = open_repository(path, create=False)
    reader = open_repository(path, create=False, authority=root.authority)
    reader.configure_activity_page_reader(ActivityFactStore(max_bytes=1))
    return root, reader


def _read(
    reader: SQLiteMetadataReportRepository, search: str | None, page: int
) -> dict[str, object]:
    """Read one page the way the application does, inside a read snapshot."""
    return reader.field_effect_activity_snapshot(
        lambda: reader.field_effect_activity_page(
            search=search,
            event_type="all",
            occurred_after=0,
            page=page,
            page_size=25,
        )
    )


def _read_all(reader: SQLiteMetadataReportRepository) -> list[str]:
    return [
        json.dumps(_read(reader, search, page), sort_keys=True)
        for search, page in _QUERIES
    ]


@pytest.fixture(scope="module")
def history(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    yield _grow(tmp_path_factory.mktemp("wide", numbered=True) / "ledger")


def test_the_history_needs_more_temp_space_than_each_file_may_use(
    history: Path,
) -> None:
    """The documents a whole-history sort would carry exceed the cap."""
    connection = sqlite3.connect(f"file:{history}?mode=ro", uri=True)
    try:
        (documents,) = connection.execute(
            "SELECT sum(length(document)) FROM field_effect_events"
        ).fetchone()
    finally:
        connection.close()
    assert documents > 2 * _TEMP_FILE_CAP


def test_canonical_reads_answer_within_the_temp_cap(history: Path) -> None:
    """Pages, a deeper and an out-of-range page, and searches all answer.

    No statement sorts or windows full-width rows of the whole history: the
    capped child returns exactly what an uncapped reader returns.
    """
    root, reader = _reader(history)
    try:
        expected = _read_all(reader)
        assert reader._field_effect_activity._activity_facts is None
    finally:
        reader.close()
        root.close()
    pages = [json.loads(value) for value in expected]
    assert [(page["total"], page["page"], page["page_count"]) for page in pages] == [
        # One row per write and the library policy's own row.
        (_PLANS + 1, 1, 4),
        (_PLANS + 1, 3, 4),
        (_PLANS + 1, 4, 4),
        (1, 1, 1),
        (0, 1, 1),
    ]
    child = subprocess.run(
        [sys.executable, "-c", _CHILD, str(history), str(_TEMP_FILE_CAP), str(_ROOT)],
        capture_output=True,
        text=True,
        check=False,
        cwd=_ROOT,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        timeout=300,
    )
    assert child.returncode == 0, child.stderr[-4000:]
    assert json.loads(child.stdout) == expected


def test_the_next_read_answers_after_one_fails_on_temp_space(
    history: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite ends the whole read on a full temp file; the reader stays usable."""
    root, reader = _reader(history)
    try:
        expected = [_read(reader, None, page) for page in (1, 2)]
        activity = reader._field_effect_activity
        ledger_page = activity._activity_ledger_page

        def full(*args: object) -> object:
            # What SQLite does when a statement's temp file is full.
            activity._connection.execute("ROLLBACK")
            raise sqlite3.OperationalError("database or disk is full")

        monkeypatch.setattr(activity, "_activity_ledger_page", full)
        # Page 3 is not yet in the reader's page cache, so it reads the store.
        with pytest.raises(FieldEffectError, match="persistence"):
            _read(reader, None, 3)
        monkeypatch.setattr(activity, "_activity_ledger_page", ledger_page)
        assert not activity._connection.in_transaction
        activity._activity_page_cache.clear()
        assert [_read(reader, None, page) for page in (1, 2)] == expected
        assert _read(reader, "plan 42 lorem", 1)["total"] == 1
    finally:
        reader.close()
        root.close()


def test_a_snapshot_that_sqlite_ended_inside_a_read_is_refused(
    history: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fact-store refresh that fills temp space ends the snapshot with it.

    The refresh's failure is absorbed and the page is read canonically, but
    outside the snapshot its notes were meant to share, so the whole read is
    refused; the next read answers from the canonical queries.
    """
    root = open_repository(history, create=False)
    reader = open_repository(history, create=False, authority=root.authority)
    reader.configure_activity_page_reader(ActivityFactStore())
    try:
        activity = reader._field_effect_activity
        search_page = activity._activity_search_page

        def full(*args: Any, **kwargs: Any) -> Any:
            if kwargs.get("collect") is not None:
                activity._connection.execute("ROLLBACK")
                raise sqlite3.OperationalError("database or disk is full")
            return search_page(*args, **kwargs)

        monkeypatch.setattr(activity, "_activity_search_page", full)
        with pytest.raises(FieldEffectError, match="persistence"):
            _read(reader, None, 1)
        assert not activity._connection.in_transaction
        assert _read(reader, None, 1)["total"] == _PLANS + 1
    finally:
        reader.close()
        root.close()
