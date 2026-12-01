"""Duplicates over the real report store and catalogue (#1342).

The read joins the current catalogue generation to the current report for
each entry's current file; everything else is left out and counted. Groups,
pairs and Resolved are then the application's, over that real read.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.duplicate_works import DuplicateWorks
from mechanical_librarian.domain.metadata_report import TargetDestination
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.duplicate_library import MOUNTS, Copy, DuplicateLibrary

ANY = WorkIdentityLevel.TITLE_AND_CREATOR
LABELS = {("primary", "shelf"): "Second shelf"}


@pytest.fixture
def library(tmp_path: Path) -> Iterator[DuplicateLibrary]:
    value = DuplicateLibrary(tmp_path)
    yield value
    value.close()


def _read(works: DuplicateWorks) -> dict[str, Any]:
    return cast("dict[str, Any]", works.read(ANY, LABELS))


def test_copies_across_two_libraries_group_and_the_rest_is_counted(
    library: DuplicateLibrary,
) -> None:
    library.scan(
        Copy("one", fields={TargetDestination.PUBLISHER: "Synthetic Press"}),
        Copy("two", library="shelf", fields={TargetDestination.NARRATORS: ("Nia",)}),
        Copy(
            "recording",
            library="audiobooks",
            audio=True,
            format="m4b",
            duration="3600.4",
        ),
        Copy("unprepared", prepared=False),
        Copy("stale", stale=True),
        Copy("pathless", has_path=False),
    )
    body = _read(DuplicateWorks(library.repository, MOUNTS))

    (group,) = body["groups"]
    assert [member["library"] for member in group["members"]] == ["ebooks", "shelf"]
    assert [member["library_display_name"] for member in group["members"]] == [
        "ebooks",
        "Second shelf",
    ]
    assert [member["path"] for member in group["members"]] == [
        "/library/books/one",
        "/library/books/two",
    ]
    assert (group["tier"], group["reason"]) == ("same_work", "fullest_edition")
    assert group["members"][0]["publisher"] == "Synthetic Press"
    # Facts come from the target values the report read, never a guess.
    assert group["members"][1]["narrators"] == ["Nia"]
    # The ebook group and the recording are a pair, never one group.
    assert body["pairs"] == [
        {
            "title": "Synthetic work",
            "authors": ["Ada Example"],
            "formats": ["EPUB", "M4B"],
        }
    ]
    # An unprepared entry, one whose report is for an earlier file, and one
    # whose folder the service does not state (no path to move).
    assert body["left_out"] == 3


def test_identical_files_name_the_copy_added_first(library: DuplicateLibrary) -> None:
    library.scan(
        Copy("later", content="same", added_at=2_000),
        Copy("first", content="same", added_at=1_000),
    )
    (group,) = _read(DuplicateWorks(library.repository, MOUNTS))["groups"]
    assert (group["tier"], group["reason"]) == ("same_file", "added_first")
    (first,) = (
        member for member in group["members"] if member["key"] == group["recommended"]
    )
    assert first["path"] == "/library/books/first"


def test_running_time_is_read_from_the_report(library: DuplicateLibrary) -> None:
    recordings = [
        Copy(
            item,
            library="audiobooks",
            audio=True,
            format="m4b",
            duration=duration,
        )
        for item, duration in (("abridged", "32400"), ("full", "75600.5"))
    ]
    library.scan(*recordings)
    (group,) = _read(DuplicateWorks(library.repository, MOUNTS))["groups"]
    assert [member["running_seconds"] for member in group["members"]] == [
        32_400,
        75_600,
    ]
    assert group["reason"] == "longer"


def test_a_copy_gone_after_a_rescan_reads_resolved_and_leaves_the_groups(
    library: DuplicateLibrary,
) -> None:
    kept, extra = Copy("kept"), Copy("extra")
    library.scan(kept, extra)
    works = DuplicateWorks(library.repository, MOUNTS)
    assert len(_read(works)["groups"]) == 1

    library.scan(kept)
    after = _read(works)
    assert after["groups"] == []
    assert after["resolved"] == [
        {"title": "Synthetic work", "authors": ["Ada Example"]}
    ]
    assert _read(works)["resolved"] == after["resolved"]
    # Nothing is stored: a restarted application has seen no change.
    assert _read(DuplicateWorks(library.repository, MOUNTS))["resolved"] == []


def test_without_a_catalogue_nothing_is_compared(tmp_path: Path) -> None:
    repository = open_repository(tmp_path / "application.sqlite3", cross_thread=True)
    try:
        body = _read(DuplicateWorks(repository, MOUNTS))
    finally:
        repository.close()
    assert (body["groups"], body["pairs"], body["left_out"]) == ([], [], 0)
