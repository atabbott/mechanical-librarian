"""The README demo: the real service over a synthetic public-domain library.

Six public-domain works, each with what Audiobookshelf holds, what its EPUB
says and what Open Library and Google Books answer. The editions, identifiers,
files and cover images are synthetic and written here or drawn at run time.

Audiobookshelf is a small fake HTTP server on loopback in the calling process.
The service runs in a child process (`python -m tests.support.readme_demo`)
with five patches and nothing else changed: the provider clients answer
through an httpx MockTransport, provider cover downloads come from the same
table, the frontend is read from a given build, the deployment bootstrap is
the demo's own, and Current covers starts at Never, so Covers has a switch for
the owner to choose (#1418). Nothing reaches a live library, provider or service.
"""

from __future__ import annotations

import argparse
import functools
import io
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Literal
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from PIL import Image, ImageDraw, ImageFont

from mechanical_librarian.adapters import cover_evidence_observer, owner_previews
from mechanical_librarian.adapters.providers.remote_cover import (
    RemoteCover,
    RemoteCoverError,
)
from mechanical_librarian.bootstrap import composition
from mechanical_librarian.domain.owner_settings import OwnerSettingsDocument
from mechanical_librarian.domain.setup_state import SetupStateDocument
from mechanical_librarian.infrastructure.first_boot import FirstBootMode
from mechanical_librarian.infrastructure.settings_authority import (
    REVIEW_BOOTSTRAP_SCHEMA,
    BootstrapMount,
    ReviewBootstrap,
)
from mechanical_librarian.interfaces.web import app, react_assets, setup
from tests.support.epub_packages import epub_bytes
from tests.support.ports import ReservedPort

ROOT = Path(__file__).resolve().parents[2]
_complete_owner_document = SetupStateDocument.complete_owner_document
LIBRARY_ID = "lib-books"
SERVICE_ROOT = "/audiobookshelf/books"
AUDIOBOOKSHELF_KEY = "demo-audiobookshelf-key"
OWNER_PASSWORD = "public domain demo password"
CONTACT_EMAIL = "demo@example.com"
GOOGLE_BOOKS_KEY = "demo-google-books-key"
# What someone types into Audiobookshelf itself while the owner's choice for
# Pride and Prejudice waits to be written, so that write stops and asks again.
OUTSIDE_TITLE = "Pride and Prejudice (Annotated Edition)"

RGB = tuple[int, int, int]
CoverStyle = Literal["frame", "circle", "band", "split", "stripe"]


@dataclass(frozen=True, slots=True)
class CoverArt:
    style: CoverStyle
    background: RGB
    ink: RGB
    accent: RGB


@dataclass(frozen=True, slots=True)
class DemoBook:
    """One work: the library's current record, its file and the sources."""

    key: str
    isbn: str
    folder: str
    current_title: str
    current_authors: tuple[str, ...]
    current_year: str | None
    file_title: str
    file_creator: str
    year: str
    title: str
    authors: tuple[str, ...]
    publisher: str
    open_library_work: str
    open_library_edition: str
    # Open Library cover ids are admitted up to 2**31 - 1.
    open_library_cover: int
    google_id: str
    google_title: str
    art: CoverArt
    # A small current cover is also a poor copy, as a downloaded thumbnail is.
    current_cover_size: tuple[int, int] = (600, 900)

    @property
    def item_id(self) -> str:
        return f"li_{self.key}"

    def author_key(self, position: int) -> str:
        return f"OL{self.open_library_cover}{position}A"


BOOKS: tuple[DemoBook, ...] = (
    DemoBook(
        key="pride",
        isbn="9780000000101",
        folder="Jane Austen/Pride and Prejudice",
        current_title="Pride & Prejudice (Complete and Unabridged)",
        current_authors=("Jane Austen",),
        current_year=None,
        file_title="Pride and Prejudice",
        file_creator="Jane Austen",
        year="1813",
        title="Pride and Prejudice",
        authors=("Jane Austen",),
        publisher="T. Egerton",
        open_library_work="OL9000000101W",
        open_library_edition="OL9000000101M",
        open_library_cover=900000101,
        google_id="demo-pride",
        google_title="Pride and Prejudice: A Novel",
        art=CoverArt("frame", (244, 236, 220), (90, 40, 40), (150, 60, 60)),
    ),
    DemoBook(
        key="frankenstein",
        isbn="9780000000200",
        folder="Mary Shelley/Frankenstein",
        current_title="Frankenstein",
        current_authors=("Mary Shelley",),
        current_year="1818",
        file_title="Frankenstein; or, The Modern Prometheus",
        file_creator="Mary Wollstonecraft Shelley",
        year="1818",
        title="Frankenstein",
        authors=("Mary Shelley",),
        publisher="Lackington",
        open_library_work="OL9000000102W",
        open_library_edition="OL9000000102M",
        open_library_cover=900000102,
        google_id="demo-frankenstein",
        google_title="Frankenstein; or, The Modern Prometheus",
        art=CoverArt("circle", (28, 34, 40), (230, 226, 214), (120, 150, 140)),
        current_cover_size=(160, 240),
    ),
    DemoBook(
        key="moby",
        isbn="9780000000309",
        folder="Herman Melville/Moby-Dick",
        current_title="Moby-Dick",
        current_authors=(),
        current_year="1851",
        file_title="Moby-Dick; or, The Whale",
        file_creator="Herman Melville",
        year="1851",
        title="Moby-Dick",
        authors=("Herman Melville",),
        publisher="Harper & Brothers",
        open_library_work="OL9000000103W",
        open_library_edition="OL9000000103M",
        open_library_cover=900000103,
        google_id="demo-moby",
        google_title="Moby-Dick",
        art=CoverArt("band", (22, 58, 92), (240, 236, 224), (200, 170, 110)),
    ),
    DemoBook(
        key="sherlock",
        isbn="9780000000408",
        folder="Arthur Conan Doyle/The Adventures of Sherlock Holmes",
        current_title="The Adventures of Sherlock Holmes",
        current_authors=("Arthur Conan Doyle",),
        current_year=None,
        file_title="The Adventures of Sherlock Holmes",
        file_creator="Arthur Conan Doyle",
        year="1892",
        title="The Adventures of Sherlock Holmes",
        authors=("Arthur Conan Doyle",),
        publisher="George Newnes",
        open_library_work="OL9000000104W",
        open_library_edition="OL9000000104M",
        open_library_cover=900000104,
        google_id="demo-sherlock",
        google_title="The Adventures of Sherlock Holmes",
        art=CoverArt("split", (122, 30, 30), (245, 232, 210), (60, 15, 15)),
    ),
    DemoBook(
        key="little-women",
        isbn="9780000000507",
        folder="Louisa May Alcott/Little Women",
        current_title="Little Women",
        current_authors=("Louisa May Alcott",),
        current_year="1868",
        file_title="Little Women",
        file_creator="Louisa May Alcott",
        year="1868",
        title="Little Women",
        authors=("Louisa May Alcott",),
        publisher="Roberts Brothers",
        open_library_work="OL9000000105W",
        open_library_edition="OL9000000105M",
        open_library_cover=900000105,
        google_id="demo-little-women",
        google_title="Little Women",
        art=CoverArt("frame", (214, 226, 206), (48, 70, 52), (120, 150, 110)),
    ),
    DemoBook(
        key="alice",
        isbn="9780000000606",
        folder="Lewis Carroll/Alice's Adventures in Wonderland",
        current_title="Alice in Wonderland",
        current_authors=("Lewis Carroll",),
        current_year="1865",
        file_title="Alice's Adventures in Wonderland",
        file_creator="Lewis Carroll",
        year="1865",
        title="Alice's Adventures in Wonderland",
        authors=("Lewis Carroll",),
        publisher="Macmillan",
        open_library_work="OL9000000106W",
        open_library_edition="OL9000000106M",
        open_library_cover=900000106,
        google_id="demo-alice",
        google_title="Alice's Adventures in Wonderland",
        art=CoverArt("stripe", (250, 246, 232), (30, 60, 110), (210, 80, 80)),
    ),
)

_COVER_SIZE = (600, 900)
# Where the title starts and the author sits, as a share of the height.
_TITLE_TOP = {"split": 0.12, "band": 0.16, "circle": 0.12}
_AUTHOR_TOP = {"band": 0.66, "split": 0.80, "circle": 0.87}


def cover_image(book: DemoBook, size: tuple[int, int] = _COVER_SIZE) -> bytes:
    """Draw the book's cover with Pillow's bundled font, as a JPEG."""

    width, height = _COVER_SIZE
    art = book.art
    image = Image.new("RGB", _COVER_SIZE, art.background)
    draw = ImageDraw.Draw(image)
    if art.style == "frame":
        draw.rectangle((30, 30, width - 30, height - 30), outline=art.accent, width=6)
        draw.rectangle((46, 46, width - 46, height - 46), outline=art.accent, width=2)
    elif art.style == "band":
        draw.rectangle((0, height * 0.58, width, height * 0.80), fill=art.accent)
    elif art.style == "split":
        draw.rectangle((0, 0, width, height * 0.5), fill=art.accent)
    elif art.style == "circle":
        top = height * 0.42
        box = (width * 0.18, top, width * 0.82, top + width * 0.64)
        draw.ellipse(box, outline=art.accent, width=8)
    else:
        for left in range(0, width, 40):
            draw.rectangle((left, 0, left + 14, 70), fill=art.accent)
            draw.rectangle((left, height - 70, left + 14, height), fill=art.accent)
    title_font = ImageFont.load_default(size=66)
    author_font = ImageFont.load_default(size=30)
    lines: list[str] = []
    line = ""
    for word in book.title.split():
        trial = f"{line} {word}".strip()
        if line and draw.textlength(trial, font=title_font) > width * 0.78:
            lines.append(line)
            line = word
        else:
            line = trial
    lines.append(line)
    y = height * _TITLE_TOP.get(art.style, 0.22)
    for value in lines:
        x = (width - draw.textlength(value, font=title_font)) / 2
        draw.text(
            (x, y),
            value,
            font=title_font,
            fill=art.ink,
            stroke_width=1,
            stroke_fill=art.ink,
        )
        y += 78
    author = book.authors[0].upper()
    x = (width - draw.textlength(author, font=author_font)) / 2
    ink = art.background if art.style == "band" else art.ink
    y = height * _AUTHOR_TOP.get(art.style, 0.80)
    draw.text((x, y), author, font=author_font, fill=ink)
    if size != _COVER_SIZE:
        image = image.resize(size, Image.Resampling.LANCZOS)
    output = io.BytesIO()
    image.save(output, "JPEG", quality=88 if size == _COVER_SIZE else 35)
    return output.getvalue()


def _xml(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;")


def book_epub(book: DemoBook) -> bytes:
    """The book's EPUB file, whose package carries the file's own metadata."""

    package = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="id" version="3.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="id">urn:isbn:{book.isbn}</dc:identifier>
    <dc:title>{_xml(book.file_title)}</dc:title>
    <dc:creator>{_xml(book.file_creator)}</dc:creator>
    <dc:language>en</dc:language>
    <dc:date>{book.year}</dc:date>
    <dc:publisher>{_xml(book.publisher)}</dc:publisher>
    <meta property="dcterms:modified">2026-12-01T00:00:00Z</meta>
  </metadata>
  <manifest>
    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>
    <item id="chapter" href="chapter.xhtml" media-type="application/xhtml+xml"/>
  </manifest>
  <spine><itemref idref="chapter"/></spine>
</package>"""
    return epub_bytes(package=package.encode())


# ---------------------------------------------------------------- Audiobookshelf


class FakeAudiobookshelf:
    """The demo library behind Audiobookshelf's API, on 127.0.0.1.

    `edit_on_next_read` stands for someone editing a book in Audiobookshelf
    itself: the edit lands on the next read of that item, so a prepared write
    finds the book changed. `writes` records every PATCH and POST it accepts.
    """

    def __init__(self, media_root: Path, port: int = 0) -> None:
        self.items: dict[str, dict[str, object]] = {}
        self.covers: dict[str, bytes] = {}
        self.writes: list[str] = []
        self._edits: dict[str, str] = {}
        self._lock = threading.Lock()
        for index, book in enumerate(BOOKS):
            self.items[book.item_id] = _library_item(index, book, media_root)
            self.covers[book.item_id] = cover_image(book, book.current_cover_size)
        self._server = ThreadingHTTPServer(("127.0.0.1", port), _handler(self))
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def edit_on_next_read(self, item_id: str, title: str) -> None:
        with self._lock:
            self._edits[item_id] = title

    def forget_edits(self) -> None:
        with self._lock:
            self._edits.clear()

    def read_item(self, item_id: str) -> bytes | None:
        with self._lock:
            item = self.items.get(item_id)
            if item is None:
                return None
            title = self._edits.pop(item_id, None)
            if title is not None:
                _metadata(item)["title"] = title
                _touch(item)
            return json.dumps(item).encode()

    def list_items(self, limit: int, page: int) -> bytes:
        with self._lock:
            rows = [
                {
                    "id": item["id"],
                    "libraryId": LIBRARY_ID,
                    "updatedAt": item["updatedAt"],
                    "mediaType": "book",
                    "path": item["path"],
                    "media": item["media"],
                }
                for item in self.items.values()
            ]
            shown = rows[page * limit : (page + 1) * limit]
            return json.dumps(
                {"results": shown, "total": len(rows), "limit": limit, "page": page}
            ).encode()

    def update_media(self, item_id: str, body: dict[str, object]) -> bytes | None:
        with self._lock:
            item = self.items.get(item_id)
            if item is None:
                return None
            self.writes.append(f"PATCH /api/items/{item_id}/media")
            media = item["media"]
            assert type(media) is dict
            if "tags" in body:
                media["tags"] = body["tags"]
            changes = body.get("metadata", {})
            assert type(changes) is dict
            metadata = _metadata(item)
            for key, value in changes.items():
                if key in {"authors", "narrators"} and type(value) is list:
                    value = [
                        {"id": f"a-{n}", "name": v["name"] if type(v) is dict else v}
                        for n, v in enumerate(value)
                    ]
                metadata[key] = value
            _touch(item)
            return json.dumps({"updated": True, "libraryItem": item}).encode()

    def upload_cover(self, item_id: str, content: bytes) -> bytes | None:
        with self._lock:
            item = self.items.get(item_id)
            if item is None:
                return None
            self.writes.append(f"POST /api/items/{item_id}/cover")
            start = content.find(b"\r\n\r\n")
            end = content.rfind(b"\r\n--")
            self.covers[item_id] = content[start + 4 : end]
            _touch(item)
            media = item["media"]
            assert type(media) is dict
            return json.dumps({"success": True, "cover": media["coverPath"]}).encode()


def _metadata(item: dict[str, object]) -> dict[str, object]:
    media = item["media"]
    assert type(media) is dict
    metadata = media["metadata"]
    assert type(metadata) is dict
    return metadata


def _touch(item: dict[str, object]) -> None:
    updated = item["updatedAt"]
    assert type(updated) is int
    item["updatedAt"] = updated + 1000


def _library_item(index: int, book: DemoBook, media_root: Path) -> dict[str, object]:
    folder = media_root / book.folder
    folder.mkdir(parents=True, exist_ok=True)
    name = Path(book.folder).name + ".epub"
    data = book_epub(book)
    (folder / name).write_bytes(data)
    service_path = f"{SERVICE_ROOT}/{book.folder}"
    stamp = 1764547200000 + index
    ebook_file = {
        "ino": f"9{index:03d}1",
        "ebookFormat": "epub",
        "metadata": {
            "filename": name,
            "ext": ".epub",
            "path": f"{service_path}/{name}",
            "relPath": name,
            "size": len(data),
            "mtimeMs": stamp,
        },
    }
    metadata = {
        "title": book.current_title,
        "subtitle": None,
        "authors": [
            {"id": f"author-{index}-{n}", "name": author}
            for n, author in enumerate(book.current_authors)
        ],
        "narrators": [],
        "series": [],
        "genres": [],
        "publishedYear": book.current_year,
        "publishedDate": None,
        "publisher": None,
        "description": None,
        "isbn": None,
        "asin": None,
        "language": None,
        "explicit": False,
        "abridged": False,
    }
    return {
        "id": book.item_id,
        "ino": f"9{index:03d}0",
        "libraryId": LIBRARY_ID,
        "folderId": "fol-books",
        "path": service_path,
        "relPath": book.folder,
        "isFile": False,
        "mtimeMs": stamp,
        "addedAt": stamp,
        "updatedAt": stamp,
        "isMissing": False,
        "isInvalid": False,
        "mediaType": "book",
        "media": {
            "id": f"media_{book.key}",
            "metadata": metadata,
            "coverPath": f"/metadata/items/{book.item_id}/cover.jpg",
            "tags": [],
            "audioFiles": [],
            "chapters": [],
            "ebookFile": ebook_file,
        },
        "libraryFiles": [
            {
                "ino": ebook_file["ino"],
                "metadata": ebook_file["metadata"],
                "fileType": "ebook",
            }
        ],
    }


_LIBRARIES = {
    "libraries": [
        {
            "id": LIBRARY_ID,
            "name": "Books",
            "mediaType": "book",
            "folders": [
                {"id": "fol-books", "fullPath": SERVICE_ROOT, "libraryId": LIBRARY_ID}
            ],
            "settings": {"audiobooksOnly": False},
        }
    ]
}
_ME = {
    "id": "user-root",
    "username": "demo",
    "type": "root",
    "isActive": True,
    "permissions": {
        "update": True,
        "upload": True,
        "delete": False,
        "download": True,
        "accessAllLibraries": True,
        "accessAllTags": True,
        "accessExplicitContent": True,
    },
    "librariesAccessible": [],
    "itemTagsSelected": [],
}
_ITEM_ROUTE = re.compile(r"/api/items/([^/]+)(/media|/cover)?")


def _handler(fake: FakeAudiobookshelf) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _send(
            self, status: int, body: bytes = b"", content_type: str = "application/json"
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorised(self) -> bool:
            return self.headers.get("Authorization") == f"Bearer {AUDIOBOOKSHELF_KEY}"

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length", "0")))

        def do_GET(self) -> None:
            parts = urlsplit(self.path)
            item = _ITEM_ROUTE.fullmatch(parts.path)
            if item is not None and item.group(2) == "/cover":
                cover = fake.covers.get(item.group(1))
                if cover is None:
                    return self._send(404)
                return self._send(200, cover, "image/jpeg")
            if not self._authorised():
                return self._send(401)
            if parts.path == "/api/libraries":
                return self._send(200, json.dumps(_LIBRARIES).encode())
            if parts.path == "/api/me":
                return self._send(200, json.dumps(_ME).encode())
            if parts.path == f"/api/libraries/{LIBRARY_ID}/items":
                query = parse_qs(parts.query)
                limit = int(query.get("limit", ["100"])[0] or 100)
                page = int(query.get("page", ["0"])[0] or 0)
                return self._send(200, fake.list_items(limit, page))
            found = None if item is None else fake.read_item(item.group(1))
            if item is None or item.group(2) is not None or found is None:
                return self._send(404)
            return self._send(200, found)

        def do_PATCH(self) -> None:
            if not self._authorised():
                return self._send(401)
            item = _ITEM_ROUTE.fullmatch(urlsplit(self.path).path)
            body = json.loads(self._body() or b"{}")
            if item is None or item.group(2) != "/media" or type(body) is not dict:
                return self._send(404)
            answer = fake.update_media(item.group(1), body)
            return self._send(404) if answer is None else self._send(200, answer)

        def do_POST(self) -> None:
            if not self._authorised():
                return self._send(401)
            item = _ITEM_ROUTE.fullmatch(urlsplit(self.path).path)
            content = self._body()
            if item is None or item.group(2) != "/cover":
                return self._send(404)
            answer = fake.upload_cover(item.group(1), content)
            return self._send(404) if answer is None else self._send(200, answer)

    return Handler


# ---------------------------------------------------------------- providers


def _plain(value: str) -> str:
    folded = value.lower().replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", folded).split())


def _book_named(title: str) -> DemoBook | None:
    wanted = _plain(title)
    if not wanted:
        return None
    for book in BOOKS:
        for name in (
            book.title,
            book.file_title,
            book.current_title,
            book.google_title,
        ):
            have = _plain(name)
            if wanted in have or have in wanted:
                return book
    return None


def _book_with_isbn(query: str) -> DemoBook | None:
    found = re.fullmatch(r"isbn:([0-9X]+)", query)
    if found is None:
        return None
    return next((book for book in BOOKS if book.isbn == found.group(1)), None)


def _json(value: object, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=value)


def _open_library_search(request: httpx.Request) -> httpx.Response:
    query = request.url.params.get("q", "")
    if re.fullmatch(r"isbn:([0-9X]+)", query):
        book = _book_with_isbn(query)
    else:
        quoted = query.split('"')
        title = request.url.params.get("title") or (
            quoted[1] if len(quoted) > 1 else ""
        )
        book = _book_named(title)
    if book is None:
        return _json({"numFound": 0, "docs": []})
    doc = {
        "key": f"/works/{book.open_library_work}",
        "author_name": list(book.authors),
        "author_key": [book.author_key(n) for n in range(len(book.authors))],
        "publisher": [book.publisher],
        "publish_date": [book.year],
        "language": ["eng"],
        "edition_key": [book.open_library_edition],
        "editions": {
            "docs": [
                {"key": f"/books/{book.open_library_edition}", "isbn": [book.isbn]}
            ]
        },
    }
    return _json({"numFound": 1, "docs": [doc]})


def _open_library_record(book: DemoBook, path: str) -> httpx.Response | None:
    authors = range(len(book.authors))
    if path == f"/books/{book.open_library_edition}.json":
        return _json(
            {
                "key": f"/books/{book.open_library_edition}",
                "works": [{"key": f"/works/{book.open_library_work}"}],
                "title": book.title,
                "publish_date": book.year,
                "publishers": [book.publisher],
                "languages": [{"key": "/languages/eng"}],
                "authors": [{"key": f"/authors/{book.author_key(n)}"} for n in authors],
                "covers": [book.open_library_cover],
                "isbn_13": [book.isbn],
                "revision": 3,
                "last_modified": {
                    "type": "/type/datetime",
                    "value": "2026-11-02T03:04:05.000000",
                },
                "physical_format": "eBook",
            }
        )
    if path == f"/works/{book.open_library_work}.json":
        return _json(
            {
                "key": f"/works/{book.open_library_work}",
                "title": book.title,
                "authors": [
                    {
                        "author": {"key": f"/authors/{book.author_key(n)}"},
                        "type": {"key": "/type/author_role"},
                    }
                    for n in authors
                ],
                "covers": [book.open_library_cover],
                "first_publish_date": book.year,
                "revision": 4,
                "last_modified": {
                    "type": "/type/datetime",
                    "value": "2026-11-03T03:04:05.000000",
                },
            }
        )
    for n, name in enumerate(book.authors):
        key = book.author_key(n)
        if path == f"/authors/{key}.json":
            return _json({"key": f"/authors/{key}", "name": name, "revision": 2})
    return None


def _open_library(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/search.json":
        return _open_library_search(request)
    for book in BOOKS:
        answer = _open_library_record(book, request.url.path)
        if answer is not None:
            return answer
    return _json({"error": "notfound"}, 404)


def _google_books(request: httpx.Request) -> httpx.Response:
    query = request.url.params.get("q", "")
    if re.fullmatch(r"isbn:([0-9X]+)", query):
        book = _book_with_isbn(query)
    else:
        found = re.search(r'intitle:"?([^"+]+)', query)
        book = _book_named(query if found is None else found.group(1))
    if book is None:
        return _json({"totalItems": 0})
    volume = {
        "id": book.google_id,
        "volumeInfo": {
            "title": book.google_title,
            "authors": list(book.authors),
            "publishedDate": book.year,
            "publisher": book.publisher,
            "printType": "BOOK",
            "industryIdentifiers": [{"type": "ISBN_13", "identifier": book.isbn}],
            "language": "en",
        },
    }
    return _json({"totalItems": 1, "items": [volume]})


def provider_answer(request: httpx.Request) -> httpx.Response:
    """Answer as Open Library or Google Books; any other host is unreachable."""

    if request.url.host == "openlibrary.org":
        return _open_library(request)
    if request.url.host == "www.googleapis.com":
        return _google_books(request)
    raise httpx.ConnectError("no demo route for this host", request=request)


_COVER_ROUTE = re.compile(r"/b/id/([0-9]+)-L\.jpg")


def demo_remote_cover(
    url: str,
    *,
    deadline: object = None,
    redirects: object = None,
    user_agent: object = None,
) -> RemoteCover:
    """Serve an Open Library cover download from the demo table."""

    found = _COVER_ROUTE.search(url)
    for book in BOOKS:
        if found is not None and book.open_library_cover == int(found.group(1)):
            return RemoteCover(url, "image/jpeg", cover_image(book))
    raise RemoteCoverError("remote cover unavailable")


# ---------------------------------------------------------------- the service

PROVIDER_CLIENTS = (
    "audible_catalog_client",
    "audiosilo_client",
    "audnexus_client",
    "google_books_client",
    "hardcover_client",
    "hardcover_client_token",
    "inventaire_client",
    "itunes_search_client",
    "open_library_client",
)


@contextmanager
def demo_service(root: Path, port: int, assets: Path | None) -> Iterator[None]:
    """Point the real service in this process at the demo library."""

    bootstrap = ReviewBootstrap(
        schema_version=REVIEW_BOOTSTRAP_SCHEMA,
        canonical_origin=f"http://127.0.0.1:{port}",
        mounts=[
            BootstrapMount(
                name="books",
                container_path=str(root / "media" / "books"),
                service_path=SERVICE_ROOT,
                read_only=True,
            )
        ],
    )
    transport = httpx.MockTransport(provider_answer)
    with ExitStack() as stack:
        for name in PROVIDER_CLIENTS:
            client = functools.partial(getattr(composition, name), transport=transport)
            stack.enter_context(patch.object(composition, name, client))
        for module in (cover_evidence_observer, owner_previews):
            stack.enter_context(
                patch.object(module, "fetch_remote_cover", demo_remote_cover)
            )
        if assets is not None:
            loader = functools.partial(react_assets.ReactAssetLoader, assets)
            # The setup pages and the review pages each make their own loader.
            for module in (app, setup):
                stack.enter_context(patch.object(module, "ReactAssetLoader", loader))
        stack.enter_context(
            patch.object(
                composition,
                "resolve_review_bootstrap",
                functools.partial(_fixed_bootstrap, bootstrap),
            )
        )
        stack.enter_context(
            patch.object(
                SetupStateDocument,
                "complete_owner_document",
                _keep_covers_for_the_owner,
            )
        )
        yield


def serve(root: Path, port: int, assets: Path | None) -> None:
    """Run the real service over the demo until it is stopped (the child)."""

    data = root / "data"
    with demo_service(root, port, assets):
        composition.run_review_server(
            data / "config.json",
            data / "application.sqlite3",
            data / "catalogue.sqlite3",
            data / "artifacts",
            "127.0.0.1",
            port,
            first_boot_mode=FirstBootMode.INITIALIZE_SETUP,
        )


def _keep_covers_for_the_owner(state: SetupStateDocument) -> OwnerSettingsDocument:
    """The document setup completes with, its Current covers at Never."""

    document = _complete_owner_document(state)
    preferences = document.cover_preferences.model_copy(
        update={"current_protection": "proposals_only"}
    )
    return document.model_copy(update={"cover_preferences": preferences})


def _fixed_bootstrap(
    bootstrap: ReviewBootstrap, _environment: Mapping[str, str]
) -> ReviewBootstrap:
    return bootstrap


class DemoStartError(RuntimeError):
    """The demo service stopped or did not answer before its deadline.

    The message holds the end of its log as written; `log` is the file, for a
    caller that must show it cleaned.
    """

    def __init__(self, log: Path) -> None:
        super().__init__(f"the demo service did not start:\n{_tail(log)}")
        self.log = log


@dataclass(slots=True)
class RunningDemo:
    origin: str
    audiobookshelf: FakeAudiobookshelf
    claim_token: str
    log: Path = field(repr=False)


# The service is on loopback, so no proxy from the environment applies.
_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _ready(origin: str) -> bool:
    try:
        with _LOCAL.open(origin + "/health/ready", timeout=2) as response:
            return bool(response.status == 200)
    except (OSError, urllib.error.URLError):
        return False


def _tail(log: Path) -> str:
    try:
        return "\n".join(log.read_text(errors="replace").splitlines()[-40:])
    except OSError:
        return ""


@contextmanager
def running_demo(root: Path, assets: Path | None = None) -> Iterator[RunningDemo]:
    """Start the fake library here and the service in a child process.

    `root` is an empty directory the demo owns. The child is stopped with
    SIGTERM, and killed if it has not stopped 30 seconds later. It also stops
    itself when its stdin closes, so it does not outlive this process.
    """

    media = root / "media" / "books"
    media.mkdir(parents=True)
    (root / "data").mkdir(mode=0o700)
    fake = FakeAudiobookshelf(media)
    fake.start()
    port = ReservedPort()
    origin = f"http://127.0.0.1:{port.number}"
    log = root / "server.log"
    command = [sys.executable, "-m", "tests.support.readme_demo"]
    command += ["--root", str(root), "--port", str(port.number)]
    if assets is not None:
        command += ["--assets", str(assets)]
    token = root / "data" / "private" / "setup-claim-token"
    with ExitStack() as stack:
        stack.callback(fake.close)
        output = stack.enter_context(log.open("wb"))
        port.release()
        # The child stops itself when this pipe closes, which it does when
        # this process ends in any way, so a parent killed outright leaves no
        # service behind.
        child = subprocess.Popen(
            command, cwd=ROOT, stdin=subprocess.PIPE, stdout=output, stderr=output
        )
        stack.callback(_stop, child)
        deadline = time.monotonic() + 120
        while not (token.is_file() and _ready(origin)):
            if child.poll() is not None or time.monotonic() > deadline:
                raise DemoStartError(log)
            time.sleep(0.2)
        yield RunningDemo(origin, fake, token.read_text().strip(), log)


def _stop(child: subprocess.Popen[bytes]) -> None:
    if child.stdin is not None:
        child.stdin.close()
    if child.poll() is None:
        child.send_signal(signal.SIGTERM)
        try:
            child.wait(timeout=30)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()


def _step(client: httpx.Client, path: str, body: Mapping[str, object]) -> None:
    """Send one setup step at the current revision."""

    state = client.get("/api/setup/state")
    assert state.status_code == 200, state.text
    client.headers["x-csrf-token"] = state.json()["csrf_token"]
    response = client.post(
        path, json={"expected_revision": state.json()["revision"], **body}
    )
    assert response.status_code in (200, 202), (path, response.text)


def set_up_demo(client: httpx.Client, demo: RunningDemo) -> None:
    """Take the running demo through first setup and start its preparation."""

    claim = client.get("/api/setup/claim").json()
    login = client.post(
        "/api/setup/session",
        headers={"x-setup-nonce": claim["nonce"]},
        json={
            "password": OWNER_PASSWORD,
            "confirmation": OWNER_PASSWORD,
            "expected_revision": claim["revision"],
            "claim_token": demo.claim_token,
        },
    )
    assert login.status_code == 200, login.text
    connection = {
        "name": "primary",
        "endpoint": demo.audiobookshelf.endpoint,
        "key": AUDIOBOOKSHELF_KEY,
    }
    _step(client, "/api/setup/connect", connection)
    library = {"name": "books", "library_id": LIBRARY_ID, "media_kind": "book"}
    _step(client, "/api/setup/libraries", {"libraries": [library]})
    open_library = {
        "name": "open",
        "adapter": "open_library",
        "enabled": True,
        "cover_enabled": True,
        "contact_email": CONTACT_EMAIL,
        "key": None,
    }
    google_books = {
        "name": "google",
        "adapter": "google_books",
        "enabled": True,
        "cover_enabled": False,
        "contact_email": None,
        "key": GOOGLE_BOOKS_KEY,
    }
    _step(client, "/api/setup/providers", {"providers": [open_library, google_books]})
    _step(client, "/api/setup/reviewer", {"outcome": "skipped"})
    _step(client, "/api/setup/kick-off", {})


def prepared_state(client: httpx.Client) -> str:
    """How the first preparation ended, once it has."""

    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        response = client.get("/api/v1/review-preparation")
        if response.status_code == 200:
            presentation = response.json()["presentation"] or {}
            state = presentation.get("state", "")
            if state.startswith("completed"):
                return str(state)
        time.sleep(1)
    raise AssertionError("preparation did not finish in 180 seconds")


def main(arguments: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m tests.support.readme_demo")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--assets", type=Path)
    values = parser.parse_args(arguments)
    threading.Thread(target=_stop_when_parent_ends, daemon=True).start()
    serve(values.root, values.port, values.assets)


def _stop_when_parent_ends() -> None:
    """Stop this child once its stdin closes: the parent ended or let go."""

    sys.stdin.buffer.read()
    os.kill(os.getpid(), signal.SIGTERM)


if __name__ == "__main__":
    main()
