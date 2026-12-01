"""The Duplicates read stays inside its budget on a large library (#1342).

A synthetic 10,000-item catalogue, of which 2,000 share a title with another
copy. One item in ten is an AZW3 that is never prepared, compared on the
catalogue's facts alone. Report facts are extracted only for those 2,000, and
each of their reports carries the longest description a target holds, so
extraction parses more than a bare document. The budget is a p95 under one second.
"""

from __future__ import annotations

import statistics
import tempfile
import time
from pathlib import Path

from mechanical_librarian.application.duplicate_works import DuplicateWorks
from mechanical_librarian.domain.metadata_report import TargetDestination
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.duplicate_library import MOUNTS, Copy, DuplicateLibrary

ITEMS = 10_000
CANDIDATES = 2_000
SAMPLES = 20
BUDGET_SECONDS = 1.0
# The longest description a target field holds (16,384 characters).
_DESCRIPTION = "A synthetic description sentence of ordinary length. " * 300


def test_the_duplicates_read_of_a_large_library_is_inside_its_budget() -> None:
    copies = [
        Copy(
            f"item-{index:05d}",
            title=f"Synthetic shared work {index // 2}"
            if index < CANDIDATES
            else f"Synthetic single work {index}",
            authors=(f"Author {index // 2}",),
            fields={TargetDestination.DESCRIPTION: _DESCRIPTION}
            if index < CANDIDATES
            else {},
            format="azw3" if index % 10 == 9 else "epub",
            classification="needs-attention"
            if index % 10 == 9
            else "singular-supported",
        )
        for index in range(ITEMS)
    ]
    with tempfile.TemporaryDirectory() as directory:
        library = DuplicateLibrary(Path(directory))
        try:
            library.scan(*copies)
            works = DuplicateWorks(library.repository, MOUNTS)
            samples = []
            for _ in range(SAMPLES):
                started = time.perf_counter()
                body = works.read(WorkIdentityLevel.TITLE_AND_CREATOR, {})
                samples.append(time.perf_counter() - started)
        finally:
            library.close()
    assert len(body["groups"]) == CANDIDATES // 2  # type: ignore[arg-type]
    p95 = statistics.quantiles(samples, n=20)[-1]
    print(
        f"duplicates read: p50 {statistics.median(samples):.3f}s "
        f"p95 {p95:.3f}s max {max(samples):.3f}s over {SAMPLES} samples"
    )
    assert p95 < BUDGET_SECONDS
