"""Synthetic libraries whose works each have something wrong with their files.

The catalogue entries are what a refresh reads from an Audiobookshelf item, and
the failed works are what discovery and a preparation record, so the
file-health read runs over the rows the product writes.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from mechanical_librarian.adapters.library_services.audiobookshelf_catalogue import (
    _entry as catalogue_entry,
)
from mechanical_librarian.adapters.persistence.catalogue import open_catalogue
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.catalogue import CatalogueEntry, ItemFile
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    MediaMountConfiguration,
)
from mechanical_librarian.domain.audio_inspection import MAX_AUDIO_TRACKS
from mechanical_librarian.domain.metadata_report import MetadataReport
from tests.support.preparation_pipeline import PRODUCER

FINGERPRINT = "a" * 64
MOUNT = MediaMountConfiguration("media", "/media", "/library", True)


def catalogued(
    library: str,
    item: str,
    title: str,
    media: dict[str, object],
    files: tuple[ItemFile, ...] | None = None,
) -> CatalogueEntry:
    """What a refresh reads for one item of a mounted library, with the book
    files it lists."""
    identity = {"id": item, "libraryId": f"{library}-id", "updatedAt": 1}
    return catalogue_entry(
        "primary",
        LibraryConfiguration(library, "primary", f"{library}-id", "book", None, ()),
        MOUNT,
        identity,
        {
            **identity,
            "path": f"/library/folder-{item}",
            "isFile": False,
            "media": {
                "metadata": {"title": title, "authors": [{"name": "Ada Example"}]},
                **media,
            },
        },
        files,
    )


def audio_files(count: int, extension: str = "mp3") -> dict[str, object]:
    return {
        "audioFiles": [
            {
                "ino": f"inode-{number}",
                "metadata": {
                    "relPath": f"part-{number:03}.{extension}",
                    "size": 7,
                    "ext": f".{extension}",
                },
            }
            for number in range(1, count + 1)
        ]
    }


def ebook_file(extension: str) -> dict[str, object]:
    return {
        "ebookFile": {
            "ebookFormat": extension,
            "ino": "inode",
            "metadata": {"relPath": f"book.{extension}", "size": 7},
        }
    }


def several_epubs(library: str, item: str, title: str) -> CatalogueEntry:
    """Two EPUB files under one item (#1344)."""
    return catalogued(
        library,
        item,
        title,
        ebook_file("epub"),
        (
            ItemFile(f"folder-{item}/book.epub", 7, False),
            ItemFile(f"folder-{item}/other.epub", 7, True),
        ),
    )


def over_512(library: str, item: str, title: str) -> CatalogueEntry:
    return catalogued(library, item, title, audio_files(MAX_AUDIO_TRACKS + 1))


class FileHealthLibrary:
    """One report store beside the catalogue its libraries were scanned into."""

    def __init__(self, root: Path) -> None:
        self.catalogue = root / "catalogue.sqlite3"
        self.repository: SQLiteMetadataReportRepository = open_repository(
            root / "application.sqlite3", cross_thread=True
        )
        self._bound = False
        self._now = 10

    @property
    def connection(self) -> sqlite3.Connection:
        return self.repository._connection

    def publish(self, *reports: MetadataReport) -> None:
        for report in reports:
            self.repository.publish(report, lambda: True)

    def refresh(self, *entries: CatalogueEntry) -> int:
        """Publish one catalogue generation that no discovery has read yet."""
        catalogue = open_catalogue(self.catalogue, create=True)
        try:
            catalogue.acquire_refresh()
            generation = catalogue.publish(FINGERPRINT, entries)
        finally:
            catalogue.close()
        if not self._bound:
            self.repository.bind_library_catalogue(self.catalogue, FINGERPRINT)
            self._bound = True
        return generation

    def scan(self, *entries: CatalogueEntry) -> None:
        """Refresh the catalogue and run each library's discovery over it."""
        generation = self.refresh(*entries)
        for library in sorted({value.library for value in entries}):
            self._now += 10
            self.repository.request_review_scan(
                "primary", library, f"{library}-id", PRODUCER, self._now
            )
            discovery = self.repository.claim_review_pipeline_action(self._now + 1)
            assert discovery is not None
            assert discovery.library == library
            self.repository.complete_review_discovery(
                discovery,
                generation,
                FINGERPRINT,
                tuple(value for value in entries if value.library == library),
                self._now + 2,
            )
            self._settle(library)

    def fail(self, library: str, item: str, code: str, root: str | None = None) -> None:
        """End one work's preparation as a failed extraction does."""
        self.connection.execute(
            "UPDATE review_preparation_work SET stage='extraction',state='failed',"
            "failure_code=?,failure_root=? WHERE library_name=? AND item_id=?",
            (code, root, library, item),
        )
        self.connection.commit()

    def _settle(self, library: str) -> None:
        """Leave nothing queued and the scan closed, so the next one is claimed next."""
        self.connection.execute(
            "UPDATE review_preparation_work SET state='stale',failure_code='stale' "
            "WHERE library_name=? AND state='queued'",
            (library,),
        )
        self.connection.execute(
            "UPDATE review_preparation_scans SET state='completed_with_failures' "
            "WHERE library_name=?",
            (library,),
        )
        self.connection.commit()

    def close(self) -> None:
        self.repository.close()


__all__ = [
    "FINGERPRINT",
    "FileHealthLibrary",
    "audio_files",
    "catalogued",
    "ebook_file",
    "over_512",
    "several_epubs",
]
