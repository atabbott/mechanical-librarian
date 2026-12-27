"""Audiobooks matched through a linked work, for the measurement scripts."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import cast

import httpx
import scripts.work_route_measurement as measurement

from mechanical_librarian.adapters.persistence.metadata_reports import (
    SQLiteMetadataReportRepository,
)
from mechanical_librarian.adapters.providers.hardcover_metadata import (
    HardcoverMetadataProvider,
)
from mechanical_librarian.adapters.providers.open_library_metadata import (
    OpenLibraryMetadataProvider,
    OpenLibraryPacer,
)
from mechanical_librarian.application.metadata_report import (
    MetadataDiscoveryPlan,
    observe_provider,
)
from mechanical_librarian.domain.human_decision import HumanDecision
from mechanical_librarian.domain.metadata_report import (
    ClaimKind,
    ClaimScope,
    FieldState,
    FileFacts,
    MetadataReport,
    ProviderCandidate,
    ProviderClaim,
    ProviderObservation,
    TargetDestination,
    TargetFacts,
    TargetField,
    TargetFieldState,
    TargetSeries,
)
from mechanical_librarian.domain.proposal_set import evaluate_report
from mechanical_librarian.domain.review_case import ReviewCase
from mechanical_librarian.domain.reviewer_decision_summary import correlation_identity
from tests.support.audiobook_providers import (
    audio_target,
    local_runtime_claim,
    work_plan,
)
from tests.support.audiobook_reports import recorded_dispatch
from tests.support.carried_recordings import _candidate, _catalogue
from tests.support.hardcover_evidence import hardcover_answer
from tests.support.metadata_report_doubles import single_track_audio_facts

TITLE = "Ember Tide Protocol"


AUTHOR = "Corin Halloway"


NARRATOR = "Imra Vossel"


_HARDCOVER = correlation_identity("provider:hardcover")


_Current = str | tuple[TargetSeries, ...]


_OPEN_LIBRARY_PAYLOAD = (
    Path(__file__).parents[1]
    / "support"
    / "audiobook_provider_payloads"
    / "open_library_original_date.json"
)


def _plan() -> MetadataDiscoveryPlan:
    return replace(work_plan(local_runtime_claim()), audio=single_track_audio_facts())


def _hardcover(*books: dict[str, object]) -> ProviderObservation:
    """Hardcover's answer for the audiobook WORK lane, through the real adapter.

    Each book may set `id`, `series`, `position`, `release_date`, `genre`
    and `description`; every book states this target's title and author.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["operationName"] == "AudioEditions":
            return httpx.Response(200, json={"data": {"editions": []}})
        return httpx.Response(
            200,
            json=hardcover_answer(
                request,
                [],
                [
                    {
                        "id": book.get("id", 10),
                        "title": TITLE,
                        "description": book.get("description"),
                        "release_date": book.get("release_date"),
                        "image": None,
                        "contributions": [
                            {
                                "id": 100,
                                "contribution": None,
                                "author": {"id": 7, "name": AUTHOR},
                            }
                        ],
                        "book_series": (
                            [
                                {
                                    "id": 1,
                                    "position": book.get("position"),
                                    "series": {"id": 3, "name": book["series"]},
                                }
                            ]
                            if "series" in book
                            else []
                        ),
                        "taggings": (
                            [
                                {
                                    "id": 1,
                                    "tag": {
                                        "id": 5,
                                        "tag": book["genre"],
                                        "tag_category": {"id": 2, "category": "Genre"},
                                    },
                                }
                            ]
                            if "genre" in book
                            else []
                        ),
                    }
                    for book in books
                ],
            ),
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = HardcoverMetadataProvider(
            "hardcover",
            client,
            262_144,
            clock=lambda: 0.0,
            wall_clock=lambda: 1_700_000_000.0,
            sleep=lambda _seconds: None,
            jitter=lambda: 0.0,
        )
        return recorded_dispatch(
            observe_provider("hardcover", "hardcover", provider, _plan()).observation
        )


def _open_library(first_publish: str) -> ProviderObservation:
    """Open Library's linked work for this target, through the real adapter."""
    text = (
        _OPEN_LIBRARY_PAYLOAD.read_text()
        .replace("Synthetic Journey", TITLE)
        .replace("Example Author", AUTHOR)
    )
    responses = json.loads(text)
    responses["/works/OL5W.json"]["first_publish_date"] = first_publish

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=responses[request.url.path])

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        provider = OpenLibraryMetadataProvider(
            "open_library",
            client,
            262_144,
            pacer=OpenLibraryPacer(sleep=lambda _: None),
            clock=lambda: 0.0,
            wall_clock=lambda: 1_700_000_000.0,
        )
        return recorded_dispatch(
            observe_provider(
                "open_library", "open_library", provider, _plan()
            ).observation
        )


def _with_claims(
    candidate: ProviderCandidate, *claims: tuple[ClaimKind, str, str | None]
) -> ProviderCandidate:
    return replace(
        candidate,
        claims=candidate.claims
        + tuple(
            ProviderClaim.create(
                provider="audible",
                candidate=candidate.identity,
                kind=kind,
                value=value,
                state=FieldState.VALID,
                scope=ClaimScope.WORK,
                applicability="not_applicable",
                role=role,
                raw_order=len(candidate.claims) + index,
            )
            for index, (kind, value, role) in enumerate(claims)
        ),
    )


def _recording(series: tuple[str, str] | None = None) -> ProviderObservation:
    """An Audible product whose stated runtime admits this recording."""
    product = _candidate("audible", ("B0RECORDED",), narrator=NARRATOR)
    if series is not None:
        product = _with_claims(
            product,
            (ClaimKind.SERIES, series[0], None),
            (ClaimKind.SERIES_SEQUENCE, series[1], None),
        )
    return recorded_dispatch(_catalogue(_plan().local_claims, search=(product,)))


def _report(
    item: str,
    *providers: ProviderObservation,
    current: Mapping[TargetDestination, _Current] | None = None,
) -> MetadataReport:
    values = dict(current or {})
    fields = tuple(
        TargetField(
            field.destination, TargetFieldState.VALUE, values[field.destination]
        )
        if field.destination in values
        else field
        for field in audio_target(TITLE, (AUTHOR,)).fields
    )
    report = MetadataReport.create(
        target=TargetFacts("primary", "audio", item, fields),
        file=FileFacts(0, hashlib.sha256(item.encode()).hexdigest(), "b" * 64, "m4b"),
        local_claims=_plan().local_claims,
        local_reasons=("target_metadata_title",),
        providers=tuple(sorted(providers, key=lambda value: value.provider)),
        audio=single_track_audio_facts(),
    )
    return MetadataReport.from_json(report.to_json())


def _publish(
    repository: SQLiteMetadataReportRepository,
    report: MetadataReport,
    replacing: MetadataReport | None = None,
) -> str:
    repository.publish(
        report, lambda: True, None if replacing is None else replacing.report_id
    )
    proposal = evaluate_report(report)
    repository.publish_proposal(proposal)
    return cast(
        "str", json.loads(repository.admit_review_case(proposal))["review_case_id"]
    )


def _measure(database: Path, *marks: measurement.Mark) -> dict[str, object]:
    connection = measurement._open_read_only(database)
    try:
        measured = measurement.measure(connection)
    finally:
        connection.close()
    return measurement.assemble_report(measured, (*measurement.DEFAULT_MARKS, *marks))


def _fields(report: dict[str, object]) -> dict[str, dict[str, object]]:
    return cast("dict[str, dict[str, object]]", report["fields"])


def _decide(
    repository: SQLiteMetadataReportRepository,
    review_case_id: str,
    outcome: str,
    key: str,
    *,
    destination: str = "description",
) -> None:
    case = ReviewCase.create_from_data(
        json.loads(repository.get_review_case(review_case_id))["case"]
    )
    proposal = next(
        value for value in case.proposals if value["destination"] == destination
    )
    result = cast("dict[str, object]", proposal["result"])
    alternatives = cast("list[dict[str, object]]", result["alternatives"])
    selected = next(
        cast("dict[str, object]", alternative["value"])
        for alternative in alternatives
        if _HARDCOVER in cast("list[str]", alternative["correlations"])
    )
    repository.record_human_decision(
        HumanDecision.create(
            case,
            proposal_id=str(proposal["proposal_id"]),
            target_fingerprint=case.target_fingerprint,
            destination=destination,
            actor="owner",
            outcome=outcome,
            selected_value=selected if outcome == "accept" else None,
            idempotency_key=f"work-route-measurement-{key}",
            occurred_at=1_000,
        )
    )


def _unmatched(item: str, **current: str) -> MetadataReport:
    return _report(
        item,
        _hardcover(
            {
                "description": "A tide that keeps time.",
                "release_date": "2001",
                "genre": "Sea Fantasy",
            }
        ),
        _open_library("2001"),
        current={TargetDestination(key): value for key, value in current.items()},
    )
