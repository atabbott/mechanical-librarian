"""Which files on a mount are books, and which Audiobookshelf has not added
(#1344). The recorded tree is what the pinned Audiobookshelf images list."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest

from mechanical_librarian.domain.file_census import (
    GRACE_SECONDS,
    CensusFile,
    Comparison,
    Gap,
    ListedFile,
    ListedItem,
    SeenFile,
    compare,
    extra_files,
    file_kind,
)
from tests.support.listed_files import RECORDED

_READ = 1_000_000
_LONG_AGO = _READ - GRACE_SECONDS


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("Book.epub", "ebook"),
        ("Book.EPUB", "ebook"),
        ("Part 1.m4b", "audio"),
        ("Book.azw", "unread"),
        ("Book.aaxc", "unread"),
        ("._Book.epub", None),
        (".Book.epub", None),
        ("Book@eaDir.epub", None),
        ("Book.epub.part", None),
        ("Book.epub.crdownload", None),
        ("notes.txt", None),
        ("cover.jpg", None),
        ("epub", None),
        (".epub", None),
    ],
    ids=(
        "ebook upper audio unread audible resource_fork dot_name nas_folder partial "
        "download text picture no_extension only_extension"
    ).split(),
)
def test_a_book_file_is_known_by_its_name(name: str, kind: str | None) -> None:
    assert file_kind(name) == kind


@pytest.mark.parametrize(
    ("paths", "main", "extras"),
    [
        (
            [f"Flat/{n}.epub" for n in range(13)],
            "Flat/0.epub",
            {f"Flat/{n}.epub" for n in range(1, 13)},
        ),
        (["B/B.epub", "B/B.pdf", "B/B.mobi", "B/B.azw3"], "B/B.epub", set()),
        (["B/B.epub", "B/B.epub"], "B/B.epub", set()),
        (["B/B.epub", "B/C.EPUB", "B/a.mp3"], "B/B.epub", {"B/C.EPUB"}),
        (["B/B.epub", "B/B.kepub.epub"], "B/B.epub", set()),
        (["B/B.epub", "B/B.kepub.epub"], "B/B.kepub.epub", set()),
        (["B/B.KEPUB.epub", "B/C.kepub.epub"], "B/B.KEPUB.epub", {"B/C.kepub.epub"}),
        (["B/B.epub", "B/C.epub"], "B/Moved.epub", set()),
    ],
    ids=(
        "thirteen four_formats repeated_path other_case kobo_beside "
        "kobo_main two_kobo main_not_listed"
    ).split(),
)
def test_another_file_of_the_main_format_is_another_book(
    paths: list[str], main: str, extras: set[str]
) -> None:
    assert extra_files(paths, main) == extras


def _seen(path: str | bytes, *, at: int = _LONG_AGO, size: int = 10) -> SeenFile:
    return SeenFile(CensusFile(os.fsencode(path), size, 1, 1, 1), at)


def _listed(*paths: str) -> list[ListedFile]:
    return [ListedFile(f"/books/{path}".encode(), 10) for path in sorted(paths)]


def _compare(
    files: list[SeenFile],
    listed: list[list[ListedFile]] | None = None,
    items: list[ListedItem] | None = None,
    *,
    audiobooks_only: bool = False,
    gone: bool = False,
) -> Comparison:
    return compare(
        files,
        listed or [],
        items or [],
        service_path="/books",
        read_at=_READ,
        audiobooks_only=audiobooks_only,
        still_there=lambda _: not gone,
    )


def _item(path: str, *, known: bool = True, read_at: int = _READ) -> ListedItem:
    return ListedItem(f"/books/{path}".rstrip("/"), known, read_at)


def test_a_file_no_list_holds_is_a_gap() -> None:
    result = _compare(
        [_seen("A/A.epub"), _seen("B/B.epub", size=7), _seen("C.epub")],
        [_listed("A/A.epub"), _listed("C.epub")],
        [_item("A")],
    )

    assert result == Comparison(2, 0, 0, (Gap(b"B/B.epub", 7, "not_added"),))


@pytest.mark.parametrize(
    ("seen_at", "items", "outcome"),
    [
        (_LONG_AGO, [], "gap"),
        # Seen late in the walk, or moved or copied in with its old times.
        (_LONG_AGO + 1, [], "recent"),
        (_READ + 5, [], "recent"),
        # The item's own read is the one that could have listed the file.
        (_LONG_AGO, [("A", True, _READ)], "gap"),
        (_LONG_AGO, [("A", True, _READ - 1)], "recent"),
        # Two libraries can share the folder, and one of them was read before.
        (_LONG_AGO + 1, [("A", True, _READ + 5)], "recent"),
        (_LONG_AGO, [("A", True, _READ - 1), ("A", True, _READ)], "recent"),
        (_LONG_AGO, [("A", False, _READ)], "unknown"),
        (_LONG_AGO, [("", False, _READ)], "unknown"),
        (_LONG_AGO, [("Other", False, _READ)], "gap"),
        (_LONG_AGO, [("A", False, _READ), ("A", True, _READ)], "unknown"),
        (_LONG_AGO, [("A/B.epub", False, _READ)], "unknown"),
    ],
    ids=[
        "settled",
        "added_late",
        "after_the_read",
        "item_just_read",
        "item_reused",
        "other_library_read_before",
        "two_items_one_reused",
        "list_unknown",
        "root_unknown",
        "other_folder_unknown",
        "two_items_one_folder",
        "item_is_the_file",
    ],
)
def test_an_unlisted_file_is_a_gap_only_when_a_later_read_left_it_out(
    seen_at: int, items: list[tuple[str, bool, int]], outcome: str
) -> None:
    result = _compare(
        [_seen("A/B.epub", at=seen_at)],
        items=[_item(path, known=known, read_at=at) for path, known, at in items],
    )

    assert (len(result.gaps), result.recent, result.unknown) == {
        "gap": (1, 0, 0),
        "recent": (0, 1, 0),
        "unknown": (0, 0, 1),
    }[outcome]


def test_a_vanished_file_is_no_gap() -> None:
    assert _compare([_seen("A.epub")], gone=True) == Comparison(0, 0, 0, ())


def test_no_file_is_looked_at_again_before_every_list_is_read() -> None:
    """The stores stay readable to others while a mount is slow to answer."""
    read: list[str] = []

    def files() -> Iterator[SeenFile]:
        yield from (_seen("A.epub"), _seen("B.epub"))
        read.append("files")

    def listed() -> Iterator[ListedFile]:
        yield from _listed("C.epub")
        read.append("listed")

    def still_there(_: CensusFile) -> bool:
        assert sorted(read) == ["files", "listed"]
        return True

    result = compare(
        files(),
        [listed()],
        [],
        service_path="/books",
        read_at=_READ,
        audiobooks_only=False,
        still_there=still_there,
    )
    assert len(result.gaps) == 2


def test_a_name_in_another_unicode_form_is_the_same_file() -> None:
    decomposed, composed = "Cafe\u0301/B.epub", "Caf\u00e9/B.epub"

    assert _compare([_seen(decomposed)], [_listed(composed)]).added == 1
    # Two files on disk are not both the one Audiobookshelf holds.
    both = _compare(
        [_seen(decomposed), _seen(composed)],
        [_listed(composed)],
    )
    assert (both.added, [gap.path for gap in both.gaps]) == (1, [decomposed.encode()])
    # Nor when neither has the form it holds.
    neither = _compare(
        [_seen("e\u0301\u00e9.epub"), _seen("\u00e9e\u0301.epub")],
        [_listed("\u00e9\u00e9.epub")],
    )
    assert (neither.added, len(neither.gaps)) == (1, 1)
    # Two it holds are both of two on disk, whatever form each side gives.
    pairs = _compare(
        [_seen("e\u0301\u00e9.epub"), _seen("\u00e9e\u0301.epub")],
        [_listed("e\u0301e\u0301.epub", "\u00e9\u00e9.epub")],
    )
    assert (pairs.added, pairs.gaps) == (2, ())
    # The folder of an item in either form still covers the file.
    for folder in ("Cafe\u0301", "Caf\u00e9"):
        for file in (decomposed, composed):
            held = _compare([_seen(file)], items=[_item(folder, known=False)])
            assert held.unknown == 1


@pytest.mark.parametrize(
    ("path", "audiobooks_only", "reason"),
    [
        (b"A/B.epub", False, "not_added"),
        (b"A/B.epub", True, "audiobooks_only"),
        (b"A/B.m4b", True, "not_added"),
        (b"A/B.azw", True, "format_not_read"),
        (b"A/B\xff.azw", True, "name_unreadable"),
        (b"A\xff/B.epub", False, "name_unreadable"),
    ],
    ids=["ebook", "ebook_refused", "audio", "format", "name", "folder_name"],
)
def test_a_gap_states_its_first_reason(
    path: bytes, audiobooks_only: bool, reason: str
) -> None:
    (gap,) = _compare([_seen(path)], audiobooks_only=audiobooks_only).gaps
    assert gap.reason == reason


def test_an_extra_file_is_a_gap_unless_an_item_holds_it_as_its_own() -> None:
    extra = ListedFile(b"/books/A/2.epub", 10, "First")
    files = [_seen("A/1.epub"), _seen("A/2.epub")]

    alone = _compare(files, [[*_listed("A/1.epub"), extra]], [_item("A")])
    assert alone == Comparison(
        2, 0, 0, (Gap(b"A/2.epub", 10, "several_in_item", "First"),)
    )
    # It needs no walk, and a second library may hold the file on its own.
    assert _compare([], [[extra]]).gaps == alone.gaps
    assert _compare(files, [[extra], _listed("A/1.epub", "A/2.epub")]).gaps == ()


def test_the_recorded_tree_leaves_only_what_audiobookshelf_did_not_add() -> None:
    listed = [
        path.encode() for item in RECORDED["items"] for path, *_ in item["libraryFiles"]
    ]
    files = [
        _seen(name, size=size)
        for name, size in RECORDED["planted"]
        # What a walk leaves out: a hidden folder and an `.ignore` one.
        if file_kind(os.path.basename(name)) is not None
        and not name.startswith((".hidden/", "Ignored/"))
    ]

    result = compare(
        sorted(files, key=lambda seen: seen.file.path),
        [[ListedFile(path, None) for path in sorted(set(listed))]],
        [_item(item["path"].removeprefix("/books/")) for item in RECORDED["items"]],
        service_path="/books",
        read_at=_READ,
        audiobooks_only=False,
        still_there=lambda _: True,
    )

    assert [(gap.path, gap.reason) for gap in result.gaps] == [
        (b"Bad/N\xff/B\xff.epub", "name_unreadable"),
        (b"Kfx/K/K.kfx", "format_not_read"),
        (b"Unsupported/Fb2/Fb2.fb2", "format_not_read"),
    ]
    assert result.added + len(result.gaps) == len(files)
