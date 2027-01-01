"""The bounded walk of a media mount: folders opened, files never (#1344)."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.evidence_extractors import mount_walk
from mechanical_librarian.adapters.evidence_extractors.mount_walk import (
    still_there,
    walk_mount,
)
from mechanical_librarian.application.file_census import (
    MountUnavailableError,
    WalkOutcome,
)
from mechanical_librarian.domain.file_census import CensusFile
from tests.support.listed_files import plant


@pytest.fixture(autouse=True)
def _no_descriptor_left_open() -> Iterator[None]:
    before = len(os.listdir("/proc/self/fd"))
    yield
    assert len(os.listdir("/proc/self/fd")) == before


def _walk(
    root: Path, *, stopped: Callable[[], bool] = lambda: False, **clock: Any
) -> tuple[WalkOutcome | None, list[CensusFile]]:
    files: list[CensusFile] = []
    outcome = walk_mount(str(root), keep=files.extend, stopped=stopped, **clock)
    return outcome, sorted(files, key=lambda file: file.path)


def _tree(root: Path, *names: str) -> Path:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic")
    return root


def test_the_recorded_tree_gives_its_book_files_and_no_litter(tmp_path: Path) -> None:
    plant(tmp_path)
    _tree(
        tmp_path,
        "._Loose.epub",
        "Author A/@eaDir/Single.epub/SYNOINDEX.epub",
        ".Trash/Old.epub",
        ".ignore",
    )

    outcome, files = _walk(tmp_path)

    names = [file.path for file in files]
    # The root's own `.ignore` hides nothing; the folder's hides the folder.
    assert outcome == WalkOutcome("complete", None, 41, 2, 1, 0)
    assert b"Bad/N\xff/B\xff.epub" in names and b"Loose.m4b" in names
    assert not [
        name
        for name in names
        if name.startswith((b".", b"Ignored/", b"Links/S", b"LinkedDir"))
        or b"@eaDir" in name
        or b"/." in name
        or name.endswith((b".part", b".docx", b".txt"))
    ]


def test_a_file_is_measured_without_being_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tree(tmp_path, "A/B/Book.epub", "Loose.epub")
    os.mkfifo(tmp_path / "Pipe.epub")
    opened: list[int] = []
    real = os.open

    def spy(name: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        opened.append(flags)
        return real(name, flags, *args, **kwargs)

    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("a file was opened")

    monkeypatch.setattr(os, "open", spy)
    monkeypatch.setattr("builtins.open", refuse)
    monkeypatch.setattr("io.open", refuse)

    outcome, files = _walk(tmp_path)

    assert outcome is not None and outcome.files == 2
    held = os.lstat(tmp_path / "A/B/Book.epub")
    assert files[0] == CensusFile(
        b"A/B/Book.epub", 9, held.st_mtime_ns, held.st_dev, held.st_ino
    )
    assert len(opened) == 3
    folder = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    assert all(flags & folder == folder and not flags & 3 for flags in opened)


def test_a_folder_swapped_for_a_link_during_the_walk_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _tree(tmp_path / "mount", "A/Book.epub")
    outside = _tree(tmp_path / "outside", "Private.epub")
    real = mount_walk._open_folder

    def swap(name: Any, parent: int | None = None) -> int:
        if name == b"A":
            (root / "A").rename(tmp_path / "moved")
            (root / "A").symlink_to(outside)
        return real(name, parent)

    monkeypatch.setattr(mount_walk, "_open_folder", swap)

    assert _walk(root) == (WalkOutcome("partial", None, 0, 0, 0, 1), [])


def test_a_mount_that_is_a_link_or_missing_or_a_file_fails(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to("real")
    (tmp_path / "file").touch()

    for name in ("link", "missing", "file"):
        assert _walk(tmp_path / name) == (
            WalkOutcome("failed", "unreadable_root"),
            [],
        )


def test_a_folder_that_cannot_be_read_is_counted_and_the_walk_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _tree(tmp_path, "A/A.epub", "B/B.epub", "C/C.epub", "Gone/G.epub")
    real = mount_walk._open_folder

    def faulty(name: Any, parent: int | None = None) -> int:
        if name == b"A":
            raise PermissionError(13, "synthetic", "A")
        if name == b"Gone":
            raise FileNotFoundError(2, "synthetic", "Gone")
        return real(name, parent)

    real_lstat = mount_walk._lstat

    def broken(parent: int, name: bytes) -> os.stat_result:
        if name == b"C.epub":
            raise OSError(5, "synthetic", "C.epub")
        return real_lstat(parent, name)

    monkeypatch.setattr(mount_walk, "_open_folder", faulty)
    monkeypatch.setattr(mount_walk, "_lstat", broken)

    outcome, files = _walk(tmp_path)

    assert outcome == WalkOutcome("partial", None, 1, 0, 0, 2)
    assert [file.path for file in files] == [b"B/B.epub"]


@pytest.mark.parametrize(
    ("limit", "value", "reason", "files"),
    [
        ("MAX_ENTRIES", 5, "entries", None),
        ("MAX_FOLDERS", 2, "folders", None),
        ("MAX_FILES", 2, "files", 2),
        ("MAX_KEPT_PATH_BYTES", 30, "files", None),
        ("MAX_FOLDER_ENTRIES", 2, "folder_entries", 1),
        ("MAX_DEPTH", 1, "depth", 3),
        ("MAX_PATH_BYTES", 8, "depth", 3),
    ],
    ids=["entries", "folders", "files", "paths", "folder_entries", "depth", "path"],
)
def test_each_limit_ends_or_narrows_the_walk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit: str,
    value: int,
    reason: str,
    files: int | None,
) -> None:
    _tree(tmp_path, "A/1.epub", "A/2.epub", "A/3.epub", "B/C/Deep.epub")
    monkeypatch.setattr(mount_walk, limit, value)

    outcome, kept = _walk(tmp_path)

    assert outcome is not None
    assert (outcome.state, outcome.stopped_by) == ("partial", reason)
    assert len(kept) == outcome.files
    if files is not None:
        assert outcome.files == files


def test_a_walk_that_takes_too_long_says_so(tmp_path: Path) -> None:
    _tree(tmp_path, "A/1.epub")
    ticks = iter([0.0, 0.0, mount_walk.MAX_SECONDS + 1.0])

    outcome, _ = _walk(tmp_path, monotonic=lambda: next(ticks))

    assert outcome is not None and outcome.stopped_by == "time"


def test_a_stopped_walk_ends_within_one_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mount_walk, "_BATCH", 4)
    _tree(tmp_path, *(f"{n:02}.epub" for n in range(40)))
    asked = 0

    def stopped() -> bool:
        nonlocal asked
        asked += 1
        return asked > 2

    outcome, files = _walk(tmp_path, stopped=stopped)

    assert outcome is None
    assert len(files) <= 4


def test_only_an_unchanged_file_is_still_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _tree(tmp_path / "mount", *(f"{n}/B.epub" for n in "ABCDE"))
    _, files = _walk(root)
    (root / "B/B.epub").unlink()
    (root / "C/B.epub").write_bytes(b"changed")
    (root / "D").rename(tmp_path / "elsewhere")
    (root / "D").symlink_to(tmp_path / "elsewhere")
    (root / "E").rename(tmp_path / "moved")

    assert [still_there(str(root), file) for file in files] == [
        True,
        *[False] * 4,
    ]
    with pytest.raises(MountUnavailableError):
        still_there(str(tmp_path / "unmounted"), files[0])

    def broken(*_: object) -> os.stat_result:
        raise OSError(5, "synthetic", "A/B.epub")

    monkeypatch.setattr(mount_walk, "_lstat", broken)
    with pytest.raises(MountUnavailableError) as raised:
        still_there(str(root), files[0])
    assert str(raised.value) == "" and raised.value.__suppress_context__


def test_a_time_past_what_the_store_holds_is_kept_at_its_limit() -> None:
    value = SimpleNamespace(st_size=1, st_mtime_ns=2**70, st_dev=2**63, st_ino=1)

    kept = mount_walk._census_file(b"A", cast(os.stat_result, value))

    assert (kept.mtime_ns, kept.device) == (2**63 - 1, 2**63)
