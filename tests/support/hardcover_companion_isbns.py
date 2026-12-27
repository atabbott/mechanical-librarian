"""Hardcover's answers for the ISBN of an audiobook's companion ebook."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any

import httpx

from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
)
from mechanical_librarian.application.metadata_report import (
    MetadataDiscoveryPlan,
    ProviderResult,
    audiobook_discovery_plan,
    companion_binding_plan,
)
from mechanical_librarian.domain import metadata_report as dom
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    CompanionEbook,
    FileFacts,
    LocalClaim,
    MetadataReport,
    ProviderLaneObservation,
    ProviderObservation,
    ProviderQueryKind,
    TargetFacts,
)
from tests.support.audiobook_providers import (
    audio_target,
    local_runtime_claim,
    target_title_claim,
)
from tests.support.hardcover_evidence import hardcover_answer
from tests.support.metadata_report_doubles import single_track_audio_facts

_TITLE = "Ember Tide Protocol"


_AUTHOR = "Corin Halloway"


_LOCAL_SECONDS = 58_244


_ISBN = "9780306406157"


_COMPANION_BOOK = 20


_SEARCH_BOOK = 10


def _dispatch(lane: ProviderLaneObservation) -> dom.ProviderLaneDispatch:
    """How a lane's dispatch ended, as the generator records it."""
    outcome = dom.lane_dispatch_outcome(lane, starved=False)
    assert outcome is not None
    return dom.ProviderLaneDispatch(outcome)


def _companion_claim(kind: ClaimKind, value: str, **fields: object) -> LocalClaim:
    return LocalClaim.create(
        kind=kind,
        observed=value,
        canonical=value,
        excerpt=value,
        applicability=str(fields.pop("applicability", "not_applicable")),
        basis="package_metadata",
        checksum=str(fields.pop("checksum", "not_applicable")),
        applicability_basis=str(fields.pop("applicability_basis", "not_applicable")),
        **fields,  # type: ignore[arg-type]
    )


def _companion() -> CompanionEbook:
    return CompanionEbook(
        "e" * 64,
        "c" * 64,
        (
            _companion_claim(
                ClaimKind.ISBN,
                _ISBN,
                applicability="ebook",
                checksum="valid_isbn_13",
                applicability_basis="ebook",
                scope=ClaimScope.EDITION,
            ),
        ),
    )


def _plan(author: str = _AUTHOR) -> MetadataDiscoveryPlan:
    return companion_binding_plan(
        audiobook_discovery_plan(
            audio_target(_TITLE, (author,)),
            (target_title_claim(_TITLE), local_runtime_claim()),
            audio=single_track_audio_facts(),
            companion=_companion(),
        ),
        "hardcover",
    )


def _book(book_id: int, title: str) -> dict[str, object]:
    return {
        "id": book_id,
        "title": title,
        "contributions": [
            {
                "id": book_id * 10,
                "contribution": None,
                "author": {"id": 7, "name": _AUTHOR},
            }
        ],
    }


def _edition(
    edition_id: int,
    seconds: int,
    *,
    book_id: int = _COMPANION_BOOK,
    asin: str | None = None,
) -> dict[str, object]:
    return {
        "id": edition_id,
        "book_id": book_id,
        "asin": asin,
        "audio_seconds": seconds,
        "image": None,
        "language": None,
        "contributions": [
            {"id": 7, "contribution": "Author", "author": {"id": 7, "name": _AUTHOR}},
            {
                "id": 100,
                "contribution": "Narrator",
                "author": {"id": 100, "name": "Imra Vossel"},
            },
        ],
    }


def _observe(**arguments: Any) -> tuple[ProviderObservation, list[str]]:
    result, sent = _result(**arguments)
    return result.observation, sent


def _result(
    *,
    companion_title: str = "A Different Title",
    isbn: str = _ISBN,
    isbn_rows: bool = True,
    other_books: tuple[int, ...] = (),
    search_books: tuple[int, ...] = (),
    editions: Callable[[int, int], httpx.Response],
    plan: MetadataDiscoveryPlan | None = None,
    isbn_fails: bool = False,
) -> tuple[ProviderResult, list[str]]:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append(body["operationName"])
        if body["operationName"] == "AudioEditions":
            return editions(body["variables"]["book"], body["variables"]["offset"])
        if body["operationName"] == "MetadataEvidenceByIsbn":
            if isbn_fails:
                return httpx.Response(500, json={})
            return httpx.Response(
                200,
                json=hardcover_answer(
                    request,
                    [
                        {
                            "id": 900 + index,
                            "book_id": book_id,
                            "isbn_13": isbn,
                            "title": companion_title,
                        }
                        for index, book_id in enumerate((_COMPANION_BOOK, *other_books))
                    ]
                    if isbn_rows
                    else [],
                    [
                        _book(_COMPANION_BOOK, companion_title),
                        *(_book(book_id, "Another Book") for book_id in other_books),
                    ],
                ),
            )
        return httpx.Response(
            200,
            json=hardcover_answer(
                request, [], [_book(book_id, _TITLE) for book_id in search_books]
            ),
        )

    result = HardcoverMetadataProvider(
        "catalogue",
        httpx.Client(transport=httpx.MockTransport(handler)),
        262_144,
        clock=lambda: 0.0,
        wall_clock=lambda: 1_700_000_000.0,
        sleep=lambda _seconds: None,
        jitter=lambda: 0.0,
    ).observe(_plan() if plan is None else plan)
    return result, sent


def _page(*rows: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json={"data": {"editions": list(rows)}})


def _report(observation: ProviderObservation, author: str = _AUTHOR) -> MetadataReport:
    fields = audio_target(_TITLE, (author,)).fields
    return MetadataReport.create(
        target=TargetFacts("primary", "audiobooks", "item-1", fields),
        file=FileFacts(0, "a" * 64, "b" * 64, "m4b"),
        local_claims=(
            target_title_claim(_TITLE),
            local_runtime_claim(),
            *dom.target_performance_claims(fields),
        ),
        local_reasons=("no_local_audio_claims",),
        # The generator records how each audio lane's dispatch ended.
        providers=(
            replace(
                observation,
                # An adapter's answer is bound to its authority after it returns.
                authority="hardcover",
                lanes=tuple(
                    replace(
                        lane,
                        dispatch=_dispatch(lane),
                    )
                    for lane in observation.lanes
                ),
            ),
        ),
        audio=single_track_audio_facts(),
        companion=_companion(),
    )


def _isbn_lane(observation: ProviderObservation):
    return next(
        lane for lane in observation.lanes if lane.kind is ProviderQueryKind.ISBN
    )
