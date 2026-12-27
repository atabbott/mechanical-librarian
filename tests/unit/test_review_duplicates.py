"""The Duplicates read model: member facts, pairs, left out and Resolved (#1342)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, cast

import pytest

from mechanical_librarian.application.duplicate_works import (
    DuplicateCandidate,
    DuplicateCandidates,
    DuplicateWorks,
    member_key,
)
from mechanical_librarian.domain.duplicate_works import DUPLICATE_LEVELS
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel

ANY = WorkIdentityLevel.TITLE_AND_CREATOR
EXACT = WorkIdentityLevel.TITLE_AND_CREATOR_EXACT


def _candidate(item: str, **facts: Any) -> DuplicateCandidate:
    values: dict[str, Any] = {
        "connection": "primary",
        "library": "ebooks",
        "item_id": item,
        "title": "Synthetic work",
        "authors": ("Ada Example",),
        "has_audio": False,
        "format": "epub",
        "size": 7,
        "added_at": None,
        "mount": "books",
        "item_path": f"Shelf/{item}",
    }
    values.update(facts)
    return DuplicateCandidate(**values)


@dataclass
class _Store:
    members: list[DuplicateCandidate]
    left_out: list[tuple[str, str, str]] = field(default_factory=list)
    left_out_titles: list[str] = field(default_factory=list)

    def read_duplicate_candidates(self) -> DuplicateCandidates:
        return DuplicateCandidates(
            tuple(self.members),
            (),
            tuple(self.left_out),
            tuple(self.left_out_titles),
        )


def _read(works: DuplicateWorks, level: WorkIdentityLevel = ANY) -> dict[str, Any]:
    return cast("dict[str, Any]", works.read(level, {("primary", "ebooks"): "Ebooks"}))


def test_each_member_states_the_facts_the_comparison_shows() -> None:
    store = _Store(
        [
            _candidate(
                "item-1",
                has_audio=True,
                library="audio",
                format="mp3",
                size=4_000,
                duration="58244.201",
                tracks=75,
                narrators=("Nia Reader",),
                isbn="9780306406157",
                publisher="Synthetic Press",
                year="2001",
                language="English",
            ),
            _candidate("item-2", has_audio=True, library="audio", format="m4b"),
        ]
    )
    body = _read(DuplicateWorks(store, {"books": "/library"}))
    (group,) = body["groups"]
    first, second = group["members"]
    assert first == {
        "key": member_key(("primary", "audio", "item-1")),
        "library": "audio",
        "library_display_name": "audio",
        "format": "MP3",
        "tracks": 75,
        "size_bytes": 4_000,
        "running_seconds": 58_244,
        "isbn": "9780306406157",
        "asin": None,
        "publisher": "Synthetic Press",
        "year": "2001",
        "language": "English",
        "narrators": ["Nia Reader"],
        "path": "/library/Shelf/item-1",
        "read": True,
    }
    assert second["path"] == "/library/Shelf/item-2"
    assert (group["kind"], group["reason"], group["recommended"]) == (
        "audiobook",
        "fullest_edition",
        first["key"],
    )


def test_a_library_label_names_its_members() -> None:
    body = _read(DuplicateWorks(_Store([_candidate("a"), _candidate("b")]), {}))
    assert {
        member["library_display_name"] for member in body["groups"][0]["members"]
    } == {"Ebooks"}


def test_the_format_reason_names_the_winning_format() -> None:
    store = _Store(
        [
            _candidate("a", has_audio=True, format="mp3"),
            _candidate("b", has_audio=True, format="m4b"),
        ]
    )
    (group,) = _read(DuplicateWorks(store, {}))["groups"]
    assert (group["reason"], group["format_reason"]) == ("format", "M4B")
    assert group["recommended"] == member_key(("primary", "ebooks", "b"))


def test_a_companion_pair_is_listed_apart_with_both_formats() -> None:
    store = _Store([_candidate("e"), _candidate("r", has_audio=True, format="m4b")])
    body = _read(DuplicateWorks(store, {}))
    assert body["groups"] == []
    assert body["pairs"] == [
        {
            "title": "Synthetic work",
            "authors": ["Ada Example"],
            "formats": ["EPUB", "M4B"],
        }
    ]


def test_entries_without_a_current_report_are_counted_as_left_out() -> None:
    store = _Store([_candidate("a")], [("primary", "ebooks", "unread")])
    body = _read(DuplicateWorks(store, {}))
    assert (body["groups"], body["left_out"]) == ([], 1)


def test_the_level_is_echoed_and_decides_the_groups() -> None:
    store = _Store(
        [_candidate("a"), _candidate("b", authors=("Ada Example", "Yan Example"))]
    )
    works = DuplicateWorks(store, {})
    assert len(_read(works, ANY)["groups"]) == 1
    exact = _read(works, EXACT)
    assert (exact["match"], exact["groups"]) == ("title_and_creator_exact", [])


def test_a_copy_gone_after_a_rescan_reads_resolved_until_the_groups_change() -> None:
    store = _Store([_candidate("a"), _candidate("b")])
    works = DuplicateWorks(store, {})
    assert _read(works)["resolved"] == []
    del store.members[1]
    after = _read(works)
    assert (after["groups"], after["resolved"]) == (
        [],
        [{"title": "Synthetic work", "authors": ["Ada Example"]}],
    )
    assert _read(works)["resolved"] == after["resolved"]
    # Another level keeps its own last groups, so it has seen no change.
    assert _read(works, EXACT)["resolved"] == []
    store.members += [_candidate("c", title="Other"), _candidate("d", title="Other")]
    assert _read(works)["resolved"] == []


def test_a_fresh_application_lists_nothing_resolved() -> None:
    store = _Store([_candidate("a")])
    assert _read(DuplicateWorks(store, {}))["resolved"] == []


def test_a_moved_folder_is_not_resolved() -> None:
    """A new item id beside the old one's partner is still two copies."""
    store = _Store([_candidate("a"), _candidate("b")])
    works = DuplicateWorks(store, {})
    _read(works)
    store.members[1] = _candidate("b-moved")
    body = _read(works)
    assert (len(body["groups"]), body["resolved"]) == (1, [])


def test_a_copy_left_out_while_prepared_again_still_counts_as_present() -> None:
    store = _Store([_candidate("a"), _candidate("b"), _candidate("c")])
    works = DuplicateWorks(store, {})
    _read(works)
    store.members = [store.members[0]]
    store.left_out = [("primary", "ebooks", "b")]
    assert _read(works)["resolved"] == []


def test_a_moved_copy_not_yet_prepared_holds_the_work_back_from_resolved() -> None:
    """Until the moved folder is prepared, the work may still be held twice."""
    store = _Store([_candidate("a"), _candidate("b")])
    works = DuplicateWorks(store, {})
    _read(works)
    store.members = [store.members[0]]
    store.left_out = [("primary", "ebooks", "b-moved")]
    store.left_out_titles = ["Synthetic Work"]
    assert _read(works)["resolved"] == []


@pytest.mark.parametrize("level", tuple(DUPLICATE_LEVELS))
def test_a_matching_item_that_becomes_unseen_withdraws_a_resolved_work(
    level: WorkIdentityLevel,
) -> None:
    """The groups stay the same, so each read checks the entry again (#2813)."""
    store = _Store(
        [
            _candidate("one"),
            _candidate("two"),
            _candidate("three", title="Other work"),
            _candidate("four", title="Other work"),
        ]
    )
    works = DuplicateWorks(store, {})
    _read(works, level)
    store.members = [store.members[0], store.members[2]]

    def resolved() -> list[str]:
        return [work["title"] for work in _read(works, level)["resolved"]]

    assert resolved() == ["Other work", "Synthetic work"]
    store.left_out = [("primary", "ebooks", "elsewhere")]
    store.left_out_titles = ["Unrelated work"]
    assert resolved() == ["Other work", "Synthetic work"]
    store.left_out = [("primary", "ebooks", "two")]
    store.left_out_titles = ["Synthetic work"]
    assert resolved() == ["Other work"]
    # Seen to be gone after all, so one copy is left again.
    store.left_out, store.left_out_titles = [], []
    assert resolved() == ["Other work", "Synthetic work"]
    # No copy is left of the first work.
    del store.members[0]
    assert resolved() == ["Other work"]


def test_a_copy_not_read_says_so_and_nothing_is_recommended() -> None:
    store = _Store([_candidate("a", isbn="9780306406157"), _candidate("b", read=False)])
    (group,) = _read(DuplicateWorks(store, {}))["groups"]
    assert [member["read"] for member in group["members"]] == [True, False]
    assert (group["reason"], group["recommended"]) == ("unread", None)
