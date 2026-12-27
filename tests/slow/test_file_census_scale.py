"""A mount of 100,000 files is counted, compared and shown inside its budget
(#1344).

A synthetic library of 10,000 audiobooks of nine files each, beside 10,000
ebooks Audiobookshelf has not added. The walk reads names and sizes from a
local folder, so its budget guards the store and the walk's own work, not a
network share.
"""

from __future__ import annotations

import statistics
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

from tests.support.file_census import MountedLibrary
from tests.support.listed_files import SERVICE, item_detail

ITEMS = 10_000
TRACKS = 9
LOOSE = 10_000
FILES = ITEMS * TRACKS + LOOSE
SAMPLES = 20
WALK_BUDGET_SECONDS = 30.0
COMPARE_BUDGET_SECONDS = 30.0
PAGE_BUDGET_SECONDS = 1.0


def _seconds(run: Callable[[], object]) -> float:
    started = time.perf_counter()
    run()
    return time.perf_counter() - started


def test_a_large_mount_is_counted_compared_and_shown_inside_its_budget(
    tmp_path: Path,
) -> None:
    mounted = MountedLibrary(tmp_path)
    for index in range(ITEMS):
        folder = f"Author {index // 10:04}/Title {index:05}"
        tracks = tuple(f"{folder}/{track:02}.m4b" for track in range(TRACKS))
        (mounted.mount / folder).mkdir(parents=True)
        for track in tracks:
            (mounted.mount / track).touch()
        held = [(f"{SERVICE}/{track}", 0) for track in tracks]
        mounted.details[f"item-{index:05}"] = item_detail(
            f"item-{index:05}",
            f"{SERVICE}/{folder}",
            held,
            title=f"Title {index:05}",
            audio=tuple(path for path, _ in held),
        )
    for index in range(LOOSE):
        loose = mounted.mount / f"Loose {index // 100:03}"
        loose.mkdir(exist_ok=True)
        (loose / f"Book {index:05}.epub").touch()

    mounted.scan()
    walk = _seconds(mounted.census.check)
    mounted.now += 3_600
    mounted.scan()
    compare = _seconds(mounted.census.check)
    pages = LOOSE // 100
    samples = []
    for sample in range(SAMPLES):
        page = 1 + sample * (pages - 1) // (SAMPLES - 1)
        started = time.perf_counter()
        body = mounted.census.read({}, page)
        samples.append(time.perf_counter() - started)
        assert len(cast(list[object], body["files"])) == 100

    (figures,) = cast(list[dict[str, object]], body["mounts"])
    assert (figures["state"], figures["files"], figures["added"]) == (
        "ready",
        FILES,
        ITEMS * TRACKS,
    )
    assert body["total"] == body["listed"] == LOOSE
    p95 = statistics.quantiles(samples, n=20)[-1]
    print(
        f"file census of {FILES} files: walk and first comparison {walk:.1f}s, "
        f"comparison {compare:.1f}s, page p50 {statistics.median(samples):.3f}s "
        f"p95 {p95:.3f}s, store {mounted.store.stat().st_size} bytes"
    )
    assert walk < WALK_BUDGET_SECONDS
    assert compare < COMPARE_BUDGET_SECONDS
    assert p95 < PAGE_BUDGET_SECONDS
