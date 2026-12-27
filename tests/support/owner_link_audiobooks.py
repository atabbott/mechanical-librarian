"""An audiobook prepared beside an owner link, from captured source answers (#1477)."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast
from unittest import mock

import httpx

from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.providers.audible_catalog_metadata import (
    AudibleCatalogMetadataProvider,
)
from mechanical_librarian.adapters.providers.audnexus_metadata import (
    AudnexusMetadataProvider,
)
from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
)
from mechanical_librarian.application import cover_identity
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    MediaMountConfiguration,
    ReportLimits,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.metadata_report import (
    AudioInspectionResult,
    GenerateMetadataReport,
    InspectionResult,
    MetadataReportError,
    ProviderBinding,
    ProviderCoverDescriptor,
    TargetFile,
    TargetSnapshot,
)
from mechanical_librarian.domain import proposal_set, reviewer_decision_summary
from mechanical_librarian.domain.cover_evidence import (
    CoverSource,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    MetadataReport,
    TargetDestination,
    TargetField,
    TargetFieldState,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLinkScope,
    OwnerLinkTarget,
)
from tests.support import owner_link_preparation as prep
from tests.support.audiobook_providers import payload
from tests.support.hardcover_evidence import books_envelope
from tests.support.metadata_report_doubles import (
    FakeAudioInspector,
    FakeInspector,
    FakeTarget,
    audio_result,
)

AUDIO_TITLE = "Ember Tide Protocol"
AUDIO_AUTHOR = "Corin Halloway"
AUDIO_LINK = OwnerLinkTarget(OwnerLinkScope.WORK, "hardcover", "4321", AUDIO_TITLE)

# The work link's audio edition: a second recording, kept only through the
# link's anchor.
LEAD_ASIN = "B0SYNL0NG3"


_LEAD_EDITION = {
    "id": 77,
    "book_id": 4321,
    "asin": LEAD_ASIN,
    "audio_seconds": 58_200,
    "image": None,
    "language": None,
    "contributions": [
        {
            "id": 7,
            "contribution": "Author",
            "author": {"id": 9, "name": AUDIO_AUTHOR},
        },
        {
            "id": 8,
            "contribution": "Narrator",
            "author": {"id": 10, "name": "Ilsa Brandt"},
        },
    ],
}


def _ungated() -> ExitStack:
    """Every shadow-first gate opened: the link's records count as any other."""
    stack = ExitStack()
    for module in (proposal_set, reviewer_decision_summary, cover_identity):
        stack.enter_context(
            mock.patch.object(module, "owner_link_reached", return_value=None)
        )
    return stack


def _audible(request: httpx.Request, *, search: bool) -> httpx.Response:
    body = payload("audible_search")
    if request.url.path.endswith("/products"):
        return httpx.Response(
            200,
            json=body if search else {**body, "products": [], "total_results": 0},
        )
    return httpx.Response(200, json={"product": body["products"][0]})


def _audnexus(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/chapters"):
        return httpx.Response(404, json={})
    book = payload("audnexus_book")
    book["asin"] = request.url.path.split("/")[2]
    return httpx.Response(200, json=book)


def _hardcover_audio(
    editions: tuple[dict[str, object], ...],
) -> HardcoverMetadataProvider:
    def handler(request: httpx.Request) -> httpx.Response:
        operation = json.loads(request.content)["operationName"]
        if operation == "BookById":
            return prep._json(
                books_envelope(
                    [
                        {
                            "id": 4321,
                            "title": AUDIO_TITLE,
                            "contributions": [
                                {
                                    "id": 1,
                                    "contribution": None,
                                    "author": {"id": 9, "name": AUDIO_AUTHOR},
                                }
                            ],
                        }
                    ]
                )
            )
        if operation == "AudioEditions":
            offset = json.loads(request.content)["variables"]["offset"]
            return prep._json(
                {"data": {"editions": list(editions) if offset == 0 else []}}
            )
        if operation == "EditionCovers":
            return prep._json({"data": {"editions": []}})
        return prep._json({"data": {"books": [], "tags": []}})

    return HardcoverMetadataProvider(
        "hardcover",
        httpx.Client(transport=httpx.MockTransport(handler)),
        65_536,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )


def _audio_client(
    cls: Any, name: str, handler: Callable[[httpx.Request], httpx.Response]
) -> Any:
    return cls(
        name,
        httpx.Client(transport=httpx.MockTransport(handler)),
        262_144,
        5.0,
        marketplaces=("us",),
        clock=lambda: 0.0,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )


_AUDIO = audio_result(((ClaimKind.DURATION, "58200.000", "embedded_tag", None),))


def _audio_report(
    tmp_path: Path,
    *,
    search: bool = True,
    editions: tuple[dict[str, object], ...] = (),
    link: OwnerLinkTarget | None = AUDIO_LINK,
    cover_observer: Any = None,
    titled: bool = True,
    audio: AudioInspectionResult = _AUDIO,
    current: Mapping[TargetDestination, object] = MappingProxyType({}),
    audible: Callable[[httpx.Request], httpx.Response] | None = None,
    audnexus: Callable[[httpx.Request], httpx.Response] = _audnexus,
    instead: Mapping[str, tuple[ProviderBinding, ...]] = MappingProxyType({}),
) -> MetadataReport:
    """One audiobook, its sources' answers the captured ones unless given.

    `instead` names the bindings that stand in a source's place.
    """
    path = prep._store(tmp_path)
    if link is not None:
        prep._link(path, "audio", "audiobook", link)
    selected = TargetFile("a" * 64, "book.m4b", "m4b")
    fields = prep._fields()
    if not titled:
        fields = tuple(
            TargetField(TargetDestination.TITLE, TargetFieldState.EMPTY, None)
            if field.destination is TargetDestination.TITLE
            else field
            for field in fields
        )
    fields = tuple(
        field
        if field.destination not in current
        else TargetField(field.destination, TargetFieldState.EMPTY, None)
        if current[field.destination] is None
        else TargetField(
            field.destination,
            TargetFieldState.VALUE,
            current[field.destination],  # type: ignore[arg-type]
        )
        for field in fields
    )
    snapshot = TargetSnapshot(
        "audiobook",
        cast(str, current.get(TargetDestination.TITLE, prep.LOCAL_TITLE))
        if titled
        else None,
        (selected,),
        prep._cover(fields),
        fields=fields,
    )
    sources = (
        ProviderBinding(
            "audible_catalog",
            True,
            lambda: _audio_client(
                AudibleCatalogMetadataProvider,
                "audible_catalog",
                audible or (lambda request: _audible(request, search=search)),
            ),
            authority="audible_catalog",
        ),
        ProviderBinding(
            "audnexus",
            True,
            lambda: _audio_client(AudnexusMetadataProvider, "audnexus", audnexus),
            authority="audnexus",
        ),
        ProviderBinding(
            "hardcover", True, lambda: _hardcover_audio(editions), authority="hardcover"
        ),
    )
    bindings = tuple(
        binding for source in sources for binding in instead.get(source.name, (source,))
    )
    return MetadataReport.from_json(
        GenerateMetadataReport(
            target=FakeTarget([snapshot, snapshot]),
            inspector=FakeInspector(InspectionResult("c" * 64, ())),
            repository_factory=lambda: open_repository(path),
            providers=bindings,
            connection=TargetConnectionConfiguration(
                prep.CONNECTION, "https://example.invalid", "/private/target"
            ),
            library=LibraryConfiguration(
                "audio",
                prep.CONNECTION,
                "library-id",
                "audiobook",
                "audiobooks",
                tuple(sorted(binding.name for binding in bindings)),
            ),
            mount=MediaMountConfiguration("audiobooks", "/media", "/library", True),
            limits=ReportLimits(),
            audio_inspector=FakeAudioInspector(audio),
            cover_observer=cover_observer,
        ).run(prep.ITEM, 0)
    )


class _DescriptorObserver:
    """Admits provider descriptors as the cover observer does: one per source."""

    def __init__(self) -> None:
        self.descriptors: tuple[ProviderCoverDescriptor, ...] = ()

    def observe_current(self, *_: object, **__: object) -> tuple[CoverSource, ...]:
        return ()

    def observe(
        self,
        target: object,
        providers: object,
        local_sources: object,
        descriptors: tuple[ProviderCoverDescriptor, ...] = (),
        *_: object,
    ) -> tuple[CoverSource, ...]:
        if len({value.source_id for value in descriptors}) != len(descriptors):
            raise MetadataReportError("provider cover result is invalid")
        self.descriptors = descriptors
        return ()
