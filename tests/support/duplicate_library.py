"""A real report store and catalogue holding synthetic copies of works (#1342).

`DuplicateLibrary.scan` publishes one catalogue generation, as a refresh does,
and a current report for each copy that has one, as preparation does, so the
Duplicates read runs over the real join of current catalogue entries and
current reports.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path

from mechanical_librarian.adapters.persistence.catalogue import open_catalogue
from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
    open_repository,
)
from mechanical_librarian.application.catalogue import CatalogueEntry
from mechanical_librarian.domain.metadata_report import (
    AudioFacts,
    AudioTrackDigest,
    ClaimKind,
    FileFacts,
    LocalClaim,
    MetadataReport,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    default_target_fields,
)

FINGERPRINT = "a" * 64
MOUNTS = {"books": "/library/books", "audio": "/library/audio"}


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class Copy:
    """One item and, unless `prepared` is false, its current report."""

    item: str
    title: str = "Synthetic work"
    authors: tuple[str, ...] = ("Ada Example",)
    library: str = "ebooks"
    audio: bool = False
    format: str = "epub"
    content: str | None = None
    size: int | None = 1_000
    added_at: int | None = None
    fields: dict[TargetDestination, str | tuple[str, ...]] = field(default_factory=dict)
    duration: str | None = None
    prepared: bool = True
    # A report for a file the catalogue no longer names: stale.
    stale: bool = False
    # False: the service states no folder for the item.
    has_path: bool = True
    # False: its library has no mount, so its folder is not seen.
    mounted: bool = True
    # Anything else is never prepared: an AZW3 needs attention.
    classification: str = "singular-supported"

    @property
    def identity(self) -> str:
        return _digest(f"file:{self.library}:{self.item}")

    @property
    def preparable(self) -> bool:
        return self.classification == "singular-supported" and self.mounted

    def entry(self) -> CatalogueEntry:
        return CatalogueEntry(
            "primary",
            self.library,
            f"{self.library}-id",
            self.item,
            1,
            self.title,
            self.authors,
            not self.audio,
            self.audio,
            self.classification,
            self.identity if self.preparable else None,
            f"{self.item}/book.{self.format}" if self.preparable else None,
            self.format,
            ("audio" if self.audio else "books") if self.mounted else None,
            item_path=self.item if self.has_path else None,
            size=self.size,
            added_at=self.added_at,
        )

    def report(self) -> MetadataReport:
        content = _digest(self.content or f"content:{self.library}:{self.item}")
        identity = _digest("old:" + self.identity) if self.stale else self.identity
        stated = {TargetDestination.AUTHORS: self.authors, **self.fields}
        claims = (
            ()
            if self.duration is None
            else (
                LocalClaim.create(
                    kind=ClaimKind.DURATION,
                    observed=self.duration,
                    canonical=self.duration,
                    excerpt=self.duration,
                    applicability="not_applicable",
                    basis="embedded_tag",
                    checksum="not_applicable",
                    applicability_basis="not_applicable",
                    occurrence=1,
                ),
            )
        )
        return MetadataReport.create(
            target=TargetFacts(
                "primary",
                self.library,
                self.item,
                tuple(
                    TargetField(
                        value.destination,
                        TargetFieldState.VALUE,
                        stated[value.destination],
                    )
                    if value.destination in stated
                    else value
                    for value in default_target_fields(self.title)
                ),
            ),
            file=FileFacts(0, identity, content, self.format),
            local_claims=claims,
            local_reasons=("embedded_tag_duration",)
            if claims
            else ("no_opening_claims",),
            providers=(),
            audio=AudioFacts(
                tracks=(AudioTrackDigest(1, identity, content, self.format, "book"),)
            )
            if self.audio
            else None,
        )


class DuplicateLibrary:
    def __init__(self, root: Path) -> None:
        self.catalogue = root / "catalogue.sqlite3"
        self.repository: SQLiteMetadataReportRepository = open_repository(
            root / "application.sqlite3", cross_thread=True
        )
        self._published: set[str] = set()
        self._bound = False

    def scan(self, *copies: Copy) -> None:
        """Publish the copies as the catalogue's one current generation."""
        for copy in copies:
            if not (copy.prepared and copy.preparable):
                continue
            report = copy.report()
            if report.report_id not in self._published:
                self.repository.publish(report, lambda: True)
                self._published.add(report.report_id)
        catalogue = open_catalogue(self.catalogue, create=True)
        try:
            catalogue.acquire_refresh()
            catalogue.publish(FINGERPRINT, tuple(copy.entry() for copy in copies))
        finally:
            catalogue.close()
        if not self._bound:
            self.repository.bind_library_catalogue(self.catalogue, FINGERPRINT)
            self._bound = True

    def close(self) -> None:
        self.repository.close()


__all__ = ["FINGERPRINT", "MOUNTS", "Copy", "DuplicateLibrary"]
