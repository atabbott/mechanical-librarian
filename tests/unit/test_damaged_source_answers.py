"""A short seeded campaign of damaged answers for every metadata source.

No answer may leave its adapter as an unexpected error, stop the book's report
or its proposals, or read as "no match" when the service failed. A failing case
is repeated from its id: the source, and the seed it names.

One known gap is left out until it is settled: the invisible characters of
#2581.
"""

from __future__ import annotations

import json
import random
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from typing import Any, cast

import httpx
import pytest

from mechanical_librarian.adapters.providers.audible_catalog_metadata import (
    AudibleCatalogMetadataProvider,
)
from mechanical_librarian.adapters.providers.audiosilo_metadata import (
    AudioSiloMetadataProvider,
)
from mechanical_librarian.adapters.providers.audnexus_metadata import (
    AudnexusMetadataProvider,
)
from mechanical_librarian.adapters.providers.google_books_metadata import (
    GoogleBooksMetadataProvider,
)
from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
)
from mechanical_librarian.adapters.providers.inventaire_metadata import (
    InventaireMetadataProvider,
    InventairePacer,
)
from mechanical_librarian.adapters.providers.itunes_search_metadata import (
    ITunesSearchMetadataProvider,
)
from mechanical_librarian.adapters.providers.open_library_metadata import (
    OpenLibraryMetadataProvider,
    OpenLibraryPacer,
)
from mechanical_librarian.application.configuration import (
    LibraryConfiguration,
    MediaMountConfiguration,
    TargetConnectionConfiguration,
)
from mechanical_librarian.application.metadata_report import (
    GenerateMetadataReport,
    InspectionResult,
    ProviderBinding,
    ReportLimits,
    ReportRepository,
    TargetFile,
    TargetSnapshot,
)
from mechanical_librarian.domain.metadata_policy import (
    DEFAULT_OPTIONS,
    OPTION_CATALOGUE,
    MetadataPolicyProfile,
    human_review_destinations,
    resolve_policy,
)
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    MetadataReport,
    ProviderStatus,
    TargetDestination,
    TargetFieldState,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from tests.support import audiobook_providers, google_books
from tests.support.damaged_answers import FAILED_ANSWERS, Handler, failing, mutating
from tests.support.hardcover_evidence import books_envelope, hardcover_answer
from tests.support.metadata_report_doubles import (
    FakeAudioInspector,
    FakeInspector,
    FakeReportRepository,
    FakeTarget,
    audio_result,
)
from tests.support.metadata_report_schemas import default_target_fields

_SEEDS = range(12)
_CASES_PER_SEED = 5

_CLOCKS: dict[str, Any] = {
    "clock": lambda: 0.0,
    "wall_clock": lambda: 1_700_000_000.0,
    "sleep": lambda _seconds: None,
    "jitter": lambda: 0.0,
}


def _audible(request: httpx.Request) -> object:
    asked = request.url.path.rsplit("/", 1)[1]
    return audiobook_providers.payload(
        "audible_lookup" if asked.startswith("B0") else "audible_search"
    )


def _audnexus(request: httpx.Request) -> object:
    chapters = request.url.path.endswith("/chapters")
    return audiobook_providers.payload(
        "audnexus_chapters" if chapters else "audnexus_book"
    )


def _audiosilo(request: httpx.Request) -> object:
    asked = request.url.path.rsplit("/", 1)[1]
    return audiobook_providers.payload(
        f"audiosilo_{asked if asked in {'lookup', 'chapters'} else 'work'}"
    )


def _itunes(_request: httpx.Request) -> object:
    return audiobook_providers.payload("itunes_search")


def _google(request: httpx.Request) -> object:
    volume = google_books.volume()
    if request.url.path.endswith("/volume_1"):
        return volume
    return {"totalItems": 1, "items": [volume]}


def _open_library(request: httpx.Request) -> object:
    path = request.url.path
    edition = {
        "key": "/books/OL1M",
        "works": [{"key": "/works/OL5W"}],
        "isbn_13": ["9780306406157"],
        "title": "Example Book",
        "publish_date": "2026-01-02",
        "publishers": ["Example Press"],
        "languages": [{"key": "/languages/eng"}],
        "authors": [{"key": "/authors/OL7A"}],
        "covers": [11],
    }
    if path == "/search.json":
        found = {"key": "/books/OL1M", "isbn": ["9780306406157"]}
        return {
            "numFound": 1,
            "docs": [
                {
                    "key": "/works/OL5W",
                    "title": "Example Book",
                    "author_name": ["Ada Example"],
                    "author_key": ["OL7A"],
                    "editions": {"docs": [found]},
                }
            ],
        }
    if path.endswith("/editions.json"):
        return {"entries": [edition]}
    if path.startswith("/books/"):
        return edition
    if path.startswith("/authors/"):
        return {"key": "/authors/OL7A", "name": "Ada Example"}
    return {
        "key": "/works/OL5W",
        "title": "Example Book",
        "description": {"type": "/type/text", "value": "Description"},
        "authors": [{"author": {"key": "/authors/OL7A"}}],
        "subjects": ["Speculative fiction"],
        "covers": [12],
    }


def _hardcover(request: httpx.Request) -> object:
    credited = [
        {"id": 100, "contribution": None, "author": {"id": 7, "name": "Ada Example"}}
    ]
    shared: dict[str, object] = {
        "title": "Example Book",
        "release_date": "2001-02-03",
        "image": {"url": "https://assets.hardcover.app/book.jpg"},
        "contributions": credited,
    }
    edition = shared | {
        "id": 1,
        "book_id": 10,
        "isbn_10": "0306406152",
        "isbn_13": "9780306406157",
        "asin": None,
        "subtitle": "A Test",
        "publisher": {"name": "Example Press"},
        "language": {"language": "English", "code2": "en", "code3": "eng"},
    }
    book = shared | {
        "id": 10,
        "description": "A tide that keeps its own time.",
        "book_series": [
            {"id": 5, "position": 2, "series": {"id": 6, "name": "Tide Saga"}}
        ],
        "taggings": [],
    }
    if json.loads(request.content)["operationName"] == "BookById":
        return books_envelope([book])
    return hardcover_answer(request, [edition], [book])


_INVENTAIRE: dict[str, dict[str, object]] = {
    "inv:edition": {
        "uri": "inv:edition",
        "labels": {"en": "Example Book"},
        "claims": {
            "wdt:P212": ["978-0-306-40615-7"],
            "wdt:P629": ["wd:Q100"],
            "wdt:P1476": ["Example Book"],
            "wdt:P407": ["wd:Q1860"],
            "wdt:P577": ["2026"],
        },
    },
    "wd:Q100": {
        "uri": "wd:Q100",
        "labels": {"en": "Example Book"},
        "claims": {
            "wdt:P1476": ["Example Book"],
            "wdt:P50": ["wd:Q42"],
            "wdt:P179": ["wd:Q300"],
            "wdt:P1545": ["2"],
        },
    },
    "wd:Q42": {"uri": "wd:Q42", "labels": {"en": "Ada Example"}},
    "wd:Q1860": {"uri": "wd:Q1860", "labels": {"en": "English"}},
    "wd:Q300": {"uri": "wd:Q300", "labels": {"en": "Tide Saga"}},
}


def _inventaire(request: httpx.Request) -> object:
    if request.url.path == "/api/search":
        return {"results": [{"id": "Q100", "type": "works", "uri": "wd:Q100"}]}
    asked = request.url.params.get_list("uris")
    if asked == ["isbn:9780306406157"]:
        return {
            "entities": {"inv:edition": _INVENTAIRE["inv:edition"]},
            "redirects": {asked[0]: "inv:edition"},
        }
    return {"entities": {uri: _INVENTAIRE[uri] for uri in asked}, "redirects": {}}


@dataclass(frozen=True)
class _Source:
    authority: str
    provider: Callable[..., Any]
    answer: Callable[[httpx.Request], object]
    # Local claims, or an audio inspection where the source is asked for one.
    local: Any
    audio: bool = False
    pacer: Callable[[], object] | None = None


_ASIN = audio_result(
    (
        (ClaimKind.ASIN, "B0SYNE7P1K", "embedded_tag", None),
        (ClaimKind.TITLE, "Ember Tide Protocol", "embedded_tag", None),
        (ClaimKind.DURATION, "58244.201", "embedded_tag", None),
    )
)
_LENGTH = audio_result(((ClaimKind.DURATION, "58244.201", "embedded_tag", None),))
_ISBN = (google_books.isbn(),)
_SOURCES = {
    "audible": _Source(
        "audible_catalog", AudibleCatalogMetadataProvider, _audible, _ASIN, True
    ),
    "audnexus": _Source("audnexus", AudnexusMetadataProvider, _audnexus, _ASIN, True),
    "audiosilo": _Source(
        "audiosilo", AudioSiloMetadataProvider, _audiosilo, _ASIN, True
    ),
    "itunes": _Source(
        "itunes_search", ITunesSearchMetadataProvider, _itunes, _LENGTH, True
    ),
    "google_books": _Source(
        "google_books", GoogleBooksMetadataProvider, _google, _ISBN
    ),
    "open_library": _Source(
        "open_library",
        OpenLibraryMetadataProvider,
        _open_library,
        _ISBN,
        pacer=lambda: OpenLibraryPacer(sleep=lambda _seconds: None),
    ),
    "hardcover": _Source("hardcover", HardcoverMetadataProvider, _hardcover, _ISBN),
    "inventaire": _Source(
        "inventaire",
        InventaireMetadataProvider,
        _inventaire,
        _ISBN,
        pacer=lambda: InventairePacer(
            0.001, clock=lambda: 0.0, sleep=lambda _seconds: None
        ),
    ),
}
_POLICY = resolve_policy(
    MetadataPolicyProfile.create(
        "All automatic",
        dict(DEFAULT_OPTIONS),
        {
            name: "unsupported" if name == "explicit" else "automatic"
            for name in OPTION_CATALOGUE
        },
    ),
    "library",
)


class _Watched:
    """Keeps what the adapter returned, and any error it let out."""

    def __init__(self, provider: Any) -> None:
        self._provider = provider
        self.answers: list[Any] = []

    def observe(self, plan: object, *, deadline: float | None = None) -> Any:
        try:
            answer = self._provider.observe(plan, deadline=deadline)
        except Exception as error:
            self.answers.append(error)
            raise
        self.answers.append(answer)
        return answer


def _observed(source: _Source, handler: Handler) -> Any:
    """Prepare one book against the service, and return what it answered."""
    options = {} if source.pacer is None else {"pacer": source.pacer()}
    watched = _Watched(
        source.provider(
            "source",
            httpx.Client(transport=httpx.MockTransport(handler)),
            1_048_576,
            5.0,
            **options,
            **_CLOCKS,
        )
    )
    title, author, medium = (
        ("Ember Tide Protocol", "Corin Halloway", "audiobook")
        if source.audio
        else ("Example Book", "Ada Example", "ebook")
    )
    snapshot = TargetSnapshot(
        medium,
        title,
        (
            TargetFile("a" * 64, "book.m4b", "m4b")
            if source.audio
            else TargetFile("a" * 64, "book.epub", "epub"),
        ),
        fields=tuple(
            replace(field, state=TargetFieldState.VALUE, value=(author,))
            if field.destination is TargetDestination.AUTHORS
            else field
            for field in default_target_fields(title)
        ),
    )
    repository = FakeReportRepository()
    report = MetadataReport.from_json(
        GenerateMetadataReport(
            target=FakeTarget([snapshot, snapshot]),
            inspector=FakeInspector(
                InspectionResult("c" * 64, () if source.audio else source.local)
            ),
            repository_factory=lambda: cast(ReportRepository, repository),
            providers=(
                ProviderBinding(
                    "source",
                    True,
                    lambda: watched,
                    authority=source.authority,
                    cover_enabled=True,
                ),
            ),
            connection=TargetConnectionConfiguration(
                "primary", "https://service.invalid", "/run/secrets/target"
            ),
            library=LibraryConfiguration(
                "library", "primary", "library-1", medium, "media", ("source",)
            ),
            mount=MediaMountConfiguration("media", "/media", "/library", True),
            limits=ReportLimits(),
            audio_inspector=FakeAudioInspector(source.local) if source.audio else None,
        ).run("item-1", 0)
    )
    evaluate_report(report, _POLICY.resolved_id, human_review_destinations(_POLICY))
    [answer] = watched.answers
    assert not isinstance(answer, Exception), repr(answer)
    return answer.observation


def _values(observation: Any) -> Iterable[str]:
    for candidate in observation.candidates:
        for claim in candidate.claims:
            if type(claim.value) is str:
                yield claim.value


def _statuses(observation: Any) -> set[ProviderStatus]:
    return {observation.status, *(lane.status for lane in observation.lanes)}


@pytest.mark.parametrize("name", _SOURCES)
def test_an_undamaged_answer_is_a_match(name: str) -> None:
    source = _SOURCES[name]
    observation = _observed(
        source, lambda request: httpx.Response(200, json=source.answer(request))
    )
    assert ProviderStatus.CANDIDATES in _statuses(observation)


@pytest.mark.parametrize("kind", FAILED_ANSWERS)
@pytest.mark.parametrize("name", _SOURCES)
def test_a_failed_service_is_never_a_match_or_no_match(name: str, kind: str) -> None:
    source = _SOURCES[name]
    statuses = _statuses(_observed(source, failing(source.answer, kind)))
    assert not statuses & {ProviderStatus.CANDIDATES, ProviderStatus.NO_MATCH}


@pytest.mark.parametrize("body", [{}, {"error": "down"}], ids=["empty", "error"])
@pytest.mark.parametrize(
    ("name", "by_title"),
    [
        pytest.param(name, by_title, id=f"{name}_{'title' if by_title else 'own'}")
        for name in _SOURCES
        for by_title in (False, True)
        # Audnexus and AudioSilo search only what an ASIN names.
        if not (by_title and name in {"audnexus", "audiosilo"})
    ],
)
def test_an_answer_that_states_no_result_is_never_a_no_match(
    name: str, by_title: bool, body: object
) -> None:
    """A search that finds nothing says so; this body says nothing (#2585)."""
    source = _SOURCES[name]
    if by_title:
        source = replace(source, local=_LENGTH if source.audio else ())
    statuses = _statuses(_observed(source, lambda _: httpx.Response(200, json=body)))
    assert not statuses & {ProviderStatus.CANDIDATES, ProviderStatus.NO_MATCH}


@pytest.mark.parametrize("kind", FAILED_ANSWERS)
def test_a_work_whose_author_could_not_be_read_is_never_a_no_match(kind: str) -> None:
    """Inventaire names the work, then fails to name who wrote it (#2585)."""
    source = replace(_SOURCES["inventaire"], local=())
    failed = failing(source.answer, kind)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get_list("attributes") == ["labels"]:
            return failed(request)
        return httpx.Response(200, json=source.answer(request))

    statuses = _statuses(_observed(source, handler))
    assert not statuses & {ProviderStatus.CANDIDATES, ProviderStatus.NO_MATCH}


@pytest.mark.parametrize("seed", _SEEDS)
@pytest.mark.parametrize("name", _SOURCES)
def test_a_damaged_answer_prepares_the_book_with_clean_values(
    name: str, seed: int
) -> None:
    source = _SOURCES[name]
    for case in range(_CASES_PER_SEED):
        rng = random.Random(f"{name}:{seed}:{case}")
        for value in _values(_observed(source, mutating(source.answer, rng))):
            assert value.strip()
            assert not any(
                unicodedata.category(character) in {"Cc", "Cs"}
                and character not in "\n\t"
                for character in value
            ), value
