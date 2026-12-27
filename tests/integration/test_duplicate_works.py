"""Duplicates over the real report store and catalogue (#1342).

Every current catalogue entry whose folder is seen is a copy; the current
report for its current file, when there is one, adds the edition facts.
An entry with no mount or no stated path is left out and counted. Groups,
pairs and Resolved are then the application's, over that real read.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.application.catalogue import (
    UNTITLED_CATALOGUE_TITLE,
    UNTITLED_CATALOGUE_TITLES,
)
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
        Copy("stale", stale=True, fields={TargetDestination.PUBLISHER: "Old Press"}),
        Copy("kindle", format="azw3", size=3_000, classification="needs-attention"),
        Copy("pathless", has_path=False),
        Copy("unmounted", mounted=False, classification="needs-attention"),
    )
    body = _read(DuplicateWorks(library.repository, MOUNTS))

    (group,) = body["groups"]
    by_path = {member["path"]: member for member in group["members"]}
    assert list(by_path) == [
        "/library/books/kindle",
        "/library/books/one",
        "/library/books/stale",
        "/library/books/unprepared",
        "/library/books/two",
    ]
    assert by_path["/library/books/two"]["library_display_name"] == "Second shelf"
    # Three copies were never read for their current file, so no rule can
    # weigh them: nothing is recommended.
    assert (group["tier"], group["reason"], group["recommended"]) == (
        "same_work",
        "unread",
        None,
    )
    assert {path: member["read"] for path, member in by_path.items()} == {
        "/library/books/kindle": False,
        "/library/books/one": True,
        # Its report is for the file it held before.
        "/library/books/stale": False,
        "/library/books/unprepared": False,
        "/library/books/two": True,
    }
    assert by_path["/library/books/one"]["publisher"] == "Synthetic Press"
    # Facts come from the target values the report read, never a guess.
    assert by_path["/library/books/two"]["narrators"] == ["Nia"]
    # A copy with no current report for its current file is compared on the
    # catalogue's facts alone: a report for an earlier file states nothing.
    for path in ("/library/books/unprepared", "/library/books/stale"):
        member = by_path[path]
        assert (member["format"], member["size_bytes"]) == ("EPUB", 1_000)
        assert (member["publisher"], member["isbn"], member["language"]) == (
            None,
            None,
            None,
        )
    # An AZW3 is never prepared, and is still one of the work's copies.
    assert (
        by_path["/library/books/kindle"]["format"],
        by_path["/library/books/kindle"]["size_bytes"],
    ) == ("AZW3", 3_000)
    # The ebook group and the recording are a pair, never one group; the
    # group stands in it as its first read copy.
    assert body["pairs"] == [
        {
            "title": "Synthetic work",
            "authors": ["Ada Example"],
            "formats": ["EPUB", "M4B"],
        }
    ]
    # Only the copies whose folder is not seen: no stated path, no mount.
    assert body["left_out"] == 2


def test_a_same_file_tier_needs_every_copy_read(library: DuplicateLibrary) -> None:
    library.scan(
        Copy("first", content="same", added_at=1_000),
        Copy("later", content="same", added_at=2_000),
        Copy("unread", content="same", added_at=500, prepared=False),
    )
    (group,) = _read(DuplicateWorks(library.repository, MOUNTS))["groups"]
    assert group["tier"] == "same_work"
    assert len(group["members"]) == 3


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


@pytest.mark.parametrize("untitled", sorted(UNTITLED_CATALOGUE_TITLES))
def test_items_the_service_gave_no_title_are_never_one_work(
    library: DuplicateLibrary, untitled: str
) -> None:
    # The former placeholder stays in rows catalogued before it was reworded.
    assert UNTITLED_CATALOGUE_TITLE in UNTITLED_CATALOGUE_TITLES
    library.scan(
        Copy("first", title=untitled, classification="needs-attention"),
        Copy("second", title=untitled, classification="needs-attention"),
    )
    body = _read(DuplicateWorks(library.repository, MOUNTS))
    assert (body["groups"], body["left_out"]) == ([], 0)
