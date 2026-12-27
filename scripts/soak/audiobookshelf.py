"""A fake Audiobookshelf over the synthetic library, with writes and scripted changes.

Run as `python -m scripts.soak.audiobookshelf <run folder> <port> <works>`. The
soak changes it through `POST /__soak`. Every change is also kept in a journal,
so that a stopped soak resumes with the library it left.
"""

from __future__ import annotations

import base64
import collections
import json
import random
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from scripts.soak import library

ACCESS_KEY = "soak-audiobookshelf-key"
LIBRARIES = ("books", "audiobooks")
_FIRST_ADDED = 1_767_000_000
_ITEM = re.compile(r"/api/items/([^/]+)(/media|/cover)?")
_PERMISSIONS = {
    "update": True,
    "upload": True,
    "delete": False,
    "download": True,
    "accessAllLibraries": True,
    "accessAllTags": True,
    "accessExplicitContent": True,
}


class Shelf:
    """The library's state. Every method is called with `lock` held."""

    def __init__(self, folder: Path, works: int) -> None:
        self.lock = threading.RLock()
        self.items: dict[str, dict[str, Any]] = {}
        self.covers: dict[str, bytes | None] = {}
        self.requests: collections.Counter[str] = collections.Counter()
        # `up`, `down` (every connection is dropped) or `error` (a proxy's 502).
        self.mode = "up"
        self._media = folder / "media"
        self._journal = folder / "audiobookshelf.jsonl"
        self._next = 0
        self._pick = random.Random(7)
        for _ in range(works):
            self._add(_FIRST_ADDED + self._next)
        if self._journal.exists():
            for line in self._journal.read_text().splitlines():
                kind, key, content = json.loads(line)
                self._apply(kind, key, base64.b64decode(content))

    def change(self, kind: str, key: str, content: bytes) -> None:
        entry = json.dumps([kind, key, base64.b64encode(content).decode()])
        with self._journal.open("a") as journal:
            journal.write(entry + "\n")
        self._apply(kind, key, content)

    def _apply(self, kind: str, key: str, content: bytes) -> None:
        if kind == "soak":
            self._script(json.loads(content))
            return
        item = self.items[key]
        if kind == "cover":
            self.covers[key] = content
            item["media"]["coverPath"] = f"/metadata/items/{key}/cover.jpg"
        else:
            body = json.loads(content)
            if "tags" in body:
                item["media"]["tags"] = body["tags"]
            for name, value in body.get("metadata", {}).items():
                if name == "authors":
                    value = [
                        {"id": f"{key}-{n}", "name": author["name"]}
                        for n, author in enumerate(value)
                    ]
                item["media"]["metadata"][name] = value
        item["updatedAt"] += 1000

    def _script(self, step: dict[str, Any]) -> None:
        """One scripted change: a mode, or `count` books added, edited, given a
        new file, marked missing or removed at the time `at`."""
        change, count, at = step["change"], step.get("count", 0), step["at"]
        if change in {"up", "down", "error"}:
            self.mode = change
        elif change == "add":
            for _ in range(count):
                self._add(at)
        else:
            for key in self._pick.sample(sorted(self.items), count):
                if change == "remove":
                    del self.items[key]
                    self.covers.pop(key, None)
                    continue
                item = self.items[key]
                if change == "missing":
                    item["isMissing"] = True
                elif change == "edit":
                    field = self._pick.choice(["publisher", "description"])
                    edited = f"Edited by hand {self._pick.randrange(10**6)}"
                    item["media"]["metadata"][field] = edited
                elif change == "replace":
                    self._replace_file(item, at)
                item["updatedAt"] = max(item["updatedAt"] + 1, int(at * 1000))

    def _write_file(self, number: int, revision: int) -> tuple[str, int]:
        work = library.work(number)
        name, content = library.media_file(number, revision)
        path = self._media / work.library / work.item / name
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(".part")
        part.write_bytes(content)
        part.replace(path)
        return name, len(content)

    def _replace_file(self, item: dict[str, Any], at: float) -> None:
        number = int(item["id"][3:])
        revision = int(item["libraryFiles"][0]["ino"].split("-")[1]) + 1
        _, size = self._write_file(number, revision)
        media = item["media"]
        for part in (
            media["ebookFile"] or media["audioFiles"][0],
            item["libraryFiles"][0],
        ):
            part["ino"] = f"{number}-{revision}"
            changed = {"size": size, "mtimeMs": int(at * 1000)}
            part["metadata"] = {**part["metadata"], **changed}

    def _add(self, at: float) -> None:
        number, self._next = self._next, self._next + 1
        work, stamp = library.work(number), int(at * 1000)
        name, size = self._write_file(number, 0)
        root = f"/abs/{work.library}/{work.item}"
        times = {"mtimeMs": stamp, "ctimeMs": stamp, "birthtimeMs": stamp}
        file = {
            "ino": f"{number}-0",
            "metadata": {
                "filename": name,
                "ext": Path(name).suffix,
                "path": f"{root}/{name}",
                "relPath": name,
                "size": size,
                **times,
            },
            "addedAt": stamp,
            "updatedAt": stamp,
        }
        held: dict[str, Any] = {
            "year": work.year,
            "publisher": work.publisher,
            "description": work.description,
            "isbn": None if work.audio else work.isbn,
            "language": "English",
        }
        held = {k: v if k in work.held else None for k, v in held.items()}
        author = [{"id": f"a{number}", "name": work.author}]
        media: dict[str, Any] = {
            "id": f"m{number}",
            "metadata": {
                "title": work.title,
                "subtitle": None,
                "authors": author if "author" in work.held else [],
                "narrators": [],
                "series": [],
                "genres": [work.genres[0]] if "genres" in work.held else [],
                "publishedYear": held.pop("year"),
                "publishedDate": None,
                **held,
                "asin": None,
                "explicit": False,
                "abridged": False,
            },
            "coverPath": None,
            "tags": [],
            "audioFiles": [],
            "chapters": [],
            "ebookFile": None,
        }
        if "cover" in work.held:
            self.covers[work.item] = None
            media["coverPath"] = f"/metadata/items/{work.item}/cover.jpg"
        if work.audio:
            stream = {
                "index": 1,
                "format": "QuickTime / MOV",
                "duration": float(work.seconds),
                "bitRate": 64000,
                "language": "eng",
                "codec": "aac",
                "timeBase": "1/44100",
                "channels": 2,
                "mimeType": "audio/mp4",
                "metaTags": {},
                "manuallyVerified": False,
                "exclude": False,
                "error": None,
            }
            media["audioFiles"] = [{**file, **stream}]
            media["duration"] = float(work.seconds)
        else:
            media["ebookFile"] = {**file, "ebookFormat": "epub"}
        self.items[work.item] = {
            "id": work.item,
            "ino": f"d{number}",
            "libraryId": work.library,
            "folderId": f"f-{work.library}",
            "path": root,
            "relPath": work.item,
            "isFile": False,
            **times,
            "addedAt": stamp,
            "updatedAt": stamp,
            "isMissing": False,
            "isInvalid": False,
            "mediaType": "book",
            "media": media,
            "size": size,
            "libraryFiles": [{**file, "fileType": "audio" if work.audio else "ebook"}],
        }


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    shelf: Shelf

    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    def _reply(
        self, status: int, body: Any = b"", kind: str = "application/json"
    ) -> None:
        content = body if type(body) is bytes else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def _refused(self, kind: str) -> bool:
        """Count the request, and answer it when the server is not up."""
        self.shelf.requests[kind] += 1
        if self.shelf.mode == "error":
            self._reply(502, b"<html>Bad Gateway</html>", "text/html")
        elif self.shelf.mode == "down":
            self.close_connection = True
            self.connection.close()
        elif (
            kind != "picture"
            and self.headers.get("Authorization") != f"Bearer {ACCESS_KEY}"
        ):
            self._reply(401)
        else:
            return False
        return True

    def do_GET(self) -> None:
        shelf, address = self.shelf, urlsplit(self.path)
        if address.path == "/__soak":
            with shelf.lock:
                self._reply(
                    200, {"requests": shelf.requests, "items": len(shelf.items)}
                )
            return
        found = _ITEM.fullmatch(address.path)
        listing = re.fullmatch(r"/api/libraries/([^/]+)/items", address.path)
        cover = found is not None and found.group(2) == "/cover"
        kind = (
            "picture" if cover else "item" if found else "list" if listing else "other"
        )
        if self._refused(kind):
            return
        with shelf.lock:
            if found and cover:
                key = found.group(1)
                if key not in shelf.covers:
                    self._reply(404)
                else:
                    own = shelf.covers[key] or library.cover(int(key[3:]))
                    self._reply(200, own, "image/jpeg")
            elif found:
                item = shelf.items.get(found.group(1))
                self._reply(200, item) if item else self._reply(404)
            elif listing:
                query = parse_qs(address.query)
                limit = int(query.get("limit", ["100"])[0])
                page = int(query.get("page", ["0"])[0])
                name = listing.group(1)
                rows = [i for i in shelf.items.values() if i["libraryId"] == name]
                results = rows[page * limit : (page + 1) * limit]
                shown = {"limit": limit, "page": page, "total": len(rows)}
                self._reply(200, {"results": results, **shown})
            elif address.path == "/api/me":
                self._reply(200, _ACCOUNT)
            elif address.path == "/api/libraries":
                self._reply(200, {"libraries": [_library(name) for name in LIBRARIES]})
            else:
                self._reply(404)

    def do_PATCH(self) -> None:
        self._write("patch", self._body())

    def do_POST(self) -> None:
        body = self._body()
        if self.path == "/__soak":
            with self.shelf.lock:
                self.shelf.change("soak", "", body)
            self._reply(200, {})
            return
        # The one part of the multipart body, without its headers and boundary.
        self._write("cover", body[body.find(b"\r\n\r\n") + 4 : body.rfind(b"\r\n--")])

    def _body(self) -> bytes:
        return self.rfile.read(int(self.headers.get("Content-Length", "0")))

    def _write(self, kind: str, content: bytes) -> None:
        if self._refused(kind):
            return
        found = _ITEM.fullmatch(urlsplit(self.path).path)
        with self.shelf.lock:
            item = self.shelf.items.get(found.group(1)) if found else None
            if item is None:
                self._reply(404)
                return
            self.shelf.change(kind, item["id"], content)
            if kind == "patch":
                self._reply(200, {"updated": True, "libraryItem": item})
            else:
                cover = item["media"]["coverPath"]
                self._reply(200, {"success": True, "cover": cover})


_ACCOUNT = {
    "id": "u",
    "username": "soak",
    "type": "root",
    "isActive": True,
    "permissions": _PERMISSIONS,
    "librariesAccessible": [],
    "itemTagsSelected": [],
}


def _library(name: str) -> dict[str, Any]:
    folder = {"id": f"f-{name}", "fullPath": f"/abs/{name}", "libraryId": name}
    return {
        "id": name,
        "name": name.title(),
        "mediaType": "book",
        "folders": [folder],
        "settings": {"audiobooksOnly": False},
    }


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """A dropped connection is part of the script."""


def main() -> None:
    folder, port, works = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
    _Handler.shelf = Shelf(folder, works)
    server = _Server(("127.0.0.1", port), _Handler)
    print("ready", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
