"""Same-file evidence from a real folder, recorded-shape library answers and
the real stores, to the Duplicates read (#1344, ADR-0121 as amended).

The tree holds copies across works, inside one work, not added, hard-linked,
of one size but different, alike at both ends but not in the middle, and an
audiobook with a folder of the same tracks. Every name is made up.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.evidence_extractors import mount_hash
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.batch import catalogue_fingerprint
from mechanical_librarian.application.duplicate_works import DuplicateWorks
from mechanical_librarian.domain.same_file import END_SAMPLE
from mechanical_librarian.domain.work_identity_levels import WorkIdentityLevel
from tests.support.file_census import MountedLibrary
from tests.support.listed_files import SERVICE, item_detail

_ENDS = b"e" * END_SAMPLE
_CONTENT = {
    # Two works of one title, and a work of the same size with other bytes.
    "Alpha/Alpha.epub": b"a" * 100,
    "Beta/Beta.epub": b"a" * 100,
    "Zeta/Zeta.epub": b"z" * 100,
    # A work of two files of one format, both the same book.
    "Gamma/Gamma.epub": b"g" * 120,
    "Gamma/Gamma (1).epub": b"g" * 120,
    # A work and a copy Audiobookshelf has not added.
    "Delta/Delta.epub": b"d" * 140,
    "Loose/Delta copy.epub": b"d" * 140,
    # A work alone in its size.
    "Solo/Solo.epub": b"s" * 777,
    # Two works of one title, alike at both ends only.
    "Eta/Eta.epub": _ENDS + b"1" * 10 + _ENDS,
    "Theta/Theta.epub": _ENDS + b"2" * 10 + _ENDS,
    # An audiobook, a folder of its tracks under other names, and a folder of
    # one of them.
    "Iota/01.mp3": b"p" * 160,
    "Iota/02.mp3": b"q" * 180,
    "Loose Audio/Iota/b.mp3": b"q" * 180,
    "Loose Audio/Iota/a.mp3": b"p" * 160,
    "Partial/z.mp3": b"p" * 160,
}
_WORKS = {
    "Alpha": ("Alpha", ["Alpha.epub"]),
    "Beta": ("Alpha", ["Beta.epub"]),
    "Zeta": ("Zeta", ["Zeta.epub"]),
    "Gamma": ("Gamma", ["Gamma.epub", "Gamma (1).epub"]),
    "Delta": ("Delta", ["Delta.epub"]),
    "Epsilon": ("Epsilon", ["Epsilon.epub"]),
    "Solo": ("Solo", ["Solo.epub"]),
    "Eta": ("Eta", ["Eta.epub"]),
    "Theta": ("Eta", ["Theta.epub"]),
}


@pytest.fixture
def mounted(tmp_path: Path) -> MountedLibrary:
    mounted = MountedLibrary(tmp_path, hashing=True)
    for name, data in _CONTENT.items():
        path = mounted.mount / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    # One stored file reached by two paths: a work's, and one not added.
    (mounted.mount / "Epsilon").mkdir()
    (mounted.mount / "Epsilon/Epsilon.epub").write_bytes(b"w" * 333)
    (mounted.mount / "Spare").mkdir()
    os.link(
        mounted.mount / "Epsilon/Epsilon.epub", mounted.mount / "Spare/Epsilon.epub"
    )
    details: dict[str, dict[str, Any]] = {}
    for item, (title, names) in _WORKS.items():
        folder = f"{SERVICE}/{item}"
        files = [
            (f"{folder}/{name}", (mounted.mount / item / name).stat().st_size)
            for name in names
        ]
        details[item] = item_detail(item, folder, files, title=title, ebook=files[0][0])
    folder = f"{SERVICE}/Iota"
    tracks = [
        (f"{folder}/{name}", 160 + 20 * i)
        for i, name in enumerate(("01.mp3", "02.mp3"))
    ]
    details["Iota"] = item_detail(
        "Iota", folder, tracks, title="Iota", audio=tuple(name for name, _ in tracks)
    )
    mounted.details = details
    return mounted


@pytest.fixture
def repository(mounted: MountedLibrary) -> Iterator[SQLiteMetadataReportRepository]:
    store = open_repository(mounted.data / "application.sqlite3", cross_thread=True)
    try:
        yield store
    finally:
        store.close()


def _read(
    mounted: MountedLibrary, repository: SQLiteMetadataReportRepository
) -> dict[str, Any]:
    repository.bind_library_catalogue(
        mounted.catalogue, catalogue_fingerprint(mounted.configuration)
    )
    works = DuplicateWorks(repository, {"books": SERVICE}, mounted.census.same_files)
    return cast("dict[str, Any]", works.read(WorkIdentityLevel.TITLE_AND_CREATOR, {}))


def _groups(body: dict[str, Any]) -> dict[str, list[tuple[str, str, bool]]]:
    return {
        group["title"]: [
            (member["placement"], member["path"], member["link_to"] is not None)
            for member in group["members"]
        ]
        for group in body["groups"]
    }


def test_each_kind_of_copy_reaches_duplicates_from_a_real_tree(
    mounted: MountedLibrary,
    repository: SQLiteMetadataReportRepository,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    opened: list[tuple[str, int]] = []
    open_ = os.open

    def watched(path: Any, flags: int, *args: Any, **options: Any) -> int:
        if (
            options.get("dir_fd") is not None
            and not flags & os.O_DIRECTORY
            and not os.fsdecode(path).endswith((".sqlite", ".sqlite3"))
        ):
            opened.append((os.fsdecode(path), flags))
        return open_(path, flags, *args, **options)

    monkeypatch.setattr(os, "open", watched)
    monkeypatch.setattr(os, "supports_dir_fd", os.supports_dir_fd | {watched})
    reads: list[tuple[bytes, str]] = []
    real = mount_hash.hash_census_file

    def counted(container_path: str, file: Any, **options: Any) -> str:
        reads.append((file.path, options["part"]))
        return real(container_path, file, **options)

    monkeypatch.setattr("tests.support.file_census.hash_census_file", counted)
    mounted.census = mounted.build()
    mounted.settle()

    # Only files whose size another stored file shares were opened, each
    # read-only; a work alone in its size and the link's two paths were not.
    assert {name for name, _ in opened} == {
        "Alpha.epub", "Beta.epub", "Zeta.epub", "Gamma.epub", "Gamma (1).epub",
        "Delta.epub", "Delta copy.epub", "Eta.epub", "Theta.epub",
        "01.mp3", "02.mp3", "a.mp3", "b.mp3", "z.mp3",
    }  # fmt: skip
    assert all(
        not flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT) for _, flags in opened
    )
    # The two large files were sampled, then read whole as their samples tie.
    assert sorted(
        part for path, part in reads if path in {b"Eta/Eta.epub", b"Theta/Theta.epub"}
    ) == ["ends", "ends", "full", "full"]

    body = _read(mounted, repository)
    groups = _groups(body)
    # Two works of one file.
    assert groups["Alpha"] == [
        ("item", f"{SERVICE}/Alpha", False),
        ("item", f"{SERVICE}/Beta", False),
    ]
    alpha = next(g for g in body["groups"] if g["title"] == "Alpha")
    assert (alpha["tier"], alpha["reason"]) == ("same_file", "identical_none")
    # A second copy inside the work; the folder of several books is never
    # offered, only its main file.
    assert groups["Gamma"] == [
        ("item", f"{SERVICE}/Gamma/Gamma.epub", False),
        ("inside_item", f"{SERVICE}/Gamma/Gamma (1).epub", False),
    ]
    # A copy Audiobookshelf has not added.
    assert groups["Delta"] == [
        ("item", f"{SERVICE}/Delta", False),
        ("not_added", f"{SERVICE}/Loose/Delta copy.epub", False),
    ]
    # A link is one stored file: never read, and removing it frees nothing.
    assert groups["Epsilon"] == [
        ("item", f"{SERVICE}/Epsilon", True),
        ("not_added", f"{SERVICE}/Spare/Epsilon.epub", True),
    ]
    # Alike at both ends only: the same work, never the same file.
    eta = next(g for g in body["groups"] if g["title"] == "Eta")
    assert eta["tier"] != "same_file"
    assert [m["placement"] for m in eta["members"]] == ["item", "item"]
    # The audiobook's tracks, under other names in a folder of their own.
    assert groups["Iota"] == [
        ("item", f"{SERVICE}/Iota", False),
        ("not_added", f"{SERVICE}/Loose Audio/Iota", False),
    ]
    iota = next(g for g in body["groups"] if g["title"] == "Iota")
    assert (iota["reason"], iota["members"][1]["tracks"]) == ("only_item", 2)
    # Same size, other bytes; and a work alone in its size.
    assert "Zeta" not in groups and "Solo" not in groups

    # No digest is shown or logged.
    digests = {hashlib.sha256(data).hexdigest() for data in _CONTENT.values()}
    printed = capsys.readouterr()
    text = json.dumps(body) + printed.out + printed.err
    assert not any(digest in text for digest in digests)
    assert '"outcome":"hashed"' in printed.err


def test_a_second_check_the_same_day_reads_nothing_again(
    mounted: MountedLibrary, monkeypatch: pytest.MonkeyPatch
) -> None:
    mounted.settle()
    monkeypatch.setattr(
        "tests.support.file_census.hash_census_file",
        lambda *_, **__: pytest.fail("read again the same day"),
    )
    mounted.census = mounted.build()
    mounted.now += 3_600
    mounted.census.check()
    # A day after the last run, every file is still as it was read.
    mounted.now += 86_400
    mounted.census.check()


def _two_of_one_title(
    tmp_path: Path, names: tuple[str, str] = ("Alpha", "Beta")
) -> MountedLibrary:
    """Two works of one title holding the same bytes, and nothing else."""
    mounted = MountedLibrary(tmp_path, hashing=True)
    details: dict[str, dict[str, Any]] = {}
    for name in names:
        path = mounted.mount / name / f"{name}.epub"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"a" * 100)
        folder = f"{SERVICE}/{name}"
        files = [(f"{folder}/{name}.epub", 100)]
        details[name] = item_detail(
            name, folder, files, title="Alpha", ebook=files[0][0]
        )
    mounted.details = details
    return mounted


def _tier(mounted: MountedLibrary) -> str:
    repository = open_repository(
        mounted.data / "application.sqlite3", cross_thread=True
    )
    try:
        (group,) = _read(mounted, repository)["groups"]
        return cast("str", group["tier"])
    finally:
        repository.close()


def _next_day(mounted: MountedLibrary) -> None:
    mounted.now += 86_400 + 60
    mounted.scan()
    mounted.census.check()
    mounted.now += 3_600
    mounted.scan()
    mounted.census.check()


def test_a_mount_away_during_a_run_is_read_again_the_next_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mounted = _two_of_one_title(tmp_path)
    away = {"now": True}
    real = mount_hash.hash_census_file

    def flaky(container_path: str, file: Any, **options: Any) -> str:
        if away["now"]:
            # The mount goes away between the walk and the read.
            return real(container_path + "-gone", file, **options)
        return real(container_path, file, **options)

    monkeypatch.setattr("tests.support.file_census.hash_census_file", flaky)
    mounted.census = mounted.build()
    mounted.settle()
    assert _tier(mounted) == "same_work"
    away["now"] = False
    _next_day(mounted)
    assert _tier(mounted) == "same_file"


def test_a_mount_whose_walk_failed_is_left_out_until_it_is_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mounted = _two_of_one_title(tmp_path)
    opened: list[bytes] = []
    failing = {"now": True}
    real = mount_hash.hash_census_file

    def spy(container_path: str, file: Any, **options: Any) -> str:
        opened.append(file.path)
        if failing["now"]:
            return real(container_path + "-gone", file, **options)
        return real(container_path, file, **options)

    monkeypatch.setattr("tests.support.file_census.hash_census_file", spy)
    mounted.census = mounted.build()
    mounted.settle()
    # The first day's reads fail, so both files wait to be tried again.
    assert len(opened) == 2
    assert _tier(mounted) == "same_work"
    failing["now"] = False
    # A day later the mount is away when it is walked: its last walk failed,
    # so nothing an earlier walk saw is opened.
    hidden = mounted.mount.with_name("hidden")
    mounted.mount.rename(hidden)
    opened.clear()
    _next_day(mounted)
    assert opened == []
    hidden.rename(mounted.mount)
    _next_day(mounted)
    assert len(opened) == 2
    assert _tier(mounted) == "same_file"


def test_a_digest_counts_only_while_the_catalogue_states_the_size_hashed(
    tmp_path: Path,
) -> None:
    mounted = _two_of_one_title(tmp_path)
    mounted.settle()
    assert _tier(mounted) == "same_file"
    # Audiobookshelf states another size for one work's file than was hashed:
    # the file was replaced since, and the digest does not hold for it.
    folder = f"{SERVICE}/Beta"
    mounted.details["Beta"] = item_detail(
        "Beta",
        folder,
        [(f"{folder}/Beta.epub", 999)],
        title="Alpha",
        ebook=f"{folder}/Beta.epub",
    )
    mounted.details["Beta"]["updatedAt"] = 2
    mounted.now += 600
    mounted.scan()
    assert _tier(mounted) == "same_work"


def test_a_name_in_another_unicode_form_pairs_as_the_census_pairs_it(
    tmp_path: Path,
) -> None:
    # The mount gives the decomposed form; Audiobookshelf holds the composed.
    mounted = _two_of_one_title(tmp_path, ("Ame\u0301lie", "Beta"))
    composed = "Am\u00e9lie"
    folder = f"{SERVICE}/{composed}"
    files = [(f"{folder}/{composed}.epub", 100)]
    mounted.details = {
        composed: item_detail(
            composed, folder, files, title="Alpha", ebook=files[0][0]
        ),
        "Beta": mounted.details["Beta"],
    }
    mounted.settle()
    assert _tier(mounted) == "same_file"


def test_an_item_of_several_books_with_no_main_file_is_counted_apart(
    tmp_path: Path,
) -> None:
    mounted = MountedLibrary(tmp_path, hashing=True)
    # A Kobo book with a second one beside it, and the book in two other
    # files of one format.
    pile = {
        "Pile/A.kepub.epub": b"a" * 10,
        "Pile/C.kepub.epub": b"c" * 13,
        "Pile/B.epub": b"b" * 11,
        "Pile/D.epub": b"d" * 14,
    }
    for name, data in {**pile, "Solo/S.epub": b"s" * 12}.items():
        path = mounted.mount / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    mounted.details = {
        "Pile": item_detail(
            "Pile",
            f"{SERVICE}/Pile",
            [(f"{SERVICE}/{name}", len(data)) for name, data in pile.items()],
            title="Pile",
            ebook=f"{SERVICE}/Pile/A.kepub.epub",
        ),
        "Solo": item_detail(
            "Solo",
            f"{SERVICE}/Solo",
            [(f"{SERVICE}/Solo/S.epub", 12)],
            title="Solo",
            ebook=f"{SERVICE}/Solo/S.epub",
        ),
    }
    mounted.settle()
    repository = open_repository(
        mounted.data / "application.sqlite3", cross_thread=True
    )
    # Its main file, A, is the one file of its extras' format, so it is
    # compared at that path. Once the catalogue lists no such file, no file
    # is its main file and it is counted apart.
    try:
        body = _read(mounted, repository)
    finally:
        repository.close()
    assert (body["left_out"], body["no_main_file"]) == (0, 0)
    with sqlite3.connect(mounted.catalogue) as catalogue:
        catalogue.execute(
            "DELETE FROM catalogue_item_files WHERE path LIKE '%A.kepub.epub'"
        )
    catalogue.close()
    repository = open_repository(
        mounted.data / "application.sqlite3", cross_thread=True
    )
    try:
        body = _read(mounted, repository)
    finally:
        repository.close()
    assert (body["left_out"], body["no_main_file"]) == (0, 1)
    # Nothing ties in size, so the day's comparison is done with nothing to read.
    assert (body["comparison"], body["unread_files"]) == ("finished", 0)


def test_the_main_file_of_a_kobo_book_of_several_is_its_kobo_file(
    tmp_path: Path,
) -> None:
    """A Kobo epub is a format of its own: the main file of a work that holds
    two Kobo books and a plain epub is its Kobo file, never the epub."""
    mounted = MountedLibrary(tmp_path, hashing=True)
    pile = {
        "Pile/A.kepub.epub": b"a" * 10,
        "Pile/C.kepub.epub": b"c" * 13,
        "Pile/B.epub": b"b" * 11,
    }
    for name, data in {**pile, "Other/A.kepub.epub": b"a" * 10}.items():
        path = mounted.mount / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    mounted.details = {
        "Pile": item_detail(
            "Pile",
            f"{SERVICE}/Pile",
            [(f"{SERVICE}/{name}", len(data)) for name, data in pile.items()],
            title="Pile",
            ebook=f"{SERVICE}/Pile/A.kepub.epub",
        ),
        "Other": item_detail(
            "Other",
            f"{SERVICE}/Other",
            [(f"{SERVICE}/Other/A.kepub.epub", 10)],
            title="Pile",
            ebook=f"{SERVICE}/Other/A.kepub.epub",
        ),
    }
    mounted.settle()
    repository = open_repository(
        mounted.data / "application.sqlite3", cross_thread=True
    )
    try:
        body = _read(mounted, repository)
    finally:
        repository.close()
    (group,) = body["groups"]
    assert group["tier"] == "same_file"
    assert sorted(member["path"] for member in group["members"]) == [
        f"{SERVICE}/Other",
        f"{SERVICE}/Pile/A.kepub.epub",
    ]
