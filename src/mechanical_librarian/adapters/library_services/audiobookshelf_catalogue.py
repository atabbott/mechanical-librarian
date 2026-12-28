"""Bounded Audiobookshelf v2.35.1 book-catalogue reader."""

from __future__ import annotations

import hashlib
import json
import ssl
from collections.abc import Callable, Mapping
from dataclasses import replace
from itertools import pairwise
from typing import Any, NamedTuple, TypeGuard, cast
from urllib.parse import quote

import httpx

from mechanical_librarian.adapters.library_services.audiobookshelf_cover_path import (
    observed_cover_path,
)
from mechanical_librarian.adapters.library_services.audiobookshelf_ebook_location import (
    EbookLocation,
    item_relative_path,
    normalize_ebook_location,
    relative_service_path,
)
from mechanical_librarian.application.catalogue import (
    UNTITLED_CATALOGUE_TITLE,
    CatalogueEntry,
    CatalogueError,
    CatalogueLibraryError,
    ItemFile,
    LibraryRead,
    TargetConnectionError,
)
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    MediaMountConfiguration,
)
from mechanical_librarian.domain.audio_inspection import (
    MAX_AUDIO_FILE_RECORDS,
    MAX_AUDIO_TRACKS,
    MAX_TRACK_SEQUENCE,
)
from mechanical_librarian.domain.file_census import extra_files, file_kind
from mechanical_librarian.domain.metadata_report import (
    AUDIO_FILE_FORMATS,
    PREPARED_EBOOK_FORMATS,
    ReportValueError,
    audio_set_identity,
    canonical_json,
    validate_observed_title,
)


class _UnreadItem(CatalogueError):
    """One listed item the service could not give usably (#2013).

    It stays a `CatalogueError`, so any caller of `_entry` sees the type it
    always saw; `_read_item` turns it into an unread entry.
    """

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__("catalogue item is unavailable")


class _ItemNotFound(TargetConnectionError):
    """A 404 for one item's own path: the stale signal of ADR-0031.

    Anywhere else it is the connection-wide `unavailable` it always was.
    """

    def __init__(self) -> None:
        super().__init__("unavailable")


_UNTITLED = UNTITLED_CATALOGUE_TITLE


def transport_error_chain(error: BaseException) -> tuple[BaseException, ...]:
    """The error and everything under it, outermost first.

    `httpcore` re-raises without `from`, so the underlying socket or
    certificate error is the implicit context rather than the declared cause
    (#1008, #2716).
    """
    chain: list[BaseException] = []
    current: BaseException | None = error
    while current is not None and all(current is not seen for seen in chain):
        chain.append(current)
        current = current.__cause__ or current.__context__
    return tuple(chain)


def target_connection_code(error: BaseException) -> str:
    """Classify only the closed, owner-actionable target transport outcome.

    A connection dropped during the handshake also raises a TLS error, but it
    is a dropped connection, which passes by itself (ADR-0055, #2186).
    """
    if isinstance(error, httpx.TransportError) and any(
        isinstance(link, ssl.SSLError)
        and not isinstance(link, (ssl.SSLEOFError, ssl.SSLZeroReturnError))
        for link in transport_error_chain(error)
    ):
        return "tls"
    return "unavailable"


class AudiobookshelfCatalogueReader:
    def __init__(
        self,
        *,
        client_factory: Callable[[str], httpx.Client],
        mounts: dict[str, MediaMountConfiguration],
        maximum_bytes: int,
        timeout_seconds: int,
    ) -> None:
        self._client_factory = client_factory
        self._mounts = mounts
        self._maximum_bytes = maximum_bytes
        self._timeout_seconds = timeout_seconds

    def read_library(
        self,
        connection: str,
        library: LibraryConfiguration,
        remaining: int,
        *,
        reusable: Mapping[str, CatalogueEntry] | None = None,
        read_at: int | None = None,
        kept_path_bytes: Mapping[str, int] | None = None,
    ) -> LibraryRead:
        if type(remaining) is not int or not 0 <= remaining <= 10_000:
            raise CatalogueLibraryError("library_too_large")
        try:
            with self._client_factory(connection) as client:
                libraries = _get(
                    client, "/api/libraries", self._maximum_bytes, self._timeout_seconds
                )
                stated = _book_libraries(libraries).get(library.library_id)
                if stated is None:
                    raise CatalogueLibraryError("library_unavailable")
                summaries: list[dict[str, Any]] = []
                page = 0
                total: int | None = None
                while True:
                    payload = _get(
                        client,
                        f"/api/libraries/{quote(library.library_id, safe='')}/items",
                        self._maximum_bytes,
                        self._timeout_seconds,
                        {
                            "page": str(page),
                            "limit": "100",
                            "minified": "1",
                            "collapsed": "0",
                        },
                    )
                    rows = payload.get("results")
                    if type(rows) is not list or len(rows) > 100:
                        raise CatalogueLibraryError("response_unreadable")
                    reported = payload.get("total")
                    if type(reported) is not int or reported < 0:
                        raise CatalogueLibraryError("response_unreadable")
                    if reported > remaining:
                        raise CatalogueLibraryError("library_too_large")
                    total = reported if total is None else total
                    if total != reported:
                        raise CatalogueLibraryError("response_unreadable")
                    # A row with no item identity names nothing to record, so
                    # it stays a condition of the whole list (#2013).
                    if any(
                        type(row) is not dict or not _is_text(row.get("id"))
                        for row in rows
                    ):
                        raise CatalogueLibraryError("response_unreadable")
                    summaries.extend(rows)
                    if len(summaries) > remaining:
                        raise CatalogueLibraryError("library_too_large")
                    # Audiobookshelf can keep a count lower than what it lists
                    # until it restarts (#2621), so the count alone never ends
                    # the list: a page that isn't full does. A list shorter
                    # than the count is incomplete and must not read as books
                    # removed.
                    if len(summaries) >= total and len(rows) < 100:
                        break
                    if not rows:
                        raise CatalogueLibraryError("response_unreadable")
                    page += 1
                    if page > 100:
                        raise CatalogueLibraryError("library_too_large")
                # A book added between two pages moves a row onto the next one.
                if len({row["id"] for row in summaries}) != len(summaries):
                    raise CatalogueLibraryError("response_unreadable")
                mount = None if library.mount is None else self._mounts[library.mount]
                entries: list[CatalogueEntry] = []
                files: dict[str, tuple[ItemFile, ...] | None] = {}
                # The whole row, so any value Audiobookshelf changes in it
                # reads the item again: a library-wide rename changes the row
                # but not `updatedAt` (#2373). A lone surrogate, half of an
                # emoji, is hashed as it is, so one damaged row leaves the
                # library read (#2582).
                digests = {
                    summary["id"]: hashlib.sha256(
                        canonical_json(summary).encode("utf-8", "surrogatepass")
                    ).hexdigest()
                    for summary in summaries
                }
                reused = {
                    item: entry
                    for item, entry in (reusable or {}).items()
                    if entry.listing_digest == digests.get(item)
                }
                room = MAX_LIBRARY_PATH_BYTES - sum(
                    (kept_path_bytes or {}).get(item, 0) for item in reused
                )
                for summary in summaries:
                    if summary["id"] in reused:
                        entries.append(reused[summary["id"]])
                        continue
                    entry, listed = self._read_item(
                        client, connection, library, mount, summary, room
                    )
                    files[entry.item_id] = listed
                    room -= sum(len(file.path.encode()) for file in listed or ())
                    entries.append(
                        replace(
                            entry,
                            listing_digest=digests[summary["id"]],
                            read_at=read_at,
                            files_known=listed is not None,
                        )
                    )
                return LibraryRead(
                    tuple(entries),
                    *_library_folders(stated),
                    files,
                    _other_libraries(libraries, library.library_id),
                )
        except CatalogueError:
            raise
        except httpx.TransportError as error:
            # httpx keeps certificate verification enabled in the configured
            # target client.  Classifying the outcome must not weaken it.
            raise TargetConnectionError(target_connection_code(error)) from None
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError, OSError):
            raise TargetConnectionError("unavailable") from None

    def _read_item(
        self,
        client: httpx.Client,
        connection: str,
        library: LibraryConfiguration,
        mount: MediaMountConfiguration | None,
        summary: dict[str, Any],
        room: int,
    ) -> tuple[CatalogueEntry, tuple[ItemFile, ...] | None]:
        """Read one listed item and its files, or record why the service could
        not give it.

        Only conditions of this one item are kept here (#2013); everything
        connection-wide still raises, so one bad item no longer stops the
        library and a broken connection still pauses it.
        """
        detail: dict[str, Any] | None = None
        try:
            detail = _get(
                client,
                f"/api/items/{quote(summary['id'], safe='')}",
                self._maximum_bytes,
                self._timeout_seconds,
                {"expanded": "1"},
            )
        except _ItemNotFound:
            code = "changed"
        except CatalogueLibraryError as error:
            code = "oversized" if error.code == "response_too_large" else "unreadable"
        else:
            files = None if mount is None else _item_files(detail, mount, room)
            try:
                entry = _entry(connection, library, mount, summary, detail, files)
                return entry, files
            except _UnreadItem as error:
                code = error.code
            # A detail for another item or library says nothing about this
            # one, so only the listing names it then.
            if (
                detail.get("id") != summary["id"]
                or detail.get("libraryId") != library.library_id
            ):
                detail = None
        return _unread_entry(connection, library, mount, summary, detail, code), None

    def probe_connection(
        self, connection: str, libraries: tuple[LibraryConfiguration, ...]
    ) -> None:
        """Perform the bounded configured ABS trust/read authority probe."""
        try:
            with self._client_factory(connection) as client:
                payload = _get(
                    client,
                    "/api/libraries",
                    self._maximum_bytes,
                    self._timeout_seconds,
                )
                available = _book_libraries(payload)
                if any(library.library_id not in available for library in libraries):
                    # Deliberately retain only the closed owner-actionable
                    # condition; configured IDs never cross this boundary.
                    raise TargetConnectionError("unavailable")
        except TargetConnectionError:
            raise
        except Exception as error:
            raise TargetConnectionError(target_connection_code(error)) from None


def _get(
    client: httpx.Client,
    path: str,
    maximum: int,
    timeout: int,
    params: dict[str, str] | None = None,
) -> dict[str, Any]:
    with client.stream(
        "GET",
        path,
        params=params,
        headers={"Accept": "application/json", "Accept-Encoding": "identity"},
        timeout=timeout,
    ) as response:
        if response.status_code == 401:
            raise TargetConnectionError("authentication")
        if response.status_code == 403:
            raise TargetConnectionError("authorization")
        if response.status_code == 404 and path.startswith("/api/items/"):
            raise _ItemNotFound()
        if (
            response.status_code != 200
            or response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/json"
        ):
            raise TargetConnectionError("unavailable")
        chunks: list[bytes] = []
        size = 0
        for chunk in response.iter_bytes():
            size += len(chunk)
            if size > maximum:
                raise CatalogueLibraryError("response_too_large")
            chunks.append(chunk)
        payload = b"".join(chunks)
    try:
        _json_depth(payload)
        value = json.loads(
            payload.decode("utf-8", "strict"),
            object_pairs_hook=_unique,
            parse_constant=_reject_constant,
        )
    except (UnicodeError, ValueError, RecursionError):
        raise CatalogueLibraryError("response_unreadable") from None
    if type(value) is not dict:
        raise CatalogueLibraryError("response_unreadable")
    return value


def _entry(
    connection: str,
    library: LibraryConfiguration,
    mount: MediaMountConfiguration | None,
    summary: dict[str, Any],
    detail: dict[str, Any],
    files: tuple[ItemFile, ...] | None = None,
) -> CatalogueEntry:
    item_id = summary.get("id")
    if (
        type(item_id) is not str
        or detail.get("id") != item_id
        or summary.get("libraryId") != library.library_id
        or detail.get("libraryId") != library.library_id
        or summary.get("updatedAt") != detail.get("updatedAt")
        or type(detail.get("updatedAt")) is not int
    ):
        raise _UnreadItem("changed")
    # Audiobookshelf marks an item with no audio or ebook file, or whose folder
    # is gone, as missing or invalid; that outranks any shape it then has.
    if (
        summary.get("isMissing") is True
        or summary.get("isInvalid") is True
        or detail.get("isMissing") is True
        or detail.get("isInvalid") is True
    ):
        raise _UnreadItem("no_media")
    media = detail.get("media")
    if type(media) is not dict:
        raise _UnreadItem("unreadable")
    metadata = media.get("metadata")
    if type(metadata) is not dict:
        raise _UnreadItem("unreadable")
    title, invalid_title = _observed_catalogue_title(metadata.get("title"))
    names = _author_names(metadata)
    if names is None:
        raise _UnreadItem("unreadable")
    ebook = media.get("ebookFile")
    plural = media.get("ebookFiles")
    audio_revisions: tuple[object, ...] = (None,)
    audio_parts: tuple[tuple[int | None, int | None], ...] = ((None, None),)
    # Only the files the service itself plays make an item an audiobook: an
    # ebook-only item still answers an empty `audioFiles` list, and that list
    # is not audio (#1319).
    audio_records = included_audio_records(media.get("audioFiles"))
    has_audio = bool(audio_records)
    has_ebook = not (ebook is None and (plural is None or plural == []))
    # An item holding included audio *and* an ebook is the recording with a
    # supplementary ebook beside it, which is how Audiobookshelf itself shows
    # it. It is prepared as the audiobook, and the ebook is read only as
    # corroborating evidence (#1319), so its revision is fingerprinted beside
    # the tracks': an edited EPUB changes that evidence.
    companion: object = None
    classification = "needs-attention"
    file_identity: str | None = None
    service_path: str | None = None
    format_value: str | None = None
    size: int | None = None
    excluded: str | None = None
    if has_audio and has_ebook:
        companion = _companion_fingerprint(ebook, plural, mount, detail)
    if has_audio or not has_ebook:
        # An audiobook library reaches preparation only through a named
        # read-only mount, and as one item however many files that item holds,
        # which mirrors the singular-supported posture the ebook branch below
        # already holds. An unmounted audiobook library keeps exactly the
        # disposition it had before F43: nothing to prepare, and nothing to
        # attend to.
        #
        # Each audio file carries its own revision exactly as an EPUB does, and
        # those are the signals that move when the media changes.  Without them
        # the fingerprint falls back to the item timestamp, which Audiobookshelf
        # also advances on playback -- so listening to an audiobook would
        # re-prepare it, re-hashing multiple gigabytes for files nobody wrote.
        audio_revisions = _audio_set_metadata(audio_records)
        audio_parts = _audio_set_part_numbers(audio_records)
        if mount is None or not audio_records:
            classification = "none"
        else:
            excluded, file_identity, service_path, format_value, size = _audio_set(
                media["audioFiles"], audio_records, mount, detail
            )
    elif type(ebook) is dict and plural is None:
        audio_revisions = (ebook.get("metadata"),)
        try:
            location = normalize_ebook_location(
                ebook,
                service_path=None if mount is None else mount.service_path,
                item=detail,
            )
        except ValueError:
            # With no media folder nothing is located, whatever the paths say.
            excluded = None if mount is None else "files_not_located"
        else:
            # A PDF or another ebook format is not prepared, but the Duplicates
            # view still compares it by its format and size (#1342).
            format_value = location.format
            size = location.size
            # An EPUB, AZW3 or MOBI is prepared; an AZW3 or MOBI from its
            # own header (#751).
            if location.format not in PREPARED_EBOOK_FORMATS:
                excluded = "format_not_prepared"
            elif any(file.extra for file in files or ()):
                # Which of them the item's title and author describe is not
                # known, so none is prepared (#1344).
                excluded = "several_ebook_files"
            else:
                file_identity = location.identity
                service_path = location.relative_path
    else:
        excluded = "ebook_shape_not_prepared"
        audio_revisions = (None,)
    if file_identity is not None:
        classification = "singular-supported"
    if invalid_title:
        # This is deliberately an item disposition, never a target-health
        # condition.  Dropping the usable location prevents report preparation
        # from rereading the untrimmed title through its stricter item boundary.
        classification = "needs-attention"
        excluded = "title_unreadable"
        file_identity = service_path = format_value = None
        size = None
    added_at = detail.get("addedAt")
    source_fingerprint = _source_fingerprint(
        item_id,
        library.library_id,
        detail,
        has_audio=has_audio,
        has_ebook=has_ebook,
        file_identity=file_identity,
        audio_revisions=audio_revisions,
        audio_parts=audio_parts,
        companion=companion,
    )
    return CatalogueEntry(
        connection,
        library.name,
        library.library_id,
        item_id,
        detail["updatedAt"],
        title,
        names,
        has_ebook,
        has_audio,
        classification,
        file_identity,
        service_path,
        format_value,
        # The library's mount and the item's own folder hold for any listed
        # item, so the Duplicates view can compare a copy that is not
        # prepared (#1342). Preparation still takes only an eligible entry.
        None if mount is None else mount.name,
        source_fingerprint,
        _item_path(detail, mount),
        size=size,
        # Read only to say which copy the service added first (#1342); a
        # value of another shape is not stated.
        added_at=added_at if type(added_at) is int and added_at >= 0 else None,
        excluded=excluded,
    )


class _AudioSet(NamedTuple):
    """What one mounted item's audio set gives its entry.

    It has either a reason it is not prepared or the identity preparation
    binds to, never both.
    """

    excluded: str | None
    file_identity: str | None = None
    service_path: str | None = None
    format: str | None = None
    size: int | None = None


def _audio_set(
    stated: list[Any],
    records: tuple[Any, ...],
    mount: MediaMountConfiguration,
    detail: dict[str, Any],
) -> _AudioSet:
    """Admit one item's whole ordered audio set, or say why it is not prepared.

    One item is one preparable unit whether it holds one file or three
    hundred, so the identity is the ordered set's.
    """
    if len(records) > MAX_AUDIO_TRACKS:
        # The owner can act on an item too wide to compose, by splitting it on
        # the service. Its format and size are still facts the Duplicates view
        # compares (#1342), read over every file the service plays: `records`
        # stops one past the bound.
        played = (
            tuple(value for value in stated if not _excluded_file(value))
            if len(stated) <= MAX_AUDIO_FILE_RECORDS
            else ()
        )
        located = _audio_set_locations(played, mount, detail)
        if isinstance(located, _AudioSet) or not located:
            return _AudioSet("too_many_audio_files")
        return _AudioSet(
            "too_many_audio_files",
            format=located[0].format,
            size=sum(value.size for value in located),
        )
    located = _audio_set_locations(records, mount, detail)
    if isinstance(located, _AudioSet):
        return located
    return _AudioSet(
        None,
        audio_set_identity(tuple(value.identity for value in located)),
        located[0].relative_path,
        located[0].format,
        sum(value.size for value in located),
    )


def _source_fingerprint(
    item_id: str,
    library_id: str,
    detail: dict[str, Any],
    *,
    has_audio: bool,
    has_ebook: bool,
    file_identity: str | None,
    audio_revisions: tuple[object, ...],
    audio_parts: tuple[tuple[int | None, int | None], ...],
    companion: object,
) -> str:
    """Fingerprint the reviewed evidence of one readable item.

    Every readable item's fingerprint is pinned by exact-value tests, so this
    shape changes only with a deliberate schema move.
    """
    media = detail["media"]
    metadata = media["metadata"]
    # Audiobookshelf states an item's tags at `media.tags`, beside its
    # metadata, and preparation reads them there first too (#2374).
    observed = {**metadata, "tags": media["tags"]} if "tags" in media else metadata
    reviewed_fields = {
        name: {
            "present": name in observed,
            "value": (
                _fingerprint_observed_title(observed.get(name))
                if name == "title"
                else observed.get(name)
            ),
        }
        for name in (
            "title",
            "subtitle",
            "authors",
            "narrators",
            "series",
            "genres",
            "tags",
            "publishedYear",
            "publishedDate",
            "publisher",
            "description",
            "isbn",
            "asin",
            "language",
            "explicit",
        )
    }
    cover_revision_reference = next(
        (
            value
            for value in (
                detail.get("coverPath"),
                media.get("coverPath"),
                metadata.get("coverPath"),
            )
            if type(value) is str
        ),
        None,
    )
    _, cover_reference, cover_field = observed_cover_path(detail)
    if "media" not in cover_field and "metadata" not in cover_field:
        # Preserve the existing root-only fingerprint, including invalid evidence.
        cover_reference = cover_revision_reference
    revisions = tuple(_file_revision(record) for record in audio_revisions)
    # A one-file item keeps the exact revision shape it had before multi-file
    # items were admitted, so every existing single-file fingerprint is
    # unchanged; beyond one file the ordered list is what moves when any track
    # does.  One file has no order to declare, which is why its shape carries
    # no part numbers; beyond one, each entry carries the disc and track
    # numbers read for that track as well as its revision, so a number edited
    # on its own -- which moves the manifest and the numbering observations
    # composed from it -- moves the fingerprint too.  The service's play
    # position (`index`) is not among them: it always runs 1..n, and decides
    # nothing this build states (#1343).
    media_revision: object = (
        revisions[0]
        if len(revisions) == 1
        else [
            {"disc": disc, "metadata": revision, "track": track}
            for revision, (disc, track) in zip(revisions, audio_parts, strict=True)
        ]
    )
    # Audiobookshelf's item timestamp is also advanced by playback activity, so
    # prefer the file revision when it is available.  Without one, retain the
    # item timestamp as the conservative material-change signal.  A cover path
    # has no independent revision in the supported payload, so its bytes also
    # require that fallback -- but only where this build acquires them.  An
    # audiobook's art is recorded as presence and never acquired, so a cover
    # path does not make its fingerprint depend on a timestamp playback moves.
    companion_revisions = (
        () if companion is None else cast("dict[str, Any]", companion)["revisions"]
    )
    item_revision_fallback = (
        detail["updatedAt"]
        if not all(revisions)
        or not all(companion_revisions)
        or (cover_revision_reference is not None and not has_audio and has_ebook)
        else None
    )
    return hashlib.sha256(
        canonical_json(
            {
                "schema": "audiobookshelf-review-source-v1",
                "identity": {"item_id": item_id, "library_id": library_id},
                "metadata": reviewed_fields,
                "cover": {
                    "field": cover_field,
                    "selected_reference": cover_reference,
                },
                "media": {
                    "file_identity": file_identity,
                    "has_audio": has_audio,
                    "has_ebook": has_ebook,
                    "revision": media_revision,
                    "item_revision_fallback": item_revision_fallback,
                    # Present only on a mixed item, so every audio-only and
                    # ebook-only fingerprint keeps its exact earlier shape.
                    **({} if companion is None else {"companion": companion}),
                },
            }
            # Half of a surrogate pair in one value still moves the fingerprint,
            # and no longer stops the library (#2582).
        ).encode("utf-8", "surrogatepass")
    ).hexdigest()


def _is_text(value: object) -> TypeGuard[str]:
    """Whether a value is text a store can keep: no half of a surrogate pair."""
    return type(value) is str and not any(
        "\ud800" <= character <= "\udfff" for character in value
    )


def _author_names(metadata: dict[str, Any]) -> tuple[str, ...] | None:
    """Return the item's author names, or none when any of them is unusable."""
    authors = metadata.get("authors", [])
    if type(authors) is not list or len(authors) > 32:
        return None
    names = tuple(
        value
        if type(value) is str
        else value.get("name")
        if type(value) is dict
        else None
        for value in authors
    )
    if any(not _is_text(value) or not 1 <= len(value) <= 256 for value in names):
        return None
    return cast("tuple[str, ...]", names)


def _metadata_of(value: object) -> dict[str, Any] | None:
    media = value.get("media") if type(value) is dict else None
    metadata = media.get("metadata") if type(media) is dict else None
    return metadata if type(metadata) is dict else None


def _unread_entry(
    connection: str,
    library: LibraryConfiguration,
    mount: MediaMountConfiguration | None,
    summary: dict[str, Any],
    detail: dict[str, Any] | None,
    code: str,
) -> CatalogueEntry:
    """Name an item the service could not give usably, with nothing to prepare.

    The name is the detail's title, else the listing's own title, else the
    placeholder every unnamed item gets, each through the one title rule.
    """
    detail_metadata = _metadata_of(detail)
    title = _UNTITLED
    for metadata in (detail_metadata, _metadata_of(summary)):
        if metadata is not None and "title" in metadata:
            title, _ = _observed_catalogue_title(metadata["title"])
            if title != _UNTITLED:
                break
    names = None if detail_metadata is None else _author_names(detail_metadata)
    updated_at = summary.get("updatedAt")
    return CatalogueEntry(
        connection,
        library.name,
        library.library_id,
        summary["id"],
        updated_at if type(updated_at) is int and updated_at >= 0 else 0,
        title,
        () if names is None else names,
        False,
        False,
        "needs-attention",
        # The files under it are unknown, not missing (#1344).
        item_path=_item_path(summary, mount),
        unread=code,
    )


def _item_path(
    detail: dict[str, Any], mount: MediaMountConfiguration | None
) -> str | None:
    """An item's own path within its mounted library, matched by an
    identifiers file (#1478) and shown by the Duplicates view (#1342). An
    item whose coordinates do not read keeps none; that never changes its
    classification."""
    if mount is None:
        return None
    try:
        # An item at the mount's root has no path of its own ("" or None).
        return item_relative_path(detail, mount.service_path) or None
    except ValueError:
        return None


# The widest item file list read: every audio record the payload may state, and
# room for the ebooks, images and documents beside them.
MAX_ITEM_FILE_RECORDS = MAX_AUDIO_FILE_RECORDS + 128
# Linux's own limit on a path.
MAX_FILE_PATH_BYTES = 4_096
# What the paths kept for one library may hold together.
MAX_LIBRARY_PATH_BYTES = 32 * 1024 * 1024


def _item_files(
    detail: dict[str, Any], mount: MediaMountConfiguration, room: int
) -> tuple[ItemFile, ...] | None:
    """The book files the service lists under one item, each path once, or
    None for a list that is absent, too long, past the library's `room` in path
    bytes, or holds a record with no usable path: a file missing from it would
    then mean nothing (#1344)."""
    records = detail.get("libraryFiles")
    if type(records) is not list or len(records) > MAX_ITEM_FILE_RECORDS:
        return None
    sizes: dict[str, int | None] = {}
    for record in records:
        metadata = record.get("metadata") if type(record) is dict else None
        path = metadata.get("path") if type(metadata) is dict else None
        if (
            not _is_text(path)
            or not path.startswith("/")
            or len(path.encode()) > MAX_FILE_PATH_BYTES
        ):
            return None
        try:
            relative = relative_service_path(path, mount.service_path)
        except ValueError:
            # A file in another of the library's folders.
            continue
        if file_kind(relative.rpartition("/")[2]) is not None:
            size = cast("dict[str, Any]", metadata).get("size")
            sizes[relative] = size if type(size) is int and 0 <= size < 2**63 else None
    if sum(len(path.encode()) for path in sizes) > room:
        return None
    main = _main_ebook(detail, mount)
    extras = frozenset() if main is None else extra_files(sizes, main)
    return tuple(ItemFile(path, size, path in extras) for path, size in sizes.items())


def _main_ebook(detail: dict[str, Any], mount: MediaMountConfiguration) -> str | None:
    """The one ebook file the service names for an item with no audio of its
    own, as a path in the mount."""
    media = detail.get("media")
    if (
        type(media) is not dict
        or media.get("ebookFiles") is not None
        or included_audio_records(media.get("audioFiles"))
    ):
        return None
    ebook = media.get("ebookFile")
    metadata = ebook.get("metadata") if type(ebook) is dict else None
    path = metadata.get("path") if type(metadata) is dict else None
    try:
        return relative_service_path(path, mount.service_path) if path else None
    except (AttributeError, ValueError):
        return None


def _companion_fingerprint(
    ebook: object,
    plural: object,
    mount: MediaMountConfiguration | None,
    detail: dict[str, Any],
) -> dict[str, object]:
    """Fingerprint a mixed item's ebook files without admitting any of them.

    The ebook is evidence beside the recording, never the preparable unit, so
    a shape the ebook branch would attend to is fingerprinted rather than
    refused: the recording stays preparable whatever the ebook looks like.
    """
    records = (
        (ebook,)
        if plural is None
        else tuple(plural[:128])
        if type(plural) is list
        else (plural,)
    )
    identities: list[str | None] = []
    for record in records:
        try:
            identities.append(
                normalize_ebook_location(
                    record,
                    service_path=None if mount is None else mount.service_path,
                    item=detail,
                ).identity
            )
        except ValueError:
            identities.append(None)
    return {
        "identities": identities,
        "revisions": tuple(
            _file_revision(record.get("metadata") if type(record) is dict else None)
            for record in records
        ),
    }


def _excluded_file(record: object) -> bool:
    return type(record) is dict and record.get("exclude") is True


def included_audio_records(value: object) -> tuple[Any, ...] | None:
    """Return the audio records the service itself plays, or none at all.

    Audiobookshelf drops an excluded file from the recording it plays, so it
    is not part of the service's own order and it is not part of the width the
    composition bound is measured against either: an item of five hundred and
    twenty files with ten excluded is a five-hundred-and-ten-track set. The
    records are therefore dropped before anything counts them.

    The scan stops one record past `MAX_AUDIO_TRACKS` -- beyond that a caller
    only needs to know the set is wider than composition admits -- and a raw
    list past `MAX_AUDIO_FILE_RECORDS` is that same answer without a scan, so
    a hostile payload cannot make counting it the cost. `None` means the
    payload states no audio list at all, which is not an audiobook item.
    """
    if type(value) is not list or not value:
        return None
    if len(value) > MAX_AUDIO_FILE_RECORDS:
        return tuple(value[: MAX_AUDIO_TRACKS + 1])
    records: list[Any] = []
    for record in value:
        if _excluded_file(record):
            continue
        records.append(record)
        if len(records) > MAX_AUDIO_TRACKS:
            break
    return tuple(records)


def _audio_set_metadata(records: tuple[Any, ...] | None) -> tuple[object, ...]:
    """Return every track's revision record, in the service's own order.

    One record per track, because a set is only as current as its least
    current member: a list holding one empty record still falls back to the
    item timestamp, exactly as a single missing revision always did.
    """
    if not records:
        return (None,)
    return tuple(
        record.get("metadata") if type(record) is dict else None for record in records
    )


def _audio_set_part_numbers(
    records: tuple[Any, ...] | None,
) -> tuple[tuple[int | None, int | None], ...]:
    """Return the disc and track numbers read for each track, in list order.

    The part numbers are not revisions, but they are evidence: they decide each
    track's `sequence` and `disc`, and with them the manifest the report
    publishes and the gap and disorder observations composed from it. A set
    whose numbers moved is therefore a set whose report is stale, so they
    travel beside the revisions into the fingerprint.
    """
    if not records:
        return ((None, None),)
    return declared_part_numbers(records)


def declared_part_numbers(
    records: tuple[Any, ...],
) -> tuple[tuple[int | None, int | None], ...]:
    """Read the `(disc, track)` numbers the service parsed for each record.

    Audiobookshelf numbers a sorted set 1..n as `index`, so `index` is the play
    position and never shows a missing or repeated part. The numbers it parsed
    from each file's tags and name can, and this chooses between them per set
    exactly as its own smart track order chooses its sort keys
    (`AudioFileScanner.runSmartTrackOrder`, v2.39.0): the tag disc number when
    every file states one and the sorted values never step by more than one,
    else the file-name disc number under the same test, else no disc at all;
    the file-name track number when it has more distinct values than the tag
    track number, else the tag track number. The records are the included set,
    so an excluded file chooses nothing (#1343).

    Only the integers the service already parsed are read, never tag or name
    text. A value that is not a plain integer within the declared-position
    bound is absent before the keys are chosen, and nothing is ever refused.

    The order is the service's own list order and this never changes it. The
    item reader projects the numbers onto `TargetFile` and the catalogue
    fingerprints them, so both read the same values through this function.

    A single file states no numbers. It has no order to declare, its numbers
    decide no observation, and the service can reparse them (from a tag, or
    from a file name read against an edited title) without moving the file
    revision its fingerprint holds. Reading none for it keeps the catalogue,
    the item reader and the report's currentness check in agreement.
    """
    if len(records) == 1:
        return ((None, None),)
    discs_from_meta = _parsed_numbers(records, "discNumFromMeta")
    discs_from_filename = _parsed_numbers(records, "discNumFromFilename")
    tracks_from_meta = _parsed_numbers(records, "trackNumFromMeta")
    tracks_from_filename = _parsed_numbers(records, "trackNumFromFilename")
    discs = next(
        (
            values
            for values in (discs_from_meta, discs_from_filename)
            if _whole_and_stepwise(values)
        ),
        (None,) * len(records),
    )
    tracks = (
        tracks_from_filename
        if _distinct(tracks_from_filename) > _distinct(tracks_from_meta)
        else tracks_from_meta
    )
    return tuple(zip(discs, tracks, strict=True))


def _parsed_numbers(records: tuple[Any, ...], name: str) -> tuple[int | None, ...]:
    return tuple(
        value
        if type(record) is dict
        and type(value := record.get(name)) is int
        and 0 <= value <= MAX_TRACK_SEQUENCE
        else None
        for record in records
    )


def _whole_and_stepwise(values: tuple[int | None, ...]) -> bool:
    """Whether every file states a number and none steps by more than one."""
    if not values or None in values:
        return False
    ordered = sorted(cast("tuple[int, ...]", values))
    return all(current - previous <= 1 for previous, current in pairwise(ordered))


def _distinct(values: tuple[int | None, ...]) -> int:
    return len({value for value in values if value is not None})


def _file_revision(record: object) -> dict[str, object]:
    return {
        name: value
        for name in ("mtimeMs", "mtime", "modifiedAt", "lastModified")
        if type(record) is dict
        and (value := record.get(name)) is not None
        and (
            (type(value) is int and value >= 0)
            or (type(value) is str and 1 <= len(value) <= 128)
        )
    }


def _audio_set_locations(
    records: tuple[Any, ...], mount: MediaMountConfiguration, detail: dict[str, Any]
) -> tuple[EbookLocation, ...] | _AudioSet:
    """Locate every record of one item's ordered audio set, or say why not.

    The location grammar itself is format-neutral -- it agrees a service
    path, a format token, and an identity -- so the audio branch reuses it
    rather than restating it, and narrows only which formats it will accept.
    A set with one unusable member is admitted as nothing rather than as a
    shorter set: a report bound to a subset of the recording is bound to a
    recording the owner does not have. The first unusable file decides the
    reason.
    """
    locations: list[EbookLocation] = []
    for record in records:
        try:
            location = normalize_ebook_location(
                record, service_path=mount.service_path, item=detail
            )
        except ValueError:
            return _AudioSet("files_not_located")
        if location.format not in AUDIO_FILE_FORMATS:
            return _AudioSet("format_not_prepared", format=location.format)
        locations.append(location)
    if len({value.identity for value in locations}) != len(locations):
        return _AudioSet("files_not_located")
    return tuple(locations)


def _observed_catalogue_title(value: object) -> tuple[str, bool]:
    """Project one target title without promoting item data to target health."""
    try:
        return validate_observed_title(value), False
    except ReportValueError:
        if type(value) is str:
            try:
                return validate_observed_title(value.strip()), True
            except ReportValueError:
                pass
        return _UNTITLED, True


def _fingerprint_observed_title(value: object) -> object:
    """Keep a title current without requiring unsafe text to be encodable."""
    encoded = canonical_json(value)
    try:
        encoded.encode("utf-8")
    except UnicodeEncodeError:
        return {
            "encoding": "utf-8-surrogatepass-sha256",
            "digest": hashlib.sha256(
                encoded.encode("utf-8", "surrogatepass")
            ).hexdigest(),
        }
    return value


def _book_libraries(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    values = payload.get("libraries")
    if type(values) is not list:
        raise CatalogueLibraryError("response_unreadable")
    return {
        value["id"]: value
        for value in values
        if type(value) is dict
        and type(value.get("id")) is str
        and value.get("mediaType") == "book"
    }


def _library_folders(stated: dict[str, Any]) -> tuple[tuple[str, ...], bool]:
    """The library's folders as the service names them, and whether it is set
    to audiobooks only. A folder that cannot be read could be any, so it is
    given as the root, which holds them all (#1344)."""
    folders = stated.get("folders")
    settings = stated.get("settings")
    return (
        tuple(
            folder["fullPath"]
            if type(folder) is dict and _is_text(folder.get("fullPath"))
            else "/"
            for folder in (folders if type(folders) is list else (None,))
        ),
        type(settings) is dict and settings.get("audiobooksOnly") is True,
    )


def _other_libraries(
    payload: dict[str, Any], library_id: str
) -> tuple[tuple[str, str], ...]:
    """Every folder of the service's other libraries, of any media type, each
    with its library's id. One whose record or id cannot be read has none, and
    its folders still count."""
    others: list[tuple[str, str]] = []
    for value in payload["libraries"]:
        stated = value if type(value) is dict else {}
        stated_id = stated.get("id")
        known = stated_id if _is_text(stated_id) else ""
        if known != library_id:
            others.extend((known, folder) for folder in _library_folders(stated)[0])
    return tuple(others)


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value: dict[str, object] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate field")
        value[key] = item
    return value


def _reject_constant(_: str) -> float:
    raise ValueError("non-finite JSON")


def _json_depth(payload: bytes) -> None:
    """Reject syntactically JSON-like nesting beyond the service protocol cap."""
    depth = 0
    quoted = False
    escaped = False
    for byte in payload:
        if quoted:
            if escaped:
                escaped = False
            elif byte == 92:
                escaped = True
            elif byte == 34:
                quoted = False
        elif byte == 34:
            quoted = True
        elif byte in (91, 123):
            depth += 1
            if depth > 100:
                raise CatalogueLibraryError("response_unreadable")
        elif byte in (93, 125):
            depth -= 1
            if depth < 0:
                raise CatalogueLibraryError("response_unreadable")
    if quoted or escaped or depth:
        raise CatalogueLibraryError("response_unreadable")


__all__ = ["AudiobookshelfCatalogueReader"]
