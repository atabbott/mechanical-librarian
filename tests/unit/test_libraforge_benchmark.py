"""The LibraForge benchmark library builder (#1882).

The book list is untrusted input that names paths, so its validation is pinned
here; the MP4 writer is read back with a small box parser, because the probe
tier (``tests/slow/test_audio_probe.py``) is where the shipped ffprobe reads
the same files. Every book and tag below is invented.
"""

from __future__ import annotations

import argparse
import io
import json
import struct
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
import scripts.libraforge_benchmark as benchmark


def _entry(
    folder: str = "Ann Author/A Book", file: str = "A Book.m4b", **extra: object
) -> dict[str, object]:
    return {
        "folder": folder,
        "file": file,
        "minutes": 1.5,
        "tags": {"title": "A Book", "artist": "Ann Author", "series-part": "2"},
        "answer": None,
        **extra,
    }


def _list(*entries: dict[str, object]) -> dict[str, object]:
    return {"books": list(entries)}


def _serving(
    body: bytes, seen: list[httpx.Request] | None = None, status: int = 200
) -> httpx.MockTransport:
    """A fake transport answering every request with ``status`` and ``body``."""

    def answer(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        headers = (
            {"Location": "https://elsewhere.invalid/"} if 300 <= status < 400 else {}
        )
        return httpx.Response(status, content=body, headers=headers)

    return httpx.MockTransport(answer)


def _boxes(
    data: bytes, start: int = 0, end: int | None = None
) -> dict[bytes, tuple[int, int]]:
    """Top-level boxes in ``data[start:end]``: kind -> (body start, box end)."""
    found: dict[bytes, tuple[int, int]] = {}
    position, stop = start, len(data) if end is None else end
    while position + 8 <= stop:
        size, kind = struct.unpack(">I4s", data[position : position + 8])
        found[kind] = (position + 8, position + size)
        position += size
    return found


def _path(data: bytes, *kinds: bytes) -> tuple[int, int]:
    start, end = 0, len(data)
    for kind in kinds:
        # Full boxes (version and flags) before their children.
        offset = 4 if kind in {b"meta"} else 0
        start, end = _boxes(data, start, end)[kind]
        start += offset
    return start, end


@pytest.mark.parametrize(
    ("entry", "refusal"),
    [
        (_entry(folder="../outside"), "folder"),
        (_entry(folder="/absolute/path"), "folder"),
        (_entry(folder="Author//Book"), "folder"),
        (_entry(file="sub/file.m4b"), "file name"),
        (_entry(file=".."), "file name"),
        (_entry(minutes=0), "length"),
        (_entry(minutes=True), "length"),
        (_entry(tags={"title": 3}), "tags"),
        (_entry(tags={"a=b": "x"}), "tags"),
        (_entry(tags={"nul": "a\x00b"}), "tags"),
    ],
    ids=[
        "parent",
        "absolute",
        "empty_part",
        "file_slash",
        "file_dots",
        "zero",
        "bool",
        "number_tag",
        "equals_key",
        "nul_tag",
    ],
)
def test_book_list_refuses_unsafe_or_malformed_entries(
    entry: dict[str, object], refusal: str
) -> None:
    with pytest.raises(benchmark.BenchmarkError, match=refusal):
        benchmark.parse_book_list(_list(entry))


def test_book_list_refuses_one_path_twice_in_any_case() -> None:
    with pytest.raises(benchmark.BenchmarkError, match="twice"):
        benchmark.parse_book_list(_list(_entry(), _entry(folder="ann author/a book")))


def test_book_list_refuses_two_books_in_one_folder() -> None:
    # The scorer finds each book by its folder.
    with pytest.raises(benchmark.BenchmarkError, match="one folder"):
        benchmark.parse_book_list(_list(_entry(), _entry(file="Another.m4b")))


def test_book_list_refuses_another_document() -> None:
    documents: tuple[object, ...] = ({}, {"books": []}, [], {"books": "x"})
    for document in documents:
        with pytest.raises(
            benchmark.BenchmarkError, match="not the LibraForge book list"
        ):
            benchmark.parse_book_list(document)


def test_sample_is_seeded_and_keeps_list_order() -> None:
    books = benchmark.parse_book_list(
        _list(*(_entry(folder=f"Author/Book {n}", file=f"{n}.m4b") for n in range(40)))
    )
    first = benchmark.select_books(books, 10, 1882)
    assert first == benchmark.select_books(books, 10, 1882)
    assert [book.index for book in first] == sorted(book.index for book in first)
    assert len(first) == 10
    assert benchmark.select_books(books, 10, 7) != first
    assert benchmark.select_books(books, None, 1) == books


def test_outputs_inside_the_checkout_are_refused(tmp_path: Path) -> None:
    checkout = Path(benchmark.__file__).resolve().parents[1]
    with pytest.raises(benchmark.BenchmarkError, match="outside the repository"):
        benchmark.refuse_inside_checkout(checkout / "library")
    assert benchmark.refuse_inside_checkout(tmp_path) == tmp_path.resolve()


def test_mp4_states_the_book_length_and_tags_without_a_frame_table(
    tmp_path: Path,
) -> None:
    target = tmp_path / "book.m4b"
    seconds = 3_725.4
    tags = (("title", "Été à Paris"), ("series-part", "2"))
    size = benchmark.write_mp4(target, seconds, tags)
    data = target.read_bytes()
    frames = benchmark.frames_for(seconds)
    assert size == len(data)
    assert (
        0 <= frames * benchmark.FRAME_SAMPLES / benchmark.SAMPLE_RATE - seconds < 0.128
    )
    mdat_start, mdat_end = _path(data, b"mdat")
    assert data[mdat_start:mdat_end] == benchmark.SILENT_AAC_FRAME * frames
    stbl = (b"moov", b"trak", b"mdia", b"minf", b"stbl")
    stsz_start, _ = _path(data, *stbl, b"stsz")
    assert struct.unpack(">III", data[stsz_start : stsz_start + 12]) == (0, 4, frames)
    stts_start, _ = _path(data, *stbl, b"stts")
    assert struct.unpack(">IIII", data[stts_start : stts_start + 16]) == (
        0,
        1,
        frames,
        1024,
    )
    stco_start, _ = _path(data, *stbl, b"stco")
    assert struct.unpack(">II", data[stco_start + 4 : stco_start + 12]) == (
        1,
        mdat_start,
    )
    mdhd_start, _ = _path(data, b"moov", b"trak", b"mdia", b"mdhd")
    timescale, ticks = struct.unpack(">IQ", data[mdhd_start + 20 : mdhd_start + 32])
    assert (timescale, ticks) == (8_000, frames * 1024)
    keys_start, keys_end = _path(data, b"moov", b"udta", b"meta", b"keys")
    assert data[keys_start + 8 : keys_end] == b"".join(
        struct.pack(">I4s", 8 + len(key), b"mdta") + key.encode() for key, _ in tags
    )
    ilst_start, ilst_end = _path(data, b"moov", b"udta", b"meta", b"ilst")
    items = data[ilst_start:ilst_end]
    assert "Été à Paris".encode() in items
    # About 113 KB per hour of audio: four bytes for each 0.128 s frame.
    assert size < 4 * frames + 2_000


def test_check_book_reads_length_and_tags_through_the_probe(tmp_path: Path) -> None:
    (book,) = benchmark.parse_book_list(_list(_entry()))
    benchmark.write_book(tmp_path, book)
    tags = dict(book.tags)

    def probe(
        duration: str, read: dict[str, str]
    ) -> Callable[[Path], dict[str, object] | None]:
        return lambda _path: {
            "format": {"duration": duration, "tags": read},
            "streams": [],
        }

    def stream_only(_path: Path) -> dict[str, object] | None:
        return {"format": {"duration": "90.0"}, "streams": [{"tags": tags}]}

    assert benchmark.check_book(tmp_path, book, probe("90.000", tags)) == "ok"
    assert (
        benchmark.check_book(
            tmp_path, book, probe("90.5", {k.upper(): v for k, v in tags.items()})
        )
        == "ok"
    )
    assert benchmark.check_book(tmp_path, book, probe("1.000", tags)) == "length"
    assert (
        benchmark.check_book(
            tmp_path, book, probe("90.000", {**tags, "title": "Other"})
        )
        == "tags"
    )
    assert benchmark.check_book(tmp_path, book, lambda _path: None) == "refused"
    assert benchmark.check_book(tmp_path, book, stream_only) == "ok"
    (tmp_path / book.relative_path).unlink()
    assert benchmark.check_book(tmp_path, book, probe("90.0", tags)) == "missing"


def test_generate_refuses_a_full_folder_unless_resuming(tmp_path: Path) -> None:
    books = benchmark.parse_book_list(
        _list(_entry(), _entry(folder="B/C", file="c.m4a"))
    )
    first = benchmark.generate(books, tmp_path, io.StringIO(), resume=False)
    assert first["written"] == 2
    assert first["suffixes"] == {".m4b": 1, ".m4a": 1}
    assert oct((tmp_path / "B/C/c.m4a").stat().st_mode & 0o777) == "0o644"
    assert not list(tmp_path.rglob(".partial-*"))
    with pytest.raises(benchmark.BenchmarkError, match="not empty"):
        benchmark.generate(books, tmp_path, io.StringIO(), resume=False)
    again = benchmark.generate(books, tmp_path, io.StringIO(), resume=True)
    assert (again["written"], again["already_present"]) == (0, 2)


def test_unwritable_file_types_are_refused(tmp_path: Path) -> None:
    (book,) = benchmark.parse_book_list(_list(_entry(file="a.flac")))
    with pytest.raises(benchmark.BenchmarkError, match="file type"):
        benchmark.write_book(tmp_path, book)


def test_a_failed_write_names_the_book_by_number_not_path(tmp_path: Path) -> None:
    (book,) = benchmark.parse_book_list(_list(_entry()))
    (tmp_path / "Ann Author").write_bytes(b"")  # a file where the folder goes
    with pytest.raises(benchmark.BenchmarkError, match="Book 1 of the list") as caught:
        benchmark.write_book(tmp_path, book)
    assert "A Book" not in str(caught.value)
    assert "Ann Author" not in str(caught.value)


def test_fetch_leaves_an_existing_folder_modes_alone(tmp_path: Path) -> None:
    folder = tmp_path / "home"
    folder.mkdir(mode=0o755)
    folder.chmod(0o755)
    benchmark.fetch(folder, transport=_serving(json.dumps(_list(_entry())).encode()))
    assert oct(folder.stat().st_mode & 0o777) == "0o755"
    assert oct((folder / "benchmark-books.json").stat().st_mode & 0o777) == "0o600"


def test_fetch_keeps_the_list_owner_only_and_refuses_a_second(tmp_path: Path) -> None:
    folder = tmp_path / "private"
    body = json.dumps(_list(_entry())).encode()
    summary = benchmark.fetch(folder, transport=_serving(body))
    assert summary["books"] == 1
    assert summary["file"] == "benchmark-books.json"
    assert oct(folder.stat().st_mode & 0o777) == "0o700"
    assert oct((folder / "benchmark-books.json").stat().st_mode & 0o777) == "0o600"
    with pytest.raises(benchmark.BenchmarkError, match="already holds"):
        benchmark.fetch(folder, transport=_serving(body))


def test_fetch_refuses_a_download_that_is_not_the_list(tmp_path: Path) -> None:
    with pytest.raises(benchmark.BenchmarkError, match="not the LibraForge"):
        benchmark.fetch(tmp_path / "a", transport=_serving(b"<html>"))
    assert not (tmp_path / "a" / "benchmark-books.json").exists()


def test_fetch_follows_no_redirect_and_ignores_ambient_proxies(
    tmp_path: Path,
) -> None:
    seen: list[httpx.Request] = []
    body = json.dumps(_list(_entry())).encode()
    with pytest.raises(benchmark.BenchmarkError, match="answered 302"):
        benchmark.fetch(tmp_path / "a", transport=_serving(body, seen, status=302))
    assert [str(request.url) for request in seen] == [benchmark.BOOK_LIST_URL]
    assert not (tmp_path / "a" / "benchmark-books.json").exists()
    client = benchmark._client(60.0, None)
    assert (client.trust_env, client.follow_redirects) == (False, False)


def _scanner(tmp_path: Path, transport: httpx.BaseTransport) -> Callable[[], None]:
    token = tmp_path / "abs-token"
    token.write_text("synthetic-key\n", encoding="utf-8")
    scanner = benchmark._scanner(
        argparse.Namespace(
            abs_url="http://localhost:13378/",
            abs_token_file=token,
            abs_library_id="lib-1",
        ),
        transport,
    )
    assert scanner is not None
    return scanner


def test_scan_posts_directly_to_the_configured_library(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    _scanner(tmp_path, _serving(b"OK", seen))()
    assert [(r.method, str(r.url)) for r in seen] == [
        ("POST", "http://localhost:13378/api/libraries/lib-1/scan")
    ]
    assert seen[0].headers["Authorization"] == "Bearer synthetic-key"


def test_scan_refuses_a_redirect_instead_of_following_it(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    scanner = _scanner(tmp_path, _serving(b"", seen, status=307))
    with pytest.raises(benchmark.BenchmarkError, match="307"):
        scanner()
    assert len(seen) == 1


def test_scan_refuses_an_unusable_library_id(tmp_path: Path) -> None:
    token = tmp_path / "abs-token"
    token.write_text("synthetic-key", encoding="utf-8")
    with pytest.raises(benchmark.BenchmarkError, match="library ID"):
        benchmark._scanner(
            argparse.Namespace(
                abs_url="http://localhost:13378",
                abs_token_file=token,
                abs_library_id="../users",
            )
        )


def test_feed_moves_books_in_paced_batches_and_scans_after_each(tmp_path: Path) -> None:
    staging, library = tmp_path / "staging", tmp_path / "library"
    entries = [_entry(folder=f"Author {n}/Book", file="b.m4b") for n in range(5)]
    # A book folder that holds another book's folder.
    entries.append(_entry(folder="Author 0/Book/Bonus", file="bonus.m4b"))
    books = benchmark.parse_book_list(_list(*entries))
    benchmark.generate(books, staging, io.StringIO(), resume=False)
    (staging / "notes.txt").write_text("not a book", encoding="utf-8")
    (staging / "Author 1" / "Book" / "cover.jpg").write_bytes(b"x")
    scans: list[int] = []
    sleeps: list[float] = []
    moved = benchmark.feed(
        books,
        staging,
        library,
        120,
        io.StringIO(),
        batch=2,
        scan=lambda: scans.append(len(list(library.rglob("*.m4b")))),
        sleep=sleeps.append,
    )
    assert moved == 6
    assert scans == [2, 4, 6]
    assert sleeps == [60.0, 60.0]
    assert len(list(library.rglob("*.m4b"))) == 6
    # Only the listed files move; anything else stays where it was.
    assert sorted(
        str(path.relative_to(staging)) for path in staging.rglob("*") if path.is_file()
    ) == ["Author 1/Book/cover.jpg", "notes.txt"]
    assert not list(library.rglob("*.txt")) and not list(library.rglob("*.jpg"))
    # Started again, it skips the books already moved.
    assert benchmark.feed(books, staging, library, 120, io.StringIO(), batch=2) == 0


def test_feed_refuses_to_replace_a_book_already_in_the_library(tmp_path: Path) -> None:
    staging, library = tmp_path / "staging", tmp_path / "library"
    books = benchmark.parse_book_list(_list(_entry()))
    benchmark.generate(books, staging, io.StringIO(), resume=False)
    benchmark.generate(books, library, io.StringIO(), resume=False)
    with pytest.raises(benchmark.BenchmarkError, match="in both folders"):
        benchmark.feed(
            books, staging, library, 60, io.StringIO(), batch=1, sleep=lambda _s: None
        )


def test_a_feed_started_again_after_its_last_move_still_scans(tmp_path: Path) -> None:
    staging, library = tmp_path / "staging", tmp_path / "library"
    books = benchmark.parse_book_list(_list(_entry()))
    benchmark.generate(books, staging, io.StringIO(), resume=False)

    def unreachable() -> None:
        raise benchmark.BenchmarkError("Audiobookshelf cannot be reached for a scan.")

    with pytest.raises(benchmark.BenchmarkError, match="scan"):
        benchmark.feed(
            books, staging, library, 60, io.StringIO(), batch=1, scan=unreachable
        )
    scans: list[int] = []
    again = benchmark.feed(
        books,
        staging,
        library,
        60,
        io.StringIO(),
        batch=1,
        scan=lambda: scans.append(len(list(library.rglob("*.m4b")))),
    )
    assert (again, scans) == (0, [1])
    assert not list(staging.rglob("*.m4b"))


@pytest.mark.parametrize("side", ["staging", "library"], ids=["staging", "library"])
def test_feed_refuses_a_linked_folder_before_moving_anything(
    tmp_path: Path, side: str
) -> None:
    staging, library = tmp_path / "staging", tmp_path / "library"
    outside = tmp_path / "outside"
    books = benchmark.parse_book_list(
        _list(
            _entry(folder="Bo Other/First", file="first.m4b"),
            _entry(folder="Ann Author/A Book"),
        )
    )
    benchmark.generate(books[:1], staging, io.StringIO(), resume=False)
    benchmark.generate(books[1:], outside, io.StringIO(), resume=False)
    # The second book's author folder is a link out of staging (a source
    # elsewhere) or out of the library (a book "already moved" elsewhere).
    root = staging if side == "staging" else library
    root.mkdir(exist_ok=True)
    (root / "Ann Author").symlink_to(outside / "Ann Author")
    with pytest.raises(benchmark.BenchmarkError, match="Book 2 .* link"):
        benchmark.feed(books, staging, library, 60, io.StringIO(), batch=1)
    # Nothing moved: not the first book, and nothing outside either folder.
    assert (staging / "Bo Other" / "First" / "first.m4b").is_file()
    assert (outside / "Ann Author" / "A Book" / "A Book.m4b").is_file()
    assert not (library / "Bo Other").exists()


def test_feed_checks_every_book_before_moving_any(tmp_path: Path) -> None:
    staging, library = tmp_path / "staging", tmp_path / "library"
    books = benchmark.parse_book_list(
        _list(_entry(), _entry(folder="Bo Other/Gone", file="gone.m4b"))
    )
    benchmark.generate(books[:1], staging, io.StringIO(), resume=False)
    with pytest.raises(benchmark.BenchmarkError, match="Book 2 .* neither folder"):
        benchmark.feed(books, staging, library, 60, io.StringIO(), batch=1)
    assert (staging / "Ann Author" / "A Book" / "A Book.m4b").is_file()
    assert not library.exists()


@pytest.mark.parametrize(
    ("staging", "library"),
    [("bench", "bench/library"), ("bench/staging", "bench"), ("bench", "bench")],
    ids=["library_inside", "staging_inside", "same"],
)
def test_feed_refuses_overlapping_folders(
    tmp_path: Path, staging: str, library: str
) -> None:
    books = benchmark.parse_book_list(_list(_entry()))
    benchmark.generate(books, tmp_path / staging, io.StringIO(), resume=False)
    with pytest.raises(benchmark.BenchmarkError, match="overlap"):
        benchmark.feed(
            books, tmp_path / staging, tmp_path / library, 60, io.StringIO(), batch=1
        )


def test_main_reports_a_refusal_in_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    books = tmp_path / "books.json"
    books.write_text(json.dumps(_list(_entry(folder="../x"))), encoding="utf-8")
    code = benchmark.main(
        ["generate", "--books", str(books), "--library", str(tmp_path / "lib")]
    )
    assert code == 2
    assert capsys.readouterr().err.strip() == "The book list has an unusable folder."


def test_feed_scan_needs_all_three_options(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = benchmark.main(
        [
            "feed",
            "--books",
            str(tmp_path / "books.json"),
            "--staging",
            str(tmp_path / "s"),
            "--library",
            str(tmp_path / "l"),
            "--per-hour",
            "10",
            "--abs-url",
            "http://localhost:13378",
        ]
    )
    assert code == 2
    assert "together" in capsys.readouterr().err
