"""What Audiobookshelf lists for one synthetic folder tree, recorded from the
pinned 2.39.0 and 3.0.1 images, as item answers and as files on disk (#1344)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx

from mechanical_librarian.adapters.library_services.audiobookshelf_catalogue import (
    AudiobookshelfCatalogueReader,
)
from mechanical_librarian.application.configuration import MediaMountConfiguration

RECORDED: dict[str, Any] = json.loads(
    (Path(__file__).parents[1] / "fixtures/audiobookshelf-item-files.json").read_text()
)
SERVICE = RECORDED["folder"]


def item_detail(
    identifier: str,
    path: str,
    files: list[tuple[str, int]],
    *,
    title: str = "Title",
    ebook: str | None = None,
    audio: tuple[str, ...] = (),
    is_file: bool = False,
) -> dict[str, Any]:
    """One item's expanded answer, holding `files` (service path and size)."""

    def record(name: str, size: int) -> dict[str, Any]:
        return {
            "ino": "1",
            "metadata": {
                "path": name,
                "ext": os.path.splitext(name)[1],
                "size": size,
                "mtimeMs": 1,
            },
        }

    sizes = dict(files)
    return {
        "id": identifier,
        "libraryId": "library-1",
        "updatedAt": 1,
        "path": path,
        "relPath": path.removeprefix(f"{SERVICE}/"),
        "isFile": is_file,
        "media": {
            "metadata": {"title": title, "authors": [{"name": "Ada Example"}]},
            "ebookFile": None if ebook is None else record(ebook, sizes[ebook]),
            "audioFiles": [record(name, sizes[name]) for name in audio],
        },
        "libraryFiles": [record(*file) for file in files],
    }


def recorded_details() -> dict[str, dict[str, Any]]:
    """Every recorded item, by an id that numbers it in path order."""
    return {
        f"item-{number:02d}": item_detail(
            f"item-{number:02d}",
            item["path"],
            [(path, size) for path, size, *_ in item["libraryFiles"]],
            title=item["title"],
            ebook=item["ebookFile"],
            audio=tuple(item["audioFiles"]),
            is_file=item["isFile"],
        )
        for number, item in enumerate(RECORDED["items"])
    }


def plant(root: Path) -> None:
    """Make the recorded tree under `root`, each file empty but for its size."""
    for name, size in RECORDED["planted"]:
        path = Path(os.fsdecode(os.fsencode(root / name)))
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as file:
            file.truncate(size)
    for name, target in RECORDED["links"]:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).symlink_to(target)


def _answer(value: object) -> httpx.Response:
    # Escaped, as a damaged name may hold half of a surrogate pair.
    return httpx.Response(
        200,
        content=json.dumps(value),
        headers={"content-type": "application/json"},
    )


def answering_reader(
    details: dict[str, dict[str, Any]],
    *,
    library: dict[str, Any] | None = None,
    others: tuple[dict[str, Any], ...] = (),
    container: str = "/media",
) -> AudiobookshelfCatalogueReader:
    """A reader over one library of these items. A row states its item's own
    path and the number of its files, as Audiobookshelf's does; `library` adds
    to the library's own answer, and `others` are the service's other
    libraries."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/libraries":
            return _answer(
                {
                    "libraries": [
                        {
                            "id": "library-1",
                            "mediaType": "book",
                            "folders": [{"fullPath": SERVICE}],
                            **(library or {}),
                        },
                        *others,
                    ]
                },
            )
        if request.url.path.endswith("/items"):
            page = int(request.url.params["page"])
            rows = [
                {
                    **{
                        key: detail[key]
                        for key in ("id", "libraryId", "updatedAt", "path", "relPath")
                    },
                    "isFile": detail["isFile"],
                    "numFiles": len(detail.get("libraryFiles") or ()),
                }
                for detail in details.values()
            ]
            return _answer(
                {
                    "total": len(rows),
                    "results": rows[page * 100 : (page + 1) * 100],
                },
            )
        return _answer(details[request.url.path.rsplit("/", 1)[1]])

    return AudiobookshelfCatalogueReader(
        client_factory=lambda _: httpx.Client(
            transport=httpx.MockTransport(handler), base_url="https://abs.invalid"
        ),
        mounts={"books": MediaMountConfiguration("books", container, SERVICE, True)},
        maximum_bytes=4_194_304,
        timeout_seconds=1,
    )
