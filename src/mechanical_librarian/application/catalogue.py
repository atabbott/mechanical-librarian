"""Purpose-specific current book catalogue refresh and inspection contracts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from mechanical_librarian.application.configuration import (
    ApplicationConfiguration,
    LibraryConfiguration,
)
from mechanical_librarian.domain.identifiers import Fingerprint, SchemaVersion

if TYPE_CHECKING:
    # ``application.batch`` imports ``CatalogueEntry`` from this module, so the
    # snapshot contract is referenced for typing only to keep imports acyclic.
    from mechanical_librarian.application.batch import CatalogueSnapshot


class CatalogueError(RuntimeError):
    """Value-free catalogue operation failure."""


class CatalogueLibraryError(CatalogueError):
    """A whole library could not be read, named by one closed condition.

    The adapter raises it only for conditions of the library itself, never of
    one item, so discovery can store and show why the library stopped.
    """

    def __init__(self, code: str) -> None:
        if code not in _LIBRARY_ERROR_MESSAGES:
            raise CatalogueError("catalogue library condition is invalid")
        self.code = code
        super().__init__(_LIBRARY_ERROR_MESSAGES[code])


# The earlier messages are kept, so a log or test reading one reads the same.
_LIBRARY_ERROR_MESSAGES = {
    "library_unavailable": "configured library is unavailable",
    "library_too_large": "catalogue limit exceeded",
    "response_too_large": "catalogue response is oversized",
    "response_unreadable": "catalogue response is invalid",
}


# Why an item the service lists could not be read into a usable entry (#2013).
UNREAD_CODES = frozenset(("no_media", "unreadable", "oversized", "changed"))
# The title a listed item is catalogued under when the service gives none
# usable; it names no work, so no two such items are the same one (#1342).
UNTITLED_CATALOGUE_TITLE = "Untitled work"
# A row catalogued before the placeholder was reworded holds the former one
# until its library's next completed scan replaces the row (#2424).
UNTITLED_CATALOGUE_TITLES = frozenset(
    (UNTITLED_CATALOGUE_TITLE, "Untitled item requiring attention")
)


class CatalogueBusyError(CatalogueError):
    pass


class CatalogueStaleError(CatalogueError):
    pass


class TargetConnectionError(CatalogueError):
    """A safe, connection-wide target observation failure.

    This deliberately carries only the closed condition code.  In particular it
    is not a transport wrapper: endpoints, credentials and provider payloads
    must never cross the adapter/application boundary in an error value.
    """

    def __init__(self, code: str) -> None:
        if code not in {"tls", "authentication", "authorization", "unavailable"}:
            raise CatalogueError("target connection condition is invalid")
        self.code = code
        super().__init__("target connection is unavailable")


@dataclass(frozen=True, slots=True)
class CatalogueEntry:
    connection: str
    library: str
    library_id: str
    item_id: str
    updated_at: int
    title: str
    authors: tuple[str, ...]
    has_ebook: bool
    has_audio: bool
    classification: str
    file_identity: str | None = None
    service_path: str | None = None
    format: str | None = None
    mount: str | None = None
    source_fingerprint: str | None = None
    # The item's own path within its library (Audiobookshelf `relPath`), kept
    # only to match an identifiers file's path rows (#1478). Not part of the
    # source fingerprint: a path is never preparation input.
    item_path: str | None = None
    # Why the service could not give this listed item usably (#2013): it is
    # present, never absent, and needs attention without anything to prepare.
    unread: str | None = None
    # The media bytes (the ebook file, or the sum of the included audio
    # files) and the service's own `addedAt` in milliseconds, read only to
    # compare copies of one work (#1342). Neither is preparation input, so
    # neither joins the source fingerprint.
    size: int | None = None
    added_at: int | None = None

    def __post_init__(self) -> None:
        if any(
            value is not None and (type(value) is not int or value < 0)
            for value in (self.size, self.added_at)
        ):
            raise CatalogueError("catalogue entry size or added time is invalid")
        if self.unread is not None and (
            self.unread not in UNREAD_CODES
            or self.classification != "needs-attention"
            or self.file_identity is not None
            or self.mount is not None
        ):
            raise CatalogueError("catalogue unread entry is invalid")
        if self.source_fingerprint is None:
            value = Fingerprint.from_canonical_value(
                {
                    "schema": "review-source-v1",
                    "identity": {
                        "connection": self.connection,
                        "library": self.library,
                        "library_id": self.library_id,
                        "item_id": self.item_id,
                    },
                    "metadata": {"title": self.title, "authors": self.authors},
                    "media": {
                        "file_identity": self.file_identity,
                        "has_audio": self.has_audio,
                        "has_ebook": self.has_ebook,
                        # Present only on an unread entry, so every other
                        # default fingerprint keeps its exact earlier value.
                        **({} if self.unread is None else {"unread": self.unread}),
                    },
                },
                schema=SchemaVersion("review-source-v1"),
            ).digest
            object.__setattr__(self, "source_fingerprint", value)
        if (
            type(self.source_fingerprint) is not str
            or len(self.source_fingerprint) != 64
            or any(value not in "0123456789abcdef" for value in self.source_fingerprint)
        ):
            raise CatalogueError("catalogue source fingerprint is invalid")

    @property
    def eligible(self) -> bool:
        return self.classification == "singular-supported" and self.mount is not None


class CatalogueReader(Protocol):
    def read_library(
        self, connection: str, library: LibraryConfiguration, remaining: int
    ) -> tuple[CatalogueEntry, ...]: ...


class CatalogueRepository(Protocol):
    def acquire_refresh(self) -> None: ...
    def publish(self, fingerprint: str, entries: tuple[CatalogueEntry, ...]) -> int: ...
    def abort_refresh(self) -> None: ...
    def inspect(self, fingerprint: str) -> tuple[CatalogueEntry, ...]: ...
    def snapshot(self, fingerprint: str) -> CatalogueSnapshot: ...
    def current_entry(
        self, generation: int, fingerprint: str, key: tuple[str, str, str, str]
    ) -> CatalogueEntry | None: ...
    def latest_entry(
        self, fingerprint: str, key: tuple[str, str, str, str]
    ) -> CatalogueEntry | None: ...
    def close(self) -> None: ...


def catalogue_fingerprint(configuration: ApplicationConfiguration) -> Fingerprint:
    """Hash the deliberately small, secret-free catalogue configuration projection."""
    referenced_connections = {item.connection for item in configuration.libraries}
    referenced_mounts = {
        item.mount for item in configuration.libraries if item.mount is not None
    }
    connections = {
        value.name: {
            "name": value.name,
            "adapter": value.adapter,
            "endpoint": value.endpoint.rstrip("/"),
        }
        for value in configuration.connections
        if value.name in referenced_connections
    }
    mounts = {
        value.name: {
            "name": value.name,
            "service_path": value.service_path,
            "container_path": value.container_path,
            "read_only": value.read_only,
        }
        for value in configuration.mounts
        if value.name in referenced_mounts
    }
    value = {
        "schema": "config-v5",
        "connections": [connections[name] for name in sorted(connections)],
        "libraries": [
            {
                "name": item.name,
                "connection": item.connection,
                "library_id": item.library_id,
                "mount": item.mount,
            }
            for item in configuration.libraries
        ],
        "mounts": [mounts[name] for name in sorted(mounts)],
        "limits": {
            "target_response_bytes": configuration.limits.target_response_bytes,
            "timeout_seconds": configuration.limits.timeout_seconds,
        },
    }
    return Fingerprint.from_canonical_value(
        value, schema=SchemaVersion("catalogue-config-v1")
    )


def _release_refresh(repository: CatalogueRepository, failure: BaseException) -> None:
    """Release the held refresh lock without letting cleanup replace ``failure``."""
    try:
        repository.abort_refresh()
    except Exception as error:
        # ``CatalogueRepository`` declares no error type, so breadth is what
        # guarantees the caller still sees the failure they asked about. The
        # release failure is not discarded: it is noted on that failure, which
        # the caller re-raises unchanged.
        failure.add_note(f"refresh lock release failed: {error!r}")


class RefreshCurrentCatalogue:
    """One deep refresh interface hiding bounded enumeration and publication."""

    def __init__(
        self, reader: CatalogueReader, repository: CatalogueRepository
    ) -> None:
        self._reader = reader
        self._repository = repository

    def refresh(self, configuration: ApplicationConfiguration) -> int:
        fingerprint = catalogue_fingerprint(configuration).digest
        entries: list[CatalogueEntry] = []
        self._repository.acquire_refresh()
        try:
            for library in configuration.libraries:
                entries.extend(
                    self._reader.read_library(
                        library.connection, library, 10_000 - len(entries)
                    )
                )
            return self._repository.publish(fingerprint, tuple(entries))
        except BaseException as error:
            # Cleanup only. The refresh lock is held across the reader and the
            # publish, neither of which declares an error type, and any failure
            # whatsoever must release it or no later refresh can start. The
            # failure is re-raised exactly as it arrived, so this handler
            # classifies nothing and hides nothing -- including when the release
            # itself fails, which would otherwise replace the refresh failure
            # the caller asked about with a lock fault. ``abort_refresh`` is
            # equally undeclared, so its failure is noted on the original and
            # the original is what propagates.
            _release_refresh(self._repository, error)
            raise

    def refresh_library(
        self,
        configuration: ApplicationConfiguration,
        connection: str,
        library_name: str,
    ) -> int:
        fingerprint = catalogue_fingerprint(configuration).digest
        matches = tuple(
            library
            for library in configuration.libraries
            if library.connection == connection and library.name == library_name
        )
        if len(matches) != 1:
            raise CatalogueError("catalogue library is unavailable")
        library = matches[0]
        self._repository.acquire_refresh()
        try:
            try:
                existing = self._repository.inspect(fingerprint)
            except CatalogueStaleError:
                existing = ()
            retained = tuple(
                entry
                for entry in existing
                if (entry.connection, entry.library) != (connection, library_name)
            )
            discovered: list[CatalogueEntry] = []
            maximum = 10_000 - len(retained)
            discovered.extend(
                self._reader.read_library(library.connection, library, maximum)
            )
            return self._repository.publish(fingerprint, retained + tuple(discovered))
        except BaseException as error:
            # Same held refresh lock and the same cleanup-only contract as
            # ``refresh``: release it on every failure, note a release that
            # itself fails on the original, then re-raise unchanged.
            _release_refresh(self._repository, error)
            raise

    def inspect(
        self,
        configuration: ApplicationConfiguration,
        *,
        exact: tuple[str, str, str, str] | None = None,
        facet: str | None = None,
        limit: int = 500,
    ) -> tuple[CatalogueEntry, ...]:
        if type(limit) is not int or not 1 <= limit <= 500:
            raise CatalogueError("catalogue limit exceeded")
        entries = self._repository.inspect(catalogue_fingerprint(configuration).digest)
        if exact is not None:
            entries = tuple(
                item
                for item in entries
                if (item.connection, item.library, item.library_id, item.item_id)
                == exact
            )
            if len(entries) != 1:
                raise CatalogueError("catalogue item is unavailable")
        if facet == "eligible":
            entries = tuple(item for item in entries if item.eligible)
        elif facet == "ineligible":
            entries = tuple(item for item in entries if not item.eligible)
        elif facet == "ebook":
            entries = tuple(item for item in entries if item.has_ebook)
        elif facet == "audio":
            entries = tuple(item for item in entries if item.has_audio)
        return tuple(
            sorted(
                entries,
                key=lambda item: (
                    item.connection,
                    item.library,
                    item.library_id,
                    item.item_id,
                ),
            )
        )[:limit]


__all__ = [
    "UNTITLED_CATALOGUE_TITLE",
    "UNTITLED_CATALOGUE_TITLES",
    "CatalogueBusyError",
    "CatalogueEntry",
    "CatalogueError",
    "CatalogueLibraryError",
    "CatalogueReader",
    "CatalogueRepository",
    "CatalogueStaleError",
    "RefreshCurrentCatalogue",
    "UNREAD_CODES",
    "catalogue_fingerprint",
]
