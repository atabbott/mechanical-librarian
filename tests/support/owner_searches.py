"""The owner's search for a book, over a fake library and fake sources."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, cast

from mechanical_librarian.adapters.providers.retry_safety import ProviderRequestPacer
from mechanical_librarian.application.configuration import (
    ConfigurationError,
    LibraryConfiguration,
    ProviderConnectionConfiguration,
)
from mechanical_librarian.application.owner_search import (
    OwnerSearchLimits,
    OwnerSearchRequest,
    OwnerSearchService,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    default_target_fields,
)
from mechanical_librarian.domain.owner_link import (
    OwnerSearchAnswer,
    OwnerSearchCover,
    OwnerSearchQuery,
    OwnerSearchRecord,
)

CONNECTION, LIBRARY, ITEM = "abs", "books", "item-1"


TOKEN, OTHER = "session-token-a", "session-token-b"


WALL = 1_800_000_000.0


def _report(item: str = ITEM, title: str = "Current title") -> str:
    fields = tuple(
        TargetField(TargetDestination.AUTHORS, TargetFieldState.VALUE, ("Ada",))
        if value.destination is TargetDestination.AUTHORS
        else value
        for value in default_target_fields(title)
    )
    return MetadataReport.create(
        target=TargetFacts(CONNECTION, LIBRARY, item, fields),
        file=FileFacts(0, "a" * 64, "b" * 64),
        local_claims=(
            LocalClaim.create(
                kind=ClaimKind.TITLE,
                observed=title,
                # A book file's title reads without its soft hyphens (#2522).
                canonical=title.replace("\u00ad", ""),
                excerpt=title,
                applicability="not_applicable",
                checksum="not_applicable",
                applicability_basis="not_applicable",
                scope=ClaimScope.WORK,
            ),
        ),
        local_reasons=("opening_matter_title",),
        providers=(),
    ).to_json()


def _record(identity: str, *, cover: bool = True) -> OwnerSearchRecord:
    candidate = f"open-library-work-{identity.removeprefix('/works/')}"
    claims = (
        ProviderClaim.create(
            provider="open_library",
            candidate=candidate,
            kind=ClaimKind.TITLE,
            value="Current title",
            state=FieldState.VALID,
            scope=ClaimScope.WORK,
            applicability="not_applicable",
            raw_order=0,
        ),
        ProviderClaim.create(
            provider="open_library",
            candidate=candidate,
            kind=ClaimKind.CREATOR,
            value="Ada",
            state=FieldState.VALID,
            scope=ClaimScope.WORK,
            applicability="not_applicable",
            role="author",
            raw_order=1,
        ),
    )
    return OwnerSearchRecord(
        ProviderCandidate(candidate, candidate, claims),
        identity,
        cover=OwnerSearchCover("https://covers.openlibrary.org/b/id/1-L.jpg")
        if cover
        else None,
    )


@dataclass
class _Clocks:
    wall: float = WALL
    mono: float = 100.0

    def advance(self, seconds: float) -> None:
        self.wall += seconds
        self.mono += seconds


@dataclass
class _Works:
    documents: dict[str, str] = field(default_factory=lambda: {ITEM: _report()})
    link_row_id: str | None = None
    could_not_finish: bool = False
    reads: int = 0

    def read_owner_search_work(
        self, connection: str, library: str, item: str
    ) -> tuple[str, str | None, bool] | None:
        self.reads += 1
        if (connection, library) != (CONNECTION, LIBRARY) or item not in self.documents:
            return None
        return self.documents[item], self.link_row_id, self.could_not_finish


@dataclass
class _Source:
    answer: Callable[[OwnerSearchQuery], OwnerSearchAnswer]
    queries: list[OwnerSearchQuery] = field(default_factory=list)

    def owner_search(
        self, query: OwnerSearchQuery, *, deadline: float
    ) -> OwnerSearchAnswer:
        self.queries.append(query)
        return self.answer(query)


_PROVIDERS = (
    ProviderConnectionConfiguration("gb", True, False, None, adapter="google_books"),
    ProviderConnectionConfiguration("inv", True, True, None, adapter="inventaire"),
    ProviderConnectionConfiguration(
        "ol", True, True, None, adapter="open_library", contact_email="o@example.org"
    ),
)


class _Configuration:
    limits = SimpleNamespace(timeout_seconds=30)

    def __init__(self, providers: tuple[ProviderConnectionConfiguration, ...]):
        self.providers = providers

    def select(self, connection: str, library: str) -> tuple[Any, ...]:
        if (connection, library) != (CONNECTION, LIBRARY):
            raise ConfigurationError("requested connection or library is unavailable")
        selected = LibraryConfiguration(
            LIBRARY,
            CONNECTION,
            "library-1",
            "book",
            None,
            tuple(sorted(value.name for value in self.providers)),
        )
        return None, selected, None, self.providers


@dataclass
class _Harness:
    service: OwnerSearchService
    clocks: _Clocks
    source: _Source
    works: _Works
    pacer: ProviderRequestPacer
    fetched: list[OwnerSearchCover]
    throttling: dict[str, object]


def _harness(
    answer: Callable[[OwnerSearchQuery], OwnerSearchAnswer] | None = None,
    *,
    providers: tuple[ProviderConnectionConfiguration, ...] = _PROVIDERS,
    preview: Callable[[OwnerSearchCover], bytes] = lambda _: b"preview-bytes",
    limits: OwnerSearchLimits | None = None,
    pacer_type: type[ProviderRequestPacer] = ProviderRequestPacer,
    interval: float = 60.0,
) -> _Harness:
    clocks = _Clocks()
    source = _Source(
        answer or (lambda _: OwnerSearchAnswer((_record("/works/OL1W"),), more=False))
    )
    works = _Works()
    pacer = pacer_type(
        interval,
        clock=lambda: clocks.mono,
        sleep=lambda seconds: clocks.advance(seconds),
    )
    fetched: list[OwnerSearchCover] = []
    throttling: dict[str, object] = {"entries": []}

    def fetch(cover: OwnerSearchCover, deadline: float) -> bytes:
        fetched.append(cover)
        return preview(cover)

    service = OwnerSearchService(
        configuration=cast(Any, _Configuration(providers)),
        works=works,
        adapter=lambda provider, *, marketplaces: source,
        pacers={"open_library": pacer},
        throttling=lambda: throttling,
        fetch_preview=fetch,
        clock=lambda: clocks.wall,
        monotonic=lambda: clocks.mono,
        limits=limits,
    )
    return _Harness(service, clocks, source, works, pacer, fetched, throttling)


def _request(**changes: Any) -> OwnerSearchRequest:
    values: dict[str, Any] = {
        "connection": CONNECTION,
        "library": LIBRARY,
        "item": ITEM,
        "provider": "open_library",
        "lane": "title_authors",
        "title": "Current title",
        "authors": ("Ada",),
    }
    values.update(changes)
    return OwnerSearchRequest(**values)
