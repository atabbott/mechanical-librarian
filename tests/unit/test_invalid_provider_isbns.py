"""An ISBN that isn't valid costs a source's answer only itself (#2734)."""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from mechanical_librarian.adapters.providers.google_books_metadata import (
    GoogleBooksMetadataProvider,
)
from mechanical_librarian.adapters.providers.inventaire_metadata import (
    InventaireMetadataProvider,
    InventairePacer,
)
from mechanical_librarian.adapters.providers.open_library_metadata import (
    OpenLibraryMetadataProvider,
    OpenLibraryPacer,
)
from mechanical_librarian.application.metadata_report import MetadataLookup
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    ProviderObservation,
    ProviderQueryKind,
    ProviderStatus,
)
from tests.support.google_books import isbn, volume

_ISBN = "9780306406157"
_LOOKUP = MetadataLookup(ProviderQueryKind.ISBN, (isbn(),), matched_family=_ISBN)
_WRONG = "0306406153"
_OTHER = "9780140328721"

Observe = Callable[[dict[str, list[str]]], ProviderObservation]


def _client(answer: Callable[[httpx.Request], object]) -> httpx.Client:
    return httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=answer(request))
        )
    )


def _google(listed: dict[str, list[str]]) -> ProviderObservation:
    """One volume per name, each with the ISBNs it lists."""
    volumes = []
    for name, isbns in listed.items():
        value = volume(name)
        info = value["volumeInfo"]
        assert isinstance(info, dict)
        info["industryIdentifiers"] = [
            {"type": f"ISBN_{len(stated)}", "identifier": stated} for stated in isbns
        ]
        volumes.append(value)
    return (
        GoogleBooksMetadataProvider(
            "source",
            _client(lambda _: {"totalItems": len(volumes), "items": volumes}),
            65_536,
        )
        .observe(_LOOKUP)
        .observation
    )


def _open_library(listed: dict[str, list[str]]) -> ProviderObservation:
    keys = {f"/books/OL{index}M": name for index, name in enumerate(listed, 1)}

    def answer(request: httpx.Request) -> object:
        path = request.url.path
        if path == "/search.json":
            editions = [{"key": key, "isbn": [_ISBN]} for key in keys]
            return {
                "docs": [{"key": "/works/OL5W", "editions": {"docs": editions}}],
                "numFound": 1,
            }
        if path.startswith("/books/"):
            isbns = listed[keys[path.removesuffix(".json")]]
            return {
                "key": path.removesuffix(".json"),
                "works": [{"key": "/works/OL5W"}],
                "title": "Example Book",
                "isbn_10": [value for value in isbns if len(value) == 10],
                "isbn_13": [value for value in isbns if len(value) == 13],
            }
        return {"key": "/works/OL5W", "title": "Example Book"}

    return (
        OpenLibraryMetadataProvider(
            "source",
            _client(answer),
            65_536,
            pacer=OpenLibraryPacer(sleep=lambda _: None),
        )
        .observe(_LOOKUP)
        .observation
    )


def _inventaire(listed: dict[str, list[str]]) -> ProviderObservation:
    (isbns,) = listed.values()

    def answer(request: httpx.Request) -> object:
        if request.url.params.get_list("uris") == [f"isbn:{_ISBN}"]:
            claims = {
                "wdt:P212": [value for value in isbns if len(value) == 13],
                "wdt:P957": [value for value in isbns if len(value) == 10],
                "wdt:P629": ["wd:Q100"],
                "wdt:P1476": ["Example Book"],
            }
            return {
                "entities": {
                    "inv:one": {
                        "uri": "inv:one",
                        "labels": {"en": "Example Book"},
                        "claims": claims,
                    }
                },
                "redirects": {f"isbn:{_ISBN}": "inv:one"},
            }
        work = {"uri": "wd:Q100", "labels": {"en": "Example Book"}, "claims": {}}
        return {"entities": {"wd:Q100": work}, "redirects": {}}

    return (
        InventaireMetadataProvider(
            "source",
            _client(answer),
            65_536,
            pacer=InventairePacer(0.001, clock=lambda: 10.0, sleep=lambda _: None),
            clock=lambda: 10.0,
            sleep=lambda _: None,
        )
        .observe(_LOOKUP)
        .observation
    )


def _isbns(observation: ProviderObservation) -> list[list[tuple[str, str | None]]]:
    return [
        [
            (claim.state.value, claim.value)
            for claim in candidate.claims
            if claim.kind is ClaimKind.ISBN
        ]
        for candidate in observation.candidates
    ]


@pytest.mark.parametrize(
    "wrong", (_WRONG, "９７８０３０６４０６１５７"), ids=("sum", "digits")
)
@pytest.mark.parametrize("observe", (_google, _open_library, _inventaire))
def test_the_record_keeps_its_valid_isbn(observe: Observe, wrong: str) -> None:
    observation = observe({"one": [_ISBN, wrong]})

    assert ProviderStatus.CANDIDATES is observation.status
    assert [
        sorted(((FieldState.VALID.value, _ISBN), (FieldState.MALFORMED.value, None)))
    ] == [sorted(value) for value in _isbns(observation)]
    (candidate,) = observation.candidates
    assert "Example Book" in {claim.value for claim in candidate.claims}


def test_an_invalid_isbn_casts_no_doubt_on_an_open_library_edition() -> None:
    (candidate,) = _open_library({"one": [_ISBN, _WRONG]}).candidates

    assert {"ebook"} == {
        claim.applicability
        for claim in candidate.claims
        if claim.kind is ClaimKind.SUBTITLE and claim.scope is ClaimScope.EDITION
    }


@pytest.mark.parametrize("observe", (_google, _open_library))
def test_the_other_records_of_the_answer_are_kept(observe: Observe) -> None:
    observation = observe({"one": [_ISBN], "two": [_WRONG, _ISBN]})

    assert ProviderStatus.CANDIDATES is observation.status
    assert 2 == len(observation.candidates)


@pytest.mark.parametrize("observe", (_google, _open_library, _inventaire))
def test_an_invalid_isbn_never_stands_for_the_one_asked_for(observe: Observe) -> None:
    for listed in ([_WRONG], [_OTHER, _WRONG]):
        assert () == observe({"one": listed}).candidates
