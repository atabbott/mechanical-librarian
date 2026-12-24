"""Build and check the library for the private LibraForge benchmark run (#1882).

A workbench instrument, deliberately not part of the installed product. The
public LibraForge benchmark lists 4,044 audiobooks by their original folder,
file name, embedded tags and length in minutes. This tool rebuilds that
library as silent audio on the owner's computer, so a throwaway
Audiobookshelf library and a report-only install can be run over it and
scored with ``scripts/libraforge_score.py``. The method and the run are in
``docs/operations/libraforge-benchmark.md``.

Subcommands:

``fetch``
    Download ``benchmark-books.json`` from the benchmark's ``gh-pages`` branch
    into a private folder (700, file 600) and print its SHA-256 and counts.
``generate``
    Write every listed book (or a seeded sample of them) at its full length,
    at its original path, with its original tags. MP4 files (``m4b``,
    ``m4a``) are written directly: one silent AAC frame repeated for the
    book's length, a constant sample size so no per-frame table is stored,
    and the tags as ``mdta`` keys, the way the benchmark's own mock files
    carry them. That costs about 113 KB per hour of audio and no encoding.
    The few MP3 and Ogg books are encoded by ``ffmpeg`` at 8 kHz mono.
``verify``
    Read every generated file with the product's own probe
    (``run_probe_child``, the path ``bootstrap.probe_shim`` bounds) and check
    that the duration it reports is the book's length and that every listed
    tag reads back unchanged.
``feed``
    Move the listed books, and nothing else, from a staging folder into the
    library folder a few at a time, so preparation sends providers requests at a steady, low rate,
    and optionally ask Audiobookshelf to scan after each batch.

The book list holds titles, authors and paths. Every output path is refused
inside this checkout, so no list, library or result can be committed; the
book list and results stay owner-only. Nothing here sends a request to an AI
reviewer.

Usage:
    uv run python scripts/libraforge_benchmark.py fetch --out ~/libraforge
    uv run python scripts/libraforge_benchmark.py generate \\
        --books ~/libraforge/benchmark-books.json --library ~/libraforge/staging \\
        [--sample 50 --seed 1882]
    uv run python scripts/libraforge_benchmark.py verify \\
        --books ~/libraforge/benchmark-books.json --library ~/libraforge/staging
    uv run python scripts/libraforge_benchmark.py feed \\
        --books ~/libraforge/benchmark-books.json \\
        --staging ~/libraforge/staging --library ~/libraforge/library \\
        --per-hour 150 [--abs-url http://localhost:13378 \\
        --abs-token-file ~/libraforge/abs-token --abs-library-id ID]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TextIO

import httpx

BOOK_LIST_URL = (
    "https://raw.githubusercontent.com/coconautilus17/LibraForge/"
    "gh-pages/benchmark-books.json"
)
BOOK_LIST_NAME = "benchmark-books.json"
# The published list is about 9.4 MB; a list past this is not the benchmark.
MAX_BOOK_LIST_BYTES = 64 * 1024 * 1024
MAX_BOOKS = 20_000
# Each book's length is stated to a tenth of a minute, so a file within one
# AAC frame (0.128 s) of it is the book's length to the product's 90-second
# runtime band many times over.
SAMPLE_RATE = 8_000
FRAME_SAMPLES = 1_024
# One silent AAC-LC frame (single channel element, all-zero spectrum, end
# marker) as FFmpeg's encoder emits it for digital silence at 8 kHz mono.
SILENT_AAC_FRAME = bytes.fromhex("01182007")
# AudioSpecificConfig: AAC-LC (2), 8 kHz (index 11), one channel.
AUDIO_SPECIFIC_CONFIG = bytes.fromhex("1588")
MP4_SUFFIXES = frozenset({".m4b", ".m4a"})
ENCODED_SUFFIXES = {
    ".mp3": ("-c:a", "libmp3lame", "-b:a", "8k", "-id3v2_version", "3"),
    ".ogg": ("-c:a", "libopus", "-b:a", "6k"),
}
# A probe reading within this of the stated length counts as the book's
# length. It covers the last partial frame and the list's 0.1-minute rounding.
DURATION_TOLERANCE_SECONDS = 1.0
_CHECKOUT = Path(__file__).resolve().parents[1]
_SCAN_TIMEOUT_SECONDS = 30
_LIBRARY_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class BenchmarkError(Exception):
    """A refusal with one plain sentence for the person running the tool."""


@dataclass(frozen=True, slots=True)
class Book:
    """One listed audiobook: where its file goes, how long it is, its tags."""

    index: int
    folder: str
    file: str
    minutes: float
    tags: tuple[tuple[str, str], ...]

    @property
    def relative_path(self) -> PurePosixPath:
        return PurePosixPath(self.folder) / self.file

    @property
    def seconds(self) -> float:
        return self.minutes * 60.0


def refuse_inside_checkout(path: Path) -> Path:
    """Resolve an output path and refuse it inside this repository checkout."""
    resolved = path.expanduser().resolve()
    if resolved == _CHECKOUT or _CHECKOUT in resolved.parents:
        raise BenchmarkError(
            "Choose a folder outside the repository checkout, so nothing from "
            "the benchmark can be committed."
        )
    return resolved


def _safe_component(value: object, what: str) -> str:
    if (
        type(value) is not str
        or not value
        or value in {".", ".."}
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or len(value.encode("utf-8")) > 255
    ):
        raise BenchmarkError(f"The book list has an unusable {what}.")
    return value


def _folder(value: object) -> str:
    if type(value) is not str or value.startswith("/"):
        raise BenchmarkError("The book list has an unusable folder.")
    parts = value.split("/")
    for part in parts:
        _safe_component(part, "folder")
    return value


def _tags(value: object) -> tuple[tuple[str, str], ...]:
    if type(value) is not dict:
        raise BenchmarkError("The book list has unusable tags.")
    tags: list[tuple[str, str]] = []
    for key, text in value.items():
        if (
            type(key) is not str
            or not key
            or not key.isascii()
            or not key.isprintable()
            or "=" in key
            or type(text) is not str
            or "\x00" in text
        ):
            raise BenchmarkError("The book list has unusable tags.")
        tags.append((key, text))
    return tuple(tags)


def _book(index: int, entry: object) -> Book:
    if type(entry) is not dict:
        raise BenchmarkError("The book list has an entry that is not a book.")
    minutes = entry.get("minutes")
    if not (type(minutes) is int or type(minutes) is float) or not 0 < minutes < 10_080:
        raise BenchmarkError("The book list has an unusable length.")
    return Book(
        index=index,
        folder=_folder(entry.get("folder")),
        file=_safe_component(entry.get("file"), "file name"),
        minutes=float(minutes),
        tags=_tags(entry.get("tags")),
    )


def parse_book_list(document: object) -> tuple[Book, ...]:
    """Validate the list's shape and every path it would create."""
    books = document.get("books") if type(document) is dict else None
    if type(books) is not list or not 0 < len(books) <= MAX_BOOKS:
        raise BenchmarkError("This is not the LibraForge book list.")
    parsed = tuple(_book(index, entry) for index, entry in enumerate(books))
    paths = Counter(str(book.relative_path).casefold() for book in parsed)
    if any(count > 1 for count in paths.values()):
        raise BenchmarkError("The book list names one path twice.")
    # The scorer finds a book by its folder, so one folder holds one book.
    folders = Counter(book.folder.casefold() for book in parsed)
    if any(count > 1 for count in folders.values()):
        raise BenchmarkError("The book list puts two books in one folder.")
    return parsed


def read_book_list(path: Path) -> tuple[Book, ...]:
    try:
        size = path.stat().st_size
        if size > MAX_BOOK_LIST_BYTES:
            raise BenchmarkError("The book list is too large.")
        document = json.loads(path.read_bytes())
    except OSError as error:
        raise BenchmarkError("The book list cannot be read.") from error
    except (RecursionError, ValueError) as error:
        raise BenchmarkError("The book list is not valid JSON.") from error
    return parse_book_list(document)


def select_books(
    books: Sequence[Book], sample: int | None, seed: int
) -> tuple[Book, ...]:
    """All books, or a seeded sample of them in list order."""
    if sample is None or sample >= len(books):
        return tuple(books)
    chosen = random.Random(seed).sample(range(len(books)), sample)
    return tuple(books[index] for index in sorted(chosen))


# --- MP4 writing -----------------------------------------------------------


def _box(kind: bytes, *payload: bytes) -> bytes:
    body = b"".join(payload)
    return struct.pack(">I4s", 8 + len(body), kind) + body


def _full_box(kind: bytes, version: int, flags: int, *payload: bytes) -> bytes:
    return _box(kind, struct.pack(">I", (version << 24) | flags), *payload)


def _descriptor(tag: int, body: bytes) -> bytes:
    """An MPEG-4 descriptor with the four-byte length FFmpeg writes."""
    length = len(body)
    encoded = bytes(
        [
            0x80 | ((length >> 21) & 0x7F),
            0x80 | ((length >> 14) & 0x7F),
            0x80 | ((length >> 7) & 0x7F),
            length & 0x7F,
        ]
    )
    return bytes([tag]) + encoded + body


def _esds() -> bytes:
    decoder_specific = _descriptor(0x05, AUDIO_SPECIFIC_CONFIG)
    # objectTypeIndication 0x40 (MPEG-4 audio), streamType 5 (audio) << 2 | 1.
    decoder_config = _descriptor(
        0x04,
        struct.pack(">BB", 0x40, 0x15)
        + (0).to_bytes(3, "big")
        + struct.pack(">II", 8_000, 8_000)
        + decoder_specific,
    )
    sync_layer = _descriptor(0x06, b"\x02")
    elementary = _descriptor(
        0x03, struct.pack(">HB", 1, 0) + decoder_config + sync_layer
    )
    return _full_box(b"esds", 0, 0, elementary)


def _sample_table(frames: int, data_offset: int) -> bytes:
    mp4a = _box(
        b"mp4a",
        b"\x00" * 6,
        struct.pack(">H", 1),
        b"\x00" * 8,
        struct.pack(">HHHH", 1, 16, 0, 0),
        struct.pack(">I", SAMPLE_RATE << 16),
        _esds(),
    )
    return _box(
        b"stbl",
        _full_box(b"stsd", 0, 0, struct.pack(">I", 1), mp4a),
        _full_box(b"stts", 0, 0, struct.pack(">III", 1, frames, FRAME_SAMPLES)),
        _full_box(b"stsc", 0, 0, struct.pack(">IIII", 1, 1, frames, 1)),
        # A non-zero sample size states every frame's size once.
        _full_box(b"stsz", 0, 0, struct.pack(">II", len(SILENT_AAC_FRAME), frames)),
        _full_box(b"stco", 0, 0, struct.pack(">II", 1, data_offset)),
    )


def _metadata(tags: Iterable[tuple[str, str]]) -> bytes:
    """Tags as QuickTime ``mdta`` keys, as FFmpeg's ``use_metadata_tags`` writes."""
    pairs = list(tags)
    if not pairs:
        return b""
    keys = _full_box(
        b"keys",
        0,
        0,
        struct.pack(">I", len(pairs)),
        *(
            struct.pack(">I4s", 8 + len(key.encode()), b"mdta") + key.encode()
            for key, _ in pairs
        ),
    )
    items = b"".join(
        struct.pack(">II", 8 + 16 + len(text.encode("utf-8")), position)
        + _box(b"data", struct.pack(">II", 1, 0), text.encode("utf-8"))
        for position, (_, text) in enumerate(pairs, start=1)
    )
    handler = _full_box(b"hdlr", 0, 0, b"\x00" * 4, b"mdta", b"\x00" * 12, b"\x00")
    return _box(b"udta", _full_box(b"meta", 0, 0, handler, keys, _box(b"ilst", items)))


def _movie(frames: int, data_offset: int, tags: Iterable[tuple[str, str]]) -> bytes:
    ticks = frames * FRAME_SAMPLES
    milliseconds = math.ceil(ticks * 1000 / SAMPLE_RATE)
    matrix = struct.pack(">9I", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
    mvhd = _full_box(
        b"mvhd",
        1,
        0,
        struct.pack(">QQIQ", 0, 0, 1000, milliseconds),
        struct.pack(">IH", 0x10000, 0x0100),
        b"\x00" * 10,
        matrix,
        b"\x00" * 24,
        struct.pack(">I", 2),
    )
    tkhd = _full_box(
        b"tkhd",
        1,
        3,
        struct.pack(">QQIIQ", 0, 0, 1, 0, milliseconds),
        b"\x00" * 8,
        struct.pack(">HHHH", 0, 0, 0x0100, 0),
        matrix,
        struct.pack(">II", 0, 0),
    )
    # Language "und", packed as three five-bit letters.
    language = ((ord("u") - 0x60) << 10) | ((ord("n") - 0x60) << 5) | (ord("d") - 0x60)
    mdhd = _full_box(
        b"mdhd", 1, 0, struct.pack(">QQIQHH", 0, 0, SAMPLE_RATE, ticks, language, 0)
    )
    hdlr = _full_box(
        b"hdlr", 0, 0, b"\x00" * 4, b"soun", b"\x00" * 12, b"SoundHandler\x00"
    )
    dinf = _box(
        b"dinf",
        _full_box(b"dref", 0, 0, struct.pack(">I", 1), _full_box(b"url ", 0, 1)),
    )
    minf = _box(
        b"minf",
        _full_box(b"smhd", 0, 0, b"\x00" * 4),
        dinf,
        _sample_table(frames, data_offset),
    )
    trak = _box(b"trak", tkhd, _box(b"mdia", mdhd, hdlr, minf))
    return _box(b"moov", mvhd, trak, _metadata(tags))


def frames_for(seconds: float) -> int:
    return max(1, math.ceil(seconds * SAMPLE_RATE / FRAME_SAMPLES))


def write_mp4(target: Path, seconds: float, tags: Iterable[tuple[str, str]]) -> int:
    """Write one silent MP4 audiobook of this length; return its size."""
    frames = frames_for(seconds)
    ftyp = _box(b"ftyp", b"isom", struct.pack(">I", 512), b"isomiso2mp41")
    mdat_header = struct.pack(">I4s", 8 + frames * len(SILENT_AAC_FRAME), b"mdat")
    data_offset = len(ftyp) + len(mdat_header)
    movie = _movie(frames, data_offset, tags)
    chunk = SILENT_AAC_FRAME * 65_536
    with target.open("wb") as handle:
        handle.write(ftyp)
        handle.write(mdat_header)
        remaining = frames
        while remaining:
            step = min(remaining, 65_536)
            handle.write(chunk if step == 65_536 else SILENT_AAC_FRAME * step)
            remaining -= step
        handle.write(movie)
    return target.stat().st_size


def write_encoded(target: Path, seconds: float, tags: Iterable[tuple[str, str]]) -> int:
    """Encode one silent MP3 or Ogg file of this length with FFmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise BenchmarkError("Install FFmpeg to write the MP3 and Ogg books.")
    metadata = [part for key, text in tags for part in ("-metadata", f"{key}={text}")]
    command = [
        ffmpeg,
        "-v",
        "error",
        "-nostdin",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"anullsrc=r={SAMPLE_RATE}:cl=mono",
        "-t",
        f"{seconds:.3f}",
        *ENCODED_SUFFIXES[target.suffix.lower()],
        *metadata,
        "-f",
        "mp3" if target.suffix.lower() == ".mp3" else "ogg",
        str(target),
    ]
    result = subprocess.run(command, capture_output=True, check=False)
    if result.returncode != 0:
        raise BenchmarkError("FFmpeg could not write one of the MP3 or Ogg books.")
    return target.stat().st_size


def write_book(library: Path, book: Book) -> int:
    """Write one book atomically at its path under the library folder.

    A failure names the book by its place in the list, never by its path,
    which holds its title.
    """
    destination = library.joinpath(*book.relative_path.parts)
    suffix = destination.suffix.lower()
    if suffix not in MP4_SUFFIXES and suffix not in ENCODED_SUFFIXES:
        raise BenchmarkError("The book list names a file type this tool cannot write.")
    try:
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        descriptor, temporary = tempfile.mkstemp(
            dir=destination.parent, prefix=".partial-", suffix=destination.suffix
        )
        os.close(descriptor)
        staged = Path(temporary)
        try:
            writer = write_mp4 if suffix in MP4_SUFFIXES else write_encoded
            size = writer(staged, book.seconds, book.tags)
            staged.chmod(0o644)
            os.replace(staged, destination)
        finally:
            staged.unlink(missing_ok=True)
    except OSError as error:
        raise BenchmarkError(
            f"Book {book.index + 1} of the list cannot be written ({error.strerror})."
        ) from error
    return size


def generate(
    books: Sequence[Book], library: Path, output: TextIO, *, resume: bool
) -> dict[str, object]:
    library.mkdir(parents=True, exist_ok=True, mode=0o755)
    if not resume and any(library.iterdir()):
        raise BenchmarkError(
            "The library folder is not empty. Give an empty folder, or --resume "
            "to keep the books already written."
        )
    written = skipped = total_bytes = 0
    started = time.monotonic()
    for position, book in enumerate(books, start=1):
        destination = library.joinpath(*book.relative_path.parts)
        if resume and destination.is_file():
            skipped += 1
            total_bytes += destination.stat().st_size
            continue
        total_bytes += write_book(library, book)
        written += 1
        if position % 250 == 0:
            print(f"{position} of {len(books)} books", file=output, flush=True)
    hours = sum(book.minutes for book in books) / 60
    return {
        "books": len(books),
        "written": written,
        "already_present": skipped,
        "bytes": total_bytes,
        "audio_hours": round(hours, 1),
        "bytes_per_hour": round(total_bytes / hours) if hours else None,
        "seconds": round(time.monotonic() - started, 1),
        "suffixes": dict(Counter(book.relative_path.suffix.lower() for book in books)),
    }


# --- Verification with the product's own probe ------------------------------


def _probe(path: Path) -> dict[str, object] | None:
    """The product's probe document for one file, or None when it refused."""
    from mechanical_librarian.adapters.evidence_extractors.process import (
        run_probe_child,
    )
    from mechanical_librarian.domain.audio_inspection import (
        AudioInspectionLimits,
        AudioInspectionOutcome,
    )

    descriptor = os.open(path, os.O_RDONLY)
    try:
        document, outcome = run_probe_child(descriptor, AudioInspectionLimits())
    finally:
        os.close(descriptor)
    if outcome is not AudioInspectionOutcome.SUCCESS or document is None:
        return None
    parsed = json.loads(document)
    return parsed if type(parsed) is dict else None


def check_book(
    library: Path,
    book: Book,
    probe: Callable[[Path], dict[str, object] | None] = _probe,
) -> str:
    """One closed verdict: ``ok``, ``missing``, ``refused``, ``length`` or ``tags``."""
    from mechanical_librarian.domain.audio_inspection import normalize_duration_seconds

    path = library.joinpath(*book.relative_path.parts)
    if not path.is_file():
        return "missing"
    document = probe(path)
    container = document.get("format") if document else None
    if type(container) is not dict:
        return "refused"
    try:
        seconds = float(normalize_duration_seconds(str(container.get("duration"))))
    except ValueError:
        return "length"
    if abs(seconds - book.seconds) > DURATION_TOLERANCE_SECONDS:
        return "length"
    # Ogg keeps its comments on the stream; MP4 and MP3 keep them on the
    # container, which wins where both state a key.
    streams = document.get("streams") if document else None
    sources = (
        [stream.get("tags") for stream in streams if type(stream) is dict]
        if type(streams) is list
        else []
    )
    read: dict[str, object] = {}
    for tags in [*sources, container.get("tags")]:
        if type(tags) is dict:
            read.update((str(key).casefold(), value) for key, value in tags.items())
    if any(read.get(key.casefold()) != text for key, text in book.tags):
        return "tags"
    return "ok"


def verify(books: Sequence[Book], library: Path) -> dict[str, object]:
    verdicts = Counter(check_book(library, book) for book in books)
    return {"books": len(books), "verdicts": dict(sorted(verdicts.items()))}


# --- Fetch ------------------------------------------------------------------


def _client(
    timeout_seconds: float,
    transport: httpx.BaseTransport | None,
    base_url: str = "",
) -> httpx.Client:
    """A client under the product's egress rules (security.md, "Credentials
    and egress"): no ambient proxy, no redirect followed, verified TLS, a
    timeout, one connection."""
    return httpx.Client(
        base_url=base_url,
        headers={"User-Agent": "libraforge-benchmark"},
        follow_redirects=False,
        trust_env=False,
        verify=True,
        timeout=httpx.Timeout(timeout_seconds),
        limits=httpx.Limits(max_connections=1, max_keepalive_connections=0),
        transport=transport,
    )


def _download(client: httpx.Client, url: str) -> bytes:
    """The body of a 2xx answer from ``url`` itself, at most one byte past the cap."""
    try:
        with client.stream("GET", url) as response:
            if not response.is_success:
                raise BenchmarkError(
                    f"The book list download answered {response.status_code}."
                )
            data = bytearray()
            for chunk in response.iter_bytes():
                data += chunk
                if len(data) > MAX_BOOK_LIST_BYTES:
                    break
            return bytes(data)
    except httpx.HTTPError as error:
        raise BenchmarkError("The book list cannot be downloaded.") from error


def fetch(
    folder: Path, transport: httpx.BaseTransport | None = None
) -> dict[str, object]:
    # A folder this creates is 700; an existing one keeps its modes.
    if not folder.is_dir():
        try:
            folder.mkdir(parents=True, mode=0o700)
        except OSError as error:
            raise BenchmarkError(
                f"The folder cannot be created ({error.strerror})."
            ) from error
        folder.chmod(0o700)
    target = folder / BOOK_LIST_NAME
    if target.exists():
        raise BenchmarkError("That folder already holds a book list.")
    with _client(60.0, transport) as client:
        data = _download(client, BOOK_LIST_URL)
    if len(data) > MAX_BOOK_LIST_BYTES:
        raise BenchmarkError("The book list is too large.")
    try:
        books = parse_book_list(json.loads(data))
    except (RecursionError, ValueError) as error:
        raise BenchmarkError("The download is not the LibraForge book list.") from error
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    return {
        "file": BOOK_LIST_NAME,
        "sha256": hashlib.sha256(data).hexdigest(),
        "books": len(books),
        "audio_hours": round(sum(book.minutes for book in books) / 60, 1),
        "suffixes": dict(Counter(book.relative_path.suffix.lower() for book in books)),
    }


# --- Feed -------------------------------------------------------------------


def _request_scan(client: httpx.Client, token: str, library_id: str) -> None:
    """Ask Audiobookshelf to scan; only a 2xx from the configured origin counts.

    ``client`` is bound to that origin and follows no redirect, so the key
    goes there directly and nowhere else.
    """
    try:
        response = client.post(
            f"/api/libraries/{library_id}/scan",
            headers={"Authorization": f"Bearer {token}"},
        )
    except httpx.HTTPError as error:
        raise BenchmarkError("Audiobookshelf cannot be reached for a scan.") from error
    if not response.is_success:
        raise BenchmarkError(
            f"Audiobookshelf answered the scan request with {response.status_code}."
        )


def _linked(root: Path, book: Book) -> bool:
    """Whether any part of the book's path below ``root`` is a link, which
    could carry a move out of the two folders."""
    path = root
    for part in book.relative_path.parts:
        path = path / part
        if path.is_symlink():
            return True
    return False


def _pending(books: Sequence[Book], staging: Path, library: Path) -> list[Book]:
    """The books still to move, checked before anything moves.

    Each book must be in exactly one of the two folders, at its listed path;
    only those files move, so nothing else under staging is touched.
    """
    pending: list[Book] = []
    for book in books:
        if _linked(staging, book) or _linked(library, book):
            raise BenchmarkError(
                f"Book {book.index + 1} of the list sits under a link; the "
                "staging and library folders must hold real folders only."
            )
        source = staging.joinpath(*book.relative_path.parts)
        moved = library.joinpath(*book.relative_path.parts).exists()
        if source.is_file():
            if moved:
                raise BenchmarkError(
                    f"Book {book.index + 1} of the list is in both folders."
                )
            pending.append(book)
        elif not moved:
            raise BenchmarkError(
                f"Book {book.index + 1} of the list is in neither folder; "
                "give the same --sample and --seed as generate."
            )
    return pending


def feed(
    books: Sequence[Book],
    staging: Path,
    library: Path,
    per_hour: int,
    output: TextIO,
    *,
    batch: int,
    scan: Callable[[], None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Move listed books into the library at ``per_hour``; return how many moved.

    Each batch of ``batch`` books moves at once, then the library is asked to
    scan, then the feed sleeps until the next batch is due. Books already in
    the library are skipped, so a stopped feed can be started again; when
    none is left to move, it asks for one scan, in case the stop came before
    the last batch's scan.
    """
    staging, library = staging.resolve(), library.resolve()
    if staging == library or staging in library.parents or library in staging.parents:
        raise BenchmarkError("The staging and library folders must not overlap.")
    pending = _pending(books, staging, library)
    if not pending and scan is not None:
        # Every book has moved, but a stopped run may have missed its last
        # scan; ask once more so the final batch is found.
        scan()
    moved = 0
    for start in range(0, len(pending), batch):
        for book in pending[start : start + batch]:
            source = staging.joinpath(*book.relative_path.parts)
            destination = library.joinpath(*book.relative_path.parts)
            try:
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                os.replace(source, destination)
            except OSError as error:
                raise BenchmarkError(
                    f"Book {book.index + 1} of the list cannot be moved "
                    f"({error.strerror}). Keep the staging and library folders "
                    "on one disk."
                ) from error
            moved += 1
            # Drop the folders the move left empty.
            parent = source.parent
            while parent != staging and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
        if scan is not None:
            scan()
        print(
            f"{moved} of {len(pending)} books in the library", file=output, flush=True
        )
        if moved < len(pending):
            sleep(3600 * batch / per_hour)
    return moved


# --- Command line -----------------------------------------------------------


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    fetch_command = commands.add_parser("fetch", help="download the book list")
    fetch_command.add_argument("--out", required=True, type=Path)
    for name in ("generate", "verify"):
        command = commands.add_parser(name)
        command.add_argument("--books", required=True, type=Path)
        command.add_argument("--library", required=True, type=Path)
        command.add_argument("--sample", type=_positive)
        command.add_argument("--seed", type=int, default=1882)
        if name == "generate":
            command.add_argument("--resume", action="store_true")
    feed_command = commands.add_parser("feed", help="move books into the library")
    feed_command.add_argument("--books", required=True, type=Path)
    feed_command.add_argument("--sample", type=_positive)
    feed_command.add_argument("--seed", type=int, default=1882)
    feed_command.add_argument("--staging", required=True, type=Path)
    feed_command.add_argument("--library", required=True, type=Path)
    feed_command.add_argument("--per-hour", required=True, type=_positive)
    feed_command.add_argument("--batch", type=_positive, default=10)
    feed_command.add_argument("--abs-url")
    feed_command.add_argument("--abs-token-file", type=Path)
    feed_command.add_argument("--abs-library-id")
    return parser


def _scanner(
    arguments: argparse.Namespace, transport: httpx.BaseTransport | None = None
) -> Callable[[], None] | None:
    named = (arguments.abs_url, arguments.abs_token_file, arguments.abs_library_id)
    if not any(named):
        return None
    if not all(named):
        raise BenchmarkError(
            "Give --abs-url, --abs-token-file and --abs-library-id together."
        )
    from mechanical_librarian.domain.validation import credential, http_origin

    if not http_origin(arguments.abs_url):
        raise BenchmarkError("That is not an Audiobookshelf address.")
    if _LIBRARY_ID.fullmatch(arguments.abs_library_id) is None:
        raise BenchmarkError("That is not an Audiobookshelf library ID.")
    try:
        token = arguments.abs_token_file.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as error:
        raise BenchmarkError("The API key file cannot be read.") from error
    if not credential(token):
        raise BenchmarkError("The API key file does not hold one API key.")
    client = _client(_SCAN_TIMEOUT_SECONDS, transport, arguments.abs_url.rstrip("/"))
    return lambda: _request_scan(client, token, arguments.abs_library_id)


def main(argv: list[str] | None = None, stdout: TextIO | None = None) -> int:
    output = sys.stdout if stdout is None else stdout
    arguments = _parser().parse_args(argv)
    try:
        if arguments.command == "fetch":
            result: object = fetch(refuse_inside_checkout(arguments.out))
        elif arguments.command == "feed":
            scan = _scanner(arguments)
            moved = feed(
                select_books(
                    read_book_list(arguments.books), arguments.sample, arguments.seed
                ),
                refuse_inside_checkout(arguments.staging),
                refuse_inside_checkout(arguments.library),
                arguments.per_hour,
                output,
                batch=arguments.batch,
                scan=scan,
            )
            result = {"moved": moved}
        else:
            books = select_books(
                read_book_list(arguments.books), arguments.sample, arguments.seed
            )
            library = refuse_inside_checkout(arguments.library)
            if arguments.command == "generate":
                result = generate(books, library, output, resume=arguments.resume)
            else:
                result = verify(books, library)
    except BenchmarkError as error:
        print(str(error), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, sort_keys=True), file=output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
