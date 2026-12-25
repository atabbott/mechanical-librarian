"""Downloaded covers kept for reuse, on their own private SQLite database.

Preparation and Find this book's previews ask this store before a cover
request (#2151, ADR-0113). A row maps a digest of the address exactly as
requested, and its redirect route, to the bytes that download gave; the bytes
are kept once per picture. No address, header or contact email is stored.

The file follows the private stores' rules (ADR-0101, ADR-0112): an absent
file is created owner-only with the exact schema, the exact current schema is
accepted, and anything else is refused without mutation. A kept cover is
untrusted: `get` checks its length, digest, media type and final host family
before returning it, and the caller still puts it through the isolated
decoder. A row that fails is deleted and treated as never kept. Losing the
file costs only requests, so nothing here raises into a caller: every fault
is a miss or a skipped write and one value-free event.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from dataclasses import dataclass
from pathlib import Path

from mechanical_librarian.adapters.persistence.binding import (
    _open_private_cache,
    _other_cache_schema,
)
from mechanical_librarian.adapters.providers.remote_cover import (
    _IMAGE_MEDIA_TYPES,
    MAX_BYTES,
)
from mechanical_librarian.application.failure_diagnostics import (
    emit_cover_download_fault,
)
from mechanical_librarian.application.metadata_report import (
    CoverRedirects,
    MetadataReportError,
)
from mechanical_librarian.domain.cover_evidence import CoverFinalHost
from mechanical_librarian.domain.identifiers import canonical_json

# The cover bytes the store keeps before it removes the downloads fetched
# longest ago; a 10,000-work library is estimated at 2 to 7 GB (ADR-0113).
MAX_STORE_BYTES = 8 * 1024**3
# Every key names its derivation, so a change to it misses cleanly.
KEY_VERSION = "cover-download-key-v1"
_LATEST_FETCHED_AT_US = 253_402_300_799_999_999
_CONTENTS_SQL = (
    "CREATE TABLE cover_download_contents ("
    "content_digest TEXT PRIMARY KEY CHECK(length(content_digest)=64 AND content_digest NOT GLOB '*[^0-9a-f]*'), "
    "content_bytes INTEGER NOT NULL CHECK(content_bytes BETWEEN 1 AND 8388608), "
    "content BLOB NOT NULL CHECK(length(content)=content_bytes)) STRICT"
)
# Covering, so the size sum never reads a picture.
_CONTENTS_INDEX_SQL = (
    "CREATE INDEX cover_download_contents_by_size "
    "ON cover_download_contents(content_digest,content_bytes)"
)
_DOWNLOADS_SQL = (
    "CREATE TABLE cover_downloads ("
    "address_digest TEXT NOT NULL CHECK(length(address_digest)=64 AND address_digest NOT GLOB '*[^0-9a-f]*'), "
    "redirects TEXT NOT NULL CHECK(redirects IN ('none','open_library_archive')), "
    "fetched_at_us INTEGER NOT NULL CHECK(fetched_at_us BETWEEN 0 AND 253402300799999999), "
    "media_type TEXT NOT NULL CHECK(media_type IN ('image/jpeg','image/png','image/webp')), "
    "final_host TEXT CHECK((redirects='none' AND final_host IS NULL) OR (redirects='open_library_archive' AND final_host IS NOT NULL AND final_host IN ('covers.openlibrary.org','archive.org','us.archive.org'))), "
    "content_digest TEXT NOT NULL CHECK(length(content_digest)=64 AND content_digest NOT GLOB '*[^0-9a-f]*'), "
    "PRIMARY KEY(address_digest)) STRICT, WITHOUT ROWID"
)
_AGE_INDEX_SQL = "CREATE INDEX cover_downloads_by_age ON cover_downloads(fetched_at_us)"
_CONTENT_INDEX_SQL = (
    "CREATE INDEX cover_downloads_by_content ON cover_downloads(content_digest)"
)
_EXPECTED_OBJECTS = (
    ("index", "cover_download_contents_by_size", _CONTENTS_INDEX_SQL),
    ("index", "cover_downloads_by_age", _AGE_INDEX_SQL),
    ("index", "cover_downloads_by_content", _CONTENT_INDEX_SQL),
    ("index", "sqlite_autoindex_cover_download_contents_1", None),
    ("table", "cover_download_contents", _CONTENTS_SQL),
    ("table", "cover_downloads", _DOWNLOADS_SQL),
)
_REFUSED = "cover download database is unavailable or incompatible"
# The ceiling's two reads; the index-plan test runs these same strings.
_TOTAL_BYTES = "SELECT coalesce(sum(content_bytes),0) FROM cover_download_contents"
# length() stops at a NUL, so the schema's CHECKs cannot bound a digest
# written past them; every read bounds the UTF-8 bytes it brings out.
_OLDEST = (
    "SELECT address_digest,content_digest FROM cover_downloads "
    "WHERE length(CAST(address_digest AS BLOB))=64 "
    "AND length(CAST(content_digest AS BLOB))=64 "
    "ORDER BY fetched_at_us LIMIT 64"
)
# Once no row with names in bounds is left, the rest go in SQLite.
_DELETE_MALFORMED = (
    "DELETE FROM cover_downloads WHERE length(CAST(address_digest AS BLOB))<>64 "
    "OR length(CAST(content_digest AS BLOB))<>64"
)
_DELETE_UNNAMED = (
    "DELETE FROM cover_download_contents WHERE NOT EXISTS (SELECT 1 FROM "
    "cover_downloads d WHERE d.content_digest=cover_download_contents.content_digest)"
)
_HELD_AT = (
    "SELECT CASE WHEN length(CAST(content_digest AS BLOB))=64 THEN content_digest "
    "END,fetched_at_us FROM cover_downloads WHERE address_digest=?"
)
_GET = (
    "SELECT CASE WHEN length(CAST(d.redirects AS BLOB))<=32 THEN d.redirects END,"
    "d.fetched_at_us,"
    "CASE WHEN length(CAST(d.media_type AS BLOB))<=32 THEN d.media_type END,"
    "CASE WHEN length(CAST(d.final_host AS BLOB))<=32 THEN d.final_host END,"
    "CASE WHEN length(CAST(d.content_digest AS BLOB))=64 THEN d.content_digest END,"
    "c.content_bytes,CASE WHEN length(c.content)<=? THEN c.content END "
    "FROM cover_downloads d LEFT JOIN cover_download_contents c "
    "ON c.content_digest=d.content_digest WHERE d.address_digest=?"
)
# Content no address names any more; run with each digest a change released.
_DELETE_ORPHAN = (
    "DELETE FROM cover_download_contents WHERE content_digest=? AND NOT EXISTS "
    "(SELECT 1 FROM cover_downloads WHERE content_digest=?)"
)


@dataclass(frozen=True, slots=True)
class KeptCover:
    """One kept download that passed the store's checks; still undecoded."""

    content: bytes
    media_type: str
    final_host: CoverFinalHost | None


def cover_download_key(address: str, redirects: CoverRedirects) -> str:
    """The SHA-256 of the address exactly as requested and its redirect route.

    No header (the User-Agent carries the owner's contact email), provider,
    book or source id is part of it, so one address is one download.
    """
    return hashlib.sha256(
        canonical_json(
            {"address": address, "redirects": redirects.value, "v": KEY_VERSION}
        ).encode("utf-8")
    ).hexdigest()


class SQLiteCoverDownloadStore:
    """Read and keep downloaded covers; never raise into a caller."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self._lock = threading.RLock()
        # Addresses whose removal could not commit: a miss until it does, or
        # until a download replaces them, for as long as this store is open.
        self._withdrawn: set[str] = set()

    @classmethod
    def open(cls, path: Path) -> SQLiteCoverDownloadStore:
        """Open or create the exact-current store at ``path``, or refuse it."""
        return cls(
            _open_private_cache(
                path,
                (
                    _CONTENTS_SQL,
                    _CONTENTS_INDEX_SQL,
                    _DOWNLOADS_SQL,
                    _AGE_INDEX_SQL,
                    _CONTENT_INDEX_SQL,
                ),
                _EXPECTED_OBJECTS,
                _REFUSED,
            )
        )

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def get(self, address: str, redirects: CoverRedirects) -> KeptCover | None:
        """Return one checked download, or None for a miss. A hit writes nothing."""
        with self._lock:
            try:
                key = cover_download_key(address, redirects)
                if key in self._withdrawn:
                    return None
                row = self._connection.execute(_GET, (MAX_BYTES, key)).fetchone()
                if row is None:
                    return None
                route, fetched_at_us, media_type, host, digest, size, content = row
                kept = _checked(
                    redirects,
                    route,
                    fetched_at_us,
                    media_type,
                    host,
                    digest,
                    size,
                    content,
                )
                if kept is not None:
                    return kept
                self._connection.execute("BEGIN IMMEDIATE")
                self._release(key, digest)
                self._connection.execute("COMMIT")
            except (sqlite3.Error, ValueError, TypeError):
                self._rollback()
                emit_cover_download_fault("read_failed")
                return None
            except BaseException:
                self._rollback()
                raise
        emit_cover_download_fault("row_corrupt")
        return None

    def keep(
        self,
        address: str,
        redirects: CoverRedirects,
        content: bytes,
        media_type: str,
        final_host: CoverFinalHost | None,
        fetched_at_us: int,
    ) -> bool:
        """Keep one download that decoded, under its address; return whether
        the write committed.

        It replaces the one held unless that one was fetched later, so a
        preparation that finishes late cannot undo a newer download. The
        downloads fetched longest ago are then removed until the store is
        under its ceiling; a picture another address still names stays.
        """
        with self._lock:
            try:
                key = cover_download_key(address, redirects)
                digest = hashlib.sha256(content).hexdigest()
                self._connection.execute("BEGIN IMMEDIATE")
                self._connection.execute(
                    "INSERT INTO cover_download_contents(content_digest,content_bytes,"
                    "content) VALUES(?,?,?) ON CONFLICT(content_digest) DO UPDATE SET "
                    "content_bytes=excluded.content_bytes,content=excluded.content",
                    (digest, len(content), content),
                )
                held = self._connection.execute(_HELD_AT, (key,)).fetchone()
                replaced = self._connection.execute(
                    "INSERT INTO cover_downloads(address_digest,redirects,fetched_at_us,"
                    "media_type,final_host,content_digest) VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(address_digest) DO UPDATE SET "
                    "redirects=excluded.redirects,fetched_at_us=excluded.fetched_at_us,"
                    "media_type=excluded.media_type,final_host=excluded.final_host,"
                    "content_digest=excluded.content_digest "
                    "WHERE excluded.fetched_at_us>=cover_downloads.fetched_at_us",
                    (
                        key,
                        redirects.value,
                        fetched_at_us,
                        media_type,
                        None if final_host is None else final_host.value,
                        digest,
                    ),
                ).rowcount
                # Whichever of the two pictures the address no longer names.
                for released in {digest, *(() if held is None else held[:1])}:
                    self._connection.execute(_DELETE_ORPHAN, (released, released))
                self._prune()
                self._connection.execute("COMMIT")
                # Only a newer download ends a miss: an older one left the held
                # one in place, and one fetched at the same time may be the
                # very download whose removal failed.
                if replaced and (
                    held is None or type(held[1]) is not int or held[1] < fetched_at_us
                ):
                    self._withdrawn.discard(key)
            except (sqlite3.Error, ValueError, TypeError, AttributeError):
                self._rollback()
                emit_cover_download_fault("write_failed")
                return False
            except BaseException:
                self._rollback()
                raise
        return True

    def discard(
        self,
        address: str,
        redirects: CoverRedirects,
        *,
        refused: bytes | None = None,
        before_us: int | None = None,
    ) -> None:
        """Remove one kept download: the one its book's search replaces, or,
        given the `refused` content the decoder refused, that download only,
        so one kept since under the same address stays. With `before_us`,
        only a download fetched before that time goes, so a search never
        removes one a later request kept. An unconditional removal that
        cannot commit leaves the address a miss while this store is open."""
        key = None
        with self._lock:
            try:
                key = cover_download_key(address, redirects)
                self._connection.execute("BEGIN IMMEDIATE")
                held = self._connection.execute(_HELD_AT, (key,)).fetchone()
                removed = held is not None and (
                    (refused is None or held[0] == hashlib.sha256(refused).hexdigest())
                    and (
                        before_us is None
                        or type(held[1]) is not int
                        or held[1] < before_us
                    )
                )
                if held is not None and removed:
                    self._release(key, held[0])
                self._connection.execute("COMMIT")
                # A removal that left the download in place ends no miss.
                if held is None or removed:
                    self._withdrawn.discard(key)
            except (sqlite3.Error, ValueError, TypeError):
                self._rollback()
                if key is not None and refused is None:
                    self._withdrawn.add(key)
                emit_cover_download_fault("write_failed")
                return
            except BaseException:
                self._rollback()
                raise
        if refused is not None:
            emit_cover_download_fault("copy_refused")

    def _prune(self) -> None:
        """Remove the downloads fetched longest ago until the store is under
        its ceiling, inside the caller's transaction; a picture another
        address still names stays. Rows whose names are out of bounds are
        removed in SQLite once nothing else is left; a store still over the
        ceiling then raises, so the write is rolled back."""
        (total,) = self._connection.execute(_TOTAL_BYTES).fetchone()
        excess = total - MAX_STORE_BYTES
        while excess > 0:
            oldest = self._connection.execute(_OLDEST).fetchall()
            if not oldest:
                self._connection.execute(_DELETE_MALFORMED)
                self._connection.execute(_DELETE_UNNAMED)
                (total,) = self._connection.execute(_TOTAL_BYTES).fetchone()
                if total > MAX_STORE_BYTES:
                    raise sqlite3.DatabaseError("cover download store over its ceiling")
                return
            for held_key, held_digest in oldest:
                if excess <= 0:
                    break
                excess -= self._release(held_key, held_digest)

    def _release(self, key: str, digest: object) -> int:
        """Delete one address row, and its picture if nothing else names it;
        return the picture bytes that freed."""
        self._connection.execute(
            "DELETE FROM cover_downloads WHERE address_digest=?", (key,)
        )
        freed = self._connection.execute(
            _DELETE_ORPHAN + " RETURNING content_bytes", (digest, digest)
        ).fetchall()
        return sum(int(size) for (size,) in freed)

    def _rollback(self) -> None:
        try:
            with self._lock:
                if self._connection.in_transaction:
                    self._connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass


def _checked(
    redirects: CoverRedirects,
    route: object,
    fetched_at_us: object,
    media_type: object,
    host: object,
    digest: object,
    size: object,
    content: object,
) -> KeptCover | None:
    """The kept cover when every stored field is what `keep` writes, else None."""
    if (
        route != redirects.value
        or type(fetched_at_us) is not int
        or not 0 <= fetched_at_us <= _LATEST_FETCHED_AT_US
        or type(media_type) is not str
        or media_type not in _IMAGE_MEDIA_TYPES
        or type(size) is not int
        or not 1 <= size <= MAX_BYTES
        or type(content) is not bytes
        or len(content) != size
        or type(digest) is not str
        or hashlib.sha256(content).hexdigest() != digest
    ):
        return None
    if redirects is CoverRedirects.NONE:
        return None if host is not None else KeptCover(content, media_type, None)
    if type(host) is not str or host not in {item.value for item in CoverFinalHost}:
        return None
    return KeptCover(content, media_type, CoverFinalHost(host))


def other_schema(connection: sqlite3.Connection) -> bool:
    """Whether the cover-download database's objects are not this build's.

    Shared with the container's check before the server starts (#2244). A
    failed read raises `sqlite3.Error`.
    """
    return _other_cache_schema(connection, _EXPECTED_OBJECTS)


def open_cover_download_store(path: Path) -> SQLiteCoverDownloadStore | None:
    """Open the store, or degrade to live downloads with one value-free event."""
    try:
        return SQLiteCoverDownloadStore.open(path)
    except MetadataReportError:
        emit_cover_download_fault("unavailable")
        return None


__all__ = [
    "MAX_STORE_BYTES",
    "KeptCover",
    "SQLiteCoverDownloadStore",
    "cover_download_key",
    "open_cover_download_store",
]
