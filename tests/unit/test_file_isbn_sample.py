"""The private file-stated ISBN sample list (#2253).

Stores are product-built: each report is published, evaluated and admitted
through the repository, as the review pipeline does.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
import stat
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
import scripts.file_isbn_sample as isbn_sample
import scripts.hardcover_series_sample as series_sample

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.domain.metadata_report import MetadataReport, TargetFacts
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support.proposal_evidence import (
    FILE_STATED_ISBN,
    file_stated_isbn_report,
)

_TITLE = "Real Tigers"
_AUTHOR = "Mick Herron"


def _item(report: MetadataReport, item: str) -> MetadataReport:
    """The same report for another item, with a record from Hardcover."""
    return MetadataReport.create(
        target=TargetFacts(
            report.target.connection,
            report.target.library,
            item,
            report.target.fields,
        ),
        file=report.file,
        local_claims=report.local_claims,
        local_reasons=report.local_reasons,
        providers=tuple(
            replace(provider, authority="hardcover") for provider in report.providers
        ),
    )


def _publish(repository: SQLiteMetadataReportRepository, report: MetadataReport) -> str:
    repository.publish(report, lambda: True)
    proposal = evaluate_report(report)
    repository.publish_proposal(proposal)
    return cast(
        "str", json.loads(repository.admit_review_case(proposal))["review_case_id"]
    )


def _store(database: Path, sources: int, pages: int, refused: int = 1) -> None:
    repository = open_repository(database)
    try:
        for index in range(sources):
            _publish(repository, _item(file_stated_isbn_report("source"), f"s{index}"))
        for index in range(pages):
            _publish(repository, _item(file_stated_isbn_report("page"), f"p{index}"))
        for index in range(refused):
            _publish(repository, _item(file_stated_isbn_report("single"), f"r{index}"))
    finally:
        repository.close()


def _run(database: Path, output: Path, *extra: str) -> list[str]:
    stdout = io.StringIO()
    assert (
        isbn_sample.main(
            ["--database", str(database), "--output", str(output), *extra], stdout
        )
        == 0
    )
    return stdout.getvalue().splitlines()


def _rows(output: Path) -> list[dict[str, str]]:
    with output.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle, delimiter="\t"))


def test_it_lists_a_seeded_even_sample_of_both_cases(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    _store(database, sources=5, pages=4)
    output = tmp_path / "labels" / "file-isbns.tsv"
    output.parent.mkdir()

    lines = _run(database, output, "--size", "5")

    assert lines == [
        "File and source: 5 in this library, 3 in the sample.",
        "Package and copyright page: 4 in this library, 2 in the sample.",
        f"Seed {isbn_sample.DEFAULT_SEED}.",
        "Wrote the sample file.",
    ]
    rows = _rows(output)
    assert [row["case"] for row in rows] == ["source"] * 3 + ["page"] * 2
    for row in rows:
        assert (row["title"], row["authors"], row["isbn"]) == (
            _TITLE,
            _AUTHOR,
            FILE_STATED_ISBN,
        )
        assert row["link"].startswith(
            "http://localhost:8080/library?lens=all&preview=review_case_"
        )
        assert row["link"].endswith("&field=isbn")
        assert row["answer"] == ""
    assert {row["witness"] for row in rows} == {
        "Hardcover",
        "package and copyright page",
    }
    assert stat.S_IMODE(output.stat().st_mode) == 0o600


def test_the_same_seed_draws_the_same_sample(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    _store(database, sources=6, pages=6)

    def draw(name: str, *extra: str) -> list[str]:
        output = tmp_path / name
        _run(database, output, "--size", "4", *extra)
        return [row["link"] for row in _rows(output)]

    assert draw("first.tsv") == draw("second.tsv")
    draws = {tuple(draw(f"seed-{seed}.tsv", "--seed", str(seed))) for seed in range(8)}
    assert len(draws) > 1


def test_a_case_with_fewer_works_gives_all_it_has(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    _store(database, sources=1, pages=3, refused=0)
    output = tmp_path / "file-isbns.tsv"

    lines = _run(database, output)

    assert lines[:2] == [
        "File and source: 1 in this library, 1 in the sample.",
        "Package and copyright page: 3 in this library, 3 in the sample.",
    ]
    assert len(_rows(output)) == 4


def test_it_is_read_only_and_prints_counts_only(tmp_path: Path) -> None:
    database = tmp_path / "application.sqlite3"
    _store(database, sources=2, pages=2)
    before = hashlib.sha256(database.read_bytes()).hexdigest()
    output = tmp_path / "file-isbns.tsv"

    lines = _run(database, output)

    assert hashlib.sha256(database.read_bytes()).hexdigest() == before
    printed = "\n".join(lines)
    for secret in (
        _TITLE,
        _AUTHOR,
        FILE_STATED_ISBN,
        "review_case_",
        "s0",
        "p0",
        str(tmp_path),
        "Hardcover",
    ):
        assert secret not in printed


def test_the_connection_writes_nothing(tmp_path: Path, monkeypatch) -> None:
    database = tmp_path / "application.sqlite3"
    _store(database, sources=1, pages=1)
    changes: list[int] = []
    original = series_sample._open_read_only

    class Tracked:
        """The read-only connection, noting its change count when closed."""

        def __init__(self, connection: sqlite3.Connection) -> None:
            self._connection = connection

        def execute(self, *args: object) -> sqlite3.Cursor:
            return self._connection.execute(*args)  # type: ignore[arg-type]  # reason: forwards the script's own calls unchanged

        def close(self) -> None:
            changes.append(self._connection.total_changes)
            with pytest.raises(sqlite3.OperationalError):
                self._connection.execute("CREATE TABLE written (value)")
            self._connection.close()

    monkeypatch.setattr(
        isbn_sample.series_sample,
        "_open_read_only",
        lambda path: Tracked(original(path)),
    )
    _run(database, tmp_path / "file-isbns.tsv")

    assert changes == [0]


def test_an_output_inside_the_checkout_or_already_present_is_refused(
    tmp_path: Path,
) -> None:
    database = tmp_path / "application.sqlite3"
    _store(database, sources=1, pages=0)
    inside = isbn_sample.ROOT / "file-isbns-2253-test.tsv"
    with pytest.raises(SystemExit) as checkout:
        isbn_sample.main(
            ["--database", str(database), "--output", str(inside)], io.StringIO()
        )
    assert checkout.value.code == isbn_sample._INSIDE_CHECKOUT
    assert not inside.exists()
    present = tmp_path / "present.tsv"
    present.write_text("kept", encoding="utf-8")
    with pytest.raises(SystemExit) as existing:
        isbn_sample.main(
            ["--database", str(database), "--output", str(present)], io.StringIO()
        )
    assert existing.value.code == isbn_sample._EXISTS
    assert present.read_text(encoding="utf-8") == "kept"


def test_a_missing_or_unreadable_database_is_refused(tmp_path: Path) -> None:
    output = tmp_path / "file-isbns.tsv"
    with pytest.raises(SystemExit) as missing:
        isbn_sample.main(
            ["--database", str(tmp_path / "absent.sqlite3"), "--output", str(output)],
            io.StringIO(),
        )
    assert missing.value.code == series_sample._MISSING
    foreign = tmp_path / "foreign.sqlite3"
    sqlite3.connect(foreign).close()
    with pytest.raises(SystemExit) as unreadable:
        isbn_sample.main(
            ["--database", str(foreign), "--output", str(output)], io.StringIO()
        )
    assert unreadable.value.code == series_sample._UNREADABLE
    assert not output.exists()
