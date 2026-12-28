"""The file census over a real folder, a real catalogue filled from recorded
Audiobookshelf answers, and a real store (#1344)."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any

from mechanical_librarian.adapters.evidence_extractors.mount_hash import (
    hash_census_file,
)
from mechanical_librarian.adapters.evidence_extractors.mount_walk import (
    still_there,
    walk_mount,
)
from mechanical_librarian.adapters.persistence.catalogue import open_catalogue
from mechanical_librarian.adapters.persistence.mount_census import open_mount_census
from mechanical_librarian.application.catalogue import RefreshCurrentCatalogue
from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    LibraryConfiguration,
    MediaMountConfiguration,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.file_census import FileCensus
from tests.support.listed_files import SERVICE, answering_reader

START = 1_798_380_000


class MountedLibrary:
    """One library on one mount. `now` is the container's clock."""

    def __init__(self, tmp_path: Path, *, hashing: bool = False) -> None:
        self.mount = tmp_path / "mount"
        self.mount.mkdir()
        self.data = tmp_path / "data"
        self.data.mkdir(mode=0o700)
        self.store = self.data / "mount-census.sqlite"
        self.catalogue = self.data / "catalogue.sqlite3"
        self.now = START
        self.works = 0
        self.details: dict[str, dict[str, Any]] = {}
        self.others: tuple[dict[str, Any], ...] = ()
        # Whether each check also reads the files whose size another shares.
        self.hashing = hashing
        self.configuration = ApplicationConfiguration(
            (
                TargetConnectionConfiguration(
                    "primary", "https://abs.invalid", "/synthetic/primary.secret"
                ),
            ),
            (
                LibraryConfiguration(
                    "ebooks", "primary", "library-1", "book", "books", ()
                ),
            ),
            (MediaMountConfiguration("books", str(self.mount), SERVICE, True),),
            (),
        )
        self.census = self.build()

    def build(self) -> FileCensus:
        return FileCensus(
            self.configuration,
            open_store=partial(open_mount_census, self.store),
            open_catalogue=partial(open_catalogue, self.catalogue),
            walk=walk_mount,
            still_there=still_there,
            works=lambda: {("primary", "ebooks"): self.works},
            hash_file=hash_census_file if self.hashing else None,
            clock=lambda: self.now,
        )

    def scan(self) -> None:
        """Read the library as preparation's discovery does."""
        repository = open_catalogue(self.catalogue, create=True)
        try:
            RefreshCurrentCatalogue(
                answering_reader(
                    self.details, others=self.others, container=str(self.mount)
                ),
                repository,
            ).refresh_library(
                self.configuration,
                "primary",
                "ebooks",
                now=self.now,
                valid_from=self.now - 86_400,
            )
        finally:
            repository.close()

    def settle(self) -> None:
        """Count the mount, then compare it with a read an hour later."""
        self.scan()
        self.census.check()
        self.now += 3_600
        self.scan()
        self.census.check()
