"""When the file census walks and compares, and what its page says (#1344)."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest

from mechanical_librarian.adapters.persistence.mount_census import open_mount_census
from mechanical_librarian.application import file_census
from mechanical_librarian.application.catalogue import (
    CatalogueEntry,
    CatalogueError,
    CatalogueStaleError,
    ItemFile,
    LibraryListing,
)
from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    LibraryConfiguration,
    MediaMountConfiguration,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.file_census import (
    FileCensus,
    MountUnavailableError,
    WalkOutcome,
)
from mechanical_librarian.application.metadata_report import MetadataReportError
from mechanical_librarian.domain.file_census import (
    CensusFile,
    Comparison,
    ListedItem,
    compare,
)

_HOUR = 3_600
_DAY = 86_400
_EBOOKS = ("primary", "ebooks")


def _configuration(
    *libraries: tuple[str, str | None],
    service_path: str = "/books",
    others: tuple[MediaMountConfiguration, ...] = (),
) -> ApplicationConfiguration:
    return ApplicationConfiguration(
        (
            TargetConnectionConfiguration(
                "primary", "https://abs.invalid", "/synthetic/primary.secret"
            ),
        ),
        tuple(
            LibraryConfiguration(name, "primary", f"id-{name}", "book", mount, ())
            for name, mount in libraries
        ),
        (*others, MediaMountConfiguration("books", "/media", service_path, True)),
        (),
    )


def _entry(library: str, item: str, path: str | None, **changed: Any) -> CatalogueEntry:
    entry = CatalogueEntry(
        "primary",
        library,
        f"id-{library}",
        item,
        1,
        f"Title {item}",
        ("Ada Example",),
        True,
        False,
        "singular-supported",
        item_path=path,
        read_at=_DAY,
        files_known=True,
    )
    return replace(entry, **changed)


@dataclass
class _Catalogue:
    reads: dict[str, LibraryListing] = field(default_factory=dict)
    lists: dict[str, list[tuple[str, ItemFile]]] = field(default_factory=dict)
    entries: list[CatalogueEntry] = field(default_factory=list)
    failure: Exception | None = None
    opened: int = 0

    def __call__(self) -> _Catalogue:
        self.opened += 1
        if self.failure is not None:
            raise self.failure
        return self

    def read(self, library: str, at: int, revision: int = 1, **changed: Any) -> None:
        listing = LibraryListing(
            "primary", library, at, ("/books",), False, revision, ()
        )
        self.reads[library] = replace(listing, **changed)

    def library_reads(self, _: str) -> tuple[LibraryListing, ...]:
        return tuple(self.reads.values())

    def item_files(self, _: str, library: str) -> Iterator[tuple[str, ItemFile]]:
        yield from sorted(self.lists.get(library, []), key=lambda one: one[1].path)

    def inspect(self, _: str, items: object = None) -> tuple[CatalogueEntry, ...]:
        return tuple(self.entries)

    def close(self) -> None:
        self.opened -= 1


class _Lane:
    """The census over a real store, a fake catalogue and a fake mount."""

    def __init__(
        self, tmp_path: Path, *libraries: tuple[str, str | None], **options: Any
    ) -> None:
        self.path = tmp_path / "mount-census.sqlite"
        self.catalogue = _Catalogue()
        self.now = 10 * _DAY
        self.disk = {b"A/A.epub": 1, b"B/B.epub": 2}
        self.outcome: Callable[[int], WalkOutcome | None] = lambda count: WalkOutcome(
            "complete", None, count
        )
        self.works: dict[tuple[str, str], int] = {}
        self.walks: list[str] = []
        self.rechecked: list[bytes] = []
        self.announced: list[str] = []
        self.during: Callable[[], object] = lambda: None
        self.census = self.build(*(libraries or (("ebooks", "books"),)), **options)

    def build(self, *libraries: tuple[str, str | None], **options: Any) -> FileCensus:
        census = FileCensus(
            _configuration(*libraries, **options),
            open_store=lambda create: open_mount_census(self.path, create=create),
            open_catalogue=self.catalogue,
            walk=self.walk,
            still_there=self.still_there,
            works=lambda: self.works,
            clock=lambda: self.now,
        )
        census.attach_updates(self.announced.append)
        return census

    def files(self) -> list[CensusFile]:
        return [CensusFile(path, size, 1, 1, 1) for path, size in self.disk.items()]

    def walk(
        self,
        container_path: str,
        *,
        keep: Callable[[list[CensusFile]], None],
        stopped: Callable[[], bool],
    ) -> WalkOutcome | None:
        self.walks.append(container_path)
        self.during()
        keep(self.files())
        return None if stopped() else self.outcome(len(self.disk))

    def still_there(self, container_path: str, file: CensusFile) -> bool:
        assert container_path == "/media"
        self.rechecked.append(file.path)
        return file in self.files()

    def page(
        self, page: int = 1, labels: dict[tuple[str, str], str] | None = None
    ) -> dict[str, Any]:
        return self.census.read(labels or {}, page)

    def mount(self) -> dict[str, Any]:
        (mount, *_) = self.page()["mounts"]
        return dict(mount)

    def names(self) -> list[tuple[str, str, str]]:
        return [
            (file["folder"], file["name"], file["reason"])
            for file in self.page()["files"]
        ]


def _listed(*paths: str, extra: bool = False) -> list[tuple[str, ItemFile]]:
    return [(path.split("/")[0], ItemFile(path, 1, extra)) for path in paths]


def _settled(tmp_path: Path) -> _Lane:
    """A mount walked, then read again an hour later with one file not added."""
    lane = _Lane(tmp_path)
    lane.catalogue.lists["ebooks"] = _listed("A/A.epub")
    lane.catalogue.entries = [_entry("ebooks", "A", "A")]
    lane.catalogue.read("ebooks", lane.now - 1)
    assert lane.census.check() == 60
    lane.now += _HOUR
    lane.catalogue.read("ebooks", lane.now)
    assert lane.census.check() == 60
    return lane


def test_nothing_is_walked_or_made_before_the_library_is_read(tmp_path: Path) -> None:
    lane = _Lane(tmp_path)

    assert lane.census.check() == 60
    lane.catalogue.failure = CatalogueStaleError("catalogue requires refresh")
    assert lane.census.check() == 60

    assert (lane.walks, lane.path.exists()) == ([], False)
    lane.works = {_EBOOKS: 7, ("primary", "removed"): 9}
    page = lane.page(labels={_EBOOKS: "Ebooks"})
    assert not lane.path.exists()
    assert page == {
        "schema_version": "review-file-census-v1",
        "page": 1,
        "total": 0,
        "listed": 0,
        "mounts": [
            {
                "key": "m1",
                "libraries": ["Ebooks"],
                "service_path": "/books",
                "state": "waiting",
                "files": None,
                "added": None,
                "works": 7,
                "recent": 0,
                "unknown": 0,
                "links": 0,
                "hidden_folders": 0,
                "unreadable_folders": 0,
                "checked_at": None,
            }
        ],
        "files": [],
    }


def test_a_file_seen_first_is_a_gap_once_a_read_an_hour_later_leaves_it_out(
    tmp_path: Path,
) -> None:
    lane = _Lane(tmp_path)
    lane.catalogue.lists["ebooks"] = _listed("A/A.epub")
    lane.catalogue.entries = [_entry("ebooks", "A", "A")]
    lane.catalogue.read("ebooks", lane.now - 1)
    states: list[str] = []
    lane.during = lambda: states.append(lane.mount()["state"])

    lane.census.check()

    assert states == ["counting"]
    first = lane.mount()
    assert (first["state"], first["files"], first["added"], first["recent"]) == (
        "ready",
        2,
        1,
        1,
    )
    assert first["checked_at"] == lane.now
    assert (lane.names(), lane.rechecked) == ([], [])
    # Told once that counting began, once that it ended.
    assert lane.announced == ["library", "library"]

    # The same read again settles nothing, and wakes no disk.
    lane.now += _HOUR
    lane.census.check()
    assert lane.mount()["recent"] == 1
    lane.catalogue.read("ebooks", lane.now)
    lane.census.check()

    assert lane.names() == [("B", "B.epub", "not_added")]
    assert (lane.mount()["recent"], lane.rechecked) == (0, [b"B/B.epub"])
    assert len(lane.walks) == 1


def test_an_unchanged_library_is_compared_once(tmp_path: Path) -> None:
    lane = _settled(tmp_path)
    announced = len(lane.announced)

    # Later reads that change no list look at no file again.
    for _ in range(3):
        lane.now += _HOUR
        lane.catalogue.read("ebooks", lane.now)
        lane.census.check()
    assert (len(lane.walks), len(lane.rechecked)) == (1, 1)
    assert len(lane.announced) == announced

    # One that does clears the file.
    lane.catalogue.lists["ebooks"] += _listed("B/B.epub")
    lane.catalogue.read("ebooks", lane.now, revision=2)
    lane.census.check()
    assert (lane.names(), len(lane.walks)) == ([], 1)
    assert len(lane.announced) == announced + 1


def test_a_mount_is_walked_daily_and_a_vanished_file_leaves_the_list(
    tmp_path: Path,
) -> None:
    lane = _settled(tmp_path)
    del lane.disk[b"B/B.epub"]

    lane.now += _DAY - _HOUR - 1
    lane.census.check()
    assert (len(lane.walks), len(lane.names())) == (1, 1)
    lane.now += 1
    lane.census.check()
    assert (len(lane.walks), lane.names()) == (2, [])


def test_a_clock_set_back_walks_again(tmp_path: Path) -> None:
    lane = _settled(tmp_path)
    lane.now -= 2 * _DAY
    # Its last read is dated ahead, so it says nothing of a file seen since.
    lane.disk[b"C/C.epub"] = 3
    lane.census.check()
    assert (len(lane.walks), lane.names(), lane.mount()["recent"]) == (2, [], 2)

    lane.now += _HOUR
    lane.catalogue.read("ebooks", lane.now)
    lane.census.check()
    assert [name for _, name, _ in lane.names()] == ["B.epub", "C.epub"]


def test_a_partial_walk_still_lists_what_it_saw(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lane = _settled(tmp_path)
    capsys.readouterr()
    lane.outcome = lambda count: WalkOutcome("partial", None, count, 1, 2, 3)
    lane.now += _DAY
    lane.census.check()

    mount = lane.mount()
    assert mount["state"] == "partial"
    assert [
        mount[key] for key in ("links", "hidden_folders", "unreadable_folders")
    ] == [
        1,
        2,
        3,
    ]
    assert len(lane.names()) == 1
    assert [json.loads(line) for line in capsys.readouterr().err.splitlines()] == [
        {"event": "mount_census", "outcome": "partial", "code": "unreadable_folders"}
    ]


def test_a_mount_that_cannot_be_opened_is_tried_hourly_and_loses_no_history(
    tmp_path: Path,
) -> None:
    lane = _settled(tmp_path)
    working = lane.outcome
    disk, lane.disk = lane.disk, {}
    lane.outcome = lambda _: WalkOutcome("failed", "unreadable_root")
    lane.now += _DAY
    lane.census.check()
    mount = lane.mount()
    assert (mount["state"], mount["files"], mount["added"]) == (
        "unavailable",
        None,
        None,
    )
    assert lane.names() == []
    announced = len(lane.announced)

    lane.now += _HOUR - 1
    lane.census.check()
    assert len(lane.walks) == 2
    lane.now += 1
    lane.census.check()
    assert (len(lane.walks), len(lane.announced)) == (3, announced)

    # Back again, its files are known to have been there before the read.
    lane.disk, lane.outcome = disk, working
    lane.now += _HOUR
    lane.census.check()
    assert (len(lane.walks), len(lane.names())) == (4, 1)


def test_another_folder_than_audiobookshelf_s_is_not_walked(tmp_path: Path) -> None:
    lane = _Lane(tmp_path)
    lane.catalogue.read("ebooks", lane.now, folders=("/other",))
    lane.census.check()
    lane.census.check()
    assert (lane.mount()["state"], lane.walks) == ("folder_mismatch", [])
    assert lane.announced == ["library"]

    lane.catalogue.read("ebooks", lane.now, folders=("/other", "/books"))
    lane.census.check()
    assert (lane.mount()["state"], len(lane.walks)) == ("ready", 1)


def test_one_mount_s_libraries_are_read_together(tmp_path: Path) -> None:
    """A folder two libraries share is walked once, and is compared only when
    every library of the connection is read: one's folder can lie in
    another's."""
    lane = _Lane(tmp_path, ("audio", "books"), ("ebooks", "books"), ("other", None))
    lane.disk = {b"A/A.epub": 1, b"B/B.m4b": 1, b"C/C.epub": 1, b"D/D.epub": 1}
    lane.catalogue.lists = {
        "audio": _listed("B/B.m4b"),
        "ebooks": [*_listed("A/A.epub"), *_listed("A/2.epub", extra=True)],
    }
    lane.catalogue.entries = [
        _entry("audio", "B", "B"),
        _entry("ebooks", "A", "A"),
        # An item of a library with no mount lies somewhere in its folder.
        _entry("other", "C", None, files_known=False),
    ]
    lane.catalogue.read("audio", lane.now, audiobooks_only=True)
    lane.catalogue.read("ebooks", lane.now)
    lane.census.check()
    assert lane.walks == []

    lane.catalogue.read("other", lane.now, folders=("/books/C",))
    lane.census.check()
    lane.now += _HOUR
    for name, folder in (
        ("audio", "/books"),
        ("ebooks", "/books"),
        ("other", "/books/C"),
    ):
        lane.catalogue.read(name, lane.now, folders=(folder,))
    lane.census.check()

    lane.works = {("primary", "audio"): 1, _EBOOKS: 2, ("primary", "other"): 4}
    page = lane.page(labels={_EBOOKS: "Ebooks"})
    assert len(lane.walks) == 1
    assert [
        (mount["key"], mount["libraries"], mount["state"], mount["works"])
        for mount in page["mounts"]
    ] == [
        ("m1", ["audio", "Ebooks"], "ready", 3),
        ("m2", ["other"], "no_mount", 4),
    ]
    assert page["mounts"][0]["unknown"] == 1
    assert [
        (file["key"], file["name"], file["reason"], file["item_title"])
        for file in page["files"]
    ] == [
        ("m1-1", "2.epub", "several_in_item", "Title A"),
        ("m1-2", "D.epub", "not_added", None),
    ]


def test_items_with_no_path_of_their_own_give_each_library_folder_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """However many there are: a library can state thousands of each."""
    given: list[ListedItem] = []

    def compared(*lists: Any, **facts: Any) -> Comparison:
        given[:] = lists[2]
        return compare(lists[0], lists[1], given, **facts)

    monkeypatch.setattr(file_census, "compare", compared)
    lane = _Lane(tmp_path)
    lane.disk = {b"A/A.epub": 1, b"D/D.epub": 1}
    lane.catalogue.lists["ebooks"] = _listed("A/A.epub")
    folders = ("/books", "/more/")
    begun = lane.now
    lane.now += _HOUR
    for revision, known in enumerate((True, False), 1):
        lane.catalogue.entries = [
            _entry("ebooks", "A", "A", read_at=lane.now),
            _entry("ebooks", "B", None, read_at=lane.now),
            _entry("ebooks", "C", None, read_at=begun, files_known=known),
            _entry("ebooks", "D", None, read_at=lane.now),
        ]
        lane.catalogue.read("ebooks", lane.now, revision, folders=folders)
        lane.census.check()
        assert given == [
            ListedItem("/books/A", True, lane.now),
            ListedItem("/books", known, begun),
            ListedItem("/more", known, begun),
        ]
        assert (lane.mount()["recent"], lane.mount()["unknown"]) == (known, not known)


def test_a_library_that_is_not_set_up_makes_the_files_in_its_folders_unknown(
    tmp_path: Path,
) -> None:
    """Audiobookshelf lists them there itself, whatever the library holds."""
    lane = _Lane(tmp_path, ("ebooks", "books"), ("other", None))
    lane.disk = {b"A/A.epub": 1, b"Pod/P.mp3": 1, b"Q/Q.epub": 1}
    lane.catalogue.lists["ebooks"] = _listed("A/A.epub")
    lane.catalogue.entries = [_entry("ebooks", "A", "A")]
    others = (("id-other", "/books/Q"), ("id-podcasts", "/books/Pod/"))
    for at in (lane.now, lane.now + _HOUR):
        lane.now = at
        lane.catalogue.read("ebooks", at, others=others)
        lane.catalogue.read("other", at, folders=("/books/Q",))
        lane.census.check()

    # `other` is set up, so its lists say what it holds.
    assert lane.names() == [("Q", "Q.epub", "not_added")]
    assert (lane.mount()["added"], lane.mount()["unknown"]) == (1, 1)

    # A second library on the mount's own folder may hold every other file.
    lane.catalogue.read(
        "ebooks", lane.now, revision=2, others=(("id-shared", "/books"),)
    )
    lane.census.check()
    assert (lane.names(), lane.mount()["unknown"]) == ([], 2)

    # So may one whose folder Audiobookshelf's answer did not give readably.
    lane.catalogue.read("ebooks", lane.now, revision=3, others=(("id-odd", "/"),))
    lane.census.check()
    assert (lane.names(), lane.mount()["unknown"]) == ([], 2)


def test_a_mount_without_the_files_audiobookshelf_lists_is_unavailable(
    tmp_path: Path,
) -> None:
    """An unmounted volume leaves an empty folder that opens."""
    lane = _settled(tmp_path)
    disk, lane.disk = lane.disk, {}
    lane.now += _DAY
    lane.census.check()
    mount = lane.mount()
    assert (mount["state"], mount["files"], lane.names()) == ("unavailable", None, [])

    lane.now += _HOUR - 1
    lane.census.check()
    assert len(lane.walks) == 2
    lane.disk = disk
    lane.now += 1
    lane.census.check()
    assert (len(lane.walks), lane.mount()["state"]) == (3, "ready")


def test_an_empty_mount_with_empty_lists_holds_no_file(tmp_path: Path) -> None:
    lane = _Lane(tmp_path)
    lane.disk = {}
    lane.catalogue.read("ebooks", lane.now)
    lane.census.check()
    assert (lane.mount()["state"], lane.mount()["files"]) == ("ready", 0)
    lane.now += _HOUR
    lane.census.check()
    assert len(lane.walks) == 1


def test_a_new_walk_changes_no_figure_before_it_is_compared(tmp_path: Path) -> None:
    lane = _settled(tmp_path)
    before = lane.page()
    lane.disk[b"C/C.epub"] = 3
    lane.now += _DAY
    real = lane.catalogue.inspect
    seen: list[dict[str, Any]] = []

    def looked(fingerprint: str) -> tuple[CatalogueEntry, ...]:
        seen.append(lane.page())
        return real(fingerprint)

    lane.catalogue.inspect = looked  # type: ignore[method-assign,assignment]  # reason: the page is read between the walk and its comparison.
    lane.census.check()

    assert (seen, lane.mount()["files"]) == ([before], 3)


def test_the_store_takes_a_write_while_a_file_is_looked_at_again(
    tmp_path: Path,
) -> None:
    lane = _settled(tmp_path)
    real = lane.census._still_there
    looked: list[bytes] = []

    def slow(container_path: str, file: CensusFile) -> bool:
        with sqlite3.connect(lane.path, timeout=0) as other:
            other.execute("UPDATE census_results SET recent=recent")
        other.close()
        looked.append(file.path)
        return real(container_path, file)

    lane.census._still_there = slow
    lane.catalogue.read("ebooks", lane.now, revision=2)
    assert lane.census.check() == 60
    assert looked == [b"B/B.epub"]


def test_an_ebook_in_an_audiobook_library_says_so(tmp_path: Path) -> None:
    lane = _Lane(tmp_path)
    lane.catalogue.read("ebooks", lane.now, audiobooks_only=True)
    lane.census.check()
    lane.now += _HOUR
    lane.catalogue.read("ebooks", lane.now, audiobooks_only=True)
    lane.census.check()
    assert {reason for *_, reason in lane.names()} == {"audiobooks_only"}


def test_a_scan_that_ends_during_the_comparison_makes_it_start_again(
    tmp_path: Path,
) -> None:
    lane = _settled(tmp_path)
    before = lane.mount()["checked_at"]
    lane.now += 60
    lane.catalogue.read("ebooks", lane.now, revision=2)
    real = lane.catalogue.inspect

    def scanned(fingerprint: str) -> tuple[CatalogueEntry, ...]:
        lane.catalogue.read("ebooks", lane.now, revision=3)
        return real(fingerprint)

    lane.catalogue.inspect = scanned  # type: ignore[method-assign,assignment]  # reason: the scan ends between the comparison's reads.
    lane.census.check()
    assert lane.mount()["checked_at"] == before
    lane.census.check()
    assert lane.mount()["checked_at"] == lane.now


@pytest.mark.parametrize(
    ("fault", "code"),
    [
        (MountUnavailableError(), "mount"),
        (MetadataReportError("Marker Title.epub"), "store"),
        (CatalogueError("Marker Title.epub"), "catalogue"),
        (OSError(5, "synthetic", "Marker Title.epub"), "unexpected"),
    ],
    ids=["mount", "store", "catalogue", "unexpected"],
)
def test_a_fault_keeps_the_last_result_and_logs_only_a_code(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    fault: Exception,
    code: str,
) -> None:
    lane = _settled(tmp_path)
    before = lane.page()
    capsys.readouterr()

    def fail() -> None:
        raise fault

    lane.during = fail
    lane.now += _DAY
    assert lane.census.check() == _HOUR

    assert lane.page() == before
    assert [json.loads(line) for line in capsys.readouterr().err.splitlines()] == [
        {"event": "mount_census", "outcome": "failed", "code": code}
    ]
    assert lane.catalogue.opened == 0
    # The interrupted walk is not mistaken for a finished one.
    lane.during = lambda: None
    lane.now += _HOUR
    lane.census.check()
    assert lane.mount()["checked_at"] == lane.now


def test_a_mount_that_fails_holds_back_no_other(tmp_path: Path) -> None:
    """Each mount keeps its own time: the one that fails is tried hourly, and
    the other's next read shows within a minute."""
    lane = _Lane(tmp_path)
    lane.disk = {b"A/A.epub": 1, b"B/B.epub": 2}
    away = MediaMountConfiguration("away", "/away", "/away", True)

    def walk(container_path: str, **options: Any) -> WalkOutcome | None:
        if container_path == "/away":
            lane.walks.append(container_path)
            raise MountUnavailableError
        return lane.walk(container_path, **options)

    census = FileCensus(
        _configuration(("away", "away"), ("ebooks", "books"), others=(away,)),
        open_store=lambda create: open_mount_census(lane.path, create=create),
        open_catalogue=lane.catalogue,
        walk=walk,
        still_there=lane.still_there,
        works=lambda: lane.works,
        clock=lambda: lane.now,
    )
    lane.census = census
    lane.catalogue.lists["ebooks"] = _listed("A/A.epub")
    lane.catalogue.entries = [_entry("ebooks", "A", "A")]
    lane.catalogue.read("ebooks", lane.now)
    lane.catalogue.read("away", lane.now, folders=("/away",))
    started = lane.now
    assert census.check() == 60
    assert (lane.walks, lane.names()) == (["/away", "/media"], [])

    # The grace of the file passes, and a scan ends, while the other waits.
    lane.now = started + _HOUR - 1
    assert census.check() == 1
    assert lane.walks.count("/away") == 1
    lane.now = started + _HOUR
    lane.catalogue.read("ebooks", lane.now)
    lane.catalogue.read("away", lane.now, folders=("/away",))
    assert census.check() == 60
    assert lane.names() == [("B", "B.epub", "not_added")]
    assert lane.walks.count("/away") == 2

    # Only the wait of the mount that failed is left when no other is checked.
    lane.catalogue.failure = CatalogueError("synthetic")
    lane.now += 60
    assert census.check() == _HOUR - 60
    lane.now -= _DAY
    assert census.check() == _HOUR


def test_a_walk_another_worker_took_over_keeps_nothing(tmp_path: Path) -> None:
    lane = _Lane(tmp_path)
    lane.catalogue.read("ebooks", lane.now)
    other = lane.build(("ebooks", "books"))

    def take_over() -> None:
        lane.during = lambda: None
        other.check()

    lane.during = take_over
    assert lane.census.check() == 60

    # The second worker's walk is the one kept, and the first ends.
    assert len(lane.walks) == 2
    assert lane.mount()["state"] == "ready"
    lane.census.check()
    assert len(lane.walks) == 2


def test_a_mount_taken_out_of_the_settings_is_forgotten(tmp_path: Path) -> None:
    lane = _settled(tmp_path)
    lane.census = lane.build(("ebooks", "books"), service_path="/elsewhere")
    assert lane.mount()["state"] == "waiting"
    lane.catalogue.read("ebooks", lane.now, folders=("/elsewhere",))
    lane.census.check()

    store = open_mount_census(lane.path, create=False)
    assert store is not None
    assert store._connection.execute(
        "SELECT (SELECT count(*) FROM census_walks),(SELECT count(*) FROM census_results)"
    ).fetchone() == (1, 1)
    store.close()


def test_the_page_pages_across_mounts_and_shows_names_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(file_census, "FILE_CENSUS_PAGE_SIZE", 2)
    monkeypatch.setattr(file_census, "MAX_LISTED_GAPS", 3)
    lane = _Lane(tmp_path)
    lane.disk = {
        name: 1
        for name in (b"1.epub", b"\xff/2.epub", "\u202e/3\n.epub".encode(), b"4.epub")
    }
    lane.catalogue.read("ebooks", lane.now)
    lane.census.check()
    lane.now += _HOUR
    lane.catalogue.read("ebooks", lane.now)
    lane.census.check()

    first, second, third = (lane.page(number) for number in (1, 2, 3))

    assert (first["total"], first["listed"], second["page"]) == (4, 3, 2)
    assert [file["key"] for file in first["files"]] == ["m1-1", "m1-2"]
    assert [(file["folder"], file["name"]) for file in second["files"]] == [
        ("\ufffd", "3\ufffd.epub")
    ]
    assert third["files"] == []


def test_the_thread_stops_during_a_walk_and_never_starts_after_a_stop(
    tmp_path: Path,
) -> None:
    lane = _Lane(tmp_path)
    lane.catalogue.read("ebooks", lane.now)
    walking, release = threading.Event(), threading.Event()

    def blocked() -> None:
        walking.set()
        assert release.wait(10)

    lane.during = blocked
    lane.census.start()
    lane.census.start()
    assert walking.wait(10)
    lane.census.stop()
    # A call that does not return holds up nothing.
    lane.census.join(0.01)
    release.set()
    lane.census.join(10)
    assert lane.census._thread is not None and not lane.census._thread.is_alive()
    assert (len(lane.walks), lane.mount()["state"]) == (1, "counting")

    stopped = lane.build(("ebooks", "books"))
    stopped.stop()
    stopped.start()
    assert stopped._thread is None


def test_without_a_mount_there_is_no_thread(tmp_path: Path) -> None:
    lane = _Lane(tmp_path, ("ebooks", None))
    lane.census.start()
    assert lane.census._thread is None
    assert lane.mount()["state"] == "no_mount"


# The day's hashing run (#1344, ADR-0121 as amended).


class _Hashing:
    """A lane whose files have a stored file each, and a read that records."""

    def __init__(self, tmp_path: Path, disk: dict[bytes, int]) -> None:
        self.lane = _Lane(tmp_path)
        self.lane.disk = disk
        self.lane.files = lambda: [  # type: ignore[method-assign]  # reason: one stored file each.
            CensusFile(path, size, 1, 1, inode)
            for inode, (path, size) in enumerate(self.lane.disk.items(), 1)
        ]
        self.reads: list[bytes] = []
        self.failure: Exception | None = None
        self.lane.catalogue.read("ebooks", self.lane.now - 1)
        self.census = FileCensus(
            _configuration(("ebooks", "books")),
            open_store=lambda create: open_mount_census(self.lane.path, create=create),
            open_catalogue=self.lane.catalogue,
            walk=self.lane.walk,
            still_there=self.lane.still_there,
            works=lambda: {},
            hash_file=self.read,
            clock=lambda: self.lane.now,
        )
        self.census.attach_updates(self.lane.announced.append)

    def read(
        self,
        container_path: str,
        file: CensusFile,
        *,
        part: str,
        stopped: Callable[[], bool],
    ) -> str:
        assert (container_path, part) == ("/media", "full")
        if self.failure is not None:
            raise self.failure
        self.reads.append(file.path)
        return "0" * 64


def test_the_day_s_run_follows_the_walk_and_reads_only_tied_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hashing = _Hashing(tmp_path, {b"A/A.epub": 5, b"B/B.epub": 5, b"C/C.epub": 6})
    capsys.readouterr()
    assert hashing.census.check() == 60
    assert hashing.reads == [b"A/A.epub", b"B/B.epub"]
    assert [json.loads(line) for line in capsys.readouterr().err.splitlines()] == [
        {"event": "mount_census", "outcome": "complete", "code": None},
        {"event": "mount_census", "outcome": "hashed", "code": None},
    ]
    assert hashing.lane.announced[-1] == "library"
    # The same day, nothing is read again; a day later, nothing has changed.
    hashing.lane.now += _HOUR
    hashing.census.check()
    hashing.lane.now += _DAY
    hashing.census.check()
    assert hashing.reads == [b"A/A.epub", b"B/B.epub"]


def test_the_comparison_is_finished_only_once_every_mount_set_up_was_read(
    tmp_path: Path,
) -> None:
    hashing = _Hashing(tmp_path, {b"A/A.epub": 5, b"B/B.epub": 5})
    hashing.census.check()
    assert hashing.census.same_files().progress == "finished"
    # A second mount is set up: no run has read it yet.
    one = _configuration(("ebooks", "books"))
    two = ApplicationConfiguration(
        one.connections,
        (
            LibraryConfiguration("audio", "primary", "id-audio", "book", "spare", ()),
            *one.libraries,
        ),
        (
            *one.mounts,
            MediaMountConfiguration("spare", "/spare", "/spare-books", True),
        ),
        (),
    )
    census = FileCensus(
        two,
        open_store=lambda create: open_mount_census(hashing.lane.path, create=create),
        open_catalogue=hashing.lane.catalogue,
        walk=hashing.lane.walk,
        still_there=hashing.lane.still_there,
        works=lambda: {},
        hash_file=hashing.read,
        clock=lambda: hashing.lane.now,
    )
    assert census.same_files().progress == "in_progress"


def test_no_run_starts_once_the_worker_is_stopped(tmp_path: Path) -> None:
    hashing = _Hashing(tmp_path, {b"A/A.epub": 5, b"B/B.epub": 5})
    hashing.census.stop()
    hashing.census.check()
    assert hashing.reads == []


def test_a_failed_run_is_one_closed_event_and_the_worker_goes_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    hashing = _Hashing(tmp_path, {b"Marker/A.epub": 5, b"Marker/B.epub": 5})
    hashing.failure = RuntimeError("/media/Marker/A.epub")
    capsys.readouterr()
    assert hashing.census.check() == 60
    err = capsys.readouterr().err
    assert json.loads(err.splitlines()[-1]) == {
        "event": "mount_census",
        "outcome": "failed",
        "code": "unexpected",
    }
    assert "Marker" not in err
    # The run left unfinished goes on an hour later, and says nothing before.
    hashing.failure = None
    hashing.lane.now += _HOUR - 1
    hashing.census.check()
    assert (hashing.reads, capsys.readouterr().err) == ([], "")
    hashing.lane.now += 1
    hashing.census.check()
    assert hashing.reads == [b"Marker/A.epub", b"Marker/B.epub"]


def test_a_mount_whose_walk_never_ended_holds_back_no_other_s_files(
    tmp_path: Path,
) -> None:
    hashing = _Hashing(tmp_path, {b"A/A.epub": 5, b"B/B.epub": 5})

    def walk(container_path: str, **options: Any) -> WalkOutcome | None:
        if container_path == "/away":
            raise MountUnavailableError
        return hashing.lane.walk(container_path, **options)

    census = FileCensus(
        _configuration(
            ("away", "away"),
            ("ebooks", "books"),
            others=(MediaMountConfiguration("away", "/away", "/away", True),),
        ),
        open_store=lambda create: open_mount_census(hashing.lane.path, create=create),
        open_catalogue=hashing.lane.catalogue,
        walk=walk,
        still_there=hashing.lane.still_there,
        works=lambda: {},
        hash_file=hashing.read,
        clock=lambda: hashing.lane.now,
    )
    hashing.lane.catalogue.read("ebooks", hashing.lane.now)
    hashing.lane.catalogue.read("away", hashing.lane.now, folders=("/away",))
    census.check()
    assert hashing.reads == [b"A/A.epub", b"B/B.epub"]
    assert census.same_files().progress == "in_progress"


def test_a_loose_copy_is_shown_under_the_library_whose_folder_holds_it(
    tmp_path: Path,
) -> None:
    """Two libraries on one mount, one in a folder inside the other's."""
    hashing = _Hashing(
        tmp_path, {b"E/A/A.epub": 5, b"E/Loose.epub": 5, b"Audio/Loose.epub": 5}
    )
    lane = hashing.lane
    census = FileCensus(
        _configuration(("audio", "books"), ("ebooks", "books")),
        open_store=lambda create: open_mount_census(lane.path, create=create),
        open_catalogue=lane.catalogue,
        walk=lane.walk,
        still_there=lane.still_there,
        works=lambda: {},
        hash_file=hashing.read,
        clock=lambda: lane.now,
    )
    lane.catalogue.entries = [
        _entry("ebooks", "A", "E/A", service_path="E/A/A.epub", mount="books")
    ]
    lane.catalogue.lists["ebooks"] = [("A", ItemFile("E/A/A.epub", 5, False))]
    for _ in range(2):
        lane.catalogue.read("audio", lane.now, folders=("/books/Audio",))
        lane.catalogue.read("ebooks", lane.now, folders=("/books",))
        census.check()
        lane.now += _HOUR
    assert [(copy.path, copy.library) for copy in census.same_files().copies] == [
        (b"Audio/Loose.epub", ("primary", "audio")),
        (b"E/Loose.epub", ("primary", "ebooks")),
    ]


def test_a_loose_copy_in_the_folder_of_a_library_on_another_mount_is_that_library_s(
    tmp_path: Path,
) -> None:
    """One Audiobookshelf names every library's folders alike, so a folder lies
    inside another's whichever mount its library is set up on."""
    hashing = _Hashing(
        tmp_path, {b"A/A.epub": 5, b"Loose.epub": 5, b"Audio/Loose.epub": 5}
    )
    lane = hashing.lane

    def walk(container_path: str, **options: Any) -> WalkOutcome | None:
        if container_path == "/away":
            return WalkOutcome("complete", None, 0)
        return lane.walk(container_path, **options)

    census = FileCensus(
        _configuration(
            ("audio", "away"),
            ("ebooks", "books"),
            others=(MediaMountConfiguration("away", "/away", "/away", True),),
        ),
        open_store=lambda create: open_mount_census(lane.path, create=create),
        open_catalogue=lane.catalogue,
        walk=walk,
        still_there=lane.still_there,
        works=lambda: {},
        hash_file=hashing.read,
        clock=lambda: lane.now,
    )
    lane.catalogue.entries = [
        _entry("ebooks", "A", "A", service_path="A/A.epub", mount="books")
    ]
    lane.catalogue.lists["ebooks"] = [("A", ItemFile("A/A.epub", 5, False))]
    for _ in range(2):
        lane.catalogue.read("audio", lane.now, folders=("/away", "/books/Audio"))
        lane.catalogue.read("ebooks", lane.now)
        census.check()
        lane.now += _HOUR
    assert [(copy.path, copy.library) for copy in census.same_files().copies] == [
        (b"Audio/Loose.epub", ("primary", "audio")),
        (b"Loose.epub", ("primary", "ebooks")),
    ]
