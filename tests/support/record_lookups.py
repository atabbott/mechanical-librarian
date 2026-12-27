"""Books looked up again by the record the owner chose."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
)
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    MediaMountConfiguration,
    ReportLimits,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.metadata_report import (
    GenerateMetadataReport,
    InspectionResult,
    ProviderBinding,
    TargetFile,
    TargetSnapshot,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    LocalClaim,
    MetadataReport,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from tests.support.hardcover_evidence import books_envelope, hardcover_envelope
from tests.support.metadata_report_doubles import (
    FakeAudioInspector,
    FakeInspector,
    FakeTarget,
    audio_result,
)
from tests.support.metadata_report_schemas import default_target_fields

TITLE = "Ember Tide Protocol"


AUTHOR = "Corin Halloway"


CONNECTION = "primary"


ITEM = "item-1"


def _json(value: object, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status, headers={"content-type": "application/json"}, json=value
    )


def _fields(title: str = TITLE) -> tuple[TargetField, ...]:
    return tuple(
        TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, (AUTHOR,))
        if field.destination is TargetDestination.AUTHORS
        else field
        for field in default_target_fields(title)
    )


def _store(tmp_path: Path) -> Path:
    path = tmp_path / "application.sqlite3"
    open_repository(path).close()
    return path


def _prepare(
    path: Path,
    binding: ProviderBinding,
    *,
    research: bool = False,
    research_slot: bool = True,
    refreshed: bool = False,
    audio: bool = False,
    file_identity: str = "a" * 64,
    title: str = TITLE,
    fields: tuple[TargetField, ...] | None = None,
    claims: tuple[LocalClaim, ...] = (),
    also: tuple[ProviderBinding, ...] = (),
) -> MetadataReport:
    """One preparation of the item, as a scheduled search when `research`."""
    media = "audiobook" if audio else "ebook"
    selected = (
        TargetFile(file_identity, "book.m4b", "m4b")
        if audio
        else TargetFile(file_identity, "book.epub", "epub")
    )
    snapshot = TargetSnapshot(
        media, title, (selected,), fields=_fields() if fields is None else fields
    )
    service = GenerateMetadataReport(
        target=FakeTarget([snapshot, snapshot]),
        inspector=FakeInspector(InspectionResult("c" * 64, claims)),
        repository_factory=lambda: open_repository(path),
        providers=(binding, *also),
        connection=TargetConnectionConfiguration(
            CONNECTION, "https://example.invalid", "/private/target"
        ),
        library=LibraryConfiguration(
            "audio" if audio else "ebooks",
            CONNECTION,
            "library-id",
            media,
            "audiobooks" if audio else "books",
            tuple(value.name for value in (binding, *also)),
        ),
        mount=MediaMountConfiguration(
            "audiobooks" if audio else "books", "/media", "/library", True
        ),
        limits=ReportLimits(),
        audio_inspector=(
            FakeAudioInspector(
                audio_result(
                    (
                        (ClaimKind.DURATION, "58200.000", "embedded_tag", None),
                        (ClaimKind.TITLE, TITLE, "embedded_tag", None),
                        (ClaimKind.CREATOR, AUTHOR, "embedded_tag", "author"),
                    )
                )
            )
            if audio
            else None
        ),
        research=research,
        research_slot=research_slot,
        refreshed=refreshed,
    )
    return MetadataReport.from_json(service.run(ITEM, 0))


# --------------------------------------------------------------- Hardcover
def _hc_book(
    title: str = TITLE, *, book: int = 4321, author: str = AUTHOR, **extra: object
) -> dict:
    return {
        "id": book,
        "title": title,
        "description": "A tide engineer races a storm surge.",
        "release_date": "2019-04-02",
        "contributions": [
            {"id": 1, "contribution": None, "author": {"id": 9, "name": author}}
        ],
        "book_series": [
            {"id": 3, "position": 2, "series": {"id": 77, "name": "Tide Cycle"}}
        ],
        "taggings": [
            {
                "id": 5,
                "tag": {
                    "id": 11,
                    "tag": "Science Fiction",
                    "tag_category": {"id": 1, "category": "Genre"},
                },
            },
        ],
        **extra,
    }


class _Hardcover:
    """A Hardcover endpoint: what the search lists and what `BookById` reads."""

    def __init__(
        self,
        search: list[dict],
        book: list[dict] | None = None,
        *,
        book_status: int = 200,
        enabled: bool = True,
        editions: list[dict] | None = None,
    ) -> None:
        self.search = search
        self.book = [] if book is None else book
        # Edition rows the ISBN lane lists, each under the book `_hc_book` reads.
        self.editions = [] if editions is None else editions
        self.book_status = book_status
        self.enabled = enabled
        self.lookups = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        operation = json.loads(request.content)["operationName"]
        if operation == "BookById":
            self.lookups += 1
            if self.book_status != 200:
                return _json({}, self.book_status)
            return _json(books_envelope(self.book))
        if operation == "BooksByTitleAuthor":
            return _json(books_envelope(self.search))
        if self.editions:
            return _json(hardcover_envelope(self.editions, [_hc_book()]))
        return _json({"data": {"editions": []}})

    def binding(self) -> ProviderBinding:
        return ProviderBinding(
            "hardcover",
            self.enabled,
            lambda: HardcoverMetadataProvider(
                "hardcover",
                httpx.Client(transport=httpx.MockTransport(self.handle)),
                65_536,
                sleep=lambda _: None,
                jitter=lambda: 0.0,
            ),
            authority="hardcover",
        )
