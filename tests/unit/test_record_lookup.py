"""A matched record looked up before a scheduled search lets it go (#1353).

ADR-0111. Each case prepares the same item and file twice through the real
`GenerateMetadataReport`, with the real Hardcover, Open Library and
Inventaire adapters over synthetic answers (`httpx.MockTransport`) and one
real report store: first an ordinary preparation whose search lists record
R, then a scheduled search. The keep rule is the real
`SQLiteReviewPreparationRepository._proposes_the_same`.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from mechanical_librarian.adapters.persistence.ledger_meta import derived_epoch
from mechanical_librarian.adapters.persistence.metadata_reports import open_repository
from mechanical_librarian.adapters.persistence.owner_links import (
    OwnerLinkItem,
    record_owner_link,
)
from mechanical_librarian.adapters.persistence.review_preparation import (
    SQLiteReviewPreparationRepository,
    _newly_failed,
)
from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
)
from mechanical_librarian.adapters.providers.inventaire_metadata import (
    InventaireMetadataProvider,
    InventairePacer,
)
from mechanical_librarian.adapters.providers.open_library_metadata import (
    OpenLibraryMetadataProvider,
    OpenLibraryPacer,
)
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    MediaMountConfiguration,
    ReportLimits,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.metadata_report import (
    OWNER_LINK_MERGED_DIAGNOSTIC,
    GenerateMetadataReport,
    InspectionResult,
    MetadataDiscoveryLane,
    MetadataDiscoveryPlan,
    ProviderBinding,
    TargetFile,
    TargetSnapshot,
    metadata_discovery_plan,
    record_lookup_plan,
)
from mechanical_librarian.application.provider_recovery_policy import adapter_faulted
from mechanical_librarian.application.provider_retry_successor import (
    ConfiguredProviderRetry,
    GenerateProviderRetrySuccessor,
)
from mechanical_librarian.domain.failure_diagnostics import FailureCategory
from mechanical_librarian.domain.metadata_report import (
    MAX_PROVIDER_DISCOVERY_QUERIES,
    PROVIDER_RECOVERY_ELIGIBLE_STATUSES,
    CarriedRecord,
    ClaimKind,
    ClaimScope,
    LocalClaim,
    MetadataReport,
    ProviderQueryKind,
    ProviderStatus,
    ReportValueError,
    TargetDestination,
    TargetField,
    TargetFieldState,
    canonical_json,
    discovery_lane_identity,
    report_content_address,
)
from mechanical_librarian.domain.owner_link import (
    OwnerLinkAction,
    OwnerLinkScope,
    OwnerLinkTarget,
)
from mechanical_librarian.domain.proposal_set import (
    admitted_source_records,
    evaluate_report,
)
from mechanical_librarian.infrastructure.security.credentials import inventaire_client
from tests.support.hardcover_evidence import (
    books_envelope,
    hardcover_envelope,
    isbn_claim,
)
from tests.support.metadata_report_doubles import (
    FakeAudioInspector,
    FakeInspector,
    FakeTarget,
    audio_result,
)
from tests.support.metadata_report_schemas import default_target_fields

TITLE = "Ember Tide Protocol"
AUTHOR = "Corin Halloway"
CHANGED = "Ember Tide Protocol Revisited"
CONNECTION = "primary"
ITEM = "item-1"
HARDCOVER = "hardcover-work-0000004321"
OPEN_LIBRARY = "open-library-edition-OL9M"
INVENTAIRE = "inventaire-work-wd-Q100"
SECOND_ISBN = "9781861972712"


def _second_isbn_claim() -> LocalClaim:
    return LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed=SECOND_ISBN,
        canonical=SECOND_ISBN,
        excerpt=f"eBook ISBN: {SECOND_ISBN}",
        applicability="ebook",
        checksum="valid_isbn_13",
        applicability_basis="ebook",
        scope=ClaimScope.EDITION,
    )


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


def _same(path: Path, prior: MetadataReport, new: MetadataReport) -> bool:
    """The real keep rule (ADR-0102 decision 5), unbound, at the store's epoch."""
    connection = sqlite3.connect(path)
    try:
        prior_set = evaluate_report(
            prior, None, None, derived_epoch=derived_epoch(connection)
        )
        store = SimpleNamespace(
            _current_resolved_metadata_policy=lambda library: None,
            _connection=connection,
        )
        return SQLiteReviewPreparationRepository._proposes_the_same(
            store,  # type: ignore[arg-type]
            new,
            prior.report_id,
            prior_set.proposal_set_id,
        )
    finally:
        connection.close()


def _record_lane(report: MetadataReport, provider: str):
    observation = next(
        value for value in report.providers if value.provider == provider
    )
    return next(
        (lane for lane in observation.lanes if lane.kind is ProviderQueryKind.RECORD),
        None,
    )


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


# ------------------------------------------------------------ Open Library
class _OpenLibrary:
    def __init__(
        self,
        listed: bool,
        title: str = TITLE,
        first: str = "OL9M",
        edition: str = "OL9M",
    ) -> None:
        self.listed = listed
        self.title = title
        self.first = first
        # The edition the search answer names under the work.
        self.edition = edition
        self.paths: list[str] = []

    def _edition(self, key: str, publisher: str, date: str) -> dict:
        return {
            "key": f"/books/{key}",
            "works": [{"key": "/works/OL5W"}],
            "title": self.title,
            "isbn_13": ["9780306406157"] if key == "OL9M" else ["9780141439518"],
            "publishers": [publisher],
            "publish_date": date,
            "languages": [{"key": "/languages/eng"}],
            "physical_format": "eBook",
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if path == "/search.json":
            docs = (
                [
                    {
                        "key": "/works/OL5W",
                        "author_name": [AUTHOR],
                        "author_key": ["OL7A"],
                        "publisher": ["Tidewater Press", "Harbour Books"],
                        "publish_date": ["2019", "2021"],
                        "language": ["eng"],
                        "edition_key": ["OL9M", "OL8M"],
                        "editions": {"docs": [{"key": f"/books/{self.edition}"}]},
                    }
                ]
                if self.listed
                else []
            )
            return _json({"numFound": len(docs), "docs": docs})
        documents = {
            "/books/OL9M.json": self._edition("OL9M", "Tidewater Press", "2019"),
            "/books/OL8M.json": self._edition("OL8M", "Harbour Books", "2021"),
            "/works/OL5W.json": {
                "key": "/works/OL5W",
                "title": self.title,
                "description": "A tide engineer races a storm surge.",
                "authors": [
                    {
                        "author": {"key": "/authors/OL7A"},
                        "type": {"key": "/type/author_role"},
                    }
                ],
                "subjects": ["Science fiction"],
            },
            "/works/OL5W/editions.json": {"entries": [{"key": f"/books/{self.first}"}]},
            "/authors/OL7A.json": {"key": "/authors/OL7A", "name": AUTHOR},
        }
        return _json(documents[path])

    def binding(self) -> ProviderBinding:
        return ProviderBinding(
            "open_library",
            True,
            lambda: OpenLibraryMetadataProvider(
                "open_library",
                httpx.Client(transport=httpx.MockTransport(self.handle)),
                65_536,
                pacer=OpenLibraryPacer(sleep=lambda _: None),
            ),
            authority="open_library",
        )


# --------------------------------------------------------------- Inventaire
class _Inventaire:
    def __init__(self, listed: bool, title: str = TITLE, *, names: int = 200) -> None:
        self.listed = listed
        self.title = title
        # The status the read of the author's name answers with.
        self.names = names

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/search":
            results = [{"id": "Q100", "uri": "wd:Q100", "type": "works"}]
            return _json({"results": results if self.listed else []})
        uris = request.url.params.get_list("uris")
        if uris == ["wd:Q100"]:
            work = {
                "uri": "wd:Q100",
                "labels": {"en": self.title},
                "claims": {
                    "wdt:P1476": [self.title],
                    "wdt:P50": ["wd:Q42"],
                    "wdt:P577": ["2019-04-02"],
                },
            }
            return _json({"entities": {"wd:Q100": work}, "redirects": {}})
        assert uris == ["wd:Q42"], uris
        if self.names != 200:
            return httpx.Response(self.names, json={"status": self.names})
        return _json(
            {
                "entities": {
                    "wd:Q42": {"uri": "wd:Q42", "labels": {"en": AUTHOR}, "claims": {}}
                },
                "redirects": {},
            }
        )

    def binding(self) -> ProviderBinding:
        return ProviderBinding(
            "inventaire",
            True,
            lambda: InventaireMetadataProvider(
                "inventaire",
                inventaire_client(5, transport=httpx.MockTransport(self.handle)),
                65_536,
                pacer=InventairePacer(0.001, clock=lambda: 10.0, sleep=lambda _: None),
                clock=lambda: 10.0,
                wall_clock=lambda: 1_700_000_000.0,
                sleep=lambda _: None,
                jitter=lambda: 0.5,
            ),
            authority="inventaire",
        )


def _searched_then_dropped(
    tmp_path: Path,
    first: ProviderBinding,
    second: ProviderBinding,
    *,
    audio: bool = False,
) -> tuple[Path, MetadataReport, MetadataReport]:
    """A preparation whose search matched, then a scheduled search."""
    path = _store(tmp_path)
    prior = _prepare(path, first, audio=audio)
    return path, prior, _prepare(path, second, research=True, audio=audio)


# ------------------------------------------- acceptance 1: same proposals
@pytest.mark.parametrize(
    ("label", "first", "second", "changed", "provider", "identity", "audio"),
    [
        (
            "hardcover ebook",
            lambda: _Hardcover([_hc_book()]).binding(),
            lambda: _Hardcover([], [_hc_book()]).binding(),
            lambda: _Hardcover([], [_hc_book(CHANGED)]).binding(),
            "hardcover",
            HARDCOVER,
            False,
        ),
        (
            "inventaire ebook",
            lambda: _Inventaire(True).binding(),
            lambda: _Inventaire(False).binding(),
            lambda: _Inventaire(False, CHANGED).binding(),
            "inventaire",
            INVENTAIRE,
            False,
        ),
        (
            "open library ebook",
            lambda: _OpenLibrary(True).binding(),
            lambda: _OpenLibrary(False).binding(),
            lambda: _OpenLibrary(False, CHANGED).binding(),
            "open_library",
            OPEN_LIBRARY,
            False,
        ),
        (
            "open library ebook, the work's first edition another",
            lambda: _OpenLibrary(True).binding(),
            lambda: _OpenLibrary(False, first="OL8M").binding(),
            lambda: _OpenLibrary(False, CHANGED, first="OL8M").binding(),
            "open_library",
            OPEN_LIBRARY,
            False,
        ),
        (
            "hardcover audiobook",
            lambda: _Hardcover([_hc_book()]).binding(),
            lambda: _Hardcover([], [_hc_book()]).binding(),
            lambda: _Hardcover([], [_hc_book(CHANGED)]).binding(),
            "hardcover",
            HARDCOVER,
            True,
        ),
    ],
)
def test_a_record_kept_through_its_lookup_proposes_what_the_search_did(
    tmp_path: Path,
    label: str,
    first: Callable[[], ProviderBinding],
    second: Callable[[], ProviderBinding],
    changed: Callable[[], ProviderBinding],
    provider: str,
    identity: str,
    audio: bool,
) -> None:
    path, prior, kept = _searched_then_dropped(tmp_path, first(), second(), audio=audio)
    assert admitted_source_records(prior) == (
        CarriedRecord(provider, provider, identity),
    ), label
    assert kept.carried_records == (CarriedRecord(provider, provider, identity),)
    lane = _record_lane(kept, provider)
    assert lane is not None and lane.status is ProviderStatus.CANDIDATES
    assert [member.edition_identity for member in lane.candidates] == [identity]
    assert _same(path, prior, kept), label
    # Negative control: the record came back under another title.
    other = _prepare(path, changed(), research=True, audio=audio)
    lane = _record_lane(other, provider)
    assert lane is not None and lane.status is ProviderStatus.NO_MATCH
    assert not _same(path, prior, other), label


def test_every_source_that_matched_carries_its_own_record(tmp_path: Path) -> None:
    prior = _prepare(
        _store(tmp_path),
        _Hardcover([_hc_book()]).binding(),
        also=(_OpenLibrary(True).binding(),),
    )
    assert admitted_source_records(prior) == (
        CarriedRecord("hardcover", "hardcover", HARDCOVER),
        CarriedRecord("open_library", "open_library", OPEN_LIBRARY),
    )


# ------------------------------------------ acceptance 3: carried or not
def _link(path: Path) -> None:
    """The owner links the item to the same Hardcover book (#1477)."""
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        record_owner_link(
            connection,
            item=OwnerLinkItem(CONNECTION, "ebooks", ITEM),
            action=OwnerLinkAction.LINK,
            expected_current=None,
            target=OwnerLinkTarget(
                OwnerLinkScope.WORK, "hardcover", "4321", TITLE, (AUTHOR,)
            ),
            source="search",
            medium="ebook",
            actor="owner",
            occurred_at=1_700_000_000,
            request_id="request-0000000001",
            request_sha256="a" * 64,
            import_id=None,
        )
        connection.execute("COMMIT")
    finally:
        connection.close()


def test_a_changed_file_carries_nothing(tmp_path: Path) -> None:
    path = _store(tmp_path)
    _prepare(path, _Hardcover([_hc_book()]).binding())
    endpoint = _Hardcover([], [_hc_book()])
    changed = _prepare(path, endpoint.binding(), research=True, file_identity="b" * 64)
    assert changed.carried_records == ()
    assert _record_lane(changed, "hardcover") is None
    assert endpoint.lookups == 0


def test_the_owner_link_standing_supersedes_the_carry(tmp_path: Path) -> None:
    path = _store(tmp_path)
    prior = _prepare(path, _Hardcover([_hc_book()]).binding())
    assert admitted_source_records(prior)
    _link(path)
    endpoint = _Hardcover([], [_hc_book()])
    linked = _prepare(path, endpoint.binding(), research=True)
    assert linked.carried_records == ()
    assert linked.owner_link is not None
    assert _record_lane(linked, "hardcover") is None
    # The link's own lane reads the book once; no record lane asks again.
    assert endpoint.lookups == 1


def test_an_ambiguous_match_carries_nothing(tmp_path: Path) -> None:
    path = _store(tmp_path)
    prior = _prepare(path, _Hardcover([_hc_book(), _hc_book(book=4322)]).binding())
    # Two books with the target's exact title and author: the search admits
    # neither, so no single record is the source's match to carry.
    assert [
        candidate for provider in prior.providers for candidate in provider.candidates
    ] == []
    assert sorted(
        member.identity
        for provider in prior.providers
        for lane in provider.lanes
        for member in lane.candidates
    ) in ([], [HARDCOVER, "hardcover-work-0000004322"])
    assert admitted_source_records(prior) == ()
    endpoint = _Hardcover([], [_hc_book()])
    again = _prepare(path, endpoint.binding(), research=True)
    assert again.carried_records == ()
    assert endpoint.lookups == 0


def test_a_hardcover_edition_stands_for_its_book(tmp_path: Path) -> None:
    """The ISBN lane lists an edition, the search the book: one record, the
    book, is carried; a later search that lists only the edition still lists
    the book, so nothing is looked up and the carry goes on (ADR-0111)."""
    path = _store(tmp_path)
    edition = {"id": 77, "book_id": 4321, "isbn_13": "9780306406157"}
    claims = (isbn_claim(),)
    prior = _prepare(
        path, _Hardcover([_hc_book()], editions=[edition]).binding(), claims=claims
    )
    carry = (CarriedRecord("hardcover", "hardcover", HARDCOVER),)
    # The ISBN lane's edition is the source's one candidate here, under the book.
    assert [
        (candidate.identity, candidate.work_identity)
        for provider in prior.providers
        for candidate in provider.candidates
    ] == [("hardcover-edition-0000000077", HARDCOVER)]
    assert admitted_source_records(prior) == carry
    endpoint = _Hardcover([], [_hc_book()], editions=[edition])
    again = _prepare(path, endpoint.binding(), research=True, claims=claims)
    assert endpoint.lookups == 0
    assert _record_lane(again, "hardcover") is None
    assert again.carried_records == carry
    assert admitted_source_records(again) == carry


def test_a_listed_edition_of_the_carried_book_asks_nothing_more(
    tmp_path: Path,
) -> None:
    """The book was carried from the search; a later search lists only an
    edition of it through the ISBN lane, which still lists the book."""
    path = _store(tmp_path)
    prior = _prepare(path, _Hardcover([_hc_book()]).binding())
    carry = (CarriedRecord("hardcover", "hardcover", HARDCOVER),)
    assert admitted_source_records(prior) == carry
    edition = {"id": 77, "book_id": 4321, "isbn_13": "9780306406157"}
    endpoint = _Hardcover([], [_hc_book()], editions=[edition])
    again = _prepare(path, endpoint.binding(), research=True, claims=(isbn_claim(),))
    assert endpoint.lookups == 0
    assert _record_lane(again, "hardcover") is None
    assert admitted_source_records(again) == carry


def test_an_unadmitted_edition_of_the_carried_book_still_asks(
    tmp_path: Path,
) -> None:
    """An ISBN edition under the carried book whose title the variant veto
    refuses does not list the book: the lookup runs and the carry goes on."""
    path = _store(tmp_path)
    prior = _prepare(path, _Hardcover([_hc_book()]).binding())
    assert admitted_source_records(prior) == (
        CarriedRecord("hardcover", "hardcover", HARDCOVER),
    )
    carry = (CarriedRecord("hardcover", "hardcover", HARDCOVER),)
    edition = {
        "id": 77,
        "book_id": 4321,
        "isbn_13": "9780306406157",
        "title": f"{TITLE} (Abridged)",
    }
    endpoint = _Hardcover([], [_hc_book()], editions=[edition])
    again = _prepare(path, endpoint.binding(), research=True, claims=(isbn_claim(),))
    assert endpoint.lookups == 1
    lane = _record_lane(again, "hardcover")
    assert lane is not None and lane.status is ProviderStatus.CANDIDATES
    assert admitted_source_records(again) == carry


def test_a_vetoed_sibling_edition_of_the_carried_book_still_asks(
    tmp_path: Path,
) -> None:
    """One ISBN answer lists an admitted edition and a sibling the variant
    veto refuses: the report admits neither, so the lookup runs."""
    path = _store(tmp_path)
    _prepare(path, _Hardcover([_hc_book()]).binding())
    carry = (CarriedRecord("hardcover", "hardcover", HARDCOVER),)
    editions = [
        {"id": 77, "book_id": 4321, "isbn_13": "9780306406157"},
        {
            "id": 78,
            "book_id": 4321,
            "isbn_13": "9780306406157",
            "title": f"{TITLE} (Abridged)",
        },
    ]
    endpoint = _Hardcover([], [_hc_book()], editions=editions)
    again = _prepare(path, endpoint.binding(), research=True, claims=(isbn_claim(),))
    assert endpoint.lookups == 1
    lane = _record_lane(again, "hardcover")
    assert lane is not None and lane.status is ProviderStatus.CANDIDATES
    assert admitted_source_records(again) == carry


def test_a_carried_book_no_longer_admitted_beside_a_repeated_outage_keeps_the_case(
    tmp_path: Path,
) -> None:
    """The second ISBN lane is down at both searches. The first lists edition
    77 of the carried book, then 77 beside a sibling the variant veto refuses,
    so the report no longer admits the book. The failed lane stops the lookup
    that would have checked it, so the search fails anew and keeps the case,
    though 77 is still listed (ADR-0102 decision 5, #2357)."""

    class _SecondIsbnDown(_Hardcover):
        def handle(self, request: httpx.Request) -> httpx.Response:
            if SECOND_ISBN in json.dumps(json.loads(request.content)["variables"]):
                return _json({}, 503)
            return super().handle(request)

    path = _store(tmp_path)
    claims = (isbn_claim(), _second_isbn_claim())
    edition = {"id": 77, "book_id": 4321, "isbn_13": "9780306406157"}
    sibling = {**edition, "id": 78, "title": f"{TITLE} (Abridged)"}
    prior = _prepare(
        path, _SecondIsbnDown([], editions=[edition]).binding(), claims=claims
    )
    carry = (CarriedRecord("hardcover", "hardcover", HARDCOVER),)
    assert admitted_source_records(prior) == carry
    endpoint = _SecondIsbnDown([], [_hc_book()], editions=[edition, sibling])
    again = _prepare(path, endpoint.binding(), research=True, claims=claims)
    assert endpoint.lookups == 0 and _record_lane(again, "hardcover") is None
    assert again.carried_records == carry
    assert admitted_source_records(again) == ()
    # The failing lane failed at both searches, and edition 77 is listed both
    # times; only the record comparison sees the book go unchecked.
    lanes = [
        [lane.status for lane in provider.lanes if lane.kind is ProviderQueryKind.ISBN]
        for report in (prior, again)
        for provider in report.providers
    ]
    assert lanes == [[ProviderStatus.CANDIDATES, ProviderStatus.UNAVAILABLE]] * 2
    assert _newly_failed(again, prior)
    assert not _same(path, prior, again)


def test_a_carried_book_beside_an_unreadable_search_keeps_the_case(
    tmp_path: Path,
) -> None:
    """Hardcover's title search answers with a maintenance page (status 200,
    text/html). The unreadable lane stops the lookup that would have checked
    the carried book, and an unreadable answer is no evidence the book is
    gone, so the search fails anew and keeps the case (ADR-0102 decision 5,
    #2357)."""

    class _Maintenance(_Hardcover):
        def handle(self, request: httpx.Request) -> httpx.Response:
            if json.loads(request.content)["operationName"] == "BooksByTitleAuthor":
                return httpx.Response(
                    200,
                    content=b"<html>maintenance</html>",
                    headers={"content-type": "text/html"},
                )
            return super().handle(request)

    path = _store(tmp_path)
    prior = _prepare(path, _Hardcover([_hc_book()]).binding())
    assert admitted_source_records(prior)
    endpoint = _Maintenance([], [_hc_book()])
    again = _prepare(path, endpoint.binding(), research=True)
    hardcover = next(p for p in again.providers if p.provider == "hardcover")
    assert hardcover.status is ProviderStatus.MALFORMED
    assert endpoint.lookups == 0 and _record_lane(again, "hardcover") is None
    assert admitted_source_records(again) == ()
    assert _newly_failed(again, prior)
    assert not _same(path, prior, again)


def test_a_carried_edition_beside_a_sibling_is_carried_again(tmp_path: Path) -> None:
    """The search lists another edition of the work and the lookup keeps the
    carried one: the record this report carried is carried again."""
    path = _store(tmp_path)
    prior = _prepare(path, _OpenLibrary(True).binding())
    carry = (CarriedRecord("open_library", "open_library", OPEN_LIBRARY),)
    assert admitted_source_records(prior) == carry
    again = _prepare(path, _OpenLibrary(True, edition="OL8M").binding(), research=True)
    assert again.carried_records == carry
    lane = _record_lane(again, "open_library")
    assert lane is not None and lane.status is ProviderStatus.CANDIDATES
    assert {
        candidate.identity
        for provider in again.providers
        for candidate in provider.candidates
    } >= {OPEN_LIBRARY, "open-library-edition-OL8M"}
    assert admitted_source_records(again) == carry


def test_no_match_carries_nothing(tmp_path: Path) -> None:
    path = _store(tmp_path)
    prior = _prepare(path, _Hardcover([]).binding())
    assert admitted_source_records(prior) == ()
    endpoint = _Hardcover([], [_hc_book()])
    again = _prepare(path, endpoint.binding(), research=True)
    assert again.carried_records == ()
    assert endpoint.lookups == 0


# ---------------------------------------------- acceptance 4: when it asks
def test_an_ordinary_preparation_never_looks_a_record_up(tmp_path: Path) -> None:
    path = _store(tmp_path)
    _prepare(path, _Hardcover([_hc_book()]).binding())
    endpoint = _Hardcover([], [_hc_book()])
    again = _prepare(path, endpoint.binding(), research=False)
    assert again.carried_records == ()
    assert endpoint.lookups == 0


def test_work_the_owner_started_afresh_carries_nothing(tmp_path: Path) -> None:
    """A scheduled search claimed after a verified write or an owner-link
    change asks live but looks nothing up (ADR-0111 decision 1)."""
    path = _store(tmp_path)
    prior = _prepare(path, _Hardcover([_hc_book()]).binding())
    assert admitted_source_records(prior)
    endpoint = _Hardcover([], [_hc_book()])
    again = _prepare(path, endpoint.binding(), research=True, refreshed=True)
    assert again.carried_records == ()
    assert _record_lane(again, "hardcover") is None
    assert endpoint.lookups == 0


def test_the_weekly_unmatched_audiobook_search_carries_nothing(
    tmp_path: Path,
) -> None:
    """ADR-0089's weekly search of a recording no catalogue identified is not
    the finished book's scheduled search, so it looks nothing up."""
    path = _store(tmp_path)
    prior = _prepare(path, _Hardcover([_hc_book()]).binding(), audio=True)
    assert admitted_source_records(prior)
    endpoint = _Hardcover([], [_hc_book()])
    weekly = _prepare(
        path, endpoint.binding(), research=True, research_slot=False, audio=True
    )
    assert weekly.carried_records == ()
    assert endpoint.lookups == 0


def test_a_search_that_still_lists_the_record_asks_nothing_more(
    tmp_path: Path,
) -> None:
    path = _store(tmp_path)
    prior = _prepare(path, _Hardcover([_hc_book()]).binding())
    endpoint = _Hardcover([_hc_book()], [_hc_book()])
    again = _prepare(path, endpoint.binding(), research=True)
    assert again.carried_records == admitted_source_records(prior)
    lane = _record_lane(again, "hardcover")
    assert lane is None
    assert endpoint.lookups == 0
    assert _same(path, prior, again)


def test_a_failed_search_asks_nothing_more(tmp_path: Path) -> None:
    path = _store(tmp_path)
    prior = _prepare(path, _Hardcover([_hc_book()]).binding())

    class _Failing(_Hardcover):
        def handle(self, request: httpx.Request) -> httpx.Response:
            if json.loads(request.content)["operationName"] == "BooksByTitleAuthor":
                return _json({}, 503)
            return super().handle(request)

    endpoint = _Failing([], [_hc_book()])
    again = _prepare(path, endpoint.binding(), research=True)
    assert endpoint.lookups == 0
    lane = _record_lane(again, "hardcover")
    assert lane is None
    assert _newly_failed(again, prior)


def test_a_disabled_source_asks_nothing(tmp_path: Path) -> None:
    path = _store(tmp_path)
    _prepare(path, _Hardcover([_hc_book()]).binding())
    endpoint = _Hardcover([], [_hc_book()], enabled=False)
    again = _prepare(path, endpoint.binding(), research=True)
    assert endpoint.lookups == 0
    assert _record_lane(again, "hardcover") is None
    assert {provider.status for provider in again.providers} == {
        ProviderStatus.DISABLED
    }


def _isbn(stem: str) -> LocalClaim:
    digits = [int(value) for value in stem]
    check = (10 - sum(d * (3 if i % 2 else 1) for i, d in enumerate(digits)) % 10) % 10
    value = f"{stem}{check}"
    return LocalClaim.create(
        kind=ClaimKind.ISBN,
        observed=value,
        canonical=value,
        excerpt=value,
        applicability="ebook",
        checksum="valid_isbn_13",
        applicability_basis="ebook",
    )


def _plan(work_title: str) -> MetadataDiscoveryPlan:
    """Seven ISBN lanes and one work lane whose ladder is `work_title`'s."""
    claims = tuple(_isbn(f"97803064061{index}") for index in range(7))
    snapshot = TargetSnapshot(
        "ebook", TITLE, (TargetFile("b" * 64, "book.epub", "epub"),), fields=_fields()
    )
    plan = metadata_discovery_plan(snapshot, claims)
    work = MetadataDiscoveryLane(
        discovery_lane_identity(
            {"kind": "work", "title": work_title, "authors": [AUTHOR]}
        ),
        ProviderQueryKind.WORK,
        (),
        title=work_title,
        authors=(AUTHOR,),
    )
    return replace(
        plan,
        lanes=tuple(sorted((*plan.lanes, work), key=lambda lane: lane.identity)),
    )


def test_a_plan_with_no_room_left_carries_no_lookup() -> None:
    """The lookup is one request toward MAX_PROVIDER_DISCOVERY_QUERIES; a
    source whose search already spent the budget is not asked."""
    assert MAX_PROVIDER_DISCOVERY_QUERIES == 9
    record = CarriedRecord("hardcover", "hardcover", HARDCOVER)
    context = (TITLE, (AUTHOR,))
    room = _plan(TITLE)  # 7 + 1 requests
    planned = record_lookup_plan(room, record, context)
    assert planned.carried_record == record
    assert [lane.kind for lane in planned.lanes].count(ProviderQueryKind.RECORD) == 1
    full = _plan(f"{TITLE}: A Novel")  # 7 + 2 requests, the whole budget
    assert record_lookup_plan(full, record, context) == full
    assert record_lookup_plan(room, None, context) == room
    assert record_lookup_plan(room, record, None) == room


# ------------------------------------------------ acceptance 5: outcomes
def _searched_then(
    tmp_path: Path, endpoint: _Hardcover
) -> tuple[Path, MetadataReport, MetadataReport]:
    path = _store(tmp_path)
    prior = _prepare(path, _Hardcover([_hc_book()]).binding())
    return path, prior, _prepare(path, endpoint.binding(), research=True)


def test_a_record_merged_into_another_is_changed_and_leaves_the_search_answer(
    tmp_path: Path,
) -> None:
    """The record now points at another book: the pointer is not followed."""
    endpoint = _Hardcover([], [_hc_book(canonical_id=9999)])
    path, prior, merged = _searched_then(tmp_path, endpoint)
    assert endpoint.lookups == 1
    lane = _record_lane(merged, "hardcover")
    assert lane is not None and lane.status is ProviderStatus.NO_MATCH
    assert lane.candidates == ()
    assert OWNER_LINK_MERGED_DIAGNOSTIC in lane.diagnostics
    assert not _newly_failed(merged, prior)
    assert not _same(path, prior, merged)


def test_a_record_whose_admission_is_refused_is_changed(tmp_path: Path) -> None:
    endpoint = _Hardcover([], [_hc_book(CHANGED)])
    path, prior, changed = _searched_then(tmp_path, endpoint)
    lane = _record_lane(changed, "hardcover")
    assert lane is not None and lane.status is ProviderStatus.NO_MATCH
    assert lane.candidates == ()
    assert OWNER_LINK_MERGED_DIAGNOSTIC in lane.diagnostics
    assert OWNER_LINK_MERGED_DIAGNOSTIC.category is FailureCategory.IDENTITY
    assert not _newly_failed(changed, prior)
    assert not _same(path, prior, changed)


def test_a_record_that_is_gone_leaves_the_search_answer(tmp_path: Path) -> None:
    endpoint = _Hardcover([], [])
    path, prior, gone = _searched_then(tmp_path, endpoint)
    assert endpoint.lookups == 1
    lane = _record_lane(gone, "hardcover")
    assert lane is not None and lane.status is ProviderStatus.NO_MATCH
    assert lane.candidates == ()
    assert all(
        value.category is not FailureCategory.IDENTITY for value in lane.diagnostics
    )
    assert not _newly_failed(gone, prior)
    assert not _same(path, prior, gone)


def test_a_failed_lookup_enrols_in_provider_recovery(tmp_path: Path) -> None:
    """A lookup that could not answer is retried by provider recovery, and
    ADR-0102's failed-search rule keeps the case meanwhile."""
    endpoint = _Hardcover([], [_hc_book()], book_status=503)
    _, prior, failed = _searched_then(tmp_path, endpoint)
    lane = _record_lane(failed, "hardcover")
    assert lane is not None
    assert lane.status in PROVIDER_RECOVERY_ELIGIBLE_STATUSES
    assert not adapter_faulted(lane)
    assert _newly_failed(failed, prior)


# ------------------------------- acceptance 6: replay, refusal, successor
def test_a_record_whose_author_could_not_be_read_failed_rather_than_changed(
    tmp_path: Path,
) -> None:
    # Only the name failed, so the record may be the same one still (#2585).
    for name in ("same", "changed"):
        (tmp_path / name).mkdir(mode=0o700)
    unread = _Inventaire(False, names=503)
    _, prior, failed = _searched_then_dropped(
        tmp_path / "same", _Inventaire(True).binding(), unread.binding()
    )
    lane = _record_lane(failed, "inventaire")
    assert lane is not None and lane.status is ProviderStatus.UNAVAILABLE
    assert _newly_failed(failed, prior)
    # Under another title it is changed, whoever wrote it.
    retitled = _Inventaire(False, CHANGED, names=503)
    _, _, other = _searched_then_dropped(
        tmp_path / "changed", _Inventaire(True).binding(), retitled.binding()
    )
    lane = _record_lane(other, "inventaire")
    assert lane is not None and lane.status is ProviderStatus.NO_MATCH


def test_a_report_with_a_record_lane_replays_exactly(tmp_path: Path) -> None:
    _, _, kept = _searched_then_dropped(
        tmp_path,
        _Hardcover([_hc_book()]).binding(),
        _Hardcover([], [_hc_book()]).binding(),
    )
    replayed = MetadataReport.from_json(kept.to_json())
    assert replayed == kept
    assert replayed.to_json() == kept.to_json()
    assert json.loads(kept.to_json())["carried_records"] == [
        {"authority": "hardcover", "identity": HARDCOVER, "provider": "hardcover"}
    ]


def _readdressed(data: dict) -> str:
    data.pop("report_id")
    data["report_id"] = report_content_address(data)
    return canonical_json(data)


@pytest.mark.parametrize(
    ("label", "tamper"),
    [
        ("carry without its fact", lambda data: data.update(carried_records=[])),
        ("carry field missing", lambda data: data.pop("carried_records")),
        (
            "malformed identity",
            lambda data: data["carried_records"][0].update(
                identity="hardcover-work-4321"
            ),
        ),
        (
            "unknown field",
            lambda data: data["carried_records"][0].update(extra=True),
        ),
        (
            "non-lookup source",
            lambda data: data["carried_records"][0].update(
                provider="google_books", authority="google_books"
            ),
        ),
        (
            "duplicate carry",
            lambda data: data.update(carried_records=data["carried_records"] * 2),
        ),
        (
            "another record's identity",
            lambda data: data["carried_records"][0].update(
                identity="hardcover-work-0000004322"
            ),
        ),
    ],
)
def test_a_malformed_or_partial_carry_is_refused(
    tmp_path: Path, label: str, tamper: Callable[[dict], object]
) -> None:
    _, _, kept = _searched_then_dropped(
        tmp_path,
        _Hardcover([_hc_book()]).binding(),
        _Hardcover([], [_hc_book()]).binding(),
    )
    data = json.loads(kept.to_json())
    tamper(data)
    with pytest.raises(ReportValueError):
        MetadataReport.from_json(_readdressed(data))


class _Target:
    def __init__(self, snapshot: TargetSnapshot) -> None:
        self.snapshot = snapshot

    def read(self, _item: str) -> TargetSnapshot:
        return self.snapshot


def test_provider_recovery_rebuilds_a_failed_lookup(tmp_path: Path) -> None:
    """The successor re-asks only the record lane, keeps the carry, and the
    rebuilt report proposes what the earlier search did."""
    endpoint = _Hardcover([], [_hc_book()], book_status=503)
    path, prior, failed = _searched_then(tmp_path, endpoint)
    lane = _record_lane(failed, "hardcover")
    assert lane is not None and lane.status in PROVIDER_RECOVERY_ELIGIBLE_STATUSES
    retried = _Hardcover([], [_hc_book()])
    snapshot = TargetSnapshot(
        "ebook", TITLE, (TargetFile("a" * 64, "book.epub", "epub"),), fields=_fields()
    )
    service = GenerateProviderRetrySuccessor(
        target=_Target(snapshot),
        inspector=FakeInspector(InspectionResult("c" * 64, ())),
        repository_factory=lambda: open_repository(path),
        provider_resolver=lambda *_args: ConfiguredProviderRetry(
            retried.binding(), "hardcover", 1
        ),
        mount=MediaMountConfiguration("books", "/media", "/library", True),
        limits=ReportLimits(),
        after_publication=lambda *_args: None,
    )
    successor = MetadataReport.from_json(
        service.run(
            failed.report_id,
            (lane.identity,),
            provider_name="hardcover",
            adapter="hardcover",
            generation=1,
        )
    )
    assert retried.lookups == 1
    assert successor.carried_records == failed.carried_records
    rebuilt = _record_lane(successor, "hardcover")
    assert rebuilt is not None and rebuilt.status is ProviderStatus.CANDIDATES
    assert [member.edition_identity for member in rebuilt.candidates] == [HARDCOVER]
    assert not _newly_failed(successor, prior)
    assert _same(path, prior, successor)
