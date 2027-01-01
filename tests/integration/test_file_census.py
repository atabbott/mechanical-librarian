"""The files on a mount beside those Audiobookshelf has added, from a real
folder and recorded library answers to the signed-in page (#1344)."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from mechanical_librarian.adapters.evidence_extractors import mount_walk
from mechanical_librarian.adapters.operational_evidence import SupportBundle
from mechanical_librarian.adapters.persistence.catalogue import open_catalogue
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application import file_census
from mechanical_librarian.application.batch import catalogue_fingerprint
from tests.support.file_census import START, MountedLibrary
from tests.support.file_health_library import (
    FileHealthLibrary,
    audio_files,
    catalogued,
)
from tests.support.listed_files import SERVICE, item_detail, plant, recorded_details
from tests.support.signed_in_app import _signed_in
from tests.support.store_runtime import quiet_store_runtime

_ROUTE = "/api/v1/library/file-census"
_MARKER = "Marker Name"


@pytest.fixture
def mounted(tmp_path: Path) -> MountedLibrary:
    return MountedLibrary(tmp_path)


@pytest.fixture
def repository(mounted: MountedLibrary) -> Iterator[SQLiteMetadataReportRepository]:
    store = open_repository(mounted.data / "application.sqlite3", cross_thread=True)
    try:
        yield store
    finally:
        store.close()


def _add(mounted: MountedLibrary, *names: str) -> None:
    for name in names:
        path = mounted.mount / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"synthetic")


def _files(mounted: MountedLibrary) -> list[dict[str, Any]]:
    return cast("list[dict[str, Any]]", mounted.census.read({}, 1)["files"])


def _single(item: str, *names: str) -> dict[str, Any]:
    folder = f"{SERVICE}/{item}"
    files = [(f"{folder}/{name}", 9) for name in names]
    return item_detail(item, folder, files, title=item, ebook=files[0][0])


def test_a_composed_server_makes_no_census_store_before_it_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Setup cannot be resumed from a data folder that holds one."""
    private: list[set[str]] = []
    monkeypatch.setattr(
        file_census.FileCensus,
        "start",
        lambda _: private.append({p.name for p in (tmp_path / "private").iterdir()}),
    )
    with quiet_store_runtime(tmp_path, 1) as runtime:
        page = runtime.start().file_census(1)
        assert [(m["state"], m["works"]) for m in page["mounts"]] == [("no_mount", 0)]

    assert len(private) == 1
    assert "cover-downloads.sqlite" in private[0]
    assert "mount-census.sqlite" not in private[0]


def test_works_are_counted_for_each_library_from_the_application_database(
    tmp_path: Path,
) -> None:
    library = FileHealthLibrary(tmp_path)
    try:
        library.scan(
            *(
                catalogued(name, f"{name}-{index}", "Title", audio_files(1))
                for name, works in (("audio", 2), ("spoken", 1))
                for index in range(works)
            )
        )
        assert library.repository.read_work_counts() == {
            ("primary", "audio"): 2,
            ("primary", "spoken"): 1,
        }
    finally:
        library.close()


def test_the_recorded_library_is_read_to_its_page(
    tmp_path: Path,
    mounted: MountedLibrary,
    repository: SQLiteMetadataReportRepository,
) -> None:
    plant(mounted.mount)
    mounted.details = recorded_details()
    mounted.works = 20

    mounted.settle()

    with _signed_in(tmp_path, repository, file_census=mounted.census) as live:
        response = live.client.get(_ROUTE)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store, private"
        body = response.json()
        for page in ("0", "1001", "x"):
            assert live.client.get(_ROUTE, params={"page": page}).status_code == 422
        live.client.cookies.clear()
        assert live.client.get(_ROUTE).status_code == 401

    assert body["mounts"] == [
        {
            "key": "m1",
            "libraries": ["ebooks"],
            "service_path": "/books",
            "state": "ready",
            "files": 41,
            "added": 38,
            "works": 20,
            "recent": 0,
            "unknown": 0,
            "links": 2,
            "hidden_folders": 1,
            "unreadable_folders": 0,
            "checked_at": START + 3_600,
        }
    ]
    assert [
        (file["folder"], file["name"], file["reason"], file["item_title"])
        for file in body["files"]
        if file["reason"] != "several_in_item"
    ] == [
        ("Bad/N\ufffd", "B\ufffd.epub", "name_unreadable", None),
        ("Kfx/K", "K.kfx", "format_not_read", None),
        ("Unsupported/Fb2", "Fb2.fb2", "format_not_read", None),
    ]
    extras = {
        (file["folder"], file["item_title"])
        for file in body["files"]
        if file["reason"] == "several_in_item"
    }
    assert ("Flat Folder", "Flat 0") in extras
    assert body["total"] == body["listed"] == len(body["files"])


def test_a_second_book_in_a_folder_withholds_the_item_and_is_listed(
    mounted: MountedLibrary,
) -> None:
    _add(mounted, "First/First.epub", "Other/Other.epub")
    mounted.details = {
        "First": _single("First", "First.epub"),
        "Other": _single("Other", "Other.epub"),
    }
    mounted.settle()
    assert mounted.census.read({}, 1)["files"] == []

    _add(mounted, "First/Second.epub")
    mounted.details["First"] = _single("First", "First.epub", "Second.epub")
    mounted.now += 60
    mounted.scan()
    mounted.census.check()

    # Listed at the next scan, with no walk and no hour to wait.
    (file,) = _files(mounted)
    assert (file["folder"], file["name"], file["reason"], file["item_title"]) == (
        "First",
        "Second.epub",
        "several_in_item",
        "First",
    )
    catalogue = open_catalogue(mounted.catalogue)
    entries = catalogue.inspect(catalogue_fingerprint(mounted.configuration))
    catalogue.close()
    assert {entry.item_id: entry.excluded for entry in entries} == {
        "First": "several_ebook_files",
        "Other": None,
    }


def test_a_file_added_by_audiobookshelf_later_leaves_the_list(
    mounted: MountedLibrary,
) -> None:
    _add(mounted, "First/First.epub", "New/New.epub")
    mounted.details = {"First": _single("First", "First.epub")}
    mounted.settle()
    assert mounted.census.read({}, 1)["total"] == 1

    mounted.details["New"] = _single("New", "New.epub")
    mounted.scan()
    mounted.census.check()

    page = mounted.census.read({}, 1)
    assert page["total"] == 0
    (mount,) = cast("list[dict[str, Any]]", page["mounts"])
    assert (mount["files"], mount["added"]) == (2, 2)


def test_a_process_killed_during_a_walk_starts_it_again(
    tmp_path: Path, mounted: MountedLibrary
) -> None:
    _add(mounted, *(f"{n:04}.epub" for n in range(40)))
    mounted.scan()
    child = """
import os, signal, sys
from pathlib import Path
from mechanical_librarian.adapters.evidence_extractors import mount_walk
from mechanical_librarian.adapters.persistence.mount_census import (
    SQLiteMountCensusStore,
)
from tests.support.file_census import MountedLibrary
Path.mkdir = lambda *_, **__: None
mount_walk._BATCH = 10
add = SQLiteMountCensusStore.add_files
def once(*arguments):
    add(*arguments)
    os.kill(os.getpid(), signal.SIGKILL)
SQLiteMountCensusStore.add_files = once
MountedLibrary(Path(sys.argv[1])).census.check()
"""
    killed = subprocess.run(
        [sys.executable, "-c", child, str(tmp_path)],
        cwd=Path(__file__).parents[2],
        check=False,
    )
    assert killed.returncode == -signal.SIGKILL
    (mount,) = cast("list[dict[str, Any]]", mounted.census.read({}, 1)["mounts"])
    assert mount["state"] == "counting"

    mounted.census.check()

    (mount,) = cast("list[dict[str, Any]]", mounted.census.read({}, 1)["mounts"])
    assert (mount["state"], mount["files"]) == ("ready", 40)


def test_a_mount_that_hangs_fails_no_shutdown(
    tmp_path: Path,
    mounted: MountedLibrary,
    repository: SQLiteMetadataReportRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _add(mounted, "A.epub")
    mounted.scan()
    real = mount_walk._lstat
    asked, answer = threading.Event(), threading.Event()

    def hang(parent: int, name: bytes) -> os.stat_result:
        asked.set()
        assert answer.wait(30)
        return real(parent, name)

    monkeypatch.setattr(mount_walk, "_lstat", hang)
    with _signed_in(tmp_path, repository, file_census=mounted.census) as live:
        application = cast("Any", live.client.app).state.review_application
        application.start()
        assert asked.wait(10)
        # A request reads while the walk is blocked.
        assert live.client.get(_ROUTE).json()["mounts"][0]["state"] == "counting"
        began = time.monotonic()
        application.stop()
        assert time.monotonic() - began < 5
    answer.set()
    mounted.census.join(10)
    assert mounted.census._thread is not None
    assert not mounted.census._thread.is_alive()


def _unreadable(mounted: MountedLibrary, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_: int, name: bytes) -> os.stat_result:
        raise PermissionError(13, "synthetic", name)

    monkeypatch.setattr(mount_walk, "_lstat", fail)


def _gone(mounted: MountedLibrary, monkeypatch: pytest.MonkeyPatch) -> None:
    mounted.mount.rename(mounted.mount.with_name(_MARKER))


def _unexpected(mounted: MountedLibrary, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: object, **__: object) -> None:
        raise ValueError(f"{mounted.mount}/{_MARKER}.epub")

    monkeypatch.setattr(mount_walk, "_census_file", fail)


def _full(mounted: MountedLibrary, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mount_walk, "MAX_FILES", 1)


@pytest.mark.parametrize(
    "fault", [_unreadable, _gone, _unexpected, _full], ids=lambda f: f.__name__
)
def test_a_file_name_leaves_only_on_the_signed_in_page(
    tmp_path: Path,
    mounted: MountedLibrary,
    repository: SQLiteMetadataReportRepository,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
    fault: Callable[[MountedLibrary, pytest.MonkeyPatch], None],
) -> None:
    _add(mounted, f"{_MARKER}/{_MARKER}.epub", f"{_MARKER}.m4b")
    mounted.settle()
    announced: list[object] = []
    mounted.census.attach_updates(announced.append)
    support = SupportBundle((("operations", repository.operational_snapshot),))
    # The server's own check would meet the fault too, when its thread is late.
    monkeypatch.setattr(mounted.census, "start", lambda: None)
    with _signed_in(
        tmp_path,
        repository,
        file_census=mounted.census,
        operational_support=support,
    ) as live:
        assert _MARKER in live.client.get(_ROUTE).text
        fault(mounted, monkeypatch)
        mounted.now += file_census._WALK_SECONDS
        mounted.census.check()
        assert _MARKER.encode() not in support.export()
        mounted.store.write_bytes(_MARKER.encode() * 100)
        broken = live.client.get(_ROUTE)
        assert broken.status_code == 503
        assert _MARKER not in broken.text
        live.client.cookies.clear()
        assert _MARKER not in live.client.get(_ROUTE).text
        # A mount that failed is tried again after an hour.
        mounted.now += file_census._RETRY_SECONDS
        mounted.census.check()

    captured = capfd.readouterr()
    assert _MARKER not in captured.err + captured.out + repr(announced)
    events = [
        json.loads(line)
        for line in captured.err.splitlines()
        if '"mount_census"' in line
    ]
    # The first walk, the one with the fault, and the store that is refused.
    assert len(events) == 3, events
    assert all(set(event) == {"event", "outcome", "code"} for event in events)
    assert events[-1]["code"] == "store"


def test_a_library_audiobookshelf_alone_has_leaves_no_file_to_check(
    mounted: MountedLibrary,
) -> None:
    _add(mounted, "One/One.epub", "Podcasts/Show/1.mp3", "Two/Two.epub")
    mounted.details = {"One": _single("One", "One.epub")}
    mounted.settle()
    names = ["1.mp3", "Two.epub"]
    assert [file["name"] for file in _files(mounted)] == names

    mounted.others = (
        {
            "id": "podcasts",
            "mediaType": "podcast",
            "folders": [{"fullPath": f"{SERVICE}/Podcasts"}],
        },
    )
    mounted.now += 60
    mounted.scan()
    mounted.census.check()
    assert [file["name"] for file in _files(mounted)] == names[1:]


def test_an_answer_that_cannot_be_given_names_no_file(
    tmp_path: Path,
    mounted: MountedLibrary,
    repository: SQLiteMetadataReportRepository,
    capfd: pytest.CaptureFixture[str],
) -> None:
    _add(mounted, "One.epub")
    mounted.settle()
    with sqlite3.connect(mounted.store) as store:
        assert (
            store.execute(
                "UPDATE census_gaps SET path=?", ((_MARKER * 400).encode(),)
            ).rowcount
            == 1
        )
    store.close()

    with _signed_in(tmp_path, repository, file_census=mounted.census) as live:
        response = live.client.get(_ROUTE)

    assert (response.status_code, _MARKER in response.text) == (503, False)
    captured = capfd.readouterr()
    assert _MARKER not in captured.err + captured.out
