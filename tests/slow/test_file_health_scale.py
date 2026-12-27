"""The File health read stays inside its budget on a large library, and its
facts stay a small part of opening one (#1343).

A synthetic library of 10,000 audiobooks whose reports each state a chapter
finding, beside 1,000 items the catalogue leaves unprepared and 1,000 works
whose preparation stopped on their files. The read counts every kind of all of
them and derives one page's observations; its budget is a p95 under one second.
Opening the store derives every report's kinds again to compare them, so the
open is measured with and without that comparison on the same store.
"""

from __future__ import annotations

import statistics
import tempfile
import time
from pathlib import Path

import pytest

from mechanical_librarian.adapters.persistence import schema
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.file_health import read_file_health
from mechanical_librarian.domain.audio_inspection import AudioChapter
from mechanical_librarian.domain.metadata_report import (
    MetadataReport,
    ProviderChapterStructure,
    TargetFacts,
)
from tests.support.audiobook_reports import audio_target_fields, chapter_runtime_report
from tests.support.file_health_library import (
    FileHealthLibrary,
    audio_files,
    catalogued,
    ebook_file,
)

REPORTS = 10_000
EXCLUDED = 1_000
STOPPED = 1_000
WORKS = REPORTS + EXCLUDED + STOPPED
SAMPLES = 20
BUDGET_SECONDS = 1.0
# The comparison derives each report's kinds once, at under a millisecond a
# report. Deriving them twice, or from the whole report, does not fit.
ADDED_OPEN_BUDGET_SECONDS = 15.0
CHAPTERS = 37


def _reports() -> list[MetadataReport]:
    """One recording's report under many item ids, its chapters cut otherwise
    than the edition it is compared with."""
    recorded = chapter_runtime_report(
        chapters=tuple(
            AudioChapter(index + 1, index * 60_000, (index + 1) * 60_000, None)
            for index in range(CHAPTERS)
        ),
        structure=ProviderChapterStructure(
            CHAPTERS, 60 * CHAPTERS, (30, 90, *(60,) * (CHAPTERS - 2))
        ),
        local_duration=f"{60 * CHAPTERS}.000",
    )
    return [
        MetadataReport.create(
            target=TargetFacts(
                "primary", "audiobooks", f"report-{index:05}", audio_target_fields()
            ),
            file=recorded.file,
            local_claims=recorded.local_claims,
            local_reasons=recorded.local_reasons,
            providers=recorded.providers,
            audio=recorded.audio,
        )
        for index in range(REPORTS)
    ]


def _open_seconds(path: Path) -> float:
    started = time.perf_counter()
    open_repository(path, cross_thread=True).close()
    return time.perf_counter() - started


def test_file_health_of_a_large_library_is_inside_its_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        library = FileHealthLibrary(root)
        try:
            reports = _reports()
            document_bytes = len(reports[0].to_json().encode())
            library.publish(*reports)
            library.scan(
                *(
                    catalogued(
                        "ebooks", f"pdf-{index:04}", f"Pdf {index}", ebook_file("pdf")
                    )
                    for index in range(EXCLUDED)
                ),
                *(
                    catalogued(
                        "stopped", f"work-{index:04}", f"Work {index}", audio_files(1)
                    )
                    for index in range(STOPPED)
                ),
            )
            for index in range(STOPPED):
                library.fail("stopped", f"work-{index:04}", "parser_refused")
            samples = []
            pages = WORKS // 50
            for sample in range(SAMPLES):
                page = 1 + sample * (pages - 1) // (SAMPLES - 1)
                started = time.perf_counter()
                body = read_file_health(library.repository, None, None, page)
                samples.append(time.perf_counter() - started)
                assert len(body["items"]) == 50  # type: ignore[arg-type]
            assert body["counts"] == [
                {"kind": "chapter_structure_mismatch", "works": REPORTS},
                {"kind": "parser_refused", "works": STOPPED},
                {"kind": "format_not_prepared", "works": EXCLUDED},
            ]
        finally:
            library.close()
        store = root / "application.sqlite3"
        _open_seconds(store)
        compared = min(_open_seconds(store) for _ in range(3))
        pairs = schema._report_browse_fact_pairs
        monkeypatch.setattr(
            schema, "_report_browse_fact_pairs", lambda key: pairs(key)[:-1]
        )
        without = min(_open_seconds(store) for _ in range(3))
    p95 = statistics.quantiles(samples, n=20)[-1]
    print(
        f"file health read: p50 {statistics.median(samples):.3f}s p95 {p95:.3f}s "
        f"max {max(samples):.3f}s over {SAMPLES} samples; open {compared:.2f}s, "
        f"{without:.2f}s without the media-health comparison, "
        f"{REPORTS} reports of {document_bytes} bytes"
    )
    assert p95 < BUDGET_SECONDS
    assert compared - without < ADDED_OPEN_BUDGET_SECONDS
