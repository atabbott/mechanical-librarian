"""Preparing one synthetic item through the owner link a real store holds (#1477)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

import httpx

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.owner_links import (
    OwnerLinkItem,
    record_owner_link,
)
from mechanical_librarian.adapters.providers.audnexus_metadata import (
    AudnexusMetadataProvider,
)
from mechanical_librarian.adapters.providers.google_books_metadata import (
    GoogleBooksMetadataProvider,
)
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    MediaMountConfiguration,
    ReportLimits,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.metadata_report import (
    AudioInspectionResult,
    CoverObserver,
    GenerateMetadataReport,
    InspectionResult,
    ProviderBinding,
    ReportRepository,
    TargetCover,
    TargetFile,
    TargetSnapshot,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    LocalClaim,
    MetadataReport,
    ProviderObservation,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLinkAction,
    OwnerLinkScope,
    OwnerLinkTarget,
)
from tests.support.metadata_report_doubles import (
    FakeAudioInspector,
    FakeInspector,
    FakeTarget,
    audio_result,
)
from tests.support.metadata_report_schemas import default_target_fields
from tests.support.owner_links import LINKED_AUTHOR, LINKED_TITLE

LOCAL_TITLE = "Local Title"
LOCAL_AUTHOR = "Local Author"
ISBN = "9780306406157"
ASIN = "B000000001"
ITEM = "item-1"
CONNECTION = "primary"


def _store(tmp_path: Path) -> Path:
    path = tmp_path / "state.sqlite3"
    open_repository(path).close()
    return path


def _link(path: Path, library: str, medium: str, target: OwnerLinkTarget) -> None:
    """Record the owner's link through the store, in its own transaction."""
    connection = sqlite3.connect(path, isolation_level=None)
    # A target with no source is a file link (#1478), recorded under an import.
    import_id = None if target.provider is not None else "identifier_import_" + "f" * 64
    try:
        connection.execute("BEGIN IMMEDIATE")
        if import_id is not None:
            connection.execute(
                "INSERT INTO identifier_imports(import_id,connection_name,"
                "library_name,row_count,will_link,already_linked,no_item,ambiguous,"
                "invalid_identifier,wrong_medium,repeated,conflicting,unreadable,"
                "actor,created_at,request_id,request_sha256,preview_digest) "
                "VALUES(?,?,?,1,1,0,0,0,0,0,0,0,0,'owner',1,'import-request-0001',?,?)",
                (import_id, CONNECTION, library, "a" * 64, "b" * 64),
            )
        record_owner_link(
            connection,
            item=OwnerLinkItem(CONNECTION, library, ITEM),
            action=OwnerLinkAction.LINK,
            expected_current=None,
            target=target,
            source="search" if import_id is None else "file",
            medium=medium,
            actor="owner",
            occurred_at=1_700_000_000,
            request_id="request-0000000001",
            request_sha256="a" * 64,
            import_id=import_id,
        )
        connection.execute("COMMIT")
    finally:
        connection.close()


def _fields(title: str = LOCAL_TITLE) -> tuple[TargetField, ...]:
    return tuple(
        TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, (LOCAL_AUTHOR,))
        if field.destination is TargetDestination.AUTHORS
        else field
        for field in default_target_fields(title)
    )


def _cover(fields: tuple[TargetField, ...]) -> TargetCover | None:
    """The cover file behind a populated cover field."""
    return next(
        (
            TargetCover("descriptor", "/cover", ITEM)
            for field in fields
            if field.destination is TargetDestination.COVER
            and field.state is TargetFieldState.VALUE
        ),
        None,
    )


def _json(value: object) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "application/json"}, json=value)


def _google(
    queries: list[str], answer: Callable[[str], object]
) -> GoogleBooksMetadataProvider:
    def handle(request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("q", "")
        queries.append(query)
        return _json(answer(query))

    return GoogleBooksMetadataProvider(
        "google_books",
        httpx.Client(transport=httpx.MockTransport(handle)),
        65_536,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )


def _prepare_ebook(
    path: Path,
    bindings: tuple[ProviderBinding, ...],
    claims: tuple[LocalClaim, ...] = (),
    repository_factory: Callable[[], ReportRepository] | None = None,
    *,
    title: str = LOCAL_TITLE,
    fields: tuple[TargetField, ...] | None = None,
    cover_observer: CoverObserver | None = None,
) -> MetadataReport:
    selected = TargetFile("a" * 64, "book.epub", "epub")
    fields = fields or _fields(title)
    snapshot = TargetSnapshot(
        "ebook", title, (selected,), _cover(fields), fields=fields
    )
    return MetadataReport.from_json(
        GenerateMetadataReport(
            target=FakeTarget([snapshot, snapshot]),
            inspector=FakeInspector(InspectionResult("c" * 64, claims)),
            repository_factory=repository_factory or (lambda: open_repository(path)),
            providers=bindings,
            connection=TargetConnectionConfiguration(
                CONNECTION, "https://example.invalid", "/private/target"
            ),
            library=LibraryConfiguration(
                "ebooks",
                CONNECTION,
                "library-id",
                "ebook",
                "books",
                tuple(sorted(binding.name for binding in bindings)),
            ),
            mount=MediaMountConfiguration("books", "/media", "/library", True),
            limits=ReportLimits(),
            cover_observer=cover_observer,
        ).run(ITEM, 0)
    )


def _provider(report: MetadataReport, name: str) -> ProviderObservation:
    return next(value for value in report.providers if value.provider == name)


RECORDING_AUDIO = audio_result(
    ((ClaimKind.DURATION, "58200.000", "embedded_tag", None),)
)


def _audnexus(runtime_minutes: int | None) -> AudnexusMetadataProvider:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/chapters"):
            return httpx.Response(404, json={})
        return httpx.Response(
            200,
            json={
                "asin": request.url.path.split("/")[2],
                "title": LINKED_TITLE,
                "authors": [{"name": LINKED_AUTHOR}],
                **(
                    {}
                    if runtime_minutes is None
                    else {"runtimeLengthMin": runtime_minutes}
                ),
            },
        )

    return AudnexusMetadataProvider(
        "audnexus",
        httpx.Client(transport=httpx.MockTransport(handle)),
        262_144,
        5.0,
        marketplaces=("us",),
        clock=lambda: 0.0,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )


def _recording_report(
    tmp_path: Path,
    minutes: int | None,
    *,
    provider: str | None = "audible_catalog",
    binding: ProviderBinding | None = None,
    audio: AudioInspectionResult = RECORDING_AUDIO,
    asin: str = ASIN,
) -> MetadataReport:
    source = binding or ProviderBinding(
        "audnexus", True, lambda: _audnexus(minutes), authority="audnexus"
    )
    path = _store(tmp_path)
    _link(
        path,
        "audio",
        "audiobook",
        OwnerLinkTarget(
            OwnerLinkScope.RECORDING, provider, asin, None if provider is None else "A"
        ),
    )
    selected = TargetFile("a" * 64, "book.m4b", "m4b")
    snapshot = TargetSnapshot(
        "audiobook", LOCAL_TITLE, (selected,), fields=_fields(LOCAL_TITLE)
    )
    return MetadataReport.from_json(
        GenerateMetadataReport(
            target=FakeTarget([snapshot, snapshot]),
            inspector=FakeInspector(InspectionResult("c" * 64, ())),
            repository_factory=lambda: open_repository(path),
            providers=(source,),
            connection=TargetConnectionConfiguration(
                CONNECTION, "https://example.invalid", "/private/target"
            ),
            library=LibraryConfiguration(
                "audio",
                CONNECTION,
                "library-id",
                "audiobook",
                "audiobooks",
                (source.name,),
            ),
            mount=MediaMountConfiguration("audiobooks", "/media", "/library", True),
            limits=ReportLimits(),
            audio_inspector=FakeAudioInspector(audio),
        ).run(ITEM, 0)
    )
