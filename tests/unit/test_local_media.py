"""Characterization of the bounded no-follow sibling listing, and of the
hash of one size-tied file (#1344).

The listing is what finds an audiobook's sidecars, so it walks a directory an
owner controls the contents of. Every case here is about what that directory
can do to the walk: how large it is allowed to get before the walk refuses, and
what it is never allowed to make the walk follow.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from mechanical_librarian.adapters.evidence_extractors.local_media import (
    LocalMediaError,
    LocalMediaLimitError,
    list_local_media_siblings,
)
from mechanical_librarian.adapters.evidence_extractors.mount_hash import (
    hash_census_file,
)
from mechanical_librarian.application.same_file import (
    FileChangedError,
    FileUnreadableError,
    HashStoppedError,
    NameRefusedError,
)
from mechanical_librarian.domain.file_census import CensusFile
from mechanical_librarian.domain.same_file import END_SAMPLE


@pytest.fixture
def mount() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as temporary:
        yield Path(temporary).resolve()


def _fill(folder: Path, count: int) -> None:
    for index in range(count):
        (folder / f"entry-{index:05d}.txt").write_text("x", encoding="utf-8")


@pytest.mark.parametrize("count", (1_023, 1_024))
def test_a_directory_at_or_under_the_bound_lists_every_entry(
    mount: Path, count: int
) -> None:
    """The bound admits a folder holding a multi-file audiobook.

    At 256 the sidecar derivation lost every document beside a 352-track
    recording, because it reads a refused listing as an absent candidate set.
    """
    _fill(mount, count)

    names = list_local_media_siblings(str(mount), "entry-00000.txt")

    assert len(names) == count
    assert names[0] == "entry-00000.txt"


def test_the_entry_past_the_bound_is_where_the_listing_refuses(mount: Path) -> None:
    _fill(mount, 1_025)

    with pytest.raises(LocalMediaLimitError):
        list_local_media_siblings(str(mount), "entry-00000.txt")


def test_the_refusal_is_a_limit_rather_than_an_unavailable_source(
    mount: Path,
) -> None:
    """`LocalMediaError` is an `OSError`, so the two are easy to conflate."""
    _fill(mount, 3)

    with pytest.raises(LocalMediaLimitError):
        list_local_media_siblings(str(mount), "entry-00000.txt", maximum_entries=2)


def test_the_listing_is_sorted_and_the_same_every_time(mount: Path) -> None:
    for name in ("zulu.m4b", "alpha.nfo", "Mike.opf", "book.cue"):
        (mount / name).write_text("x", encoding="utf-8")

    first = list_local_media_siblings(str(mount), "book.cue")
    second = list_local_media_siblings(str(mount), "book.cue")

    assert first == ("Mike.opf", "alpha.nfo", "book.cue", "zulu.m4b")
    assert first == second


def test_a_symlinked_component_is_never_walked(mount: Path) -> None:
    real = mount / "real"
    real.mkdir()
    (real / "book.m4b").write_text("x", encoding="utf-8")
    os.symlink(real, mount / "link")

    with pytest.raises(LocalMediaError):
        list_local_media_siblings(str(mount), "link/book.m4b")


def test_a_symlink_among_the_siblings_is_named_but_not_resolved(mount: Path) -> None:
    (mount / "book.m4b").write_text("x", encoding="utf-8")
    os.symlink(mount / "book.m4b", mount / "shortcut.m4b")

    names = list_local_media_siblings(str(mount), "book.m4b")

    assert names == ("book.m4b", "shortcut.m4b")


def test_a_relative_mount_is_refused_before_anything_is_opened() -> None:
    with pytest.raises(LocalMediaError):
        list_local_media_siblings("relative/mount", "book.m4b")


@pytest.mark.parametrize("maximum", (0, 4_097, "256"))
def test_a_listing_limit_outside_its_range_is_refused(
    mount: Path, maximum: object
) -> None:
    with pytest.raises(LocalMediaError):
        list_local_media_siblings(
            str(mount),
            "book.m4b",
            maximum_entries=maximum,  # type: ignore[arg-type]
        )


# The hash of one size-tied file on a mount (#1344): read-only, a MiB at a
# time, only while it is the file the walk saw, and stopped between chunks.


def _census(mount: Path, name: str) -> CensusFile:
    value = os.lstat(mount / name)
    return CensusFile(
        name.encode(), value.st_size, value.st_mtime_ns, value.st_dev, value.st_ino
    )


def test_a_whole_read_is_the_sha256_of_the_file_read_a_mib_at_a_time(
    mount: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = os.urandom(END_SAMPLE * 2 + 5)
    (mount / "a.epub").write_bytes(data)
    reads: list[int] = []
    flags: list[int] = []
    pread, open_ = os.pread, os.open

    def counted(descriptor: int, length: int, offset: int) -> bytes:
        reads.append(length)
        return pread(descriptor, length, offset)

    def opened(path: str, mode: int, *args: object, **options: object) -> int:
        flags.append(mode)
        return open_(path, mode, *args, **options)  # type: ignore[arg-type]  # reason: passes the caller's own arguments through.

    monkeypatch.setattr(os, "pread", counted)
    monkeypatch.setattr(os, "open", opened)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {opened})
    file = _census(mount, "a.epub")
    value = hash_census_file(str(mount), file, part="full", stopped=lambda: False)
    assert value == hashlib.sha256(data).hexdigest()
    assert max(reads) <= END_SAMPLE and sum(reads) == len(data)
    # Every open, the folder's and the file's, is read-only and follows no link.
    assert flags and all(
        mode & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND) == 0
        and mode & os.O_NOFOLLOW
        for mode in flags
    )


def test_samples_are_the_first_and_last_mib_together(mount: Path) -> None:
    data = os.urandom(END_SAMPLE * 3)
    (mount / "a.m4b").write_bytes(data)
    value = hash_census_file(
        str(mount), _census(mount, "a.m4b"), part="ends", stopped=lambda: False
    )
    assert value == hashlib.sha256(data[:END_SAMPLE] + data[-END_SAMPLE:]).hexdigest()


def test_a_stop_ends_a_read_within_one_chunk(mount: Path) -> None:
    (mount / "a.epub").write_bytes(b"x" * (END_SAMPLE * 4))
    asked: list[int] = []

    def stopped() -> bool:
        asked.append(1)
        return len(asked) > 1

    with pytest.raises(HashStoppedError):
        hash_census_file(
            str(mount), _census(mount, "a.epub"), part="full", stopped=stopped
        )
    assert len(asked) == 2


def test_a_file_changed_since_the_walk_is_not_read(
    mount: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (mount / "a.epub").write_bytes(b"x" * 10)
    file = _census(mount, "a.epub")
    (mount / "a.epub").write_bytes(b"y" * 11)
    monkeypatch.setattr(os, "pread", lambda *_: pytest.fail("read a changed file"))
    with pytest.raises(FileChangedError):
        hash_census_file(str(mount), file, part="full", stopped=lambda: False)


def test_a_file_changed_while_it_is_read_proves_nothing(mount: Path) -> None:
    path = mount / "a.epub"
    path.write_bytes(b"x" * (END_SAMPLE * 2))
    file = _census(mount, "a.epub")

    def touch() -> bool:
        # Same size, so only the identity after the read can tell.
        os.utime(path, ns=(1, 1))
        return False

    with pytest.raises(FileChangedError):
        hash_census_file(str(mount), file, part="full", stopped=touch)


def test_a_rewrite_that_puts_the_modification_time_back_is_still_seen(
    mount: Path,
) -> None:
    path = mount / "a.epub"
    path.write_bytes(b"x" * (END_SAMPLE * 2))
    file = _census(mount, "a.epub")
    # The clock of change times can be coarse, so the rewrite must be later.
    before = path.stat().st_ctime_ns

    def rewrite() -> bool:
        while path.stat().st_ctime_ns == before:
            with path.open("r+b") as opened:
                opened.write(b"y")
            os.utime(path, ns=(file.mtime_ns, file.mtime_ns))
        return False

    with pytest.raises(FileChangedError):
        hash_census_file(str(mount), file, part="full", stopped=rewrite)


def test_a_linked_folder_or_file_is_not_followed(mount: Path) -> None:
    (mount / "real").mkdir()
    (mount / "real" / "a.epub").write_bytes(b"x" * 10)
    (mount / "link").symlink_to(mount / "real")
    (mount / "b.epub").symlink_to(mount / "real" / "a.epub")
    target = _census(mount, "real/a.epub")
    for name in (b"link/a.epub", b"b.epub"):
        with pytest.raises(FileUnreadableError):
            hash_census_file(
                str(mount),
                CensusFile(name, 10, target.mtime_ns, target.device, target.inode),
                part="full",
                stopped=lambda: False,
            )


@pytest.mark.parametrize("name", [b"bad\xff.epub", b"a\\b.epub", b"x" * 1_025])
def test_a_name_local_media_refuses_is_never_opened(
    mount: Path, monkeypatch: pytest.MonkeyPatch, name: bytes
) -> None:
    monkeypatch.setattr(os, "open", lambda *_, **__: pytest.fail("opened"))
    with pytest.raises(NameRefusedError):
        hash_census_file(
            str(mount),
            CensusFile(name, 10, 1, 1, 1),
            part="full",
            stopped=lambda: False,
        )
