"""The Duplicates read model: member facts, pairs, left out and Resolved
(#1342), and the copies the census proved (#1344)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, cast

import pytest

from mechanical_librarian.application.duplicate_works import (
    DuplicateCandidate,
    DuplicateCandidates,
    DuplicateWorks,
    member_key,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.application.same_file import (
    FileCopy,
    ItemContent,
    Progress,
    SameFiles,
)
from mechanical_librarian.domain.duplicate_works import DUPLICATE_LEVELS
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from mechanical_librarian.interfaces.web.app import _DuplicatesResponse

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

    def read_duplicate_candidates(
        self, also: frozenset[tuple[str, str, str]] = frozenset()
    ) -> DuplicateCandidates:
        assert not also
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
        "title": "Synthetic work",
        "authors": ["Ada Example"],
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
        "placement": "item",
        "link_to": None,
        "same_as": None,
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


# Same-file evidence from the census (#1344).


class _Evidence:
    """A store that also reads the works named for their proven bytes."""

    def __init__(
        self, members: list[DuplicateCandidate], alone: list[DuplicateCandidate]
    ) -> None:
        self.members, self.alone = members, alone
        self.asked: list[frozenset[tuple[str, str, str]]] = []

    def read_duplicate_candidates(
        self, also: frozenset[tuple[str, str, str]] = frozenset()
    ) -> DuplicateCandidates:
        self.asked.append(also)
        return DuplicateCandidates(
            tuple(self.members) + tuple(c for c in self.alone if c.identity in also),
            tuple(c.identity for c in self.alone if c.identity not in also),
            (),
        )


def _content(key: str, *inodes: int) -> ItemContent:
    return ItemContent(key, frozenset((1, inode) for inode in inodes))


def _stray(
    of: str, path: bytes, placement: str = "not_added", *inodes: int
) -> FileCopy:
    return FileCopy(
        ("primary", "ebooks", of),
        "mount-key",
        path,
        placement,  # type: ignore[arg-type]  # reason: each test names one of the two.
        ("primary", "ebooks"),
        "/library",
        "epub",
        7,
        1,
        frozenset((1, inode) for inode in inodes),
    )


def test_works_whose_whole_bytes_hashed_alike_are_the_same_file_read_or_not() -> None:
    store = _Evidence([_candidate("a", read=False), _candidate("b", read=False)], [])
    evidence = SameFiles(
        {
            ("primary", "ebooks", "a"): _content("sha256:x", 1),
            ("primary", "ebooks", "b"): _content("sha256:x", 2),
        },
        (),
    )
    body = _read(DuplicateWorks(store, {"books": "/library"}, lambda: evidence))
    (group,) = body["groups"]
    assert (group["tier"], group["reason"]) == ("same_file", "identical_none")
    assert [m["link_to"] for m in group["members"]] == [None, None]
    # Without the evidence they are only the same work, and not read.
    body = _read(DuplicateWorks(store, {"books": "/library"}))
    assert body["groups"][0]["tier"] == "same_work"


def test_a_work_with_copies_that_are_no_work_is_a_group_of_its_own() -> None:
    store = _Evidence(
        [], [_candidate("a", title="Lonely work"), _candidate("z", title="Other")]
    )
    evidence = SameFiles(
        {("primary", "ebooks", "a"): _content("sha256:x", 1)},
        (
            _stray("a", b"Loose/a.epub", "not_added", 2),
            _stray("a", b"Shelf/a/a (1).epub", "inside_item", 3),
            _stray("a", b"Spare/a.epub", "not_added", 1),
        ),
    )
    body = _read(DuplicateWorks(store, {"books": "/library"}, lambda: evidence))
    assert store.asked == [frozenset({("primary", "ebooks", "a")})]
    (group,) = body["groups"]
    item = member_key(("primary", "ebooks", "a"))
    assert (group["tier"], group["reason"], group["recommended"]) == (
        "same_file",
        "only_item",
        item,
    )
    spare = member_key(("", "mount-key", b"Spare/a.epub".hex()))
    assert [
        (m["placement"], m["path"], m["link_to"], m["same_as"], m["title"])
        for m in group["members"]
    ] == [
        ("item", "/library/Shelf/a", spare, None, "Lonely work"),
        ("not_added", "/library/Loose/a.epub", None, item, None),
        ("inside_item", "/library/Shelf/a/a (1).epub", None, item, None),
        ("not_added", "/library/Spare/a.epub", item, item, None),
    ]
    assert len({m["key"] for m in group["members"]}) == 4
    # A copy that is no work states nothing to compare.
    stray = group["members"][1]
    assert (stray["read"], stray["isbn"], stray["narrators"]) == (False, None, [])


def test_a_copy_in_no_one_library_s_folder_names_no_library() -> None:
    store = _Evidence([], [_candidate("a")])
    placed = _stray("a", b"Loose/a.epub")
    evidence = SameFiles({}, (placed, replace(placed, path=b"b.epub", library=None)))
    works = DuplicateWorks(store, {"books": "/library"}, lambda: evidence)
    body = works.read(
        WorkIdentityLevel.TITLE_AND_CREATOR, {("primary", "ebooks"): "Ebooks"}
    )
    (group,) = cast("list[dict[str, Any]]", body["groups"])
    assert [
        (m["path"], m["library"], m["library_display_name"])
        for m in group["members"][1:]
    ] == [
        ("/library/Loose/a.epub", "ebooks", "Ebooks"),
        ("/library/b.epub", "", ""),
    ]


def test_copies_join_the_group_their_work_is_in_and_move_its_key() -> None:
    store = _Evidence([_candidate("a"), _candidate("b")], [])
    plain = _read(DuplicateWorks(store, {"books": "/library"}))["groups"][0]
    evidence = SameFiles({}, (_stray("b", b"Loose/b.epub", "not_added", 5),))
    body = _read(DuplicateWorks(store, {"books": "/library"}, lambda: evidence))
    (group,) = body["groups"]
    assert [m["placement"] for m in group["members"]] == ["item", "item", "not_added"]
    # The same works with another copy are another group, so a Keep choice
    # made among the old copies starts over.
    assert group["key"] != plain["key"]


def test_a_folder_of_several_books_is_offered_as_its_main_file() -> None:
    store = _Store(
        [
            _candidate("a"),
            _candidate(
                "b", excluded="several_ebook_files", file_path="Shelf/b/Main.epub"
            ),
        ]
    )
    body = _read(DuplicateWorks(store, {"books": "/library"}))
    assert [m["path"] for m in body["groups"][0]["members"]] == [
        "/library/Shelf/a",
        "/library/Shelf/b/Main.epub",
    ]


def test_evidence_that_cannot_be_read_leaves_the_works_compared() -> None:
    def refused() -> SameFiles:
        raise MetadataReportError("unavailable")

    store = _Store([_candidate("a"), _candidate("b")])
    body = _read(DuplicateWorks(store, {"books": "/library"}, refused))
    assert [m["placement"] for m in body["groups"][0]["members"]] == ["item", "item"]


def test_works_of_other_titles_holding_one_file_are_asked_for_and_grouped() -> None:
    """With no copy outside a work, two works the census proved alike are
    one group though their titles differ (#1344)."""
    store = _Evidence(
        [], [_candidate("a", title="Alpha"), _candidate("b", title="Omega")]
    )
    evidence = SameFiles(
        {
            ("primary", "ebooks", "a"): _content("sha256:x", 1),
            ("primary", "ebooks", "b"): _content("sha256:x", 2),
        },
        (),
    )
    body = _read(DuplicateWorks(store, {"books": "/library"}, lambda: evidence))
    assert store.asked == [
        frozenset({("primary", "ebooks", "a"), ("primary", "ebooks", "b")})
    ]
    (group,) = body["groups"]
    assert (group["tier"], len(group["members"])) == ("same_file", 2)
    # Each work gives its own title and authors.
    assert [(m["title"], m["authors"]) for m in group["members"]] == [
        ("Alpha", ["Ada Example"]),
        ("Omega", ["Ada Example"]),
    ]


def test_a_group_lists_at_most_fifty_files_and_counts_the_rest() -> None:
    store = _Evidence([], [_candidate("a")])
    evidence = SameFiles(
        {("primary", "ebooks", "a"): _content("sha256:x", 1)},
        tuple(
            _stray("a", f"Loose/{index:03d}.epub".encode(), "not_added", 10 + index)
            for index in range(60)
        ),
    )
    (group,) = _read(DuplicateWorks(store, {"books": "/library"}, lambda: evidence))[
        "groups"
    ]
    assert len(group["members"]) == 51
    assert (group["files_not_shown"], group["links_not_shown"]) == (10, 0)


def test_links_past_the_fifty_files_shown_are_counted_as_links() -> None:
    store = _Evidence([], [_candidate("a")])
    # 51 links to the work's own file, then two paths of one more stored file.
    inodes = [*[1] * 51, 2, 2]
    evidence = SameFiles(
        {("primary", "ebooks", "a"): _content("sha256:x", 1)},
        tuple(
            _stray("a", f"Loose/{index:03d}.epub".encode(), "not_added", inode)
            for index, inode in enumerate(inodes)
        ),
    )
    (group,) = _read(DuplicateWorks(store, {"books": "/library"}, lambda: evidence))[
        "groups"
    ]
    assert (group["files_not_shown"], group["links_not_shown"]) == (3, 2)


def test_nothing_is_resolved_while_the_evidence_cannot_be_read() -> None:
    store = _Evidence([], [_candidate("a", title="Lonely work")])
    evidence = SameFiles(
        {("primary", "ebooks", "a"): _content("sha256:x", 1)},
        (_stray("a", b"Loose/a.epub", "not_added", 2),),
    )
    failing = [False]

    def read() -> SameFiles:
        if failing[0]:
            raise MetadataReportError("census store unavailable")
        return evidence

    works = DuplicateWorks(store, {"books": "/library"}, read)
    assert len(_read(works)["groups"]) == 1
    failing[0] = True
    body = _read(works)
    assert (body["groups"], body["resolved"]) == ([], [])
    # Once it can be read again, nothing changed, so nothing is resolved.
    failing[0] = False
    assert _read(works)["resolved"] == []


def _same(evidence: SameFiles) -> SameFiles:
    return evidence


def test_the_answer_says_how_far_the_comparison_is_and_what_was_not_read() -> None:
    store = _Store([_candidate("a"), _candidate("b")])
    states: tuple[tuple[Progress, int], ...] = (
        ("finished", 0),
        ("in_progress", 3),
        ("not_started", 0),
    )
    for progress, unread in states:
        evidence = SameFiles({}, (), progress, unread)
        body = _read(
            DuplicateWorks(store, {"books": "/library"}, partial(_same, evidence))
        )
        assert (body["comparison"], body["unread_files"]) == (progress, unread)
    body = _read(DuplicateWorks(store, {"books": "/library"}))
    assert (body["comparison"], body["unread_files"]) == ("none", 0)


def test_items_of_several_books_with_no_main_file_are_counted_apart() -> None:
    class Store(_Store):
        def read_duplicate_candidates(
            self, also: frozenset[tuple[str, str, str]] = frozenset()
        ) -> DuplicateCandidates:
            return DuplicateCandidates(
                tuple(self.members),
                (),
                (("primary", "ebooks", "x"),),
                ("Gone",),
                (("primary", "ebooks", "y"), ("primary", "ebooks", "z")),
            )

    body = _read(DuplicateWorks(Store([_candidate("a"), _candidate("b")]), {}))
    assert (body["left_out"], body["no_main_file"]) == (1, 2)


def test_one_file_held_by_more_works_than_a_page_of_groups_is_still_answered() -> None:
    """A catalogue holds 10,000 works, and one file can be any of them."""
    names = [f"w{number}" for number in range(5_051)]
    store = _Evidence([_candidate(name, title=f"Work {name}") for name in names], [])
    evidence = SameFiles(
        {
            ("primary", "ebooks", name): _content("sha256:x", inode)
            for inode, name in enumerate(names, 1)
        },
        (),
    )
    body = _read(DuplicateWorks(store, {"books": "/library"}, lambda: evidence))
    (group,) = _DuplicatesResponse.model_validate(body).groups
    assert len(group.members) == len(names)
