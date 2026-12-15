"""What the confirmation says each link scope uses is what preparation offers.

`owner_link_fields` in the shared settings vocabulary is the confirmation's
copy. Each entry is derived here from real reports (#2220): one source's
record, stating every field the source can state and a cover, is linked at each
scope, and the destinations offering one of its claims or covers are read back.
The book is prepared with its other fields empty and with other values in them,
always over a full-size current cover; an audiobook also with its recording
matched and unmatched. Only what every case offers is promised.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from unittest import mock

import httpx
import pytest

import mechanical_librarian.interfaces.web
from mechanical_librarian.adapters.cover_evidence_observer import (
    CoverEvidenceObserver,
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
from mechanical_librarian.adapters.providers.remote_cover import (
    CoverDeadline,
    final_host,
)
from mechanical_librarian.application.configuration import (
    ProviderConnectionConfiguration,
)
from mechanical_librarian.application.metadata_report import (
    ProviderBinding,
    ProviderCoverDescriptor,
)
from mechanical_librarian.domain.audiobook_corroboration import (
    admitted_audiobook_identity,
)
from mechanical_librarian.domain.cover_evidence import (
    CoverArtifact,
    CoverSource,
    CoverSourceKind,
    CoverSourceState,
    cover_source_id,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    LocalClaim,
    MetadataReport,
    TargetDestination,
    TargetField,
    TargetFieldState,
    TargetSeries,
    owner_link_lanes,
)
from mechanical_librarian.domain.owner_link import (
    LINK_SOURCES_BY_MEDIUM,
    OwnerLinkScope,
    OwnerLinkTarget,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.infrastructure.security.credentials import inventaire_client
from tests.integration import test_owner_link_preparation as prep
from tests.integration import test_owner_link_shadow_first as shadow
from tests.support.audiobook_providers import payload
from tests.support.hardcover_evidence import (
    books_envelope,
    hardcover_answer,
    isbn_claim,
)
from tests.support.metadata_report_doubles import FakeTarget, audio_result

ASIN = payload("audible_search")["products"][0]["asin"]
DESCRIPTION = "A keeper mends the harbour lamp before the long night arrives."
SUBTITLE = "A Harbour Tale"
PUBLISHER = "Quillfeather Press"
SERIES = "Harbour Lamps"
MATCHED, CLOSE, UNMATCHED = "58200.000", "57970.000", "40000.000"
# The values the book holds beside a title and authors, and beside a cover
# large enough that an unmatched audiobook keeps it.
_HELD: dict[TargetDestination, object] = {
    TargetDestination.SUBTITLE: "Another Line",
    TargetDestination.NARRATORS: ("Someone Else",),
    TargetDestination.SERIES: (TargetSeries("Other Run", "7"),),
    TargetDestination.GENRES: ("Cooking",),
    TargetDestination.PUBLISHED_YEAR: "2001",
    TargetDestination.PUBLISHED_DATE: "2001-01-01",
    TargetDestination.PUBLISHER: "Other House",
    TargetDestination.DESCRIPTION: "Something else entirely about boats at sea.",
    TargetDestination.LANGUAGE: "English",
    TargetDestination.TAGS: ("old",),
    TargetDestination.COVER: "cover",
}
_CLEARED: dict[TargetDestination, object] = dict.fromkeys(
    set(TargetDestination) - {TargetDestination.TITLE, TargetDestination.AUTHORS}
) | {TargetDestination.COVER: "cover"}
_STATES = (_CLEARED, _HELD)
# Everything but the fields an identifier or an adult-content flag fills: no
# link proposes an identifier, and the flag is stated by few records.
_UNPROMISED = {
    TargetDestination.ISBN,
    TargetDestination.ASIN,
    TargetDestination.EXPLICIT,
}


class _Covers(CoverEvidenceObserver):
    """The real cover admission, with only the pictures synthetic."""

    def __init__(self) -> None:
        super().__init__(
            mock.Mock(),
            mock.Mock(),
            (
                ProviderConnectionConfiguration("hardcover", True, True, "/secret"),
                ProviderConnectionConfiguration(
                    "open_library", True, True, None, "open_library", "a@example.test"
                ),
                ProviderConnectionConfiguration(
                    "inventaire", True, True, None, "inventaire"
                ),
                ProviderConnectionConfiguration(
                    "audible_catalog",
                    True,
                    True,
                    None,
                    "audible_catalog",
                    marketplaces=("us",),
                ),
            ),
        )

    @staticmethod
    def _picture(content: str) -> CoverArtifact:
        return CoverArtifact.create(
            content.encode(), content.encode(), "image/png", 640, 640
        )

    def observe_current(self, *_: object, **__: object) -> tuple[CoverSource, ...]:
        return (
            CoverSource(
                cover_source_id(CoverSourceKind.ABS, "current"),
                CoverSourceKind.ABS,
                CoverSourceState.RETRIEVED,
                self._picture("current"),
            ),
        )

    def _remote(
        self, descriptor: ProviderCoverDescriptor, deadline: CoverDeadline
    ) -> CoverSource:
        assert descriptor.url is not None and descriptor.terminal_state is None
        return CoverSource(
            descriptor.source_id,
            descriptor.kind,
            CoverSourceState.RETRIEVED,
            self._picture(descriptor.url),
            provenance=descriptor.provenance,
            final_host=final_host(descriptor.redirects, descriptor.url),
        )


@pytest.fixture(autouse=True)
def _current_cover(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        FakeTarget, "read_cover", lambda *_, **__: b"current", raising=False
    )


def _copy() -> dict[str, dict[str, dict[str, list[str]]]]:
    return json.loads(
        (
            Path(mechanical_librarian.interfaces.web.__file__).parent
            / "settings_vocabulary.json"
        ).read_text(encoding="utf-8")
    )["owner_link_fields"]


def _offered(report: MetadataReport, source: str) -> set[TargetDestination]:
    """The destinations offering a claim or cover of the source's own record."""
    assert report.owner_link is not None
    assert report.owner_link.outcome == "admitted"
    linked = {
        (provider.provider, member.edition_identity)
        for provider, lane in owner_link_lanes(report)
        if provider.provider == source
        for member in lane.candidates
    }
    references = {
        claim.reference
        for provider in report.providers
        for candidate in provider.candidates
        if (provider.provider, candidate.identity) in linked
        for claim in candidate.claims
    }
    assert references
    covers = {
        cover.source_id
        for cover in report.cover_sources
        if cover.provenance is not None and cover.provenance.provider == source
    }
    # Google Books states no cover this build reads.
    assert bool(covers) is (source != "google_books")
    references |= covers
    return {
        result.destination
        for result in evaluate_report(report).results
        if any(
            references & set(value.evidence_references) for value in result.alternatives
        )
    } - _UNPROMISED


def _hardcover(title: str, author: str) -> HardcoverMetadataProvider:
    names: list[dict[str, object]] = [
        {"id": 1, "contribution": None, "author": {"id": 9, "name": author}}
    ]
    book: dict[str, object] = {
        "id": 4321,
        "title": title,
        "description": DESCRIPTION,
        "release_date": "2019-03-04",
        "image": {"url": "https://assets.hardcover.app/book.png"},
        "contributions": names,
        "book_series": [{"id": 5, "position": 2, "series": {"id": 6, "name": SERIES}}],
        "taggings": [
            {
                "id": key,
                "tag": {
                    "id": key,
                    "tag": name,
                    "tag_category": {"id": key, "category": category},
                },
            }
            for key, name, category in ((1, "Fantasy", "Genre"), (2, "Hopeful", "Mood"))
        ],
    }
    edition: dict[str, object] = {
        "id": 77,
        "book_id": 4321,
        "isbn_13": prep.ISBN,
        "title": title,
        "subtitle": SUBTITLE,
        "release_date": "2020-05-06",
        "image": {"url": "https://assets.hardcover.app/edition.png"},
        "publisher": {"id": 3, "name": PUBLISHER},
        "language": {"id": 1, "language": "English", "code2": "en", "code3": "eng"},
        "contributions": names,
    }

    def handle(request: httpx.Request) -> httpx.Response:
        operation = json.loads(request.content)["operationName"]
        if operation == "BookById":
            return prep._json(books_envelope([book]))
        if operation in {"AudioEditions", "EditionCovers"}:
            return prep._json({"data": {"editions": []}})
        return prep._json(hardcover_answer(request, [edition], [book]))

    return HardcoverMetadataProvider(
        "hardcover",
        httpx.Client(transport=httpx.MockTransport(handle)),
        65_536,
        sleep=lambda _: None,
        jitter=lambda: 0.0,
    )


def _open_library(title: str, author: str) -> OpenLibraryMetadataProvider:
    documents: dict[str, object] = {
        "/books/OL9M.json": {
            "key": "/books/OL9M",
            "works": [{"key": "/works/OL5W"}],
            "isbn_13": [prep.ISBN],
            "title": title,
            "subtitle": SUBTITLE,
            "physical_format": "eBook",
            "publishers": [PUBLISHER],
            "publish_date": "May 6, 2020",
            "covers": [101],
            "languages": [{"key": "/languages/eng"}],
        },
        "/works/OL5W.json": {
            "key": "/works/OL5W",
            "title": title,
            "subtitle": SUBTITLE,
            "description": DESCRIPTION,
            "subjects": ["Fantasy"],
            "first_publish_date": "2019",
            "covers": [102],
            "authors": [
                {
                    "author": {"key": "/authors/OL7A"},
                    "type": {"key": "/type/author_role"},
                }
            ],
        },
        "/works/OL5W/editions.json": {"entries": [{"key": "/books/OL9M"}]},
        "/authors/OL7A.json": {"key": "/authors/OL7A", "name": author},
    }

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/search.json":
            return prep._json(documents[request.url.path])
        edition = {"key": "/books/OL9M", "isbn": [prep.ISBN]}
        return prep._json(
            {
                "numFound": 1,
                "docs": [{"key": "/works/OL5W", "editions": {"docs": [edition]}}],
            }
        )

    return OpenLibraryMetadataProvider(
        "open_library",
        httpx.Client(transport=httpx.MockTransport(handle)),
        65_536,
        pacer=OpenLibraryPacer(sleep=lambda _: None),
    )


def _google_books(title: str, author: str) -> object:
    volume = {
        "title": title,
        "subtitle": SUBTITLE,
        "authors": [author],
        "publisher": PUBLISHER,
        "description": DESCRIPTION,
        "categories": ["Fantasy"],
        "publishedDate": "2020-05-06",
        "industryIdentifiers": [{"type": "ISBN_13", "identifier": prep.ISBN}],
        "printType": "BOOK",
        "language": "en",
    }
    return prep._google(
        [], lambda _: {"totalItems": 1, "items": [{"id": "v", "volumeInfo": volume}]}
    )


def _inventaire(title: str, author: str) -> InventaireMetadataProvider:
    edition = "inv:" + "e" * 32
    claims: dict[str, dict[str, list[str]]] = {
        "wd:Q100": {
            "wdt:P1476": [title],
            "wdt:P1680": [SUBTITLE],
            "wdt:P50": ["wd:Q42"],
            "wdt:P179": ["wd:Q50"],
            "wdt:P1545": ["2"],
            "wdt:P577": ["2019-03-04"],
            "wdt:P136": ["wd:Q60"],
        },
        edition: {
            "wdt:P212": [prep.ISBN],
            "wdt:P629": ["wd:Q100"],
            "wdt:P1476": [title],
            "wdt:P1680": [SUBTITLE],
            "wdt:P407": ["wd:Q1860"],
            "wdt:P123": ["wd:Q70"],
            "wdt:P577": ["2020-05-06"],
        },
    }
    images = {
        uri: {"url": "/img/entities/" + digit * 40}
        for uri, digit in (("wd:Q100", "a"), (edition, "b"))
    }
    labels = {
        "wd:Q100": title,
        edition: title,
        "wd:Q42": author,
        "wd:Q50": SERIES,
        "wd:Q60": "Fantasy",
        "wd:Q70": PUBLISHER,
        "wd:Q1860": "English",
    }

    def handle(request: httpx.Request) -> httpx.Response:
        asked = request.url.params.get_list("uris")
        redirects = {uri: edition for uri in asked if uri == f"isbn:{prep.ISBN}"}
        return prep._json(
            {
                "entities": {
                    uri: {
                        "uri": uri,
                        "labels": {"en": labels[uri]},
                        "claims": claims.get(uri, {}),
                        **({"image": images[uri]} if uri in images else {}),
                    }
                    for uri in (redirects.get(each, each) for each in asked)
                },
                "redirects": redirects,
            }
        )

    return InventaireMetadataProvider(
        "inventaire",
        inventaire_client(5, transport=httpx.MockTransport(handle)),
        65_536,
        pacer=InventairePacer(0.001, clock=lambda: 10.0, sleep=lambda _: None),
        clock=lambda: 10.0,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=lambda _: None,
        jitter=lambda: 0.5,
    )


_SOURCES: dict[str, tuple[str, Callable[[str, str], object]]] = {
    "hardcover": ("4321", _hardcover),
    "open_library": ("/works/OL5W", _open_library),
    "google_books": (prep.ISBN, _google_books),
    "inventaire": ("wd:Q100", _inventaire),
}


def _ebook(
    path: Path,
    provider: str,
    scope: OwnerLinkScope,
    current: dict[TargetDestination, object] = _CLEARED,
    claims: tuple[LocalClaim, ...] = (),
) -> MetadataReport:
    path.mkdir(mode=0o700)
    identity, source = _SOURCES[provider]
    store = prep._store(path)
    prep._link(
        store,
        "ebooks",
        "ebook",
        OwnerLinkTarget(
            scope,
            provider,
            identity if scope is OwnerLinkScope.WORK else prep.ISBN,
            prep.LINKED_TITLE,
        ),
    )
    return prep._prepare_ebook(
        store,
        (
            ProviderBinding(
                provider,
                True,
                lambda: source(prep.LINKED_TITLE, prep.LINKED_AUTHOR),  # type: ignore[arg-type,return-value]
                authority=provider,
            ),
        ),
        claims,
        fields=tuple(
            field
            if field.destination not in current
            else TargetField(field.destination, TargetFieldState.EMPTY, None)
            if current[field.destination] is None
            else TargetField(
                field.destination,
                TargetFieldState.VALUE,
                current[field.destination],  # type: ignore[arg-type]
            )
            for field in prep._fields()
        ),
        cover_observer=_Covers(),
    )


def _full_audible(request: httpx.Request) -> httpx.Response:
    body = payload("audible_search")
    product = body["products"][0]
    product["subtitle"] = SUBTITLE
    product["series"] = [
        {"asin": "B0SYNSER01", "title": SERIES, "sequence": "2", "url": "/x"}
    ]
    if request.url.path.endswith("/products"):
        return prep._json(body)
    return prep._json({"product": product})


def _audiobook(
    path: Path,
    provider: str,
    scope: OwnerLinkScope,
    duration: str,
    current: dict[TargetDestination, object] = _CLEARED,
) -> MetadataReport:
    path.mkdir(mode=0o700)
    identity = ASIN if provider == "audible_catalog" else _SOURCES[provider][0]
    binding = ProviderBinding

    def bound(
        name: str, enabled: bool, factory: Callable[[], object], *, authority: str
    ) -> ProviderBinding:
        if name == "hardcover" and provider in _SOURCES:
            return binding(
                provider,
                enabled,
                lambda: _SOURCES[provider][1](shadow.AUDIO_TITLE, shadow.AUDIO_AUTHOR),  # type: ignore[arg-type,return-value]
                authority=provider,
            )
        return binding(name, enabled, factory, authority=authority)  # type: ignore[arg-type]

    with mock.patch.object(shadow, "ProviderBinding", bound):
        report = shadow._audio_report(
            path,
            link=OwnerLinkTarget(scope, provider, identity, shadow.AUDIO_TITLE),
            audio=audio_result(
                (
                    (
                        ClaimKind.DURATION,
                        duration,
                        "embedded_tag",
                        None,
                    ),
                )
            ),
            current=current,
            audible=_full_audible,
            cover_observer=_Covers(),
        )
    assert admitted_audiobook_identity(report) is (
        duration == MATCHED or scope is OwnerLinkScope.RECORDING
    )
    return report


def _in_field_order(fields: set[TargetDestination]) -> list[str]:
    return [value.value for value in TargetDestination if value in fields]


@pytest.mark.parametrize("provider", sorted(LINK_SOURCES_BY_MEDIUM["ebook"]))
def test_an_ebook_scope_line_names_what_the_link_offers(
    tmp_path: Path, provider: str
) -> None:
    assert _copy()["ebook"][provider] == {
        scope.value: _in_field_order(
            set.intersection(
                *(
                    _offered(
                        _ebook(tmp_path / f"{scope}{index}", provider, scope, current),
                        provider,
                    )
                    for index, current in enumerate(_STATES)
                )
            )
        )
        for scope in (OwnerLinkScope.WORK, OwnerLinkScope.EDITION)
    }


@pytest.mark.parametrize("provider", sorted(LINK_SOURCES_BY_MEDIUM["ebook"]))
def test_an_editions_own_fields_need_the_files_own_isbn(
    tmp_path: Path, provider: str
) -> None:
    # Publisher and subtitle wait on the file stating the linked ISBN, and one
    # source's publication date is never offered, so no line promises them.
    beyond = _offered(
        _ebook(
            tmp_path / "stated",
            provider,
            OwnerLinkScope.EDITION,
            claims=(isbn_claim(),),
        ),
        provider,
    ) - _offered(
        _ebook(tmp_path / "unstated", provider, OwnerLinkScope.EDITION), provider
    )
    assert beyond == {
        TargetDestination.PUBLISHER,
        *(
            {TargetDestination.SUBTITLE}
            if provider in {"hardcover", "open_library"}
            else set()
        ),
    }


@pytest.mark.parametrize("provider", sorted(LINK_SOURCES_BY_MEDIUM["audiobook"]))
def test_an_audiobook_scope_line_names_what_the_link_offers(
    tmp_path: Path, provider: str
) -> None:
    durations = {OwnerLinkScope.WORK: (MATCHED, UNMATCHED)}
    if provider == "audible_catalog":
        durations[OwnerLinkScope.RECORDING] = (MATCHED, CLOSE)
    assert _copy()["audiobook"][provider] == {
        scope.value: _in_field_order(
            set.intersection(
                *(
                    _offered(
                        _audiobook(
                            tmp_path / f"{scope}{duration}{index}",
                            provider,
                            scope,
                            duration,
                            current,
                        ),
                        provider,
                    )
                    for duration in each
                    for index, current in enumerate(_STATES)
                )
            )
        )
        for scope, each in durations.items()
    }


def test_every_link_source_has_its_lines() -> None:
    assert {medium: set(lines) for medium, lines in _copy().items()} == {
        medium: set(sources) for medium, sources in LINK_SOURCES_BY_MEDIUM.items()
    }
