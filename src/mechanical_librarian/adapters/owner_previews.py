"""One owner search card's preview, fetched and decoded but never staged.

The URL is one an adapter admitted for its own cover host. The bytes are
fetched by the same pinned, no-retry cover transport the pipeline uses and
decoded in the same isolated cover child; only the child's bounded preview is
returned. Nothing reaches the artifact store (#1477 S14); the download is kept
for reuse (#2151).
"""

from __future__ import annotations

import time

from mechanical_librarian.adapters.cover_artifacts import (
    CoverDecodeRejected,
    decode_cover,
)
from mechanical_librarian.adapters.persistence.cover_downloads import (
    SQLiteCoverDownloadStore,
)
from mechanical_librarian.adapters.providers.remote_cover import (
    CoverDeadline,
    fetch_remote_cover,
    final_host,
)
from mechanical_librarian.application.metadata_report import CoverRedirects
from mechanical_librarian.domain.owner_link import OwnerSearchCover


def fetch_owner_preview(
    cover: OwnerSearchCover,
    deadline: float,
    downloads: SQLiteCoverDownloadStore | None = None,
) -> bytes:
    """The decoded preview of one card's cover, or an error.

    A kept download is decoded instead of a request; one the decoder refuses
    is deleted and fetched. A clean download is kept.
    """
    redirects = (
        CoverRedirects.OPEN_LIBRARY_ARCHIVE
        if cover.archive_redirects
        else CoverRedirects.NONE
    )
    kept = None if downloads is None else downloads.get(cover.url, redirects)
    if downloads is not None and kept is not None:
        try:
            return decode_cover(kept.content, deadline=deadline).preview
        except CoverDecodeRejected:
            downloads.discard(cover.url, redirects, refused=kept.content)
    # Taken before the request, so a late download never counts as newer.
    fetched_at_us = time.time_ns() // 1000
    # Open Library's route takes a `CoverDeadline` and refuses a bare float.
    remote = fetch_remote_cover(
        cover.url,
        deadline=CoverDeadline(deadline, deadline),
        redirects=redirects,
        user_agent=cover.user_agent,
    )
    preview = decode_cover(remote.content, deadline=deadline).preview
    if downloads is not None:
        downloads.keep(
            cover.url,
            redirects,
            remote.content,
            remote.media_type,
            final_host(redirects, remote.url),
            fetched_at_us,
        )
    return preview


__all__ = ["fetch_owner_preview"]
