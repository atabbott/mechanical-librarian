"""Which files on a mount are books, and which of them Audiobookshelf's own
item lists leave out (#1344).

Nothing here opens, reads or changes a file. The rules follow Audiobookshelf
3.0.1 and 2.39.0, so a file it never adds by design is not reported as missing.
"""

from __future__ import annotations

import heapq
import posixpath
import unicodedata
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass, field
from itertools import groupby
from operator import itemgetter
from typing import Final, Literal

FileKind = Literal["audio", "ebook", "unread"]
GapReason = Literal[
    "several_in_item",
    "name_unreadable",
    "format_not_read",
    "audiobooks_only",
    "not_added",
]

_AUDIO: Final = frozenset(
    "m4b mp3 m4a flac opus ogg oga mp4 aac wma aiff aif wav webm webma mka awb "
    "caf mpg mpeg".split()
)
_EBOOK: Final = frozenset("epub pdf mobi azw3 cbr cbz".split())
# Book formats Audiobookshelf does not read. Text and office formats are left
# out: beside books they are mostly notes.
_UNREAD: Final = frozenset("azw kfx fb2 lit prc pdb djvu cb7 cbt aa aax aaxc".split())

# How long a file must have been on disk before a read of Audiobookshelf's
# lists for its absence from them to mean anything: Audiobookshelf's own scan
# has to reach it first.
GRACE_SECONDS: Final = 3600


def file_kind(name: str) -> FileKind | None:
    """What a file name says it holds; None for anything not a book.

    Audiobookshelf skips a name that starts with a dot or holds `@eaDir`. The
    unfinished downloads it also skips end in no book extension.
    """
    if skipped_name(name):
        return None
    extension = file_extension(name)
    if extension in _AUDIO:
        return "audio"
    if extension in _EBOOK:
        return "ebook"
    return "unread" if extension in _UNREAD else None


def skipped_name(name: str) -> bool:
    """Whether Audiobookshelf skips a file or folder of this name."""
    return name.startswith(".") or "@eaDir" in name


def file_extension(path: str) -> str:
    return posixpath.splitext(path)[1][1:].lower()


def extra_files(paths: Collection[str], main: str) -> frozenset[str]:
    """The files of one item that look like other books than its main ebook.

    One book in several formats is one book, so only another file of the main
    file's own format counts, and none does when the main file is not listed.
    Audiobookshelf lists a path again when a linked folder reaches it, so each
    path counts once.
    """
    if main not in paths:
        return frozenset()
    form = _book_format(main)
    return frozenset(
        path for path in paths if path != main and _book_format(path) == form
    )


def main_among(files: Iterable[tuple[str, bool]]) -> str | None:
    """The main ebook of an item whose extras are marked, as `extra_files`
    marks them: the one file that is no extra and of the extras' own format,
    a Kobo epub's included. None when not exactly one is."""
    listed = list(files)
    forms = {_book_format(path) for path, extra in listed if extra}
    found = {
        path for path, extra in listed if not extra and _book_format(path) in forms
    }
    return next(iter(found)) if len(found) == 1 else None


def _book_format(path: str) -> str:
    """The extension, but a Kobo epub is a format of its own."""
    if path.lower().endswith(".kepub.epub"):
        return "kepub"
    return file_extension(path)


@dataclass(frozen=True, slots=True)
class CensusFile:
    """One book file a walk saw. `path` is relative to the mount."""

    path: bytes
    size: int
    mtime_ns: int
    device: int
    inode: int
    # The inode of the folder that names it. Two paths of one stored file with
    # the same folder and name are one file seen two ways, never two links.
    folder: int | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class SeenFile:
    """A walked file, and when a walk first saw it as it is now."""

    file: CensusFile
    seen_at: int


@dataclass(frozen=True, slots=True)
class ListedFile:
    """One file Audiobookshelf lists under an item, by its service path."""

    path: bytes
    size: int | None
    # Another book in the item's folder (`extra_files`), with the item's title.
    extra_in: str | None = None


@dataclass(frozen=True, slots=True)
class ListedItem:
    """One item's folder, or its file for an item that is one file."""

    path: str
    files_known: bool
    read_at: int


@dataclass(frozen=True, slots=True)
class Gap:
    """One file for the owner to check. `path` is relative to the mount."""

    path: bytes
    size: int | None
    reason: GapReason
    item_title: str | None = None


@dataclass(frozen=True, slots=True)
class Comparison:
    added: int
    recent: int
    unknown: int
    # In path order.
    gaps: tuple[Gap, ...]


def compare(
    files: Iterable[SeenFile],
    listed: Iterable[Iterable[ListedFile]],
    items: Iterable[ListedItem],
    *,
    service_path: str,
    read_at: int,
    audiobooks_only: bool,
    still_there: Callable[[CensusFile], bool],
) -> Comparison:
    """Compare one mount's walked files with Audiobookshelf's own lists.

    `files` and each of `listed` come in path order, so neither is held in
    memory. A file no list holds is unknown while an item around it has no
    known list, and recent until every read that could have listed it began an
    hour after the file was first seen: `read_at`, the oldest read of a library,
    and an item's own read for a file in its folder. Any other is a gap, once
    `still_there` finds it unchanged. That is asked only when `files` and
    `listed` are read to their end, so no store is held while a mount is slow
    to answer.
    """
    root = service_path.rstrip("/").encode() + b"/"
    covers: dict[bytes, tuple[bool, int]] = {}
    for item in items:
        key = _composed(item.path.encode())
        known, oldest = covers.get(key, (True, item.read_at))
        covers[key] = (known and item.files_known, min(oldest, item.read_at))
    added = 0
    gaps: list[Gap] = []
    unlisted: list[SeenFile] = []
    # A mount can return a name in another Unicode form than Audiobookshelf
    # holds, so what is left on both sides once every exact match is made is
    # matched again composed, one for one.
    other_forms: Counter[bytes] = Counter()
    recent = unknown = 0
    absent: list[CensusFile] = []

    def settle(seen: SeenFile) -> None:
        nonlocal recent, unknown
        path = root + seen.file.path
        around = [covers[key] for key in _ancestors(_composed(path)) if key in covers]
        if not all(known for known, _ in around):
            unknown += 1
        elif min([read_at, *(at for _, at in around)]) < seen.seen_at + GRACE_SECONDS:
            recent += 1
        else:
            absent.append(seen.file)

    merged: Iterator[tuple[bytes, SeenFile | ListedFile]] = heapq.merge(
        ((root + seen.file.path, seen) for seen in files),
        *(((held.path, held) for held in one) for one in listed),
        key=itemgetter(0),
    )
    for path, group in groupby(merged, key=itemgetter(0)):
        seen: SeenFile | None = None
        held: ListedFile | None = None
        for _, value in group:
            if isinstance(value, SeenFile):
                seen = value
            elif held is None or value.extra_in is None:
                held = value
        if held is not None and held.extra_in is not None:
            gaps.append(
                Gap(path[len(root) :], held.size, "several_in_item", held.extra_in)
            )
        if seen is None:
            if not path.isascii():
                other_forms[_composed(path)] += 1
        elif held is not None:
            added += 1
        elif path.isascii():
            settle(seen)
        else:
            unlisted.append(seen)
    for seen in unlisted:
        form = _composed(root + seen.file.path)
        if other_forms[form]:
            other_forms[form] -= 1
            added += 1
        else:
            settle(seen)
    gaps.extend(
        Gap(file.path, file.size, _reason(file.path, audiobooks_only))
        for file in absent
        if still_there(file)
    )
    gaps.sort(key=lambda gap: gap.path)
    return Comparison(added, recent, unknown, tuple(gaps))


def _reason(path: bytes, audiobooks_only: bool) -> GapReason:
    try:
        kind = file_kind(posixpath.basename(path.decode()))
    except UnicodeDecodeError:
        # Audiobookshelf drops a file below such a folder too.
        return "name_unreadable"
    if kind == "unread":
        return "format_not_read"
    return "audiobooks_only" if kind == "ebook" and audiobooks_only else "not_added"


def _composed(path: bytes) -> bytes:
    """`path` in composed Unicode form; one that is not UTF-8 stays as it is."""
    try:
        return unicodedata.normalize("NFC", path.decode()).encode()
    except UnicodeDecodeError:
        return path


def _ancestors(path: bytes) -> Iterator[bytes]:
    """`path`, then each folder around it up to the empty root."""
    while path:
        yield path
        path = path.rpartition(b"/")[0]
    yield path


__all__ = [
    "GRACE_SECONDS",
    "main_among",
    "CensusFile",
    "Comparison",
    "FileKind",
    "Gap",
    "GapReason",
    "ListedFile",
    "ListedItem",
    "SeenFile",
    "compare",
    "extra_files",
    "file_extension",
    "file_kind",
    "skipped_name",
]
