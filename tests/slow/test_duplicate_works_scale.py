"""The Duplicates read stays inside its budget on a large library (#1342).

A synthetic 10,000-item catalogue, of which 2,000 share a title with another
copy. One item in ten is an AZW3 that is never prepared, compared on the
catalogue's facts alone. Report facts are extracted only for those 2,000, and
each of their reports carries the longest description a target holds, so
extraction parses more than a bare document. The budget is a p95 under one second,
also with the census's same-file evidence (#1344).
"""

from __future__ import annotations

import statistics
import tempfile
import time
from pathlib import Path

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.batch import catalogue_fingerprint
from mechanical_librarian.application.duplicate_works import DuplicateWorks
from mechanical_librarian.domain.metadata_report import TargetDestination
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.duplicate_library import MOUNTS, Copy, DuplicateLibrary
from tests.support.file_census import MountedLibrary
from tests.support.listed_files import SERVICE, item_detail

ITEMS = 10_000
CANDIDATES = 2_000
# Single works with a copy Audiobookshelf has not added (#1344).
STRAYS = 1_000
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


def test_the_duplicates_read_with_the_census_s_evidence_is_inside_its_budget(
    tmp_path: Path,
) -> None:
    """#1344: 10,000 works on a real mount, walked and hashed by the real
    census. 1,000 pairs hold one file each, and 1,000 single works have a copy
    Audiobookshelf has not added; the evidence is the census's own read."""
    mounted = MountedLibrary(tmp_path, hashing=True)
    details = {}
    for index in range(ITEMS):
        item = f"Item {index:05d}"
        paired = index < CANDIDATES
        size = 1_000 + (index // 2 if paired else index)
        path = mounted.mount / item / f"{item}.epub"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"p" * size if paired else bytes([index % 7]) * size)
        folder = f"{SERVICE}/{item}"
        files = [(f"{folder}/{item}.epub", size)]
        title = f"Synthetic shared work {index // 2}" if paired else f"Work {index}"
        details[item] = item_detail(item, folder, files, title=title, ebook=files[0][0])
    loose = mounted.mount / "Loose"
    loose.mkdir()
    for index in range(CANDIDATES, CANDIDATES + STRAYS):
        (loose / f"Copy {index}.epub").write_bytes(bytes([index % 7]) * (1_000 + index))
    mounted.details = details
    mounted.settle()
    repository = open_repository(
        mounted.data / "application.sqlite3", cross_thread=True
    )
    try:
        repository.bind_library_catalogue(
            mounted.catalogue, catalogue_fingerprint(mounted.configuration)
        )
        works = DuplicateWorks(
            repository, {"books": SERVICE}, mounted.census.same_files
        )
        samples = []
        for _ in range(SAMPLES):
            started = time.perf_counter()
            body = works.read(WorkIdentityLevel.TITLE_AND_CREATOR, {})
            samples.append(time.perf_counter() - started)
    finally:
        repository.close()
    groups: list[dict[str, object]] = body["groups"]  # type: ignore[assignment]
    assert len(groups) == CANDIDATES // 2 + STRAYS
    assert {group["tier"] for group in groups} == {"same_file"}
    p95 = statistics.quantiles(samples, n=20)[-1]
    print(
        f"duplicates read with evidence: p50 {statistics.median(samples):.3f}s "
        f"p95 {p95:.3f}s max {max(samples):.3f}s over {SAMPLES} samples"
    )
    assert p95 < BUDGET_SECONDS
