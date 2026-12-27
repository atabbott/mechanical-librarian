"""Find this book's card previews: fetched on the cover route, kept for reuse.

An Open Library card is fetched on its fixed archive route, which needs a
`CoverDeadline` (#2151 1.1). A clean download is kept in the cover-download
store, and the next preview of the same address sends nothing (ADR-0113).
"""

from __future__ import annotations

import io
import json
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image

from mechanical_librarian.adapters.owner_previews import fetch_owner_preview
from mechanical_librarian.adapters.persistence.cover_downloads import (
    SQLiteCoverDownloadStore,
)
from mechanical_librarian.application.metadata_report import CoverRedirects
from mechanical_librarian.domain.cover_evidence import CoverFinalHost
from mechanical_librarian.domain.owner_link import OwnerSearchCover
from tests.support.cover_transport import (
    _AGENT,
    _COVER_URL,
    _HOP1,
    _HOP2,
    _image,
    _redirect,
    _Route,
)

_OPEN_LIBRARY = OwnerSearchCover(_COVER_URL, archive_redirects=True, user_agent=_AGENT)
_PNG = b"\x89PNG\r\n\x1a\n"


def _jpeg(colour: str = "red") -> bytes:
    output = io.BytesIO()
    Image.new("RGB", (10, 20), colour).save(output, "JPEG")
    return output.getvalue()


def _preview(
    route: _Route,
    cover: OwnerSearchCover = _OPEN_LIBRARY,
    downloads: SQLiteCoverDownloadStore | None = None,
) -> bytes:
    with (
        patch("socket.getaddrinfo", side_effect=route._lookup),
        patch("socket.create_connection", side_effect=route._connect),
        patch("ssl.create_default_context", return_value=route.context),
    ):
        return fetch_owner_preview(cover, time.monotonic() + 20, downloads)


def _store(tmp_path: Path) -> SQLiteCoverDownloadStore:
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    return SQLiteCoverDownloadStore.open(private / "cover-downloads.sqlite")


def test_an_open_library_preview_follows_the_fixed_route() -> None:
    route = _Route(_redirect(_HOP1), _redirect(_HOP2), _image(_jpeg()))
    assert _preview(route).startswith(_PNG)
    assert route.connects == 3


def test_a_preview_download_is_kept_and_the_next_preview_sends_nothing(
    tmp_path: Path,
) -> None:
    downloads = _store(tmp_path)
    route = _Route(_redirect(_HOP1), _redirect(_HOP2), _image(_jpeg()))
    first = _preview(route, downloads=downloads)
    kept = downloads.get(_COVER_URL, CoverRedirects.OPEN_LIBRARY_ARCHIVE)
    assert kept is not None and kept.final_host is CoverFinalHost.US_ARCHIVE
    nothing = _Route()
    assert _preview(nothing, downloads=downloads) == first
    assert (nothing.connects, nothing.lookups) == (0, [])
    # The preview is held in memory only: the volume holds the store alone.
    assert sorted(path.name for path in tmp_path.rglob("*")) == [
        "cover-downloads.sqlite",
        "private",
    ]
    downloads.close()


def test_a_kept_copy_the_decoder_refuses_is_deleted_and_fetched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    downloads = _store(tmp_path)
    cover = OwnerSearchCover("https://assets.example.com/c.jpg")
    downloads.keep(
        cover.url, CoverRedirects.NONE, b"not a picture", "image/jpeg", None, 1
    )
    capsys.readouterr()
    route = _Route(_image(_jpeg("blue")))
    route.context.expected = None
    assert _preview(route, cover, downloads).startswith(_PNG)
    assert route.connects == 1
    kept = downloads.get(cover.url, CoverRedirects.NONE)
    assert kept is not None and kept.content == _jpeg("blue")
    assert [json.loads(line) for line in capsys.readouterr().err.splitlines()] == [
        {
            "event": "cover_download_store",
            "level": "warning",
            "store_fault": "copy_refused",
        }
    ]
    downloads.close()


def test_a_preview_download_keeps_the_time_it_was_requested(tmp_path: Path) -> None:
    """A preview that finishes after a later download never counts as newer."""
    from mechanical_librarian.adapters.providers.remote_cover import RemoteCover

    downloads = _store(tmp_path)
    cover = OwnerSearchCover("https://assets.example.com/c.jpg")
    clock = [1_000_000_000]

    def slow_fetch(*_args: object, **_kwargs: object) -> RemoteCover:
        # Time moves on while the bytes arrive.
        clock[0] = 9_000_000_000
        return RemoteCover(cover.url, "image/jpeg", _jpeg())

    with (
        patch(
            "mechanical_librarian.adapters.owner_previews.fetch_remote_cover",
            side_effect=slow_fetch,
        ),
        patch(
            "mechanical_librarian.adapters.owner_previews.time.time_ns",
            side_effect=lambda: clock[0],
        ),
    ):
        fetch_owner_preview(cover, time.monotonic() + 20, downloads)
    (fetched_at_us,) = downloads._connection.execute(
        "SELECT fetched_at_us FROM cover_downloads"
    ).fetchone()
    assert fetched_at_us == 1_000_000
    downloads.close()
